# Quality, policy changes and historical fit

`assess_model_quality(run="REF", category=..., offset=0, limit=25)` reads effective inputs after active overrides. Omit `category` for all findings. Counts span the entire report. `gaps` identifies missing values and years; `defaults` groups catalog matches by row; `assumptions` highlights financial, lifetime, conversion and flat-series assumptions. `units`, `connectivity` and `diagnostics` include declared units, link checks, bounds, jumps and other input checks. `provenance` compares bridge imports with the run and links to policy records. Default matches can be intentional, and desktop edits may have sources outside the bridge. Use `validate` and solve separately.

## Applying a trajectory

Use `search_entities`, `configuration`, `list_runs` and `parameter` to find exact IDs, units and scenario order. For example, the bundled CLEWs Demo accepts this `preview_policy` request with the current revision:

```json
{
  "kind": "carbon_price", "scenario": "SC_b9q17", "emission_id": "EMI_6ku9o",
  "unit": "million USD/kTon", "trajectory": {"2030": 0.04, "2035": 0.08},
  "interpolation": "linear", "expected_revision": "<current revision>"
}
```

Use non-negative values in **exact model units**. `linear` (default) interpolates by calendar year; `step` holds the preceding value until the next point; `exact` only edits listed years. The first and last anchors bound the edits, except for phaseout. A single anchor normally sets just one year. Null override cells inherit, so writing a number may pin a value even where current effective inputs stay the same.

| `kind` | Required targets | Effect |
| --- | --- | --- |
| `carbon_price`, `emissions_cap` | `emission_id` | Set EP in million currency/emission unit, or AEL in emission units. Select the intended emissions account explicitly. Check EAR links and factors. |
| `capacity_min`, `capacity_max` | `technology_id` | Set TAMinC or TAMaxC in capacity units. Check residual capacity. |
| `new_capacity_min`, `new_capacity_max` | `technology_id` | Set TAMinCI or TAMaxCI in capacity units. |
| `phaseout` | `technology_id` | Set TAU in activity units. Supply non-increasing ceilings ending at zero; zero continues through the horizon. Capacity may remain in place. |
| `demand` | `commodity_id`, `demand_parameter` | Set AAD or SAD in commodity units. Use AAD for annual balance. For SAD check the specified demand profile. |
| `fuel_price` | `technology_id`, `commodity_id`, `mode_id` | Replace the full VC of direct supply in million currency/activity unit. Requires no IAR inputs, one output, matching units and OAR = 1. |
| `efficiency` | `technology_id`, input `commodity_id`, `mode_id` | Unit `fraction`, 0 < efficiency ≤ 1. Set IAR = OAR / efficiency for one input and one output with common units. |
| `renewable_share` | `constraint_id`, `commodity_id`, `renewable_technologies` (TechIds) | Unit `fraction`, 0–1. Minimum share of the selected commodity's gross output from the inequality's member technologies. |

For `renewable_share`, create a dedicated `add_constraint` with `tag=0` and **all** denominator technologies. Exclude storage and transmission unless intentionally counted. Each member must produce the commodity. The bridge sets CAM to `(share − renewable indicator) × OAR` so UDC1 enforces `share × total member output ≤ renewable member output`. This permits zero total output. It requires zero UCC, CCM and CNCM, and each technology's OAR must be positive and identical across modes and scenarios per selected year. Efficiency has the same scenario restriction for its selected mode. These coefficients are fixed; revisit the policies after changing output ratios or membership.

Use blank or zero CAM coefficients, or coefficients already expressing a share with the same classification. The preview rejects conflicting later overrides and unrelated activity constraints.

Review `affected_runs`, `shadowed_cells` and the first 25 raw changes. `policy_changes(policy_id, offset, limit)` pages the full list. `apply_policy(policy_id, expected_revision, justification)` writes that preview in the working copy, invalidates results for runs with changed effective inputs, and appends the full change list and justification to `policy_history.json`. A revision change expires previews. `policy_history` pages applied decisions newest first. The history travels with saved copies; restoring a snapshot also restores its history. Review diagnostics and solve affected runs again. A policy edit does not establish feasibility or ensure that a bound binds.

## Historical fit

`historical_calibration` takes `run`, `variable`, `technology_id`, `unit` and annual `observations`, for example `{"2020": 473.04}`. Use TCA or NC for capacity, ATE plus `emission_id` for emissions, or PBT_y / UBT_y plus `commodity_id` and `mode_id` for production/use. The exact annual result series must be available. It reports signed errors (modeled minus observed), mean bias, MAE, RMSE and MAPE across matched years. Missing pivot entries are excluded and listed, even if a solver may have suppressed zeros. Zero observations contribute to every metric except MAPE. Empty samples yield null metrics. This tool does not fit parameters or change the model.
