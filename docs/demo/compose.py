"""Turn the vhs recording of replay.py into docs/assets/demo.gif and docs/assets/demo.mp4.

vhs cannot show an image, so replay.py marks the moments the rendered page should be on screen
with one white cell in the top-right corner, and leaves blank rows at the bottom of the terminal
for it. This script finds the frames that show the marker and overlays docs/demo/p1.png (the
page render_page.py produced from the synthetic scan, cropped to its text) on those blank rows,
cut in and out without a fade, then writes an optimized GIF and an H.264 MP4. Stdlib plus
ffmpeg; gifsicle is used when it is on the PATH.

Usage (from the repository root, after vhs docs/demo/demo.tape):
    python3 docs/demo/compose.py docs/demo/raw.gif [--outdir docs/assets]
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
SOURCE_FPS = 20
# Text area of p1.png (1251x626): x, y, width, height. Cropping keeps the receipt legible.
PAGE_CROP = (50, 80, 770, 310)


def probe(video: Path) -> Tuple[int, int, float]:
    """Return width, height and frame rate of a video."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,r_frame_rate", "-of", "json", str(video)],
        check=True, capture_output=True, text=True)
    stream = json.loads(result.stdout)["streams"][0]
    num, den = stream["r_frame_rate"].split("/")
    return int(stream["width"]), int(stream["height"]), float(num) / float(den)


def marker_levels(video: Path, box: Tuple[int, int, int, int]) -> List[int]:
    """Return the mean brightness of the marker box in every frame."""
    width, height, left, top = box
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-vf",
         f"crop={width}:{height}:{left}:{top},scale=1:1:flags=area,format=gray",
         "-f", "rawvideo", "-"],
        check=True, capture_output=True)
    return list(result.stdout)


def inset_window(levels: Sequence[int], fps: float, threshold: int = 50) -> Tuple[float, float]:
    """Return start and end time of the longest run of marked frames, closing 2-frame gaps."""
    marked = [level >= threshold for level in levels]
    for index in range(1, len(marked) - 2):
        if not marked[index] and marked[index - 1] and (marked[index + 1] or marked[index + 2]):
            marked[index] = True
    best = (0, 0)
    start: Optional[int] = None
    for index, flag in enumerate(marked + [False]):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            if index - start > best[1] - best[0]:
                best = (start, index)
            start = None
    if best == (0, 0):
        raise SystemExit("compose: no inset marker found in the recording")
    return best[0] / fps, best[1] / fps


def run(args: Sequence[str]) -> None:
    """Run ffmpeg or gifsicle, failing loudly."""
    subprocess.run(list(args), check=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Find the inset window, composite the page and write the GIF and MP4."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("raw", type=Path, help="vhs recording (GIF, or MP4)")
    parser.add_argument("--outdir", type=Path, default=HERE.parent / "assets")
    parser.add_argument("--page", type=Path, default=HERE / "p1.png")
    parser.add_argument("--padding", type=int, default=24, help="vhs Padding of demo.tape")
    parser.add_argument("--inset-width", type=int, default=560)
    parser.add_argument("--inset-left", type=int, default=72, help="x of the page overlay")
    parser.add_argument("--inset-top", type=int, default=376, help="y of the page overlay")
    parser.add_argument("--gif-fps", type=int, default=10)
    args = parser.parse_args(argv)

    args.outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        # A lossless constant-rate copy keeps static text identical between frames (small GIF).
        source = Path(tmp) / "source.mkv"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(args.raw), "-vf", f"fps={SOURCE_FPS}",
             "-c:v", "ffv1", "-pix_fmt", "bgr0", str(source)])
        width, height, fps = probe(source)
        # The marker cell sits in the top-right 40x40 px inside the padding; off, that box is background.
        box = (40, 40, width - args.padding - 40, args.padding)
        start, end = inset_window(marker_levels(source, box), fps)
        print(f"compose: {width}x{height} at {fps:g} fps, inset {start:.2f}s to {end:.2f}s")

        crop_x, crop_y, crop_w, crop_h = PAGE_CROP
        inset = (f"[1:v]crop={crop_w}:{crop_h}:{crop_x}:{crop_y},scale={args.inset_width - 6}:-1,"
                 f"pad=iw+6:ih+6:3:3:color=0x52525b[page]")
        # Paint the marker box with the background while the page is shown, so the cell never shows.
        hide = f"between(t,{max(start - 0.2, 0):.3f},{end + 0.2:.3f})"
        base = (f"[0:v]drawbox=x={box[2]}:y={box[3]}:w={box[0]}:h={box[1]}:color=0x18181b:t=fill:"
                f"enable='{hide}'[base]")
        overlay = (f"[base][page]overlay={args.inset_left}:{args.inset_top}:"
                   f"enable='between(t,{start:.3f},{end:.3f})':shortest=1")
        composed = Path(tmp) / "composed.mkv"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-loop", "1", "-framerate", str(SOURCE_FPS),
             "-i", str(args.page), "-filter_complex", f"{base};{inset};{overlay}",
             "-c:v", "ffv1", "-pix_fmt", "bgr0", str(composed)])

        mp4 = args.outdir / "demo.mp4"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(composed), "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
             "-c:v", "libx264", "-crf", "28", "-preset", "slow", "-tune", "stillimage",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-an", str(mp4)])
        palette = Path(tmp) / "palette.png"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(composed), "-vf",
             f"fps={args.gif_fps},palettegen=max_colors=128:stats_mode=full", str(palette)])
        gif = args.outdir / "demo.gif"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(composed), "-i", str(palette), "-lavfi",
             f"fps={args.gif_fps}[v];[v][1:v]paletteuse=dither=none:diff_mode=rectangle",
             "-loop", "0", str(gif)])
        if shutil.which("gifsicle"):
            run(["gifsicle", "-O3", "--batch", str(gif)])
    for path in (gif, mp4):
        print(f"compose: wrote {path.name} ({path.stat().st_size / 1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
