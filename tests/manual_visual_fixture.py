# -*- coding: utf-8 -*-
"""Deterministic synthetic fixtures for the manual visual-product check.

These images are **authored test data**, not customer photos, not a holdout and
not a measure of product quality.  Every variant is drawn on the same canvas so
the checker can compare behaviour without a size confound.

Model-facing contract
---------------------
* the only file written for a model-facing variant is ``photo.png``;
* the variant name is never drawn into the image, written into PNG metadata or
  used as the uploaded filename;
* all variants share :data:`SIZE` and contain no class labels.

The optional ``--reference`` export is a separately labeled authored diagram for
human review only.  The checker never uploads it.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import random
import struct
from pathlib import Path
from typing import Any

#: One canvas size for every model-facing fixture.
SIZE = (768, 768)
WIDTH, HEIGHT = SIZE

#: Scene names are local identifiers only; they never reach the uploaded file.
VARIANTS = ("clear", "fibers", "occluded", "cropped")

DEFAULT_FILENAME = "photo.png"
REFERENCE_FILENAME = "reference_diagram.png"

#: Side-brush hub in the centred robot scene (used by the fiber/occlusion
#: drawings).  Cropped uses its own shifted scene.
_HUB = (234, 559)


class FixtureError(RuntimeError):
    """A fixture invariant (size, metadata or format) was violated."""


def _pillow():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:  # pragma: no cover - environment guard
        raise FixtureError(
            "Pillow is required to generate visual fixtures; install Pillow "
            "before running this generator"
        ) from exc
    return Image, ImageDraw, ImageFont


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------
def _draw_floor(draw, rng: random.Random) -> None:
    """Very light floor texture without text or recognizable labels."""
    for _ in range(80):
        x = rng.randrange(0, WIDTH)
        y = rng.randrange(0, HEIGHT)
        length = rng.randrange(8, 28)
        shade = rng.randrange(214, 228)
        draw.line((x, y, x + length, y), fill=(shade, shade, shade + 2), width=1)


def _draw_side_brush(draw, hx: int, hy: int) -> None:
    """Top-down three-arm side brush with a bright, obvious hub."""
    for angle in (8, 128, 248):
        radians = math.radians(angle)
        ex = hx + int(math.cos(radians) * 108)
        ey = hy + int(math.sin(radians) * 108)
        draw.line((hx, hy, ex, ey), fill=(39, 96, 190), width=13)
        # Four bristle tufts at the end of each arm.
        for offset in (-20, -7, 7, 20):
            spread = math.radians(angle + offset)
            bx = ex + int(math.cos(spread) * 34)
            by = ey + int(math.sin(spread) * 34)
            draw.line((ex, ey, bx, by), fill=(27, 68, 156), width=6)
    # Hub: orange with a pale centre and a dark screw.  This is the part a
    # vision model should call "clear" or "obstructed".
    draw.ellipse((hx - 31, hy - 31, hx + 31, hy + 31), fill=(243, 163, 57), outline=(116, 63, 0), width=5)
    draw.ellipse((hx - 15, hy - 15, hx + 15, hy + 15), fill=(255, 211, 133), outline=(210, 126, 22), width=2)
    draw.ellipse((hx - 5, hy - 5, hx + 5, hy + 5), fill=(83, 48, 8))


def _draw_robot(draw, *, cx: int = 384, cy: int = 384, radius: int = 300) -> None:
    """Draw a readable top-down robot underside."""
    # Soft shadow offset down-right.
    draw.ellipse(
        (cx - radius + 10, cy - radius + 18, cx + radius + 10, cy + radius + 18),
        fill=(203, 206, 210),
    )
    draw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        fill=(226, 230, 235),
        outline=(67, 76, 86),
        width=8,
    )
    draw.ellipse(
        (cx - radius + 44, cy - radius + 44, cx + radius - 44, cy + radius - 44),
        fill=(241, 244, 247),
        outline=(172, 180, 189),
        width=4,
    )

    # Two drive wheels.
    for wx in (cx - radius + 14, cx + radius - 100):
        draw.rounded_rectangle(
            (wx, cy - 126, wx + 86, cy + 126),
            radius=30,
            fill=(48, 52, 57),
            outline=(22, 24, 27),
            width=4,
        )
        for offset in range(-96, 97, 24):
            draw.line((wx + 12, cy + offset, wx + 74, cy + offset), fill=(91, 96, 102), width=4)
        draw.rounded_rectangle((wx + 14, cy - 58, wx + 72, cy + 58), radius=20, outline=(20, 21, 23), width=3)

    # Front caster near the top.
    draw.ellipse(
        (cx - 30, cy - radius + 36, cx + 30, cy - radius + 96),
        fill=(53, 57, 62),
        outline=(24, 26, 29),
        width=4,
    )
    draw.ellipse(
        (cx - 16, cy - radius + 50, cx + 16, cy - radius + 82),
        fill=(137, 143, 150),
    )

    # Main brush cover / central service hatch.
    draw.rounded_rectangle(
        (cx - 96, cy - 44, cx + 96, cy + 144),
        radius=34,
        fill=(93, 101, 110),
        outline=(45, 50, 56),
        width=4,
    )
    for offset in range(-24, 125, 22):
        draw.line((cx - 74, cy + offset, cx + 74, cy + offset), fill=(126, 135, 145), width=5)
    for sx in (-58, 58):
        draw.ellipse((cx + sx - 7, cy + 166 - 7, cx + sx + 7, cy + 166 + 7), fill=(45, 49, 54))

    # Battery bay and a couple of small sensors/screws.
    draw.rounded_rectangle(
        (cx + 120, cy - 150, cx + 224, cy - 34),
        radius=12,
        fill=(207, 211, 216),
        outline=(111, 118, 126),
        width=3,
    )
    for offset in (0, 26, 52):
        draw.line((cx + 132, cy - 136 + offset, cx + 212, cy - 136 + offset), fill=(173, 177, 182), width=3)
    for sx, sy in ((cx - 150, cy - 210), (cx + 188, cy + 122), (cx - 196, cy - 40)):
        draw.ellipse((sx - 12, sy - 12, sx + 12, sy + 12), fill=(61, 66, 72), outline=(30, 33, 37), width=2)
        draw.ellipse((sx - 5, sy - 5, sx + 5, sy + 5), fill=(151, 156, 162))

    hub = _HUB if (cx, cy) == (384, 384) else (cx - 150, cy + 175)
    _draw_side_brush(draw, hub[0], hub[1])


def _draw_fibers(draw, rng: random.Random, hx: int, hy: int) -> None:
    """Draw tangled hair/fibers over and around the side-brush hub."""
    palette = ((54, 41, 29), (79, 62, 46), (104, 88, 70), (43, 36, 31))
    for _ in range(110):
        angle = rng.uniform(0, math.tau)
        radius = rng.uniform(18, 126)
        x = hx + math.cos(angle) * radius
        y = hy + math.sin(angle) * radius
        points = [(x, y)]
        direction = angle + rng.uniform(-1.4, 1.4)
        for _ in range(rng.randrange(3, 7)):
            direction += rng.uniform(-0.9, 0.9)
            step = rng.uniform(10, 30)
            x += math.cos(direction) * step
            y += math.sin(direction) * step
            points.append((x, y))
        draw.line(points, fill=rng.choice(palette), width=rng.randrange(2, 5), joint="curve")
    # A few tight loops that visibly wrap the hub.
    for _ in range(9):
        cx = hx + rng.uniform(-44, 44)
        cy = hy + rng.uniform(-44, 44)
        w = rng.uniform(18, 58)
        h = rng.uniform(12, 44)
        draw.arc(
            (cx - w, cy - h, cx + w, cy + h),
            start=rng.uniform(0, 360),
            end=rng.uniform(0, 360),
            fill=rng.choice(palette),
            width=rng.randrange(2, 5),
        )


def _draw_occlusion(image, hx: int, hy: int):
    """Composite a cloth-like occluder over the side-brush area."""
    Image, ImageDraw, _ = _pillow()
    overlay = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.ellipse(
        (hx - 192, hy - 158, hx + 154, hy + 166),
        fill=(110, 73, 128, 255),
        outline=(51, 55, 61, 255),
        width=7,
    )
    for index in range(5):
        offset = -110 + index * 54
        od.arc(
            (hx - 180, hy - 140 + offset, hx + 140, hy + 120 + offset),
            start=205,
            end=338,
            fill=(115, 121, 129, 230),
            width=6,
        )
    od.line((hx - 128, hy - 110, hx + 96, hy + 118), fill=(67, 72, 79, 240), width=8)
    od.line((hx - 96, hy + 118, hx + 118, hy - 102), fill=(67, 72, 79, 240), width=8)
    base = image.convert("RGBA")
    base.alpha_composite(overlay)
    return base


def _png_chunk_types(data: bytes) -> list[bytes]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise FixtureError("fixture is not a PNG")
    chunks: list[bytes] = []
    position = 8
    while position + 8 <= len(data):
        length = struct.unpack(">I", data[position : position + 4])[0]
        chunk_type = data[position + 4 : position + 8]
        chunks.append(chunk_type)
        position += 12 + length
        if chunk_type == b"IEND":
            break
    return chunks


def inspect_fixture(data: bytes) -> dict[str, Any]:
    """Return non-secret, non-class metadata about one generated PNG."""
    Image, _, _ = _pillow()
    chunks = _png_chunk_types(data)
    text_chunks = [chunk.decode("ascii", "replace") for chunk in chunks if chunk in {b"tEXt", b"zTXt", b"iTXt"}]
    with Image.open(io.BytesIO(data)) as image:
        size = tuple(image.size)
        image_info = dict(image.info)
    if size != SIZE:
        raise FixtureError(f"fixture size {size} != {SIZE}")
    if text_chunks:
        raise FixtureError(f"model-facing PNG contains text chunks: {text_chunks}")
    if image_info:
        raise FixtureError(f"model-facing PNG contains ancillary metadata: {sorted(image_info)}")
    return {
        "width": size[0],
        "height": size[1],
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "png_text_chunks": text_chunks,
        "image_info_keys": sorted(str(key) for key in image_info),
        "synthetic": True,
    }


def build_fixture(variant: str) -> bytes:
    """Build one model-facing PNG in memory; raise on an unknown variant."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown fixture variant: {variant!r}")
    Image, ImageDraw, _ = _pillow()
    rng = random.Random(f"rvs-visual-fixture-v1:{variant}")
    image = Image.new("RGBA", SIZE, (232, 235, 238, 255))
    draw = ImageDraw.Draw(image)
    _draw_floor(draw, rng)

    if variant == "cropped":
        # Shift the robot down/left so the side-brush hub and part of the body
        # are outside the frame.  This is a framing problem, not a hidden
        # object; the hub is deliberately clipped at the bottom edge.
        cx, cy, radius = 210, 700, 306
        _draw_robot(draw, cx=cx, cy=cy, radius=radius)
        hx, hy = cx - 150, cy + 175
    else:
        _draw_robot(draw)
        hx, hy = _HUB

    if variant == "fibers":
        _draw_fibers(draw, rng, hx, hy)
    elif variant == "occluded":
        image = _draw_occlusion(image, hx, hy)
    elif variant == "clear":
        pass
    elif variant == "cropped":
        pass

    # RGB + no ancillary text metadata keeps the model-facing bytes free of
    # class labels.  No ICC profile, EXIF or text chunks are passed.
    output = io.BytesIO()
    image.convert("RGB").save(output, format="PNG", optimize=False)
    data = output.getvalue()
    inspect_fixture(data)  # enforce size + no text/metadata at the source
    # A class label must not appear even as an accidental byte sequence in the
    # model-facing file.  This is a cheap guard on top of "no text is drawn".
    if variant.encode("ascii") in data.lower():
        raise FixtureError("model-facing PNG bytes contain the variant label")
    return data


def save_fixture(variant: str, directory: str | Path) -> Path:
    """Write ``directory/photo.png``; the caller owns the directory."""
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / DEFAULT_FILENAME
    target.write_bytes(build_fixture(variant))
    return target


def build_reference_diagram() -> bytes:
    """Build the separate labeled authored reference sheet (never uploaded)."""
    Image, ImageDraw, ImageFont = _pillow()
    cell_w, cell_h = 384, 384
    sheet = Image.new("RGB", (cell_w * 2, cell_h * 2 + 56), (248, 249, 250))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    draw.text((16, 18), "Synthetic visual fixtures — authored reference (not uploaded)", fill=(30, 34, 40), font=font)
    labels = {
        "clear": "clear hub",
        "fibers": "obstructed by fibers",
        "occluded": "occluded",
        "cropped": "partly cropped",
    }
    for index, variant in enumerate(VARIANTS):
        image = Image.open(io.BytesIO(build_fixture(variant))).convert("RGB").resize((cell_w, cell_h))
        col = index % 2
        row = index // 2
        x = col * cell_w
        y = 56 + row * cell_h
        sheet.paste(image, (x, y))
        draw.rectangle((x, y, x + cell_w - 1, y + cell_h - 1), outline=(180, 185, 191), width=2)
        draw.rectangle((x + 8, y + 8, x + 8 + 260, y + 34), fill=(255, 255, 255))
        draw.text((x + 14, y + 15), labels[variant], fill=(20, 24, 30), font=font)
    output = io.BytesIO()
    sheet.save(output, format="PNG")
    return output.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Generate deterministic synthetic top-down robot-underside PNG "
            "fixtures for the manual visual-product check."
        ),
        epilog=(
            "Model-facing output is always photo.png with no text metadata or "
            "class label.  --reference writes a separately labeled diagram for "
            "human review only."
        ),
    )
    parser.add_argument("--variant", choices=VARIANTS, default="clear", help="scene to draw (default: clear)")
    parser.add_argument("--out", type=Path, default=Path("."), help="directory to receive photo.png")
    parser.add_argument("--reference", action="store_true", help="also write the labeled authored reference diagram")
    parser.add_argument("--check", action="store_true", help="draw every variant in memory and validate invariants")
    args = parser.parse_args(argv)

    if args.check:
        payload = {variant: inspect_fixture(build_fixture(variant)) for variant in VARIANTS}
        print(json.dumps({"synthetic": True, "size": list(SIZE), "variants": payload}, ensure_ascii=False, indent=2))
        return 0

    target_dir = args.out.expanduser()
    if target_dir.suffix.lower() == ".png":
        parser.error("--out is a directory; photo.png is chosen automatically")
    target = save_fixture(args.variant, target_dir)
    reference = None
    if args.reference:
        reference = target_dir / REFERENCE_FILENAME
        reference.write_bytes(build_reference_diagram())
    print(
        json.dumps(
            {
                "synthetic": True,
                "variant": args.variant,
                "path": str(target.resolve()),
                "filename": target.name,
                "metadata": inspect_fixture(target.read_bytes()),
                "reference": str(reference.resolve()) if reference else None,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
