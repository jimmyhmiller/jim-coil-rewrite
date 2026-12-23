#!/usr/bin/env python3
"""The scripts behind remote terminals and the session list, with a stand-in for ssh."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import tempfile
import termios
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
JIM_REMOTE = ROOT / 'shell-integration/zsh/jim-remote'
WATCH = ROOT / 'shell-integration/remote/watch-sessions'

# Each attachment does what the next line of $PLAN says, and logs what it was asked. The
# terminfo queries the ssh function makes first are not attachments.
FAKE_SSH = r'''#!/bin/bash
case "$*" in *"keep-running connect"*|*"python3 -u -"*) ;; *) exit 0 ;; esac
printf '%s\n' "$*" >> "$PLAN.asked"
n=$(wc -l < "$PLAN.asked")
prev=
for a in "$@"; do [ "$prev" = -E ] && log=$a; prev=$a; done
eval "$(sed -n "$((n))p" "$PLAN")"
exit 0
'''


class Scripted(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='jim-remote-', dir='/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        (self.dir / 'ssh').write_text(FAKE_SSH)
        (self.dir / 'ssh').chmod(0o755)
        self.plan = self.dir / 'plan'
        self.env = {'HOME': self.tmp.name, 'PATH': f'{self.tmp.name}:/usr/bin:/bin:/usr/sbin:/sbin',
                    'TERM': 'xterm-256color', 'TMPDIR': self.tmp.name, 'PLAN': str(self.plan)}

    def asked(self):
        path = Path(f'{self.plan}.asked')
        return path.read_text().splitlines() if path.exists() else []


class RemoteTerminalTest(Scripted):
    def run_remote(self, *plan, args=('host', "it's", 'Documents/Two words')):
        self.plan.write_text('\n'.join(plan) + '\n')
        pid, self.fd = pty.fork()
        if pid == 0:
            os.execve('/bin/zsh', ['/bin/zsh', '-f', str(JIM_REMOTE), *args], self.env)
        self.pid = pid
        self.addCleanup(self.end)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 300, 0, 0))

    def end(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.close(self.fd)
        os.waitpid(self.pid, 0)

    def until(self, marker, seconds=8):
        seen = b''
        deadline = time.monotonic() + seconds
        while marker not in seen and time.monotonic() < deadline:
            if select.select([self.fd], [], [], .1)[0]:
                seen += os.read(self.fd, 65536)
        self.assertIn(marker, seen)
        return seen

    def quiet(self, seconds):
        """Nothing more is asked of ssh for SECONDS."""
        before = len(self.asked())
        time.sleep(seconds)
        self.assertEqual(len(self.asked()), before)

    def test_a_dropped_connection_is_made_again_by_itself(self):
        self.run_remote('echo one; echo "Broken pipe" > "$log"; exit 255', 'echo two; sleep 30')
        seen = self.until(b'two')
        self.assertIn(b'lost host (Broken pipe); reconnecting', seen)
        # The lost program's mouse and paste modes would garble the wait's keys.
        self.assertIn(b'\x1b[?1003l', seen)

    def test_the_session_is_named_exactly_and_started_in_the_same_place(self):
        self.run_remote('echo one; sleep 30')
        self.until(b'one')
        remote = self.asked()[0].split(' host ', 1)[1]
        # What the host's shell makes of it.
        said = subprocess.run(['/bin/sh', '-c', 'cd() { echo "cd:$1"; }; '
                               + remote.replace('exec keep-running', 'printf "[%s]"')],
                              capture_output=True, text=True, env=self.env).stdout
        self.assertEqual(said, f"cd:{self.tmp.name}/Documents/Two words\n[connect][it's]")

    def test_keys_typed_while_disconnected_are_dropped(self):
        self.run_remote('exit 255', 'echo two; IFS= read -r x; echo "got:$x:"; sleep 30')
        self.until(b'reconnecting')
        os.write(self.fd, b'rm -rf something')
        self.until(b'two')
        os.write(self.fd, b'ls\r')
        self.until(b'got:ls:')

    def test_return_reconnects_at_once_and_control_c_does_not_quit(self):
        self.run_remote(*['exit 255'] * 3, 'echo four; sleep 30')
        for _ in range(3):
            self.until(b'reconnecting')
            time.sleep(.2)
            os.write(self.fd, b'\x03\r')
        self.until(b'four', 2)

    def test_an_ended_or_taken_session_waits_to_be_asked(self):
        self.run_remote('exit 0', 'exit 3', 'echo three; sleep 30')
        self.until(b'ended. Press Return')
        self.quiet(1.5)
        os.write(self.fd, b'\r')
        self.until(b'open in another terminal')
        self.quiet(1.5)
        os.write(self.fd, b'\r')
        self.until(b'three')

    def test_a_refused_key_is_not_offered_over_and_over(self):
        self.run_remote('echo "me@host: Permission denied (publickey)." > "$log"; exit 255')
        self.until(b'refused the connection: me@host: Permission denied')
        self.quiet(3)

    def test_an_old_keep_running_is_named_as_the_problem(self):
        # 2 is an old one refusing the command, 127 a host without any.
        self.run_remote('exit 2', 'exit 127')
        self.until(b'needs a newer keep-running')
        os.write(self.fd, b'\r')
        self.until(b'needs a newer keep-running')

    def test_a_hangup_ends_it_and_its_log(self):
        self.run_remote('exit 0')
        self.until(b'ended. Press Return')
        os.kill(self.pid, signal.SIGHUP)
        for _ in range(40):
            if not list(self.dir.glob('jim-remote*')):
                return
            time.sleep(.05)
        self.fail('its log is still there')


class WatchSessionsTest(Scripted):
    def watch(self, *plan, owner=None):
        self.plan.write_text('\n'.join(plan) + '\n')
        self.feed = self.dir / 'feed.json'
        self.process = subprocess.Popen(['/bin/sh', str(WATCH), 'host', str(self.feed),
                                         str(owner or os.getpid())],
                                        env=self.env, start_new_session=True)
        self.addCleanup(self.stop)

    def stop(self):
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self.process.wait(5)

    def feed_says(self, expected, seconds=6):
        deadline = time.monotonic() + seconds
        said = None
        while time.monotonic() < deadline:
            if self.feed.exists():
                said = json.loads(self.feed.read_text())
                if said == expected:
                    return
            time.sleep(.05)
        self.assertEqual(said, expected)

    def test_the_feed_is_only_written_on_a_change(self):
        self.watch('''echo '{"ok":true}'; sleep 1; echo; echo; sleep 30''')
        self.feed_says({'ok': True})
        written = self.feed.stat().st_mtime_ns
        time.sleep(1.5)
        self.assertEqual(self.feed.stat().st_mtime_ns, written)

    def test_a_lost_host_is_said_and_tried_again(self):
        self.watch('''echo 'no "route" \\here' >&2; exit 255''', '''echo '{"ok":true}'; sleep 30''')
        self.feed_says({'ok': False, 'error': 'no route here'})
        self.feed_says({'ok': True})

    def test_it_ends_with_its_owner(self):
        owner = subprocess.Popen(['sleep', '1'])
        self.watch('sleep 30', owner=owner.pid)
        owner.wait()
        self.process.wait(8)


if __name__ == '__main__':
    unittest.main()
