// SLVSDisplaySubsystem.h
//
// Connects to the Python announcement server, receives already-resolved
// sequences, and raises Blueprint events. It does no text processing and no
// filesystem searching: by the time a payload arrives here every clip has been
// resolved and validated on the Python side.
//
// Written against the UE 5.3 API. NOT COMPILED — see unreal/README.md.

#pragma once

#include "CoreMinimal.h"
#include "HAL/Runnable.h"
#include "Subsystems/GameInstanceSubsystem.h"
#include "SLVSDisplaySubsystem.generated.h"

class FSocket;
class FRunnableThread;

/** One announcement, already resolved by the backend. */
USTRUCT(BlueprintType)
struct SLVSDISPLAY_API FSLVSAnnouncement
{
    GENERATED_BODY()

    /** Stable id. Used to deduplicate a resend after a reconnect. */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    FString AnnouncementId;

    /** The original English text, for logging and operator displays. */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    FString InputText;

    /** ISL gloss, present only when the grammar pass ran. */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    FString Gloss;

    /**
     * The whole announcement as a single file. PREFER THIS. One media source
     * means there are no clip boundaries left for the player to mishandle.
     */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    FString RenderedFile;

    /** http URL for the same file, for a display on another machine. */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    FString RenderedUrl;

    /**
     * Individual clips, in order. Only use this if the rendered file is
     * unavailable: playing it as a playlist reintroduces the open-latency gap
     * between words that the backend exists to avoid.
     */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    TArray<FString> Sequence;

    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    int32 ClipCount = 0;

    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    float Duration = 0.f;

    /**
     * Seconds into the announcement to start at. Non-zero when this display
     * reconnected while the announcement was still running, so it can join in
     * progress rather than show a blank screen or restart from the beginning.
     */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    float ResumeOffset = 0.f;

    /** True when every token resolved. False means some words will be absent. */
    UPROPERTY(BlueprintReadOnly, Category = "SLVS")
    bool bReady = false;
};

DECLARE_DYNAMIC_MULTICAST_DELEGATE_OneParam(FSLVSOnAnnouncement, const FSLVSAnnouncement&, Announcement);
DECLARE_DYNAMIC_MULTICAST_DELEGATE_OneParam(FSLVSOnPreload, const FSLVSAnnouncement&, Announcement);
DECLARE_DYNAMIC_MULTICAST_DELEGATE_OneParam(FSLVSOnCancel, const FString&, AnnouncementId);
DECLARE_DYNAMIC_MULTICAST_DELEGATE(FSLVSOnConnected);
DECLARE_DYNAMIC_MULTICAST_DELEGATE(FSLVSOnDisconnected);

UCLASS()
class SLVSDISPLAY_API USLVSDisplaySubsystem : public UGameInstanceSubsystem
{
    GENERATED_BODY()

public:
    virtual void Initialize(FSubsystemCollectionBase& Collection) override;
    virtual void Deinitialize() override;

    /** Begin connecting. Retries on its own until Disconnect is called. */
    UFUNCTION(BlueprintCallable, Category = "SLVS")
    void Connect(const FString& Host, int32 Port, const FString& DisplayName);

    UFUNCTION(BlueprintCallable, Category = "SLVS")
    void Disconnect();

    UFUNCTION(BlueprintPure, Category = "SLVS")
    bool IsConnected() const;

    /**
     * Report playback progress back to the server. Call this for every state
     * change: the server queues the next announcement on "finished", so a
     * display that never reports will stall the queue for the whole station.
     *
     * State must be one of: loading, playing, finished, error, idle.
     */
    UFUNCTION(BlueprintCallable, Category = "SLVS")
    void ReportState(const FString& AnnouncementId, const FString& State, const FString& Detail);

    /** Play this now. */
    UPROPERTY(BlueprintAssignable, Category = "SLVS")
    FSLVSOnAnnouncement OnAnnouncement;

    /** Cache this; do not play it yet. */
    UPROPERTY(BlueprintAssignable, Category = "SLVS")
    FSLVSOnPreload OnPreload;

    UPROPERTY(BlueprintAssignable, Category = "SLVS")
    FSLVSOnCancel OnCancel;

    UPROPERTY(BlueprintAssignable, Category = "SLVS")
    FSLVSOnConnected OnConnected;

    UPROPERTY(BlueprintAssignable, Category = "SLVS")
    FSLVSOnDisconnected OnDisconnected;

private:
    friend class FSLVSReceiver;

    void HandleLine(const FString& Line);
    void SendLine(const FString& Line);
    void DispatchConnected();
    void DispatchDisconnected();

    FSocket* Socket = nullptr;
    FRunnableThread* Thread = nullptr;
    TUniquePtr<class FSLVSReceiver> Receiver;

    FString Host;
    int32 Port = 9099;
    FString DisplayName;

    /** Ids already handled, so a plain resend does not replay from zero. */
    TSet<FString> SeenAnnouncements;

    mutable FCriticalSection SocketGuard;
};
