# MUIO 5.7 local MCP bridge

Start with [installation](../README.md), the [coding agent guide](../docs/agents.md) or the [grouped reference](../docs/reference.rst). Run `uv run --no-project --python 3.11 bridge/setup.py` from the repository root. Add `--check` to verify the existing environment.

Register the `command` and `args` printed by setup. Reconnect and call `system_health`, `status`, `inventory` and `list_models` before opening a study. The server uses Python SDK v1 with the [2025-11-25 tools protocol](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), typed arguments, structured results and tool errors. The bridge requires no API key or web server. Check the client's data handling before sharing study information with an AI provider.

## Example session

> Use muio to open CLEWs Demo, list its scenarios and show me the active order in REF. Validate REF, solve with CBC and compare the objective to RETRG. Publish the working copy as Demo Review.

Save pending desktop changes before `open_model`. It snapshots the model from `DataStorage` inside `system_health.profile`. Defaults are `%LOCALAPPDATA%\muio` on Windows, `~/Library/Application Support/muio` on macOS and `~/.local/share/muio` on Linux. `XDG_DATA_HOME` overrides the base on every host. The checkout's `WebAPP/DataStorage` is separate. The bridge reads profile metadata at startup, using the checkout for missing catalogs. Exchange backups with the desktop when its profile differs.

Each distinct `ai.opencode/sessionID` has one working copy. Calls without that metadata share a default working copy per stdio connection, even across chats. Synchronous calls run sequentially. Detached background jobs use separate input snapshots and can finish after a stdio disconnect. **Checkpoint, save a workspace, publish or export before disconnecting.** `close_model` discards the working copy and its undo state. A server restart discards all working copies. The desktop and bridge have no shared editing lock.

`publish` creates a new study without replacing existing files, using the platform's exclusive rename operation. `export_backup` writes a new ZIP under `bridge/` in the profile. `list_backups` lists the ZIPs `import_backup` can open. `import_backup` opens a trusted MUIO 5.7 backup from that folder. Pass a simple name without `.zip` to either tool. Use ASCII letters, numbers, spaces, underscores or hyphens for desktop names. Avoid reserved Windows device names. Imports accept a single `WebAPP/DataStorage/<model>/` tree up to 1 GiB expanded and 20,000 entries. Exports include existing result CSVs and omit the generated LP.

`status` reports the current model, revision, disk usage and open sessions on this connection. `system_health` checks local solver versions, catalogs, disk space and optional desktop/report dependencies offline. Treat `readOnlyHint` and other annotations as guidance when reviewing tool permissions. `close_model` is destructive.

## Tool guide

- `inventory` lists the installed grids and maps UI actions and Flask routes to tools. See [actions.json](actions.json) for desktop-only operations. `configuration` lists properties and sets. Pass `section="osy-tech"` or `section="osy-scenarios"` to inspect a set. `describe_model` edits the description.
- `inspect_model` returns a compact overview (horizon, counts, technologies/commodities/emissions/storage/timeslices, scenarios, runs, revision, and basic data-quality flags); use `detail="standard"` or `"full"` for run details and sets. `search_parameters` searches catalog metadata by words, ID, or name; `search_entities` searches technologies, commodities, emissions, storage, constraints, scenarios, and timeslices; `describe_parameter` resolves an exact ID/name and returns dimensions, unit, default, populated cells, examples, applicable sets, and related parameters. `metadata` still pages the raw Parameter/Variable/Indicator/Dual catalogs.
- `parameter` reads one scenario's raw cells. Use exact IDs, for example `DR` and `SC_0`. `effective_parameter` resolves the values a run actually uses after scenario inheritance and can show the supplying scenario chain; `explain_override` explains one cell, while `diff_scenarios` and `diff_runs` list raw/effective differences. Pages use zero-based offsets and return `next_offset`. Most page sizes are limited to 100. Reduce the page size or narrow the filter if the serialized response exceeds 64,000 characters.
- Each successful tool response includes `revision`. Pass the latest value as `expected_revision` wherever accepted. A stale call fails with a structured JSON error (`code`, `message`, `suggestions`, `recommended_tool`). Read the current grid again before retrying. `edit_parameter` accepts up to 500 cells in one grid. Each cell has an absolute `row`, a `column` from the grid and a numeric `value` or `null` to clear an override. Base scenario `SC_0` requires a number. `transform_parameter` and `batch_edit` add filtered `set`, `multiply`, `add`, `interpolate`, `compound_growth`, `copy_from`, `clear_override`, `normalize`, and `clamp` operations with `dry_run` previews and atomic rollback. Check `changed` and `affected_runs` for the impact of grid edits. Solve affected runs again to refresh their results.
- `add_scenario` builds blank overrides. `list_runs` shows actual activation order. `set_run` takes an ordered list of active scenario IDs beginning with `SC_0`. Later non-null values take precedence. An order or membership change clears that run's outputs. Description-only changes keep them. Identical grid edits and batches with no net changes keep the current revision and undo state.
- `branch_scenario` creates a run inheriting the active layers of `source_run` plus a blank override. Edit the returned `scenario_id`. For siblings sharing the same parent order, `merge_scenarios` previews conflicting final-layer cells. Use `apply=true` and, for conflicts, `prefer="left"` or `"right"`. Both layers remain linked to the new run. Changes to a shared layer can change every inheriting run.
- `validate` regenerates on a disposable copy and reports failed checks, even if MUIO returned success. `generate` refreshes `data.txt` and reports `changed: false` while keeping existing results when inputs are identical. `solve` always regenerates, exports the LP and parses the solver status before the objective, so `INFEASIBLE` or `UNBOUNDED` surfaces as itself. A failed operation discards staged changes. Validation runs separately. `read_text` pages the active formulation, data file or report.
- `results` reads CBC pivot rows by variable ID, including `OV` for objective value. `compare_runs` calculates right minus left. GLPK provides a text report only. Results inherited from the original model reflect its last saved run. Solve again to establish current results. `views` and `save_view` read and add pivot layouts.

`run_manifest` distinguishes `unsolved` (no saved output), `unverified` (inherited output without a solve record), `optimal` (matching solve record), and `stale` (the record no longer matches). Check `requires_solve`. For stale results the current objective is null and `previous_objective` is historical. The bridge checks the run's effective inputs, structure, formulation, active order, solver files and pivot data. It rejects stale pivot reads. The solve manifest's `model_revision` identifies the source revision; `revision` in the tool response identifies the working copy after the solve.

## Building and saving a study

1. `create_model` takes a name, start and end year, optional currency and number of modes. It creates `SC_0`, `REF` and one annual timeslice. `extend_years` carries forward the final year's inputs. `configure_timeslices` replaces the time sets and YearSplit. Supply unique codes and positive shares summing to one. Removed slices lose their input rows. Review profiles, day splits and overrides after changes.
2. Use `add_commodity`, `add_technology` and `add_emission` to define units and obtain IDs. `connect_technology` uses those IDs to initialize base ratios across all modes and years. `IAR` and `OAR` link inputs and outputs, `EAR` links emissions, and `ITCR` and `INCR` link capacity requirements. Adjust individual assumptions using `edit_parameter`, or preview bulk changes with `transform_parameter`/`batch_edit`. `clone_technology` copies a technology's links and TechId-bearing parameter values under a new code/ID.
3. `add_storage` links charge and discharge TechIds. Set the flow ratios `TTS` and `TFS`. `add_constraint` defines a group of technologies with an inequality (`tag=0`) or equality (`tag=1`). Use `CAM`, `CCM`, `CNCM` and `UCC` for activity, total capacity, new capacity and the right-hand side.
4. Use `checkpoint`/`create_checkpoint` for a named persistent snapshot including results and input catalogs. `compare_checkpoint` pages differences in the input files. `restore_checkpoint` works in a fresh chat by ID or latest matching `name`, or replaces the current model with a revision check; it requires matching catalogs. `save_workspace`/`resume_workspace` provide named resumable workspaces, `list_checkpoints` lists checkpoints, and `undo`/`redo` swap the last two working revisions.

`history` lists checkpoint, workspace, and experiment IDs across chats in the same local profile. Files live under `bridge/` in that profile. Checkpoints, workspaces, published models, reports, experiment records, job records/logs, and ZIP files survive closing the working copy. Allow disk space for the current, previous and staged models plus saved checkpoints.

## Comparing and exploring policies

Use `assess_model_quality` to flag assumptions for review. For a [policy trajectory](POLICY.md), supply exact IDs and model units to `preview_policy`. Page through `policy_changes` before `apply_policy` with your justification and the latest revision. Inspect `policy_history`, validate and solve the affected runs. `historical_calibration` compares saved results to supplied observations in matching units. Check `run_manifest` for stale or unverified results before drawing conclusions.

See [research metrics](METRICS.md) for `economic_breakdown`, `levelized_cost`, `project_finance`, `scenario_costs`, `pareto_frontier`, `pareto_sweep` and `adaptive_pareto`. `export_dashboard` builds an offline HTML view from saved CBC results. Use `export_experiment_figure` for saved trials. `export_research_figure` takes caller-supplied data and units for eight [offline SVG and HTML charts](FIGURES.md).

### Solver and resource checks

`assess_model_quality` flags positive specified demand with a profile that fails to sum to one, and demand with no positive output ratio in the same year. `solver_diagnostics` generates one LP on a disposable copy and solves it with both CBC and GLPK. `agree` requires two optimal objectives within the supplied absolute or relative tolerance. Review statuses, warnings, the coefficient ratio and `matched` versus `constraints`. Equalities count as binding. Activities come from rounded CBC output; dual values from integer solutions need special care. These checks cannot identify a minimal infeasible subsystem.

`nexus_analysis` sums annual values for explicitly mapped CLEWs accounts. Select a single commodity (`Comm`), inventory (`Emi` for ATE) or technology (`Tech` for TCA and TATABM), using codes or IDs. Add filters to restrict the boundary. For example, use these arguments on the CLEWs Demo after solving both runs:

```json
{"runs":["REF","RETRG"],"years":[2035],"accounts":[
  {"name":"Solar output","variable":"PBT_y","filters":{"Comm":"ELC002","Tech":"PWRSOL"},"unit":"PJ"},
  {"name":"Solar capacity","variable":"TCA","filters":{"Tech":"PWRSOL"},"unit":"GW"}
],"denominator":"Solar capacity"}
```

Changes are relative to the first run in the same year. Intensities use the named denominator; a zero denominator gives null. Missing observations fail the calculation. Map water, food and land to their own modeled flows and units. Avoid counting successive processing stages as independent production.

### Fitting observations

Use `preview_calibration`, then `run_calibration` with the same arguments. Each parameter requires a grid `target`, `low` and `high` containing its current effective value. A multi-year target needs one constant starting value. Each observation specifies `variable`, `year`, `filters`, `unit` and `observed`. For example, use `{"variable":"TCA","year":2035,"filters":{"Tech":"PWRSOL"},"unit":"GW","observed":30,"scale":2,"weight":1}`. Match units and define training and held-out samples before fitting.

The synchronous CBC search minimizes the weighted mean of squared errors divided by each observation's squared `scale`. Optional `penalty` multiplies the sum of squared parameter changes normalized by bound widths. Rows marked `validation=true` contribute only to the separate validation score. The budget includes the baseline. Inspect trial errors, proposed cells, identification warnings and holdout performance with `calibration_results`. Coordinate search can find a local optimum; near-best sampled ranges are descriptive. Only `apply_calibration` with the same revision, an improvement and a written `justification` changes the study. This records the fit and invalidates affected runs. Pending fits expire on revision change or close.

`diagnose` checks effective inputs after scenario overrides for conflicting bounds, missing producers, invalid fractions, annual jumps and other possible causes of infeasibility. `diagnose_model(level="comprehensive")` adds missing-year, storage-link, constraint, lifetime, negative-value, and zero-cost checks. `diagnose_infeasibility` classifies findings as confirmed input conflicts or potential causes and states solver limitations; these findings guide investigation, but `validate` and the solver report establish feasibility. `batch_solve` solves up to 25 distinct runs synchronously in a single revision and rolls the batch back on failure. `submit_solve`/`solve_batch` submit persisted background jobs on isolated snapshots; poll with `job_status`/`list_jobs`, read `job_logs`, and request `cancel_job` (checked between runs). `solve` and experiment records include reproducibility manifests, and `run_manifest` reports model/effective-input/formulation/data/results fingerprints, scenario order, solver/version, status, and objective.

`compare_results` aligns observations by dimensions and year. Missing observations remain null. For example, on the packaged CLEWs Demo the following arguments compare 2035 solar capacity in GW.

```json
{"left":"REF","right":"RETRG","variable":"TCA","year":2035,"filters":{"Tech":"PWRSOL"}}
```

With `metrics`, `years`, `group_by`, `include_percentage`, `sort_by`, and `top_n`, the same tool compares documented aliases such as `system_cost`/`objective` (OV), `emissions` (ATE), `installed_capacity` (TCA), `generation` (PBT_y), and `renewable_share` (requires explicit `renewable_technologies`). `query_results` aggregates saved pivots locally by dimensions/years (`sum`, `mean`, `min`, `max`, `single`, or weighted mean) with `share`, `growth`, `cumulative`, `yoy`, or `pivot` transforms. Dedicated analytics — `energy_balance`, `renewable_share`, `emission_intensity`, `capacity_mix`, `generation_mix`, `technology_cost`, `marginal_analysis`, `abatement_cost`, `energy_dependency`, `stranded_capacity`, and `technology_utilization` — use documented formulas, explicit classifications, and declared MUIO units; shares are never summed across incompatible units.

`sensitivity_analysis`, `find_break_even` and `monte_carlo` run CBC on disposable copies. Pass the active `run` and `expected_revision`. A grid target identifies a parameter, active scenario, zero-based row and column. Optional `through_year` applies a constant over an inclusive period. Check the row IDs and units with `parameter` and `metadata` first. The default metric is objective value. A custom metric can aggregate a filtered annual variable, optionally dividing by another selection of the same variable using `denominator_filters`.

For a carbon price sweep, use `EP` for the selected emission. In the packaged demo `SC_0` row 3 is CO2 equivalent in thousand tonnes and the penalty is in million USD per thousand tonnes. A price of 39 USD per tonne is `0.039` in this grid. This example varies the price and measures annual emissions across technologies.

```json
{
  "run": "REF", "expected_revision": "<latest revision>",
  "target": {"parameter":"EP", "scenario":"SC_0", "row":3, "column":"2030", "through_year":2035},
  "values": [0, 0.02, 0.039],
  "metric": {"variable":"ATE", "year":2035, "filters":{"Emi":"CO2EQ"}, "aggregate":"sum"}
}
```

For a renewable share sweep, use a dedicated inequality with zero constant and zero capacity coefficients. Include **all** eligible technologies in the constraint and only the renewable subset in `renewable_technologies`. A share `s` replaces annual activity coefficients with `s - 1` for renewables and `s` for the rest. This constrains the renewable fraction of the group's activity. For a generation share, check that each member's activity measures comparable electricity output. The packaged demo's wind, solar and hydro IDs give the following target.

```json
{
  "constraint_id":"CO_nfp2y", "renewable_technologies":["TEC_iqixl","TEC_k4udp","TEC_rlg98"],
  "scenario":"SC_0", "column":"2030", "through_year":2035
}
```

- `sensitivity_analysis` takes up to 100 `values` and ranks trials by the selected metric. Use `maximize=true` for descending order. Pass `preview=true` to validate the target and report `planned_solves` without solving.
- `find_break_even` takes `low`, `high`, `goal` and an input-unit `tolerance` for a monotone response. Inspect the bracket and status. A discontinuous response may cross the goal without reaching it exactly. `preview=true` reports the maximum planned trial count.
- `monte_carlo` takes a `seed`, 2–500 `samples` and up to 12 non-overlapping grid `inputs`. Each requires `target`, `low` and `high`. The default is uniform, or triangular with `mode`. Set `distribution` to `normal` or `lognormal` with `mean` and `sigma` (natural-log parameters for lognormal), `beta` with `alpha` and `beta` on the rescaled interval, or `empirical` with equally weighted `values`. Normal laws are truncated at the bounds. Optional `correlation` is a symmetric positive definite unit-diagonal matrix in input order. It controls latent Gaussian draws; transformed inputs can have different correlations.
- `global_sensitivity` uses independent inputs. `method="morris"` estimates signed and absolute elementary effects and their spread on a four-level quantile grid. `method="sobol"` estimates first and total effects with Jansen's estimators. For `d` inputs, multiply `samples` by `d+1` or `d+2`, respectively, for the solve count (maximum 500). Use `preview=true` first. Failed designs and zero-variance Sobol results return empty indices. Check convergence across seeds and sample sizes.
- For these four experiment tools, set `background=true` for a resumable job. Keep its ID. Use `job_status`, `job_logs` and `job_trials` to check progress. `pause_job` takes effect between trials. `resume_job` reuses recorded trials; `retry_job` retains successes and retries failed or unfinished trials. Interrupted synchronous studies require a fresh run.
- `monte_carlo` defaults to `sampling="random"`. With `sampling="latin_hypercube"`, each input visits every equal-probability interval once in random order. Keep both the method and seed for reproduction.
- The stdio server defaults to two detached workers shared across the local profile. Set `MUIO_JOB_WORKERS` consistently across clients (1–16, capped by available CPUs). Records include input size, timestamps and a progress-based ETA. Peak worker memory is in KiB on Linux and macOS, and `null` on Windows. Reconnection restarts queued work and automatically retries interrupted experiments up to four attempts total. Paused jobs remain paused. Resume checks input files, catalogs, formulation and solver versions. Use `list_jobs` after reconnecting.
- `submit_solve` and `solve_batch` support a timezone-aware ISO `scheduled_at` with `wait=false`, up to three `max_retries` for transient I/O errors or process timeouts, and `use_cache=true` to reuse completed results for the same revision, inputs, solver environment and ordered runs. Scheduling bypasses the cache. A stopped plain solve requires a new submission. These jobs return result summaries and manifests; use `solve` or `batch_solve` for pivots in the open study.
- For random Monte Carlo studies, `experiment_statistics(bootstrap=1000, seed=42, experiment_id=...)` adds a resampled 95% interval for the mean. `partial_rank` correlates residual input and outcome ranks after controlling for other ranked inputs. `decision_analysis` accepts scenario costs in a common unit over aligned states, e.g. `{"costs":{"A":[1,10],"B":[5,5]},"unit":"USD"}`. Optional probabilities sum to one. It reports expected costs, minimax regret and the expected value of perfect information (EVPI).
- `experiment` pages saved assumptions, scenario order, objectives, metrics, failures, and the source manifest by ID. `experiment_statistics` returns interpolated percentiles, input rank correlations and, with `threshold`, the fraction at or above that value. These summaries exclude failed trials, which can bias the sample. Checkpoint the source revision to preserve its complete inputs for reproduction.

## External data and consent

1. `search_data_sources` and `data_sources` list [World Bank, Our World in Data, IMF and Eurostat series](SOURCES.md) offline. With a working copy open, `preview_source` creates a single-use request locally. For example, use `{"series":"electricity_kwh_per_capita","country":"GHA","start":2015,"end":2023}`. Check staged observations with `dataset_quality` and `compare_datasets` before importing.
2. **Show the user the publisher, exact URL, series, units, country and years before calling `retrieve_data`.** The request ID expires after ten minutes. Only the user may choose **Allow once** in the desktop dialog. Declining, closing, timing out or having no dialog available sends no request. A new attempt requires a fresh preview.
3. An approval permits one direct HTTPS GET to the displayed catalog URL. Redirects are rejected. The request contains the public query, with no model files or credentials. Some providers return additional observations. The bridge retains matching country and period values. `stage_values` accepts annual observations, a publisher, citation, units and uncertainty supplied locally without fetching anything.
4. `preview_import` takes the returned dataset `id` as `dataset_id`, plus `parameter`, `scenario`, `row` and `target_unit`. Review the dimensions, overlapping years, old values and conversion. Supported conversions include energy, power, mass and percentages. Per-capita consumption requires population data to calculate a total. Compatible units alone do not establish that the series represents the intended quantity.
5. `apply_import` takes the reviewed `import_id` and current revision, writes the cells and invalidates outputs. Pending previews and datasets expire on revision change or close. `provenance` shows applied sources, original observations, unit factors, uncertainty and timestamps. A download on its own leaves model inputs untouched.

## Reports, resources, prompts, and desktop requirements

Use `export_research_package` with `runs` and `expected_revision` after a current solve. It writes a directory in `muio/bridge/packages` containing all model inputs, selected result artifacts, formulation, matching experiments, assumptions, citations and an objective comparison. Pass `experiment_ids=[]` to omit experiments. The default excludes raw provenance and calibration and policy histories; `include_sources=true` includes them. Review all scenarios, descriptions, applied values and citations for confidentiality before sharing.

Keep `manifest_sha256` separately. `verify_research_package` checks package members by `package_id`; supply the saved digest to check the manifest itself. On a trusted copy, run `python3 -B reproduce.py --manifest-sha256 HASH --solve` from its directory with Python 3.11+, `glpsol` and the recorded solver on PATH. This regenerates LPs from processed inputs and compares optimal objectives. Desktop preprocessing, experiment replay and identical dispatch under alternate optima are outside this check.

`export_report` compares up to 30 runs against the first run using a variable, year, filters and aggregation. It saves an Excel workbook with a column chart, Word and PDF summaries, CSV/Markdown/JSON/HTML datasets, and a Mermaid network under `muio/bridge/reports/<id>/`. Use `formats` to select any of `xlsx`, `docx`, `pdf`, `csv`, `md`, `json`, or `html`. Reports include the model description, scenario definitions, scenario order, baseline parameter differences, baseline validation, solver/manifest information, sensitivity-experiment appendix, and import provenance when present. `energy_network` returns the structural diagram directly. Arrows represent connected technologies, commodities, emissions and storage. They carry no flow magnitudes.

MCP resources expose `muio://model/summary`, `muio://model/configuration`, `muio://model/technologies`, `muio://model/scenarios`, `muio://parameters/{parameter}`, `muio://runs/{run}/results`, `muio://runs/{run}/validation`, `muio://workspace/history`, and `muio://documentation`. Prompts provide `explain_model`, `audit_model`, `compare_scenarios`, `investigate_infeasibility`, `perform_sensitivity_analysis`, `prepare_research_report`, and `evaluate_renewable_target` workflows. Tool errors are structured JSON with `code`, `message`, `suggestions`, and `recommended_tool` where available.

Reports include up to five recent experiments matching the study ID, selected runs, active order and input fingerprints. Pass `experiment_ids=[]` to omit the appendix or select up to 25 matching IDs. Unverified results are labeled, and stale results require another solve. Include `json` for the full payload when the MCP response is truncated. See [offline figures](FIGURES.md) for chart and balance assumptions.

XLSX, DOCX and PDF reports use `gridcraft-cli`, `wordcraft-cli` and `pdfcraft-cli` on `PATH` respectively in headless MCP mode. Select `formats` such as `["csv", "md", "json", "html"]` if these programs are unavailable. Downloads require a Windows message box, macOS system dialog or Linux Zenity with a desktop display. Use the MUIO desktop for global settings, legacy migrations, Excel templates, interactive charts and deletion. Only open trusted local studies.

## Reproduce the environment

Follow [installation](../README.md) and [prepare the demo fixture](../docs/demo.md) before running the full Linux suite. Setup can download Python and packages. Reserve the environment for the bridge. For the native tests on any platform use the [test guide](../docs/demo.md#tests). For the commands below substitute `.muio/mcp-env/bin/python` on macOS or `.muio\mcp-env\Scripts\python.exe` on Windows.

```sh
./bridge/setup
./bridge/setup --check
.linux/mcp-env/bin/python -B -m unittest discover -s bridge -v
```

Both setup modes check dependency versions and consistency, start the launcher in a temporary profile, discover its capabilities and call `status`, `list_models` and `inventory`. For an offline install with Python and all packages already cached, run `UV_OFFLINE=1 ./bridge/setup`.

After changing registrations, keep [actions.json](actions.json) in sync and regenerate the [tool reference](../docs/reference.rst) from live stdio discovery. The check fails if registrations and the action map disagree or the page is stale.

```sh
.linux/mcp-env/bin/python -B bridge/generate_reference.py
.linux/mcp-env/bin/python -B bridge/generate_reference.py --check
```

The integration suite uses the official stdio client, disposable XDG profiles, installed solvers and local reporting tools. Consent and HTTP tests use offline responses. To also open the published study in the desktop editor, set `MUIO_TEST_APPIMAGE=1` for that test command with a display available, the AppImage in `dist/` and `playwright` resolvable by Node. Use `NODE_PATH` for a separate Playwright installation.
