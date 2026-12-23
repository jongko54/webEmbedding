#!/usr/bin/env python3
"""Smoke checks for exporting a snapshot as a React project."""

from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

IMAGE = "0123456789abcdef0123.png"
FONT = "abcdefabcdefabcdefab.woff2"
UNUSED = "ffffffffffffffffffff.css"
CANVAS = base64.b64encode(b"\x89PNG" + b"canvas" * 1000).decode("ascii")
NAV_ITEMS = "".join(f'<li><a href="https://x.test/{n}">Item {n}</a></li>' for n in range(6))
CARD = "<div class=\"card\">" + "".join(f"<p>Repeated paragraph number {n} with enough text to need its own line.</p>" for n in range(9)) + "</div>"

SNAPSHOT = f"""<!DOCTYPE html><html lang="en" class="js"><head><meta name="web-embedding-snapshot" content="https://x.test/">\
<meta charset="utf-8"><title>A &lt;/title&gt; %MODE%</title><meta name="viewport" content="width=device-width, initial-scale=1">\
<style>@font-face{{font-family:F;src:url("assets/{FONT}")}} .open{{color:red</style>\
<style media="print">.ink{{color:black}} }} .void{{top:0}} .pre{{white-space:pre}} .leak{{background:url(../../secret.txt)}}</style></head>\
<body class="home" style="margin: 0px" onload="alert(1)">\
<header id="site-header"><nav aria-label="Main menu"><ul>{NAV_ITEMS}</ul></nav></header>\
<p id="text">a {{window.x}} &lt;b&gt; &amp;amp; `${{1}}` <b>x</b> <i>y</i></p>\
<pre>\n  one\n\ttwo  </pre><p class="pre">k  k</p>\
<div id="imp" style="width: 10px !important; --gap: 4px; float: left; background: url(&quot;assets/{IMAGE}&quot;)">s</div>\
<a id="js" href=" java&#10;script:alert(1)" onclick="alert(2)">js</a><a href="https://x.test/?a=&quot;1&quot;&amp;copy=2">q</a>\
<img src="assets/{IMAGE}" srcset="assets/{IMAGE} 1x, https://x.test/2.png 2x" alt="">\
<canvas style="background-image:url(&quot;data:image/png;base64,{CANVAS}&quot;)"></canvas>\
<div key="k" ref="r" dangerouslySetInnerHTML="h">reserved</div><label for="f">L</label>\
<input id="f" value="v" disabled><input type="checkbox" value="c" checked><textarea>\n t</textarea>\
<select><option value="1">1</option><option value="2" selected>2</option></select>\
<svg viewBox="0 0 1 1" hidden><linearGradient id="g"><stop stop-color="red"></stop></linearGradient><use xlink:href="#g"></use></svg>\
<iframe srcdoc="&lt;script&gt;1&lt;/script&gt;" sandbox="allow-scripts allow-same-origin"></iframe>\
<my-host hidden draggable="false"><template shadowrootmode="open"><style>:host{{content:"\\201C`${{1}}"}}</style><slot></slot></template>light</my-host>\
{CARD}{CARD}<footer><p>end</p></footer>\
<style data-web-embedding-runtime-geometry>[data-x]{{width:1px}}</style>\
<script data-web-embedding-define>for (const n of ["my-host","x\\");alert(3)//"]) {{ try {{ }} catch (e) {{}} }}</script></body></html>"""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_export() -> Any:
    mcp_root = repo_root() / "bundle" / "source-first-clone" / "mcp"
    if str(mcp_root) not in sys.path:
        sys.path.insert(0, str(mcp_root))
    from source_first_clone.component_export import export_react_components

    return export_react_components


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def expect_in(source: str, *needles: str) -> None:
    for needle in needles:
        expect(needle in source, f"missing {needle!r} in:\n{source}")


def write_snapshot(root: Path) -> Path:
    snapshot = root / "snapshot"
    (snapshot / "assets").mkdir(parents=True)
    (snapshot / "index.html").write_text(SNAPSHOT, encoding="utf-8")
    for name in (IMAGE, FONT, UNUSED):
        (snapshot / "assets" / name).write_bytes(name.encode())
    return snapshot


def read_sources(root: Path) -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted((root / "src").rglob("*.js*")))


def check_vite(export: Any, snapshot: Path, out: Path) -> None:
    result = export(snapshot, out)
    expect(result["available"] is True, f"export failed: {result}")
    expect(Path(result["entrypoint"]).is_file(), "entrypoint missing")
    expect(all((out / name).is_file() for name in result["files"]), "reported files are missing")
    package = json.loads((out / "package.json").read_text())
    expect(set(package["dependencies"]) == {"react", "react-dom"} and set(package["devDependencies"]) == {"vite"}, "unexpected dependencies")

    names = [item["name"] for item in result["components"]]
    expect(len(names) == len({name.lower() for name in names}), f"duplicate component names: {names}")
    expect(all(re.fullmatch(r"[A-Z][A-Za-z0-9]*", name) for name in names), f"invalid component names: {names}")
    expect_in(" ".join(names), "MainMenuNav", "Card")
    expect(names.count("Card") == 1 and "Card2" not in names, "identical subtrees should share one component")

    app = (out / "src" / "App.jsx").read_text(encoding="utf-8")
    expect(app.count("<Card />") == 2, "shared component should be used twice")
    expect_in(
        app,
        "a &#123;window.x&#125; &lt;b&gt; &amp;amp; `$&#123;1&#125;` <b>x</b> <i>y</i>",
        r'{"  one\n"}', r'{"\ttwo  "}', "k  k",
        '"--gap": "4px"', 'float: "left"', f'url(\\"/assets/{IMAGE}\\")', 'importantStyle: { width: "10px" }',
        '<a id="js" href="#">js</a>', r'href={"https://x.test/?a=\"1\"&copy=2"}',
        f'srcSet="/assets/{IMAGE} 1x, https://x.test/2.png 2x"', 'htmlFor="f"', 'defaultValue="v" disabled', "defaultChecked",
        'defaultValue=" t"', '<select defaultValue="2">', "viewBox=", " hidden>", "<linearGradient", "stopColor=", "xlinkHref=",
        'sandbox=""', 'key: "k", ref: "r"', 'draggable: "false"', "<ShadowHost",
    )
    sources = read_sources(out)
    expect("alert(" not in sources, "event handler, script URL or define payload leaked into the sources")
    expect("dangerouslySetInnerHTML" not in sources, "captured markup must not reach dangerouslySetInnerHTML")
    expect(CANVAS[:80] not in sources, "large data URIs should become asset files")
    expect_in((out / "src/styles/shadow/myHostStyles.js").read_text(), "\\\\201C\\`\\${1}")
    expect_in((out / "src/lib/customElements.js").read_text(), '"my-host"')

    css = (out / "src" / "styles.css").read_text(encoding="utf-8")
    expect_in(css, f'url("/assets/{FONT}")', ".open{color:red}", "@media print {", "[data-x]{width:1px}")
    expect(css.count("{") == css.count("}"), "sheets must be balanced before they are concatenated")
    expect(".void" not in css and "secret" not in css, "voided rules and relative URLs must be dropped")
    index = (out / "index.html").read_text(encoding="utf-8")
    expect_in(index, '<html lang="en" class="js">', '<body class="home" style="margin: 0px">', "&lt;/title&gt; &#37;MODE&#37;")

    assets = {path.name for path in (out / "public" / "assets").iterdir()}
    expect({IMAGE, FONT} <= assets and UNUSED not in assets and len(assets) == 3, f"unexpected assets: {assets}")

    app_path = out / "src" / "App.jsx"
    app_path.write_text("edited", encoding="utf-8")
    expect(export(snapshot, out)["available"] is False, "an existing project must not be overwritten")
    expect(app_path.read_text(encoding="utf-8") == "edited", "edited file was touched")


def check_next(export: Any, snapshot: Path, out: Path) -> None:
    result = export(snapshot, out, framework="next")
    expect(result["available"] is True, f"next export failed: {result}")
    layout = (out / "src/app/layout.jsx").read_text(encoding="utf-8")
    expect_in(layout, '<html lang="en" className="js">', '<body className="home" style={{ margin: "0px" }}>{children}</body>',
              'href="/styles.css"', 'initialScale: 1')
    expect((out / "public/styles.css").is_file(), "next stylesheet missing")
    for name in ("src/app/page.jsx", "src/lib/ShadowHost.jsx", "src/lib/customElements.js"):
        expect((out / name).read_text(encoding="utf-8").startswith('"use client";'), f"{name} must be a client module")


def main() -> int:
    export = load_export()
    with TemporaryDirectory(prefix="component-export-smoke-") as temp_name:
        root = Path(temp_name)
        snapshot = write_snapshot(root)
        check_vite(export, snapshot, root / "vite")
        check_next(export, snapshot, root / "next")
        expect(export(root / "missing", root / "none")["available"] is False, "missing snapshot should be reported")
        expect(export(snapshot, root / "none", framework="vue")["available"] is False, "unknown framework should be reported")
        expect(not (root / "none").exists(), "failed exports must not write files")
    print("Component export smoke passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
