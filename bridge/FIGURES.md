# Offline research figures

All three MCP tools write new files under `$XDG_DATA_HOME/muio/bridge/figures/` (default `~/.local/share/muio/bridge/figures/`). Open `files[0]` or `uri` in a browser. The files work offline, survive closing MUIO and leave the working copy unchanged. **Review embedded data before sharing**: a figure can contain observations outside the visible plot, including raw samples and source details.

`export_dashboard` and `export_experiment_figure` read saved data and return the byte count, model name and `source_revision`. Their interactive HTML requires JavaScript. **Download data (JSON)** saves the embedded observations. Narrow the selection if the payload exceeds 16 MiB.

## `export_research_figure`

Use this tool for publication figures from observations you supply. It works without an open model. `files[0]` is a standalone HTML report with a chart, table and reproducible settings. `files[1]` is the same chart as a scalable SVG with editable text. `uri` opens the HTML; `bytes` counts both files. Neither file needs JavaScript, a chart package, a network connection or the other file.

For example, use the achieved `emissions` and `objective` of comparable, successful `pareto_frontier` runs or saved `adaptive_pareto` trials. Map each run name or trial ID to a string `label`. Use the inventory and objective units from the analysis. These numbers are illustrative:

```json
{
  "chart": "pareto",
  "title": "System cost and cumulative CO₂ emissions, 2025–2035",
  "metric_unit": "million USD",
  "x_unit": "kt CO₂",
  "source": "Illustrative cap sweep, four feasible cases",
  "digits": 5,
  "rows": [
    {"label": "Strict", "emissions": 10, "objective": 80},
    {"label": "Medium", "emissions": 20, "objective": 48},
    {"label": "Loose", "emissions": 40, "objective": 40},
    {"label": "Alternative", "emissions": 30, "objective": 53}
  ]
}
```

The chart marks Medium as a candidate knee and Alternative as dominated. For a distribution, supply the individual successful metric values from `experiment`:

```json
{
  "chart": "box", "title": "Annual generation in 2035", "metric_unit": "PJ",
  "source": "Illustrative Monte Carlo sample, seed 17, no failures",
  "rows": [{"label": "REF", "samples": [8, 9, 9, 12, 15]}]
}
```

### Inputs and interpretation

Supply `chart`, `title`, `metric_unit` and `rows`. Use exactly the fields shown for each row. Numeric fields accept finite JSON numbers. Never substitute zero for a failed trial or missing cell. Choose comparable observations in one unit. The tool performs no solves, provenance checks or unit conversions. Record the model revision, run or experiment ID, seed and exclusions in `source` as appropriate. It defaults to “Caller-supplied observations”.

| `chart` | Example row | Additional arguments and meaning |
| --- | --- | --- |
| `tornado` | `{"label":"Fuel price","low":110,"high":95}` | Required `baseline`: common metric outcome. `low` and `high` are metric outcomes at low and high **input** settings. Either can be larger. Rows rank by absolute span. |
| `fan` | `{"x":2030,"samples":[2,4,8]}` | Required `x_unit`, e.g. `year`. Uses actual spacing between sorted, distinct positions. Shows P05–P95, P25–P75 and the median at each position. |
| `box` | `{"label":"REF","samples":[2,4,8]}` | The box covers P25–P75, with a median mark and minimum/maximum whiskers. |
| `heatmap` | `{"label":"REF","series":"Wind","value":12}` | Labels are rows and series are columns. Color runs from negative orange through white at zero to positive teal, scaled by the largest absolute value. |
| `pareto` | `{"label":"REF","emissions":20,"objective":48}` | Required `x_unit` for achieved emissions. `metric_unit` describes the objective. Both are minimized. Dominance and the knee use the same calculations as `adaptive_pareto`. |
| `waterfall` | `{"label":"Fuel savings","value":-8}` | Required `baseline`: starting total. Each signed change applies in order; the export calculates the ending total. |
| `macc` | `{"label":"Retrofit","avoided":3,"abatement_cost":-5}` | Required `x_unit` for positive emissions reductions; `metric_unit` gives cost per avoided unit. Width shows the reduction, height the signed unit cost. Measures sort by increasing cost. |
| `stacked` | `{"label":"2030","series":"Wind","value":12}` | One column per label, with separate positive and negative stacks from zero. Use a common unit and additive series. |

Use `baseline` and `x_unit` only where required. For both matrix charts include each label/series pair once, in first-appearance order. Elsewhere labels must be distinct. Inputs such as `null`, boolean values, repeated coordinates in a fan and extra row fields are rejected. The renderer accepts zero and nonzero magnitudes from 1e-100 through 1e100; rescale extreme or nearly indistinguishable observations. Keep names short for print: 32 characters per label or series, 48 per unit, 100 for the title and 160 for the source.

* **Uncertainty:** supply at least two observations per sample array, up to 100,000 values overall. Percentiles use inclusive linear interpolation at index `(n − 1) × p` in a sorted, zero-based sample. Fan intervals are pointwise. Excluding failures may bias results; deterministic sweeps do not establish probabilities.
* **Trade-offs:** a knee needs at least three frontier observations and a normalized objective gain exceeding the normalized emissions increase by more than 0.000001 relative to the endpoints. The connecting line only guides the eye. The sampled frontier gives no guarantee of optimality between points.
* **MACC:** only add independent measures with a shared baseline, period and currency basis. Alternative `scenario_costs` runs can overlap. Do not accumulate mutually exclusive reductions. The table identifies very narrow bars that lack space for a number.
* **Size:** supply 1–40 rows for tornado, box, waterfall or MACC; 2–250 positions for a fan; 2–500 cases for Pareto. A heatmap accepts up to 40 labels, 16 series and 500 cells. A stacked chart accepts up to 30 labels and 8 series.

### Reproduction

Expand **Reproduce with export_research_figure** in the HTML and pass that JSON back to the tool. The SVG `<metadata>` element contains the same `arguments`, a format `version`, the calculated `table` and the `method`. `digits` sets 2–8 significant digits for chart values (default 5); tick labels may use more to distinguish adjacent marks. The table and inputs retain their numeric precision. File names are unique and the SVG contains no timestamp or random identifier. Font appearance can vary by viewer.

## `export_dashboard`

Open a model with saved CBC results. For example, in CLEWs Demo:

```json
{
  "runs": ["REF", "RETRG"],
  "years": [2035, 2030],
  "commodity": "ELC001",
  "emission": "CO2"
}
```

Choose 1–20 distinct runs. Supply `year` for one year, `years` for a selection, or omit both for the model horizon. The optional commodity and emission filters accept codes or IDs. Omit them to switch among all available choices in the file. A run needs saved objective, production and capacity pivots. The exported revision identifies the open snapshot. Stale results block export. The footer marks inherited results without a solve manifest as `unverified`.

* **Energy flow** shows one commodity, run and year. The left ribbons show production by technology. The right ribbons show technology use, capacity inputs and demand. Width is proportional to quantity on a common scale within this diagram. Zero quantities have no ribbon. Negative quantities switch the diagram to a signed table. Use **Flow values and sources** to inspect the numbers.
* **Generation** compares annual production (`PBT_y`) by technology across runs. Choose an electricity commodity for power generation. Outputs may include imports, conversion or storage discharge. Summing different stages of a supply chain can double count production.
* **Capacity** compares `TCA` by technology within one declared capacity unit. **Emissions** sums signed `ATE` across technologies for one pollutant at a time. It does not combine gases, CO₂ equivalents or exogenous emissions. Comparisons use model units without conversions. Bar scales adjust when the selection changes.

### Reading the balance

The response gives `balance_counts` across the exported run, year and commodity combinations. Each diagram reports its own check in the commodity unit:

```text
in  = annual production (PBT_y)
out = annual use (UBT_y) + inputs to new and total capacity (ITNC + ITTC)
      + specified demand + accumulated annual demand (AAD)
residual = in − out
```

Annual pivots already cover all timeslices; the tool sums modes once. Specified demand sums `D` across timeslices. If `D` is absent for seasonal commodities, the tool uses effective `SAD × sum(SDP)`; annual-only commodities without `D` use `AAD` alone. Inputs follow the run’s active scenario order.

`balanced` means the absolute residual is within `max(0.0001, 0.000001 × max(|in|, |out|))`. Larger positive and negative values appear as `surplus` and `deficit`. The diagram leaves any difference visible. MUIO can permit surplus or constrain annual and subannual demand separately. Rounding, trade, storage and overlapping requirements can affect this reconciliation. A residual alone cannot establish losses or solver feasibility.

MUIO pivots can be sparse. The tool sums reported cells and flags `incomplete` when a configured flow category has no observations for that commodity and year, or demand is unavailable. An omitted individual technology or mode inside a populated category can still affect totals. Check the original pivots before interpreting an unexpected result.

## `export_experiment_figure`

Use the ID returned by `monte_carlo`, `sensitivity_analysis` or `find_break_even` and supply the unit of the **measured metric**. For example, for the CLEWs Demo objective:

```json
{"experiment_id": "<saved experiment ID>", "metric_unit": "million USD"}
```

The tool reads the saved experiment independently of the current model. It requires two or more successful trials. The unit is a user-supplied label; no conversion occurs. Failed trials are listed and excluded from statistics. Their exclusion can bias results.

Monte Carlo shows the empirical cumulative distribution of the saved sample. The slider uses rank `ceil(percentile × n / 100)`; the summary median averages the middle two scores for even samples. Sensitivity and policy-search figures compare chosen trial inputs and outcomes in a sortable table with bars. Those trial frequencies have no probability interpretation.

## Verification

From the repository root run `.linux/mcp-env/bin/python -B -m unittest discover -s bridge -p 'test*figures.py'`. Tests create temporary profiles. Interactive checks use local Chromium. The publication browser test also requires Node and `playwright` (set `NODE_PATH` to its `node_modules` directory if necessary). It opens both formats offline for every chart and checks text bounds, page overflow and network requests.
