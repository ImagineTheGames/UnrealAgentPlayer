#pragma once
#include "CoreMinimal.h"
#include "Kismet/BlueprintFunctionLibrary.h"
#include "UAPAudioWatchLibrary.generated.h"

/**
 * Answers "did that one-shot sound play?" [17tm46749xn]. The engine logs nothing when a sound
 * starts and an active-sound dump polled over the CLI misses a sub-second cue, so the plugin keeps
 * its own ring of every sound it saw START: a core ticker (FUAPAudioWatch, started with the module)
 * diffs each audio device's active-sound list once per frame and records the new entries.
 * Called through Remote Control on the CDO: /Script/UnrealAgentPlayerRuntime.Default__UAPAudioWatchLibrary.
 */
UCLASS()
class UNREALAGENTPLAYERRUNTIME_API UUAPAudioWatchLibrary : public UBlueprintFunctionLibrary
{
    GENERATED_BODY()
public:
    /** JSON {ok, cursor}: the cursor of the newest recorded start (0 = none yet). Take one BEFORE the action under test. */
    UFUNCTION(BlueprintCallable, Category="Agent|Audio")
    static FString AudioCursor();

    /**
     * JSON {ok, cursor, oldest_cursor, dropped, count, sounds:[{cursor, t, sound, owner, location, volume, pitch, ui, device}]}
     * of every sound started AFTER AfterCursor whose sound path or owner contains NameFilter
     * (case-insensitive, "" = all), oldest first, at most MaxEntries. dropped = true when the ring
     * no longer holds the whole window (the answer is then a floor).
     */
    UFUNCTION(BlueprintCallable, Category="Agent|Audio")
    static FString AudioStartedSince(int64 AfterCursor, FString NameFilter, int32 MaxEntries);
};
