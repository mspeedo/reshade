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

## Batch benchmark protocol (schema 2)

The new executable and matching ReShade DLL/add-on are packaged together.
Existing single-test, reload, restore, status, finish and diagnostics jobs remain supported.
Check status.json for the advertised capabilities before using a batch. All actions
still require a manually authorized, unexpired session; no remote shell, arbitrary
file paths, screenshots, keyboard input, or executable downloads are supported.

Example job (replace placeholders with exact 40-character lowercase commit SHAs):

```json
{
  "session": "<session>",
  "id": 1,
  "op": "batch",
  "baseline": "<baseline SHA>",
  "candidates": ["<candidate B SHA>", "<candidate C SHA>"],
  "settings": {"EnableNeuralSharpen": true},
  "seconds": 10,
  "warmup_ms": 2000,
  "target_metric": "pass:Main_Boost",
  "repeat_promising": true,
  "timings": false,
  "raw": false
}
```

The same settings are applied after every reload, starting from the original
session settings. Default metric is technique_ms, or choose pass:<pass_name>.
One to five distinct candidates, 1–30 seconds, 0–10 seconds warmup, and at most
21 captures (initial A/B/A/C/A sequence plus one B/A repeat for each promising
candidate). The bridge checks remaining session time and never renews authorization
beyond the local deadline. Q or Ctrl+C still cancels and restores. No candidate
is installed permanently by a batch. A failed restoration closes the session
and retains the backup for recovery.

Each capture writes steps/NN/summary.json. To reduce mailbox commits, batches omit
compact per-frame timing uploads by default; set "timings": true to upload them.
The original profiler CSVs remain local. Single-test jobs retain their existing
compact CSV upload behavior; raw=true independently uploads full profiler CSVs.
progress.json records completed captures; comparisons.json lists paired
decisions with links to detailed comparison files. The final result.json
contains compact step summaries, repeatability decisions and restoration status.
All files are under the active session/job result directory. Wait for ready
before submitting another job.

Statistics: raw median and 10% trimmed mean, MAD, p95/p99, sample count,
baseline drift and target/total gains. The baseline-derived spike cutoff is
median + max(0.060 ms, 8*MAD), used unchanged on all three runs. This describes
timing outliers, not proof of generated-frame identity. Dominant excess pass/gap
counts and contiguous block-median spread help distinguish scheduling spikes
from consistent regressions. Acceptance is based on
unfiltered medians: at least 120 valid samples per metric, stable captured
settings/dimensions/frequency, <=1% total baseline drift, target drift no more
than max(0.001 ms, 1%), candidate beating both target controls by >=0.001 ms,
and no >1% total regression. Only a second passing A/B/A yields repeatable_gain.
These are practical decision rules, not a formal statistical significance test.
Scene stability remains the user's responsibility.

### Compiler diagnostics

Each capture attempts a one-shot CPU-only compiler snapshot before its warmup.
The matching instrumented DLL passes the active canonical X36 pass bytecode to
the add-on in-process. Direct3D reflection provides instruction and temporary
register counts, texture sample/load counts, static/dynamic flow, barriers,
interlocked operations, stores and compute group dimensions. DXBC assembly
declarations provide group-shared allocation where parseable. The bridge
validates and uploads numeric fields and fixed pass/stage names only.
No bytecode, assembly, driver data or game images are uploaded. An unsupported
backend or missing export is explicitly reported as unavailable. Existing DLLs
can still profile but do not expose these statistics.

An on-demand job is also supported:
`{"session":"...","id":2,"op":"compiler_stats"}`

Counts are static compiler bytecode statistics, not NVIDIA SASS instruction
counts, physical register usage, GPU occupancy, cache misses or stall counters.
Those require separate hardware profiling. A local same-frame image-difference
test is not implemented in this release; the bridge does not capture images.

The mailbox writer retries transient conflicts with bounded backoff. External
request writers should still re-read status/request after a conflict, verify
the active session and unchanged job ID, and never submit duplicate work.
