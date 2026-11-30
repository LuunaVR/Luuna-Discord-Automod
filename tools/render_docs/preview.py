"""Compose every diagram image onto the page colours it will be seen on, so it can be checked by eye.

The light version goes onto white and the dark version onto GitHub's dark page colour. The results are written to
``.local/render-out/preview``, which is git-ignored. Needs Pillow in the Python that runs it.

    python tools/render_docs/preview.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "docs" / "assets" / "diagrams"
OUT = ROOT / ".local" / "render-out" / "preview"
BACKGROUNDS = {"light": (255, 255, 255, 255), "dark": (13, 17, 23, 255)}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for path in sorted(SOURCES.glob("*.png")):
        theme = "dark" if path.stem.endswith("-dark") else "light"
        image = Image.open(path).convert("RGBA")
        canvas = Image.new("RGBA", image.size, BACKGROUNDS[theme])
        canvas.alpha_composite(image)
        canvas.convert("RGB").save(OUT / path.name)
        print(f"{path.name}: {image.width}x{image.height}")


if __name__ == "__main__":
    main()
