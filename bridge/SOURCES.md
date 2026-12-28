# Annual data sources

Use `search_data_sources` before opening a model. For example, `{"query":"Eurostat electricity","offset":0,"limit":10}` finds matching annual series locally. Words match across the series name, indicator code, host, publisher and unit, ignoring case. An empty query lists the catalog. Use `next_offset` for another page. `data_sources` returns the compact host → series → `[indicator, unit]` mapping.

## Coverage and definitions

| Publisher | Series | Units and interpretation |
| --- | --- | --- |
| [World Bank World Development Indicators](https://datahelpdesk.worldbank.org/knowledgebase/articles/898581-api-basic-call-structures) | `electricity_kwh_per_capita`, `electricity_access`, `renewable_electricity_share`, `renewable_energy_share`, `population`, `gdp_current_usd` | kWh/person, three percentages, persons and current USD, respectively. Renewable electricity uses a share of output. |
| [Our World in Data Grapher](https://ourworldindata.org/how-to-use-our-world-in-data) | `electricity_generation`, `electricity_demand`, `solar_generation`, `wind_generation` | TWh. Check the chart’s underlying sources, definitions and attribution requirements before reuse. |
| [IMF DataMapper](https://www.imf.org/external/datamapper/api/help) · World Economic Outlook | `imf_real_gdp_growth` (`NGDP_RPCH`), `imf_gdp_current_usd` (`NGDPD`) | Annual real GDP growth in percent, and nominal GDP in **billions** of current US dollars. The series may include estimates and projections. Check the WEO release before using a year as historical evidence. |
| [Eurostat renewable energy share](https://ec.europa.eu/eurostat/databrowser/product/page/nrg_ind_ren) · [Statistics API](https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-detailed-guidelines/api-statistics) | `eurostat_renewable_energy_share` (`REN`), `eurostat_renewable_electricity_share` (`REN_ELC`), `eurostat_renewable_transport_share` (`REN_TRA`) | Percentages for gross final energy consumption, electricity and transport under the EU renewable energy directives. A consumption share can differ from a production share. The bridge covers the EU-27, Iceland and Norway. |

Supply one upper-case ISO 3166-1 alpha-3 country or territory code and inclusive years from 1900 through 2100. The bridge rejects aggregate codes and translates supported Eurostat codes locally (for example, `GRC` to `EL`). Publisher coverage varies. The catalog describes available queries; it cannot confirm whether a given period has values while offline.

Our World in Data uses the annual `electricity-mix` Grapher export. The catalog's `metric:source` pairs select total demand, total generation, solar generation or wind generation directly. Old chart addresses can redirect. The bridge rejects redirects; check the new preview before authorizing any updated address.

## Preview, consent and staging

1. Save pending desktop changes before `open_model`. Run `preview_source`, for example `{"series":"eurostat_renewable_electricity_share","country":"DEU","start":2020,"end":2022}`. This builds a single-use request locally. Show the user the publisher, exact URL, series, units, country and dates.
2. To request the data, call `retrieve_data` with the returned `request_id` within ten minutes. **Only the user may choose “Allow once” (Windows: “Yes”) in the desktop dialog. Never automate it.** A decline, timeout, missing dialog or stale preview sends no request. A failed attempt consumes the preview.
3. Consent permits one direct HTTPS GET to that URL with no model data, authentication, redirects or automatic retries. The provider sees the public query and ordinary connection information, including the caller’s IP address. The response limit is 8,000,000 bytes. A broader response may be returned. Only matching annual observations are staged. Empty results, malformed schemas, duplicate keys or years, non-finite values and unexpected dimensions fail validation. Nulls remain gaps. The bridge preserves zeros and negative growth rates.
4. Alternatively, call `stage_values` with local observations, for example `{"publisher":"Local survey","citation":"Survey, table 2","unit":"GWh","observations":{"2020":2,"2022":0},"uncertainty":"Estimated"}`. The bridge never follows a citation. Both workflows return a staged dataset `id`.

## Review before importing

- `dataset_quality` takes `dataset_id` and optional `start` and `end`. It counts observations and reports `coverage_fraction`, `missing_years`, `zero_years`, `negative_years`, extrema, uncertainty, attribution and available source flags. The default interval is the requested period for downloads and the first to last observed year for local data. Choose a period of at most 1,000 years. An empty interval of observations has null extrema. Review flags such as Eurostat `p` (provisional) and `e` (estimated) against the publisher’s definitions.
- `compare_datasets` takes `left` and `right` staged IDs and an optional `target_unit` (default: the left unit). `items` covers the sorted union of observed years. `difference` is right minus left after conversion. `percent_change` is 100 × difference / |left|. A gap makes both statistics null; a zero baseline makes the percentage null. `overlap` counts shared years across all pages. Page with `offset` and `limit` (default 100). Inspect both citations: equal units do not ensure equal measures, boundaries, price bases or vintages.
- Conversions include electrical energy and heat (1 TWh = 3.6 PJ), power, mass, percentages and fractions, and USD, `million USD` and `billion USD` (scale only). There is no inflation, exchange-rate or population adjustment. Per-person quantities require an explicit population calculation.
- `preview_import` checks the selected row, its model unit and matching model years. Review the proposed cells and multiplier. `apply_import` with the preview’s `id` as `import_id` and the latest `expected_revision` records the source and changes in `provenance`, including the original values, query, available publication date and flags, consent and retrieval timestamps for downloads, uncertainty and conversion. Staging, comparison and quality checks leave the model unchanged. Revision changes and closing the working copy invalidate staged IDs. Save or publish a working copy to retain applied imports.

## Optional manual verification

After [preparing the demo](../docs/demo.md), preview one provider on a disposable copy. Examples use Linux paths. Substitute `.muio/mcp-env/bin/python` on macOS or `.muio\mcp-env\Scripts\python.exe` on Windows.

```sh
.linux/mcp-env/bin/python -B bridge/verify_sources.py imf_real_gdp_growth
```

This defaults to Germany, 2020–2022, and exits after displaying the offline preview. `--country`, `--start` and `--end` change the query. The following **live** examples require an interactive desktop (Linux: Zenity, macOS: `osascript`, Windows: native message box). Run only the desired command. Each opens a new disposable MCP session. Inspect the printed preview. Typing `y` asks for the desktop dialog; only the desktop button authorizes the download. Declining stops the check. Never script the decision.

```sh
.linux/mcp-env/bin/python -B bridge/verify_sources.py population --live
.linux/mcp-env/bin/python -B bridge/verify_sources.py electricity_demand --live
.linux/mcp-env/bin/python -B bridge/verify_sources.py imf_real_gdp_growth --live
.linux/mcp-env/bin/python -B bridge/verify_sources.py eurostat_renewable_electricity_share --live
```

On success the command prints a quality report and checks that the dataset matches the preview, timestamps are present, at least one observation was returned and the revision is unchanged. It never applies or publishes data. Check missing years and flags manually. Providers may revise series, redirect requests or change schemas; a failed live check requires investigation and a new preview before any retry.

The focused offline suite uses synthetic payloads, locally supplied observations and disposable profiles. It never runs live verification:

```sh
.linux/mcp-env/bin/python -B -m unittest discover -s bridge -p test_providers.py
```
