#!/usr/bin/env python3
"""Build a self-contained macOS release: build/dist/JimCoil.app and a zip of it.

A development build runs inside this checkout and uses the `coil` on PATH. The
release carries everything Jim reads at run time instead, so it runs on a Mac
with neither (see src/runtime.coil):

  Contents/MacOS/jim-coil      the app; built with `jit = "native"`, so its widget
                               JIT links no LLVM
  Contents/MacOS/jim-session   the terminal service
  Contents/Helpers/jim-coalition
                               holds each service's coalition; kept out of
                               Contents/MacOS, where LaunchServices would take it
                               for the app
  Contents/Frameworks/         any libraries the app links that macOS lacks
                               (none today, so it is left out)
  Contents/Resources/root/     Coil.toml, src/, widgets/, config/, build/bin/jimc,
                               build/widget-cache (widgets built ahead of time)
                               and Ghostty's resources: copied to Application
                               Support on first launch, where Jim works
  Contents/Resources/shipped-files
                               hashes of the widgets and configuration every release
                               shipped
  Contents/Resources/widget-changes
                               what each release changed for widgets
  Contents/Resources/coil/     lib/coil, the standard library of the toolchain
                               that built Jim, which widget sessions compile
                               against

usage: scripts/release.py [--version VERSION] [--dirty]

The tree must be clean, so the release is exactly a commit. VERSION defaults to
the commit's short hash. Sign with JIM_RELEASE_SIGN_IDENTITY (default: ad hoc).
"""
from pathlib import Path
import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess

import macos

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / 'build/dist'
APP = DIST / 'JimCoil.app'

# What a widget session needs to resolve its imports: Jim's sources, without
# the native dependencies the app was linked with.
RUNTIME_MANIFEST = '''[package]
name = "jim"
entry = "src/main.coil"
source-roots = ["src"]
exclude = ["src/session/server.coil", "src/jimc/main.coil"]
'''

# The parts of an installed toolchain a running Jim uses. Widgets import only
# the standard library, and their sessions publish through the native backend, which reads it
# and never runs a compiler, so bin/ is left out with the rest:
#   compiler/       the compiler's sources, read only by programs that import
#                   coil.jit, which no widget does
#   units/          the install's cache of coil.jit prebuilt for such programs
#   library-state/  the library already checked, which only `coil` reads
#   lint-profile/   `coil lint`'s checkers prebuilt
TOOLCHAIN_LIB = ['prelude.coil', 'stdlib']


def run(*cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def output(*cmd):
    return subprocess.check_output(cmd, text=True, cwd=ROOT).strip()


# What a release's .release says, where it isn't the version in its tag.
STAMPS = {'0.1.0': 'fe9315d'}

# config/*.local is this machine's own, and git ignores it.
LOCAL = '*.local'


def release_tags():
    """Every release's tag, oldest first. Stops when this clone's differ from GitHub's:
    a list made without one would take that release's files for a person's own."""
    def parse(text):
        return {name: sha for sha, name in (line.split() for line in text.splitlines())
                if name.startswith('refs/tags/v') and not name.endswith('^{}')}
    try:
        published = parse(output('git', 'ls-remote', '--tags', 'origin'))
    except subprocess.CalledProcessError:
        raise SystemExit("Could not read the release tags on origin, which a release's list of shipped files is checked against.")
    if not published:
        raise SystemExit('origin has no release tags.')
    here = parse(subprocess.run(['git', 'show-ref', '--tags'], cwd=ROOT, text=True,
                                stdout=subprocess.PIPE).stdout)
    wrong = sorted(name[len('refs/tags/'):] for name in published if here.get(name) != published[name])
    if wrong:
        raise SystemExit("This clone lacks these release tags, or has them somewhere else than origin: "
                         + ', '.join(wrong) + '. Run git fetch --tags.')
    ordered = output('git', 'tag', '--list', 'v*', '--sort=version:refname').split()
    return [tag for tag in ordered if 'refs/tags/' + tag in published]


def shipped_files(version):
    """A line "RELEASE FILE SHA256" for every widget and configuration file of every
    published release, from its tag, and of this one, from the tree. With it an update
    can tell a file nobody has edited, which it replaces, from a person's
    (src/runtime.coil)."""
    lines = []

    def add(stamp, path, data):
        if any(c.isspace() for c in stamp + path) or path.count('/') != 1:
            raise SystemExit("The list of shipped files can't hold " + repr(path) + ' of ' + repr(stamp))
        lines.append(' '.join([stamp, path, hashlib.sha256(data).hexdigest()]) + '\n')

    for tag in release_tags():
        if tag[1:] == version:
            continue
        for path in output('git', 'ls-tree', '-r', '--name-only', tag, 'widgets/', 'config/').splitlines():
            add(STAMPS.get(tag[1:], tag[1:]), path,
                subprocess.check_output(['git', 'show', tag + ':' + path], cwd=ROOT))
    for folder in ['widgets', 'config']:
        for path in sorted((ROOT / folder).rglob('*')):
            if path.is_file() and not path.match(LOCAL):
                add(version, str(path.relative_to(ROOT)), path.read_bytes())
    return ''.join(lines)


def code(path):
    """Whether PATH is an executable, a library or a bundle: code to sign,
    unlike an object file."""
    with open(path, 'rb') as f:
        header = f.read(16)
    return (len(header) == 16 and header[:4] == b'\xcf\xfa\xed\xfe'
            and int.from_bytes(header[12:16], 'little') in (2, 6, 8))


def dependencies(path):
    """The libraries PATH links that are not part of macOS. A library's own
    install name is not one of them."""
    own = output('otool', '-D', str(path)).splitlines()[1:]
    lines = output('otool', '-L', str(path)).splitlines()[1:]
    deps = [line.strip().split(' (')[0] for line in lines]
    return [d for d in deps
            if d not in own and not d.startswith(('/System/', '/usr/lib/', '@'))]


def add_rpath(path, rpath):
    if rpath not in output('otool', '-l', str(path)):
        run('install_name_tool', '-add_rpath', rpath, str(path), stderr=subprocess.DEVNULL)


def bundle_libraries(binaries, frameworks):
    """Copy every non-system library BINARIES need into FRAMEWORKS, and point
    every reference at @rpath."""
    pending = [d for b in binaries for d in dependencies(b)]
    copied = {}
    if pending:
        frameworks.mkdir(parents=True, exist_ok=True)
    while pending:
        dep = pending.pop()
        if dep in copied:
            continue
        target = frameworks / Path(dep).name
        shutil.copy2(os.path.realpath(dep), target)
        target.chmod(0o755)
        copied[dep] = target
        pending.extend(dependencies(target))
    for path in list(binaries) + list(copied.values()):
        for dep in dependencies(path):
            run('install_name_tool', '-change', dep, '@rpath/' + Path(dep).name, str(path),
                stderr=subprocess.DEVNULL)
    for target in copied.values():
        run('install_name_tool', '-id', '@rpath/' + target.name, str(target),
            stderr=subprocess.DEVNULL)
        add_rpath(target, '@loader_path')
    return list(copied.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--version')
    parser.add_argument('--dirty', action='store_true',
                        help='build from uncommitted changes, to try the bundle out')
    args = parser.parse_args()
    if output('git', 'status', '--porcelain') and not args.dirty:
        raise SystemExit('The tree has uncommitted changes; a release is built from a commit.')
    version = args.version or output('git', 'rev-parse', '--short', 'HEAD')
    if args.dirty:
        version += '-dirty'
    shipped = shipped_files(version)

    run('python3', str(ROOT / 'scripts/build.py'), cwd=ROOT)

    coil = Path(os.path.realpath(shutil.which('coil') or ''))
    if not coil.is_file():
        raise SystemExit('coil must be on PATH: the release carries the standard library of the coil that built Jim.')
    toolchain_lib = coil.parent.parent / 'lib/coil'
    if not toolchain_lib.is_dir():
        raise SystemExit('No standard library beside ' + str(coil) + ' at ' + str(toolchain_lib))

    if APP.exists():
        shutil.rmtree(APP)
    contents = APP / 'Contents'
    (contents / 'MacOS').mkdir(parents=True)
    app_binary = contents / 'MacOS/jim-coil'
    shutil.copy2(ROOT / 'build/JimCoil.app/Contents/MacOS/jim-coil', app_binary)
    service_binary = contents / 'MacOS/jim-session'
    shutil.copy2(ROOT / 'build/jim-session', service_binary)
    (contents / 'Helpers').mkdir()
    holder_binary = contents / 'Helpers/jim-coalition'
    shutil.copy2(ROOT / 'build/jim-coalition', holder_binary)

    root = contents / 'Resources/root'
    root.mkdir(parents=True)
    (root / 'Coil.toml').write_text(RUNTIME_MANIFEST)
    (root / '.release').write_text(version)
    (contents / 'Resources/shipped-files').write_text(shipped)
    shutil.copy2(ROOT / 'docs/widget-changes', contents / 'Resources/widget-changes')
    for name in ['src', 'widgets', 'config']:
        shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns(LOCAL))
    (root / 'build/ghostty').mkdir(parents=True)
    (root / 'build/bin').mkdir(parents=True)
    shutil.copy2(ROOT / 'build/bin/jimc', root / 'build/bin/jimc')
    # Widgets built ahead of time, which Jim loads instead of compiling them.
    widget_cache = root / 'build/widget-cache'
    widget_cache.mkdir(parents=True)
    widget_libraries = []
    for path in sorted((ROOT / 'build/widget-cache').glob('*.dylib')):
        shutil.copy2(path, widget_cache / path.name)
        shutil.copy2(path.with_suffix('.key'), widget_cache / (path.stem + '.key'))
        widget_libraries.append(widget_cache / path.name)
    shutil.copytree(ROOT / 'build/ghostty/share', root / 'build/ghostty/share', symlinks=True)

    bundled = contents / 'Resources/coil'
    for name in TOOLCHAIN_LIB:
        source = toolchain_lib / name
        if source.is_dir():
            shutil.copytree(source, bundled / 'lib/coil' / name, symlinks=True)
        elif source.is_file():
            (bundled / 'lib/coil').mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, bundled / 'lib/coil' / name)
        else:
            raise SystemExit('The toolchain has no ' + str(source))

    # Built with `jit = "native"`, Jim needs no LLVM, which would add 170 MB.
    llvm = [d for d in dependencies(app_binary) if 'LLVM' in d]
    if llvm:
        raise SystemExit('The app links ' + ', '.join(llvm) + '; it must be built with --jit=native.')
    libraries = bundle_libraries([app_binary], contents / 'Frameworks')
    if libraries:
        add_rpath(app_binary, '@executable_path/../Frameworks')

    # Jim's icon (assets/PROVENANCE).
    shutil.copy2(ROOT / 'assets/icon.icns', contents / 'Resources/icon.icns')

    with (contents / 'Info.plist').open('wb') as f:
        # Its own identifier: macOS keys privacy permissions to the identifier
        # and signature, and a release sharing the development build's would
        # unsettle the permissions that build was given.
        plistlib.dump({'CFBundleIdentifier': 'dev.jim.coil.release', 'CFBundleName': 'Jim Coil',
            'CFBundleExecutable': 'jim-coil', 'CFBundleIconFile': 'icon', 'CFBundlePackageType': 'APPL',
            'CFBundleShortVersionString': version, 'CFBundleVersion': version,
            'LSMinimumSystemVersion': macos.MINIMUM,
            'NSHighResolutionCapable': True,
            'NSMicrophoneUsageDescription': 'Jim transcribes your speech into the focused terminal when you start dictation.', 'NSPrincipalClass': 'NSApplication'}, f)

    # The app, the service, their libraries and the code in Resources may reach only
    # into the bundle and macOS.
    for path in [app_binary, service_binary, holder_binary] + libraries:
        stray = dependencies(path)
        if stray:
            raise SystemExit(str(path) + ' still links ' + ', '.join(stray))
    for path in (contents / 'Resources').rglob('*'):
        if path.is_file() and not path.is_symlink() and code(path):
            stray = dependencies(path)
            if stray:
                raise SystemExit(str(path) + ' links ' + ', '.join(stray))

    # It has to open on every Mac it says it does, not only on ones like this.
    problems, _ = macos.check(APP)
    if problems:
        raise SystemExit('The release would not run on macOS ' + macos.MINIMUM + ':\n  ' + '\n  '.join(problems))

    # Only what this script changed is signed again; jimc keeps the signature it was
    # built with. The service shares the app's identity: macOS applies the app's privacy
    # permissions to what the service's shells do.
    identity = os.environ.get('JIM_RELEASE_SIGN_IDENTITY', '-')
    for path in libraries + widget_libraries:
        run('codesign', '--force', '--sign', identity, '--timestamp=none', str(path))
    run('codesign', '--force', '--sign', identity, '--timestamp=none',
        '--identifier', 'dev.jim.coil.release', str(service_binary))
    run('codesign', '--force', '--sign', identity, '--timestamp=none',
        '--identifier', 'dev.jim.coil.release.coalition', str(holder_binary))
    run('codesign', '--force', '--sign', identity, '--timestamp=none',
        '--identifier', 'dev.jim.coil.release', str(APP))
    run('codesign', '--verify', '--strict', '--deep', str(APP))

    # Modes are kept when the bundle is zipped, so the umask things were built
    # or signed under must not decide who on the Mac can run it.
    run('chmod', '-R', 'go+rX', str(APP))

    archive = DIST / ('JimCoil-' + version + '-macos-arm64.zip')
    if archive.exists():
        archive.unlink()
    run('ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', str(APP), str(archive))
    print(APP)
    print(archive)


if __name__ == '__main__':
    main()
