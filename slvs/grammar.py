"""Indian Sign Language grammar pass.

English announcement word order is not ISL word order. Signing the English
sequence with ISL vocabulary produces something a deaf passenger can decode with
effort but does not read naturally — roughly the experience of reading Hindi
words arranged in English syntax.

The transformations implemented here, and where they come from:

  * ISL is verb-final; the predicate moves to the end of the clause.
  * Locative phrases precede the verb ("PLATFORM 1 ARRIVE", not "ARRIVE
    PLATFORM 1").
  * Time expressions are fronted to the start of the clause.
  * There is no copula. "is/are/will be" carry no sign.
  * There is no article system and most English prepositions are unsigned.
  * Verbs are not inflected for tense or aspect; the citation form is used and
    time is carried by the fronted time expression.
  * Negation follows the predicate ("TRAIN ARRIVE NOT").
  * A numeral follows the noun it quantifies, and the noun "number" is not
    separately signed ("TRAIN 1-2-5-5-3", not "TRAIN NUMBER 1-2-5-5-3").

These are drawn from the published description of Indo-Pakistani Sign Language
word order. They are NOT a substitute for validation by deaf ISL users, and the
railway announcement register in particular is not something the literature
covers. Treat every rule here as a hypothesis to be reviewed:

    python cli.py explain "your sentence"

prints each transformation with the rule that caused it and its confidence, so
a consultant can review the behaviour without reading Python. Vocabulary,
ordering, and the drop list all live in data/isl_grammar.json.

The pass is OFF by default. Turn it on with --grammar.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .logging_setup import get_logger
from .tokenizer import is_number

log = get_logger("grammar")


# --------------------------------------------------------------------- roles

# Position in the ISL clause. Lower sorts earlier. Chunks are reordered by a
# stable sort on this value, so anything sharing a role keeps its English order.
ROLE_ORDER = {
    "DISCOURSE": 0,   # ATTENTION, PLEASE — opener, stays put
    "TIME": 1,        # deictic and clock time, fronted
    "AGENT": 2,       # the topic: the train
    "LOCATION": 3,    # precedes the verb
    "ACTION": 4,      # verb-final
    "NEG": 5,         # follows the predicate
    "QUESTION": 6,    # wh-word is clause-final in ISL
}


@dataclass
class Chunk:
    role: str
    glosses: list[str]
    source: list[str]
    rule: str = ""

    def __repr__(self) -> str:  # keeps debug output readable
        return f"<{self.role} {' '.join(self.glosses)} via {self.rule}>"


@dataclass
class Transformation:
    """One recorded decision, for the explain command."""

    rule: str
    detail: str
    confidence: str  # high | medium | low


@dataclass
class GrammarResult:
    source_tokens: list[str]
    glosses: list[str]
    chunks: list[Chunk] = field(default_factory=list)
    transformations: list[Transformation] = field(default_factory=list)

    def explain(self) -> str:
        lines = [
            f"English : {' '.join(self.source_tokens)}",
            f"ISL     : {' '.join(g.upper() for g in self.glosses)}",
            "",
            "CHUNKS (in ISL order)",
        ]
        for chunk in self.chunks:
            lines.append(
                f"  {chunk.role:<10} {' '.join(g.upper() for g in chunk.glosses):<28}"
                f" from {' '.join(chunk.source)}  [{chunk.rule}]"
            )
        lines += ["", "TRANSFORMATIONS"]
        for t in self.transformations:
            lines.append(f"  [{t.confidence:<6}] {t.rule:<22} {t.detail}")
        return "\n".join(lines)


# ------------------------------------------------------------------- lexicon


class Lexicon:
    """token -> (gloss, category), plus the function words ISL does not sign."""

    def __init__(self, data: dict) -> None:
        self.entries: dict[str, tuple[str, str]] = {}
        for category, mapping in data.get("categories", {}).items():
            for token, gloss in mapping.items():
                self.entries[token.lower()] = (gloss.lower(), category)
        self.unsigned: set[str] = {w.lower() for w in data.get("unsigned", [])}
        self.options: dict = data.get("options", {})
        # Unsigned prepositions that still mark structure before being dropped.
        self.time_markers: set[str] = {w.lower() for w in data.get("time_markers", [])}
        self.collocations: dict[str, str] = {
            k.lower(): v.lower() for k, v in data.get("predicate_collocations", {}).items()
        }
        self.max_collocation = max(
            (len(k.split()) for k in self.collocations), default=0
        )

    @classmethod
    def load(cls, path: Path) -> "Lexicon":
        if not path.is_file():
            log.warning("no grammar rules at %s; grammar pass will be a no-op", path)
            return cls({})
        data = json.loads(path.read_text(encoding="utf-8"))
        lex = cls(data)
        log.info(
            "grammar rules: %d lexicon entries, %d unsigned words",
            len(lex.entries), len(lex.unsigned),
        )
        return lex

    def category(self, token: str) -> str:
        if is_number(token):
            return "DIGIT"
        if token in self.unsigned:
            return "UNSIGNED"
        entry = self.entries.get(token)
        return entry[1] if entry else "NAME"

    def gloss(self, token: str) -> str:
        entry = self.entries.get(token)
        return entry[0] if entry else token

    def option(self, key: str, default):
        return self.options.get(key, default)


# ----------------------------------------------------------- chunking rules

Tagged = list[tuple[str, str]]  # (token, category)
# A rule sees the tagged tokens and an index; it returns (width, Chunk) or None.
ChunkRule = Callable[[Tagged, int, Lexicon], Optional[tuple[int, Chunk, list[Transformation]]]]

_RULES: list[tuple[str, ChunkRule]] = []


def rule(name: str) -> Callable[[ChunkRule], ChunkRule]:
    def decorator(fn: ChunkRule) -> ChunkRule:
        _RULES.append((name, fn))
        return fn

    return decorator


def _run(tagged: Tagged, i: int, cats: list[str]) -> int:
    """Length of the run at i whose categories are all in `cats`."""
    n = 0
    while i + n < len(tagged) and tagged[i + n][1] in cats:
        n += 1
    return n


@rule("discourse_opener")
def _discourse(tagged: Tagged, i: int, lex: Lexicon):
    token, cat = tagged[i]
    if cat != "DISCOURSE":
        return None
    return 1, Chunk("DISCOURSE", [lex.gloss(token)], [token], "discourse_opener"), []


@rule("train_identifier")
def _train_id(tagged: Tagged, i: int, lex: Lexicon):
    """train [number] 12553  ->  TRAIN 1-2-5-5-3

    Two things happen: the numeral follows its noun (already the English order
    here), and the noun "number" is not separately signed.
    """
    if tagged[i][1] != "TRANSPORT":
        return None
    width = 1
    source = [tagged[i][0]]
    glosses = [lex.gloss(tagged[i][0])]
    notes: list[Transformation] = []

    if i + width < len(tagged) and tagged[i + width][1] == "NUMWORD":
        numword = tagged[i + width][0]
        if lex.option("drop_number_word", True):
            notes.append(
                Transformation(
                    "train_identifier",
                    f"dropped {numword!r}: the numeral alone identifies the train",
                    "medium",
                )
            )
            source.append(numword)
            width += 1

    digits = _run(tagged, i + width, ["DIGIT"])
    if digits:
        for k in range(digits):
            token = tagged[i + width + k][0]
            glosses.append(token)
            source.append(token)
        width += digits

    return width, Chunk("AGENT", glosses, source, "train_identifier"), notes


@rule("named_service")
def _named_service(tagged: Tagged, i: int, lex: Lexicon):
    """vaishali express  ->  V-A-I-S-H-A-L-I EXPRESS, kept with the topic."""
    if tagged[i][1] != "NAME":
        return None
    names = _run(tagged, i, ["NAME"])
    if i + names >= len(tagged) or tagged[i + names][1] != "TRAINTYPE":
        return None
    source = [t for t, _ in tagged[i : i + names + 1]]
    glosses = [lex.gloss(t) for t in source]
    return names + 1, Chunk("AGENT", glosses, source, "named_service"), []


@rule("location_phrase")
def _location(tagged: Tagged, i: int, lex: Lexicon):
    """platform [number] 1  ->  PLATFORM 1, moved to just before the verb."""
    if tagged[i][1] != "PLACE":
        return None
    width = 1
    source = [tagged[i][0]]
    glosses = [lex.gloss(tagged[i][0])]

    if i + width < len(tagged) and tagged[i + width][1] == "NUMWORD":
        if lex.option("drop_number_word", True):
            source.append(tagged[i + width][0])
            width += 1

    digits = _run(tagged, i + width, ["DIGIT"])
    for k in range(digits):
        token = tagged[i + width + k][0]
        glosses.append(token)
        source.append(token)
    width += digits

    return width, Chunk("LOCATION", glosses, source, "location_phrase"), []


@rule("time_phrase")
def _time(tagged: Tagged, i: int, lex: Lexicon):
    """Clock time or deictic time, fronted to the head of the clause.

    A duration ("30 minutes") is deliberately NOT matched here — it is a
    quantity belonging to the predicate, and fronting it would say something
    different.
    """
    if tagged[i][1] not in ("TIMEREF", "CLOCK"):
        return None
    width = _run(tagged, i, ["TIMEREF", "CLOCK"])
    source = [t for t, _ in tagged[i : i + width]]
    glosses = [lex.gloss(t) for t in source]
    note = Transformation("time_phrase", f"fronted {' '.join(source)!r}", "high")
    return width, Chunk("TIME", glosses, source, "time_phrase"), [note]


@rule("predicate")
def _predicate(tagged: Tagged, i: int, lex: Lexicon):
    """Motion verbs and status predicates, both clause-final in ISL."""
    token, cat = tagged[i]
    notes: list[Transformation] = []

    # A collocation first: "running late" is one predicate, not two.
    for n in range(min(lex.max_collocation, len(tagged) - i), 1, -1):
        phrase = " ".join(t for t, _ in tagged[i : i + n])
        if phrase in lex.collocations:
            gloss = lex.collocations[phrase]
            source = [t for t, _ in tagged[i : i + n]]
            notes.append(
                Transformation(
                    "predicate", f"{phrase!r} is one predicate -> {gloss.upper()}", "high"
                )
            )
            width = n
            glosses = [gloss]
            return _absorb_duration(tagged, i, width, glosses, source, lex, notes)

    if cat not in ("MOTION", "STATUS"):
        return None
    glosses = [lex.gloss(token)]
    source = [token]
    if lex.gloss(token) != token:
        notes.append(
            Transformation(
                "predicate", f"{token!r} -> uninflected {lex.gloss(token)!r}", "high"
            )
        )
    return _absorb_duration(tagged, i, 1, glosses, source, lex, notes)


def _absorb_duration(tagged, i, width, glosses, source, lex, notes):
    """"late by 30 minutes": the duration belongs to the predicate, not the clause."""
    extra = _run(tagged, i + width, ["DURATION"])
    if extra:
        span = [t for t, _ in tagged[i + width : i + width + extra]]
        glosses.extend(lex.gloss(t) for t in span)
        source.extend(span)
        notes.append(
            Transformation(
                "duration",
                f"{' '.join(span)!r} kept with the predicate, not fronted as a time",
                "high",
            )
        )
        width += extra
    return width, Chunk("ACTION", glosses, source, "predicate"), notes


@rule("negation")
def _negation(tagged: Tagged, i: int, lex: Lexicon):
    if tagged[i][1] != "NEG":
        return None
    token = tagged[i][0]
    note = Transformation("negation", "negation moved after the predicate", "high")
    return 1, Chunk("NEG", [lex.gloss(token)], [token], "negation"), [note]


@rule("question")
def _question(tagged: Tagged, i: int, lex: Lexicon):
    if tagged[i][1] != "QUESTION":
        return None
    token = tagged[i][0]
    note = Transformation("question", "wh-word moved to clause-final", "medium")
    return 1, Chunk("QUESTION", [lex.gloss(token)], [token], "question"), [note]


@rule("bare_token")
def _bare(tagged: Tagged, i: int, lex: Lexicon):
    """Fallback: one token, carried through with its role left open."""
    token, cat = tagged[i]
    if cat == "UNSIGNED":
        note = Transformation("unsigned", f"dropped {token!r}: not signed in ISL", "high")
        return 1, Chunk("DROP", [], [token], "unsigned"), [note]
    role = {
        "PLACE": "LOCATION", "DIGIT": "AGENT", "TRANSPORT": "AGENT",
        "TIMEREF": "TIME", "CLOCK": "TIME", "DURATION": "ACTION", "TIMEUNIT": "ACTION",
    }.get(cat, "OTHER")
    return 1, Chunk(role, [lex.gloss(token)], [token], "bare_token"), []


# ------------------------------------------------------------------ grammar


class ISLGrammar:
    def __init__(self, lexicon: Lexicon) -> None:
        self.lex = lexicon

    @classmethod
    def load(cls, path: Path) -> "ISLGrammar":
        return cls(Lexicon.load(path))

    @property
    def active(self) -> bool:
        return bool(self.lex.entries)

    def apply(self, tokens: list[str]) -> GrammarResult:
        if not self.active:
            return GrammarResult(tokens, list(tokens))

        tagged: Tagged = [(t, self.lex.category(t)) for t in tokens]
        tagged, pretag_notes = self._pretag(tagged)
        chunks, notes = self._chunk(tagged)
        notes = pretag_notes + notes
        chunks = self._assign_open_roles(chunks)
        ordered, reorder_notes = self._reorder(chunks)
        glosses = [g for chunk in ordered for g in chunk.glosses]

        result = GrammarResult(
            source_tokens=tokens,
            glosses=glosses,
            chunks=ordered,
            transformations=notes + reorder_notes,
        )
        result.transformations.extend(self._check_digit_adjacency(ordered))
        return result

    # ----------------------------------------------------------- internals

    def _pretag(self, tagged: Tagged) -> tuple[Tagged, list[Transformation]]:
        """Resolve what a bare digit run means before chunking.

        Digits are the most dangerous tokens in this domain: 12553 is a train,
        5 30 is a clock time, and 30 (minutes) is a duration. They look
        identical after tokenization, so the surrounding words have to decide.
        The prepositions that do the deciding carry no sign themselves, which is
        why this runs before they are dropped.
        """
        out = list(tagged)
        notes: list[Transformation] = []
        i = 0
        while i < len(out):
            if out[i][1] != "DIGIT":
                i += 1
                continue
            run = _run(out, i, ["DIGIT"])
            follows_unit = (
                i + run < len(out) and out[i + run][1] == "TIMEUNIT"
            )
            marked = i > 0 and out[i - 1][0] in self.lex.time_markers

            if follows_unit:
                for k in range(run + 1):
                    out[i + k] = (out[i + k][0], "DURATION")
                notes.append(
                    Transformation(
                        "pretag",
                        f"{' '.join(t for t, _ in out[i:i + run + 1])!r} read as a duration",
                        "high",
                    )
                )
                i += run + 1
            elif marked:
                for k in range(run):
                    out[i + k] = (out[i + k][0], "CLOCK")
                notes.append(
                    Transformation(
                        "pretag",
                        f"{out[i - 1][0]!r} marks {' '.join(t for t, _ in out[i:i + run])!r}"
                        " as a clock time",
                        "medium",
                    )
                )
                i += run
            else:
                i += run
        return out, notes

    @staticmethod
    def _check_digit_adjacency(chunks: list[Chunk]) -> list[Transformation]:
        """Warn when two chunks contribute digits that end up side by side.

        A viewer cannot see chunk boundaries. If PLATFORM 4 lands next to a
        clock time, "4" and "5" read as one number. In a railway announcement
        that is not a cosmetic problem, so it is surfaced rather than silently
        signed.
        """
        notes: list[Transformation] = []
        for a, b in zip(chunks, chunks[1:]):
            if not a.glosses or not b.glosses:
                continue
            if a.glosses[-1].isdigit() and b.glosses[0].isdigit():
                notes.append(
                    Transformation(
                        "digit_adjacency",
                        f"AMBIGUOUS: {a.role} ends in {a.glosses[-1]} and {b.role} "
                        f"starts with {b.glosses[0]}; they will read as one number",
                        "low",
                    )
                )
        return notes

    def _chunk(self, tagged: Tagged) -> tuple[list[Chunk], list[Transformation]]:
        chunks: list[Chunk] = []
        notes: list[Transformation] = []
        i = 0
        while i < len(tagged):
            for name, fn in _RULES:
                result = fn(tagged, i, self.lex)
                if result is None:
                    continue
                width, chunk, rule_notes = result
                if chunk.role != "DROP":
                    chunks.append(chunk)
                notes.extend(rule_notes)
                i += max(1, width)
                break
            else:  # no rule matched at all
                i += 1
        return chunks, notes

    @staticmethod
    def _assign_open_roles(chunks: list[Chunk]) -> list[Chunk]:
        """OTHER inherits the previous chunk's role.

        Unclassified material is nearly always a modifier of what precedes it
        (a station name after TRAIN, for instance). Inheriting keeps it adjacent
        to its head instead of letting the sort fling it across the clause,
        which is the failure mode that would produce nonsense.
        """
        last = "AGENT"
        for chunk in chunks:
            if chunk.role == "OTHER":
                chunk.role = last
            else:
                last = chunk.role
        return chunks

    @staticmethod
    def _reorder(chunks: list[Chunk]) -> tuple[list[Chunk], list[Transformation]]:
        before = [c.role for c in chunks]
        ordered = sorted(chunks, key=lambda c: ROLE_ORDER.get(c.role, 99))
        notes: list[Transformation] = []
        if [c.role for c in ordered] != before:
            notes.append(
                Transformation(
                    "clause_order",
                    "reordered to " + " ".join(dict.fromkeys(c.role for c in ordered)),
                    "high",
                )
            )
        return ordered, notes
