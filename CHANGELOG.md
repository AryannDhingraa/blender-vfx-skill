# Changelog

## 2.3.0 (2026-11-29)
- M4 start: `vfx.py qc OUTPUT --plate PLATE` measured shot inspection (`vfxlib/qc.py`): technical facts and colour tags, brightness steps and flashes the plate does not have, the effect's footprint, grain and sharpness against the plate around it, path jerk, area pops, clipping; contact sheet, timeline and evidence crops with difference images; `--baseline` before-and-after regression.
- M2 closeout: comparison code is part of compare jobs' cache keys and approvals; the runner's heartbeat runs on its own thread (no false offline during long approval checks, state `checking`); each request is hashed once before its run; outputs a rerun would replace are kept in `<workdir>/_previous/<request id>/`; stateful frame-range rendering documented.
- VFX Studio.app (`vfx.py app`, `vfxlib/launcher.py`, `vfxlib/macapp.py`): one-click start of the Studio and runner without Terminal. Light readiness check, reuse of a running Studio proven by a signed health challenge, single-use signed login links, first free port, duplicate-safe locks, replacement of a hung Studio, timed launches. Stop the runner (after this run or now) and quit from the Studio. Full check (`vfx.py diagnose`) cached with a fingerprint and offered from the Studio. Optional LaunchAgent prepared, not installed. The runner keeps the Mac awake only during active runs and stays visible during long runs.
- Native runner (`vfx.py runner`, `vfxlib/runner.py`): executes approved pipelines of declared job types only (ffmpeg extract and encode presets, Blender render with the engine's `render_setup.py`, Blender scripts, stdin frame workers, compare). Trusted executables from `~/.config/blender-vfx/runner.json`; shot-relative paths without `..`, hidden parts or symlinks; outputs confined to the work dir; minimal environment, offline Python.
- Approvals: HMAC-signed with a key that never leaves the Mac, bound to the spec, every input and script hash, the tools and the engine version; single use; void if anything changes. Requests from the Cowork VM hash the Mac's published tools.
- Per-frame dependency scheduling with optional overlap, verified outputs only, frame cache keyed on inputs and upstream frames, bounded restarts of crashed workers and Blender, deadlines, stall limits, signed cancel, orphaned runs marked interrupted.
- Studio: production card with live progress (verified, reused, recent seconds per frame, time left only when measured), plain-language approval review, Approve, Decline and Cancel (session cookie, same Origin, CSRF token, JSON only).
- `scene_fingerprint.py` and `vfx.py compare video|frames|scene` for reproducibility (PSNR, SSIM, colour tags, temporal steps, scene differences).
- Steps can read files that earlier steps write (a rebuilt .blend, fingerprints); frame steps wait for single steps they depend on. Each run records CPU, GPU, memory, pressure and swap readings (`hardware.jsonl`) and per-step start and end times; the Studio shows the summary. Compare reports bit-identical frames and reads depth maps (.npy).

## 2.2.0 (2026-11-28)
- Studio viewer redesigned for filmmakers: Overview, Activity with Explain this change, Images, Machine, Outside changes and Alerts; Filmmaker and VFX Artist display modes over the same records; plain-language titles from a fixed local table (`vfxlib/plain.py`); agents can add `--title`, `--purpose` and `--component` to any command or note.
- Machine readings (`vfxlib/telemetry.py`): CPU, GPU busy, unified memory, memory pressure, swap, free storage, thermal state, Blender and ffmpeg processes, the viewer's own cost. Unprivileged methods only; anything unreadable is shown as unavailable with the reason.
- Alerts: deduplicated, resolve when the condition clears (failed or interrupted steps until the same step passes, stalled runs, sustained memory pressure, low storage, thermal state, finished renders). Optional browser notifications.
- Reliability: one event log per machine, stream sequence numbers with catch-up, faster discovery of new shots, secret-looking scripts not stored and secrets redacted from events, engine records and agent notes shown apart. Preflight records its own result in the shot log.

## 2.1.0 (2026-11-28)
- `vfx.py preflight`: PASS, FAIL, UNKNOWN or NOT_APPLICABLE per item (engine version and commit, machine, Blender, packages, ffmpeg, state write, shot log, personal overrides, settings, hardware). Saves one report per machine, so a Linux VM and the Mac are checked separately. Fails loudly when the engine is missing or settings are invalid; learning and research default to off.
- Event log per shot (`state/events.jsonl`): engine commands that change a shot write a start and an end event themselves; lines are CRC-checked and capped at 4 KB; one rotated generation is kept. A start with no end is shown as interrupted once its process is gone (PID reuse checked), or after its deadline on another machine. `vfx.py event note|show|reconcile|scan`.
- `vfx.py snapshot`: stores small text scripts once by hash and logs +/- lines against the previous version; diffs are computed when viewed.
- `vfx.py studio`: local read-only viewer, standard library only. 127.0.0.1, Host check, one-time token swapped for an HttpOnly cookie, GET only, strict path checks (no symlinks, hidden names, traversal or secret-looking names; images and snapshots only). Live activity, unrecorded changes, review images, machine reports. `--selftest` measures idle CPU, update delay and the security checks on the machine it runs on.
- `doctor` shares its checks with preflight.

## 2.0.1 (2026-11-28)
- Two-camera split instead of smoothing, COLMAP small-baseline settings, strong-point anchors, point-seeded window matte; plate-projection copy for destroyed buildings, mixed-size capped fracture, volumes outside the camera; Blender 5.1 EXR pass and retargeting gotchas.
- Lessons from a handheld window shot: full solve when the camera travels even 1 m, window and room masks, forward-backward tracking at full res; Clip Editor frame gotcha; detached jobs instead of shell background jobs.

## 2.0.0 (2026-11-24)
- One engine, `scripts/vfx.py` plus the `vfxlib` package, replaces shot_state.py, verify_output.py, tidy_project.py and the separate vfx_engine folder. Old commands map to `vfx.py state`, `verify`, `tidy`, `analyse`, `run`.
- Footage: the camera move is only named with enough evidence (frames, features, consistent pairs); otherwise "unknown" with reasons. Decided from homography residuals, so results no longer change between OpenCV versions.
- Tracking: track_report.py adds per-frame reprojection error and spike frames, coverage on every frame, automated holdout tracks (`--prepare-holdout`), a trust level, and a self-check against Blender's own errors.
- State: schema validation, OS file locks, checksummed history, recovery that also refreshes the backup, and dependency-aware results: when an input changes, everything built from it is reported stale.
- Jobs: per-job manifests, Blender's Python errors return an exit code, structural checks of PNG, JPEG, EXR and TIFF frames, detection of interrupted jobs, resume that re-renders only missing, corrupt or stale frames, a 3-attempt limit, and one writer per output folder.
- Assets: Poly Haven and ambientCG search ranked for the machine, thumbnail contact sheet, download only with `--approved`, checksums, licence log; import_asset.py; procedural_asset.py as the fallback.
- Destruction: build_proxy.py (RANSAC planes from tracked points, plate projection baked to UVs) and destruction.py (partial fracture at the impact only).
- SKILL.md is 26 percent smaller. Tests: 54 (real Blender 4.2, 5.1, 5.3), CI on Linux, macOS and Windows.

## 1.5.0 (2026-11-24)
- Filmmaker and VFX Artist modes (17-modes-and-learning.md). Learning off by default, on request only.
- Resource manager (18-resource-manager.md): tool-call checks, reuse of recorded results, budget levels, free only on by default.
- shot_state.py: small per-shot state with backup, history and crash recovery.
- Tracking: solve error is now one diagnostic among several, not a pass or fail line.
- Setup interview: "I don't know" allowed, hardware detected where possible, mode picked from experience.
- README: Working, Experimental and Planned labels; what is checked automatically and what needs a human.
- Shot form: skill version, agent, result, permission scope, third-party rights. SHOWCASE.md split into featured, experimental and failed.
- Evals: 5 new cases (13 total).

## 1.4.0 (2026-11-24)
- vfx_engine: analyse_footage.py (shot type, blur, exposure, recommended solve) and run_job.py (headless Blender with timeout, log and verified outputs).
- docs: 20-shot benchmark list, rendering beyond one machine.
- Community: shot submission form, SHOWCASE.md.

## 1.3.0 (2026-11-24)
- track_report.py: solve trust report (median and 95th percentile error, tracks per frame, image spread, lifespans, flags).
- Tracking guide: shot classification, holdout and forward-backward checks, lens calibration.
- Review: technical, visual and human gates; compare every revision with the previous one.
- Execution rules: verify outputs after every job, checkpoints before risky steps.
- Optional engines guide (COLMAP, OpenCV, AI point tracking, AI masks, depth) with licence and hardware notes.
- New README with breakdown and before/after media.

## 1.2.0 (2026-11-24)
- Standard project layout and file hygiene rules; setup_shot.py creates it, contact_sheet.py writes to _review/ and replaces the old sheet.
- tidy_project.py: finds root clutter, temp files, copied scripts and byte-identical duplicates; deletes only with explicit flags.

## 1.1.0 (2026-11-24)
- Render doctor script and render speed guide (Blender settings and computer tuning for macOS, Windows, Linux).
- DaVinci Resolve automation guide (Studio, Free 21.1+ Lua bridge, Free 21.0).
- Ten effect recipes, learning links, lessons loop, shot setup and contact sheet scripts, eval cases.

## 1.0.0 (2026-11-24)
- First release: setup and shot interviews, approval gates, 13 stage guides, hardware tiers, colour round trip, scene probe and output verification scripts.
