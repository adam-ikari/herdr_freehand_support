# Freehand Support for Herdr

Makes Herdr treat Freehand as a first-class coding agent: shows `freehand` with `working` / `idle` / `blocked` status in the sidebar and in `herdr agent list`.

## How it works

- Installs a hook into `hooks.on_session_start` in `~/.freehand/config.json`.
- The hook starts a background watcher when a Freehand session starts or switches.
- The watcher follows the session's `log/journal.jsonl` (detects user messages immediately → `working`) and `.state/meta.json` (`idle` → `idle`; `error`/`context_full`/`stopped_*` → `blocked`), reports via `herdr pane report-agent`, and calls `release-agent` when the Freehand process exits.
- State source is always `--source freehand --agent freehand`, with a persisted, incrementing `seq`.

## Install

```sh
herdr plugin link /home/gem/project/herdr_freehand_support
herdr plugin action invoke freehand-support.install
herdr plugin action invoke freehand-support.status
```

New Freehand sessions report automatically afterward. Already-running Freehand sessions take effect after a restart or a new session.

## Uninstall

```sh
herdr plugin action invoke freehand-support.uninstall
herdr plugin unlink freehand-support
```

Removes only the hook entry written by this plugin, preserving other settings and hooks in `~/.freehand/config.json`.

## Verify

```sh
herdr agent list
herdr pane get "$HERDR_PANE_ID"
python3 -m unittest discover -s tests -v
```

Tests cover: idempotent install / uninstall preserving other hooks, interactive and headless session state transitions, `blocked` messages, `resume` arguments and incrementing `seq`, and release on exit.

## Known limitation (Herdr 0.9.5)

`agent_session_id` / `agent_session_path` are only persisted for official `herdr:*` sources (`is_official_agent_source` in `src/agent_resume.rs`), so session references for custom `freehand` sources are not shown in 0.9.5. Status reporting (`working`/`idle`/`blocked`) is unaffected. `resume_argv` (`freehand --resume <session>`) is still reported under hook authority for versions of Herdr that support custom session references.

## License

[MIT](LICENSE)
