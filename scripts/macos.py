#!/usr/bin/env python3
"""The oldest macOS Jim runs on, and whether a built app keeps to it.

Every build script takes MINIMUM from here. Left unsaid, the linker takes the version of
the Mac doing the building, and the release then refuses to open on any older one.

Coil calls macOS by name, so no compiler reports an API newer than MINIMUM. `check` does:
clang says when the SDK's headers introduced each function, constant, class and method,
and a binary may name none introduced later, whether it imports the name or keeps it as a
string for sel_registerName, objc_getClass or dlsym. It cannot see the values passed to
an API: an enum constant that is newer than the function taking it goes unnoticed.

usage: scripts/macos.py            print MINIMUM
       scripts/macos.py APP        check every Mach-O file under APP
"""
from pathlib import Path
import re
import subprocess
import sys
import tempfile

# The version 0.1.7 asked for, and the oldest Jim has been used on. Ghostty's libraries
# would allow 13.0 and Coil's objects 11.0, but nobody has run Jim there.
MINIMUM = '26.5'

# APIs newer than MINIMUM that Jim asks for before using, each with where it asks.
GUARDED = {}

# Strings in Jim that happen to be the name of a newer API, each with what it is.
WORDS = {
    'finish': "a section of Ghostty's terminal snapshots",
}

FRAMEWORKS = ['Foundation', 'AppKit', 'ApplicationServices', 'QuartzCore', 'CoreGraphics', 'Metal',
              'CoreText', 'Carbon', 'AudioToolbox', 'AVFoundation', 'IOSurface', 'Security',
              'UniformTypeIdentifiers', 'CoreServices', 'Quartz', 'CoreVideo', 'UserNotifications']
HEADERS = ['IOKit/IOKitLib.h', 'dlfcn.h', 'errno.h', 'fcntl.h', 'libproc.h', 'locale.h', 'malloc/malloc.h',
           'mach/mach.h', 'mach/mach_time.h', 'mach/mach_vm.h', 'mach-o/dyld.h', 'mach-o/getsect.h',
           'math.h', 'netdb.h', 'objc/message.h', 'objc/runtime.h', 'os/lock.h', 'os/log.h', 'os/signpost.h',
           'poll.h', 'pthread.h', 'pwd.h', 'search.h', 'setjmp.h', 'signal.h', 'spawn.h', 'stdio.h', 'stdlib.h',
           'string.h', 'sys/event.h', 'sys/ioctl.h', 'sys/mman.h', 'sys/socket.h', 'sys/stat.h', 'sys/sysctl.h',
           'sys/uio.h', 'sys/un.h', 'sys/wait.h', 'termios.h', 'time.h', 'unistd.h', 'util.h', 'wchar.h',
           'xlocale.h', 'libkern/OSCacheControl.h', 'CommonCrypto/CommonCrypto.h', 'execinfo.h']

NODE = re.compile(r'^((?:[| ] )*)[|`]-(\w+) (.*)$')
INTRODUCED = re.compile(r'> (?:Inherited )?(?:Implicit )?macos (\d+(?:\.\d+)*) ')


def version(text):
    return tuple(int(part) for part in text.split('.'))


def mach_o(path):
    with open(path, 'rb') as f:
        return f.read(4) == b'\xcf\xfa\xed\xfe'


def binaries(app):
    return [p for p in sorted(Path(app).rglob('*')) if p.is_file() and not p.is_symlink() and mach_o(p)]


def minimum_of(binary):
    """The oldest macOS BINARY says it runs on."""
    lines = subprocess.check_output(['otool', '-l', str(binary)], text=True).splitlines()
    for i, line in enumerate(lines):
        if line.strip() == 'cmd LC_BUILD_VERSION':
            for follow in lines[i:i + 6]:
                if follow.strip().startswith('minos'):
                    return follow.split()[1]
    raise SystemExit('No LC_BUILD_VERSION in ' + str(binary))


def declared(kind, rest):
    """The names a declaration gives a program to use, from its line of clang's dump."""
    # What precedes the name: an address, source ranges and where the name stands.
    rest = re.sub(r"'.*$", '', rest)
    words = re.sub(r'<[^>]*>', ' ', rest).split()
    if kind == 'ObjCMethodDecl':
        for sign in ('-', '+'):
            if sign in words:
                return words[words.index(sign) + 1:][:1]
        return []
    if kind in ('FunctionDecl', 'VarDecl', 'ObjCPropertyDecl'):
        words = [w for w in words if re.fullmatch(r'[A-Za-z_]\w*', w)
                 and w not in ('implicit', 'used', 'referenced', 'extern', 'static', 'inline', 'invalid', 'prev', 'parent')]
        if not words:
            return []
        name = words[0]
        if kind == 'ObjCPropertyDecl':
            return [name, 'set' + name[0].upper() + name[1:] + ':']
        return [name]
    if kind in ('ObjCInterfaceDecl', 'ObjCProtocolDecl', 'ObjCCategoryDecl'):
        words = [w for w in words if re.fullmatch(r'[A-Za-z_]\w*', w) and w not in ('implicit', 'prev')]
        return words[:1]
    return []


CONTAINERS = ('ObjCInterfaceDecl', 'ObjCProtocolDecl', 'ObjCCategoryDecl')
KINDS = CONTAINERS + ('ObjCMethodDecl', 'FunctionDecl', 'VarDecl', 'ObjCPropertyDecl')


def introductions():
    """Each name the SDK's headers declare, with the earliest macOS any declaration of it
    came with: () when one gives none. Classes are in one table, the rest in another,
    since a class and a method may share a name."""
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / 'sdk.m'
        lines = ['#import <%s/%s.h>' % (f, f) for f in FRAMEWORKS]
        lines += ['#if __has_include(<%s>)\n#include <%s>\n#endif' % (h, h) for h in HEADERS]
        source.write_text('\n'.join(lines) + '\n')
        sdk = subprocess.check_output(['xcrun', '--sdk', 'macosx', '--show-sdk-path'], text=True).strip()
        dump = subprocess.run(['/usr/bin/clang', '-x', 'objective-c', '-fsyntax-only', '-Xclang', '-ast-dump',
                               '-fno-color-diagnostics', '-isysroot', sdk, str(source)],
                              check=True, capture_output=True, text=True).stdout
    classes, names = {}, {}
    # The declarations enclosing the current line: [depth, kind, names, version].
    open_nodes = []

    def close(node):
        depth, kind, given, since = node
        if kind in ('ObjCMethodDecl', 'ObjCPropertyDecl') and open_nodes and open_nodes[-1][1] in CONTAINERS:
            since = max(since, open_nodes[-1][3])
        table = classes if kind == 'ObjCInterfaceDecl' else names
        if kind in ('ObjCProtocolDecl', 'ObjCCategoryDecl'):
            return
        for name in given:
            table[name] = min(table.get(name, since), since)

    for line in dump.splitlines():
        match = NODE.match(line)
        if not match:
            continue
        depth, kind, rest = len(match.group(1)), match.group(2), match.group(3)
        while open_nodes and open_nodes[-1][0] >= depth:
            close(open_nodes.pop())
        if kind == 'AvailabilityAttr' and open_nodes and open_nodes[-1][0] == depth - 2:
            since = INTRODUCED.search(rest)
            if since:
                open_nodes[-1][3] = max(open_nodes[-1][3], version(since.group(1)))
        elif kind in KINDS:
            open_nodes.append([depth, kind, declared(kind, rest), ()])
    while open_nodes:
        close(open_nodes.pop())
    return classes, names


def used(binary):
    """The names BINARY imports, and the strings in it that could name an API."""
    imports = set()
    for line in subprocess.check_output(['nm', '-u', str(binary)], text=True).splitlines():
        name = line.strip()
        if name.startswith('_'):
            imports.add(name[1:].split('$DARWIN')[0].split('$INODE')[0])
    data = binary.read_bytes()
    strings = {s.decode() for s in re.findall(rb'(?<=\0)[A-Za-z_][\w:]{2,}(?=\0)', data)}
    # A section's first string follows whatever the section before it ends with.
    for line in subprocess.check_output(['otool', '-l', str(binary)], text=True).splitlines():
        if line.strip().startswith('offset '):
            first = re.compile(rb'[A-Za-z_][\w:]{2,}(?=\0)').match(data, int(line.split()[1]))
            if first:
                strings.add(first.group().decode())
    return imports, strings


def check(app, minimum=MINIMUM):
    """What in APP a Mac on MINIMUM could not run, as lines to show; and the newest API used."""
    limit, problems, newest = version(minimum), [], ((), '')
    classes, names = introductions()
    # Known ones, so that a change in clang's dump cannot turn the check into one that
    # finds nothing.
    for table, name in [(classes, 'NSWindow'), (names, 'superview'), (names, 'CGColorCreateSRGB'), (names, 'pthread_create')]:
        if name not in table:
            raise SystemExit('scripts/macos.py no longer reads the SDK headers: no ' + name)
    if names['CGColorCreateSRGB'] != (10, 15):
        raise SystemExit('scripts/macos.py no longer reads API versions from the SDK headers')
    for binary in binaries(app):
        where = str(binary.relative_to(app))
        wants = minimum_of(binary)
        if version(wants) > limit:
            problems.append(where + ' needs macOS ' + wants)
        imports, strings = used(binary)
        for name in sorted(imports | (strings - WORDS.keys())):
            plain = name.removeprefix('OBJC_CLASS_$_').removeprefix('OBJC_METACLASS_$_')
            table = classes if plain != name or plain in classes else names
            since = table.get(plain, ())
            if since > limit and plain not in GUARDED:
                problems.append('%s uses %s, new in macOS %s' % (where, plain, '.'.join(map(str, since))))
            newest = max(newest, (since, plain))
    return problems, newest


def main():
    if len(sys.argv) == 1:
        print(MINIMUM)
        return
    problems, newest = check(sys.argv[1])
    if problems:
        raise SystemExit('Not for macOS ' + MINIMUM + ':\n  ' + '\n  '.join(problems))
    print('Runs on macOS %s; the newest API named is %s, from %s'
          % (MINIMUM, newest[1], '.'.join(map(str, newest[0]))))


if __name__ == '__main__':
    main()
