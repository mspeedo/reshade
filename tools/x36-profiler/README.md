# X36 Live GPU Profiler (experimental)

Build based on official ReShade 6.8.0, with a small diagnostic timestamp bridge.
Stock ReShade's add-on API does not expose per-pass GPU timestamps; the matching
instrumented DLL is required. No shader changes or split techniques.

## Install / record

1. Back up the existing ReShade DLL. Replace it with the supplied ReShade64.dll,
   renamed to the same proxy filename used by the game (usually dxgi.dll).
   Use only where full add-on ReShade is permitted.
2. Place X36Profiler.addon64 alongside the game/ReShade DLL. The add-on is
   separate from HDRCapture and ShaderBench. Enable the X36 technique.
3. In Add-ons > X36 Live GPU Profiler, choose duration (20s default, 0 manual).
   Close overlay, press F9 to start. Press F8 to mark a change; F9 stops.
   Toggle sharpening normally during the capture, with other settings unchanged.
   For best results record OFF/ON/OFF under similar camera movement, keep
   Motion Boost at zero for the first experiment, close overlay between changes.
4. Logs saved under %LOCALAPPDATA%\X36Profiler\<timestamp>. The add-on reports
   the path. Do not exit until saved; the last four queries need later frames.
   If effects are reloaded or runtime is destroyed, outstanding frames are
   explicitly marked incomplete instead of assigned stale timestamps.

frames.csv: one row per submitted X36 technique, exact submission frame and
readback frame, timestamp frequency, capture-relative CPU time, Unix microseconds (CPU submission, for joining
external telemetry), previous present interval, dimensions, F8 event marker,
overlay-open state, shader setting snapshot,
technique time, sum of pass durations, difference, and validity status.
passes.csv: zero-based pass index and actual pass name, raw GPU ticks,
relative start/end, duration and gap from previous pass. No averaging.
session.txt: session metadata and missing query counts.

Run "python analyze_profile.py <capture-directory>" (Python 3.10+).
Reports mean/median/P95/P99/max, per-configuration H-vs-Main correlation,
and matched unpaired sharpening OFF/ON differences. By default excludes overlay
frames and 250ms after settings/overlay changes; --include-overlay and
--settle-ms 0 allow examining every valid frame.

The bridge reuses ReShade's existing timestamp query ring and forces GPU
statistics for the target technique while recording/draining. It does not
add GPU timestamp commands compared with enabling Statistics for that
technique. Queries unavailable when reused are marked missing, not waited
for or imputed. Logs are buffered until capture ends. CPU readback and
timestamp commands still have measurement overhead. Durations include
resource transitions and GPU scheduling, not isolated ALU/TMU work.
Outside-pass time may include implicit backbuffer copy and other gaps.
D3D11 uses the stock runtime timestamp frequency (no extra disjoint query).
GPU APL and effective motion factor are not read back to avoid perturbing
the shader. No hardware counters, cache metrics or GPU occupancy measurement.

Optional GPU telemetry (run separately in a terminal):
nvidia-smi --query-gpu=timestamp,index,utilization.gpu,utilization.memory,clocks.gr,clocks.mem,power.draw,temperature.gpu --format=csv -lms 250 -f gpu_telemetry.csv
This is coarse device-wide telemetry; not per-pass metrics. It may add
minor measurement overhead and is not required for the profiler.

No automatic shader toggling, no image recording, no GPU stalls deliberately
inserted, no external services. Restore original DLL after testing.
