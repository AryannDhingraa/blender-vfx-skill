# Studio viewer and event log

The viewer shows what the engine did, live, without any AI calls. It is read-only.

## Start it (on the machine with the projects, usually the user's Mac)

```
python3 scripts/vfx.py studio --root PROJECTS_FOLDER --open
```

It prints a link with a one-time token and opens it. Keep the Terminal window open; Ctrl+C stops it. It listens on 127.0.0.1 only.

### As a Mac app (no Terminal)

`vfx.py app --root PROJECTS --make-app ~/Applications --python ~/.venvs/vfx/bin/python` writes `VFX Studio.app` (a zsh script in a normal bundle, no admin rights). Opening it runs `vfx.py app`: a light readiness check (milliseconds; never the 90-second full check), reuses a running Studio only if it answers a challenge signed with the private launch secret in `~/.config/blender-vfx/studio.secret`, starts the Studio (first free port from 8765) and the runner if their locks are free, then opens a single-use login link valid for 2 minutes. Each launch is timed in `_studio/reports/launch_history.jsonl`.
- Both processes are detached: closing the browser does not stop approved work. Stop the runner from the Production card (after this run, or now) and quit from Machine, VFX Studio app. Or `vfx.py app --root PROJECTS --stop [all|runner|runner-now]`.
- The runner keeps the Mac awake (`caffeinate -i`) only while a run is active.
- Full check (preflight plus self-test) runs from Machine, VFX Studio app. Its result is cached with a fingerprint of the engine, Python, tools and macOS; the Studio says when an update needs a new check. `vfx.py diagnose --root PROJECTS` runs it from Terminal.
- Optional start at login: the bundle carries `Contents/Resources/local.vfxstudio.launcher.plist` (starts in the background, no browser). It is not installed. To turn it on: copy it to `~/Library/LaunchAgents/` and run `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.vfxstudio.launcher.plist`; to turn it off: `launchctl bootout gui/$(id -u)/local.vfxstudio.launcher` and delete the file. Or add the app in System Settings, General, Login Items.

## What it shows

- Two display modes over the same records: Filmmaker (plain words) and VFX Artist (commands, results, code). Neither changes the shot.
- Overview: stage, what is running, latest image, readiness per machine, problems, learning and research settings, machine dials. Live Blender view and approvals are labelled as not available yet.
- Activity: engine records and Claude's notes, kept visibly apart. Clicking one opens Explain this change: what happened, why, what it touches, effect on the picture, how to do it by hand, then technical details.
- Images, Machine (CPU, GPU busy, unified memory, pressure, swap, free storage, thermal state, Blender and ffmpeg processes, the viewer's own cost), Outside changes, Alerts.
- Links open a screen directly: `#view=activity&mode=vfx-artist&shot=SHOT&open=snapshot`.

## How it stays reliable

- Each machine writes its own log (`state/events.<machine>.jsonl`), so the Mac and the Cowork VM never append to the same file; processes on one machine take an OS lock. The shot record (`state.json`) still has one writer machine at a time: run engine commands for a shot on one machine.
- Every stream message has a sequence number. A gap, a reconnect or a 30 s timer makes the page reload the full state, so a missed message is never permanent.
- New shot folders are found within about 10 s.
- Scripts that look like they hold a password, token or key are not stored (hash only), and such values are redacted from event text.
- Machine readings use only unprivileged system calls and commands, every 10 s while a page is open and every 60 s otherwise; their cost is shown on the Machine page.

## Agent rules

- Every engine command that changes a shot logs `op.start` and `op.end` itself. Do not write op events by hand.
- Before a step, log one line: `vfx.py event note SHOT "Render frames 40-60 to check the glass" --source cowork`.
- Give engine commands a plain title, purpose and component when they matter to the user: `vfx.py run ... --title "Render the glass test frames" --purpose "check the refraction after the IOR change" --component "Iris glass material"`. Never invent a purpose after the fact.
- Before running a script through Blender MCP: `vfx.py snapshot SHOT path/to/script.py`. Only small UTF-8 text is stored; diffs are computed when viewed.
- An op with no end event is interrupted, not done. `vfx.py event reconcile SHOT` records that on the machine that ran it.
- Run `vfx.py preflight --root PROJECTS` on each machine that does work. A Cowork VM report says NOT_APPLICABLE for Blender: that is expected, it cannot run the Mac's Blender.

## Production runner (approved jobs only)

Start it with the viewer on the Mac (`start_studio.sh` runs both). It executes pipelines; nothing else.

- A pipeline is a JSON file inside the shot: `pipeline`, `title`, `purpose`, `workdir`, `overlap`, `jobs`. Job types: `ffmpeg_extract`, `ffmpeg_encode` (named presets only), `blender_render` (the engine's `render_setup.py` applies settings and path `remap`), `blender_script` (a script inside the shot, or `engine:scene_fingerprint`), `python_frames` (a script that reads one frame number per line on stdin and prints `done N` or `fail N reason`), `compare` (`video`, `frames` or `scene`).
- Each job may list `deps` (`{"job": id, "map": "same" | "all", "range": [a, b]}`), `deadline_s`, `stall_s`, `workers` (1 to 8), `env` (thread counts and shot folders only).
- `vfx.py pipeline submit SHOT FILE` writes an approval request with a plain summary, what is reused and a measured estimate. The user reads it in the Studio and approves. The approval is signed with a key that exists only on the Mac and covers the exact spec, every input and script hash, the tools and the engine version. Any change after that voids it; it runs once.
- Executables come only from `~/.config/blender-vfx/runner.json` on the Mac. Paths are shot-relative, no `..`, hidden parts or symlinks; outputs stay in the work dir. Python jobs run offline (`HF_HUB_OFFLINE=1`).
- Frames are cached by their inputs and the frames they depend on: a changed comp script re-runs comp and encode only. Corrupt or missing outputs are redone alone.
- Crashed workers and Blender are restarted (bounded). Deadlines and stall limits fail a job instead of hanging. Cancel from the Studio keeps verified frames.

### Known limits (measured in the Iris benchmark, M2)
- Frame state depends on earlier frames in some scenes (particles, simulations). Rendering frames 100 to 104 on their own differed from the same frames rendered as part of 19 to 199 (tone-mapped PSNR about 33 dB, against over 96 dB for a full sequential re-render). Partial re-renders and any future distributed rendering must bake or cache that state first and be checked against a sequential render.
- A rerun never overwrites earlier outputs: files a step is about to replace are moved to `<workdir>/_previous/<request id>/`.
- Approval checks hash every input in full, reference folders included (about 30 s for the Iris benchmark). The runner shows "checking" meanwhile and stays online.

