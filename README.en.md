# Context Surgeon

[中文说明](README.md)

**Trim Orca and standalone Antigravity sessions locally, keeping the original session ID and the history up to the selected step.**

The engine uses only the standard library. The server listens on `127.0.0.1` and does not upload session data.

> [!WARNING]
> **Windows preview.** Save your work, close the relevant apps and independently back up the full data directories before writing. Restoring a snapshot replaces any shared databases it contains and can undo newer changes in other sessions. **Restore does not back up the current state first.** Start with the [offline tests](#offline-synthetic-tests).

## Features

- **True in-place truncation (dual target)**
  - **Standalone Antigravity**: Trims `.db` (`steps`, `gen_metadata`, `executor_metadata`), `conversation_summaries.db` (`raw_summary` and FTS5 `conversations_fts`), `agyhub_summaries_proto.pb`, `chapter_titles/<id>.pb`, `transcript*.jsonl`, 100 KB `logs/chunks/` slices, and orphan `steps/` directories.
  - **Orca desktop**: Synchronizes truncation across both the underlying Antigravity `.db` and Orca's `agent-session-domain.db` (`journal_items`, `journal_events`, `journal_chat_state`, and related index tables).
- **Zombie-chunk prevention & historical import guard**
  - Rebuilds `logs/chunks/transcript*/` 100 KB slices after every cut or cleanup so deleted turns do not reappear on restart.
  - Audits duplicate transcript steps, orphan step indices, missing dialogue steps, and chunk byte parity. For Orca `continued-outside` entries, a strict guard allows auto-cleanup **only** when the imported block belongs to the active `conv_id` **and** sits at the tail of the journal.
- **Keyword highlight snippets**
  - Flags turns containing refusal/safety markers (e.g., `safety filter`, `policy`, refusal phrases), extracts the matching paragraphs from both replies and thinking traces, and highlights matched terms inline.
- **Snapshot time machine & detached runner**
  - The UI saves a snapshot before truncation or cleanup (default: `~/.context-surgeon/snapshots/`).
  - `engine/detached_runner.py` waits for manual exit or closes the app automatically, with optional relaunch. Automatic shutdown can force-terminate remaining processes after a timeout.
- **Optional read-only translated thinking reader**
  - Silently displays existing Chinese thinking summaries injected via `step_type=101` hooks or stored in local `*cot-zh-fast*/storage.json` caches (no-op when absent).
- **Standalone app window + optional Orca sidebar plugin**
  - Launches in a clean Chrome/Edge `--app=` window with a multi-size icon and automatic UI version detection on refresh (`ui_version`).
  - Includes an `orca-plugin/` sidebar panel (`manifestVersion: 2`, `trusted-worker`).

## Quick Start

### Requirements

- **Python 3.10+** (standard library only)
- **Node.js 22+ and Orca 1.4.248+** (only needed for the optional Orca sidebar plugin)
- **Platform note**: This preview targets **Windows 10/11**. macOS and Linux have path discovery only. Avoid writes on these platforms because process detection is unavailable.

### 1. Launch standalone app window

On Windows, double-click `launch-windows.cmd` or run:

```powershell
python app_launcher.py
```

To create a desktop shortcut with the bundled icon (and register the engine path for the Orca plugin):

```powershell
powershell -ExecutionPolicy Bypass -File .\create-desktop-shortcut.ps1
```

### 2. Run the local Web server directly

```powershell
python server.py
```

Binds strictly to `http://127.0.0.1:18765/` (auto-scans `18765..18785` if busy). Loopback health probes bypass system HTTP proxies automatically. Closing the window may leave the server running. To control its lifetime, start it in the foreground with `python server.py` and press `Ctrl+C` to stop it.

### 3. Install the optional Orca sidebar plugin

Run `app_launcher.py`, `server.py`, or `create-desktop-shortcut.ps1` once so `~/.context-surgeon/runtime.json` records the engine root and Python path, then:

```powershell
orca plugin validate .\orca-plugin --json
orca plugin install .\orca-plugin --json
```

The first install returns `approval_required` with a fingerprint bound to the plugin files and requested capabilities; review them and re-run with `--approve <fingerprint>`.

## Auto-Discovery & Environment Overrides

All paths are discovered dynamically at runtime (env vars → `PATH` / Windows `Uninstall` registry → OS defaults). Optional overrides:

| Variable | Purpose | Default discovery |
| --- | --- | --- |
| `CONTEXT_SURGEON_PYTHON` | Real Python 3 executable | Non-stub `sys.executable` / `PATH` / standard install dirs |
| `CONTEXT_SURGEON_ROOT` | Engine directory for Orca plugin | Sibling directory or `~/.context-surgeon/runtime.json` |
| `CONTEXT_SURGEON_DATA_DIR` | Snapshots, job logs, app profile | `~/.context-surgeon` (or sibling `backups/context-surgeon` if present) |
| `ORCA_USER_DATA_PATH` | Orca user data directory | `%APPDATA%\orca` / `~/Library/Application Support/orca` / `~/.config/orca` |
| `ORCA_CLI_COMMAND` | Orca CLI binary | `orca` on `PATH` |
| `CONTEXT_SURGEON_ORCA_EXE` | Orca desktop executable | Derived from CLI / Windows registry / standard install dirs |
| `ANTIGRAVITY_DATA_DIR` | Standalone Antigravity data dir | `~/.gemini/antigravity` |
| `CONTEXT_SURGEON_ANTIGRAVITY_EXE` | Antigravity desktop executable | Windows registry / standard install dirs / `PATH` |

## Offline Synthetic Tests

The test suite generates 100% synthetic fixtures in a temporary directory and never touches real session data:

```powershell
python tests/test_synthetic_e2e.py
```

## Safety Notes

- An interrupted operation can leave a partial update across files. Check your data and backups before retrying.
- Restore only trusted local snapshots. Restore writes to the original paths in the manifest. It verifies the size and SHA-256 of recorded files before writing, then runs `PRAGMA quick_check` on restored SQLite databases. These checks cannot establish the origin of a snapshot.
- `.gitignore` excludes `*.db`, `*.jsonl`, `*.pb`, `*.log`, and `backups/` so private transcripts are not committed accidentally.

## Acknowledgments

This project is an independent clean-room implementation. Earlier exploration of Antigravity storage edge cases was inspired by [ilyassbourass/antigravity-rewind](https://github.com/ilyassbourass/antigravity-rewind).

## License

[MIT License](LICENSE)
