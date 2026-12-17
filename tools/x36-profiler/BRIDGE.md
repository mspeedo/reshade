# ReShade Universal Control / X36 Live Bridge (experimental)

Launch a temporary session only when needed. Normal sessions control ReShade and X36. Benchmark sessions control the locally chosen host. Only explicit deployment mode can install persistent updates. There is no shell or remote directory browser.

## Controller self-update (protocol 25)

Start Start-BenchmarkDeploy.bat beside X36Bridge.exe and EOTF_Boost_X36.fx. The BAT creates X36Launcher.exe from the first installed controller. This stable local supervisor stays open while the controller restarts. Allow Actions read access in mspeedo/reshade. Direct X36Bridge.exe launches retain the previous behavior with self-update off.

Check bridge_update_enabled, bridge_build and bridge_run in status. With the normal session and id fields, submit

    {"op":"bridge_update"}

An optional commit field pins the expected latest successful SHA. The channel is fixed to owner pushes on mspeedo/reshade, branch feat/bridge-deploy, workflow x36-colourspace.yml, artifact X36-Deploy-Bridge-win64. A matching or older run returns already_current. The ordinary deploy operation cannot replace the controller. No background polling or changes to the benchmark binaries are involved.

An update first verifies the GitHub archive digest. Wait for the staged result, then rediscover status and protocol with the new session ID. Do not queue more work in the previous session. Confirm bridge_update_result.state is updated and bridge_build matches the staged commit. The controller exits after cleanup, and the launcher verifies the installed build identity and self-test. A bridge-managed benchmark that was running restarts with its saved launch configuration. Temporary shader overrides and live scene progress do not carry across. Session expiry is unchanged.

If startup fails before readiness, the launcher restores X36Bridge.previous and tries the previous controller once (rolled_back). If the machine loses power during activation, run the BAT again to recover. If startup hangs, stop the launcher and bridge before restarting the BAT. The launcher never overwrites an unrelated local change during recovery. Use the private mailbox only with trusted operators.

## Deployment and Frame Warp (protocol 24)

For an existing benchmark installation with the X36 profiler and bridge DLL, put X36Bridge.exe and Start-BenchmarkDeploy.bat beside the active EOTF_Boost_X36.fx. Close the benchmark. Run the BAT there or pass the absolute BenchmarkHost12.exe path as the first argument. It checks the parent and grandparent directories. The default proxy is dxgi.dll. For other installations use the usual benchmark command below with --deploy and --proxy d3d12.dll or --proxy ReShade64.dll. Stop with Q or Ctrl+C.

Use the existing private mailbox credential. Builds require GitHub Actions read access to the three build repos. If needed, supply a separate fine-grained Actions read token in X36_ACTIONS_TOKEN or a local actions-token.txt next to the BAT (CLI --actions-token-file). Keep tokens private and out of Git. The bridge never sends the bearer token to the artifact storage redirect. A local executable runs with your user privileges. Use a dedicated benchmark directory and review build sources. Do not use this mode with games.

### For agents

Read deployment_enabled in status. Add current session and increasing id to each example. Wait for successful build, pin the exact SHA and artifact ID and use only filenames present in that archive. The GitHub archive digest, owner, event, successful run and head commit must match. Only mspeedo push or manual builds in the three repositories qualify. The package should contain x64 builds. Deployment verifies host rendering and profiler IPC, not every shader or add-on. Keep the benchmark stopped for the first update. Restarting while it runs preserves its launch config. A failed installation restores the previous bytes and leaves the host stopped. A deploy_rollback job swaps the last successful transaction back. A pending journal is recovered on the next launch with the same deployment options. Local edits block rollback. Backups are in .x36-deploy under the host folder.

    {"op":"deploy","repo":"QD-OLED-APL-FIXER","artifact":17130533488,"commit":"974852380f65232d0eb977cf9b0cd9de322f8068","files":["BenchmarkHost12.exe","ShaderBench.addon64"]}
    {"op":"deploy","repo":"workbench","artifact":17133001214,"commit":"b2f830bf1e661d6056291290b088c5a272b4fe31","files":["reflex2warp.addon64","reflex2warp_input.exe"]}
    {"op":"deploy_rollback"}

These IDs expire. Resolve replacements from successful runs. The reshade repository supports ReShade64.dll (mapped to the configured proxy) and X36Profiler.addon64. Other *.addon64 files go beside the benchmark. *.fx and *.fxh go beside X36. Omit artifact for pinned public files in QD-OLED-APL-FIXER/Shaders. Files persist after session end. Existing shader_commit requests remain temporary.

### Measurement

Install NVIDIA nvngx_latewarp.dll separately beside nvngx_dlss.dll. Use the instrumented workbench build alone. Close overlays and keep the benchmark in the foreground. Timing jobs launch a fresh D3D12 host and close it afterwards. Run the same job with enabled false for host baseline and true to measure. Compare 30/45/60/90 base FPS and framegen 1/2/4 separately. Use the existing mfg_unlocker option only when configured. The camera choices are warp-spin, warp-snap, warp-reverse, warp-walk and interactive warp-mouse.

    {"op":"framewarp_test","config":{"camera":"warp-spin","dlss":"quality","fps":60,"framegen":2},"seconds":8,"advance":100,"cap_ms":0,"enabled":true}
    {"op":"framewarp_compare","config":{"dlss":"quality","width":3440,"height":1440}}

Times are milliseconds. GPU timestamps cover in-game warp preparation through composite. CPU record time includes command submission. Submission gaps are diagnostic only. The angular estimate compares the submitted real-picture yaw to a scripted target at the estimated horizon. Late matrix writes, queueing and FG scheduling can change the displayed result. Pixel error uses the center focal length and vertical FOV of one radian. No hardware click-to-photon or display drop measurement is implied.

Raw timing option uploads host.csv (host index, QPC ms, interval ms, FG active) and warp.csv (sequence, host index, camera id, generated, warped, QPC ms, CPU ms, GPU ms, lead ms, submitted yaw degrees, signed submission error degrees, comparable, scene time seconds). Rows may include warmup and drain. No image upload is required for comparison. Probe and reference use frame 120 at zero scene time with identical jitter schedules. A fixed +1 degree rotation compares pre/post warp against a separate render in RGB10 PQ code values. Large error means mean absolute channel error of at least 32 codes. Inspect the edge and center metrics separately. This isolates a single pose and includes reconstruction differences from DLSS and downstream effects.

## One-time setup

1. Make a new **private**, initialized GitHub repository in the mspeedo account
   (for example mspeedo/x36-bridge-mailbox; add a README). Give your ChatGPT
   GitHub connection access to it. Do not reuse a repository containing secrets.
2. Create a fine-grained GitHub personal access token restricted to that one
   repository with Contents read/write (Metadata read is automatic). Do not
   paste the token into chat. Enter it only into the local bridge prompt.
3. Back up the existing ReShade DLL and profiler add-on. Install the supplied
   ReShade64.dll (rename to existing proxy DLL name, usually dxgi.dll) and
   X36Profiler.addon64 in the game folder. Use the matching protocol 23 DLL, add-on and bridge executable.
4. Put X36Bridge.exe beside EOTF_Boost_X36.fx in the actual shader directory.
   Launch the game, ensure the X36 technique is enabled. Run the bridge manually;
   supply mailbox name, token, game PID (Task Manager > Details), session
   duration, and type START. Return to the game. Tell ChatGPT the repo name
   and printed session ID, never the token.

The bridge displays status in a console. Closing normally with Ctrl+C or
expiry restores the original shader and changed runtime uniforms/technique states, with a reload
confirmation. If the game crashes, the process is killed, or reload fails,
the original file may require manual recovery from
.EOTF_Boost_X36.fx.bridge-original.bak (in the shader directory). Stale
%LOCALAPPDATA%\X36Bridge\active.lock can be removed only after confirming
the previous bridge is not running. The add-on stops accepting commands
after the local lease expires. Do not edit the shader concurrently.

## Reproducible benchmarks (protocol 23)

Install the matching ReShade64.dll, X36Profiler.addon64 and X36Bridge.exe.
The benchmark host does not need an update. Check connected capabilities
for `pair_inherit_v1` and `benchmark_reload_v2` before relying on recovery.

Test plans now start from benchmark defaults. Each step inherits the previous
step's configuration. To continue from the last session configuration, set
`inherit_config` to true. An isolated plan restores the previous launch
preferences when it closes the host. With `close_after:false` the running
host keeps its final workload. Standalone jobs still inherit launch settings.

```json
{
  "session":"SESSION","id":1,"op":"test_plan","inherit_config":false,
  "require":{"fg_active":true,"fg_multiplier":2,"dlss_enabled":true,
             "output_resolution":[3440,1440],"patterns":false,"paused":false},
  "steps":[
    {"name":"Day","config":{"mode":"pq","lighting":"daylight","dlss":"quality","framegen":2},
     "job":{"op":"test","seconds":3}},
    {"name":"Night","config":{"lighting":"night"},"require":{"lighting":"night"},
     "job":{"op":"test","seconds":3}}
  ]
}
```

Optional `require` checks observed runtime fields at measurement boundaries.
A missing or mismatched field fails the step. Use it on test, fps, profile,
compare, test_matrix or capture jobs. Within plans the nested job takes
precedence over the step, then the plan. Consult protocol.json for keys.
These are host state checks, not continuous monitoring or proof of display FPS.
For a paused capture explicitly require FG inactive if appropriate.

The reserved X36 candidate compiles under the canonical effect's preset
definitions in memory. Its resources stay separate. Before timing, the
profiler compares the discovered macro lists and reports the first differing
identifier without values. Older DLLs retain the stored-definition check.

For an active, unmodified X36 baseline in a bridge-owned benchmark, the
profiler can re-enable a lost technique, wait for a fresh render, then try
one native clean reload. This may clear the ReShade effect cache. A remaining
reload-stage failure permits one restart with the same staged shader and
launch configuration. The bridge verifies readiness again before profiling.
Game sessions never restart. Inspect `reload_result` on standalone tests.
Do not retry failed restoration, cancellation or unsaved preset errors.

## Mailbox protocol (for ChatGPT)

Read x36-bridge/status.json in the private mailbox. Write
x36-bridge/request.json with the current session ID and increasing integer
job ID. Use exactly one job at a time; wait for state ready or closed.
Example:

    {"session":"<32 hex session>","id":1,"op":"test",
     "shader_commit":"<40 hex commit in mspeedo/QD-OLED-APL-FIXER>",
     "settings":{"EnableNeuralSharpen":true,"HDRSaturationPercent":120,
                 "NeuralSharpenMotionBoost":0},
     "seconds":10,"warmup_ms":1000,"raw":false}

Only Shaders/EOTF_Boost_X36.fx at that exact public repository commit can be
downloaded. Omit shader_commit to keep the current file. Settings are
resolved against the compiled X36 effect's actual scalar uniform types. No
shader-specific setting name or UI-range allowlist is applied. Unspecified
settings stay unchanged. Both bool and integer values are supported; use
`EnableHighlightDetailRecovery: 2` for v10 Enhanced. seconds is
1-30, warmup_ms 0-10000. raw=true includes original profiler CSVs and session
metadata. Default uploads summary and compact per-frame timings with all
named pass durations and gaps. No game images are uploaded.

Other operations:
    {"session":"...","id":2,"op":"status"}
    {"session":"...","id":3,"op":"restore"}
    {"session":"...","id":4,"op":"finish"}

Result: x36-bridge/results/<session>/<id>/result.json and summary.json
(for tests), with referenced timing CSV paths. Raw CSVs are chunked at
line boundaries. Read all parts in order. Never supply arbitrary paths.
Use separate shader commits for experiments, always verify result
shader_sha256 and settings. Do not submit a new job until previous finishes.

## Universal ReShade runtime control (protocol 7)

Install the matching `X36Bridge.exe` and `X36Profiler.addon64` from the same
build. The instrumented ReShade DLL is not required for runtime control,
but it remains required for X36 GPU timing. Ordinary full-add-on ReShade
must be compatible with the add-on API version.

All normal game/profiling sessions support the following operations when
the add-on advertises `universal_controls_v1` in its status. The selected
runtime must be running and its effects loaded. For control without X36,
place the controller anywhere locally and start:

```bat
X36Bridge.exe --control-only --repo mspeedo/x36-bridge-mailbox --game Game.exe --minutes 0 --token-file token.txt --yes
```

This optional mode does not require, read, back up or replace the X36
shader and does not permit X36 profiling/replacement jobs. The current
benchmark startup command is unchanged. For benchmark-mode universal
control, first start the benchmark with the existing benchmark_start
operation if it is stopped.

Every operation uses the usual session ID and next job ID. Example
requests (replace identifiers with discovered names):

```json
{"session":"SESSION","id":1,"op":"techniques"}
{"session":"SESSION","id":2,"op":"techniques","offset":8}
{"session":"SESSION","id":3,"op":"uniforms","effect":"SomeEffect.fx"}
{"session":"SESSION","id":4,"op":"technique_set","effect":"SomeEffect.fx","technique":"SomeTechnique","enabled":true}
{"session":"SESSION","id":5,"op":"uniform_get","effect":"SomeEffect.fx","uniform":"Tint"}
{"session":"SESSION","id":6,"op":"uniform_set","effect":"SomeEffect.fx","uniform":"Tint","values":[0.8,0.9,1.0]}
{"session":"SESSION","id":7,"op":"uniform_set","effect":"SomeEffect.fx","uniform":"Mode","values":[2]}
{"session":"SESSION","id":8,"op":"uniform_set","effect":"SomeEffect.fx","uniform":"Weights","index":1,"values":[1,2,3,4]}
{"session":"SESSION","id":9,"op":"effects_set","enabled":false}
{"session":"SESSION","id":10,"op":"fps","seconds":10,"warmup_ms":2000,"effects_enabled":false}
```

Technique discovery returns effect filename, technique name, and current
enabled state. Uniform discovery returns the exact uniform name, runtime
type, rows, columns, and array length. Catalogs are paginated; follow
`next_offset` until null. `uniform_get` returns the values of one element;
`uniform_set` accepts all components of the scalar, vector or matrix
in row-major order. For arrays, use the zero-based `index` of the element.
A non-array uniform uses index zero. Effect-wide uniforms can be shared by
multiple techniques in the same effect. `effects_set` toggles ReShade's global
effects enable switch and restores the original state on `restore` or shutdown.
`fps` records present-interval frame times and computed FPS statistics
(`from_mean_interval`, `from_median_interval`, `p01_low`, `p05_low`) even when
all effects or X36 are disabled; both `fps` and `test` also accept optional
inline `effects_enabled`, `techniques`, and `uniforms` overrides that are
automatically restored after capture.

Supported types include bool, int, uint, float and ReShade min16 variants.
Values are validated for native type/shape and finite representability,
not hardcoded slider ranges or an X36 allowlist. Runtime-managed source
uniforms (timer, frame count, etc.) are not editable user settings. Compile-time
preprocessor definitions, texture bindings, presets and arbitrary shader
files are outside this runtime-uniform protocol. Effects with ambiguous
duplicate filenames are subject to ReShade's filename-based API lookup;
use unique effect filenames. Disable SkipLoadingDisabledEffects and
Performance Mode if effects or uniforms are missing from the catalog.
The global ReShade effects switch is reported by status; enable it locally
if technique toggles do not produce output.

Each write is verified against runtime readback. Original values of modified
uniforms and technique states are captured before their first change and
restored on restore, clean shutdown or lease expiry when the runtime remains
available. No new GPU passes are added. Normal X36 compare/measurement
operations retain their existing exclusivity and integrity checks; generic
control cannot interrupt an in-flight comparison, capture or calibration.
The X36 legacy timing columns are retained for compatibility; they are
not a control allowlist. Generic control is not a new arbitrary-technique
GPU profiling operation.

The private mailbox now contains requested technique names, editable uniform
metadata and explicitly requested uniform values in addition to the prior
timing/diagnostic data. Use a dedicated private mailbox, and stop the session
when no longer needed.

## Limits

A manually started session defaults to 20 minutes, with 1-60 minutes available.
Explicit local opt-in with `--minutes 0` removes the overall deadline; it does
not install a service or survive process exit. The local add-on lease still
renews for <=30s, bounded by the session deadline plus a short cleanup
allowance in finite mode. Unlimited mode publishes `expires_unix: null`
and `unlimited_session: true` in status.json. Stop with Q or Ctrl+C, or finish
through the mailbox. All per-operation timeouts and validation remain. The bridge
only accepts requests for the active random session. The local lease may survive
up to 30 seconds after the remote deadline solely for cleanup. Jobs are not automatically
executed after the session closes. No credentials in files or requests.
Anyone able to write to the dedicated private mailbox during the session
can issue the allowed shader jobs, so restrict repository access. Shader
experiments can still cause visual corruption, compilation failure, GPU
hangs, or game crashes. Use offline/supported games and don't run other
profilers simultaneously. ReShade timestamps are not hardware counters.
Normal game sessions have no automatic user input, camera movement, or game process control.
The user must keep the game rendering and position the test scene. Benchmark mode is the
explicit, narrowly scoped exception described below.

## Compiler diagnostics and recovery

The mailbox opens even if the add-on is disconnected or no shader compiled. Select the local ReShade log at startup (auto-detected if possible). ReShade error and warning records (including multiline compiler and runtime messages), and filtered benchmark diagnostics, are uploaded initially and whenever the diagnostics change. The latest pointer is `x36-bridge/diagnostics.json`. A `diagnostics` job requests an immediate scan. A `reload` job optionally accepts `shader_commit` to install a revision and reload without profiling. If the technique is missing, ReShade reloads all effects without modifying any other shader files. Failed reloads remain installed until restore or another revision so their errors can be examined. The original file is backed up as before. Logs are bounded to the last 16 MiB and local path redaction is best effort. Use the private mailbox only.


## Batch / unattended prompts

Manually run Start-X36Bridge.bat alongside X36Bridge.exe in the shader folder.
Edit GAME to the exact executable image name in Task Manager (Details tab),
MAILBOX to your dedicated private repository, and MINUTES to 1-60 (or 0 for an explicitly unlimited session).
Provide the token via X36_BRIDGE_TOKEN in the parent environment, or a local
token.txt file beside the batch. The token file is plaintext; restrict access
and do not share, sync or commit it. The bridge never takes a token as a
command-line argument, so it is not shown in the process command line.

Example:

    X36Bridge.exe --repo mspeedo/x36-bridge-mailbox --game CrimsonDesert.exe --minutes 30 --wait-game 120 --token-file token.txt --yes

--game finds the exact Windows executable image name; if there are multiple
matches, the bridge stops and requests an explicit --pid instead. --wait-game
waits for a process (up to 300 seconds); it does not start the game. --log
optionally selects the local ReShade log, otherwise it is auto-detected.
--yes is the explicit authorization supplied by the user running the batch;
missing required input is an error, not a hidden prompt. Normal interactive
startup is unchanged. Ctrl+C or expiry still restores the original shader
and closes the session; no startup task or persistent service is installed.


## Clean shutdown and interrupted sessions

Press Q in the running bridge console (no Enter needed), or Ctrl+C/Ctrl+Break.
The bridge stops accepting jobs, cancels a pending local operation, restores
the original shader bytes, requests reload if any shader was replaced,
restores captured settings, removes the lease and reports closed. If the
game isn't rendering or the add-on is disconnected, file restoration still
runs; reload/settings confirmation may fail and the backup is retained.
Use Q rather than the window X, which Windows may forcibly terminate before
cleanup finishes.

The new session.guard file is permanent and protected by a Windows byte
lock; file existence does not block startup and the OS releases the lock
on process termination. The old active.lock is a compatibility marker;
stale markers from the new version are removed immediately after acquiring the
OS lock. Legacy markers are removed after their short lease expires, to avoid
overlapping a still-running older client.
A previous backup identical to the current shader is reused automatically.
A transaction journal allows automatic recovery if a previous candidate
shader was installed when the process stopped. An unrelated local edit
is never overwritten automatically. If an older backup differs and has no
valid journal, inspect it and, only if you want that backup restored, add
--recover-original to the local startup command. Forced closure is
recoverable but cannot guarantee live reload or settings restoration.
The packaged DLL is now the corrected 6.8.0 version from run 47335766491.


## Agent workflow: precompiled A/B/A comparison (preferred for performance)

Use the new **compare** operation for shader-code optimization rather than three
separate test jobs that replace/recompile the canonical shader. Both the new
EXE and add-on are required; use the matching instrumented DLL for automatic definition inheritance.
The canonical shader currently installed is A (baseline); B is the exact
public commit specified as shader_commit. If a different baseline is needed,
install it with a separate reload job first and verify its hash. Never assume
the installed file is main. Keep the camera stationary and FG mode unchanged.

Prerequisites: only X36 enabled, ReShade Performance Mode OFF, SkipLoadingDisabledEffects
OFF, overlay closed, both variants have identical effective preprocessor
definitions and scalar user-uniform schemas. If these conditions fail, the
operation fails rather than silently benchmarking different settings. The
bridge does not modify ReShade profiles or global preprocessor settings.

1. Read status.json and ensure state ready and comparison_mode is
   precompiled_pair_v1. If uncertain, issue a status job: compare_supported
   must be true, confirming the new add-on as well as the new bridge EXE.
   Read the preceding result if any. Use the current session ID and
   last_job+1. Do not send concurrent jobs.
2. Create candidate on a separate test branch, commit and use full SHA.
   Do not update main without user approval.
3. Write one request, e.g.:

       {"session":"<32 lowercase hex>","id":42,"op":"compare",
        "shader_commit":"<40 lowercase hex candidate>",
        "rounds":5,"seconds":5,"warmup_ms":3000,"raw":false}

   Optional settings uses the existing allowlist and is applied to baseline
   before its scalar user uniforms are snapshotted. Unspecified settings are
   preserved. rounds must be 3,5,7,9; seconds 1–30, warmup_ms 0–10000.
   Defaults are five windows of five seconds with 2000 ms warm-up.
   Ensure enough session time remains for preparation and capture.
4. The bridge creates only the reserved EOTF_Boost_X36_BridgeCandidate.fx
   file beside the canonical effect. ReShade shares same-named texture resources,
   so the bridge renames candidate texture identifiers and the technique
   (not pass names). For X36's automatic filename-hash aliases, it validates
   complete texture coverage and replaces the alias block with its reserved
   candidate prefix. Other token-pasting, pooled textures, unsupported
   includes/namespaces and ambiguous declarations are rejected. It never
   writes the candidate over A.
5. The add-on reloads once to discover B, synchronizes scalar user uniforms
   from A (runtime-source uniforms, e.g. timer, are not overwritten), primes
   B and A until each renders, and records the reload generation. The
   first render may initialize pipelines. No effect reload is allowed after
   priming. Switching uses set_technique_state, never profile loading.
   Only one variant is enabled. Each window waits for a verified render,
   then warm-up, then timestamp capture and readback drain.
6. All A-B-A[-B-A...] windows execute locally with no GitHub traffic between
   them. A is re-enabled and B disabled on completion or cancellation;
   the owned temporary source is removed after verified baseline restoration.
   B may remain loaded but disabled until the next effect reload. A forced
   exit releases the lease and the add-on attempts to return to A; the
   candidate ownership journal permits safe stale-file cleanup next launch.
7. Read result.json and summary.json at results/<session>/<id>/, then each
   windows/<1-based index>/summary.json and referenced timing_files as needed.
   Verify status ok, comparison_mode precompiled_pair_v1, restored_baseline,
   baseline_sha256, candidate_commit, candidate_sha256 (raw source),
   candidate_loaded_sha256 (resource-renamed source), each window variant/hash,
   valid_without_overlay and settings. No results are valid if a reload or
   uniform mismatch invalidated the pair. For a failed result read diagnostics
   pointer and retry only after fixing the reported issue.
8. The comparison object contains each B's median difference from the mean
   of its adjacent A medians, plus median/min/max savings and maximum A drift
   for technique_ms, sum_pass_ms and outside_pass_ms. Positive savings mean B
   is faster. This is a drift estimate, not a statistical significance claim.
   Compare named pass distributions and per-frame cadence, not just totals.
   With FG, periodic GPU scheduling stalls can migrate between passes and
   outside-pass gaps; compare typical and tail timings and frame-phase groups.
   Repeat if A drift is comparable to savings, or effects differ between
   neighboring windows. Keep all other shader/game settings fixed. Do not
   claim visual parity from timing data; user must inspect output separately.

The existing test/reload/status/diagnostics/restore/finish operations remain
available for legacy tests. The compare operation is intended for compatible
X36 optimization revisions, not arbitrary shader schemas or shader includes.
A/B resource isolation raises VRAM use; history is separate and freezes while
a variant is inactive. Warm-up is necessary for temporal APL, motion and
cache behavior, so prefer 3–5 seconds or longer within the supported range.
No automatic camera control or screenshots.

Effective preprocessor definitions are checked both before and after the
initial discovery reload; files are hash-checked again after the last window.


## Benchmark mode (bridge protocol 4)

Install the current BenchmarkHost12.exe from the QD-OLED-APL-FIXER
`tools/shader-benchmark` branch, with the X36 profiler add-on and appropriate
ReShade proxy in the benchmark executable directory. Place X36Bridge.exe
beside the actual EOTF_Boost_X36.fx used by that installation. Start the bridge
manually once, while the benchmark is stopped, using a local absolute path:

    X36Bridge.exe --repo mspeedo/x36-bridge-mailbox --benchmark "D:\Benchmark\BenchmarkHost12.exe" --minutes 60 --token-file tkn.txt --yes

The mailbox stays ready with no benchmark process running. It never adopts or
kills a process it did not launch. Only the chosen host can be launched. See the later protocols for capture and launch options. Session expiry, Q, Ctrl+C and finish close the bridge-owned
benchmark after attempting shader/settings restoration. Close gracefully first;
terminate only the bridge-owned process if it does not exit. The bridge removes
old IPC commands and ready markers before relaunch and binds the local lease
to the new PID. ReShade log defaults to ReShade.log beside the selected exe.

### Agent protocol

Read status.json and check benchmark_control=true. Use the same session and
monotonically increasing job IDs for ALL jobs. Wait for ready and inspect the
result.json of each operation before issuing another. Examples (replace SESSION):

    {"session":"SESSION","id":1,"op":"benchmark_status"}
    {"session":"SESSION","id":2,"op":"compare","shader_commit":"FULL_SHA","rounds":5,"seconds":5,"config":{"mode":"pq","width":3440,"height":1440,"fps":120,"dlss":"quality","framegen":2,"camera":"static"}}
    {"session":"SESSION","id":3,"op":"compare","shader_commit":"OTHER_FULL_SHA","rounds":5,"seconds":5}
    {"session":"SESSION","id":4,"op":"test","shader_commit":"THIRD_FULL_SHA","seconds":5,"close_after":true}
    {"session":"SESSION","id":5,"op":"benchmark_restart","config":{"dlss":"off","framegen":1,"fps":120}}
    {"session":"SESSION","id":6,"op":"benchmark_set","config":{"paused":true,"camera":"static","lighting":"daylight","artifact_stress":true}}
    {"session":"SESSION","id":7,"op":"benchmark_close"}
    {"session":"SESSION","id":8,"op":"finish"}

benchmark_start launches only if stopped. benchmark_restart closes and relaunches
with the previous configuration plus supplied overrides. Launch/restart defaults
to direct borderless fullscreen using the host's --fullscreen option and
verifies the first rendered frame. The updated host is required; there is no
windowed-then-resize fallback. Set fullscreen=false explicitly in
start/restart config for a windowed workload;
this launch preference persists across restarts. A live benchmark_set fullscreen
toggle does not change the stored launch preference. Fullscreen uses the actual
monitor dimensions, not necessarily the requested window size. benchmark_close leaves the
mailbox running. benchmark_status reports running, PID, requested configuration,
actual runtime scene flags when supported and add-on connection status. Launch waits
up to 45 seconds for the profiler, then returns the observed connection status;
if not connected, inspect diagnostics and status before running compare/test.
A reported launch configuration is requested, not proof of DLSS/FG activation.
Matching current hosts additionally return runtime.render_resolution and
runtime.output_resolution (width/height arrays), streamline, dlss_enabled,
fg_multiplier, fg_active, inspection_zoom, and rendered_frame. These are
host-reported applied configuration/state, not independent GPU proof of
the presented-frame ratio. Older hosts omit these optional fields.
benchmark_reset restarts the live scene timeline and frame index, invalidates
TAA/DLSS history and shadow/frozen-frame caches without restarting the process;
it confirms consumption of the reset by the render loop, not a completed GPU frame.
For benchmark-owned processes, compare resets the scene once after each
resident technique selection, waits for reset consumption, then uses the
standard time-based warmup and capture. Both shaders remain compiled; there
are no per-window reloads or process restarts. No phase handshake or exact
frame-count matching is required. Reports include scene_reset_per_window=true,
measurement_clock=wall_time, phase_synchronized=false and the verified scene
workload. Sample counts and exact animation phases can differ slightly.
Close overlays, disable H/G, reset zoom and avoid resizing or interacting
with the scene during comparisons. For a deterministic simulation timestep,
optionally launch with fixed_scene_step=true; this does not synchronize exact
capture frames. Private shader resources are warmed rather than cleared.
Ordinary game compares remain time-based without scene reset.
The bridge reports the failing local operation and allowlisted profiler error
reason, without forwarding arbitrary local responses.

Start/restart config examples (omitted fields retain the previous configuration). **For authoritative options, query the installed executable as described under Benchmark capability discovery below.** These examples are not a validation schema:

- mode: pq, scrgb, sdr; width: 640–7680 or 0; height: 480–4320 or 0 (0 automatic monitor-relative size); fps: 0–1000 (0 uncapped);
  peak_nits: 100–10000; camera: pan, static; lighting: sunset, daylight, night.
- dlss: off, dlaa, quality, balanced, performance, ultraperformance; framegen: 1–6
  (1 off; hardware and runtime support determine which modes actually work);
  rt: off, high, pathtraced (aliases pt/ultra, DXR 1.1 ray tracing / path tracing tier).
- Boolean: taa, ao, bloom, balloons, artifact_stress, patterns, hdr_stats,
  gpu_profile, paused, flush_l2, fullscreen, fixed_scene_step, legacy_cloud_shader,
  legacy_cloud_motion. The last three are restart-only diagnostic options;
  normally leave them off. fixed_scene_step advances by the requested FPS
  timestep; the default interactive clock follows elapsed time.
- Flexible benchmark parameters: any additional safe key/value pairs in `config`
  (mapped to `--<key-with-dashes> [value]`, with `null` clearing a stored option)
  and optional `"extra_args": [...]` token arrays are accepted at launch/restart.
  File-path keys/flags (`path`, `exe`, `image`, `done_file`, `log`, etc.) and
  shell/path characters remain blocked.

Defaults: PQ, 3440x1440, 120 FPS, 1300 nits, static daylight, DLSS off, FG off,
borderless fullscreen (native monitor resolution),
TAA/AO/bloom/balloons on; other flags off. Runtime benchmark_set accepts explicit
boolean values for paused, taa, ao, bloom, balloons, artifact_stress, patterns,
gpu_profile, hdr_stats, fullscreen and camera/lighting enums. Current
Streamline hosts allow these live settings, including patterns, pause and HDR
statistics; DLSS requires taa=true. FG suspends during pause, patterns and
inspection zoom. Fullscreen waits for the deferred state transition; a resize
can still need warmup before measurement. Startup settings (resolution, FPS,
DLSS mode, FG multiplier, diagnostic flags) require benchmark_restart.
Reference-test and image replay are not part of this protocol; it controls
the landscape host. Older fixed-scene builds still support lifecycle and reset.
Use matching current benchmark and bridge artifacts for the extended controls.

Scene-reset comparisons use the existing benchmark reset control and standard
profiler command. The experimental host phase interface is no longer used.
Direct fullscreen startup requires the updated benchmark host and bridge.

There is one benchmark lifecycle: a successful test or compare automatically
starts the owned process if stopped, then keeps it running for subsequent jobs
by default. Prefer close_after=true on the final test or compare of each
candidate round, when status advertises benchmark_close_after=true. This
boolean defaults to false. The bridge closes its owned benchmark and verifies
the session original shader before uploading timing files; it leaves the
mailbox session ready for future jobs. The measured PID remains in the report,
with benchmark_closed=true and restored_original=true. If the last job was
not marked close_after, issue benchmark_close immediately after the final
measurement (or finish to close the entire bridge). Do not leave the benchmark
running while analyzing results or developing another round of candidates.
Session expiry and local shutdown also close it. A failed measurement closes
the owned process and attempts verified restoration before another job.
Compare jobs restore A and remove the reserved candidate source before
uploading. Subsequent comparisons
stage the next candidate and perform one discovery reload before priming; no
reload between timed windows. Standalone test jobs use the canonical shader
path and no pair preparation or baseline timing. If a standalone revision is
requested while stopped, stage it before launch; otherwise reload the changed
source in place. The measured candidate remains active after a successful test
unless close_after=true requests benchmark closure and original restoration.
Omit shader_commit to measure the current canonical source. The first standalone
replacement saves the current comparison baseline; the next compare restores
that baseline before preparing B (this may require an extra targeted reload).
A successful explicit reload with shader_commit establishes a new comparison
baseline. Explicit restore, benchmark_close, benchmark_restart and session
shutdown restore the session original source as applicable. Never assume that
an installed baseline equals main. Scoped per-job settings are restored after
each benchmark test/compare, so temporary overrides do not leak to later jobs.
Game mode never auto-launches or auto-closes a game; close_after=true is
rejected in game mode. The close_after field is only valid on test/compare.
Reports include benchmark_pid, benchmark_reused, close_after and benchmark_closed;
status advertises benchmark_persistent=true, benchmark_auto_close=false,
benchmark_close_after=true (capability, not a default), and current
benchmark_running/benchmark_pid. Use matching bridge EXE and profiler add-on
with job_settings_v1. The first test/compare can supply optional config to set
launch settings without a preliminary benchmark_start; later jobs inherit that
configuration. A different startup config on a running process is rejected;
use explicit benchmark_restart for a deliberate workload change.

Pair preparation v2: the profiler validates each gate separately (effect-local
preprocessor definitions, baseline/candidate scalar schema, readback and
exclusive activation). The candidate is primed, then its settings are
reapplied and verified after its first real execution; both A and B execute
with verified settings before any measurement. Schema mismatches remain
hard failures, not silently ignored. Reports name known X36 controls and
mismatch categories; arbitrary local names and paths are never forwarded.
The bridge waits for X36 readiness before benchmark test/compare (new
profiler reports actual baseline rendering), and resets the benchmark scene
for single test jobs as well as each successful compare window. Reset
confirmation is printed in the console. A pair_load failure occurs before
any measurement scene reset. Install both updated X36Bridge.exe and
X36Profiler.addon64 for the full fix. The existing instrumented ReShade DLL
and benchmark executable remain compatible.

First activation fix: ReShade queues GPU creation when enabling a compiled
but not-yet-created candidate. Its find/enumerate APIs intentionally return
no handles during this transient loading state. The profiler now verifies
the immediate toggle with the already resolved handles and defers the
full exclusive-technique check until the candidate actually renders.
Both variants must still be resident, matched and verified before profiling.
This fixes the premature "Pair candidate activation failed" gate without
weakening the final checks.

Resident candidate timestamp support: the runtime now instruments both the
original and the exact reserved candidate technique. Previously only the
original technique name was eligible for the timestamp callback, so candidate
profiling could finish without any samples even after a successful switch.
The add-on checks the new X36ProfilerPairVersion export before pair_load.
The bridge workflow builds the instrumented DLL from its current source
rather than copying the old profiler artifact. Update ReShade64.dll (installed
as dxgi.dll for the benchmark), X36Profiler.addon64 and X36Bridge.exe together.
No benchmark host update is required.

Generic timestamp ABI: ReShadeProfilerSetCallback and ReShadeProfilerVersion
are shader-independent. For every eligible rendered technique, phase 0 asks
the subscriber whether to collect the existing whole-technique and pass
timestamps. Only accepted requests enable the corresponding statistics
queries (ordinary Statistics-panel collection remains unchanged). Phases
1 and 2 provide readback and submission metadata for the chosen technique.
No shader name or file name is hardcoded in the runtime; the previous
64-pass runtime limit is removed, with inline storage for up to 64 names
and dynamic storage above it. The existing base-permutation and valid
timestamp heap/frequency requirements still apply. The private ABI supports
one registered callback, which may dispatch to multiple technique collectors.
Legacy X36 exports remain compatible. The X36 add-on still deliberately
selects one X36 variant and caps capture at 64 passes; remote mailbox scope
is unchanged. Generic multi-technique aggregation would require a separate
consumer implementation, not another runtime patch.

Fast comparison windows: pair_window_v1 selects a resident variant and
waits for its first rendered frame, then requests the existing bridge-owned
benchmark scene reset using a sequence-specific local .armed/.reset
acknowledgement. Warmup starts only after reset consumption; no exact phase
synchronization is used. Games use the same command without a scene reset.
The bridge polls local responses at 50 ms; add-on polls at 50 ms during
pair preparation/transitions and 250 ms during warmup/recording. Rendering
confirmation and warmup/capture completion state advance every present,
independent of disk polling. All validation/cleanup gates remain. Older
add-ons use the existing split commands. Comparison reports include
combined_window and switch_to_reset_ms (end-to-end local setup, not pure
GPU switch latency). The default warmup is now 2000 ms for test and compare;
explicit job overrides still work. No GitHub traffic between windows.
CI resolves upstream version tags before compiling and retains the 6.8
version check; the previous missing-tag build generated version 0.0.0.1.

Prelaunch candidate staging: for a compare job with the owned benchmark stopped,
the bridge downloads and isolates the exact candidate and journals its reserved
source before spawning the benchmark. Both sources are discovered during initial
ReShade loading. Matching add-ons advertise pair_preloaded_v1; the bridge uses
pair_load_preloaded, skipping the redundant full discovery reload while retaining
all definition, uniform, exclusive activation, render confirmation and final
source/hash checks. A missing preloaded candidate fails explicitly; no silent
fallback on a matching add-on. Older add-ons use the existing pair_load path.
If the benchmark is already running (or in game mode), the existing discovery
reload is still required. Initial GPU creation of a disabled candidate can still
cause a brief startup/priming interruption; no reload between measurement windows.
Reports record candidate_staged_before_launch and pair_reload_skipped. The comparison cleanup removes the owned candidate on success; failed launch or
cancellation closes the owned process and restores the original source. Local scene-reset polling is also 50 ms; warmup/capture add-on disk
polling remains 250 ms and per-present state transitions are unchanged.



## Universal runtime configuration (protocol 10)

Requires the matching ReShade DLL and profiler add-on; status reports `generic_config_v1` / `generic_config_supported` for generic read/write. Works in control-only and running benchmark sessions. Example jobs (use the current session and increasing IDs):

```json
{"session":"SESSION","id":20,"op":"config_get","section":"GENERAL","key":"PerformanceMode"}
{"session":"SESSION","id":21,"op":"performance_mode_set","enabled":true}
{"session":"SESSION","id":22,"op":"config_set","section":"GENERAL","key":"SkipLoadingDisabledEffects","value":false}
{"session":"SESSION","id":23,"op":"config_reload"}
{"session":"SESSION","id":24,"op":"config_reload","clear_cache":true}
```

The bridge no longer maintains a parameter allowlist or per-setting numerical ranges/enums. `config_get` returns the native stored configuration elements (`found`, `values` as exact strings and `value` as a convenient scalar/list), falling back to known active defaults if the INI has no entry. `config_set` accepts a boolean, integer, finite float, string or list of these, persists the native INI value and, when changed, uses ReShade's native configuration loader and full effects reload. Unknown keys can be stored even when the current runtime does not consume them; a successful reload is not proof that an unknown key was applied. Configuration changes persist after bridge shutdown. `performance_mode_set` is a convenience alias. No-op writes do not recompile. Save/discard unsaved preset changes and restore temporary bridge overrides before writes. The existing config/reload ABI remains for older clients. Performance Mode compiles saved preset values into constants; return to normal mode before editing uniforms or running existing X36 A/B comparisons.

### Clean reload (Ctrl/Shift + Reload)
 
Set the optional boolean `clear_cache` to true on `config_reload` to reload local configuration, invoke ReShade's native `clear_effect_cache()` and queue full effect recompilation. This matches the GUI Ctrl/Shift + Reload sequence. The bridge waits for compilation completion and requires the `clean_reload_v1` runtime capability (status: `clean_reload_supported`). A successful result includes `cache_cleanup: "invoked"` (native cleanup was called; individual deletion failures are reported in the ReShade log) or `"skipped_cache_disabled"` (NoEffectCache is enabled, matching the GUI behavior). Omitted or false preserves ordinary reload behavior, including compatibility with protocol 8 runtimes. No remote path is accepted; cleanup is restricted to ReShade's configured native effect cache. Existing busy, unsaved-preset and temporary-override guards apply.

The native endpoint permits generic keys in GENERAL, INPUT, OVERLAY, STYLE and SCREENSHOT, subject only to transport size/format and the local security boundary (path, command, credential, executable, add-on loading and other filesystem-sensitive options are excluded; see runtime.cpp). It accepts safe scalar/array values without bridge-specific limits or enum validation. The native runtime is responsible for interpretation; invalid values can be ignored, clamped or cause errors. Full reload may reselect a locally configured startup preset, consistent with the normal ReShade Reload action. Runtime configuration writes cannot run during comparison or measurement.

Benchmark launch/restart also forwards existing and future parameter values without validating numerical ranges, enums or DLSS/FG combinations. The host decides whether the requested combination is supported. Named boolean aliases and existing default settings remain for compatibility; `extra_args` carries literal safe command-line tokens. For completely unmodified launch arguments use `config: {"argv": ["--dlss", "quality", "--framegen", "2", "--future-option", "value"]}`. This replaces the entire launch configuration, sends tokens in order, and injects no defaults. An empty `argv` launches with the host's own defaults. A subsequent empty restart reuses the raw arguments; supplying named options returns to named mode. Live overrides are not written back into raw argv. Live settings still use the host's current numeric IPC command IDs and enum encoding; future options not exposed by live IPC require restart. No remote executable selection, arbitrary path or shell execution is permitted.


## Local test matrix (protocol 11)

Use `test_matrix` for repeated configurations of one shader or one compatible
A/B shader pair. The session must be in benchmark mode. The launch configuration
is shared across all cases, and the benchmark is started only if not running.
Changing an existing process's launch configuration requires an explicit restart.
Runtime shader settings are scoped to each case; the scene is reset and
acknowledged, then warmed up before each capture. All captures finish before
result uploads start. Use `close_after: true` to release the benchmark and
restore the session original shader before uploading.

Example (replace SESSION and use a monotonically increasing job ID):

```json
{
  "session": "SESSION",
  "id": 25,
  "op": "test_matrix",
  "mode": "test",
  "config": {"mode": "pq", "width": 3440, "height": 1440, "dlss": "quality", "framegen": 2},
  "seconds": 5,
  "warmup_ms": 2000,
  "settings": {"EnableEOTFBoost": true, "MaxAPLBoostStrength": 0.9},
  "cases": [
    {"name": "no-sharpen", "settings": {"EnableNeuralSharpen": false}},
    {"name": "sharpen", "settings": {"EnableNeuralSharpen": true}}
  ],
  "close_after": true
}
```

- Mode `test` measures X36 GPU timing and FPS. Optional top-level
  `shader_commit` selects one revision once, staging it before a cold launch
  or hot-reloading it once in the existing process. Omit it for the current
  shader. Mode `fps` measures present intervals and supports the existing
  inline global-effect, technique and uniform controls.
- Mode `compare` requires a top-level candidate `shader_commit` and uses
  the installed canonical baseline (or an explicitly selected comparison
  baseline). The pair is staged and primed once. The new add-on capability
  `pair_matrix_v1` synchronizes each case's settings to both compiled variants,
  without effect reloads between cases. Each case runs its own odd A-B-...-A
  sequence (default five windows; `rounds` may be 3, 5, 7 or 9).
  Each case starts from the original pair snapshot; after the last case
  baseline settings and technique are restored. Compatible uniform schemas,
  equal compile definitions, Performance Mode off and SkipLoadingDisabledEffects
  off are required, as with ordinary comparisons.
- Common `settings` are merged with each case's `settings`; case values win.
  Other per-case timing and inline-control fields replace the common field.
  Omitted settings return to the original snapshot, not the preceding case.
  Per-case launch configurations or source revisions are not accepted.
- Cases are measured in the submitted order; repeat named cases to alternate
  settings when testing small performance differences. The matrix allows up
  to 16 cases, 48 total measurement windows, and 128 MiB of buffered capture
  payload. The existing per-window timing and mailbox request limits apply.
- Results are under `results/<session>/<id>/cases/<index>/`, with separate
  timing files and summaries (and per-window directories for comparisons).
  The top-level result includes case metrics and summary paths, measured PID,
  scene workload and closure status. Any failed measurement aborts the
  matrix and closes/restores the owned benchmark; partial captures remain in
  the local profiler output directory. No result upload occurs between captures.


## Runtime and benchmark diagnostics (protocol 12)

The bridge advertises `log_diagnostics_v2` and automatically provides diagnostic
information to the agent without requiring the user to copy log messages.

- ReShade: all recognized ERROR, FATAL, WARN and WARNING records, including
  compiler continuation lines, resource creation and runtime errors.
- Benchmark: selected errors/warnings and D3D12, DXGI, PSO, DLSS, FG,
  Streamline, ray-tracing and device initialization context from the
  locally captured `benchmark-launch.log`. Process exit information indicates
  whether it had exited before bridge closure or was terminated by the bridge.
- Discovery: a locally explicit `--log` remains authoritative. Otherwise the
  bridge discovers recognized ReShade log filenames near the selected
  executable (including control-only sessions), with the original shader
  location as fallback, and rediscovers after recreation or rotation.
- Incremental tracking: each operational job snapshots log offsets, identity
  and boundary bytes before execution. Its result includes `job_diagnostics`
  with new errors/warnings, a short preview, source counts, and per-job
  diagnostic file links. A replaced or truncated log is read as a new log.
  Matrix diagnostics are collected after all captures, not between windows.
- On-demand: submit `{"session":"SESSION","id":26,"op":"logs"}` or the existing
  `diagnostics` operation to retrieve the latest diagnostic pointer.
  `x36-bridge/diagnostics.json` retains the legacy ReShade `files` field
  and adds a `sources` map (ReShade and benchmark), previews and exit status.
  The result also points to the latest per-job diagnostics report.
- Privacy and bounds: no remote filenames, arbitrary filesystem reads, or
  unrestricted stdout retrieval. Known local paths, mailbox tokens and common
  credential/email patterns are redacted; filtering/redaction is best effort,
  so use only a private mailbox. Each log scan is limited to 16 MiB and each
  filtered output to approximately 256 KiB. Historical diagnostics and
  per-job deltas are distinct. Log attribution is based on file changes,
  not a proof of causality; delayed log writes or rotated-out records can
  be missed. Windows process exit status is not a crash dump.

Failed measurements retain the existing safe benchmark cleanup. The agent
can inspect both the controlled error message and the new diagnostic report
before choosing a retry or corrective change.


## Benchmark capability discovery (protocol 13)

**AI agents: read the actual installed benchmark capability manifest before
selecting launch options.** Do not infer the available options from an older
bridge manual or from a newer source checkout than the installed executable.

The bridge publishes `x36-bridge/benchmark-capabilities.json` when a benchmark
session starts. Check its `session` matches the current status. Refresh/query:

```json
{"session":"SESSION","id":27,"op":"benchmark_capabilities"}
```

This works whether the owned benchmark is running or stopped. The bridge
uses the selected local executable's side-effect-free `--capabilities` command.
It checks for the embedded protocol marker before launching so older binaries
that ignore unknown flags are never accidentally started. The result is cached
against the executable's file identity, size and modification time. The query
is not a render launch, does not alter settings, and does not reset or stop
the running benchmark. Older builds report `available:false`; consult the
README for their specific build or ask for an updated executable.

The manifest includes each CLI flag, value type, accepted values, default,
backend, scope, description and `available_in_build`, plus live IPC metadata.
It is produced by the benchmark's shared CLI catalog. It is **not** a bridge
allowlist, and does not confirm GPU/driver/SDK support or actual runtime
activation. Use `benchmark_status` telemetry and diagnostics after launch.
Options marked offline/local-only/diagnostic are not ordinary interactive
performance settings. Remote path and execution safety restrictions still
apply. Live commands must be supported by the host and bridge IPC version;
new launch options need no bridge code update.

Example, DLAA with 4x frame generation:

```json
{"session":"SESSION","id":28,"op":"benchmark_start","config":{"mode":"pq","dlss":"dlaa","framegen":4}}
```

On hardware without official MFG support, if the installed host advertises
`--mfg-unlocker` and the user has explicitly authorized and independently
installed the required third-party module, include `"mfg_unlocker":true`.
Do not silently enable or install it. Verify actual FG multiplier and active
state, not merely the requested arguments. The equivalent raw argv mode is
`{"argv":["--mode","pq","--dlss","dlaa","--framegen","4"]}`; add
`"--mfg-unlocker"` only under the same conditions.

Authoritative source and fallback documentation:
https://github.com/mspeedo/QD-OLED-APL-FIXER/tree/tools/shader-benchmark/tools/benchmark


## Transactional testing and capture quality (protocol 14)

The updated profiler advertises `scoped_controls_v1`. Every standalone
`test` or `fps` job (including each matrix case) with inline controls
or scalar settings opens a local undo scope before changing anything.
Session-wide technique, uniform and global-effects overrides are preserved
separately. All requested values are read back and checked again before and
after the capture, including detection of an unexpected effect reload.
The scope is restored on success, failed application, timeout or cancellation
and can supersede an in-flight capture for cleanup. If restoration cannot be
verified, the session reports RESTORATION_FAILED and ends for recovery.
Temporary changes are not persisted to a preset. This is rollback-based
transactional control, not a simultaneous atomic GPU update. No measurement
starts while a batch is partly applied. Existing A/B pair cleanup is retained.

`benchmark_set` snapshots all requested live settings, applies and verifies
the entire update, and rolls back on rejection or readback mismatch. Stored
launch preferences are updated only after successful combined readback.
Explicit benchmark restarts still use the host's own parameter semantics.

Each measurement now includes `capture_quality`: profiler stop reason,
missing target submissions, last sample time, recorded-setting consistency,
FG state at the measurement boundaries and validation outcome. Premature
captures, fewer than two valid samples, captures ending before 80% of the
requested window, or changes in recorded settings are rejected. More than
one missing target submission without active FG is rejected in benchmark
GPU timing; with FG it is reported as a warning because interposer behavior
can differ. Benchmark workload comparisons include FG activity at the
boundaries. This is not continuous FG or GPU clock monitoring. Scope
verification covers requested overrides at the boundaries; legacy CSV
columns still cover the known X36 settings throughout the capture.
A/B results report whether the median saving exceeds the maximum observed
adjacent baseline drift, a heuristic rather than a confidence interval.

An identifiable invalid request for the active session now returns an
INVALID_REQUEST result with its job ID instead of only logging locally.
Operational errors use OPERATION_FAILED or RESTORATION_FAILED. This does
not yet implement a durable queue or retryable result outbox. The runtime
configuration API still reports native stored INI values; full config/preset
transactions and generic continuous runtime telemetry are future work.


## Live benchmark frame capture (protocol 22)

Capture is now owned by the benchmark application and its ShaderBench.addon64.
The bridge uses the benchmark's native capture IPC and public ReShade
begin/finish-effects events, with no custom capture export in ReShade.
Both D3D11 and D3D12 host targets are supported by the implementation.
The benchmark's existing HDRRAW1 format is preserved.

```json
{"session":"SESSION","id":29,"op":"capture","stage":"both","warmup_ms":2000,"reset":true,"transfer":"preview"}
```

Install matching BenchmarkHost11/12 and ShaderBench.addon64 in addition to
X36Bridge.exe and X36Profiler.addon64. At launch the controller gives the
owned benchmark a private local result directory; host command 20 checks
capture IPC and command 21 arms a one-shot capture. The add-on readiness
marker must match the benchmark PID. No agent-supplied paths are accepted.

- Stage before/after/both selects native pixel reads around the same
  effect execution. They occur before ShaderBench inspection zoom and
  ReShade GUI rendering in the normal injected runtime path. Capture
  measures the effect callback target, not a separately generated FG
  frame or physical panel output. An externally supplied command list
  other than the immediate queue list is rejected.
- Global effects may be disabled. The updated benchmark add-on captures the
  original swapchain image before effects/GUI and confirms bypass at runtime
  present. The result marks `bypass:true`; for both stages the bridge checks
  identical raw SHA-256 hashes. Actual effect callbacks take precedence if
  add-on effects still execute. Disable overlays, inspection zoom and diagnostic
  views. The fallback requires the normal public swapchain-present event.
- Settings/uniforms/techniques use the same verified transactional scope.
  Reset and warmup are unchanged. Capture is separate from timed tests;
  it stalls the queue for the readback. A failed or timed-out capture
  closes the owned benchmark and restores the original shader.
- Preview (default), raw and local transfer remain supported. Native
  files reside in the bridge session's benchmark-capture directory.
  PQ/scRGB payloads are exported as .hdrraw files; compatible SDR data
  remains raw. The downsampled SDR preview is for inspection only.
- Ordered independent base64 chunks, compression, checksums and transfer
  limits remain unchanged (128 MiB native / 32 MiB compressed per image).
  The capture format and transfer semantics are unchanged for agents.
- `reshade_capabilities` and connected `status` responses report
  `frame_capture_supported` (boolean) and `capture_provider` (`benchmark_addon_v1`).
  Readiness is true only when the owned benchmark is running and the
  benchmark add-on's readiness marker matches its current PID. It is false
  for a connected non-benchmark runtime or missing/stale marker; the provider
  identifies the implementation, not availability. The old `frame_capture_v1`
  runtime token is retired. No capture readback code remains in the custom DLL.

## Universal technique profiling and runtime discovery (protocol 16)

Use `reshade_capabilities` to discover the connected runtime/add-on's actual
versioned operation capabilities. Use paginated `techniques` and `uniforms`
to discover installed compiled effects, then `uniform_metadata` to read a
specific editable uniform's current values, shape, type and available standard
UI annotations (label, category, tooltip, type, items, min/max/step). Optional
`index` selects an array element. UI ranges are advisory, not bridge policy.
Source-driven special uniforms are not editable and remain excluded.

```json
{"session":"SESSION","id":31,"op":"uniform_metadata","effect":"Example.fx","uniform":"Gain"}
```

Profile an arbitrary loaded technique, without depending on the X36 name,
uniform schema or source repository:

```json
{"session":"SESSION","id":32,"op":"profile","target":{"effect":"Example.fx","technique":"ExampleTechnique"},"seconds":5,"warmup_ms":2000,"techniques":[{"effect":"Example.fx","technique":"ExampleTechnique","enabled":true}],"uniforms":[{"effect":"Example.fx","uniform":"Gain","values":[0.5]}]}
```

Requires `generic_profile_v1` from the connected instrumented runtime/add-on.
The requested technique must be loaded, enabled, and render on the default
runtime permutation. Other enabled techniques are not automatically disabled;
their work can influence the selected technique's measured time. The existing
timestamp callback selects the requested target and reports actual technique
and pass timings, using no new GPU timing implementation. Duplicate pass names
are distinguished by their pass index. Results verify the requested target,
editable target-uniform values, all technique enabled states and reload
generation at the measurement boundaries. A CSV snapshot of editable target
uniform elements is included even without raw timing files. Source-driven
uniforms and transient changes between boundaries are not tracked. Catalog
snapshots are bounded to 4096 uniform elements and 4096 techniques.

Benchmark-mode profiling can launch the owned benchmark or reuse it. Scene
reset, warmup, scoped overrides, restoration, close_after and timing quality
checks are shared with test/fps. `test_matrix` also accepts `mode:"profile"`
with a common `target` and per-case inline technique/uniform controls. Generic
profiling does not accept the legacy X36-specific `settings` or
`shader_commit` fields. Existing X36 test and compare paths remain unchanged.

This is single-technique GPU profiling, not simultaneous whole-chain timing.
For multiple techniques, measure separate targets with matched workload; do
not assume separately measured times sum to the full-chain wall time.
For build installation see protocol 24 above.


## Compile-time definitions and preset control (protocol 17)

The connected runtime advertises `compile_preset_v1`. Unlike the native
persistent preprocessor setter, the bridge uses an in-memory effect-specific
override inserted into ReShade's compiler definition list and cache key.
The original INI definitions remain intact.

```json
{"session":"SESSION","id":33,"op":"preprocessor_list","effect":"Example.fx"}
```

This returns ReShade's discovered compiler definitions (the same filtered
list used by its overlay), not all possible source macros. Pass `"GLOBAL"`
or `"PRESET"` to inspect definitions stored at those scopes. Short names,
internal macros, unused macros and other filtered definitions may not appear.

```json
{"session":"SESSION","id":34,"op":"preprocessor_set","effect":"Example.fx","definitions":{"FEATURE_MODE":"2","QUALITY_LEVEL":"1"}}
```

One batch replaces the entire previous temporary override; only one effect
has temporary overrides at a time. Values are strings containing native
preprocessor token expressions, not quoted paths or directives. There is
no hardcoded list of shader parameters or semantic enum/range validation.
The bridge waits for native recompilation and checks that the target effect
was compiled rather than skipped. An unused macro can compile successfully
without affecting output; inspect the discovered definitions or test the
resulting behavior. All effects reload once per changed batch. No benchmark
process restart is needed. Runtime uniforms can be changed through the
existing scoped test/profile controls afterward.

```json
{"session":"SESSION","id":35,"op":"preprocessor_clear"}
```

Clear restores the saved native definitions and verifies the reload. Failed
compilation triggers automatic restoration to the saved definition state
(not the preceding temporary batch). Restore also clears temporary definitions;
lease expiry and shutdown request cleanup on the next safe runtime update.
Closing the owned benchmark naturally discards the in-memory overrides.
Manual runtime termination or an unresponsive process can prevent a verified
cleanup, although temporary definitions are never written to the preset.
Clear overrides before precompiled X36 comparison, configuration writes,
or preset changes. Compare different compile-time configurations through
separate sequential measurements for now, not a simultaneous pair.

Preset commands:

- `preset_get`: current preset filename.
- `preset_list`: existing native preset files in the current preset directory.
- `preset_load`: select an existing preset by its exact filename, e.g.
  `{"session":"SESSION","id":36,"op":"preset_load","name":"Example.ini"}`.
  The selection persists in native configuration, and effects reload once.
  A failed compilation attempts to restore the previous preset selection.
- `preset_save`: explicitly save and flush the active preset's current state.
  No implicit save when switching presets. The normal native GUI save
  behavior remains unchanged.

Preset discovery is nonrecursive, excludes reparse points, and checks for
a native technique list. No arbitrary paths, preset creation, export or
remote file deletion are provided. Restore outstanding uniform/technique
overrides before compile/preset operations. Unsaved GUI modifications
must be saved or discarded before a reload or switch; explicit preset_save
is allowed for that purpose. Startup preset configuration may still select
a different preset on future application launch. Compile-time matrices,
arbitrary preset creation and persistent definition editing are not part
of this increment.


## Autonomous test plans (protocol 18)

Use `test_plan` to execute a complete ordered experiment on the locally
authorized benchmark. The bridge validates the full plan before running it
and chooses the process transition for each step. Example:

```json
{
  "session": "SESSION",
  "id": 40,
  "op": "test_plan",
  "close_after": true,
  "steps": [
    {
      "name": "DLAA FG2",
      "config": {"mode": "pq", "dlss": "dlaa", "framegen": 2},
      "job": {"op": "test", "seconds": 5}
    },
    {
      "name": "Night scene",
      "config": {"lighting": "night"},
      "job": {"op": "test_matrix", "mode": "test", "seconds": 5,
              "cases": [{"name": "A"}, {"name": "B"}]}
    },
    {
      "name": "Visual check",
      "job": {"op": "capture", "stage": "both", "transfer": "preview"}
    },
    {
      "name": "DLSS Quality",
      "config": {"dlss": "quality"},
      "job": {"op": "test", "seconds": 5}
    }
  ]
}
```

Each step contains a unique name, optional benchmark config delta and one
existing `test`, `fps`, `profile`, `compare`, `test_matrix` or `capture`
request. The nested job must not include session, id, config or close_after;
those are controlled by the parent plan. Configuration deltas inherit the
previous launch configuration, following the existing named/raw argv merge
rules. An explicit `shader_commit` in a measurement or matrix uses the
existing source staging/reload path. A process restart restores the canonical
shader before the next step, so repeat the desired commit where necessary.

Transition policy:
- No running benchmark: start (stage a requested revision/pair first when
  possible).
- Identical launch configuration: reuse the existing process.
- Changed values supported by the current live IPC, with ordinary named
  launch settings and available non-fixed scene runtime: apply and verify a
  transactional live update. Fullscreen changes use restart.
- Other changes, including resolution, DLSS, FG, raw argv, extra arguments
  and unknown future launch options: restart, with no semantic range
  restrictions on the forwarded launch options.

Each step can optionally have `"preprocessor":{"effect":"Example.fx",
"definitions":{"FEATURE_MODE":"2"}}`. The bridge applies this temporary
batch and verifies compilation before the nested measurement, then clears
it and verifies restoration. This works with installed-shader tests,
profiles, FPS, captures and non-comparison matrices. It cannot be combined
with an explicit shader revision or precompiled A/B in the same step.
Clear any pre-existing temporary definitions before submitting a plan.
Use separate steps for different compile-time configurations. Runtime
uniform changes inside nested jobs use their existing transactional scopes.

Plans default to `close_after:true`: close the owned benchmark and restore
canonical shader bytes at completion. With false, the last workload stays
running, and an explicitly staged shader can remain loaded until normal
restore/close. Any failed step aborts the remaining steps and closes the
benchmark, retaining completed step reports. A restoration failure is
reported separately and requires local inspection.

The bridge buffers result uploads until all measurements and cleanup finish.
Source retrieval for explicit new shader commits can still require network
access; there are no result upload round trips between captures or steps.
Step-local diagnostics are collected before the next process transition.
Reports live in `results/<session>/<id>/steps/<index>/`, including nested
matrix case/window paths; the parent summary lists completed steps,
transition choices, measured PIDs and actual launch count.

Limits: 24 steps, 96 measurement windows, 128 MiB deferred result buffer,
and the existing 8 KiB mailbox request limit. No arbitrary commands,
persistent config/preset mutation, recursive plans or automatic continuation
after a failed capture. Cancellation through local stop still applies.
This increment does not implement a persistent upload outbox or remote
cancellation; failed network publication can still require manual recovery.


## GPU telemetry and measurement stability (protocol 19)

GPU monitoring is optional. Add `"telemetry":true` to a test, fps, profile,
compare or test_matrix request. A matrix-level flag is inherited by each
case, with optional per-case override. Test plans use the same nested fields.
The default is false: the original profiler timing path runs without NVML
sampling. To request an independent device snapshot in benchmark mode:

```json
{"session":"SESSION","id":41,"op":"gpu_telemetry"}
```

The Python bridge loads read-only NVML functions from the locally installed
NVIDIA driver in standard Windows driver directories. No new driver, Python
dependency, GPU clock setting, privileged operation or remote DLL selection
is required. Telemetry is best effort; missing NVML or unsupported counters
do not cause an otherwise valid measurement to fail. The implementation
selects a device only if exactly one GPU is visible to NVML. It does not yet
match the active ReShade/DXGI adapter by LUID, so adapter identity is explicitly
marked unverified. Device-wide measurements include other GPU activity.

With telemetry enabled, a low-frequency worker samples approximately once
per second after the requested warmup; for combined pair windows its origin
is the acknowledged scene reset. The observation interval is approximate
rather than GPU-frame-synchronized. Each report includes available raw
samples and summary statistics for graphics/SM/memory clock, temperature,
power, P-state, GPU and memory utilization, VRAM and clock event masks.
Raw device identifiers and process lists are not uploaded. No telemetry
network requests occur during a capture.

Clock range above 5%, thermal/power/slowdown events, and A/B clock median
differences or baseline drift above 3% are advisory warnings, not automatic
measurement rejection. A/B aggregates include the clock comparison for
each candidate and adjacent baselines when samples are available. These
heuristics are not significance tests or clock normalization. In addition,
all profiling results (even with NVML disabled) include first/second-half
median drift and median absolute deviation for valid technique timings and
ReShade callback intervals where sufficient samples exist. Keep telemetry
mode identical for all variants; use telemetry-disabled confirmation runs
when evaluating very small performance changes.

For every profiling report, use `present_callback_metrics.rate_hz` as the
primary aggregate ReShade present callback rate (1000 × positive interval
count / total interval milliseconds). The report also includes the count,
total interval duration, and explicitly null `rendered_fps` and
`displayed_fps` fields because neither rate is measured here. No intervals
means a null rate. `fps_primary_metric` identifies this field for agents.
The legacy `fps` object is retained unchanged for compatibility.
Its mean, median, upper percentiles, maximum and minimum are statistics of
individual reciprocal intervals, not aggregate throughput. Alternating very
short and long FG/MFG callbacks can dramatically inflate these statistics;
do not interpret them as game FPS. Even interval-derived callback rates
and lows are not guaranteed rendered or display-presented FPS.
Native rendered/display FPS counters, continuous FG state monitoring,
multi-GPU adapter matching and adaptive precision-driven comparison rounds
are not included in this increment.

D3D12 timestamp query storage uses a 32-slot ring rather than the upstream
four-slot ring to increase nonblocking readback latency tolerance during
bursty FG/MFG presents. Other graphics APIs retain four slots. The profiler
allows up to 128 D3D12 present callbacks to drain pending queries (16 on
other APIs); no GPU waits or extra timestamp writes are added. Failed or
missing query results, invalid timestamps, incomplete drains and overlay
samples still invalidate strict benchmark, generic profile and comparison
measurements. Rejection messages include valid/submitted counts and bounded
per-status counts for diagnosis. Install the matching runtime, add-on and
controller together for this change.


## Reliable mailbox, queued jobs and cancellation (protocol 20)

The legacy request.json remains supported. An agent may instead write
`x36-bridge/queue.json` with the active session ID and up to 32 jobs:

```json
{"session":"SESSION","jobs":[
  {"id":42,"op":"test","seconds":5},
  {"id":43,"op":"test_matrix","cases":[{},{}],"close_after":true}
]}
```

Nested jobs omit the session field. The bridge selects the lowest job ID
greater than its last accepted ID, considering both request.json and
queue.json. IDs must increase; do not insert an earlier ID after a higher
one has been accepted. Identical duplicate IDs are deduplicated and
conflicting duplicates are rejected. The queue is a persistent mailbox
document, not an executable script. Queue updates should use GitHub's
SHA-based conflict protection. Queue contents are limited to 64 KiB.
A new locally authorized session gets a new ID: old queued commands are
never automatically executed in it.

For an active benchmark test, fps, profile, compare, test_matrix,
test_plan or capture, write `x36-bridge/cancel.json`:

```json
{"session":"SESSION","id":43}
```

The monitor polls cancellation about every three seconds, subject to
network delay. Cancellation is cooperative, not an immediate GPU interrupt.
It closes the owned benchmark and restores canonical shader bytes, reporting
CANCELLED or RESTORATION_FAILED. Already completed plan steps remain
available. Cancellation does not end the locally authorized session.
To cancel a job which has not started, remove it from the queue before it
is accepted. Arbitrary runtime mutations and ColourSpace measurements
are not remotely cancellable by this mechanism; the local stop key remains
available.

Read `x36-bridge/progress/<session>/<id>.json` for best-effort progress
(phase, matrix case, A/B window or plan step). The terminal result remains
the authoritative completion indicator. Cancellation reads and progress
metadata writes may occur during measurements, but result artifact uploads
remain deferred until measurement execution and cleanup finish.

Result publication uses a disk-backed outbox under the bridge's local
application-data directory, scoped by the authorized mailbox repository
and branch. The bridge atomically stores result artifacts before sending
them, publishes each job's terminal result.json after its artifacts,
and removes local pending copies only after a successful acknowledged
upload. Identical remote file contents are accepted as an idempotent retry.
On a connection failure, pending result files remain on disk and are
retried before new work is accepted. An owned running benchmark is closed
if publication fails. The next locally authorized session for the same
mailbox/branch also attempts to drain old pending results, without replaying
old measurements. Status can report upload_pending until files are drained.
Per-plan completed step artifacts are also persisted when prepared.

Outbox limits: 512 MiB and 8192 files, reserving room for a terminal result.
An interrupted capture or matrix that has not yet produced result artifacts
is not automatically resumed. Abrupt process termination may leave
completed artifacts without a terminal result, and local raw profiler
files remain the recovery source for incomplete measurements. Status and
progress documents are best effort and are not durably queued. This is
single-session ordered execution with durable result delivery, not a
distributed exactly-once execution service. No background agent or
unattended restart is installed.


## Agent interoperability (protocol 21)

An agent does not need to memorize this entire manual. The bridge publishes
`x36-bridge/protocol.json` on session startup and identifies it in status.json.
Match both session ID and protocol version against the live status before
using it. The catalog describes all supported operation input shapes,
required fields, scopes, capability requirements, persistent mutations,
cancellation availability, transport paths and request limits. JSON Schema
uses draft 2020-12 keywords. The schema describes structural inputs, not
every cross-field rule, hardware capability or authorization decision.
Existing native/runtime validation remains authoritative.

The same manifest can be obtained via the request
`{"session":"SESSION","id":44,"op":"protocol_discover"}` or offline
by running `X36Bridge.exe --describe-protocol`. Use the separate
benchmark_capabilities manifest for installed executable parameters,
reshade_capabilities for connected runtime features, and techniques,
uniforms and uniform_metadata for actual compiled shader parameters.

### Provider-neutral agent client

The packaged `bridge_agent.py` is an optional agent-side client. It runs
on the agent's machine (or in an agent tool environment), not necessarily
on the Windows benchmark computer. It uses only Python's standard library
and the packaged bridge modules for ordinary CLI use. Provide environment
variables X36_BRIDGE_REPO (dedicated private mailbox), X36_BRIDGE_SESSION
(the explicitly authorized 32-character session ID), and X36_BRIDGE_TOKEN
(a mailbox-only GitHub credential). Never put credentials in prompts,
arguments to remote bridge jobs, checked-in config, or public repositories.

```text
python bridge_agent.py discover
python bridge_agent.py submit --id 45 --job '{"op":"benchmark_capabilities"}'
python bridge_agent.py progress --id 45
python bridge_agent.py result --id 45
python bridge_agent.py cancel --id 45
```

Shell quoting differs on Windows; use --job - with a JSON document on stdin
where needed. Choose stable increasing IDs above last_job and all queued
IDs, and omit session/id from the operation object. A successful submit
means the queue document was published, not that the job executed. Retrying
an identical still-queued job is idempotent; if its ID was already accepted
and pruned, inspect the result rather than creating a replacement ID. The
client uses SHA-conditional queue updates, retries conflicts and preserves
pending jobs. Use a single logical queue writer where possible; the
mailbox remains a single-session ordered executor, not a distributed lock.

Read result artifacts with `artifact --id 45 --path PATH` using the exact
path reported by a result. The CLI returns bounded base64 byte ranges with
next_offset for continuation. It rejects paths outside the selected job
and session. Results and artifacts of the explicitly selected session can
also be retrieved after it closes. Cancellation is a cooperative request
and is limited by the actual bridge's benchmark cancellation policy.

### Optional MCP stdio adapter

For agents that support Model Context Protocol, install the official Python
SDK 1.x in the agent environment:

```text
python -m pip install "mcp>=1.12,<2"
```

Configure the MCP host to start `python /absolute/path/bridge_agent.py mcp`
with the same three environment variables supplied through its secret/env
configuration. It exposes discover, status, submit, progress, result, cancel
and artifact tools. The discovery response supplies the operation-specific
schemas; submit receives the operation object and job ID separately.
The MCP adapter is optional, uses stdio only, and does not open a port on
the benchmark PC. It does not install a connector in any AI provider, bypass
local authorization, or start a new bridge session. Agents with direct GitHub
access can continue using the original mailbox documents without the client.

The build packages protocol.json and bridge_agent.py alongside the existing
Python files. CI exercises the client with a mock mailbox and checks MCP tool
registration with the SDK. Routine builds compile and package only the controller and add-on, keeping
iteration fast. The separate Build instrumented ReShade runtime workflow
(x36-native-runtime.yml) rebuilds ReShade64.dll when native source, headers,
dependencies or project files change on the universal branch, or when
explicitly dispatched. It verifies the native bridge exports and publishes
the DLL with its source commit and SHA-256. Install the latest compatible
native DLL when those interfaces change; otherwise retain the existing DLL.
The fast bridge build does not verify native compilation. A successful CI
run is still not proof of GPU/runtime behavior on the user's actual machine.
