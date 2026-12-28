# MUIO MCP

Run [MUIO 5.7](https://github.com/OSeMOSYS/MUIO) energy studies from a coding agent. This local [Model Context Protocol](https://modelcontextprotocol.io/) server lets an agent inspect a study, change assumptions in a working copy, run OSeMOSYS with CBC or GLPK, and explain the results with units and source information.

**Linux · Python 3.11 · stdio · Apache-2.0**

[Configure your agent](docs/agents.md) · [Try CLEWs Demo](docs/demo.md) · [Tool reference](docs/reference.rst) · [Research workflows](bridge/README.md)

## Install

You need Git, Bash, [uv](https://docs.astral.sh/uv/getting-started/installation/), GLPK (`glpsol`) and CBC (`cbc`). On Debian or Ubuntu, the solver packages are `glpk-utils` and `coinor-cbc`. On Arch Linux, install `glpk` and `coin-or-cbc`. Install both: GLPK generates the LP used by CBC.

```sh
git clone https://github.com/sthashixi-netwanderer/muio-mcp.git
cd muio-mcp
./bridge/setup
```

Setup creates `.linux/mcp-env`, installs [pinned dependencies](bridge/requirements.txt) and checks the MCP connection in a temporary profile. It prints the **absolute path to `bridge/run`**. Keep the checkout in place. Use `./bridge/setup --check` to repeat the checks offline.

## Connect a coding agent

From the repository root, **pick one** command. Review any existing registration named `muio` first.

| Client | Register | Check |
| --- | --- | --- |
| OpenCode v2 | `opencode mcp add muio -- "$(realpath bridge/run)"` | `opencode mcp list` |
| Codex CLI | `codex mcp add muio -- "$(realpath bridge/run)"` | `codex mcp get muio` |
| Claude Code | `claude mcp add --scope local --transport stdio muio -- "$(realpath bridge/run)"` | `claude mcp get muio` |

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

- Save desktop changes first. The server reads `$XDG_DATA_HOME/muio/DataStorage` (default `~/.local/share/muio/DataStorage`). Edits happen on a temporary copy. Checkpoint, export or publish under a new name before disconnecting. Detached jobs may keep running.
- Your agent can send tool results to its AI provider. Review client settings before opening a confidential study. Keep approval prompts on for edits, large jobs, exports, publication and downloads.
- External retrieval requires a preview and a human click in a local Zenity dialog. Offline analysis works without Zenity. For reports without the optional document tools, request `formats=["csv","md","json","html"]`.

## Development and attribution

See [tests and demo setup](docs/demo.md#tests) and [regenerating the reference](bridge/README.md#reproduce-the-environment). Please file bridge issues [here](https://github.com/sthashixi-netwanderer/muio-mcp/issues) with a minimal example and redacted diagnostics.

This is an independent community project. Thanks to the [MUIO development team](https://github.com/OSeMOSYS/MUIO/graphs/contributors) and [OSeMOSYS](https://github.com/OSeMOSYS). The repository includes the Python backend, formulation and metadata needed by the bridge. See [NOTICE](NOTICE), [Apache License 2.0](LICENSE) and [upstream third-party notices](THIRD_PARTY_LICENSES.md).
