"""Export a snapshot directory as one self-contained HTML file.

The HTML is never parsed and re-serialized: a scanner locates the exact byte ranges that hold asset
references, and only those ranges (plus a few inserted <style>/<svg> blocks) change.
"""

from __future__ import annotations

import base64
import hashlib
import html
import re
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote
from xml.parsers import expat

ASSET = r"assets/(?P<name>[0-9a-f]{20}\.[a-z0-9]{2,5})"
ASSET_REF = re.compile(ASSET + r"(?P<frag>#.*)?", re.S)
REMOTE_REF = re.compile(r"https?://", re.I)
URL_ATTRS = {"src", "href", "poster", "background", "xlink:href", "data"}
RAW_TEXT_TAGS = {"style", "script", "textarea", "title", "xmp", "iframe", "noembed", "noframes"}
# Documents, not images: an SVG here would run its scripts, so it is sanitized first.
DOCUMENT_TAGS = {"iframe", "frame", "object", "embed"}
LOADING_ATTRS = {
    ("img", "src"), ("source", "src"), ("video", "src"), ("video", "poster"), ("audio", "src"), ("track", "src"),
    ("iframe", "src"), ("frame", "src"), ("embed", "src"), ("object", "data"), ("input", "src"),
    ("image", "href"), ("image", "xlink:href"), ("feimage", "href"), ("feimage", "xlink:href"),
    ("body", "background"), ("table", "background"), ("td", "background"), ("th", "background"),
}

MIME_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "avif": "image/avif", "svg": "image/svg+xml", "ico": "image/x-icon", "bmp": "image/bmp", "apng": "image/apng",
    "css": "text/css", "woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf", "otf": "font/otf",
    "mp4": "video/mp4", "webm": "video/webm", "mp3": "audio/mpeg", "vtt": "text/vtt",
}

# Chrome refuses var() substitutions above 2 MB, so large images stay inline.
CSS_VARIABLE_MAX_CHARS = 512 * 1024
CSS_VARIABLE_MIN_SAVING = 1024

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"
SMIL_TAGS = {"animate", "animateMotion", "animateTransform", "set"}
SVG_TAGS = SMIL_TAGS | {
    "svg", "g", "defs", "symbol", "use", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan", "textPath", "image", "switch", "view", "mpath", "style",
    "linearGradient", "radialGradient", "stop", "pattern", "clipPath", "mask", "marker", "filter",
    "feBlend", "feColorMatrix", "feComponentTransfer", "feComposite", "feConvolveMatrix", "feDiffuseLighting",
    "feDisplacementMap", "feDistantLight", "feDropShadow", "feFlood", "feFuncA", "feFuncB", "feFuncG", "feFuncR",
    "feGaussianBlur", "feImage", "feMerge", "feMergeNode", "feMorphology", "feOffset", "fePointLight",
    "feSpecularLighting", "feSpotLight", "feTile", "feTurbulence",
}
SVG_MAX_DEPTH = 200
MARKER = "data-we-svg"
SVG_MAX_ENTITY_CHARS = 32 * 1024 * 1024

ATTRIBUTE = re.compile(r"[\s/]*(=?[^\s/>=]+)(?:\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>\"'][^\s>]*)))?", re.S)
TAG_OPEN = re.compile(r"<(?:!--.*?(?:-->|\Z)|(/?)([a-zA-Z][^\s/>]*))", re.S)


def _css_tokens(quote: str) -> re.Pattern[str]:
    # Comments and strings are consumed whole so url(...) or braces inside them are never misread.
    return re.compile(
        r"(?P<comment>/\*.*?(?:\*/|\Z))"
        rf"|(?<![\w-])(?P<url>url\(\s*(?P<q>{quote}|)(?P<value>.*?)(?P=q)\s*(?:\)|\Z))"
        r"|(?P<string>\"(?:\\.|[^\"\\\n])*\"?|'(?:\\.|[^'\\\n])*'?)"
        r"|(?P<mark>[{};])",
        re.S | re.I,
    )


CSS_TEXT = _css_tokens("\"|'")
CSS_ATTRIBUTE = _css_tokens("&quot;|&#39;|\"|'")


class SvgError(ValueError):
    pass


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _Node | None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []
        self.parent = parent
        self.text = ""

    def walk(self) -> Iterator[_Node]:
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()


def _parse_svg(data: bytes) -> _Node:
    """Parse untrusted SVG, keeping only allowlisted SVG elements and inert attributes."""
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    root: list[_Node] = []
    stack: list[_Node | None] = []
    ampersands = data.count(b"&")

    def entity(name: str, is_parameter: bool, value: str | None, *_: Any) -> None:
        # Illustrator declares small namespace entities; anything that can amplify is refused.
        if value is not None and (is_parameter or "&" in value or "%" in value or len(value) * ampersands > SVG_MAX_ENTITY_CHARS):
            raise SvgError("unsafe entity declaration")

    def start(qualified: str, raw: dict[str, str]) -> None:
        if len(stack) >= SVG_MAX_DEPTH:
            raise SvgError("nesting too deep")
        namespace, _, tag = qualified.rpartition(" ")
        parent = stack[-1] if stack else None
        if tag == "a" and namespace == SVG_NS:
            tag = "g"
        if namespace != SVG_NS or tag not in SVG_TAGS or (stack and parent is None):
            stack.append(None)
            return
        attrs: dict[str, str] = {}
        for key, value in raw.items():
            key_ns, _, local = key.rpartition(" ")
            if key_ns == XLINK_NS and local == "href":
                local = "xlink:href"
            elif key_ns == XML_NS and local == "space":
                local = "xml:space"
            elif key_ns:
                continue
            if _svg_attribute_allowed(tag, local, value):
                attrs[local] = value
        if tag in SMIL_TAGS and re.search(r"href|^on", attrs.get("attributeName", ""), re.I):
            stack.append(None)
            return
        node = _Node(tag, attrs, parent)
        if parent is not None:
            parent.children.append(node)
        elif tag == "svg":
            root.append(node)
        stack.append(node)

    def end(_: str) -> None:
        stack.pop()

    def text(value: str) -> None:
        node = stack[-1] if stack else None
        if node is None:
            return
        if node.tag == "style":
            node.text += value
        elif node.tag in {"text", "tspan", "textPath"}:
            node.children.append(value)

    parser.EntityDeclHandler = entity
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    try:
        parser.Parse(data, True)
    except expat.ExpatError as error:
        raise SvgError(str(error)) from error
    if not root:
        raise SvgError("no <svg> root")
    return root[0]


def _svg_attribute_allowed(tag: str, name: str, value: str) -> bool:
    if not re.fullmatch(r"[A-Za-z_][\w:.-]*", name, re.A) or re.match(r"on|data-|xmlns", name, re.I):
        return False
    if name in {"slot", "part", "tabindex", "src", "autofocus"}:
        return False
    if name in {"href", "xlink:href"}:
        value = value.strip()
        return bool(re.match(r"data:image/", value, re.I)) if tag in {"image", "feImage"} else value.startswith("#")
    return True


def _clean_css_value(value: str, prefix: str) -> str:
    """Namespace local url(#id) references and drop everything that could fetch or hide a fetch."""
    value = value.replace("\\", "")
    value = re.sub(r"(?i)(?<![\w])(?:-webkit-)?(?:image-set|image|src)\(", "blocked(", value)

    def replace(match: re.Match[str]) -> str:
        target = match.group(1).strip().strip("\"'").strip()
        if target.startswith("#"):
            return f'url("#{prefix}{unquote(target[1:])}")'.replace("\n", "")
        if re.match(r"data:(image|font)/[^\"\s]*$", target, re.I):
            return f'url("{target}")'
        return 'url("#")'

    return re.sub(r"(?i)url\(\s*(\"[^\"]*\"|'[^']*'|[^)]*)\s*\)?", replace, value)


def _css_blocks(css: str) -> Iterator[tuple[str, str]]:
    """Yield (prelude, body) for each top-level block; statements without a block are dropped."""
    depth = 0
    start = 0
    body_start = 0
    prelude = ""
    for match in CSS_TEXT.finditer(css):
        mark = match.group("mark")
        if mark == "{":
            if depth == 0:
                prelude = css[start:match.start()]
                body_start = match.end()
            depth += 1
        elif mark == "}":
            depth -= 1
            if depth == 0:
                yield prelude.strip(), css[body_start:match.start()]
            depth = max(depth, 0)
            if depth == 0:
                start = match.end()
        elif mark == ";" and depth == 0:
            start = match.end()


def _declarations(css: str, prefix: str, important: bool) -> str:
    parts = re.findall(r"(?:[^;\"'(]|\"[^\"]*\"|'[^']*'|\([^)]*\))+", _clean_css_value(css, prefix))
    suffix = "!important" if important else ""
    return ";".join(part.strip() + ("" if "!important" in part else suffix) for part in parts if ":" in part)


def _scope_svg_css(css: str, scope: str, prefix: str, important: bool = False) -> str:
    out: list[str] = []
    for prelude, body in _css_blocks(re.sub(r"/\*.*?(?:\*/|\Z)|<!--|-->", "", css, flags=re.S)):
        at_rule = re.match(r"@([\w-]+)", prelude)
        if at_rule:
            name = at_rule.group(1).lower()
            if name in {"media", "supports"}:
                out.append(f"{_clean_css_value(prelude, prefix)}{{{_scope_svg_css(body, scope, prefix, important)}}}")
            elif name.endswith("keyframes"):
                out.append(f"{prelude}{{{_clean_css_value(body, prefix)}}}")
            continue
        selector = re.sub(r"#(?=[\w-])", f"#{prefix}", prelude).replace(":root", "svg")
        if scope:
            # <use> clones match selectors inside their own instance tree, where no wrapper exists as
            # an ancestor, so the scope has to be an attribute on the subject element itself.
            parts = re.findall(r"(?:[^,(\[\"']|\([^)]*\)|\[[^\]]*\]|\"[^\"]*\"|'[^']*')+", selector)
            selector = ",".join(re.sub(r"(::[\w-]+)?$", rf"{scope}\g<1>", part.strip(), count=1) for part in parts if part.strip())
        out.append(f"{selector}{{{_declarations(body, prefix, important)}}}")
    return "".join(out)


def _css_is_balanced(css: str) -> bool:
    depth = 0
    for match in CSS_TEXT.finditer(css):
        token = match.group("string")
        if token and (len(token) < 2 or token[-1] != token[0]):
            return False
        if match.group("comment"):
            return False
        depth += {"{": 1, "}": -1}.get(match.group("mark") or "", 0)
        if depth < 0:
            return False
    return depth == 0


def _svg_markup(node: _Node, prefix: str, keep_classes: bool, marker: str | None = None, live: bool = False) -> str:
    if node.tag == "style":
        return ""
    out = [f"<{node.tag}"]
    if marker is not None:
        out.append(f' {MARKER}="{marker}"')
        # !important would also override an animation, so animated elements opt out of the reset.
        if live or any(isinstance(child, _Node) and child.tag in SMIL_TAGS for child in node.children):
            out.append(f" {MARKER}-live")
    for name, value in node.attrs.items():
        if name == "id":
            value = prefix + value
        elif name == "class":
            if not keep_classes:
                continue
        elif name in {"href", "xlink:href"}:
            value = value.strip()
            if value.startswith("#"):
                value = f"#{prefix}{unquote(value[1:])}"
        elif name == "style":
            # Inline declarations must outrank the !important reset that isolates definitions.
            value = _declarations(value, prefix, marker is not None)
        elif name in {"begin", "end"} and node.tag in SMIL_TAGS:
            value = re.sub(r"(^|;)(\s*)([A-Za-z_][\w-]*)(?=\.)", rf"\g<1>\g<2>{prefix}\g<3>", value)
        elif "(" in value:
            value = _clean_css_value(value, prefix)
        out.append(f' {name}="{html.escape(value)}"')
    out.append(">")
    for child in node.children:
        out.append(html.escape(child, quote=False) if isinstance(child, str) else _svg_markup(child, prefix, keep_classes, marker, live))
    out.append(f"</{node.tag}>")
    return "".join(out)


def _svg_stylesheet(root: _Node, scope: str, prefix: str, important: bool = False) -> str:
    css = _scope_svg_css("\n".join(node.text for node in root.walk() if node.tag == "style"), scope, prefix, important)
    return css if _css_is_balanced(css) else ""


def _sanitized_svg_document(data: bytes) -> bytes:
    root = _parse_svg(data)
    markup = _svg_markup(root, "", True)
    css = _svg_stylesheet(root, "", "")
    head, body = markup[:4], markup[4:]
    if css:
        close = body.index(">") + 1
        body = f"{body[:close]}<style>{html.escape(css, quote=False)}</style>{body[close:]}"
    return f'{head} xmlns="{SVG_NS}" xmlns:xlink="{XLINK_NS}"{body}'.encode("utf-8")


def _referenced_ids(node: _Node) -> Iterator[str]:
    for item in node.walk():
        for name, value in item.attrs.items():
            if name in {"href", "xlink:href"} and value.strip().startswith("#"):
                yield unquote(value.strip()[1:])
            elif "url(" in value.lower():
                for match in re.finditer(r"url\(\s*[\"']?\s*#([^\"')]+)", value, re.I):
                    yield unquote(match.group(1).strip())


class _Sprite:
    """One SVG asset, able to emit just the definitions a set of <use> targets needs."""

    def __init__(self, name: str, data: bytes, token: str) -> None:
        self.prefix = f"{token}-{name[:20]}-"
        self.root = _parse_svg(data)
        self.styled = any(node.tag == "style" and node.text.strip() for node in self.root.walk())
        self.ids: dict[str, _Node] = {}
        for node in self.root.walk():
            if node.attrs.get("id"):
                self.ids.setdefault(node.attrs["id"], node)
        # `<use href="sprite.svg">` without a fragment targets the root element.
        self.root_id = self.root.attrs.setdefault("id", "root" if "root" not in self.ids else "document-root")
        self.ids.setdefault(self.root_id, self.root)

    def definitions(self, targets: list[str], marker: str) -> tuple[str, str]:
        chosen: list[_Node] = []
        if self.styled:
            # Selectors may depend on any ancestor or sibling, so the document is kept whole.
            chosen = [self.root]
        else:
            queue = list(targets)
            seen: set[str] = set()
            while queue:
                target = queue.pop(0)
                if target in seen or target not in self.ids:
                    continue
                seen.add(target)
                chosen.append(self.ids[target])
                queue.extend(_referenced_ids(self.ids[target]))
        roots = [node for node in chosen if not any(self._inside(node, other) for other in chosen)]
        css = ""
        live = False
        if self.styled:
            scope = f'[{MARKER}="{marker}"]'
            css = _svg_stylesheet(self.root, f"{scope}:not([{MARKER}-live])", self.prefix, True)
            live = "keyframes" in css
            if live or any(node.tag in SMIL_TAGS for node in self.root.walk()):
                css = ("" if live else css) + _svg_stylesheet(self.root, f"{scope}[{MARKER}-live]", self.prefix)
        return "".join(_svg_markup(node, self.prefix, self.styled, marker, live) for node in roots), css

    @staticmethod
    def _inside(node: _Node, other: _Node) -> bool:
        parent = node.parent
        while parent is not None:
            if parent is other:
                return True
            parent = parent.parent
        return False


class _Scope:
    """A tree scope: the document, or one <template> (declarative shadow root)."""

    def __init__(self, start: int) -> None:
        self.start = start
        self.uses: dict[str, list[str]] = {}
        self.has_layers = False


class _Exporter:
    def __init__(self, source: str, assets_dir: Path) -> None:
        self.source = source
        self.assets_dir = assets_dir
        self.edits: list[tuple[int, int, str]] = []
        self.css_refs: list[tuple[int, int, str, str, bool]] = []
        self.inlined: set[str] = set()
        self.missing: set[str] = set()
        self.remote: set[str] = set()
        self.data_urls: dict[tuple[str, bool], str | None] = {}
        self.url_counts: dict[tuple[str, bool], int] = {}
        self.sprites: dict[str, _Sprite | None] = {}
        self.picture_srcsets: list[str] = []
        self.inlined_use_count = 0
        self.css_variable_count = 0
        self.head_end = -1
        self.head_start = 0
        self.body_end = len(source)
        self.token = "we-svg"
        while self.token in source:
            self.token += "x"

    def read_asset(self, name: str) -> bytes | None:
        path = self.assets_dir / name
        try:
            # A symlink planted in assets/ must not pull outside files into the export.
            if path.resolve().parent != self.assets_dir.resolve() or not path.is_file():
                raise OSError("not a regular asset")
            data = path.read_bytes()
        except OSError:
            self.missing.add(f"assets/{name}")
            return None
        self.inlined.add(name)
        return data

    def has_asset(self, name: str) -> bool:
        path = self.assets_dir / name
        return path.is_file() and not path.is_symlink()

    def data_url(self, name: str, sanitize: bool = False) -> str | None:
        key = (name, sanitize)
        if key not in self.data_urls:
            data = self.read_asset(name)
            if data is None:
                self.data_urls[key] = None
            else:
                mime = _mime_type(name, data)
                if mime == "text/css":
                    self.count_css_remotes(data.decode("utf-8", "replace"))
                if sanitize and mime == "image/svg+xml":
                    try:
                        data = _sanitized_svg_document(data)
                    except SvgError:
                        data = b""
                self.data_urls[key] = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        url = self.data_urls[key]
        if url is not None:
            self.url_counts[key] = self.url_counts.get(key, 0) + 1
        return url

    def sprite(self, name: str) -> _Sprite | None:
        if name not in self.sprites:
            data = self.read_asset(name)
            try:
                self.sprites[name] = _Sprite(name, data, self.token) if data is not None else None
            except SvgError:
                self.sprites[name] = None
                self.inlined.discard(name)
                self.missing.add(f"assets/{name}")
        return self.sprites[name]

    def count_css_remotes(self, css: str) -> None:
        for match in CSS_TEXT.finditer(css):
            value = (match.group("value") or "").strip()
            if REMOTE_REF.match(value) and not re.search(r"@namespace[^;{}]*$", css[max(0, match.start() - 80):match.start()], re.I):
                self.remote.add(value)
        for match in re.finditer(r"@import\s+[\"'](https?://[^\"']+)", css, re.I):
            self.remote.add(match.group(1))

    def scan(self) -> None:
        source = self.source
        scopes = [_Scope(0)]
        position = 0
        while True:
            opening = TAG_OPEN.search(source, position)
            if not opening:
                break
            position = opening.end()
            tag = (opening.group(2) or "").lower()
            if not tag:
                continue
            attributes: list[tuple[str, int, int]] = []
            while True:
                attribute = ATTRIBUTE.match(source, position)
                if not attribute:
                    break
                position = attribute.end()
                group = next((index for index in (2, 3, 4) if attribute.group(index) is not None), 0)
                if group:
                    attributes.append((attribute.group(1).lower(), attribute.start(group), attribute.end(group)))
            close = source.find(">", position)
            if close < 0:
                break
            position = close + 1
            if tag == "picture":
                self.picture_srcsets = []
            if opening.group(1):
                if tag == "template" and len(scopes) > 1:
                    self.finish_scope(scopes.pop(), opening.start())
                elif tag == "head" and self.head_end < 0:
                    self.head_end = opening.start()
                elif tag == "body":
                    self.body_end = opening.start()
                continue
            self.scan_attributes(tag, attributes, scopes[-1])
            if tag == "head" and not self.head_start:
                self.head_start = position
            elif tag == "template":
                scopes.append(_Scope(position))
            elif tag in RAW_TEXT_TAGS:
                end = re.compile(rf"</{tag}(?=[\s/>])", re.I).search(source, position)
                text_end = end.start() if end else len(source)
                if tag == "style":
                    self.scan_css(position, text_end, scopes[-1])
                position = text_end
        while len(scopes) > 1:
            self.finish_scope(scopes.pop(), self.body_end)
        self.finish_scope(scopes[0], self.body_end)

    def scan_attributes(self, tag: str, attributes: list[tuple[str, int, int]], scope: _Scope) -> None:
        rel = next((self.source[start:end].lower().split() for name, start, end in attributes if name == "rel"), [])
        srcset = next((self.source[start:end] for name, start, end in attributes if name == "srcset"), "")
        if tag == "source" and srcset and not {"media", "type"} & {name for name, _, _ in attributes}:
            self.picture_srcsets.append(srcset)
        for name, start, end in attributes:
            value = self.source[start:end]
            if name in URL_ATTRS:
                local = ASSET_REF.fullmatch(value)
                if local and tag == "img" and name == "src" and self.src_is_unused(srcset, value) and self.has_asset(local.group("name")):
                    self.edits.append((start, end, "data:,"))
                elif local and tag == "use" and name != "src":
                    self.rewrite_use(local, start, end, scope)
                elif local:
                    url = self.data_url(local.group("name"), tag in DOCUMENT_TAGS)
                    if url:
                        self.edits.append((start, local.end("name") + start, url))
                elif REMOTE_REF.match(value) and (
                    (tag, name) in LOADING_ATTRS or (tag == "link" and name == "href" and {"stylesheet", "icon"} & set(rel))
                ):
                    self.remote.add(html.unescape(value))
            elif name == "srcset":
                self.rewrite_srcset(value, start)
            elif name == "style":
                self.collect_css_urls(CSS_ATTRIBUTE, start, end, True)

    def src_is_unused(self, srcset: str, src: str) -> bool:
        """True when a srcset holds the same asset and always wins, making a second copy in src dead weight."""
        own = [candidate.split() for candidate in srcset.split(", ")]
        if srcset and all(len(parts) == 2 and re.fullmatch(r"\d+w,?", parts[1]) for parts in own):
            return any(parts[0] == src for parts in own)
        # A <source> without media/type is unconditional, so the browser never falls through to <img>.
        return any(src in re.split(r"[\s,]+", item) for item in self.picture_srcsets)

    def rewrite_srcset(self, value: str, offset: int) -> None:
        # Candidate URLs are whitespace-delimited and base64 has no whitespace, so the comma in
        # "base64," is safe as long as the ", " separators are kept.
        for match in re.finditer(r"(?:^|(?<=[\s,]))([^\s,]\S*)", value):
            token = match.group(1).rstrip(",")
            local = ASSET_REF.fullmatch(token)
            if local:
                url = self.data_url(local.group("name"))
                if url:
                    self.edits.append((offset + match.start(1), offset + match.start(1) + local.end("name"), url))
            elif REMOTE_REF.match(token):
                self.remote.add(html.unescape(token))

    def rewrite_use(self, local: re.Match[str], start: int, end: int, scope: _Scope) -> None:
        name = local.group("name")
        sprite = self.sprite(name)
        if sprite is None:
            return
        fragment = unquote(html.unescape((local.group("frag") or "#")[1:])) or sprite.root_id
        if fragment in sprite.ids:
            targets = scope.uses.setdefault(name, [])
            if fragment not in targets:
                targets.append(fragment)
            self.inlined_use_count += 1
        else:
            self.missing.add(f"assets/{name}#{fragment}")
        self.edits.append((start, end, html.escape(f"#{sprite.prefix}{fragment}")))

    def scan_css(self, start: int, end: int, scope: _Scope) -> None:
        css = self.source[start:end]
        scope.has_layers = scope.has_layers or "@layer" in css.lower()
        self.collect_css_urls(CSS_TEXT, start, end, False)
        for match in re.finditer(r"@import\s+[\"'](https?://[^\"']+)", css, re.I):
            self.remote.add(match.group(1))

    def collect_css_urls(self, tokens: re.Pattern[str], start: int, end: int, inline: bool) -> None:
        source = self.source
        blocks: list[bool] = []
        boundary = start
        for match in tokens.finditer(source, start, end):
            mark = match.group("mark")
            if mark:
                if mark == "{":
                    prelude = re.sub(r"/\*.*?\*/", "", source[boundary:match.start()], flags=re.S).strip()
                    # At-rule descriptors such as @font-face src do not accept var().
                    blocks.append(not prelude.startswith("@"))
                elif mark == "}" and blocks:
                    blocks.pop()
                boundary = match.end()
                continue
            if not match.group("url"):
                continue
            value = match.group("value").strip()
            local = ASSET_REF.fullmatch(value)
            if local:
                accepts_variable = inline or bool(blocks and blocks[-1])
                fragment = local.group("frag") or ""
                self.css_refs.append((match.start(), match.end(), local.group("name"), fragment, accepts_variable))
            elif REMOTE_REF.match(value) and not re.match(r"\s*@namespace\b", source[boundary:match.start()], re.I):
                self.remote.add(html.unescape(value) if inline else value)

    def finish_css(self) -> None:
        """Inline CSS images; one repeated in ordinary declarations is stored once as a custom property."""
        groups: dict[tuple[str, str], int] = {}
        for _, _, name, fragment, accepts_variable in self.css_refs:
            if accepts_variable:
                groups[(name, fragment)] = groups.get((name, fragment), 0) + 1
        variables: dict[tuple[str, str], str] = {}
        rules: list[str] = []
        for start, end, name, fragment, accepts_variable in self.css_refs:
            key = (name, fragment)
            if accepts_variable and key in variables:
                self.edits.append((start, end, f"var({variables[key]})"))
                continue
            url = self.data_url(name)
            if url is None:
                continue
            uses = groups.get(key, 0)
            if (
                accepts_variable and self.head_end >= 0 and uses > 1
                and len(url) <= CSS_VARIABLE_MAX_CHARS and (uses - 1) * len(url) >= CSS_VARIABLE_MIN_SAVING
            ):
                suffix = "-" + hashlib.sha1(fragment.encode("utf-8", "surrogateescape")).hexdigest()[:8] if fragment else ""
                variables[key] = f"--web-embedding-asset-{name[:20]}{suffix}"
                rules.append(f'{variables[key]}:url("{url}{html.unescape(fragment)}")')
                self.edits.append((start, end, f"var({variables[key]})"))
                continue
            path = self.source.index(f"assets/{name}", start)
            self.edits.append((path, path + len(f"assets/{name}"), url))
        self.css_variable_count = len(variables)
        if rules:
            self.edits.append((self.head_end, self.head_end, f"<style data-web-embedding-assets>:root{{{';'.join(rules)}}}</style>"))

    def finish_scope(self, scope: _Scope, end: int) -> None:
        """Insert the definitions this scope's <use> elements need, isolated from the page's CSS."""
        if not scope.uses:
            return
        markup: list[str] = []
        styles: list[str] = []
        for name, targets in scope.uses.items():
            sprite = self.sprites[name]
            if sprite is None:
                continue
            definitions, css = sprite.definitions(targets, str(len(markup)))
            markup.append(definitions)
            styles.append(css)
        token = self.token
        layers = f"@layer {token}-asset,{token}-reset;"
        # Externally referenced content never matches page CSS. Among !important rules the first-declared
        # layer wins: the asset's own rules, then a reset that leaves only presentation attributes.
        reset = f"@layer {token}-reset{{[{MARKER}]:not([{MARKER}-live]){{all:revert-layer!important}}}}"
        css = layers + (f"@layer {token}-asset{{{''.join(styles)}}}" if any(styles) else "") + reset
        # Zero-size rather than display:none, which would disable gradients and clip paths.
        block = (
            f'<svg id="{token}-defs" aria-hidden="true" focusable="false" style="all:initial!important;position:absolute!important;'
            'left:0!important;top:0!important;width:0!important;height:0!important;overflow:hidden!important;pointer-events:none!important">'
            f"<style>{html.escape(css, quote=False)}</style><defs>{''.join(markup)}</defs></svg>"
        )
        self.edits.append((end, end, block))
        if scope.has_layers:
            start = scope.start or self.head_start
            if start:
                self.edits.append((start, start, f"<style>{layers}</style>"))

    def render(self) -> str:
        out: list[str] = []
        position = 0
        for start, end, text in sorted(self.edits, key=lambda edit: (edit[0], edit[1])):
            out.append(self.source[position:start])
            out.append(text)
            position = end
        out.append(self.source[position:])
        return "".join(out)


def _mime_type(name: str, data: bytes) -> str:
    known = MIME_TYPES.get(name.rpartition(".")[2])
    if known:
        return known
    signatures = (
        (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
        (b"wOF2", "font/woff2"), (b"wOFF", "font/woff"), (b"OTTO", "font/otf"), (b"\x00\x01\x00\x00", "font/ttf"),
        (b"\x00\x00\x01\x00", "image/x-icon"),
    )
    for signature, mime in signatures:
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in {b"ftypavif", b"ftypavis"}:
        return "image/avif"
    if re.match(rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*|<!DOCTYPE svg[^>]*>\s*)*<svg[\s>]", data[:4096], re.S | re.I):
        return "image/svg+xml"
    return "application/octet-stream"


def export_single_file(snapshot_dir: str | Path, output_path: str | Path | None = None) -> dict[str, Any]:
    """Write snapshot_dir/index.html plus its assets as one HTML file that works over file://."""
    root = Path(snapshot_dir).expanduser().resolve()
    index = root / "index.html"
    output = Path(output_path).expanduser().resolve() if output_path else root.parent / "index.single.html"
    if not index.is_file():
        return {"available": False, "path": None, "reason": f"Snapshot index.html not found in {root}."}
    if output == index or (root / "assets") in output.parents:
        return {"available": False, "path": None, "reason": "output_path would overwrite the snapshot itself."}

    # surrogateescape plus byte I/O keeps invalid UTF-8 and CRLF exactly as captured.
    source_bytes = index.read_bytes()
    exporter = _Exporter(source_bytes.decode("utf-8", "surrogateescape"), root / "assets")
    exporter.scan()
    exporter.finish_css()
    result = exporter.render().encode("utf-8", "surrogateescape")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(result)

    duplicates = sum((count - 1) * len(exporter.data_urls[key] or "") for key, count in exporter.url_counts.items())
    return {
        "available": True,
        "path": str(output),
        "bytes": len(result),
        "source_html_bytes": len(source_bytes),
        "inlined_asset_count": len(exporter.inlined),
        "inlined_use_count": exporter.inlined_use_count,
        "css_variable_count": exporter.css_variable_count,
        "duplicate_data_bytes": duplicates,
        "remote_reference_count": len(exporter.remote),
        "remote_references": sorted(exporter.remote)[:50],
        "missing_assets": sorted(exporter.missing),
    }
