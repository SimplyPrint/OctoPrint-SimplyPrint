#!/usr/bin/env python3
"""End-to-end test of the SimplyPrint OctoPrint plugin.

Runs inside the e2e Docker image (see Dockerfile and run.sh) with no network.
In one process it:

* starts a fake SimplyPrint cloud: a websocket server speaking the plugin's
  protocol and an HTTP server that serves G-code files,
* starts OctoPrint with the bundled virtual printer, access control on, an
  admin user and a read-only user, and the plugin pointed at the fake cloud
  through the SIMPLYPRINT_WS_ENDPOINT override,
* drives the plugin like SimplyPrint does (setup, demands, prints) and pokes
  the plugin's HTTP endpoints as anonymous, read-only and admin users.

Each check prints PASS or FAIL. The exit code is the number of failed checks
(capped at 100). Logs and the message transcript go to $E2E_RESULTS.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from typing import Any, Callable

import requests
import tornado.web
import tornado.websocket

OP_PORT = 5055
WS_PORT = 8765
HTTP_PORT = 8766
OP_URL = f"http://127.0.0.1:{OP_PORT}"
PLUGIN_ID = os.environ.get("E2E_PLUGIN_ID", "SimplyPrint")
BASEDIR = os.environ.get("E2E_BASEDIR", "/tmp/e2e-octoprint")
FILES_DIR = "/tmp/e2e-files"
RESULTS = os.environ.get("E2E_RESULTS", "/results")
# (name, password, API key). Requests authenticate with the user's API key,
# which works the same on every OctoPrint version under test.
ADMIN = ("admin", "e2e-admin-pass", "E2EADMINKEY0000000000000000000000")
VIEWER = ("viewer", "e2e-viewer-pass", "E2EVIEWERKEY000000000000000000000")
PRINTER_ID = 4242
TOKEN = "e2e-token"
FAST_INTERVALS = {
    "job": 1000, "temps": 1000, "temps_target": 1000, "cpu": 30000,
    "reconnect": 2000, "ping": 5000,
}

OCTOPRINT_VERSION = importlib.metadata.version("OctoPrint")
IS_2X = int(OCTOPRINT_VERSION.split(".")[0]) >= 2


# ---------------------------------------------------------------------------
# Check bookkeeping

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: Any = "") -> bool:
    detail = str(detail)
    results.append((name, bool(ok), detail))
    status = "PASS" if ok else "FAIL"
    line = f"[{status}] {name}"
    if detail and not ok:
        line += f"\n         -> {detail if 'Traceback' in detail else detail[:600]}"
    elif detail:
        line += f"  ({detail[:200]})"
    print(line, flush=True)
    return bool(ok)


def log(msg: str) -> None:
    print(f"       {time.strftime('%H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------------------
# Fake SimplyPrint cloud


class FakeCloud:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.connect_paths: list[str] = []
        self.conn: CloudSocket | None = None
        self.start = time.monotonic()

    def on_open(self, sock: CloudSocket, path: str) -> None:
        self.connect_paths.append(path)
        self.conn = sock
        self._record("<connect>", {"path": path})

    def on_message(self, sock: CloudSocket, message: str) -> None:
        try:
            packet = json.loads(message)
        except json.JSONDecodeError:
            packet = {"type": "<invalid>", "data": message}
        self._record(packet.get("type"), packet.get("data"))

    def on_close(self, sock: CloudSocket) -> None:
        if self.conn is sock:
            self.conn = None
        self._record("<close>", None)

    def _record(self, mtype: Any, data: Any) -> None:
        self.received.append({
            "t": round(time.monotonic() - self.start, 2),
            "type": mtype,
            "data": data,
        })

    def send(self, mtype: str, data: Any = None) -> None:
        assert self.conn is not None, "plugin is not connected"
        packet = {"type": mtype, "data": data}
        self._record(f">>> {mtype}", data)
        self.conn.write_message(json.dumps(packet))

    def demand(self, demand: str, **args: Any) -> None:
        self.send("demand", {"demand": demand, **args})

    def mark(self) -> int:
        return len(self.received)

    def find(self, mtype: str, pred: Callable[[Any], bool] = lambda d: True,
             since: int = 0) -> dict[str, Any] | None:
        for msg in self.received[since:]:
            if msg["type"] == mtype:
                try:
                    if pred(msg["data"]):
                        return msg
                except Exception:
                    pass
        return None

    async def wait_for(self, mtype: str, pred: Callable[[Any], bool] = lambda d: True,
                       since: int = 0, timeout: float = 30.) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.find(mtype, pred, since)
            if msg is not None:
                return msg
            await asyncio.sleep(0.2)
        return None

    async def wait_connect(self, path: str, timeout: float = 60.) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path in self.connect_paths and self.conn is not None:
                return True
            await asyncio.sleep(0.2)
        return False


class CloudSocket(tornado.websocket.WebSocketHandler):
    def initialize(self, cloud: FakeCloud) -> None:
        self.cloud = cloud

    def check_origin(self, origin: str) -> bool:
        return True

    def open(self, path: str) -> None:  # type: ignore[override]
        self.cloud.on_open(self, path)

    def on_message(self, message: str | bytes) -> None:
        self.cloud.on_message(self, message if isinstance(message, str) else message.decode())

    def on_close(self) -> None:
        self.cloud.on_close(self)


def write_gcode_files() -> None:
    os.makedirs(FILES_DIR, exist_ok=True)
    small = ["; SimplyPrint e2e small print", "G21", "G90", "M82", "G28",
             "M117 E2E small print"]
    for i in range(150):
        small.append(f"G1 X{10 + i % 50} Y{10 + (i * 3) % 50} Z0.3 F6000")
    small.append("M117 E2E small done")
    with open(os.path.join(FILES_DIR, "e2e_small.gcode"), "w") as f:
        f.write("\n".join(small) + "\n")

    long = ["; SimplyPrint e2e long print", "G21", "G90", "M82", "G28"]
    for i in range(20000):
        long.append(f"G1 X{10 + i % 100} Y{10 + (i * 7) % 100} Z{0.3 + i // 1000 * 0.2:.2f} F3000")
    with open(os.path.join(FILES_DIR, "e2e_long.gcode"), "w") as f:
        f.write("\n".join(long) + "\n")


# ---------------------------------------------------------------------------
# OctoPrint process and HTTP helpers


def octoprint_config() -> str:
    common = """
server:
  firstRun: false
  onlineCheck: {enabled: false}
  pluginBlacklist: {enabled: false}
accessControl: {enabled: true}
plugins:
  virtual_printer: {enabled: true}
  tracking: {enabled: false}
  errortracking: {enabled: false}
  announcements: {enabled: false}
"""
    if IS_2X:
        return common + """  serial_connector: {log: true}
printerConnection:
  autoconnect: true
  preferred: {connector: serial, parameters: {port: VIRTUAL, baudrate: 0}}
"""
    return common + """serial:
  autoconnect: true
  port: VIRTUAL
  baudrate: 0
  log: true
"""


def start_octoprint() -> subprocess.Popen:
    shutil.rmtree(BASEDIR, ignore_errors=True)
    os.makedirs(BASEDIR)
    with open(os.path.join(BASEDIR, "config.yaml"), "w") as f:
        f.write(octoprint_config())
    base = ["octoprint", "--basedir", BASEDIR]
    subprocess.run(base + ["user", "add", ADMIN[0], "--password", ADMIN[1], "--admin"],
                   check=True, capture_output=True)
    subprocess.run(base + ["user", "add", VIEWER[0], "--password", VIEWER[1], "-g", "readonly"],
                   check=True, capture_output=True)
    import yaml  # OctoPrint dependency
    users_file = os.path.join(BASEDIR, "users.yaml")
    with open(users_file) as f:
        users = yaml.safe_load(f)
    users[ADMIN[0]]["apikey"] = ADMIN[2]
    users[VIEWER[0]]["apikey"] = VIEWER[2]
    with open(users_file, "w") as f:
        yaml.safe_dump(users, f)
    env = dict(os.environ, SIMPLYPRINT_WS_ENDPOINT=f"ws://127.0.0.1:{WS_PORT}/0.1/p")
    out = open(os.path.join(RESULTS, "octoprint-stdout.log"), "w")
    return subprocess.Popen(
        # --basedir goes after "serve" too: before 1.11.2, serve ignores the
        # global option and falls back to ~/.octoprint.
        ["octoprint", "serve", "--basedir", BASEDIR, "--iknowwhatimdoing",
         "--host", "127.0.0.1", "--port", str(OP_PORT)],
        env=env, stdout=out, stderr=subprocess.STDOUT,
    )


def read_log(name: str) -> str:
    try:
        with open(os.path.join(BASEDIR, "logs", name), errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def plugin_setting(key: str) -> Any:
    import yaml  # OctoPrint dependency
    with open(os.path.join(BASEDIR, "config.yaml")) as f:
        cfg = yaml.safe_load(f) or {}
    return ((cfg.get("plugins") or {}).get(PLUGIN_ID) or {}).get(key)


def session_for(user: tuple[str, str, str] | None) -> requests.Session:
    """A requests session acting as the given user (API key), or anonymous."""
    s = requests.Session()
    if user is not None:
        s.headers["X-Api-Key"] = user[2]
    return s


async def http(session: requests.Session, method: str, path: str, **kw: Any) -> requests.Response:
    return await asyncio.to_thread(session.request, method, OP_URL + path, timeout=15, **kw)


async def wait_serial(pattern: str, timeout: float = 10.) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pattern in read_log("serial.log"):
            return True
        await asyncio.sleep(0.3)
    return False


# ---------------------------------------------------------------------------
# Scenario


async def cloud_flow(cloud: FakeCloud, anon: requests.Session) -> bool:
    """Setup, demands and prints driven through the fake cloud."""
    # --- Setup flow, exactly like a fresh printer -------------------------
    ok = check("plugin connects to the cloud in setup mode (/0/0)",
               await cloud.wait_connect("0/0", timeout=90), cloud.connect_paths)
    if not ok:
        return False
    cloud.send("connected", {"in_setup": 1, "short_id": "E2E1", "interval": FAST_INTERVALS,
                             "region": "e2e"})
    cloud.send("new_token", {"token": TOKEN, "short_id": "E2E1"})
    await asyncio.sleep(1)
    check("setup code is shown on the printer (M117 Setup: E2E1)",
          await wait_serial("Setup: E2E1", timeout=15))
    cloud.send("complete_setup", {"printer_id": PRINTER_ID})
    await asyncio.sleep(1)
    check("printer_id and token are saved",
          str(plugin_setting("printer_id")) == str(PRINTER_ID) and plugin_setting("printer_token") == TOKEN,
          {"printer_id": plugin_setting("printer_id"), "printer_token": plugin_setting("printer_token")})

    # Drop the connection like the backend does; the plugin must come back
    # with its printer id and token.
    mark = cloud.mark()
    assert cloud.conn is not None
    cloud.conn.close(1000, "e2e reconnect")
    ok = check("plugin reconnects with printer id and token",
               await cloud.wait_connect(f"{PRINTER_ID}/{TOKEN}", timeout=30), cloud.connect_paths)
    if not ok:
        return False
    cloud.send("connected", {"in_setup": 0, "interval": FAST_INTERVALS, "name": "E2E Printer",
                             "region": "e2e"})

    md = await cloud.wait_for("machine_data", since=mark, timeout=20)
    data = (md or {}).get("data") or {}
    check("machine_data is sent and reports the OctoPrint version",
          data.get("ui_version") == OCTOPRINT_VERSION and data.get("api") == "OctoPrint",
          {k: data.get(k) for k in ("ui_version", "api_version", "python_version", "sp_version")})

    msg = await cloud.wait_for("state_change", lambda d: d["new"] == "operational", timeout=60)
    check("printer state reaches 'operational' via the virtual printer", msg is not None,
          [m["data"] for m in cloud.received if m["type"] == "state_change"])

    msg = await cloud.wait_for("temps", since=mark, timeout=20)
    check("temperatures are reported", msg is not None, (msg or {}).get("data"))

    msg = await cloud.wait_for("installed_plugins", since=mark, timeout=10)
    plugins = ((msg or {}).get("data") or {}).get("plugins", [])
    check("installed_plugins lists SimplyPrint",
          any(p.get("key") == PLUGIN_ID for p in plugins), plugins)

    # --- Cloud demands ----------------------------------------------------
    mark = cloud.mark()
    cloud.demand("gcode", list=["M117 SP-E2E-DEMAND", "M104 S201"])
    msg = await cloud.wait_for("temps", lambda d: d["tool0"][1] == 201, since=mark, timeout=20)
    check("gcode demand reaches the printer (tool0 target 201)", msg is not None,
          (msg or {}).get("data"))
    cloud.demand("gcode", list=["M104 S0"])

    # --- A full print from the cloud --------------------------------------
    mark = cloud.mark()
    cloud.demand("file", url=f"http://127.0.0.1:{HTTP_PORT}/files/e2e_small.gcode",
                 file_id="e2e-small", file_name="e2e_small.gcode", auto_start=1, job_id=77)
    msg = await cloud.wait_for("file_progress", lambda d: d["state"] == "downloading",
                               since=mark, timeout=30)
    check("file demand: download progress is reported", msg is not None)
    msg = await cloud.wait_for("file_progress", lambda d: d["state"] == "started",
                               since=mark, timeout=60)
    check("file demand: print starts automatically", msg is not None,
          [m["data"] for m in cloud.received[mark:] if m["type"] == "file_progress"])
    msg = await cloud.wait_for("job_info", lambda d: d.get("started") is True, since=mark,
                               timeout=30)
    check("job_info 'started' carries the job id", (msg or {}).get("data", {}).get("job_id") == 77,
          (msg or {}).get("data"))
    msg = await cloud.wait_for("job_info", lambda d: d.get("finished") is True, since=mark,
                               timeout=180)
    check("small print finishes and is reported as finished", msg is not None,
          [m["data"] for m in cloud.received[mark:] if m["type"] in ("job_info", "state_change")][-8:])
    check("finished print reached the printer", "E2E small done" in read_log("serial.log"))
    progress = [m["data"].get("progress") for m in cloud.received[mark:]
                if m["type"] == "job_info" and "progress" in (m["data"] or {})]
    check("job progress is reported during the print", len(progress) > 0, progress[-5:])

    # --- Pause, resume and cancel from the cloud --------------------------
    mark = cloud.mark()
    cloud.demand("file", url=f"http://127.0.0.1:{HTTP_PORT}/files/e2e_long.gcode",
                 file_id="e2e-long", file_name="e2e_long.gcode", auto_start=1, job_id=78)
    msg = await cloud.wait_for("state_change", lambda d: d["new"] == "printing", since=mark,
                               timeout=90)
    check("long print starts", msg is not None)
    await asyncio.sleep(3)
    r = await http(anon, "GET", f"/plugin/{PLUGIN_ID}/can_reboot")
    check("can_reboot is false while printing",
          r.status_code == 200 and r.json() == {"can_reboot": False}, (r.status_code, r.text[:100]))

    # Drop the connection mid-print: after reconnecting, the plugin must tell
    # the cloud again that it is printing and resend the job info.
    paths_before = len(cloud.connect_paths)
    assert cloud.conn is not None
    cloud.conn.close(1000, "e2e reconnect while printing")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and len(cloud.connect_paths) == paths_before:
        await asyncio.sleep(0.2)
    reconnected = await cloud.wait_connect(f"{PRINTER_ID}/{TOKEN}", timeout=5) \
        and len(cloud.connect_paths) > paths_before
    m2 = cloud.mark()
    if reconnected:
        cloud.send("connected", {"in_setup": 0, "interval": FAST_INTERVALS, "name": "E2E Printer",
                                 "region": "e2e"})
    state = await cloud.wait_for("state_change", lambda d: d["new"] == "printing", since=m2,
                                 timeout=15)
    job = await cloud.wait_for("job_info", lambda d: d.get("job_id") == 78 or "progress" in d,
                               since=m2, timeout=15)
    check("reconnect while printing resends 'printing' state and job info",
          reconnected and state is not None and job is not None,
          {"reconnected": reconnected, "state": (state or {}).get("data"),
           "job_info": (job or {}).get("data")})

    m2 = cloud.mark()
    cloud.demand("pause")
    msg = await cloud.wait_for("state_change", lambda d: d["new"] == "paused", since=m2, timeout=60)
    check("pause demand pauses the print", msg is not None,
          [m["data"] for m in cloud.received[m2:] if m["type"] == "state_change"])
    m2 = cloud.mark()
    cloud.demand("resume")
    msg = await cloud.wait_for("state_change", lambda d: d["new"] == "printing", since=m2, timeout=60)
    check("resume demand resumes the print", msg is not None,
          [m["data"] for m in cloud.received[m2:] if m["type"] == "state_change"])
    await asyncio.sleep(2)
    m2 = cloud.mark()
    cloud.demand("cancel")
    msg = await cloud.wait_for("job_info", lambda d: d.get("cancelled") is True, since=m2,
                               timeout=90)
    check("cancel demand cancels the print and reports it", msg is not None,
          [m["data"] for m in cloud.received[m2:] if m["type"] in ("job_info", "state_change")])
    msg = await cloud.wait_for("state_change", lambda d: d["new"] == "operational", since=m2,
                               timeout=60)
    check("printer is operational again after cancel", msg is not None)

    return True


async def scenario(cloud: FakeCloud, op_started: float) -> None:
    # --- OctoPrint up -----------------------------------------------------
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            r = await asyncio.to_thread(requests.get, OP_URL + "/api/version", timeout=3)
            if r.status_code in (200, 401, 403):
                break
        except requests.RequestException:
            pass
        await asyncio.sleep(1)
    else:
        check("OctoPrint server starts", False, "no response on /api/version")
        return
    check(f"OctoPrint {OCTOPRINT_VERSION} server starts", True)

    # Wait for the virtual printer, so display messages have somewhere to go.
    anon = session_for(None)
    admin = await asyncio.to_thread(session_for, ADMIN)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        r = await http(admin, "GET", "/api/printer")
        if r.status_code == 200:
            break
        await asyncio.sleep(1)
    check("virtual printer connects", r.status_code == 200, r.status_code)

    # --- Plugin HTTP API: authentication and permissions ------------------
    viewer = await asyncio.to_thread(session_for, VIEWER)
    api = f"/api/plugin/{PLUGIN_ID}"

    r = await http(anon, "GET", f"{api}?do_gcode=M104%20S222")
    check("anonymous do_gcode is rejected", r.status_code in (401, 403), r.status_code)
    r = await http(viewer, "GET", f"{api}?do_gcode=M104%20S223")
    check("read-only user do_gcode is rejected", r.status_code == 403, r.status_code)
    r = await http(viewer, "GET", f"{api}?send_port=9999&do_gcode=M104%20S224")
    check("read-only user combined send_port+do_gcode is rejected", r.status_code == 403,
          r.status_code)
    await asyncio.sleep(3)
    serial_log = read_log("serial.log")
    check("rejected G-code never reaches the printer",
          not any(f"M104 S{t}" in serial_log for t in (222, 223, 224)))

    before = plugin_setting("public_port")
    r = await http(anon, "GET", f"{api}?send_port=31337")
    check("anonymous send_port is rejected", r.status_code in (401, 403), r.status_code)
    r = await http(viewer, "GET", f"{api}?send_port=31338")
    check("read-only user send_port is rejected", r.status_code == 403, r.status_code)
    check("public_port is unchanged after rejected requests",
          plugin_setting("public_port") == before, (before, plugin_setting("public_port")))

    r = await http(admin, "GET", f"{api}?do_gcode=M117%20E2E-ADMIN,M104%20S0")
    check("admin do_gcode is accepted", r.status_code == 204, r.status_code)
    check("admin G-code reaches the printer", await wait_serial("M117 E2E-ADMIN"))
    r = await http(admin, "GET", f"{api}?send_port=notaport")
    check("admin send_port with an invalid port is rejected", r.status_code == 400, r.status_code)
    r = await http(admin, "GET", f"{api}?send_port=8123")
    check("admin send_port is accepted and saved",
          r.status_code == 204 and str(plugin_setting("public_port")) == "8123",
          (r.status_code, plugin_setting("public_port")))
    r = await http(admin, "GET", f"{api}?send_port=")
    check("admin send_port with an empty port (default port) is saved",
          r.status_code == 204 and plugin_setting("public_port") == "",
          (r.status_code, plugin_setting("public_port")))
    r = await http(admin, "GET", api)
    check("admin GET without parameters is a no-op", r.status_code == 204, r.status_code)

    r = await http(anon, "POST", api, json={"command": "message", "payload": {"type": "x"}})
    check("anonymous 'message' command is rejected", r.status_code in (400, 401, 403),
          r.status_code)
    r = await http(viewer, "POST", api, json={"command": "message", "payload": {"type": "x"}})
    check("read-only 'message' command is rejected", r.status_code == 403, r.status_code)
    r = await http(admin, "POST", api, json={"command": "message", "payload": {"type": "x"}})
    check("admin 'message' command is refused outside the test endpoint",
          r.status_code == 400, r.status_code)

    r = await http(anon, "GET", f"/plugin/{PLUGIN_ID}/can_reboot")
    check("can_reboot answers anonymously while idle",
          r.status_code == 200 and r.json() == {"can_reboot": True}, (r.status_code, r.text[:100]))

    if not await cloud_flow(cloud, anon):
        log("cloud flow aborted, skipping the remaining cloud checks")

    # --- Software update check (runs 60 s after plugin start) -------------
    wait = 80 - (time.monotonic() - op_started)
    if wait > 0:
        log(f"waiting {wait:.0f}s for the plugin's first software update check")
        await asyncio.sleep(wait)
    octo_log = read_log("octoprint.log")
    access = [line for line in read_log("tornado.log").splitlines()
              if "GET /plugin/softwareupdate/check" in line]
    check("plugin's software update check is authenticated (HTTP 200)",
          bool(access) and all(" 200 GET " in line for line in access)
          and "Couldn't check for an OctoPrint update" not in octo_log
          and "Error fetching OctoPrint Updates" not in octo_log,
          access or "no request to /plugin/softwareupdate/check seen")
    check("plugin does not use the deprecated global API key",
          'deprecated settings path ["api", "key"]' not in octo_log)


def final_log_checks() -> None:
    octo_log = read_log("octoprint.log")
    simplyprint_lines = [line for line in octo_log.splitlines()
                         if "simplyprint" in line.lower()]
    check("no is_api_protected warning for the plugin",
          not any("is_api_protected" in line for line in simplyprint_lines))
    check("no template autoescape warning for the plugin",
          not any("not being autoescaped" in line for line in simplyprint_lines))
    check("plugin did not fail to collect machine data",
          "Failed to get machine data" not in octo_log)

    # Tracebacks from plugin code. The container has no network and no wifi
    # tools, so failures in the network-inventory helpers are expected there.
    expected = ("_get_routed_ip", "_get_wifi_interface", "get_network_info", "has_internet")
    unexpected = []
    for block in re.split(r"\n(?=\d{4}-\d{2}-\d{2} )", octo_log):
        if "Traceback" in block and "octoprint_simplyprint" in block:
            if not any(name in block for name in expected):
                unexpected.append(block[-1500:])
    check("no unexpected tracebacks from plugin code", not unexpected,
          "\n---\n".join(unexpected[:3]))


async def amain() -> int:
    os.makedirs(RESULTS, exist_ok=True)
    write_gcode_files()
    cloud = FakeCloud()
    ws_app = tornado.web.Application([(r"/0\.1/p/(.*)", CloudSocket, {"cloud": cloud})])
    ws_app.listen(WS_PORT, address="127.0.0.1")
    files_app = tornado.web.Application([
        (r"/files/(.*)", tornado.web.StaticFileHandler, {"path": FILES_DIR}),
    ])
    files_app.listen(HTTP_PORT, address="127.0.0.1")

    print(f"== SimplyPrint plugin e2e on OctoPrint {OCTOPRINT_VERSION}, "
          f"Python {sys.version.split()[0]}", flush=True)
    proc = start_octoprint()
    op_started = time.monotonic()
    try:
        await scenario(cloud, op_started)
    except Exception:
        check("scenario ran without crashing", False, traceback.format_exc())
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            await asyncio.to_thread(proc.wait, 30)
        except subprocess.TimeoutExpired:
            proc.kill()
        final_log_checks()
        with open(os.path.join(RESULTS, "cloud-transcript.json"), "w") as f:
            json.dump(cloud.received, f, indent=1, default=str)
        logs = os.path.join(BASEDIR, "logs")
        if os.path.isdir(logs):
            shutil.copytree(logs, os.path.join(RESULTS, "octoprint-logs"), dirs_exist_ok=True)

    failed = [r for r in results if not r[1]]
    print(f"\n== {len(results) - len(failed)}/{len(results)} checks passed "
          f"on OctoPrint {OCTOPRINT_VERSION}", flush=True)
    for name, _, _ in failed:
        print(f"   FAILED: {name}", flush=True)
    return min(len(failed), 100)


async def serve_first_run() -> int:
    """Run a fresh OctoPrint (first-run wizard, no users) for the browser test.

    Listens on 0.0.0.0:5000 until stopped. The plugin talks to a fake cloud
    that accepts the connection and does nothing else.
    """
    os.makedirs(RESULTS, exist_ok=True)
    cloud = FakeCloud()
    tornado.web.Application([(r"/0\.1/p/(.*)", CloudSocket, {"cloud": cloud})]).listen(
        WS_PORT, address="127.0.0.1")
    shutil.rmtree(BASEDIR, ignore_errors=True)
    os.makedirs(BASEDIR)
    with open(os.path.join(BASEDIR, "config.yaml"), "w") as f:
        # Leave usage tracking, online check and plugin blocklist unset so
        # their wizards show up, like on a fresh install.
        f.write("server: {firstRun: true}\n"
                "plugins:\n  virtual_printer: {enabled: true}\n"
                "  announcements: {enabled: false}\n")
    env = dict(os.environ, SIMPLYPRINT_WS_ENDPOINT=f"ws://127.0.0.1:{WS_PORT}/0.1/p")
    out = open(os.path.join(RESULTS, "octoprint-stdout.log"), "w")
    proc = subprocess.Popen(
        ["octoprint", "serve", "--basedir", BASEDIR, "--iknowwhatimdoing",
         "--host", "0.0.0.0", "--port", "5000"],
        env=env, stdout=out, stderr=subprocess.STDOUT,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    print(f"== serving OctoPrint {OCTOPRINT_VERSION} first-run on :5000", flush=True)
    await stop.wait()
    proc.send_signal(signal.SIGTERM)
    await asyncio.to_thread(proc.wait, 30)
    shutil.copy(os.path.join(BASEDIR, "config.yaml"), os.path.join(RESULTS, "config.yaml"))
    logs = os.path.join(BASEDIR, "logs")
    if os.path.isdir(logs):
        shutil.copytree(logs, os.path.join(RESULTS, "octoprint-logs"), dirs_exist_ok=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["serve-first-run"]:
        sys.exit(asyncio.run(serve_first_run()))
    sys.exit(asyncio.run(amain()))
