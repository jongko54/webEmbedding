"""Clone several pages of one site into a folder whose internal links work locally.

Decisions worth knowing before changing anything here:

- Every page is probed first with a plain GET as USER_AGENT, redirects followed by hand. A site that
  refuses that request is not opened in the browser instead: capture_reference_bundle behaves the same
  way, because inspect_reference raises before any browser starts. With storage_state_path the probe sends
  the session's cookies, so a page that only answers 401/403 to strangers can still be cloned.
- robots.txt: 404 and other 4xx mean allowed, except 401/403 which mean disallowed (as in
  urllib.robotparser). 429, 5xx, and timeouts are retried once and then mean disallowed (RFC 9309).
- output_dir must be missing, empty, or an unmodified earlier clone of the same origin. Anything else is
  refused before the first request, so user files are never mixed with, overwritten, or deleted. An earlier
  clone is only replaced once at least one new page has been captured.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import deque
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from html import escape, unescape
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from .acquisition import assert_http_url, trace_runtime_sources
from .audit import audit_reference_url
from .constants import USER_AGENT
from .policy import classify_clone_mode
from .session_check import check_captured_page


MAX_PAGES_CAP = 50
MAX_REDIRECTS = 8
MAX_POLITE_WAIT_SECONDS = 30.0
MAX_CONSECUTIVE_REFUSALS = 2
MAX_RETURNED_SKIPS = 200
MAX_ROBOTS_BYTES = 512 * 1024
MAX_SEGMENT_BYTES = 80
MAX_PATH_BYTES = 180
MANIFEST_NAME = "site-manifest.json"
MANIFEST_GENERATOR = "webEmbedding/site-clone"

DEFAULT_PORTS = {"http": 80, "https": 443}
TRACKING_PARAM_RE = re.compile(r"^(?:utm_.*|gclid|fbclid|dclid|gbraid|wbraid|msclkid|mc_cid|mc_eid)$", re.I)
PAGE_EXTENSION_RE = re.compile(r"\.(?:html?|xhtml|php|aspx?|jsp)$", re.I)
NON_HTML_EXTENSION_RE = re.compile(
    r"\.(?:pdf|zip|gz|tgz|bz2|xz|7z|rar|tar|dmg|pkg|exe|msi|deb|rpm|apk|iso|whl|jar"
    r"|png|jpe?g|gif|webp|avif|svg|ico|bmp|tiff?|mp3|mp4|m4a|m4v|webm|ogg|ogv|wav|mov|avi"
    r"|woff2?|ttf|otf|eot|css|m?js|map|json|xml|rss|atom|txt|csv|tsv|ics|docx?|xlsx?|pptx?|epub)$",
    re.I,
)
WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", re.I)
OS_LITTER = {".DS_Store", "Thumbs.db", "desktop.ini"}

# Following a GET link can change state, above all with a signed-in session.
# No word boundary after "out": /logoutUser and /api/logoutAll end the session too.
SESSION_ENDING_RE = re.compile(r"(?<!b)log[-_]?(?:out|off)|sign[-_]?(?:out|off)|end[-_]?session|unsubscribe|opt[-_]?out", re.I)
CART_RE = re.compile(r"add[-_]?to[-_]?(?:cart|basket|bag|wishlist)|(?:cart|basket|wishlist)/(?:add|remove|clear|update)", re.I)
_VERBS = r"delete|remove|destroy|revoke|deactivate|cancel|erase|purge"
ACTION_RE = re.compile(rf"(?i:(?:^|[/?&=])(?:{_VERBS})(?![a-z]))|(?:^|[/?&=])(?:{_VERBS})(?=[A-Z])")
ACTION_ANYWHERE_RE = re.compile(rf"(?<![a-z])(?:{_VERBS})(?![a-z])", re.I)
UNSAFE_LABEL_RE = re.compile(
    r"^(?:log ?out|sign ?out|log off|sign off|unsubscribe|(?:delete|remove|삭제|삭제하기)$|add to (?:cart|basket|bag)"
    r"|로그아웃|회원 ?탈퇴|구독 ?(?:취소|해지)|장바구니(?:에)? ?(?:담기|추가))\b",
    re.I,
)

# The serializer always double-quotes values and escapes `"` in them, but a raw `>` may appear inside.
TAG_RE = re.compile(r"<([a-zA-Z][^\s/>]*)((?:\s+[^\s>=]+(?:=\"[^\"]*\")?)*)\s*>")
ATTR_RE = re.compile(r"(\s+)([^\s>=]+)(?:=\"([^\"]*)\")?")
_ASSET = r"assets/([0-9a-f]{20}\.[a-z0-9]{1,5})"
ASSET_VALUE_RE = re.compile(rf"^{_ASSET}(#.*)?$", re.S)
ASSET_SRCSET_RE = re.compile(rf"(^|,\s*){_ASSET}(?=[\s,#]|$)")
ASSET_CSS_RE = re.compile(rf"(url\(\s*(?:&quot;|&#39;|[\"'])?){_ASSET}(?![\w./-])", re.I)
ASSET_ATTRS = {"src", "href", "xlink:href", "poster", "background", "data"}

Capture = Callable[[str, str], "dict[str, Any]"]

SENSITIVE_PARAM_RE = re.compile(r"csrf|xsrf|token|secret|signature|session|password|passwd|api[_-]?key|auth|code|email", re.I)


class _Refused(Exception):
    """A URL that must not be captured, with the reason to report."""

    def __init__(self, reason: str, status: int | None = None, final_url: str | None = None, retry_after: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.final_url = final_url
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# --- URLs -----------------------------------------------------------------------------------------


def normalize_url(url: str, base: str | None = None) -> str | None:
    """Return a fetchable canonical http(s) URL without fragment or tracking params, or None."""
    try:
        parts = urlsplit(urljoin(base, url.strip()) if base else url.strip())
        scheme, host, port = parts.scheme.lower(), parts.hostname, parts.port
        if scheme not in DEFAULT_PORTS or not host or parts.username is not None or parts.password is not None:
            return None
        if not host.isascii():
            host = host.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port and port != DEFAULT_PORTS[scheme]:
        netloc = f"{netloc}:{port}"
    path = quote(parts.path or "/", safe="%/:@!$&'()*+,;=~-._")
    path = re.sub(r"%[0-9a-fA-F]{2}", lambda match: match.group(0).upper(), path)
    if not path.startswith("/"):
        path = f"/{path}"
    query = "&".join(
        item for item in parts.query.split("&") if item and not TRACKING_PARAM_RE.match(unquote(item.split("=", 1)[0]))
    )
    return urlunsplit((scheme, netloc, path, quote(query, safe="%/:@!$&'()*+,;=~-._?[]"), ""))


def _dedupe_key(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") or "/", parts.query, ""))


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _align_scheme(url: str, origin: str) -> str:
    """Upgrade stale http:// self-links of an https site; never downgrade."""
    if origin.startswith("https://") and url.startswith("http://") and _origin(url)[7:] == origin[8:]:
        return "https" + url[4:]
    return url


def _is_sibling_host(first: str, second: str) -> bool:
    """example.com, www.example.com and their http/https variants, as typed by a user."""
    left, right = urlsplit(first), urlsplit(second)
    if left.scheme == "https" and right.scheme == "http":
        return False

    def bare(host: str | None) -> str:
        return re.sub(r"^www\.", "", host or "")

    return bare(left.hostname) == bare(right.hostname) and left.port is None and right.port is None


def _redact_url(url: Any) -> Any:
    """Drop token-like query values before a URL is written to the manifest or printed."""
    if not isinstance(url, str) or "?" not in url:
        return url
    head, _, query = url.partition("?")
    parts = [
        f"{item.split('=', 1)[0]}=[REDACTED]" if "=" in item and SENSITIVE_PARAM_RE.search(item.split("=", 1)[0]) else item
        for item in query.split("&")
    ]
    return f"{head}?{'&'.join(parts)}"


def _unsafe_url(url: str, authenticated: bool) -> bool:
    parts = urlsplit(url)
    target = unquote(f"{parts.path}?{parts.query}" if parts.query else parts.path)
    if SESSION_ENDING_RE.search(target) or CART_RE.search(target) or ACTION_RE.search(target):
        return True
    # With a session, prefer skipping a harmless article over triggering /items/5/confirm-delete.
    return authenticated and bool(ACTION_ANYWHERE_RE.search(target))


def _matches(url: str, patterns: list[str]) -> bool:
    """Globs on the path (or on the whole URL if the pattern starts with http); without a wildcard, a prefix."""
    path = unquote(urlsplit(url).path)
    for pattern in patterns:
        subject = url if pattern.lower().startswith(("http://", "https://")) else path
        if fnmatchcase(subject, pattern) if re.search(r"[*?\[]", pattern) else subject.startswith(pattern):
            return True
    return False


# --- HTTP, robots.txt -----------------------------------------------------------------------------


def _load_cookies(storage_state_path: str | None) -> CookieJar:
    jar = CookieJar()
    if not storage_state_path:
        return jar
    state = json.loads(Path(storage_state_path).expanduser().read_text(encoding="utf-8"))
    for item in state.get("cookies") or []:
        domain = str(item.get("domain") or "")
        expires = item.get("expires")
        jar.set_cookie(
            Cookie(
                version=0,
                name=str(item.get("name") or ""),
                value=str(item.get("value") or ""),
                port=None,
                port_specified=False,
                # http.cookiejar appends .local to dotless hosts before matching.
                domain=f"{domain}.local" if domain and "." not in domain else domain,
                domain_specified=domain.startswith("."),
                domain_initial_dot=domain.startswith("."),
                path=str(item.get("path") or "/"),
                path_specified=True,
                secure=bool(item.get("secure")),
                expires=int(expires) if isinstance(expires, (int, float)) and expires > 0 else None,
                discard=False,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    return jar


def _http_get(
    url: str, timeout_seconds: int, cookies: CookieJar | None = None, read_limit: int = 0
) -> tuple[int, dict[str, str], bytes]:
    """One GET without following redirects. Raises OSError when there is no HTTP response."""
    opener = build_opener(_NoRedirect(), HTTPCookieProcessor(cookies if cookies is not None else CookieJar()))
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.5", "Accept-Encoding": "identity"})
    try:
        response = opener.open(request, timeout=timeout_seconds)
    except HTTPError as error:
        response = error
    with response:
        headers = {key.lower(): value for key, value in response.headers.items()}
        return int(response.getcode()), headers, response.read(read_limit) if read_limit else b""


class _Robots:
    """robots.txt of one origin: robotparser, narrowed by RFC 9309 wildcards, which it does not know."""

    def __init__(self, origin: str, timeout_seconds: int):
        self.parser = RobotFileParser()
        self.rules: list[tuple[int, bool, re.Pattern[str]]] = []
        self.outcome = "allowed"
        status: int | None = None
        body = b""
        for attempt in range(2):
            if attempt:
                time.sleep(1)
            status, body = self._fetch(f"{origin}/robots.txt", timeout_seconds)
            if status is not None and status != 429 and status < 500:
                break
        self.status = status
        if status == 200:
            text = body.decode("utf-8", "replace")
            self.parser.parse(text.splitlines())
            self.rules = _robots_rules(text)
            self.outcome = "parsed"
        elif status is None or status in {401, 403, 429} or status >= 500:
            self.parser.disallow_all = True
            self.outcome = "unreachable" if status is None else "disallowed"
        else:
            self.parser.allow_all = True

    @staticmethod
    def _fetch(url: str, timeout_seconds: int) -> tuple[int | None, bytes]:
        for _ in range(5):
            try:
                status, headers, body = _http_get(url, timeout_seconds, read_limit=MAX_ROBOTS_BYTES)
            except (OSError, ValueError):
                return None, b""
            target = normalize_url(headers.get("location", ""), url) if 300 <= status < 400 else None
            if target is None:
                return status, body
            url = target
        return 404, b""

    def allows(self, url: str) -> bool:
        if not self.parser.can_fetch(USER_AGENT, url):
            return False
        parts = urlsplit(url)
        target = unquote(f"{parts.path}?{parts.query}" if parts.query else parts.path)
        matched = [(length, allowed) for length, allowed, pattern in self.rules if pattern.match(target)]
        return max(matched)[1] if matched else True

    def delay(self) -> float:
        if self.outcome != "parsed":
            return 0.0
        delay = float(self.parser.crawl_delay(USER_AGENT) or 0)
        rate = self.parser.request_rate(USER_AGENT)
        if rate and rate.requests:
            delay = max(delay, rate.seconds / rate.requests)
        return min(delay, MAX_POLITE_WAIT_SECONDS)


def _robots_rules(text: str) -> list[tuple[int, bool, re.Pattern[str]]]:
    """(pattern length, allowed, regex) of the group for our agent, else of the `*` group."""
    agent = USER_AGENT.split("/")[0].lower()
    groups: dict[str, list[tuple[int, bool, re.Pattern[str]]]] = {}
    current: list[str] = []
    in_rules = False
    for line in text.splitlines():
        field, separator, value = line.split("#", 1)[0].partition(":")
        field, value = field.strip().lower(), value.strip()
        if not separator:
            continue
        if field == "user-agent":
            if in_rules:
                current, in_rules = [], False
            current.append(value.lower())
            groups.setdefault(value.lower(), [])
        elif field in {"allow", "disallow"}:
            in_rules = True
            if not value:
                continue
            decoded = unquote(value)
            anchored = decoded.endswith("$")
            body = re.sub(r"\*+", "*", decoded[:-1] if anchored else decoded)
            pattern = ".*".join(re.escape(piece) for piece in body.split("*")) + (r"\Z" if anchored else "")
            for name in current:
                groups[name].append((len(value), field == "allow", re.compile(pattern, re.S)))
    named = [rules for name, rules in groups.items() if name != "*" and name and name in agent]
    return [rule for rules in named for rule in rules] if named else groups.get("*", [])


# --- Local paths ----------------------------------------------------------------------------------


def _short_hash(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _truncate_bytes(value: str, limit: int) -> str:
    return value.encode("utf-8")[:limit].decode("utf-8", "ignore")


def _safe_segment(raw: str, first: bool) -> str:
    """A readable file name; whenever that loses information, a hash of the original keeps it unique."""
    clean = "".join(
        char if char.isalnum() or char in "-_.~" or unicodedata.category(char).startswith("M") else "-"
        for char in unicodedata.normalize("NFC", raw)
    ).strip(".-~ ")
    folded = clean.casefold()
    reserved = (
        bool(WINDOWS_RESERVED_RE.match(clean))
        or folded == "index.html"
        or (first and folded in {"assets", MANIFEST_NAME})
    )
    if clean == raw and not reserved and len(clean.encode("utf-8")) <= MAX_SEGMENT_BYTES:
        return clean
    # Hash first for reserved names: Windows also reserves "con.anything".
    prefix = "page-" if reserved or not clean else ""
    return f"{prefix}{_truncate_bytes(clean, MAX_SEGMENT_BYTES - 16).rstrip('.-~ ')}-{_short_hash(raw)}".replace("--", "-")


def _local_page_path(url: str, taken: set[str]) -> str:
    """Map a page URL to `<readable dirs>/index.html`, unique on case-insensitive file systems."""
    parts = urlsplit(url)
    raw_segments = [segment for segment in parts.path.split("/") if segment]
    if raw_segments:
        stem = PAGE_EXTENSION_RE.sub("", raw_segments[-1])
        if stem != raw_segments[-1] and stem.lower() in {"index", "default"}:
            raw_segments.pop()
        elif stem:
            raw_segments[-1] = stem
    segments = [
        _safe_segment(unquote(segment, errors="replace"), first=index == 0) for index, segment in enumerate(raw_segments)
    ]
    if parts.query:
        slug = re.sub(r"[^a-z0-9]+", "-", unquote(parts.query).lower()).strip("-")[:40].strip("-")
        segments.append("-".join(piece for piece in ("q", slug, _short_hash(parts.query)) if piece))
    if len("/".join(segments).encode("utf-8")) > MAX_PATH_BYTES:
        segments = [_truncate_bytes(segments[0], 40), f"page-{_short_hash(url)}"]

    def key(items: list[str]) -> str:
        return unicodedata.normalize("NFC", "/".join(items)).casefold()

    if not segments or key(segments) in taken:
        if segments:
            segments[-1] = f"{segments[-1]}-{_short_hash(url)}"
        else:
            segments = [f"page-{_short_hash(url)}"]
    taken.add(key(segments))
    return "/".join([*segments, "index.html"])


def _relative_href(source: str, target: str) -> str:
    source_dirs = source.split("/")[:-1]
    target_parts = target.split("/")
    common = 0
    while common < len(source_dirs) and common < len(target_parts) - 1 and source_dirs[common] == target_parts[common]:
        common += 1
    return quote("../" * (len(source_dirs) - common) + "/".join(target_parts[common:]), safe="/~")


# --- Snapshot HTML --------------------------------------------------------------------------------


def _walk_html(html: str, on_tag: Callable[[str, str, int], str], on_css: Callable[[str], str]) -> str:
    """Rebuild serialized HTML through callbacks; text and scripts are copied verbatim."""
    out: list[str] = []
    position = 0
    while True:
        match = TAG_RE.search(html, position)
        if not match:
            out.append(html[position:])
            return "".join(out)
        out.append(html[position : match.start()])
        name = match.group(1).lower()
        out.append(f"<{match.group(1)}{on_tag(name, match.group(2), match.end())}>")
        position = match.end()
        if name in {"style", "script"}:
            closing = re.compile(rf"</{name}", re.I).search(html, position)
            end = closing.start() if closing else len(html)
            text = html[position:end]
            out.append(on_css(text) if name == "style" else text)
            position = end


def _extract_links(html: str) -> list[tuple[str, str | None]]:
    """(raw href, reason not to follow) for each <a>/<area>, in document order, shadow roots included."""
    links: list[tuple[str, str | None]] = []

    def on_tag(name: str, attr_text: str, end: int) -> str:
        if name in {"a", "area"}:
            attrs = {match.group(2).lower(): unescape(match.group(3) or "") for match in ATTR_RE.finditer(attr_text)}
            href = (attrs.get("href") or attrs.get("xlink:href") or "").strip()
            if href and not href.startswith("#"):
                reason = None
                if "download" in attrs:
                    reason = "download-link"
                elif (attrs.get("data-method") or attrs.get("data-turbo-method") or "get").lower() != "get":
                    reason = "unsafe-link"
                else:
                    body = html[end : end + 2000].split("</a>", 1)[0] if name == "a" else ""
                    text = " ".join(unescape(re.sub(r"<[^>]*>", " ", body)).split())
                    labels = (text, attrs.get("aria-label", "").strip(), attrs.get("title", "").strip())
                    if any(len(label) <= 40 and UNSAFE_LABEL_RE.match(label) for label in labels):
                        reason = "unsafe-link"
                links.append((href, reason))
        return attr_text

    _walk_html(html, on_tag, lambda css: css)
    return links


def _asset_names(html: str) -> set[str]:
    names: set[str] = set()
    _rewrite_page(html, lambda name: names.add(name) or name, lambda href: None)
    return names


def _rewrite_page(
    html: str,
    asset_path: Callable[[str], str],
    page_href: Callable[[str], "str | None"],
    remote_asset: Callable[[str], "str | None"] = lambda url: None,
) -> str:
    def css(text: str) -> str:
        return ASSET_CSS_RE.sub(lambda match: match.group(1) + asset_path(match.group(2)), text)

    def on_tag(name: str, attr_text: str, end: int) -> str:
        def attribute(match: re.Match[str]) -> str:
            value = match.group(3)
            if value is None:
                return match.group(0)
            lower = match.group(2).lower()
            if lower == "style":
                value = css(value)
            elif lower == "srcset":
                value = ASSET_SRCSET_RE.sub(lambda item: item.group(1) + asset_path(item.group(2)), value)
            elif lower in ASSET_ATTRS:
                asset = ASSET_VALUE_RE.match(value)
                if asset:
                    value = asset_path(asset.group(1)) + (asset.group(2) or "")
                elif name in {"a", "area"} and lower in {"href", "xlink:href"}:
                    local = page_href(unescape(value))
                    if local is not None:
                        value = escape(local, quote=True)
                elif re.match(r"https?:", value, re.I):
                    url, separator, fragment = value.partition("#")
                    known = remote_asset(unescape(url))
                    if known is not None:
                        value = known + separator + fragment
            return f'{match.group(1)}{match.group(2)}="{value}"'

        return ATTR_RE.sub(attribute, attr_text)

    return _walk_html(html, on_tag, css)


class _AssetStore:
    """One shared assets directory. Names hash the URL, so equal names may still hold different bytes."""

    def __init__(self, root: Path):
        self.root = root
        self.digest_by_name: dict[str, str] = {}
        self.name_by_content: dict[tuple[str, str], str] = {}
        self.reused = 0
        self.conflicts = 0

    def add(self, source: Path) -> str:
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        content_key = (digest, source.suffix)
        if content_key in self.name_by_content:
            self.reused += 1
            return self.name_by_content[content_key]
        name = source.name
        if name in self.digest_by_name:
            self.conflicts += 1
            name = f"{hashlib.sha1(f'{name}:{digest}'.encode('ascii')).hexdigest()[:20]}{source.suffix}"
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / name).open("xb") as handle:
            handle.write(data)
        self.digest_by_name[name] = digest
        self.name_by_content[content_key] = name
        return name


# --- Output directory -----------------------------------------------------------------------------


def _previous_files(root: Path, origin: str | None) -> list[Path]:
    """Files of an earlier clone that may be replaced. Raises ValueError if root is not ours to write to.

    The manifest is only trusted to name files that exist below root and still have the recorded hash.
    """
    if not root.exists():
        return []
    if not root.is_dir():
        raise ValueError(f"output_dir is not a directory: {root}")
    present = [path for path in root.rglob("*") if (path.is_symlink() or not path.is_dir()) and path.name not in OS_LITTER]
    if not present:
        return []
    manifest_path = root / MANIFEST_NAME
    advice = "choose an empty output_dir"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        recorded = {str(item["path"]): str(item["sha256"]) for item in manifest["files"]}
        if manifest["generator"] != MANIFEST_GENERATOR:
            raise KeyError("generator")
        previous_origin = manifest["origin"]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(f"output_dir is not empty and is not an earlier site clone; {advice}: {root}") from None
    if origin is not None and previous_origin != origin:
        raise ValueError(f"output_dir holds a clone of {previous_origin}, not {origin}; {advice}")
    for path in present:
        if path == manifest_path and not path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or recorded.get(relative) != hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError(f"output_dir contains a file that was added or edited after the last clone ({relative}); {advice}")
    return present


def _publish(staging: Path, root: Path, previous: list[Path]) -> None:
    for path in previous:
        path.unlink()
    for directory in sorted({parent for path in previous for parent in path.parents if root in parent.parents}, reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass  # Holds OS litter such as .DS_Store.
    # The manifest goes last: without it an interrupted run is refused later instead of trusted.
    files = [path for path in staging.rglob("*") if path.is_file()]
    for path in sorted(files, key=lambda item: (item.name == MANIFEST_NAME, item.as_posix())):
        target = root / path.relative_to(staging)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(path.read_bytes())


# --- Crawl ----------------------------------------------------------------------------------------


def _document_status(result: dict[str, Any], final_url: str) -> int | None:
    network = ((result.get("captures") or {}).get("network") or {}).get("content") or {}
    for response in network.get("responses") or []:
        if response.get("resourceType") == "document" and normalize_url(str(response.get("url") or "")) == final_url:
            status = response.get("status")
            return status if isinstance(status, int) else None
    return None


def _retry_after(headers: dict[str, str]) -> float | None:
    value = headers.get("retry-after", "").strip()
    return float(value) if value.isdigit() else None


class _Crawler:
    def __init__(
        self,
        *,
        capture: Capture,
        work_dir: Path,
        max_pages: int,
        max_depth: int,
        include: list[str],
        exclude: list[str],
        delay_seconds: float,
        timeout_seconds: int,
        cookies: CookieJar,
        authenticated: bool,
    ):
        self.capture = capture
        self.work_dir = work_dir
        self.max_pages = max_pages
        self.max_depth = max_depth
        self.include = include
        self.exclude = exclude
        self.delay_seconds = delay_seconds
        self.timeout_seconds = timeout_seconds
        self.cookies = cookies
        self.authenticated = authenticated
        self.origin = ""
        self.robots: dict[str, _Robots] = {}
        self.pages: list[dict[str, Any]] = []
        self.page_by_key: dict[str, dict[str, Any]] = {}
        self.skipped: dict[str, dict[str, str]] = {}
        self.unsafe_keys: set[str] = set()
        self.stopped_early: str | None = None
        self.login_message: str | None = None

    def skip(self, url: str, reason: str) -> None:
        self.skipped.setdefault(_dedupe_key(url), {"url": url, "reason": reason})

    def robots_for(self, url: str) -> _Robots:
        origin = _origin(url)
        if origin not in self.robots:
            self.robots[origin] = _Robots(origin, self.timeout_seconds)
        return self.robots[origin]

    def check_target(self, url: str, user_chosen: bool = False) -> None:
        if not user_chosen and (_unsafe_url(url, self.authenticated) or _dedupe_key(url) in self.unsafe_keys):
            raise _Refused("unsafe-link", final_url=url)
        if NON_HTML_EXTENSION_RE.search(urlsplit(url).path):
            raise _Refused("non-html", final_url=url)
        robots = self.robots_for(url)
        if not robots.allows(url):
            detail = "" if robots.outcome == "parsed" else f" (robots.txt {robots.outcome}, status {robots.status})"
            raise _Refused(f"robots-disallowed{detail}", final_url=url)

    def resolve(self, url: str, is_start: bool = False) -> tuple[str, int]:
        """Follow redirects by hand, so each hop is vetted before it is requested."""
        seen: set[str] = set()
        current = url
        while True:
            self.check_target(current, user_chosen=is_start and not seen)
            if current in seen or len(seen) > MAX_REDIRECTS:
                raise _Refused("redirect-loop", final_url=current)
            seen.add(current)
            try:
                status, headers, _ = _http_get(current, self.timeout_seconds, self.cookies)
            except (OSError, ValueError) as error:
                raise _Refused(f"request failed: {getattr(error, 'reason', None) or error}", final_url=current) from error
            if status in {301, 302, 303, 307, 308}:
                target = normalize_url(headers.get("location", ""), current) if headers.get("location") else None
                if target is None:
                    raise _Refused("redirect without a usable location", status, current)
                if self.origin:
                    target = _align_scheme(target, self.origin)
                if _origin(target) != _origin(current) and not (is_start and _is_sibling_host(current, target)):
                    raise _Refused("cross-origin-redirect", status, target)
                current = target
                continue
            if status >= 400:
                raise _Refused(f"HTTP {status}", status, current, _retry_after(headers))
            mime = headers.get("content-type", "text/html").split(";")[0].strip().lower()
            if mime not in {"text/html", "application/xhtml+xml"}:
                raise _Refused("non-html", status, current)
            return current, status

    def collect_links(self, page: dict[str, Any], html: str) -> list[str]:
        found: list[str] = []
        for href, reason in _extract_links(html):
            url = normalize_url(href, page["final_url"])
            if url is None:
                if re.match(r"(?:mailto|tel|sms):", href, re.I):
                    self.skipped.setdefault(href, {"url": href, "reason": "non-http-link"})
                continue
            url = _align_scheme(url, self.origin)
            # Other origins are not crawl candidates, so they are not reported as skipped either.
            if _origin(url) != self.origin or "%7B%7B" in url:
                continue
            if reason == "unsafe-link":
                self.unsafe_keys.add(_dedupe_key(url))
            if reason is None and _unsafe_url(url, self.authenticated):
                reason = "unsafe-link"
            if reason is None and NON_HTML_EXTENSION_RE.search(urlsplit(url).path):
                reason = "non-html"
            if reason is None and (_matches(url, self.exclude) or (self.include and not _matches(url, self.include))):
                reason = "filtered"
            if reason:
                self.skip(url, reason)
            else:
                found.append(url)
        return found

    def visit(self, url: str, depth: int, resolved: tuple[str, int] | None) -> tuple[dict[str, Any], list[str]] | None:
        """Capture one page; None when it turns out to be a page that is already cloned."""
        final_url, status = resolved or self.resolve(url)
        existing = self.page_by_key.get(_dedupe_key(final_url))
        if existing is None:
            snapshot_dir = self.work_dir / f"page-{len(self.pages)}"
            result = self.capture(final_url, str(snapshot_dir))
            snapshot = (result.get("captures") or {}).get("snapshot") or {}
            if not result.get("available") or snapshot.get("available") is False:
                error = result.get("error") or snapshot.get("error") or result.get("raw_output") or "no snapshot was written"
                raise _Refused(f"capture failed: {str(error)[:500]}", status, final_url)
            # Scripts can navigate after load, so where the browser ended up is vetted like any redirect.
            browser_url = _align_scheme(normalize_url(str(result.get("finalUrl") or "")) or final_url, self.origin)
            if _origin(browser_url) != self.origin:
                raise _Refused("cross-origin-redirect", status, browser_url)
            if browser_url != final_url:
                self.check_target(browser_url)
            login = check_captured_page(url, {**result, "finalUrl": browser_url}, session_supplied=self.authenticated)
            if login["status"] == "login-page":
                # Without a session the start page is still delivered, with a warning, as `clone` does.
                if self.pages or self.authenticated:
                    raise _Refused(f"login-page: {login['message']}", status, browser_url)
                self.login_message = login["message"]
            final_url = browser_url
            status = _document_status(result, final_url) or status
            if status >= 400:
                raise _Refused(f"HTTP {status}", status, final_url)
            existing = self.page_by_key.get(_dedupe_key(final_url))
        if existing is not None:
            self.page_by_key.setdefault(_dedupe_key(url), existing)
            self.skip(url, f"duplicate of {existing['final_url']}")
            return None
        html = (snapshot_dir / "index.html").read_text(encoding="utf-8", errors="replace")
        page = {
            "url": url,
            "final_url": final_url,
            "title": result.get("title"),
            "local_path": None,
            "depth": depth,
            "status": status,
            "error": None,
        }
        links = self.collect_links(page, html)
        page["snapshot_dir"] = snapshot_dir
        self.page_by_key[_dedupe_key(url)] = page
        self.page_by_key[_dedupe_key(final_url)] = page
        return page, links

    def run(self, start_url: str, resolved: tuple[str, int]) -> None:
        self.origin = _origin(resolved[0])
        delay = max(self.delay_seconds, self.robots_for(resolved[0]).delay())
        queue: deque[tuple[str, int]] = deque([(start_url, 0)])
        queued = {_dedupe_key(start_url), _dedupe_key(resolved[0])}
        captured = attempts = refusals = 0
        extra_wait = 0.0
        while queue:
            # Failures do not count as pages, but a site full of them must not be probed forever.
            if captured >= self.max_pages or attempts >= self.max_pages * 2:
                break
            url, depth = queue.popleft()
            if attempts:
                try:
                    self.check_target(url)
                except _Refused as refusal:
                    self.skip(url, refusal.reason)
                    continue
                time.sleep(max(delay, extra_wait))
                extra_wait = 0.0
            attempts += 1
            try:
                visited = self.visit(url, depth, resolved if attempts == 1 else None)
                refusals = 0
            except _Refused as refusal:
                if refusal.reason.split(" ")[0] in {"unsafe-link", "non-html", "robots-disallowed"}:
                    self.skip(url, f"{refusal.reason}: {refusal.final_url}" if refusal.final_url != url else refusal.reason)
                    continue
                self.pages.append(_failed_page(url, depth, refusal))
                if refusal.status in {403, 429} and refusal.reason.startswith("HTTP"):
                    refusals += 1
                    extra_wait = refusal.retry_after or 0.0
                    if refusals >= MAX_CONSECUTIVE_REFUSALS or extra_wait > MAX_POLITE_WAIT_SECONDS:
                        self.stopped_early = f"the site refused requests (HTTP {refusal.status})"
                        break
                continue
            except Exception as error:  # noqa: BLE001 - one broken page must not lose the others
                self.pages.append(_failed_page(url, depth, _Refused(f"{type(error).__name__}: {error}")))
                continue
            if visited is None:
                continue
            page, links = visited
            self.pages.append(page)
            captured += 1
            for link in links:
                key = _dedupe_key(link)
                if key in queued:
                    continue
                if depth >= self.max_depth:
                    self.skip(link, "max-depth")
                    continue
                queued.add(key)
                self.skipped.pop(key, None)
                queue.append((link, depth + 1))
        for url, _ in queue:
            self.skip(url, "stopped-early" if self.stopped_early else "max-pages")


def _failed_page(url: str, depth: int, refusal: _Refused) -> dict[str, Any]:
    return {
        "url": url,
        "final_url": refusal.final_url,
        "title": None,
        "local_path": None,
        "depth": depth,
        "status": refusal.status,
        "error": refusal.reason,
    }


def _write_pages(crawler: _Crawler, staging: Path) -> _AssetStore:
    pages = [page for page in crawler.pages if "snapshot_dir" in page]
    taken: set[str] = set()
    for index, page in enumerate(pages):
        page["local_path"] = _local_page_path(page["final_url"], taken) if index else "index.html"
    store = _AssetStore(staging / "assets")
    # A lazy image missed on one page is often captured on another; its file name is the hash of its URL.
    captured = {
        path.stem: path for page in reversed(pages) for path in (page["snapshot_dir"] / "assets").glob("*") if path.is_file()
    }
    for page in pages:
        snapshot_dir: Path = page.pop("snapshot_dir")
        html = (snapshot_dir / "index.html").read_text(encoding="utf-8", errors="replace")
        local_names = {
            name: store.add(snapshot_dir / "assets" / name)
            for name in sorted(_asset_names(html))
            if (snapshot_dir / "assets" / name).is_file()
        }
        prefix = "../" * page["local_path"].count("/")

        def page_href(href: str, page: dict[str, Any] = page) -> str | None:
            url = normalize_url(href) if re.match(r"https?:", href, re.I) else None
            target = crawler.page_by_key.get(_dedupe_key(_align_scheme(url, crawler.origin))) if url else None
            if target is None:
                return None
            _, separator, fragment = href.partition("#")
            if target is page and fragment:
                return f"#{fragment}"
            return _relative_href(page["local_path"], target["local_path"]) + separator + fragment

        def remote_asset(url: str, prefix: str = prefix) -> str | None:
            path = captured.get(hashlib.sha1(url.encode("utf-8", "surrogatepass")).hexdigest()[:20])
            return f"{prefix}assets/{store.add(path)}" if path else None

        rewritten = _rewrite_page(
            html, lambda name: f"{prefix}assets/{local_names.get(name, name)}", page_href, remote_asset
        )
        target_path = staging / page["local_path"]
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("x", encoding="utf-8", newline="") as handle:
            handle.write(rewritten)
    return store


def _audit(url: str, timeout_seconds: int, license_text: str | None, session_supplied: bool) -> dict[str, Any]:
    try:
        return audit_reference_url(url, timeout_seconds=timeout_seconds, license_text=license_text)
    except HTTPError as error:
        # The audit fetch has no session. The probe that led here did, and the site accepted it.
        if not session_supplied or error.code not in {401, 403}:
            raise
        policy = classify_clone_mode(license_text=license_text)
        return {
            "decision": "blocked" if policy["mode"] == "blocked" else "needs_session",
            "policy": policy,
            "blockers": [policy["reason"]] if policy["mode"] == "blocked" else [],
        }


def _failure(root: Path, error: str, **extra: Any) -> dict[str, Any]:
    return {
        "available": False,
        "error": error,
        "root": str(root),
        "entrypoint": None,
        "page_count": 0,
        "pages": [],
        "skipped": [],
        "manifest_path": None,
        **extra,
    }


def clone_site(
    url: str,
    output_dir: str | Path,
    *,
    max_pages: int = 10,
    max_depth: int = 2,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    delay_seconds: float = 1.0,
    wait_seconds: int = 2,
    timeout_seconds: int = 20,
    storage_state_path: str | None = None,
    viewport_width: int = 1440,
    viewport_height: int = 1200,
    license_text: str | None = None,
    capture: Capture | None = None,
) -> dict[str, Any]:
    """Crawl same-origin pages breadth-first and write a locally browsable copy to output_dir.

    include/exclude are path globs such as `/docs/*`; a pattern without a wildcard is a prefix. They do not
    apply to the start page. timeout_seconds covers the plain HTTP requests, not the browser capture.
    """
    root = Path(output_dir).expanduser().resolve()
    try:
        start_url = normalize_url(assert_http_url(url))
        if start_url is None:
            raise ValueError("url must be a valid HTTP or HTTPS URL without embedded credentials")
        previous = _previous_files(root, None)
        cookies = _load_cookies(storage_state_path)
    except (OSError, ValueError, AttributeError, TypeError) as error:
        return _failure(root, str(error))

    def default_capture(page_url: str, snapshot_dir: str) -> dict[str, Any]:
        return trace_runtime_sources(
            page_url,
            wait_seconds=wait_seconds,
            storage_state_path=storage_state_path,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            snapshot_dir=snapshot_dir,
            passive=True,  # Interaction replay is not used here, and clicks could change the site.
        )

    max_pages = max(1, min(int(max_pages), MAX_PAGES_CAP))
    max_depth = max(0, int(max_depth))
    with TemporaryDirectory(prefix="web-embedding-site-") as temp_name:
        crawler = _Crawler(
            capture=capture or default_capture,
            work_dir=Path(temp_name) / "pages",
            max_pages=max_pages,
            max_depth=max_depth,
            include=list(include or []),
            exclude=list(exclude or []),
            delay_seconds=max(0.0, float(delay_seconds)),
            timeout_seconds=timeout_seconds,
            cookies=cookies,
            authenticated=bool(storage_state_path),
        )
        try:
            resolved = crawler.resolve(start_url, is_start=True)
        except _Refused as refusal:
            return _failure(root, f"start page: {refusal.reason}", pages=[_failed_page(start_url, 0, refusal)])
        origin = _origin(resolved[0])
        try:
            previous = _previous_files(root, origin)
            audit = _audit(resolved[0], timeout_seconds, license_text, session_supplied=bool(storage_state_path))
        except (OSError, ValueError) as error:
            return _failure(root, str(error))
        policy = {
            "decision": audit.get("decision"),
            "mode": (audit.get("policy") or {}).get("mode"),
            "approvals_required": audit.get("approvals_required") or [],
            "blockers": audit.get("blockers") or [],
        }
        if policy["decision"] == "blocked" or policy["mode"] == "blocked":
            return _failure(root, "blocked by policy: " + "; ".join(policy["blockers"]), policy=policy)

        crawler.run(start_url, resolved)
        page_count = sum(1 for page in crawler.pages if "snapshot_dir" in page)
        start_page = crawler.pages[0] if crawler.pages else None
        if start_page is None or "snapshot_dir" not in start_page:
            reason = start_page["error"] if start_page else next(iter(crawler.skipped.values()), {}).get("reason", "not captured")
            return _failure(root, f"start page: {reason}", pages=crawler.pages, policy=policy)

        staging = Path(temp_name) / "site"
        store = _write_pages(crawler, staging)
        skipped = [
            item
            for key, item in crawler.skipped.items()
            if key not in crawler.page_by_key or item["reason"].startswith("duplicate")
        ]
        for entry in [*crawler.pages, *skipped]:
            for field in ("url", "final_url", "reason"):
                if field in entry:
                    entry[field] = _redact_url(entry[field])
        robots = crawler.robots_for(resolved[0])
        warnings: list[str] = []
        if storage_state_path:
            warnings.append("Captured with a signed-in session: the pages may contain private data.")
        if crawler.login_message:
            warnings.append(crawler.login_message)
        if crawler.stopped_early:
            warnings.append(f"Stopped early because {crawler.stopped_early}.")
        summary: dict[str, Any] = {
            "origin": origin,
            "start_url": start_url,
            "entrypoint": "index.html",
            "page_count": page_count,
            "pages": crawler.pages,
            "assets": {"count": len(store.digest_by_name), "reused": store.reused, "renamed_conflicts": store.conflicts},
            "robots": {
                "status": robots.status,
                "outcome": robots.outcome,
                "delay_seconds": max(crawler.delay_seconds, robots.delay()),
            },
            "policy": policy,
            "stopped_early": crawler.stopped_early,
            "warnings": warnings,
        }
        files = [
            {
                "path": path.relative_to(staging).as_posix(),
                "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in sorted(staging.rglob("*"))
            if path.is_file()
        ]
        manifest = {
            "schema_version": 1,
            "generator": MANIFEST_GENERATOR,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **summary,
            "skipped": skipped,
            "files": files,
        }
        (staging / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            # Checked again: the crawl took a while and the directory is about to be modified.
            previous = _previous_files(root, origin)
            _publish(staging, root, previous)
        except (OSError, ValueError) as error:
            return _failure(root, f"could not write output: {error}", policy=policy)

    return {
        "available": True,
        "root": str(root),
        **summary,
        "entrypoint": str(root / "index.html"),
        "skipped": skipped[:MAX_RETURNED_SKIPS],
        "skipped_count": len(skipped),
        "manifest_path": str(root / MANIFEST_NAME),
    }
