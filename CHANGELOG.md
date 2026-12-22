# Changelog

All notable changes to this project are documented here.

## [Unreleased]

## [0.4.3] - 2026-12-23

- Go straight to an agent on another machine when Herdr supports the `client.agent.focus` request. Herdr 0.9.5 does not, so there the picker still shows a toast naming the machine to select in the sidebar.

## [0.4.2] - 2026-12-23

- Stop opening an agent on another machine inside the popup. Enter focuses it on its machine, closes the picker, and shows a toast naming the machine to select in the sidebar. The view inside the popup sent every key, including `Esc`, to the agent, so only `Ctrl+B` `Q` closed it.

## [0.4.1] - 2026-12-22

- Replace the ready picker process of the previous version when `Keep agent picker ready` runs after an update. The old process kept running, so popups stayed on the slower path until the Herdr server restarted.

## [0.4.0] - 2026-12-22

- Open an agent on another machine inside the popup when Enter is pressed, instead of only focusing it there and asking you to select the machine in the sidebar. `Ctrl+B` `Q` closes it.
- Open that view over the SSH connection the list already uses, and without starting Python, so it no longer waits for a new login. A `ControlPath` in your SSH config is respected.
- Show state changes on saved machines when Herdr reports them instead of at the next one-second read.

## [0.3.0] - 2026-12-22

- Open with the last known list of every machine, dimmed until each machine has answered, instead of showing `loading…`. Enter does nothing on a dimmed row.
- Keep one picker process ready per Herdr server through a startup hook, so the live list follows within milliseconds. After an install or update, restart the Herdr server or run the new `Keep agent picker ready` action once.
- Show local state changes almost at once while the popup is in use.
- Read saved machines every second over one SSH connection that stays open between popups, and focus remote agents over it. Machines without `python3` or with a named session keep using `herdr --machine`.
- Focus the agent that was selected on screen when Enter was pressed, even if it leaves the filtered list at that moment; this could focus another agent or crash the picker.
- Keep the cursor in place when the selected agent disappears from the list.
- Show that a focus is in progress and let `Esc` close the picker meanwhile.
- Keep the remembered machine filter when `herdr machine list` fails, and show the reason.
- Stop leftover `ssh` processes when a machine times out or the picker closes.
- Save the view when the popup is closed by a signal, and close on `Ctrl+C` without a traceback.
- Cut rows at the right edge of narrow popups instead of wrapping into the next line, and align text with combining characters.
- Match typed Hangul against names that macOS stores in decomposed form.
- Refresh every machine on `r`, including one that is being read at that moment.

## [0.2.1] - 2026-12-21

- Mark the machine when saved machines are listed: a divider naming the machine wherever the list moves to another machine, and a machine column with `@<label>` in bold green for other machines and the local label dimmed. While a remote agent is selected, the footer says which machine Enter focuses it on and that the client still needs that machine selected in the sidebar.

## [0.2.0] - 2026-11-22

- Remember the sort order and the state, machine, and project filters in `view.json` under the plugin state directory, and reopen the picker with them. The search text is not remembered.
- Add `e` to show finished agents (done and idle), `m` to cycle the machine filter, `p` to open a project list, and `x` to clear every filter, plus the jamo `ㄷ`, `ㅡ`, `ㅔ`, and `ㅌ`.
- Group agents into projects by git repository name, or workspace name outside git, so linked worktrees and the same repository on other machines appear together; the project is also searchable.
- Order the project list by how often the picker focused an agent in each project, stored in `usage.json`.
- Highlight active filters in the header and suggest `x` when filters hide every agent.
- Add the `open-project` action, which opens the picker filtered to the project of the focused workspace without changing the remembered view.
- Run the Python 3.9 CI job on Ubuntu 24.04, because the latest Ubuntu image has no Python 3.9 build.

## [0.1.0] - 2026-11-17

- Add a popup agent picker that lists agent panes as blocked, done, working, then idle, oldest state change first within each group, with a recent order toggle.
- Add Goto-style keys: `j`/`k` movement, `b`/`w`/`i`/`d`/`a` state filters, `/` word search, `s` sort toggle, `Enter` to focus, and `Esc` to close, plus Korean 2-set jamo equivalents.
- List agents on enabled saved machines alongside local agents, show per-machine errors in the footer, and toast the machine name after focusing a remote agent.
