#include "UAPInputActionLibrary.h"

#include "AgentInput.h"
#include "AgentWorld.h"
#include "EnhancedInputSubsystems.h"
#include "InputAction.h"
#include "InputActionValue.h"
#include "Engine/LocalPlayer.h"
#include "Engine/World.h"
#include "GameFramework/PlayerController.h"
#include "Misc/PackageName.h"
#include "Containers/Ticker.h"
#include "HAL/PlatformTime.h"
#include "UnrealAgentPlayerRuntimeModule.h"

namespace
{
    FString UAPInputActionLibraryJson(bool bOk, const FString& Action, float Value, const FString& Error)
    {
        return FString::Printf(TEXT("{\"ok\":%s,\"action\":\"%s\",\"value\":%g,\"error\":\"%s\"}"),
            bOk ? TEXT("true") : TEXT("false"), *Action.ReplaceCharWithEscapedChar(), Value, *Error.ReplaceCharWithEscapedChar());
    }
}

namespace
{
    // One injection through the same client scope the one-shot verb uses. Failure text in OutFailure.
    bool UAPInjectActionOnce(const UInputAction* Action, float Value, const FString& Client, FString& OutFailure)
    {
        const bool bOk = FAgentInput::OnClients(TEXT("InjectInputAction"), Client, [&]() -> bool
        {
            UWorld* World = FAgentWorld::GetActiveGameWorld();
            APlayerController* PC = World ? World->GetFirstPlayerController() : nullptr;
            ULocalPlayer* LP = PC ? PC->GetLocalPlayer() : nullptr;
            UEnhancedInputLocalPlayerSubsystem* Sub = LP ? LP->GetSubsystem<UEnhancedInputLocalPlayerSubsystem>() : nullptr;
            if (!Sub)
            {
                OutFailure = TEXT("no EnhancedInputLocalPlayerSubsystem on the first local player (no live PIE?)");
                return false;
            }
            const FInputActionValue V = Action->ValueType == EInputActionValueType::Boolean
                ? FInputActionValue(Value > 0.5f) : FInputActionValue(Value);
            Sub->InjectInputForAction(Action, V, {}, {});
            return true;
        });
        if (!bOk && OutFailure.IsEmpty()) { OutFailure = TEXT("client selector refused or no live game world"); }
        return bOk;
    }

    const UInputAction* UAPLoadAction(const FString& ActionPath, FString& OutPath)
    {
        OutPath = ActionPath;
        if (!OutPath.Contains(TEXT(".")))
        {
            OutPath += TEXT(".") + FPackageName::GetShortName(ActionPath);
        }
        return LoadObject<UInputAction>(nullptr, *OutPath);
    }

    struct FUAPActionHold
    {
        TWeakObjectPtr<const UInputAction> Action;
        FString Client;
        float Value = 0.f;
        double EndRealTime = 0.0;
        FTSTicker::FDelegateHandle Handle;
    };
    TMap<FString, TSharedPtr<FUAPActionHold>> GActionHolds;   // key = action path + "|" + client

    // Drop the hold, remove its ticker and re-centre the action (same as HoldAxis does for keys).
    void UAPEndActionHold(const FString& Key)
    {
        TSharedPtr<FUAPActionHold> Hold;
        if (!GActionHolds.RemoveAndCopyValue(Key, Hold) || !Hold.IsValid()) { return; }
        FTSTicker::GetCoreTicker().RemoveTicker(Hold->Handle);
        if (const UInputAction* A = Hold->Action.Get())
        {
            FString Ignored;
            UAPInjectActionOnce(A, 0.f, Hold->Client, Ignored);
        }
    }
}

FString UUAPInputActionLibrary::InjectInputAction(FString ActionPath, float Value, FString Client)
{
    FString Path;
    const UInputAction* Action = UAPLoadAction(ActionPath, Path);
    if (!Action)
    {
        UE_LOG(LogUAPRuntime, Error, TEXT("InjectInputAction: no UInputAction at '%s'"), *Path);
        return UAPInputActionLibraryJson(false, ActionPath, Value, FString::Printf(TEXT("no UInputAction at %s"), *Path));
    }

    FString Failure;
    const bool bOk = UAPInjectActionOnce(Action, Value, Client, Failure);
    return UAPInputActionLibraryJson(bOk, Action->GetPathName(), Value, Failure);
}

FString UUAPInputActionLibrary::HoldInputAction(FString ActionPath, float Value, float Seconds, FString Client)
{
    FString Path;
    const UInputAction* Action = UAPLoadAction(ActionPath, Path);
    if (!Action)
    {
        UE_LOG(LogUAPRuntime, Error, TEXT("HoldInputAction: no UInputAction at '%s'"), *Path);
        return UAPInputActionLibraryJson(false, ActionPath, Value, FString::Printf(TEXT("no UInputAction at %s"), *Path));
    }
    if (Seconds <= 0.f || Seconds > 120.f)
    {
        return UAPInputActionLibraryJson(false, Action->GetPathName(), Value, TEXT("seconds must be in (0, 120]"));
    }

    // First injection validates client + world BEFORE a ticker exists: a refused call has no side effects.
    FString Failure;
    if (!UAPInjectActionOnce(Action, Value, Client, Failure))
    {
        return UAPInputActionLibraryJson(false, Action->GetPathName(), Value, Failure);
    }

    const FString Key = Action->GetPathName() + TEXT("|") + Client;
    UAPEndActionHold(Key);   // a second hold on the same action + client replaces the first

    TSharedPtr<FUAPActionHold> Hold = MakeShared<FUAPActionHold>();
    Hold->Action = Action;
    Hold->Client = Client;
    Hold->Value = Value;
    Hold->EndRealTime = FPlatformTime::Seconds() + Seconds;
    Hold->Handle = FTSTicker::GetCoreTicker().AddTicker(
        FTickerDelegate::CreateLambda([Key](float) -> bool
        {
            TSharedPtr<FUAPActionHold>* Found = GActionHolds.Find(Key);
            if (!Found || !Found->IsValid()) { return false; }
            FUAPActionHold& H = **Found;
            const UInputAction* A = H.Action.Get();
            FString Err;
            if (!A || FPlatformTime::Seconds() >= H.EndRealTime || !UAPInjectActionOnce(A, H.Value, H.Client, Err))
            {
                UAPEndActionHold(Key);   // removes this ticker and re-centres
                return false;
            }
            return true;
        }), 0.f);
    GActionHolds.Add(Key, Hold);

    FString Out = UAPInputActionLibraryJson(true, Action->GetPathName(), Value, FString());
    Out.RemoveFromEnd(TEXT("}"));
    Out += FString::Printf(TEXT(",\"seconds\":%g,\"held\":true}"), Seconds);
    return Out;
}
