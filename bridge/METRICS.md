# Research metrics

Use saved CBC pivots from the open model. Check the run and its inputs before comparing results: older desktop snapshots may lack provenance. Supply entity codes or IDs. All calculations span the **whole model horizon** in the model's own units, without conversion or extrapolation.

## Costs

`economic_breakdown(run="REF")` covers all technologies and storage assets. Supplying either `technologies` or `storages` restricts the calculation to exactly the assets listed. `items` pages annual cash flows and their present values; `totals` always covers the full horizon. Amounts are in millions of the model currency.

| Saved pivot | Interpretation | Discount exponent, first year = 0 |
| --- | --- | --- |
| CI, CIS | Technology and storage capital investment | year index |
| AFOC, AVOC, TEP | Fixed and variable operating costs, emissions penalty | year index + 0.5 |
| SV, SVS | Technology and storage salvage credits summed across vintages | final year index + 1 |

The net is `CI + CIS + AFOC + AVOC + TEP − SV − SVS`. Divide each component by `(1 + effective DR)^exponent`. The annualized investment pivot AIC would double-count investment. This is a cash-flow estimate: the solver applies financing factors to CI, CBC can omit constant residual fixed costs, and saved pivots are rounded. Use OV for the reported objective.

`levelized_cost(run="REF", indicator="LCOE", technologies=["PWRSOL"], commodity="ELC002")` divides discounted net costs by discounted gross annual production (`PBT_y`, all modes, midyear). The caller identifies the product for LCOE or LCOH. For LCOS, pass `storage` instead of `technologies`: costs cover the store and both linked technologies; output comes only from the discharge technology. Use dedicated links. A missing cost cell fails the calculation. The production exporter omits zeros; no positive output yields `value: null`.

These costs use the declared commodity unit, e.g. million USD/PJ. For fuel output use `indicator="LCOF"`. The default assigns all selected costs to one product and adds no upstream purchases. To change the accounting boundary:

- `input_prices` maps a purchased commodity code or ID to a constant price or a complete year-to-price mapping. Prices are in millions of model currency per commodity unit. The tool multiplies annual use (`UBT_y`) by price and discounts at midyear. Only price external inputs. Do not count costs already included in variable costs. For LCOS you can explicitly price grid electricity used by the charge technology even when discharge supplies the same commodity.
- `allocation_fraction` is the share of direct and purchased costs assigned to the selected output. Choose a defensible basis for coproducts and document it. `delivery_loss` reduces gross physical output by a fraction less than one. `subsidy_per_unit` is a credit per delivered unit.
- `financing` replaces the discount rate with an after-tax weighted average cost of capital: `debt_fraction × debt_rate × (1 − tax_rate) + (1 − debt_fraction) × equity_rate`. Supply rates as fractions and match real or nominal costs and rates. This accounting change leaves the dispatch and the solver objective unchanged.

For discounted direct cost 27, purchases 6, a half allocation, discounted gross output 2, 20% loss and a subsidy of 0.3, the result is `(27 + 6) × 0.5 / (2 × 0.8) − 0.3 = 10.0125` per delivered unit.

`project_finance` takes equally spaced net cash flows starting at time zero, the currency unit, and either `discount_rate` or `financing`. For `[-100, 110]` with a 10% rate, NPV is zero, IRR is 10% and payback takes one period. Payback records the first whole period at which the cumulative amount recovers an initial investment. IRR is null for nonconventional cash flows or an unbracketed root.

`scenario_costs` uses a common model discount rate across selected runs. Component deltas are changes from the first run. Positive reductions in signed, full-horizon emissions are ranked by the change in discounted net cost divided by avoided emissions. Scenarios may overlap, so adding these reductions can double count abatement.

## Cost versus emissions

- `pareto_frontier(runs=["REF", "RETRG"], emission="CO2")` compares saved OV with the signed sum of ATE across technologies and years for one inventory. Check comparability of demand, discount rates, penalties and other assumptions.
- `pareto_sweep(run="REF", emission="CO2", scenario="SC_0", caps=[100, 200], expected_revision=rev, preview=True)` validates 2–100 distinct model-period limits (MPEL) in the inventory unit. Choose caps to match your study; `-1` disables a limit and is rejected. Set `preview=False` to run CBC on disposable copies. Read the saved trials with `experiment(experiment_id=id, offset=...)`. Failed trials retain errors and are excluded.
- `adaptive_pareto` accepts `low` and `high` limits, a solve `budget` and optional cap `tolerance`. It starts at both ends and bisects intervals, favoring wide intervals, large normalized outcome changes and transitions between failed and successful solves. Inspect failures before interpreting a boundary. `max_cap_interval` measures sampling resolution in cap units. A candidate knee is an interior frontier point with the largest positive normalized cost improvement relative to the chord joining the extremes. A null knee indicates insufficient evidence for this heuristic.

Both axes are minimized. A point dominates another if no worse on either axis and strictly better on at least one. `frontier` lists run names or trial numbers in input order. Exact ties remain. The sweep uses **achieved emissions**, which can fall below the cap. This is a sampled frontier; rounding, alternate optima and unsampled limits can affect it.
