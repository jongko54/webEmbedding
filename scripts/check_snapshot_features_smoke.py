#!/usr/bin/env python3
"""Check section clones, responsive merging, and exports end to end against a local page."""

from __future__ import annotations

import json
import os
import re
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

# The script lays out the page per viewport, which a script-free snapshot cannot do by itself.
PAGE = """<!doctype html><html><head><title>Features</title><style>
body { margin: 0; font: 16px sans-serif; background: #fafafa }
.page { background: #113355; padding: 24px }
.page::before { content: "ANCESTOR"; display: block; height: 200px; background: red }
.gradient { fill: url(#shade) }
.page .card { color: white; border: 2px solid #ffcc00; padding: 16px; width: 60% }
.grid { position: relative } .tile { height: 80px; background: #cde; margin: 4px }
@media (max-width: 700px) { .page .card { width: auto } }
</style></head><body>
<svg style="display:none"><symbol id="dot" viewBox="0 0 10 10"><circle cx="5" cy="5" r="5"/></symbol>
<linearGradient id="shade"><stop stop-color="#ffcc00"/></linearGradient></svg>
<div class="page"><div class="card" id="card"><h2>Section title</h2>
<svg width="20" height="20" fill="#ffcc00"><use href="#dot"></use></svg><svg width="40" height="20"><rect class="gradient" width="40" height="20"/></svg></div></div>
<p>Unrelated paragraph</p>
<div class="grid"><div class="tile">One</div><div class="tile">Two</div><div class="tile promo">Promo</div></div>
<footer>Footer</footer>
<script>
const wide = innerWidth > 1000, grid = document.querySelector(".grid"), columns = wide ? 3 : innerWidth > 600 ? 2 : 1;
document.querySelectorAll(".tile").forEach((tile, i) => {
  tile.style.position = "absolute";
  tile.style.width = (innerWidth / columns - 8) + "px";
  tile.style.left = (i % columns) * innerWidth / columns + "px";
  tile.style.top = Math.floor(i / columns) * 88 + "px";
});
grid.style.height = Math.ceil(3 / columns) * 88 + "px";
if (!wide) document.querySelector(".promo").style.display = "none";
</script></body></html>"""


# Phones get a banner and lose the ad, only desktop shifts the tile, and one property name is hostile.
HARD_PAGE = """<!doctype html><html><head><title>Hard</title><style>body{font:16px sans-serif}div{padding:8px}</style></head><body>
<div>Header text</div><div class="ad">Desktop ad</div><div>Main text</div><div id="tile">Tile</div><div>Footer text</div>
<script>
if (innerWidth > 1000) {
  tile.style.transform = "translateX(40px)"; tile.style.marginLeft = "30px"; tile.style.fontSize = "40px";
} else {
  document.querySelector(".ad").remove();
  const banner = document.createElement("div"); banner.textContent = "Phone banner"; document.body.prepend(banner);
  tile.style.setProperty("--x</style><img src=x onerror=alert(1)>", "1");
  tile.style.setProperty("--open", "'unclosed");
}
</script></body></html>"""


class Site(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        body = {"/": PAGE, "/hard": HARD_PAGE}.get(self.path, "").encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_clone(url: str, output_dir: Path, *extra: str) -> tuple[int, dict[str, Any], str]:
    completed = subprocess.run(
        [sys.executable, str(CLI), "clone", "--url", url, "--output-dir", str(output_dir), "--wait-seconds", "1", *extra],
        capture_output=True,
        text=True,
        env={**os.environ, "WEB_EMBEDDING_TELEMETRY": "0"},
    )
    try:
        return completed.returncode, json.loads(completed.stdout), completed.stderr
    except json.JSONDecodeError as error:
        raise AssertionError(f"clone printed no JSON: {completed.stderr[-600:]}") from error


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    jobs = {
        "page": ("--breakpoints", "mobile", "tablet", "--single-file", "--react", "vite"),
        "section": ("--selector", "#card", "--single-file"),
        "missing": ("--selector", ".nope"),
        "hard": ("--breakpoints", "mobile"),
    }
    paths = {"hard": "hard"}
    try:
        with tempfile.TemporaryDirectory(prefix="snapshot-features-") as raw_temp:
            temp = Path(raw_temp).resolve()
            with ThreadPoolExecutor(max_workers=3) as executor:
                results = dict(zip(jobs, executor.map(lambda name: run_clone(url + paths.get(name, ""), temp / name, *jobs[name]), jobs)))

            code, payload, stderr = results["page"]
            expect(code == 0, f"page clone failed: {stderr}")
            html = (temp / "page" / "snapshot" / "index.html").read_text()
            style = re.search(r"<style data-web-embedding-responsive>(.*?)</style>", html, re.S)
            expect(style is not None, "breakpoint layout was not merged")
            expect("max-width: 507px" in style.group(1) and "min-width: 652px" in style.group(1), f"unexpected ranges: {style.group(1)[:300]}")
            used = set(re.findall(r'\[data-web-embedding-key="(\d+)"\]', html))
            kept = set(re.findall(r' data-web-embedding-key="(\d+)"', html.replace(style.group(0), "")))
            expect(used == kept, "layout keys must exist exactly where a rule uses them")
            expect(not list((temp / "page" / "snapshot").glob("layout.json")), "layout.json must not ship with the clone")
            reports = payload["reproduction"]["self_verify"]["breakpoints"]["reports"]
            expect(
                len(reports) == 2 and all((report["visual_qa"] or {}).get("ready") for report in reports),
                f"breakpoints must match after merging: {[(r['name'], (r['visual_qa'] or {}).get('score')) for r in reports]}",
            )
            deliverables = payload["deliverables"]
            single = Path(deliverables["single_file"]).read_text()
            expect("Unrelated paragraph" in single and not re.search(r"assets/[0-9a-f]{20}", single), "single file is not self-contained")
            expect((Path(deliverables["react"]) / "package.json").exists(), "React project missing")

            code, payload, stderr = results["section"]
            expect(code == 0, f"section clone failed: {stderr}")
            section = Path(payload["deliverables"]["snapshot"]).read_text()
            expect("Section title" in section and "Unrelated paragraph" not in section and "Footer" not in section, "section has the wrong content")
            expect('id="dot"' in section, "the SVG symbol used by the section was dropped")
            expect(payload["verification"]["score"] >= 95, f"section differs from the page: {payload['verification']}")
            expect("Section title" in Path(payload["deliverables"]["single_file"]).read_text(), "section single file missing")

            expect("ANCESTOR" in section and "[data-web-embedding-ancestor]::before" in section, "ancestor decoration is not suppressed")
            expect('id="shade"' in section, "the gradient used from CSS was dropped")

            code, payload, stderr = results["hard"]
            expect(code == 0, f"hard page failed: {stderr}")
            hard = (temp / "hard" / "snapshot" / "index.html").read_text()
            expect("onerror" not in hard and "unclosed" not in hard, "a page-chosen property reached the stylesheet")
            keys = {text: key for key, text in re.findall(r'<div[^>]* data-web-embedding-key="(\d+)"[^>]*>([^<]+)</div>', hard)}
            hidden = set(re.findall(r'\[data-web-embedding-key="(\d+)"\] { display: none', hard))
            expect({text for text, key in keys.items() if key in hidden} == {"Desktop ad"}, f"wrong elements hidden: {keys} {hidden}")
            rule = re.search(r'\[data-web-embedding-key="%s"\] { ([^}]*)}' % keys["Tile"], hard)
            expect(
                rule is not None and all(part in rule.group(1) for part in ("transform: none", "margin-left: 0px", "font-size: 16px")),
                f"desktop-only styles were not undone: {rule and rule.group(1)}",
            )
            expect("only at 390px could not be added" in stderr, f"missing banner was not reported: {stderr}")

            # Another page into the same folder must not leave the first one's files behind.
            code, payload, stderr = run_clone(url, temp / "page", "--selector", "footer", "--breakpoints", "mobile")
            expect(code == 0 and "Not used with a selector: breakpoints" in stderr, f"ignored option was not reported: {stderr}")
            expect(not (temp / "page" / "index.single.html").exists(), "the previous single file survived")

            code, payload, stderr = results["missing"]
            expect(code == 1 and "No element matches" in stderr, f"missing selector: {stderr}")
    finally:
        server.shutdown()
    print("Snapshot features smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
