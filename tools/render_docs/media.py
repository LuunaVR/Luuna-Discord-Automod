"""Metadata stripping and checks for the images under docs/assets.

Every PNG and GIF is re-encoded with ffmpeg without any metadata, so no text chunk, timestamp, software name
or path can travel with an image. ``verify`` then parses the files and fails if anything but the basic image
blocks remain.

Run ``python tools/render_docs/media.py`` to re-encode and verify every image. It needs ffmpeg on the PATH.
"""

from __future__ import annotations

import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "docs" / "assets"
ALLOWED_PNG_CHUNKS = {"IHDR", "IDAT", "IEND", "pHYs"}
BITEXACT = ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-map_metadata", "-1"]


def _ffmpeg(*args: str) -> None:
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise SystemExit("ffmpeg is required to strip image metadata")
    subprocess.run([exe, "-y", "-loglevel", "error", *args], check=True)


def strip_png(path: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.png"
        _ffmpeg("-i", str(path), *BITEXACT, "-pix_fmt", "rgba", str(out))
        path.write_bytes(out.read_bytes())


def strip_gif(path: Path) -> None:
    graph = "split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=none"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.gif"
        _ffmpeg("-i", str(path), "-filter_complex", graph, *BITEXACT, "-fps_mode", "passthrough", "-loop", "0", str(out))
        path.write_bytes(out.read_bytes())


def png_chunks(data: bytes) -> list[str]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    names, i = [], 8
    while i < len(data):
        (size,) = struct.unpack(">I", data[i : i + 4])
        names.append(data[i + 4 : i + 8].decode("ascii"))
        i += 12 + size
    return names


def gif_blocks(data: bytes) -> tuple[list[str], list[int]]:
    """The kinds of block in a GIF, in order, and the frame delays in hundredths of a second."""
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ValueError("not a GIF")
    flags = data[10]
    i = 13 + (3 * (2 ** ((flags & 7) + 1)) if flags & 0x80 else 0)

    def skip_sub_blocks(position: int) -> int:
        while data[position]:
            position += data[position] + 1
        return position + 1

    kinds: list[str] = []
    delays: list[int] = []
    while i < len(data):
        marker = data[i]
        if marker == 0x3B:
            kinds.append("trailer")
            break
        if marker == 0x21:
            label = data[i + 1]
            if label == 0xF9:
                kinds.append("timing")
                delays.append(struct.unpack("<H", data[i + 4 : i + 6])[0])
                i += 8
            elif label == 0xFF:
                kinds.append("application:" + data[i + 3 : i + 14].decode("ascii", "replace"))
                i = skip_sub_blocks(i + 14)
            else:
                kinds.append({0xFE: "comment", 0x01: "plain text"}.get(label, f"extension {label:#x}"))
                i = skip_sub_blocks(i + 2)
        elif marker == 0x2C:
            kinds.append("frame")
            local = data[i + 9]
            i += 10 + (3 * (2 ** ((local & 7) + 1)) if local & 0x80 else 0) + 1
            i = skip_sub_blocks(i)
        else:
            raise ValueError("unexpected byte in GIF")
    return kinds, delays


def problems(path: Path) -> list[str]:
    data = path.read_bytes()
    found: list[str] = []
    if path.suffix == ".png":
        extra = set(png_chunks(data)) - ALLOWED_PNG_CHUNKS
        found += [f"{path.name}: PNG chunk {name}" for name in sorted(extra)]
    elif path.suffix == ".gif":
        kinds, _ = gif_blocks(data)
        allowed = {"timing", "frame", "trailer", "application:NETSCAPE2.0"}
        found += [f"{path.name}: GIF block {kind}" for kind in sorted(set(kinds) - allowed)]
    return found


def images(folder: Path = ASSETS) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.suffix in (".png", ".gif"))


def main() -> int:
    for path in images():
        (strip_png if path.suffix == ".png" else strip_gif)(path)
    bad = [line for path in images() for line in problems(path)]
    for line in bad:
        print(line, file=sys.stderr)
    print(f"{len(images())} images re-encoded without metadata" if not bad else "metadata remains")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
