#include "UAPAgentRuntimeSubsystem.h"

#include "UnrealAgentPlayerRuntimeModule.h"
#include "AgentActivity.h"
#include "AgentInput.h"
#include "AgentWorldWidget.h"
#include "AgentLogCapture.h"
#include "AgentHelperDiscovery.h"
#include "AgentSampler.h"
#include "AgentMotionController.h"
#include "AgentUIReader.h"
#include "AgentWorld.h"
#include "UAPReachProbe.h"
#include "Engine/Engine.h"
#include "Engine/World.h"
#include "Engine/GameViewportClient.h"
#include "Containers/Ticker.h"
#include "Widgets/SWindow.h"
#include "HAL/IConsoleManager.h"
#include "JsonObjectConverter.h"
#include "Dom/JsonObject.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "UnrealClient.h"
#include "AgentRuntimeRCBootstrap.h"
#include "RemoteControlSettings.h"
#include "Misc/CommandLine.h"
#include "Misc/Parse.h"
#include "Misc/Paths.h"

namespace
{
    class FUAPStringOutputDevice : public FOutputDevice
    {
    public:
        FString Buffer;
        virtual void Serialize(const TCHAR* V, ELogVerbosity::Type, const FName&) override
        {
            Buffer += V;
        }
        virtual bool CanBeUsedOnAnyThread() const override { return true; }
    };
}

void UUAPAgentRuntimeSubsystem::Initialize(FSubsystemCollectionBase& Collection)
{
    Super::Initialize(Collection);
    InitializeRuntime();
}

void UUAPAgentRuntimeSubsystem::InitializeRuntime()
{
    if (LogCapture.IsValid())
    {
        return;   // already initialised
    }
    LogCapture = MakeShared<FAgentLogCapture>(4096);
    GLog->AddOutputDevice(LogCapture.Get());
    FAgentRuntimeRCBootstrap::Expose(this);

#if WITH_EDITOR
    // Per-instance RemoteControl port for standalone -game processes. The default
    // (30010) collides with the editor and with other instances; -UAPRCPort=N rebinds
    // the RC HTTP server to N. WebRemoteControl restarts the server on its
    // OnSettingChanged handler (active because -game from the editor binary is WITH_EDITOR).
    {
        int32 RCPort = 0;
        if (FParse::Value(FCommandLine::Get(), TEXT("UAPRCPort="), RCPort) && RCPort > 0)
        {
            URemoteControlSettings* RCSettings = GetMutableDefault<URemoteControlSettings>();
            if (RCSettings && RCSettings->RemoteControlHttpServerPort != (uint32)RCPort)
            {
                RCSettings->RemoteControlHttpServerPort = (uint32)RCPort;
                FProperty* Prop = URemoteControlSettings::StaticClass()->FindPropertyByName(TEXT("RemoteControlHttpServerPort"));
                FPropertyChangedEvent Evt(Prop);
                RCSettings->OnSettingChanged().Broadcast(RCSettings, Evt);
                UE_LOG(LogUAPRuntime, Log, TEXT("Agent RC HTTP port set to %d via -UAPRCPort."), RCPort);
            }
        }
    }
#endif

    UE_LOG(LogUAPRuntime, Log, TEXT("UAPAgentRuntimeSubsystem initialized."));
}

void UUAPAgentRuntimeSubsystem::Deinitialize()
{
    ShutdownRuntime();
    Super::Deinitialize();
}

void UUAPAgentRuntimeSubsystem::ShutdownRuntime()
{
    FAgentRuntimeRCBootstrap::Unexpose();
    if (LogCapture.IsValid())
    {
        GLog->RemoveOutputDevice(LogCapture.Get());
        LogCapture.Reset();
    }
    UE_LOG(LogUAPRuntime, Log, TEXT("UAPAgentRuntimeSubsystem deinitialized."));
}

FString UUAPAgentRuntimeSubsystem::GetPluginVersion() const
{
    return TEXT("0.0.1");
}

FString UUAPAgentRuntimeSubsystem::ExecuteConsoleCommand(FString Command, FString Client)
{
    UAP_ACTIVITY(TEXT("console"), Command);
    if (!Client.TrimStartAndEnd().IsEmpty()) { return FAgentWorld::ExecConsoleOnClient(Client, Command); }
    UWorld* World = FAgentWorld::GetActiveGameWorld();
    if (!World) { return TEXT("ERROR: No active game world"); }
    FUAPStringOutputDevice Ar;
    GEngine->Exec(World, *Command, Ar);
    return Ar.Buffer;
}

bool UUAPAgentRuntimeSubsystem::InjectKey(FString KeyName, bool bPressed, bool bRepeat, FString Client)
{
    UAP_ACTIVITY(TEXT("input key"), KeyName);
    FKey Key(*KeyName);
    if (!Key.IsValid())
    {
        UE_LOG(LogUAPRuntime, Warning, TEXT("InjectKey: unknown key '%s'"), *KeyName);
        return false;
    }
    return FAgentInput::OnClients(TEXT("InjectKey"), Client, [&]() { return FAgentInput::InjectKey(Key, bPressed, bRepeat); });
}

FString UUAPAgentRuntimeSubsystem::CloseGameWindow()
{
    UAP_ACTIVITY(TEXT("game close"), FString());
    auto Reply = [](bool bOk, const FString& Msg, const FString& Title)
    {
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        O->SetBoolField(TEXT("ok"), bOk);
        if (bOk)
        {
            O->SetBoolField(TEXT("scheduled"), true);
            O->SetStringField(TEXT("window_title"), Title);
        }
        else
        {
            O->SetStringField(TEXT("error"), Msg);
        }
        FString Out;
        TSharedRef<TJsonWriter<>> W = TJsonWriterFactory<>::Create(&Out);
        FJsonSerializer::Serialize(O, W);
        return Out;
    };

    if (GIsEditor)
    {
        return Reply(false, TEXT("this process is the editor (or has an editor attached): `game close` only closes a standalone -game client. Use `uap pie stop` for PIE."), FString());
    }
    UGameViewportClient* GV = FAgentWorld::GetActiveGameViewport();
    TSharedPtr<SWindow> Window = GV ? GV->GetWindow() : nullptr;
    if (!Window.IsValid())
    {
        return Reply(false, TEXT("no game viewport window to close (client not past engine init, or already closing)"), FString());
    }
    const FString Title = Window->GetTitle().ToString();
    // Next tick, on the game thread: the same RequestDestroyWindow a player's X reaches. Doing it
    // inside this RemoteControl call would tear the process down before the reply is written.
    TWeakPtr<SWindow> WeakWindow = Window;
    FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateLambda([WeakWindow](float)
    {
        if (TSharedPtr<SWindow> W = WeakWindow.Pin())
        {
            UE_LOG(LogUAPRuntime, Log, TEXT("game close: SWindow::RequestDestroyWindow on '%s'"), *W->GetTitle().ToString());
            W->RequestDestroyWindow();
        }
        return false;
    }), 0.1f);
    return Reply(true, FString(), Title);
}

FString UUAPAgentRuntimeSubsystem::ReachProbe(FString Hand, FString Target, FString OffsetCsv)
{
    UAP_ACTIVITY(TEXT("xr reach probe"), Target);
    return UAPReachProbeJson(FAgentWorld::GetActiveGameWorld(), Hand, Target, OffsetCsv);
}

FString UUAPAgentRuntimeSubsystem::ListClients()
{
    return FAgentWorld::DescribeClientsJson();
}

bool UUAPAgentRuntimeSubsystem::InjectMouseMove(float X, float Y, bool bAbsolute, FString Client)
{
    UAP_ACTIVITY(TEXT("input mousemove"), FString());
    return FAgentInput::OnClients(TEXT("InjectMouseMove"), Client, [&]() { return FAgentInput::InjectMouseMove(FVector2D(X, Y), bAbsolute); });
}

bool UUAPAgentRuntimeSubsystem::InjectMouseButton(EAgentMouseButton Button, bool bPressed, FString Client)
{
    UAP_ACTIVITY(TEXT("input mousebutton"), FString());
    return FAgentInput::OnClients(TEXT("InjectMouseButton"), Client, [&]() { return FAgentInput::InjectMouseButton(Button, bPressed); });
}

FString UUAPAgentRuntimeSubsystem::SetMousePosition(float X, float Y, FString Client)
{
    UAP_ACTIVITY(TEXT("input mousepos"), FString());
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentInput::SetMousePositionJson(X, Y); });
}

FString UUAPAgentRuntimeSubsystem::ClickMouse(EAgentMouseButton Button, FString X, FString Y, FString Client)
{
    UAP_ACTIVITY(TEXT("click"), FString::Printf(TEXT("%s,%s"), *X, *Y));
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentInput::ClickMouseJson(Button, X, Y); });
}

FString UUAPAgentRuntimeSubsystem::ClickWorldWidget(FString Label, FString Index, FString Action, FString Client)
{
    UAP_ACTIVITY(TEXT("click-world"), Label);
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentWorldWidget::ClickJson(Label, Index, Action); });
}

bool UUAPAgentRuntimeSubsystem::InjectAxis(FString AxisName, float Value, FString SlateUser, FString Client)
{
    UAP_ACTIVITY(TEXT("input axis"), AxisName);
    int32 User = INDEX_NONE;
    FString UserError;
    if (!FAgentInput::ResolveSlateUserParam(SlateUser, User, UserError))
    {
        // bool cannot carry a reason, so the reason goes to the log where `uap log since`
        // will find it. Silence here is what made the original defect unfileable.
        UE_LOG(LogUAPRuntime, Error, TEXT("InjectAxis: %s"), *UserError);
        return false;
    }
    return FAgentInput::OnClients(TEXT("InjectAxis"), Client, [&]() { return FAgentInput::InjectAxis(FName(*AxisName), Value, User); });
}

bool UUAPAgentRuntimeSubsystem::InjectGamepad(EAgentGamepadButton Button, bool bPressed, float AnalogValue, FString SlateUser, FString Client)
{
    UAP_ACTIVITY(TEXT("input gamepad"), FString());
    int32 User = INDEX_NONE;
    FString UserError;
    if (!FAgentInput::ResolveSlateUserParam(SlateUser, User, UserError))
    {
        UE_LOG(LogUAPRuntime, Error, TEXT("InjectGamepad: %s"), *UserError);
        return false;
    }
    return FAgentInput::OnClients(TEXT("InjectGamepad"), Client, [&]() { return FAgentInput::InjectGamepad(Button, bPressed, AnalogValue, User); });
}

bool UUAPAgentRuntimeSubsystem::InjectXRButton(EAgentXRHand Hand, FString ButtonKeyName, bool bPressed, FString Client)
{
    UAP_ACTIVITY(TEXT("input xr"), ButtonKeyName);
    FKey Key(*ButtonKeyName);
    if (!Key.IsValid())
    {
        UE_LOG(LogUAPRuntime, Warning, TEXT("InjectXRButton: unknown key '%s'"), *ButtonKeyName);
        return false;
    }
    // The key name already says which hand it belongs to; Hand used to be ignored, so a call
    // that named the other hand pressed a key the caller did not mean. Refuse the contradiction.
    if (FAgentMotionController::KeyContradictsHand(Hand, ButtonKeyName))
    {
        UE_LOG(LogUAPRuntime, Warning, TEXT("InjectXRButton: key '%s' belongs to the other hand (Hand=%s); nothing pressed"),
            *ButtonKeyName, Hand == EAgentXRHand::Left ? TEXT("Left") : TEXT("Right"));
        return false;
    }
    return FAgentInput::OnClients(TEXT("InjectXRButton"), Client, [&]() { return FAgentInput::InjectKey(Key, bPressed, false); });
}

// Thin forwarders: the validate-before-press ordering, the refusal messages and the recovery
// path all live in FAgentInput so the editor and runtime subsystems cannot drift apart.
FString UUAPAgentRuntimeSubsystem::HoldKey(FString KeyName, float Seconds, FString Client)
{
    UAP_ACTIVITY(TEXT("input hold"), KeyName);
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentInput::HoldKeyJson(KeyName, Seconds); });
}

FString UUAPAgentRuntimeSubsystem::HoldAxis(FString AxisKeyName, float Value, float Seconds, FString SlateUser, FString Client)
{
    UAP_ACTIVITY(TEXT("input axis-hold"), AxisKeyName);
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentInput::HoldAxisJson(AxisKeyName, Value, Seconds, SlateUser); });
}

FString UUAPAgentRuntimeSubsystem::PressKeySlate(FString KeyName, FString SlateUser, FString Client)
{
    UAP_ACTIVITY(TEXT("input key slate"), KeyName);
    return FAgentInput::SlateKeyForClientJson(Client, [&]() { return FAgentInput::PressKeySlateJson(KeyName, SlateUser); });
}

FString UUAPAgentRuntimeSubsystem::HoldKeySlate(FString KeyName, float Seconds, FString SlateUser, FString Client)
{
    UAP_ACTIVITY(TEXT("input hold slate"), KeyName);
    return FAgentInput::SlateKeyForClientJson(Client, [&]() { return FAgentInput::HoldKeySlateJson(KeyName, Seconds, SlateUser); });
}

FString UUAPAgentRuntimeSubsystem::ReleaseHeldInput(FString KeyName, FString Client)
{
    UAP_ACTIVITY(TEXT("input release"), KeyName);
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentInput::ReleaseHeldJson(KeyName); });
}

FString UUAPAgentRuntimeSubsystem::RunInputSequence(FString ScriptJson, FString StartAt, FString Client)
{
    UAP_ACTIVITY(TEXT("input sequence"), FString());
    return FAgentInput::ForEachClientJson(Client, [&]() { return FAgentInput::RunSequenceJson(ScriptJson, StartAt); });
}

FString UUAPAgentRuntimeSubsystem::GetInputSequenceLog(FString Client)
{
    return FAgentInput::ForEachClientJson(Client, []() { return FAgentInput::GetSequenceLogJson(); });
}

FString UUAPAgentRuntimeSubsystem::GetHeldInput(FString Client)
{
    // Several clients -> one envelope per client, so a caller can see which client holds what.
    return FAgentInput::ForEachClientJson(Client, []() { return FAgentInput::GetHeldJson(); });
}

FString UUAPAgentRuntimeSubsystem::StartPropertySample(FString ObjectPath, FString PropertyPath,
    float Seconds, int32 MaxSamples, FString SeriesName, FString Client)
{
    UAP_ACTIVITY(TEXT("sample start"), PropertyPath);
    return FAgentSampler::Start(ObjectPath, PropertyPath, Seconds, MaxSamples, SeriesName, Client);
}

FString UUAPAgentRuntimeSubsystem::ReadPropertySample(FString SeriesName)
{
    UAP_ACTIVITY(TEXT("sample read"), FString());
    return FAgentSampler::Read(SeriesName);
}

bool UUAPAgentRuntimeSubsystem::StopPropertySample(FString SeriesName)
{
    UAP_ACTIVITY(TEXT("sample stop"), FString());
    FAgentSampler::Stop(SeriesName);
    return true;
}

bool UUAPAgentRuntimeSubsystem::InjectXRControllerPose(EAgentXRHand Hand, FVector Position, FRotator Orientation, bool bTracked, FString Client)
{
    UAP_ACTIVITY(TEXT("input xr-pose"), FString());
    FUnrealAgentPlayerRuntimeModule* Rtm = FUnrealAgentPlayerRuntimeModule::Get();
    FAgentMotionController* MC = Rtm ? Rtm->GetMotionController() : nullptr;
    if (!MC) { return false; }
    FAgentControllerPose Pose;
    Pose.Position = Position;
    Pose.Orientation = Orientation;
    Pose.bTracked = bTracked;
    return MC->SetPose(Client, Hand, Pose);
}

bool UUAPAgentRuntimeSubsystem::ClearXRControllerOverride(EAgentXRHand Hand, FString Client)
{
    UAP_ACTIVITY(TEXT("input xr-clear"), FString());
    FUnrealAgentPlayerRuntimeModule* Rtm = FUnrealAgentPlayerRuntimeModule::Get();
    FAgentMotionController* MC = Rtm ? Rtm->GetMotionController() : nullptr;
    if (!MC) { return false; }
    return MC->ClearPose(Client, Hand);
}

FString UUAPAgentRuntimeSubsystem::ThrowXRController(EAgentXRHand Hand, FVector Velocity, int32 Frames, bool bWorldSpace, FString Client)
{
    UAP_ACTIVITY(TEXT("input xr-throw"), FString());
    FUnrealAgentPlayerRuntimeModule* Rtm = FUnrealAgentPlayerRuntimeModule::Get();
    FAgentMotionController* MC = Rtm ? Rtm->GetMotionController() : nullptr;
    if (!MC) { return TEXT("{\"ok\":false,\"status\":\"refused\",\"error\":\"agent motion controller not registered\"}"); }
    return MC->ThrowJson(Client, Hand, Velocity, Frames, bWorldSpace);
}

FString UUAPAgentRuntimeSubsystem::SetXRAimEmulation(bool bEnabled, FVector GripToAimLocation, FRotator GripToAimRotation, FString Client)
{
    UAP_ACTIVITY(TEXT("input xr-aim"), bEnabled ? TEXT("on") : TEXT("off"));
    FUnrealAgentPlayerRuntimeModule* Rtm = FUnrealAgentPlayerRuntimeModule::Get();
    FAgentMotionController* MC = Rtm ? Rtm->GetMotionController() : nullptr;
    if (!MC) { return TEXT("{\"ok\":false,\"error\":\"agent motion controller not registered\"}"); }
    return MC->SetAimEmulationJson(Client, bEnabled, GripToAimLocation, GripToAimRotation);
}

FString UUAPAgentRuntimeSubsystem::GetXRControllerState(FString Client)
{
    FUnrealAgentPlayerRuntimeModule* Rtm = FUnrealAgentPlayerRuntimeModule::Get();
    FAgentMotionController* MC = Rtm ? Rtm->GetMotionController() : nullptr;
    if (!MC) { return TEXT("{\"ok\":false,\"error\":\"agent motion controller not registered\"}"); }
    return MC->StateJson(Client);
}

FString UUAPAgentRuntimeSubsystem::DumpViewportUI(FString Client)
{
    UAP_ACTIVITY(TEXT("read-ui"), FString());
    return FAgentInput::ForEachClientJson(Client, []() { return FAgentUIReader::DumpViewportUI(); });
}

bool UUAPAgentRuntimeSubsystem::CaptureViewportWithUI(FString Filename, FString Client)
{
    UAP_ACTIVITY(TEXT("screenshot"), FPaths::GetCleanFilename(Filename));
    if (Filename.IsEmpty())
    {
        return false;
    }
    if (IConsoleVariable* CVar = IConsoleManager::Get().FindConsoleVariable(TEXT("t.IdleWhenNotForeground")))
    {
        CVar->Set(0, ECVF_SetByCode);
    }
    FScreenshotRequest::RequestScreenshot(Filename, /*bShowUI=*/true, /*bAddUniqueSuffix=*/false);
    return true;
}

int64 UUAPAgentRuntimeSubsystem::GetLogCursor() const
{
    return LogCapture.IsValid() ? LogCapture->GetCursor() : 0;
}

FString UUAPAgentRuntimeSubsystem::GetLogsSince(
    int64 AfterCursor, int32 MaxLines, FString CategoryFilter, EAgentLogVerbosity MinVerbosity) const
{
    UAP_ACTIVITY(TEXT("log"), CategoryFilter);
    if (!LogCapture.IsValid())
    {
        return TEXT(R"({"cursor":0,"lines":[]})");
    }
    TArray<FAgentLogEntry> Entries;
    int64 Cursor = AfterCursor;
    int64 Floor = 0;
    int64 HeadCursor = 0;
    FName CatName = CategoryFilter.IsEmpty() ? NAME_None : FName(*CategoryFilter);
    LogCapture->ReadSince(AfterCursor, MaxLines, CatName, MinVerbosity, Entries, Cursor, Floor, HeadCursor);

    TSharedRef<FJsonObject> Root = MakeShared<FJsonObject>();
    Root->SetNumberField(TEXT("cursor"), (double)Cursor);
    Root->SetNumberField(TEXT("floor"), (double)Floor);
    Root->SetNumberField(TEXT("head"), (double)HeadCursor);
    TArray<TSharedPtr<FJsonValue>> Arr;
    for (const FAgentLogEntry& E : Entries)
    {
        TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
        O->SetNumberField(TEXT("cursor"), (double)E.Cursor);
        O->SetNumberField(TEXT("timestamp"), E.TimestampSeconds);
        O->SetStringField(TEXT("category"), E.Category.ToString());
        O->SetStringField(TEXT("verbosity"), ToString(E.Verbosity));
        O->SetStringField(TEXT("message"), E.Message);
        Arr.Add(MakeShared<FJsonValueObject>(O));
    }
    Root->SetArrayField(TEXT("lines"), Arr);

    FString Out;
    TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Out);
    FJsonSerializer::Serialize(Root, Writer);
    return Out;
}

void UUAPAgentRuntimeSubsystem::RefreshHelperCache()
{
    FAgentHelperDiscovery::RescanAll(HelperCache);
}

TArray<FAgentHelperDescriptor> UUAPAgentRuntimeSubsystem::ListTestHelpers()
{
    UAP_ACTIVITY(TEXT("helpers"), FString());
    if (HelperCache.Num() == 0)
    {
        RefreshHelperCache();
    }
    return HelperCache;
}

FString UUAPAgentRuntimeSubsystem::ListTestHelpersJson()
{
    return FAgentHelperDiscovery::ToJson(ListTestHelpers());
}

FString UUAPAgentRuntimeSubsystem::CallTestHelper(FString Name, FString JsonArgs)
{
    UAP_ACTIVITY(TEXT("helper"), Name);
    UClass* Cls = nullptr;
    UFunction* Fn = FAgentHelperDiscovery::Resolve(Name, Cls);
    if (!Fn)
    {
        return TEXT(R"({"ok":false,"error":{"code":"HELPER_UNKNOWN","message":"helper not found"}})");
    }

    // Runtime: no PIE phase gating -- game is always "Playing" when this subsystem is live.
    // Still respect the Phase metadata to catch misuse (e.g. editor-only helpers called at runtime).
    // UFunction metadata is editor-only (WITH_EDITORONLY_DATA); this DeveloperTool module also
    // compiles into non-editor Development builds where the metadata API does not exist - there
    // is no metadata to read there, so default to "Any". Matches AgentHelperDiscovery.cpp guard.
#if WITH_EDITORONLY_DATA
    const FString Phase = Fn->HasMetaData(TEXT("Phase")) ? Fn->GetMetaData(TEXT("Phase")) : TEXT("Any");
#else
    const FString Phase = TEXT("Any");
#endif
    if (Phase == TEXT("NotPlaying"))
    {
        return FString::Printf(
            TEXT(R"({"ok":false,"error":{"code":"PIE_WRONG_PHASE","message":"helper requires NotPlaying phase; runtime game is always Playing"}})"));
    }

    UObject* Target = Cls->GetDefaultObject();
    if (!Target)
    {
        return TEXT(R"({"ok":false,"error":{"code":"HELPER_RAISED","message":"no default object"}})");
    }

    uint8* ParamBuffer = (uint8*)FMemory_Alloca(Fn->ParmsSize);
    FMemory::Memzero(ParamBuffer, Fn->ParmsSize);
    for (TFieldIterator<FProperty> It(Fn); It; ++It)
    {
        It->InitializeValue_InContainer(ParamBuffer);
    }

    TSharedPtr<FJsonObject> ArgsObj;
    TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(JsonArgs);
    if (!FJsonSerializer::Deserialize(Reader, ArgsObj) || !ArgsObj.IsValid())
    {
        ArgsObj = MakeShared<FJsonObject>();
    }

    for (TFieldIterator<FProperty> It(Fn); It; ++It)
    {
        if (It->HasAnyPropertyFlags(CPF_ReturnParm)) { continue; }
        const FString& FieldName = It->GetName();
        TSharedPtr<FJsonValue> Val = ArgsObj->TryGetField(FieldName);
        if (Val.IsValid())
        {
            FJsonObjectConverter::JsonValueToUProperty(Val, *It, It->ContainerPtrToValuePtr<void>(ParamBuffer));
        }
    }

    Target->ProcessEvent(Fn, ParamBuffer);

    FProperty* Ret = Fn->GetReturnProperty();
    FString OutJson = TEXT(R"({"ok":true,"result":null})");
    if (Ret)
    {
        TSharedPtr<FJsonValue> JV = FJsonObjectConverter::UPropertyToJsonValue(Ret, Ret->ContainerPtrToValuePtr<void>(ParamBuffer));
        TSharedRef<FJsonObject> Envelope = MakeShared<FJsonObject>();
        Envelope->SetBoolField(TEXT("ok"), true);
        Envelope->SetField(TEXT("result"), JV);
        FString Tmp;
        TSharedRef<TJsonWriter<>> W = TJsonWriterFactory<>::Create(&Tmp);
        FJsonSerializer::Serialize(Envelope, W);
        OutJson = Tmp;
    }

    for (TFieldIterator<FProperty> It(Fn); It; ++It)
    {
        It->DestroyValue_InContainer(ParamBuffer);
    }

    return OutJson;
}
