#include "AgentAudioWatch.h"

#include "ActiveSound.h"
#include "AudioDevice.h"
#include "AudioDeviceManager.h"
#include "AudioThread.h"
#include "Containers/Ticker.h"
#include "Engine/Engine.h"
#include "HAL/PlatformTime.h"
#include "Misc/ScopeLock.h"
#include "Sound/SoundBase.h"

namespace
{
    constexpr int32 GAudioRingCapacity = 4096;

    FCriticalSection GAudioLock;
    TArray<FUAPAudioStart> GRing;       // chronological, capped at GAudioRingCapacity
    int64 GNextCursor = 1;
    // PlayOrders alive at the previous poll, per device. A PlayOrder is a process-wide counter, so
    // "alive now and not alive last poll" is exactly "started since last poll". The core ticker runs
    // before the world (and so the device) update of a frame, so a sound added during frame N is
    // still in the list when this runs at the top of frame N+1: even a one-frame cue is seen once.
    TMap<uint32, TSet<uint32>> GAlive;
    FTSTicker::FDelegateHandle GTicker;

    void PollDevice(Audio::FDeviceId Id, const FAudioDevice* Device)
    {
        if (!Device) { return; }
        TSet<uint32> Now;
        TSet<uint32>& Prev = GAlive.FindOrAdd((uint32)Id);
        for (const FActiveSound* AS : Device->GetActiveSounds())
        {
            if (!AS) { continue; }
            const uint32 Order = AS->GetPlayOrder();
            Now.Add(Order);
            if (Prev.Contains(Order)) { continue; }
            FUAPAudioStart E;
            E.TimeSeconds = FPlatformTime::Seconds();
            E.Sound = AS->GetSound() ? AS->GetSound()->GetPathName() : FString(TEXT("(none)"));
            E.Owner = AS->GetOwnerName();
            E.Location = AS->Transform.GetLocation();
            E.Volume = AS->VolumeMultiplier;
            E.Pitch = AS->GetPitch();
            E.bUI = AS->bIsUISound;
            E.DeviceId = (uint32)Id;
            FUAPAudioWatch::Record(MoveTemp(E));
        }
        Prev = MoveTemp(Now);
    }

    void PollAll()
    {
        if (!GEngine || !GEngine->GetAudioDeviceManager()) { return; }
        // The active-sound list belongs to the audio thread when one runs; the command runs
        // inline when it does not (the editor default).
        FAudioThread::RunCommandOnAudioThread([]()
        {
            if (!GEngine) { return; }
            const FAudioDeviceManager* Mgr = GEngine->GetAudioDeviceManager();
            if (!Mgr) { return; }
            Mgr->IterateOverAllDevices([](Audio::FDeviceId Id, const FAudioDevice* Dev) { PollDevice(Id, Dev); });
        });
    }
}

void FUAPAudioWatch::Start()
{
    if (GTicker.IsValid()) { return; }
    GTicker = FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateLambda([](float)
    {
        PollAll();
        return true;
    }));
}

void FUAPAudioWatch::Shutdown()
{
    if (GTicker.IsValid())
    {
        FTSTicker::GetCoreTicker().RemoveTicker(GTicker);
        GTicker.Reset();
    }
    FScopeLock Guard(&GAudioLock);
    GRing.Reset();
    GAlive.Reset();
}

void FUAPAudioWatch::Record(FUAPAudioStart&& Entry)
{
    FScopeLock Guard(&GAudioLock);
    Entry.Cursor = GNextCursor++;
    GRing.Add(MoveTemp(Entry));
    if (GRing.Num() > GAudioRingCapacity)
    {
        GRing.RemoveAt(0, GRing.Num() - GAudioRingCapacity, EAllowShrinking::No);
    }
}

int64 FUAPAudioWatch::GetCursor()
{
    FScopeLock Guard(&GAudioLock);
    return GNextCursor - 1;
}

void FUAPAudioWatch::ReadSince(int64 AfterCursor, const FString& Filter, int32 MaxEntries,
                               TArray<FUAPAudioStart>& Out, int64& OutCursor, int64& OutOldest)
{
    FScopeLock Guard(&GAudioLock);
    OutCursor = GNextCursor - 1;
    OutOldest = GRing.Num() > 0 ? GRing[0].Cursor : GNextCursor;
    const int32 Cap = MaxEntries > 0 ? MaxEntries : GAudioRingCapacity;
    for (const FUAPAudioStart& E : GRing)
    {
        if (E.Cursor <= AfterCursor) { continue; }
        if (!Filter.IsEmpty() && !E.Sound.Contains(Filter, ESearchCase::IgnoreCase)
            && !E.Owner.Contains(Filter, ESearchCase::IgnoreCase)) { continue; }
        Out.Add(E);
        if (Out.Num() >= Cap) { break; }
    }
}
