using UnrealBuildTool;

// Tiny module loaded at PostConfigInit, before WebRemoteControl (Default phase) reads its
// port. Honours -UAPRCPort=N in packaged Development clients, where the runtime module
// (PostEngineInit) is too late and WebRemoteControl does not watch settings changes.
public class UnrealAgentPlayerEarly : ModuleRules
{
    public UnrealAgentPlayerEarly(ReadOnlyTargetRules Target) : base(Target)
    {
        PCHUsage = ModuleRules.PCHUsageMode.UseExplicitOrSharedPCHs;
        bUseUnity = false;
        PrivateDependencyModuleNames.AddRange(new[] { "Core" });
    }
}
