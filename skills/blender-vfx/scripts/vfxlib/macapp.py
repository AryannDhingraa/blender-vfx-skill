"""Builds VFX Studio.app: a plain application bundle whose executable is a short zsh script that
runs `vfx.py app`. No compiled code, no frameworks, no installer, no admin rights.

  vfx.py app --root PROJECTS --make-app ~/Applications

Also writes (never installs) a LaunchAgent for an optional start at login:
  ~/Applications/VFX Studio.app/Contents/Resources/local.vfxstudio.launcher.plist
Turning it on is a separate, explicit step (see the Studio's help text or references/19-studio.md).
"""
import os
import plistlib
import shutil

from . import __version__

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUNDLE_ID = "local.vfxstudio.launcher"

LAUNCHER = r'''#!/bin/zsh
# VFX Studio launcher. Starts or reuses the local Studio viewer and runner, then opens the Studio.
# Everything runs as you, bound to 127.0.0.1. Nothing is approved or rendered by opening the app.
zmodload zsh/datetime 2>/dev/null
export VFX_LAUNCH_T0=$EPOCHREALTIME
VFX_ROOT=%(root)s
ENGINE="$VFX_ROOT/_studio/engine/skills/blender-vfx/scripts/vfx.py"
PY=%(python)s
[[ -x "$PY" ]] || PY=/usr/bin/python3
LOGS="$HOME/Library/Logs/VFX Studio"
mkdir -p "$LOGS"
MODE=()
[[ "$1" == "--background" ]] && MODE=(--background)
say_problem() {
  [[ ${#MODE} -gt 0 ]] && return
  /usr/bin/osascript -e "display dialog \"$1\" with title \"VFX Studio\" buttons {\"OK\"} default button 1 with icon caution" >/dev/null 2>&1
}
if [[ ! -d "$VFX_ROOT" ]]; then
  print -r -- "$(date '+%%F %%T') project drive not mounted: $VFX_ROOT" >> "$LOGS/launcher.log"
  say_problem "The project drive is not connected ($VFX_ROOT). Connect it, then open VFX Studio again."
  exit 0
fi
if [[ ! -f "$ENGINE" ]]; then
  say_problem "The VFX engine is missing from the project drive: $ENGINE"
  exit 1
fi
exec "$PY" "$ENGINE" app --root "$VFX_ROOT" $MODE >> "$LOGS/launcher.log" 2>&1
'''


def _q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def build(dest_dir, root, python):
    app = os.path.join(os.path.expanduser(dest_dir), "VFX Studio.app")
    contents = os.path.join(app, "Contents")
    for d in ("MacOS", "Resources"):
        os.makedirs(os.path.join(contents, d), exist_ok=True)
    info = {"CFBundleName": "VFX Studio", "CFBundleDisplayName": "VFX Studio", "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleExecutable": "VFX Studio", "CFBundleIconFile": "AppIcon", "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": __version__, "CFBundleVersion": __version__, "LSMinimumSystemVersion": "12.0",
            "LSUIElement": True, "NSHighResolutionCapable": True}
    with open(os.path.join(contents, "Info.plist"), "wb") as f:
        plistlib.dump(info, f)
    exe = os.path.join(contents, "MacOS", "VFX Studio")
    with open(exe, "w") as f:
        f.write(LAUNCHER % {"root": _q(root), "python": _q(python)})
    os.chmod(exe, 0o755)
    shutil.copyfile(os.path.join(SCRIPTS, "macos", "AppIcon.icns"), os.path.join(contents, "Resources", "AppIcon.icns"))
    agent = {"Label": BUNDLE_ID, "ProgramArguments": [exe, "--background"], "RunAtLoad": True,
             "ProcessType": "Interactive", "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}
    with open(os.path.join(contents, "Resources", BUNDLE_ID + ".plist"), "wb") as f:
        plistlib.dump(agent, f)
    return app
