# X36 Live Bridge (experimental)

Run only while you want a profiling session. It is not a remote desktop agent:
it has no listener, shell, arbitrary commands, directory browsing, screenshot
upload, executable download or general PC access. It only operates on the
canonical X36 shader and approved settings in a selected game's ReShade runtime.

## One-time setup

1. Make a new **private**, initialized GitHub repository in the mspeedo account
   (for example mspeedo/x36-bridge-mailbox; add a README). Give your ChatGPT
   GitHub connection access to it. Do not reuse a repository containing secrets.
2. Create a fine-grained GitHub personal access token restricted to that one
   repository with Contents read/write (Metadata read is automatic). Do not
   paste the token into chat. Enter it only into the local bridge prompt.
3. Back up the existing ReShade DLL and profiler add-on. Install the supplied
   ReShade64.dll (rename to existing proxy DLL name, usually dxgi.dll) and
   X36Profiler.addon64 in the game folder. This DLL is the previously built
   6.8.0 profiler DLL. The add-on contains new local IPC support.
4. Put X36Bridge.exe beside EOTF_Boost_X36.fx in the actual shader directory.
   Launch the game, ensure the X36 technique is enabled. Run the bridge manually;
   supply mailbox name, token, game PID (Task Manager > Details), session
   duration, and type START. Return to the game. Tell ChatGPT the repo name
   and printed session ID, never the token.

The bridge displays status in a console. Closing normally with Ctrl+C or
expiry restores the original shader and approved settings, with a reload
confirmation. If the game crashes, the process is killed, or reload fails,
the original file may require manual recovery from
.EOTF_Boost_X36.fx.bridge-original.bak (in the shader directory). Stale
%LOCALAPPDATA%\X36Bridge\active.lock can be removed only after confirming
the previous bridge is not running. The add-on stops accepting commands
after the local lease expires. Do not edit the shader concurrently.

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
allowlisted and bounded; unspecified settings stay unchanged. seconds is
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

## Limits

A manually started session lasts 1-60 minutes; local lease renews for <=30s,
bounded by the session deadline plus a short cleanup allowance. The bridge
only accepts requests for the active random session. The local lease may survive
up to 30 seconds after the remote deadline solely for cleanup. Jobs are not automatically
executed after the session closes. No credentials in files or requests.
Anyone able to write to the dedicated private mailbox during the session
can issue the allowed shader jobs, so restrict repository access. Shader
experiments can still cause visual corruption, compilation failure, GPU
hangs, or game crashes. Use offline/supported games and don't run other
profilers simultaneously. ReShade timestamps are not hardware counters.
No automatic user input, camera movement, or game process control.
The user must keep the game rendering and position the test scene.

## Compiler diagnostics and recovery

The mailbox opens even if the add-on is disconnected or no shader compiled. Select the local ReShade log at startup (auto-detected if possible). Compiler error records and warnings, including continuation lines, are uploaded initially and whenever the diagnostics change. The latest pointer is `x36-bridge/diagnostics.json`. A `diagnostics` job requests an immediate scan. A `reload` job optionally accepts `shader_commit` to install a revision and reload without profiling. If the technique is missing, ReShade reloads all effects without modifying any other shader files. Failed reloads remain installed until restore or another revision so their errors can be examined. The original file is backed up as before. Logs are bounded to the last 16 MiB and local path redaction is best effort. Use the private mailbox only.


## Batch / unattended prompts

Manually run Start-X36Bridge.bat alongside X36Bridge.exe in the shader folder.
Edit GAME to the exact executable image name in Task Manager (Details tab),
MAILBOX to your dedicated private repository, and MINUTES to 1-60.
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
EXE and add-on are required; the instrumented 6.8.0 DLL is unchanged.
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
   Defaults are five windows of five seconds with 3000 ms warm-up.
   Ensure enough session time remains for preparation and capture.
4. The bridge creates only the reserved EOTF_Boost_X36_BridgeCandidate.fx
   file beside the canonical effect. ReShade shares same-named texture resources,
   so the bridge renames candidate texture identifiers and the technique
   (not pass names). It rejects pooled textures, unsupported include/namespace
   forms and ambiguous declarations. It never writes the candidate over A.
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
