#!/usr/bin/env python3
"""Build the development app bundle, retaining all compiler/linker diagnostics."""
from pathlib import Path
import plistlib
import os
import shutil
import subprocess
import sys

import macos

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'build/JimCoil.app'
# Read by the linker, for everything built below.
os.environ['MACOSX_DEPLOYMENT_TARGET'] = macos.MINIMUM
(APP / 'Contents/MacOS').mkdir(parents=True, exist_ok=True)
# --jit=native repeats Coil.toml's `jit`, which coil 451caf843 ignores, linking LLVM.
subprocess.run(['coil', 'build', '--jit=native', '-o', 'build/jim-next'], cwd=ROOT, check=True)  # also builds build/jim-session and build/bin/jimc
# Widgets built ahead of time, so Jim loads them at launch instead of compiling them.
subprocess.run([sys.executable, 'scripts/widget_cache.py'], cwd=ROOT, check=True)
# Rename a completed executable atomically; never truncate a running image.
(ROOT / 'build/jim-next').replace(APP / 'Contents/MacOS/jim-coil')
# Jim's icon (assets/PROVENANCE).
(APP / 'Contents/Resources').mkdir(exist_ok=True)
shutil.copy2(ROOT / 'assets/icon.icns', APP / 'Contents/Resources/icon.icns')
# Jim's shell integration, beside Ghostty's resources, where the session service looks
# for it (src/session/server.coil). The release copies build/ghostty/share whole.
SHELL_INTEGRATION = ROOT / 'build/ghostty/share/jim'
shutil.rmtree(SHELL_INTEGRATION, ignore_errors=True)
shutil.copytree(ROOT / 'shell-integration', SHELL_INTEGRATION)
with (APP / 'Contents/Info.plist').open('wb') as f:
    plistlib.dump({'CFBundleIdentifier': 'dev.jim.coil', 'CFBundleName': 'Jim Coil',
        'CFBundleExecutable': 'jim-coil', 'CFBundleIconFile': 'icon', 'CFBundlePackageType': 'APPL',
        'NSHighResolutionCapable': True,
        'NSMicrophoneUsageDescription': 'Jim transcribes your speech into the focused terminal when you start dictation.', 'NSPrincipalClass': 'NSApplication'}, f)
identity = os.environ.get('JIM_SIGN_IDENTITY', 'TerminalBevy Local Signing')
identities = subprocess.check_output(['security', 'find-identity', '-p', 'codesigning'], text=True)
if identity not in identities:
    raise SystemExit('Signing identity not installed: ' + identity + '. Set JIM_SIGN_IDENTITY to an installed code-signing identity.')
# The service runs from the bundle, so macOS applies the app's privacy permissions to its
# shells. Signed before the rename: a running service keeps the file it started from.
service_next = APP / 'Contents/MacOS/jim-session.next'
shutil.copy2(ROOT / 'build/jim-session', service_next)
subprocess.run(['codesign', '--force', '--sign', identity, '--identifier', 'dev.jim.coil', str(service_next)], check=True)
service_next.replace(APP / 'Contents/MacOS/jim-session')
# What holds each service's coalition. Not in Contents/MacOS, where LaunchServices would
# take it for Jim itself (src/session/transport.coil).
(APP / 'Contents/Helpers').mkdir(exist_ok=True)
holder_next = APP / 'Contents/Helpers/jim-coalition.next'
shutil.copy2(ROOT / 'build/jim-coalition', holder_next)
subprocess.run(['codesign', '--force', '--sign', identity, '--identifier', 'dev.jim.coil.coalition', str(holder_next)], check=True)
holder_next.replace(APP / 'Contents/Helpers/jim-coalition')
subprocess.run(['codesign', '--force', '--sign', identity, '--identifier', 'dev.jim.coil', str(APP)], check=True)
subprocess.run(['codesign', '--verify', '--strict', str(APP)], check=True)

# `jimc` and `jim-bus` on PATH follow this checkout's build.
for name, target in (
    ('jimc', ROOT / 'build/bin/jimc'),
    ('jim-bus', ROOT / 'shell-integration/bus/bus.py'),
):
    link = Path.home() / '.local/bin' / name
    if link.is_symlink() or not link.exists():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(target)
    else:
        print(f'Not linking {name}: {link} already exists and is not a link')
print(APP)
