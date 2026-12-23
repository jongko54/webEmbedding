"""Export a captured snapshot as an editable React (Vite or Next.js) project.

The conversion is mechanical: the serialized DOM is parsed, split into section components and
printed as JSX. Captured markup is untrusted, so every name is validated and every value is emitted
as an escaped literal; nothing from the page is ever written as code.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import json
import re
import shutil
import sys
import textwrap
import unicodedata
from pathlib import Path
from typing import Any, Union
from urllib.parse import unquote_to_bytes

REACT_VERSION = "^19.3.1"
VITE_VERSION = "^8.4.5"
NEXT_VERSION = "^16.5.3"

LINE_WIDTH = 100
MAX_COMPONENT_LINES = 220
MIN_SPLIT_LINES = 12
MIN_REPEAT_LINES = 8
INLINE_DATA_URI_LIMIT = 4096
MAX_DEPTH = 512

VOID_TAGS = frozenset("area base br col embed hr img input link meta param source track wbr".split())
RAW_TEXT_TAGS = frozenset("script style iframe noembed noframes xmp noscript".split())
RCDATA_TAGS = frozenset(["title", "textarea"])
DROPPED_TAGS = frozenset(["script", "noscript", "base", "noembed", "noframes"])
LANDMARK_MIN_LINES = {
    "header": 5, "nav": 5, "main": 5, "footer": 5, "aside": 5, "section": MIN_SPLIT_LINES, "article": MIN_SPLIT_LINES,
}
LANDMARK_ROLES = {"banner": "header", "navigation": "nav", "main": "main", "contentinfo": "footer", "complementary": "aside"}
# React warns about (and SSR markup cannot carry) whitespace text here; it never renders.
NO_WHITESPACE_TAGS = frozenset("table thead tbody tfoot tr colgroup select optgroup datalist picture".split())
STRING_CHILD_TAGS = frozenset(["title", "option"])
# Block-level in every browser's default stylesheet, so whitespace around them does not render.
BLOCK_TAGS = frozenset(
    "address article aside blockquote body center dd details dialog div dl dt fieldset figcaption figure footer form h1 h2 "
    "h3 h4 h5 h6 header hgroup hr li main menu nav ol p pre search section summary ul".split()
)
PRE_TAGS = frozenset(["pre", "listing", "xmp", "plaintext"])

CLOSES_P = frozenset(
    "address article aside blockquote center details dialog dir div dl fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hgroup hr listing main menu nav ol p pre search section summary table ul li dd dt "
    "xmp plaintext".split()
)
# start tag -> (open tags it implicitly closes, tags that stop the search)
IMPLIED_END: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "li": (frozenset(["li"]), frozenset(["ul", "ol", "menu"])),
    "dt": (frozenset(["dt", "dd"]), frozenset(["dl"])),
    "dd": (frozenset(["dt", "dd"]), frozenset(["dl"])),
    "option": (frozenset(["option"]), frozenset(["select", "datalist", "optgroup"])),
    "optgroup": (frozenset(["option", "optgroup"]), frozenset(["select"])),
    "td": (frozenset(["td", "th"]), frozenset(["tr"])),
    "th": (frozenset(["td", "th"]), frozenset(["tr"])),
    "tr": (frozenset(["tr"]), frozenset(["tbody", "thead", "tfoot"])),
    "tbody": (frozenset(["tbody", "thead", "tfoot"]), frozenset()),
    "thead": (frozenset(["tbody", "thead", "tfoot"]), frozenset()),
    "tfoot": (frozenset(["tbody", "thead", "tfoot"]), frozenset()),
}
SCOPE_LIMIT = frozenset(["table", "td", "th", "caption", "template", "button", "object", "foreignObject", "html", "body"])

SVG_TAGS = {
    name.lower(): name
    for name in (
        "altGlyph altGlyphDef altGlyphItem animateColor animateMotion animateTransform clipPath feBlend feColorMatrix "
        "feComponentTransfer feComposite feConvolveMatrix feDiffuseLighting feDisplacementMap feDistantLight feDropShadow "
        "feFlood feFuncA feFuncB feFuncG feFuncR feGaussianBlur feImage feMerge feMergeNode feMorphology feOffset "
        "fePointLight feSpecularLighting feSpotLight feTile feTurbulence foreignObject glyphRef linearGradient "
        "radialGradient textPath"
    ).split()
}

# From react-dom's possibleStandardNames. Hyphen-less spellings of hyphenated attributes
# (`strokewidth`) are left out on purpose: browsers ignore them, React would activate them.
_CAMEL_PROPS = (
    "accessKey allowFullScreen autoCapitalize autoComplete autoCorrect autoFocus autoPlay autoSave cellPadding cellSpacing "
    "charSet classID colSpan contentEditable contextMenu controlsList crossOrigin dateTime disablePictureInPicture "
    "disableRemotePlayback encType enterKeyHint fetchPriority formMethod formAction formEncType formNoValidate formTarget "
    "frameBorder hrefLang imageSizes imageSrcSet inputMode itemID itemProp itemRef itemScope itemType keyParams keyType "
    "marginWidth marginHeight maxLength mediaGroup minLength noModule noValidate playsInline radioGroup readOnly "
    "referrerPolicy rowSpan spellCheck srcDoc srcLang srcSet tabIndex useMap popoverTarget popoverTargetAction "
    "allowReorder attributeName attributeType autoReverse baseFrequency baseProfile calcMode clipPathUnits "
    "contentScriptType contentStyleType diffuseConstant edgeMode externalResourcesRequired filterRes filterUnits glyphRef "
    "gradientTransform gradientUnits kernelMatrix kernelUnitLength keyPoints keySplines keyTimes lengthAdjust "
    "limitingConeAngle markerHeight markerUnits markerWidth maskContentUnits maskUnits numOctaves pathLength "
    "patternContentUnits patternTransform patternUnits pointsAtX pointsAtY pointsAtZ preserveAlpha preserveAspectRatio "
    "primitiveUnits refX refY repeatCount repeatDur requiredExtensions requiredFeatures specularConstant specularExponent "
    "spreadMethod startOffset stdDeviation stitchTiles surfaceScale systemLanguage tableValues targetX targetY textLength "
    "viewBox viewTarget xChannelSelector yChannelSelector zoomAndPan"
)
_HYPHEN_PROPS = (
    "accent-height alignment-baseline arabic-form baseline-shift cap-height clip-path clip-rule color-interpolation "
    "color-interpolation-filters color-profile color-rendering dominant-baseline enable-background fill-opacity fill-rule "
    "flood-opacity flood-color font-family font-size font-size-adjust font-stretch font-style font-variant font-weight "
    "glyph-name glyph-orientation-horizontal glyph-orientation-vertical horiz-adv-x horiz-origin-x image-rendering "
    "letter-spacing lighting-color marker-end marker-mid marker-start overline-position overline-thickness paint-order "
    "pointer-events rendering-intent shape-rendering stop-color stop-opacity strikethrough-position "
    "strikethrough-thickness stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin stroke-miterlimit "
    "stroke-width stroke-opacity text-anchor text-decoration text-rendering transform-origin underline-position "
    "underline-thickness unicode-bidi unicode-range units-per-em v-alphabetic vector-effect vert-adv-y vert-origin-x "
    "vert-origin-y v-hanging v-ideographic v-mathematical word-spacing writing-mode x-height "
    "xlink:actuate xlink:arcrole xlink:href xlink:role xlink:show xlink:title xlink:type xml:base xml:lang xml:space "
    "xmlns:xlink accept-charset"
)
PROP_NAMES = {name.lower(): name for name in _CAMEL_PROPS.split()}
PROP_NAMES.update({name: re.sub(r"[-:](\w)", lambda m: m.group(1).upper(), name) for name in _HYPHEN_PROPS.split()})
PROP_NAMES.update({"class": "className", "for": "htmlFor", "http-equiv": "httpEquiv", "panose-1": "panose1"})

BOOLEAN_ATTRS = frozenset(
    "allowfullscreen async autofocus autoplay controls default defer disabled disablepictureinpicture "
    "disableremoteplayback formnovalidate hidden inert itemscope loop multiple muted nomodule novalidate open "
    "playsinline readonly required reversed".split()
)
READ_ONLY_VALUE_TYPES = frozenset("button checkbox hidden image radio reset submit".split())
URL_ATTRS = frozenset(
    "src href xlink:href poster background data action formaction cite ping longdesc usemap manifest classid codebase "
    "profile icon lowsrc dynsrc".split()
)
ANIMATION_VALUE_ATTRS = frozenset(["to", "from", "by", "values"])
# React treats these as its own props, whatever element they sit on.
REACT_RESERVED = frozenset(["key", "ref", "children"])
# React 19 assigns custom-element props as DOM properties when `name in element`. For these that
# loses the attribute, coerces "false" to true, or throws on a read-only property.
CUSTOM_ELEMENT_PROPERTY_CLASH = frozenset(
    "after animate append attributes autocorrect autofocus before blur children click closest constructor contains "
    "dataset draggable focus hidden inert matches normalize popover prefix prepend pseudo remove scroll spellcheck "
    "translate when".split()
)

ASSET_REF = re.compile(r"assets/([0-9a-f]{20}\.[A-Za-z0-9]{1,8})(?![\w.])")
ASSET_NAME = re.compile(r"[0-9a-f]{20}\.[A-Za-z0-9]{1,8}")
REACT_ATTR_NAME = re.compile(r"[:A-Z_a-z][:A-Z_a-z\-.0-9]*")
JSX_ATTR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
DOM_TAG_NAME = re.compile(r"[A-Za-z][A-Za-z0-9:_.\-]*")
JSX_TAG_NAME = re.compile(r"[a-z][A-Za-z0-9]*(?:-[A-Za-z0-9_-]*)?")
CUSTOM_ELEMENT_NAME = re.compile(r"[a-z][a-z0-9._]*-[a-z0-9._-]*")
RESERVED_CUSTOM_NAMES = frozenset(
    "annotation-xml color-profile font-face font-face-src font-face-uri font-face-format font-face-name missing-glyph".split()
)
RESERVED_COMPONENT_NAMES = frozenset(
    "app page rootlayout shadowhost customelements fragment react object array string number boolean symbol map set date "
    "math json promise proxy reflect error function image audio option event node element document window text range "
    "comment infinity nan undefined null true false index".split()
)


class Element:
    __slots__ = ("tag", "attrs", "children", "shadow", "namespace", "key", "parent", "_names")

    def __init__(self, tag: str, attrs: dict[str, str], namespace: str = "html") -> None:
        self.tag = tag
        self.attrs = attrs
        self.namespace = namespace
        self.children: list[Node] = []
        self.shadow: list[Node] | None = None
        self.key = ""
        self.parent: Element | None = None
        self._names: set[str] | None = None

    @property
    def names(self) -> set[str]:
        """The simple selectors this element satisfies, in the notation of _RuleMatcher."""
        if self._names is None:
            self._names = {self.tag.lower(), "#" + self.attrs.get("id", "")}
            self._names.update("." + name for name in self.attrs.get("class", "").split())
            self._names.update("@" + name for name in self.attrs)
            if self.shadow is not None:
                self._names.add("@:host")
        return self._names

    @property
    def is_custom(self) -> bool:
        return self.namespace == "html" and "-" in self.tag and self.tag not in RESERVED_CUSTOM_NAMES


Node = Union[Element, str]


# --- HTML parsing -----------------------------------------------------------------------------
# html.parser lower-cases SVG names and builds no tree, so the serialized DOM is read directly.

_ATTR = re.compile(r"""[\s/]*([^\s/>=][^\s/>=]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]*)))?""")
_STRICT_ENTITY = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")


def _unescape_attr(value: str) -> str:
    # Semicolon-less entities stay literal inside attributes (`?a=1&copy=2`).
    return _STRICT_ENTITY.sub(lambda match: html.unescape(match.group(0)), value) if "&" in value else value


def _tag_end(source: str, position: int) -> int:
    quote = ""
    after_equals = False
    while position < len(source):
        char = source[position]
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'" and after_equals:
            quote = char
        elif char == ">":
            return position
        if not char.isspace():
            after_equals = char == "=" and not quote
        position += 1
    return -1


class _TreeBuilder:
    def __init__(self) -> None:
        self.root = Element("#document", {})
        self.stack: list[Element] = [self.root]
        self.nested_anchors = 0

    def feed(self, source: str) -> Element:
        position = 0
        length = len(source)
        while position < length:
            start = source.find("<", position)
            if start < 0:
                self.text(source[position:])
                break
            if start > position:
                self.text(source[position:start])
            following = source[start + 1:start + 2]
            if source.startswith("<!--", start):
                end = source.find("-->", start + 4)
                position = length if end < 0 else end + 3
            elif following in ("!", "?"):
                end = source.find(">", start)
                position = length if end < 0 else end + 1
            elif following == "/" and source[start + 2:start + 3].isalpha():
                end = source.find(">", start)
                end = length if end < 0 else end
                self.end(re.split(r"[\s/]", source[start + 2:end], maxsplit=1)[0])
                position = end + 1
            elif following.isalpha() and following.isascii():
                end = _tag_end(source, start)
                if end < 0:
                    break
                position = self.start(source, start, end)
            else:
                self.text("<")
                position = start + 1
        return self.root

    def text(self, raw: str) -> None:
        self.append_text(html.unescape(raw) if "&" in raw else raw)

    def append_text(self, value: str) -> None:
        parent = self.stack[-1]
        value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "")
        if parent.tag in ("pre", "textarea", "listing") and not parent.children and value.startswith("\n"):
            value = value[1:]
        if not value:
            return
        if parent.children and isinstance(parent.children[-1], str):
            parent.children[-1] += value
        else:
            parent.children.append(value)

    def start(self, source: str, start: int, end: int) -> int:
        body = source[start + 1:end]
        name = re.match(r"[^\s/>]+", body).group(0)  # type: ignore[union-attr]
        lower = name.lower()
        parent = self.stack[-1]
        namespace = parent.namespace
        if parent.tag in ("foreignObject", "annotation-xml") or (parent.namespace == "svg" and parent.tag in ("title", "desc")):
            namespace = "html"
        if lower == "svg":
            namespace = "svg"
        elif lower == "math":
            namespace = "math"
        tag = SVG_TAGS.get(lower, lower) if namespace == "svg" else lower
        attrs: dict[str, str] = {}
        for match in _ATTR.finditer(body, len(name)):
            attr_name = match.group(1).lower()
            value = next((group for group in match.groups()[1:] if group is not None), "")
            attrs.setdefault(attr_name, _unescape_attr(value))
        if namespace == "html":
            self.close_implied(tag)
        if len(self.stack) > MAX_DEPTH:
            self.stack.pop()  # as Blink does, keep nesting deeper than this flat
        element = Element(tag, attrs, namespace)
        self.stack[-1].children.append(element)
        if namespace == "html" and tag in RAW_TEXT_TAGS | RCDATA_TAGS:
            close = re.compile(rf"</{tag}(?=[\s/>])", re.IGNORECASE).search(source, end + 1)
            content_end = close.start() if close else len(source)
            self.stack.append(element)
            content = source[end + 1:content_end]
            self.append_text(html.unescape(content) if tag in RCDATA_TAGS else content)
            self.stack.pop()
            closing = source.find(">", content_end)
            return len(source) if closing < 0 else closing + 1
        if (namespace == "html" and tag in VOID_TAGS) or (namespace != "html" and body.endswith("/")):
            return end + 1
        self.stack.append(element)
        return end + 1

    def close_implied(self, tag: str) -> None:
        if tag in CLOSES_P:
            self.close_in_scope("p")
        rule = IMPLIED_END.get(tag)
        if rule:
            closes, stops = rule
            for index in range(len(self.stack) - 1, 0, -1):
                current = self.stack[index].tag
                if current in closes:
                    del self.stack[index:]
                    break
                if current in stops or current in ("table", "template", "#document"):
                    break
        if tag in ("tr", "td", "th") and self.stack[-1].tag == "table":
            self.push_implied("tbody")
        if tag in ("td", "th") and self.stack[-1].tag in ("tbody", "thead", "tfoot"):
            self.push_implied("tr")
        if tag == "a" and any(item.tag == "a" for item in self.stack):
            self.nested_anchors += 1

    def push_implied(self, tag: str) -> None:
        element = Element(tag, {})
        self.stack[-1].children.append(element)
        self.stack.append(element)

    def close_in_scope(self, tag: str) -> bool:
        for index in range(len(self.stack) - 1, 0, -1):
            current = self.stack[index].tag
            if current == tag:
                del self.stack[index:]
                return True
            if current in SCOPE_LIMIT:
                return False
        return False

    def end(self, name: str) -> None:
        lower = name.lower()
        if lower == "p" and self.stack[-1].namespace == "html":
            if not self.close_in_scope("p"):
                self.stack[-1].children.append(Element("p", {}))
            return
        for index in range(len(self.stack) - 1, 0, -1):
            current = self.stack[index].tag
            if current.lower() == lower:
                del self.stack[index:]
                return
            if current == "template":
                return


def _lift_shadow_roots(element: Element) -> None:
    stack = [element]
    while stack:
        current = stack.pop()
        for index, child in enumerate(current.children):
            if isinstance(child, Element) and child.tag == "template" and "shadowrootmode" in child.attrs:
                if current.shadow is None:
                    current.shadow = child.children
                current.children[index] = ""
        current.children = [child for child in current.children if child != ""]
        stack.extend(child for child in current.children if isinstance(child, Element))
        stack.extend(child for child in current.shadow or [] if isinstance(child, Element))


# --- CSS --------------------------------------------------------------------------------------

_CSS_TOKEN = re.compile(
    r"""(?P<comment>/\*[\s\S]*?(?:\*/|\Z))"""
    r"""|(?P<url>url\(\s*(?:"(?:\\[\s\S]|[^"\\\n])*"|'(?:\\[\s\S]|[^'\\\n])*'|(?:\\[\s\S]|[^"'()\\\s])*)\s*\))"""
    r"""|(?P<string>"(?:\\[\s\S]|[^"\\\n])*(?:"|(?=\n)|\Z)|'(?:\\[\s\S]|[^'\\\n])*(?:'|(?=\n)|\Z))"""
    r"""|(?P<escape>\\[\s\S])"""
    r"""|(?P<cdo><!--|-->)"""
    r"""|(?P<punct>[{};()\[\]])""",
    re.IGNORECASE,
)
_CSS_URL_BODY = re.compile(r"""url\(\s*(["']?)([\s\S]*?)\1\s*\)\Z""", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?["']?(https?://[^"')\s]+)["']?\s*\)?\s*([^;]*);\Z""", re.IGNORECASE)


def _sanitize_sheet(source: str) -> tuple[str, list[tuple[str, str]], int]:
    """Make one stylesheet safe to concatenate: balanced, no imports, no malformed statements.

    Browsers recover from broken CSS inside a single <style>; bundlers abort on it, and an unclosed
    block would swallow every later sheet. Returns (css, imports, dropped statement count).
    """
    out: list[str] = []
    imports: list[tuple[str, str]] = []
    blocks: list[int] = []
    parens = 0
    dropped = 0
    segment = 0  # index in `out` where the current statement starts
    broken = False
    has_colon = False
    position = 0

    def plain(text: str) -> None:
        nonlocal has_colon
        if text:
            has_colon = has_colon or ":" in text
            out.append(text)

    def statement() -> str:
        return "".join(piece for piece in out[segment:] if not piece.startswith("/*")).strip()

    def begin() -> None:
        nonlocal segment, broken, has_colon, parens
        segment, broken, has_colon, parens = len(out), False, False, 0

    for match in _CSS_TOKEN.finditer(source):
        plain(source[position:match.start()])
        position = match.end()
        token = match.group(0)
        kind = match.lastgroup
        if kind == "comment":
            if "sourcemappingurl" in token.lower():
                continue  # bundlers open the path it names
            out.append(token if token.endswith("*/") and len(token) >= 4 else token + "*/")
        elif kind == "url":
            out.append(_css_url(token))
        elif kind == "string":
            if len(token) < 2 or token[-1] != token[0]:
                if position == len(source):
                    token += token[0]  # end of file closes a string; a newline voids the declaration
                else:
                    broken = True
            out.append(token)
        elif kind == "cdo":
            if blocks:
                out.append(token)
        elif token in "([":
            parens += 1
            out.append(token)
        elif token in ")]":
            if parens:
                parens -= 1
            else:
                broken = True
            out.append(token)
        elif token == "{":
            out.append(token)
            # A broken prelude invalidates the whole rule; remember where to cut it.
            blocks.append(segment if broken else -1)
            begin()
        elif token == ";":
            if parens:
                broken = True
                out.append(token)
                continue
            text = statement()
            is_at = text.startswith("@")
            if not blocks and text.lower().startswith("@import"):
                # Browsers ignore @import once any rule precedes it.
                late = any(piece == "}" for piece in out[:segment])
                found = None if late else _CSS_IMPORT.match(text + ";")
                if found:
                    imports.append((found.group(1), found.group(2).strip()))
                else:
                    dropped += 1
                del out[segment:]
            elif not blocks and not is_at:
                broken = True  # stray `;` becomes part of the next rule's prelude, voiding it
                continue
            elif not text:
                del out[segment:]
            elif broken or not (is_at or has_colon) or text.lower().startswith("@charset"):
                dropped += 0 if text.lower().startswith("@charset") else 1
                del out[segment:]
            else:
                out.append(token)
            begin()
        elif token == "}":
            if not blocks:
                broken = True
                continue
            text = statement()
            if text and (broken or not (text.startswith("@") or has_colon)):
                dropped += 1
                del out[segment:]
            cut = blocks.pop()
            out.append(token)
            if cut >= 0:
                dropped += 1
                del out[cut:]
            begin()
        else:
            out.append(token)
    plain(source[position:])
    trailing = statement()
    if trailing and (not blocks or broken or not (has_colon or trailing.startswith("@"))):
        dropped += 1
        del out[segment:]
    elif trailing and parens:
        out.append(")" * parens)
    while blocks:
        cut = blocks.pop()
        out.append("}")
        if cut >= 0:
            del out[cut:]
    return "".join(out).strip(), imports, dropped


def _css_url(token: str) -> str:
    match = _CSS_URL_BODY.match(token)
    target = match.group(2).strip() if match else ""
    if re.match(r"(?:https?:|data:|blob:|//|#)", target, re.IGNORECASE):
        return token
    target = target[1:] if target.startswith("/") else target  # already rewritten
    asset = ASSET_REF.match(target)
    if asset:
        return f'url("/{target}")' if '"' not in target else f'url("/{asset.group(0)}")'
    # A relative path would make the bundler read (and inline) files next to the project.
    return 'url("data:,")'


def _rewrite_css_urls(text: str) -> str:
    return _CSS_TOKEN.sub(lambda m: _css_url(m.group(0)) if m.lastgroup == "url" else m.group(0), text)


_WHITESPACE_RULE = re.compile(r"white-space(?:-collapse)?\s*:\s*(?:pre\b|pre-|break-spaces|preserve|var\()", re.IGNORECASE)
_INLINE_RULE = re.compile(r"(?<![\w-])display\s*:\s*(?:inline|contents|ruby|var\()", re.IGNORECASE)
_EDGE_CONTENT_RULE = re.compile(
    r"(?<![\w-])content\s*:(?!\s*(?:none|normal)\b)|(?<![\w-])list-style(?:-position)?\s*:[^;}]*(?:inside|var\()", re.IGNORECASE)


class _RuleMatcher:
    """Elements a declaration might apply to: a superset, ignoring pseudo-classes and sibling conditions."""

    def __init__(self, sheets: list[str], declaration: re.Pattern[str]) -> None:
        self.declaration = declaration
        self.everywhere = False
        self.selectors: set[tuple[frozenset[str], ...]] = set()  # subject first, then its ancestors
        for css in sheets:
            for found in declaration.finditer(css):
                opening = css.rfind("{", 0, found.start())
                # Nested rules: a closed sibling block may sit between the selector and the declaration.
                if opening < 0 or css.rfind("}", 0, found.start()) > opening:
                    self.everywhere = True
                    continue
                prelude = re.split(r"[{};]", css[max(0, opening - 4000):opening])[-1]
                for selector in self.split_list(prelude):
                    self.add(selector)

    @staticmethod
    def split_list(prelude: str) -> list[str]:
        parts, depth = [""], 0
        for char in prelude:
            depth += (char in "([") - (char in ")]")
            if char == "," and depth == 0:
                parts.append("")
            else:
                parts[-1] += char
        return parts

    def add(self, selector: str) -> None:
        # Escaped characters are parked in the private use area so they survive tokenizing.
        text = re.sub(r"\\(.)", lambda m: chr(0xE000 + ord(m.group(1)) % 0x1000), selector.strip())
        text = re.sub(r"\[\s*([\w-]+)[^\]]*\]", r"@\1 ".rstrip(), text)
        text = re.sub(r":host(?:-context)?\b(?:\([^()]*\))?", "@:host", text)
        text = re.sub(r":(?:is|where|matches|-webkit-any|slotted)\b", "&", text)
        text = re.sub(r"(?<!@)::?[\w-]+(?:\([^()]*\))?", "", text)
        text = re.sub(r"\s*([>+~])\s*", r"\1", text).strip()
        parts = re.split(r"([>+~]|\s+)", text)
        subject = self.tokens(parts[-1])
        if not subject:
            self.everywhere = True
            return
        ancestors = [self.tokens(part) for part, combinator in zip(parts[:-1:2], parts[1::2]) if combinator not in "+~"]
        self.selectors.add((subject, *[tokens for tokens in ancestors if tokens]))

    @staticmethod
    def tokens(compound: str) -> frozenset[str]:
        """Simple selectors of a compound; empty when it cannot be judged."""
        if re.search(r"[&()]", compound):
            return frozenset()
        return frozenset(
            "".join(chr(ord(char) - 0xE000) if 0xE000 <= ord(char) < 0xF000 else char for char in token)
            for token in re.findall(r"[.#@]?[^\s.#@*]+", compound)
        )

    def matches(self, element: Element) -> bool:
        if self.everywhere or self.declaration.search(element.attrs.get("style", "")):
            return True
        for subject, *ancestors in self.selectors:
            if subject <= element.names and all(self.has_ancestor(element, tokens) for tokens in ancestors):
                return True
        return False

    @staticmethod
    def has_ancestor(element: Element, tokens: frozenset[str]) -> bool:
        parent = element.parent
        while parent is not None:
            if tokens <= parent.names:
                return True
            parent = parent.parent
        return False


def _style_declarations(text: str) -> list[tuple[str, str, bool]]:
    """Split a style attribute into (name, value, important), last declaration winning."""
    parts: list[str] = [""]
    depth = 0
    position = 0
    for match in _CSS_TOKEN.finditer(text):
        parts[-1] += text[position:match.start()]
        position = match.end()
        token = match.group(0)
        if match.lastgroup == "comment":
            continue
        if match.lastgroup == "punct":
            depth += (token in "([{") - (token in ")]}")
            if token == ";" and depth <= 0:
                parts.append("")
                continue
        parts[-1] += _css_url(token) if match.lastgroup == "url" else token
    parts[-1] += text[position:]
    found: dict[str, tuple[str, bool]] = {}
    for part in parts:
        name, separator, value = part.partition(":")
        name, value = name.strip(), value.strip()
        if not separator or not re.fullmatch(r"--[^\s\"'<>{}]+|-?[A-Za-z][A-Za-z0-9-]*", name):
            continue
        if not name.startswith("--"):
            name = name.lower()
        important = re.search(r"\s*!\s*important\Z", value, re.IGNORECASE)
        if important:
            value = value[:important.start()]
        if not value:
            continue
        if name in found and found[name][1] and not important:
            continue
        found.pop(name, None)
        found[name] = (value, bool(important))
    return [(name, value, important) for name, (value, important) in found.items()]


def _style_key(name: str) -> str:
    if name.startswith("--"):
        return name
    # `float` stays as is: react-dom maps it on the client, and prints `cssFloat` as `css-float` on the server.
    if name.startswith("-ms-"):
        name = name[1:]
    return re.sub(r"-+([a-z0-9])", lambda m: m.group(1).upper(), name).replace("-", "")


# --- JavaScript literals ----------------------------------------------------------------------

def _is_invisible(char: str) -> bool:
    return char != " " and unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp", "Zs")


def _js_string(value: str) -> str:
    encoded = json.dumps(value, ensure_ascii=False)
    return "".join(json.dumps(char)[1:-1] if _is_invisible(char) else char for char in encoded)


def _js_template(value: str) -> str:
    return "`" + value.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${") + "`"


def _js_object(items: list[tuple[str, str]]) -> str:
    pairs = []
    for name, value in items:
        key = name if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", name) else _js_string(name)
        pairs.append(f"{key}: {_js_string(value)}")
    return "{ " + ", ".join(pairs) + " }"


_JSX_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "{": "&#123;", "}": "&#125;", "\u00a0": "&nbsp;"}


def _jsx_text(value: str) -> str:
    return "".join(_JSX_ESCAPES.get(char) or (f"&#x{ord(char):x};" if _is_invisible(char) else char) for char in value)


def _jsx_attr(name: str, value: str) -> str:
    if re.search(r'["&\\]', value) or any(_is_invisible(char) for char in value):
        return f"{name}={{{_js_string(value)}}}"
    return f'{name}="{value}"'


# --- Rendering --------------------------------------------------------------------------------

class _Rendered:
    """JSX lines plus the imports they need. `inline` marks output that may share a line."""

    __slots__ = ("lines", "uses", "node", "text", "inline")

    def __init__(self, lines: list[str], uses: set[str], node: Element | None = None, text: str | None = None,
                 inline: str | None = None) -> None:
        self.lines = lines
        self.uses = uses
        self.node = node
        self.text = text
        self.inline = inline


def _indent(lines: list[str]) -> list[str]:
    return [f"  {line}" if line else line for line in lines]


def _words(value: str, limit: int = 4) -> list[str]:
    plain = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    if len(plain.strip()) * 2 < len(value.strip()):
        return []  # mostly non-Latin text: the leftovers would be a misleading name
    plain = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", plain.replace("'", ""))
    words = []
    for token in re.split(r"[^A-Za-z0-9]+", plain):
        hashed = re.search(r"\d", token) and re.search(r"[A-Za-z]", token) and len(token) >= 5
        if not token or hashed or (not words and token[0].isdigit()):
            continue
        words.append(token[:1].upper() + token[1:].lower() if token.isupper() or token.islower() else token[:1].upper() + token[1:])
    return words[:limit]


def _plain_text(node: Node) -> str:
    return node if isinstance(node, str) else "".join(_plain_text(child) for child in node.children)


def _find_heading(element: Element) -> str:
    for child in element.children:
        if isinstance(child, Element):
            if re.fullmatch(r"h[1-6]", child.tag):
                return " ".join(_plain_text(child).split())
            found = _find_heading(child)
            if found:
                return found
    return ""


class _Exporter:
    def __init__(self, sheets: list[str], asset_names: set[str]) -> None:
        sheets = [re.sub(r"/\*[\s\S]*?\*/", "", sheet) for sheet in sheets]
        self.whitespace = _RuleMatcher(sheets, _WHITESPACE_RULE)
        self.inline = _RuleMatcher(sheets, _INLINE_RULE)
        self.edge_content = _RuleMatcher(sheets, _EDGE_CONTENT_RULE)
        self.asset_names = asset_names
        self.used_assets: set[str] = set()
        self.extracted_assets: dict[str, bytes] = {}
        self.warnings: dict[str, int] = {}
        self.counts: dict[str, int] = {}
        self.components: dict[str, dict[str, Any]] = {}
        self.component_by_key: dict[str, str] = {}
        self.taken_names: set[str] = set(RESERVED_COMPONENT_NAMES)
        self.style_modules: dict[str, tuple[str, str]] = {}
        self.style_names: set[str] = set()
        self.uses_shadow_host = False

    def warn(self, message: str) -> None:
        self.warnings[message] = self.warnings.get(message, 0) + 1

    # Repeated subtrees (icons, web components) become one shared component, so identity matters.
    def index(self, node: Node) -> str:
        if isinstance(node, str):
            return "t" + node
        digest = hashlib.sha1()
        digest.update(json.dumps([node.tag, node.namespace, list(node.attrs.items()), node.shadow is not None]).encode())
        for child in (node.shadow or []) + ["\0"] + node.children:
            if isinstance(child, Element):
                child.parent = node
            digest.update(hashlib.sha1(self.index(child).encode("utf-8", "replace")).digest())
        node.key = digest.hexdigest()
        self.counts[node.key] = self.counts.get(node.key, 0) + 1
        return node.key

    # -- values

    def asset(self, name: str) -> None:
        if name in self.asset_names:
            self.used_assets.add(name)
        else:
            self.warn(f"Referenced asset is missing from the snapshot: {name}")

    def track_assets(self, text: str) -> None:
        for match in ASSET_REF.finditer(text):
            self.asset(match.group(1))

    def url(self, value: str) -> str:
        value = value.strip()
        match = ASSET_REF.match(value)
        if match:
            self.asset(match.group(1))
            return f"/{value}"
        if len(value) > INLINE_DATA_URI_LIMIT and value[:5].lower() == "data:":
            return self.externalize(value)
        return value

    def externalize(self, value: str) -> str:
        match = re.match(r"data:image/(png|jpeg|gif|webp|avif|svg\+xml)([^,]*),", value, re.IGNORECASE)
        if not match:
            return value
        payload, _, fragment = value[match.end():].partition("#")
        try:
            data = unquote_to_bytes(payload)
            if ";base64" in match.group(2).lower():
                data = base64.b64decode(re.sub(rb"\s", b"", data), validate=True)
        except (binascii.Error, ValueError):
            return value
        extension = {"jpeg": "jpg", "svg+xml": "svg"}.get(match.group(1).lower(), match.group(1).lower())
        name = f"{hashlib.sha1(data).hexdigest()[:20]}.{extension}"
        self.extracted_assets[name] = data
        return f"/assets/{name}" + (f"#{fragment}" if fragment else "")

    def srcset(self, value: str) -> str:
        candidates = re.findall(r"\s*([^\s,]\S*[^\s,]|[^\s,])((?:\s+[^\s,]+)*)\s*(?:,|$)", value)
        return ", ".join(" ".join([self.url(url)] + rest.split()) for url, rest in candidates)

    def style_items(self, text: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        normal: list[tuple[str, str]] = []
        important: list[tuple[str, str]] = []
        for name, value, is_important in _style_declarations(text):
            self.track_assets(value)
            value = re.sub(
                r'url\("(data:[^"]+)"\)',
                lambda m: f'url("{self.externalize(m.group(1))}")' if len(m.group(1)) > INLINE_DATA_URI_LIMIT else m.group(0),
                value,
            )
            if is_important:
                important.append((name, value))
            else:
                normal.append((_style_key(name), value))
        return normal, important

    def clean_attrs(self, element: Element) -> dict[str, str]:
        """Attributes that are safe to emit, with asset URLs rewritten; names stay as in HTML."""
        cleaned: dict[str, str] = {}
        animates_url = element.namespace == "svg" and "href" in element.attrs.get("attributename", "").lower()
        for name, value in element.attrs.items():
            if name.startswith("on"):
                self.warn("Dropped inline event handler attributes.")
                continue
            if name in ("nonce", "integrity"):
                continue
            if not REACT_ATTR_NAME.fullmatch(name):
                self.warn(f"Dropped attributes whose names React cannot set (for example {name[:40]!r}).")
                continue
            if name in URL_ATTRS or (animates_url and name in ANIMATION_VALUE_ATTRS):
                # Browsers ignore control characters and whitespace while reading the scheme.
                compact = re.sub(r"[\x00-\x20\x7f-\x9f]+", "", value).lower()
                if re.search(r"(?:^|;)(?:javascript|vbscript|livescript):", compact):
                    self.warn("Replaced script URLs (javascript:) with inert links.")
                    if name in ("href", "xlink:href") and element.tag in ("a", "area"):
                        cleaned[name] = "#"  # keeps :link styling and the pointer cursor
                    continue
                value = self.url(value)
                if not value and not (element.tag == "a" and name == "href"):
                    continue
            elif name in ("srcset", "imagesrcset"):
                value = self.srcset(value)
            cleaned[name] = value
        if element.tag == "iframe" and "srcdoc" in cleaned:
            # srcdoc runs same-origin with the exported app; captured scripts must not, whatever sandbox it had.
            cleaned["sandbox"] = ""
        return cleaned

    def props(self, element: Element) -> tuple[list[str], set[str]]:
        attrs = self.clean_attrs(element)
        custom = element.is_custom
        out: list[str] = []
        raw: list[tuple[str, str]] = []
        important: list[tuple[str, str]] = []
        uses: set[str] = set()
        input_type = attrs.get("type", "text").strip().lower() if element.tag == "input" else ""
        if element.namespace == "html" and element.tag == "select":
            selected = [
                (option.attrs["value"] if "value" in option.attrs else " ".join(_plain_text(option).split()))
                for option in self.options(element) if "selected" in option.attrs
            ]
            if selected and "multiple" in attrs:
                out.append(f"defaultValue={{[{', '.join(_js_string(value) for value in selected)}]}}")
            elif selected:
                out.append(_jsx_attr("defaultValue", selected[-1]))
        if element.namespace == "html" and element.tag == "textarea" and element.children:
            out.append(_jsx_attr("defaultValue", _plain_text(element)))
        for name, value in attrs.items():
            if name == "style":
                normal, important = self.style_items(value)
                if normal:
                    out.append(f"style={{{_js_object(normal)}}}")
                continue
            if name in REACT_RESERVED:
                raw.append((name, value))
                continue
            if custom and name in CUSTOM_ELEMENT_PROPERTY_CLASH:
                if name in ("hidden", "inert", "autofocus") and value == "":
                    out.append(name)
                else:
                    raw.append((name, value))
                continue
            if element.namespace == "html" and not custom:
                if name == "value" and element.tag == "input" and input_type not in READ_ONLY_VALUE_TYPES:
                    out.append(_jsx_attr("defaultValue", value))
                    continue
                if name == "value" and element.tag in ("select", "textarea"):
                    continue
                if name == "checked" and element.tag == "input":
                    out.append("defaultChecked")
                    continue
                if name == "selected" and element.tag == "option":
                    continue
            if not custom and (name in BOOLEAN_ATTRS or (name in ("download", "capture") and value == "")):
                out.append(PROP_NAMES.get(name, name))
                continue
            # React leaves custom-element attributes alone apart from className.
            prop = "className" if name == "class" else name if custom else PROP_NAMES.get(name, name)
            if JSX_ATTR_NAME.fullmatch(prop):
                out.append(_jsx_attr(prop, value))
            else:
                out.append(f"{{...{{ {_js_string(prop)}: {_js_string(value)} }}}}")
        if "contenteditable" in attrs and element.children and not custom:
            out.append("suppressContentEditableWarning")
        if raw or important:
            uses.add("domRef")
            parts = []
            if important:
                parts.append(f"importantStyle: {_js_object(important)}")
            if raw:
                parts.append(f"attributes: {_js_object(raw)}")
            out.append(f"ref={{domRef({{ {', '.join(parts)} }})}}")
        return out, uses

    def options(self, select: Element) -> list[Element]:
        found: list[Element] = []
        for child in select.children:
            if isinstance(child, Element):
                found.extend([child] if child.tag == "option" else self.options(child))
        return found

    # -- nodes

    def preserves(self, element: Element) -> bool:
        return element.tag in PRE_TAGS or self.whitespace.matches(element)

    def is_block(self, node: Node) -> bool:
        return isinstance(node, Element) and node.tag in BLOCK_TAGS and not self.inline.matches(node)

    def visible_children(self, element: Element) -> list[Node]:
        """Children without the whitespace that cannot render, which would print as `{" "}` noise."""
        children = element.children
        # A host's whitespace is slotted, where it suppresses the slot's fallback content.
        if element.shadow is not None or not (self.is_block(element) or element.tag == "button"):
            return children
        if all(self.is_block(child) if isinstance(child, Element) else not child.strip() for child in children):
            return [child for child in children if isinstance(child, Element)]
        if self.edge_content.matches(element):
            return children  # generated content sits next to the edge and would lose its space
        trimmed = list(children)
        if isinstance(trimmed[0], str):
            trimmed[0] = trimmed[0].lstrip(" \t\n\f")
        if isinstance(trimmed[-1], str):
            trimmed[-1] = trimmed[-1].rstrip(" \t\n\f")
        return trimmed

    def text(self, value: str, preserve: bool) -> _Rendered | None:
        if not preserve:
            value = re.sub(r"[ \t\n\f]+", " ", value)
        if not value:
            return None
        if re.search(r"[\t\n\f]", value):
            # react-dom only protects a leading newline in server-rendered <pre> when it is in one string.
            pieces = [value] if value.startswith("\n") else re.findall(r"[^\n]*\n|[^\n]+", value)
            lines = [f"{{{_js_string(piece)}}}" for piece in pieces]
            return _Rendered(lines, set(), text=value, inline=lines[0] if len(lines) == 1 else None)
        core = value.strip(" ")
        lead, tail = value[:len(value) - len(value.lstrip(" "))], value[len(value.rstrip(" ")):]
        if not core:
            return _Rendered([f"{{{_js_string(value)}}}"], set(), text=value, inline=value)
        escaped = _jsx_text(core)
        # A single newline inside JSX text collapses to one space, so wrapping is lossless.
        lines = [escaped] if "  " in escaped else textwrap.wrap(
            escaped, LINE_WIDTH, break_long_words=False, break_on_hyphens=False) or [escaped]
        if lead:
            lines[0:0] = [f"{{{_js_string(lead)}}}"]
        if tail:
            lines[-1] += f"{{{_js_string(tail)}}}"
        return _Rendered(lines, set(), text=value, inline=f"{lead}{escaped}{tail}")

    def nodes(self, nodes: list[Node], parent_tag: str, preserve: bool, parent_count: int, shadow: bool) -> list[_Rendered]:
        out: list[_Rendered] = []
        for node in nodes:
            if isinstance(node, str):
                if parent_tag in NO_WHITESPACE_TAGS and not node.strip():
                    continue
                rendered = self.text(node, preserve)
            else:
                rendered = self.element(node, preserve, parent_count, shadow)
            if rendered is not None:
                out.append(rendered)
        return out

    def shadow_style(self, element: Element, host: str) -> _Rendered:
        css = _rewrite_css_urls(_plain_text(element))
        self.track_assets(css)
        if css not in self.style_modules:
            words = _words(host) or ["Shadow"]
            base = words[0][:1].lower() + words[0][1:] + "".join(words[1:]) + "Styles"
            name, number = base, 2
            while name.lower() in self.style_names:
                name, number = f"{base}{number}", number + 1
            self.style_names.add(name.lower())
            self.style_modules[css] = (name, css)
        name = self.style_modules[css][0]
        media = f" {_jsx_attr('media', element.attrs['media'])}" if element.attrs.get("media") else ""
        line = f"<style{media}>{{{name}}}</style>"
        return _Rendered([line], {f"style:{name}"}, node=element, inline=line)

    def element(self, element: Element, preserve: bool, parent_count: int, shadow: bool, host: str = "") -> _Rendered | None:
        tag = element.tag
        html_ns = element.namespace == "html"
        if tag in DROPPED_TAGS:
            return None
        if tag == "style":
            # Page styles moved to the stylesheet; the empty tag keeps :nth-child and friends stable.
            return _Rendered(["<style />"], set(), node=element, inline="<style />")
        if html_ns and tag in ("meta", "link", "title") and "itemprop" not in element.attrs:
            if not (shadow and tag == "link" and "stylesheet" in element.attrs.get("rel", "").lower()):
                return None
        if html_ns and tag == "template":
            return _Rendered(["<template />"], set(), node=element, inline="<template />")
        if not DOM_TAG_NAME.fullmatch(tag):
            self.warn("Replaced elements with invalid tag names by <span>.")
            tag = "span"

        count = self.counts.get(element.key, 1)
        preserve = preserve or self.preserves(element)
        props, uses = self.props(element)
        prop_blocks: list[list[str]] = [[prop] for prop in props]
        needs_host = element.shadow is not None or not JSX_TAG_NAME.fullmatch(tag) or tag == "this"
        jsx_tag = tag
        if needs_host:
            self.uses_shadow_host = True
            uses.add("ShadowHost")
            jsx_tag = "ShadowHost"
            prop_blocks.insert(0, [_jsx_attr("as", tag)])

        if html_ns and tag in STRING_CHILD_TAGS or (tag == "title" and element.namespace == "svg"):
            text = _plain_text(element)
            text = text if preserve else re.sub(r"[ \t\n\f]+", " ", text).strip() if tag == "option" else text
            child = self.text(text, preserve=True) if text else None
            children = [_Rendered([f"{{{_js_string(text)}}}"], set(), text=text, inline=child.inline)] if child else []
            shadow_nodes: list[_Rendered] | None = None
        elif html_ns and (tag in VOID_TAGS or tag in ("textarea", "iframe")):
            children, shadow_nodes = [], None
        else:
            shadow_nodes = None
            slotted_preserve = preserve
            if element.shadow is not None:
                shadow_nodes = []
                for node in element.shadow:
                    if isinstance(node, Element) and node.tag == "style":
                        shadow_nodes.append(self.shadow_style(node, tag))
                    else:
                        shadow_nodes.extend(self.nodes([node], "", preserve, count, True))
                # Slotted children inherit from the shadow tree they are projected into.
                slotted_preserve = preserve or any(self.preserves_inside(node) for node in element.shadow)
            children = self.shadow_aware_children(element, slotted_preserve, count, shadow, tag)

        rendered = self.assemble(element, jsx_tag, prop_blocks, shadow_nodes, children, uses)
        while len(rendered.lines) > MAX_COMPONENT_LINES:
            groups = [children] + ([shadow_nodes] if shadow_nodes else [])
            best: tuple[int, list[_Rendered], int] | None = None
            for group in groups:
                for index, child in enumerate(group):
                    size = len(child.lines)
                    if child.node is not None and size >= MIN_SPLIT_LINES and (best is None or size > best[0]):
                        best = (size, group, index)
            if best is None:
                break
            _, group, index = best
            group[index] = self.extract(group[index])
            rendered = self.assemble(element, jsx_tag, prop_blocks, shadow_nodes, children, uses)

        landmark = tag if tag in LANDMARK_MIN_LINES else LANDMARK_ROLES.get(element.attrs.get("role", ""), "")
        size = len(rendered.lines)
        if html_ns and landmark and size >= LANDMARK_MIN_LINES[landmark]:
            return self.extract(rendered)
        if count > 1 and count > parent_count and size >= MIN_REPEAT_LINES:
            return self.extract(rendered)
        if element.shadow is not None and size >= MIN_SPLIT_LINES * 2:
            return self.extract(rendered)
        return rendered

    def shadow_aware_children(self, element: Element, preserve: bool, count: int, shadow: bool, tag: str) -> list[_Rendered]:
        nodes = element.children if preserve else self.visible_children(element)
        if not shadow:
            return self.nodes(nodes, tag, preserve, count, False)
        out: list[_Rendered] = []
        for node in nodes:
            if isinstance(node, Element) and node.tag == "style":
                out.append(self.shadow_style(node, tag))
            else:
                out.extend(self.nodes([node], tag, preserve, count, True))
        return out

    def preserves_inside(self, node: Node) -> bool:
        if isinstance(node, str):
            return False
        return self.preserves(node) or any(self.preserves_inside(child) for child in node.children)

    def assemble(self, element: Element, tag: str, props: list[list[str]], shadow: list[_Rendered] | None,
                 children: list[_Rendered], own_uses: set[str]) -> _Rendered:
        uses = set(own_uses)
        for child in children + (shadow or []):
            uses |= child.uses
        blocks = list(props)
        if shadow is not None:
            blocks.append(["shadow={", "  <>"] + _indent(_indent(self.join(shadow))) + ["  </>", "}"] if shadow else ["shadow={<></>}"])
        close = "" if children else " /"
        flat = f"<{tag}{''.join(f' {block[0]}' for block in blocks)}{close}>"
        if all(len(block) == 1 for block in blocks) and len(flat) <= LINE_WIDTH:
            opening = [flat]
        else:
            opening = [f"<{tag}"] + _indent([line for block in blocks for line in block]) + ["/>" if not children else ">"]
        if not children:
            return _Rendered(opening, uses, node=element, inline=opening[0] if len(opening) == 1 else None)
        if len(opening) == 1 and all(child.inline is not None for child in children):
            inline = opening[0] + "".join(child.inline or "" for child in children) + f"</{tag}>"
            if len(inline) <= LINE_WIDTH:
                return _Rendered([inline], uses, node=element, inline=inline)
        return _Rendered(opening + _indent(self.join(children)) + [f"</{tag}>"], uses, node=element)

    @staticmethod
    def join(children: list[_Rendered]) -> list[str]:
        lines: list[str] = []
        for child in children:
            first = child.lines[0]
            # Explicit spaces hug the line they follow, as Prettier prints them.
            if child.text is not None and lines and re.fullmatch(r'\{" +"\}', first):
                lines[-1] += first
                lines.extend(child.lines[1:])
            else:
                lines.extend(child.lines)
        return lines

    # -- components

    def extract(self, rendered: _Rendered) -> _Rendered:
        element = rendered.node
        assert element is not None
        # Keyed by output, not by node: the same subtree can print differently in a <pre>.
        key = "\n".join(rendered.lines)
        name = self.component_by_key.get(key)
        if name is None:
            name = self.component_name(element)
            self.component_by_key[key] = name
            self.components[name] = {"tag": element.tag, "lines": rendered.lines, "uses": rendered.uses}
        reference = f"<{name} />"
        return _Rendered([reference], {f"component:{name}"}, node=element, inline=None)

    def component_name(self, element: Element) -> str:
        tag = element.tag
        kind = (tag if tag in LANDMARK_MIN_LINES else LANDMARK_ROLES.get(element.attrs.get("role", ""), "")).capitalize()
        first_class = next((" ".join(words) for words in map(_words, element.attrs.get("class", "").split()) if words), "")
        sources = [element.attrs.get("id", ""), element.attrs.get("aria-label", "")]
        if element.is_custom:
            sources.insert(0, tag)
        sources += [_find_heading(element), first_class] if kind else [first_class, _find_heading(element)]
        if kind in ("Header", "Main", "Footer"):
            sources = sources[:2] + sources[3:]  # their first heading describes one section, not the landmark
        words = next((words for words in map(_words, sources) if words), [])
        if element.namespace == "svg" and "Icon" not in words:
            words = words + ["Icon"]
        if kind and kind.lower() not in "".join(words).lower():
            words = words + [kind]
        if not words:
            words = _words(tag) + ["Block"]
        base = "".join(words)[:48]
        if base.lower() in RESERVED_COMPONENT_NAMES:
            base += "Block"
        name, number = base, 2
        while name.lower() in self.taken_names:
            name, number = f"{base}{number}", number + 1
        self.taken_names.add(name.lower())
        return name


# --- Project files ----------------------------------------------------------------------------

USE_CLIENT = '"use client";\n\n'

SHADOW_HOST_SOURCE = '''import { useCallback, useState } from "react";
import { createPortal } from "react-dom";

// Renders `shadow` into an open shadow root on the host element; `children` stay in the light DOM
// and are projected through <slot>.
export default function ShadowHost({ as: Tag, shadow, ref, children, ...props }) {
  const [root, setRoot] = useState(null);
  const attach = useCallback((element) => {
    if (element && shadow !== undefined) {
      setRoot(element.shadowRoot ?? element.attachShadow({ mode: "open" }));
    }
    if (typeof ref === "function") ref(element);
    // The host element never changes, so the first ref is the only one that matters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <Tag {...props} ref={attach}>
      {root && createPortal(shadow, root)}
      {children}
    </Tag>
  );
}
'''

DOM_REF_SOURCE = '''// React style objects cannot carry `!important`, and a few attribute names collide with React props or
// DOM properties. This ref callback applies them directly to the element.
export function domRef({ importantStyle = {}, attributes = {} }) {
  return (element) => {
    if (!element) return;
    for (const [name, value] of Object.entries(importantStyle)) {
      element.style.setProperty(name, value, "important");
    }
    for (const [name, value] of Object.entries(attributes)) {
      element.setAttribute(name, value);
    }
  };
}
'''


def _custom_elements_source(names: list[str], framework: str) -> str:
    directive = USE_CLIENT if framework == "next" else ""
    listed = "\n".join(f"  {_js_string(name)}," for name in names)
    component = "\n// Rendered once so the module is part of the client bundle.\nexport default function CustomElements() {\n  return null;\n}\n"
    return (
        f"{directive}// Empty definitions keep :defined / :not(:defined) styling as captured.\n"
        f"const names = [\n{listed}\n];\n\n"
        'if (typeof window !== "undefined") {\n'
        "  for (const name of names) {\n"
        "    if (!customElements.get(name)) {\n"
        "      customElements.define(name, class extends HTMLElement {});\n"
        "    }\n  }\n}\n" + (component if framework == "next" else "")
    )


def _module_source(name: str, lines: list[str], uses: set[str], base: str, client: str, force_wrap: bool = False,
                   extra_imports: list[str] | None = None) -> str:
    imports = list(extra_imports or [])
    if "ShadowHost" in uses:
        imports.append(f'import ShadowHost from "{base}/lib/ShadowHost.jsx";')
    if "domRef" in uses:
        imports.append(f'import {{ domRef }} from "{base}/lib/domRef.js";')
    component_base = f"{base}/components" if base == "." or force_wrap else "."
    for use in sorted(item for item in uses if item.startswith("component:")):
        component = use.partition(":")[2]
        imports.append(f'import {component} from "{component_base}/{component}.jsx";')
    for use in sorted(item for item in uses if item.startswith("style:")):
        style = use.partition(":")[2]
        imports.append(f'import {style} from "{base}/styles/shadow/{style}.js";')
    # Ref callbacks cannot cross the server/client boundary in Next.js.
    directive = client if "domRef" in uses else ""
    if force_wrap:
        lines = ["<>"] + _indent(lines) + ["</>"]
    body = "\n".join(_indent(_indent(lines)))
    header = "\n".join(imports) + "\n\n" if imports else ""
    return f"{directive}{header}export default function {name}() {{\n  return (\n{body}\n  );\n}}\n"


def _html_attrs(attrs: dict[str, str]) -> str:
    # Vite substitutes %ENV% names in index.html, so percent signs are written as references.
    return "".join(
        f' {name}="{html.escape(value, quote=True).replace("%", "&#37;")}"' if value else f" {name}"
        for name, value in attrs.items()
    )


def _find(element: Element, tag: str) -> Element | None:
    return next((child for child in element.children if isinstance(child, Element) and child.tag == tag), None)


def _collect_styles(element: Element, sheets: list[Element], links: list[Element]) -> None:
    for child in element.children:
        if not isinstance(child, Element) or child.tag == "template":
            continue
        if child.tag == "style":
            sheets.append(child)
        elif child.tag == "link" and "stylesheet" in child.attrs.get("rel", "").lower():
            links.append(child)
        else:
            _collect_styles(child, sheets, links)


def _all_css(element: Element) -> list[str]:
    found = [_plain_text(element)] if element.tag == "style" else []
    for child in element.children + (element.shadow or []):
        if isinstance(child, Element):
            found.extend(_all_css(child))
    return found


def _defined_names(body: Element) -> list[str]:
    for child in body.children:
        if isinstance(child, Element) and child.tag == "script" and "data-web-embedding-define" in child.attrs:
            match = re.search(r"for \(const n of (\[.*?\])\)", _plain_text(child))
            try:
                names = json.loads(match.group(1)) if match else []
            except ValueError:
                names = []
            return [
                name for name in names
                if isinstance(name, str) and CUSTOM_ELEMENT_NAME.fullmatch(name) and name not in RESERVED_CUSTOM_NAMES
            ]
    return []


def _viewport_source(content: str) -> str:
    keys = {
        "width": "width", "height": "height", "initial-scale": "initialScale", "minimum-scale": "minimumScale",
        "maximum-scale": "maximumScale", "user-scalable": "userScalable", "viewport-fit": "viewportFit",
        "interactive-widget": "interactiveWidget",
    }
    pairs = []
    for part in re.split(r"[,;]", content):
        name, _, value = part.partition("=")
        key, value = keys.get(name.strip().lower()), value.strip()
        if not key or not value:
            continue
        if key == "userScalable":
            pairs.append(f"{key}: {'false' if value.lower() in ('no', '0', 'false') else 'true'}")
        elif re.fullmatch(r"\d+(?:\.\d+)?", value):
            pairs.append(f"{key}: {float(value):g}")
        elif re.fullmatch(r"[a-z-]+", value):
            pairs.append(f"{key}: {_js_string(value)}")
    return f"export const viewport = {{ {', '.join(pairs)} }};\n" if pairs else ""


def _head_entries(head: Element | None, exporter: _Exporter) -> tuple[str, list[dict[str, Any]]]:
    title = ""
    entries: list[dict[str, Any]] = []
    for child in head.children if head else []:
        if not isinstance(child, Element):
            continue
        attrs = child.attrs
        if child.tag == "title":
            title = " ".join(_plain_text(child).split())
        elif child.tag == "meta":
            if "charset" in attrs or "http-equiv" in attrs or attrs.get("name") == "web-embedding-snapshot":
                continue
            entries.append({"tag": "meta", "attrs": exporter.clean_attrs(child)})
        elif child.tag == "link" and re.search(r"(?:^|[\s-])icon\b", attrs.get("rel", "").lower()):
            entries.append({"tag": "link", "attrs": exporter.clean_attrs(child)})
    return title, entries


def export_react_components(
    snapshot_dir: str | Path,
    output_dir: str | Path,
    *,
    framework: str = "vite",
) -> dict[str, Any]:
    """Convert `<snapshot_dir>/index.html` into a React project in `output_dir` (must be empty)."""
    # Rendering recurses a few frames per DOM level, and real pages nest hundreds deep.
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, MAX_DEPTH * 8))
    try:
        return _export(snapshot_dir, output_dir, framework)
    finally:
        sys.setrecursionlimit(limit)


def _export(snapshot_dir: str | Path, output_dir: str | Path, framework: str) -> dict[str, Any]:
    snapshot = Path(snapshot_dir)
    root = Path(output_dir)
    failure = {"available": False, "root": str(root), "entrypoint": None, "components": [], "files": [], "warnings": []}
    if framework not in ("vite", "next"):
        return {**failure, "reason": f"Unsupported framework: {framework!r} (use 'vite' or 'next')."}
    index_path = snapshot / "index.html"
    if not index_path.is_file():
        return {**failure, "reason": f"No snapshot found at {index_path}."}
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        # The exported project is meant to be edited, so never overwrite one.
        return {**failure, "reason": f"Output directory is not empty: {root}"}

    builder = _TreeBuilder()
    document = builder.feed(index_path.read_text(encoding="utf-8", errors="replace"))
    _lift_shadow_roots(document)
    html_element = _find(document, "html") or document
    head = _find(html_element, "head")
    body = _find(html_element, "body")
    if body is None:
        body = Element("body", {})
        body.children = [child for child in html_element.children if child is not head]

    assets_dir = snapshot / "assets"
    asset_names = {
        path.name for path in (assets_dir.iterdir() if assets_dir.is_dir() else [])
        if ASSET_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink()
    }
    exporter = _Exporter(_all_css(html_element), asset_names)
    if builder.nested_anchors:
        exporter.warn("Nested <a> elements were kept; React reports a hydration mismatch for them when server-rendered.")

    # Styles
    sheets: list[Element] = []
    links: list[Element] = []
    _collect_styles(html_element, sheets, links)
    css_parts: list[str] = []
    malformed = "Dropped malformed CSS statements that browsers ignore and bundlers reject."
    remote_styles = [
        (link.attrs["href"], link.attrs.get("media", "")) for link in links
        if re.match(r"https?://", link.attrs.get("href", ""))
    ]
    for sheet in sheets:
        css, imports, dropped = _sanitize_sheet(_plain_text(sheet))
        media = sheet.attrs.get("media", "").strip()
        if dropped:
            exporter.warnings[malformed] = exporter.warnings.get(malformed, 0) + dropped
        for url, condition in imports:
            if re.search(r"\b(?:layer|supports)\b", condition):
                exporter.warn(f"Dropped a conditional CSS @import: {url}")
            else:
                remote_styles.append((url, " and ".join(filter(None, [media, condition]))))
        if not css:
            continue
        exporter.track_assets(css)
        if media and media.lower() != "all":
            if re.search(r"[{};]|/\*", media):
                exporter.warn("Dropped a stylesheet with an invalid media attribute.")
                continue
            css = f"@media {media} {{\n{css}\n}}"
        source = re.sub(r"[^\w:/.?=&%~+,@-]", "", sheet.attrs.get("data-web-embedding-href", "")).replace("*/", "")
        css_parts.append((f"/* {source} */\n" if source else "") + css)
    if remote_styles:
        exporter.warn("Some stylesheets could not be inlined at capture time and are linked from the original site; "
                      "their order relative to styles.css may differ.")

    # Body
    trailing = [
        child for child in body.children
        if isinstance(child, Element) and (child.tag == "script" or "data-web-embedding-runtime-geometry" in child.attrs and child.tag == "style")
    ]
    body.children = [child for child in body.children if not any(child is item for item in trailing)]
    defined_script = Element("body", {})
    defined_script.children = list(trailing)
    names = _defined_names(defined_script)
    body.parent = html_element
    exporter.index(body)
    body_preserve = exporter.preserves(body) or exporter.preserves(html_element)
    body_nodes = body.children if body_preserve else exporter.visible_children(body)
    content = exporter.nodes(body_nodes, "body", body_preserve, 1, False)
    while sum(len(item.lines) for item in content) > MAX_COMPONENT_LINES:
        candidates = [
            (len(item.lines), -index) for index, item in enumerate(content)
            if item.node is not None and len(item.lines) >= MIN_SPLIT_LINES
        ]
        if not candidates:
            break
        index = -max(candidates)[1]
        content[index] = exporter.extract(content[index])
    page_lines = exporter.join(content)
    page_uses: set[str] = set()
    for item in content:
        page_uses |= item.uses

    title, head_entries = _head_entries(head, exporter)
    html_attrs = exporter.clean_attrs(html_element) if html_element is not document else {}
    body_attrs = exporter.clean_attrs(body)
    for attrs in (html_attrs, body_attrs):
        if attrs.get("style"):
            attrs["style"] = _rewrite_css_urls(attrs["style"])
            exporter.track_assets(attrs["style"])

    files: dict[str, str] = {}
    source_root = "src"
    client = USE_CLIENT if framework == "next" else ""
    if framework == "vite":
        custom_import = ['import "./lib/customElements.js";'] if names else []
        files["src/main.jsx"] = "\n".join([
            'import { createRoot } from "react-dom/client";', *custom_import,
            'import "./styles.css";', 'import App from "./App.jsx";', "",
            "// Rendered straight into <body>: a wrapper element would break `body > ...` selectors and layout.",
            "createRoot(document.body).render(<App />);", "",
        ])
        files["src/App.jsx"] = _module_source("App", page_lines, page_uses, ".", client, force_wrap=True)
        files["src/styles.css"] = "\n\n".join(css_parts) + "\n"
        files["index.html"] = _vite_index(title, head_entries, remote_styles, html_attrs, body_attrs)
        files["vite.config.js"] = (
            'import { defineConfig } from "vite";\n\nexport default defineConfig({\n'
            '  oxc: { jsx: { runtime: "automatic" } },\n'
            "  // Captured CSS relies on browser error recovery and prefixes; minifiers rewrite both.\n"
            "  build: { cssMinify: false },\n});\n"
        )
        scripts = {"dev": "vite", "build": "vite build", "preview": "vite preview"}
        dependencies = {"react": REACT_VERSION, "react-dom": REACT_VERSION}
        extra = {"devDependencies": {"vite": VITE_VERSION}}
        entrypoint = "src/App.jsx"
    else:
        app = "src/app"
        if names:
            page_uses = set(page_uses)
            page_lines = ["<CustomElements />"] + page_lines
        page_extra = ['import CustomElements from "../lib/customElements.js";'] if names else []
        files[f"{app}/page.jsx"] = _module_source("Page", page_lines, page_uses, "..", client, force_wrap=True, extra_imports=page_extra)
        layout, important_css = _next_layout(title, head_entries, remote_styles, html_attrs, body_attrs, exporter)
        files[f"{app}/layout.jsx"] = layout
        # Not imported: Turbopack's CSS parser fails the build on selectors and hacks browsers skip
        # (`*zoom`, `>>>`, `:::x`) and rewrites light-dark(), which breaks inside shadow roots.
        files["public/styles.css"] = "\n\n".join(css_parts + important_css) + "\n"
        files["next.config.mjs"] = (
            'import { dirname } from "node:path";\nimport { fileURLToPath } from "node:url";\n\n'
            "export default {\n  turbopack: { root: dirname(fileURLToPath(import.meta.url)) },\n};\n"
        )
        scripts = {"dev": "next dev", "build": "next build", "start": "next start"}
        dependencies = {"next": NEXT_VERSION, "react": REACT_VERSION, "react-dom": REACT_VERSION}
        extra = {}
        entrypoint = f"{app}/page.jsx"
    files["package.json"] = json.dumps(
        {"name": "exported-page", "private": True, "version": "0.0.0", "type": "module", "scripts": scripts,
         "dependencies": dependencies, **extra}, indent=2) + "\n"
    files[".gitignore"] = "node_modules\ndist\n.next\n"
    if names:
        files[f"{source_root}/lib/customElements.js"] = _custom_elements_source(names, framework)
    if exporter.uses_shadow_host:
        files[f"{source_root}/lib/ShadowHost.jsx"] = client + SHADOW_HOST_SOURCE

    components: list[dict[str, Any]] = []
    uses_dom_ref = "domRef" in page_uses
    for name, component in exporter.components.items():
        source = _module_source(name, component["lines"], component["uses"], "..", client)
        path = f"{source_root}/components/{name}.jsx"
        files[path] = source
        uses_dom_ref = uses_dom_ref or "domRef" in component["uses"]
        components.append({"name": name, "tag": component["tag"], "lines": source.count("\n"), "path": path})
    if uses_dom_ref:
        files[f"{source_root}/lib/domRef.js"] = DOM_REF_SOURCE
    for name, css in exporter.style_modules.values():
        files[f"{source_root}/styles/shadow/{name}.js"] = f"export default {_js_template(css)};\n"

    root.mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    public = root / "public" / "assets"
    written_assets = sorted(exporter.used_assets | set(exporter.extracted_assets))
    if written_assets:
        public.mkdir(parents=True, exist_ok=True)
    for name in sorted(exporter.used_assets):
        shutil.copyfile(assets_dir / name, public / name)
    for name, data in exporter.extracted_assets.items():
        (public / name).write_bytes(data)

    return {
        "available": True,
        "root": str(root),
        "entrypoint": str(root / entrypoint),
        "framework": framework,
        "components": components,
        "files": sorted(files) + [f"public/assets/{name}" for name in written_assets],
        "warnings": [f"{message} (x{count})" if count > 1 else message for message, count in exporter.warnings.items()],
    }


def _vite_index(title: str, entries: list[dict[str, Any]], remote: list[tuple[str, str]], html_attrs: dict[str, str],
                body_attrs: dict[str, str]) -> str:
    lines = ["<!DOCTYPE html>", f"<html{_html_attrs(html_attrs)}>", "  <head>", '    <meta charset="utf-8">']
    lines.append(f"    <title>{html.escape(title).replace('%', '&#37;')}</title>")
    lines += [f"    <{entry['tag']}{_html_attrs(entry['attrs'])}>" for entry in entries]
    for url, media in remote:
        lines.append(f"    <link{_html_attrs({'rel': 'stylesheet', 'href': url, **({'media': media} if media else {})})}>")
    lines += [
        '    <script type="module" src="/src/main.jsx"></script>', "  </head>",
        f"  <body{_html_attrs(body_attrs)}></body>", "</html>", "",
    ]
    return "\n".join(lines)


def _next_layout(title: str, entries: list[dict[str, Any]], remote: list[tuple[str, str]], html_attrs: dict[str, str],
                 body_attrs: dict[str, str], exporter: _Exporter) -> tuple[str, list[str]]:
    important_css: list[str] = []

    def opening(tag: str, attrs: dict[str, str]) -> str:
        element = Element(tag, {name: value for name, value in attrs.items() if name not in REACT_RESERVED})
        if element.attrs.get("style"):
            normal, important = exporter.style_items(element.attrs["style"])
            if important:
                # The layout is a server component, so inline !important becomes a rule nothing outranks.
                rules = " ".join(f"{name}: {value} !important;" for name, value in important)
                css, _, _ = _sanitize_sheet(f"{tag}:not(#_):not(#_):not(#_) {{ {rules} }}")
                important_css.append(css)
                element.attrs["style"] = ""
        props, _ = exporter.props(element)
        if attrs.get("style") and not element.attrs["style"] and normal:
            props.append(f"style={{{_js_object(normal)}}}")
        return f"<{tag}{''.join(f' {prop}' for prop in props)}>"

    viewport = next((entry["attrs"].get("content", "") for entry in entries if entry["attrs"].get("name", "").lower() == "viewport"), "")
    description = next((entry["attrs"].get("content", "") for entry in entries if entry["attrs"].get("name") == "description"), "")
    metadata = [("title", title)] + ([("description", description)] if description else [])
    head_lines = []
    for entry in entries:
        if entry["attrs"].get("name", "").lower() in ("viewport", "description"):
            continue
        props, _ = exporter.props(Element(entry["tag"], entry["attrs"]))
        head_lines.append(f"<{entry['tag']}{''.join(f' {prop}' for prop in props)} />")
    for url, media in remote:
        head_lines.append(f"<link rel=\"stylesheet\" {_jsx_attr('href', url)}{' ' + _jsx_attr('media', media) if media else ''} />")
    head_lines.append('<link rel="stylesheet" href="/styles.css" />')
    body_lines = [opening("body", body_attrs) + "{children}</body>"]
    inner = ["<head>"] + _indent(head_lines) + ["</head>"] + body_lines
    markup = [opening("html", html_attrs)] + _indent(inner) + ["</html>"]
    source = (
        f"export const metadata = {_js_object(metadata)};\n{_viewport_source(viewport)}\n"
        "export default function RootLayout({ children }) {\n  return (\n" + "\n".join(_indent(_indent(markup))) + "\n  );\n}\n"
    )
    return source, important_css
