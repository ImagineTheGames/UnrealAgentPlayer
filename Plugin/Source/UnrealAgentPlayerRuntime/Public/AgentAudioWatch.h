#pragma once
#include "CoreMinimal.h"

struct FUAPAudioStart
{
    int64 Cursor = 0;
    double TimeSeconds = 0.0;
    FString Sound;
    FString Owner;
    FVector Location = FVector::ZeroVector;
    float Volume = 1.f;
    float Pitch = 1.f;
    bool bUI = false;
    uint32 DeviceId = 0;
};

/** Ring buffer of sound starts, fed by a per-frame diff of every audio device's active sounds. */
class UNREALAGENTPLAYERRUNTIME_API FUAPAudioWatch
{
public:
    static void Start();
    static void Shutdown();

    static int64 GetCursor();
    // Entries with Cursor > AfterCursor matching Filter (substring of sound path or owner, case-insensitive).
    static void ReadSince(int64 AfterCursor, const FString& Filter, int32 MaxEntries,
                          TArray<FUAPAudioStart>& Out, int64& OutCursor, int64& OutOldest);

    // Record one start (called by the per-frame poll).
    static void Record(FUAPAudioStart&& Entry);
};
