#!/usr/bin/env python3
"""Smoke checks for multi-page site cloning, with an in-memory site instead of a network or browser."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.error import HTTPError
from urllib.parse import unquote, urljoin, urlsplit


ORIGIN = "https://site.example"
SHARED = "assets/" + "a" * 20 + ".png"
VOLATILE = "assets/" + "b" * 20 + ".svg"
FONT = "assets/" + "c" * 20 + ".woff2"
LAZY_URL = "https://cdn.example/lazy.svg?a=1&b=2"
LAZY = f"assets/{hashlib.sha1(LAZY_URL.encode()).hexdigest()[:20]}.svg"
HTML = {"content-type": "text/html; charset=utf-8"}


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_module() -> Any:
    mcp_root = repo_root() / "bundle" / "source-first-clone" / "mcp"
    if str(mcp_root) not in sys.path:
        sys.path.insert(0, str(mcp_root))
    from source_first_clone import site_clone

    return site_clone


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def page_html(url: str, links: str) -> str:
    return (
        f'<!DOCTYPE html><html><head><meta name="web-embedding-snapshot" content="{url}">'
        f'<style>@font-face{{src:url("{FONT}")}} .a{{background:url("{VOLATILE}")}}</style></head><body>'
        f'<img src="{SHARED}" srcset="{SHARED} 1x, https://cdn.example/x.png 2x, {VOLATILE} 3x" alt="a > b">'
        f'<div style="background:url(&quot;{SHARED}&quot;)"></div>'
        f'<svg viewBox="0 0 1 1"><use href="{VOLATILE}#icon"></use></svg>'
        f'<x-card><template shadowrootmode="open"><style>i{{mask:url("{SHARED}")}}</style>'
        f'<img src="{SHARED}"></template></x-card>'
        f'<img class="lazy" src="{LAZY_URL.replace("&", "&amp;")}#icon">'
        f"<p>text {SHARED} stays</p>{links}"
        f'<script data-web-embedding-define>"{SHARED}"</script></body></html>'
    )


SITE: dict[str, Any] = {
    "/robots.txt": (200, {}, b"User-agent: *\nDisallow: /private\nDisallow: /*?secret=\nAllow: /private/ok\nCrawl-delay: 3\n"),
    "/": (
        f'<a href="{ORIGIN}/about?utm_source=x#team">About</a><a href="{ORIGIN}/about/">About again</a>'
        f'<a href="{ORIGIN}/old">Old</a><a href="{ORIGIN}/away">Away</a><a href="{ORIGIN}/loop">Loop</a>'
        f'<a href="{ORIGIN}/private/x">Private</a><a href="{ORIGIN}/list?secret=1">Wildcard</a>'
        f'<a href="{ORIGIN}/logout">Bye</a><a href="{ORIGIN}/x9"><b>Log out</b></a>'
        f'<a href="{ORIGIN}/sneaky">Sneaky</a><a href="{ORIGIN}/cart?add-to-cart=5">Buy</a>'
        f'<a href="{ORIGIN}/file.pdf">PDF</a><a href="{ORIGIN}/report">Report</a>'
        f'<a href="{ORIGIN}/%EC%86%8C%EA%B0%9C/%ED%9A%8C%EC%82%AC">Intro</a><a href="{ORIGIN}/broken">Broken</a>'
        f'<a href="{ORIGIN}/crash">Crash</a><a href="{ORIGIN}/assets">Assets</a><a href="{ORIGIN}/CON">Con</a>'
        f'<a href="{ORIGIN}/%2e%2e%2f%2e%2e%2fetc">Dots</a><a href="{ORIGIN}/{"long" * 100}">Long</a>'
        f'<a href="{ORIGIN}/About.html">Case</a><a href="{ORIGIN}/#top">Top</a>'
        '<a href="mailto:a@site.example">Mail</a><a href="https://other.example/z">Other</a>'
    ),
    "/about": f'<a href="{ORIGIN}/">Home</a><a href="{ORIGIN}/about#team">Team</a><a href="{ORIGIN}/deep/one">Deep</a>',
    "/deep/one": f'<a href="{ORIGIN}/deep/two">Too deep</a><a href="{ORIGIN}/old?gclid=1#a&amp;b">Old</a>',
    "/old": (301, {"location": "/about"}, b""),
    "/away": (302, {"location": "https://other.example/"}, b""),
    "/loop": (302, {"location": "/loop2"}, b""),
    "/loop2": (302, {"location": "/loop"}, b""),
    "/sneaky": (302, {"location": "/logout"}, b""),
    "/report": (200, {"content-type": "application/pdf"}, b""),
    "/broken": (500, HTML, b""),
    "/crash": "",
    "/소개/회사": "",
    "/assets": "",
    "/CON": "",
    "/../../etc": "",
    f"/{'long' * 100}": "",
    "/About.html": "",
}


class FakeSite:
    def __init__(self, site: dict[str, Any]):
        self.site = site
        self.requested: list[str] = []
        self.captured: list[str] = []

    def http_get(self, url: str, timeout: int, cookies: Any = None, read_limit: int = 0) -> tuple[int, dict[str, str], bytes]:
        self.requested.append(url)
        check(url.startswith(ORIGIN), f"requested a foreign origin: {url}")
        entry = self.site.get(unquote(urlsplit(url).path).rstrip("/") or "/")
        if entry is None:
            return 404, HTML, b""
        return (200, HTML, b"") if isinstance(entry, str) else entry

    def capture(self, url: str, snapshot_dir: str) -> dict[str, Any]:
        self.captured.append(url)
        path = unquote(urlsplit(url).path).rstrip("/") or "/"
        if path == "/crash":
            raise RuntimeError("browser died")
        root = Path(snapshot_dir)
        (root / "assets").mkdir(parents=True)
        (root / "index.html").write_text(page_html(url, self.site[path]), encoding="utf-8")
        (root / SHARED).write_bytes(b"shared")
        (root / FONT).write_bytes(b"font")
        (root / VOLATILE).write_bytes(b"<svg>about</svg>" if path == "/about" else b"<svg/>")
        if path == "/about":
            (root / LAZY).write_bytes(b"lazy")
        (root / "assets" / ("d" * 20 + ".css")).write_bytes(b"unreferenced")
        return {"available": True, "finalUrl": url, "title": path, "captures": {"snapshot": {"available": True}}}


def install(module: Any, site: dict[str, Any]) -> tuple[FakeSite, list[float]]:
    fake = FakeSite(site)
    waits: list[float] = []
    module._http_get = fake.http_get
    module.time.sleep = waits.append
    module.audit_reference_url = lambda url, **kwargs: {
        "decision": "blocked" if kwargs.get("license_text") else "local_capture_recommended",
        "policy": {"mode": "blocked" if kwargs.get("license_text") else "rebuild"},
        "blockers": ["no permission"] if kwargs.get("license_text") else [],
    }
    return fake, waits


def assert_references_resolve(root: Path) -> None:
    for path in root.rglob("*.html"):
        html = path.read_text(encoding="utf-8")
        for value in re.findall(r"(?:href|src)=\"([^\"]*)\"|url\((?:&quot;|\")([^\"&]*)", html):
            reference = (value[0] or value[1]).split("#")[0]
            if not reference or re.match(r"[a-z]+:", reference):
                continue
            target = (path.parent / unquote(reference)).resolve()
            check(target.is_file() and root in target.parents, f"{path}: dangling reference {reference}")


def assert_crawl(module: Any, root: Path) -> None:
    fake, waits = install(module, SITE)
    result = module.clone_site(ORIGIN + "/?utm_campaign=z", root, max_pages=30, max_depth=2, capture=fake.capture)
    check(result["available"] is True, f"clone failed: {result}")
    by_path = {unquote(urlsplit(page["url"]).path): page for page in result["pages"]}
    reasons = {unquote(item["url"]).replace(ORIGIN, ""): item["reason"] for item in result["skipped"]}

    check(result["page_count"] == 9, f"unexpected page count: {result['page_count']} {sorted(by_path)}")
    check(by_path["/"]["local_path"] == "index.html", "start page must be index.html")
    check(by_path["/about"]["local_path"] == "about/index.html", f"unexpected path: {by_path['/about']}")
    check(by_path["/소개/회사"]["local_path"] == "소개/회사/index.html", "unicode path lost")
    check(by_path["/away"]["error"] == "cross-origin-redirect", f"cross-origin redirect: {by_path['/away']}")
    check(by_path["/away"]["final_url"] == "https://other.example/", "redirect target not recorded")
    check(by_path["/loop"]["error"] == "redirect-loop", "redirect loop not detected")
    check(by_path["/broken"]["status"] == 500 and by_path["/broken"]["local_path"] is None, "500 page not recorded")
    check("browser died" in by_path["/crash"]["error"], "capture crash not isolated")

    for path in ("/logout", "/x9", "/sneaky", "/cart?add-to-cart=5"):
        check(reasons.get(path, "").startswith("unsafe-link"), f"{path} not skipped as unsafe: {reasons.get(path)}")
    for path in ("/private/x", "/list?secret=[REDACTED]"):
        check(reasons.get(path) == "robots-disallowed", f"{path} not skipped by robots: {reasons.get(path)}")
    check(reasons["/file.pdf"] == "non-html" and reasons["/report"].startswith("non-html"), "non-HTML not skipped")
    check(reasons["/deep/two"] == "max-depth", "depth limit not applied")
    check(reasons["/old"].startswith("duplicate of"), "redirect to a cloned page not deduplicated")
    check(reasons["mailto:a@site.example"] == "non-http-link", "mailto not reported")
    requested = " ".join(fake.requested)
    for path in ("/logout", "/x9", "/private", "secret=1", "add-to-cart", "file.pdf", "utm_"):
        check(path not in requested, f"{path} was requested")
    check(len(fake.captured) == len(set(fake.captured)), "a page was captured twice")
    check(bool(waits) and min(waits) == 3, f"crawl-delay was not honoured: {waits}")

    local_paths = [page["local_path"] for page in result["pages"] if page["local_path"]]
    check(len({path.casefold() for path in local_paths}) == len(local_paths), f"paths collide: {local_paths}")
    for path in local_paths:
        check(".." not in path and all(len(part.encode("utf-8")) <= 100 for part in path.split("/")), f"unsafe path {path}")
        check(not re.match(r"(?i)(con|assets)/", path), f"reserved name used: {path}")

    home = (root / "index.html").read_text(encoding="utf-8")
    about = (root / "about" / "index.html").read_text(encoding="utf-8")
    deep = (root / "deep" / "one" / "index.html").read_text(encoding="utf-8")
    check('<a href="about/index.html#team">About' in home and '<a href="#top">Top' in home, "home links not localized")
    check('<a href="../index.html">Home' in about and '<a href="#team">Team' in about, "about links not localized")
    check('<a href="../../about/index.html#a&amp;b">Old' in deep, "redirect alias link not localized")
    check(f'<a href="{ORIGIN}/logout">' in home and '<a href="https://other.example/z">' in home, "other links must stay")
    check(f'src="../../{SHARED}"' in deep and f"url(&quot;../../{SHARED}&quot;)" in deep, "asset depth is wrong")
    check(f'srcset="../../{SHARED} 1x, https://cdn.example/x.png 2x, ../../{VOLATILE} 3x"' in deep, "srcset is wrong")
    check(f'<use href="../../{VOLATILE}#icon">' in deep, "<use> fragment lost")
    check(f"<p>text {SHARED} stays</p>" in deep and f'define>"{SHARED}"<' in deep, "text or script was rewritten")
    check(VOLATILE not in about, "conflicting asset content was merged")
    check(f'class="lazy" src="{LAZY}#icon"' in home, "asset captured on another page was not reused")
    assert_references_resolve(root)
    check(len(list((root / "assets").iterdir())) == 5, "assets were not deduplicated")
    check(result["assets"]["renamed_conflicts"] == 1, f"asset conflict not reported: {result['assets']}")

    manifest = json.loads((root / "site-manifest.json").read_text(encoding="utf-8"))
    written = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    check({item["path"] for item in manifest["files"]} | {"site-manifest.json"} == written, "manifest does not list all files")


def assert_output_dir_rules(module: Any, root: Path, scratch: Path) -> None:
    fake, _ = install(module, SITE)

    def clone(target: Path, **options: Any) -> dict[str, Any]:
        return module.clone_site(ORIGIN + "/", target, capture=fake.capture, **options)

    again = clone(root, max_pages=1)
    check(again["available"] is True and not (root / "about").exists(), f"an unmodified clone must be replaceable: {again}")
    check(any(item["reason"] == "max-pages" for item in again["skipped"]), "page limit not reported")

    (root / "notes.txt").write_text("mine")
    before = len(fake.requested)
    refused = clone(root)
    check(refused["available"] is False and "notes.txt" in refused["error"], f"user file ignored: {refused}")
    check(len(fake.requested) == before and (root / "notes.txt").read_text() == "mine", "refusal must come first")
    (root / "notes.txt").unlink()
    (root / "index.html").write_text("edited")
    check(clone(root)["available"] is False, "an edited page must not be overwritten")

    foreign = scratch / "foreign"
    foreign.mkdir()
    (foreign / "index.html").write_text("mine")
    check(clone(foreign)["available"] is False and (foreign / "index.html").read_text() == "mine", "foreign dir touched")


def assert_refusals(module: Any, scratch: Path) -> None:
    def clone(site: dict[str, Any], name: str, **options: Any) -> tuple[dict[str, Any], FakeSite]:
        fake, _ = install(module, site)
        return module.clone_site(ORIGIN + "/", scratch / name, capture=fake.capture, **options), fake

    result, fake = clone(SITE, "policy", license_text="All rights reserved")
    check(result["available"] is False and "policy" in result["error"] and not fake.captured, "policy block ignored")
    for status in (503, 429, 401):
        result, fake = clone({**SITE, "/robots.txt": (status, {}, b"")}, "robots")
        check(result["available"] is False and not fake.captured, f"robots.txt {status} must mean disallowed")
    result, _ = clone({**SITE, "/robots.txt": (404, {}, b"")}, "norobots", max_pages=1)
    check(result["available"] is True, "robots.txt 404 must mean allowed")

    (scratch / "state.json").write_text('{"cookies": []}')
    session = {"storage_state_path": str(scratch / "state.json"), "max_pages": 1}
    for name, options, expected in (
        ("anonymous", {"max_pages": 1}, False),
        ("session", session, True),
        ("session-blocked", {**session, "license_text": "All rights reserved"}, False),
    ):
        fake, _ = install(module, SITE)

        def unauthorized(url: str, **kwargs: Any) -> dict[str, Any]:
            raise HTTPError(url, 401, "Unauthorized", None, None)

        module.audit_reference_url = unauthorized
        result = module.clone_site(ORIGIN + "/", scratch / name, capture=fake.capture, **options)
        check(result["available"] is expected and bool(fake.captured) is expected, f"401 audit, {name}: {result}")

    links = "".join(f'<a href="{ORIGIN}/p{index}">p</a>' for index in range(6))
    limited: dict[str, Any] = {"/": links, **{f"/p{index}": (429, {"retry-after": "7"}, b"") for index in range(6)}}
    fake, waits = install(module, limited)
    result = module.clone_site(ORIGIN + "/", scratch / "limited", capture=fake.capture)
    check(result["available"] is True and bool(result["stopped_early"]), f"429 did not stop the crawl: {result}")
    check(sum("/p" in url for url in fake.requested) == 2 and 7 in waits, f"429 handling: {fake.requested} {waits}")

    result, fake = clone(SITE, "filters", include=["/about", "/deep/*"], exclude=["/deep/two"])
    check({urlsplit(url).path for url in fake.captured} == {"/", "/about", "/deep/one"}, f"filters: {fake.captured}")
    check(module.clone_site("https://user:pw@site.example/", scratch / "creds")["available"] is False, "credentials accepted")
    check(urljoin(ORIGIN, "/a") == module.normalize_url("HTTPS://SITE.example:443/a#x"), "normalization")


def main() -> int:
    module = load_module()
    with TemporaryDirectory(prefix="site-clone-smoke-") as temp_name:
        scratch = Path(temp_name).resolve()
        assert_crawl(module, scratch / "site")
        assert_output_dir_rules(module, scratch / "site", scratch)
        assert_refusals(module, scratch)
    print("Site clone smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
