import errno
import fcntl
import json
import os
import pty
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 4
DIRECT = b"DIRECT <-m> <agent_picker> <tui>"
FRAME = b"\x1b[2J\x1b[1;1H  cached \\ rows\r\x1b[0m"
ATTACH_TARGET = "me@far's host"
ATTACH_COMMAND = shlex.join(["ssh", "pane id", "work's session"])
FAKE_PICKER = '''\
import curses
import os
import select

LABEL = "PICK"

def run_dir():
    return os.path.join(os.environ["HERDR_PLUGIN_STATE_DIR"], "run",
                        os.environ["HERDR_SOCKET_PATH"].replace("/", "_"))

class Source:
    collector = error = size = attach = None

class Collector:
    def __init__(self, endpoints): self.reader, self.writer = os.pipe()
    def seed(self, agents): pass
    def start(self): pass
    def pause(self): pass
    def fileno(self): return self.reader
    def drain(self): os.read(self.reader, 4096)
    def close(self):
        os.close(self.reader)
        os.close(self.writer)
        with open("closed", "a") as stream:
            stream.write(str(os.getpid()) + "\\n")

class Wakeup:
    def __init__(self):
        self.reader, self.writer = os.pipe()
        os.set_blocking(self.writer, False)
        self.stopping = False
        self.poll_size = False
    def on_signal(self, number, frame): self.stopping = True
    def close(self):
        os.close(self.reader)
        os.close(self.writer)

def start_machine_list(): return None
def load_endpoints(process): return [], None
def load_list(): return {}
def store_frame(collector): pass

def finish(source, size, current):
    with open("saved", "a") as stream:
        stream.write(f"{size[0]}x{size[1]} {current}\\n")

def serve(window, current, wakeup, process, source):
    assert wakeup.poll_size
    source.size = lines, cols = window.getmaxyx()
    curses.curs_set(0)
    window.erase()
    window.clearok(True)
    window.addstr(0, 0, f"{LABEL} {lines}x{cols} {'current' if current else 'all'}")
    window.addstr(1, 0, f"TERM {os.environ['TERM']}")
    window.refresh()
    while not wakeup.stopping:
        ready, _, _ = select.select([0, wakeup.reader], [], [], 0.2)
        if 0 in ready:
            try:
                data = os.read(0, 4096)
            except OSError:
                return 0
            if b"!" in data:
                raise RuntimeError("popup failed")
            if b"r" in data:
                source.attach = __ATTACH__
                return 0
            if not data or b"q" in data:
                return 0
    return 0
'''.replace("__ATTACH__", repr((ATTACH_TARGET, ATTACH_COMMAND)))


class Popup:
    def __init__(self, command, root, env, size):
        self.master, slave = pty.openpty()
        self.output = bytearray()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
            attrs = termios.tcgetattr(slave)
            attrs[1] &= ~termios.OPOST
            termios.tcsetattr(slave, termios.TCSANOW, attrs)
            self.process = subprocess.Popen(command, cwd=root, env=env,
                                            stdin=slave, stdout=slave, stderr=slave)
        except BaseException:
            self.close_master()
            raise
        finally:
            os.close(slave)

    def read(self, *needles):
        deadline = time.monotonic() + TIMEOUT
        while not any(needle in self.output for needle in needles):
            ready, _, _ = select.select([self.master], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise AssertionError(f"timed out reading terminal: {bytes(self.output)!r}")
            try:
                data = os.read(self.master, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                data = b""  # Linux reports EIO when the last slave closes.
            if not data:
                if needles:
                    raise AssertionError(f"missing {needles!r}: {bytes(self.output)!r}")
                self.process.wait(timeout=TIMEOUT)
                break
            self.output.extend(data)
        return bytes(self.output)

    def close_master(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None

    def close(self):
        self.close_master()
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=TIMEOUT)


class StandbyTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix=".standby-", dir=ROOT)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        for filename in ("open.sh", "picker_standby.py", "herdr-plugin.toml"):
            shutil.copyfile(ROOT / filename, self.root / filename)
        (self.root / "agent_picker.py").write_text(FAKE_PICKER, encoding="utf-8")
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        python = fake_bin / "python3"
        python.write_text('''#!/bin/sh
if [ -t 6 ]; then printf 'LEAKED TTY '; fi
printf 'DIRECT'
for arg; do printf ' <%s>' "$arg"; done
printf '\\n'
''', encoding="utf-8")
        python.chmod(0o700)
        self.env = dict(os.environ, HERDR_PLUGIN_STATE_DIR=str(self.root / "state"),
                        HERDR_SOCKET_PATH="./socket/server", TERM="xterm",
                        PYTHONDONTWRITEBYTECODE="1", PATH=f"{fake_bin}:{os.environ['PATH']}")
        self.directory = self.root / "state" / "run" / "._socket_server"
        self.directory.mkdir(parents=True)
        self.ready = self.directory / "ready"

    def listen(self):
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.listener.close)
        self.listener.settimeout(TIMEOUT)
        (self.root / "socket").mkdir()
        # A short relative address also works in worktrees longer than sun_path.
        cwd = os.open(".", os.O_RDONLY)
        try:
            os.chdir(self.root)
            self.listener.bind(self.env["HERDR_SOCKET_PATH"])
        finally:
            os.fchdir(cwd)
            os.close(cwd)
        self.listener.listen()

    def accept(self):
        connection, _ = self.listener.accept()
        self.addCleanup(connection.close)
        connection.settimeout(TIMEOUT)
        with connection.makefile("rb") as stream:
            message = json.loads(stream.readline())
        self.assertEqual(message["method"], "events.subscribe")
        connection.sendall(b'{"result":{"type":"subscription_started"}}\n')
        return connection

    def launch_standby(self, root=None):
        process = subprocess.Popen([sys.executable, "-m", "picker_standby"], cwd=root or self.root,
                                   env=self.env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=TIMEOUT)

        self.addCleanup(cleanup)
        return process

    def open(self, *args, env=None, size=(24, 80), shell="/bin/sh"):
        popup = Popup([shell, "open.sh", *args], self.root, self.env if env is None else env, size)
        self.addCleanup(popup.close)
        return popup

    def wait_ready(self, pid, previous=None, root=None):
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            if self.ready.exists():
                try:
                    owner, advertised, slot = self.ready.read_text(encoding="utf-8").splitlines()
                except FileNotFoundError:
                    continue
                if owner == str(pid) and slot != previous:
                    self.assertEqual(advertised, str(root or self.root))
                    return slot
            time.sleep(0.01)
        self.fail(f"standby {pid} did not advertise a new slot")

    def running(self):
        self.listen()
        standby = self.launch_standby()
        connection = self.accept()
        return standby, connection, self.wait_ready(standby.pid)

    def assert_direct(self, popup, args=(), frame=b""):
        expected = frame + DIRECT + b"".join(f" <{arg}>".encode() for arg in args) + b"\n"
        self.assertEqual(popup.read(), expected)
        self.assertEqual(popup.process.returncode, 0)

    def assert_stopped(self, standby):
        self.assertEqual(standby.communicate(timeout=TIMEOUT), (b"", b""))
        self.assertEqual(standby.returncode, 0)
        self.assertEqual({file.name for file in self.directory.iterdir()}, {"lock"})
        self.assertIn(str(standby.pid), (self.root / "closed").read_text().splitlines())

    def test_frame_is_byte_exact_and_skipped_for_arguments(self):
        env = dict(self.env, HERDR_SOCKET_PATH="/a//b/")
        directory = self.directory.parent / "_a__b_"
        directory.mkdir()
        for shell in dict.fromkeys(sh for sh in ("/bin/sh", shutil.which("bash"), shutil.which("dash")) if sh):
            for frame in (FRAME, FRAME + b"\n"):
                with self.subTest(shell=shell, frame=frame):
                    (directory / "frame").write_bytes(frame)
                    self.assert_direct(self.open(env=env, shell=shell), frame=FRAME)
                    args = ("--project", "current")
                    self.assert_direct(self.open(*args, env=env, shell=shell), args)

    def test_missing_and_invalid_readiness_fall_back_once(self):
        args = ("--project", "current")
        self.assert_direct(self.open(*args, env=dict(self.env, HERDR_SOCKET_PATH="")), args)
        self.assert_direct(self.open(*args, env=dict(self.env, TERM="")), args)
        self.assert_direct(self.open(*args), args)
        for content in ("invalid\n", f"{os.getpid()}\nwrong-root\na\n",
                        f"not-a-pid\n{self.root}\na\n", f"{os.getpid()}\n{self.root}\ninvalid-token\n",
                        f"{os.getpid()}\n{self.root}\na\n"):
            with self.subTest(content=content):
                self.ready.write_text(content, encoding="utf-8")
                self.assert_direct(self.open(*args), args)
        argv = ("--project", "different value")
        self.assert_direct(self.open(*argv), argv)

    def test_stale_fifos_with_a_live_foreign_pid_never_block(self):
        self.ready.write_text(f"{os.getpid()}\n{self.root}\nabc\n", encoding="utf-8")
        slot = self.directory / "slot-abc"
        slot.mkdir()
        for name in ("request", "reply"):
            os.mkfifo(slot / name, 0o600)
        self.assert_direct(self.open())
        self.assert_direct(self.open())

    def test_remote_choice_attaches_from_the_popup_shell(self):
        ssh = self.root / "bin" / "ssh"
        ssh.write_text('''#!/bin/sh
for fd in 3 4 5 6; do
    if ( : <&"$fd" ) 2>/dev/null; then printf 'LEAKED FD %s\\n' "$fd"; fi
done
[ -t 0 ] || exit 99
printf 'SSH'
for arg; do printf ' <%s>' "$arg"; done
printf '\\n'
IFS= read -r line && [ "$line" = 'from the popup' ] || exit 98
exit 17
''', encoding="utf-8")
        ssh.chmod(0o700)
        standby, _, slot = self.running()
        connecting = (f"\x1b[2J\x1b[H Connecting to {ATTACH_TARGET}…"
                      "  Ctrl+B Q closes the agent view\n").encode()
        failure = (f"\n The agent view on {ATTACH_TARGET} ended (exit 17). Select that machine in the sidebar\n"
                   " to see its agents. Press Enter to close.").encode()
        for args in ((), ("--attach", ATTACH_TARGET, ATTACH_COMMAND)):
            with self.subTest(direct=bool(args)):
                popup = self.open(*args)
                if not args:
                    popup.read(b"PICK")
                    os.write(popup.master, b"r")
                popup.read(b"SSH <pane id> <work's session>\n")
                os.write(popup.master, b"from the popup\n")
                output = popup.read(failure)
                self.assertIn(connecting, output)
                self.assertNotIn(b"DIRECT", output)
                self.assertNotIn(b"LEAKED FD", output)
                self.assertIsNone(popup.process.poll())
                os.write(popup.master, b"\n")
                popup.read()
                self.assertEqual(popup.process.returncode, 17)
                if not args:
                    self.wait_ready(standby.pid, slot)

    def test_two_racing_shells_use_distinct_execution_paths(self):
        standby, _, generation = self.running()
        popups = [self.open(), self.open()]
        ready, _, _ = select.select([popup.master for popup in popups], [], [], TIMEOUT)
        self.assertTrue(ready)
        first = next(popup for popup in popups if popup.master in ready)
        second = next(popup for popup in popups if popup is not first)

        first_output = first.read(b"PICK 24x80 all", DIRECT)
        winner, loser = (second, first) if DIRECT in first_output else (first, second)
        self.assert_direct(loser)
        winner.read(b"PICK 24x80 all")
        os.write(winner.master, b"q")
        self.assertNotIn(DIRECT, winner.read())
        self.wait_ready(standby.pid, generation)

    def test_bash_retains_the_tty_while_reading_reply_on_stdin(self):
        bash = shutil.which("bash")
        if not sys.platform.startswith("linux") or bash is None:
            self.skipTest("requires bash and Linux procfs")
        standby, _, generation = self.running()
        standby.send_signal(signal.SIGSTOP)
        try:
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                pid, status = os.waitpid(standby.pid, os.WNOHANG | os.WUNTRACED)
                if pid:
                    self.assertTrue(os.WIFSTOPPED(status))
                    break
                time.sleep(0.01)
            else:
                self.fail("standby did not stop")
            popup = self.open(shell=bash)
            reply = str(self.directory / f"slot-{generation}" / "reply")
            stdin = Path(f"/proc/{popup.process.pid}/fd/0")
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                try:
                    if os.readlink(stdin) == reply:
                        break
                except FileNotFoundError:
                    pass
                time.sleep(0.01)
            else:
                self.fail("bash never read the reply from stdin")
        finally:
            standby.send_signal(signal.SIGCONT)
        popup.read(b"PICK 24x80 all")
        os.write(popup.master, b"q")
        self.assertNotIn(DIRECT, popup.read())

    def test_term_mismatch_falls_back_once_then_serves_with_new_term(self):
        standby, connection, generation = self.running()
        env = dict(self.env, TERM="xterm-256color")
        self.assert_direct(self.open(env=env))
        replacement = self.accept()
        self.wait_ready(standby.pid, generation)
        self.assertEqual(connection.recv(1), b"")
        popup = self.open(env=env)
        popup.read(b"TERM xterm-256color")
        os.write(popup.master, b"q")
        self.assertNotIn(DIRECT, popup.read())
        replacement.close()
        self.assert_stopped(standby)

    def test_unknown_term_does_not_stop_or_repeatedly_restart_standby(self):
        standby, _, generation = self.running()
        env = dict(self.env, TERM="standby-test-nonexistent-terminal")
        self.assert_direct(self.open(env=env))
        self.accept()
        generation = self.wait_ready(standby.pid, generation)
        self.assert_direct(self.open(env=env))
        self.wait_ready(standby.pid, generation)
        popup = self.open()
        popup.read(b"TERM xterm")
        os.write(popup.master, b"q")
        self.assertNotIn(DIRECT, popup.read())

    def test_kill_during_popup_falls_back_and_stale_slot_still_does_not_block(self):
        standby, _, _ = self.running()
        args = ("--project", "current")
        popup = self.open(*args)
        popup.read(b"PICK 24x80 current")
        standby.kill()
        standby.wait(timeout=TIMEOUT)
        output = popup.read()
        command = DIRECT + b" <--project> <current>"
        self.assertTrue(output.endswith((command + b"\n", command + b"\r\n")), output)
        self.assertEqual(output.count(DIRECT), 1)
        self.assert_direct(self.open())

    def test_closed_terminal_frees_standby_for_next_popup(self):
        standby, _, generation = self.running()
        popup = self.open()
        popup.read(b"PICK 24x80 all")
        popup.process.kill()
        popup.process.wait(timeout=TIMEOUT)
        popup.close_master()
        self.wait_ready(standby.pid, generation)
        next_popup = self.open()
        next_popup.read(b"PICK 24x80 all")
        os.write(next_popup.master, b"q")
        self.assertNotIn(DIRECT, next_popup.read())

    def test_consecutive_popups_resize_and_restore_the_terminal(self):
        standby, _, generation = self.running()
        for size, args, label in (((19, 65), (), b"PICK 19x65 all"),
                                  ((34, 92), ("--project", "current"), b"PICK 34x92 current")):
            popup = self.open(*args, size=size)
            popup.read(label)
            os.write(popup.master, b"q")
            output = popup.read()
            self.assertEqual(popup.process.returncode, 0)
            self.assertNotIn(DIRECT, output)
            self.assertIn(b"\x1b[?1049l", output)
            flags = termios.tcgetattr(popup.master)[3]
            self.assertEqual(flags & (termios.ECHO | termios.ICANON), termios.ECHO | termios.ICANON)
            generation = self.wait_ready(standby.pid, generation)
        self.assertEqual((self.root / "saved").read_text().splitlines(), ["19x65 False", "34x92 True"])

    def test_source_change_refuses_request_and_reexecs_in_place(self):
        standby, _, generation = self.running()
        (self.root / "agent_picker.py").write_text(FAKE_PICKER.replace('LABEL = "PICK"', 'LABEL = "WARM"'))
        self.assert_direct(self.open())
        self.accept()
        self.wait_ready(standby.pid, generation)
        popup = self.open()
        popup.read(b"WARM 24x80 all")
        os.write(popup.master, b"q")
        self.assertNotIn(DIRECT, popup.read())

    def test_waiting_hook_takes_over_the_same_lock(self):
        first, connection, generation = self.running()
        second = self.launch_standby()
        readable, _, _ = select.select([self.listener], [], [], 0.1)
        self.assertFalse(readable, "second hook subscribed before acquiring the lock")
        connection.close()
        first.wait(timeout=TIMEOUT)
        self.assertEqual(first.returncode, 0)
        replacement = self.accept()
        self.wait_ready(second.pid, generation)
        replacement.close()
        self.assert_stopped(second)

    def test_updated_checkout_replaces_the_old_standby_after_its_popup(self):
        old, _, _ = self.running()
        popup = self.open()
        popup.read(b"PICK")
        updated = self.root / "updated"
        updated.mkdir()
        for filename in ("open.sh", "picker_standby.py", "herdr-plugin.toml", "agent_picker.py"):
            shutil.copyfile(self.root / filename, updated / filename)
        (updated / "socket").symlink_to(self.root / "socket")
        new = self.launch_standby(updated)
        readable, _, _ = select.select([self.listener], [], [], 0.3)
        self.assertFalse(readable, "the open popup was taken over")
        self.assertIsNone(old.poll())
        os.write(popup.master, b"q")
        popup.read()
        self.assertEqual(popup.process.returncode, 0)
        self.accept()
        self.wait_ready(new.pid, root=updated)
        self.assertEqual(old.communicate(timeout=TIMEOUT), (b"", b""))
        self.assertEqual(old.returncode, 0)

    def test_server_eof_cleans_up_idle_and_active_standby(self):
        stale_cache = self.directory / "reload-stale"
        stale_cache.mkdir()
        standby, connection, _ = self.running()
        self.assertFalse(stale_cache.exists())
        (self.directory / "reload-active").mkdir()
        connection.close()
        self.assert_stopped(standby)
        standby = self.launch_standby()
        connection = self.accept()
        self.wait_ready(standby.pid)
        popup = self.open()
        popup.read(b"PICK 24x80 all")
        connection.close()
        self.assertNotIn(DIRECT, popup.read())
        self.assert_stopped(standby)

    def test_sigterm_restores_active_terminal_and_removes_mailbox(self):
        standby, _, _ = self.running()
        popup = self.open()
        popup.read(b"PICK 24x80 all")
        standby.send_signal(signal.SIGTERM)
        self.assertNotIn(DIRECT, popup.read())
        self.assert_stopped(standby)

    def test_popup_exception_releases_shell_and_logs_traceback(self):
        standby, _, _ = self.running()
        popup = self.open()
        popup.read(b"PICK 24x80 all")
        os.write(popup.master, b"!")
        self.assertEqual(popup.read().count(DIRECT), 1)
        stdout, stderr = standby.communicate(timeout=TIMEOUT)
        self.assertEqual(stdout, b"")
        self.assertIn(b"RuntimeError: popup failed", stderr)
        self.assertEqual(standby.returncode, 1)
        self.assert_direct(self.open())
