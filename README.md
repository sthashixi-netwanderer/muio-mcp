# MUIO MCP

Run [MUIO 5.7](https://github.com/OSeMOSYS/MUIO) energy studies from a coding agent. This local [Model Context Protocol](https://modelcontextprotocol.io/) server lets an agent inspect a study, change assumptions in a working copy, run OSeMOSYS with CBC or GLPK, and explain the results with units and source information.

**Windows · macOS · Linux · Python 3.11 · stdio · Apache-2.0**

[![Native MCP checks](https://github.com/sthashixi-netwanderer/muio-mcp/actions/workflows/native.yml/badge.svg?branch=main)](https://github.com/sthashixi-netwanderer/muio-mcp/actions/workflows/native.yml)

[Configure your agent](docs/agents.md) · [Try CLEWs Demo](docs/demo.md) · [Tool reference](docs/reference.rst) · [Research workflows](bridge/README.md)

## Install

Install Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) and both solvers. GLPK (`glpsol`) generates the LP used by CBC (`cbc`). The bridge runs independently of the MUIO desktop. You can exchange trusted 5.7 ZIP backups with the Windows app.

| Host | Solver installation | Default bridge profile |
| --- | --- | --- |
| Windows (PowerShell with Conda) | `conda create -n muio-solvers --override-channels -c conda-forge glpk coin-or-cbc` then `conda activate muio-solvers` | `%LOCALAPPDATA%\muio` |
| macOS (Homebrew) | `brew install glpk cbc` | `~/Library/Application Support/muio` |
| Debian / Ubuntu | `sudo apt install glpk-utils coinor-cbc` | `~/.local/share/muio` |
| Arch Linux | `sudo pacman -S glpk coin-or-cbc` | `~/.local/share/muio` |

Run the same commands in PowerShell, Bash or zsh:

```sh
git clone https://github.com/sthashixi-netwanderer/muio-mcp.git
cd muio-mcp
uv run --no-project --python 3.11 bridge/setup.py
```

Setup detects the OS and CPU architecture, checks the solver paths, installs [pinned packages](bridge/requirements.txt) into `.muio/mcp-env` (`.linux/mcp-env` on Linux), and probes the server in a temporary profile. **Use the `command` and `args` on the final line** to register your agent. Keep the checkout in place. On macOS and Linux you can also run `./bridge/setup`. Add `--check` to check an existing installation.

The [native checks](.github/workflows/native.yml) run on Windows x64, macOS arm64 and Ubuntu x64. They cover stdio, both solvers, detached jobs, publication, ZIP round trips, calibration, uncertainty analysis and research package replay. Consent tests use offline responses. Other systems and CPU architectures are unverified. On a host without exclusive file publication, affected operations stop to protect existing studies. Check `system_health` for the actual profile, solver versions and platform capabilities.

## Connect a coding agent

**Windows:** use the [PowerShell registration examples](docs/agents.md#windows-powershell). Start the agent from the same activated Conda shell, or make the solvers available to the agent on `PATH`.

**macOS and Linux:** from the repository root, pick one command. Review any existing registration named `muio` first.

| Client | Register | Check |
| --- | --- | --- |
| OpenCode v2 | `opencode mcp add muio -- "$PWD/bridge/run"` | `opencode mcp list` |
| Codex CLI | `codex mcp add muio -- "$PWD/bridge/run"` | `codex mcp get muio` |
| Claude Code | `claude mcp add --scope local --transport stdio muio -- "$PWD/bridge/run"` | `claude mcp get muio` |

OpenCode and Claude Code use the current project for these commands. Codex registers the server for your user. See the [agent guide](docs/agents.md) for other projects, Cursor, VS Code, timeouts and approval settings.

Start a fresh session and try this read-only request:

> Use muio to check system_health, status and list_models. Tell me which solvers are available and which saved studies you can see. Leave all studies closed.

An empty list is normal on a new machine. [Run a first solve with CLEWs Demo](docs/demo.md), use `create_model`, or import a trusted MUIO 5.7 backup. The server needs no desktop process, listening port or API key.

## What can I ask it to do?

| Task | Example |
| --- | --- |
| Audit assumptions | “Show the active layers of REF. Which cells override the base scenario? Flag missing demand profiles.” |
| Compare scenarios | “Validate and solve REF and RETRG with CBC. Compare solar capacity in 2035 in GW and the full-horizon objective.” |
| Explore uncertainty | “Preview a seeded Monte Carlo study for solar investment costs. Show the solve count before starting.” |
| Reproduce results | “Export the selected runs as a research package and verify its manifest. Tell me which input scenarios it contains.” |

The server exposes **129 tools, six resources, three resource templates and seven prompts**. See [policy and calibration](bridge/POLICY.md), [economic metrics and Pareto analysis](bridge/METRICS.md), [external sources](bridge/SOURCES.md) and [offline charts](bridge/FIGURES.md).

## Data and permissions

- Save desktop changes first. The server reads `DataStorage` inside the profile above. Setting `XDG_DATA_HOME` overrides the base directory on all systems; the server appends `muio`. Edits happen on a temporary copy. Checkpoint, export or publish before disconnecting. Detached jobs may keep running.
- Your agent can send tool results to its AI provider. Review client settings before opening a confidential study. Keep approval prompts on for edits, large jobs, exports, publication and downloads.
- External retrieval requires a preview and a human click in a Windows message box, macOS dialog or Linux Zenity dialog. Offline analysis works without a desktop. For reports without optional document tools, request `formats=["csv","md","json","html"]`.

## Development and attribution

See [tests and demo setup](docs/demo.md#tests) and [regenerating the reference](bridge/README.md#reproduce-the-environment). Please file bridge issues [here](https://github.com/sthashixi-netwanderer/muio-mcp/issues) with a minimal example and redacted diagnostics.

This is an independent community project. Thanks to the [MUIO development team](https://github.com/OSeMOSYS/MUIO/graphs/contributors) and [OSeMOSYS](https://github.com/OSeMOSYS). The repository includes the Python backend, formulation and metadata needed by the bridge. See [NOTICE](NOTICE), [Apache License 2.0](LICENSE) and [upstream third-party notices](THIRD_PARTY_LICENSES.md).
