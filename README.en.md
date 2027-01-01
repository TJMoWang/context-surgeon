# Context Surgeon

[中文说明](README.md)

**Inspect and trim Antigravity and Codex sessions locally, standalone or through the Orca sidebar.** Choose the last turn to keep and preview what would change.

The engine uses only the standard library. The server listens on `127.0.0.1`. Optional AI review is off by default. If enabled, it sends excerpts to the configured model endpoint after confirmation.

> [!WARNING]
> **Windows preview.** Save your work, close the relevant apps and independently back up the full data directories before writing. Restoring a snapshot replaces any shared databases it contains and can undo newer changes in other sessions. **Restore does not back up the current state first.** Start with the [offline tests](#offline-synthetic-tests).

## Features

### Codex sessions

- **Fork** creates a new thread through the selected turn and leaves the original intact. Start here to explore a different direction.
- **Trim in place** removes later turns. The tool checks the preview against the current thread. If the thread is busy, a goal is active or the history has changed, stop and refresh. Select the backup option before trimming to keep a full branch.
- **Codex in Orca** can also trim the associated chat journal. Sync takes an Orca database snapshot first. That snapshot cannot restore the Codex thread. The two writes can finish separately, so inspect both sides after an interruption.
- Operations use the local Codex App Server. The tool does not edit Codex JSONL or SQLite files directly. **Neither operation undoes changes to code, files or external systems.**

### Antigravity sessions

- **In-place truncation**
  - **Standalone Antigravity**: Trims `.db` (`steps`, `gen_metadata`, `executor_metadata`), `conversation_summaries.db` (`raw_summary` and FTS5 `conversations_fts`), `agyhub_summaries_proto.pb`, `chapter_titles/<id>.pb`, `transcript*.jsonl`, 100 KB `logs/chunks/` slices, and orphan `steps/` directories.
  - **Orca desktop**: Synchronizes truncation across both the underlying Antigravity `.db` and Orca's `agent-session-domain.db` (`journal_items`, `journal_events`, `journal_chat_state`, and related index tables).
- **Zombie-chunk prevention & historical import guard**
  - Rebuilds `logs/chunks/transcript*/` 100 KB slices after every Antigravity cut or cleanup so deleted turns do not reappear on restart.
  - Audits duplicate transcript steps, orphan step indices, missing dialogue steps, and chunk byte parity. For Orca `continued-outside` entries, a strict guard allows auto-cleanup **only** when the imported block belongs to the active `conv_id` **and** sits at the tail of the journal.
- **Keyword highlight snippets**
  - Flags turns containing explicit refusal, soft-refusal, and boundary-disclaimer markers (e.g., `safety filter`, `policy`, `no real feelings`, `healthy boundaries`, `seek professional help`, and Chinese equivalents, plus reasoning-trace evasion cues), extracts matching paragraphs from both replies and thinking traces, and highlights matched terms inline for review.
- **Snapshot time machine & detached runner**
  - The UI saves a snapshot before Antigravity truncation or cleanup (default: `~/.context-surgeon/snapshots/`).
  - `engine/detached_runner.py` waits for manual exit or closes the app automatically, with optional relaunch. Automatic shutdown can force-terminate remaining processes after a timeout.
- **Optional read-only translated thinking reader**
  - Silently displays existing Chinese thinking summaries injected via `step_type=101` hooks or stored in local `*cot-zh-fast*/storage.json` caches (no-op when absent).
- **Standalone app window + optional Orca sidebar plugin**
  - Launches in a clean Chrome/Edge `--app=` window with a multi-size icon and automatic UI version detection on refresh (`ui_version`).
  - Includes an `orca-plugin/` sidebar panel (`manifestVersion: 2`, `trusted-worker`).

## Optional AI review

Local rules flag explicit refusals as well as common soft-refusal and boundary-disclaimer phrases. To detect subtler soft refusals and wording downgrades (`agency_swap`, `playful_deflection`, `tone_sanitization`, `subtle_refusal`), configure an OpenAI-compatible endpoint and model in the AI review dialog. Treat results as suggestions for human review.

- Remote endpoints require HTTPS. HTTP is allowed on loopback. When enabled, the tool can query a local model list. Before each review, it shows the destination and asks for confirmation to send excerpts from the selected prompts, replies and available reasoning summaries.
- Keys are stored **in plain text** in `judge_config.json` under the data directory. Changing the endpoint clears the previous key. Keep settings, logs and snapshots private.

## Quick Start

### Requirements

- **Python 3.10+** (standard library only)
- Codex features require a local Codex installation with compatible App Server methods. If in-place trimming is unavailable, try a fork.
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
| `CONTEXT_SURGEON_CODEX_EXE` | Codex executable | `PATH` or the Windows Codex app bundle |
| `CONTEXT_SURGEON_ORCA_EXE` | Orca desktop executable | Derived from CLI / Windows registry / standard install dirs |
| `ANTIGRAVITY_DATA_DIR` | Standalone Antigravity data dir | `~/.gemini/antigravity` |
| `CONTEXT_SURGEON_ANTIGRAVITY_EXE` | Antigravity desktop executable | Windows registry / standard install dirs / `PATH` |

## Offline Synthetic Tests

The test suite generates 100% synthetic fixtures in a temporary directory and never touches real session data:

```powershell
python tests/test_synthetic_e2e.py
```

The command above runs the original six groups. For the full suite, use PowerShell to run each test file in a fresh process. UI tests require Node.js 22+ and Chrome or Edge. Set `CHROME_BIN` to select a browser.

```powershell
Get-ChildItem tests/test_*.py | ForEach-Object {
    python -I -B -X utf8 $_.FullName
    if ($LASTEXITCODE) { throw $_.Name }
}
node --test tests/web.test.mjs tests/panel.test.mjs
```

Tests use simulated Codex and model endpoints. They cover trimming, branching, stale previews, dual-store restores and review consent. Real application compatibility needs separate testing.

## Safety Notes

- An interrupted operation can leave a partial update across files. Check your data and backups before retrying.
- Restore only trusted local snapshots. Restore writes to the original paths in the manifest. It verifies the size and SHA-256 of recorded files before writing, then runs `PRAGMA quick_check` on restored SQLite databases. These checks cannot establish the origin of a snapshot.
- `.gitignore` excludes `*.db`, `*.jsonl`, `*.pb`, `*.log`, and `backups/` so private transcripts are not committed accidentally.

## Acknowledgments

This project is an independent clean-room implementation. Earlier exploration of Antigravity storage edge cases was inspired by [ilyassbourass/antigravity-rewind](https://github.com/ilyassbourass/antigravity-rewind).

## License

[MIT License](LICENSE)
