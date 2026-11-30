"""Render the diagram sources in docs/assets/diagrams to transparent PNGs, a light and a dark version of each.

Mermaid draws the diagram in a headless Microsoft Edge (through Playwright) at twice the pixel density, on a
transparent page, so the pictures sit well on light and dark pages and show no pan and zoom overlay on GitHub.
The library is downloaded once into the git-ignored folder ``.local/diagram-tools`` and checked against a pinned
SHA-256 value. Playwright must be installed in the Python that runs this script, for example in a throwaway
virtual environment under ``.local``; it is not a project dependency.

    python tools/render_docs/diagrams.py            # every diagram
    python tools/render_docs/diagrams.py menus      # only the named ones

Names inside diagrams describe what a reader sees. Nothing private belongs in a source file.
"""

from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import media  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "docs" / "assets" / "diagrams"
TOOLS = ROOT / ".local" / "diagram-tools"
MERMAID_VERSION = "12.4.0"
MERMAID_SHA256 = "c0891e4c0413d0710ad193b431d8cbbe9d031636e51c467d11daa4721ba22094"
MERMAID_URL = f"https://cdn.jsdelivr.net/npm/mermaid@{MERMAID_VERSION}/dist/mermaid.min.js"
FONT = "Inter, 'Segoe UI', system-ui, sans-serif"

THEMES = {
    "light": {
        "primaryColor": "#f4f0ff", "primaryBorderColor": "#8b5cf6", "primaryTextColor": "#1f2328", "lineColor": "#6e7781",
        "clusterBkg": "#faf8ff", "clusterBorder": "#c4b5fd", "edgeLabelBackground": "#ffffff", "noteBkgColor": "#fff7e0",
        "noteTextColor": "#1f2328", "noteBorderColor": "#e5c07b", "textColor": "#1f2328", "titleColor": "#1f2328",
        "label": "#ffffff", "labelText": "#1f2328", "groupText": "#4c3d8f",
    },
    "dark": {
        "primaryColor": "#221d3a", "primaryBorderColor": "#8b5cf6", "primaryTextColor": "#e6edf3", "lineColor": "#8b949e",
        "clusterBkg": "#161224", "clusterBorder": "#4c3d8f", "edgeLabelBackground": "#0d1117", "noteBkgColor": "#3a3120",
        "noteTextColor": "#e6edf3", "noteBorderColor": "#8a6d2f", "textColor": "#e6edf3", "titleColor": "#e6edf3",
        "label": "#0d1117", "labelText": "#e6edf3", "groupText": "#c4b5fd",
    },
}


def theme_css(colors: dict[str, str]) -> str:
    return f"""
.node rect, .node polygon, .node path, .node circle {{ rx: 12px; ry: 12px; }}
.cluster rect {{ rx: 16px; ry: 16px; stroke-dasharray: 6 4; stroke-width: 1.5px; }}
.cluster-label span, .cluster-label p, .cluster text {{ color: {colors['groupText']} !important; fill: {colors['groupText']} !important; font-weight: 600; }}
.actor {{ rx: 12px; ry: 12px; }}
.flowchart-link, .messageLine0, .messageLine1, .transition {{ stroke-width: 1.6px; }}
.edgeLabel, .labelBkg {{ background-color: transparent !important; }}
.edgeLabel p, .edgeLabel span {{
  display: inline-block; margin: 0; line-height: 1.5; padding: 2px 10px; border-radius: 8px; font-size: 14px; font-weight: 500;
  background-color: {colors['label']} !important; color: {colors['labelText']} !important;
}}
.edgeLabel rect {{ fill: {colors['label']} !important; opacity: 1 !important; rx: 8px; ry: 8px; }}
.nodeLabel, .nodeLabel p {{ font-weight: 500; }}
"""


def mermaid_config(name: str) -> dict:
    colors = THEMES[name]
    variables = {key: value for key, value in colors.items() if key not in ("label", "labelText", "groupText")}
    variables.update({"fontFamily": FONT, "fontSize": "16px", "background": "transparent", "secondaryColor": colors["clusterBkg"],
                      "tertiaryColor": colors["clusterBkg"]})
    return {
        "startOnLoad": False, "theme": "base", "securityLevel": "strict", "themeVariables": variables, "themeCSS": theme_css(colors),
        "fontFamily": FONT, "flowchart": {"htmlLabels": True, "curve": "basis", "padding": 14, "nodeSpacing": 30, "rankSpacing": 36},
    }


def mermaid_script() -> Path:
    path = TOOLS / f"mermaid-{MERMAID_VERSION}.min.js"
    if not path.exists():
        TOOLS.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(MERMAID_URL, timeout=120) as response:  # noqa: S310 a pinned, checksum verified download
            path.write_bytes(response.read())
    if hashlib.sha256(path.read_bytes()).hexdigest() != MERMAID_SHA256:
        path.unlink()
        raise SystemExit("the downloaded Mermaid file does not match its pinned checksum")
    return path


PAGE = "<!doctype html><meta charset='utf-8'><style>html,body{margin:0;background:transparent}#wrap{display:inline-block;padding:24px;background:transparent}</style><div id='wrap'></div>"
DRAW = """async ({code, config}) => {
  mermaid.initialize(config);
  const {svg} = await mermaid.render('diagram', code);
  const wrap = document.getElementById('wrap');
  wrap.innerHTML = svg;
  const el = wrap.querySelector('svg');
  const box = el.viewBox.baseVal;
  el.removeAttribute('style');
  el.setAttribute('width', box.width);
  el.setAttribute('height', box.height);
  return [box.width + 48, box.height + 48];
}"""


def render_all(only: set[str] | None = None) -> list[Path]:
    from playwright.sync_api import sync_playwright

    script = mermaid_script()
    written: list[Path] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        try:
            context = browser.new_context(device_scale_factor=2)
            for source in sorted(SOURCES.glob("*.mmd")):
                if only and source.stem not in only:
                    continue
                code = source.read_text(encoding="utf-8")
                for theme in THEMES:
                    page = context.new_page()
                    page.set_content(PAGE)
                    page.add_script_tag(path=str(script))
                    width, height = page.evaluate(DRAW, {"code": code, "config": mermaid_config(theme)})
                    page.set_viewport_size({"width": int(width) + 8, "height": int(height) + 8})
                    target = SOURCES / f"{source.stem}-{theme}.png"
                    page.locator("#wrap").screenshot(path=str(target), omit_background=True)
                    page.close()
                    media.strip_png(target)
                    written.append(target)
        finally:
            browser.close()
    return written


if __name__ == "__main__":
    for file in render_all(set(sys.argv[1:]) or None):
        print(f"{file.relative_to(ROOT).as_posix()}: {file.stat().st_size // 1024} KB")
