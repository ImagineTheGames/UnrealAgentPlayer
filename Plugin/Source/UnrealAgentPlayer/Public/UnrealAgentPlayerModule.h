#pragma once

#include "CoreMinimal.h"
#include "Modules/ModuleManager.h"

DECLARE_LOG_CATEGORY_EXTERN(LogUAP, Log, All);

class FUnrealAgentPlayerModule : public IModuleInterface
{
public:
    virtual void StartupModule() override;
    virtual void ShutdownModule() override;

private:
    /** Runs on the game thread inside Slate's nested modal loop, the only agent code that can. */
    void OnModalLoopTick(float DeltaTime);

    FDelegateHandle ModalTickHandle;
    TWeakPtr<class SWindow> LoggedModal;
};
