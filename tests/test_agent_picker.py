import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_picker as ap  # noqa: E402

LOCAL = ap.Endpoint(0, "winmini")
REMOTE = ap.Endpoint(1, "rogallyx", "m-1")


def agent(pane, status, seq, endpoint=LOCAL, **fields):
    values = dict(name=pane, workspace="ws", tab="1", recap="", title="", cwd="", project="proj")
    values.update(fields)
    return ap.Agent(endpoint=endpoint, pane_id=pane, status=status, seq=seq, **values)


def panes(agents):
    return [(a.endpoint.label, a.pane_id) for a in agents]


class SortTest(unittest.TestCase):
    def test_attention_sort_groups_by_status_then_oldest_change_first(self):
        agents = [
            agent("idle-old", "idle", 1), agent("working", "working", 5),
            agent("done-new", "done", 9), agent("blocked-new", "blocked", 8),
            agent("done-old", "done", 3), agent("blocked-old", "blocked", 2),
            agent("odd", "unknown", 0), agent("idle-new", "idle", 7),
        ]
        self.assertEqual(
            [a.pane_id for a in ap.sort_agents(agents, "status")],
            ["blocked-old", "blocked-new", "done-old", "done-new", "working",
             "idle-old", "idle-new", "odd"],
        )

    def test_recent_sort_puts_latest_change_first(self):
        agents = [agent("a", "idle", 1), agent("b", "blocked", 9), agent("c", "working", 4)]
        self.assertEqual([a.pane_id for a in ap.sort_agents(agents, "recent")], ["b", "c", "a"])

    def test_per_server_counters_are_not_compared_across_machines(self):
        agents = [
            agent("r-blocked", "blocked", 1, REMOTE), agent("l-blocked", "blocked", 500),
            agent("r-idle", "idle", 2, REMOTE), agent("l-idle", "idle", 900),
        ]
        self.assertEqual(panes(ap.sort_agents(agents, "status")), [
            ("winmini", "l-blocked"), ("rogallyx", "r-blocked"),
            ("winmini", "l-idle"), ("rogallyx", "r-idle"),
        ])
        self.assertEqual(panes(ap.sort_agents(agents, "recent")), [
            ("winmini", "l-idle"), ("winmini", "l-blocked"),
            ("rogallyx", "r-idle"), ("rogallyx", "r-blocked"),
        ])


class FilterTest(unittest.TestCase):
    agents = [
        agent("w1:p1", "blocked", 1, name="🟩 [메인] green-owl", workspace="kidori-cafe"),
        agent("w2:p1", "idle", 2, name="red-fox", recap="질문 대기"),
        agent("w3:p1", "idle", 3, REMOTE, name="blue-koala", title="Fix CI"),
    ]

    def test_status_filter(self):
        self.assertEqual([a.pane_id for a in ap.filter_agents(self.agents, "idle", "")], ["w2:p1", "w3:p1"])
        self.assertEqual(len(ap.filter_agents(self.agents, None, "")), 3)

    def test_query_words_must_all_match_case_insensitively(self):
        self.assertEqual([a.pane_id for a in ap.filter_agents(self.agents, None, "OWL cafe")], ["w1:p1"])
        self.assertEqual(ap.filter_agents(self.agents, None, "owl ci"), [])
        self.assertEqual([a.pane_id for a in ap.filter_agents(self.agents, None, "질문")], ["w2:p1"])
        self.assertEqual([a.pane_id for a in ap.filter_agents(self.agents, None, "rogallyx fix")], ["w3:p1"])

    def test_query_and_status_combine(self):
        self.assertEqual(ap.filter_agents(self.agents, "blocked", "red"), [])


class ViewFilterTest(unittest.TestCase):
    agents = [
        agent("l-done", "done", 1, project="kidori-incense-alchemist", workspace="remake-trip"),
        agent("l-idle", "idle", 2, project="kidori-cafe"),
        agent("l-work", "working", 3, project="kidori-incense-alchemist"),
        agent("r-idle", "idle", 4, REMOTE, project="kidori-incense-alchemist", workspace="ui-overhaul"),
        agent("r-block", "blocked", 5, REMOTE, project="kidori-cafe"),
    ]

    def ids(self, *args, **kwargs):
        return [a.pane_id for a in ap.filter_agents(self.agents, *args, **kwargs)]

    def test_ready_matches_done_and_idle(self):
        self.assertEqual(self.ids("ready", ""), ["l-done", "l-idle", "r-idle"])

    def test_machine_filter_keeps_one_machine(self):
        self.assertEqual(self.ids(None, "", machine="m-1"), ["r-idle", "r-block"])
        self.assertEqual(self.ids(None, "", machine="local"), ["l-done", "l-idle", "l-work"])

    def test_project_and_status_combine_across_machines(self):
        self.assertEqual(self.ids("ready", "", project="kidori-incense-alchemist"), ["l-done", "r-idle"])

    def test_search_matches_project_when_workspace_name_differs(self):
        self.assertEqual(self.ids(None, "alchemist"), ["l-done", "l-work", "r-idle"])


class SnapshotTest(unittest.TestCase):
    def test_rows_use_workspace_and_tab_labels_and_herdr_display_name(self):
        snapshot = {
            "workspaces": [{"workspace_id": "w1", "label": "kidori-cafe"}],
            "tabs": [{"tab_id": "w1:t2", "label": "review"}],
            "agents": [
                {"pane_id": "w1:p3", "workspace_id": "w1", "tab_id": "w1:t2", "agent_status": "done",
                 "state_change_seq": 42, "display_agent": "🟦 [워커] blue-yak", "name": "blue-yak",
                 "tokens": {"recap": "구현 중"}, "terminal_title_stripped": "π > Fix", "cwd": "/w"},
                {"pane_id": "w9:p1", "agent": "codex"},
            ],
        }
        first, second = ap.agents_from_snapshot(snapshot, REMOTE)
        self.assertEqual(
            (first.name, first.workspace, first.tab, first.status, first.seq, first.recap, first.title),
            ("🟦 [워커] blue-yak", "kidori-cafe", "review", "done", 42, "구현 중", "π > Fix"),
        )
        self.assertEqual((second.name, second.workspace, second.status, second.seq), ("codex", "w9", "unknown", 0))
        self.assertIs(first.endpoint, REMOTE)

    def test_project_is_repository_name_or_workspace_label(self):
        snapshot = {
            "workspaces": [
                {"workspace_id": "w2", "label": "remake-trip",
                 "worktree": {"repo_name": "kidori-incense-alchemist", "is_linked_worktree": True}},
                {"workspace_id": "w1", "label": "~", "worktree": None},
            ],
            "agents": [{"pane_id": "w2:p1"}, {"pane_id": "w1:p1"}, {"pane_id": "w7:p1"}],
        }
        linked, home, unknown = ap.agents_from_snapshot(snapshot, LOCAL)
        self.assertEqual((linked.workspace, linked.project), ("remake-trip", "kidori-incense-alchemist"))
        self.assertEqual(home.project, "~")
        self.assertEqual(unknown.project, "w7")


class ProjectRowsTest(unittest.TestCase):
    def test_most_used_first_after_all_projects_and_saved_project_kept(self):
        agents = [
            agent("a", "blocked", 1, project="cafe"),
            agent("b", "done", 2, REMOTE, project="alchemist"),
            agent("c", "idle", 3, project="alchemist"),
            agent("d", "idle", 4, project="zoo"),
        ]
        usage = {"alchemist": (5, 100.0), "zoo": (5, 200.0), "cafe": (1, 300.0)}
        rows = ap.project_rows(agents, usage, keep="gone")
        self.assertEqual([r.name for r in rows], [None, "zoo", "alchemist", "cafe", "gone"])
        self.assertEqual(rows[0].agents, 4)
        self.assertEqual(rows[2].summary(), "2 agents · 1 done · winmini, rogallyx")
        self.assertEqual(rows[4].summary(), "0 agents")


class StateTest(unittest.TestCase):
    def test_view_round_trips(self):
        with tempfile.TemporaryDirectory() as state:
            view = ap.View(sort="recent", status="ready", machine="m-1", project="kidori-cafe")
            ap.save_view(state, view)
            self.assertEqual(ap.load_view(state), view)

    def test_state_round_trips_label_with_lone_surrogate(self):
        with tempfile.TemporaryDirectory() as state:
            view = ap.View(project="project\udcff")
            ap.save_view(state, view)
            self.assertEqual(ap.load_view(state), view)
            ap.record_usage(state, view.project)
            self.assertEqual(ap.load_usage(state)[view.project][0], 1)

    def test_missing_or_broken_state_gives_default_view(self):
        self.assertEqual(ap.load_view(None), ap.View())
        with tempfile.TemporaryDirectory() as state:
            self.assertEqual(ap.load_view(state), ap.View())
            Path(state, "view.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(ap.load_view(state), ap.View())

    def test_invalid_field_falls_back_alone(self):
        with tempfile.TemporaryDirectory() as state:
            Path(state, "view.json").write_text(
                json.dumps({"sort": "bogus", "status": "working", "machine": "", "project": "cafe"}),
                encoding="utf-8")
            self.assertEqual(ap.load_view(state), ap.View(status="working", project="cafe"))

    def test_usage_counts_focuses(self):
        with tempfile.TemporaryDirectory() as state:
            ap.record_usage(state, "cafe")
            ap.record_usage(state, "cafe")
            ap.record_usage(state, "alchemist")
            usage = ap.load_usage(state)
            self.assertEqual((usage["cafe"][0], usage["alchemist"][0]), (2, 1))
            self.assertEqual(os.listdir(state), ["usage.json"])


class PickerKeysTest(unittest.TestCase):
    class FakeCollector:
        def __init__(self, agents, endpoints=(LOCAL,)):
            self.agents = agents
            self.endpoints = list(endpoints)
            self.version = 0
            self.errors = {}
            self.loaded = {e.index for e in self.endpoints}
            self.refreshed = False
            self.focused = []
            self.release_focus = threading.Event()
            self.notified = threading.Event()
            self.focus_error = None

        def snapshot(self):
            return self.version, list(self.agents), dict(self.errors), set(self.loaded)

        def refresh(self):
            self.refreshed = True

        def focus(self, agent):
            self.focused.append(agent)
            self.release_focus.wait()
            return self.focus_error

        def notify(self):
            self.notified.set()

    def picker(self, view=None):
        picker = ap.Picker(self.FakeCollector([
            agent("idle", "idle", 1, name="idle-agent"), agent("blocked", "blocked", 2, name="blocked-agent"),
            agent("done", "done", 3, name="done-agent"),
        ]), view or ap.View())
        picker.update()
        return picker

    def two_machine_picker(self, view=None, machine_error=None):
        picker = ap.Picker(self.FakeCollector([
            agent("l-cafe", "idle", 1, project="cafe"), agent("l-alc", "working", 2, project="alchemist"),
            agent("r-alc", "done", 3, REMOTE, project="alchemist"),
        ], (LOCAL, REMOTE)), view or ap.View(), usage={"alchemist": (3, 1.0)}, machine_error=machine_error)
        picker.update()
        return picker

    def ids(self, picker):
        return [a.pane_id for a in picker.rows]

    def press(self, picker, *keys):
        result = None
        for key in keys:
            result = picker.handle(key)
        return result

    def test_goto_style_status_keys_and_sort_toggle(self):
        picker = self.picker()
        self.assertEqual([a.pane_id for a in picker.rows], ["blocked", "done", "idle"])
        self.press(picker, "i")
        self.assertEqual([a.pane_id for a in picker.rows], ["idle"])
        self.press(picker, "a", "s")
        self.assertEqual([a.pane_id for a in picker.rows], ["done", "blocked", "idle"])

    def test_hangul_jamo_act_as_navigation_keys(self):
        picker = self.picker()
        self.press(picker, "ㅓ")
        self.assertEqual(picker.selected, (0, "done"))
        self.press(picker, "ㅠ")
        self.assertEqual([a.pane_id for a in picker.rows], ["blocked"])

    def test_search_mode_types_letters_and_escape_clears_then_closes(self):
        picker = self.picker()
        self.press(picker, "/", "d", "o", "n")
        self.assertEqual(picker.query, "don")
        self.assertEqual([a.pane_id for a in picker.rows], ["done"])
        self.assertIsNone(self.press(picker, "\x1b"))
        self.assertEqual((picker.query, len(picker.rows)), ("", 3))
        self.assertEqual(self.press(picker, "\x1b"), "close")

    def test_focus_uses_displayed_selection_even_when_current_data_is_empty(self):
        picker = self.two_machine_picker(ap.View(status="done"))
        target = picker.rows[0]
        collector = picker.collector
        self.addCleanup(collector.release_focus.set)
        collector.agents = []
        collector.version += 1
        self.press(picker, "\n")
        self.assertIs(picker.focusing, target)
        self.assertIn("Focusing on rogallyx", ap.footer_text(picker, {}, {0, 1}))
        self.press(picker, "\n")
        picker.update()
        self.assertEqual(picker.rows, [])
        self.press(picker, "\n")
        self.assertEqual(self.press(picker, "\x1b"), "close")
        collector.release_focus.set()
        self.assertTrue(collector.notified.wait(1))
        self.assertEqual(collector.focused, [target])
        self.assertEqual(picker.finish_focus(), (target, True))

    def test_unconfirmed_enter_uses_the_displayed_confirmation(self):
        picker = self.two_machine_picker(ap.View(status="done"))
        collector = picker.collector
        collector.release_focus.set()
        collector.loaded.remove(REMOTE.index)
        picker.update()
        target = picker.rows[0]
        self.assertIn("rogallyx: loading", ap.footer_text(picker, picker.errors, picker.loaded))

        collector.loaded.add(REMOTE.index)  # A reply arrived, but it has not been drawn yet.
        self.assertIsNone(self.press(picker, "\n"))
        self.assertIsNone(picker.focusing)
        self.assertEqual(collector.focused, [])
        self.assertEqual(ap.footer_text(picker, picker.errors, picker.loaded), " waiting for rogallyx")

        self.assertTrue(picker.update())
        self.press(picker, "\n")
        self.assertTrue(collector.notified.wait(1))
        self.assertEqual(picker.finish_focus(), (target, True))

    def test_failed_endpoint_keeps_rows_but_does_not_focus(self):
        picker = self.two_machine_picker(ap.View(status="done"))
        collector = picker.collector
        collector.release_focus.set()
        collector.errors[REMOTE.index] = "disconnected"
        picker.update()
        self.assertIsNone(self.press(picker, "\n"))
        self.assertIsNone(picker.focusing)
        self.assertEqual(collector.focused, [])
        self.assertEqual(self.ids(picker), ["r-alc"])
        self.assertIn("rogallyx: disconnected", ap.footer_text(picker, picker.errors, picker.loaded))

    def test_live_reorder_keeps_first_row_until_movement_then_keeps_agent(self):
        for move, expected in ((False, "idle"), (True, "done")):
            with self.subTest(moved=move):
                picker = self.picker()
                collector = picker.collector
                collector.loaded.clear()
                picker.update()
                if move:
                    self.press(picker, "j")
                collector.agents = [
                    replace(a, status="blocked", seq=0) if a.pane_id == "idle" else a
                    for a in collector.agents
                ]
                collector.loaded.add(LOCAL.index)
                collector.version += 1
                picker.update()
                self.assertEqual(picker.rows[0].pane_id, "idle")
                self.assertEqual(picker.selected, (LOCAL.index, expected))

    def test_focus_failure_allows_retry_and_shows_error(self):
        picker = self.picker()
        collector = picker.collector
        collector.focus_error = "pane closed"
        collector.release_focus.set()
        self.press(picker, "\n")
        self.assertTrue(collector.notified.wait(1))
        self.assertEqual(picker.finish_focus(), (None, True))
        self.assertIsNone(picker.focusing)
        self.assertIn("winmini: pane closed", ap.footer_text(picker, {}, {0}))
        collector.notified.clear()
        collector.focus_error = None
        self.press(picker, "j", "\n")
        self.assertTrue(collector.notified.wait(1))
        self.assertEqual(picker.finish_focus(), (picker.rows[1], True))

    def test_disappearing_selection_preserves_row_position_but_filter_resets_it(self):
        picker = self.two_machine_picker()
        self.press(picker, "j")
        picker.collector.agents = [a for a in picker.collector.agents if a.pane_id != "l-alc"]
        picker.collector.version += 1
        picker.update()
        self.assertEqual(picker.selected, (0, "l-cafe"))
        self.press(picker, "e")
        self.assertEqual(picker.selected, (1, "r-alc"))
        self.press(picker, "j")
        picker.collector.agents = [a for a in picker.collector.agents if a.pane_id != "l-cafe"]
        picker.collector.version += 1
        picker.update()
        self.assertEqual(picker.selected, (1, "r-alc"))

    def test_ready_key_and_jamo(self):
        picker = self.picker()
        self.press(picker, "e")
        self.assertEqual(self.ids(picker), ["done", "idle"])
        self.press(picker, "a", "ㄷ")
        self.assertEqual(picker.view.status, "ready")

    def test_machine_key_cycles_all_local_remote(self):
        picker = self.two_machine_picker()
        seen = []
        for _ in range(3):
            self.press(picker, "m")
            seen.append((picker.view.machine, self.ids(picker)))
        self.assertEqual(seen, [
            ("local", ["l-alc", "l-cafe"]), ("m-1", ["r-alc"]), (None, ["r-alc", "l-alc", "l-cafe"]),
        ])

    def test_clear_key_drops_every_filter_and_search(self):
        picker = self.two_machine_picker(ap.View(status="done", machine="m-1", project="alchemist"))
        self.press(picker, "/", "z")
        self.assertEqual(self.ids(picker), [])
        self.press(picker, "\x1b", "x")
        self.assertEqual((picker.view, picker.query, picker.searching), (ap.View(), "", False))
        self.assertEqual(len(picker.rows), 3)

    def test_project_list_selects_project_across_machines(self):
        picker = self.two_machine_picker()
        self.press(picker, "p")
        self.assertEqual([r.name for r in picker.projects], [None, "alchemist", "cafe"])
        self.press(picker, "j", "\n")
        self.assertEqual((picker.mode, picker.view.project), ("agents", "alchemist"))
        self.assertEqual(self.ids(picker), ["r-alc", "l-alc"])

    def test_project_list_escape_keeps_filter_and_cursor_starts_on_current(self):
        picker = self.two_machine_picker(ap.View(project="cafe"))
        self.press(picker, "ㅔ")
        self.assertEqual(picker.projects[picker.project_cursor].name, "cafe")
        self.press(picker, "k", "\x1b")
        self.assertEqual((picker.mode, picker.view.project), ("agents", "cafe"))

    def test_remote_selection_footer_names_the_machine(self):
        picker = self.two_machine_picker()
        self.assertEqual(ap.machine_cell(picker.rows[0]), "@rogallyx")
        self.assertIn("opens it here from rogallyx", ap.footer_text(picker, {}, {0, 1}))
        self.press(picker, "m")
        self.assertEqual(ap.machine_cell(picker.rows[0]), "winmini")
        self.assertNotIn("rogallyx", ap.footer_text(picker, {}, {0, 1}))

    def test_dividers_mark_every_machine_change(self):
        picker = self.two_machine_picker(ap.View(sort="status"))
        lines = ap.display_lines(picker.rows, True)
        self.assertEqual(
            [("divider:" + ap.machine_label(e)) if a is None else a.pane_id for e, a in lines],
            ["divider:@rogallyx", "r-alc", "divider:winmini", "l-alc", "l-cafe"],
        )
        self.assertEqual([a.pane_id for _, a in ap.display_lines(picker.rows, False)], ["r-alc", "l-alc", "l-cafe"])

    def test_unavailable_saved_machine_is_dropped_with_message(self):
        picker = self.picker(ap.View(machine="m-9"))
        self.assertIsNone(picker.view.machine)
        self.assertIn("m-9", picker.message)

    def test_machine_list_failure_disables_filter_without_forgetting_it(self):
        for key, expected in (("s", "m-1"), ("m", "local"), ("x", None)):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as state:
                picker = self.two_machine_picker(ap.View(machine="m-1"), "list timed out")
                self.assertEqual(len(picker.rows), 3)
                self.assertNotIn("rogallyx", picker.active_filters())
                self.assertIn("saved machines unavailable: list timed out",
                              ap.footer_text(picker, {}, {0, 1}))
                self.press(picker, key)
                ap.save_view(state, picker.view)
                self.assertEqual(ap.load_view(state).machine, expected)


class LayoutTest(unittest.TestCase):
    class Window:
        def __init__(self, height, width):
            self.height = height
            self.width = width

        def getmaxyx(self):
            return self.height, self.width

        def erase(self):
            self.writes = []

        def refresh(self):
            pass

        def addstr(self, row, col, text, attr):
            assert 0 <= row < self.height
            assert 0 <= col < self.width
            assert col + ap.text_width(text) <= self.width
            self.writes.append((row, text))

    colors = dict.fromkeys(("accent", "dim", "recap", "remote", "error"), 0)

    def test_agent_and_project_rows_stay_within_columns_and_rows(self):
        remote = ap.Endpoint(1, "remote-machine-label", "m-1")
        target = agent("r", "done", 1, remote, name="long-agent-name" * 4,
                       workspace="긴작업공간" * 10, project="long-project-name" * 4)
        picker = ap.Picker(PickerKeysTest.FakeCollector([target], (LOCAL, remote)), ap.View())
        picker.update()
        for mode in ("agents", "projects"):
            if mode == "projects":
                picker.open_projects()
            for height, width in ((1, 1), (2, 2), (4, 2), (6, 12), (12, 64)):
                with self.subTest(height=height, width=width, mode=mode):
                    window = self.Window(height, width)
                    ap.draw(window, picker, self.colors)
                    if width == 64:
                        name = target.name if mode == "agents" else target.project
                        self.assertTrue(any(text.startswith(name[:20]) for _, text in window.writes))

    def test_loaded_then_failed_endpoint_does_not_hide_loading(self):
        collector = PickerKeysTest.FakeCollector([], (LOCAL, REMOTE))
        collector.loaded = {LOCAL.index}
        collector.errors = {LOCAL.index: "disconnected"}
        picker = ap.Picker(collector, ap.View())
        picker.update()
        window = self.Window(12, 64)
        ap.draw(window, picker, self.colors)
        self.assertTrue(any("loading…" in text for row, text in window.writes if row == 2))
        collector.loaded.add(REMOTE.index)
        self.assertTrue(picker.update())  # a successful empty response need not change the version
        ap.draw(window, picker, self.colors)
        self.assertTrue(any("no matching agents" in text for row, text in window.writes if row == 2))

    def test_unconfirmed_rows_are_dim_in_all_columns_and_still_count(self):
        class AttributeWindow(self.Window):
            def addstr(self, row, col, text, attr):
                super().addstr(row, col, text, attr)
                self.writes[-1] = (row, text, attr)

        target = agent("remote", "blocked", 1, REMOTE, recap="review", title="shell")
        collector = PickerKeysTest.FakeCollector([target], (LOCAL, REMOTE))
        collector.loaded = {LOCAL.index}
        picker = ap.Picker(collector, ap.View())
        picker.update()
        window = AttributeWindow(8, 80)
        ap.draw(window, picker, self.colors)
        self.assertIn("1/1", window.writes[0][1])
        self.assertIn("rogallyx: loading", window.writes[-1][1])
        cells = [(text.strip(), attr) for row, text, attr in window.writes if row == 3]
        self.assertEqual([text for text, _ in cells], ["!", "@rogallyx", "remote", "ws · 1", "review", "shell"])
        self.assertTrue(all(attr & ap.curses.A_DIM and attr & ap.curses.A_REVERSE for _, attr in cells))

        collector.loaded.add(REMOTE.index)
        collector.errors[REMOTE.index] = "offline"
        picker.update()
        ap.draw(window, picker, self.colors)
        self.assertIn("rogallyx: offline", window.writes[-1][1])
        self.assertTrue(all(attr & ap.curses.A_DIM for row, _, attr in window.writes if row == 3))

    def test_filtered_cached_rows_do_not_make_empty_body_say_loading(self):
        target = agent("remote", "working", 1, REMOTE)
        collector = PickerKeysTest.FakeCollector([target], (LOCAL, REMOTE))
        collector.loaded = {LOCAL.index}
        picker = ap.Picker(collector, ap.View(status="blocked"))
        picker.update()
        window = self.Window(8, 80)
        ap.draw(window, picker, self.colors)
        self.assertTrue(any("no matching agents" in text for row, text in window.writes if row == 2))
        self.assertIn("rogallyx: loading", window.writes[-1][1])


class PreviewStateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = Path(directory.name)
        environment = patch.dict(os.environ, {
            "HERDR_PLUGIN_STATE_DIR": str(state),
            "HERDR_SOCKET_PATH": "/run/user/42/herdr/other.sock",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.directory = state / "run" / "_run_user_42_herdr_other.sock"
        self.local = agent("local", "blocked", 1, name="한글\udcff", title="live\x1b\0\n", cwd="/집/\udcff")
        self.remote = agent("remote", "done", 2, REMOTE, project="다른 프로젝트")
        self.collector = PickerKeysTest.FakeCollector([self.local, self.remote], (LOCAL, REMOTE))

    def test_run_directory_is_scoped_to_socket(self):
        self.assertEqual(Path(ap.run_dir()), self.directory)
        with patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/run/user/42/herdr/main.sock"}):
            self.assertNotEqual(Path(ap.run_dir()), self.directory)
        with patch.dict(os.environ, {"HERDR_SOCKET_PATH": ""}):
            self.assertIsNone(ap.run_dir())

    def test_list_preserves_agent_fields_and_is_private(self):
        ap.save_list(self.collector, (40, 160))
        path = self.directory / "list.json"
        self.assertEqual(ap.load_list(), {"local": [self.local], REMOTE.key: [self.remote]})
        self.assertEqual(json.loads(path.read_bytes())["size"], [40, 160])
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_corrupt_or_foreign_list_is_absent(self):
        self.directory.mkdir(parents=True)
        path = self.directory / "list.json"
        for data in (
            b"{broken",
            b'{"version": 99, "size": [40, 160], "machines": {}}',
            b'{"version": 1, "size": [40, 160], "machines": {"local": [[0, "local", "", ""], [42]]}}',
        ):
            with self.subTest(data=data):
                path.write_bytes(data)
                self.assertEqual(ap.load_list(), {})
                ap.store_frame(self.collector)
                self.assertFalse((self.directory / "frame").exists())

    def test_frame_has_single_line_with_positioned_rows_dividers_and_footer(self):
        path = self.directory / "frame"
        for height, width in ((40, 160), (8, 40)):
            with self.subTest(height=height, width=width):
                ap.save_list(self.collector, (height, width))
                ap.store_frame(self.collector)
                frame = path.read_bytes().decode("utf-8")
                self.assertTrue(frame.startswith("\x1b[?1049h\x1b[?25l\x1b[?7l"))
                self.assertTrue(frame.endswith("\x1b[0m\x1b[?7h\n"))
                self.assertEqual(frame.count("\n"), 1)
                self.assertNotIn("\0", frame)
                self.assertRegex(frame, r"\x1b\[3;1H(?:\x1b\[[0-9;]+m)? ── winmini")
                self.assertRegex(frame, r"\x1b\[4;14H(?:\x1b\[[0-9;]+m)?한글")
                self.assertRegex(frame, r"\x1b\[5;1H(?:\x1b\[[0-9;]+m)? ── @rogallyx")
                self.assertRegex(frame, r"\x1b\[6;14H(?:\x1b\[[0-9;]+m)?remote")
                self.assertRegex(frame, rf"\x1b\[{height};1H(?:\x1b\[[0-9;]+m)? winmini: loading  rogallyx: loading")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        inode = path.stat().st_ino
        ap.store_frame(self.collector)
        self.assertEqual(path.stat().st_ino, inode)

    def test_preset_finish_leaves_the_view_and_frame_size_unchanged(self):
        source = ap.Source(self.collector, view=ap.View(project="saved"))
        ap.finish(source, (40, 160), False)
        path = self.directory / "frame"
        inode = path.stat().st_ino
        frame = path.read_bytes()
        source.view.project = "preset"
        self.collector.agents = [replace(self.remote, title="after preset")]
        ap.finish(source, (8, 40), True)
        self.assertEqual(ap.load_list()[REMOTE.key][0].title, "after preset")
        self.assertEqual(ap.load_view(os.environ["HERDR_PLUGIN_STATE_DIR"]).project, "saved")
        self.assertEqual(json.loads((self.directory / "list.json").read_bytes())["size"], [40, 160])
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(path.read_bytes(), frame)


class ServeTest(unittest.TestCase):
    class Collector(PickerKeysTest.FakeCollector):
        def __init__(self, fd, endpoints, agents=()):
            super().__init__(list(agents), endpoints)
            self.fd = fd
            self.calls = []

        def resume(self):
            self.calls.append("resume")
            self.loaded.clear()

        def pause(self):
            self.calls.append("pause")

        def close(self):
            self.calls.append("close")

        def seed(self, seeds):
            self.calls.append("seed")
            self.agents = [replace(a, endpoint=e) for e in self.endpoints for a in seeds.get(e.key, ())]
            self.loaded.clear()

        def start(self):
            self.calls.append("start")

        def drain(self):
            pass

        def fileno(self):
            return self.fd

        def touch(self):
            self.calls.append("touch")

    class Window(LayoutTest.Window):
        def __init__(self):
            super().__init__(8, 40)
            self.keys = iter(())
            self.frames = []
            self.full_repaint = False

        def get_wch(self):
            try:
                return next(self.keys)
            except StopIteration:
                raise ap.curses.error from None

        def keypad(self, enabled):
            pass

        def timeout(self, ms):
            pass

        def clearok(self, full_repaint):
            self.full_repaint = full_repaint

        def refresh(self):
            self.frames.append(self.writes)

    def test_new_machine_list_replaces_the_collector_after_the_first_frame(self):
        previous_name, next_name = "old-machine", "new-machine"
        first_endpoint = replace(REMOTE, label=previous_name)
        next_endpoint = replace(REMOTE, label=next_name)
        old = self.Collector(20, [LOCAL, first_endpoint], [agent("old-row", "done", 1, first_endpoint)])
        new = self.Collector(21, [LOCAL, next_endpoint])
        source = ap.Source(old)
        window = self.Window()
        wakeup = ap.Wakeup(poll_size=True)
        self.addCleanup(wakeup.close)

        def wait(watchers, writes, errors, timeout):
            self.assertLessEqual(timeout, 0.2)
            if source.collector is new:
                window.keys = iter(("q",))
                return [0], [], []
            self.assertEqual(timeout, 0)
            return [], [], []

        with patch.object(wakeup, "background", return_value=[(new.endpoints, None)]), \
             patch.object(ap, "Collector", return_value=new) as create, \
             patch.object(ap, "terminal_size", return_value=(8, 40)), \
             patch.object(ap, "load_view", return_value=ap.View()), \
             patch.object(ap, "load_usage", return_value={}), \
             patch.object(ap, "init_colors", return_value=LayoutTest.colors), \
             patch.object(ap.curses, "curs_set"), patch.object(ap.curses, "flushinp"), \
             patch.object(ap.select, "select", side_effect=wait):
            self.assertEqual(ap.serve(window, False, wakeup, None, source), 0)
        create.assert_called_once_with([LOCAL, next_endpoint])
        self.assertTrue(window.full_repaint)
        self.assertIn(previous_name, "".join(text for _, text in window.frames[0]))
        self.assertIn(next_name, "".join(text for _, text in window.frames[-1]))
        self.assertEqual(old.calls, ["resume", "close"])
        self.assertEqual(new.calls, ["seed", "start", "touch", "pause"])
        self.assertEqual(new.agents[0].endpoint, next_endpoint)
        self.assertIs(source.collector, new)
        self.assertEqual(source.size, (8, 40))


class AttachTest(unittest.TestCase):
    def test_local_and_remote_shells_preserve_the_chosen_target_pane_and_session(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            for name in ("ssh", "herdr"):
                program = Path(directory, name)
                program.write_text("#!/bin/sh\nprintf '%s\\000' \"$@\"\n")
                program.chmod(0o700)
            env = {"PATH": directory + ":/usr/bin:/bin", "HOME": directory}
            pane, target = "w1:pane's id", "me@far's host"
            for session, control in (("", ""), ("my work's session", "/path to/control's socket")):
                with self.subTest(session=session, control=control):
                    argv = ap.attach_argv(pane, session, target, control)
                    output = subprocess.run(
                        ["/bin/sh", "-c", 'eval "$1"', "sh", shlex.join(argv)],
                        env=env, stdout=subprocess.PIPE, check=True).stdout
                    self.assertEqual(output, b"\0".join(os.fsencode(arg) for arg in argv[1:]) + b"\0")
                    received = os.fsdecode(output).split("\0")[:-1]
                    options = received[:received.index("--")]
                    self.assertIn("-oControlMaster=no", options)
                    if control:
                        self.assertEqual(options[options.index("-S") + 1], control)
                    else:
                        self.assertNotIn("-S", options)
                    remote = received[len(options) + 1:]
                    self.assertEqual(remote[0], target)
                    self.assertEqual(remote[-1], shlex.quote(session))
                    output = subprocess.run(
                        ["/bin/sh", "-c", " ".join(remote[1:])],
                        env=env, stdout=subprocess.PIPE, check=True).stdout
                    expected = ["--session", session] if session else []
                    expected.extend(("agent", "attach", pane, "--takeover"))
                    self.assertEqual(os.fsdecode(output).split("\0"), expected + [""])

    def test_direct_choice_execs_the_shared_view(self):
        target = "me@far's host"
        command = shlex.join(ap.attach_argv("w1:p2", "", target))

        def run(current, wakeup, process, source):
            source.attach = (target, command)
            return 0

        with patch.object(ap, "start_machine_list", return_value=None), \
             patch.object(ap, "run", side_effect=run), \
             patch.object(ap.os, "execv", side_effect=SystemExit(0)) as execv:
            with self.assertRaises(SystemExit):
                ap.main(["tui"])
        execv.assert_called_once_with("/bin/sh", ["/bin/sh", str(Path(ap.__file__).with_name("open.sh")),
                                                "--attach", target, command])


class FitTest(unittest.TestCase):
    def test_wide_characters_are_truncated_by_terminal_cells(self):
        self.assertEqual(ap.fit("🟩 [메인] green-owl", 10), "🟩 [메인]…")
        self.assertEqual(ap.text_width(ap.fit("🟩 [메인] green-owl", 10)), 10)
        self.assertEqual(ap.fit("ab", 4), "ab  ")

    def test_terminal_width_for_marks_format_characters_and_hangul_jamo(self):
        text = "각\ud7b0\ud7ff\u034f\u20dd\u200d"
        self.assertEqual(ap.text_width(text), 2)
        self.assertEqual(ap.fit(text + "abc", 3), text + "…")
        for char in text[1:]:
            self.assertEqual(ap.cell_width(char), 0)

    def test_fit_replaces_terminal_controls_and_surrogates(self):
        text = "A\0\t\r\n\x1b\x7f\x80\ud800Z"
        self.assertEqual(ap.fit(text, 10), "A        Z")
        self.assertEqual(ap.fit(text, 4), "A  …")


if __name__ == "__main__":
    unittest.main()
