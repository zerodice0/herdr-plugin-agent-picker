#!/usr/bin/env python3
"""Herdr popup picker that lists agents in attention and state-change order."""

import curses
import json
import os
import re
import select
import signal
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Tuple

if TYPE_CHECKING:  # imported where used, so they do not delay the first frame
    import socket
    import subprocess

STATUS_ORDER = ("blocked", "done", "working", "idle")
FILTER_KEYS = {"b": "blocked", "w": "working", "i": "idle", "d": "done", "e": "ready"}
# Filter values that match more than one agent status; any other value matches only itself.
STATUS_FILTERS = {"ready": ("done", "idle")}
SORT_MODES = ("status", "recent")
SORT_LABELS = {"status": "attention", "recent": "recent"}
STATUS_ICONS = {"blocked": "!", "done": "✓", "working": "●", "idle": "○"}
ENTER_KEYS = ("\n", "\r", curses.KEY_ENTER)

# Korean 2-set layout jamo for the navigation keys, so the picker works while
# the input method is in Hangul mode.
HANGUL_KEYS = {
    "ㅓ": "j", "ㅏ": "k", "ㅠ": "b", "ㅈ": "w", "ㅑ": "i", "ㅇ": "d", "ㄷ": "e",
    "ㅁ": "a", "ㄴ": "s", "ㄱ": "r", "ㅂ": "q", "ㅎ": "g", "ㅡ": "m", "ㅔ": "p", "ㅌ": "x",
}

VIEW_FILE = "view.json"
USAGE_FILE = "usage.json"

LOCAL_REFRESH_SECONDS = 1.0
LOCAL_MIN_REFRESH_SECONDS = 0.05
LOCAL_SUBSCRIBE_RETRY_SECONDS = 5.0
RELAY_REFRESH_SECONDS = 1.0
RELAY_RETRY_SECONDS = 15.0
REMOTE_REFRESH_SECONDS = 5.0
FAILED_REFRESH_SECONDS = 15.0
LOCAL_TIMEOUT_SECONDS = 5.0
REMOTE_TIMEOUT_SECONDS = 15.0
LOCAL_EVENTS = (
    "pane.agent_detected", "pane.closed", "pane.exited", "pane.created",
    "tab.renamed", "workspace.renamed",
)

RELAY_PREFIX = b"\x1eherdr-picker: "
RELAY_SOURCE = r"""
import json
import os
import socket
import sys

path = os.environ.get("HERDR_SOCKET_PATH") or os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "herdr", "herdr.sock"
)
keys = ("workspaces", "tabs", "agents", "focused_workspace_id")
previous = None
for line in sys.stdin.buffer:
    request = json.loads(line)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(path)
            conn.sendall(line)
            with conn.makefile("rb") as replies:
                response = json.loads(replies.readline())
        if request["method"] == "session.snapshot" and "result" in response:
            source = response["result"]["snapshot"]
            snapshot = {key: source[key] for key in keys if key in source}
            if snapshot == previous:
                response = {"unchanged": True}
            else:
                previous = snapshot
                response = {"result": {"snapshot": snapshot}}
    except (OSError, ValueError, KeyError, TypeError) as error:
        response = {"relay_error": str(error)}
    response["id"] = request["id"]
    print("\x1eherdr-picker: " + json.dumps(response, separators=(",", ":")), flush=True)
"""


@dataclass(frozen=True)
class Endpoint:
    index: int
    label: str
    machine_id: Optional[str] = None
    target: str = ""
    session: str = ""

    @property
    def remote(self) -> bool:
        return self.machine_id is not None

    @property
    def key(self) -> str:
        """Stable machine filter value: the saved machine id, or ``local``."""
        return self.machine_id or "local"


@dataclass(frozen=True)
class Agent:
    endpoint: Endpoint
    pane_id: str
    status: str
    seq: int
    name: str
    workspace: str
    tab: str
    recap: str
    title: str
    cwd: str
    project: str
    _haystack: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_haystack", " ".join(
            (self.name, self.endpoint.label, self.workspace, self.tab,
             self.recap, self.title, self.cwd, self.project, self.status)
        ).lower())

    @property
    def key(self) -> Tuple[int, str]:
        return (self.endpoint.index, self.pane_id)

    def haystack(self) -> str:
        return self._haystack


def project_of(workspace: dict, fallback: str) -> str:
    """Name the project a workspace belongs to.

    Git workspaces use the repository name, so linked worktrees and the same
    repository on other machines group together; others use the workspace label.
    """
    repo_name = (workspace.get("worktree") or {}).get("repo_name")
    return repo_name or workspace.get("label") or fallback


def agents_from_snapshot(snapshot: dict, endpoint: Endpoint) -> List[Agent]:
    def nfc(value: str) -> str:
        return unicodedata.normalize("NFC", value)

    workspaces = {item.get("workspace_id"): item for item in snapshot.get("workspaces") or []}
    tabs = {
        item.get("tab_id"): item.get("label") or item.get("tab_id") or ""
        for item in snapshot.get("tabs") or []
    }
    agents = []
    for item in snapshot.get("agents") or []:
        pane_id = item.get("pane_id")
        if not pane_id:
            continue
        tokens = item.get("tokens") or {}
        workspace_id = item.get("workspace_id") or pane_id.split(":", 1)[0]
        workspace = workspaces.get(workspace_id) or {}
        agents.append(Agent(
            endpoint=endpoint,
            pane_id=nfc(pane_id),
            status=nfc(item.get("agent_status") or "unknown"),
            seq=int(item.get("state_change_seq") or 0),
            name=nfc(item.get("display_agent") or item.get("name") or item.get("agent") or pane_id),
            workspace=nfc(workspace.get("label") or workspace_id),
            tab=nfc(tabs.get(item.get("tab_id"), item.get("tab_id") or "")),
            recap=nfc(str(tokens.get("recap") or "")),
            title=nfc(item.get("terminal_title_stripped") or item.get("terminal_title") or ""),
            cwd=nfc(item.get("cwd") or ""),
            project=nfc(project_of(workspace, workspace_id)),
        ))
    return agents


def status_rank(status: str) -> int:
    try:
        return STATUS_ORDER.index(status)
    except ValueError:
        return len(STATUS_ORDER)


def sort_agents(agents: Sequence[Agent], mode: str) -> List[Agent]:
    """Order agents for display.

    ``state_change_seq`` is a per-server counter, so agents on different
    machines are never compared by it: within the same status group the local
    machine comes first, then saved machines in ``herdr machine list`` order.
    """
    if mode == "recent":
        return sorted(agents, key=lambda a: (a.endpoint.index, -a.seq, a.pane_id))
    return sorted(agents, key=lambda a: (status_rank(a.status), a.endpoint.index, a.seq, a.pane_id))


def filter_agents(agents: Sequence[Agent], status: Optional[str], query: str,
                  machine: Optional[str] = None, project: Optional[str] = None) -> List[Agent]:
    """Keep agents matching every active filter.

    ``machine`` is an ``Endpoint.key`` and ``project`` an ``Agent.project``.
    """
    statuses = STATUS_FILTERS.get(status, (status,))
    words = query.lower().split()
    return [
        agent for agent in agents
        if (status is None or agent.status in statuses)
        and (machine is None or agent.endpoint.key == machine)
        and (project is None or agent.project == project)
        and all(word in agent.haystack() for word in words)
    ]


@dataclass
class View:
    """The picker view remembered between popups (the search query is not)."""
    sort: str = "status"
    status: Optional[str] = None
    machine: Optional[str] = None
    project: Optional[str] = None


def read_state(state_dir: Optional[str], name: str) -> dict:
    if not state_dir:
        return {}
    try:
        with open(os.path.join(state_dir, name), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(state_dir: Optional[str], name: str, data: dict) -> None:
    """Replace a state file atomically; failures never block the picker."""
    if not state_dir:
        return
    from tempfile import NamedTemporaryFile

    temp = None
    try:
        os.makedirs(state_dir, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_dir, delete=False) as handle:
            temp = handle.name
            json.dump(data, handle)  # Also preserve lone surrogates from Herdr labels.
        os.replace(temp, os.path.join(state_dir, name))
        temp = None
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass


def load_view(state_dir: Optional[str]) -> View:
    data = read_state(state_dir, VIEW_FILE)
    view = View()
    if data.get("sort") in SORT_MODES:
        view.sort = data["sort"]
    if data.get("status") in FILTER_KEYS.values():
        view.status = data["status"]
    for name in ("machine", "project"):
        value = data.get(name)
        if isinstance(value, str) and value:
            setattr(view, name, value)
    return view


def save_view(state_dir: Optional[str], view: View) -> None:
    write_state(state_dir, VIEW_FILE, {
        "version": 1, "sort": view.sort, "status": view.status,
        "machine": view.machine, "project": view.project,
    })


def load_usage(state_dir: Optional[str]) -> Dict[str, Tuple[int, float]]:
    """Return ``{project: (focus count, last focus time)}`` from ``usage.json``."""
    projects = read_state(state_dir, USAGE_FILE).get("projects")
    usage = {}
    if isinstance(projects, dict):
        for name, entry in projects.items():
            if not isinstance(entry, dict):
                continue
            count, last = entry.get("count"), entry.get("last")
            if isinstance(count, int) and isinstance(last, (int, float)):
                usage[name] = (count, float(last))
    return usage


def record_usage(state_dir: Optional[str], project: str) -> None:
    if not state_dir:
        return
    usage = load_usage(state_dir)
    count = usage.get(project, (0, 0.0))[0]
    usage[project] = (count + 1, time.time())
    write_state(state_dir, USAGE_FILE, {"version": 1, "projects": {
        name: {"count": count, "last": last} for name, (count, last) in usage.items()
    }})


@dataclass(frozen=True)
class ProjectRow:
    name: Optional[str]  # None is the "All projects" row
    agents: int
    blocked: int
    done: int
    machines: Tuple[str, ...]

    @property
    def label(self) -> str:
        return "All projects" if self.name is None else self.name

    def summary(self) -> str:
        parts = ["%d agent%s" % (self.agents, "" if self.agents == 1 else "s")]
        if self.blocked:
            parts.append("%d blocked" % self.blocked)
        if self.done:
            parts.append("%d done" % self.done)
        if self.machines:
            parts.append(", ".join(self.machines))
        return " · ".join(parts)


def project_row(name: Optional[str], agents: Sequence[Agent]) -> ProjectRow:
    endpoints = sorted({agent.endpoint for agent in agents}, key=lambda endpoint: endpoint.index)
    return ProjectRow(
        name, len(agents),
        sum(agent.status == "blocked" for agent in agents),
        sum(agent.status == "done" for agent in agents),
        tuple(endpoint.label for endpoint in endpoints),
    )


def project_rows(agents: Sequence[Agent], usage: Dict[str, Tuple[int, float]],
                 keep: Optional[str] = None) -> List[ProjectRow]:
    """List projects across every machine, most used in the picker first.

    The first row is "All projects"; ``keep`` (the active project filter) stays
    listed even when none of its agents are running.
    """
    groups: Dict[str, List[Agent]] = {}
    for agent in agents:
        groups.setdefault(agent.project, []).append(agent)
    if keep is not None:
        groups.setdefault(keep, [])

    def order(name: str) -> Tuple[int, float, str]:
        count, last = usage.get(name, (0, 0.0))
        return (-count, -last, name)

    return [project_row(None, agents)] + [project_row(name, groups[name]) for name in sorted(groups, key=order)]


UNSAFE_CELLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


@lru_cache(maxsize=1024)
def cell_width(char: str) -> int:
    code = ord(char)
    if code < 0xa0 or 0xd800 <= code <= 0xdfff:
        return 1
    if 0x1160 <= code <= 0x11ff or 0xd7b0 <= code <= 0xd7ff:
        return 0
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def text_width(text: str) -> int:
    return len(text) if text.isascii() else sum(map(cell_width, text))


@lru_cache(maxsize=4096)
def fit(text: str, width: int) -> str:
    """Sanitize, truncate and pad text to a fixed number of terminal cells."""
    if width <= 0:
        return ""
    ascii_text = text.isascii()
    if not (ascii_text and text.isprintable()):
        text = UNSAFE_CELLS.sub(" ", text)
    if ascii_text:
        return text.ljust(width) if len(text) <= width else text[:width - 1] + "…"
    size = text_width(text)
    if size <= width:
        return text + " " * (width - size)
    used = 0
    end = 0
    for char in text:
        w = cell_width(char)
        if used + w >= width:
            break
        end += 1
        used += w
    return text[:end] + "…" + " " * (width - 1 - used)


def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or "herdr"


def machine_args(endpoint: Endpoint) -> List[str]:
    return ["--machine", endpoint.machine_id] if endpoint.machine_id else []


def cli_error(stderr: bytes, fallback: str) -> str:
    """Reduce a Herdr CLI failure to its message, without the machine prefix."""
    lines = stderr.decode("utf-8", "replace").strip().splitlines()
    if not lines:
        return fallback
    message = lines[-1]
    wrapped = re.search(r'error: "(.*)" \}$', message)
    if wrapped:
        message = wrapped.group(1)
    message = re.sub(r"^Error:\s*", "", message)
    return re.sub(r"^machine '[^']*'( \(session [^)]*\))?: ", "", message)


def _spawn(argv: List[str], *, relay: bool = False) -> "subprocess.Popen":
    import subprocess

    return subprocess.Popen(
        argv, stdin=subprocess.PIPE if relay else subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if relay else subprocess.PIPE, start_new_session=True,
        bufsize=0 if relay else -1,
    )


def _kill_group(process: "subprocess.Popen") -> None:
    # The process itself may already have exited while a grandchild holds a pipe.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # macOS reports EPERM for a group that only holds a zombie


def _cli_output(process: "subprocess.Popen", timeout: float, failure: str = "") -> bytes:
    from subprocess import TimeoutExpired

    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except TimeoutExpired:
        _kill_group(process)
        process.communicate()
        raise RuntimeError("timed out") from None
    if process.returncode:
        raise RuntimeError(cli_error(stderr, failure or "exit %d" % process.returncode))
    return stdout


def _request_bytes(request_id: str, method: str, params: dict) -> bytes:
    return json.dumps({"id": request_id, "method": method, "params": params}).encode() + b"\n"


def _api_error(response: dict, fallback: str) -> str:
    error = response.get("error")
    return (error.get("message") if isinstance(error, dict) else error) or fallback


def _snapshot_result(response: dict) -> dict:
    if "error" in response:
        raise RuntimeError(_api_error(response, "snapshot failed"))
    snapshot = response["result"]["snapshot"]
    if not isinstance(snapshot, dict):
        raise ValueError("invalid snapshot")
    return snapshot


def _socket_snapshot(conn: "socket.socket", path: str) -> dict:
    conn.settimeout(LOCAL_TIMEOUT_SECONDS)
    conn.connect(path)
    conn.sendall(_request_bytes("picker", "session.snapshot", {}))
    with conn.makefile("rb") as stream:
        return _snapshot_result(json.loads(stream.readline()))


class _Relay:
    """One serialized request stream for a saved machine."""

    def __init__(self, collector: "Collector", endpoint: Endpoint):
        self.collector = collector
        self.endpoint = endpoint
        self.lock = threading.Lock()
        self.process = None
        self.sequence = 0
        self.retry_at = 0.0

    def request(self, method: str, params: dict, *, start: bool = False) -> Optional[dict]:
        with self.lock:
            if self.process is None and (not start or time.monotonic() < self.retry_at):
                return None
            try:
                if self.process is None:
                    import shlex

                    self.process = self.collector._spawn([
                        "ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=10",
                        "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
                        "-oForwardAgent=no", "-oForwardX11=no", "--", self.endpoint.target,
                        "python3", "-c", shlex.quote(RELAY_SOURCE),
                    ], relay=True)
                response = self._exchange(method, params)
                if "relay_error" in response:
                    raise RuntimeError(response["relay_error"])
                if start and not response.get("unchanged"):
                    _snapshot_result(response)
                return response
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                self.retry_at = time.monotonic() + RELAY_RETRY_SECONDS
                self._close()
                return None

    def _exchange(self, method: str, params: dict) -> dict:
        process = self.process
        self.sequence += 1
        request_id = str(self.sequence)
        process.stdin.write(_request_bytes(request_id, method, params))
        fd = process.stdout.fileno()
        deadline = time.monotonic() + REMOTE_TIMEOUT_SECONDS
        pending = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise RuntimeError("relay timed out")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError("relay closed")
            pending.extend(chunk)
            while True:
                end = pending.find(b"\n")
                if end < 0:
                    break
                # SSH login output may even lack a newline before the response.
                marker = pending.rfind(RELAY_PREFIX, 0, end)
                if marker >= 0:
                    response = json.loads(pending[marker + len(RELAY_PREFIX):end])
                    if isinstance(response, dict) and response.get("id") == request_id:
                        return response
                del pending[:end + 1]

    def _close(self) -> None:
        process = self.process
        if process is not None:
            self.process = None
            self.collector._discard(process, kill=True)
            process.wait()
            process.stdin.close()
            process.stdout.close()

    def close(self) -> None:
        with self.lock:
            self._close()


class Collector:
    """Collect snapshots independently and notify the UI of visible changes."""

    def __init__(self, endpoints: Sequence[Endpoint]):
        self.endpoints = list(endpoints)
        self.lock = threading.Lock()
        self.pipe_lock = threading.Lock()
        self.agents: Dict[int, List[Agent]] = {}
        self.errors: Dict[int, str] = {}
        self.version = 0
        self.stop = threading.Event()
        self.wakes = {endpoint.index: threading.Event() for endpoint in self.endpoints}
        self.processes = set()
        self.sockets = set()
        self.relays = {
            endpoint.index: _Relay(self, endpoint) for endpoint in self.endpoints
            if endpoint.remote and endpoint.target and endpoint.session in ("", "default")
        }
        self.reader, self.writer = os.pipe()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)

    def start(self) -> None:
        for endpoint in self.endpoints:
            threading.Thread(target=self._poll, args=(endpoint,), daemon=True).start()

    def fileno(self) -> int:
        return self.reader

    def drain(self) -> None:
        with self.pipe_lock:
            if self.reader < 0:
                return
            try:
                while os.read(self.reader, 4096):
                    pass
            except BlockingIOError:
                pass

    def notify(self) -> None:
        with self.pipe_lock:
            if self.writer >= 0:
                try:
                    os.write(self.writer, b"\0")
                except BlockingIOError:
                    pass

    def refresh(self) -> None:
        for wake in self.wakes.values():
            wake.set()

    def close(self) -> None:
        with self.lock:
            if self.stop.is_set():
                return
            self.stop.set()
            with self.pipe_lock:
                os.close(self.reader)
                os.close(self.writer)
                self.reader = self.writer = -1
            processes = tuple(self.processes)
            for process in processes:
                _kill_group(process)
            for conn in self.sockets:
                self._interrupt(conn)
        self.refresh()
        for relay in self.relays.values():
            relay.close()
        for process in processes:
            process.wait()

    def snapshot(self) -> Tuple[int, List[Agent], Dict[int, str], set]:
        with self.lock:
            agents = [agent for items in self.agents.values() for agent in items]
            return self.version, agents, dict(self.errors), set(self.agents)

    def _spawn(self, argv: List[str], *, relay: bool = False) -> "subprocess.Popen":
        with self.lock:
            if self.stop.is_set():
                raise RuntimeError("picker closed")
            process = _spawn(argv, relay=relay)
            self.processes.add(process)
            return process

    def _discard(self, process: "subprocess.Popen", *, kill: bool = False) -> None:
        with self.lock:
            if kill and not self.stop.is_set():
                _kill_group(process)
            self.processes.discard(process)

    def _cli(self, argv: List[str], timeout: float, failure: str = "") -> bytes:
        process = self._spawn(argv)
        try:
            return _cli_output(process, timeout, failure)
        finally:
            self._discard(process)

    def _socket(self) -> "socket.socket":
        import socket

        with self.lock:
            if self.stop.is_set():
                raise RuntimeError("picker closed")
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sockets.add(conn)
            return conn

    def _close_socket(self, conn: "socket.socket") -> None:
        with self.lock:
            self.sockets.discard(conn)
            conn.close()

    @staticmethod
    def _interrupt(conn: "socket.socket") -> None:
        from socket import SHUT_RDWR

        try:
            conn.shutdown(SHUT_RDWR)
        except OSError:
            pass

    def _watch(self, conn: "socket.socket", path: str, pane_ids: frozenset,
               wake: "threading.Event", cancel: "threading.Event", finished: "threading.Event") -> None:
        try:
            conn.settimeout(LOCAL_TIMEOUT_SECONDS)
            conn.connect(path)
            if cancel.is_set() or self.stop.is_set():
                return
            subscriptions = [{"type": event} for event in LOCAL_EVENTS]
            subscriptions.extend({"type": "pane.agent_status_changed", "pane_id": pane}
                                 for pane in sorted(pane_ids))
            conn.sendall(_request_bytes("picker-events", "events.subscribe", {"subscriptions": subscriptions}))
            with conn.makefile("rb") as stream:
                if json.loads(stream.readline()).get("result", {}).get("type") != "subscription_started":
                    return
                conn.settimeout(None)
                for _ in stream:
                    if cancel.is_set() or self.stop.is_set():
                        return
                    wake.set()
        except (OSError, ValueError):
            pass  # ordinary polling still refreshes the same endpoint
        finally:
            self._close_socket(conn)
            finished.set()

    def _fetch(self, endpoint: Endpoint) -> Tuple[Optional[dict], float]:
        if not endpoint.remote:
            path = os.environ.get("HERDR_SOCKET_PATH")
            if path:
                try:
                    conn = self._socket()
                    try:
                        return _socket_snapshot(conn, path), LOCAL_REFRESH_SECONDS
                    finally:
                        self._close_socket(conn)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    pass
        else:
            relay = self.relays.get(endpoint.index)
            if relay is not None:
                response = relay.request("session.snapshot", {}, start=True)
                if response is not None:
                    return (None if response.get("unchanged") else _snapshot_result(response),
                            RELAY_REFRESH_SECONDS)
        timeout = REMOTE_TIMEOUT_SECONDS if endpoint.remote else LOCAL_TIMEOUT_SECONDS
        interval = REMOTE_REFRESH_SECONDS if endpoint.remote else LOCAL_REFRESH_SECONDS
        output = self._cli([herdr_bin(), *machine_args(endpoint), "api", "snapshot"], timeout)
        return _snapshot_result(json.loads(output)), interval

    def _publish(self, index: int, agents: Optional[List[Agent]], error: Optional[str]) -> None:
        with self.lock:
            if self.stop.is_set():
                return
            changed = error != self.errors.get(index)
            if error is None:
                self.errors.pop(index, None)
            else:
                self.errors[index] = error
            if agents is not None and agents != self.agents.get(index):
                self.agents[index] = agents
                changed = True
            if changed:
                self.version += 1
        if changed:
            self.notify()

    def _poll(self, endpoint: Endpoint) -> None:
        wake = self.wakes[endpoint.index]
        path = os.environ.get("HERDR_SOCKET_PATH") if not endpoint.remote else None
        subscription = None
        watched = None
        retry_subscription = 0.0
        while not self.stop.is_set():
            wake.clear()
            started = time.monotonic()
            delay = LOCAL_REFRESH_SECONDS
            try:
                snapshot, delay = self._fetch(endpoint)
                if snapshot is not None:
                    agents = agents_from_snapshot(snapshot, endpoint)
                    self._publish(endpoint.index, agents, None)
                    if path:
                        panes = frozenset(agent.pane_id for agent in agents)
                        if panes != watched or (
                            time.monotonic() >= retry_subscription
                            and (subscription is None or subscription[2].is_set())
                        ):
                            if subscription is not None:
                                old_conn, cancel, _ = subscription
                                cancel.set()
                                self._interrupt(old_conn)
                            watched = panes
                            retry_subscription = time.monotonic() + LOCAL_SUBSCRIBE_RETRY_SECONDS
                            subscription = None
                            try:
                                conn = self._socket()
                            except OSError:
                                pass
                            else:
                                cancel, finished = threading.Event(), threading.Event()
                                subscription = conn, cancel, finished
                                threading.Thread(
                                    target=self._watch, args=(conn, path, panes, wake, cancel, finished),
                                    daemon=True).start()
            except Exception as error:  # surfaced in the footer, polling continues
                self._publish(endpoint.index, None, str(error) or type(error).__name__)
                if endpoint.remote:
                    delay = FAILED_REFRESH_SECONDS
            wake.wait(delay)
            if not endpoint.remote and wake.is_set():
                self.stop.wait(max(0.0, LOCAL_MIN_REFRESH_SECONDS - (time.monotonic() - started)))

    def focus(self, agent: Agent) -> Optional[str]:
        """Focus the pane, then tell the user where to see a remote agent."""
        endpoint = agent.endpoint
        relay = self.relays.get(endpoint.index)
        response = relay.request("agent.focus", {"target": agent.pane_id}) if relay is not None else None
        if response is not None:
            if "error" in response:
                return _api_error(response, "focus failed")
        else:
            try:
                self._cli(
                    [herdr_bin(), *machine_args(endpoint), "agent", "focus", agent.pane_id],
                    REMOTE_TIMEOUT_SECONDS if endpoint.remote else LOCAL_TIMEOUT_SECONDS, "focus failed",
                )
            except (OSError, RuntimeError) as error:
                return "focus timed out" if str(error) == "timed out" else str(error)
        if endpoint.remote:
            try:
                self._cli(
                    [herdr_bin(), "notification", "show", "%s: %s" % (endpoint.label, agent.name),
                     "--body", "Focused on %s. Select %s in the sidebar to view it."
                     % (endpoint.label, endpoint.label), "--sound", "none"],
                    LOCAL_TIMEOUT_SECONDS,
                )
            except (OSError, RuntimeError):
                pass  # the focus itself succeeded; the toast is only a hint
        return None


def start_machine_list() -> Optional["subprocess.Popen"]:
    try:
        return _spawn([herdr_bin(), "machine", "list", "--json"])
    except OSError:
        return None


def load_endpoints(process: Optional["subprocess.Popen"] = None) -> Tuple[List[Endpoint], Optional[str]]:
    import socket

    endpoints = [Endpoint(0, socket.gethostname().split(".", 1)[0] or "local")]
    try:
        if process is None:
            process = _spawn([herdr_bin(), "machine", "list", "--json"])
        machines = json.loads(_cli_output(process, LOCAL_TIMEOUT_SECONDS))
        if not isinstance(machines, list) or not all(isinstance(machine, dict) for machine in machines):
            raise ValueError("invalid machine list")
    except (OSError, RuntimeError, ValueError) as error:
        return endpoints, str(error)
    for machine in machines:
        if machine.get("enabled") and machine.get("id"):
            endpoints.append(Endpoint(
                len(endpoints), machine.get("label") or machine["id"], machine["id"],
                machine.get("target") or "", machine.get("session") or "",
            ))
    return endpoints, None


def current_project() -> Optional[str]:
    """Return the project of the local server's focused workspace."""
    snapshot = None
    path = os.environ.get("HERDR_SOCKET_PATH")
    if path:
        import socket

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                snapshot = _socket_snapshot(conn, path)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            pass
    if snapshot is None:
        try:
            process = _spawn([herdr_bin(), "api", "snapshot"])
            snapshot = _snapshot_result(json.loads(_cli_output(process, LOCAL_TIMEOUT_SECONDS)))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return None
    focused = snapshot.get("focused_workspace_id")
    for workspace in snapshot.get("workspaces") or []:
        if focused and workspace.get("workspace_id") == focused:
            return unicodedata.normalize("NFC", project_of(workspace, focused))
    return None


class Picker:
    def __init__(self, collector: Optional[Collector], view: View,
                 usage: Optional[Dict[str, Tuple[int, float]]] = None,
                 machine_error: Optional[str] = None):
        self.collector: Optional[Collector] = None
        self.view = view
        self.usage = usage or {}
        self.endpoints: Sequence[Endpoint] = ()
        self.machine_filter: Optional[str] = None
        self.machine_error = machine_error
        self.mode = "agents"  # or "projects"
        self.query = ""
        self.searching = False
        self.position = 0
        self.scroll = 0
        self.message = ""
        self.agents: List[Agent] = []
        self.errors: Dict[int, str] = {}
        self.loaded: set = set()
        self.version = -1
        self.rows: List[Agent] = []
        self.lines: List[Tuple[Endpoint, Optional[Agent]]] = []
        self.line_positions: List[int] = []
        self.columns = (0, 8, 8)
        self.projects: List[ProjectRow] = []
        self.project_cursor = 0
        self.project_scroll = 0
        self.project_width = 12
        self.focusing: Optional[Agent] = None
        self._focus_result: List[Optional[str]] = []
        if collector is not None:
            self.attach(collector, machine_error)

    def attach(self, collector: Collector, machine_error: Optional[str]) -> None:
        self.collector = collector
        self.endpoints = collector.endpoints
        self.machine_error = machine_error
        saved = self.view.machine
        if machine_error is None and saved is not None:
            if any(saved == endpoint.key for endpoint in self.endpoints):
                self.machine_filter = saved
            else:
                self.message = " saved machine %s is not available" % saved
                self.view.machine = None

    def update(self) -> bool:
        """Adopt a collector frame only after draining pending keyboard input."""
        if self.collector is None:
            return False
        version, agents, errors, loaded = self.collector.snapshot()
        changed = version != self.version or loaded != self.loaded
        self.version, self.errors, self.loaded = version, errors, loaded
        if agents != self.agents:
            self.agents = agents
            self.compute_rows()
            if self.mode == "projects":
                self.refresh_projects()
        return changed

    def compute_rows(self, reset: bool = False) -> None:
        view = self.view
        rows = sort_agents(filter_agents(self.agents, view.status, self.query,
                                        self.machine_filter, view.project), view.sort)
        if reset:
            self.position = self.scroll = 0
        if rows == self.rows:
            return
        if not reset:
            selected = self.selected
            self.position = next((i for i, agent in enumerate(rows) if agent.key == selected),
                                 min(self.position, max(0, len(rows) - 1)))
        self.rows = rows
        multi = len(self.endpoints) > 1
        self.lines = display_lines(rows, multi)
        self.line_positions = [i for i, (_, agent) in enumerate(self.lines) if agent is not None]
        self.columns = (
            min(16, max((text_width(machine_cell(a)) for a in rows), default=0)) if multi else 0,
            min(30, max(8, max((text_width(a.name) for a in rows), default=0))),
            min(30, max(8, max((text_width(place(a)) for a in rows), default=0))),
        )

    @property
    def selected(self) -> Optional[Tuple[int, str]]:
        return self.rows[self.position].key if self.rows else None

    def refresh_projects(self) -> None:
        # Keep the cursor on the same project when rows appear or reorder.
        current = self.projects[self.project_cursor].name if self.projects else self.view.project
        rows = project_rows(self.agents, self.usage, self.view.project)
        self.project_cursor = next((i for i, row in enumerate(rows) if row.name == current), 0)
        if rows != self.projects:
            self.projects = rows
            self.project_width = min(40, max(12, max(text_width(row.label) for row in rows)))

    def machine_label(self, key: str) -> str:
        for endpoint in self.endpoints:
            if endpoint.key == key:
                return endpoint.label
        return key

    def active_filters(self) -> List[str]:
        filters = []
        if self.view.status:
            filters.append(self.view.status)
        if self.machine_filter:
            filters.append(self.machine_label(self.machine_filter))
        if self.view.project:
            filters.append("project: " + self.view.project)
        return filters

    def move(self, delta: int) -> None:
        self.position = max(0, min(len(self.rows) - 1, self.position + delta))

    def jump(self, last: bool) -> None:
        self.position = max(0, len(self.rows) - 1) if last else 0

    def filters(self) -> tuple:
        return self.view.status, self.machine_filter, self.view.project, self.query

    def presentation(self) -> tuple:
        return (self.mode, self.filters(), self.searching, self.view.sort, self.position,
                self.project_cursor, self.message, self.focusing)

    def set_filter(self, status: Optional[str]) -> None:
        self.view.status = status
        self.query = ""

    def cycle_machine(self) -> None:
        if self.endpoints:
            keys = [None] + [endpoint.key for endpoint in self.endpoints]
            self.view.machine = self.machine_filter = keys[(keys.index(self.machine_filter) + 1) % len(keys)]

    def clear_filters(self) -> None:
        self.view.status = self.view.machine = self.view.project = self.machine_filter = None
        self.query = ""
        self.searching = False

    def open_projects(self) -> None:
        self.mode = "projects"
        self.projects = []
        self.project_scroll = 0
        self.refresh_projects()

    def finish_focus(self) -> Tuple[Optional[Agent], bool]:
        if not self._focus_result:
            return None, False
        error = self._focus_result.pop()
        agent, self.focusing = self.focusing, None
        if error is not None and agent is not None:
            self.message = " %s: %s" % (agent.endpoint.label, error)
            return None, True
        return agent, True

    def handle(self, key) -> Optional[str]:
        """Apply one key to the displayed frame, never to a fresh snapshot."""
        if self.focusing is not None:
            return "close" if key == "\x1b" else None
        self.message = ""
        filters, sort = self.filters(), self.view.sort
        result = self.handle_key(key)
        reset = filters != self.filters()
        if reset or sort != self.view.sort:
            self.compute_rows(reset=reset)
        return result

    def handle_key(self, key) -> Optional[str]:
        if self.mode == "projects":
            return self.handle_projects(key)
        if key in (curses.KEY_DOWN,):
            self.move(1)
        elif key in (curses.KEY_UP,):
            self.move(-1)
        elif key == curses.KEY_NPAGE:
            self.move(8)
        elif key == curses.KEY_PPAGE:
            self.move(-8)
        elif key in ENTER_KEYS:
            collector = self.collector
            if self.rows and collector is not None:
                agent = self.focusing = self.rows[self.position]

                def focus() -> None:
                    self._focus_result.append(collector.focus(agent))
                    collector.notify()

                threading.Thread(target=focus, daemon=True).start()
        elif self.searching:
            return self.handle_search(key)
        else:
            return self.handle_navigation(key)
        return None

    def handle_search(self, key) -> Optional[str]:
        if key == "\x1b":
            self.searching = False
            self.query = ""
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self.query = self.query[:-1]
        elif key == "\x15":  # ctrl+u
            self.query = ""
        elif key == "\x0e":  # ctrl+n
            self.move(1)
        elif key == "\x10":  # ctrl+p
            self.move(-1)
        elif isinstance(key, str) and key.isprintable():
            self.query += key
        return None

    def handle_navigation(self, key) -> Optional[str]:
        if isinstance(key, str):
            key = HANGUL_KEYS.get(key, key)
        if key in ("\x1b", "q"):
            return "close"
        if key == "j":
            self.move(1)
        elif key == "k":
            self.move(-1)
        elif key == "\x04":  # ctrl+d
            self.move(8)
        elif key == "\x15":  # ctrl+u
            self.move(-8)
        elif key in ("g", curses.KEY_HOME):
            self.jump(False)
        elif key in ("G", curses.KEY_END):
            self.jump(True)
        elif key in FILTER_KEYS:
            self.set_filter(FILTER_KEYS[key])
        elif key == "a":
            self.set_filter(None)
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            self.view.status = None
        elif key == "m":
            self.cycle_machine()
        elif key == "p":
            self.open_projects()
        elif key == "x":
            self.clear_filters()
        elif key == "s":
            self.view.sort = SORT_MODES[(SORT_MODES.index(self.view.sort) + 1) % len(SORT_MODES)]
        elif key == "/":
            self.searching = True
            self.view.status = None
        elif key == "r" and self.collector is not None:
            self.collector.refresh()
        return None

    def handle_projects(self, key) -> Optional[str]:
        if isinstance(key, str):
            key = HANGUL_KEYS.get(key, key)
        last = len(self.projects) - 1
        if key in ("\x1b", "q", "p"):
            self.mode = "agents"
        elif key in ENTER_KEYS:
            if self.projects:
                self.view.project = self.projects[self.project_cursor].name
            self.mode = "agents"
        elif key in ("j", curses.KEY_DOWN):
            self.project_cursor = min(last, self.project_cursor + 1)
        elif key in ("k", curses.KEY_UP):
            self.project_cursor = max(0, self.project_cursor - 1)
        elif key in ("\x04", curses.KEY_NPAGE):
            self.project_cursor = min(last, self.project_cursor + 8)
        elif key in ("\x15", curses.KEY_PPAGE):
            self.project_cursor = max(0, self.project_cursor - 8)
        elif key in ("g", curses.KEY_HOME):
            self.project_cursor = 0
        elif key in ("G", curses.KEY_END):
            self.project_cursor = max(0, last)
        elif key == "r" and self.collector is not None:
            self.collector.refresh()
        return None


def init_colors() -> Dict[str, int]:
    colors = {"blocked": 0, "done": 0, "working": 0, "idle": curses.A_DIM, "dim": curses.A_DIM,
              "accent": curses.A_BOLD, "recap": 0, "error": curses.A_BOLD, "remote": curses.A_BOLD}
    if not curses.has_colors():
        return colors
    curses.start_color()
    try:
        curses.use_default_colors()
        background = -1
    except curses.error:
        background = curses.COLOR_BLACK
    for number, (name, color) in enumerate((
        ("blocked", curses.COLOR_RED), ("done", curses.COLOR_CYAN),
        ("working", curses.COLOR_YELLOW), ("accent", curses.COLOR_BLUE),
        ("recap", curses.COLOR_MAGENTA), ("error", curses.COLOR_RED),
        ("remote", curses.COLOR_GREEN),
    ), start=1):
        curses.init_pair(number, color, background)
        bold = name in ("blocked", "accent", "error", "remote")
        colors[name] = curses.color_pair(number) | (curses.A_BOLD if bold else 0)
    return colors


def put(window, y: int, x: int, text: str, attr: int = 0) -> None:
    if text:
        try:
            window.addstr(y, x, text, attr)
        except curses.error:
            pass  # writing the bottom-right cell raises after a successful write


def put_column(window, y: int, x: int, width: int, text: str, cells: int, attr: int) -> int:
    remaining = width - x
    if remaining <= 0:
        return x
    n = min(remaining, cells)
    gap = n < remaining
    put(window, y, x, fit(text, n) + (" " if gap else ""), attr)
    return x + n + gap


def scroll_window(scroll: int, position: int, visible: int, count: int) -> int:
    """Return the first visible row that keeps ``position`` on screen."""
    if position < scroll:
        scroll = position
    elif position >= scroll + visible:
        scroll = position - visible + 1
    return max(0, min(scroll, max(0, count - visible)))


def draw(window, picker: Picker, colors: Dict[str, int]) -> None:
    window.erase()
    height, width = window.getmaxyx()
    if picker.mode == "projects":
        draw_projects(window, picker, colors, height, width)
    else:
        draw_agents(window, picker, colors, height, width)
    if height > 1:
        footer = footer_text(picker, picker.errors, picker.loaded)
        attr = colors["error"] if picker.message or picker.errors or picker.machine_error else colors["dim"]
        put(window, height - 1, 0, fit(footer, width), attr)
    window.refresh()


def draw_agents(window, picker: Picker, colors: Dict[str, int], height: int, width: int) -> None:
    filters = picker.active_filters()
    sort_label = SORT_LABELS[picker.view.sort]
    total = len(picker.agents)
    if filters:
        header = " Agents  sort: %s  %s  %d/%d" % (sort_label, " · ".join(filters), len(picker.rows), total)
        header_attr = colors["recap"] | curses.A_BOLD
    else:
        header = " Agents  sort: %s  filter: all  %d/%d" % (sort_label, len(picker.rows), total)
        header_attr = colors["accent"]
    put(window, 0, 0, fit(header, width), header_attr)
    if height <= 2:
        return
    if picker.searching or picker.query:
        put(window, 1, 0, fit(" / " + picker.query + ("▏" if picker.searching else ""), width))
    else:
        put(window, 1, 0, fit(" b w i d e a state  m machine  p project  x clear  s sort  / search", width),
            colors["dim"])

    body_top = 2
    visible = height - 1 - body_top
    if not visible:
        return
    lines = picker.lines
    position = picker.line_positions[picker.position] if lines else 0
    picker.scroll = scroll_window(picker.scroll, position, visible, len(lines))
    if visible > 1 and picker.scroll == position and position > 0 and lines[position - 1][1] is None:
        picker.scroll -= 1  # keep the machine divider above the selected row in view

    machine_width, name_width, place_width = picker.columns
    for i in range(picker.scroll, min(len(lines), picker.scroll + visible)):
        endpoint, agent = lines[i]
        y = body_top + i - picker.scroll
        if agent is None:
            label = " ── %s " % machine_label(endpoint)
            put(window, y, 0, fit(label + "─" * max(0, width - text_width(label)), width),
                colors["remote"] if endpoint.remote else colors["dim"])
            continue
        base = curses.A_REVERSE if i == position else 0
        x = min(3, width)
        put(window, y, 0, fit(" " + STATUS_ICONS.get(agent.status, "?") + " ", x),
            base | colors.get(agent.status, 0))
        if machine_width and x < width:
            x = put_column(window, y, x, width, machine_cell(agent), machine_width,
                           base | (colors["remote"] if endpoint.remote else colors["dim"]))
        if x < width:
            x = put_column(window, y, x, width, agent.name, name_width, base | curses.A_BOLD)
        if x < width:
            x = put_column(window, y, x, width, place(agent), place_width, base | colors["dim"])
        if x < width and agent.recap:
            x = put_column(window, y, x, width, agent.recap, text_width(agent.recap), base | colors["recap"])
        if x < width:
            put(window, y, x, fit(agent.title, width - x), base)

    if not picker.rows:
        if picker.version < 0 or any(e.index not in picker.loaded and e.index not in picker.errors
                                     for e in picker.endpoints):
            empty = " loading…"
        elif filters or picker.query:
            empty = " no matching agents — x clears filters"
        else:
            empty = " no matching agents"
        put(window, body_top, 0, fit(empty, width), colors["dim"])


def draw_projects(window, picker: Picker, colors: Dict[str, int], height: int, width: int) -> None:
    put(window, 0, 0, fit(" Projects  Enter select  Esc back", width), colors["accent"])
    if height <= 2:
        return
    put(window, 1, 0, fit(" all machines, most used in the picker first", width), colors["dim"])
    body_top = 2
    visible = height - 1 - body_top
    picker.project_scroll = scroll_window(picker.project_scroll, picker.project_cursor, visible,
                                          len(picker.projects))
    for i in range(picker.project_scroll, min(len(picker.projects), picker.project_scroll + visible)):
        item = picker.projects[i]
        y = body_top + i - picker.project_scroll
        base = curses.A_REVERSE if i == picker.project_cursor else 0
        mark = "✓" if item.name == picker.view.project else " "
        x = min(3, width)
        put(window, y, 0, fit(" " + mark + " ", x), base | colors["accent"])
        x = put_column(window, y, x, width, item.label, picker.project_width, base | curses.A_BOLD)
        if width > x:
            put(window, y, x, fit(item.summary(), width - x), base | colors["dim"])


def machine_label(endpoint: Endpoint) -> str:
    """Machine name as shown in rows and dividers; ``@`` marks another machine."""
    return ("@" if endpoint.remote else "") + endpoint.label


def machine_cell(agent: Agent) -> str:
    return machine_label(agent.endpoint)


def display_lines(agents: Sequence[Agent], multi: bool) -> List[Tuple[Endpoint, Optional[Agent]]]:
    """Interleave agent rows with a divider (``(endpoint, None)``) wherever the machine changes."""
    lines: List[Tuple[Endpoint, Optional[Agent]]] = []
    for agent in agents:
        if multi and (not lines or lines[-1][0] != agent.endpoint):
            lines.append((agent.endpoint, None))
        lines.append((agent.endpoint, agent))
    return lines


def place(agent: Agent) -> str:
    return agent.workspace + (" · " + agent.tab if agent.tab else "")


def footer_text(picker: Picker, errors: Dict[int, str], loaded: set) -> str:
    if picker.focusing is not None:
        endpoint = picker.focusing.endpoint
        return " Focusing%s…  Esc close" % (" on " + endpoint.label if endpoint.remote else "")
    if picker.message:
        return picker.message
    parts = []
    if picker.machine_error is not None:
        parts.append("saved machines unavailable: " + picker.machine_error)
    for endpoint in picker.endpoints:
        if endpoint.index in errors:
            parts.append("%s: %s" % (endpoint.label, errors[endpoint.index]))
        elif endpoint.remote and endpoint.index not in loaded:
            parts.append("%s: loading" % endpoint.label)
    if parts:
        return " " + "  ".join(parts)
    if picker.mode == "projects":
        return " j/k move  g/G first/last  Enter select  Esc back"
    if picker.searching:
        return " type to search  Esc clear  Enter focus  ↑↓ move"
    selected = picker.rows[picker.position] if picker.rows else None
    if selected is not None and selected.endpoint.remote:
        return " Enter focuses it on %s; select %s in the sidebar to see it  Esc close" % (
            selected.endpoint.label, selected.endpoint.label)
    return " j/k move  Enter focus  r refresh  Esc close"


class Wakeup:
    """Self-pipe shared by Python signal handlers and startup workers."""

    def __init__(self):
        self.reader, self.writer = os.pipe()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)
        self.stopping = self.resized = False

    def on_signal(self, number, _frame) -> None:
        if number == signal.SIGWINCH:
            self.resized = True
        else:
            self.stopping = True

    def drain(self) -> None:
        try:
            while os.read(self.reader, 4096):
                pass
        except BlockingIOError:
            pass

    def background(self, function, *args) -> list:
        result = []
        fd = os.dup(self.writer)

        def work() -> None:
            try:
                result.append(function(*args))
                try:
                    os.write(fd, b"\0")
                except (BlockingIOError, BrokenPipeError):
                    pass
            finally:
                os.close(fd)

        threading.Thread(target=work, daemon=True).start()
        return result

    def close(self) -> None:
        os.close(self.reader)
        os.close(self.writer)


def run(window, current: bool, wakeup: Wakeup, process: Optional["subprocess.Popen"]) -> int:
    """Wait for input, collector changes or signals without a polling interval."""
    state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR") or None
    view = load_view(state_dir)
    if current:
        view.machine = view.project = None
    picker = Picker(None, view, usage=load_usage(state_dir))
    collector = None
    try:
        deadline = time.monotonic() + 0.05
        endpoint_result = wakeup.background(load_endpoints, process)
        project_result = wakeup.background(current_project) if current else None
        curses.curs_set(0)
        window.keypad(True)
        window.timeout(0)
        colors = init_colors()
        stdin = sys.stdin.fileno()
        watchers = [stdin, wakeup.reader]
        ready = []
        last_size = None
        dirty = True
        while not wakeup.stopping:
            if wakeup.reader in ready:
                wakeup.drain()
            if wakeup.resized:
                wakeup.resized = False
                try:
                    cols, lines = os.get_terminal_size(stdin)
                except OSError:
                    pass  # the pty can disappear before SIGHUP arrives
                else:
                    if lines and cols and (lines, cols) != window.getmaxyx():
                        curses.resizeterm(lines, cols)

            # Process curses-buffered input too, even if select did not report stdin.
            # Do this before adopting a new frame so Enter targets what was shown.
            typed = False
            while not wakeup.stopping:
                try:
                    key = window.get_wch()
                except curses.error:
                    break
                typed = True
                if key == curses.KEY_RESIZE:
                    continue  # window size is compared below
                if key in ENTER_KEYS and (last_size is None or window.getmaxyx()[0] <= 3):
                    continue  # neither agent nor project rows fit
                before = picker.presentation()
                if picker.handle(key) == "close":
                    return 0
                if last_size is not None and before != picker.presentation():
                    draw(window, picker, colors)
                    last_size = window.getmaxyx()
                    dirty = False
            if wakeup.stopping:
                break
            if stdin in ready and not typed:
                try:
                    os.get_terminal_size(stdin)
                except OSError:
                    break  # the terminal is gone; its end of file would keep select awake

            project_ready = bool(project_result)
            if project_ready:
                picker.view.project = project_result[0]
                if picker.view.project is None:
                    picker.message = " current project unavailable"
                project_result = None
                dirty = True
            attached = collector is None and bool(endpoint_result)
            if attached:
                endpoints, error = endpoint_result[0]
                collector = Collector(endpoints)
                picker.attach(collector, error)
                watchers.append(collector.fileno())
                collector.start()
                dirty = True
            if collector is not None and (attached or project_ready or watchers[-1] in ready):
                collector.drain()
                if project_result is None:
                    dirty = picker.update() or dirty
                focused, finished = picker.finish_focus()
                if focused is not None:
                    record_usage(state_dir, focused.project)
                    return 0
                dirty = dirty or finished

            size = window.getmaxyx()
            if last_size is not None:
                if dirty or size != last_size:
                    draw(window, picker, colors)
                    last_size = size
                    dirty = False
            elif picker.loaded or picker.errors or time.monotonic() >= deadline:
                draw(window, picker, colors)
                last_size = size
                dirty = False
            timeout = max(0, deadline - time.monotonic()) if last_size is None else None
            ready, _, _ = select.select(watchers, [], [], timeout)
    finally:
        if collector is not None:
            collector.close()
        if not current:
            save_view(state_dir, view)
    return 0


def main(argv: Sequence[str]) -> int:
    args = list(argv)
    if args not in (["tui"], ["tui", "--project", "current"]):
        print("usage: agent_picker.py tui [--project current]", file=sys.stderr)
        return 2
    os.environ.setdefault("ESCDELAY", "25")
    wakeup = Wakeup()
    old_fd = signal.set_wakeup_fd(wakeup.writer, warn_on_full_buffer=False)
    handlers = {sig: signal.signal(sig, wakeup.on_signal)
                for sig in (signal.SIGWINCH, signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
    process = None
    try:
        process = start_machine_list()
        import locale
        locale.setlocale(locale.LC_ALL, "")
        return curses.wrapper(run, len(args) == 3, wakeup, process)
    except curses.error:
        if not wakeup.stopping:
            raise
        return 0
    finally:
        if process is not None and process.poll() is None:
            _kill_group(process)
            process.wait()
        signal.set_wakeup_fd(old_fd)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        wakeup.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
