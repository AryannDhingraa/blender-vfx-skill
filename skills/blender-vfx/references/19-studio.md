# Studio viewer and event log

The viewer shows what the engine did, live, without any AI calls. It is read-only.

## Start it (on the machine with the projects, usually the user's Mac)

```
python3 scripts/vfx.py studio --root PROJECTS_FOLDER --open
```

It prints a link with a one-time token and opens it. Keep the Terminal window open; Ctrl+C stops it. It listens on 127.0.0.1 only.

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
