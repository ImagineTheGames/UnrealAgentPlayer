# Capabilities reference

The full agent-facing surface of UnrealAgentPlayer: every MCP tool and every plugin `UFUNCTION`, what it does, its inputs, and what it returns.

Two layers:

- **MCP tools** — what an MCP client (the agent) calls. Listed by family below.
- **Plugin UFUNCTIONs** — the C++ surface on `UAPAgentSubsystem`, reachable directly over Remote Control HTTP. Most MCP tools are thin wrappers over these; a few tools use Python Remote Execution instead.

All MCP tools return a JSON envelope. On failure they return a structured error (`code`, `message`, optional `retry_hint`) rather than throwing, so an agent can branch on the result.

---

## Status

### `bridge_status`
Health of the whole bridge in one call.
**Returns:** `ue_running`, `rc_reachable`, `remote_exec_reachable`, `plugin_version`.
Use this first — it tells the agent whether the editor is up and which channels are live before attempting anything else.

`plugin_version` is a build stamp, not a capability signal: it is a hardcoded literal in the plugin that has never been bumped, so it reads `0.0.1` from a copy missing half the verbs. For the real answer use the CLI's `uap status`, whose `contract` block compares the CLI's plugin headers against what the editor actually exports (docs/known-issues.md #28).

---

## PIE (Play-In-Editor)

| Tool | Purpose |
| --- | --- |
| `pie_start` | Begin a PIE session (`editor_request_begin_play`) and BLOCK until the play world is live. |
| `pie_stop` | End the PIE session, blocking until the teardown is confirmed. |
| `pie_pause` | Pause PIE. |
| `pie_resume` | Resume a paused PIE session. |
| `pie_status` | Current phase + elapsed seconds. |

**`pie_status` returns:** `phase` (`NotPlaying` / `Playing` / `Paused` / `Ending`), `elapsed_seconds`.

> PIE starts the level currently open in the editor. To play a specific map, open it first with `uap level open /Game/...` -- NEVER `LevelEditorSubsystem.load_level` through `exec_python` (it runs the load nested inside a Python frame and has killed the shared editor, ClickUp 86akezbrp).

**Starting PIE blocks by default** (CLI `uap pie start`, MCP `pie_start`). It returns once the play
world is LIVE, reporting `playing: true` + `waited_seconds` -- the same vocabulary `pie_stop`
reports with -- and on timeout (60s; `--timeout` / `$UAP_PIE_START_TIMEOUT` / the `timeout` field)
it FAILS, saying the session may still be queued rather than acking a start that has not happened.
A normal start is 1-5 seconds.

It used to return the moment the session was queued, labelled `queued: true, confirmed: false`.
Accurate, and it still cost three incidents in one day: that vocabulary implies an async job, so
agents registered background watchers and ended their turns over a 1-5 second call, leaving PIE
live and unattended (known-issues #29). The ack survives only behind an explicit `--no-wait` /
`wait: false`, which is where it is true.

**Never end a turn with PIE running.** Stop it and release the lease; `uap report finish` stops it
for you unless you pass `--keep-pie`. And never poll PIE with a tight `exec` loop -- `exec` runs on
the game thread, and re-entering it during a PIE transition hard-crashes the editor (known-issues
#12). The blocking verbs poll the plugin over RemoteControl instead, which is a separate channel.

### Multi-client layout (`ConfigurePIENet`, `uap pie start --clients N --net-mode standalone|listen|client`)

The editor's multiplayer layout (`ULevelEditorPlaySettings`: `PlayNetMode`, `PlayNumberOfClients`, `RunUnderOneProcess`) cannot be set from editor Python (the enum is not exposed), RemoteControl treats the property as private, and `Set` console commands are refused in the editor. The plugin sets them in-engine: `ConfigurePIENet(NetMode, Clients, bRunUnderOneProcess)` runs before the start, and the **stop restores the previous layout** (`StopPIEEx` returns `net_restored`; a refused start restores it too). The settings are changed in memory only, never `SaveConfig`, so the user's ini is not dirtied and a crash comes back with the old layout.

- `--net-mode standalone`: every client is its **own standalone game**. Each runs its own login flow, so Photon / EOS sign-in happens per client. A listen-server *client* is a net client that never runs it, which is why a hub test cannot use `listen`.
- `--net-mode listen`: listen server + clients. `--net-mode client`: in-process dedicated server + clients.
- `--clients N` (1..16). Alone it means `listen`; `--net-mode` alone means 2 clients.
- `--separate-processes` clears "Run Under One Process" (one OS process per client). Default is one process, which `--client N` on input/screenshot/exec can address.
- Refused with `--mode vr` (one HMD) and while PIE is live or queued. A plugin copy without `ConfigurePIENet` is refused with the rebuild instruction, never started as whatever layout the editor last had.

**Getting every client signed in to EOS (Redpoint).** Under the DevAuthTool graph, Redpoint asks the tool (default `localhost:6300`) for a credential named `Context_<PIE instance + 1>`: `Context_1` for the first client, `Context_2` for the second (a dedicated server hosted in the editor shifts the numbering so the first client is still `Context_1`). For a `-game` client launched from the editor the instance number comes from its `GameUserSettingsINI=PIEGameUserSettings<N>` argument, and `-DevAuthToolName=<name>` overrides the name in non-shipping builds. A client whose name has no credential falls back to `DevAuthToolDefaultCredentialName`, so every client signs in as the **same** account and the second is rejected ("The connecting user has not signed into EOS"). No setting makes this automatic: open the DevAuthTool once, add one credential per client named `Context_1` .. `Context_N`, each logged in to a **different** account. `pie start` prints the names it expects in `devauth_credentials`.

### VR Preview (`StartPIEMode`, `uap pie start --mode vr`)

`uap pie start` gives **flat PIE**, which never takes the HMD code path. Two whole classes of bug are invisible there:

- **OpenXR input.** The XR input device only exists in a VR play session; injected XR keys behave differently (notably, OpenXR-fed actions ignore `bConsumeInput`).
- **`IsHeadMountedDisplayEnabled()` branches.** A screen that spawns a world-space kiosk + laser pointers on HMD but falls back to `AddToViewport` in flat PIE is a different screen in each mode.

`uap pie start --mode vr` requests `EPlaySessionPreviewType::VRPreview`. It **requires a connected headset** and fails with a concrete reason when there is none (`no XR system loaded` / `no HMD connected`) rather than silently starting flat PIE — a silent fallback would make an HMD-only bug look absent.

It also **requires a plugin copy new enough to export `StartPIEMode`**. Against an older copy the CLI refuses with "sync and rebuild <project>" rather than falling back to `StartPIE`, which can only start flat PIE. Flat `uap pie start` *does* fall back to `StartPIE` automatically, since that starts the identical session -- see "CLI/plugin version skew" below.

`read-ui` also lists code-built Slate text (STextBlock inside SButton etc. added with AddViewportWidgetContent): entries carry `source:"slate"` and `in_button`; the walk is bounded and de-duplicated against UMG. State reads, `exec`, `read-ui` and screenshots behave the same in VR Preview as in flat PIE: they address the same PIE world and game viewport. The visible difference is the render path (stereo, spectator screen) and the input device set.

---

## Input injection

Key/button input is injected **in-process** through the game viewport client
(`UGameViewportClient::InputKey`), the same path the engine uses for a real keypress. It
does not require the editor to be the OS-foreground window (an earlier Slate keyboard-focus
path did, and silently dropped keys when backgrounded). Analog axis samples take the same
viewport path (`UGameViewportClient::InputAxis`); mouse and gamepad *buttons* stay on Slate
(a gamepad face/DPad press is also how UMG focus navigation is driven).

A down-event latches in `UPlayerInput` until a matching up-event — **but do not rely on that
for a hold.** Any `APlayerController::FlushPressedKeys` (input-mode change, focus loss, PC
recreation) clears it silently, and the CLI round-trip is ~1s, so you cannot notice or repair
it in time. Use the sustained-input verbs below.

| Tool | Inputs | Notes |
| --- | --- | --- |
| `input_key` | `key` (FKey name e.g. `W`, `SpaceBar`), `pressed` (bool), `repeat` (bool) | One event. For a sustained hold use `HoldKey` / `uap input hold` — see below. |
| `input_mouse_move` | `x`, `y`, `absolute` (bool) | Absolute viewport coords or relative delta. |
| `input_mouse_button` | `button` (Left/Right/Middle), `pressed` | |
| `input_axis` | `axis` (name), `value` (float) | One analog sample. Routed through the game viewport (`UGameViewportClient::InputAxis`), not Slate. |
| `input_gamepad` | `button` (enum), `pressed`, `analog_value` | Buttons and analog sticks/triggers. |
| `input_sequence` | list of input steps | Convenience: run an ordered batch of the above. |

### Sustained input (held keys, analog sticks)

A single injected event **cannot** drive sustained locomotion from outside the editor:

- The CLI round-trip is ~1s, so re-injecting per poll cannot cover a sub-second window (a 0.6s AI wind-up, say).
- Anything that calls `APlayerController::FlushPressedKeys` — an input-mode change, focus loss, a player-controller recreation — silently drops a latched key, and the caller gets no signal. Injecting only one `IE_Pressed` and never an `IE_Repeat` means the engine's own re-latch path (`bAutoReconcilePressedEventsOnFirstRepeat`) never fires either, so the key stays dead.
- **An analog stick is not a button.** A real thumbstick re-sends its value every frame; a one-shot sample is not what the game sees.

So the plugin holds the input **in-engine**, re-asserting it once per frame on the core ticker until the duration expires, then releasing cleanly (digital → `IE_Released`, analog → recentre to 0). Holds are dropped automatically when the game viewport goes away (PIE ended).

| UFUNCTION | CLI | Inputs | Notes |
| --- | --- | --- | --- |
| `HoldKey` | `uap input hold <Key> --seconds N` | `KeyName`, `Seconds` | Press now, `IE_Repeat` every frame, auto-release. |
| `HoldAxis` | `uap input axis <AxisKey> <v> --seconds N [--user N]` | `AxisKeyName`, `Value`, `Seconds`, `SlateUser` | **The VR locomotion verb** — e.g. `OculusTouch_Left_Thumbstick_Y 1.0`. |
| `ReleaseHeldInput` | `uap input release [<Key>]` | `KeyName` (empty = **recovery**) | See below. |
| `GetHeldInput` | `uap input status` | — | `{"held":[{key, analog, value, remaining_seconds, down, route, user_index}]}` |
| `RunInputSequence` | `uap input sequence "<script>" [--at WHEN] [--wait] [--dry-run]` | `ScriptJson`, `StartAt`, `Client` | A whole **timed** script in one call, played in-engine against world time (see below). |
| `GetInputSequenceLog` | `uap input sequence-status` | `Client` | When each step of recent scripts actually fired. |

All four return a JSON envelope so a refusal can say *why*. Key names are exact FKeys resolved against **the engine's own registry** (`FKey::IsValid`) — `W`, `C`, `LeftControl`, `SpaceBar`, `Gamepad_LeftY`, `OculusTouch_Left_Thumbstick_Y` all work; there is no hand-maintained allow-list to drift out of date.

### Which ROUTE an analog sample takes, and as which Slate user

There are two analog routes and they reach different layers. Without `--user`, `input axis` goes
through the **game viewport** (gameplay / Enhanced Input) -- below Slate, so nothing registered
via `RegisterInputPreProcessor` sees it. With `--user N` it goes through **Slate**, stamped for
Slate user N, which is the only route an analog or virtual cursor can see.

The user index is not cosmetic: Slate DISCARDS an event whose user index does not match the
handler's owner -- `FAnalogCursor::IsRelevantInput()` is `GetOwnerUserIndex() ==
InputEvent.GetUserIndex()` (engine `AnalogCursor.cpp:192`). Stamping a wrong one loses the event
with no error at all, which reads as a broken feature; that cost a live investigation
(known-issues #26). So:

- omitted `SlateUser` = resolve automatically (focused game-viewport user, then keyboard user,
  then the cursor user) and keep the historical viewport routing;
- `--user N` targets one user, and is REFUSED with the registered indices listed if Slate has no
  such user -- never discarded;
- every result carries `route: slate|viewport` (plus `user_index`), and `input status` reports it
  per hold, so which layer you are driving is readable rather than assumed.

`InjectAxis` and `InjectGamepad` take the same `SlateUser` parameter. It is a **string** because
RemoteControl builds the argument struct zero-initialised: an omitted `int32` would arrive as `0`,
a valid index, and would silently move every existing call onto the Slate route.

**Timed scripts (`uap input sequence`).** `HoldKey`/`HoldAxis` start counting when the call *arrives*, and the CLI-to-engine hop adds 0.2-0.6 s of jitter to that, so anything under ~1.5 s (a vanishing platform, an obstacle gap, a jump 0.85 s into a run) could not be timed from outside. `RunInputSequence` takes the whole script in one call:

```
uap input sequence "hold W 0-2.0s; press SpaceBar at 0.85s"
```

`ScriptJson` is `{"steps":[{"kind":"hold"|"axis","key":"W","value":1.0,"start":0.0,"end":2.0}, ...]}` (seconds after the script's 0; the CLI parses the friendlier text grammar for you — `hold <Key> A-B`, `hold <Key> at A for D`, `press <Key> at T [for D]`, `axis <Key> <v> A-B`, times in `s` or `ms`). `StartAt`: `""` = the moment the call lands, `"+1.5"` = 1.5 s after it lands (pinned in-engine), `"412.7"` = an absolute world time of that client (the reply carries `arrival_world_time`). The plugin validates the whole script before pressing anything, then plays it from a core ticker against the client's **world time** (a paused world pauses the script). A step fires on the first game-thread tick at or after its time, so the playback error is 0 up to one frame, never early; `GetInputSequenceLog` records it per step (`start_error_ms`, `start_frame`, `start_frame_ms`, world and real time). Steps use the `HoldKey`/`HoldAxis` registry, so `GetHeldInput` shows them and `ReleaseHeldInput` cancels the rest of the script. Two steps on one key may not overlap; a key already held is refused; at most 64 steps and 300 s.

`uap input hold/axis` returns **immediately** by default — the hold continues in-engine, which is the point: you read game state *while* it is held. Pass `--wait` to block until it expires.

**A refused call presses nothing.** Validation (key name → duration → live viewport) happens entirely before any injection, and the refusal envelope carries `"pressed": false` so a caller can assert it. If a later step fails, the hold is unwound rather than left half-started.

### Recovery: `uap input release`

With no key, this is the escape hatch: it releases every registry entry **and** calls `APlayerController::FlushPressedKeys` on every local controller, clearing any key the engine still has down that the registry does not know about. Reach for it whenever input starts behaving oddly — a single stuck key silently corrupts every later test in the same PIE session, and this clears it without restarting PIE. With a key name it force-releases that key whether or not it is in the registry.

`uap input status` reports `down` (engine ground truth) next to each registry entry. If those ever disagree, run `uap input release`.

> **Return values mean "delivered", not "handled".** `UGameViewportClient::InputKey` forwards `UPlayerInput::InputKey`, which for `IE_Pressed` returns `IsKeyHandledByAction()` — a lookup in the **legacy** `ActionMappings` array only. A project on Enhanced Input has no legacy mappings, so a perfectly delivered keypress reports `false`. The plugin therefore ignores that bit and reports whether the event reached the game.

### VR input

| Tool | Inputs | Notes |
| --- | --- | --- |
| `input_xr_button` | `hand` (Left/Right), `button` (FKey e.g. `OculusTouch_Left_X_Click`), `pressed` | Touch buttons are ordinary FKeys → same Slate path as `input_key`. **Works headset-free.** |
| `input_xr_pose` | `hand`, `position` (vec3), `orientation` (rotator), `tracked` (bool) | Sets the pose returned by the plugin's fake `IMotionController`. |
| `input_xr_clear` | `hand` | Stop overriding that hand; real devices win again. |

CLI verbs for the same surface (`uap xr ...`):

| Verb | Plugin call | Notes |
| --- | --- | --- |
| `uap xr pose left\|right X Y Z [--pitch --yaw --roll] [--untracked]` | `InjectXRControllerPose` | TRACKING-space pose, cm / degrees. Named struct fields on the wire. |
| `uap xr pose head X Y Z [--rotation P,Y,R] [--client N]` | `InjectXRControllerPose` with `Hand=Head` | **The client's HEAD (HMD)** [17tm466zxgu]. A PIE client never sends a tracked head, so the SERVER's copy of its head sits at the floor and every server-side head check (grab line-of-sight, look checks, comfort, voice position) is wrong. The pose is TRACKING-space like a real HMD (z = eye height, ~170) and is written into the client's VRExpansion `ReplicatedVRCameraComponent` every frame, so VRE's own send path puts it on the server and replicates it. `--rotation P,Y,R` (degrees) or `--pitch/--yaw/--roll`. Per client like the hands (default client 0). Read it back from the SERVER's copy of that pawn (camera relative/world location, `GetHMDTrackingTransform`), not from `applied:true`; `uap xr state` shows `head.applied_to` / `head.apply_count` / `head.note`. A plugin copy without `Head` is refused as skew (it could otherwise move the LEFT hand). |
| `uap xr clear [left\|right\|both\|head\|all]` | `ClearXRControllerOverride` | Default both HANDS. `head` stops asserting the head but leaves it where it was last put; a head applied to a client is also dropped when its PIE session ends (a hand pose is sticky across sessions, a head is not). |
| `uap xr grip\|trigger left\|right [v] --seconds N` | `HoldAxis` on `OculusTouch_<Hand>_Grip_Axis` / `_Trigger_Axis` | An `input axis` hold: same ledger, overlap refusal, `--wait`. |
| `uap xr aim on\|off\|status [--loc X Y Z --rot P Y R]` | `SetXRAimEmulation` / `GetXRControllerState` | **Opt-in, OFF by default.** With it OFF the `<Hand>Aim` source answers the GRIP pose (aim == grip). ON: `<Hand>Aim` = grip_to_aim * grip, default delta = Quest (pitch -60, loc 7.35 0 -6.73), given for the right hand and mirrored for the left. A zero delta means "use the Quest default". |
| `uap xr state` | `GetXRControllerState` | Grip pose, the aim pose this controller answers, and whether aim is emulated, per hand. |
| `--client N|all` on any `uap xr` verb | `Client` on all four pose verbs | **The injected hands are PER PIE CLIENT** [17tm466zwx5]. Default (no flag) = client 0 ONLY; `--client 1` = that client; `all` = every client (the pre-fix behaviour, now explicit). `grip` / `trigger` already honoured `--client`; pose, aim, state and clear now do too. A plugin copy without the `Client` parameter is refused as skew. |

`InjectXRButton` now REFUSES a key that names the other hand (`Hand=Right`, `OculusTouch_Left_X_Click`); it used to ignore `Hand` and press whatever the key said.

> **VR pose caveat:** in HMD-less PIE with an active OpenXR runtime, the runtime's own motion controller can win modular-feature precedence, so an injected pose may not move the live component. Button injection is unaffected. See [architecture.md](architecture.md).

**Limits of `uap xr` (what poses can and cannot prove):**

- **Hand poses only take effect with an HMD/XR system active.** On the VR pawn in `uap pie start --mode vr`, a hand pose moves the live hand. In flat PIE (`uap pie start`) the pose is stored but ignored, so a flat-PIE hand check proves nothing. A pending change will make flat-PIE hand poses refuse with `XR_POSE_NO_EFFECT` instead of silently passing; until it lands, do not read a flat-PIE hand pose as a pass.
- **Head pose works in vr-mode PIE** (`uap pie start --mode vr`). It is the client's HMD copy; verify it on the server's pawn (see the head row above).
- **Poses persist until `uap xr clear`.** A hand pose stays applied across PIE sessions until `uap xr clear left|right|both` (or `all`). A head is dropped when its PIE session ends; clear it explicitly if a later test must not inherit it.
- **A pose does not make the game believe an HMD is present.** Code that branches on `IsHeadMountedDisplayEnabled()` sees the real state. A pose-only test can run the flat branch and still pass. Check the branch the player takes.
- **A believable two-handed belt draw is not proven by poses alone.** A pose places a hand; it does not hold the grip. Use `uap xr grip left|right --seconds N` (a timed hold) with the pose, then read `uap xr state` and a screenshot. Measure both hands.
- **Pose plus grip is not a full VR input model.** Poses bypass real tracking, so reach, arm length and comfort still need a headset run.

---

## Logs

Cursor-based capture from a ring buffer inside the plugin — the agent reads only what's new since its last cursor, with filtering.

| Tool | Inputs | Returns |
| --- | --- | --- |
| `log_tail` | `max_lines`, `category_filter`, `min_verbosity` | The most recent N lines (+ a cursor). |
| `log_since` | `after_cursor`, `max_lines`, `category_filter`, `min_verbosity` | Everything since a cursor — the loop-friendly form. |

`min_verbosity` filters by `Error` / `Warning` / `Display` / `Log` / `Verbose`. Pattern: grab a cursor before injecting input, then `log_since` that cursor to see exactly what the action produced.

### From the CLI

```
uap log cursor                              # grab this BEFORE driving the condition
uap log since <cursor> --grep "Janitor|Catch"
uap log cursor --raw                        # bare integer, for $(...) capture
uap log cursor | uap log since - --grep Error   # `log since` also takes the cursor JSON, or "-" for stdin
uap log tail --lines 200 --grep "Error" --category LogUAP --verbosity Warning
```

All three go through the same per-project RC targeting as every other verb, so they read the **same editor** you are driving — and the lines land in the report's timeline instead of being tailed out-of-band with shell tools. `--grep` is a case-insensitive regex over the message.

> This reads the plugin's in-process ring buffer (4096 lines, populated from subsystem init onward), **not** `Saved/Logs/<Project>.log`. For a whole-session history, read that file directly.

---

## Frame-rate property sampling

The finest granularity reachable from outside the editor is one exec round-trip — roughly **one second**. That is useless for anything sub-second: animation judder, a 0.6s AI wind-up, a one-frame pop. So the plugin records the value **in-engine, once per frame** for a bounded window and hands the whole series back in one call.

| UFUNCTION | CLI | Purpose |
| --- | --- | --- |
| `StartPropertySample` | `uap sample start <object> <property> --seconds N [--name ID]` | Begin a series. Takes `SeriesName`: several named series run at once (max 16); a start replaces only the same name. `Client` (`--client N`) resolves an actor NAME / `PlayerPawn` in that PIE client's world (it used to always be the host's); the reply carries `world`. Returns `{ok, name, replaced, world, series_held}` or `{ok:false, error}`. |
| `ReadPropertySample` | `uap sample read [--name ID]` | `{name, active, object, property, count, samples:[{t, v}]}`; an unknown name answers `ok:false` + `series:[...]` held. |
| `StopPropertySample` | `uap sample stop [--name ID \| --all]` | Stop early, keeping what was collected (`SeriesName` `*` = every series). |

**`<object>`** — a full object path (`/Game/...`), an actor name (exact, else substring) in the live game world, or one of `PlayerPawn` / `PlayerController` / `PlayerCameraManager`.

**`<property>`** — a dot-separated `FProperty` chain that walks through object *and* struct properties, with a component name usable as a step (`CharacterMovement.Velocity`, `CameraComponent.RelativeLocation`). The final step may instead be a computed leaf: `WorldLocation`, `WorldRotation`, `WorldScale`, `WorldTransform`, `ForwardVector`, `Velocity`.

`uap sample start` blocks for the window by default, then returns the series plus derived `stats`: `delta_mean`, `delta_max`, `delta_p95` (the frame-to-frame movement of the value) and `hz`. Pass `--no-wait` to return immediately and collect later with `uap sample read`, or `--summary` to drop the raw series.

```
# Prove a VR player's camera no longer judders while being carried
uap sample start PlayerCameraManager WorldLocation --seconds 2
# -> stats.delta_p95 is the per-frame jitter. A spiky p95 with a calm delta_mean IS the judder.
```

One series at a time; a new `start` replaces the old. Windows are clamped to 60s / 20000 samples — this holds every sample in memory and is meant for short measurements.

---

## Performance

| Tool | Purpose |
| --- | --- |
| `perf_stat` | Parse `stat unit` / `stat fps` — frame, game, draw, GPU, and render-thread milliseconds. Draw/GPU/RT come from real engine timers (`GGPUFrameTime`, `GRenderThreadTime`), not estimates. |
| `perf_stat` stat_group `rhi` / `uap stat rhi` | RHI draw calls + primitives of the last frame (`GNumDrawCallsRHI` / `GNumPrimitivesDrawnRHI`, the counters behind `stat RHI`) with renderer, platform and frame number. `unavailable` (never 0) when the counters are not compiled in (Shipping / no stats). Also in `report diag` (`perf.draw_calls`, `perf.primitives`, `env.rhi`). |
| `perf_trace_start` / `perf_trace_stop` | Start/stop an Unreal Insights trace. |

Every frame-rate surface here (`perf_stat`, both baselines below, plus `uap report diag` and `uap sample` on the CLI) annotates its own result when the measured rate is at or below **5 fps** (`throttled: true` + a `warning`): that band is the editor's not-foreground throttle, which pins exactly 3.0 fps, and is not a measurement of the game. The warning says to focus the PIE window and re-measure, that timing already taken is void, and what to do when focus cannot be taken. It is derived from `fps` / `frame_ms`, so the HTML report shows it too. Background: trap #1 in `agent-testing/agentplayertest.md`.

### Perf regression baselines

| Tool | Purpose |
| --- | --- |
| `perf_baseline_save` | Snapshot current metrics under a name into a JSON store. |
| `perf_baseline_compare` | Re-read metrics and flag any that exceed the named baseline by more than `tolerance_pct` (default 10%). |

Pure Python — no engine change. Use it to fail a change that regresses the frame budget.

---

## Console & Python

| Tool | Purpose |
| --- | --- |
| `exec_console` | Run any UE console command; returns captured output. |
| `exec_python` | Run arbitrary `import unreal; ...` in the editor via Python Remote Execution. Returns `success` + captured stdout. |

`exec_python` is the escape hatch for anything not exposed as a tool: load a level, read a pawn transform, possess a pawn, spawn an actor, query subsystems.

> **Multi-editor targeting.** Python Remote Execution is multicast; if more than one editor is open, the first responder answers. The client supports a project-substring filter so you can target a specific editor. Remote Control (HTTP, per-port) is unambiguous by port.
>
> **Network exposure.** The command port listens on `127.0.0.1` only. The UDP discovery socket binds `0.0.0.0` by default, because an editor whose *Multicast Bind Address* is `0.0.0.0` does not hear a loopback-only client. If every editor uses `127.0.0.1` (UE's default), set `UAP_MULTICAST_BIND=127.0.0.1`.

---

## Actors

| Tool | Inputs | Purpose |
| --- | --- | --- |
| `actor_find` | class / name filter | Find actors in the current world. |
| `actor_get_properties` | actor, property names | Read properties. |
| `actor_set_property` | actor, property, value | Write a property. |

Useful for asserting on world state ("did the door actor's `bIsOpen` flip?") and for setting up a scenario before injecting input.

---

## Read on-screen UI (UMG)

### `read_viewport_ui`
Reads the live UMG layer of the running PIE game so the agent can **see** prompts, labels, and menu buttons — and respond to them — instead of injecting input blind.

**Inputs:** none.
**Returns:**
```json
{
  "available": true,
  "count": 14,
  "focused": "Next >",
  "texts": [
    {"text": "Press E to open", "x": 960.0, "y": 540.0, "focused": false},
    {"text": "Next >",          "x": 1394.0, "y": 950.0, "focused": true}
  ]
}
```
- `texts` — every visible UMG text element (`UTextBlock`/`UCommonTextBlock` subclasses + `URichTextBlock`), with absolute screen-pixel position. Unpainted/off-screen ghosts (position `0,0`) are filtered out.
- `focused` — the text under the currently keyboard/user-focused widget (the highlighted menu item in gamepad/CommonUI navigation), or `""`.
- `available` — `false` when there is no active PIE session.

Use it to read a prompt's required key (`"Press E"` → inject `E`), enumerate menu buttons, and know which one is highlighted before navigating. Backed by the plugin's `DumpViewportUI` UFUNCTION (UMG layer, so it captures what `HighResShot` screenshots cannot).

---

## Screenshots

### `uap screenshot <abs.png> --window <selector>` (CLI)
Captures a **standalone game client's** window (e.g. the `-game` clients a two-player test
launches) from the OS side with `PrintWindow(PW_CLIENTONLY | PW_RENDERFULLCONTENT)`, so it works
while the window is unfocused, behind other windows, or the game is paused. No editor or plugin is
involved, and it does not wait on the editor lease or machine lock.

- **Selector:** a Dev Auth context (`Context_2`, matched exactly against `-DevAuthToolName=`),
  `pid:<n>` (or a bare number), or a window-title substring. Zero or several matches are refused
  with the candidates listed -- never guessed.
- **Stamp:** every image carries `source` = {pid, exe, uproject, project, context, game_client,
  title, size, frame, captured_at}. The report renders it under the image, and `project` is the
  shot's provenance for the pass gate (same rule as an editor shot).
- **Blank check:** a frame that is >=99.5% black or one flat colour fails the call and is not
  attached. A minimised window is refused (restore it; focus is not needed).
- **Burst:** `--frames N --interval-ms M` (N <= 60) writes `<stem>_f01.png`...; the result reports
  `changed_from_previous` per frame and warns when every frame is identical. Spacing is `frames[].offset_ms` (capture time since the first grab; `achieved_interval_ms` is the median gap, `requested_interval_ms` what you asked). File mtimes are NOT the spacing: every frame is captured first, then encoded and written afterwards. If one capture takes longer than the interval the result sets `warning_interval` ("achieved interval X ms > requested Y ms").

### `uap screenshot <abs.png>` with NO PIE: the LEVEL EDITOR viewport [17tm466fv84 / 17tm466ft2k]
With no PIE running, `uap screenshot` captures the **level editor viewport**. The plugin
(`CaptureLevelViewport`) draws the pane itself (`FViewport::Draw`, the call the editor's own tick makes
for every viewport) and reads the pixels back in the same call, so nothing waits for a frame an idle
or unfocused editor never renders. It needs no PIE, no focus, no realtime viewport and no throttle
change; the PNG exists when the call returns. (Before this it queued an `FScreenshotRequest` for the
next frame and failed with *"an idle editor viewport never renders one"*.)

- **Which pane:** `--pane` omitted/`auto` = the **active** pane when it is perspective, else the first
  perspective pane; `active`; `first-perspective` (the pane Python's `set_level_viewport_camera_info`
  moves); or a pane key / unique suffix (`Viewport1`). The result always names the pane
  (`pane`, `pane_chosen_because`, `panes[]`) and its pose, so a shot of the wrong pane is visible.
- **Aim it in the SAME call:** `uap screenshot shot.png --location X,Y,Z --look-at X,Y,Z` or
  `--location X,Y,Z --rotation PITCH,YAW,ROLL [--fov F]`. The pose is applied, read back and captured
  on one pane inside one engine call. `--rotation` is **pitch,yaw,roll** (NOT `unreal.Rotator(a,b,c)`,
  whose positional order is roll,pitch,yaw). A value that starts with a minus (`-12,90,0`) is fine.
- **`uap viewport pose [--pane ..] [--location ..] [--rotation .. | --look-at ..] [--fov ..]`** sets
  (when a flag is given) and always reads back the pose on that same pane, with the pane list.
  `--instance pid:<editor>` poses that editor. A `-game` client has no level viewport, so a selector
  that resolves to one is refused; so is one that matches nothing or several. Nothing is sent.
- **Never** set the pose with Python `set_level_viewport_camera_info` and shoot in a second call:
  `UnrealEditorSubsystem` moves the FIRST PERSPECTIVE pane, a capture takes the ACTIVE one, and in a
  multi-pane layout they differ -- same success return, different camera. When the capture pane is not
  the one that API moves, the result carries `pane_is_unreal_editor_subsystem_pane:false` and a `warning`.
- `--editor` forces the level viewport even while PIE runs; `--draw-frames N` (default 3) sets how many
  frames are drawn before the readback.
- A `-game` client cannot do level viewport captures: `screenshot --instance <game client>` with
  `--editor`, `--pane`, `--location`, `--rotation`, `--look-at` or `--fov` is refused and nothing is sent.
- `uap asset rename` needs an editor: with `--instance <game client>` it is refused and nothing is sent.
- **Refused, never faked:** a minimised window / zero-size pane, an orthographic pane given a pose, and
  an all-one-colour frame all return `ok:false` with the reason and write nothing. A pose on a pane that
  is piloting an actor returns a `pose_warnings` entry (the editor re-applies the pilot's camera).
- The path is made absolute by the CLI first: the engine resolves a relative path against ITS working
  directory, which used to read as "no frame rendered".
- PowerShell splits an unquoted `--location=-900,-1300,900` into separate arguments; the CLI re-joins them (quoting is still the safest spelling).
- Needs a plugin build with `CaptureLevelViewport` / `LevelViewportPose`; an older copy is named as
  skew (sync + rebuild), never answered by the old next-frame verb.

### `screenshot_viewport`
**Inputs:** `resolution` (e.g. `1920x1080`), filename, flags.
**Captures** the game viewport via `HighResShot`.

> **Limitation:** `HighResShot` does **not** include the UMG layer, so on-screen UI/HUD/prompts will not appear in the image. To *read* on-screen UI, use **`read_viewport_ui`** above (deterministic text, no pixels). A backbuffer/desktop capture path for pixel-level UI (icons/glyphs with no text) is still on the roadmap.

---

## Run reporting

Capture an agent run into a self-contained, tabbed HTML report and open it.

| Tool | Purpose |
| --- | --- |
| `report_start` | Begin a run report (task, optional project). Auto-captures every subsequent tool call + screenshots/perf/logs/env until finish. |
| `report_assert` | Record a pass/fail check with evidence. |
| `report_note` | Add a curated note (optional section). |
| `report_caption` | Caption a gallery screenshot (by index/filename; omit for most recent). |
| `report_finish` | `verdict` (`pass`/`fail`) + `summary`; renders `index.html` (Overview/Screenshots/Timeline/Diagnostics tabs) and shows it. |

Reports are written to `~/.uap-reports/<timestamp>__<task>/` (override with
`UAP_REPORTS_DIR`): `index.html` + `screenshots/*.png` + `data.json`.

**One window, not a tab per run.** `finish` opens the report in a dedicated browser app
window (Chrome or Edge, `--app=`) and closes the window the PREVIOUS report opened, so a
session of twenty verifications leaves one window instead of twenty tabs. Only a window
this tool opened and recorded (`~/.uap-reports/.viewer.json`) is ever closed, and only
while its caption still starts with `UAP report: ` -- an ordinary browser window that
happens to be showing a report is never touched. With no Chromium installed it falls back
to the old behaviour, a tab via the default browser.

- `uap report finish ... --no-open` or `UAP_REPORT_NO_OPEN=1` renders the report without
  showing it (reports OPEN by default; opening a browser page is fine) (the older `UAP_NO_BROWSER=1` still works). The `html` path is printed either
  way, so an agent that only quotes the path can skip the browser entirely.
- `UAP_BROWSER_EXE` forces which browser gets the app window;
  `UAP_REPORT_OPEN_TIMEOUT` (default 6s) caps how long `finish` waits to identify the
  window it just opened. Failing to identify it costs one stale window, never the report.

---

## Project test helpers

A project can expose its own assertion functions (C++ `UFUNCTION`s or Blueprint functions) tagged for discovery. The plugin finds them; the agent calls them by name.

| Tool / UFUNCTION | Purpose |
| --- | --- |
| `helper_list` (`ListTestHelpers`) | Enumerate discovered helpers (name, params, return type). MCP path only — it uses `/remote/object/call`, which serializes the struct correctly. |
| `ListTestHelpersJson` | Same list as a JSON string. **This is what a CLI must use** (see below). |
| `CallTestHelper` | Call one by name with JSON args; returns the JSON result. |

From the CLI: `uap helpers [--grep RE] [--names]`. `uap rc ListTestHelpers` also works — it is transparently routed to `ListTestHelpersJson`.

> **Why a JSON twin exists.** RemoteControl's *preset-call* route (`/remote/preset/<p>/function/<f>`, which the CLI uses) serializes the return value through a property filter that only admits the function's own out/return params. Every nested field of a returned struct is therefore dropped, and `ListTestHelpers` comes back as `[{}, {}, ...]` — the right number of helpers with zero usable information. The `/remote/object/call` route does not have this bug (its filter admits nested properties), which is why the MCP tool is unaffected. Any UFUNCTION that must return structured data to the CLI should return a JSON `FString`, as `DumpViewportUI`, `GetLogsSince` and `CallTestHelper` already do.

This is how the agent reads *game-specific* truth — `GetPlayerHealth()`, `IsDoorOpen("Front")`, `HasCompletedTutorial()` — without the plugin knowing anything about your game. See [writing-test-helpers.md](writing-test-helpers.md) and [`examples/`](../examples).

---

## Editor menus (Windows UIAutomation)

For driving the **native editor chrome** (menu bar), not in-game UI.

| Tool | Purpose |
| --- | --- |
| `ui_find_window` | Locate an editor window by title. |
| `ui_list_menus` | Enumerate available menu paths. |
| `ui_menu_click` | Click a menu path, e.g. `["Window", "Viewports", "Viewport 1"]`. |

Requires the `[windows]` extra (`comtypes`). Import-guarded: on a platform/without `comtypes`, these return a `UIA_UNAVAILABLE` envelope instead of failing hard.

---

## No window activation, no OS input

uap never raises, focuses or sends OS input to a window. `FocusEditorWindow` was **removed** (it did `ShowWindow` + a TOPMOST bounce + `BringWindowToTop` + `AttachThreadInput` + `SetForegroundWindow`, and the plugin module zeroed the Windows foreground-lock timeout persistently so that would work). Why: agent testing kept stealing the human's mouse and keyboard while they worked on the same PC.

Everything it was for is done in-engine instead:

- **Input** is injected inside the engine (viewport route / Slate route), so it needs no focus. With several PIE clients, `--client N` / `--client all` picks the client (see "Multi-client PIE" below).
- **The 3 fps not-foreground throttle** is turned off by the plugin for the whole editor session, PIE or not (`UEditorPerformanceSettings::bThrottleCPUWhenNotForeground`, set in the subsystem's Initialize, in memory only) and put back when the subsystem shuts down.
- **Screenshots** use the game backbuffer (`CaptureViewportWithUI`), an in-engine draw + readback of the level viewport when no PIE runs (`CaptureLevelViewport`), or a passive `PrintWindow` of a standalone client; none needs the window in front.
- `uap report finish` opens the report in the browser by default (owner 2026-12-15: browser pages are fine; only real OS input and raising/focusing GAME/EDITOR windows are banned). Opt out with `--no-open`, `UAP_REPORT_NO_OPEN=1` or `UAP_NO_BROWSER=1`.

## Multi-client PIE (`--client`)

With `PlayNumberOfClients > 1` the editor runs several game worlds in one process. Every input / hold / release / click / read-ui verb, and `sample start` (actor names resolve in that client's world), takes `--client <N|all>` (or `$UAP_CLIENT`): the PIE instance index, or every client. `uap input clients` lists them (index, net mode, window title, pawn). Without `--client` the first game world is used, as before. **`screenshot --client N` captures that client's own game viewport** [17tm466zx5y] (`CaptureViewportWithUI` has a `Client` parameter; it used to always return the first client's, the host's, view). A client that does not exist, or `--client all`, is refused; no flag = first PIE viewport as before. A hold belongs to the client it started on (the same key held on two clients is two holds). An older plugin copy that lacks the parameter is refused (it would silently drive client 0), never ignored. **`exec` / `exec-file --client N` run with client N's PIE world as `UAP_WORLD`** [17tm466zztw] (it used to ignore the flag and read the host): `UAP_CLIENT` and `UAP_WORLD` are defined for the script; a missing client, no PIE, `--client all`, or a script calling `get_game_world()` (which cannot be redirected) is refused with the script NOT run. CLI-only, works with any plugin copy. **A PIE `screenshot` that is all black / one flat colour is refused** (`ok:false, blank:true`, picture kept at `blank_file`) unless `--allow-blank`; see known-issues #50.

**`exec` / `exec-file` run isolated by default; `--shared-globals` opts out** [17tm466r7xu]. Each run gets a PRIVATE globals dict (`__name__ == "__main__"`, `__file__` = the script's absolute path for `exec-file`, `None` for inline code, `unreal` pre-imported), so two scripts no longer see or overwrite each other's top-level names. Consequence: a helper `def` or config global (`AO_TEXTURE_MODE`, `HS_SAVE`, `SPRAY_ASSETS_ONLY`) set in one call is NOT visible to the next. Either do it in ONE call, or pass `--shared-globals` on BOTH calls (`uap exec --shared-globals ...` / `uap exec-file --shared-globals ...`): that runs in the editor's one shared console dict, the pre-isolation behaviour (and the world-reference caution in known-issues applies again: do not park a `UWorld` in it). Cross-call hints, best effort: an isolated run that dies with `NameError` on a name that EXISTS in the shared dict re-raises it with a message naming the name and `--shared-globals`; an isolated script that reads such a name through `globals().get('X')` / `.pop('X')` / `globals()['X']` / `'X' in globals()` prints `WARNING uap exec: this script reads the global 'X' ...` before it runs (the silent-default case). A name never defined anywhere is an ordinary NameError with no hint.

---

## Standalone game instances

Launch and drive standalone `-game` processes independently from the editor, each on its own Remote Control port.

| Tool | Inputs | Purpose |
| --- | --- | --- |
| `game_launch` | `port` (int), `map` (optional), `extra_args` (list, optional) | Spawn a `-game` process with `-RCWebControlEnable -UAPRCPort=<port>`, wait for RC to become reachable, return `instance_id` + `port`. |
| `game_attach` | `port` (int) | Register an already-running game process by port; returns `instance_id`. |
| `game_list` | — | Return all live instances (id, port, pid). |
| `game_stop` | `instance_id` | Terminate the managed instance and deregister it. |

**`target` parameter on play tools:** all input injection, log, perf, console, actor, and screenshot tools accept an optional `target` argument. Pass an `instance_id` (from `game_launch`/`game_attach`) to route the call to that standalone process; omit (or pass `"editor"`) to address the editor as usual. Multiple standalone instances and the editor are addressed independently by their RC port.

**Runtime object path:** the subsystem inside a standalone game is at `/Script/UnrealAgentPlayerRuntime.Default__UAPAgentRuntimeSubsystem`.

**Requirements:** `-game` must be launched from the editor binary (built `WITH_EDITOR`); the `UnrealAgentPlayerRuntime` module (Type `DeveloperTool`, `PlatformAllowList: [Win64]`) loads automatically in Development builds and is excluded from Shipping and Android.

---

## Plugin UFUNCTION surface

The C++ functions on `UAPAgentSubsystem`, callable directly over Remote Control:

`GetPluginVersion` · `ExecuteConsoleCommand` · `GetRemoteControlPort` · `GetPIEPhase` · `GetPIEElapsedSeconds` · `StartPIE` · `StartPIEMode` · `StopPIE` · `StopPIEEx` · `IsInPIE` · `IsPIEInProgress` · `GetLogCursor` · `GetLogsSince` · `InjectKey` · `InjectMouseMove` · `InjectMouseButton` · `InjectAxis` · `InjectGamepad` · `InjectXRButton` · `InjectXRControllerPose` · `ClearXRControllerOverride` · `SetXRAimEmulation` · `GetXRControllerState` · `HoldKey` · `HoldAxis` · `ReleaseHeldInput` · `GetHeldInput` · `ListTestHelpers` · `ListTestHelpersJson` · `CallTestHelper` · `StartPropertySample` · `ReadPropertySample` · `StopPropertySample` · `GetStatGroupText` · `DumpViewportUI` · `SelectTab` · `NavigateUI` · `CaptureViewportWithUI` · `CaptureLevelViewport` · `LevelViewportPose`

The same surface (minus the editor-only PIE verbs) exists on `UAPAgentRuntimeSubsystem` for standalone `-game` processes.

New tools can be added in the Python layer over `exec_python` and the existing UFUNCTIONs **without recompiling the engine**; only genuinely new in-process capabilities require a plugin change.

### CLI/plugin version skew

Every project vendors its **own copy** of the plugin, while all of them share **one** CLI (each project's `uap.ps1` resolves this repo). The CLI therefore updates the instant it is pulled; a plugin copy only catches up when that project syncs and **rebuilds**. Skew is permanent and expected.

A verb the plugin does not export is not a preset field, so RemoteControl answers `404 "Unable to resolve the preset field."` -- which reads like a broken editor. Rules for anyone adding a verb here:

- Never call a new verb bare from the CLI. Route it through `_rc_require(func, params, project, needs)` (or `_rc_json(..., needs=...)`), which reports "this editor's plugin has no `<Verb>` ... sync and rebuild `<project>`".
- Fall back to an older verb **only** when it answers the same question (flat `pie start` -> `StartPIE`; `helpers` -> `ListTestHelpers`). Never fall back to a verb that answers a *different* question -- that is why `--mode vr` refuses.
- Prefer an EXTRA verb over a changed signature. `StopPIEEx` was added beside `StopPIE` rather than widening it, so its mere presence tells the CLI which guarantee this editor can offer -- an older copy 404s and the CLI degrades honestly instead of guessing.
- Only a 404 is skew. A verb that exists and fails answers HTTP 200 with its own result, so a real failure is never masked by a fallback.

See known-issues #23.
