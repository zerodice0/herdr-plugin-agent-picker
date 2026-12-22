"""Keep one warmed picker and collector in a Herdr startup hook."""

import curses
import fcntl
import json
import locale
import os
import pty
import select
import shutil
import signal
import socket
import sys
import termios
import time
import traceback
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Optional

SOURCE_FILES = ("agent_picker.py", "picker_standby.py", "open.sh", "herdr-plugin.toml")
STOP_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
LOCK_FD_ENV = "HERDR_PICKER_STANDBY_LOCK_FD"
TERM_STATE_ENV = "HERDR_PICKER_STANDBY_TERM_STATE"
DEFAULT_TERM = "xterm-256color"


def source_stamp() -> tuple:
    stamp = []
    for path in SOURCE_FILES:
        try:
            info = os.stat(path)
            stamp.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        except FileNotFoundError:
            stamp.append(None)
    return tuple(stamp)


# Stamp before importing picker code or waiting to take over another hook's lock.
START_STAMP = source_stamp()

from agent_picker import (
    Collector, Source, Wakeup, finish, load_endpoints, load_list, run_dir,
    serve, start_machine_list, store_frame,
)


class StopStandby(BaseException):
    pass


def lock_file(directory: Path):
    inherited = os.environ.pop(LOCK_FD_ENV, None)
    if inherited is None:
        return (directory / "lock").open("ab")
    fd = int(inherited)
    os.set_inheritable(fd, False)
    return os.fdopen(fd, "ab")


def stop_other_checkout(directory: Path) -> bool:
    """Stop a standby that serves another checkout, such as the one an update replaced."""
    try:
        pid, root, _ = (directory / "ready").read_text(encoding="utf-8").splitlines()
        if root == os.getcwd() or int(pid) <= 0:
            return False
        os.kill(int(pid), signal.SIGTERM)
        return True
    except (OSError, ValueError):
        return False


def lock_standby(fd: int, directory: Path) -> bool:
    deadline = time.monotonic() + 10
    stopped = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            # Only the lock holder advertises itself, and not while it shows a popup.
            stopped = stopped or stop_other_checkout(directory)
            time.sleep(min(0.05, left))


def subscribe(path: str) -> Optional[socket.socket]:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(2)
        conn.connect(path)
        message = {"id": "picker-standby", "method": "events.subscribe",
                   "params": {"subscriptions": [{"type": "workspace.closed"}]}}
        conn.sendall(json.dumps(message).encode() + b"\n")
        with conn.makefile("rb", buffering=0) as stream:
            if json.loads(stream.readline()).get("result", {}).get("type") == "subscription_started":
                conn.setblocking(False)
                return conn
    except (OSError, ValueError):
        pass
    except BaseException:
        conn.close()
        raise
    conn.close()
    return None


def server_alive(conn: socket.socket) -> bool:
    try:
        return bool(conn.recv(4096))
    except BlockingIOError:
        return True
    except OSError:
        return False


class PopupWakeup(Wakeup):
    def __init__(self, server: socket.socket):
        self.server = server
        self.server_closed = False
        self.next_check = 0.0
        super().__init__()
        self.poll_size = True

    @property
    def stopping(self) -> bool:
        now = time.monotonic()
        if not self._stopping and not self.server_closed and now >= self.next_check:
            self.next_check = now + 0.2
            self.server_closed = not server_alive(self.server)
        return self._stopping or self.server_closed

    @stopping.setter
    def stopping(self, value: bool) -> None:
        self._stopping = value


def retire(slot: Path) -> None:
    # Once the slot name is gone, even a belated shell cannot recreate a FIFO with <>.
    retired = slot.with_name("retired-" + slot.name[5:])
    slot.rename(retired)
    shutil.rmtree(retired)


@contextmanager
def mailbox(directory: Path):
    token = os.urandom(8).hex()
    slot = directory / ("slot-" + token)
    ready = directory / "ready"
    pending = directory / "ready.tmp"
    with ExitStack() as stack:
        slot.mkdir(mode=0o700)
        stack.callback(retire, slot)
        pipes = []
        for name in ("request", "reply"):
            path = slot / name
            os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            pipes.append(fd)
        stack.callback(pending.unlink, missing_ok=True)
        stack.callback(ready.unlink, missing_ok=True)
        pending.write_text(f"{os.getpid()}\n{os.getcwd()}\n{token}\n", encoding="utf-8")
        pending.replace(ready)
        yield slot, pipes[0], pipes[1]


def sweep_mailboxes(directory: Path) -> None:
    for path in directory.iterdir():
        if path.name in ("ready", "ready.tmp"):
            path.unlink()
    for path in directory.iterdir():
        if path.name.startswith("slot-"):
            retire(path)
        elif path.name.startswith(("retired-", "reload-")):
            shutil.rmtree(path)


def claimant_alive(slot: Path) -> Optional[bool]:
    try:
        pid = int((slot / "claim").read_text(encoding="ascii"))
    except (FileNotFoundError, ValueError):
        return None
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@contextmanager
def terminal(token: str):
    try:
        # The shell uses fd 0 for its reply read; fd 6 still points to the popup.
        path = os.readlink(f"/proc/{token}/fd/6") if token.isdecimal() else token
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY) if path.startswith("/dev/") else None
    except OSError:
        fd = None
    if fd is None:
        yield None
        return
    try:
        yield fd if os.isatty(fd) else None
    finally:
        os.close(fd)


def dup_stdio(fd: int) -> None:
    for target in range(3):
        os.dup2(fd, target)


def start_pty_reader(master: int, slave: int, null: int, warmup: bool) -> int:
    if not warmup:
        # The collector now has threads; don't run Python in a forked child.
        python = sys.executable
        script = "import os\ntry:\n while os.read(0, 4096): pass\nexcept OSError: pass"
        actions = [(os.POSIX_SPAWN_DUP2, master, 0), (os.POSIX_SPAWN_DUP2, null, 1),
                   (os.POSIX_SPAWN_DUP2, null, 2)]
        return os.posix_spawn(python, [python, "-IS", "-c", script], os.environ,
                              file_actions=actions)
    pid = os.fork()
    if pid == 0:
        try:
            for sig in STOP_SIGNALS:
                signal.signal(sig, signal.SIG_DFL)
            os.close(slave)
            with suppress(OSError):
                while os.read(master, 4096):
                    pass
        finally:
            os._exit(0)
    return pid


@contextmanager
def drained_pty(null: int, *, warmup: bool = False):
    # endwin() can hold the GIL while Darwin drains the tty. Keep the reader
    # alive until close(slave) has also drained any remaining output.
    with ExitStack() as cleanup, ExitStack() as slave_cleanup:
        master, slave = pty.openpty()
        cleanup.callback(os.close, master)
        slave_cleanup.callback(os.close, slave)
        reader = start_pty_reader(master, slave, null, warmup)
        cleanup.callback(os.waitpid, reader, 0)
        try:
            dup_stdio(slave)
            yield
        finally:
            dup_stdio(null)


def warm_curses(null: int, requested: str, previous: Optional[str], rejected: set[str]):
    with drained_pty(null, warmup=True):
        for term in (requested, previous, DEFAULT_TERM):
            if term is None or term in rejected:
                continue
            try:
                curses.setupterm(term, fd=1)
            except curses.error:
                rejected.add(term)
                continue
            os.environ["TERM"] = term
            window = curses.initscr()
            curses.noecho()
            curses.cbreak()
            curses.def_prog_mode()
            curses.endwin()
            return window, term
        return None, None


def terminal_lost(fd: int) -> bool:
    try:
        os.get_terminal_size(fd)
        ready, _, _ = select.select((fd,), [], [], 0)
        if not ready:
            return False
        # Darwin may still report a size after the master has hung up.
        blocking = os.get_blocking(fd)
        try:
            if blocking:
                os.set_blocking(fd, False)
            return not os.read(fd, 1)
        finally:
            if blocking:
                os.set_blocking(fd, True)
    except BlockingIOError:
        return False
    except OSError:
        return True


def end_popup(window) -> None:
    with suppress(curses.error):
        curses.flushinp()
    with suppress(curses.error):
        window.keypad(False)
    with suppress(curses.error):
        curses.curs_set(1)
    with suppress(curses.error):
        curses.endwin()


class Standby:
    def __init__(self, directory: Path):
        self.directory = directory
        self.wakeup: Optional[PopupWakeup] = None
        self.stopped = False
        self.frame_pending = False
        self.next_frame = 0.0

    def on_signal(self, number, frame) -> None:
        if self.stopped:
            return
        self.stopped = True
        if self.wakeup is None:
            raise StopStandby
        self.wakeup.on_signal(number, frame)

    def wait_request(self, server: socket.socket, source: Source, slot: Path,
                     request: int) -> Optional[bytes]:
        collector = source.collector
        collector_fd = collector.fileno()
        watchers = (request, server, collector_fd)
        retry_at = None
        while True:
            now = time.monotonic()
            if retry_at is not None and now >= retry_at:
                if not claimant_alive(slot):
                    return None
                retry_at = None
            if self.frame_pending and now >= self.next_frame:
                store_frame(collector)
                self.frame_pending = False
                self.next_frame = now + 1
            deadline = self.next_frame if self.frame_pending else None
            if retry_at is not None:
                deadline = retry_at if deadline is None else min(deadline, retry_at)
            timeout = None if deadline is None else max(0, deadline - now)
            readable, _, _ = select.select(watchers, [], [], timeout)
            if server in readable and not server_alive(server):
                self.stopped = True
                return None
            if request in readable:
                lines = os.read(request, 4096).splitlines()
                for line in lines:
                    if line != b"retry":
                        return line
                alive = claimant_alive(slot)
                if alive is None:
                    retry_at = time.monotonic() + 0.2
                elif not alive:
                    return None
            if collector_fd in readable:
                collector.drain()
                self.frame_pending = True

    def popup(self, fd: int, null: int, window, source: Source, server: socket.socket,
              current: bool, process) -> bool:
        try:
            attributes = termios.tcgetattr(fd)
            cols, lines = os.get_terminal_size(fd)
        except (OSError, termios.error):
            return False
        wakeup = PopupWakeup(server)
        try:
            old_fd = signal.set_wakeup_fd(wakeup.writer, warn_on_full_buffer=False)
            self.wakeup = wakeup
            lost = False
            try:
                dup_stdio(fd)
                curses.reset_prog_mode()
                if lines and cols and (lines, cols) != window.getmaxyx():
                    curses.resizeterm(lines, cols)
                serve(window, current, wakeup, process, source)
                return True
            except (OSError, curses.error, termios.error):
                lost = terminal_lost(fd)
                if lost:
                    return False
                raise
            finally:
                try:
                    if lost or terminal_lost(fd):
                        # Reset curses for reuse without draining a disconnected terminal.
                        with drained_pty(null):
                            end_popup(window)
                    else:
                        end_popup(window)
                        with suppress(OSError, termios.error):
                            termios.tcsetattr(fd, termios.TCSANOW, attributes)
                finally:
                    dup_stdio(null)
                    signal.set_wakeup_fd(old_fd)
                    self.stopped = self.stopped or wakeup.server_closed
                    self.wakeup = None
        finally:
            wakeup.close()

    def run(self, server: socket.socket, null: int, window, term: Optional[str],
            rejected: set[str]) -> Optional[str]:
        source = Source()
        endpoints, source.error = load_endpoints(start_machine_list())
        source.collector = Collector(endpoints)
        try:
            source.collector.seed(load_list())
            source.collector.start()
            source.collector.pause()
            while not self.stopped:
                process = None
                served = False
                try:
                    with mailbox(self.directory) as (slot, request, reply):
                        line = self.wait_request(server, source, slot, request)
                        if line is None:
                            continue
                        fields = os.fsdecode(line).split()
                        if len(fields) != 3 or fields[2] not in ("all", "current"):
                            continue
                        token, requested, mode = fields
                        if requested != term and requested not in rejected:
                            return requested
                        if source_stamp() != START_STAMP:
                            return term or requested
                        if requested != term:
                            continue
                        (self.directory / "ready").unlink()
                        current = mode == "current"
                        with terminal(token) as fd:
                            if fd is not None:
                                process = start_machine_list()
                                served = self.popup(fd, null, window, source, server, current, process)
                        if served:
                            if source.attach is not None:
                                target, command = source.attach
                                result = f"attach\t{target}\t{command}\n"
                            else:
                                result = "done\n"
                            os.write(reply, os.fsencode(result))
                finally:
                    if process is not None and process.poll() is None:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                if served:
                    finish(source, source.size, current)
                    self.frame_pending = False
                    self.next_frame = time.monotonic() + 1
            return None
        finally:
            source.collector.close()


def run_locked(directory: Path, standby: Standby, lock_fd: int) -> int:
    server = subscribe(os.environ["HERDR_SOCKET_PATH"])
    if server is None:
        return 0
    with server, os.fdopen(os.dup(2), "w") as log, open(os.devnull, "rb+") as null:
        previous, rejected_terms = json.loads(os.environ.pop(TERM_STATE_ENV, "[null, []]"))
        rejected = set(rejected_terms)
        requested = os.environ.get("TERM") or DEFAULT_TERM
        os.environ.setdefault("ESCDELAY", "25")
        locale.setlocale(locale.LC_ALL, "")
        try:
            window, term = warm_curses(null.fileno(), requested, previous, rejected)
        except curses.error:
            return 0
        try:
            restart = standby.run(server, null.fileno(), window, term, rejected)
        except Exception:
            traceback.print_exc(file=log)
            return 1
        if restart is not None:
            os.dup2(log.fileno(), 2)
            os.set_inheritable(lock_fd, True)
            os.environ[LOCK_FD_ENV] = str(lock_fd)
            os.environ[TERM_STATE_ENV] = json.dumps([term, sorted(rejected)])
            os.environ["TERM"] = restart
            # An update can preserve source size and still be within the pyc timestamp's second.
            cache = directory / ("reload-" + os.urandom(8).hex())
            os.execv(sys.executable, [sys.executable, "-B", "-X", f"pycache_prefix={cache}",
                                      "-m", "picker_standby"])
    return 0


def main() -> int:
    path = run_dir()
    if path is None:
        return 0
    directory = Path(path)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    standby = Standby(directory)
    handlers = {sig: signal.signal(sig, standby.on_signal) for sig in STOP_SIGNALS}
    try:
        with lock_file(directory) as lock:
            if not lock_standby(lock.fileno(), directory):
                return 0
            try:
                sweep_mailboxes(directory)
                return run_locked(directory, standby, lock.fileno())
            finally:
                sweep_mailboxes(directory)
    except StopStandby:
        pass
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    sys.exit(main())
