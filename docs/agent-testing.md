# Agent testing with the `uap` CLI

`/AgentPlayerTest` lets an agent answer "does this actually work in play?" by driving the
running editor and rendering a self-contained HTML report. It is MCP-free: a thin
PowerShell launcher (`uap.ps1`) calls the `uap` Python CLI, which talks to the editor over
Remote Control HTTP + Python Remote Execution.

## Install into a project

```
powershell -NoProfile -File Install-AgentTest.ps1 -ProjectRoot C:\Path\To\YourProject
```

This writes `.claude/commands/agentplayertest.md` and `uap.ps1` (with the venv python baked
in), and prints the AGENTS rule to paste (add `-AppendAgents` to append it automatically,
`-Force` to overwrite existing files). Prereq: the mcp-server venv is built
(`cd mcp-server; python -m venv .venv; .venv\Scripts\pip install -e ".[dev]"`). If you move
the repo, set `$env:UAP_HOME` to its root and the launcher will prefer that.

## The contract

A verification is not done until `uap report finish` emits `~/.uap-reports/<ts>/index.html`
and the agent cites the path. Reads of concrete state (test helper, actor/anim property,
bone delta, log line) settle a question -- never a screenshot alone.

## `uap` verbs

- `uap batch "<verb ...>" ["<verb ...>" ...]` / `--file <steps>` -- run several commands in ONE
  process. A `uap` call costs about 0.6s before it reaches the editor (PowerShell host + the
  project launcher's engine resolve + Python imports); a batch pays that once. Measured end to
  end through `uap.ps1`: 20 steps as separate calls, 11.0s; the same 20 as one batch, 0.75s.
  Each step runs through exactly the same guard path as a standalone invocation, so the lease,
  the machine-wide foreground lock and every verb's own semantics are unchanged -- the saving is
  in the setup, not the safety. One JSON line is streamed per step as it finishes, then a summary
  line. A failing step stops the rest (a sequence normally assumes the one before it worked);
  `--keep-going` overrides. The batch's `--project` / `--agent` are inherited by every step that
  does not set its own, so a lease token cannot be forgotten on line 14 of 20. Steps are one
  shell line per command, or -- when quoting is awkward -- a JSON array of argument arrays.

      uap batch "pie start --mode vr" "exec print(1)" "rc GetPIEPhase" "pie stop"
      uap batch --file steps.txt --agent mytoken

- `uap status` -- preflight; `{ok, rc_reachable, plugin_version, rc_port, contract}`.
  **Read `contract`.** Every project vendors its own copy of the plugin while sharing one
  CLI, so a pulled CLI runs ahead of a project until that project rebuilds. `contract`
  compares what this CLI's plugin headers declare against what your editor actually
  exports: `current`, `behind` (with a `message` naming what is unavailable and the
  remedy), or `unknown` when it could not be checked -- never `current` on a guess. It
  catches the gap a failed call cannot: a verb that EXISTS but is missing a parameter,
  which RemoteControl accepts and silently drops. `plugin_version` is a build stamp that
  has never been bumped; it is informational and decides nothing.
- `uap report start "<task>" [--project X] [--require-screenshot]` -- `--require-screenshot`
  makes `finish pass` auto-downgrade to fail unless a screenshot is attached.
- `uap report assert "<label>" pass|fail "<evidence>"` / `note "<text>"` / `finish pass|fail "<summary>"`.
  `finish` shows the report in ONE reusable browser window: each run replaces the window the
  previous report opened rather than leaving a tab behind. `--no-open` (or
  `UAP_REPORT_NO_OPEN=1`) skips the browser entirely (reports open by default); the path is printed either way, so an
  agent that only cites the path never needs a window. See `docs/capabilities.md` -> Reports.
- `uap report diag --project <X>` -- capture editor diagnostics (env: plugin version, level, PIE
  state) AND perf (frame_ms / draw_ms / gpu_ms / fps, from the plugin's GetStatGroupText) into the
  report via `exec` (reads the right editor even if another squats the RC port). Run it while PIE
  is live for the game's frame rate. **A rate at or below 5 fps is answered on the spot:** the
  result gains `throttled: true` + a `warning` saying it is the editor's not-foreground throttle
  (it pins ~3.0 fps), not the game, and the same explanation is rendered into the HTML report.
  Same annotation on `perf_stat`, on both perf baselines, and on `uap sample` when the sampler's
  own `hz` comes back at that rate. Do not report a sub-5-fps number as a performance finding --
  see trap #1 in `agent-testing/agentplayertest.md`.
- `uap pie start [--mode flat|vr] [--no-wait] [--timeout 60]` / `uap pie wait <sec>` /
  `uap pie stop [--timeout 30]` --
  start / await / stop Play-In-Editor (wraps the version-correct engine call; agents never touch
  the raw subsystem). **`start` and `stop` are now the same shape: both block, both fail rather
  than ack.** `start` waits until the play world is LIVE and answers `playing:true` +
  `waited_seconds` (a normal start is 1-5s); on timeout it returns `ok:false` and says the session
  may still be queued, so the editor is not to be handed over or walked away from. `--no-wait` is
  the old fire-and-forget ack (`queued:true, confirmed:false`) and is the only place that
  vocabulary survives -- it implied an async job for a 1-5 second call, and agents acted on the
  implication (known-issues #29). `stop` BLOCKS until the
  teardown is confirmed (it polls `IsPIEInProgress`, i.e. live **or** queued) and returns
  `ok:false` on timeout saying the editor is not free, because `stop` is the handover point: the
  lease, the next agent and `report finish` all act on "the editor is free". `ok:true` +
  `stopped:true` is the only "PIE is gone". See known-issues #25.
  `--mode vr` starts the editor's **VR Preview** instead: the HMD code path (OpenXR input, every
  `IsHeadMountedDisplayEnabled()` branch) that flat PIE never takes. Requires a connected headset
  and fails with a reason if there is none -- it never silently falls back to flat. It also needs a
  plugin copy new enough to export `StartPIEMode`, and refuses (rather than downgrading to flat) on
  an older one; **flat** `pie start` falls back to the legacy `StartPIE` by itself. Every project
  vendors its own plugin copy while sharing this one CLI, so that skew is normal -- see
  "CLI/plugin version skew" in `capabilities.md` and known-issues #23 before adding a new verb.
  `--mode vr` waits for the live world exactly like flat does.
  **Never end a turn with PIE running.** Stop it (`uap pie stop`) or let `uap report finish` do it
  (`--keep-pie` opts out), and release the lease. And never poll PIE with a tight `uap exec` loop:
  exec runs on the game thread and re-entering it during a PIE transition hard-crashes the editor
  (known-issues #12). The blocking verbs above are the supported way to wait; they poll the plugin
  over RemoteControl, which is a different channel.
- `uap exec "<python>"` -- arbitrary `import unreal; ...` in the editor.
- `uap rc <FunctionName> [key=value ...]` -- call a UAP_Preset UFUNCTION (use `uap exec` for nested args).
- `uap read-ui` -- dump viewport UMG text. `uap screenshot <file> [--caption ...]` -- capture
  (requires a live PIE frame; reports `ok:false` if no file lands), auto-attached.
  `uap screenshot <abs.png> --window <Context_N|pid:N|title> [--frames N --interval-ms M]` --
  capture a STANDALONE `-game` client's window instead (PrintWindow, works unfocused or paused),
  stamped with its process/project/context; blank frames are refused; counts as pass proof.
  Caveat: the capture does NOT composite the engine debug canvas, so stat overlays (`stat RHI`,
  `stat unit`) and HUDs such as `au.Debug.Sounds 1` never appear in it. Take that evidence from the
  log (e.g. `au.DumpActiveSounds`) or `uap report diag` instead (ClickUp 86akjxr6j).
- `uap input hold <Key> --seconds N` / `uap input axis <AxisKey> <v> --seconds N` /
  `uap input release [<Key>]` / `uap input status` -- **sustained** input. `rc InjectKey` is ONE
  event: the round-trip is ~1s so re-injecting per poll cannot cover a sub-second window, and any
  `FlushPressedKeys` silently drops a latched key. These re-assert the input every frame inside the
  engine and then release. `axis` is the VR locomotion verb -- thumbsticks are analog axis FKeys,
  not buttons. Both return immediately (the hold continues in-engine) so you can read state WHILE
  it is held; `--wait` blocks instead. All four return JSON, so a refusal says why -- and a
  refused call presses nothing. Bare `uap input release` is the RECOVERY hatch: it clears every
  hold AND flushes any key the engine still has down, so a stuck key never needs a PIE restart.
- `uap input sequence "<script>"` -- **a whole timed script in ONE call, played in-engine against world
  time. Use it for any timing window under ~1.5 s** (a vanishing platform, an obstacle gap, a jump
  0.85 s into a run). `hold`/`axis` start counting when the call ARRIVES, and the CLI-to-engine hop adds
  0.2-0.6 s of jitter to that, so two CLI calls cannot be timed against each other. A sequence parses the
  script on the CLI side, ships it as JSON, and the plugin plays it from a core ticker (RunInputSequence),
  so every offset is relative to arrival and the round trip stops mattering. Example:
  `uap input sequence "hold W 0-2.0s; press SpaceBar at 0.85s"`. Statements split on `;` or a newline:
  `hold <Key> A-B` | `hold <Key> at A for D` | `hold <Key> from A to B` | `press <Key> at T [for D]`
  (0.1 s down by default) | `axis <Key> <v> A-B`; times are seconds (`0.85`, `0.85s`) or `850ms`.
  `--at +1.5` pins the start 1.5 s after arrival (in-engine), `--at 412.7` at that absolute world time,
  `--wait` blocks and reports `playback.max_error_ms`, `--dry-run` only parses. It returns at once by
  default. `uap input sequence-status` shows when each step ACTUALLY fired (world time, frame,
  `start_error_ms`: 0 up to one frame, never early). A step is delivered on the first game-thread tick
  at or after its time, so the bound is one frame. Steps live in the same hold registry as `input hold`
  (`input status` shows them; `input release` cancels the rest of the script). One key cannot overlap
  itself and a key already held is refused; the whole script is validated before anything is pressed.
- `uap sample start <object> <property> --seconds N` / `uap sample read` -- record a property
  once per frame in-engine and get the series plus `delta_mean`/`delta_max`/`delta_p95`/`hz`.
  This is how you measure anything sub-second (judder, a 0.6s wind-up, a one-frame pop);
  `object` accepts `PlayerPawn`/`PlayerController`/`PlayerCameraManager`, an actor name, or an
  object path, and `property` accepts a dot path or a computed leaf like `WorldLocation`.
- `uap log cursor` / `uap log since <cursor> [--grep RE]` / `uap log tail [--lines N]
  [--grep RE] [--category C] [--verbosity V]` -- read the editor log through the plugin, so log
  evidence lands in the report and targets the SAME editor as every other verb. Grab a cursor
  BEFORE driving the condition, then read `since` it.
- `uap helpers [--grep RE] [--names]` -- list the project's test helpers with their arg schemas.
- `--agent <token>` and `--project <name>` are accepted by EVERY verb (ignored by the ones that
  do not touch the editor), so you can pass the same flags on every call in a run without
  special-casing which verb takes what.

## Writing a project-specific preset

`/AgentPlayerTest` is the general, question-driven form. For a system you test repeatedly,
bake a preset:

1. Copy `.claude/commands/agentplayertest.md` to a new command, e.g. `.claude/commands/mytest.md`.
2. Hard-code the scene (which level to load), the acceptance checklist (one `uap report assert`
   per check), and the test helpers it relies on.
3. Expose game-truth reads as C++ test helpers so the preset reads them with
   `uap rc CallTestHelper Name=... JsonArgs={}` (see `docs/writing-test-helpers.md`).

The preset stays in your project; the plugin only ships the generic command.

## Verifying the PIE-stop fix (known-issues #25)

`uap pie stop` used to answer `ok:true` while PIE kept running. The fix has two halves and they
are verified separately, because the plugin half needs a rebuild and the CLI half does not.

**Prerequisite for the full check:** the project's vendored plugin copy must be synced and rebuilt
(`Restart-Editor.ps1`) so the editor exports `StopPIEEx` and `IsPIEInProgress`. Without it the CLI
still confirms the stop, but at the reduced guarantee it labels `degraded: true`.

1. **Preflight.** `uap status` -> `rc_reachable:true`. Confirm the plugin is new enough:
   `uap rc IsPIEInProgress` must return `{"ok": true, "result": false}` on an idle editor -- a 404
   / "this editor's plugin has no ..." means the rebuild has not landed.
2. **The original race, on purpose.** Start PIE and stop it IMMEDIATELY, with no wait in between:
   `uap pie start --no-wait` then, as the very next command, `uap pie stop`. (`--no-wait` is
   required to reproduce it now -- a plain `pie start` blocks until the world is live, which closes
   the window the race lives in. That is the fix working, not the test failing.)
   * Expected now: the stop reports `cancelled_queued_start: true` (it consumed the queued start
     rather than racing it) and `stopped: true`.
   * The bug: `{"ok": true, "result": true}` returned in well under a second, followed ~4s later by
     `Creating play world package` in the log and a live PIE window.
3. **Check the editor, not the JSON.** Two independent reads, because the whole point is that the
   verb's own answer was the thing lying:
   * the OS window title on the editor's PID -- `<Project> Preview [NetMode: ...]` means PIE is
     LIVE; `<Project> - Unreal Editor` means it is gone;
   * `uap log tail --grep "Shutting down PIE online subsystems"` (and `--grep "Creating play world
     package"` for anything that came up after your stop).
4. **The normal path.** `uap pie start` (it blocks; expect `playing:true` and a non-zero
   `waited_seconds`) -> `uap pie stop`. The stop should
   report `was_playing: true`, `stopped: true`, and a `waited_seconds` that is non-zero: teardown
   takes at least a tick, so an instant return is itself the symptom.
5. **The timeout path** (optional, needs a wedged teardown; skip if you cannot produce one). With
   `--timeout 2` against a session that will not tear down, the verb must exit non-zero with
   `stopped: false` and an error saying the editor is NOT free -- never `ok:true`.
6. **The lease guard.** While PIE is live:
   `uap lease acquire exclusive --reason pie --agent verify` then
   `uap lease release --agent verify` -> must REFUSE with `pie_live: true` and exit 1, and
   `uap lease status` must still show `verify` holding it. Stop PIE, release again -> succeeds.
   (`--force` releases anyway; use it only to hand over a live session deliberately.)
