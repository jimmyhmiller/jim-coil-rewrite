#!/usr/bin/env python3
"""Build every widget ahead of time, so Jim never waits on the JIT at launch.

Each widgets/NAME.coil, followed by src/widget_shim.txt, is compiled with
coil.safety into build/widget-cache/NAME.dylib. Beside it NAME.key hashes the
inputs. Jim checks that key against its embedded API and shim and the widget and
kit sources on disk (see "widgets built ahead of time" in src/widgets.coil).
NAME.compiler names the coil that built it: a library is compiled for the
compiler that compiles Jim, whose generic instances and static cells it shares
by name, so a new toolchain builds every widget again. A widget whose key and
compiler both match is left alone.

Usage: widget_cache.py [--sign IDENTITY]
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import os
import shutil
import subprocess
import sys

import macos

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / 'build/widget-cache'
FNV_OFFSET = 0xcbf29ce484222325
FNV_PRIME = 0x100000001b3
MASK = (1 << 64) - 1
# Read by the linker.
os.environ['MACOSX_DEPLOYMENT_TARGET'] = macos.MINIMUM


def hash_bytes(h, data):
    for b in data:
        h = ((h ^ b) * FNV_PRIME) & MASK
    return h


def hash_part(h, label, data):
    h = hash_bytes(h, label.encode())
    h = hash_bytes(h, b'\0')
    h = hash_bytes(h, data)
    return hash_bytes(h, b'\0')


def key(source):
    h = FNV_OFFSET
    h = hash_part(h, 'src/widget_shim.txt', (ROOT / 'src/widget_shim.txt').read_bytes())
    h = hash_part(h, 'widget', source)
    h = hash_part(h, 'src/widget_api.coil', (ROOT / 'src/widget_api.coil').read_bytes())
    kit = sorted(p.name.encode() for p in (ROOT / 'src/widget_kit').iterdir() if p.name.endswith('.coil'))
    for name in kit:
        path = 'src/widget_kit/' + name.decode()
        h = hash_part(h, path, (ROOT / path).read_bytes())
    return '%016x' % h


def compiler_identity():
    """The coil on PATH: its version line and a digest of the binary, so a
    reinstall at the same commit still counts as a different compiler. With it, the
    macOS built for, which also makes a different library."""
    found = shutil.which('coil')
    if found is None:
        raise SystemExit('widget_cache.py: no coil on PATH')
    binary = Path(found).resolve()
    version = subprocess.run(['coil', '--version'], capture_output=True, text=True,
                             check=True).stdout.strip()
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    return version + '\n' + digest + '\nmacOS ' + macos.MINIMUM


def current(path, wanted):
    return path.exists() and path.read_text().strip() == wanted


def build(widget, sign, compiler):
    name = widget.stem
    source = widget.read_bytes()
    wanted = key(source)
    key_file = CACHE / (name + '.key')
    compiler_file = CACHE / (name + '.compiler')
    library = CACHE / (name + '.dylib')
    if library.exists() and current(key_file, wanted) and current(compiler_file, compiler):
        return name, 'current'
    entry = CACHE / 'src' / (name + '.coil')
    entry.write_bytes(source + b'\n' + (ROOT / 'src/widget_shim.txt').read_bytes())
    obj = CACHE / 'obj' / (name + '.o')
    subprocess.run(['coil', 'emit-obj', str(entry), '-o', str(obj), '--use', 'coil.safety'],
                   cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    # Undefined symbols are libc's and the system's, found in Jim when it loads it.
    staged = CACHE / (name + '.dylib.next')
    # Named for itself, not for where it was built: Jim loads it by path.
    subprocess.run(['cc', '-dynamiclib', '-undefined', 'dynamic_lookup',
                    '-install_name', '@rpath/' + name + '.dylib', str(obj), '-o', str(staged)],
                   check=True)
    if sign:
        subprocess.run(['codesign', '--force', '--sign', sign, '--timestamp=none', str(staged)], check=True)
    # A stale key never names a new library: drop it first, write it last.
    key_file.unlink(missing_ok=True)
    compiler_file.unlink(missing_ok=True)
    staged.replace(library)
    compiler_file.write_text(compiler + '\n')
    key_file.write_text(wanted + '\n')
    return name, 'built'


def main():
    sign = None
    if len(sys.argv) == 3 and sys.argv[1] == '--sign':
        sign = sys.argv[2]
    elif len(sys.argv) != 1:
        raise SystemExit(__doc__)
    for sub in ['src', 'obj']:
        (CACHE / sub).mkdir(parents=True, exist_ok=True)
    widgets = sorted((ROOT / 'widgets').glob('*.coil'))
    names = {w.stem for w in widgets}
    for stale in CACHE.iterdir():
        if stale.is_file() and stale.name.split('.')[0] not in names:
            stale.unlink()
    compiler = compiler_identity()
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        for name, what in pool.map(lambda w: build(w, sign, compiler), widgets):
            if what == 'built':
                print('[widget-cache] built ' + name)


if __name__ == '__main__':
    main()
