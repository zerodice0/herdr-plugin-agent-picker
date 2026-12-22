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
            subscription = (request["params"]["subscriptions"], self.request)
            if server.subscription_gate is None:
                self.reply(response)
                server.subscriptions.put(subscription)
            else:
                server.subscriptions.put(subscription)
                server.subscription_gate.wait()
                self.reply(response)
            try:
                self.rfile.read()
            except ConnectionResetError:
                pass  # the relay may close with an event unread
            return
        gate = server.snapshot_gate
        if method == "session.snapshot":
            server.snapshots += 1
        server.calls.put(request)
        if method == "session.snapshot":
            if gate is not None:
                gate.wait(WAIT * 2)
            response["result"] = {"snapshot": server.data}
        elif method == "agent.list":
            if server.list_error is None:
                response["result"] = {"type": "agent_list", "agents": server.data["agents"]}
            else:
                response["error"] = {"message": server.list_error}
        elif server.focus_error is not None:
            response["error"] = {"message": server.focus_error}
        else:
            response["result"] = {"type": "focused"}
        self.reply(response)

    def reply(self, response):
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


class FakeServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.calls = queue.Queue()
        self.subscriptions = queue.Queue()
        self.data = snapshot()
        self.focus_error = None
        self.snapshot_gate = None
        self.snapshots = 0
        self.list_error = None
        self.subscription_error = False
        self.subscription_gate = None
        super().__init__(path, Handler)


class ObservedCollector(ap.Collector):
    def __init__(self, endpoints):
        super().__init__(endpoints)
        self.published = queue.Queue()

    def _publish(self, index, agents, error, generation, *, initial=False):
        accepted = super()._publish(index, agents, error, generation, initial=initial)
        if accepted:
            self.published.put((index, self.snapshot()[0], error))
        return accepted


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
import json, os, shlex, sys
args = sys.argv[1:]
if args[0] == '-G':
    assert args == ['-G', '--', 'saved-host']
    with open(os.environ['SSH_CONFIG_LOG'], 'a') as log:
        log.write('saved-host\\n')
    if 'FAKE_SSH_CONFIG_FAIL' in os.environ:
        sys.exit('could not read config')
    if 'FAKE_SSH_CONTROL_PATH' in os.environ:
        print('controlpath', os.environ['FAKE_SSH_CONTROL_PATH'])
    print('controlpersist', os.environ.get('FAKE_SSH_CONTROL_PERSIST', 'no'))
    sys.exit()
expected = ['-T', '-oBatchMode=yes', '-oConnectTimeout=10', '-oStrictHostKeyChecking=yes',
            '-oClearAllForwardings=yes', '-oForwardAgent=no', '-oForwardX11=no',
            '-oServerAliveInterval=5', '-oServerAliveCountMax=3']
assert args[:len(expected)] == expected
suffix = args.index('--')
assert args[suffix:-1] == ['--', 'saved-host', 'python3', '-c']
options = args[len(expected):suffix]
assert options in ([], ['-oControlPersist=1']) or (
    len(options) == 3 and options[0] == '-oControlMaster=auto'
    and options[1].startswith('-oControlPath=') and options[2] == '-oControlPersist=1'
)
with open(os.environ['SSH_ARGS_LOG'], 'a') as log:
    log.write(json.dumps(options) + '\\n')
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
            "SSH_ARGS_LOG": str(self.root / "ssh-args.log"),
            "SSH_CONFIG_LOG": str(self.root / "ssh-config.log"),
            "CLI_LOG": str(self.root / "cli.log"),
            "XDG_RUNTIME_DIR": str(self.root.resolve()),
        })
        env.start()
        self.addCleanup(env.stop)
        timings = patch.multiple(ap, LOCAL_REFRESH_SECONDS=60, RELAY_REFRESH_SECONDS=60,
                                 REMOTE_REFRESH_SECONDS=61, FAILED_REFRESH_SECONDS=62,
                                 LOCAL_MIN_REFRESH_SECONDS=0, LOCAL_FAST_WINDOW_SECONDS=0,
                                 LATE_REPLY_SECONDS=60, RELAY_CONTROL_PATH_BYTES=4096)
        timings.start()
        self.addCleanup(timings.stop)

    def executable(self, name, source):
        path = self.root / name
        path.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " -c "
                        + shlex.quote(source) + ' "$@"\n', encoding="utf-8")
        path.chmod(0o700)
        return path

    def server(self, relative_path="herdr.sock", *, hold_subscription=False):
        path = self.root / relative_path
        path.parent.mkdir(exist_ok=True)
        server = FakeServer(str(path))
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        if hold_subscription:
            server.subscription_gate = threading.Event()
            self.addCleanup(server.subscription_gate.set)
        return server

    def collector(self, *endpoints):
        collector = ObservedCollector(endpoints)
        self.addCleanup(collector.close)
        return collector

    def take(self, items):
        return items.get(timeout=WAIT)

    def await_publish(self, collector, expected, *, skip):
        deadline = time.monotonic() + WAIT
        while True:
            update = collector.published.get(timeout=max(0, deadline - time.monotonic()))
            if update != skip:
                self.assertEqual(update, expected)
                return
            self.assertLess(time.monotonic(), deadline)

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

    def test_late_request_is_sent_again_instead_of_waiting_for_herdr(self):
        server = self.server()
        gate = server.snapshot_gate = threading.Event()
        self.addCleanup(gate.set)
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        with patch.object(ap, "LATE_REPLY_SECONDS", 0.2):
            collector = self.collector(LOCAL)
            collector.start()
            server.calls.get(timeout=WAIT)
            server.snapshot_gate = None
            self.assertTrue(select.select([collector], [], [], WAIT)[0])
            self.assertEqual(collector.snapshot()[3], {0})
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
        remote = self.server("remote.sock", hold_subscription=True)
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
        self.assertEqual(sorted(self.take(collector.published)[0] for _ in range(4)), [0, 0, 1, 1])
        self.assertEqual(collector.snapshot()[0], 2)
        # A new fetch on each endpoint proves the previous cycle has finished.
        collector.refresh()
        for server in (local, remote):
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        # The remote poll can also confirm an unchanged snapshot when nudged.
        self.await_publish(collector, (0, 2, None), skip=(1, 2, None))
        self.assertEqual(collector.snapshot()[0], 2)

    def test_socket_and_ssh_failure_fall_back_to_cli(self):
        os.environ["FAKE_SSH_FAIL"] = "1"
        collector = self.collector(LOCAL, REMOTE)
        collector.start()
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

    def test_relay_creates_a_private_control_path(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        relay = self.collector(REMOTE).relays[1]
        self.assertIn("result", relay.request("session.snapshot", {}, start=True))
        path = Path(relay.control)
        self.assertEqual(path.parent, self.root.resolve() / f"herdr-picker-{os.getuid()}")
        self.assertEqual(path.name, f"{os.getpid()}-{REMOTE.index}-1")
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        options = json.loads(Path(os.environ["SSH_ARGS_LOG"]).read_text())
        self.assertEqual(options, ["-oControlMaster=auto", f"-oControlPath={path}", "-oControlPersist=1"])
        relay.close()
        self.assertEqual(relay.control, "")

    def test_relay_preserves_a_user_control_path(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        os.environ["FAKE_SSH_CONTROL_PATH"] = "/user/control/%C"
        log = Path(os.environ["SSH_ARGS_LOG"])
        for persist, expected in (("no", ["-oControlPersist=1"]), ("yes", []), ("30", [])):
            with self.subTest(persist=persist), patch.dict(os.environ, {"FAKE_SSH_CONTROL_PERSIST": persist}):
                relay = self.collector(REMOTE).relays[1]
                self.assertIn("result", relay.request("session.snapshot", {}, start=True))
                self.assertEqual(json.loads(log.read_text().splitlines()[-1]), expected)
                self.assertEqual(relay.control, "")
                relay.close()

    def test_relay_does_not_share_a_too_long_control_path(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        runtime = self.root.resolve() / ("r" * 90)
        runtime.mkdir()
        os.environ["XDG_RUNTIME_DIR"] = str(runtime)
        with patch.object(ap, "RELAY_CONTROL_PATH_BYTES", 86):
            relay = self.collector(REMOTE).relays[1]
            self.assertIn("result", relay.request("session.snapshot", {}, start=True))
            self.assertEqual(json.loads(Path(os.environ["SSH_ARGS_LOG"]).read_text()), [])
            self.assertEqual(relay.control, "")

    def test_ssh_config_failure_does_not_disable_the_relay(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        os.environ["FAKE_SSH_CONFIG_FAIL"] = "1"
        relay = self.collector(REMOTE).relays[1]
        self.assertIn("result", relay.request("session.snapshot", {}, start=True))
        self.assertEqual(json.loads(Path(os.environ["SSH_ARGS_LOG"]).read_text()), [])
        self.assertEqual(relay.control, "")

    def test_dead_relay_falls_back_and_reconnects(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_RETRY_SECONDS", 0):
            collector = self.collector(REMOTE)
            collector.start()
            self.assertEqual(self.take(collector.published), (1, 1, None))
            self.take(server.subscriptions)
            relay = collector.relays[1]
            process, control = relay.process, relay.control
            os.kill(process.pid, signal.SIGKILL)
            process.wait(timeout=WAIT)
            self.assertEqual(self.take(collector.published), (1, 2, None))
            self.assertEqual(collector.snapshot()[1][0].name, "cli-remote")
            self.assertEqual(relay.control, "")
            collector.refresh()
            self.assertEqual(self.take(collector.published), (1, 3, None))
            self.assertEqual(collector.snapshot()[1][0].name, "agent")
            self.assertEqual(len(Path(os.environ["SSH_LOG"]).read_text().splitlines()), 2)
            self.assertEqual(Path(os.environ["SSH_CONFIG_LOG"]).read_text().splitlines(), ["saved-host"])
            self.assertNotEqual(relay.control, control)
            self.assertEqual(Path(relay.control).name, f"{os.getpid()}-{REMOTE.index}-2")
            collector.close()

    def test_remote_status_event_refreshes_and_resubscribes_before_the_poll_deadline(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_REFRESH_SECONDS", 10):
            collector = self.collector(REMOTE)
            collector.start()
            self.assertEqual(self.take(collector.published), (1, 1, None))
            events, subscription = self.take(server.subscriptions)
            self.assertTrue(all({"type": event} in events for event in ap.LOCAL_EVENTS))
            self.assertIn({"type": "pane.agent_status_changed", "pane_id": "w1:p1"}, events)
            self.assertEqual(self.take(collector.published), (1, 1, None))  # subscription acknowledgement
            server.data = snapshot(status="blocked", pane="w1:p3")
            subscription.sendall(b'{"type":"pane.agent_status_changed"}\n')
            self.assertEqual(self.take(collector.published), (1, 2, None))
            self.assertEqual(collector.snapshot()[1][0].status, "blocked")
            events, _ = self.take(server.subscriptions)
            self.assertIn({"type": "pane.agent_status_changed", "pane_id": "w1:p3"}, events)
            self.assertNotIn({"type": "pane.agent_status_changed", "pane_id": "w1:p1"}, events)
            collector.close()

    def test_remote_subscription_rejection_still_polls_without_retrying_in_a_loop(self):
        server = self.server()
        server.subscription_error = True
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_REFRESH_SECONDS", 0.2):
            collector = self.collector(REMOTE)
            collector.start()
            self.assertEqual(self.take(collector.published), (1, 1, None))
            self.assertIsNone(self.take(server.subscriptions))
            self.assertEqual(self.take(collector.published), (1, 1, None))  # rejection data
            server.data = snapshot(status="done")
            self.await_publish(collector, (1, 2, None), skip=(1, 1, None))
            self.assertEqual(collector.snapshot()[1][0].status, "done")
            self.assertEqual(self.take(collector.published), (1, 2, None))
            self.assertTrue(server.subscriptions.empty())
            collector.close()

    def test_relay_focus_interrupts_a_held_poll_and_returns_herdr_error_or_success(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_REFRESH_SECONDS", 10):
            collector = self.collector(REMOTE)
            collector.start()
            self.take(collector.published)
            self.take(server.calls)
            self.take(server.subscriptions)  # held with no event or acknowledgement
            agent = collector.snapshot()[1][0]
            server.focus_error = "Pane is no longer available"
            result = queue.Queue()
            worker = threading.Thread(target=lambda: result.put(collector.focus(agent)), daemon=True)
            worker.start()
            self.assertEqual(self.take(result), server.focus_error)
            request = self.take(server.calls)
            self.assertEqual((request["method"], request["params"]), ("agent.focus", {"target": "w1:p1"}))
            server.focus_error = None
            self.assertIsNone(collector.focus(agent))
            self.assertEqual(self.take(server.calls)["method"], "agent.focus")
            collector.close()

    def test_refresh_interrupts_a_held_remote_poll(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_REFRESH_SECONDS", 10):
            collector = self.collector(REMOTE)
            collector.start()
            self.take(collector.published)
            self.take(server.calls)
            self.take(server.subscriptions)
            server.data = snapshot(status="done")
            collector.refresh()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertEqual(self.take(collector.published), (1, 1, None))  # interrupted poll
            self.assertEqual(self.take(collector.published), (1, 2, None))  # refreshed snapshot
            self.assertEqual(collector.snapshot()[1][0].status, "done")
            collector.close()

    def test_nudge_before_the_write_cancels_the_next_wait(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        relay = self.collector(REMOTE).relays[1]
        self.assertIn("result", relay.request("session.snapshot", {}, start=True))
        server.data = snapshot(status="done")
        relay.nudge()
        result = queue.Queue()

        def poll():
            result.put(relay.request("session.snapshot", {}, start=True, wait=10))

        worker = threading.Thread(target=poll, daemon=True)
        worker.start()
        response = self.take(result)
        self.assertEqual(response["result"]["snapshot"], server.data)

        worker = threading.Thread(target=poll, daemon=True)
        worker.start()
        self.take(server.subscriptions)  # the following request must actually wait
        relay.nudge()
        self.assertTrue(self.take(result)["unchanged"])
        worker.join(WAIT)

    def test_inflight_relay_poll_and_focus_get_their_own_responses(self):
        server = self.server(hold_subscription=True)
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
        self.await_publish(collector, (1, 2, None), skip=(1, 1, None))
        self.assertEqual(collector.snapshot()[1][0].status, "working")
        thread.join(WAIT)

    def test_fast_list_publishes_status_without_a_snapshot_or_unchanged_rebuilds(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        with patch.object(ap, "LOCAL_FAST_WINDOW_SECONDS", WAIT * 2):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertEqual(self.take(server.calls)["method"], "agent.list")
            self.assertEqual(self.take(collector.published), (0, 1, None))
            self.assertEqual(self.take(collector.published), (0, 1, None))
            collector.drain()

            with patch.object(ap, "agents_from_snapshot", wraps=ap.agents_from_snapshot) as parse:
                for _ in range(3):
                    self.assertEqual(self.take(server.calls)["method"], "agent.list")
                parse.assert_not_called()
                self.assertEqual(collector.snapshot()[0], 1)
                self.assertFalse(select.select([collector], [], [], 0)[0])

                server.data = snapshot(status="blocked")
                self.assertEqual(self.take(collector.published), (0, 2, None))
                self.assertEqual(collector.snapshot()[1][0].status, "blocked")
                self.assertTrue(select.select([collector], [], [], WAIT)[0])
                self.assertEqual(server.snapshots, 1)
            collector.close()

    def test_fast_polling_expires_and_touch_starts_it_again(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        with patch.multiple(ap, LOCAL_FAST_WINDOW_SECONDS=0.15, LOCAL_FAST_REFRESH_SECONDS=0.015):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertEqual([self.take(server.calls)["method"] for _ in range(2)], ["agent.list", "agent.list"])
            deadline = time.monotonic() + WAIT
            while True:
                try:
                    self.assertEqual(server.calls.get(timeout=0.2)["method"], "agent.list")
                except queue.Empty:
                    break
                self.assertLess(time.monotonic(), deadline)
            collector.touch()
            self.assertEqual(self.take(server.calls)["method"], "agent.list")
            collector.close()

    def test_fast_list_error_falls_back_for_the_rest_of_the_window(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        server.list_error = "method unavailable"
        with patch.object(ap, "LOCAL_FAST_WINDOW_SECONDS", WAIT * 2):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual([self.take(server.calls)["method"] for _ in range(3)],
                             ["session.snapshot", "agent.list", "session.snapshot"])
            server.list_error = None
            collector.refresh()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            with self.assertRaises(queue.Empty):
                server.calls.get(timeout=0.05)
            collector.pause()
            collector.resume()
            self.assertEqual(self.take(server.calls)["method"], "agent.list")
            collector.close()

    def test_unknown_workspace_waits_for_an_immediate_full_snapshot(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        with patch.object(ap, "LOCAL_FAST_WINDOW_SECONDS", WAIT * 2):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertEqual(self.take(collector.published), (0, 1, None))
            self.assertEqual(self.take(collector.published), (0, 1, None))
            gate = server.snapshot_gate = threading.Event()
            self.addCleanup(gate.set)
            new = snapshot("new workspace", pane="w2:p1")
            new["workspaces"][0]["workspace_id"] = "w2"
            server.data = new
            self.assertEqual(self.take(collector.published), (0, 2, None))
            self.assertEqual(collector.snapshot()[1], [])
            deadline = time.monotonic() + WAIT
            while self.take(server.calls)["method"] != "session.snapshot":
                self.assertLess(time.monotonic(), deadline)
            gate.set()
            self.assertEqual(self.take(collector.published), (0, 3, None))
            self.assertEqual(collector.snapshot()[1][0].workspace, "new workspace")
            collector.close()

    def test_startup_collects_once_even_when_paused_before_or_during_the_first_fetch(self):
        for paused_before_workers in (True, False):
            with self.subTest(paused_before_workers=paused_before_workers), patch.multiple(
                ap, LOCAL_REFRESH_SECONDS=0.02, RELAY_REFRESH_SECONDS=0.02
            ):
                local = self.server(f"startup-{paused_before_workers}-local.sock")
                remote = self.server(f"startup-{paused_before_workers}-remote.sock")
                os.environ["HERDR_SOCKET_PATH"] = local.server_address
                os.environ["FAKE_REMOTE_SOCKET"] = remote.server_address
                local.data = snapshot("live-local", pane="w1:p3")
                remote.data = snapshot("live-remote")
                collector = self.collector(LOCAL, REMOTE)
                collector.seed({
                    endpoint.key: ap.agents_from_snapshot(snapshot("old"), endpoint)
                    for endpoint in (LOCAL, REMOTE)
                })

                release = threading.Event()
                self.addCleanup(release.set)
                if paused_before_workers:
                    start_thread = collector._start_thread

                    def delay_worker(target, args):
                        def run():
                            if release.wait(WAIT):
                                target(*args)
                        return start_thread(run, ())

                    with patch.object(collector, "_start_thread", side_effect=delay_worker):
                        collector.start()
                        collector.pause()
                    release.set()
                else:
                    local.snapshot_gate = remote.snapshot_gate = release
                    collector.start()
                    for server in (local, remote):
                        self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
                    collector.pause()
                    release.set()

                if paused_before_workers:
                    for server in (local, remote):
                        self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
                self.assertEqual({self.take(collector.published)[0] for _ in range(2)}, {0, 1})
                self.assertEqual({agent.name for agent in collector.snapshot()[1]}, {"live-local", "live-remote"})
                self.assertEqual(collector.snapshot()[3], {0, 1})
                events, _ = self.take(local.subscriptions)
                self.assertIn({"type": "pane.agent_status_changed", "pane_id": "w1:p3"}, events)
                process = collector.relays[1].process
                self.assertIsNotNone(process)
                self.assertIsNone(process.poll())
                for server in (local, remote):
                    with self.assertRaises(queue.Empty):
                        server.calls.get(timeout=0.05)
                collector.close()

    def test_startup_snapshot_cannot_confirm_a_new_period_after_resume(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        collector = self.collector(LOCAL)
        seeded = ap.agents_from_snapshot(snapshot("old"), LOCAL)
        collector.seed({LOCAL.key: seeded})

        stale = server.snapshot_gate = threading.Event()
        self.addCleanup(stale.set)
        collector.start()
        self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        fresh = server.snapshot_gate = threading.Event()
        self.addCleanup(fresh.set)
        collector.pause()
        collector.resume()
        stale.set()

        self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        self.assertEqual(collector.snapshot(), (0, seeded, {}, set()))
        fresh.set()
        self.assertEqual(self.take(collector.published), (0, 1, None))
        self.assertEqual(collector.snapshot()[3], {0})

    def test_pause_stops_polling_but_local_events_still_refresh(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        with patch.multiple(ap, LOCAL_REFRESH_SECONDS=0.2, LOCAL_PAUSED_REFRESH_SECONDS=0.05):
            collector = self.collector(LOCAL)
            collector.start()
            self.take(collector.published)
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            _, subscription = self.take(server.subscriptions)
            collector.pause()
            collector.touch()
            collector.refresh()
            with self.assertRaises(queue.Empty):
                server.calls.get(timeout=0.25)

            server.data = snapshot(status="done")
            subscription.sendall(b'{"result":{"event":{"type":"pane.agent_status_changed"}}}\n')
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertEqual(self.take(collector.published), (0, 2, None))
            self.assertEqual(collector.snapshot()[1][0].status, "done")
            with self.assertRaises(queue.Empty):
                server.calls.get(timeout=0.08)
            collector.close()

    def test_pause_without_subscription_does_not_poll(self):
        server = self.server()
        os.environ["HERDR_SOCKET_PATH"] = server.server_address
        server.subscription_error = True
        with patch.object(ap, "LOCAL_REFRESH_SECONDS", 0.2):
            collector = self.collector(LOCAL)
            collector.start()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertIsNone(self.take(server.subscriptions))
            collector.pause()
            with self.assertRaises(queue.Empty):
                server.calls.get(timeout=0.25)
            collector.close()

    def test_resume_keeps_agents_and_unchanged_relay_confirms_them(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.object(ap, "RELAY_REFRESH_SECONDS", 10):
            collector = self.collector(REMOTE)
            collector.start()
            self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
            self.assertEqual(self.take(collector.published), (1, 1, None))
            self.take(server.subscriptions)
            process = collector.relays[1].process
            saved = collector.snapshot()[1]
            collector.pause()
            collector.pause()
            with self.assertRaises(queue.Empty):
                server.calls.get(timeout=0.25)

            gate = server.snapshot_gate = threading.Event()
            self.addCleanup(gate.set)
            with patch.object(ap, "agents_from_snapshot", wraps=ap.agents_from_snapshot) as parse:
                collector.resume()
                collector.resume()
                self.assertEqual(collector.snapshot(), (2, saved, {}, set()))
                self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
                gate.set()
                self.assertEqual(self.take(collector.published), (1, 3, None))
                self.assertEqual(collector.snapshot(), (3, saved, {}, {1}))
                parse.assert_not_called()
            self.assertIs(collector.relays[1].process, process)
            collector.close()

    def test_stale_relay_response_neither_replaces_nor_confirms_resumed_agents(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        collector = self.collector(REMOTE)
        collector.start()
        self.take(server.calls)
        self.take(collector.published)
        saved = collector.snapshot()[1]

        stale = server.snapshot_gate = threading.Event()
        self.addCleanup(stale.set)
        collector.refresh()
        self.take(server.calls)
        server.data = snapshot(status="working")
        fresh = server.snapshot_gate = threading.Event()
        self.addCleanup(fresh.set)
        collector.pause()
        collector.resume()
        stale.set()

        self.assertEqual(self.take(server.calls)["method"], "session.snapshot")
        self.assertEqual(collector.snapshot(), (2, saved, {}, set()))
        fresh.set()
        self.await_publish(collector, (1, 3, None), skip=(1, 1, None))
        self.assertEqual(collector.snapshot()[1][0].status, "working")
        self.assertEqual(collector.snapshot()[3], {1})

    def test_resume_confirms_local_agents_while_the_relay_is_blocked(self):
        local = self.server("local.sock")
        remote = self.server("remote.sock", hold_subscription=True)
        os.environ["HERDR_SOCKET_PATH"] = local.server_address
        os.environ["FAKE_REMOTE_SOCKET"] = remote.server_address
        collector = self.collector(LOCAL, REMOTE)
        collector.start()
        for server in (local, remote):
            self.take(server.calls)
            self.take(collector.published)
        collector.pause()
        gate = remote.snapshot_gate = threading.Event()
        self.addCleanup(gate.set)
        collector.resume()
        self.assertEqual(self.take(remote.calls)["method"], "session.snapshot")
        self.assertEqual(self.take(collector.published), (0, 4, None))
        self.assertEqual(collector.snapshot()[3], {0})
        gate.set()
        self.assertEqual(self.take(collector.published), (1, 5, None))
        self.assertEqual(collector.snapshot()[3], {0, 1})

    def test_resume_replaces_dead_relay_without_waiting_for_retry(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        collector = self.collector(REMOTE)
        collector.start()
        self.take(collector.published)
        process = collector.relays[1].process
        collector.pause()
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=WAIT)
        collector.resume()
        self.assertEqual(self.take(collector.published), (1, 3, None))
        self.assertEqual(collector.snapshot()[1][0].name, "agent")
        self.assertIsNot(collector.relays[1].process, process)

    def test_relay_closes_after_paused_idle_limit_then_reconnects(self):
        server = self.server(hold_subscription=True)
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        with patch.multiple(ap, RELAY_IDLE_SECONDS=0.01, RELAY_REFRESH_SECONDS=10):
            collector = self.collector(REMOTE)
            collector.start()
            self.take(collector.published)
            self.take(server.subscriptions)
            process = collector.relays[1].process
            collector.pause()
            process.wait(timeout=WAIT)
            collector.resume()
            self.assertEqual(self.take(collector.published), (1, 3, None))
            self.assertIsNot(collector.relays[1].process, process)
            collector.close()

    def test_seed_rebinds_rows_without_confirming_them(self):
        endpoint = replace(REMOTE, index=3, label="renamed")
        collector = self.collector(LOCAL, endpoint)
        local = ap.agents_from_snapshot(snapshot(), LOCAL)
        old = ap.agents_from_snapshot(snapshot("old remote"), REMOTE)
        collector.seed({"local": local, REMOTE.key: old, "other-machine": old})
        _, agents, errors, loaded = collector.snapshot()
        self.assertEqual(agents, local + [replace(old[0], endpoint=endpoint)])
        self.assertIs(agents[-1].endpoint, endpoint)
        self.assertIn("renamed", agents[-1].haystack())
        self.assertEqual((errors, loaded), ({}, set()))

    def test_seed_cannot_be_confirmed_by_an_unrelated_relay_snapshot(self):
        server = self.server()
        os.environ["FAKE_REMOTE_SOCKET"] = server.server_address
        collector = self.collector(REMOTE)
        relay = collector.relays[1]
        self.assertIsNotNone(relay.request("session.snapshot", {}, start=True))
        self.assertTrue(relay.request("session.snapshot", {}, start=True)["unchanged"])
        collector.seed({REMOTE.key: ap.agents_from_snapshot(snapshot("old remote"), REMOTE)})
        collector.start()
        self.assertEqual(self.take(collector.published), (1, 1, None))
        self.assertEqual(collector.snapshot()[1][0].name, "agent")
        self.assertEqual(collector.snapshot()[3], {1})

    def test_close_while_paused_cancels_subscription_and_reaps_idle_relay(self):
        local = self.server("local.sock")
        remote = self.server("remote.sock")
        os.environ["HERDR_SOCKET_PATH"] = local.server_address
        os.environ["FAKE_REMOTE_SOCKET"] = remote.server_address
        collector = self.collector(LOCAL, REMOTE)
        collector.start()
        self.take(local.subscriptions)
        self.take(collector.published)
        self.take(collector.published)
        process = collector.relays[1].process
        collector.pause()
        collector.close()
        self.assertEqual((collector.threads, collector.sockets, collector.processes), (set(), set(), set()))
        self.assertIsNotNone(process.returncode)
        self.assertEqual(collector.fileno(), -1)

    def test_close_interrupts_an_inflight_resume_on_both_endpoints(self):
        local = self.server("local.sock")
        remote = self.server("remote.sock", hold_subscription=True)
        os.environ["HERDR_SOCKET_PATH"] = local.server_address
        os.environ["FAKE_REMOTE_SOCKET"] = remote.server_address
        collector = self.collector(LOCAL, REMOTE)
        collector.start()
        for server in (local, remote):
            self.take(server.calls)
            server.snapshot_gate = threading.Event()
            self.addCleanup(server.snapshot_gate.set)
        self.take(collector.published)
        self.take(collector.published)
        collector.pause()
        collector.resume()
        self.take(local.calls)
        self.take(remote.calls)
        closer = threading.Thread(target=collector.close, daemon=True)
        closer.start()
        closer.join(WAIT)
        self.assertFalse(closer.is_alive())
        self.assertEqual((collector.threads, collector.sockets, collector.processes), (set(), set(), set()))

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
