#pragma once

#include "CoreMinimal.h"
#include "EditorSubsystem.h"
#include "UAPAgentTypes.h"
#include "UAPAgentSubsystem.generated.h"

UCLASS()
class UNREALAGENTPLAYER_API UUAPAgentSubsystem : public UEditorSubsystem
{
    GENERATED_BODY()

public:
    virtual void Initialize(FSubsystemCollectionBase& Collection) override;
    virtual void Deinitialize() override;

    UFUNCTION(BlueprintCallable, Category="Agent|Status")
    FString GetPluginVersion() const;

    UFUNCTION(BlueprintCallable, Category="Agent|Status")
    FString ExecuteConsoleCommand(FString Command, FString Client);

    // The RemoteControl HTTP port this editor's RC server actually bound. With two editors
    // open, the second auto-moves off the default 30010 to a free port; an agent CLI calls
    // this (over Python remote-exec, which is addressed per-editor) to learn the right port
    // to use for RemoteControl, instead of guessing 30010.
    UFUNCTION(BlueprintCallable, Category="Agent|Status")
    int32 GetRemoteControlPort() const;

    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    EAgentPIEPhase GetPIEPhase() const;

    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    double GetPIEElapsedSeconds() const;

    // Starts Play-In-Editor. Wraps ULevelEditorSubsystem::EditorRequestBeginPlay so agents
    // never touch the version-fragile raw engine API (the old PlayWorldEditorSubsystem path
    // does not exist on UE 5.7). Returns false if no editor world is available. PIE comes up
    // asynchronously -- poll IsInPIE() before reading game state or capturing a frame.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    bool StartPIE();

    // Starts PIE in a specific play mode. Mode: "flat" (default PIE window) or "vr"
    // (the editor's VR Preview, i.e. the HMD code path -- OpenXR input, IsHeadMountedDisplay
    // Enabled() branches). Returns a JSON status: {"ok":true,"mode":"vr"} or
    // {"ok":false,"error":"..."}; "vr" fails cleanly when no HMD is connected instead of
    // silently starting flat PIE and making an HMD-only bug look absent.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    FString StartPIEMode(FString Mode);

    // Sets the PIE multiplayer layout for the NEXT start: NetMode "standalone" (every client is its
    // own standalone game, so each signs in to Photon/EOS separately), "listen" (listen server +
    // clients) or "client" (in-process dedicated server + clients); Clients = PlayNumberOfClients
    // (1..16); bRunUnderOneProcess = the "Run Under One Process" checkbox. Writes ULevelEditorPlaySettings
    // IN MEMORY (no SaveConfig, so a test layout never reaches the ini) and
    // remembers Run Under One Process; RestorePIENet puts the layout back to Standalone / 1 client. Refused while PIE is live (the layout is read at start).
    // Returns {"ok":true,"net_mode":..,"clients":N,"one_process":bool,"previous":{...}} or {"ok":false,"error":..}.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    FString ConfigurePIENet(FString NetMode, int32 Clients, bool bRunUnderOneProcess);

    // Returns the editor's play layout to the baseline: Standalone, 1 client (Run Under One Process
    // as ConfigurePIENet found it), then SaveConfig. Runs whether or not ConfigurePIENet was called,
    // so a layout left behind any other way is normalised too. Idempotent: already at the baseline
    // it is a no-op ({"ok":true,"restored":false}). StopPIEEx calls it; so does `uap lease release`.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    FString RestorePIENet();

    // Stops Play-In-Editor. Cancels any QUEUED play-session request first, then requests end-play
    // if a play world exists. Returns false only if the editor is unusable. It cannot report that
    // PIE is GONE -- teardown happens on a later editor tick -- so poll IsPIEInProgress() to
    // confirm. Prefer StopPIEEx(), which says what it actually did.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    bool StopPIE();

    // StopPIE with the detail a caller needs to trust the result:
    // {"ok":true,"was_playing":bool,"cancelled_queued_start":bool,"in_progress":bool}.
    // `cancelled_queued_start` is the serialisation that matters: a PIE start is QUEUED, and a
    // stop arriving before the play world exists used to be a silent no-op that the queued start
    // then overrode. `in_progress` is true while PIE is live OR still queued -- keep polling
    // IsPIEInProgress() until it is false before treating the editor as free.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    FString StopPIEEx();

    // True while a PIE/game world is live. Wraps ULevelEditorSubsystem::IsInPlayInEditor;
    // use it to wait for StartPIE() to take effect.
    // NOT sufficient to confirm a STOP: it reads false while a start is queued but the play world
    // has not been created yet. Use IsPIEInProgress() for that.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    bool IsInPIE() const;

    // True while a play session is live OR queued (UEditorEngine::IsPlaySessionInProgress).
    // The authoritative "the editor is not free" signal, and the one to poll after a stop.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    bool IsPIEInProgress() const;

    // The PIE TRANSITION state, for the CLI's exec guard: "idle" | "starting" | "live" | "stopping".
    // "starting" = a start is queued OR PreBeginPIE has fired and PostPIEStarted has not;
    // "stopping" = an end-play is queued OR PrePIEEnded has fired and EndPIE has not. An editor
    // Python call (`uap exec`) that lands in either transition re-enters TaskGraph and crashes
    // the shared editor [17tm466kmjv], so `uap exec` refuses with PIE_TRANSITION_BUSY and retries.
    // Cheap, read-only, touches no world.
    UFUNCTION(BlueprintCallable, Category="Agent|PIE")
    FString GetPIETransitionState() const;

    UFUNCTION(BlueprintCallable, Category="Agent|Log")
    int64 GetLogCursor() const;

    UFUNCTION(BlueprintCallable, Category="Agent|Log")
    FString GetLogsSince(int64 AfterCursor, int32 MaxLines,
                         FString CategoryFilter, EAgentLogVerbosity MinVerbosity) const;

    // CLIENT (last parameter of every verb below that injects, holds, releases or reads UI):
    // which PIE client of a multi-client session the verb acts on. "" = the first game world (the
    // historical default, so an old caller is unchanged), "N" = PIE instance N, "all" = every
    // client. It is a string for the RemoteControl reason documented on SlateUser: an omitted
    // value arrives zero-initialised, and "" is the only value that survives that as "default".
    // In-engine only - it never raises, focuses or sends OS input to a window. [17tm466z4a6]
    // ListClients JSON: {"ok":true,"clients":[{client, world, net_mode, default, accepts_input, window_title, pawn}]}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString ListClients();

    // Remove ONE PIE client of a multi-client session (a late-join client added by
    // so.painttest.latejoin / Editor RequestLateJoin; the engine has no verb for it and closing any
    // PIE window ends the WHOLE session). Refuses the host (the lowest PIE instance) and a client
    // that does not exist. The teardown is DEFERRED to the next ticker pass, never run inside the
    // RemoteControl call: poll ListClients until the client is gone. [17tm4671m6q]
    // JSON: {"ok":bool,"scheduled":bool,"client":N,"remaining":[N...],"error":"..."}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString RemovePIEClient(int32 Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectKey(FString KeyName, bool bPressed, bool bRepeat, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectMouseMove(float X, float Y, bool bAbsolute, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectMouseButton(EAgentMouseButton Button, bool bPressed, FString Client);

    // The mouse position inside a CAPTURED viewport. Win32 SetCursorPos and
    // FSlateApplication::SetCursorPos are both inert while PIE holds the mouse, so these do not
    // move the pointer -- they stamp the position onto the injected pointer events, which is
    // what Slate actually routes by. Both return JSON with a read-back of every layer and with
    // the WIDGET FOUND UNDER THE POINT, because the failure this replaced was a click that
    // reported ok:true from the top-left corner. X/Y on ClickMouse are strings so that
    // "omitted" is distinguishable from 0,0. See AgentInput.h.
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString SetMousePosition(float X, float Y, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString ClickMouse(EAgentMouseButton Button, FString X, FString Y, FString Client);

    // Press a WORLD-SPACE widget (VR menu kiosk) with no headset: aims an own UWidgetInteractionComponent
    // at the control reading Label and sends the laser press/release. Action: click (default) | hover | list.
    // Index is a string so omitted != 0. See AgentWorldWidget.h. [17tm467hjmt]
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString ClickWorldWidget(FString Label, FString Index, FString Action, FString Client);

    // SlateUser: "" (or omitted) resolves the target Slate user automatically; "0"/"1"/... targets
    // one explicitly and REFUSES LOUDLY if Slate has no such user. It is a string because
    // RemoteControl zero-initialises the argument struct: an omitted int32 would arrive as 0,
    // a valid index, and would silently move every existing call onto the Slate route.
    // Why it exists at all: Slate DISCARDS an event whose user index does not match the
    // handler's owner (FAnalogCursor::IsRelevantInput -- engine AnalogCursor.cpp:192), with no
    // error, so a mis-stamped injection looks exactly like a broken feature.
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectAxis(FString AxisName, float Value, FString SlateUser, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectGamepad(EAgentGamepadButton Button, bool bPressed, float AnalogValue, FString SlateUser, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectXRButton(EAgentXRHand Hand, FString ButtonKeyName, bool bPressed, FString Client);

    // --- Sustained input ------------------------------------------------------------------
    // One injected event cannot drive sustained locomotion from outside the editor: the CLI
    // round-trip is ~1s, and a latched key is silently dropped by any FlushPressedKeys. These
    // re-assert the input every frame IN-ENGINE for Seconds, then release cleanly.
    //
    // All four return JSON so a refusal can say WHY. They validate fully BEFORE injecting, so
    // a refusal has zero side effects ("pressed":false is part of the contract), and they
    // unwind anything they pressed if a later step fails.

    // Press KeyName and hold it for Seconds (IE_Repeat every frame), then release.
    // {"ok":true,"key":..,"seconds":..,"pressed":true} | {"ok":false,"key":..,"error":..,"pressed":false}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString HoldKey(FString KeyName, float Seconds, FString Client);

    // Drive an analog axis FKey at Value every frame for Seconds, then recentre to 0. This is
    // the VR locomotion verb: thumbstick keys are axes, not buttons (e.g.
    // OculusTouch_Left_Thumbstick_Y). A single sample is not what the game sees -- a real
    // stick re-sends its value every frame.
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString HoldAxis(FString AxisKeyName, float Value, float Seconds, FString SlateUser, FString Client);

    // Release input, and the RECOVERY escape hatch. An empty KeyName releases every registry
    // entry AND flushes every key the engine still has down, so a key the registry lost track
    // of can always be cleared without restarting PIE. A named key is force-released whether
    // or not the registry knows about it.
    // {"ok":true,"released":N,"controllers_flushed":N,"flushed":bool}
    // {"ok":true,"key":..,"released":N,"was_held":bool,"forced":bool,"down_before":bool}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString ReleaseHeldInput(FString KeyName, FString Client);

    // SLATE KEY ROUTE [17tm467crcd]. InjectKey/HoldKey enter at UGameViewportClient::InputKey,
    // BELOW Slate, so an input pre-processor (IInputProcessor::HandleKeyDownEvent) and a focused
    // widget's NativeOnPreviewKeyDown / NativeOnKeyDown never see them. These enter at
    // FSlateApplication::ProcessKeyDownEvent / ProcessKeyUpEvent, where a real key does. SlateUser
    // as on InjectAxis ("" = resolve). REFUSED (nothing sent) when that user's focus is not inside
    // the target client's game viewport (it would land on an editor widget or a sibling client),
    // and for Client "all". Key events only, no character event (no text-box typing).
    // PressKeySlate = down + up in one call; HoldKeySlate = down, OS-cadence repeats, up after
    // Seconds -- in the hold registry, so GetHeldInput / ReleaseHeldInput cover it and the KeyUp
    // is sent on every exit including PIE ending.
    // {"ok":true,"key","action","route":"slate","user_index","handled","up_handled","focus","pressed":true}
    // {"ok":false,"key","error","pressed":false}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString PressKeySlate(FString KeyName, FString SlateUser, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString HoldKeySlate(FString KeyName, float Seconds, FString SlateUser, FString Client);

    // JSON: {"ok":true,"held":[{key, analog, value, remaining_seconds, down}]}. `down` is
    // engine ground truth; if it disagrees with the registry, use ReleaseHeldInput("").
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString GetHeldInput(FString Client);

    // Timed input script: the whole thing in ONE call, played in-engine against world time, so the
    // CLI round trip (0.2-0.6 s of jitter on HoldKey) cannot move a step [17tm466zqax].
    // ScriptJson {"steps":[{"kind":"hold"|"axis","key","value","start","end"}]} (seconds after 0);
    // StartAt "" = now, "+x" = x s after arrival, "x" = absolute world time. GetInputSequenceLog
    // answers when each step ACTUALLY fired (start_error_ms, frame), for measuring the playback.
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString RunInputSequence(FString ScriptJson, FString StartAt, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString GetInputSequenceLog(FString Client);

    // Release a Slate POINTER capture, which ReleaseHeldInput does not touch -- it is a
    // different thing from a held key. While a captor is held, every mouse event is routed to
    // the captor instead of hit-tested under the cursor, so UI clicks report handled and do
    // nothing; that is the state a click on a disabled widget used to leave behind
    // [17tm466g0jf]. Deliberately NOT folded into ReleaseHeldInput: the game viewport holds
    // this capture legitimately during normal play, so clearing it is an explicit recovery,
    // not something a routine input reset should do.
    // {"ok":true,"released":bool,"holder":str}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString ReleaseSlatePointerCapture();

    // PER CLIENT [17tm466zwx5]: the injected hands are kept per PIE client, so a pose reaches exactly
    // one pawn. Client "" = the default client (client 0), "N" = that PIE instance, "all" = every
    // client. Before this the pose was ONE global state and moved the hand on every PIE player.
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool InjectXRControllerPose(EAgentXRHand Hand, FVector Position, FRotator Orientation, bool bTracked, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    bool ClearXRControllerOverride(EAgentXRHand Hand, FString Client);

    // THROW [17tm467f25u]: move this client's injected controller at Velocity (cm/s) for Frames frames
    // IN-ENGINE and release the grip on the last motion frame, so the grab/release path computes a real
    // release velocity. See FAgentMotionController::ThrowJson. bWorldSpace: Velocity is world cm/s.
    // {"ok":true,"status":"started",...} or {"ok":false,"status":"refused","error":...}; the result
    // is read back from GetXRControllerState ("throws").
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString ThrowXRController(EAgentXRHand Hand, FVector Velocity, int32 Frames, bool bWorldSpace, FString Client);

    // Opt-in aim-pose emulation for the injected controllers (OFF by default). With it ON the
    // "<Hand>Aim" motion source answers GripToAim * grip instead of the grip pose itself, so a
    // laser / distance grab / "where does the player point" check sees the delta a real runtime
    // has (Quest: pitch -60, (7.35, 0, -6.73) cm). Location AND rotation zero = the Quest
    // default. Delta is for the RIGHT hand; the left uses its mirror. See AgentMotionController.h.
    // {"ok":true,"aim_emulation":bool,"delta_source":"quest_default"|"caller",...}
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString SetXRAimEmulation(bool bEnabled, FVector GripToAimLocation, FRotator GripToAimRotation, FString Client);

    // What the injected controllers answer right now: per hand active/tracked, the grip pose and
    // the aim pose this controller reports for "<Hand>Aim", plus the emulation state.
    UFUNCTION(BlueprintCallable, Category="Agent|Input")
    FString GetXRControllerState(FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Helpers")
    TArray<FAgentHelperDescriptor> ListTestHelpers();

    // Same list as ListTestHelpers, as a JSON string. Use THIS from an agent CLI: the
    // RemoteControl preset-call route serializes a returned struct with a property filter
    // that only admits the function's own out/return params, so every nested field of
    // FAgentHelperDescriptor is dropped and ListTestHelpers comes back as [{},{},...].
    // A JSON string return sidesteps the engine filter entirely (same shape as
    // DumpViewportUI / GetLogsSince / CallTestHelper).
    UFUNCTION(BlueprintCallable, Category="Agent|Helpers")
    FString ListTestHelpersJson();

    // --- Frame-rate sampling ---------------------------------------------------------------
    // Records a property once per frame in-engine, so an agent can measure sub-second behaviour
    // (judder, a 0.6s wind-up, a one-frame pop) that a ~1s exec round-trip cannot see.
    UFUNCTION(BlueprintCallable, Category="Agent|Sample")
    FString StartPropertySample(FString ObjectPath, FString PropertyPath, float Seconds, int32 MaxSamples, FString SeriesName, FString Client);

    UFUNCTION(BlueprintCallable, Category="Agent|Sample")
    FString ReadPropertySample(FString SeriesName);

    UFUNCTION(BlueprintCallable, Category="Agent|Sample")
    bool StopPropertySample(FString SeriesName);

    UFUNCTION(BlueprintCallable, Category="Agent|Helpers")
    FString CallTestHelper(FString Name, FString JsonArgs);

    UFUNCTION(BlueprintCallable, Category="Agent|Perf")
    FString GetStatGroupText(FString GroupName);

    // Reads the on-screen UMG layer of the running PIE game (visible text, screen
    // position, focus) as a JSON string, so an agent can read prompts/labels instead
    // of injecting input blind. Empty/`available:false` when not in PIE.
    UFUNCTION(BlueprintCallable, Category="Agent|UI")
    FString DumpViewportUI(FString Client);

    // Selects a CommonUI tab by its TabNameID on the live game's tab list (menus are
    // tab-driven). Returns false if no game-world CommonTabListWidgetBase is found or the
    // id doesn't exist. The #1 menu-navigation primitive an agent needs.
    UFUNCTION(BlueprintCallable, Category="Agent|UI")
    bool SelectTab(FString TabId);

    // Drives UI focus navigation through Slate (the path menus actually use -- distinct from
    // game input). Direction: up|down|left|right|accept|back. Returns whether Slate handled it.
    UFUNCTION(BlueprintCallable, Category="Agent|UI")
    bool NavigateUI(FString Direction);

    // Requests a screenshot of the composited game backbuffer INCLUDING the UMG/Slate
    // overlay (unlike HighResShot, which captures only the 3D scene). In PIE the PNG exists when
    // this returns; with no PIE it falls back to CaptureLevelViewport (also synchronous).
    // Filename should be an absolute path ending in .png. Returns false on failure.
    // Client: "" = the first PIE viewport (historical); "N" = that PIE instance's own viewport
    // (multi-client PIE). A client that does not exist, or "all", returns false, never another view.
    UFUNCTION(BlueprintCallable, Category="Agent|Capture")
    bool CaptureViewportWithUI(FString Filename, FString Client);

    // LEVEL EDITOR viewport (no PIE needed, no focus needed, no waiting for a frame). Draws the
    // pane itself and reads the pixels back, so the PNG exists when this returns. PoseJson is
    // optional: {"location":[x,y,z], "rotation":[pitch,yaw,roll] | "look_at":[x,y,z],
    // "fov":deg, "pane":""|"active"|"first-perspective"|<key>, "frames":N}. The pose is applied,
    // read back and captured on the SAME pane inside this one call. Returns JSON:
    // {ok, path, width, height, pane, pane_is_active, pane_is_unreal_editor_subsystem_pane, panes[],
    //  location, rotation_pitch_yaw_roll, fov, pose_applied, warning?} or {ok:false, error}.
    UFUNCTION(BlueprintCallable, Category="Agent|Capture")
    FString CaptureLevelViewport(FString Filename, FString PoseJson);

    // Sets (when PoseJson has location/rotation/look_at/fov) and always reads back the level
    // viewport pose, on the pane the capture would use. Same PoseJson + result as above.
    UFUNCTION(BlueprintCallable, Category="Agent|Capture")
    FString LevelViewportPose(FString PoseJson);

    // --- Python remote-exec hygiene --------------------------------------------------------
    // Drops every global in the Python remote-exec interpreter that could root a UObject.
    //
    // WHY IT EXISTS: the interpreter keeps ONE globals dict for the whole editor session
    // (FPythonScriptPlugin::PyConsoleGlobalDict -- every RunString shares it), so a
    // `w = unreal...get_editor_world()` left behind by one `uap exec` is still rooted by
    // FPyReferenceCollector when a LATER call loads a different level. The editor then dies on
    // "Fatal error: ... World Memory Leaks: 1 leaks objects and packages". It is not an
    // exception Python can catch, and the editor is shared with other agents.
    //
    // WHAT IT KEEPS: names starting with '_', scalars (bool/int/float/str/bytes/None),
    // callables (functions, classes, builtins) and modules -- none of those can hold a UObject
    // reference. Everything else is popped, which covers unreal.Object wrappers, unreal structs,
    // and the lists/dicts/tuples that hide them.
    //
    // This runs automatically from FEditorDelegates::OnMapLoad; it is also a verb so an agent
    // can sweep on demand before driving a level change itself.
    // {"ok":true,"cleared":["w","pawn"],"count":2} | {"ok":false,"error":"..."}
    UFUNCTION(BlueprintCallable, Category="Agent|Python")
    FString ClearRemoteExecGlobals();

private:
    // Bound to FEditorDelegates::OnMapLoad, which UnrealEd broadcasts from
    // FEditorFileUtils::LoadMap BEFORE anything is torn down. Deliberately does NOT touch the
    // FCanLoadMap out-param: the level change the agent asked for still happens. See
    // ClearRemoteExecGlobals.
    void OnPreMapLoad(const FString& Filename, struct FCanLoadMap& OutCanLoadMap);

    void OnPreBeginPIE(bool bSimulating);
    void OnPostPIEStarted(bool bSimulating);
    void OnPrePIEEnded(bool bSimulating);
    void OnEndPIE(bool bSimulating);
    void OnPausePIE(bool bSimulating);
    void OnResumePIE(bool bSimulating);
    void OnCancelPIE();

    // bThrottleCPUWhenNotForeground handling; see SuppressBackgroundThrottle.
    void SuppressBackgroundThrottle(bool bSuppress);
    bool bThrottleSuppressed = false;
    bool bPriorThrottleSetting = true;

    EAgentPIEPhase CurrentPhase = EAgentPIEPhase::NotPlaying;
    // True from PreBeginPIE until PostPIEStarted / EndPIE / CancelPIE (see GetPIETransitionState).
    bool bPIEStarting = false;
    double PIEStartTimeSeconds = 0.0;

    FDelegateHandle HPreBeginPIE;
    FDelegateHandle HPostPIEStarted;
    FDelegateHandle HPrePIEEnded;
    FDelegateHandle HEndPIE;
    FDelegateHandle HPausePIE;
    FDelegateHandle HResumePIE;
    FDelegateHandle HCancelPIE;
    FDelegateHandle HPreMapLoad;

    TSharedPtr<class FAgentLogCapture> LogCapture;

    TArray<FAgentHelperDescriptor> HelperCache;
    void RefreshHelperCache();

    // Shared by RestorePIENet and StopPIEEx (a stop restores the layout in the same call).
    TSharedRef<class FJsonObject> RestorePIENetObject();

    // What ConfigurePIENet replaced, for RestorePIENet.
    bool bHasSavedPIENet = false;
    int32 SavedPIENetMode = 0;
    int32 SavedPIEClients = 1;
    bool bSavedPIEOneProcess = true;
};
