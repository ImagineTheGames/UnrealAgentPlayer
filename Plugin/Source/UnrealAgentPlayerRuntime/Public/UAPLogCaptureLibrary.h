#pragma once
#include "CoreMinimal.h"
#include "Kismet/BlueprintFunctionLibrary.h"
#include "UAPLogCaptureLibrary.generated.h"

/**
 * Makes one log category's Verbose records readable through `uap log` [17tm466g07n]. The engine drops
 * a Verbose line inside UE_LOG while the category sits at Log, and the ring drops Verbose by default,
 * so both have to change together. Nothing is changed for categories that were not asked for.
 * Called through Remote Control on the CDO: /Script/UnrealAgentPlayerRuntime.Default__UAPLogCaptureLibrary.
 */
UCLASS()
class UNREALAGENTPLAYERRUNTIME_API UUAPLogCaptureLibrary : public UBlueprintFunctionLibrary
{
    GENERATED_BODY()
public:
    /**
     * bEnable true: raise Category to Verbose (VeryVerbose if bVeryVerbose) and keep its records in
     * the ring. false: return Category to its default verbosity and stop keeping them. Lasts until the
     * process exits. JSON {ok, category, capture, verbosity} or {ok:false, error}.
     */
    UFUNCTION(BlueprintCallable, Category="Agent|Log")
    static FString SetVerboseCapture(const FString& Category, bool bEnable, bool bVeryVerbose);
};
