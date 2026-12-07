# X36 + ColourSpace measurement mode (experimental)

This branch extends the existing X36 Bridge. It uses the same private GitHub mailbox, session ID, shader revision fetcher, and rollback mechanism. ColourSpace communicates with the bridge over its native Servant TCP protocol; ColourSpace itself controls DogeGen through its normal generator connection.

## Local setup

1. Enable Windows HDR and use your usual fixed X36 display/HDR settings. Connect and position your probe. Disable overlays, other effects, notifications and unwanted GPU/ICC color transforms. Keep HDR metadata, probe correction and panel mode constant.
2. Run DogeGen in its HDR Resolve mode (e.g. `dogegen.exe "resolve_hdr 127.0.0.1"` when ColourSpace listens on localhost). Use fullscreen on the X36. Ensure ColourSpace's network generator is connected to DogeGen, not the local calibration window. The actual command/connection order depends on your installed DogeGen and ColourSpace settings.
3. Inject a ReShade **full add-on support** x64 build compatible with this ReShade 6.8 add-on into DogeGen. Install the updated `X36Profiler.addon64` beside the ReShade DLL. Leave **all ReShade techniques disabled**, including X36. The X36 file must still be loaded/compiled, so disable Performance Mode and SkipLoadingDisabledEffects. The global effects toggle may be on or off; its original state is restored after a processed measurement. Close ReShade's overlay.
4. Open a dedicated scratch profiling window in ColourSpace, connect the probe, choose Servant remote control, port 20102 (default), configure the HDR network generator and 10-bit FULL RGB. Set a real **pre-measurement patch delay** (start at 3 seconds, verify with repeat measurements; longer may be needed for OLED ABL). The bridge's warmup is a separate delay after shader setup and is not a patch settling delay. Set desired probe integration and stabilization locally. Do not mix the resulting experimental measurements with an existing calibration profile.
5. Put the updated X36Bridge.exe beside EOTF_Boost_X36.fx and use the existing private mailbox-only token. Run:

```bat
X36Bridge.exe --repo mspeedo/x36-bridge-mailbox --game dogegen.exe --colourspace --minutes 60
```

If using Python instead, put x36_bridge.py and colourspace_measure.py together beside the shader and substitute `python x36_bridge.py`. If DogeGen has a different filename, use its actual image name or --pid. Only authorize the session while you are present. Q/Ctrl+C stops it. Every measurement batch now automatically requests full-field RGB black on a black background before returning, including cooperative cancellation and failures. Check `black_cleanup` in the result. If unconfirmed, immediately blank DogeGen locally; a disconnected or stalled generator cannot be guaranteed to obey.

The optional flags --colourspace-port, --colourspace-quoted-xml, --colourspace-max-patch-nits, --colourspace-max-bg-nits, --colourspace-max-area, --colourspace-max-patches are local-only. Defaults: port 20102, vendor example XML syntax, 1500/400 nit **input** channel caps, area <=100%, 32 patches. These are not limits on measured output or post-shader brightness. A batch has a 10-minute maximum plus local cleanup; individual probe replies have a 60-second timeout. Check the probe and panel if a test fails. Remote jobs never initialize, erase, save or export a ColourSpace profile. An explicitly confirmed local scratch initialization is available below.

## Agent workflow

Use the existing x36-bridge/status.json and x36-bridge/request.json in the private mailbox. Status advertises `colourspace_measurement: true`, limits, bridge protocol 6, and the session ID. Send strictly increasing integer job IDs. The add-on must advertise `colourspace_idle_v2`. ColourSpace sessions accept measurement, status, diagnostics, restore and finish jobs; use a separate regular bridge session for GPU timing or benchmark jobs.

Raw measurement job:
```json
{
  "session": "SESSION_ID_FROM_STATUS",
  "id": 1,
  "op": "measure",
  "variant": "raw",
  "warmup_ms": 2000,
  "patches": [
    {"rgb":[520,520,520],"background":[0,0,0],"area":10,"label":"100nit-gray"},
    {"rgb":[700,100,100],"background":[420,420,420],"area":10,"label":"red-on-gray"}
  ]
}
```

RGB and background values are integer 0..1023, full-range ST2084 Rec.2020 codes (not nits). Use colourspace_measure.pq_encode to convert channel nits; labels are merely annotations. Patch area is a percentage of the screen, and pos_x/pos_y default to 50. Validate generator geometry experimentally: protocol percentages and actual screen coverage must agree. Each job starts in verified raw idle (all techniques disabled). A raw job never enables X36. A shader job optionally reloads the candidate with all techniques disabled, then temporarily enables X36, waits for a fresh render, applies settings and returns to all techniques disabled after the batch. Any other enabled technique causes the job to be rejected; the bridge does not change unrelated techniques. For shader mode, add an optional full lowercase shader_commit SHA from mspeedo/QD-OLED-APL-FIXER and a settings object with allowlisted controls. Omitting shader_commit uses the original session shader. For instance:
```json
{"session":"SESSION_ID_FROM_STATUS","id":2,"op":"measure","variant":"shader","settings":{"EnableEOTFBoost":true,"EnablePQHDRLUT":false,"HDRSaturationPercent":100},"patches":[{"rgb":[520,520,520],"area":10}]}
```
Only uniforms supported by the loaded shader can be set. OSD and graph are forced off during processed measurements. The add-on verifies exclusive technique state, full scalar uniform snapshot and absence of reloads before/after each probe reading; the Python bridge additionally verifies the shader source hash. Actual known uniform values, source SHA256, requested settings, raw returned xyY and derived XYZ are recorded. Reply echo fields are verified when present, with per-row verification flags; absent echoes are not evidence of signal accuracy. The bridge cannot independently prove probe placement, display HDR metadata, background geometry, exact patch settling, or that a user did not change and revert settings between readbacks. Verify those locally and with smoke tests.

Read results from x36-bridge/results/SESSION/ID/result.json. Each row includes the requested RGB and background, geometry, nominal signal Y values, measured xyY, derived XYZ and timing. A failed batch may include partial rows; locally verified readings are also saved in %LOCALAPPDATA%/X36Bridge/SESSION/colourspace-ID.csv and .json. The JSON is written after each reading. Repeat the same patch sequence in raw, baseline and candidate modes; alternate order (A-B-A) and repeat white references to detect drift. Do not interpret a raw-versus-shader difference as panel-only EOTF without checking the signal path and APL settling.

## Initial hardware acceptance

- Verify that the DogeGen runtime is the one controlled by the add-on; all techniques are disabled and no overlay is present. Verify raw measurement works without any prior X36 render.
- Measure black and 100-nit gray in raw mode, then the same codes in shader mode with all processing disabled; verify repeatability and nominal signal accuracy.
- Repeat selected patches at different backgrounds and geometry; check that ColourSpace actually forwards those settings to DogeGen.
- Measure the same white/primary patches in A-B-A order and vary the GUI delay; establish the minimum stable settling time.
- Check candidate reload, parameter readback and rollback after a normal batch, Q cancellation and probe timeout. Confirm all techniques remain disabled after raw jobs and become disabled again after processed jobs, including when starting with the global effects toggle off.
- Only then collect the larger HDR color-volume sweep.

The updated add-on's measurement control does not require the special GPU timestamp export, so stock compatible full-add-on ReShade is sufficient in principle. GPU timing still requires the instrumented build. Windows build and hardware acceptance are required before production use.

## Servant timeout diagnostics

The controller logs TCP connection success, each sent command tag and XML byte count, and each received measurement payload length. A network failure in a measurement result now distinguishes TCP connect, command send, response header and response payload, with received byte counts. These are transport diagnostics, not proof that ColourSpace accepted a command or that DogeGen rendered it. Check for any ColourSpace remote-client confirmation dialog and compare DogeGen `debug 1` output with the controller log. No protocol framing or shader behavior is changed by this diagnostic update.

## Connect-first compatibility mode (v5 reference)

Close the previous bridge and DogeGen. Open ColourSpace Servant with a disposable scratch profiling window and virtual probe first. Launch the bridge with `--colourspace --colourspace-connect-first --game dogegen.exe --yes` plus your normal mailbox/token/session arguments. When the console reports TCP connected, start DogeGen, establish its Resolve HDR connection, fullscreen it, leave all shaders disabled, and press Enter in the bridge console. The same Servant TCP connection is reused across jobs. A failed batch closes it rather than risking a stale response. With the optional locally authorized restart mode below, a fresh connection may be established after verified safe cleanup; otherwise restart locally in the same order. No remote command can request a profile reset.

The default XML matches the older working v5 client: multiline tags, separate signed big-endian length and payload writes, six-decimal geometry and unique measurement indices. `calWindow on` is opt-in via `--colourspace-cal-window`. If your previous workflow required `init profile`, add `--colourspace-init-scratch` and explicitly type INIT at the local prompt. This may reset the active profile; use only a disposable scratch profile. It is not invoked by mailbox jobs. The controller sends an automatic full-field black cleanup after every acquired batch. A failed or unconfirmed cleanup requires immediate local blanking. The existing per-patch delay remains a ColourSpace setting.

## Next acceptance test: omit scratch initialization

The connect-first session with explicit scratch initialization completed 11 virtual readings (RGB, range and bit depth echoed; idx not echoed). The operator confirmed visible color patch changes in DogeGen. The next local startup should omit `--colourspace-init-scratch` completely; no INIT prompt appears and no profile reset is sent. Keep the connect-first order and all other settings unchanged. If this fails, scratch initialization remains an explicit local-only fallback. Do not silently initialize or retry initialization remotely.

Processed jobs now query the compiled X36 control schema before applying settings. ShowOSD and ShowAPLGraph are forced off only when compiled in, and verified in the final snapshot; missing explicitly requested controls are rejected by name before any settings are applied. Results include available allowlisted controls and absent overlay controls. Install the matching updated add-on and controller for shader jobs.

## OLED protection — mandatory black idle

Every acquisition ends with the proven v5 full-field black measurement (100% geometry, black background, RGB 0/0/0, 10-bit FULL, no index). The cleanup read is discarded from experimental CSV/JSON rows; ColourSpace itself may record it. Cleanup occurs before final job publication and shader rollback, even for cancelled/failed acquisitions, with a separate bounded 15-second deadline. `black_cleanup.status=acknowledged` means a response was received, not independent proof of displayed black. If a previous reply is pending, the controller sends the black request without reading a potentially stale reply, reports `unconfirmed`, and closes the socket. It does not reconnect automatically. Do not proceed until black is visually confirmed if cleanup fails. A hard crash, power loss, network failure or forced process termination cannot be guaranteed to blank the display. Agents using earlier controller builds must explicitly append a full-field black patch to every measurement job and check the result.

## Candidate revision acceptance fix

Live acceptance with a historical v9.9 revision demonstrated that the generic reload command can fail when ReShade restores the disabled technique preset during reload. Compiler diagnostics were empty and the baseline source hash was restored. Candidate replacement now uses the existing measurement idle reload path before temporary activation; original restoration continues using the same idle reload path. Re-run a live A/B/A candidate test after installing the updated controller. No change to ReShade or the add-on is required.

## Unlimited profiling sessions

Use `--minutes 0` instead of `--minutes 60` for long physical profiling sessions. This is an explicit local opt-in; finite sessions keep their original defaults and behavior. Status reports `expires_unix: null` and `unlimited_session: true`. The local add-on heartbeat remains a rolling 30-second lease refreshed every three seconds, and acquisition still has its 600-second per-batch deadline, separate bounded cleanup, patch limits and Q/Ctrl+C cancellation. Never leave a running bridge unattended; stop it locally when profiling is finished. A failed acquisition closes the persistent Servant socket. Optional restart mode below can recover a safely cleaned-up session without restarting the bridge locally. Use a minimum 3% measurement patch area for the X36 physical probe, and restore full-field black between batches.

## Locally authorized automatic and remote restart

For attended long-running measurement sessions, add `--colourspace-auto-restart` to your existing connect-first startup command, for example:

```bat
X36Bridge.exe --repo mspeedo/x36-bridge-mailbox --game dogegen.exe --colourspace --colourspace-connect-first --colourspace-auto-restart --minutes 0 --yes
```

Keep your existing token configuration and local connect-first startup order. This opt-in permits one automatic recovery attempt per failed batch when full-field black was acknowledged and baseline restoration succeeded. The bridge closes the old Servant socket, verifies raw idle and original shader source, establishes a fresh localhost connection on the locally configured port, requests full-field black and verifies ReShade state and restoration again. No failed batch is replayed, partial rows remain recorded as failed, and successful recovery retains the same session and monotonic job numbering. The result includes `automatic_restart` with its own status, cleanup and restoration. Status advertises `colourspace_restart_enabled` and `colourspace_connected` (socket presence, not a live health probe).

Agents may explicitly request one in-place restart with a fresh job ID:

```json
{"session":"CURRENT_SESSION_ID","id":42,"op":"colourspace_restart"}
```

There are no other accepted fields. Inspect the result, including `black_cleanup.status`, `restored_baseline`, `connected`, and the ready status before issuing a new measurement. If the restart fails to connect, inspect its error; a failed black acknowledgement or restoration stops the session and requires local inspection. Never bypass these checks or repeatedly retry failures. The restart never launches or terminates ColourSpace, DogeGen or the bridge executable, never changes settings or initializes a profile, and does not survive process exit or local cancellation. Q/Ctrl+C, the existing session deadline, local lease, 5-second socket connect timeout and 15-second black cleanup deadline remain effective. Connect-first software may require local reconnection approval or a fresh DogeGen connection; hardware acceptance is required before relying on recovery.
