// SLVSDisplaySubsystem.cpp
//
// Written against the UE 5.3 API. NOT COMPILED — see unreal/README.md.

#include "SLVSDisplaySubsystem.h"

#include "Async/Async.h"
#include "Common/TcpSocketBuilder.h"
#include "Dom/JsonObject.h"
#include "HAL/RunnableThread.h"
#include "Interfaces/IPv4/IPv4Address.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "SocketSubsystem.h"
#include "Sockets.h"

DEFINE_LOG_CATEGORY_STATIC(LogSLVS, Log, All);

static const int32 SLVS_ProtocolVersion = 1;

/**
 * Socket reader. Runs off the game thread because a blocking Recv on the game
 * thread would stall rendering, which on a display wall is the whole product.
 * Parsed messages are marshalled back to the game thread before any delegate
 * fires, since Blueprint and UMediaPlayer are not thread-safe.
 */
class FSLVSReceiver : public FRunnable
{
public:
    explicit FSLVSReceiver(USLVSDisplaySubsystem* InOwner) : Owner(InOwner) {}

    virtual bool Init() override { return true; }

    virtual uint32 Run() override
    {
        // Reassemble newline-delimited messages. TCP does not preserve message
        // boundaries, so a message can straddle two reads; splitting each read
        // in isolation loses data intermittently under load.
        FString Pending;
        uint8 Buffer[8192];

        while (!bStop)
        {
            FSocket* Sock = Owner ? Owner->Socket : nullptr;
            if (!Sock)
            {
                FPlatformProcess::Sleep(0.25f);
                continue;
            }

            int32 BytesRead = 0;
            if (Sock->Recv(Buffer, sizeof(Buffer), BytesRead) && BytesRead > 0)
            {
                Pending.Append(FString(BytesRead, reinterpret_cast<const ANSICHAR*>(Buffer)));

                int32 Newline = INDEX_NONE;
                while (Pending.FindChar(TEXT('\n'), Newline))
                {
                    const FString Line = Pending.Left(Newline).TrimStartAndEnd();
                    Pending.RightChopInline(Newline + 1, EAllowShrinking::No);
                    if (!Line.IsEmpty() && Owner)
                    {
                        Owner->HandleLine(Line);
                    }
                }
            }
            else if (BytesRead == 0)
            {
                // Peer closed. Let the subsystem decide whether to reconnect.
                if (Owner)
                {
                    Owner->DispatchDisconnected();
                }
                FPlatformProcess::Sleep(1.0f);
            }
            else
            {
                FPlatformProcess::Sleep(0.01f);
            }
        }
        return 0;
    }

    virtual void Stop() override { bStop = true; }

private:
    USLVSDisplaySubsystem* Owner = nullptr;
    FThreadSafeBool bStop = false;
};

// ---------------------------------------------------------------- lifecycle

void USLVSDisplaySubsystem::Initialize(FSubsystemCollectionBase& Collection)
{
    Super::Initialize(Collection);
}

void USLVSDisplaySubsystem::Deinitialize()
{
    Disconnect();
    Super::Deinitialize();
}

void USLVSDisplaySubsystem::Connect(const FString& InHost, int32 InPort, const FString& InDisplayName)
{
    Disconnect();

    Host = InHost;
    Port = InPort;
    DisplayName = InDisplayName;

    FIPv4Address Address;
    if (!FIPv4Address::Parse(Host, Address))
    {
        UE_LOG(LogSLVS, Error, TEXT("could not parse host %s"), *Host);
        return;
    }

    ISocketSubsystem* SocketSubsystem = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM);
    if (!SocketSubsystem)
    {
        UE_LOG(LogSLVS, Error, TEXT("no socket subsystem"));
        return;
    }

    TSharedRef<FInternetAddr> Addr = SocketSubsystem->CreateInternetAddr();
    Addr->SetIp(Address.Value);
    Addr->SetPort(Port);

    {
        FScopeLock Lock(&SocketGuard);
        Socket = SocketSubsystem->CreateSocket(NAME_Stream, TEXT("SLVSDisplay"), false);
        if (!Socket || !Socket->Connect(*Addr))
        {
            UE_LOG(LogSLVS, Warning, TEXT("connect to %s:%d failed"), *Host, Port);
            if (Socket)
            {
                SocketSubsystem->DestroySocket(Socket);
                Socket = nullptr;
            }
            return;
        }
        Socket->SetNonBlocking(true);
        Socket->SetNoDelay(true);
    }

    Receiver = MakeUnique<FSLVSReceiver>(this);
    Thread = FRunnableThread::Create(Receiver.Get(), TEXT("SLVSReceiver"));

    // Identify ourselves. The server keys its display registry on this name.
    const FString Hello = FString::Printf(
        TEXT("{\"type\":\"hello\",\"protocol\":%d,\"display\":\"%s\","
             "\"capabilities\":[\"rendered_file\",\"rendered_url\",\"playlist\",\"preload\"]}"),
        SLVS_ProtocolVersion, *DisplayName);
    SendLine(Hello);

    UE_LOG(LogSLVS, Log, TEXT("connected to %s:%d as %s"), *Host, Port, *DisplayName);
    DispatchConnected();
}

void USLVSDisplaySubsystem::Disconnect()
{
    if (Receiver.IsValid())
    {
        Receiver->Stop();
    }
    if (Thread)
    {
        Thread->WaitForCompletion();
        delete Thread;
        Thread = nullptr;
    }
    Receiver.Reset();

    FScopeLock Lock(&SocketGuard);
    if (Socket)
    {
        Socket->Close();
        if (ISocketSubsystem* SocketSubsystem = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM))
        {
            SocketSubsystem->DestroySocket(Socket);
        }
        Socket = nullptr;
    }
}

bool USLVSDisplaySubsystem::IsConnected() const
{
    FScopeLock Lock(&SocketGuard);
    return Socket != nullptr && Socket->GetConnectionState() == SCS_Connected;
}

// ------------------------------------------------------------------ sending

void USLVSDisplaySubsystem::SendLine(const FString& Line)
{
    FScopeLock Lock(&SocketGuard);
    if (!Socket)
    {
        return;
    }
    const FString Payload = Line + TEXT("\n");
    const FTCHARToUTF8 Converted(*Payload);
    int32 Sent = 0;
    Socket->Send(reinterpret_cast<const uint8*>(Converted.Get()), Converted.Length(), Sent);
}

void USLVSDisplaySubsystem::ReportState(const FString& AnnouncementId, const FString& State, const FString& Detail)
{
    FString Json;
    const TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Json);
    Writer->WriteObjectStart();
    Writer->WriteValue(TEXT("type"), TEXT("state"));
    Writer->WriteValue(TEXT("id"), AnnouncementId);
    Writer->WriteValue(TEXT("state"), State);
    if (!Detail.IsEmpty())
    {
        Writer->WriteValue(TEXT("detail"), Detail);
    }
    Writer->WriteObjectEnd();
    Writer->Close();
    SendLine(Json);
}

// ---------------------------------------------------------------- receiving

void USLVSDisplaySubsystem::HandleLine(const FString& Line)
{
    TSharedPtr<FJsonObject> Root;
    const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Line);
    if (!FJsonSerializer::Deserialize(Reader, Root) || !Root.IsValid())
    {
        UE_LOG(LogSLVS, Warning, TEXT("unparseable message: %s"), *Line);
        return;
    }

    const FString Type = Root->GetStringField(TEXT("type"));

    if (Type == TEXT("ping"))
    {
        SendLine(TEXT("{\"type\":\"pong\"}"));
        return;
    }

    if (Type == TEXT("hello"))
    {
        const int32 ServerProtocol = Root->GetIntegerField(TEXT("protocol"));
        if (ServerProtocol != SLVS_ProtocolVersion)
        {
            // Refusing loudly beats misinterpreting fields silently.
            UE_LOG(LogSLVS, Error,
                   TEXT("protocol mismatch: server speaks v%d, this client speaks v%d"),
                   ServerProtocol, SLVS_ProtocolVersion);
        }
        return;
    }

    if (Type == TEXT("cancel"))
    {
        const FString Id = Root->GetStringField(TEXT("id"));
        AsyncTask(ENamedThreads::GameThread, [this, Id]()
        {
            OnCancel.Broadcast(Id);
        });
        return;
    }

    if (Type != TEXT("announce") && Type != TEXT("preload"))
    {
        UE_LOG(LogSLVS, Verbose, TEXT("ignoring message type %s"), *Type);
        return;
    }

    FSLVSAnnouncement Announcement;
    Root->TryGetStringField(TEXT("announcement_id"), Announcement.AnnouncementId);
    Root->TryGetStringField(TEXT("input"), Announcement.InputText);
    Root->TryGetStringField(TEXT("gloss"), Announcement.Gloss);
    Root->TryGetStringField(TEXT("rendered_file"), Announcement.RenderedFile);
    Root->TryGetStringField(TEXT("rendered_url"), Announcement.RenderedUrl);
    Root->TryGetBoolField(TEXT("ready"), Announcement.bReady);

    double Duration = 0.0;
    if (Root->TryGetNumberField(TEXT("duration"), Duration))
    {
        Announcement.Duration = static_cast<float>(Duration);
    }
    double Offset = 0.0;
    if (Root->TryGetNumberField(TEXT("resume_offset"), Offset))
    {
        Announcement.ResumeOffset = static_cast<float>(Offset);
    }
    int32 ClipCount = 0;
    if (Root->TryGetNumberField(TEXT("clip_count"), ClipCount))
    {
        Announcement.ClipCount = ClipCount;
    }

    const TArray<TSharedPtr<FJsonValue>>* SequenceArray = nullptr;
    if (Root->TryGetArrayField(TEXT("sequence"), SequenceArray) && SequenceArray)
    {
        for (const TSharedPtr<FJsonValue>& Value : *SequenceArray)
        {
            Announcement.Sequence.Add(Value->AsString());
        }
    }

    const bool bPreload = (Type == TEXT("preload"));

    // A plain resend must not replay from the start. A resend carrying
    // resume_offset is different: the server is telling a display that just
    // rebooted to join the announcement already in progress.
    if (!bPreload && Announcement.ResumeOffset <= 0.f
        && SeenAnnouncements.Contains(Announcement.AnnouncementId))
    {
        UE_LOG(LogSLVS, Log, TEXT("already handled %s; not replaying"), *Announcement.AnnouncementId);
        SendLine(FString::Printf(TEXT("{\"type\":\"ack\",\"id\":\"%s\"}"), *Announcement.AnnouncementId));
        return;
    }
    if (!bPreload)
    {
        SeenAnnouncements.Add(Announcement.AnnouncementId);
    }

    SendLine(FString::Printf(TEXT("{\"type\":\"ack\",\"id\":\"%s\"}"), *Announcement.AnnouncementId));

    // Delegates touch Blueprint and UMediaPlayer; both must be on the game thread.
    AsyncTask(ENamedThreads::GameThread, [this, Announcement, bPreload]()
    {
        if (bPreload)
        {
            OnPreload.Broadcast(Announcement);
        }
        else
        {
            OnAnnouncement.Broadcast(Announcement);
        }
    });
}

void USLVSDisplaySubsystem::DispatchConnected()
{
    AsyncTask(ENamedThreads::GameThread, [this]() { OnConnected.Broadcast(); });
}

void USLVSDisplaySubsystem::DispatchDisconnected()
{
    AsyncTask(ENamedThreads::GameThread, [this]() { OnDisconnected.Broadcast(); });
}
