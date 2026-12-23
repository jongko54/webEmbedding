#!/usr/bin/env python3
"""Check authenticated capture against a local login site: it works, stays passive, and leaks no secrets."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "python" / "web_embedding" / "installer.py"
MARKER = "PRIVATE-MARKER-4711"
SECRETS = ["AUTHORED-SECRET-1", "SCRIPT-SECRET-2", "CSRF-SECRET-3", "META-SECRET-4", "SHADOW-SECRET-5", "LINK-SECRET-6"]
COOKIE = "session=LIVE-COOKIE-7"

LOGIN = """<!doctype html><title>Login</title><h1>Please log in</h1>
<form action="/login" method="post"><input name="u"><input type="password" name="p"><button>Log in</button></form>"""

DASHBOARD = f"""<!doctype html><title>Dashboard</title><meta name="csrf-token" content="{SECRETS[3]}">
<style>body{{font:16px sans-serif}} .card{{background:#def;padding:20px}}</style>
<h1 class="card">{MARKER}</h1>
<input type="hidden" name="csrf" value="{SECRETS[2]}">
<a href="/account/logoutUser?_csrf={SECRETS[5]}&x=1">Bye</a> <a href="/about?token={SECRETS[5]}">About</a>
<label>API key <input id="a" type="password" value="{SECRETS[0]}"></label>
<label>Token <input id="b" type="password"></label>
<label><input id="toggle" type="checkbox"> Email me</label>
<button type="button" id="danger">Delete everything</button>
<input id="note" type="text" value="hello">
<img alt="" srcset="/img/w_1,h_2/a.png 1x, /img/w_2,h_4/a.png 2x">
<div id="host"></div>
<script>
document.getElementById("b").value = "{SECRETS[1]}";
const root = document.getElementById("host").attachShadow({{mode: "open"}});
root.innerHTML = '<input type="password" value="{SECRETS[4]}">';
const hit = (name) => fetch("/api/" + name, {{method: "POST"}});
document.getElementById("toggle").addEventListener("change", () => hit("toggle"));
document.getElementById("danger").addEventListener("click", () => hit("delete"));
document.getElementById("note").addEventListener("input", () => hit("note"));
</script>"""


class Site(BaseHTTPRequestHandler):
    writes: list[str] = []
    visited: list[str] = []

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send(self, status: int, body: str = "", headers: dict[str, str] | None = None) -> None:
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        self.visited.append(self.path)
        authenticated = COOKIE in (self.headers.get("Cookie") or "")
        if self.path in ("/dashboard", "/strict"):
            if authenticated:
                self._send(200, DASHBOARD)
            elif self.path == "/strict":
                self._send(401, "no")
            else:
                self._send(302, headers={"Location": "/login"})
        elif self.path == "/login":
            self._send(200, LOGIN)
        else:
            self._send(404)

    def do_POST(self) -> None:  # noqa: N802
        self.writes.append(self.path)
        self._send(204)


def run_clone(
    url: str, output_dir: Path, *extra: str, env: dict[str, str] | None = None, command: str = "clone"
) -> tuple[int, dict[str, Any], str]:
    completed = subprocess.run(
        [sys.executable, str(CLI), command, "--url", url, "--output-dir", str(output_dir), "--wait-seconds", "1", *extra],
        capture_output=True,
        text=True,
        env={**os.environ, "WEB_EMBEDDING_TELEMETRY": "0", **(env or {})},
        cwd=str(output_dir.parent),
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(f"clone printed no JSON: {completed.stderr[-600:]}") from error
    return completed.returncode, payload, completed.stderr


def files_containing(root: Path, needle: str) -> list[str]:
    return [str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and needle.encode() in path.read_bytes()]


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def check_authenticated(output: Path, code: int, payload: dict[str, Any], label: str) -> None:
    expect(code == 0 and payload["status"] == "ok", f"{label}: clone failed: {payload.get('warnings')}")
    expect(payload["session_check"]["status"] in {"ok", "possible-login-page"}, f"{label}: {payload['session_check']}")
    expect(MARKER in (output / "snapshot" / "index.html").read_text(), f"{label}: snapshot misses the private page")
    expect(not payload["exact_reuse"], f"{label}: a private page must not be delivered as an iframe")
    for secret in [*SECRETS, COOKIE.split("=")[1]]:
        leaks = files_containing(output, secret)
        expect(not leaks, f"{label}: {secret} leaked into {leaks}")
    expect(not Site.writes, f"{label}: capture changed the live page: {Site.writes}")


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory(prefix="session-capture-") as raw_temp:
            temp = Path(raw_temp).resolve()

            def write_state(name: str, value: str) -> Path:
                path = temp / name
                cookie_name, cookie_value = value.split("=")
                cookie = {
                    "name": cookie_name, "value": cookie_value, "domain": "127.0.0.1", "path": "/",
                    "expires": -1, "httpOnly": True, "secure": False, "sameSite": "Lax",
                }
                path.write_text(json.dumps({"cookies": [cookie], "origins": []}))
                return path

            state = write_state("state.json", COOKIE)
            expired = write_state("expired.json", "session=old")

            exported = temp / "exported" / "state.json"
            dashboard, session = f"{base}/dashboard", ("--storage-state-path", str(state))
            jobs: dict[str, tuple[Any, ...]] = {
                "with-session": (dashboard, *session, "--breakpoints", "mobile", "tablet"),
                "strict": (f"{base}/strict", *session),
                "exporting": (dashboard, *session, "--storage-state-output-path", str(exported)),
                "expired": (dashboard, "--storage-state-path", str(expired)),
                "no-session": (dashboard,),
                "login-itself": (f"{base}/login",),
                "both": (dashboard, *session, "--user-data-dir", str(temp / "profile")),
                "bad-chrome": (dashboard, *session),
            }

            def run_job(name: str) -> tuple[int, dict[str, Any], str]:
                url, *extra = jobs[name]
                env = {"WEB_EMBEDDING_CHROME_PATH": "/nonexistent/chrome"} if name == "bad-chrome" else None
                return run_clone(url, temp / name, *extra, env=env)

            with ThreadPoolExecutor(max_workers=3) as executor:
                results = dict(zip(jobs, executor.map(run_job, jobs)))

            code, payload, _ = results["with-session"]
            check_authenticated(temp / "with-session", code, payload, "storage state")
            snapshot = (temp / "with-session" / "snapshot" / "index.html").read_text()
            expect(f"{base}/img/w_1,h_2/a.png 1x, {base}/img/w_2,h_4/a.png 2x" in snapshot, "srcset URLs with commas were split")
            verify = payload["reproduction"].get("self_verify") or {}
            expect(bool(verify.get("overall_ready_for_exact_clone")), f"storage state: self-verify not ready: {verify.get('score')}")

            code, payload, _ = results["strict"]
            check_authenticated(temp / "strict", code, payload, "401 without a cookie")

            expect(exported.exists() and exported.stat().st_mode & 0o077 == 0, "exported session must exist and be private")
            expect(not files_containing(temp / "exporting", COOKIE.split("=")[1]), "exported session was copied into the output directory")

            code, payload, stderr = results["expired"]
            expect(code == 1 and payload["status"] == "failed", "an expired session must fail")
            expect("session was not accepted" in stderr, f"expired session message missing: {stderr}")

            expect(payload["deliverables"] == {}, "a rejected session must not deliver the login page")

            site, expired_site = (
                run_clone(dashboard, temp / f"site-{path.stem}", "--storage-state-path", str(path), "--max-pages", "2", "--delay-seconds", "0", command="clone-site")
                for path in (state, expired)
            )
            expect(site[0] == 0 and site[1]["page_count"] == 1, f"clone-site with a session: {site[2]}")
            for secret in SECRETS:
                expect(secret not in json.dumps(site[1]) and not files_containing(temp / "site-state", secret), f"clone-site leaked {secret}")
            expect(not any("logout" in path for path in Site.visited), "clone-site followed a logout link")
            expect(expired_site[0] == 1 and "session was not accepted" in expired_site[2], f"clone-site accepted an expired session: {expired_site[2]}")

            code, payload, stderr = results["no-session"]
            expect(code == 0 and payload["session_check"]["status"] == "login-page", "login redirect was not reported")
            expect("--storage-state-path" in stderr and not payload["exact_ready"], f"login redirect hint missing: {stderr}")

            code, payload, _ = results["login-itself"]
            expect(code == 0 and payload["session_check"]["status"] == "ok", "cloning a login page on purpose must not warn")

            code, payload, stderr = results["bad-chrome"]
            expect(code == 1 and "WEB_EMBEDDING_CHROME_PATH points to a missing file" in stderr, f"bad Chrome path: {stderr}")

            code, payload, stderr = results["both"]
            expect(code == 1 and "not both" in stderr, f"conflicting session inputs: {stderr}")
    finally:
        server.shutdown()
    print("Session capture smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
