"""Merge script-driven layout from tablet/mobile captures into the desktop snapshot.

A snapshot has no page scripts, so layout those scripts compute per viewport (masonry, sliders,
hidden buttons) is only right at the captured width. Each breakpoint capture records the inline
styles its scripts wrote; this module replays them as CSS scoped to that breakpoint.
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


KEY_ATTRIBUTE_RE = re.compile(r' data-web-embedding-key="(\d+)"')
GEOMETRY_PROPERTY_RE = re.compile(r"^(?:position|top|right|bottom|left|inset.*|(?:min-|max-)?(?:width|height))$")
# Page scripts choose these strings, and they end up inside a <style> element.
PROPERTY_NAME_RE = re.compile(r"^-{0,2}[A-Za-z_][\w-]*$")
UNSAFE_VALUE_RE = re.compile(r"[{}<>;\\\r\n\f]|/\*|url\(", re.I)
VISIBILITY_PROPERTIES = ("display", "visibility", "opacity")
# Below this share of matched elements the variant is a different page, not another layout.
MIN_MATCHED_RATIO = 0.6


def _variant_ranges(widths: list[int], primary_width: int) -> dict[int, tuple[int, int]]:
    """Pixel layout is exact only at the captured width, so each variant covers a band around it."""
    ordered = sorted(width for width in set(widths) if width < primary_width)
    ranges: dict[int, tuple[int, int]] = {}
    for index, width in enumerate(ordered):
        lower = 0 if index == 0 else int(width * 0.85)
        limit = int(ordered[index + 1] * 0.85) if index + 1 < len(ordered) else primary_width
        ranges[width] = (lower, min(int(width * 1.3), limit - 1))
    return ranges


def _safe_declaration(name: str, value: str) -> bool:
    if not PROPERTY_NAME_RE.match(name) or not value or UNSAFE_VALUE_RE.search(value):
        return False
    unquoted = re.sub(r"\"[^\"]*\"|'[^']*'", "", value)
    return not re.search(r"[\"']", unquoted) and unquoted.count("(") == unquoted.count(")")


# --- matching ---------------------------------------------------------------------------------------


def _children(elements: list[dict[str, Any]]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for index, element in enumerate(elements):
        if element["parent"] is not None:
            children.setdefault(element["parent"], []).append(index)
    return children


def _pair_leftovers(
    left: list[int], right: list[int], primary: list[dict[str, Any]], variant: list[dict[str, Any]]
) -> list[tuple[int, int]]:
    """Pair elements whose class or text changed: by identity first, then by tag when the counts agree."""
    pairs: list[tuple[int, int]] = []
    left, right = list(left), list(right)
    for fields in (("tag", "id"), ("tag", "text"), ("tag", "className")):
        def signature(element: dict[str, Any]) -> tuple[str, ...] | None:
            return tuple(element[field] for field in fields) if element[fields[1]] else None

        for index in list(left):
            wanted = signature(primary[index])
            if wanted is None or sum(signature(primary[other]) == wanted for other in left) != 1:
                continue
            twins = [other for other in right if signature(variant[other]) == wanted]
            if len(twins) == 1:
                pairs.append((index, twins[0]))
                left.remove(index)
                right.remove(twins[0])
    if [primary[index]["tag"] for index in left] == [variant[index]["tag"] for index in right]:
        # A different id means a different element, however similar the position.
        pairs.extend(
            (first, second) for first, second in zip(left, right)
            if not (primary[first]["id"] and variant[second]["id"] and primary[first]["id"] != variant[second]["id"])
        )
    return pairs


def match_elements(
    primary: list[dict[str, Any]], variant: list[dict[str, Any]]
) -> tuple[dict[int, int], set[int], int, int]:
    """Return (matches, elements surely absent from the variant, unclear count, variant-only count)."""
    matches: dict[int, int] = {}
    absent: set[int] = set()
    unclear = added = 0
    if not primary or not variant:
        return matches, absent, len(primary), len(variant)
    primary_children, variant_children = _children(primary), _children(variant)

    def exact(element: dict[str, Any]) -> tuple[str, str, str, str]:
        return element["tag"], element["id"], element["className"], element["text"]

    stack = [(0, 0)]
    while stack:
        first, second = stack.pop()
        matches[first] = second
        left, right = primary_children.get(first, []), variant_children.get(second, [])
        matcher = SequenceMatcher(
            None, [exact(primary[index]) for index in left], [exact(variant[index]) for index in right], autojunk=False
        )
        for operation, i1, i2, j1, j2 in matcher.get_opcodes():
            if operation == "equal":
                stack.extend(zip(left[i1:i2], right[j1:j2]))
                continue
            pairs = _pair_leftovers(left[i1:i2], right[j1:j2], primary, variant)
            stack.extend(pairs)
            lost = set(left[i1:i2]) - {pair[0] for pair in pairs}
            new = set(right[j1:j2]) - {pair[1] for pair in pairs}
            added += len(new)
            if new:
                # Something was swapped for something else; hiding a guess could remove real content.
                unclear += len(lost)
            else:
                absent |= lost
    return matches, absent, unclear, added


# --- rules ------------------------------------------------------------------------------------------


def _overrides(primary: dict[str, Any], variant: dict[str, Any]) -> tuple[dict[str, str], bool]:
    """CSS that turns the desktop element into the variant's, and whether something could not be expressed."""
    primary_scripted, variant_scripted = dict(primary["scripted"]), dict(variant["scripted"])
    computed, authored = variant["computed"], dict(primary["authored"])
    result: dict[str, str] = {}
    incomplete = False
    for name, value in variant_scripted.items():
        # Desktop geometry is already scoped to desktop; other desktop inline styles apply everywhere.
        if GEOMETRY_PROPERTY_RE.match(name) or primary_scripted.get(name) != value:
            result[name] = value
    if {"width", "min-width"} & result.keys() and "max-width" not in result:
        result["max-width"] = "none"

    for name in primary_scripted:
        # Scripts set this only on desktop, so undo it here.
        if name in variant_scripted or GEOMETRY_PROPERTY_RE.match(name):
            continue
        value = authored.get(name) or computed.get(name)
        if value is None:
            incomplete = incomplete or not name.startswith("--")
        elif value != primary_scripted[name]:
            result[name] = value

    if primary["className"] != variant["className"]:
        for name in VISIBILITY_PROPERTIES:
            if name not in result and primary["computed"][name] != computed[name]:
                result[name] = computed[name]
    safe = {name: value for name, value in result.items() if _safe_declaration(name, value)}
    return safe, incomplete or len(safe) < len(result)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def merge_responsive_snapshot(snapshot_dir: str | Path, variants: list[dict[str, Any]]) -> dict[str, Any]:
    """Rewrite `index.html` in place. Each variant is `{"name", "width", "layout_path"}`."""
    root = Path(snapshot_dir)
    index_path = root / "index.html"
    layout_path = root / "layout.json"
    html = index_path.read_text(encoding="utf-8")
    primary = json.loads(layout_path.read_text(encoding="utf-8"))
    elements: list[dict[str, Any]] = primary["elements"]
    primary_width = int(primary["viewportWidth"])
    ranges = _variant_ranges([int(variant["width"]) for variant in variants], primary_width)

    used: set[int] = set()
    blocks: list[str] = []
    merged: list[dict[str, Any]] = []
    warnings: list[str] = []
    for variant in sorted(variants, key=lambda item: int(item["width"])):
        name, width = variant["name"], int(variant["width"])
        if width not in ranges:
            continue
        variant_path = Path(variant["layout_path"])
        if not variant_path.exists():
            warnings.append(f"{name}: this viewport was not captured, so its layout was not merged.")
            continue
        records = json.loads(variant_path.read_text(encoding="utf-8"))["elements"]
        matches, absent, unclear, added = match_elements(elements, records)
        if elements and len(matches) / len(elements) < MIN_MATCHED_RATIO:
            warnings.append(f"{name}: the site serves a different page at {width}px, so it was not merged.")
            continue

        rules: list[str] = []
        incomplete = 0
        for index in sorted([*matches, *absent]):
            if index in absent:
                declarations = {"display": "none"}
            else:
                declarations, partial = _overrides(elements[index], records[matches[index]])
                incomplete += partial
            if declarations:
                used.add(index)
                body = " ".join(f"{prop}: {value} !important;" for prop, value in declarations.items())
                rules.append(f'[data-web-embedding-key="{index}"] {{ {body} }}')
        if added:
            warnings.append(f"{name}: {_plural(added, 'element')} that the site shows only at {width}px could not be added.")
        if unclear:
            warnings.append(f"{name}: {_plural(unclear, 'desktop element')} may not belong at {width}px and stayed visible.")
        if incomplete:
            warnings.append(f"{name}: some script-written styles on {_plural(incomplete, 'element')} could not be reproduced.")
        lower, upper = ranges[width]
        if rules:
            blocks.append(f"@media (min-width: {lower}px) and (max-width: {upper}px) {{\n" + "\n".join(rules) + "\n}")
        merged.append({"name": name, "width": width, "min_width": lower, "max_width": upper, "rule_count": len(rules)})

    html = KEY_ATTRIBUTE_RE.sub(lambda match: match.group(0) if int(match.group(1)) in used else "", html)
    if blocks:
        style = "<style data-web-embedding-responsive>" + "\n".join(blocks) + "</style>"
        end = html.rfind("</body>")
        html = html[:end] + style + html[end:] if end >= 0 else html + style
    index_path.write_text(html, encoding="utf-8")
    layout_path.unlink()
    return {"available": bool(merged), "variants": merged, "warnings": warnings}
