#!/usr/bin/env python3
"""Browser test of the plugin's frontend on a fresh OctoPrint.

Runs in the Playwright image against an OctoPrint started with
`scenario.py serve-first-run` (first-run wizard, no users yet):

* SimplyPrint's "Use recommended settings" button in the first-run wizard
  creates the admin account flow and turns on usage tracking, the online
  check and the plugin blocklist (renamed from "blacklist" in OctoPrint 2.0),
* the plugin's frontend reports the browser port (send_port) for an admin and
  does not try to for a read-only user,
* no JavaScript errors come from the plugin.

Usage: frontend.py <octoprint-url> <results-dir>
"""

from __future__ import annotations

import json
import sys
import time

from playwright.sync_api import Page, sync_playwright

URL = sys.argv[1].rstrip("/") + "/"
RESULTS = sys.argv[2]
ADMIN = ("spadmin", "sp-e2e-admin-pass")
VIEWER = ("spviewer", "sp-e2e-viewer-pass")

results: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    results.append((name, bool(ok)))
    line = f"[{'PASS' if ok else 'FAIL'}] browser: {name}"
    if detail != "":
        line += f"  ({str(detail)[:300]})"
    print(line, flush=True)


def watch(page: Page, errors: list[str], plugin_calls: list[tuple[int, str]]) -> None:
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
    page.on("response", lambda r: plugin_calls.append((r.status, r.url))
            if "/api/plugin/SimplyPrint" in r.url else None)


def js(page: Page, expr: str) -> object:
    return page.evaluate(expr)


def settings(page: Page) -> dict:
    return page.evaluate(
        "() => new Promise((res, rej) => OctoPrint.settings.get().done(res).fail(rej))")


def wait_ui(page: Page) -> None:
    page.wait_for_function(
        "() => window.OctoPrint && OctoPrint.coreui && OctoPrint.coreui.viewmodels"
        " && OctoPrint.coreui.viewmodels.loginStateViewModel", timeout=60_000)
    page.wait_for_timeout(3000)


def page_errors(errors: list[str]) -> list[str]:
    # Uncaught exceptions. OctoPrint bundles plugin JavaScript, so their
    # messages can't be attributed by file; there should be none at all.
    # (Console "Failed to load resource" 403s are OctoPrint polling before
    # login and are ignored.)
    return [e for e in errors if e.startswith("pageerror")]


def main() -> int:
    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # --- First run: wizard with SimplyPrint's recommended settings -----
        ctx = browser.new_context()
        page = ctx.new_page()
        errors: list[str] = []
        plugin_calls: list[tuple[int, str]] = []
        watch(page, errors, plugin_calls)

        deadline = time.monotonic() + 180
        while True:
            try:
                page.goto(URL, timeout=15_000)
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(2)
        wait_ui(page)

        button = page.wait_for_selector("#setupwizard_sprecommended", timeout=60_000)
        check("first-run wizard shows SimplyPrint's 'Use recommended settings'", button is not None)
        button.click()

        acl = "#wizard_plugin_corewizard_acl"
        page.wait_for_selector(f"{acl} input[type=text]", state="visible", timeout=20_000)
        check("wizard jumps to the account step", True)
        page.fill(f"{acl} input[type=text]", ADMIN[0])
        pw_inputs = page.query_selector_all(f"{acl} input[type=password]")
        pw_inputs[0].fill(ADMIN[1])
        pw_inputs[1].fill(ADMIN[1])
        page.click(f"{acl} .btn.btn-primary")
        page.wait_for_function(
            "() => OctoPrint.coreui.viewmodels.loginStateViewModel.isAdmin()", timeout=30_000)
        page.wait_for_timeout(3000)

        state = js(page, """() => {
            const v = OctoPrint.coreui.viewmodels;
            const bl = v.coreWizardPluginBlocklistViewModel || v.coreWizardPluginBlacklistViewModel;
            return {
                usage: !!(v.usageViewModel && v.usageViewModel.setup()),
                onlineCheck: !!(v.coreWizardOnlineCheckViewModel && v.coreWizardOnlineCheckViewModel.setup()),
                blocklist: !!(bl && bl.setup()),
            };
        }""")
        check("recommended settings mark all three wizard steps as done",
              state == {"usage": True, "onlineCheck": True, "blocklist": True}, state)

        s = settings(page)
        server = s.get("server", {})
        blocklist = (server.get("pluginBlocklist") or server.get("pluginBlacklist") or {}).get("enabled")
        saved = {
            "tracking": s.get("plugins", {}).get("tracking", {}).get("enabled"),
            "onlineCheck": server.get("onlineCheck", {}).get("enabled"),
            "blocklist": blocklist,
        }
        check("recommended settings are saved on the server",
              saved == {"tracking": True, "onlineCheck": True, "blocklist": True}, saved)
        page.screenshot(path=f"{RESULTS}/wizard-after-recommended.png", full_page=True)

        # Create a read-only user for the second half.
        created = page.evaluate("""([name, password]) => new Promise((res) =>
            OctoPrint.access.users.add({name, password, groups: ["readonly"], permissions: [], active: true})
                .done(() => res(true)).fail((x) => res(x.status)))""", [VIEWER[0], VIEWER[1]])
        check("read-only user can be created", created is True, created)

        # --- Admin: the frontend reports the browser's port once ------------
        # It is sent as soon as the admin is logged in (during the wizard
        # here) and not again on later page loads once it is saved.
        page.goto(URL)
        wait_ui(page)
        page.wait_for_timeout(3000)
        send_port = [c for c in plugin_calls if "send_port=" in c[1]]
        check("admin session reports the port exactly once (send_port -> 204)",
              len(send_port) == 1 and send_port[0][0] == 204, send_port)
        s = settings(page)
        port = s.get("plugins", {}).get("SimplyPrint", {}).get("public_port")
        check("public_port is the browser's port", str(port) == URL.rsplit(":", 1)[1].strip("/"), port)
        check("no uncaught JavaScript errors (admin, incl. first-run wizard)", not page_errors(errors),
              page_errors(errors))
        ctx.close()

        # --- Read-only user: no send_port attempt, no errors ----------------
        ctx = browser.new_context()
        page = ctx.new_page()
        v_errors: list[str] = []
        v_calls: list[tuple[int, str]] = []
        watch(page, v_errors, v_calls)
        # Anonymous visitors get OctoPrint's login page; log in through the
        # API with the CSRF cookie it sets, then load the UI.
        page.goto(URL)
        page.wait_for_load_state("networkidle")
        token = next((c["value"] for c in ctx.cookies() if c["name"].startswith("csrf_token")), "")
        r = ctx.request.post(URL + "api/login", data={"user": VIEWER[0], "pass": VIEWER[1], "remember": False},
                             headers={"X-CSRF-Token": token})
        check("read-only user can log in", r.ok, r.status)
        page.goto(URL)
        wait_ui(page)
        page.wait_for_timeout(3000)
        check("read-only user's page load does not call send_port",
              not [c for c in v_calls if "send_port=" in c[1]], v_calls)
        check("no uncaught JavaScript errors (read-only user)", not page_errors(v_errors),
              page_errors(v_errors))
        page.screenshot(path=f"{RESULTS}/readonly-user.png", full_page=True)

        with open(f"{RESULTS}/browser-errors.json", "w") as f:
            json.dump({"admin": errors, "readonly": v_errors}, f, indent=1)
        browser.close()

    failed = [name for name, ok in results if not ok]
    print(f"== browser: {len(results) - len(failed)}/{len(results)} checks passed", flush=True)
    return min(len(failed), 100)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # report crashes as a failed check
        check("browser test ran without crashing", False, repr(e))
        sys.exit(100)
