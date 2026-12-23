#!/usr/bin/env python3
"""Smoke checks for the self-contained single-file export."""

from __future__ import annotations

import base64
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 1500
FONT = b"wOF2" + b"f" * 64
SPRITE = b"""<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY ns "x">]>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 9 9">
<defs><linearGradient id="g"><stop offset="0"/></linearGradient><linearGradient id="g2" xlink:href="#g"/></defs>
<symbol id="icon" viewBox="0 0 20 20" onload="evil()"><script>evil()</script><path fill="url(#g2)" d="M0 0h9v9z" onclick="evil()"/>
<foreignObject><p>evil</p></foreignObject><a href="javascript:evil()"><circle r="1"/></a><image href="https://evil.example/x.png"/></symbol>
<symbol id="unused"><rect/></symbol></svg>"""
STYLED = b"""<svg xmlns="http://www.w3.org/2000/svg" id="art"><style>.st0,.x{fill:url(#k)} .y{background:u\\72l(https://evil.example/a)}</style>
<linearGradient id="k"/><path class="st0" style="opacity:.5"/><script>evil()</script></svg>"""
BOMB = b"""<!DOCTYPE svg [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><svg xmlns="http://www.w3.org/2000/svg" id="z"><text>&b;</text></svg>"""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_export() -> Any:
    mcp_root = repo_root() / "bundle" / "source-first-clone" / "mcp"
    if str(mcp_root) not in sys.path:
        sys.path.insert(0, str(mcp_root))
    from source_first_clone.single_file import export_single_file

    return export_single_file


def asset(digit: str, extension: str) -> str:
    return f"assets/{digit * 20}.{extension}"


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def export(root: Path, body: str, head: str = "") -> tuple[dict[str, Any], str, str]:
    snapshot = root / "snapshot"
    source = f"<!DOCTYPE html><html><head><title>{asset('1', 'png')}</title>{head}</head><body>{body}</body></html>"
    (snapshot / "index.html").write_bytes(source.encode("utf-8"))
    result = load_export()(snapshot)
    check(result.get("available") is True, f"export failed: {result}")
    check(Path(result["path"]) == (root / "index.single.html").resolve(), f"unexpected default path: {result['path']}")
    data = Path(result["path"]).read_bytes()
    check(result["bytes"] == len(data), "bytes does not match the written file")
    return result, data.decode("utf-8"), source


def write_assets(root: Path) -> None:
    assets = root / "snapshot" / "assets"
    assets.mkdir(parents=True)
    files = {("1", "png"): PNG, ("2", "woff2"): FONT, ("3", "svg"): SPRITE, ("4", "svg"): STYLED, ("5", "svg"): BOMB, ("6", "bin"): PNG}
    for (digit, extension), data in files.items():
        (root / "snapshot" / asset(digit, extension)).write_bytes(data)
    (root / "secret.png").write_bytes(b"TOPSECRET")
    (root / "snapshot" / asset("7", "png")).symlink_to(root / "secret.png")


def assert_references(root: Path) -> None:
    png = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")
    font = "data:font/woff2;base64," + base64.b64encode(FONT).decode("ascii")
    one = asset("1", "png")

    text = f"<p>see {one}\r\n &lt;img src=\"{one}\"&gt; é</p><textarea><img src=\"{one}\"></textarea><b title=\"{one}\"></b>"
    result, output, source = export(root, text)
    check(output == source, "asset-like text outside references must stay byte-identical")
    check(result["inlined_asset_count"] == 0, f"nothing should be inlined: {result}")

    _, output, source = export(root, f'<img src="{one}"><img src="{asset("6", "bin")}"><i style="background:url(&quot;{one}&quot;)"></i>')
    expected = source.replace(f'src="{one}"', f'src="{png}"').replace(f'src="{asset("6", "bin")}"', f'src="{png}"')
    check(output == expected.replace(f"&quot;{one}&quot;", f"&quot;{png}&quot;"), "attribute inlining changed unrelated markup")

    srcset = f'<img srcset="{one} 1x, https://cdn.example/b.png 2x, {one}, {one} 3x">'
    result, output, _ = export(root, srcset)
    check(f'srcset="{png} 1x, https://cdn.example/b.png 2x, {png}, {png} 3x"' in output, "srcset candidates were not rewritten in place")
    check(result["remote_reference_count"] == 1, f"srcset remote was not counted: {result}")
    _, output, _ = export(root, f'<img src="{one}" srcset="{one} 100w, https://cdn.example/b.png 200w">')
    check(output.count(png) == 1 and 'src="data:,"' in output, "src superseded by srcset should not be stored twice")

    head = (
        f'<style>@font-face{{src:url("{asset("2", "woff2")}")}}/* url("{one}") */.a{{background:url("{one}")}}'
        f'@media print{{.b{{background:url("{one}") center}}}}.c::before{{content:"url({one})"}}.d{{background:url("https://cdn.example/bg.png")}}</style>'
        '<link rel="canonical" href="https://page.example/"><link rel="stylesheet" href="https://cdn.example/a.css">'
    )
    result, output, _ = export(root, '<a href="https://page.example/x">x</a><iframe src="https://frame.example/"></iframe>', head)
    check(f'@font-face{{src:url("{font}")}}' in output, "font was not inlined with its MIME type")
    check(output.count(png) == 1 and output.count("background:var(--web-embedding-asset-") == 2, "repeated CSS image was not shared")
    check(f'/* url("{one}") */' in output and f'content:"url({one})"' in output, "CSS comments and strings must be left alone")
    check(result["remote_reference_count"] == 3, f"unexpected remote references: {result['remote_references']}")

    result, output, _ = export(root, f'<img src="{asset("9", "png")}"><img src="{asset("7", "png")}"><img src="assets/../../secret.png">')
    check(result["missing_assets"] == [asset("7", "png"), asset("9", "png")], f"unexpected missing assets: {result}")
    check(base64.b64encode(b"TOPSECRET").decode("ascii") not in output, "asset path escaped the assets directory")


def assert_sprites(root: Path) -> None:
    icon = f'<svg><use href="{asset("3", "svg")}#icon"></use></svg>'
    shadow = f'<x-a><template shadowrootmode="open"><style>@layer base{{}}</style>{icon}{icon}</template></x-a>'
    result, output, _ = export(root, f'<i id="icon"></i>{icon}{shadow}')
    check(asset("3", "svg") not in output and result["inlined_use_count"] == 3, f"<use> was not inlined: {result}")
    template = output[output.index("<template"):output.index("</template>")]
    light = output.replace(template, "")
    for name, scope in (("shadow", template), ("document", light)):
        target = re.search(r'<use href="#([^"]+)">', scope)
        check(target is not None and target.group(1) != "icon", f"{name} <use> target must not collide with page ids")
        check(scope.count(f'id="{target.group(1)}"') == 1, f"{name} scope needs exactly one definition")
        check(len(re.findall(r'<linearGradient [^>]*id="[^"]+-g2?"', scope)) == 2, f"{name} scope lost gradient dependencies")
        check(re.search(r'fill="url\(&quot;#[^&]+-g2&quot;\)"', scope) is not None, f"{name} gradient reference was not renamed")
        check('viewBox="0 0 20 20"' in scope and "unused" not in scope, f"{name} definition is not minimal")
    check(template.index("@layer we-svg") < template.index("@layer base"), "isolation layer must be declared before page layers")
    check(not re.search(r"evil|<script|foreignObject|javascript:", output, re.I), "untrusted SVG content survived")

    result, output, _ = export(root, f'<svg><use xlink:href="{asset("4", "svg")}"></use></svg><object data="{asset("4", "svg")}"></object>')
    check('id="we-svg-44444444444444444444-art"' in output, "fragment-less <use> should target the root element")
    check(re.search(r"\.st0\[data-we-svg=\"0\"\][^{]*,\.x\[data-we-svg", output) is not None, "asset stylesheet was not scoped")
    document = base64.b64decode(re.search(r'data="data:image/svg\+xml;base64,([^"]+)"', output).group(1)).decode("utf-8")
    # The CSS-escaped url() degrades to an unknown function, which fetches nothing.
    check(not re.search(r"evil\(|<script|\\|url\(\W*https", document + output) and 'class="st0"' in document, "SVG document was not sanitized")

    result, output, _ = export(root, f'<svg><use href="{asset("3", "svg")}#nope"></use><use href="{asset("5", "svg")}#z"></use></svg>')
    check(result["missing_assets"] == [f"{asset('3', 'svg')}#nope", asset("5", "svg")], f"unresolved <use> not reported: {result}")


def assert_failures(root: Path) -> None:
    export_single_file = load_export()
    check(export_single_file(root / "absent").get("available") is False, "missing snapshot should be reported")
    refused = export_single_file(root / "snapshot", root / "snapshot" / "index.html")
    check(refused.get("available") is False, "export must not overwrite the snapshot")


def main() -> int:
    with TemporaryDirectory(prefix="single-file-smoke-") as temp_name:
        root = Path(temp_name)
        write_assets(root)
        assert_references(root)
        assert_sprites(root)
        assert_failures(root)
    print("Single-file export smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
