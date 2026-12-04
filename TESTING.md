# Testing the plugin

## Trying a build on your own OctoPrint

Build an installable archive from a checkout:

```bash
scripts/build-zip.sh            # writes dist/SimplyPrint-<version>.zip
```

Then install it on OctoPrint (1.11.2 or newer, 2.x included) in either of
these ways:

* **Plugin Manager:** Settings → Plugin Manager → "Get More…" →
  "... from an uploaded file", pick the zip, install, restart OctoPrint.
* **Command line**, in OctoPrint's virtualenv:
  `~/oprint/bin/pip install dist/SimplyPrint-<version>.zip`, then restart
  OctoPrint.

Your printer keeps its SimplyPrint setup; settings are not touched by
reinstalling. To go back, install the previous release the same way, e.g. from
`https://github.com/SimplyPrint/OctoPrint-SimplyPrint/archive/4.2.3.zip`.

Things worth checking by hand after installing:

* the printer comes online in the SimplyPrint panel and prints start, pause,
  resume and cancel,
* OctoPrint's log (`octoprint.log`) has no warnings from `octoprint.plugins.simplyprint`
  or `octoprint.plugins.SimplyPrint` about `is_api_protected`, autoescaping or the
  global API key,
* an anonymous request to the plugin API is refused:
  `curl -i 'http://<octoprint>/api/plugin/SimplyPrint?do_gcode=M117%20test'`
  must answer `403`.

## End-to-end tests

`tests/e2e/run.sh` starts real OctoPrint releases in Docker with the bundled
virtual printer and a fake SimplyPrint cloud, and drives the plugin the way
SimplyPrint does. Building the images downloads OctoPrint from PyPI; the tests
themselves run with `--network none`, so nothing reaches SimplyPrint.

```bash
tests/e2e/run.sh                    # OctoPrint 2.0.2, 1.11.8 and 1.11.1
tests/e2e/run.sh 2.0.2:3.13         # one OctoPrint version on one Python version
E2E_REF=master tests/e2e/run.sh     # test a git ref (with the current test files)
```

One run takes about two minutes per OctoPrint version, most of it waiting for
the plugin's first software update check. Logs, the plugin's log and the full
message transcript between plugin and fake cloud end up in
`tests/e2e/results/<ref>/octoprint-<version>/`.

What is covered (`tests/e2e/scenario.py`):

* the plugin's HTTP API: anonymous and read-only users are refused, admins are
  allowed, rejected G-code never reaches the printer, settings are not changed
  by rejected requests,
* setup of a new printer (setup code on the display, token, printer id,
  reconnect with credentials),
* machine data, state, temperatures and installed plugins reported to the cloud,
* cloud demands: G-code, file download with auto start, pause, resume, cancel,
  job progress and job ids,
* the plugin's software update check authenticating against OctoPrint,
* OctoPrint's log: no deprecation or security warnings for the plugin and no
  unexpected tracebacks from plugin code.

### Upgrade from the previous release

`tests/e2e/upgrade.sh` installs the previous release (4.2.3 by default) the way
users have it, sets the printer up through a fake cloud, then updates to the
current commit through OctoPrint's own Software Update plugin (its `/update`
endpoint, i.e. the "Update" button) and restarts OctoPrint.

```bash
tests/e2e/upgrade.sh                     # OctoPrint 2.0.2/Py3.13, 1.11.7/Py3.11 (SimplyPi), 1.9.3/Py3.7
tests/e2e/upgrade.sh 1.11.7:3.11         # one combination
E2E_OLD_REF=4.2.2 tests/e2e/upgrade.sh   # upgrade from another release
```

It checks that the update installs cleanly (one distribution, no leftover
files), that the printer reconnects with its saved id and token without a new
setup, that settings survive, that cloud demands still work and that the new
HTTP API protection applies. Both versions talk to the real production URL
`wss://ws.simplyprint.io`: inside the container that hostname (and every other
SimplyPrint and Sentry hostname) resolves to the fake cloud, which uses a TLS
certificate from a CA the container trusts. Unlike `run.sh`, this needs network
access, because pip fetches build dependencies from PyPI during the update, as
it does on users' machines. Results go to `tests/e2e/results/upgrade/`.

The plugin reads one development-only environment variable,
`SIMPLYPRINT_WS_ENDPOINT`, which replaces the SimplyPrint websocket endpoint.
The e2e tests use it to point the plugin at the fake cloud. It is never set in
normal installs and cannot be changed from OctoPrint's settings.
