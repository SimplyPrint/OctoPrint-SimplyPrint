#!/usr/bin/env python3
"""In-place upgrade test: an OctoPrint set up with an old plugin release is
updated to the new version through OctoPrint's own Software Update plugin.

Runs inside the image built from Dockerfile.upgrade (see upgrade.sh):

1. OctoPrint starts with the old release (default 4.2.3) installed the way
   users install it. The plugin connects to the *production* endpoint
   wss://ws.simplyprint.io, which resolves to a fake cloud in this container
   (its TLS certificate is signed by a CA the container trusts). The printer
   goes through the normal setup and gets an id and token. A user setting is
   changed too.
2. Software Update is pointed at the new version (a jsondata check and the
   zip served locally) and is asked to update the plugin over its HTTP API,
   exactly like clicking "Update" in the UI. pip runs with OctoPrint's usual
   arguments, so it needs network access for build dependencies.
3. OctoPrint restarts. The new version must load, keep the printer's id,
   token and settings, reconnect straight to the cloud without a new setup,
   take demands, and apply the new HTTP API protection.

The exit code is the number of failed checks (capped at 100).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import time
import traceback
from typing import Any

if sys.version_info < (3, 9):  # the shared helpers use newer stdlib APIs
    import functools
    if sys.version_info < (3, 8):
        import importlib_metadata  # installed by Dockerfile.upgrade on 3.7
        sys.modules["importlib.metadata"] = importlib_metadata
        importlib.metadata = importlib_metadata  # type: ignore[misc]
    else:
        import importlib.metadata

    async def _to_thread(func, *args, **kwargs):  # type: ignore[no-redef]
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(func, *args, **kwargs))
    asyncio.to_thread = _to_thread  # type: ignore[attr-defined]
else:
    import importlib.metadata

import requests
import tornado.web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scenario as sc  # noqa: E402  (shared fake cloud and helpers)
from scenario import ADMIN, BASEDIR, FAST_INTERVALS, PLUGIN_ID, PRINTER_ID, RESULTS, TOKEN, VIEWER  # noqa: E402
from scenario import check, http, log, plugin_setting, read_log, session_for, wait_serial  # noqa: E402

OLD_VERSION = os.environ["E2E_OLD_VERSION"]
NEW_VERSION = os.environ["E2E_NEW_VERSION"]
CERT_DIR = "/opt/e2e-certs"
DIST_DIR = "/dist"
HTTP_PORT = sc.HTTP_PORT
RESTART_MARKER = "/tmp/e2e-restart-requested"
VERSION_JSON = "/tmp/e2e-www/version.json"
PIP = os.path.join(os.path.dirname(sys.executable), "pip")


def pip_version() -> str | None:
    out = subprocess.run([PIP, "show", "SimplyPrint"], capture_output=True, text=True).stdout
    m = re.search(r"^Version: (.+)$", out, re.M)
    return m.group(1).strip() if m else None


def write_config() -> None:
    import yaml  # OctoPrint dependency
    cfg = yaml.safe_load(sc.octoprint_config())
    cfg.setdefault("server", {})["commands"] = {
        # OctoPrint runs this after the update; the test restarts it.
        "serverRestartCommand": f"touch {RESTART_MARKER}",
    }
    cfg["plugins"]["softwareupdate"] = {
        "checks": {
            PLUGIN_ID: {
                "type": "jsondata",
                "jsondata": f"http://127.0.0.1:{HTTP_PORT}/version.json",
                "pip": f"http://127.0.0.1:{HTTP_PORT}/dist/{{target_version}}.zip",
            },
        },
    }
    with open(os.path.join(BASEDIR, "config.yaml"), "w") as f:
        yaml.safe_dump(cfg, f)


def create_users() -> None:
    import yaml
    base = ["octoprint", "--basedir", BASEDIR]
    subprocess.run(base + ["user", "add", ADMIN[0], "--password", ADMIN[1], "--admin"],
                   check=True, capture_output=True)
    subprocess.run(base + ["user", "add", VIEWER[0], "--password", VIEWER[1], "-g", "readonly"],
                   check=True, capture_output=True)
    users_file = os.path.join(BASEDIR, "users.yaml")
    with open(users_file) as f:
        users = yaml.safe_load(f)
    users[ADMIN[0]]["apikey"] = ADMIN[2]
    users[VIEWER[0]]["apikey"] = VIEWER[2]
    with open(users_file, "w") as f:
        yaml.safe_dump(users, f)


def start_octoprint(phase: str) -> subprocess.Popen:
    # No SIMPLYPRINT_WS_ENDPOINT: both versions use the production URL.
    env = {k: v for k, v in os.environ.items() if k != "SIMPLYPRINT_WS_ENDPOINT"}
    out = open(os.path.join(RESULTS, f"octoprint-stdout-{phase}.log"), "w")
    return subprocess.Popen(
        ["octoprint", "serve", "--basedir", BASEDIR, "--iknowwhatimdoing",
         "--host", "127.0.0.1", "--port", str(sc.OP_PORT)],
        env=env, stdout=out, stderr=subprocess.STDOUT,
    )


async def stop_octoprint(proc: subprocess.Popen) -> None:
    proc.send_signal(signal.SIGTERM)
    try:
        await asyncio.to_thread(proc.wait, 30)
    except subprocess.TimeoutExpired:
        proc.kill()
        await asyncio.to_thread(proc.wait, 10)


async def wait_up(admin: requests.Session) -> bool:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            r = await http(admin, "GET", "/api/printer")
            if r.status_code == 200:
                return True
        except requests.RequestException:
            pass
        await asyncio.sleep(1)
    return False


async def setup_with_old_version(cloud: sc.FakeCloud, admin: requests.Session) -> bool:
    ok = check(f"{OLD_VERSION}: connects to wss://ws.simplyprint.io in setup mode (/0/0)",
               await cloud.wait_connect("0/0", timeout=90), cloud.connect_paths)
    if not ok:
        return False
    cloud.send("connected", {"in_setup": 1, "short_id": "UPG1", "interval": FAST_INTERVALS,
                             "region": "e2e"})
    cloud.send("new_token", {"token": TOKEN, "short_id": "UPG1"})
    await asyncio.sleep(1)
    cloud.send("complete_setup", {"printer_id": PRINTER_ID})
    await asyncio.sleep(1)
    mark = cloud.mark()
    assert cloud.conn is not None
    cloud.conn.close(1000, "e2e reconnect")
    ok = check(f"{OLD_VERSION}: set up and reconnected with printer id and token",
               await cloud.wait_connect(f"{PRINTER_ID}/{TOKEN}", timeout=30), cloud.connect_paths)
    if not ok:
        return False
    cloud.send("connected", {"in_setup": 0, "interval": FAST_INTERVALS, "name": "Upgrade Printer",
                             "region": "e2e"})
    md = await cloud.wait_for("machine_data", since=mark, timeout=20)
    sp_version = ((md or {}).get("data") or {}).get("sp_version")
    if sc.IS_2X and sp_version is None:
        # Known: 4.2.x can't collect machine data on OctoPrint 2.0 (it reads
        # octoprint.server.api.VERSION, which 2.0 removed). The update fixes it.
        log(f"{OLD_VERSION} sends no machine_data on OctoPrint 2.x (known, fixed by the update)")
    else:
        check(f"{OLD_VERSION}: machine_data reports sp_version {OLD_VERSION}",
              sp_version == OLD_VERSION, (md or {}).get("data"))

    # A changed user setting, as an existing install has them. (public_port
    # is not compared: both versions reset it to the server port at startup.)
    r = await http(admin, "POST", "/api/settings",
                   json={"plugins": {PLUGIN_ID: {"display_while_printing_type": "2"}}})
    check(f"{OLD_VERSION}: user setting saved", r.status_code == 200, r.status_code)
    return True


async def run_update(admin: requests.Session) -> bool:
    os.makedirs(os.path.dirname(VERSION_JSON), exist_ok=True)
    with open(VERSION_JSON, "w") as f:
        json.dump({"version": NEW_VERSION}, f)
    r = await http(admin, "GET", "/plugin/softwareupdate/check", params={"force": "true"})
    info = (r.json().get("information", {}) if r.status_code == 200 else {}).get(PLUGIN_ID, {})
    ok = check(f"Software Update offers {NEW_VERSION} for SimplyPrint",
               info.get("updateAvailable") is True
               and (info.get("information", {}).get("remote", {}).get("value") == NEW_VERSION),
               (r.status_code, {k: info.get(k) for k in ("updateAvailable", "information", "error")}))
    if not ok:
        return False

    r = await http(admin, "POST", "/plugin/softwareupdate/update", json={"targets": [PLUGIN_ID]})
    check("update is started through the Software Update API", r.status_code == 200,
          (r.status_code, r.text[:300]))
    log("waiting for pip and the restart request")
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline and not os.path.exists(RESTART_MARKER):
        await asyncio.sleep(2)
    console = read_log("plugin_softwareupdate_console.log")
    with open(os.path.join(RESULTS, "softwareupdate-console.log"), "w") as f:
        f.write(console)
    check("update finishes and OctoPrint asks for a restart", os.path.exists(RESTART_MARKER),
          console[-1500:] or read_log("octoprint.log")[-1500:])
    installed = pip_version()
    return check(f"pip now has SimplyPrint {NEW_VERSION}", installed == NEW_VERSION,
                 (installed, console[-1000:]))


def installed_files_report() -> None:
    """Files of the plugin package that the new version's wheel didn't install."""
    dist = importlib.metadata.distribution("SimplyPrint")  # fresh metadata lookup
    record = {str(p) for p in (dist.files or [])}
    pkg_dir = None
    for p in dist.files or []:
        if str(p).endswith("octoprint_simplyprint/__init__.py"):
            pkg_dir = os.path.dirname(str(p.locate()))
    stale = []
    if pkg_dir:
        site = os.path.dirname(pkg_dir)
        for root, _dirs, files in os.walk(pkg_dir):
            for name in files:
                if name.endswith(".pyc"):
                    continue
                rel = os.path.relpath(os.path.join(root, name), site)
                if rel not in record:
                    stale.append(rel)
    check("no files left over from the old version in the plugin package", not stale, stale)
    dists = [d for d in importlib.metadata.distributions()
             if (d.metadata["Name"] or "").lower() == "simplyprint"]
    check("exactly one SimplyPrint distribution is installed",
          len(dists) == 1, [d.version for d in dists])


async def after_upgrade(cloud: sc.FakeCloud, admin: requests.Session, anon: requests.Session,
                        log_offset: int, settings_before: dict[str, Any]) -> None:
    mark_paths = len(cloud.connect_paths)
    ok = check("new version reconnects with the saved printer id and token",
               await cloud.wait_connect(f"{PRINTER_ID}/{TOKEN}", timeout=90)
               and f"{PRINTER_ID}/{TOKEN}" in cloud.connect_paths[mark_paths:],
               cloud.connect_paths[mark_paths:])
    check("no new setup after the upgrade (no /0/0 connection)",
          "0/0" not in cloud.connect_paths[mark_paths:], cloud.connect_paths[mark_paths:])
    if ok:
        mark = cloud.mark()
        cloud.send("connected", {"in_setup": 0, "interval": FAST_INTERVALS,
                                 "name": "Upgrade Printer", "region": "e2e"})
        md = await cloud.wait_for("machine_data", since=mark, timeout=20)
        check(f"machine_data reports sp_version {NEW_VERSION}",
              ((md or {}).get("data") or {}).get("sp_version") == NEW_VERSION, (md or {}).get("data"))
        msg = await cloud.wait_for("state_change", lambda d: d["new"] == "operational",
                                   since=mark, timeout=60)
        if msg is None:  # already operational before the cloud listened
            msg = await cloud.wait_for("temps", since=mark, timeout=20)
        check("printer reports state and temperatures after the upgrade", msg is not None)
        mark = cloud.mark()
        cloud.demand("gcode", list=["M117 SP-UPGRADE-DEMAND", "M104 S203"])
        msg = await cloud.wait_for("temps", lambda d: d["tool0"][1] == 203, since=mark, timeout=20)
        check("gcode demand works after the upgrade", msg is not None, (msg or {}).get("data"))
        cloud.demand("gcode", list=["M104 S0"])

    after = {k: plugin_setting(k) for k in settings_before}
    check("plugin settings survive the upgrade", after == settings_before,
          {"before": settings_before, "after": after})

    r = await http(admin, "GET", "/plugin/pluginmanager/plugins")
    plugins = r.json().get("plugins", []) if r.status_code == 200 else []
    sp = next((p for p in plugins if p.get("key") == PLUGIN_ID), {})
    check(f"Plugin Manager shows SimplyPrint {NEW_VERSION}, enabled",
          sp.get("version") == NEW_VERSION and sp.get("enabled") is True,
          {k: sp.get(k) for k in ("version", "enabled", "safe_mode_victim", "incompatible")})

    r = await http(admin, "GET", "/plugin/softwareupdate/check", params={"force": "true"})
    info = (r.json().get("information", {}) if r.status_code == 200 else {}).get(PLUGIN_ID, {})
    check("Software Update now reports SimplyPrint as current",
          info.get("updateAvailable") is False, {k: info.get(k) for k in ("updateAvailable", "information")})

    r = await http(anon, "GET", f"/api/plugin/{PLUGIN_ID}?do_gcode=M104%20S222")
    check("anonymous do_gcode is rejected after the upgrade", r.status_code in (401, 403),
          r.status_code)
    r = await http(admin, "GET", f"/api/plugin/{PLUGIN_ID}?do_gcode=M117%20UPG-ADMIN")
    check("admin do_gcode still works after the upgrade",
          r.status_code == 204 and await wait_serial("M117 UPG-ADMIN"), r.status_code)

    new_log = read_log("octoprint.log")[log_offset:]
    sp_lines = [line for line in new_log.splitlines() if "simplyprint" in line.lower()]
    check("new version: no is_api_protected or autoescape warnings",
          not any("is_api_protected" in line or "not being autoescaped" in line for line in sp_lines))
    check("new version: machine data collected", "Failed to get machine data" not in new_log)
    expected = ("_get_routed_ip", "_get_wifi_interface", "get_network_info", "has_internet")
    unexpected = [b[-1500:] for b in re.split(r"\n(?=\d{4}-\d{2}-\d{2} )", new_log)
                  if "Traceback" in b and "octoprint_simplyprint" in b
                  and not any(n in b for n in expected)]
    check("new version: no unexpected tracebacks from plugin code", not unexpected,
          "\n---\n".join(unexpected[:3]))


async def amain() -> int:
    os.makedirs(RESULTS, exist_ok=True)
    os.makedirs(BASEDIR, exist_ok=True)
    cloud = sc.FakeCloud()
    ws_app = tornado.web.Application([(r"/0\.1/p/(.*)", sc.CloudSocket, {"cloud": cloud})])
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(f"{CERT_DIR}/server.crt", f"{CERT_DIR}/server.key")
    ws_app.listen(443, address="127.0.0.1", ssl_options=tls)
    # The plugin checks that port 80 of the websocket host is reachable.
    ws_app.listen(80, address="127.0.0.1")
    files_app = tornado.web.Application([
        (r"/(version\.json)", tornado.web.StaticFileHandler, {"path": os.path.dirname(VERSION_JSON)}),
        (r"/dist/(.*)", tornado.web.StaticFileHandler, {"path": DIST_DIR}),
    ])
    files_app.listen(HTTP_PORT, address="127.0.0.1")
    os.makedirs(os.path.dirname(VERSION_JSON), exist_ok=True)
    with open(VERSION_JSON, "w") as f:  # no update on offer until run_update()
        json.dump({"version": OLD_VERSION}, f)

    print(f"== Upgrade {OLD_VERSION} -> {NEW_VERSION} on OctoPrint {sc.OCTOPRINT_VERSION}, "
          f"Python {sys.version.split()[0]}", flush=True)
    check(f"{OLD_VERSION} is installed before the upgrade", pip_version() == OLD_VERSION, pip_version())
    write_config()
    create_users()
    anon = session_for(None)
    admin = session_for(ADMIN)
    proc = start_octoprint("old")
    try:
        check(f"OctoPrint starts with {OLD_VERSION}", await wait_up(admin))
        if not await setup_with_old_version(cloud, admin):
            log("old version could not be set up through the cloud; seeding the settings instead")
            await stop_octoprint(proc)
            import yaml
            path = os.path.join(BASEDIR, "config.yaml")
            with open(path) as f:
                cfg = yaml.safe_load(f)
            cfg["plugins"].setdefault(PLUGIN_ID, {}).update({
                "printer_id": str(PRINTER_ID), "printer_token": TOKEN, "is_set_up": True,
                "display_while_printing_type": "2"})
            with open(path, "w") as f:
                yaml.safe_dump(cfg, f)
            proc = start_octoprint("old-seeded")
            await wait_up(admin)
        keys = ["printer_id", "printer_token", "is_set_up", "display_while_printing_type",
                "endpoint", "printer_name"]
        settings_before = {k: plugin_setting(k) for k in keys}
        log(f"settings before the upgrade: {settings_before}")

        updated = await run_update(admin)
        await stop_octoprint(proc)
        if not updated:
            return finish()
        installed_files_report()

        log_offset = len(read_log("octoprint.log"))
        proc = start_octoprint("new")
        check(f"OctoPrint restarts with {NEW_VERSION}", await wait_up(admin))
        await after_upgrade(cloud, admin, anon, log_offset, settings_before)
    except Exception:
        check("upgrade test ran without crashing", False, traceback.format_exc())
    finally:
        if proc.poll() is None:
            await stop_octoprint(proc)
        with open(os.path.join(RESULTS, "cloud-transcript.json"), "w") as f:
            json.dump(cloud.received, f, indent=1, default=str)
        logs = os.path.join(BASEDIR, "logs")
        if os.path.isdir(logs):
            subprocess.run(["cp", "-r", logs, os.path.join(RESULTS, "octoprint-logs")])
    return finish()


def finish() -> int:
    failed = [r for r in sc.results if not r[1]]
    print(f"\n== {len(sc.results) - len(failed)}/{len(sc.results)} upgrade checks passed "
          f"on OctoPrint {sc.OCTOPRINT_VERSION}", flush=True)
    for name, _, _ in failed:
        print(f"   FAILED: {name}", flush=True)
    return min(len(failed), 100)


if __name__ == "__main__":
    sys.exit(asyncio.run(amain()))
