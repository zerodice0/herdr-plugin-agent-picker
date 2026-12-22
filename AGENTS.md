# Agent instructions

## Working on this repository

- `open.sh` is the popup entrypoint. It prints the stored frame and hands the terminal to the standby, or runs `python3 -m agent_picker tui`. Every external command there delays the popup by about 1 ms, so use shell builtins (bash 3.2 and dash).
- `agent_picker.py` holds the picker, its drawing, and the data collection.
- `picker_standby.py` is the long-running `[[startup]]` hook that serves popups. It must stay a foreground child of Herdr and end with its server; never detach it.
- `tests/test_agent_picker.py` covers the user-visible ordering, filtering, search, key handling, remembered view, project list, and row text fitting.
- `tests/test_collector.py` covers reading agents over the socket, SSH relay, and CLI, and stopping child processes.
- `tests/test_standby.py` covers the shell handoff and the standby's lifetime.
- `herdr-plugin.toml` declares the `open`, `open-project`, and `standby` actions, the startup hook, and the `picker` and `picker-project` popup panes.
- Use Python 3.9+ and the standard library only; do not add third-party dependencies.
- README is the user-facing contract for keys, ordering, and saved-machine behavior. Update it when behavior changes, and put changes under CHANGELOG's `Unreleased` heading.
- Update `README.md` and `README.ko.md` together; they describe the same behavior in English and Korean.
- Read snapshots and events from `HERDR_SOCKET_PATH`, or through the SSH relay for saved machines, and keep the CLI as the fallback.
- Call the Herdr CLI through `HERDR_BIN_PATH` with argv lists; never run local commands through a shell.

```sh
python3 -m unittest discover -s tests -v
```

## Commit messages

Every commit follows [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/) and is written in English: `<type>[optional scope][!]: <description>`, at most 72 characters, imperative mood, lowercase description, no trailing period. Wrap the body at 72 columns and explain what changed and why.

## Live smoke tests

Popups open on the user's client and `agent focus` moves real focus. Test against an isolated Herdr server (own `HERDR_SOCKET_PATH`, `HERDR_CONFIG_PATH`, and XDG directories) driven through a PTY-hosted client. Focusing an agent on a saved machine changes that remote server's focus; restore it afterwards.
