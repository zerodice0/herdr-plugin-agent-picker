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
from dataclasses import dataclass, field, replace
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
LIST_FILE = "list.json"
LIST_VERSION = 1

LOCAL_REFRESH_SECONDS = 1.0
LOCAL_MIN_REFRESH_SECONDS = 0.05
LOCAL_FAST_REFRESH_SECONDS = 0.005
LOCAL_FAST_WINDOW_SECONDS = 30.0
LOCAL_PAUSED_REFRESH_SECONDS = 1.0
LOCAL_SUBSCRIBE_RETRY_SECONDS = 5.0
LATE_REPLY_SECONDS = 0.005
RELAY_REFRESH_SECONDS = 1.0
RELAY_RETRY_SECONDS = 15.0
RELAY_IDLE_SECONDS = 30 * 60.0
RELAY_CONTROL_PATH_BYTES = 103 - 17  # macOS's socket limit, less ssh's temporary suffix
REMOTE_REFRESH_SECONDS = 5.0
FAILED_REFRESH_SECONDS = 15.0
LOCAL_TIMEOUT_SECONDS = 5.0
REMOTE_TIMEOUT_SECONDS = 15.0
LOCAL_EVENTS = (
    "pane.agent_detected", "pane.closed", "pane.exited", "pane.created",
    "tab.renamed", "workspace.renamed",
)

RELAY_PREFIX = b"\x1eherdr-picker: "
RELAY_SOURCE = "local_events = " + repr(LOCAL_EVENTS) + r"""
import json
import os
import select
import socket
import time

path = os.environ.get("HERDR_SOCKET_PATH") or os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "herdr", "herdr.sock"
)
keys = ("workspaces", "tabs", "agents", "focused_workspace_id")
previous = None
events = None
panes = watched = frozenset()
dirty = False
snapshot_at = retry_at = 0.0


def reply(request, response):
    response["id"] = request["id"]
    print("\x1eherdr-picker: " + json.dumps(response, separators=(",", ":")), flush=True)


def answer(request):
    global previous, panes, dirty, snapshot_at
    force = request.pop("force", False)
    is_snapshot = request["method"] == "session.snapshot"
    if is_snapshot:
        dirty = False
        snapshot_at = time.monotonic() + 0.05
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(path)
            conn.sendall(json.dumps(request).encode() + b"\n")
            with conn.makefile("rb") as replies:
                response = json.loads(replies.readline())
        if is_snapshot and "result" in response:
            source = response["result"]["snapshot"]
            snapshot = {key: source[key] for key in keys if key in source}
            if not force and snapshot == previous:
                response = {"unchanged": True}
            else:
                panes = frozenset(item["pane_id"] for item in snapshot.get("agents") or []
                                  if item.get("pane_id"))
                previous = snapshot
                response = {"result": {"snapshot": snapshot}}
    except (OSError, ValueError, KeyError, TypeError) as error:
        response = {"relay_error": str(error)}
    reply(request, response)


def drop_events():
    global events, retry_at
    if events is not None:
        events.close()
        events = None
    retry_at = time.monotonic() + 5


def subscribe():
    global events, watched
    if (events is not None and panes == watched) or time.monotonic() < retry_at:
        return
    if events is not None:
        events.close()
    try:
        events = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        events.setblocking(False)
        events.connect(path)
        subscriptions = [{"type": event} for event in local_events]
        subscriptions.extend({"type": "pane.agent_status_changed", "pane_id": pane}
                             for pane in sorted(panes))
        request = {"id": "picker-events", "method": "events.subscribe",
                   "params": {"subscriptions": subscriptions}}
        events.sendall(json.dumps(request).encode() + b"\n")
        watched = panes
    except OSError:
        drop_events()


held = None
deadline = 0.0
pending = bytearray()
while True:
    due = min(deadline, snapshot_at) if dirty else deadline
    timeout = None if held is None else max(0, due - time.monotonic())
    ready = select.select([0] if events is None else [0, events], [], [], timeout)[0]
    if events in ready:
        try:
            if events.recv(65536):
                dirty = True
            else:
                drop_events()
        except OSError:
            drop_events()
    if 0 in ready:
        chunk = os.read(0, 65536)
        if not chunk:
            break
        pending.extend(chunk)
        while True:
            end = pending.find(b"\n")
            if end < 0:
                break
            line = pending[:end]
            del pending[:end + 1]
            if held is not None:
                reply(held, {"unchanged": True})
                held = None
            if line:
                request = json.loads(line)
                wait = request.pop("wait", 0)
                if wait and request["method"] == "session.snapshot":
                    held = request
                    deadline = time.monotonic() + wait
                    subscribe()
                else:
                    answer(request)
    if held is not None and time.monotonic() >= (min(deadline, snapshot_at) if dirty else deadline):
        answer(held)
        held = None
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
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def replace_state(state_dir: str, name: str, data: bytes) -> None:
    """Replace a private state file atomically; failures never block the picker."""
    from tempfile import NamedTemporaryFile

    temp = None
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=state_dir, delete=False) as handle:
            temp = handle.name
            handle.write(data)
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


def write_state(state_dir: Optional[str], name: str, data: dict) -> None:
    if state_dir:
        # ASCII escaping preserves lone surrogates from Herdr labels.
        replace_state(state_dir, name, json.dumps(data, separators=(",", ":")).encode("ascii"))


def run_dir() -> Optional[str]:
    state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    socket_path = os.environ.get("HERDR_SOCKET_PATH")
    if state_dir and socket_path:
        return os.path.join(state_dir, "run", socket_path.replace("/", "_"))
    return None


def by_machine(agents: Sequence[Agent]) -> Dict[str, List[Agent]]:
    machines: Dict[str, List[Agent]] = {}
    for agent in agents:
        machines.setdefault(agent.endpoint.key, []).append(agent)
    return machines


def _read_list(
    directory: Optional[str], *, size_only: bool = False
) -> Tuple[Optional[Tuple[int, int]], Dict[str, List[Agent]]]:
    data = read_state(directory, LIST_FILE)
    version, machines, size = data.get("version"), data.get("machines"), data.get("size")
    if type(version) is not int or version != LIST_VERSION or not isinstance(machines, dict):
        return None, {}
    if size is not None and (not isinstance(size, list) or len(size) != 2
                             or not all(type(n) is int and n > 0 for n in size)):
        return None, {}
    result = {}
    for key, value in machines.items():
        if not key or not isinstance(value, list) or len(value) != 2:
            return None, {}
        meta, rows = value
        if (not isinstance(meta, list) or len(meta) != 4 or type(meta[0]) is not int
                or meta[0] < 0 or not all(isinstance(s, str) for s in meta[1:])
                or not isinstance(rows, list) or not rows):
            return None, {}
        for row in rows:
            if (not isinstance(row, list) or len(row) != 10 or type(row[2]) is not int
                    or not all(isinstance(row[i], str) for i in (0, 1, 3, 4, 5, 6, 7, 8, 9))):
                return None, {}
        if not size_only:
            index, label, target, session = meta
            endpoint = Endpoint(index, label, None if key == "local" else key, target, session)
            result[key] = [Agent(endpoint, *row) for row in rows]
    return (size[0], size[1]) if size else None, result


def load_list() -> Dict[str, List[Agent]]:
    return _read_list(run_dir())[1]


def save_list(collector: "Collector", size: Optional[Tuple[int, int]] = None) -> None:
    state_dir = run_dir()
    if not state_dir:
        return
    if size is None:
        size, _ = _read_list(state_dir, size_only=True)
    _, agents, _, _ = collector.snapshot()
    machines = {}
    for key, group in by_machine(agents).items():
        endpoint = group[0].endpoint
        machines[key] = [
            [endpoint.index, endpoint.label, endpoint.target, endpoint.session],
            [[a.pane_id, a.status, a.seq, a.name, a.workspace, a.tab, a.recap, a.title, a.cwd, a.project]
             for a in group],
        ]
    write_state(state_dir, LIST_FILE, {"version": LIST_VERSION, "size": size, "machines": machines})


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


def _request_bytes(request_id: str, method: str, params: dict, *, force: bool = False) -> bytes:
    request: Dict[str, object] = {"id": request_id, "method": method, "params": params}
    if force:
        request["force"] = True
    return json.dumps(request).encode() + b"\n"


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


_SNAPSHOT_REQUEST = _request_bytes("picker", "session.snapshot", {})
_AGENT_LIST_REQUEST = _request_bytes("picker", "agent.list", {})
_FETCH_ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError)


def _socket_request(path: str, request: bytes, open_socket, close_socket,
                    stop: Optional[threading.Event] = None) -> bytes:
    """Exchange one read-only request, racing extra connections against a late reply.

    Herdr sleeps 100 ms when a new connection's request has not arrived at its
    first read, so ask again after 5, 10, and 20 ms and use the first answer.
    """
    conns = []
    ready = []
    try:
        for attempt in range(4):
            conn = open_socket()
            conns.append(conn)
            conn.settimeout(LOCAL_TIMEOUT_SECONDS)
            conn.connect(path)
            if stop is not None and stop.is_set():
                raise RuntimeError("picker closed")
            conn.sendall(request)
            timeout = LATE_REPLY_SECONDS * 2 ** attempt if attempt < 3 else LOCAL_TIMEOUT_SECONDS
            ready = select.select(conns, [], [], timeout)[0]
            if ready:
                break
        if not ready:
            raise TimeoutError("timed out")
        response = bytearray()
        while True:
            chunk = ready[0].recv(32768)
            response.extend(chunk)
            if not chunk or chunk.endswith(b"\n"):
                return bytes(response)
    finally:
        for conn in conns:
            close_socket(conn)


class _Relay:
    """One serialized request stream for a saved machine."""

    def __init__(self, collector: "Collector", endpoint: Endpoint):
        self.collector = collector
        self.endpoint = endpoint
        self.lock = threading.Lock()
        self.write_lock = threading.Condition(threading.Lock())
        self.process = None
        self.control = ""
        self.config = None
        self.config_read = False
        self.spawns = 0
        self.nudged = False
        self.foreground = 0
        self.sequence = 0
        self.retry_at = 0.0

    def _control_path(self) -> str:
        import stat

        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            import tempfile

            try:
                runtime = tempfile.gettempdir()
            except OSError:
                return ""
        uid = os.getuid()
        directory = os.path.join(runtime, f"herdr-picker-{uid}")
        path = os.path.join(directory, f"{os.getpid()}-{self.endpoint.index}-{self.spawns}")
        if "%" in path or len(os.fsencode(path)) > RELAY_CONTROL_PATH_BYTES:
            return ""
        try:
            try:
                os.mkdir(directory, 0o700)
            except FileExistsError:
                pass
            info = os.lstat(directory)
        except OSError:
            return ""
        return path if stat.S_ISDIR(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o077 else ""

    def _start(self) -> None:
        import shlex

        if not self.config_read:
            self.config_read = True
            try:
                output = self.collector._cli(["ssh", "-G", "--", self.endpoint.target], LOCAL_TIMEOUT_SECONDS)
                settings = (line.split(None, 1) for line in output.splitlines())
                self.config = dict(parts for parts in settings if len(parts) == 2)
            except (OSError, RuntimeError, ValueError):
                pass
        self.spawns += 1
        control = ""
        options = []
        if self.config is not None:
            if self.config.get(b"controlpath", b"none") != b"none":
                if self.config.get(b"controlpersist") == b"no":
                    options = ["-oControlPersist=1"]
            else:
                control = self._control_path()
                if control:
                    options = ["-oControlMaster=auto", "-oControlPath=" + control, "-oControlPersist=1"]
        process = self.collector._spawn([
            "ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=10",
            "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
            "-oForwardAgent=no", "-oForwardX11=no", "-oServerAliveInterval=5",
            "-oServerAliveCountMax=3", *options, "--", self.endpoint.target,
            "python3", "-c", shlex.quote(RELAY_SOURCE),
        ], relay=True)
        with self.write_lock:
            self.process = process
            self.control = control

    def _nudge_locked(self) -> None:
        if not self.nudged and self.process is not None:
            try:
                self.process.stdin.write(b"\n")
            except (OSError, ValueError):
                pass

    def nudge(self) -> None:
        with self.write_lock:
            self._nudge_locked()
            self.nudged = True

    def request(self, method: str, params: dict, *, start: bool = False, force: bool = False,
                reconnect: bool = False, wait: float = 0, foreground: bool = False) -> Optional[dict]:
        if foreground:
            with self.write_lock:
                self.foreground += 1
                if self.foreground == 1:
                    self._nudge_locked()
        elif start:
            with self.write_lock:
                self.write_lock.wait_for(lambda: self.foreground == 0)
        try:
            with self.lock:
                return self._request(method, params, start, force, reconnect, wait)
        finally:
            if foreground:
                with self.write_lock:
                    self.foreground -= 1
                    if not self.foreground:
                        self.write_lock.notify_all()

    def _request(self, method: str, params: dict, start: bool, force: bool,
                 reconnect: bool, wait: float) -> Optional[dict]:
        if self.collector.stop.is_set():
            return None
        if self.process is None and (not start or not reconnect and time.monotonic() < self.retry_at):
            return None
        # A connection left idle may have died without a poll noticing.
        attempts = 2 if reconnect and self.process is not None else 1
        for _ in range(attempts):
            try:
                if self.process is None:
                    self._start()
                response = self._exchange(method, params, force, wait)
                if "relay_error" in response:
                    raise RuntimeError(response["relay_error"])
                if start and not response.get("unchanged"):
                    _snapshot_result(response)
                return response
            except _FETCH_ERRORS:
                self.retry_at = time.monotonic() + RELAY_RETRY_SECONDS
                self._close()
        return None

    def _exchange(self, method: str, params: dict, force: bool, wait: float) -> dict:
        process = self.process
        self.sequence += 1
        request_id = str(self.sequence)
        with self.write_lock:
            # A blank line already in the pipe can't interrupt a later request.
            request: Dict[str, object] = {"id": request_id, "method": method, "params": params}
            if force:
                request["force"] = True
            if method == "session.snapshot":
                if wait and not self.nudged and not self.foreground:
                    request["wait"] = wait
                self.nudged = False
            process.stdin.write(json.dumps(request).encode() + b"\n")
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
        with self.write_lock:
            process = self.process
            self.process = None
            self.control = ""
            if process is not None:
                process.stdin.close()
        if process is not None:
            # Collector wakes can take write_lock while holding Collector.lock.
            self.collector._discard(process, kill=True)
            process.wait()
            process.stdout.close()

    def close(self) -> None:
        with self.lock:
            self._close()


# Login shells reached over SSH often lack the directories Herdr is installed in.
ATTACH_SOURCE = (
    'PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/home/linuxbrew/.linuxbrew/bin"; '
    'exec herdr ${2:+--session "$2"} agent attach "$1" --takeover'
)


class Collector:
    """Collect snapshots independently and notify the UI of visible changes."""

    def __init__(self, endpoints: Sequence[Endpoint]):
        self.endpoints = list(endpoints)
        self.lock = threading.Lock()
        self.pipe_lock = threading.Lock()
        self.agents: Dict[int, List[Agent]] = {}
        self.errors: Dict[int, str] = {}
        self.loaded: set = set()
        self.version = 0
        self.stop = threading.Event()
        self.wakes = {endpoint.index: threading.Event() for endpoint in self.endpoints}
        self.local_wake = next((self.wakes[e.index] for e in self.endpoints if not e.remote), None)
        self.local_event = 0  # 1 for status only, 2 for a full snapshot
        self.generation = 0
        self.paused_at: Optional[float] = None
        self.refresh_serial = 0
        self.fast_window = 0
        self.fast_until = 0.0
        self.threads: set = set()
        self.processes = set()
        self.sockets = set()
        self.relays = {
            endpoint.index: _Relay(self, endpoint) for endpoint in self.endpoints
            if endpoint.remote and endpoint.target and endpoint.session in ("", "default")
        }
        self.reader, self.writer = os.pipe()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)

    def seed(self, agents: Dict[str, List[Agent]]) -> None:
        """Install unconfirmed rows before starting the collector."""
        with self.lock:
            for endpoint in self.endpoints:
                if endpoint.key in agents:
                    self.agents[endpoint.index] = [
                        replace(agent, endpoint=endpoint) for agent in agents[endpoint.key]
                    ]

    def start(self) -> None:
        with self.lock:
            self._extend_fast(time.monotonic())
        for endpoint in self.endpoints:
            self._start_thread(self._poll_remote if endpoint.remote else self._poll_local, (endpoint,))

    def _start_thread(self, target, args: tuple) -> bool:
        def run() -> None:
            try:
                target(*args)
            finally:
                with self.lock:
                    self.threads.discard(threading.current_thread())

        with self.lock:
            if self.stop.is_set():
                return False
            thread = threading.Thread(target=run, daemon=True)
            self.threads.add(thread)
            thread.start()
            return True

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

    def _wake_all(self) -> None:
        for wake in self.wakes.values():
            wake.set()
        for relay in self.relays.values():
            relay.nudge()

    def _extend_fast(self, now: float) -> None:
        if now >= self.fast_until:
            self.fast_window += 1
            if self.local_wake is not None:
                self.local_wake.set()
        self.fast_until = now + LOCAL_FAST_WINDOW_SECONDS

    def touch(self) -> None:
        with self.lock:
            if self.paused_at is None and not self.stop.is_set():
                self._extend_fast(time.monotonic())

    def refresh(self) -> None:
        with self.lock:
            if self.paused_at is None and not self.stop.is_set():
                self._extend_fast(time.monotonic())
                self.refresh_serial += 1
                self._wake_all()

    def pause(self) -> None:
        with self.lock:
            if self.paused_at is not None or self.stop.is_set():
                return
            self.paused_at = time.monotonic()
            self.generation += 1
            self._wake_all()

    def resume(self) -> None:
        with self.lock:
            if self.paused_at is None or self.stop.is_set():
                return
            self.paused_at = None
            self.generation += 1
            self.fast_until = 0.0
            self._extend_fast(time.monotonic())
            changed = bool(self.loaded or self.errors)
            if changed:
                self.loaded.clear()
                self.errors.clear()
                self.version += 1
            self._wake_all()
        if changed:
            self.notify()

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
            threads = tuple(self.threads)
            for process in processes:
                _kill_group(process)
            for conn in self.sockets:
                self._interrupt(conn)
            self._wake_all()
        for thread in threads:
            thread.join()
        for relay in self.relays.values():
            relay.close()
        for process in processes:
            process.wait()

    def snapshot(self) -> Tuple[int, List[Agent], Dict[int, str], set]:
        with self.lock:
            agents = [agent for items in self.agents.values() for agent in items]
            return self.version, agents, dict(self.errors), set(self.loaded)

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
                for line in stream:
                    event = json.loads(line)
                    event = event.get("result", event)
                    event = event.get("event", event)
                    kind = event if isinstance(event, str) else event.get("type")
                    with self.lock:
                        if cancel.is_set() or self.stop.is_set():
                            return
                        self.local_event = max(self.local_event, 1 if kind == "pane.agent_status_changed" else 2)
                        wake.set()
        except (OSError, ValueError):
            pass  # ordinary polling still refreshes the same endpoint
        finally:
            self._close_socket(conn)
            finished.set()

    def _local_request(self, path: str, request: bytes) -> bytes:
        return _socket_request(path, request, self._socket, self._close_socket, self.stop)

    def _cli_snapshot(self, endpoint: Endpoint) -> dict:
        timeout = REMOTE_TIMEOUT_SECONDS if endpoint.remote else LOCAL_TIMEOUT_SECONDS
        output = self._cli([herdr_bin(), *machine_args(endpoint), "api", "snapshot"], timeout)
        return _snapshot_result(json.loads(output))

    def _accepts(self, generation: int, initial: bool) -> bool:
        # The first snapshot can finish into a pause, but not across a resume.
        return not self.stop.is_set() and (
            generation == self.generation
            or (initial and self.paused_at is not None and generation + 1 == self.generation)
        )

    def _current(self, generation: int, initial: bool) -> bool:
        with self.lock:
            return self._accepts(generation, initial)

    def _publish(self, index: int, agents: Optional[List[Agent]], error: Optional[str],
                 generation: int, *, initial: bool = False) -> bool:
        with self.lock:
            if not self._accepts(generation, initial):
                return False
            changed = error != self.errors.get(index)
            if error is None:
                self.errors.pop(index, None)
                if index not in self.loaded:
                    self.loaded.add(index)
                    changed = True
            else:
                self.errors[index] = error
            if agents is not None and agents != self.agents.get(index):
                self.agents[index] = agents
                changed = True
            if changed:
                self.version += 1
        if changed:
            self.notify()
        return True

    def _poll_local(self, endpoint: Endpoint) -> None:
        index = endpoint.index
        wake = self.wakes[index]
        path = os.environ.get("HERDR_SOCKET_PATH")
        subscription = None
        watched = None
        retry_subscription = 0.0

        def watch(agents: List[Agent], paused: bool) -> None:
            nonlocal subscription, watched, retry_subscription
            if not path:
                return
            panes = frozenset(agent.pane_id for agent in agents)
            now = time.monotonic()
            if panes == watched and (paused or now < retry_subscription
                                     or subscription is not None and not subscription[2].is_set()):
                return
            if subscription is not None:
                old_conn, cancel, _ = subscription
                cancel.set()
                self._interrupt(old_conn)
            watched = panes
            retry_subscription = now + LOCAL_SUBSCRIBE_RETRY_SECONDS
            subscription = None
            try:
                conn = self._socket()
            except (OSError, RuntimeError):
                return
            cancel, finished = threading.Event(), threading.Event()
            if self._start_thread(self._watch, (conn, path, panes, wake, cancel, finished)):
                subscription = conn, cancel, finished
            else:
                self._close_socket(conn)

        cached = None
        workspace_ids = set()
        previous = None
        list_failed = -1
        seen_generation = -1
        seen_refresh = 0
        next_snapshot = next_event = next_list = next_paused = 0.0
        while True:
            with self.lock:
                if self.stop.is_set():
                    return
                wake.clear()
                started = time.monotonic()
                generation = self.generation
                paused = self.paused_at is not None
                refresh = self.refresh_serial
                window = self.fast_window
                fast = path and not paused and started < self.fast_until and window != list_failed
                event = self.local_event
                confirm = index not in self.loaded or index in self.errors
                initial = seen_generation == -1
                if paused:
                    if initial:
                        seen_generation = generation
                    full_at = next_paused if initial or event else None
                    initial_watch = self.agents.get(index, []) if watched is None and not initial else None
                else:
                    initial_watch = None
                    if generation != seen_generation:
                        seen_generation = generation
                        next_list = 0.0
                        if cached is None or not fast:
                            next_snapshot = 0.0
                    if refresh != seen_refresh:
                        seen_refresh = refresh
                        next_snapshot = 0.0
                    full_at = next_snapshot
                    if event == 2 or event and not fast:
                        full_at = min(full_at, next_event)
                full = full_at is not None and started >= full_at
                if full or fast and event == 1:
                    self.local_event = 0

            if initial_watch is not None:
                watch(initial_watch, paused)
            if full:
                if paused:
                    next_paused = started + LOCAL_PAUSED_REFRESH_SECONDS
                next_snapshot = started + LOCAL_REFRESH_SECONDS
                next_event = started + LOCAL_MIN_REFRESH_SECONDS
                try:
                    if path:
                        try:
                            snapshot = _snapshot_result(json.loads(self._local_request(path, _SNAPSHOT_REQUEST)))
                        except _FETCH_ERRORS:
                            if not self._current(generation, initial):
                                continue
                            list_failed = window
                            snapshot = self._cli_snapshot(endpoint)
                    else:
                        snapshot = self._cli_snapshot(endpoint)
                    agents = agents_from_snapshot(snapshot, endpoint)
                except Exception as error:  # surfaced in the footer, polling continues
                    self._publish(index, None, str(error) or type(error).__name__, generation, initial=initial)
                    continue
                if self._publish(index, agents, None, generation, initial=initial):
                    if cached is None or cached.get("agents") != snapshot.get("agents"):
                        previous = None
                    cached = snapshot
                    workspace_ids = {item.get("workspace_id") for item in snapshot.get("workspaces") or []}
                    watch(agents, paused)
            elif fast and started >= next_list:
                next_list = started + LOCAL_FAST_REFRESH_SECONDS
                try:
                    raw = self._local_request(path, _AGENT_LIST_REQUEST)
                    if raw == previous:
                        if confirm:
                            self._publish(index, None, None, generation)
                        continue
                    items = json.loads(raw)["result"]["agents"]
                    known = [item for item in items if (item.get("workspace_id")
                             or (item.get("pane_id") or "").partition(":")[0]) in workspace_ids]
                    # Replace only the agent rows; workspace and tab metadata come from the full snapshot.
                    updated = dict(cached, agents=known)
                    agents = agents_from_snapshot(updated, endpoint)
                except _FETCH_ERRORS:
                    list_failed = window
                    next_snapshot = 0.0
                    continue
                if self._publish(index, agents, None, generation):
                    previous = raw
                    cached = updated
                    if len(known) != len(items):
                        next_snapshot = 0.0
                    watch(agents, paused)
            else:
                if fast:
                    full_at = min(full_at, next_list)
                wake.wait(None if full_at is None else max(0.0, full_at - time.monotonic()))

    def _poll_remote(self, endpoint: Endpoint) -> None:
        index = endpoint.index
        wake = self.wakes[index]
        relay = self.relays.get(index)
        seen_generation = -1
        seen_refresh = 0
        next_fetch = 0.0
        relay_synced = idle_closed = False
        while True:
            with self.lock:
                if self.stop.is_set():
                    return
                wake.clear()
                now = time.monotonic()
                generation = self.generation
                paused_at = self.paused_at
                refresh = self.refresh_serial
                fresh = generation != seen_generation
                initial = seen_generation == -1
                if paused_at is not None and not initial:
                    deadline = paused_at + RELAY_IDLE_SECONDS if relay is not None and not idle_closed else None
                else:
                    deadline = now if fresh or refresh != seen_refresh else next_fetch
            if deadline is None or now < deadline:
                wake.wait(None if deadline is None else max(0.0, deadline - time.monotonic()))
                continue
            if paused_at is not None and not initial:
                relay.close()
                relay_synced = False
                idle_closed = True
                continue

            immediate = fresh or refresh != seen_refresh or not relay_synced
            seen_generation, seen_refresh = generation, refresh
            idle_closed = False
            delay = REMOTE_REFRESH_SECONDS
            response = None
            try:
                if relay is not None:
                    response = relay.request("session.snapshot", {}, start=True, force=not relay_synced,
                                             reconnect=fresh and not initial,
                                             wait=0 if immediate else RELAY_REFRESH_SECONDS)
                if response is None:
                    relay_synced = False
                    if not self._current(generation, initial):
                        continue
                    agents = agents_from_snapshot(self._cli_snapshot(endpoint), endpoint)
                else:
                    delay = 0
                    agents = None if response.get("unchanged") else agents_from_snapshot(
                        _snapshot_result(response), endpoint)
                accepted = self._publish(index, agents, None, generation, initial=initial)
                relay_synced = response is not None and (accepted or agents is None and relay_synced)
            except Exception as error:  # surfaced in the footer, polling continues
                relay_synced = False
                delay = FAILED_REFRESH_SECONDS
                self._publish(index, None, str(error) or type(error).__name__, generation, initial=initial)
            next_fetch = time.monotonic() + delay

    def focus(self, agent: Agent) -> Optional[str]:
        """Focus the pane on its own server."""
        endpoint = agent.endpoint
        relay = self.relays.get(endpoint.index)
        response = relay.request("agent.focus", {"target": agent.pane_id}, foreground=True) if relay else None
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
        return None


def attach_argv(pane_id: str, session: str, target: str, control: str = "") -> List[str]:
    """Open a remote agent's terminal in this one; Herdr cannot switch the client to its machine."""
    import shlex

    argv = [
        "ssh", "-t", "-e", "none", "-oBatchMode=yes", "-oConnectTimeout=10",
        "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes", "-oForwardAgent=no",
        "-oForwardX11=no", "-oServerAliveInterval=5", "-oServerAliveCountMax=2",
        "-oLogLevel=ERROR", "-oControlMaster=no",
    ]
    if control:
        argv.extend(("-S", control))
    argv.extend(("--", target, "sh", "-c", shlex.quote(ATTACH_SOURCE), "sh",
                 shlex.quote(pane_id), shlex.quote(session)))
    return argv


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
            snapshot = _snapshot_result(json.loads(_socket_request(
                path, _SNAPSHOT_REQUEST, lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM),
                socket.socket.close)))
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
        self.moved = False
        self.message = ""
        self.waiting: Optional[Endpoint] = None
        self.agents: List[Agent] = []
        self.endpoints_with_rows: set = set()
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
        self.version = -1
        self.waiting = None
        self.set_endpoints(collector.endpoints, machine_error)

    def set_endpoints(self, endpoints: Sequence[Endpoint], error: Optional[str] = None,
                      provisional: bool = False) -> None:
        self.endpoints = endpoints
        self.machine_error = error
        saved = self.view.machine
        self.machine_filter = saved if error is None else None
        if (self.machine_filter is not None and not provisional
                and not any(saved == endpoint.key for endpoint in endpoints)):
            self.message = " saved machine %s is not available" % saved
            self.machine_filter = self.view.machine = None

    def update(self) -> bool:
        """Adopt a collector frame only after draining pending keyboard input."""
        if self.collector is None:
            return False
        version, agents, errors, loaded = self.collector.snapshot()
        first = self.version < 0
        changed = version != self.version or loaded != self.loaded or errors != self.errors
        self.version, self.errors, self.loaded = version, errors, loaded
        if self.waiting and (self.waiting.index in loaded or self.waiting.index in errors):
            self.waiting = None
        if first or agents != self.agents:
            self.set_agents(agents, rebuild=first)
        return changed

    def set_agents(self, agents: List[Agent], rebuild: bool = False) -> None:
        self.agents = agents
        self.endpoints_with_rows = {a.endpoint.index for a in agents}
        self.compute_rows(rebuild=rebuild)
        if self.mode == "projects":
            self.refresh_projects()

    def is_live(self, endpoint: Endpoint) -> bool:
        return endpoint.index in self.loaded and endpoint.index not in self.errors

    def compute_rows(self, reset: bool = False, rebuild: bool = False) -> None:
        view = self.view
        rows = sort_agents(filter_agents(self.agents, view.status, self.query,
                                        self.machine_filter, view.project), view.sort)
        if reset or not self.moved:
            self.position = self.scroll = 0
        elif rows != self.rows and self.rows:
            selected = self.rows[self.position]
            self.position = next((i for i, agent in enumerate(rows)
                                  if agent.pane_id == selected.pane_id and agent.endpoint.key == selected.endpoint.key),
                                 min(self.position, max(0, len(rows) - 1)))
        if rows == self.rows and not rebuild:
            return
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
        self.moved = True
        self.position = max(0, min(len(self.rows) - 1, self.position + delta))

    def jump(self, last: bool) -> None:
        self.moved = True
        self.position = max(0, len(self.rows) - 1) if last else 0

    def filters(self) -> tuple:
        return self.view.status, self.machine_filter, self.view.project, self.query

    def presentation(self) -> tuple:
        return (self.mode, self.filters(), self.searching, self.view.sort, self.position,
                self.project_cursor, self.message, self.waiting, self.focusing)

    def set_filter(self, status: Optional[str]) -> None:
        self.view.status = status
        self.query = ""

    def cycle_machine(self) -> None:
        if self.endpoints:
            keys = [None] + [endpoint.key for endpoint in self.endpoints]
            index = keys.index(self.machine_filter) if self.machine_filter in keys else 0
            self.view.machine = self.machine_filter = keys[(index + 1) % len(keys)]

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
        self.waiting = None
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
        elif key in ENTER_KEYS and self.rows:
            collector = self.collector
            agent = self.rows[self.position]
            if not self.is_live(agent.endpoint):
                if agent.endpoint.index not in self.errors:
                    self.waiting = agent.endpoint
            elif collector is not None:
                self.focusing = agent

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


COLOR_SPECS = (
    ("blocked", curses.COLOR_RED, 31),
    ("done", curses.COLOR_CYAN, 36),
    ("working", curses.COLOR_YELLOW, 33),
    ("accent", curses.COLOR_BLUE, 34),
    ("recap", curses.COLOR_MAGENTA, 35),
    ("error", curses.COLOR_RED, 31),
    ("remote", curses.COLOR_GREEN, 32),
)
BASE_COLORS = {"blocked": curses.A_BOLD, "done": 0, "working": 0, "idle": curses.A_DIM,
               "dim": curses.A_DIM, "accent": curses.A_BOLD, "recap": 0, "error": curses.A_BOLD,
               "remote": curses.A_BOLD}
FRAME_COLORS = {**BASE_COLORS, **{name: BASE_COLORS[name] | sgr for name, _, sgr in COLOR_SPECS}}


def init_colors() -> Dict[str, int]:
    colors = BASE_COLORS.copy()
    if not curses.has_colors():
        colors["blocked"] = 0
        return colors
    curses.start_color()
    try:
        curses.use_default_colors()
        background = -1
    except curses.error:
        background = curses.COLOR_BLACK
    for number, (name, color, _) in enumerate(COLOR_SPECS, start=1):
        curses.init_pair(number, color, background)
        colors[name] |= curses.color_pair(number)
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
        live = picker.is_live(endpoint)
        base = curses.A_REVERSE if i == position else 0
        mask = -1 if live else ~curses.A_BOLD
        if not live:
            base |= curses.A_DIM
        x = min(3, width)
        put(window, y, 0, fit(" " + STATUS_ICONS.get(agent.status, "?") + " ", x),
            base | (colors.get(agent.status, 0) & mask))
        if machine_width and x < width:
            machine_attr = colors["remote"] if endpoint.remote else colors["dim"]
            x = put_column(window, y, x, width, machine_cell(agent), machine_width, base | (machine_attr & mask))
        if x < width:
            x = put_column(window, y, x, width, agent.name, name_width, base | (curses.A_BOLD & mask))
        if x < width:
            x = put_column(window, y, x, width, place(agent), place_width, base | colors["dim"])
        if x < width and agent.recap:
            x = put_column(window, y, x, width, agent.recap, text_width(agent.recap), base | colors["recap"])
        if x < width:
            put(window, y, x, fit(agent.title, width - x), base)

    if not picker.rows:
        if picker.version < 0 or any(e.index not in picker.loaded and e.index not in picker.errors
                                     and e.index not in picker.endpoints_with_rows for e in picker.endpoints):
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
    if picker.waiting is not None:
        return " waiting for " + picker.waiting.label
    parts = []
    if picker.machine_error is not None:
        parts.append("saved machines unavailable: " + picker.machine_error)
    for endpoint in picker.endpoints:
        if endpoint.index in errors:
            parts.append("%s: %s" % (endpoint.label, errors[endpoint.index]))
        elif endpoint.index not in loaded and (endpoint.remote or endpoint.index in picker.endpoints_with_rows):
            parts.append("%s: loading" % endpoint.label)
    if parts:
        return " " + "  ".join(parts)
    if picker.mode == "projects":
        return " j/k move  g/G first/last  Enter select  Esc back"
    if picker.searching:
        return " type to search  Esc clear  Enter focus  ↑↓ move"
    selected = picker.rows[picker.position] if picker.rows else None
    if selected is not None and selected.endpoint.remote:
        return " Enter opens it here from %s, Ctrl+B Q closes it  Esc close" % selected.endpoint.label
    return " j/k move  Enter focus  r refresh  Esc close"


class Frame:
    """A draw target for the shell's one-line ANSI preview."""

    def __init__(self, size: Tuple[int, int]):
        self.size = size

    def getmaxyx(self) -> Tuple[int, int]:
        return self.size

    def erase(self) -> None:
        self.parts = ["\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[0m\x1b[2J"]
        self.attr = 0

    def addstr(self, y: int, x: int, text: str, attr: int) -> None:
        trimmed = text.rstrip(" ")
        padding = len(text) - len(trimmed) if attr & curses.A_REVERSE else 0
        if not trimmed and not padding:
            return
        self.parts.append("\x1b[%d;%dH" % (y + 1, x + 1))
        if attr != self.attr:
            sgr = ["0"]
            for flag, code in ((curses.A_BOLD, "1"), (curses.A_DIM, "2"), (curses.A_REVERSE, "7")):
                if attr & flag:
                    sgr.append(code)
            color = attr & 0xff
            if color:
                sgr.append(str(color))
            self.parts.append("\x1b[" + ";".join(sgr) + "m")
            self.attr = attr
        self.parts.append(trimmed)
        if padding:
            # ECH paints the reversed selection without emitting a row of spaces.
            self.parts.append("\x1b[%dX" % padding if padding >= 5 else " " * padding)

    def refresh(self) -> None:
        self.parts.append("\x1b[0m\x1b[?7h\n")


def store_frame(collector: Collector, size: Optional[Tuple[int, int]] = None) -> None:
    directory = run_dir()
    if directory is None:
        return
    if size is None:
        size, _ = _read_list(directory, size_only=True)
        if size is None:
            return
    state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    picker = Picker(None, load_view(state_dir), usage=load_usage(state_dir))
    picker.set_endpoints(collector.endpoints)
    picker.message = ""
    picker.version, agents, _, _ = collector.snapshot()
    picker.set_agents(agents)
    frame = Frame(size)
    draw(frame, picker, FRAME_COLORS)
    data = "".join(frame.parts).encode("utf-8")
    try:
        with open(os.path.join(directory, "frame"), "rb") as handle:
            if handle.read() == data:
                return
    except OSError:
        pass
    replace_state(directory, "frame", data)


@dataclass
class Source:
    collector: Optional[Collector] = None
    error: Optional[str] = None
    size: Optional[Tuple[int, int]] = None
    view: Optional[View] = None
    focused_project: Optional[str] = None
    attach: Optional[Tuple[str, str]] = None  # SSH target, shell command


class Wakeup:
    """Self-pipe shared by Python signal handlers and startup workers."""

    def __init__(self, poll_size: bool = False):
        self.poll_size = poll_size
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


def terminal_size() -> Optional[Tuple[int, int]]:
    try:
        cols, lines = os.get_terminal_size(0)
        return lines, cols
    except OSError:
        return None


def terminal_lost() -> bool:
    if terminal_size() is None:
        return True
    poller = select.poll()
    poller.register(0, 0)
    return bool(poller.poll(0))  # HUP/ERR are reported even with no events requested.


def serve(window, current: bool, wakeup: Wakeup, process: Optional["subprocess.Popen"],
          source: Source) -> int:
    """Show one popup; the caller retains its collector and releases the terminal."""
    deadline = time.monotonic() + 0.05
    endpoint_result = wakeup.background(load_endpoints, process)
    project_result = wakeup.background(current_project) if current else None
    state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    source.view = view = load_view(state_dir)
    source.size = None
    source.focused_project = None
    source.attach = None
    if current:
        view.machine = view.project = None
    picker = Picker(None, view, usage=load_usage(state_dir))
    collector = source.collector
    cached = load_list() if collector is None else {}
    watchers = [0, wakeup.reader]
    try:
        actual_size = terminal_size()
        if actual_size is None:
            return 0
        if all(actual_size) and actual_size != window.getmaxyx():
            curses.resizeterm(*actual_size)
        curses.curs_set(0)
        window.keypad(True)
        window.timeout(0)
        window.clearok(True)
        colors = init_colors()
        if collector is not None:
            collector.resume()
            picker.attach(collector, source.error)
            watchers.append(collector.fileno())
        elif cached:
            endpoints = sorted((items[0].endpoint for items in cached.values()), key=lambda e: e.index)
            picker.set_endpoints(endpoints, provisional=True)
            if not current:
                picker.version = 0
                picker.set_agents([a for group in cached.values() for a in group])
        ready = []
        last_size = None
        size_check = time.monotonic() + 0.2
        dirty = True
        while not wakeup.stopping:
            if wakeup.reader in ready:
                wakeup.drain()
            now = time.monotonic()
            if wakeup.resized or (wakeup.poll_size and now >= size_check):
                wakeup.resized = False
                size_check = now + 0.2
                actual_size = terminal_size()
                if actual_size is None:
                    break
                if all(actual_size) and actual_size != window.getmaxyx():
                    curses.resizeterm(*actual_size)
            source.size = window.getmaxyx()

            # Read pending keys before adopting updates so Enter uses the displayed row.
            typed = False
            while not wakeup.stopping:
                try:
                    key = window.get_wch()
                except curses.error:
                    break
                typed = True
                if key == curses.KEY_RESIZE:
                    continue
                if collector is not None:
                    collector.touch()
                if key in ENTER_KEYS and (last_size is None or window.getmaxyx()[0] <= 3):
                    continue  # neither agent nor project rows fit
                before = picker.presentation()
                if picker.handle(key) == "close":
                    return 0
                if last_size is not None and before != picker.presentation():
                    draw(window, picker, colors)
                    last_size = window.getmaxyx()
                    dirty = False
            if wakeup.stopping or (0 in ready and not typed and terminal_lost()):
                break

            project_ready = bool(project_result)
            if project_ready:
                picker.view.project = project_result[0]
                if picker.view.project is None:
                    picker.message = " current project unavailable"
                if collector is None and cached:
                    picker.version = 0
                    picker.set_agents([a for group in cached.values() for a in group])
                else:
                    picker.compute_rows(reset=True)
                project_result = None
                dirty = True

            attached = False
            if (endpoint_result and picker.focusing is None
                    and (last_size is not None or not (cached or collector is not None))):
                endpoints, error = endpoint_result.pop()
                if collector is None or (error is None and list(collector.endpoints) != endpoints):
                    previous = collector
                    seeds = cached if previous is None else by_machine(previous.snapshot()[1])
                    collector = Collector(endpoints)
                    collector.seed(seeds)
                    source.collector = collector
                    if previous is not None:
                        watchers.pop()
                        previous.close()
                    watchers.append(collector.fileno())
                    collector.start()
                    cached = {}
                    attached = True
                if attached or error != source.error:
                    source.error = error
                    picker.attach(collector, error)
                    attached = dirty = True
            if collector is not None and (attached or project_ready or watchers[-1] in ready or last_size is None):
                collector.drain()
                if project_result is None:
                    dirty = picker.update() or dirty
                focused, finished = picker.finish_focus()
                if focused is not None:
                    source.focused_project = focused.project
                    endpoint = focused.endpoint
                    if endpoint.remote:
                        import shlex

                        relay = collector.relays.get(endpoint.index)
                        control = str(relay.control) if relay is not None else ""
                        source.attach = (endpoint.target, shlex.join(
                            attach_argv(focused.pane_id, endpoint.session, endpoint.target, control)))
                    return 0
                dirty = dirty or finished

            size = source.size = window.getmaxyx()
            if last_size is not None:
                paint = dirty or size != last_size
            else:
                paint = bool(picker.agents or picker.loaded or picker.errors or time.monotonic() >= deadline)
            if paint:
                draw(window, picker, colors)
                last_size = size
                dirty = False
            next_tick = deadline if last_size is None else None
            if wakeup.poll_size:
                next_tick = size_check if next_tick is None else min(next_tick, size_check)
            timeout = None if next_tick is None else max(0, next_tick - time.monotonic())
            if last_size is not None and endpoint_result and picker.focusing is None:
                timeout = 0
            ready, _, _ = select.select(watchers, [], [], timeout)
    except curses.error:
        if not wakeup.stopping and not terminal_lost():
            raise
    finally:
        if collector is not None:
            collector.pause()
        try:
            curses.flushinp()
        except curses.error:
            pass  # a closed pty can no longer be flushed
    return 0


def finish(source: Source, size: Optional[Tuple[int, int]], current: bool) -> None:
    """Save popup state after curses has released the terminal."""
    state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if source.focused_project is not None:
        record_usage(state_dir, source.focused_project)
        source.focused_project = None
    if not current and source.view is not None:
        save_view(state_dir, source.view)
    if source.collector is not None:
        save_list(source.collector, None if current else size)
        if not current:
            store_frame(source.collector, size)


def run(current: bool, wakeup: Wakeup, process: Optional["subprocess.Popen"], source: Source) -> int:
    try:
        return curses.wrapper(serve, current, wakeup, process, source)
    finally:
        try:
            finish(source, source.size, current)
        finally:
            if source.collector is not None:
                source.collector.close()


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
    source = Source()
    try:
        process = start_machine_list()
        import locale
        locale.setlocale(locale.LC_ALL, "")
        code = run(len(args) == 3, wakeup, process, source)
    except curses.error:
        if not wakeup.stopping and not terminal_lost():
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
    if source.attach is not None:
        script = os.path.join(os.path.dirname(__file__), "open.sh")
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv("/bin/sh", ["/bin/sh", script, "--attach", *source.attach])
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
