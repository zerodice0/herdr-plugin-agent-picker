import json
import os
import queue
import select
import shlex
import signal
import socketserver
import sys
import tempfile
import threading
import time
import unittest
import unicodedata
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_picker as ap  # noqa: E402

LOCAL = ap.Endpoint(0, "local")
REMOTE = ap.Endpoint(1, "remote", "m-1", "saved-host", "default")
WAIT = 3


def snapshot(name="agent", status="idle", pane="w1:p1"):
    return {
        "focused_workspace_id": "w1",
        "workspaces": [{"workspace_id": "w1", "label": name}],
        "agents": [{"pane_id": pane, "display_agent": name, "agent_status": status}],
    }


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline()
        if not line:
            return  # the collector closed before sending
        request = json.loads(line)
        server = self.server
        method = request["method"]
        response = {"id": request["id"]}
        if method == "events.subscribe":
            if server.subscription_error:
                self.reply({"id": request["id"], "error": {"message": "subscriptions unavailable"}})
                server.subscriptions.put(None)
                return
            response["result"] = {"type": "subscription_started"}
            self.reply(response)
            server.subscriptions.put((request["params"]["subscriptions"], self.request))
            self.rfile.read()
            return
        server.calls.put(request)
        if method == "session.snapshot":
            if server.snapshot_gate is not None:
                server.snapshot_gate.wait(WAIT)
            response["result"] = {"snapshot": server.data}
        elif server.focus_error is not None:
            response["error"] = {"message": server.focus_error}
        else:
            response["result"] = {"type": "focused"}
        self.reply(response)

    def reply(self, response):
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except BrokenPipeError:
            pass


class FakeServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.calls = queue.Queue()
        self.subscriptions = queue.Queue()
        self.data = snapshot()
        self.focus_error = None
        self.snapshot_gate = None
        self.subscription_error = False
        super().__init__(path, Handler)


class ObservedCollector(ap.Collector):
    def __init__(self, endpoints):
        super().__init__(endpoints)
        self.published = queue.Queue()
        self.fetched = queue.Queue()

    def _fetch(self, endpoint):
        payload = super()._fetch(endpoint)
        self.fetched.put((endpoint.index, payload[1]))
        return payload

    def _publish(self, index, agents, error):
        super()._publish(index, agents, error)
        self.published.put((index, self.snapshot()[0], error))


CLI = """
import json, os, sys
args = sys.argv[1:]
remote = args[:1] == ['--machine']
if remote:
    args = args[2:]
if args == ['api', 'snapshot']:
    name = 'cli-remote' if remote else 'cli-local'
    print(json.dumps({'result': {'snapshot': {
        'focused_workspace_id': 'w1',
        'workspaces': [{'workspace_id': 'w1', 'label': name}],
        'agents': [{'pane_id': 'w1:p2', 'display_agent': name}],
    }}}))
elif args == ['machine', 'list', '--json']:
    if 'FAKE_MACHINES' not in os.environ:
        sys.exit('Error: could not list saved machines')
    print(os.environ['FAKE_MACHINES'])
elif args[:2] in (['agent', 'focus'], ['notification', 'show']):
    with open(os.environ['CLI_LOG'], 'a') as log:
        log.write(json.dumps(args) + '\\n')
else:
    sys.exit('unexpected CLI command')
"""

SSH = """
import os, shlex, sys
expected = ['-T', '-oBatchMode=yes', '-oConnectTimeout=10', '-oStrictHostKeyChecking=yes',
            '-oClearAllForwardings=yes', '-oForwardAgent=no', '-oForwardX11=no',
            '--', 'saved-host', 'python3', '-c']
assert sys.argv[1:-1] == expected
if 'FAKE_SSH_FAIL' in os.environ:
    sys.exit('could not connect')
os.environ.pop('HERDR_SOCKET_PATH', None)
if 'FAKE_REMOTE_CONFIG' in os.environ:
    os.environ['XDG_CONFIG_HOME'] = os.environ['FAKE_REMOTE_CONFIG']
else:
    os.environ['HERDR_SOCKET_PATH'] = os.environ['FAKE_REMOTE_SOCKET']
with open(os.environ['SSH_LOG'], 'a') as log:
    log.write(str(os.getpid()) + '\\n')
print('Login banner\\nNo line break: ', end='', flush=True)
os.execv(sys.executable, [sys.executable, '-c', shlex.split(sys.argv[-1])[0]])
"""

GRANDCHILD = """
import os, signal
if os.fork() == 0:
    signal.alarm(8)
    with open(os.environ['CHILD_FIFO'], 'wb', buffering=0) as ready:
        ready.write(b'!')
        signal.pause()
os._exit(0)
"""


class CollectorTest(unittest.TestCase):
    def setUp(self):
        # Relative socket paths stay below macOS's Unix-socket length limit.
        temp = tempfile.TemporaryDirectory(prefix=".picker-test-", dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.relpath(temp.name))
        self.cli = self.executable("fake-herdr", CLI)
        self.executable("ssh", SSH)
        env = patch.dict(os.environ, {
            "HERDR_BIN_PATH": str(self.cli.resolve()),
            "HERDR_SOCKET_PATH": str(self.root / "missing.sock"),
            "PATH": str(self.root.resolve()) + os.pathsep + os.environ.get("PATH", ""),
            "SSH_LOG": str(self.root / "ssh.log"),
            "CLI_LOG": str(self.root / "cli.log"),
        })
        env.start()
        self.addCleanup(env.stop)
        timings = patch.multiple(ap, LOCAL_REFRESH_SECONDS=60, RELAY_REFRESH_SECONDS=60,
                                 REMOTE_REFRESH_SECONDS=61, FAILED_REFRESH_SECONDS=62,
                                 LOCAL_MIN_REFRESH_SECONDS=0)
        timings.start()
        self.addCleanup(timings.stop)

    def executable(self, name, source):
        path = self.root / name
        path.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -c "
                        + shlex.quote(source) + ' "$@"\n', encoding="utf-8")
        path.chmod(0o700)
        return path

    def server(self, relative_path="herdr.sock"):
        path = self.root / relative_path
        path.parent.mkdir(exist_ok=True)
        server = FakeServer(str(path))
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def collector(self, *endpoints):
        collector = ObservedCollector(endpoints)
        self.addCleanup(collector.close)
        return collector

    def take(self, items):
        return items.get(timeout=WAIT)

    def test_local_socket_events_refresh_and_resubscribe(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        collector = self.collector(LOCAL)
        collector.start()
        self.assertEqual(self.take(collector.published), (0, 1, None))
        self.assertTrue(select.select([collector], [], [], WAIT)[0])
        collector.drain()
        events, subscription = self.take(server.subscriptions)
        self.assertIn({"type": "pane.agent_status_changed", "pane_id": "w1:p1"}, events)
        self.assertNotIn("pane.updated", [event["type"] for event in events])
        server.data = snapshot(status="blocked", pane="w1:p3")
        subscription.sendall(b'{"type":"pane.agent_status_changed"}\n')
        self.assertTrue(select.select([collector], [], [], WAIT)[0])
        self.assertEqual(self.take(collector.published), (0, 2, None))
        self.assertEqual(collector.snapshot()[1][0].status, "blocked")
        events, _ = self.take(server.subscriptions)
        self.assertIn({"type": "pane.agent_status_changed", "pane_id": "w1:p3"}, events)
        self.assertEqual(ap.current_project(), "agent")
        collector.close()
        collector.notify()
        collector.drain()

    def test_subscription_failure_still_polls_without_retrying_in_a_loop(self):
        server = self.server()
        server.subscription_error = True
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        with patch.multiple(ap, LOCAL_REFRESH_SECONDS=0.05, LOCAL_SUBSCRIBE_RETRY_SECONDS=60):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual(self.take(collector.published), (0, 1, None))
            self.assertIsNone(self.take(server.subscriptions))
            server.data = snapshot(status="blocked")
            deadline = time.monotonic() + WAIT
            while True:
                update = collector.published.get(timeout=max(0, deadline - time.monotonic()))
                if update != (0, 1, None):
                    break
                self.assertLess(time.monotonic(), deadline)
            self.assertEqual(update, (0, 2, None))
            self.assertTrue(server.subscriptions.empty())
            collector.close()

    def test_initial_empty_snapshot_counts_as_loaded(self):
        server = self.server()
        server.data = {"agents": []}
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        collector = self.collector(LOCAL)
        collector.start()
        self.assertTrue(select.select([collector], [], [], WAIT)[0])
        self.assertEqual(collector.snapshot(), (1, [], {}, {0}))
        collector.drain()
        self.assertFalse(select.select([collector], [], [], 0)[0])
        collector.notify()
        self.assertTrue(select.select([collector], [], [], 0)[0])

    def test_refresh_during_fetch_reaches_each_endpoint_without_bumping_version(self):
        local = self.server("local.sock")
        remote = self.server("remote.sock")
        os.environ["HERDR_SOCKET_PATH"] = local.server_address
        os.environ["FAKE_REMOTE_SOCKET"] = remote.server_address
        local.snapshot_gate = threading.Event()
        remote.snapshot_gate = threading.Event()
        collector = self.collector(LOCAL, REMOTE)
        collector.start()
        self.assertEqual(self.take(local.calls)["method"], "session.snapshot")
        self.assertEqual(self.take(remote.calls)["method"], "session.snapshot")
        collector.refresh()
        local.snapshot_gate.set()
        remote.snapshot_gate.set()
        for server in (local, remote):
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        self.assertEqual(sorted(self.take(collector.published)[0] for _ in range(3)), [0, 0, 1])
        self.assertEqual(collector.snapshot()[0], 2)
        # A new fetch on each endpoint proves the previous cycle has finished.
        collector.refresh()
        for server in (local, remote):
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        self.assertEqual(self.take(collector.published), (0, 2, None))
        self.assertEqual(collector.snapshot()[0], 2)

    def test_socket_and_ssh_failure_fall_back_to_cli(self):
        os.environ["FAKE_SSH_FAIL"] = "1"
        collector = self.collector(LOCAL, REMOTE)
        collector.start()
        self.assertEqual({self.take(collector.fetched), self.take(collector.fetched)}, {(0, 60), (1, 61)})
        self.take(collector.published)
        self.take(collector.published)
        self.assertEqual({agent.name for agent in collector.snapshot()[1]}, {"cli-local", "cli-remote"})
        self.assertEqual(ap.current_project(), "cli-local")

    def test_relay_accepts_banner_and_uses_remote_config_socket(self):
        server = self.server("herdr/herdr.sock")
        os.environ["FAKE_REMOTE_CONFIG"] = str(self.root)
        server.data = dict(snapshot("herdr-picker: in a title"), panes=[{"not": "needed"}])
        collector = self.collector(REMOTE)
        first = collector.relays[1].request("session.snapshot", {}, start=True)
        self.assertNotIn("panes", first["result"]["snapshot"])
        self.assertEqual(collector.relays[1].request("session.snapshot", {}, start=True)["unchanged"], True)
        self.assertEqual(len(Path(os.environ["SSH_LOG"]).read_text().splitlines()), 1)

    def test_dead_relay_falls_back_and_reconnects(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_RETRY_SECONDS", 0):
            collector = self.collector(REMOTE)
            collector.start()
            self.assertEqual(self.take(collector.published), (1, 1, None))
            log = Path(os.environ["SSH_LOG"])
            os.kill(int(log.read_text()), signal.SIGKILL)
            collector.refresh()
            self.assertEqual(self.take(collector.published), (1, 2, None))
            self.assertEqual(collector.snapshot()[1][0].name, "cli-remote")
            collector.refresh()
            self.assertEqual(self.take(collector.published), (1, 3, None))
            self.assertEqual(collector.snapshot()[1][0].name, "agent")
            self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_relay_focus_returns_herdr_error_and_only_success_shows_toast(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        collector = self.collector(REMOTE)
        collector.start()
        self.take(collector.published)
        self.take(server.calls)
        agent = collector.snapshot()[1][0]
        server.focus_error = "Pane is no longer available"
        self.assertEqual(collector.focus(agent), server.focus_error)
        request = self.take(server.calls)
        self.assertEqual((request["method"], request["params"]), ("agent.focus", {"target": "w1:p1"}))
        log = Path(os.environ["CLI_LOG"])
        self.assertFalse(log.exists())
        server.focus_error = None
        self.assertIsNone(collector.focus(agent))
        self.assertEqual(self.take(server.calls)["method"], "agent.focus")
        self.assertEqual(json.loads(log.read_text())[:3], ["notification", "show", "remote: agent"])

    def test_inflight_relay_poll_and_focus_get_their_own_responses(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        collector = self.collector(REMOTE)
        collector.start()
        self.take(collector.published)
        self.take(server.calls)
        agent = collector.snapshot()[1][0]
        gate = server.snapshot_gate = threading.Event()
        collector.refresh()
        self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        server.data = snapshot(status="working")
        server.focus_error = "Cannot focus pane"
        focus_result = queue.Queue()
        focusing = threading.Event()

        def focus():
            focusing.set()
            focus_result.put(collector.focus(agent))

        thread = threading.Thread(target=focus, daemon=True)
        thread.start()
        try:
            self.assertTrue(focusing.wait(WAIT))
        finally:
            gate.set()
        self.assertEqual(self.take(focus_result), server.focus_error)
        self.assertEqual(self.take(collector.published), (1, 2, None))
        self.assertEqual(collector.snapshot()[1][0].status, "working")
        thread.join(WAIT)

    def test_machine_list_reports_errors_and_loads_saved_target(self):
        endpoints, error = ap.load_endpoints(ap.start_machine_list())
        self.assertEqual(len(endpoints), 1)
        self.assertEqual(error, "could not list saved machines")
        os.environ["FAKE_MACHINES"] = json.dumps([
            {"id": "m-1", "label": "remote", "enabled": True, "target": "saved-host", "session": "default"},
            {"id": "m-2", "enabled": False},
        ])
        endpoints, error = ap.load_endpoints(ap.start_machine_list())
        self.assertIsNone(error)
        self.assertEqual(endpoints[1:], [REMOTE])

    def test_nfc_search_project_grouping_and_replace(self):
        name = "한글 Café"
        decomposed = unicodedata.normalize("NFD", name)
        first, = ap.agents_from_snapshot(snapshot(decomposed), LOCAL)
        second, = ap.agents_from_snapshot(snapshot(name), REMOTE)
        self.assertEqual((first.name, first.workspace, first.project), (name, name, name))
        self.assertEqual(ap.filter_agents([first, second], None, "한글 café", project=name), [first, second])
        updated = replace(first, name="new cafe")
        self.assertNotEqual(updated, first)
        self.assertIn("new cafe", updated.haystack())
        self.assertEqual({first, replace(first)}, {first})

    def grandchild_fifo(self):
        path = self.root / "child.fifo"
        os.mkfifo(path)
        os.environ["CHILD_FIFO"] = str(path)
        os.environ["HERDR_BIN_PATH"] = str(self.executable("with-child", GRANDCHILD).resolve())
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        return fd

    def fifo_byte(self, fd):
        self.assertTrue(select.select([fd], [], [], WAIT)[0], "grandchild did not start or did not close its pipe")
        return os.read(fd, 1)

    def test_timeout_kills_grandchild_even_after_parent_exit(self):
        fd = self.grandchild_fifo()
        with patch.object(ap, "LOCAL_TIMEOUT_SECONDS", 0.5):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual(self.fifo_byte(fd), b"!")
            self.assertEqual(self.take(collector.published), (0, 1, "timed out"))
            self.assertEqual(self.fifo_byte(fd), b"")

    def test_close_kills_grandchild_even_after_parent_exit(self):
        fd = self.grandchild_fifo()
        collector = self.collector(LOCAL)
        collector.start()
        self.assertEqual(self.fifo_byte(fd), b"!")
        collector.close()
        self.assertEqual(self.fifo_byte(fd), b"")

    def test_spawn_racing_close_is_cleaned_up(self):
        fd = self.grandchild_fifo()
        spawned = threading.Event()
        real_spawn = ap._spawn

        def spawn(*args, **kwargs):
            process = real_spawn(*args, **kwargs)
            spawned.wait(WAIT)
            return process

        with patch.object(ap, "_spawn", spawn):
            collector = self.collector(LOCAL)
            collector.start()
            closer = threading.Thread(target=collector.close, daemon=True)
            try:
                self.assertEqual(self.fifo_byte(fd), b"!")
                closer.start()
            finally:
                spawned.set()
            self.assertEqual(self.fifo_byte(fd), b"")
            closer.join(WAIT)
            self.assertFalse(closer.is_alive())


if __name__ == "__main__":
    unittest.main()
