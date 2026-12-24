#!/usr/bin/env python3
"""Run a URL-only clone and release-install smoke test."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def run(command: list[str], cwd: Path, *, output: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if output is None:
        completed = subprocess.run(command, cwd=cwd, env=env, text=True, check=False)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w") as handle:
            completed = subprocess.run(
                command,
                cwd=cwd,
                env=env,
                text=True,
                stdout=handle,
                stderr=subprocess.PIPE,
                check=False,
            )
    if completed.returncode != 0:
        command_text = " ".join(command)
        stderr = completed.stderr or ""
        raise RuntimeError(f"{command_text} failed with {completed.returncode}\n{stderr}")
    return completed


def assert_release_archive_clean(archive_path: Path) -> None:
    with tarfile.open(archive_path, "r:gz") as archive:
        bad_members = [
            member.name
            for member in archive.getmembers()
            if {"__pycache__", "node_modules"} & set(Path(member.name).parts) or member.name.endswith(".pyc")
        ]
    if bad_members:
        raise AssertionError(f"release archive contains generated files: {bad_members[:5]}")


def assert_dist_contents(dist_dir: Path) -> None:
    expected = {
        "source-first-clone-bundle.tar.gz",
        "install.py",
        "install.sh",
        "SHA256SUMS",
    }
    actual = {path.name for path in dist_dir.iterdir() if path.is_file()}
    if actual != expected:
        raise AssertionError(f"dist contents mismatch: expected {sorted(expected)}, got {sorted(actual)}")


def load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict):
        raise AssertionError(f"{path} did not contain a JSON object")
    return payload


def assert_exact_ready_semantics(root: Path) -> None:
    sys.path.insert(0, str(root / "bundle" / "source-first-clone" / "mcp"))
    from source_first_clone.orchestration import _exact_reuse_ready  # noqa: PLC0415

    if _exact_reuse_ready({"verification": {"status": "captured-candidate"}}):
        raise AssertionError("exact_ready should stay false when verification lacks ready flags")
    if _exact_reuse_ready(
        {"verification": {"ready_for_exact_reuse": False, "ready_for_exact_clone": False}}
    ):
        raise AssertionError("exact_ready should stay false when verification reports not ready")
    if _exact_reuse_ready({"snippets": {"html": "<iframe></iframe>"}}):
        raise AssertionError("exact_ready should stay false when exact_reuse lacks verification")
    if not _exact_reuse_ready({"verification": {"ready_for_exact_reuse": True}}):
        raise AssertionError("exact_ready should follow ready_for_exact_reuse=true")


def assert_verification_similarity_semantics() -> None:
    from source_first_clone.verification_support import _dom_check, _screenshot_drift_flags, _styles_check  # noqa: PLC0415

    stable_full_page_metrics = {
        "width_similarity": 1.0,
        "height_similarity": 0.9615,
        "grid_similarity": 0.99,
        "band_similarity": 0.99,
        "quadrant_similarity": 0.99,
        "pixel_mismatch_ratio": 0.014,
    }
    flags = _screenshot_drift_flags(stable_full_page_metrics, (390, 5048), (390, 4854))
    if "viewport-or-breakpoint drift" in flags:
        raise AssertionError(f"stable full-page height delta was treated as breakpoint drift: {flags}")
    unstable_flags = _screenshot_drift_flags(
        {**stable_full_page_metrics, "height_similarity": 0.8, "grid_similarity": 0.7},
        (390, 5048),
        (390, 4038),
    )
    if "viewport-or-breakpoint drift" not in unstable_flags:
        raise AssertionError(f"material viewport drift was not reported: {unstable_flags}")

    style_ref = [
        {
            "tag": "a",
            "text": "Docs",
            "rect": {"width": 160, "height": 32},
            "styles": {"display": "block", "fontFamily": "Inter", "fontSize": "12.8px"},
            "styleSignature": "a|docs|12.8px",
        },
        {
            "tag": "section",
            "text": "Reference section",
            "rect": {"width": 720, "height": 240},
            "styles": {"display": "grid", "fontFamily": "Inter", "fontSize": "16px"},
            "styleSignature": "section|reference|16px",
        },
    ]
    style_candidate = [
        {
            "tag": "a",
            "text": "Docs",
            "rect": {"width": 160, "height": 32},
            "styles": {"display": "block", "fontFamily": "Inter", "fontSize": "14px"},
            "styleSignature": "a|docs|14px",
        },
        {
            "tag": "section",
            "text": "Reference section",
            "rect": {"width": 720, "height": 240},
            "styles": {"display": "grid", "fontFamily": "Inter", "fontSize": "16px"},
            "styleSignature": "section|reference|16px",
        },
        {
            "tag": "span",
            "text": "Runtime helper",
            "rect": {"width": 24, "height": 24},
            "styles": {"display": "inline", "fontFamily": "Inter", "fontSize": "16px"},
            "styleSignature": "span|helper|16px",
        },
    ]
    style_check = _styles_check(
        {"available": True, "content": style_ref},
        {"available": True, "content": style_candidate},
    )
    style_details = style_check.get("details") or {}
    if not style_details.get("tag_coverage_overlap", 0) > style_details.get("tag_overlap", 0):
        raise AssertionError(f"style tag coverage did not account for runtime helpers: {style_check}")
    if not style_details.get("font_size_similarity", 0) > style_details.get("font_size_overlap", 0):
        raise AssertionError(f"numeric font-size similarity did not smooth near-token drift: {style_check}")
    if not style_details.get("style_token_coverage_overlap", 0) > style_details.get("signature_coverage_overlap", 0):
        raise AssertionError(f"style token coverage did not reduce brittle signature matching: {style_check}")

    def element(tag: str, children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {"type": "element", "tag": tag, "children": children or []}

    dom_ref = element("html", [element("body", [element("main", [element("section", [element("p")])])])])
    dom_candidate = element(
        "html",
        [
            element("head", [element("meta"), element("script")]),
            element("body", [element("main", [element("section", [element("p"), element("span")])])]),
        ],
    )
    dom_check = _dom_check(
        {"available": True, "content": dom_ref},
        {"available": True, "content": dom_candidate},
    )
    dom_details = dom_check.get("details") or {}
    if not dom_details.get("tag_coverage_overlap", 0) > dom_details.get("tag_overlap", 0):
        raise AssertionError(f"DOM tag coverage did not account for runtime-added tags: {dom_check}")


def assert_site_profile_routing_semantics() -> None:
    from source_first_clone.planning import plan_reproduction_path  # noqa: PLC0415
    from source_first_clone.site_profile import classify_site_profile  # noqa: PLC0415

    def profile(
        html: str,
        *,
        frame_policy: dict[str, Any] | None = None,
        platform_adapter: dict[str, Any] | None = None,
        candidate_urls: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return classify_site_profile(
            final_url="https://fixture.example/",
            html=html,
            headers={},
            frame_policy=frame_policy or {"embeddable": True},
            platform_adapter=platform_adapter or {"platform": "generic"},
            candidate_urls=candidate_urls or [],
        )

    def assert_contains_all(name: str, values: Any, expected: set[str], label: str) -> None:
        if not isinstance(values, list):
            raise AssertionError(f"{name}: {label} should be a list, got {type(values).__name__}")
        missing = expected.difference(str(item) for item in values)
        if missing:
            raise AssertionError(f"{name}: missing {label} values {sorted(missing)}")

    cases = [
        {
            "name": "direct iframe exact candidate",
            "html": "<main><h1>Static document</h1><p>Stable source.</p></main>",
            "candidates": [{"kind": "direct-iframe", "url": "https://fixture.example/"}],
            "surface": "static-document",
            "mode": "embed",
            "route": {
                "acquisition_profile": "static-first",
                "renderer_route": "exact-reuse",
                "renderer_family": "document-next-app",
            },
            "depths": {"dom", "computed-styles", "interactions"},
        },
        {
            "name": "app shell",
            "html": "<div id='root'></div><script src='/react-dom.js'></script>",
            "surface": "js-app-shell-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "browser-deep-capture",
                "renderer_route": "runtime-first-bounded-rebuild",
                "renderer_family": "app-shell-dashboard-next-app",
            },
            "depths": {"runtime-html", "network"},
            "plan_required": {"shell topology / panel summary", "breakpoint variants"},
            "plan_stage": "renderer",
        },
        {
            "name": "auth app shell",
            "html": "<input type='password'><script src='/react-dom.js'></script>",
            "surface": "authenticated-app-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "session-aware-browser-capture",
                "renderer_route": "runtime-first-bounded-rebuild",
                "renderer_family": "app-shell-dashboard-next-app",
            },
            "depths": {"runtime-html", "network", "session-state"},
            "plan_required": {"shell topology / panel summary", "session context or storage state"},
            "plan_stage": "renderer",
        },
        {
            "name": "app-first public gate",
            "html": "<main><a>앱에서 보기</a><a href='intent://product/1'>Open app</a><p>로그인 후 시세를 확인하세요</p></main>",
            "surface": "authenticated-app-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "session-aware-browser-capture",
                "renderer_route": "runtime-first-bounded-rebuild",
                "renderer_family": "app-shell-dashboard-next-app",
            },
            "depths": {"runtime-html", "network", "session-state", "app-gate-evidence", "native-app-deep-links"},
            "signals": {"app_gate_detected": True, "app_deep_link_detected": True, "app_login_gate_detected": True},
            "plan_required": {"shell topology / panel summary", "session context or storage state"},
            "plan_stage": "renderer",
        },
        {
            "name": "app-first public gate with iframe candidate",
            "html": "<main><a>앱에서 보기</a><a href='intent://product/1'>Open app</a><p>로그인 후 시세를 확인하세요</p><iframe src='https://fixture.example/promo'></iframe></main>",
            "candidates": [{"kind": "direct-iframe", "url": "https://fixture.example/promo"}],
            "surface": "authenticated-app-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "session-aware-browser-capture",
                "renderer_route": "runtime-first-bounded-rebuild",
                "renderer_family": "app-shell-dashboard-next-app",
            },
            "depths": {"runtime-html", "network", "session-state", "app-gate-evidence", "native-app-deep-links"},
            "signals": {"app_gate_detected": True, "app_deep_link_detected": True, "app_login_gate_detected": True},
            "plan_required": {"shell topology / panel summary", "session context or storage state"},
            "plan_stage": "renderer",
        },
        {
            "name": "public app download badges",
            "html": "<main><h1>Public page</h1><p>Download on the App Store</p><p>Get it on Google Play</p></main>",
            "surface": "static-document",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "static-first",
                "renderer_route": "bounded-rebuild",
                "renderer_family": "document-next-app",
            },
            "depths": {"dom", "computed-styles", "interactions"},
            "signals": {"app_promo_detected": True, "app_gate_detected": False},
        },
        {
            "name": "visual canvas",
            "html": "<canvas></canvas><script>three.js webgl</script>",
            "surface": "canvas-or-webgl-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "visual-runtime-capture",
                "renderer_route": "visual-fallback-rebuild",
                "renderer_family": "visual-fallback-next-app",
            },
            "depths": {"canvas-surface"},
            "plan_required": {"viewport screenshot set", "network manifest"},
            "visual_fallback_model": "full-viewport-stage-with-overlay-chrome",
        },
        {
            "name": "decorative app canvas",
            "html": "<canvas></canvas><div id='root'></div><script src='/react-dom.js'></script>",
            "surface": "js-app-shell-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "browser-deep-capture",
                "renderer_route": "runtime-first-bounded-rebuild",
                "renderer_family": "app-shell-dashboard-next-app",
            },
            "depths": {"runtime-html", "network", "canvas-surface"},
            "signals": {"canvas_detected": True, "canvas_dominant": False},
            "plan_required": {"shell topology / panel summary"},
            "plan_stage": "renderer",
        },
        {
            "name": "multi-frame",
            "html": "<iframe src='/a'></iframe><iframe src='/b'></iframe>",
            "surface": "multi-frame-document-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "frame-aware-capture",
                "renderer_route": "bounded-rebuild",
                "renderer_family": "frame-aware-document-next-app",
            },
            "depths": {"frame-documents"},
            "plan_required": {"frame document summaries", "network manifest"},
        },
        {
            "name": "content hub longform",
            "html": (
                "<main><section><h1>Docs</h1><p>Intro</p></section>"
                "<section><h2>News</h2><p>Updates</p></section>"
                "<section><h2>Guides</h2><h3>Install</h3></section>"
                "<section><h2>Community</h2><h3>Events</h3><ul>"
                + "".join(f"<li><a href='/item-{index}'>Item {index}</a></li>" for index in range(24))
                + "</ul></section></main>"
            ),
            "frame_policy": {"embeddable": False},
            "surface": "longform-content-surface",
            "mode": "rebuild",
            "route": {
                "acquisition_profile": "static-first",
                "renderer_route": "bounded-rebuild",
                "renderer_family": "document-next-app",
            },
            "depths": {"dom", "computed-styles", "interactions"},
            "signals": {"longform": True},
        },
        {
            "name": "exact portal density",
            "html": (
                "<main><section><h1>Portal</h1><p>Intro</p></section>"
                "<section><h2>Languages</h2><p>Browse</p></section>"
                "<section><h2>Projects</h2><h3>Reference</h3></section>"
                "<section><h2>Community</h2><h3>Events</h3><ul>"
                + "".join(f"<li><a href='/portal-{index}'>Portal {index}</a></li>" for index in range(24))
                + "</ul></section></main>"
            ),
            "candidates": [{"kind": "direct-iframe", "url": "https://fixture.example/"}],
            "surface": "static-document",
            "mode": "embed",
            "route": {
                "acquisition_profile": "static-first",
                "renderer_route": "exact-reuse",
                "renderer_family": "document-next-app",
            },
            "depths": {"dom", "computed-styles", "interactions"},
            "signals": {"longform": False},
        },
    ]
    for case in cases:
        name = str(case["name"])
        candidates = case.get("candidates", [])
        site_profile = profile(
            str(case["html"]),
            frame_policy=case.get("frame_policy"),
            candidate_urls=candidates,
        )
        route_hints = site_profile.get("route_hints", {})
        expected_surface = case["surface"]
        if site_profile.get("primary_surface") != expected_surface:
            raise AssertionError(f"{name}: expected {expected_surface}, got {site_profile.get('primary_surface')}")
        expected_route = case["route"]
        for key, expected_value in expected_route.items():
            if route_hints.get(key) != expected_value:
                raise AssertionError(f"{name}: expected {key}={expected_value}, got {route_hints.get(key)}")
        assert_contains_all(name, route_hints.get("critical_depths"), case.get("depths", set()), "critical depths")

        for key, expected_value in case.get("signals", {}).items():
            signals = site_profile.get("signals", {}) if isinstance(site_profile.get("signals"), dict) else {}
            if signals.get(key) is not expected_value:
                raise AssertionError(f"{name}: expected signal {key}={expected_value}, got {signals.get(key)}")

        plan = plan_reproduction_path(site_profile=site_profile, candidates=candidates)
        if plan.get("mode") != case["mode"]:
            raise AssertionError(f"{name}: expected planner mode {case['mode']}, got {plan.get('mode')}")
        plan_hints = plan.get("route_hints", {})
        for key, expected_value in expected_route.items():
            if plan_hints.get(key) != expected_value:
                raise AssertionError(f"{name}: planner {key} drifted to {plan_hints.get(key)}")
        assert_contains_all(name, plan_hints.get("critical_depths"), case.get("depths", set()), "planner critical depths")
        assert_contains_all(name, plan.get("required_artifacts"), case.get("plan_required", set()), "required artifacts")

        expected_stage = case.get("plan_stage")
        if expected_stage:
            plan_steps = plan.get("plan", []) if isinstance(plan.get("plan"), list) else []
            if not any(step.get("stage") == expected_stage for step in plan_steps if isinstance(step, dict)):
                raise AssertionError(f"{name}: planner did not include {expected_stage!r} stage")

        expected_visual_model = case.get("visual_fallback_model")
        if expected_visual_model:
            visual_fallback = plan.get("visual_fallback")
            if not isinstance(visual_fallback, dict):
                raise AssertionError(f"{name}: planner did not expose visual fallback metadata")
            if visual_fallback.get("rendering_model") != expected_visual_model:
                raise AssertionError(
                    f"{name}: expected visual model {expected_visual_model}, got {visual_fallback.get('rendering_model')}"
                )


def assert_fetch_url_decodes_compressed_html() -> None:
    from source_first_clone.acquisition import fetch_url  # noqa: PLC0415

    class GzipHtmlHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = gzip.compress(b"<!doctype html><html><body><h1>Compressed HTML</h1></body></html>")
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-encoding", "gzip")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), GzipHtmlHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload = fetch_url(f"http://127.0.0.1:{server.server_port}/index.html", timeout_seconds=5)
        if "Compressed HTML" not in payload.get("html", ""):
            raise AssertionError("fetch_url did not decode gzip-compressed HTML")
    finally:
        server.shutdown()


def assert_mcp_tool_dispatch_semantics() -> None:
    from source_first_clone.tools import handle_call  # noqa: PLC0415

    result = handle_call(
        "classify_clone_mode",
        {
            "exact_requested": True,
            "license_text": "MIT",
            "candidates": [{"kind": "direct-iframe", "url": "https://fixture.example/"}],
            "source_signals": ["public"],
            "site_profile": {"frame_policy": {"embeddable": True}},
        },
    )
    if result.get("mode") != "embed":
        raise AssertionError(f"MCP classify_clone_mode dispatch expected embed, got {result}")


def assert_rebuild_scaffold_visual_semantics() -> None:
    from source_first_clone.rebuild_scaffold import build_rebuild_scaffold, persist_rebuild_scaffold  # noqa: PLC0415
    from source_first_clone.repair_scaffold import build_repair_scaffold  # noqa: PLC0415
    from source_first_clone.self_verify import _artifact_quality_signals, _build_repair_plan  # noqa: PLC0415
    from source_first_clone.site_profile import classify_site_profile  # noqa: PLC0415

    tiny_png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )

    def site_profile(html: str) -> dict[str, Any]:
        return classify_site_profile(
            final_url="https://fixture.example/app",
            html=html,
            headers={},
            frame_policy={"embeddable": False},
            platform_adapter={"platform": "generic"},
            candidate_urls=[],
        )

    style_entries = [
        {
            "tag": "header",
            "text": "Project navigation",
            "rect": {"x": 0, "y": 0, "width": 960, "height": 72},
            "styles": {
                "display": "flex",
                "backgroundColor": "rgb(18, 24, 38)",
                "color": "rgb(248, 250, 252)",
                "fontSize": "14px",
                "fontFamily": "Inter, sans-serif",
                "borderRadius": "0px",
            },
        },
        {
            "tag": "aside",
            "text": "Layers Assets Settings",
            "rect": {"x": 0, "y": 72, "width": 220, "height": 568},
            "styles": {
                "display": "block",
                "backgroundColor": "rgb(15, 23, 42)",
                "color": "rgb(226, 232, 240)",
                "fontSize": "13px",
                "fontFamily": "Inter, sans-serif",
            },
        },
        {
            "tag": "main",
            "text": "Canvas workspace with selected card and chart preview",
            "rect": {"x": 220, "y": 72, "width": 740, "height": 568},
            "styles": {
                "display": "grid",
                "backgroundColor": "rgb(241, 245, 249)",
                "color": "rgb(15, 23, 42)",
                "fontSize": "16px",
                "fontFamily": "Inter, sans-serif",
                "borderRadius": "12px",
                "boxShadow": "0 20px 48px rgba(15, 23, 42, 0.18)",
            },
        },
        {
            "tag": "canvas",
            "text": "",
            "rect": {"x": 280, "y": 128, "width": 560, "height": 360},
            "styles": {
                "display": "block",
                "backgroundColor": "rgb(30, 41, 59)",
                "borderRadius": "10px",
            },
        },
    ]

    def capture_bundle(
        profile: dict[str, Any],
        *,
        entries: list[dict[str, Any]] | None = None,
        asset_content: dict[str, Any] | None = None,
        dom_content: dict[str, Any] | None = None,
        accessibility_content: dict[str, Any] | None = None,
        title: str = "Fixture App",
        url: str = "https://fixture.example/app",
        viewport_width: int = 960,
        viewport_height: int = 640,
    ) -> dict[str, Any]:
        selected_entries = entries or style_entries
        return {
            "url": url,
            "session_request": {"viewport_width": viewport_width, "viewport_height": viewport_height},
            "static": {
                "title": title,
                "final_url": url,
                "frame_policy": {
                    "x_frame_options": "DENY",
                    "embeddable": False,
                    "reason": "X-Frame-Options=DENY blocks exact iframe reuse.",
                },
                "platform": "generic",
                "platform_adapter": {"platform": "generic"},
                "candidate_urls": [],
                "site_profile": profile,
            },
            "policy": {"mode": "rebuild"},
            "runtime": {
                "available": True,
                "captures": {
                    "screenshot": {
                        "available": True,
                        "mimeType": "image/png",
                        "byteLength": 68,
                        "base64": tiny_png,
                    },
                    "accessibility": {"available": bool(accessibility_content), "content": accessibility_content or {}},
                    "styles": {"available": True, "content": selected_entries},
                    "dom": {"available": bool(dom_content), "content": dom_content or {}},
                    "cssAnalysis": {
                        "available": True,
                        "content": {
                            "bodyComputedStyle": {
                                "backgroundColor": "rgb(241, 245, 249)",
                                "color": "rgb(15, 23, 42)",
                                "fontFamily": "Inter, sans-serif",
                            }
                        },
                    },
                    "interactions": {"available": True, "content": []},
                    "interactionTrace": {"available": True, "content": {"steps": []}},
                    "assets": {"available": True, "content": asset_content or {"images": [], "scripts": []}},
                },
            },
        }

    canvas_profile = site_profile("<canvas></canvas><script>three.js webgl</script>")
    canvas_bundle = capture_bundle(canvas_profile)
    canvas_scaffold = build_rebuild_scaffold(canvas_bundle)
    canvas_artifacts = canvas_scaffold.get("artifacts", {})
    summary = canvas_artifacts["layout-summary.json"]
    app_model = canvas_artifacts["app-model.json"]
    tsx = canvas_artifacts["next-app/components/BoundedReferencePage.tsx"]
    preview = canvas_artifacts["app-preview.html"]
    visual_stage = summary.get("visualStage", {})
    reference_image = visual_stage.get("referenceImage", {}) if isinstance(visual_stage, dict) else {}
    if summary.get("renderer", {}).get("kind") != "visual-fallback-next-app":
        raise AssertionError("visual scaffold did not select visual-fallback-next-app")
    if not str(reference_image.get("src") or "").startswith("data:image/png;base64,"):
        raise AssertionError("visual scaffold did not carry screenshot data URL")
    if not app_model.get("visualStage") or not app_model.get("visualLayers"):
        raise AssertionError("visual scaffold did not expose visualStage/visualLayers in app model")
    if "bounded-stage-reference" not in tsx or "visualLayers.slice" not in tsx:
        raise AssertionError("visual scaffold TSX does not render screenshot-backed visual layers")
    if "bounded-stage-reference" not in preview or "bounded-visual-layer" not in preview:
        raise AssertionError("visual scaffold preview does not render screenshot-backed visual layers")
    temp_parent = repo_root() / ".tmp"
    temp_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="scaffold-quality-", dir=temp_parent) as temp_name:
        persisted_canvas = persist_rebuild_scaffold(Path(temp_name) / "canvas", canvas_scaffold)
        canvas_quality = _artifact_quality_signals(persisted_canvas)
        if not canvas_quality.get("ready") or canvas_quality.get("missing_required"):
            raise AssertionError(f"visual scaffold quality gate failed: {canvas_quality}")
        broken_canvas = dict(persisted_canvas)
        broken_canvas["next-app/components/BoundedReferencePage.tsx"] = str(Path(temp_name) / "missing.tsx")
        broken_quality = _artifact_quality_signals(broken_canvas)
        if broken_quality.get("ready") or "visual-stage-tsx" not in (broken_quality.get("missing_required") or []):
            raise AssertionError(f"visual scaffold quality gate did not catch missing TSX anchor: {broken_quality}")
        repair_plan = _build_repair_plan(
            {"name": "role-inferred-app", "score": 80, "report": {}},
            [],
            broken_quality,
        )
        if "stage geometry" not in (repair_plan.get("focus_checks") or []):
            raise AssertionError(f"repair plan did not promote missing visual stage geometry: {repair_plan}")
        if "bounded-stage-reference" not in str(repair_plan.get("prompt") or ""):
            raise AssertionError(f"repair prompt did not mention the screenshot stage anchor: {repair_plan}")
        visual_drift_report = {
            "comparison_summary": {"score": 62, "weakest_checks": [{"name": "screenshot"}]},
            "downstream_guidance": {"priority_findings": [], "recommended_actions": []},
            "check_details": [
                {
                    "name": "screenshot",
                    "status": "present",
                    "similarity": 0.64,
                    "details": {
                        "metrics": {
                            "grid_similarity": 0.63,
                            "band_similarity": 0.7,
                            "histogram_similarity": 0.72,
                            "pixel_mismatch_ratio": 0.31,
                            "pixel_luma_similarity": 0.69,
                            "pixel_rgb_similarity": 0.74,
                        },
                        "drift_flags": [
                            "layout-or-large-visual drift",
                            "pixel-structure drift",
                            "palette-or-background drift",
                        ],
                    },
                }
            ],
        }
        visual_repair_plan = _build_repair_plan(
            {"name": "role-inferred-app", "score": 62, "report": visual_drift_report},
            [],
            canvas_quality,
        )
        visual_qa = visual_repair_plan.get("visual_qa") if isinstance(visual_repair_plan.get("visual_qa"), dict) else {}
        if visual_qa.get("grade") != "fail":
            raise AssertionError(f"visual QA did not fail on severe screenshot drift: {visual_repair_plan}")
        if "media placement" not in (visual_repair_plan.get("focus_checks") or []):
            raise AssertionError(f"repair plan did not promote media placement from visual QA: {visual_repair_plan}")
        if "Visual QA:" not in str(visual_repair_plan.get("prompt") or ""):
            raise AssertionError(f"repair prompt did not expose visual QA drift: {visual_repair_plan}")
        repair_pass = build_repair_scaffold(
            capture_bundle=canvas_bundle,
            rebuild_artifacts=persisted_canvas,
            self_verify={
                "repair_plan": {
                    "target_renderer": "role-inferred-app",
                    "focus_checks": ["screenshot"],
                    "artifact_quality": canvas_quality,
                    "visual_qa": visual_repair_plan.get("visual_qa"),
                    "priority_findings": [],
                    "recommended_actions": [],
                }
            },
        )
        repaired_model = (repair_pass.get("artifacts") or {}).get("app-model.json")
        if not isinstance(repaired_model, dict):
            raise AssertionError(f"visual repair did not emit app model: {repair_pass}")
        presentation = repaired_model.get("presentation") if isinstance(repaired_model.get("presentation"), dict) else {}
        if presentation.get("variant") == "compact-center-stage":
            raise AssertionError("visual repair collapsed screenshot-backed stage into compact generic layout")
        if not repaired_model.get("visualStage") or not repaired_model.get("visualLayers"):
            raise AssertionError("visual repair dropped visualStage/visualLayers anchors")
        repaired_summary = (repair_pass.get("artifacts") or {}).get("layout-summary.json")
        repair_notes = (repair_pass.get("artifacts") or {}).get("repair-notes.json")
        if not isinstance(repaired_summary, dict) or not (repaired_summary.get("repairPass") or {}).get("visualQA"):
            raise AssertionError("visual repair did not carry visual QA into layout summary")
        if not isinstance(repair_notes, dict) or not repair_notes.get("visual_qa"):
            raise AssertionError("visual repair did not carry visual QA into repair notes")

    longform_entries = [
        {
            "tag": "header",
            "text": "Fixture Corp COMPANY BUSINESS NEWS CAREERS",
            "rect": {"x": 0, "y": 0, "width": 1440, "height": 80},
            "styles": {
                "display": "flex",
                "backgroundColor": "rgb(255, 255, 255)",
                "color": "rgb(0, 0, 0)",
                "fontSize": "15px",
                "fontFamily": "Inter, sans-serif",
                "fontWeight": "700",
            },
        },
        {
            "tag": "main",
            "text": "WHO WE ARE We believe in music and create a global lifestyle platform around artists and fans.",
            "rect": {"x": 30, "y": 80, "width": 1380, "height": 1080},
            "styles": {
                "display": "block",
                "backgroundColor": "rgb(246, 246, 246)",
                "color": "rgb(10, 10, 10)",
                "fontSize": "64px",
                "fontFamily": "Inter, sans-serif",
                "fontWeight": "800",
            },
        },
        {
            "tag": "img",
            "text": "img",
            "rect": {"x": 760, "y": 220, "width": 590, "height": 640},
            "media": {
                "currentSrc": "https://fixture.example/assets/who-img.png",
                "alt": "Fixture Corp campus and artists",
                "objectFit": "cover",
                "objectPosition": "50% 50%",
            },
            "styles": {
                "display": "block",
                "objectFit": "cover",
                "objectPosition": "50% 50%",
                "borderRadius": "0px",
            },
        },
        {
            "tag": "section",
            "text": "Leadership Founder profile and governance overview with portrait media and editorial copy.",
            "rect": {"x": 162, "y": 1324, "width": 910, "height": 877},
            "styles": {
                "display": "grid",
                "backgroundColor": "rgb(255, 255, 255)",
                "color": "rgb(18, 18, 18)",
                "fontSize": "22px",
                "fontFamily": "Inter, sans-serif",
            },
        },
        {
            "tag": "img",
            "text": "img",
            "rect": {"x": 720, "y": 1388, "width": 420, "height": 560},
            "media": {
                "currentSrc": "https://fixture.example/assets/leadership.jpg",
                "alt": "Founder portrait",
                "objectFit": "cover",
                "objectPosition": "50% 35%",
            },
            "styles": {
                "display": "block",
                "objectFit": "cover",
                "objectPosition": "50% 35%",
                "borderRadius": "0px",
            },
        },
        {
            "tag": "section",
            "text": "Company values Brand mission Global offices Artists labels and business groups.",
            "rect": {"x": 162, "y": 2401, "width": 910, "height": 1048},
            "styles": {
                "display": "grid",
                "backgroundColor": "rgb(248, 248, 248)",
                "color": "rgb(12, 12, 12)",
                "fontSize": "20px",
                "fontFamily": "Inter, sans-serif",
            },
        },
        {
            "tag": "img",
            "text": "img",
            "rect": {"x": 162, "y": 2600, "width": 910, "height": 420},
            "media": {
                "currentSrc": "https://fixture.example/assets/company-values.jpg",
                "alt": "Global office collaboration",
                "objectFit": "cover",
                "objectPosition": "50% 50%",
            },
            "styles": {
                "display": "block",
                "objectFit": "cover",
                "objectPosition": "50% 50%",
                "borderRadius": "0px",
            },
        },
        {
            "tag": "footer",
            "text": "Family sites Privacy Terms Contact",
            "rect": {"x": 0, "y": 3600, "width": 1440, "height": 240},
            "styles": {
                "display": "flex",
                "backgroundColor": "rgb(18, 18, 18)",
                "color": "rgb(255, 255, 255)",
                "fontSize": "14px",
                "fontFamily": "Inter, sans-serif",
            },
        },
    ]
    longform_profile = site_profile(
        "<main><h1>Fixture Corp</h1><section>Who we are</section><section>Leadership</section><section>Values</section></main>"
    )
    longform_profile["primary_surface"] = "longform-content-surface"
    longform_profile.setdefault("route_hints", {}).update(
        {
            "renderer_route": "bounded-rebuild",
            "renderer_family": "document-next-app",
        }
    )
    longform_bundle = capture_bundle(
        longform_profile,
        entries=longform_entries,
        asset_content={
            "images": [
                "https://fixture.example/assets/logo.svg",
                "https://fixture.example/assets/who-img.png",
                "https://fixture.example/assets/leadership.jpg",
                "https://fixture.example/assets/company-values.jpg",
            ],
            "imageElements": [
                {
                    "currentSrc": "https://fixture.example/assets/logo.svg",
                    "alt": "Fixture logo",
                    "rect": {"x": 32, "y": 24, "width": 100, "height": 24},
                    "objectFit": "contain",
                    "objectPosition": "50% 50%",
                },
                {
                    "currentSrc": "https://fixture.example/assets/company-values.jpg",
                    "alt": "Global office collaboration",
                    "rect": {"x": 162, "y": 2600, "width": 910, "height": 420},
                    "objectFit": "cover",
                    "objectPosition": "50% 50%",
                },
                {
                    "currentSrc": "https://fixture.example/assets/who-img.png",
                    "alt": "Fixture Corp campus and artists",
                    "rect": {"x": 760, "y": 220, "width": 590, "height": 640},
                    "objectFit": "cover",
                    "objectPosition": "50% 50%",
                },
                {
                    "currentSrc": "https://fixture.example/assets/leadership.jpg",
                    "alt": "Founder portrait",
                    "rect": {"x": 720, "y": 1388, "width": 420, "height": 560},
                    "objectFit": "cover",
                    "objectPosition": "50% 35%",
                },
            ],
            "scripts": [],
        },
        dom_content={
            "type": "element",
            "tag": "html",
            "children": [
                {
                    "type": "element",
                    "tag": "body",
                    "children": [
                        {
                            "type": "element",
                            "tag": "main",
                            "text": "WHO WE ARE We believe in music and create a global lifestyle platform around artists and fans. Leadership Founder profile and governance overview with portrait media and editorial copy. Company values Brand mission Global offices Artists labels and business groups.",
                            "children": [
                                {
                                    "type": "element",
                                    "tag": "section",
                                    "text": "WHO WE ARE We believe in music and create a global lifestyle platform around artists and fans.",
                                    "children": [],
                                },
                                {
                                    "type": "element",
                                    "tag": "section",
                                    "text": "Leadership Founder profile and governance overview with portrait media and editorial copy.",
                                    "children": [],
                                },
                                {
                                    "type": "element",
                                    "tag": "section",
                                    "text": "Company values Brand mission Global offices Artists labels and business groups.",
                                    "children": [],
                                },
                            ],
                        },
                        {
                            "type": "element",
                            "tag": "footer",
                            "role": "contentinfo",
                            "text": "Family sites Privacy Terms Contact",
                            "children": [],
                        },
                    ],
                }
            ],
        },
        accessibility_content={
            "role": "AXTree",
            "name": "Fixture accessibility tree",
            "nodes": [
                {"nodeId": 1, "role": "main", "name": "Fixture Corp main content"},
                {"nodeId": 2, "role": "heading", "name": "WHO WE ARE"},
                {"nodeId": 3, "role": "heading", "name": "Leadership"},
                {"nodeId": 4, "role": "heading", "name": "Company values"},
                {"nodeId": 5, "role": "contentinfo", "name": "Family sites Privacy Terms Contact"},
            ],
        },
        title="Fixture Corp",
        url="https://fixture.example/company/info",
        viewport_width=1440,
        viewport_height=1200,
    )
    longform_scaffold = build_rebuild_scaffold(longform_bundle)
    longform_artifacts = longform_scaffold.get("artifacts", {})
    longform_summary = longform_artifacts["layout-summary.json"]
    longform_model = longform_artifacts["app-model.json"]
    longform_preview = longform_artifacts["app-preview.html"]
    longform_tsx = longform_artifacts["next-app/components/BoundedReferencePage.tsx"]
    longform_css = longform_artifacts["next-app/app/globals.css"]
    longform_presentation = (
        longform_model.get("presentation") if isinstance(longform_model.get("presentation"), dict) else {}
    )
    longform_document_sections = (
        longform_model.get("documentSections") if isinstance(longform_model.get("documentSections"), list) else []
    )
    if longform_summary.get("renderer", {}).get("kind") != "role-inferred-next-app":
        raise AssertionError("longform scaffold did not select role-inferred-next-app")
    if longform_presentation.get("variant") != "visual-reference-first" or not longform_presentation.get("stageFirst"):
        raise AssertionError(f"longform scaffold did not promote the screenshot reference first: {longform_presentation}")
    if "bounded-shell--stage-first" not in longform_tsx or "stageFirst" not in longform_tsx:
        raise AssertionError("longform scaffold TSX does not expose stage-first rendering")
    if "bounded-shell--stage-first" not in longform_preview or "bounded-stage-reference" not in longform_preview:
        raise AssertionError("longform scaffold preview does not render the stage-first screenshot reference")
    if "order: -2" not in longform_css or "bounded-shell--stage-first > .bounded-stage" not in longform_css:
        raise AssertionError("longform scaffold CSS does not visually promote the reference stage")
    if len(longform_document_sections) < 3:
        raise AssertionError("longform scaffold did not derive documentSections from captured page content")
    if not longform_summary.get("signals", {}).get("dom_semantic_sections_available"):
        raise AssertionError("longform scaffold did not report DOM semantic section extraction")
    if not longform_summary.get("domSections"):
        raise AssertionError("longform scaffold did not persist DOM semantic section samples")
    if not longform_summary.get("signals", {}).get("accessibility_landmarks_available"):
        raise AssertionError("longform scaffold did not report accessibility landmark extraction")
    if not longform_summary.get("accessibilityLandmarks"):
        raise AssertionError("longform scaffold did not persist accessibility landmark samples")
    if not longform_summary.get("signals", {}).get("positioned_media_available"):
        raise AssertionError("longform scaffold did not report positioned media candidates")
    media_candidates = (
        longform_summary.get("assetManifest", {}).get("mediaCandidates", [])
        if isinstance(longform_summary.get("assetManifest"), dict)
        else []
    )
    if not media_candidates or not any(isinstance(candidate, dict) and candidate.get("rect") for candidate in media_candidates):
        raise AssertionError("longform scaffold did not persist media candidates with source rects")
    longform_roles = {
        str(section.get("role") or "")
        for section in longform_document_sections
        if isinstance(section, dict)
    }
    if "band" not in longform_roles:
        raise AssertionError(f"longform scaffold collapsed lower content sections into hero-only roles: {longform_roles}")
    joined_document_text = " ".join(
        " ".join(str(section.get(key) or "") for key in ("title", "copy", "role", "tag"))
        for section in longform_document_sections
        if isinstance(section, dict)
    ).lower()
    for expected_text in ("who we are", "leadership", "company values"):
        if expected_text not in joined_document_text:
            raise AssertionError(f"longform scaffold did not carry captured page text into documentSections: {expected_text}")
    if not any(isinstance(section, dict) and isinstance(section.get("media"), dict) and section["media"].get("src") for section in longform_document_sections):
        raise AssertionError("longform scaffold did not attach captured image assets to documentSections")
    first_media = next(
        (
            section["media"]["src"]
            for section in longform_document_sections
            if isinstance(section, dict) and isinstance(section.get("media"), dict) and section["media"].get("src")
        ),
        "",
    )
    if first_media.endswith("logo.svg"):
        raise AssertionError("longform scaffold preferred logo/icon assets over content imagery")
    def media_srcs_for_text(text: str) -> list[str]:
        lowered = text.lower()
        media_srcs: list[str] = []
        for section in longform_document_sections:
            if not isinstance(section, dict):
                continue
            haystack = " ".join(str(section.get(key) or "") for key in ("title", "copy")).lower()
            media = section.get("media") if isinstance(section.get("media"), dict) else {}
            if lowered in haystack and isinstance(media, dict):
                media_srcs.append(str(media.get("src") or ""))
        return media_srcs

    def media_layouts_for_text(text: str) -> list[dict[str, Any]]:
        lowered = text.lower()
        layouts: list[dict[str, Any]] = []
        for section in longform_document_sections:
            if not isinstance(section, dict):
                continue
            haystack = " ".join(str(section.get(key) or "") for key in ("title", "copy")).lower()
            media = section.get("media") if isinstance(section.get("media"), dict) else {}
            layout = section.get("layout") if isinstance(section.get("layout"), dict) else {}
            if lowered in haystack and isinstance(media, dict) and media.get("src"):
                layouts.append(layout)
        return layouts

    expected_media_by_text = {
        "who we are": "who-img.png",
        "leadership": "leadership.jpg",
        "company values": "company-values.jpg",
    }
    for section_text, expected_media in expected_media_by_text.items():
        media_srcs = media_srcs_for_text(section_text)
        if not any(expected_media in media_src for media_src in media_srcs):
            raise AssertionError(
                f"longform scaffold did not match nearby media for {section_text!r}: expected {expected_media}, saw {media_srcs}"
            )
    expected_placement_by_text = {
        "who we are": "right",
        "leadership": "right",
        "company values": "full",
    }
    for section_text, expected_placement in expected_placement_by_text.items():
        layouts = media_layouts_for_text(section_text)
        if not any(layout.get("mediaPlacement") == expected_placement for layout in layouts):
            raise AssertionError(
                f"longform scaffold did not preserve media placement for {section_text!r}: expected {expected_placement}, saw {layouts}"
            )
    if "data-media-placement" not in longform_preview or "--bounded-media-width" not in longform_preview:
        raise AssertionError("longform scaffold preview does not render captured media placement variables")
    if not any(isinstance(section, dict) and section.get("a11yRole") for section in longform_document_sections):
        raise AssertionError("longform scaffold did not attach accessibility metadata to documentSections")
    if "bounded-document-flow" not in longform_preview or "bounded-document-section" not in longform_preview:
        raise AssertionError("longform scaffold preview does not render DOM-derived document sections")
    if "bounded-document-media" not in longform_preview or "https://fixture.example/assets/who-img.png" not in longform_preview:
        raise AssertionError("longform scaffold preview does not materialize captured image assets")
    if "renderDocumentSection" not in longform_tsx or "documentSections" not in longform_tsx:
        raise AssertionError("longform scaffold TSX does not expose DOM-derived document section rendering")
    with tempfile.TemporaryDirectory(prefix="scaffold-quality-", dir=temp_parent) as temp_name:
        persisted_longform = persist_rebuild_scaffold(Path(temp_name) / "longform", longform_scaffold)
        longform_quality = _artifact_quality_signals(persisted_longform)
        if not longform_quality.get("ready") or longform_quality.get("missing_required"):
            raise AssertionError(f"longform scaffold quality gate failed: {longform_quality}")
        repair_pass = build_repair_scaffold(
            capture_bundle=longform_bundle,
            rebuild_artifacts=persisted_longform,
            self_verify={
                "repair_plan": {
                    "target_renderer": "role-inferred-app",
                    "focus_checks": ["screenshot", "stage geometry"],
                    "artifact_quality": longform_quality,
                    "priority_findings": [],
                    "recommended_actions": [],
                }
            },
        )
        repaired_model = (repair_pass.get("artifacts") or {}).get("app-model.json")
        if not isinstance(repaired_model, dict):
            raise AssertionError(f"longform repair did not emit app model: {repair_pass}")
        repaired_presentation = (
            repaired_model.get("presentation") if isinstance(repaired_model.get("presentation"), dict) else {}
        )
        if repaired_presentation.get("variant") == "compact-center-stage":
            raise AssertionError("longform repair collapsed screenshot-backed stage into compact generic layout")
        if not repaired_model.get("visualStage") or not repaired_model.get("visualLayers"):
            raise AssertionError("longform repair dropped visualStage/visualLayers anchors")

    app_profile = site_profile("<div id='root'></div><script src='/react-dom.js'></script>")
    app_scaffold = build_rebuild_scaffold(capture_bundle(app_profile))
    app_artifacts = app_scaffold.get("artifacts", {})
    app_model = app_artifacts["app-model.json"]
    preview = app_artifacts["app-preview.html"]
    if app_artifacts["layout-summary.json"].get("renderer", {}).get("kind") != "app-shell-dashboard-next-app":
        raise AssertionError("app scaffold did not select app-shell-dashboard-next-app")
    if not app_model.get("shellRegions"):
        raise AssertionError("app scaffold did not derive shellRegions")
    if not isinstance(app_model.get("shellModel"), dict) or not app_model["shellModel"].get("widgetCounts"):
        raise AssertionError("app scaffold did not derive shellModel widget counts")
    if not isinstance(app_model.get("appState"), dict) or not app_model["appState"].get("selectedRegions"):
        raise AssertionError("app scaffold did not derive appState selected regions")
    if "bounded-shell-region" not in preview or "bounded-shell-panel-grid" not in preview:
        raise AssertionError("app scaffold preview did not render shell region geometry")
    with tempfile.TemporaryDirectory(prefix="scaffold-quality-", dir=temp_parent) as temp_name:
        persisted_app = persist_rebuild_scaffold(Path(temp_name) / "app", app_scaffold)
        app_quality = _artifact_quality_signals(persisted_app)
        if not app_quality.get("ready") or app_quality.get("missing_required"):
            raise AssertionError(f"app scaffold quality gate failed: {app_quality}")


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return


def assert_frame_shadow_parity_fixture(root: Path, temp_root: Path) -> None:
    fixture_dir = root / "fixtures" / "frame-shadow-parity"
    if not fixture_dir.exists():
        raise AssertionError(f"missing frame/shadow parity fixture: {fixture_dir}")

    from source_first_clone.capture_bundle import capture_reference_bundle  # noqa: PLC0415

    handler = partial(QuietHandler, directory=str(fixture_dir))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/index.html"
        reference_dir = temp_root / "frame-shadow-reference"
        candidate_dir = temp_root / "frame-shadow-candidate"
        for output_dir in (reference_dir, candidate_dir):
            capture_reference_bundle(
                url=url,
                timeout_seconds=10,
                wait_seconds=1,
                include_runtime_trace=True,
                capture_html=True,
                capture_screenshot=False,
                viewport_width=900,
                viewport_height=700,
                output_dir=str(output_dir),
                exact_requested=False,
            )
        run(
            [
                sys.executable,
                "scripts/check_demo_root_interaction_parity.py",
                "--reference",
                str(reference_dir / "capture.json"),
                "--candidate",
                str(candidate_dir / "capture.json"),
            ],
            cwd=root,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def assert_clone_summary(payload: dict[str, Any], output_dir: Path) -> None:
    if payload.get("exact_ready") is not True:
        raise AssertionError("clone summary did not report exact_ready=true")
    if payload.get("coverage") != "exact-reuse":
        raise AssertionError(f"expected exact-reuse coverage, got {payload.get('coverage')!r}")
    if payload.get("next_action") != "embed":
        raise AssertionError(f"expected embed next_action, got {payload.get('next_action')!r}")
    exact_reuse = payload.get("exact_reuse")
    if not isinstance(exact_reuse, dict):
        raise AssertionError("clone summary is missing exact_reuse")
    verification = exact_reuse.get("verification")
    if not isinstance(verification, dict):
        raise AssertionError("clone summary is missing exact_reuse.verification")
    verification_ready = bool(
        verification.get("ready_for_exact_reuse")
        or verification.get("ready_for_exact_clone")
    )
    if payload.get("exact_ready") is not verification_ready:
        raise AssertionError("clone summary exact_ready did not match verification readiness")
    if verification.get("status") != "source-equivalent":
        raise AssertionError(f"expected source-equivalent exact reuse, got {verification.get('status')!r}")
    site_profile = payload.get("site_profile")
    if not isinstance(site_profile, dict):
        raise AssertionError("clone summary is missing site_profile")
    route_hints = site_profile.get("route_hints")
    if not isinstance(route_hints, dict):
        raise AssertionError("clone summary is missing site_profile.route_hints")
    expected_route = {
        "acquisition_profile": "static-first",
        "renderer_route": "exact-reuse",
        "renderer_family": "document-next-app",
    }
    for key, expected_value in expected_route.items():
        if route_hints.get(key) != expected_value:
            raise AssertionError(f"clone summary expected {key}={expected_value}, got {route_hints.get(key)}")
    critical_depths = route_hints.get("critical_depths")
    if not isinstance(critical_depths, list) or not {"dom", "computed-styles", "interactions"}.issubset(
        {str(item) for item in critical_depths}
    ):
        raise AssertionError(f"clone summary critical depths were incomplete: {critical_depths!r}")
    signals = site_profile.get("signals") if isinstance(site_profile.get("signals"), dict) else {}
    if signals.get("exact_candidate_present") is not True:
        raise AssertionError("clone summary did not preserve exact candidate routing signal")
    if "direct-iframe" not in (signals.get("exact_candidate_kinds") or []):
        raise AssertionError("clone summary did not report direct-iframe exact candidate")

    reproduction = payload.get("reproduction")
    if not isinstance(reproduction, dict):
        raise AssertionError("clone summary is missing reproduction")
    pipeline_manifest = payload.get("pipeline_run_manifest")
    if not isinstance(pipeline_manifest, dict):
        raise AssertionError("clone summary is missing pipeline_run_manifest")
    if (pipeline_manifest.get("failure_classification") or {}).get("status") not in {"ready", "manual-review", "needs-session"}:
        raise AssertionError(f"pipeline run manifest has invalid failure classification: {pipeline_manifest}")
    plan = reproduction.get("plan")
    if not isinstance(plan, dict):
        raise AssertionError("clone summary is missing reproduction.plan")
    plan_hints = plan.get("route_hints")
    if not isinstance(plan_hints, dict):
        raise AssertionError("clone summary is missing reproduction.plan.route_hints")
    for key, expected_value in expected_route.items():
        if plan_hints.get(key) != expected_value:
            raise AssertionError(f"clone planner expected {key}={expected_value}, got {plan_hints.get(key)}")

    capture_depth = payload.get("capture_depth")
    if not isinstance(capture_depth, dict):
        raise AssertionError("clone summary is missing capture_depth")
    network_depth = capture_depth.get("network")
    if not isinstance(network_depth, dict):
        raise AssertionError("clone summary is missing capture_depth.network")
    if int(network_depth.get("request_count") or 0) < 1:
        raise AssertionError("capture_depth.network.request_count was not populated")
    if int(network_depth.get("har_entry_count") or 0) < 1:
        raise AssertionError("capture_depth.network.har_entry_count was not populated")
    replay_readiness = network_depth.get("replay_readiness")
    if not isinstance(replay_readiness, dict) or replay_readiness.get("status") not in {"ready", "partial", "limited", "needs-retry-or-session"}:
        raise AssertionError(f"capture_depth.network.replay_readiness was not populated: {replay_readiness}")
    if "next_action" not in replay_readiness:
        raise AssertionError(f"network replay readiness is missing next_action: {replay_readiness}")

    expected_files = [
        output_dir / "capture.json",
        output_dir / "network" / "har.json",
        output_dir / "network" / "har-like.json",
        output_dir / "pipeline-run-manifest.json",
        output_dir / "reproduction" / "embed.html",
        output_dir / "reproduction" / "embed.tsx",
        output_dir / "reproduction" / "exact-reuse-verification.json",
    ]
    missing = [str(path) for path in expected_files if not path.exists()]
    if missing:
        raise AssertionError(f"clone smoke is missing expected artifacts: {missing}")
    embed_html = (output_dir / "reproduction" / "embed.html").read_text()
    if '<meta charset="utf-8"' not in embed_html:
        raise AssertionError("exact embed HTML is missing an explicit UTF-8 charset")
    if "margin:0" not in embed_html or "<iframe" not in embed_html:
        raise AssertionError("exact embed HTML should render a full-viewport iframe without default body margin")
    persisted_verification = load_json(output_dir / "reproduction" / "exact-reuse-verification.json")
    if persisted_verification.get("status") != verification.get("status"):
        raise AssertionError("persisted exact-reuse verification status did not match CLI payload")


def assert_app_gate_evidence_reporting() -> None:
    from benchmark_routes import route_visibility  # noqa: PLC0415
    from source_first_clone.reproduction import build_reproduction_bundle, persist_reproduction_bundle  # noqa: PLC0415
    from source_first_clone.site_profile import classify_site_profile  # noqa: PLC0415

    site_profile = classify_site_profile(
        final_url="https://fixture.example/product/1",
        html="<main><a>앱에서 보기</a><a href='intent://product/1'>Open app</a><p>로그인 후 시세를 확인하세요</p></main>",
        headers={},
        frame_policy={"embeddable": True},
        platform_adapter={"platform": "generic"},
        candidate_urls=[],
    )
    result = build_reproduction_bundle(
        {
            "url": "https://fixture.example/product/1",
            "static": {
                "title": "App gated product",
                "final_url": "https://fixture.example/product/1",
                "platform": "generic",
                "candidate_urls": [],
                "site_profile": site_profile,
            },
            "policy": {"mode": "rebuild"},
            "runtime": {
                "available": True,
                "captures": {
                    "screenshot": {"available": True},
                    "dom": {"available": True, "content": {"tag": "main", "text": "앱에서 보기"}},
                },
            },
            "bundle": {"artifacts": {"screenshot": "runtime.png"}, "missing_artifacts": ["storage-state.json"]},
        }
    )
    route_summary = route_visibility(site_profile)
    if route_summary.get("evidence_limit") != "public-web-app-gate":
        raise AssertionError(f"benchmark route summary missed app gate evidence limit: {route_summary}")
    if "native-app-deep-links" not in (route_summary.get("critical_depths") or []):
        raise AssertionError(f"benchmark route summary missed app gate critical depths: {route_summary}")
    if "deep_link" not in (route_summary.get("app_gate_signals") or []):
        raise AssertionError(f"benchmark route summary missed app gate signals: {route_summary}")

    evidence_limitations = result.get("evidence_limitations")
    if not isinstance(evidence_limitations, dict):
        raise AssertionError("reproduction result is missing evidence_limitations")
    if evidence_limitations.get("confidence") != "limited":
        raise AssertionError(f"expected limited evidence confidence, got {evidence_limitations.get('confidence')}")
    flags = evidence_limitations.get("flags")
    if not isinstance(flags, dict) or not flags.get("app_gated") or not flags.get("native_app_required"):
        raise AssertionError(f"app gate evidence flags were incomplete: {flags}")
    inferred = "\n".join(str(item) for item in evidence_limitations.get("inferred_or_missing", []))
    if "public-web-app-gate" not in inferred:
        raise AssertionError(f"app gate evidence limit was not reported: {inferred}")
    if "Evidence confidence: limited" not in str(result.get("rebuild_prompt") or ""):
        raise AssertionError("rebuild prompt did not include limited evidence confidence")
    with tempfile.TemporaryDirectory(prefix="evidence-limitations-") as temp_name:
        persisted = persist_reproduction_bundle(Path(temp_name), result)
        evidence_path = Path(str(persisted.get("evidence_limitations") or ""))
        if not evidence_path.is_file():
            raise AssertionError(f"persisted evidence limitations artifact is missing: {persisted}")
        persisted_evidence = load_json(evidence_path)
        if persisted_evidence.get("scope") != evidence_limitations.get("scope"):
            raise AssertionError("persisted evidence limitations artifact did not match result payload")

    auth_profile = classify_site_profile(
        final_url="https://fixture.example/account",
        html="<main><input type='password'><script src='/react-dom.js'></script></main>",
        headers={},
        frame_policy={"embeddable": True},
        platform_adapter={"platform": "generic"},
        candidate_urls=[],
    )
    auth_result = build_reproduction_bundle(
        {
            "url": "https://fixture.example/account",
            "static": {
                "title": "Auth gated account",
                "final_url": "https://fixture.example/account",
                "platform": "generic",
                "candidate_urls": [],
                "site_profile": auth_profile,
            },
            "policy": {"mode": "rebuild"},
            "runtime": {
                "available": True,
                "session": {"storageStateExported": True, "storageStateApplied": False},
                "captures": {
                    "screenshot": {"available": True},
                    "dom": {"available": True, "content": {"tag": "main", "text": "Sign in"}},
                },
            },
            "bundle": {
                "artifacts": {"screenshot": "runtime.png", "storage_state_exported": True},
                "missing_artifacts": [],
            },
        }
    )
    auth_evidence = auth_result.get("evidence_limitations")
    if not isinstance(auth_evidence, dict):
        raise AssertionError("auth evidence limitations were missing")
    if auth_evidence.get("confidence") != "limited" or auth_evidence.get("scope") != "unauthenticated-public-shell":
        raise AssertionError(f"export-only storage state should not raise auth confidence: {auth_evidence}")
    auth_flags = auth_evidence.get("flags") if isinstance(auth_evidence.get("flags"), dict) else {}
    if auth_flags.get("session_input") is not False or auth_flags.get("storage_state_exported") is not True:
        raise AssertionError(f"auth evidence flags did not distinguish exported state from supplied session: {auth_flags}")
    auth_inferred = "\n".join(str(item) for item in auth_evidence.get("inferred_or_missing", []))
    if "does not prove a supplied authenticated session" not in auth_inferred:
        raise AssertionError(f"auth evidence did not explain export-only storage state: {auth_inferred}")


def assert_blocked_policy_stops_reproduction() -> None:
    from source_first_clone.reproduction import build_reproduction_bundle  # noqa: PLC0415
    from source_first_clone.site_profile import classify_site_profile  # noqa: PLC0415

    site_profile = classify_site_profile(
        final_url="https://fixture.example/blocked",
        html="<main><h1>Blocked exact candidate</h1><iframe src='https://fixture.example/embed'></iframe></main>",
        headers={},
        frame_policy={"embeddable": True},
        platform_adapter={"platform": "generic"},
        candidate_urls=[{"kind": "direct-iframe", "url": "https://fixture.example/embed"}],
    )
    with tempfile.TemporaryDirectory(prefix="blocked-policy-") as temp_name:
        result = build_reproduction_bundle(
            {
                "url": "https://fixture.example/blocked",
                "static": {
                    "title": "Blocked exact candidate",
                    "final_url": "https://fixture.example/blocked",
                    "platform": "generic",
                    "frame_policy": {"embeddable": True},
                    "candidate_urls": [{"kind": "direct-iframe", "url": "https://fixture.example/embed"}],
                    "site_profile": site_profile,
                },
                "policy": {
                    "mode": "blocked",
                    "reason": "The provided license text suggests the reference should not be cloned exactly without permission.",
                },
                "runtime": {"available": False, "captures": {}},
                "bundle": {"artifacts": {}, "missing_artifacts": []},
            },
            output_dir=temp_name,
        )
        if result.get("coverage") != "blocked" or result.get("next_action") != "stop":
            raise AssertionError(f"blocked policy did not stop reproduction: {result}")
        if result.get("exact_reuse") is not None or "rebuild_scaffold" in result:
            raise AssertionError("blocked policy emitted exact reuse or rebuild artifacts")
        persisted = result.get("persisted") if isinstance(result.get("persisted"), dict) else {}
        blocked_root = Path(temp_name) / "reproduction"
        if (blocked_root / "embed.html").exists() or (blocked_root / "rebuild").exists():
            raise AssertionError(f"blocked policy persisted reusable artifacts: {persisted}")


def assert_network_redaction_semantics() -> None:
    from source_first_clone.capture_bundle import persist_capture_bundle  # noqa: PLC0415

    network_content = {
        "summary": {
            "requestCount": 1,
            "responseCount": 1,
            "failureCount": 0,
            "harEntryCount": 1,
        },
        "requests": [
            {
                "url": "https://fixture.example/api?email=alice@example.com&token=secret-token",
                "headers": [
                    {"name": "authorization", "value": "Bearer secret-token"},
                    {"name": "cookie", "value": "session=abc"},
                ],
                "queryString": [
                    {"name": "email", "value": "alice@example.com"},
                    {"name": "token", "value": "secret-token"},
                ],
                "postData": {"text": "password=bad"},
            }
        ],
        "responses": [
            {
                "url": "https://fixture.example/api",
                "headers": [{"name": "set-cookie", "value": "session=def"}],
            }
        ],
        "har": {
            "log": {
                "version": "1.2",
                "creator": {"name": "test", "version": "1"},
                "pages": [],
                "entries": [
                    {
                        "request": {
                            "url": "https://fixture.example/api",
                            "headers": [{"name": "authorization", "value": "Bearer secret-token"}],
                            "queryString": [{"name": "email", "value": "alice@example.com"}],
                            "postData": {"text": "password=bad"},
                        },
                        "response": {
                            "status": 200,
                            "headers": [{"name": "set-cookie", "value": "session=def"}],
                        },
                    }
                ],
            },
            "summary": {"pageCount": 0, "entryCount": 1},
        },
    }
    bundle_payload = {
        "schema_version": 1,
        "url": "https://fixture.example/redaction",
        "static": {"final_url": "https://fixture.example/redaction", "frame_policy": {}},
        "policy": {"mode": "rebuild"},
        "runtime": {
            "available": True,
            "captures": {
                "network": {
                    "available": True,
                    "requestCount": 1,
                    "responseCount": 1,
                    "failureCount": 0,
                    "frameUrlCount": 0,
                    "content": network_content,
                }
            },
            "session": {"storageStateExported": False},
        },
        "bundle": {"artifacts": {}, "missing_artifacts": [], "captured_artifacts": {}},
    }
    with tempfile.TemporaryDirectory(prefix="network-redaction-") as temp_name:
        persist_capture_bundle(Path(temp_name), bundle_payload)
        persisted_text = "\n".join(
            path.read_text()
            for path in [
                Path(temp_name) / "capture.json",
                Path(temp_name) / "runtime" / "trace.json",
                Path(temp_name) / "network" / "manifest.json",
                Path(temp_name) / "network" / "har.json",
            ]
            if path.is_file()
        )
    for raw_secret in ("alice@example.com", "secret-token", "session=abc", "session=def", "password=bad"):
        if raw_secret in persisted_text:
            raise AssertionError(f"sensitive network value was not redacted: {raw_secret}")
    if "[REDACTED]" not in persisted_text:
        raise AssertionError("network redaction marker was not persisted")


def assert_plugin_runs_alone(installed_plugin: Path) -> None:
    """The plugin copy must find its browser driver without this checkout or a global web-embedding."""
    # Outside the checkout: Node and the engine both search parent folders for node_modules.
    with tempfile.TemporaryDirectory(prefix="plugin alone ") as directory:
        temp_root = Path(directory).resolve()
        plugin_root = temp_root / "plugin"
        shutil.copytree(installed_plugin, plugin_root, symlinks=True)
        check_plugin_alone(plugin_root, temp_root)


def check_plugin_alone(plugin_root: Path, temp_root: Path) -> None:
    bin_dir = temp_root / "plugin-only-bin"
    bin_dir.mkdir()
    (bin_dir / "node").symlink_to(shutil.which("node"))
    env = {key: value for key, value in os.environ.items() if key != "NODE_PATH"}
    env["PATH"] = str(bin_dir)
    code = "import json; from source_first_clone.acquisition import detect_runtime_capabilities as d; print(json.dumps(d()))"

    def probe() -> dict:
        completed = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=temp_root,
            env={**env, "PYTHONPATH": str(plugin_root / "mcp")},
            text=True,
            capture_output=True,
            check=True,
        )
        return json.loads(completed.stdout)

    report = probe()
    if not report["playwright_core_installed"]:
        raise AssertionError(f"installed plugin cannot load playwright-core: {report}")
    (plugin_root / "node_modules").rename(plugin_root / "node_modules.off")
    report = probe()
    if report["playwright_core_installed"] or f'npm ci --ignore-scripts --prefix "{plugin_root}"' not in " ".join(report["install_hints"]):
        raise AssertionError(f"missing playwright-core did not produce a usable fix: {report}")


def main() -> int:
    root = repo_root()
    assert_exact_ready_semantics(root)
    assert_verification_similarity_semantics()
    assert_fetch_url_decodes_compressed_html()
    assert_site_profile_routing_semantics()
    assert_mcp_tool_dispatch_semantics()
    assert_app_gate_evidence_reporting()
    assert_blocked_policy_stops_reproduction()
    assert_network_redaction_semantics()
    assert_rebuild_scaffold_visual_semantics()
    temp_root = root / ".tmp" / "integration-smoke"
    if temp_root.exists():
        shutil.rmtree(temp_root)
    temp_root.mkdir(parents=True, exist_ok=True)
    assert_frame_shadow_parity_fixture(root, temp_root)

    dist_root = root / "dist"
    dist_root.mkdir(parents=True, exist_ok=True)
    stale_sentinel = dist_root / "stale-release-sentinel.txt"
    stale_sentinel.write_text("stale\n")
    run([sys.executable, "scripts/release_bundle.py"], cwd=root)
    if stale_sentinel.exists():
        raise AssertionError("release build did not clean stale dist contents")
    assert_dist_contents(dist_root)
    archive_path = root / "dist" / "source-first-clone-bundle.tar.gz"
    assert_release_archive_clean(archive_path)

    install_home = temp_root / "home"
    run(
        [
            sys.executable,
            "dist/install.py",
            "install",
            "--target-home",
            str(install_home),
            "--bundle-archive",
            str(archive_path),
            "--force",
        ],
        cwd=root,
    )
    doctor = subprocess.run(
        [sys.executable, "dist/install.py", "doctor", "--target-home", str(install_home)],
        cwd=root,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        text=True,
        capture_output=True,
        check=False,
    )
    if doctor.returncode != 0:
        raise RuntimeError(f"doctor failed with {doctor.returncode}\n{doctor.stderr}\n{doctor.stdout}")
    doctor_payload = json.loads(doctor.stdout)
    if not doctor_payload.get("plugin_exists") or not doctor_payload.get("marketplace_entry"):
        raise AssertionError(f"doctor did not report a complete install: {doctor_payload}")
    if not doctor_payload.get("browser_driver_installed"):
        raise AssertionError(f"install left the plugin without playwright-core: {doctor_payload}")
    assert_plugin_runs_alone(Path(doctor_payload["plugin_root"]))

    clone_dir = temp_root / "clone-example"
    clone_output = temp_root / "clone-example-output.json"
    run(
        [
            "node",
            "./bin/web-embedding.mjs",
            "clone",
            "--url",
            "https://www.example.com",
            "--output-dir",
            str(clone_dir),
            "--wait-seconds",
            "1",
            "--timeout-seconds",
            "20",
        ],
        cwd=root,
        output=clone_output,
    )
    assert_clone_summary(load_json(clone_output), clone_dir)

    print("Integration smoke passed: release archive, install doctor, and URL-only clone are healthy.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
