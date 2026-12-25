# Known issues (UE 5.7 / 5.8)

Field findings from driving agent tests on UE 5.7 and 5.8. Each entry has a concrete repro and a
status. "Fixed" means corrected in this repo; "Open" means it still needs a code change.
Entries written against 5.7 were re-verified on 5.8 unless noted.

## What works well

`uap status`, `uap exec`, `uap rc`, and the Remote Control bridge are reliable. `uap exec`
is a dependable Python channel into the live editor and is the recommended escape hatch --
on 5.7 it also sidesteps a broken UE multicast remote-exec node.

## 1. Documented PIE start/stop API does not exist on 5.7 -- FIXED (docs)

Older guidance used:

```python
unreal.get_editor_subsystem(unreal.PlayWorldEditorSubsystem).play_in_viewport()
unreal.get_editor_subsystem(unreal.PlayWorldEditorSubsystem).request_stop_play_in_editor()
```

On 5.7 this throws `AttributeError: module 'unreal' has no attribute 'PlayWorldEditorSubsystem'`.
Verified live: `hasattr(unreal, 'PlayWorldEditorSubsystem')` is `False`. The correct 5.7 calls
are on `LevelEditorSubsystem`:

```python
les = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
les.editor_request_begin_play()
les.editor_request_end_play()
les.is_in_play_in_editor()   # poll this to know PIE is actually up
les.editor_play_simulate()   # simulate mode
```

Verified live on 5.7: all four exist (`True`). Fixed in `agent-testing/agentplayertest.md`.
The real fix is #2 (don't make agents touch the raw subsystem at all).

## 2. No agent-facing PIE start/stop in the plugin -- FIXED

Was: the plugin only OBSERVED PIE over RC (`GetPIEPhase`, `GetPIEElapsedSeconds`); no
`StartPIE`/`StopPIE`, so the agent had to use the version-fragile raw engine API for the
single most error-prone step -- exactly where the docs were wrong (#1).

Fixed: added `StartPIE` / `StopPIE` / `IsInPIE` UFUNCTIONs on `UUAPAgentSubsystem`, wrapping
`ULevelEditorSubsystem::EditorRequestBeginPlay` / `EditorRequestEndPlay` / `IsInPlayInEditor`
(the version detail now lives in one C++ place). Exposed automatically via the preset, and
surfaced as `uap pie start` / `uap pie wait <seconds>` / `uap pie stop`. Verified live on UE
5.7: `is_in_pie False -> start_pie True -> is_in_pie True -> stop_pie True`.

## 3. A test can PASS with zero screenshot (false positive) -- FIXED

Was: nothing enforced that a screenshot was captured, so `uap report finish pass` succeeded
with no screenshot attached -- a false positive.

Fixed: `uap report start --require-screenshot` sets a per-report flag (persisted, survives the
cross-process start/finish split). `report finish pass` then auto-downgrades to `fail` and adds
an AUTO-FAIL note when no real screenshot is attached; `finish` emits `verdict` + `downgraded`
so the agent sees it. The gate only fires when the run opted into requiring visual proof.

## 4. `uap screenshot` silently "succeeds" with no file -- FIXED

Was: `uap screenshot` called without a rendered game frame returned `{ok:true, exists:false}`
and wrote nothing, with no reason -- it read exactly like a transient.

Fixed: after the ~8s poll, a missing file is now a hard `ok:false` with a concrete reason
("screenshot not written: CaptureViewportWithUI renders on the next game frame, but an idle
editor viewport never renders one. Requires active PIE (uap pie start) / a renderable frame.")
and a non-zero exit, so it can no longer be mistaken for a transient or a pass.
(The no-PIE case itself is now solved: see #42.)

## 5. Screenshot examples imply they work anytime -- FIXED (docs)

`uap screenshot shot.png` appears in the general flow as if it works at any time, but it
requires a composited game frame (PIE running). Stated explicitly in
`agent-testing/agentplayertest.md` step 7.

## 6. CLI reports carried no diagnostics or perf (env/perf empty) -- FIXED

Was: the `uap` CLI reporting path never populated the report's env/diagnostics block OR the perf
(frame-rate) block. `_capture` only wrote timeline entries + screenshots; `set_env`/`set_perf` were
only ever called by the legacy MCP-tool path (`record_call`'s `bridge_status`/`perf_stat` branches),
which the CLI does not use. So every CLI-driven report finished with `env: {}` and `perf: None` --
no plugin version, level, PIE state, or frame timing, even though the render template has both
Environment and Perf sections. (And `uap status` would not have helped: in a multi-editor setup it
queries whatever holds :30010, often the wrong editor.)

Fixed: added `uap report diag --project <X>`, which sources diagnostics via `exec` (targets the
editor by project name, so it reads the RIGHT editor regardless of RC-port contention) and writes
both the env (`{plugin_version, world, is_in_pie, project, bridge}`) and perf (parsed from the
plugin's `GetStatGroupText`: `{frame_ms, game_ms, draw_ms, gpu_ms, fps}`). Call it while PIE is live
to record the game's frame rate. `report finish` warns when env is empty. Verified live: env +
perf populated (e.g. `frame_ms 333.33, draw_ms 5.57, gpu_ms 11.81, fps 3.0` -- the low fps was the
editor's background-CPU throttle, captured truthfully).

Follow-up (2026-08-28): captured truthfully was not enough. Agents kept reading that `fps 3.0` as a
finding about the GAME -- one filed a bug ticket off timing measured in a throttled editor -- because
at the moment they see the number they are not reading the docs. So every surface that reports a
frame rate now explains itself: `report diag`, `perf_stat`, both perf baselines and `uap sample`
(off the sampler's own `hz`) return `throttled: true` plus a `warning` when the rate is at or below
5 fps, and the HTML report renders the same warning in Overview + Diagnostics so a human reading the
run later cannot repeat the mistake second-hand. Threshold rationale and the exact text live in
`mcp-server/src/unreal_agent_player/throttle.py`; the underlying trap is #1 in
`agent-testing/agentplayertest.md`. CLI-side only -- no plugin rebuild needed.

## 7. Two editors could not both run RemoteControl (port 30010 collision) -- FIXED

Was: RC HTTP is a single bind on port 30010 with no fallback. A second editor failed to bind
and had NO RC -- and `IWebRemoteControlModule::IsHttpServerRunning()` could not detect this: it
returns true even when the socket bind failed, so the second editor wrongly believed it owned
30010 (verified: netstat showed the first editor on 30010 while the second logged "running on
port 30010" yet listened on nothing). Python remote-exec already worked in both editors (UDP
multicast, addressed per-project); only RC was broken.

Fixed (editor): each editor assigns itself a DETERMINISTIC base port per project
(`30011 + crc32(projectName) % 80`, never the default 30010) and probes upward for the first
genuinely free TCP port, then rebinds RC to it -- so two DIFFERENT projects never collide, and a
socket bind test (reliable, unlike IsHttpServerRunning) is the only signal trusted.
`GetRemoteControlPort` reports the configured port only if a self socket-probe confirms it is
actually held (else 0), so a caller never drives the wrong editor.

Fixed (CLI): RC verbs (`status`/`rc`/`pie`/`read-ui`/`screenshot`) take `--project`; the RC port
is resolved per project by asking that editor (over exec) for `GetRemoteControlPort`, cached, with
a re-resolve on connection failure. `UAP_RC_PORT` still pins the port explicitly.

Note: editors no longer keep 30010 -- each uses its per-project port (e.g. SchoolsOut -> 30079).
External RC tooling hardcoded to 30010 should read the per-project port (via `uap status --project`).
Verified live on SchoolsOut (port 30079, RC reachable via `uap status --project SchoolsOut`).

UPDATE (#11 supersedes the rebind half of this): the runtime *rebind* above had a flaw -- see #11.

## 11. Runtime RC rebind left a leftover listener -> ports tangled between editors -- FIXED

Was: the deterministic rebind from #7 happens AFTER WebRemoteControl has already auto-bound a
port at startup. The rebind goes through `URemoteControlSettings::OnSettingChanged`, and the
engine's HTTP server (`FHttpServerModule`) caches a listener per port and **never releases the
original** -- so every editor ended up serving on TWO ports: its per-project port (30079/30035)
PLUS a leftover default-range one (30010/30020). The leftover floated to whichever editor booted
first, so a bare `:30010` (or a stale cache) cross-targeted the wrong editor. Proven via netstat:
one editor listening on 30010 + 30020 + 30079 at once.

Fixed (config pin, no rebind):
- Each project pins its RC HTTP port in `Config/DefaultRemoteControl.ini` under the **UE5.7**
  section `[/Script/RemoteControlCommon.RemoteControlSettings]` (the pre-5.7
  `[/Script/RemoteControl.RemoteControlSettings]` section is IGNORED -- the class moved modules;
  a stale ini using it silently does nothing, which is why an earlier 30011 pin never applied):

      [/Script/RemoteControlCommon.RemoteControlSettings]
      RemoteControlHttpServerPort=30079    ; SchoolsOut (PBW uses 30035)

  WebRemoteControl now binds the pinned port at startup -- never the default 30010, so there is
  no startup-port listener to leak.
- `EnsureRCPortBound` now RESPECTS an already-bound configured non-default port (returns without
  rebinding), so the leak-on-rebind never triggers. The deterministic auto-assign remains only as
  a fallback for projects WITHOUT a pin (still on the default 30010).

Result: exactly ONE RC HTTP port per editor, boot-order irrelevant. Verified live: SchoolsOut
binds only 30079 (no 30010), `uap status` -> `rc_port: 30079`. (The separate RC *WebSocket* port,
default 30020, is unrelated -- the `uap` CLI uses HTTP only; pin
`RemoteControlWebSocketServerPort` per project too if you want netstat fully de-duped.)

ADOPTING THE PLUGIN IN A NEW PROJECT: add the `Config/DefaultRemoteControl.ini` pin above with a
port unique to that project (the old `30011 + crc32(name)%80` value is a fine choice; or any free
3001x-3008x port). Without a pin the editor falls back to the leaky default-port path.

## 8. CLI default target cross-targeted the wrong editor -- FIXED

Was: the `uap` CLI hardcoded `--project` defaults to "SchoolsOut" (and `tools/game.py` defaulted
the editor exe / uproject to School's Out). So a command run WITHOUT `--project` from another
project's context targeted School's Out -- e.g. `uap pie start` started PIE in the wrong editor.

Fixed: CLI project defaults now read `$UAP_PROJECT` (empty -> first responder, never a hardcoded
project). The per-project `uap.ps1` launcher -- generated by `Install-AgentTest.ps1` -- bakes that
project's name into `$env:UAP_PROJECT` (and `$UAP_UPROJECT`), so a command run from a project's
launcher always targets THAT editor. The installer also resolves the project's engine editor exe
from its `.uproject` EngineAssociation (GUID -> registry Builds; version like "5.7" ->
EpicGames\Unreal Engine\<ver>\InstalledDirectory; or an explicit path) and bakes `$UAP_EDITOR_EXE`,
since different projects use different engines (custom fork vs stock UE) -- so the MCP
`game_launch` path spawns the right editor too. Verified: SchoolsOut -> IG_MetaEngine, PBW -> UE_5.7;
RC SchoolsOut launcher -> 30079, PBW launcher -> 30035, each with no `--project`. Caller-set env wins.

## 9. `uap screenshot` captured the wrong surface when an asset editor was open -- FIXED

Was: `CaptureViewportWithUI` used `FScreenshotRequest`, which grabs whatever window/tab is in the
FOREGROUND. Agents routinely open a Blueprint/WBP via `blueprint-mcp` mid-test; that tab comes to
the front, and the screenshot captured the Blueprint editor (node graph) instead of the game --
then "passed" on it. Embedded PIE made it worse: the game plays inside a level-viewport tab that an
asset-editor tab can fully occlude.

Fixed (two parts): (a) `CaptureViewportWithUI` now targets the PIE game viewport `SWidget` via
`FSlateApplication::TakeScreenshot` -- it draws THAT widget's own window (not the foreground one),
crops to the game view (no editor chrome), and writes the PNG synchronously. (b) `StartPIE` launches
PIE in its OWN floating window (`FRequestPlaySessionParams` with `DestinationSlateViewport` unset),
which can't be tab-occluded. Verified live in both editors: with a Blueprint editor open in front,
the shot shows the game (SchoolsOut classroom + VR hands; PBW hangar), not the node graph.

## 10. `uap exec` can hard-crash the editor (e.g. ExportDataTableToJSONString) -- GUIDANCE

`uap exec` runs Python IN-PROCESS, so a bad call crashes the whole editor (taking RC + the run with
it), not just the command. Observed in the wild: a Python call to the engine's
`DataTableFunctionLibrary.ExportDataTableToJSONString` `check()`-crashed in the JSON writer
(`Assertion failed: Stack.Top() == EJson::Object`, `JsonWriter.h:272`) -- the engine's DataTable
JSON exporter trips on certain row-struct shapes. This is an engine bug, not a plugin one, but the
plugin's exec path is how an agent hits it.

Guidance (docs + `uap help`): to read a DataTable, iterate rows (`row_names` + per-row reads),
never `ExportDataTableToJSONString`; treat any whole-asset `...ToJSONString` exporter as unsafe; and
prefer asset-author tooling (`blueprint-mcp`) over runtime `exec` for inspecting assets.

## 12. Tight-looping `uap exec` during PIE startup hard-crashes the editor -- GUARDED

**Guard (17tm466kmjv):** `uap exec` / `exec-file` now ask the plugin's `GetPIETransitionState` first and wait (up to `$UAP_PIE_TRANSITION_WAIT`, default 30s, with backoff) while PIE is `starting` or `stopping`, then refuse with `PIE_TRANSITION_BUSY`. `--allow-pie-transition` overrides. An older plugin copy is inferred from `IsPIEInProgress` minus `IsInPIE` (starts only; stops need the plugin rebuild). Residual: check and exec are two calls, so a Play pressed between them still gets through. The text below is the original analysis.

Observed in the wild (burned 3+ editor restarts before it was pinned): polling `uap exec` (Python
remote-exec) in a tight loop -- e.g. the "poll `get_game_world()` until ready" recipe -- WHILE PIE
is still initializing crashes the editor with:

    Assertion failed: ++Queue(QueueIndex).RecursionGuard == 1  [TaskGraph.cpp:689]

Root cause: Python remote-exec runs ON THE GAME THREAD. Calling it repeatedly while PIE is mid-init
re-enters an engine task graph that is already running -> the recursion guard trips -> hard crash.
(This is the same assert earlier mis-attributed to an "EOS teardown race"; the real trigger is
game-thread re-entrancy during a PIE transition.)

Guidance: do NOT exec-poll during PIE startup/teardown. Wait for PIE by watching for the OS window
whose title contains the project name + "Preview", add a short settle delay, THEN start exec /
injecting input. A window-based wait never touches the game thread. `uap pie wait` should likewise
prefer a window-based signal over game-thread polling (follow-up). Reflected in `uap help`, the
/AgentPlayerTest common-mistakes block, and each project's AGENTS.md/CLAUDE.md.

**Half of this guidance was a trap WE BUILT -- the only self-inflicted one in this file.** Every
other entry here is something the engine or a tool did to us, sprung in the session that made it.
This one we wrote ourselves, and it was sprung by a reader: "never tight-loop `exec` during a PIE
transition" was true and was stated with no mention of a supported way to wait. An agent reasoning
correctly from two true statements -- do not poll, and PIE is not up yet -- concludes "wait for a
callback", builds a background watcher, and ends its turn. That is #29, and it ran a PBW aircraft
into a building. **Both halves must always appear together:** never poll with `exec`; DO use the
blocking verbs, which poll the plugin over RemoteControl, a different channel from `exec`. As of
#29 `uap pie start` does the waiting itself, so the question mostly does not arise.

## 13. Multiple agents on one editor stepped on each other / hard-failed -- FIXED

Was: several agents share ONE editor per project (one level, one PIE, and a rebuild takes it down).
An agent using `uap` while another rebuilt would hard-fail and stop, needing a human to say "editor
is free now"; two agents both wanting PIE / a rebuild collided.

Fixed: a per-project lease (`coordination.py`, file at `<reports>/.leases/<project>.json`, atomic via
an O_EXCL lockfile). Model: shared reads + one exclusive writer; acquire blocks (polls) until free,
evicting holders whose PID is dead OR whose heartbeat is stale (crash-safe). `Restart-Editor.ps1`
takes `exclusive(rebuild)` anchored to its own PID (reclaimed on exit) before touching the editor, so
a DIRECT script call coordinates too. Every editor-touching `uap` verb auto-waits through a rebuild
(identity-free `wait_while_rebuild`, fail-open). Holding PIE/level across calls is explicit
(`uap lease acquire exclusive --reason pie --agent <tok>` ... `release`), because this harness has NO
stable per-agent id (verified: `$PPID` is a shared `1`, shell PID changes every call) -- so a
standalone `lease acquire` is TTL-only (`--pid 0`) and needs a consistent `--agent` token. Rule lives
in each project's AGENTS.md/CLAUDE.md. Full design: `docs/agent-coordination.md`.

## 14. `GGPUFrameTime` removed in UE 5.8 -> plugin failed to compile -- FIXED

`UUAPAgentSubsystem::GetStatGroupText` read the RHI global `GGPUFrameTime` for the GPU timing it
reports through `uap report diag`. That global was deprecated in 5.6 (`UE_DEPRECATED(5.6, "Direct
use of GGPUFrameTime is deprecated. Call the global scope RHIGetGPUFrameCycles() function
instead.")`) and **removed outright in 5.8** -- it is gone from `Runtime/RHI/Public/RHIGlobals.h`.
On 5.8 the module does not build.

Fixed: call `RHIGetGPUFrameCycles()` (declared in `Runtime/RHI/Public/DynamicRHI.h`, so the file
now includes `DynamicRHI.h`). Verified present on stock 5.7, stock 5.8, and the Meta 5.7.3 fork,
and it is the documented replacement from 5.6 on -- so the single call is correct on every engine
this plugin supports. No `#if ENGINE_MINOR_VERSION` guard is needed, and on 5.7 it additionally
silences the deprecation warning.

Also dropped the unused `RemoteControlWebInterface` plugin dependency from `UnrealAgentPlayer.uplugin`.
The HTTP server the plugin actually needs is the `WebRemoteControl` *module*, which ships inside the
**RemoteControl** plugin (confirmed on 5.7, 5.8, and the Meta fork); `RemoteControlWebInterface` is a
separate plugin providing the browser UI, which this plugin never uses.

## 15. An injected key could not be HELD -- sustained locomotion was undrivable -- FIXED

Was: `uap rc InjectKey KeyName=W bPressed=true` moved the player exactly once (350 cm/s on the
first sample) and then the player sat at ~1 cm/s on every later sample, with no `bPressed=false`
ever sent. This blocked a real bug verification (a 0.6s catch wind-up).

Two causes, both in the injection design rather than in one bad call:

1. **Only ever one `IE_Pressed`, never an `IE_Repeat`.** `FAgentInput::InjectKey` accepted a
   `bRepeat` parameter and discarded it. A real held key repeats every frame, and that matters:
   `UPlayerInput::InputKey` re-latches a key it sees repeat on (`bAutoReconcilePressedEventsOnFirst
   Repeat`, added for exactly this "held across a flush" case). Without a repeat stream, the FIRST
   `APlayerController::FlushPressedKeys` -- an input-mode change, focus loss, a PC recreation --
   clears `bDown` permanently and the caller gets no signal at all. The key is dead and the agent
   cannot tell.
2. **Re-injecting per poll cannot work anyway.** The CLI round-trip is ~1s, longer than most
   behaviour windows worth testing. And teleporting the pawn instead is not equivalent: it produces
   displacement with no velocity, so movement-component and perception logic behave differently.

Analog was worse. `InjectAxis` / `InjectGamepad` (stick axes) went through
`FSlateApplication::ProcessAnalogInputEvent` -- the Slate *focus* path, i.e. exactly the path
`InjectKey` had already abandoned because it drops input whenever the PIE viewport is not in the
focus path (editor backgrounded, or PIE playing inside the level viewport). **This matters most for
VR: locomotion is a thumbstick AXIS, not a digital key**, and there was an `InjectXRButton` but
nothing for VR axes. A real stick also re-sends its value every frame, so a single sample is not
what the game sees.

Fixed:
- `InjectKey` honours `bRepeat` (`IE_Repeat` instead of `IE_Pressed`) and zeroes `AmountDepressed`
  on release.
- New `FAgentInput::InjectAxisKey` routes analog samples through
  `UGameViewportClient::InputAxis` -- the same viewport path as key injection, so it no longer
  depends on Slate focus. `InjectAxis` and `InjectGamepad`'s **stick** cases now use it (Slate
  remains a fallback only when there is no game viewport at all). Gamepad **buttons** stay on
  the Slate path on purpose: a face/DPad press is also how UMG focus navigation is driven.
- New held-input registry on the core ticker: `HoldKey(KeyName, Seconds)` and
  `HoldAxis(AxisKeyName, Value, Seconds)` re-assert the input once per frame IN-ENGINE, then
  release cleanly (digital -> `IE_Released`, analog -> recentre to 0). `ReleaseHeldInput` ends a
  hold early; `GetHeldInput` reports what is held. Holds are dropped when the game viewport goes
  away, so a hold can never outlive PIE.
- CLI: `uap input hold|axis|release|status`. `hold`/`axis` return immediately -- the hold runs in
  the engine, which is the point: you read game state WHILE it is held. `--wait` blocks instead.

Requires a plugin rebuild. Not yet verified against a live editor.

## 16. Transport dropped a live exec as a raw traceback -- FIXED

Was: mid-poll-loop against a healthy running PIE session,

    File "...\transport.py", line 371, in _read_command_result
        chunk = conn.recv(65536)
    ConnectionResetError: [WinError 10054] An existing connection was forcibly closed by the remote host

`_read_command_result` caught only `socket.timeout`, so a reset escaped as an unhandled exception:
the sample was lost and the caller got a traceback rather than a result it could branch on. The very
next call succeeded, so this is transient, not a dead editor.

Fixed: socket resets map to a new `ErrorCode.UE_CONNECTION_RESET` (domain `transport`, recoverable),
and `exec_python` retries a reset up to 3 attempts with a 0.25s/0.75s backoff. Retries re-run
discovery, so the **same project filter is re-applied on every attempt** -- a retry can never land
on a different editor. Other error codes (e.g. no editor at all) still fail fast rather than
tripling the wait. The CLI now emits `{"ok":false,"error":...,"code":...,"retryable":...}` for every
AgentError, so a caller can distinguish a transient blip from a dead editor without string-matching.
Also hardened: UDP `recvfrom` (Windows reports a prior ICMP port-unreachable as a reset on the next
read), the connect-back `accept`, and the best-effort `close_connection` teardown.

CLI-only -- no plugin rebuild needed.

## 17. `uap rc ListTestHelpers` returned no names -- FIXED

Was: `{"ok": true, "result": [{}, {}, {}, ... ]}` -- 13 helpers, zero usable information, from the
verb whose entire point is discovering helper names.

Root cause is in the engine, in the RemoteControl route the CLI uses. `uap rc` calls the *preset*
endpoint `/remote/preset/<preset>/function/<func>`, and `FWebRemoteControlModule::HandlePresetCall
FunctionRoute` serializes the return with:

```cpp
Policies.PropertyFilter = [&OutProperties](const FProperty* CurrentProp, const FProperty* ParentProp)
{ return OutProperties.Contains(CurrentProp); };
```

`OutProperties` holds only the function's own out/return params. When the serializer descends into
a returned struct, each member `FProperty` is not in that set, so **every nested field is filtered
out** -- an array of structs serializes as `[{},{},...]` with the correct element count. The
`/remote/object/call` route does not have this bug (its filter is
`... || ParentProperty != nullptr`), which is why the MCP `helper_list` tool was unaffected.

Fixed: `FAgentHelperDiscovery::ToJson` plus `ListTestHelpersJson()` on both subsystems return the
list as a JSON string, sidestepping the engine filter -- the same shape `DumpViewportUI`,
`GetLogsSince` and `CallTestHelper` already use. Each entry carries `name`, `category`, `tooltip`,
`phase`, `arg_schema`, `return_schema`, `supported`, `unsupported_reason` (the schemas are embedded
as real JSON, not escaped strings). New `uap helpers [--grep RE] [--names]` verb, and `uap rc
ListTestHelpers` is transparently routed to the JSON twin so the documented incantation keeps
working.

**Rule for new UFUNCTIONs:** anything that must return structured data to the CLI returns a JSON
`FString`. A `USTRUCT` or `TArray<USTRUCT>` return will arrive empty.

Requires a plugin rebuild.

## 18. `--agent` was rejected by half the verbs -- FIXED

Was: `uap report assert "..." pass "..." --agent <token>` hard-errored with
`error: unrecognized arguments: --agent`, while editor-touching verbs *require* the token. Each
project's AGENTS.md tells agents to pass the SAME `--agent` token on EVERY related call, so
appending it everywhere is the documented behaviour -- and it broke the run.

Fixed: `--agent` moved to a shared parent parser that every subparser inherits, so it is accepted by
every verb. `--project` is the same class of trap (an agent told to target one editor will append it
everywhere) and moved with it, so the CLI now has ONE flag set across the whole surface. Verbs that
do not touch the editor accept and ignore both, and the flags' help says so. A parser-level test
asserts every verb takes both. CLI-only.

## 19. No verb to read the editor log -- FIXED

Was: diagnosing the janitor meant tailing `Saved/Logs/SchoolsOut.log` with shell tools, outside the
report, so the evidence never reached the HTML -- and outside the CLI's per-project targeting, on a
machine that runs two editors. The docs already told agents to "grab a log cursor before driving the
condition" without giving them a verb for it.

Fixed: `uap log cursor` / `uap log since <cursor>` / `uap log tail --lines N`, each with
`--grep <regex>` (case-insensitive, over the message), `--category`, `--verbosity`. They call the
plugin's existing `GetLogCursor` / `GetLogsSince` through the same `--project`-resolved RC port as
every other verb, and the results are auto-captured into the active report.

Scope: this is the plugin's in-process 4096-line ring buffer, populated from subsystem init onward
-- not the whole `Saved/Logs/<Project>.log`. For a full session history, read that file directly.
CLI-only -- no plugin rebuild needed.

## 20. Only flat PIE was startable; HMD-only bugs were untestable -- FIXED

Was: `uap pie start` always gave flat PIE. Several bug classes only exist on the HMD code path --
OpenXR input injection (which ignores `bConsumeInput` and does not exist in flat PIE), and every
`IsHeadMountedDisplayEnabled()` branch (e.g. a recap screen that spawns a world-space kiosk + laser
pointers on HMD but falls back to `AddToViewport` in flat PIE).

Fixed: `StartPIEMode(Mode)` sets `FRequestPlaySessionParams::SessionPreviewTypeOverride =
EPlaySessionPreviewType::VRPreview` for `"vr"`, surfaced as `uap pie start --mode vr`. It returns a
JSON status and **refuses with a concrete reason when no HMD is connected** (`no XR system loaded` /
`no HMD connected`) rather than silently starting flat PIE -- a silent fallback would make an
HMD-only bug look absent. State reads, `exec`, `read-ui` and screenshots address the same PIE world
and game viewport in either mode.

Requires a plugin rebuild. Not yet verified against a live editor with a headset attached.

## 21. No sub-second sampling -- FIXED

Was: the finest sampling granularity was one exec round-trip, roughly 1 second. Useless for
animation judder, a 0.6s AI wind-up, or a one-frame pop. The motivating case: proving a VR player's
camera transform no longer judders while being carried by an animated character (the old code
attached the tracking origin to an animated bone; the fix attaches at the mesh root, and the
difference is per-frame high-frequency jitter that a 1Hz sample cannot see).

Fixed: `FAgentSampler` records a value once per frame on the core ticker for a bounded window and
returns the whole series in one call. `StartPropertySample(ObjectPath, PropertyPath, Seconds,
MaxSamples)` / `ReadPropertySample()` / `StopPropertySample()`, surfaced as
`uap sample start <object> <property> --seconds N` and `uap sample read`. The CLI derives
`delta_mean` / `delta_max` / `delta_p95` / `hz` from the series -- the frame-to-frame movement of
the value is what a judder test asserts on.

`ObjectPath` accepts an object path, an actor name (exact then substring) in the live world, or
`PlayerPawn` / `PlayerController` / `PlayerCameraManager`. `PropertyPath` walks a dot-separated
`FProperty` chain through object and struct properties (a component name is a valid step), or names
a computed leaf: `WorldLocation`, `WorldRotation`, `WorldScale`, `WorldTransform`, `ForwardVector`,
`Velocity`. One series at a time; clamped to 60s / 20000 samples.

Requires a plugin rebuild. Not yet verified against a live editor.

## 22. `input hold` leaked a permanently stuck key on its refusal path -- FIXED

Found during the live verification of #15, on a clean PIE session:

1. `uap input hold C --seconds 3` returned `ok:false` "unknown key name"
2. ...but the engine immediately showed `C analog=1.0 down=True`
3. `uap input status` showed `held: []` -- the registry did not know about it
4. six seconds later the key was STILL down; it never auto-released
5. `uap input release`, bare and by name, returned `released: 0` and could not clear it
6. the pawn was left permanently crouched (capsule half-height 90 -> 20); only a PIE restart
   recovered. `LeftControl` reproduced it too.

Root cause: **`UGameViewportClient::InputKey`'s return value does not mean what the code assumed
it meant.** It forwards `UPlayerInput::InputKey`, which for `IE_Pressed` ends with:

```cpp
if (Params.Event == IE_Pressed)
{
    return IsKeyHandledByAction(Params.Key);   // PlayerInput.cpp:465
}
return true;
```

and `IsKeyHandledByAction` (PlayerInput.cpp:2347) only scans the **legacy** `ActionMappings`
array. `UEnhancedPlayerInput::InputKey` just forwards that result. So in a project on Enhanced
Input -- which is every modern project -- a perfectly delivered keypress returns **false**.
`FAgentInput::HoldKey` used that as its success check: it pressed `C` (the pawn crouched), read
false, and returned *before* registering the hold. Nothing then repeated it, nothing released
it, `input status` had no record of it, and `release` had nothing to find. `W` masked the bug
because it happens to have a legacy mapping and so returned true.

Three fixes, one per stacked symptom:

1. **Delivery, not "handled".** `InjectKey` / `InjectAxisKey` now check `HasLiveViewport()`
   (viewport exists, `Viewport` valid, `IgnoreInput()` false) up front, discard `InputKey`'s
   handled bit, and return whether the event was DELIVERED. This also fixes `uap rc InjectKey`
   and the `input_key` MCP tool, which had been reporting false for working injections.
2. **Validate first, press second.** All refusal reasons -- unknown FKey, non-positive duration,
   no live viewport, digital key passed to `input axis` -- are checked before anything is
   injected, so a refused call has zero side effects. The refusal envelope carries
   `"pressed": false` as a contract a caller (and a test) can assert on. The key-name check is
   `FKey::IsValid()`, i.e. the engine's own `EKeys` registry -- `C` and `LeftControl` were always
   valid keys and are accepted; there is no hand-maintained table to drift. (The "unknown key
   name" text was a *guess* the CLI printed for any `false`, which is what sent the
   investigation after a nonexistent validation table. The CLI now relays the plugin's own
   message instead of inventing one.)
3. **Unwind, and a recovery hatch.** `HoldKey`/`HoldAxis` register the hold BEFORE pressing, so
   the ticker owns the key even if the press path fails, and unwind (`ReleaseHeld`) if it does.
   `ReleaseHeldInput("")` now releases the registry AND calls
   `APlayerController::FlushPressedKeys` on every local controller, clearing keys the registry
   lost track of; a named key is force-released whether or not the registry knows it.
   `GetHeldInput` reports `down` (engine ground truth via `IsInputKeyDown`) next to each entry,
   so a registry/engine disagreement is visible rather than silent.

`HoldKey`, `HoldAxis` and `ReleaseHeldInput` return JSON now (they were `bool`/`int32`), matching
the rule from #17 -- a verb that can fail several ways has to say which. Requires a plugin
rebuild, and the copy vendored into the game depot (P4 CL 1734) must be re-synced.

Also fixed in the same pass: `uap help` documented `log since <cursor>` positionally while
argparse only accepted `--since`. Both forms now work, and the docs use the positional one.

## 23. A new plugin verb in the shared CLI 404'd every project that had not rebuilt -- FIXED

Was: `uap pie start` called the NEW `StartPIEMode` verb (#20) unconditionally. Every project
vendors its OWN copy of the plugin, but they all share ONE CLI -- each project's `uap.ps1` resolves
the same repo -- so the CLI updates the moment it is pulled while a plugin copy only catches up
when that project syncs and REBUILDS. A project whose copy predates the verb got:

```
Remote Control preset call returned 404: "Unable to resolve the preset field."
```

which reads like a broken editor rather than a tooling version gap, and cost a teammate on another
project an afternoon (ClickUp 86ak7hk07). **CLI/plugin skew is permanent and expected, not a
transient state**, and the CLI has to be written for it.

Fixed, and this is the rule for anyone adding a plugin verb:

1. **Never call a new verb bare.** Route it through `_rc_require(func, params, project, needs)`,
   which turns RemoteControl's 404 into `this editor's plugin has no <Verb> (<what it is for>) ...
   sync and rebuild <project> (Restart-Editor.ps1)`. `_rc_json(..., needs=...)` does the same for
   the JSON-envelope verbs.
2. **Fall back only to a verb that answers the SAME question.** Flat `pie start` falls back to the
   legacy `StartPIE` -- an identical session -- and says in the result that it did (`via`, `note`).
   `pie start --mode vr` REFUSES instead: `StartPIE` can only start FLAT PIE, and quietly giving
   flat when `vr` was asked for hides exactly the HMD-only bugs `--mode vr` exists to find (#20).
   `helpers` falls back to the legacy `ListTestHelpers` on the same terms (#17).
3. **Skew is a 404; a failure is not.** `_is_missing_verb` keys on the 404 STATUS from the
   preset-call endpoint, which can only mean "preset or field unresolvable". A verb that exists and
   refuses answers HTTP 200 with its own envelope (or `false`), so a genuine failure never reaches
   the fallback path and can never be masked by it. Tests pin both halves, plus the third case: a
   transport failure (unreachable editor) must not be reported as an old plugin.

Guarded verbs -- everything added after the initial plugin release: `StartPIEMode`, `HoldKey`,
`HoldAxis`, `ReleaseHeldInput`, `GetHeldInput`, `StartPropertySample`, `ReadPropertySample`,
`ListTestHelpersJson`, `DumpViewportUI`, `SelectTab`, `NavigateUI`, `CaptureViewportWithUI`,
`StopPIEEx`, `IsPIEInProgress`.

CLI-only -- live on pull, no plugin rebuild needed. What a behind project still needs the rebuild
for is unchanged: `pie start --mode vr`, `input hold/axis/release/status`, `sample`, and helper
names (`helpers` / `rc ListTestHelpers`). Flat `pie start`, `log`, `read-ui`, `click`, `tab`, `nav`
and `screenshot` keep working against an older copy.

## 24. Five tooling traps that silently produce a WRONG answer -- GUIDANCE

Found the hard way on 2026-08-28 by sessions on three different projects. Each one produced a
false conclusion before it was caught. They are **not flaky tools -- they are layer mismatches**:
the test operates at a different layer than the thing being tested (below Slate, aimed at the
wrong Slate user, outside the focused window, outside the game window, before the work has
happened). All five fail silently and look like product bugs.

**Three of the five are one risk: input you injected silently never arrives.** That is the
headline risk of this tooling, and the kit docs now say it once at the top of the section rather
than leaving it to be inferred across five entries.

1. An unfocused editor throttles to exactly 3.0 fps, voiding every timing measurement -- and it
   is the same condition under which anything routed by Slate focus goes nowhere.
2. `InjectKey` never reaches Slate input pre-processors or focus handlers -- WRONG LAYER.
3. `uap screenshot` captures only the editor viewport, not a separate Standalone window.
4. An operation that acks a QUEUED request rather than a completed one -- the async-boundary
   version of the same mismatch, and the one you are most likely to hit in your own code. The
   tell: **a call that returns success faster than the work could plausibly have finished acked a
   queue, not a result.** Worked example: #25 above, `uap pie stop`.
5. Injected input stamped for the WRONG SLATE USER -- right layer, discarded anyway. Distinct
   mechanism from 2, same silent shape. Worked example: #26 below.

State queries are unaffected by 1, 2, 3 and 5. Full write-up, with the failure mode and the
do-instead for each, is in the kit docs that ship INTO each project:
`agent-testing/agentplayertest.md` ("Layer mismatches") and `agent-testing/AGENTS-snippet.md`.

## 25. `uap pie stop` reported success while PIE kept running -- FIXED

Found live on Project Broken Wings, 2026-08-28 (ClickUp 86ak7k8a8). `uap pie stop` answered
`{"ok": true, "result": true}` almost immediately -- **and PIE was still running**. Confirmed by
the OS window title on the editor's own PID (`ProjectBrokenWings Preview [NetMode: Standalone 0]`
after the "successful" stop), not by inference; a SECOND `pie stop` genuinely tore it down, after
which the title reverted and the log showed `Shutting down PIE online subsystems`.

**Root cause is an async boundary in the engine, and it is exact.** A PIE start is QUEUED work:
`GEditor->RequestPlaySession()` only sets `PlaySessionRequest`, and the editor tick creates the
play world one or more frames later (`StartQueuedPlaySessionRequest`). The stop is the mirror
image, with a gate:

```cpp
// UEditorEngine::RequestEndPlayMap  (PlayLevel.cpp)
if (PlayWorld) { bRequestEndPlayMapQueued = true; }        // <- no PlayWorld: does NOTHING
// UEditorEngine::Tick               (EditorEngine.cpp)
const bool bEndPlayMapThisFrame = PlayWorld && bRequestEndPlayMapQueued;
```

So a stop that lands between "start queued" and "play world created" is a complete no-op, and the
queued start then brings PIE up AFTER the stop reported success. The editor log showed `Creating
play world package` ~4 seconds after the stop call. `StopPIE()` returned `true` regardless -- it
was reporting that the REQUEST was made, never that PIE had ended.

Worse than it looks: an `ok:true` from a stop that did not stop is a **silent false signal**, and
the lease system is built on it. An agent that trusts the stop releases its lease and moves on
believing the editor is free, while a live PIE session is still running; the next agent takes the
lease and drives an editor mid-session. Nothing ever tells either of them.

Fixed in two halves. Neither is sufficient alone -- the first without the second still returns
before teardown finishes; the second without the first can only observe the race, not prevent it:

1. **Serialise (plugin).** `StopPIEEx()` cancels a QUEUED play-session request
   (`GEditor->CancelRequestPlaySession()`) before asking for end-play, so the stop consumes the
   pending start instead of racing it. It returns
   `{"ok","was_playing","cancelled_queued_start","in_progress"}`. `StopPIE()` (bool) now runs the
   same code. It deliberately does NOT wait in-engine: teardown happens on the editor tick, so
   blocking there would block the very tick that performs it.
2. **Confirm (CLI).** `uap pie stop` polls the new `IsPIEInProgress()` -- live **or** queued,
   `UEditorEngine::IsPlaySessionInProgress()` -- until it reads false, then returns
   `{"ok":true,"stopped":true,"waited_seconds":N}`. On timeout (default 30s, `--timeout` /
   `$UAP_PIE_STOP_TIMEOUT`) it returns `ok:false` saying the editor is NOT free -- never a bare ack
   of the queued RC call.

`IsInPIE()` is NOT sufficient to confirm a stop: it wraps `IsPlayingSessionInEditor()`, which is
false while a start is queued -- exactly the window the bug lives in. Against an older plugin copy
the CLI falls back to `StopPIE` + `IsInPIE` (same question, weaker guarantee) and labels the result
`degraded` with a settle window instead of pretending the check is exact.

The MCP-server twin (`tools/pie.py`) had the same shape twice over and was fixed the same way: it
called `LevelEditorSubsystem.editor_request_end_play()` directly -- the raw call that no-ops when
there is no play world -- and then reported the phase read taken immediately afterwards. It now
goes through the plugin's `stop_pie()` (so it gets the queued-start cancel) and polls `GetPIEPhase`
until `NotPlaying`, and its `pie_start` labels itself `queued/confirmed` like the CLI's.

Three callers changed with it:

- **`uap report finish`** was `IsInPIE -> StopPIE -> pie_stopped = True` -- it reported a stop it
  never verified. It now uses the confirmed stop; `pie_stopped` means the teardown was observed,
  and a stop that did not take surfaces as `pie_stop_error` plus a note in the report. The MCP
  `report_finish` had the identical bug and got the identical fix.
- **`uap lease release`** now REFUSES while PIE is still in progress. This is the dangerous one: a
  stop that lies is recoverable if the caller checks, but a release granted on that lie is not --
  by then the next agent already holds the lease and is driving a live session. Stop PIE first, or
  pass `--force` to hand over a live session deliberately. Fail-open when the editor is
  unreachable (a dead editor has no PIE session), and it degrades to `IsInPIE` on an older plugin.

`uap pie start` has the mirror shape and was left ALONE on purpose: it acks a queued start, which
looked correct for a verb whose caller may want to do other work while PIE comes up. What changed
here is that the ack said what it was -- `queued: true, confirmed: false`, plus the verb that
confirms it -- so it could not be read as "the world exists".

**That judgement was wrong, and it was overturned the same day by #29.** The labelled ack shipped
in the morning; agents left PIE running unattended three times in the afternoon. The label was
accurate and the callers acted on the SHAPE the fields implied rather than on the hint beside them.
`pie start` now blocks by default. See #29.

The plugin half changes C++, so a project only gets the serialisation after a **rebuild**
(`Restart-Editor.ps1`) and a re-sync of its vendored plugin copy. The CLI half -- confirmation,
the lease guard, the honest `report finish` -- is live on pull and works against an older plugin at
the reduced guarantee described above.

## 26. Injected analog input was DISCARDED for a wrong Slate user index -- FIXED

Found live by the Project Broken Wings director, source-cited on both sides (ClickUp 86ak7kay9).
Driving an analog stick through `uap` produced **zero** cursor movement on a Slate analog cursor:
crosshair pixel-identical in the before/after screenshots, `GetMousePosition()` unchanged at
(960,540), no error and no warning. It looked exactly like the feature under test was broken, and
was nearly filed as a bug against a fix that was working.

Root cause, in our code:

```cpp
// AgentInput.cpp -- InjectAxis / InjectGamepad, before
FAnalogInputEvent Evt(Key, App.GetModifierKeys(), 0, false, 0, 0, Value);   // user index 0
FKeyEvent         Evt(Key, App.GetModifierKeys(), 0, false, 0, 0);          // user index 0
```

and Slate's own filter on the other side:

```cpp
bool FAnalogCursor::IsRelevantInput(const FInputEvent& InputEvent) const
{
    return GetOwnerUserIndex() == InputEvent.GetUserIndex();   // AnalogCursor.cpp:192
}
```

Every Slate-path injection hardcoded user index **0** instead of matching the cursor's actual
owning Slate user, so the event was discarded before the cursor ever ran. `InjectMouseMove` /
`InjectMouseButton` were worse than they looked: the 7-argument `FPointerEvent` constructor
hardcodes the user index to 0 *inside SlateCore* (`FInputEvent(InModifierKeys, 0, false)`,
Events.h:730), so "not passing a user" was never neutral.

**This is a different mechanism from #24.2.** That one is a LAYER mismatch -- `InjectKey` enters
below the Slate pre-processor chain, so no pre-processor of any user sees it. This is the RIGHT
layer with the WRONG USER: the chain runs and the handler declines the event. Treating them as
the same trap costs you the fix.

Fixed:

1. **Resolve, do not assume.** `FAgentInput::ResolveSlateUserIndex` picks the user whose FOCUS
   PATH contains the game viewport widget (`FSlateUser::IsWidgetInFocusPath` -- that is the user
   whose input the game is actually routing), then `GetUserIndexForKeyboard()`, then Slate's
   cursor user, validating each candidate against `GetUser()` so a fallback can never hand back
   an index nothing owns. Every Slate-path inject in the plugin now goes through it, including
   `NavigateUI`, which had its own second-best rule.
2. **An explicit target, because resolution cannot cover the real case.** Slate's pre-processor
   registry is private and has no public enumeration, so we cannot ask "which user owns this
   analog cursor" -- only the caller knows. `uap input axis <Key> <v> --user <N>` targets one
   Slate user; `InjectAxis` / `InjectGamepad` take a `SlateUser` parameter. An explicit user is
   an explicit LAYER: only the Slate route carries a user index, so `--user` selects it and
   deliberately does NOT fall through to the viewport route.
3. **The failure is LOUD.** A `--user` Slate has no registered user for is REFUSED with the
   registered indices listed, with all three parts of the house rule (#17 / "Adding a verb?"):
   it names the mismatch and cites `AnalogCursor.cpp:192`, it says why the obvious retry (drop
   the flag) is wrong -- that route never enters the pre-processor chain at all and answers `ok`
   -- and it gives the exact remedy. A silent discard is worse than a missing verb: a missing
   verb 404s and somebody notices.
4. **The route is reportable.** `input axis` and `input status` now carry
   `route: slate|viewport` (plus `user_index`), so which layer a hold is driving is readable
   instead of assumed. A hold releases on the same route it started on -- recentring an axis on
   the other route would leave the first one latched.

Audit of the other injection paths, per the same ticket:

- `InjectMouseMove` / `InjectMouseButton` -- same defect via the engine's 7-arg `FPointerEvent`
  ctor. **Fixed** (8-arg overload + resolved index). Both also built their `PressedButtons` set
  as a temporary while `FPointerEvent` stores a POINTER to it; hoisted to a named local.
- `InjectKey` / `InjectAxisKey` (game-viewport route) -- **no Slate user index exists here**, so
  nothing to fix. They do hardcode `GetDefaultInputDevice()`, which is the analogous assumption
  one layer down: a second local player's device would need
  `IPlatformInputDeviceMapper` lookup. Left alone -- the route targets the active game viewport
  and its first local player by construction, which is what every current verb wants.
- `IsKeyDown` uses `GetFirstPlayerController()`; `AgentSampler` and `AgentUIReader` do the same.
  Player 0 only. Left alone, flagged here.
- The hold registry is keyed on `FKey` alone, so the same axis held for two different Slate users
  would collide on one entry. It now stores the route with the entry; multi-user holds of the
  same key are still not supported and would need a composite key.
- `InjectXRButton` routes to `InjectKey` (viewport) -- unaffected. `InjectXRControllerPose` does
  not go through Slate at all.
- Editor-side `NavigateUI` already used `GetUserIndexForKeyboard()` rather than a literal 0; it
  now shares the one resolver so there is a single rule instead of two.

Changes C++, so a project needs a **plugin rebuild** (`Restart-Editor.ps1`) and a re-sync of its
vendored plugin copy. The CLI half (`--user`, the relayed refusal, `route` in the output) is live
on pull; `--user` against a plugin that predates the parameter is the only combination that needs
the rebuild.

## 27. `uap rc <Func> key=value` silently DOWNGRADED a numeric-looking string -- FIXED

Found live on Project Broken Wings, 2026-08-28 (ClickUp 86ak7kcm7).

```
uap rc InjectGamepad Button=FaceBottom bPressed=true SlateUser=9
{"ok": true, "result": true}
```

`ok`, no refusal -- **and the Slate user was never set**. Sending `SlateUser="9"` refuses
correctly ("Slate has no registered user 9..."), so ONLY numeric-looking strings were
swallowed, which is exactly what made it invisible.

The chain, and note that every link behaves reasonably on its own:

1. `cli._coerce` turns the shell text `9` into the JSON number `9` -- it has to guess,
   because `uap rc` receives untyped shell text.
2. RemoteControl binds the argument struct BY JSON TYPE. A number does not bind to an
   `FString` parameter, and RemoteControl does not refuse -- it leaves that field at its
   zero-initialised default.
3. The plugin reads `""`, which is its documented "no explicit user -- resolve it yourself"
   value (#26), and takes the auto route.
4. The auto route succeeds. `ok: true`.

**This is a CLASS, not an instance.** Any `FString` parameter given a numeric-looking value
has the same hole (`KeyName=1`, `TabId=2`, `Name=404`), and the mirror case -- a key the
function does not declare at all -- is dropped just as silently, so a typo'd parameter
"succeeds" having sent nothing.

Three fixes were on the table. `--user` on `uap rc` patches the instance and leaves the class;
making the plugin distinguish "absent" from "empty" costs every project a rebuild and *still*
leaves the class (it only helps this one parameter). What shipped fixes the class with no
plugin change at all:

1. **Encode against the DECLARED type, do not guess.** `uap rc` reads the target function's
   parameter types from the editor's own RemoteControl preset (#28) and encodes each
   `key=value` accordingly: `FString` stays a string, `float` becomes a number, `bool` becomes
   a bool. No table of signatures is maintained anywhere -- the types come from the compiled
   binary's reflection data.
2. **An undeclared parameter is REFUSED**, with the function's real parameter list, instead of
   being dropped.
3. **A remaining guess is REPORTED.** Enums bind by name or by index so there is no single
   right encoding, and a contract that cannot be read leaves the old heuristic. When the
   heuristic actually RETYPED the caller's text, the result carries
   `coercion: {guessed: [...], note: ...}` naming the escape hatch that carries real JSON
   types: `uap rc <Func> '{"SlateUser": "9"}'`.
4. **`input axis --user N` refuses** when this editor's plugin copy has no `SlateUser`
   parameter, rather than sending it and having it dropped (#28).

CLI-only -- live on pull, no plugin rebuild.

## 28. CLI/plugin skew was only ever discovered by FAILING -- FIXED

#23 taught the CLI to translate a RemoteControl 404 into "your plugin copy is behind". That is
REACTIVE: it fires after a verb has already failed, and only for the verbs someone remembered
to route through `_rc_require`. It also cannot see the worse gap. When a verb EXISTS but is
missing a PARAMETER -- `HoldAxis` before `SlateUser` (#26) -- there is no 404 at all:
RemoteControl accepts the call, drops the argument it cannot bind, and the plugin runs its
default behaviour and reports success. Skew with no error is the silent wrong answer again.

`uap status` now reports the gap UP FRONT, in the call every documented workflow starts with:

```json
"contract": {"state": "current", "checked_verbs": 37, "missing_verbs": [], "missing_args": {}}
```

**Both sides are DERIVED. Nothing here is a number anyone has to remember to bump** -- which
matters, because a stamp that reports "up to date" while being wrong is worse than no stamp:

- *expected* is parsed from the `UFUNCTION` declarations in this repo's own
  `Plugin/Source/**/Public/UAPAgent*Subsystem.h`. That header IS the newest plugin; a project's
  copy is a copy of it. Change the header and the expectation moves in the same commit.
- *live* is read from the editor's RemoteControl preset (`GET /remote/preset/UAP_Preset`),
  which RemoteControl builds from the COMPILED binary's reflection data -- including each
  argument's name and declared type. It is the same route `_rc_call` uses, so it cannot
  disagree with the calls the CLI makes. It is a plain RemoteControl endpoint, not a plugin
  verb, so **old plugin copies answer it too** -- which is the whole point.

The plugin's own `GetPluginVersion()` is deliberately NOT the signal. It is a hardcoded
`TEXT("0.0.1")` in two .cpp files that has never been bumped across every verb added since the
first release -- it reported "0.0.1" from a copy predating `StartPIEMode`, `HoldAxis` and the
sampler alike. It stays in `uap status` as an informational build string and decides nothing.
Making it accurate would need a plugin edit, a rebuild in every project, and would still be
forgettable; the probe is exact, per-parameter, and cannot be forgotten.

Degradation is deliberate and one-directional: no header (a non-editable install), no editor,
or a RemoteControl that will not answer all produce `state: "unknown"`, never `"current"`, and
the CLI behaves exactly as it did before the check existed. `_rc_require`'s 404 translation
stays as the backstop.

Two things are reported but are NOT skew: a verb the editor has and this checkout does not
(`plugin_ahead` -- that project rebuilt from a newer commit; nothing breaks), and a parser
that finds nothing (`unknown`, with the reason).

CLI-only -- live on pull, no plugin rebuild. **Zero change under `Plugin/Source/`.**

## 29. `uap pie start` returned before PIE was live; agents ended their turns on it -- FIXED

Was: `uap pie start` returned as soon as the play session was QUEUED. Observed three times in one
day (2026-08-28), by a human, across different agents: the agent, not knowing how to wait, invented
its own waiting strategy -- typically a background watcher -- and **ended its turn**. PIE then ran
live and unattended with nobody at the controls. In one case a Project Broken Wings aircraft flew
into a building. The user's words: "uap starts and agents are waiting for something like as if they
dont know it started".

`uap pie wait <seconds>` already existed and blocks correctly. Nothing at the point of failure made
the caller use it.

**A partial fix shipped that morning and was not enough.** Commit `cb8b52b` (#25) added
`queued: true, confirmed: false, next: "uap pie wait <seconds>"` to the start response. All three
incidents happened AFTER it. Two things explain that, and both are worth more than the bug:

1. **A response field does not only inform -- it implies a SHAPE.** `queued` implies a queue you
   come back to; `confirmed: false` implies confirmation arriving on its own schedule. Together
   they describe an ASYNC JOB, so an agent did the correct thing for async work -- registered a
   watcher, ended the turn -- for an operation that takes **1-5 seconds**. Nobody builds watcher
   infrastructure around a two-second call deliberately; the response told them to. The fields
   were accurate and still wrong, and they were louder than the `next:` hint sitting beside them.
2. **Response-field guidance fixes FAILURES, not wrong-but-confident behaviour.** Every case where
   it worked in this repo (the `--mode vr` refusal, the skew message, `route: slate|viewport`)
   reached an agent already in a failure state, hunting for why. This one reached an agent
   confidently proceeding. Nothing in a response was going to make it stop and read. **A hint is
   not a default.**

A contributing factor, and the one self-inflicted trap in this file: #12 correctly says never
tight-loop `uap exec` during a PIE transition (it re-enters the game thread and hard-crashes the
editor), and said it with no mention of `pie wait`. "Do not poll" plus "PIE is not up yet" reasons
straight to "wait for a callback" -- the background watcher, arrived at correctly from two true
statements our own docs stated apart.

Fixed (CLI + MCP only -- **no change under `Plugin/Source/`**):

1. **`uap pie start` BLOCKS by default** until the play world is live, bounded by 60s
   (`--timeout` / `$UAP_PIE_START_TIMEOUT`). It reuses the same wait `pie wait` uses
   (`_pie_wait_for_live`, polling `IsInPIE` over RemoteControl) -- one notion of "PIE is live", not
   two. `--mode vr` waits identically; an unattended VR Preview is the same incident with a headset
   attached.
2. **The async vocabulary left the default path.** A blocking start answers `playing: true` +
   `waited_seconds`, exactly as `stop` answers `stopped: true` + `waited_seconds`. Keeping
   `queued`/`confirmed` there would have preserved the misleading shape after the behaviour was
   fixed. `waited_seconds` also quietly conveys "this is a short synchronous call", and makes an
   abnormally long start visible instead of invisible.
3. **`queued`/`confirmed` survive exactly where they are TRUE:** under the explicit `--no-wait`,
   and on the timeout path, where a session really is outstanding.
4. **Timeout fails loudly**, never a cheerful ok: it names the signal that did not turn true
   (`IsInPIE`), says the editor is NOT idle and the queued session may still come up afterwards,
   and gives the remedy (`uap pie stop`, then retry, or raise the bound).
5. **The MCP twin (`tools/pie.py` `pie_start`) got the same treatment** -- it had the identical
   shape -- blocking on `GetPIEPhase` until a live phase, with `wait: false` as the opt-out. Its
   registry schema carries both. No other caller relied on the immediate return: nothing in
   `reporting/` starts PIE, and `report finish` only ever STOPS it.
6. **Docs state all three facts together** (`agent-testing/agentplayertest.md`,
   `agent-testing/AGENTS-snippet.md`, `docs/agent-testing.md`, `docs/capabilities.md`, `uap help`):
   do not tight-loop `exec` during a transition; DO use the blocking wait, which `pie start` now
   does for you; and **never end a turn with PIE running** -- stop PIE and release the lease first.
   The third was written nowhere before this.

**Never end a turn with PIE running.** `uap report finish` auto-stops PIE unless you pass
`--keep-pie` (and confirms the teardown, #25), so an agent that always finishes its report never
leaves a session live. That covers the common case but not all of it: a run that ends early, errors
out, or deliberately passes `--keep-pie` still needs an explicit `uap pie stop`.

## Status

Items 1-9, 11, 13-23, 26-29 resolved (1 and 5 doc fixes; 2, 3, 4, 7, 8, 9, 14 code changes; 6 reporting;
11 config pin; 13 coordination lease; 15-22 from the 2026-08-27 verification session). Items 10 and
12 are guidance -- both are engine-side crashes surfaced through `exec` (a DataTable exporter bug;
game-thread re-entrancy during PIE transitions).

Verified live against a rebuilt editor on 2026-08-27: 15 (a held `W` sustained for a full 10s;
analog `OculusTouch_Left_Thumbstick_X -1.0` produced VEL=350), 17 (13 real helper names), 19 (log
ring), 18, 20 (VR preview correctly REFUSED with "no HMD connected" and did not fall back to flat
PIE), 21 (121 samples in 2s at 59.7Hz, zero deltas while stationary). Item 16 is covered by unit
tests only -- a transport reset is not reproducible on demand.

Item 22 was found by that same run and is FIXED but NOT yet re-verified live. It changes C++, so
it needs a **plugin rebuild** (via `Restart-Editor.ps1`) and a re-sync of the plugin copy vendored
into the game depot (P4 CL 1734). Its `log since` half is CLI-only and live on pull.

Item 23 is CLI-only (covered by unit tests; live on pull, no rebuild) and item 24 is guidance.

Item 25 is FIXED but NOT yet re-verified live -- it was written while both editors on the machine
were in use by other sessions. Its CLI half (confirmation, the `lease release` guard, the honest
`report finish`) is live on pull and covered by unit tests. Its plugin half (`StopPIEEx`,
`IsPIEInProgress`, the queued-start cancel) changes C++, so it needs a **plugin rebuild** via
`Restart-Editor.ps1` plus a re-sync of the vendored plugin copy. Live verification recipe is in
"Verifying the PIE-stop fix" in `docs/agent-testing.md`.

## 30. `--project` could not tell the editor from a `-game` client of the SAME project -- FIXED

Was: node selection for Python remote-exec matched on `unreal.Paths.get_project_file_path()`
containing `--project`. That is a PROJECT identity, not a PROCESS identity.
`launch_2p_standalone.ps1` starts `UnrealEditor.exe -game` clients of the project under test;
those clients answer the same multicast discovery and report the same project file path, so the
project filter matched them just as well as the editor. Whichever answered first won.

Why it was expensive rather than merely wrong: a `-game` process has no editor world and no
editor subsystems, so `unreal.get_editor_subsystem(...)` returns `None` instead of raising. The
call came back `ok`, carrying `None`, and read as a transient editor glitch. On 2026-09-02 a
two-client hub-occupancy verification was worked around on that basis and a reading taken
afterwards was silently invalidated. Evidence is in the client's own log
(`Saved/Logs/Standalone_Context_2.log`): the selection probe's
`../../../../SchoolsOutVR/SchoolsOut.uproject`, then `es: None` / `gw: None`.

Fixed, in three parts:

1. **The editor is the only implicit target.** Discovery now probes every node that answers for
   its identity -- project, role (`editor` / `game`), pid, command line -- and selects only a
   node whose role is `editor`. This needs no change at any call site: every verb in the CLI
   already meant the editor. "First responder wins" is gone from the no-`--project` path too;
   the first responder is as likely to be a client as the editor.
2. **The wrong target is loud and NAMED.** When nothing matches, the refusal is
   `UE_WRONG_INSTANCE` listing every process that did answer (`pid 53164 role=game
   project=SchoolsOut.uproject cmdline='... -game -DevAuthToolName=Context_2 ...'`) and the flag
   that would target it on purpose. A node that will not identify itself is never selected
   either. There is no path left on which a non-editor returns a confident empty answer.
3. **`--instance` and `uap instances`** for the case where you DO mean the client:
   `--instance pid:53164`, `--instance Context_2` (substring of the command line), or the
   default `editor`. `uap instances` lists every answering process and marks which one verbs
   will select. `uap exec` now also stamps `target: {pid, role, project}` on its response, so
   "which process answered this" is readable from the answer instead of inferred.

Cost: one extra remote-exec round trip per call to identify the node. With `--project` set --
the normal path through every project's `uap.ps1` -- that probe already happened, so the normal
path is unchanged.

CLI-only. No plugin change, no rebuild, no change under `Plugin/Source/`. Covered by
`tests/test_instance_targeting.py`.

## 31. An editor-only Python call KILLS a `-game` client outright -- GUIDANCE (+ guard rail)

**Guard (17tm466fbe0, 17tm467ju8a):** `uap exec` / `exec-file`, and a `py ...` command sent with
`uap console` / `rc ExecuteConsoleCommand` / `rc-batch`, refuse editor-only names when `--instance`
is a `-game` client. Nothing is sent; the message names what to call instead. A `.py` path that
only the engine can resolve is not scanned.

Not a `uap` defect, but the thing that made #30 expensive, and worth knowing before anyone
deliberately targets a client with `--instance`.

**`unreal.EditorLevelLibrary.get_editor_world()` executed inside a `UnrealEditor.exe -game`
process ends that process immediately.** No crash report, no assertion, no clean-shutdown
line -- the log simply stops at the deprecation warning the call emits before it runs.
`GEditor` is null outside the editor and the call dereferences it.

Isolated live on 2026-09-02 against a throwaway `-game` client, one statement at a time:

| Statement run in a `-game` client | Result |
|---|---|
| `print('alive')` | returns, process survives |
| `unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)` | returns `None`, process survives |
| `unreal.SystemLibrary.execute_console_command(None, ...)` | runs, process survives |
| `unreal.EditorLevelLibrary.get_editor_world()` | **process gone, no crash dump** |

The same call against the editor is harmless -- it is the supported use.

So `uap exec` cannot itself kill the thing under test; the CODE it carries can, if that code
assumes an editor and the target is not one. That is exactly what happened on 2026-09-02: the
targeting defect (#30) put an editor-shaped script into a `-game` client, and the third
statement of that script took the client down mid-test. The reading taken 13s later was
therefore taken against a process that no longer existed.

Two things follow, both now in place:

1. #30's editor-only default removes the accidental case entirely -- an editor-shaped script
   can no longer land in a `-game` client without `--instance` being passed on purpose.
2. When the target DOES die mid-exec, the transport now says so by name -- "The process this
   call was running on has gone: pid 53164 role=game ... any reading taken after it is not
   evidence" -- rather than reporting it as "nothing matched", which is the same class of
   confidently-wrong answer #30 was about. Covered by
   `tests/test_instance_targeting.py::test_a_target_that_dies_mid_exec_is_reported_as_gone`.

When you genuinely need state out of a `-game` client, use runtime APIs: `os.getpid()`,
`unreal.SystemLibrary.get_command_line()`, and
`unreal.SystemLibrary.execute_console_command(None, "<cmd>")` (console commands registered as
`FAutoConsoleCommand` dispatch fine with a null world). Anything under `unreal.EditorLevel*`,
`unreal.EditorAsset*` or `get_editor_subsystem(...)` is either useless or fatal there.

Items 27, 28 and 29 are CLI-only -- live on pull, **no plugin rebuild and no change under
`Plugin/Source/`**. (Item 29 also changes the MCP server's `pie_start`.) Item 28's contract preflight was verified live on 2026-08-28 against a
freshly rebuilt School's Out editor: `uap status` returned
`"contract": {"state": "current", "checked_verbs": 37, ...}` while `plugin_version` still read
the stale `"0.0.1"` -- the two answers side by side, which is the point.

Item 29 is covered by unit tests (`tests/test_cli_pie_start_waits.py`, plus the MCP twin in
`tests/test_pie_tools.py`) and NOT yet verified live: it was written while both editors on the
machine were in use, and verifying it means starting PIE. The live check is one command --
`uap pie start` must return `playing: true` with a non-zero `waited_seconds` a few seconds later,
and `uap pie start --no-wait` must return at once with `queued: true`.

## 32. `uap exec` returned ANOTHER caller's output, with `ok: true` -- FIXED

On 2026-09-25, twice, on a workstation running five agents against one editor, `uap exec`
returned this for a script that printed nothing of the sort:

```json
{"ok": true, "output": ["hello\n"]}
```

An identical re-run was correct. The call did not fail; it succeeded with somebody else's
answer, which is worse than any error -- an agent reading engine state to decide whether a fix
worked gets handed a different call's result and believes it.

**Why it was possible.** Remote-execution discovery is machine-wide multicast on UDP 6766, and
`open_connection` is a multicast datagram advertising a TCP port for the editor to connect back
to. Every remote-exec node on the box sees it. The real editor honours the datagram's `dest`
(engine `PythonScriptRemoteExecution.cpp`, `PassesReceiveFilter`), but nothing on the wire
forces that, and the connect-back is an ordinary TCP connection to an advertised port. So
"the first process that connected to my port" was never the same fact as "the editor I
selected" -- and `_read_command_result` returned the first `command_result` it read without
checking who sent it.

**What crossed them was this repo's own test suite.** `tests/test_python_remote_exec.py` used
to start a fake editor bound to the real multicast port that answered every ping on the machine
and every `open_connection` regardless of `dest`, replying `success: true` with the canned
output `"hello\n"`. Running `pytest` here therefore raced every concurrent `uap exec` on the
box and won whenever its in-process connect-back beat the editor's game-thread tick.

**Fixed** by checking the correlation that was already on the wire in both directions: the
reply's `source` must be the node we addressed and its `dest` must be us. A foreign reply is
refused, never returned, and `UE_CROSSED_RESPONSE` names what answered. The fake editors in the
tests now answer only an allowlist of node ids the test created, so the suite can never again
answer another process's discovery.

This also closed a hole in TARGETING, not just in reading: `_probe_node` is a command exchange,
so a node that hijacked a connect-back could answer the identity probe addressed to a different
node and have its project/role recorded as that node's.

**If you see `UE_CROSSED_RESPONSE`:** something else on the machine is answering remote
execution. Check with `uap nodes`, and check whether anyone is running this repo's test suite.

## 33. The exclusive lease was not exclusive -- FIXED

Agent `skylight` held the exclusive lease with ttl 600; `ladderproof` was granted exclusive 147s
later, while that lease was live and unexpired, and skylight's PIE session died under it. It
found out only because a later `pie stop` reported `was_playing: false`.

The FIFO wait queue (`18b4fdc`) did NOT cause this. Every line of `_acquire_filelock`, `_load`
and `_save` dates from the original lease commit `f558f19`, and a probe against pre-FIFO and
post-FIFO checkouts grants the intruder identically on both.

**Cause.** Two reads that could not tell "the answer is no" from "I could not read the answer":
`_save` used `write_text`, which truncates then writes, so a reader could catch the file empty
or half-written; and `_load` turned any parse error into a blank state whose `exclusive` is
None -- "the lease is free". The reader then granted itself the lease and saved that over the
real holder. The holder's lease did not expire, it was deleted.

Note the shape it shares with issue 32: a lookup that fails OPEN where it must fail closed.

**Fixed**: `_save` is atomic (`os.replace`); `_load` retries a present-but-unparseable file and
then raises `LeaseStateUnreadable` (a MISSING file still means genuinely free);
`_acquire_filelock` raises `LeaseUnavailable` instead of giving up the mutex and proceeding
unprotected; `_release_filelock` removes the lock only while it is still ours, so one broken
lock no longer cascades. `uap lease` renders these as a structured `coordination_unsafe`
refusal stating that nothing was granted or released.

## 34. A uap traceback can be swallowed entirely by the PowerShell tool -- GUIDANCE

Running `uap` through an agent harness's PowerShell tool can wrap native stderr into a
`NativeCommandError` and discard the message, so a Python traceback from the CLI arrives as an
empty failure. It looks exactly like a silent hang or a broken editor, and it has already cost
one investigation.

`AGENTS.md` in School's Out VR warns about this for builds; it applies to every `uap` call.

**If a `uap` command fails with no output, re-run it through a shell that does not reinterpret
stderr** -- e.g. Bash invoking `powershell -NoProfile -File uap.ps1 ...` -- and the traceback
appears. Do not conclude the editor is down, or the verb missing, from an empty failure.

## 35. The mandatory broad log sweep answered "clean" for a window it never read -- FIXED

`AGENTS.md` in School's Out VR makes a broad Error/Warning sweep MANDATORY before an agent
finishes a task, and says silence reads as "did not look". Both documented ways into that sweep
returned zero for a window that really did contain errors, and both returned `ok: true` while
doing it, so an agent following the documented method made a FALSE statement while doing exactly
as instructed. The project's `AGENTS.md` had to suspend its own rule against shell-tailing logs
and tell agents to read `Saved/Logs/<Project>.log` instead (ClickUp 17tm466fydg).

Measured over one PIE session, cursor 2779 to 27740: `log since <c> --verbosity Error` returned
0, `--verbosity Warning` returned 0, and re-sweeping in 4000-line chunks returned 0. The raw log
for that period held 35 Warning and 13 Error records, including `M_JanitorSkin` failing material
translation and six `LogClass` uninitialised-property errors.

**Three independent causes, not one.** The verbosity filter itself is correct -- that was ruled
out first, live: against a fresh editor `--verbosity Error` returned 14 records and
`--verbosity Warning` 46.

1. **The capture is a fixed-size ring and truncation was invisible.** `FAgentLogCapture` keeps
   `LogBufferCapacity` records (4096 by default, `UAPAgentSettings.h:17`) and `ReadSince`
   silently returns only what survives; `GetLogsSince` reports no floor, and `OutCursor` is the
   last MATCHING record, so nothing in the answer hints that 21,000 records of the requested
   range had been overwritten. A PIE session logs several times the capacity, so a cursor taken
   before the action always points below the floor. Checked against a real 17,793-line session
   log: of 143 Error and 246 Warning lines, only 38 and 139 fall inside the last 4096 lines --
   and `M_JanitorSkin` (line 1284) and all six `LogClass` errors (1392-1404) fall outside, which
   is exactly the set the sweep reported as absent.
2. **`--grep` matched only `message`.** `--grep "Error|Warning"` is the documented broad sweep,
   but a record whose VERBOSITY is Error and whose text does not contain the word was invisible
   to it. Measured live on one window of 35 Error/Warning records: message-only matching found
   17 and missed 18, e.g. `[Warning] LogFileManager: DeleteFile was unable to delete ...`.
3. **A cursor does not survive an editor restart.** The ring is rebuilt at subsystem init, the
   editor is shared, and any agent may bounce it with `Restart-Editor.ps1` mid-task -- after
   which the old cursor is past the head of the new capture and `log since` answers `count: 0`
   for a window it never looked at. Observed live during the fix: the capture's cursor went 3413
   to 1798 across a restart another agent performed.

A fourth defect kept even a SUCCESSFUL sweep out of the evidence: `record_call` harvested log
lines only for the MCP tool names `log_since` / `log_tail`, while the CLI records the same read
as `log:since` / `log:tail`, so the report's "Log warnings/errors" panel stayed empty for every
`uap log` an agent ran -- the opposite of the reason `AGENTS.md` tells agents to use it.

**Fixed (CLI-side, live on pull -- no plugin rebuild).** `log since` / `log tail` now report
`dropped` and `oldest_cursor` on every read, and set `truncated` + a `warning` when part of the
requested window had been evicted, or `stale_cursor` + a `warning` when the cursor is ahead of
the capture's head. `dropped` is exact rather than estimated: cursors come from a single
`NextCursor++` so they are contiguous, and the oldest surviving record with cursor > `after`
gives the count directly. It costs one extra RC call only when the main read cannot already
prove contiguity. `--grep` now matches verbosity + category + message. `record_call` accepts
both spellings of the log verbs.

**Not fixed by that, and deliberately so: the ring is still 4096 records, so a whole-session
sweep still does not fit.** The fix makes the gap VISIBLE, not absent. Raising
`LogBufferCapacity` under `[/Script/UnrealAgentPlayer.UAPAgentSettings]` in the project's
`Config/DefaultEditor.ini` needs no rebuild (it is a `config=Editor` `UDeveloperSettings`), only
an editor restart, and 32768 covers the session measured above.

**Still open, plugin-side (each needs a rebuild):** `GetLogsSince` should report the retained
floor and the true head itself, so the CLI needs no probe round-trip; `OutCursor` should be the
head rather than the last matching record, because a filtered read hands back a cursor BEHIND
the head and a chained sweep then re-reads lines it already reported; and
`UAPAgentSettings::bCaptureVerboseAndBelow` is declared but never read, so `FAgentLogCapture`
stores Verbose and VeryVerbose records unconditionally -- measured at 798 of 3413 records, 23%
of the ring spent on records no default read will ever return.

## 36. `--lines` truncated the log window from the NEWEST end, in silence -- FIXED

The second way the mandatory broad sweep lied, found immediately after #35 shipped and worse
than any single cause in it, because it **hides the records an agent just caused** (ClickUp
17tm466fz6a).

`--lines` was passed straight through as `GetLogsSince`'s `MaxLines`, and
`FAgentLogCapture::ReadSince`
(`Plugins/UnrealAgentPlayer/Source/UnrealAgentPlayerRuntime/Private/AgentLogCapture.cpp`) fills
that quota walking the ring from the **oldest surviving record forward**:

```cpp
for (int32 i = 0; i < Size && OutEntries.Num() < MaxLines; ++i)
```

So the cap does not narrow the window, it **decapitates it**. Measured over a 667-record window
(cursor 1869..2536):

| `--lines` | records returned |
| --- | --- |
| 200 | 1870..2131 |
| 300 | 1870..2491 |
| 500 | 1870..2527 |

**Every one reported `dropped: 0`, with no `truncated`, no `stale_cursor` and no `warning`** --
so it also partly voided the guarantee #35 had just established, which is that a clean read with
`dropped: 0` is worth what it says. The default was **200**.

The interaction with `--grep` is what makes it dangerous rather than merely surprising. `--grep`
runs CLI-side, AFTER the plugin has already applied the cap, so it searched only the oldest slice
of the window. A `--grep "PATROL ROUTE AUDIT"` over that window answered **`count: 0` while 10
matches sat in it** -- they were at cursors 2527..2536, past where the quota ran out. Agents had
taken to passing `--lines 30000` as a workaround, which is a sign the default was wrong, not a
sign they should type more.

**Fixed (CLI-side, live on pull -- no plugin rebuild).** `--lines` is now a **display cap**, not
a read bound:

* the window is **paged** (`_log_scan`) until the ring is exhausted, so one quota can no longer
  decide what is searched. Termination is exact rather than heuristic: `ReadSince` walks the
  whole ring and only breaks early on a filled quota, so a page holding FEWER records than the
  chunk **proves** the scan reached the newest record;
* `--grep` and `--verbosity` are applied across the **whole** window, so `count` is the complete
  match count and a filtered search cannot miss a match that the cap had thrown away;
* if more matched than are listed, the answer carries `count`, `listed`, `omitted` and
  `listed_end` plus a `warning` naming which end was dropped. The **newest** are kept by default
  -- an agent asking "what happened since cursor X" means the records its own action produced --
  and `--keep oldest` is there to say otherwise on purpose;
* `--lines` defaults to **2000** on `log since` (it stays 200 on `log tail`, where it is the
  window width and always was, and where the window cannot be decapitated because it is exactly
  N records wide);
* `--max-scan` bounds a runaway. Hitting it sets `scan_incomplete` **and** `truncated`, because
  that genuinely is a window only partly examined, and says `count` is a FLOOR.

Note the distinction the fix rests on: `truncated` still means **the sweep did not happen** (ring
eviction, a stale cursor, a bounded scan) and sends you to `Saved/Logs/<Project>.log`. `omitted`
means only the LISTING was shortened -- nothing was missed by the search -- and conflating the two
would send agents to the raw log for nothing and teach them to ignore the flag.

Cost: a sweep whose window fits in one page still costs one RC call. Paging is paid only when a
window really holds more matching records than a page, which is exactly when the old behaviour
was silently wrong.

## 37. `uap input hold` returned at once, so consecutive holds OVERLAPPED in silence -- FIXED

`uap input hold <Key> --seconds N` returns before the hold expires, and `AGENTS.md` tells agents
to use it **instead of** repeated `rc InjectKey` -- so the documented correct way to drive
sustained input misbehaved (ClickUp 17tm466fz3p).

**The non-blocking return is deliberate and stays.** The hold runs in-engine precisely so game
state can be read WHILE it is held, and the CLI round-trip is ~1s, so a blocking call could never
see the middle of a short window; `--wait` has always been there for the other case. What was NOT
deliberate is what happened next: the plugin keeps one hold per FKey (`UAPFindOrAddHold`,
`AgentInput.cpp`) and a second `hold` on a DIFFERENT key simply started alongside the first. A
caller reading the docs as "hold W for 3s, then hold A for 3s" got 3 seconds of W+A. It
contaminated a session -- a pawn drifted ~3500 cm off the plaza and the run was discarded -- and
it reads as the pawn being odd, not as a tool fault, because every call reported `ok`.

**Fixed (CLI-side).** Two changes, and silent overlap is the specific behaviour removed:

* the result says when the hold ends -- `ends_in_seconds`, `ends_at_epoch`, and a `note` saying
  it is STILL HELD. Before this it said only `seconds`, which reads as "it took that long";
* a hold on a different key while one is still running is **refused**, `overlap_refused: true`,
  naming what is down and its `remaining_seconds`. `--overlap` says you meant them simultaneous,
  which is a real request for two stick axes. Re-issuing the SAME key is not a conflict: that is
  the re-assert the verb exists for.

The check is two-stage so the normal path costs nothing. An on-disk ledger
(`<leases>/<project>.holds.json` -- a hold outlives the process that started it, so there is
nowhere else to put this) decides whether a conflict is even possible; only then is one
`GetHeldInput` paid for to check engine ground truth. The ledger can be stale in the
safe-to-proceed direction (PIE stopped, a `FlushPressedKeys`, another agent's `input release`),
and refusing a hold that is not really there would be its own false failure -- so when the two
disagree the engine wins and the ledger is dropped.

## 38. The report slot could be taken mid-run, and nothing said so -- FIXED (superseded by #49: slots are now per agent)

The report slot is **one per machine**: a single `~/.uap-reports/.active` pointer, and every CLI
call is a fresh process, so that file is the only thing saying which run is being written to.
`report start` overwrote it unconditionally and recorded nothing about who claimed it (part of
ClickUp 17tm466fz3v).

So when a second agent started a report over the same window, the first agent's later
`report note` / `assert` / `screenshot` resolved the pointer to the SECOND agent's run -- putting
one agent's evidence in another's report -- and once that one finished and cleared the pointer, to
nothing at all. Observed: a call answering a bare `no active report` partway through a session,
with nothing announcing it, and the report had to be restarted while another agent held the editor
for about an hour running its own report over the same window. The displaced run was never even
marked: it sat `status: running` for good with its pointer gone. **Two agents verifying at once did
not collide loudly, they collided quietly.**

**Fixed (CLI-side).**

* The pointer is JSON and records the claiming `--agent` token, pid and time. An old bare-path
  pointer is still read, so a checkout mid-upgrade does not mistake one for an empty slot.
* `report start` **refuses** when a RUNNING report is held by a different agent token:
  `ok: false, busy: true, held_by: <token>`, and the holder's report is left untouched.
  `--takeover` is the deliberate override for a slot left behind by a dead session.
* A take that does go through -- `--takeover`, or no token on either side, since this harness has
  no reliable auto-identity and refusing would break the single-agent case -- **closes** the
  displaced run as `incomplete`, stamps `superseded_by`, appends a note saying nothing below that
  line was recorded, and renders its HTML. Its evidence survives, and the take is declared in the
  `warning` of the answer.
* A write against someone else's slot is refused by name rather than misfiled, and a stranded call
  gets `superseded` plus an error naming the run that lost the slot, when it lost it and to whom
  -- instead of a bare `no active report`, which reads as "you forgot to start one".
* A start with no `--agent` token carries a `hint`, because without one nothing can stop the next
  agent's start from taking the slot.

**Still open:** identity is only as good as the token. With no `--agent` on either side there is
nothing to compare, so the take proceeds. `AGENTS.md` should say to pass one on every report call,
the same way it already does for the editor lease.

## 39. `uap input` only reached the first PIE world, and uap took the human's window and mouse -- FIXED

Two problems, one owner rule (2026-11-11): agent testing must never steal the human's mouse, keyboard or
foreground window, and every client must be drivable without it.

* **Every input verb acted on the FIRST game world**, so a net client of a multi-client PIE could not be
  driven [ClickUp 17tm466z4a6]. Fixed: a trailing `Client` argument ("" = first world as before, "N" = PIE
  instance, "all") on the input / hold / release / click / read-ui UFUNCTIONs, `--client` in the CLI, and
  `uap input clients`. A hold remembers its world and is re-asserted there each tick.
  `--instance Context_2|pid:N` reaches a `-game` standalone on its own `-UAPRCPort`.
* **uap raised windows and moved the real cursor**: `FocusEditorWindow` (TOPMOST bounce, BringWindowToTop,
  AttachThreadInput, SetForegroundWindow), a persistent `ForegroundLockTimeout=0` write at module startup (it let
  any background process jump in front of the user; a leftover 0 is restored to the 200000 ms default),
  `FSlateApplication::SetCursorPos` and `APlayerController::SetMouseLocation` (both end in the OS cursor), and a
  browser window opened by `report finish`. All removed except the browser window, which owner 2026-12-15 re-allowed (browser pages are fine): `report finish` opens the report by default; `--no-open` / `UAP_REPORT_NO_OPEN=1` / `UAP_NO_BROWSER=1` opt out. The
  editor's 3 fps not-foreground throttle is switched off in memory for the PIE session instead of by taking focus.

**BREAKING (plugin):** 13 UFUNCTIONs gained a trailing `FString Client` parameter, `FocusEditorWindow` was removed.
Requires a plugin re-sync + rebuild in every project. The CLI refuses `--client` against an older plugin copy rather
than silently driving client 0.


## 40. Every verb with `--instance pid:N` failed against a `-game` standalone: the runtime subsystem never existed -- FIXED

`uap rc|input|read-ui|exec ... --instance pid:N` against a `-game` client answered `Unable to resolve the preset`
(404) or `this editor's plugin has no HoldKey / ListClients`, and `GET /remote/presets` returned `[]`. [ClickUp 17tm466fxv7]

* **Cause:** `UnrealAgentPlayerRuntime` loads at `PostEngineInit`. In a `-game` process `UGameEngine::Init` has already
  created the GameInstance and collected its subsystems by then, so `UUAPAgentRuntimeSubsystem` (whose `Initialize`
  registers `UAP_RuntimePreset`) was never instantiated - only its CDO existed. In PIE the class exists before the
  game instance, so PIE was never affected.
* **Fix (plugin):** the module builds the subsystem by hand on the live GameInstance in `StartupModule` (and from
  `OnPostWorldInitialization` for a game instance created later) through new `InitializeRuntime()` /
  `ShutdownRuntime()`, which `Initialize` / `Deinitialize` now also call. No-op where the engine already made one
  (PIE) or when there is no game instance. `#if !UE_BUILD_SHIPPING`; the module is a DeveloperTool, so none of
  it is in a Shipping build. Confirmed by the client log line `Standalone game instance had no
  UAPAgentRuntimeSubsystem (module loaded after it); created one by hand.` and `GET /remote/presets` listing
  `UAP_RuntimePreset`.
* **Fix (CLI):** a verb whose `--instance` is a standalone `-game` client (role `game`) no longer queues behind the
  EDITOR's rebuild wait, another agent's exclusive project lease or the machine lock - none of them protect that
  process, and `uap input clients --instance pid:N` hung for as long as another agent held `lease acquire
  exclusive --reason pie`. Same reasoning as `screenshot --window`. `--instance` now also routes `sample` and `log`
  (they were editor-only). Pointing `--instance` at the editor still goes through the guards.
* Still needs `-RCWebControlEnable -UAPRCPort=<n>` on the client's command line (`launch_2p_standalone.ps1` does).
  Each client needs its OWN port: two clients on the same `-UAPRCPort` answer from whichever bound first.


## 41. `uap input hold` could not hit a timing window under ~1.5 s -- FIXED with `input sequence`

`hold` starts counting when the CLI call lands in the engine, and the CLI-to-engine hop added 0.2-0.6 s of jitter,
so agents could not schedule a jump 0.85 s into a run, a vanishing platform or an obstacle gap; Cloud Race testers
faked jumps with in-engine `ACharacter::Jump` calls. [ClickUp 17tm466zqax]

* **Fix (plugin + CLI):** `uap input sequence "hold W 0-2.0s; press SpaceBar at 0.85s"` ships the whole script in ONE
  call and the plugin plays it in-engine from a core ticker against the client's world time
  (`RunInputSequence` / `GetInputSequenceLog`, both on the editor and runtime subsystems). Every offset is relative to
  arrival (or to `--at`), so the round trip no longer matters; a step fires on the first tick at or after its time
  (error 0 .. one frame, never early) and the engine records when each one actually did (`input sequence-status`).
* A plugin without `RunInputSequence` is named as skew by the CLI (sync + rebuild the project); nothing falls back to
  CLI-timed holds, because that answers a different question.
* Not covered: aligning the script's 0 to a GAME event (a platform that starts vanishing at an unknown moment). Start
  the script from an in-engine trigger instead, or read `arrival_world_time` and use `--at` against a world time you
  derived from game state.


## 42. `uap screenshot` could not capture the level editor viewport, and a pose set elsewhere hit another pane -- FIXED

`uap screenshot` with no PIE failed with *"CaptureViewportWithUI renders on the next game frame, but an idle
editor viewport never renders one"* (and `HighResShot` did nothing on an unfocused editor), so any non-gameplay
visual check (lighting, materials, placement, map building) either started PIE or fell back to a `SceneCapture2D`
hack. Separately, a pose set with `UnrealEditorSubsystem.set_level_viewport_camera_info` and a capture taken in a
second call hit DIFFERENT panes in a multi-pane layout, with both calls reporting success (one "regression" of 28
per channel was entirely fictitious; the real figure was 2.5). [ClickUp 17tm466fv84, 17tm466ft2k]

* **Root cause 1:** the no-PIE fallback was `FScreenshotRequest::RequestScreenshot`, which is serviced when a LATER
  frame renders. An idle, non-realtime or unfocused editor does not render one. It was never a focus problem and
  never needed the 3 fps throttle changed.
* **Root cause 2 (not what the ticket guessed):** the active pane does not "drift" between calls. The two APIs
  simply choose differently: `UUnrealEditorSubsystem::GetViewportClient` returns the first PERSPECTIVE client in
  `GEditor->GetLevelViewportClients()`, a capture takes the ACTIVE viewport.
* **Fix (plugin):** `CaptureLevelViewport(Filename, PoseJson)` and `LevelViewportPose(PoseJson)` on the editor
  subsystem. One resolver (`ResolveLevelPane`) picks the pane for the pose, the read-back and the capture. The
  capture calls `FViewport::Draw()` itself (what `UEditorEngine::UpdateSingleViewportClient` does for a realtime
  viewport) and `ReadPixels` synchronously, so the PNG exists when the call returns. `CaptureViewportWithUI` now
  falls back to it when there is no PIE viewport.
* **Fix (CLI):** `uap screenshot` with no PIE (or `--editor` / any pose flag) calls it; `--location`, `--rotation`
  (pitch,yaw,roll), `--look-at`, `--fov`, `--pane`, `--draw-frames`; new `uap viewport pose`. Relative output paths
  are made absolute (the engine resolved them against its own cwd, which read as "no frame"). Negative vector
  values (`--rotation -12,90,0`) are accepted. A plugin without the verb is named as skew; nothing falls back to
  the old next-frame verb.
* Refused rather than faked: zero-size pane (minimised window), orthographic pane given a pose, one-flat-colour
  frame.
* **Verified live (2026-11-12, School's Out editor, `Map_MarbleRace`, NO PIE, four-pane layout, editor not the
  foreground window - `SteamVR Settings` was):** six captures of a known actor (`MR_Shell`, bounds centre
  396,-600,150) from poses set in the same call. Each image matched its pose: `--location -900,-1300,900
  --look-at 0,0,0` = a three-quarter view with the room's corner at screen centre; `--location 396,-600,1400
  --rotation -90,0,0 --fov 70` = a top-down plan with the room centred; `--location 396,-1900,700 --look-at
  396,-600,150` = the room centred from the south; `--location 400,-1500,120 --rotation 5,90,0` = the exterior
  south brick wall. Each result read back the pose that was captured. Refusals: an orthographic pane with a pose
  and an unknown pane name were `ok:false` with the reason; a hidden pane (maximised layout) reported
  `0x0 viewport`. Relative paths landed at the absolute path. The editor was at 60 fps in-engine, so the
  throttle was not involved. Not exercised: a layout whose active pane is NOT the first perspective one (this
  layout has a single perspective pane); that branch is covered by the `pane_is_unreal_editor_subsystem_pane`
  warning and read from the engine source only.
* **PowerShell:** an unquoted `--location=-900,-1300,900` arrives as three separate arguments; the CLI re-joins
  them, so quoting is optional (`'--location=-900,-1300,900'` is still the safest spelling).
* **Not a defect, still true:** `editor_set_viewport_realtime(True)` logs a handled ensure
  (`!bCheckMissingOverride || bRemoved`). It is the engine's, harmless, and `CaptureLevelViewport` does not need
  realtime at all.

## 43. `uap xr` pose reached EVERY PIE client, not the one asked for -- FIXED (17tm466zwx5)

* **Symptom (Marble Race T5, 2026-11-12):** with 2 PIE clients, `uap xr pose|grip|trigger` moved the hand on BOTH
  players; the client player's own hand took and magnetised a piece. `--client` was honoured for the grip/trigger
  keys (they ride `input axis`) but not for the pose.
* **Cause:** `FAgentMotionController` is ONE `IMotionController` modular feature with ONE `Hands[2]` state. Every
  PIE pawn's `UMotionControllerComponent` polls it with `ControllerIndex` 0, and `InjectXRControllerPose` /
  `ClearXRControllerOverride` / `SetXRAimEmulation` / `GetXRControllerState` took no `Client`, so a pose was a
  global fact about the process.
* **Fix (plugin):** state is kept per PIE instance. A poll is attributed to a client by
  `UE::GetPlayInEditorID()`, which `UEditorEngine::Tick` sets (`SetPlayInEditorWorld`) for the whole tick of the
  world being ticked, so `TickComponent` -> `PollControllerState_GameThread` lands on the right slot. The four verbs
  take `Client`: empty = the default client (client 0), `N`, `all`. A poll off the game thread (the render thread's
  late update) answers false - it cannot name its client and the game-thread poll already placed the component.
  A missing client is refused and logged, nothing is changed on any client.
* **Fix (CLI):** the four verbs joined `_CLIENT_VERBS`, so `--client` rides them and an older plugin without the
  parameter is refused as skew (it would otherwise move every client). Default is client 0, never "all".
* **Verified live (2026-11-12, School's Out editor, `Map_GripStudio`, 2 PIE clients = ListenServer + Client, both
  possessing `BP_SO_VRcharacter`, read from each pawn's `GripMotionControllerComponent` relative location):**
  baseline both hands (0,0,0) on both pawns. `xr pose right 32 14 135 --client 1`: client 1's right hand
  (40,14,135), client 0 unchanged. `xr pose left ... ` (no flag): client 0's left hand moved, client 1's untouched.
  `xr pose right 30 20 120 --client 0`: client 0's right hand moved, client 1's right stayed. `xr state --client N`
  showed each client's own pose. `xr clear right --client 1` cleared client 1 only. `--client all` moved both
  (what every call did before the fix). `xr grip --client 1` then `--client 0`: `input status` held each only on
  its own client. `--client 7` is refused.
* **BREAKING (plugin):** `InjectXRControllerPose`, `ClearXRControllerOverride`, `SetXRAimEmulation` and
  `GetXRControllerState` gained a trailing `FString Client` parameter (editor and runtime subsystems). C++ callers on
  the old arity stop compiling and BlueprintCallable callers break when the asset is next compiled; the only callers
  in School's Out are `uap` itself (the CLI sends the parameter only with `--client`; RemoteControl zero-fills an
  omitted one to "", the default client). Every project needs a plugin re-sync + rebuild (`Restart-Editor.ps1`).

## 44. `uap screenshot --client N` returned the HOST's view -- FIXED (17tm466zx5y)

* **Symptom:** in a 2-client PIE, `uap screenshot <png> --client 1` wrote client 0's view; `--window "Client 1"`
  was right. Found in Marble Race T6 testing.
* **Cause:** `screenshot` never sent `Client` (`CaptureViewportWithUI` had no such parameter), and the plugin
  captured the FIRST PIE world's game viewport, whatever was asked.
* **Fix:** `CaptureViewportWithUI(Filename, Client)` resolves the client with `FAgentWorld::ResolveClients` and draws
  THAT client's own game viewport. A client that does not exist or has no viewport returns false (the CLI reports
  it); `--client all` is refused (one image); no flag keeps the first-viewport behaviour. A plugin copy without the
  parameter is refused as skew.
* **Late join:** `--client N` is resolved by PIE instance index, so a client added by `so.painttest.latejoin` (client 2)
  is captured like any other. `screenshot --window "Client 1"` lost its window after a late join: every PIE window
  belongs to ONE editor process, same size and stacked, and `window_capture._one_per_pid` kept only the topmost (the
  newest). Title selectors now search every window; a title naming several windows of one process (`NetMode`) is
  refused as ambiguous, with the windows listed.
* **Verified live** (2-client PIE, then a late join; pawn 0 on the floor, pawn 1 teleported off the map): the old CLI
  returned the same floor view for both clients; the fixed one returned the floor for client 0, a black void for
  client 1 (its pawn read z=-60438) and client 2's own spawn view.
* **BREAKING (plugin):** `CaptureViewportWithUI` gained a trailing `FString Client` parameter (editor and runtime
  subsystems). C++ callers on the old arity stop compiling and BlueprintCallable callers break when the asset is
  next compiled; the only caller in School's Out is `uap` itself (it sends the parameter only with `--client`;
  RemoteControl zero-fills an omitted one to "", the default). Every project needs a plugin re-sync + rebuild
  (`Restart-Editor.ps1`).

## 45. `uap exec-file` failed when the script mentioned `.py` (e.g. a `# foo.py` first line) -- FIXED (17tm466zx66)

* **Symptom:** `uap exec-file t9.py` whose first line was `# t9_check.py - ...` failed with a file-not-found on
  `# t9_check.py` instead of running. Found by a Marble Race T9 agent.
* **Cause:** remote-exec `ExecuteFile` mode runs literal code OR a `.py` path, and UE tells them apart by finding the
  FIRST `.py` anywhere in the command (`PythonScriptPlugin::ExecPythonCommand`): everything before it is the path,
  the rest its arguments. Any script text with `.py` followed by a blank (comment, string, docstring) trips it.
* **Fix:** `exec-file` sends code with no `.py` in it unchanged; otherwise it wraps it as
  `exec(compile(<literal>, '<uap exec-file>', 'exec'))` with every `.py` spelled `.p` + backslash-x79 inside the
  literal, so the engine never sees the trigger. Same globals, same line numbers in tracebacks. `uap exec "<code>"`
  is NOT wrapped (a bare `.py` path is a feature there); keep `.py` out of one-liners or use `exec-file`.

## 46. `uap sample start` REPLACED the running series, so two concurrent samples lost the first trace -- FIXED (17tm466zxfm)

* **Symptom:** an agent sampling two things at once (pawn location and FPS) got only the second trace; the first
  vanished with no error. Hit twice by the Marble Race T9 agents on 2026-11-12.
* **Cause:** `FAgentSampler` held ONE global series and `Start` began with `Stop()` + a fresh series.
* **Fix:** series are keyed by name (`TMap`, max 16, one shared ticker). `StartPropertySample` /
  `ReadPropertySample` / `StopPropertySample` take `SeriesName`; CLI `sample start|read|stop --name ID`,
  `sample stop --all` (`*`). A start replaces only the series of the SAME name (`replaced:true` + warning). No name
  = the old single unnamed series, byte-for-byte (the CLI sends no `SeriesName`). A named call on a plugin copy
  without `SeriesName` is refused as skew (`contract.ARG_PURPOSE`): RemoteControl would drop the argument and run
  the unnamed series, replacing the one you meant to keep.

## 47. A PIE client's HEAD never reached the server, so every server-side head check saw the floor -- FIXED (17tm466zxgu)

* **Symptom (grip line-of-sight, CL 5043 / 17tm466zxfv, 2026-11-12):** in a 2-client PIE the server's copy of the
  client's head sat at the floor (camera world (109.5, -114.1, -0.15) vs the client's own z 170), so the head
  line-of-sight line hit a tabletop and the grip was refused. The same fact misleads every server-side check that uses
  the head: grab LOS, look checks, comfort, voice position, `SOBodyFit` "eye 0.0cm above floor".
* **Cause:** VRExpansion's `UReplicatedVRCameraComponent` fills `ReplicatedCameraTransform` only from a tracked HMD
  (`UpdateTracking` / `HandleXRCamera`), and a PIE client has none, so `Server_SendCameraTransform` never carries a
  head. uap placed the hands per client (#43) but had no head.
* **Fix (plugin):** `EAgentXRHand` gained `Head` (appended, so Left/Right keep their values). `InjectXRControllerPose` /
  `ClearXRControllerOverride` with `Hand=Head` store a head pose per PIE client in `FAgentMotionController`, and a
  core ticker (once per frame, before the world tick) writes it into that client's local pawn: the pawn's
  `ReplicatedVRCameraComponent` is found by class NAME through reflection (no VRExpansion dependency),
  `ReplicatedCameraTransform.Position/Rotation` are set, and the component's own `OnRep_ReplicatedCameraTransform`
  runs (VRE's capsule-offset / roomscale placement) with `bSmoothReplicatedMotion` off for that call (smoothing only
  advances on non-owning copies, so on the owner it would start a lerp that never ends). VRE's own `TickComponent`
  then sends it to the server (`Server_SendCameraTransform`) and replicates it to the other clients, as for a
  headset. A head that was applied is DROPPED when its PIE session ends (a hand pose is sticky across sessions; a
  stale head would silently re-seat the next test's player: a first live run showed client 0 still at the previous
  session's pose). `GetXRControllerState` reports `head` (`active`, `pos`, `rot`, `applied_to`, `apply_count`,
  `note`). `InjectXRButton` refuses `Head`. No subsystem signature changed (no Blueprint/C++ caller breaks); every
  project needs a plugin re-sync + rebuild (`Restart-Editor.ps1`).
* **Fix (CLI):** `uap xr pose head X Y Z [--rotation P,Y,R] [--client N]` (`--rotation` also accepted for hands),
  `uap xr clear head|all` (the default `clear` stays hands only). An older plugin has no `Head` in the enum and
  RemoteControl might coerce the name to `Left` (it would move the left hand), so the head verbs first require a
  `head` block in `GetXRControllerState` and are refused as skew otherwise; a refused QUERY (e.g. `--client 7`) is
  passed through as the plugin's own refusal, not mislabelled as skew.
* **Verified live (2026-11-12, School's Out editor, `Map_GripStudio`, 2 PIE clients = ListenServer + Client, both on
  `BP_SO_VRcharacter` via `DEFER dx.dev.vrpawn`; every number read from each pawn's `VR Replicated Camera` on each
  machine):** baseline (no head): the server's copy of client 1's head is at world (0, 0, 0). `xr pose head 10 -20 170
  --rotation 0,90,0 --client 1`: client 1's own camera and the SERVER's copy of client 1 both read cam rel (0, 8, 170),
  world (8, 8, 170), yaw 90, tracking transform (10, -20, 170); client 0 stayed (0, 0, 0). `xr pose head -30 15 155
  --rotation 10,-45,0 --client 0`: client 0's camera rel (5.7, -5.7, 155), pitch 10 yaw -45, tracking (-30, 15, 155),
  and client 1's copy of the host pawn identical (replicated); client 1's own and server copies unchanged. After PIE
  stop both heads were dropped (`xr head pose for client N dropped: its PIE session ended`). Report
  `C:/Users/reivi/.uap-reports/20261112-220550__uap-xr-pose-head-17tm466zxgu-in-a-2-clie/index.html`.
* **Limits:** not a fake `IXRTrackingSystem` (nothing that asks the XR system for the HMD sees it, and no stereo render
  camera moves); it needs a VRExpansion `ReplicatedVRCameraComponent` on the pawn (a flat pawn reports `head.note`).
  The injected head is VRE's own input, so VRE's placement applies: with `bRetainRoomscale` false the camera's XY
  is zeroed (capsule follows) and only Z / rotation carry, exactly as with a headset.


## 48. `--instance pid:<editor pid>` refused by input/read-ui/rc/...; a second process answered `exec` as "the editor" -- FIXED (17tm466zy8h)

* **Cause 1:** `_resolve_instance_target` only knew standalone `-game` clients (it needs `-UAPRCPort=<n>` in the command
  line). An EDITOR pinned by pid has no such flag, so `uap input clients --instance pid:<editor>` answered
  `INSTANCE_NOT_FOUND ... was not started with -UAPRCPort`, while `exec-file --instance pid:<editor>` worked. Pinning by
  pid is the safe way to avoid cross-targeting, so it has to work for every verb.
* **Fix 1:** an editor pid is resolved by asking THAT process (remote-exec addressed by pid) which RC port it bound, then
  driving it on the editor preset on that port. It still goes through the lease / rebuild / machine guards (it is an
  editor). `screenshot` now honours `--instance` too (it used to ignore it silently).
* **Cause 2:** `_select_node` returned the FIRST node matching project + instance. When a second short-lived process of
  the same project answered as role `editor` (pid 89952, MarbleRace output), "first answer wins" handed back that other
  process's output as the editor's.
* **Fix 2:** two or more live nodes matching the selector are now refused (`UE_WRONG_INSTANCE`), naming every pid; pin one
  with `--instance pid:<n>` or retry if one is transient. A pid selector always matches exactly one.

## 49. ONE report slot per machine made concurrent agents queue behind each other and bleed into each other's reports -- FIXED (86akgg1cj)

#38 made the single machine-wide slot loud, not concurrent. A second agent's `report start` was
refused with `busy` while the first agent's report stayed open, so it WAITED (2026-11-13: a Marble
Race agent waited about 45 minutes behind a chalkboard agent's open report) -- and the editor
auto-capture never looked at the caller's token at all, so the Marble agent's first two calls
(status, pie) were appended to the chalkboard report's timeline anyway. Related older symptom:
17tm466rhva (another agent's screenshots auto-attached to the slot holder's report).

**Fixed: one open report per `--agent` token.**

* The claim record is `~/.uap-reports/.active.d/<token>.json` (`anon.json` for no token), not a
  single `.active` file. Two tokens never see each other: `report start/note/assert/screenshot/diag/
  finish`, the auto-appended timeline (`_capture`) and the `uap screenshot` auto-attach are all
  resolved from the caller's token (`--agent`, else `$UAP_AGENT_ID`).
* A call with NO token while several reports are open is refused (`ambiguous: true`, `open_reports`),
  never guessed; it writes nothing. A tokenless auto-capture in that state records nowhere. With
  exactly one open report a tokenless call still uses it, so the single-agent workflow is unchanged.
* A token with no report of its own gets `no active report for agent '<token>'`; it never falls
  through to someone else's.
* Same token starting again closes its own previous running run as `incomplete` (stamped, rendered)
  as before. A tokenless `report start` beside a TOKENED agent's open report is refused (`busy`);
  `--takeover` (tokenless only) closes that one report instead.
* A claim whose run is finished or deleted is not an open report. Run dirs are made unique when two
  agents start the same question in the same second.
* `.active` is kept as a mirror of the newest open report (the in-editor overlay's `report` line
  reads it) and is still read as a fallback for a report an older CLI started.
* Reports only RECORD. PIE / editor ownership is still the lease's job; two agents with open
  reports still need `uap lease` to share the one editor.

Tests: `mcp-server/tests/test_report_slot_ownership.py`. **Still open:** the overlay shows only the
newest open report, not all of them.

## 50. `uap exec --client N` ran in the HOST world, and a PIE screenshot of an all-black frame came back `ok:true` -- FIXED (17tm466zztw)

Found 2026-11-13 verifying spray paint in a 2-client PIE.

**1. `exec` / `exec-file` ignored `--client`.** A script reading a wall actor's `get_local_role()` returned
`ROLE_AUTHORITY` for client 0 AND client 1: the 2-client "client reads" test passed by reading the host twice. The
flag was accepted (it is on every verb) and dropped: `_exec` never looked at it, and the editor's Python has no
"current client", so `get_game_world()` always answers the editor's play world (the FIRST PIE world).

* **Fix (CLI only, no plugin change, any plugin copy):** `exec --client N` wraps the script in a preamble
  (`mcp-server/src/unreal_agent_player/exec_client.py`) that finds client N's world by PIE instance index (the
  `UEDPIE_<N>_` package prefix, the index `uap input clients` lists), defines `UAP_CLIENT` and `UAP_WORLD`, runs the script,
  and drops every world reference it made (a `UWorld` wrapper left in the persistent exec globals roots the world and
  crashes the editor with "World Memory Leaks" at PIE end). The result carries `client: {index, world}`.
* **Refused, never the host:** a client that does not exist (the message lists the clients that do, with full world
  names, since every client's `UWorld` is called the same), no PIE at all, `--client all` (one script, one world), and a
  script that calls `get_game_world()` when that would answer a different world than client N's. The last one is
  forced by the engine: unreal's wrapped classes are IMMUTABLE (`cannot set 'get_game_world' attribute of immutable
  type 'EditorLevelLibrary'`, measured), so the getter cannot be pointed at client N. **Use `UAP_WORLD`**:
  `unreal.GameplayStatics.get_all_actors_of_class(UAP_WORLD, X)`, `unreal.GameplayStatics.get_player_controller(UAP_WORLD, 0)`.
  Console commands for one client: `unreal.SystemLibrary.execute_console_command(UAP_WORLD, "...")`.
* If the preamble's marker never comes back, the answer is `ok:false` ("could not be honoured"), not the script's output.
* `--client 0` against a `-game` standalone (`--instance`) is a no-op: that process has one world.
* **Verified** in a 3-client PIE (host + client 1 + late-joined client 2) on `L_SprayPaintTest`: `UAP_WORLD`
  outer `UEDPIE_0/1/2_L_SprayPaintTest`, `is_server` True/False/False, pawn x 160 / 294.9 / -352.4 (moved with
  `uap input hold A|D --client N`). `--client 9`, `--client all` and `get_game_world()` under `--client 1|2` refused.
* Tests: `mcp-server/tests/test_exec_client.py` (the real preamble runs against a fake `unreal` with one world per client).

**2. Black screenshots.** Two cases, a freshly late-joined client and the flat debug pawn, came back as an all-black
PNG with `ok:true, exists:true`.

* **Cause (what is and is not it):** the game view really rendered black. An OS `PrintWindow` of the same window is
  black too, so it is not the capture path. It is NOT a missing camera (view target and POV valid, world ticking
  ~48 fps, 0 widgets) and NOT a late-join viewport index (`--client N` resolves by PIE instance; a late-joined client
  rendered fine in some states and the host went black in others). It happens only with 2+ PIE game windows in one
  editor process: a fresh 2-client PIE on `L_SprayPaintTest` returns black for client 0 AND client 1 every time, a
  1-client PIE never does. `viewmode unlit` renders (213..232), so geometry draws and the LIT pass is black.
  `ShowFlag.DynamicShadows 0` brings every window back (it is a global cvar-style flag), but toggling it later left
  some windows black and others fine (host + late-joined client black, client 1 fine, then the reverse), so it is not a
  clean on/off. Movable lights, a skylight recapture and `r.Shadow.CSM.MaxCascades 4` did not help. **Not root-caused
  in the renderer**; the lights on that map are Stationary with a captured-scene SkyLight. Follow-up needed in the game.
* **Why uap lied:** the blank-frame refusal existed only for `--window` captures and the no-PIE level-viewport path.
  The PIE path (`CaptureViewportWithUI`) wrote whatever `TakeScreenshot` read back.
* **Fix (CLI only, any plugin copy):** after the PIE capture the CLI judges the PNG (`png_stats.py`, stdlib; a
  blank frame is ~40 KB against ~0.3-2 MB for a real one, so it only decodes implausibly small files, <1 s). All black
  (>= 99.5 % of sampled pixels <= 8) or one flat colour is NOT returned: `ok:false, exists:false, blank:true`, the
  picture is moved to `<name>.BLANK.png` (`blank_file`) so the requested path never holds an untrustworthy image,
  and nothing is attached to the report. `--allow-blank` keeps it, flagged `blank:true` + `warning`. A frame that
  cannot be decoded is `blank:null`, not "fine". A frame with a black ceiling band over a lit wall is not blank.
* **Verified live:** fresh 2-client PIE, `screenshot --client 0|1` refused with `BLANK frame refused: image is black`;
  with the render state recovered the same clients returned 800 KB frames (host flat pawn at a wall, concrete block and
  spray can with its cloud; late-joined client 2 hands against a cream wall) that were opened and described.
* Tests: `mcp-server/tests/test_screenshot_blank_frame.py`.

## 51. `uap sample start --client N <actor name>` ignored N and read the HOST world's actor -- FIXED (17tm466zz8x)

* **Symptom:** in a 2-client PIE, sampling a same-named actor with `--client 1` returned the host's values; only a
  full `/Game/...` object path (not world-scoped) was right. Found 2026-11-13 by a Marble Race agent.
* **Cause:** `StartPropertySample` had no `Client` parameter, so `FAgentSampler` looked the name (and the
  `PlayerPawn` / `PlayerController` / `PlayerCameraManager` shortcuts) up in the FIRST game world.
* **Fix:** `Client` is the last parameter of `StartPropertySample` on both subsystems; the object is resolved inside
  `FAgentWorld::FScope` for that client; `all` is refused (a series watches one object); the reply carries `world`
  (e.g. `UEDPIE_1_L_DevTest`). The CLI sends it via `_CLIENT_VERBS`; a plugin copy without `Client` is refused as
  skew. With NO `--client` a bare actor name that matches actors in more than one PIE world is REFUSED
  (`ambiguous`, every matching world listed) rather than resolved to the first world; `PlayerPawn` /
  object paths are not names and are unaffected (17tm4677g3n). BREAKING(plugin): the UFUNCTION gained a parameter, so re-sync the plugin and `Restart-Editor.ps1`.
* **Also (Detention Express, same ticket):** sample series from a finished PIE session were never freed, so their
  slots (max 16) hung around into the next session. A series that watched a game world is now retired on
  `FWorldDelegates::OnWorldBeginTearDown` (samples stay readable, `world_ended:true`) and the next `sample start`
  purges them, so a new session starts with every slot free.

## 51. No `level` verb, and swapping levels with `load_level` from `uap exec` KILLED the shared editor -- FIXED (86akezbrp)

* **Symptom:** the editor died on a routine level swap done from editor Python, for every agent sharing it.
  Three earlier deaths were `Fatal error: ... World Memory Leaks: 1 leaks objects and packages`
  (EditorServer.cpp:1938); on 2026-11-13 04:57 it was `Assertion failed: IsValidLowLevel() [Obj.cpp:1312]`
  (`LogUObjectArray: Warning: Other object in slot`, script stack `LevelEditorSubsystem.LoadLevel`, loading
  `/MarbleRace/Maps/Map_MarbleRace`).
* **Root cause (minidump, cdb):** `load_level` ran `FEditorFileUtils::LoadMap` -> `Map_Load` -> `CollectGarbage` ->
  `UnhashUnreachableObjects` -> `ConditionalBeginDestroy` NESTED INSIDE the Python frame (python311 +
  PythonScriptPlugin frames sit directly below `execLoadLevel` on the stack). The `OnMapLoad` guard
  (`ClearRemoteExecGlobals`) fired and dropped three globals and the editor died anyway: it can only drop globals,
  and it runs a second Python eval nested in the frame that is mid-call. The stack proves the shape; the exact
  object was not nameable (no private engine symbols).
* **Fix:** `uap level open <map> [--discard]` and `uap level current`. The plugin (`UUAPAgentLevelSubsystem`) only
  QUEUES the request; a core-ticker callback then runs outside any Python frame, re-checks PIE/dirty, drops the
  exec globals, runs Python's cycle collector and calls `FEditorFileUtils::LoadMap`. Refuses during PIE, refuses a
  dirty map unless `--discard`, never saves; mounts an unmounted content-only plugin for a Dream map. The CLI polls
  through the busy game thread and reads the map back from the live editor.
  `uap exec` now REFUSES inline Python that calls `load_level` / `load_map` / `new_level` ... (`--unsafe-level-load`
  overrides); `exec-file` warns only, since map-builder scripts open their own map.
* Tests: `mcp-server/tests/test_cli_level.py`.

## Injected input ran client Server RPCs locally -- FIXED

* **Symptom:** a networked test that clicked UI through `uap click` (or injected a key / XR button) saw client
  Server RPCs run locally on the client and never reach the host.
* **Cause:** Remote Control wraps every object call in `FEditorScriptExecutionGuard` (RemoteControlModule.cpp:1387),
  which sets `GAllowActorScriptExecutionInEditor`. While set, `AActor::GetFunctionCallspace` (Actor.cpp:5469)
  returns Local for every RPC.
* **Fix:** `FAgentInput::ForEachClientJson` and `FAgentInput::ForEachClient` (the funnel for every input verb,
  JSON and bool) clear the flag for the duration of the injection with `TGuardValue`.

## 52. A tick callback registered through `uap exec` outlived PIE and wrote 2.4 M NameError lines -- FIXED (17tm4675e8t)

* **Symptom:** 2026-11-18, School's Out editor log: a slate post-tick callback from an exec script kept firing after PIE ended; its handler read an exec-scope global that no longer existed; 2,399,222 Error lines in 1 h 43 min.
* **Fix:** every exec preamble installs `_uap_cb_guard` (`exec_callbacks.py`), wrapping `unreal.register_slate_pre/post_tick_callback`. (`unreal.EditorDelegates` does not exist in the UE Python API: FEditorDelegates is an unreflected C++ struct, so PIE delegates cannot be wrapped.) A guarded callback unregisters on its first exception (one warning logged), and when PIE ends if it was registered during PIE (checked when it fires and at the start of every later exec). `_uap_cb_guard.release_all(owner)` drops the rest.
* **Owner release:** each callback is tagged with the `--agent` token (or `$UAP_AGENT_ID`) of the exec that registered it. `uap lease release` and `uap pie stop` best-effort release that agent's callbacks (`exec_callbacks_released` in the answer). **Gap:** a tokenless exec has owner `""`, shared by every tokenless exec; only a tokenless release/stop drops those. Pass `--agent`.
* **Handler reads an exec-scope global (non-fatal):** the exec namespace is rebuilt per call, so a callback reading e.g. `REC` after the exec ends raises NameError. The guard unregisters it and logs ONE warning that names the missing global and says callbacks must capture values via default args or closures (`def cb(dt, rec=REC)`).
* **Still true:** callbacks registered with no PIE running are error-bounded and owner-released, not PIE-bounded. Python cannot register PIE delegates at all, so only slate ticks need the guard.

## 53. `uap rc ExecuteConsoleCommand` ignored `--client` -- FIXED (17tm4677wbv)

* **Symptom:** `uap rc ExecuteConsoleCommand ... --client N` (and `DEFER`) always ran in the editor/host world, whatever N was.
* **Fix:** `ExecuteConsoleCommand(Command, Client)` runs `LocalPlayer->Exec` in client N world (`FAgentWorld::ExecConsoleOnClient`); `DEFER` is handled by its own next-tick ticker in that world. An unknown client is refused. No `--client` behaves as before.
* **BREAKING(plugin):** `ExecuteConsoleCommand` gained a second `FString Client` parameter (editor and runtime subsystems). Old-arity callers break; re-sync the plugin and rebuild (Restart-Editor.ps1) in every project. The CLI refuses `--client` on an old plugin.

## 54. RPCs called from `uap exec` Python run LOCALLY, so multiplayer results from it are false -- WARNED + `--defer` (86akjj0k8)

* **Symptom:** a Server RPC called from `uap exec` Python in a listen-server or client PIE returns success but executes on the calling process and never reaches the network (`FEditorScriptExecutionGuard` sets `GAllowActorScriptExecutionInEditor`, so `GetFunctionCallspace` answers Local for every RPC). It once produced a fake multiplayer blocker that cost two days.
* **Fix (CLI only, no plugin change):** the `--client` / auto preamble that already runs inside every `exec` now also reads the target world's NetMode (`World.get_net_mode()`, falling back to `SystemLibrary.is_dedicated_server/is_server/is_standalone`) and prints it as a marker, so there is no extra game-thread round trip. When it is not Standalone, `exec` and `exec-file` still run but put `warning` + `warning_code` (`EXEC_NET_LOCAL`) and `net_mode` in the JSON and a `!!!` line on stderr: Python runs on this process only, Server RPCs called from it execute locally, use `uap input` / `uap click` or `--defer`. `EXEC_NET_UNKNOWN` when the mode could not be read in a single world; an unreadable mode with several PIE clients counts as networked. No PIE world (editor-only script) gives no warning.
* **`uap exec --defer "<console cmd>"`:** sends `DEFER <cmd>` through `ExecuteConsoleCommand` with the `--client` index (default 0 = host); the plugin ticker runs it on the next tick in that world, outside any Python frame, so RPCs it triggers go over the wire (e.g. `--defer "ke <actor> <func>"`). It takes a CONSOLE command, not Python: the guard is taken around every UFunction call Python makes, on any tick, so a deferred Python snippet would still run locally. Python-looking input is refused and nothing is queued.
* **Not covered:** a `-game` standalone client selected with `--instance` has no editor Python, so exec is passed through with no NetMode and no warning. The NetMode probe is exercised against a fake `unreal` only (no editor was touched); confirm `get_net_mode` / `SystemLibrary` names on a live editor.
* Tests: `mcp-server/tests/test_cli_exec_net_warning.py`.

## 55. `uap exec` hung >180 s on a busy editor, and its HTTP polls made the engine log `socket_send_failure` -- FIXED (17tm467bn38, 17tm467c0tw)

**Symptoms.** (a) `uap exec` on a plain asset read sat for 180+ s while the editor ran something
long. (b) During a long editor automation test the engine logged `socket_send_failure` as an
ERROR and failed specs that never asserted it (seen in SweptFill specs, next to
`HttpListener unable to bind to 127.0.0.1:9848`).

**Causes.**
- (a) A busy editor still answers multicast discovery and connects back, but not the identity
  probe. The probe waited the 30 s COMMAND timeout and re-advertised 4 times per node: 120 s per
  node, more with two nodes or the logged-probe fallback, and no error said "busy".
- (b) Every RemoteControl HTTP call has a client timeout. While the game thread is held the call
  times out, the client closes the socket, and the engine later fails to write the reply.
  `uap exec` made up to four such calls (PIE transition state, IsPIEInProgress, IsInPIE) before
  running any code.
- The `:9848` bind failure is NOT uap: this repo never binds or calls 9848. It is a second editor
  (or another plugin instance) losing a port race. It is engine-log noise that a spec counting
  errors will trip on whatever uap does; fix it in the project, not here.

**Fix.**
- Identity probes wait `$UAP_EXEC_PROBE_TIMEOUT` (default 6 s) once, the whole discover+identify
  phase is bounded by `$UAP_EXEC_SELECT_TIMEOUT` (25 s); either expiring is `UE_EDITOR_BUSY`
  ("the script was NOT run"), not a hang.
- `uap exec` / `exec-file` first sends a UDP remote-exec ping (no HTTP, nothing to abandon). No
  pong from a process whose RC port still accepts TCP = alive but busy: refused with
  `UE_EDITOR_BUSY` before any HTTP poll or script is sent. Tune `$UAP_BUSY_PING_TIMEOUT` (2 s);
  disable with `UAP_BUSY_GATE=0`. Fails open when it cannot tell (no cached RC port, nothing
  listening).

**What agents should expect.** While an editor automation test (or import / level load) runs,
`uap exec` answers `UE_EDITOR_BUSY` in about 2 s. Do not loop retries and do not poll with
`uap rc` / `uap status` / `uap log` HTTP verbs either: every poll the editor answers after the
client gave up is an engine-side ERROR. Wait for the test to finish, then continue. Residual: the
gate covers `exec`/`exec-file` only; other verbs still use bounded RC HTTP calls, and a pong
from a different project's editor satisfies the ping (the bounded probe then catches it).

## 56. Exporting a render target the script did not create asserted the SHARED editor -- FIXED (17tm467jywx)

`export_render_target` on the LIV camera's own target hit
`ConvertTypelessToUnorm(FormatInfo.PlatformFormat) == ConvertTypelessToUnorm(DXGIFormat)`
(D3D12RenderTarget.cpp:657, `FD3D12DynamicRHI::RHIReadSurfaceData`, CRASH-BE9003BB).

`uap exec` / `exec-file` / MCP `exec_python` now refuse `export_render_target` and every
`read_render_target*` unless the same file created that target with `create_render_target2d` in
`RTF_RGBA8` or `RTF_RGBA16F` (or left the format out). `RTF_RGBA8_SRGB` and `RTF_RGBA32F` are
refused too. No override flag. The check is static, so a target returned by your own function is
refused: assign the `create_render_target2d` call straight to the name you read.

For a picture, call `uap_picture(source, r'<absolute>.png', width=1280, height=720)` in an exec
script. `source` is a camera or scene capture (actor or component), a render target (copied with a
draw, never read directly), or a `(location, rotation)` pair. In PIE it spawns its capture actor
with the cheat manager's `summon`, so it needs the server / standalone player controller.
A file you `exec()` with your own globals dict does not see `uap_picture`: pass it in.
