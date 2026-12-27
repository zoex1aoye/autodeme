# autodeme

English | [简体中文](./README_zh.md)

`autodeme` (*auto code for me*) is a **deterministic, controllable development workflow orchestrator** built on top of the [CodeBuddy Python SDK](https://www.codebuddy.cn/docs/cli/sdk-python) (`codebuddy-agent-sdk`).

Rather than wrapping a long-running chat CLI, `autodeme` drives reproducibility from **application-side orchestration**: isolated per-node sessions, progressively disclosed frozen context, runtime tool/path guardrails, scriptable exit gates, structured receipts, and a local NiceGUI workbench.

## Key Capabilities

- **One Node, One Session**: Every workflow stage launches an isolated SDK session (`persist_session=False`, `setting_sources=None`), passing only structured receipts and persisted artifact paths downstream.
- **Customizable Multi-Stage Pipelines**: Ships with the default 4-stage template (`req` → `plan` → `implement` → `verify`) and 7 built-in preset agents. Click any completed stage chip to inspect its filtered conversation and frozen artifact, or rewind directly to that stage.
- **Runtime Hard Guardrails**: Built-in tool allowlists (`tools`), `PreToolUse` hook interception (`HookMatcher(matcher=None)`), path-boundary checks, read-only snapshot protection, and secret-redacted logging.
- **Dual-Mode Workspace Isolation**:
  - **Git repositories**: Isolated `git worktree` per parallel session, selective staging of declared files, structured Commit Message form (`type` / `scope` / `ticket` / `subject` / `body` with auto-aggregated file summary & live preview), and explicit human authorization before commit/push.
  - **Non-Git directories**: Path-overlap sharded locks with pre-write local backup and one-click rollback.
- **Cross-Repo Read-Only Reference & LSP**: Mount read-only reference repositories with optional isolated read-only LSP servers (`jdtls`, `vtsls`), plus knowledge card promotion.
- **Local Diagnostics & Desktop Support**:
  - 7-day daily rotating logs (`app.log*`), crash capture (`crash.log`), hot-toggleable `DEBUG` level, secret redaction, and one-click diagnostic zip export.
  - Windows desktop installer (native or managed **WSL2** backend with one-click online/offline runtime setup) and Linux `.deb` package.

## Quick Start

### Requirements
- Python `>= 3.10`
- Git (recommended for worktree isolation)
- A valid CodeBuddy account or enterprise SDK endpoint

### Install & Run (Local Source)

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"

# Launch offline demo mode (FakeRunner, no credentials or network needed)
.venv/bin/autodeme ui --demo --port 8765

# Launch real workbench bound strictly to loopback (127.0.0.1)
.venv/bin/autodeme ui --host 127.0.0.1 --port 8765 --no-show
```

### Common Commands

```bash
# Run full test suite (strict warning mode)
.venv/bin/pytest -q -W error

# Lint and format check
.venv/bin/ruff check src tests

# Verify project assets and read-only LSP toolchain
.venv/bin/autodeme verify-assets --project /path/to/repo .codebuddy/rules/style.md
.venv/bin/autodeme lsp-doctor --project /path/to/repo --json
```

## Desktop Packaging & Releases

Pushing a `v*` tag triggers [`.github/workflows/desktop-build.yml`](./.github/workflows/desktop-build.yml) and publishes versioned assets to GitHub Releases:

- **Windows**: `autodeme-<version>-Setup-x64.exe` (non-admin installer; supports Windows native or WSL2 backend)
- **Linux (Debian/Ubuntu)**: `autodeme_<version>_amd64.deb`
- **WSL2 Offline Runtime Bundle**: `autodeme-wsl-bundle-<version>-linux-x64.tar.gz`

For mainland China networks, you can optionally prefix any GitHub Release download URL with a GH-Proxy mirror:

```text
https://<gh-proxy-host>/https://github.com/<owner>/<repo>/releases/download/<tag>/<filename>
```

User data, ledger, vault, logs, and artifacts are stored in standard persistent OS directories:
- Windows: `%LOCALAPPDATA%\autodeme`
- macOS: `~/Library/Application Support/autodeme`
- Linux / WSL2: `${XDG_DATA_HOME:-~/.local/share}/autodeme`

## Security Principles

- Local UI binds strictly to `127.0.0.1` by default (LAN exposure is blocked in desktop mode).
- Secrets and database/API credentials are never logged or exported in diagnostic packages.
- Never auto-commits or auto-pushes; explicit human confirmation is always required.
