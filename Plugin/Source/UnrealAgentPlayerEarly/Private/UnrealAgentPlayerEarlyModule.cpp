#include "CoreMinimal.h"
#include "Modules/ModuleManager.h"
#include "Misc/CommandLine.h"
#include "Misc/ConfigCacheIni.h"
#include "Misc/Parse.h"

DEFINE_LOG_CATEGORY_STATIC(LogUAPEarly, Log, All);

// Writes -UAPRCPort=N into the Remote Control settings config before the settings object
// loads and before WebRemoteControl reads the port in its StartupModule. Applies in every
// build that carries this module (editor, -game, packaged Development); Shipping excludes it.
class FUnrealAgentPlayerEarlyModule : public IModuleInterface
{
public:
    virtual void StartupModule() override
    {
        int32 RCPort = 0;
        if (!FParse::Value(FCommandLine::Get(), TEXT("UAPRCPort="), RCPort) || RCPort <= 0 || RCPort > 65535)
        {
            return;
        }
        FString RCIni;
        FConfigCacheIni::LoadGlobalIniFile(RCIni, TEXT("RemoteControl"));
        GConfig->SetInt(TEXT("/Script/RemoteControlCommon.RemoteControlSettings"),
            TEXT("RemoteControlHttpServerPort"), RCPort, RCIni);
        UE_LOG(LogUAPEarly, Log, TEXT("Remote Control HTTP port preset to %d via -UAPRCPort."), RCPort);
    }
};

IMPLEMENT_MODULE(FUnrealAgentPlayerEarlyModule, UnrealAgentPlayerEarly)
