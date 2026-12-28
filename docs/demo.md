# First solve: CLEWs Demo

The demo is optional. These steps use the study from the [official MUIO v5.7 release](https://github.com/OSeMOSYS/MUIO/releases/tag/v5.7). They keep the test fixture and your desktop models separate.

## Prepare the fixture

Run from the repository root after [setup](../README.md#install). If you already have an unmodified 5.7 demo, copy its `CLEWs Demo` directory into `WebAPP/DataStorage/` and skip the download. Otherwise, use Bash, `curl`, `sha256sum` and `7z`. This downloads about 175 MB, verifies the installer and extracts the demo without executing the installer. Allow 500 MB of temporary disk space.

```bash
(
  set -euo pipefail
  dest='WebAPP/DataStorage/CLEWs Demo'
  if [[ -e $dest || -L $dest ]]; then echo "Already present: $dest"; exit 1; fi
  work=$(mktemp -d)
  trap 'rm -rf -- "$work"' EXIT
  curl -fLsS --proto '=https' -o "$work/setup.exe" \
    https://github.com/OSeMOSYS/MUIO/releases/download/v5.7/muio.5.7.0.setup.exe
  printf '%s  %s\n' f73c646db81f68f62e1c9761b4adc488d6caf45f0d86b34330d638f591260786 "$work/setup.exe" | sha256sum -c -
  7z e "$work/setup.exe" '*.nupkg' -o"$work/package"
  study="lib/net45/resources/app/app/$dest"
  7z x "$work/package"/*.nupkg "$study/*" -o"$work/data"
  test -f "$work/data/$study/genData.json"
  cp -rT --no-clobber "$work/data/$study" "$dest"
)
```

## Try it with an agent

Create a dedicated profile in the checkout. Run this once. The first `mkdir` refuses to reuse an existing profile.

```bash
(
  set -eu
  umask 077
  mkdir .demo-profile
  mkdir -p .demo-profile/muio/DataStorage
  cp -r 'WebAPP/DataStorage/CLEWs Demo' .demo-profile/muio/DataStorage/
  realpath .demo-profile
)
```

In your [agent config](agents.md), register a separate server named `muio-demo` using `bridge/run` and set its **server environment** `XDG_DATA_HOME` to the printed absolute profile directory. For example, for Codex from this checkout:

```sh
codex mcp add muio-demo --env XDG_DATA_HOME="$(realpath .demo-profile)" -- "$(realpath bridge/run)"
```

Reconnect and ask:

> Use only muio-demo. Call inventory and check that storage ends with `.demo-profile/muio/DataStorage`. Stop if it doesn't. Open CLEWs Demo, list runs, validate REF and solve it with CBC using the latest revision. Report the objective and the 2035 installed capacity of PWRSOL. Leave the original unchanged and do not publish.

For the unmodified release study, expect an objective near **−24,729.92171** and about **29.7051 GW** of solar capacity (`TCA`). The objective covers the entire model horizon. GLPK provides a text report; CBC also produces result tables. Remove the example Codex registration with `codex mcp remove muio-demo` when finished.

## Tests

The setup and documentation checks work without a demo:

```sh
./bridge/setup --check
.linux/mcp-env/bin/python -B -m unittest discover -s bridge -p test_mcp_docs.py -v
```

With the fixture installed, run transport, validation, CBC, GLPK and rollback tests in temporary profiles:

```sh
.linux/mcp-env/bin/python -B -m unittest discover -s bridge -p test_bridge.py -v
```

The [full test suite](../bridge/README.md#reproduce-the-environment) also exercises document exports and needs `gridcraft-cli`, `wordcraft-cli` and `pdfcraft-cli` on PATH. Chromium and Node Playwright enable optional browser checks. The desktop AppImage test is opt-in. Keep the fixture unchanged; tests compare the original study with the working copy.
