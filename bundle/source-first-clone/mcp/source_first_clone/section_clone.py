"""Clone one element of a page, chosen by CSS selector, and compare it with the live element."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from .acquisition import inspect_reference, trace_runtime_sources
from .policy import classify_clone_mode
from .self_verify import _serve_directory
from .session_check import check_captured_page
from .verification_support import _screenshot_check


SELECTION = "[data-web-embedding-selection]"
LOW_SCORE = 90


def _save_screenshot(runtime: dict[str, Any], path: Path) -> dict[str, Any]:
    screenshot = (runtime.get("captures") or {}).get("screenshot") or {}
    if not screenshot.get("base64"):
        return {"available": False}
    path.write_bytes(base64.b64decode(screenshot["base64"]))
    return {"available": True, "path": str(path)}


def clone_section(
    url: str,
    selector: str,
    output_dir: str | Path,
    *,
    timeout_seconds: int = 20,
    wait_seconds: int = 8,
    user_data_dir: str | None = None,
    storage_state_path: str | None = None,
    storage_state_output_path: str | None = None,
    viewport_width: int = 1440,
    viewport_height: int = 1200,
    license_text: str | None = None,
    source_signals: list[str] | None = None,
) -> dict[str, Any]:
    root = Path(output_dir).expanduser().resolve()
    session_supplied = bool(user_data_dir or storage_state_path)
    static = inspect_reference(url, timeout_seconds=timeout_seconds, tolerate_fetch_error=session_supplied)
    policy = classify_clone_mode(
        license_text=license_text,
        candidates=static.get("candidate_urls"),
        source_signals=source_signals,
        site_profile=static.get("site_profile"),
    )
    result: dict[str, Any] = {
        "url": url,
        "selector": selector,
        "status": "failed",
        "warnings": [],
        "session_check": None,
        "entrypoint": None,
        "snapshot": None,
        "verification": None,
    }
    if policy["mode"] == "blocked":
        result["warnings"].append(policy["reason"])
        return result

    root.mkdir(parents=True, exist_ok=True)
    viewport = {"viewport_width": viewport_width, "viewport_height": viewport_height}
    runtime = trace_runtime_sources(
        url,
        wait_seconds=wait_seconds,
        user_data_dir=user_data_dir,
        storage_state_path=storage_state_path,
        storage_state_output_path=storage_state_output_path,
        capture_screenshot=True,
        snapshot_dir=str(root / "snapshot"),
        passive=True,
        selector=selector,
        **viewport,
    )
    session_check = check_captured_page(url, runtime, session_supplied=session_supplied)
    result["session_check"] = session_check
    snapshot = (runtime.get("captures") or {}).get("snapshot") or {}
    if not snapshot.get("available"):
        result["warnings"].append(str(runtime.get("error") or snapshot.get("error") or "The section could not be captured."))
        return result
    if session_check.get("message"):
        result["warnings"].append(session_check["message"])
    matches = int((runtime.get("pageSignals") or {}).get("selectionMatchCount") or 1)
    if matches > 1:
        result["warnings"].append(f'{matches} elements match "{selector}"; the first one was cloned. Use a more specific selector for another one.')
    if session_supplied and session_check["status"] == "login-page":
        return result
    result["snapshot"] = snapshot
    result["entrypoint"] = snapshot["path"]

    reference = _save_screenshot(runtime, root / "section-reference.png")
    with _serve_directory(root / "snapshot") as base_url:
        rendered = trace_runtime_sources(
            f"{base_url}/index.html",
            wait_seconds=2,
            capture_screenshot=True,
            passive=True,
            selector=SELECTION,
            **viewport,
        )
    candidate = _save_screenshot(rendered, root / "section-clone.png")
    if reference["available"] and candidate["available"]:
        check = _screenshot_check(reference, candidate)
        result["verification"] = {
            "score": round(float(check["similarity"]) * 100),
            "ssim": check["details"]["ssim"],
            "pixel_diff_ratio": check["details"]["pixel_diff_ratio"],
            "summary": check["summary"],
            "reference_screenshot": reference["path"],
            "clone_screenshot": candidate["path"],
        }
        if result["verification"]["score"] < LOW_SCORE:
            result["warnings"].append(
                f"The clone looks different from the live element (score {result['verification']['score']}/100). Compare the two screenshots."
            )
    else:
        result["warnings"].append(f"The clone could not be compared: {rendered.get('error') or 'no screenshot'}")
    result["status"] = "ok"
    return result
