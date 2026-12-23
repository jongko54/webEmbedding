"""Detect captures that ended up on a login page instead of the requested one."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse


LOGIN_URL_RE = re.compile(r"(?:^|[/._-])(?:log-?in|sign-?in|sso|oauth2?|authorize|authenticate)(?:$|[/._?-])", re.I)


def session_was_supplied(session_request: dict[str, Any] | None) -> bool:
    request = session_request if isinstance(session_request, dict) else {}
    return bool(request.get("storage_state_path") or request.get("user_data_dir"))


def _page_key(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower(), parsed.path.rstrip("/")


def _looks_like_login_url(url: str) -> bool:
    parsed = urlparse(url)
    return bool(LOGIN_URL_RE.search(f"{parsed.hostname or ''}{parsed.path}"))


def check_captured_page(url: str, runtime: dict[str, Any], *, session_supplied: bool) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unknown",
        "requested_url": url,
        "final_url": runtime.get("finalUrl"),
        "session_supplied": session_supplied,
        "message": None,
    }
    if not runtime.get("available"):
        return result

    final_url = str(runtime.get("finalUrl") or url)
    signals = runtime.get("pageSignals") if isinstance(runtime.get("pageSignals"), dict) else {}
    visible_password_fields = int(signals.get("visiblePasswordFieldCount") or 0)
    redirected = _page_key(final_url) != _page_key(url)
    requested_login = _looks_like_login_url(url)

    if redirected and not requested_login and (visible_password_fields or _looks_like_login_url(final_url)):
        result["status"] = "login-page"
        result["message"] = (
            f"The supplied session was not accepted: the site redirected to a login page ({final_url}). "
            "Refresh the storage state or profile and run again."
            if session_supplied
            else f"The site redirected to a login page ({final_url}), so that page was captured instead. "
            "To capture the page behind it, pass a session you own with --storage-state-path or --user-data-dir."
        )
    elif not redirected and not requested_login and visible_password_fields == 1:
        # One password field on the requested URL is usually an in-place login form, but not always.
        result["status"] = "possible-login-page"
        result["message"] = "The captured page shows a password field, so it may be a login screen rather than the page you wanted."
    else:
        result["status"] = "ok"
    return result


def captured_login_page(capture_bundle: dict[str, Any]) -> bool:
    check = capture_bundle.get("session_check") if isinstance(capture_bundle, dict) else None
    return isinstance(check, dict) and check.get("status") == "login-page"
