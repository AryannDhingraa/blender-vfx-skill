# Blender VFX Skill

**Give your AI agent a VFX studio's workflow. It interviews you, plans the shot, drives Blender through scripts, asks before anything expensive, and measures its own output before you review it.**

![VFX breakdown: live plate, 3D layout, CG render, final comp](media/breakdown.gif)

*One handheld shot, two laptops: live plate, 3D layout, CG render, final composite. [Watch the full breakdown](media/iris_breakdown.mp4).*

## Same agent, same idea. Without the skill vs with it.

![Left: without the skill. Right: with the skill.](media/before_after.jpg)

Left: the agent on its own. A flat sticker that lights nothing. Right: the same agent following this skill. A glass character that glows, lights the room, sits at the right depth and holds up next to real footage.

## What you get

- **An interview, not a guess.** One setup chat about your camera, lens, picture profile and computers, saved so you never answer twice. Then a short brief for every shot, with checks you approve before anything is built.
- **Gates before anything costly.** It stops and asks before long renders, simulation bakes, the final render, overwriting your files or buying assets.
- **The whole shot, plate to delivery.** Shooting tips for VFX, log footage and colour round trips, camera tracking with a trust report, set rebuild, assets, animation, simulation, lighting to match, render passes, compositing, grading, 16:9 and 9:16 exports, festival masters.
- **Faster renders without losing quality.** A render doctor finds what is slow in your scene and marks which fixes are safe. Plus tuning for macOS, Windows and Linux.
- **Ten ready recipes.** Energy blades, muzzle flashes, creatures, explosions, splits, sky swaps and day for night, removals, set extensions, flybys, water.
- **Clean project folders.** A layout anyone can read, and rules that stop the agent leaving copies, temp files and debug frames everywhere.
- **Cheap on tokens.** A short core file that loads one guide at a time, compact scene probes instead of dumps, and one contact sheet instead of fifty screenshots.
- **It learns your habits.** Every finished shot adds a line to `lessons.md`, so the next shot starts smarter.
- **Drives DaVinci Resolve too**, including the free edition through a Lua bridge. *(Experimental)*
- **Two modes.** Filmmaker mode talks in film words and gives one recommended plan. VFX Artist mode uses the proper terms and shows options. Same checks in both.
- **Learning when you want it.** Off by default. Say "teach me this", "explain briefly" or "quiz me", and "back to work" to stop.
- **Free only, on by default.** No paid assets, APIs or cloud services unless you turn it off, and never money spent without your yes.
- **Picks up where it left off.** Each shot keeps a tiny state file that survives crashes, so the agent doesn't rediscover the project every session.

**What it checks by itself:** footage blur and exposure, camera move type, solve and track statistics, missing, black or flickering frames, frame counts, slow render settings. **What you still judge:** whether it looks real. The agent shows you a contact sheet at every gate.

## Quick start

**Claude (app or desktop):** zip `skills/blender-vfx` and upload it in the Skills section of settings.

**Claude Code:**

```
/plugin marketplace add AryannDhingraa/blender-vfx-skill
/plugin install blender-vfx@blender-vfx-skill
```

Or copy `skills/blender-vfx` into `~/.claude/skills/`.

**Codex, Cursor, Gemini CLI and other agents that read SKILL.md:** copy the folder into the agent's skills folder.

Then just ask: *"Put a glowing portal on the wall behind me in this clip."* The skill takes it from there.

Check the install with `python3 skills/blender-vfx/scripts/vfx.py doctor`.

**Works best with** Blender 4.2+ (tested on 4.2, 5.1 and 5.3), a Blender MCP connection so the agent can drive Blender directly, and `ffmpeg`.

## How a shot flows

```mermaid
flowchart LR
  A[Setup interview] --> B[Shot brief]
  B --> C{You approve}
  C --> D[Shoot the plate]
  D --> E[Colour round trip]
  E --> F[Track + trust report]
  F --> G[Assets, animation, sims]
  G --> H[Light + render passes]
  H --> I[Composite]
  I --> J{Checks pass and you approve}
  J -- fix one thing --> I
  J -- yes --> K[Grade, sound, deliver]
```

## The toolbox

**Working**: built and tested in this repo. **Experimental**: built, tested on only a few cases so far. **Planned**: not built yet.

| Tool | What it does | Status |
| --- | --- | --- |
| `vfx.py status` / `state` | Tiny per-shot state: locked, validated, crash-recoverable, and it knows which results went stale when an input changed | Working |
| `vfx.py analyse` | Reads your plate first: locked, rotation or parallax, and says "unknown" with reasons when the evidence is weak | Working |
| `vfx.py run` / `resume` / `job` | Headless Blender with timeout and log; checks every frame; resume re-renders only missing or broken frames | Working |
| `vfx.py verify` | Missing, empty, truncated or corrupt frames (PNG, JPEG, EXR, TIFF), black frames, flicker, video frame counts | Working |
| `vfx.py assets` | Searches free CC0 models, textures and HDRIs, ranks them for your machine, makes a thumbnail sheet, downloads only after you approve | Working |
| `vfx.py preflight` | Startup check per machine: engine version and commit, Blender, packages, settings, PASS/FAIL/UNKNOWN per item, report saved per machine | Experimental |
| `vfx.py event` / `snapshot` / `studio` | Per-shot event log, script snapshots, and a local read-only viewer (127.0.0.1, token login): plain-language activity with "explain this change", machine dials, alerts, interrupted runs and changes made outside the engine | Experimental |
| `vfx.py runner` / `pipeline` / `compare` | Native runner for approved pipelines (render, frame workers, encode), per-frame caching and progress, signed single-use approvals, reproducibility checks | Experimental |
| `vfx.py tidy` / `doctor` / `package` | Clutter and duplicate report, install check, zip for upload | Working |
| `build_proxy.py` | Fits walls and floors to tracked points and bakes the plate projection onto them | Working |
| `destruction.py` | Breaks only the area around an impact, with rigid bodies that wake on the hit | Working |
| `procedural_asset.py` | Rocks, debris, crates, brick walls and planks with a preview render, when no download fits | Working |
| `import_asset.py` | Brings in a downloaded model, texture set or HDRI with the right colour settings | Working |
| `setup_shot.py`, `probe_scene.py`, `contact_sheet.py` | Shot setup, compact scene summary, cheap preview sheet | Working |
| `track_report.py` | Solve trust: per-frame error, coverage on every frame, holdout tracks, self-check against Blender | Experimental: maths verified against Blender's camera; not yet run on a real solved clip |
| `render_doctor.py` | What makes a render slow, ranked, with quality risk | Experimental |

Working means covered by the automated tests, which run real Blender (4.2 LTS, 5.1 and 5.3) on Linux, plus the pure-Python tests on macOS and Windows.

## Project layout it creates

```
MyFilm/
  README.md      00_brief/   01_source/   02_plates/   03_track/   04_assets/
  05_blend/      06_cache/   07_renders/  08_comp/     09_deliver/
  scripts/       logs/       _review/     _tmp/        _archive/
```

## Roadmap (Planned)

- Run the solve trust report on the 20-shot benchmark and publish the numbers
- Multi-engine tracking with automatic comparison of solves
- AI masks for actors and foreground objects
- Results for the 20-shot benchmark ([test list](docs/test-shots.md)), published with failures included
- Rendering beyond one machine ([options](docs/cloud-rendering.md))

## Honest limits

- Tested with Claude Code and the Claude app, Blender 4.2, 5.1 and 5.3, and so far one person's footage. Other agents should work but haven't been tested.
- Footage analysis is tested on synthetic clips and one real handheld plate; it says "unknown" rather than guess, which will happen on hard footage.
- Ocean-scale water and city-sized explosions need heavier tools or stock footage. The skill says so instead of faking it.
- Settings are starting points. Your first real shot shows what to tune.
- The agent can only drive apps it can connect to.

## Show us your shot

Made something with the skill? Send the before and after through the [shot form](https://github.com/AryannDhingraa/blender-vfx-skill/issues/new?template=shot-submission.yml) or post it with **#BlenderVFXSkill**. The best ones go in the [showcase](SHOWCASE.md) and get shared with credit. Failed shots help too.

## Contributing

Issues and pull requests are welcome: camera notes for your model, render timings before and after, new recipes, and test prompts in `evals/evals.json`. Keep `SKILL.md` short and put detail in the stage guides.

## Licence

MIT
