"""Runs on a remote host, sent there over ssh by watch-sessions: prints the host's
keep-running sessions as one line of JSON, again whenever they change.

A session running Claude Code carries the name Claude gave its conversation. Claude Code
records each running process in ~/.claude/sessions/PID.json, and a session's Claude is the
one whose ancestors include that session's keep-running process.
"""
import json
import os
from pathlib import Path
import sys
import time

INTERVAL = 2

CONFIG = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
SESSIONS = Path(os.environ.get('KEEP_RUNNING_SESSION_DIR') or CONFIG / 'keep-running/sessions')
CLAUDE = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'sessions'


def stat(pid):
    """Fields of /proc/PID/stat after the command's name, or None once it is gone."""
    try:
        return Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()
    except OSError:
        return None


def command_line(pid):
    try:
        words = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    except OSError:
        return []
    return [w.decode(errors='replace') for w in words if w]


def working_directory(pid):
    try:
        path = os.readlink(f'/proc/{pid}/cwd')
    except OSError:
        return ''
    home = str(Path.home())
    return '~' + path[len(home):] if (path + '/').startswith(home + '/') else path


def records(directory):
    for path in directory.glob('*.json'):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue  # Gone, or caught half written: the next look has it.
        if isinstance(record, dict):
            yield record


def age(seconds):
    for size, unit in ((86400, 'd'), (3600, 'h'), (60, 'm')):
        if seconds >= size:
            return f'{int(seconds // size)}{unit}'
    return 'now'


def claudes(daemons):
    """The Claude Code record for each session's process in DAEMONS that runs one: the one
    nearest to it, since a Claude can start others."""
    found = {}
    for record in records(CLAUDE):
        pid = record.get('pid')
        fields = stat(pid) if isinstance(pid, int) else None
        # A record can outlive its process, and another can get its pid.
        if not fields or record.get('procStart') not in (None, fields[19]):
            continue
        depth = 0
        while fields and pid not in daemons and pid > 1:
            pid, depth = int(fields[1]), depth + 1
            fields = stat(pid)
        if pid in daemons and (pid not in found or depth < found[pid][0]):
            found[pid] = depth, record
    return {pid: record for pid, (_, record) in found.items()}


def child_of(daemon):
    try:
        children = Path(f'/proc/{daemon}/task/{daemon}/children').read_text().split()
    except OSError:
        return None
    return int(children[0]) if children else None


def sessions():
    running = [r for r in records(SESSIONS)
               if isinstance(r.get('pid'), int) and stat(r['pid'])
               and any('keep-running' in w for w in command_line(r['pid'])[:1])]
    claude = claudes({r['pid'] for r in running})
    result = []
    for r in sorted(running, key=lambda r: (r.get('created_at', 0), r['name'])):
        child = child_of(r['pid'])
        fields = stat(child) if child else None
        # What has the terminal: the shell itself, or the program it is running.
        front = command_line(int(fields[5])) if fields and int(fields[5]) > 0 else []
        c = claude.get(r['pid'])
        result.append({
            'name': r['name'],
            'program': os.path.basename((front or r.get('command') or ['?'])[0]).lstrip('-'),
            'directory': working_directory(child) if child else '',
            'age': age(time.time() - r.get('created_at', time.time())),
            'claude': bool(c),
            'title': (c or {}).get('name') or '',
            'status': (c or {}).get('status') or '',
        })
    return result


def main():
    last = None
    while True:
        line = json.dumps({'ok': True, 'sessions': sessions()})
        # An empty line when nothing changed: writing is how this learns that the
        # connection is gone and it should end.
        print(line if line != last else '', flush=True)
        if '--once' in sys.argv:
            return
        last = line
        time.sleep(INTERVAL)


try:
    main()
except BrokenPipeError:
    os._exit(0)
