"""Generate BeamLeap desktop icons (assets/icon.png, icon.ico, icon.icns) cleanly using Pillow."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def draw_brand_icon(size: int = 512) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    margin = int(size * 0.04)
    radius = int(size * 0.22)
    draw.rounded_rectangle(
        (margin, margin, size - margin, size - margin),
        radius=radius,
        fill=(15, 23, 42, 255),
        outline=(56, 189, 248, 255),
        width=max(2, int(size * 0.035)),
    )

    ring_pad = int(size * 0.17)
    draw.ellipse(
        (ring_pad, ring_pad, size - ring_pad, size - ring_pad),
        outline=(99, 102, 241, 255),
        width=max(2, int(size * 0.04)),
    )

    # Four audio waveform bars in center
    bar_specs = [
        (0.32, 0.28, (56, 189, 248, 255)),
        (0.43, 0.48, (74, 222, 128, 255)),
        (0.54, 0.56, (56, 189, 248, 255)),
        (0.65, 0.34, (129, 140, 248, 255)),
    ]
    bar_w = max(2, int(size * 0.065))
    center_y = size // 2
    for x_ratio, h_ratio, color in bar_specs:
        x0 = int(size * x_ratio) - bar_w // 2
        h = int(size * h_ratio)
        y0 = center_y - h // 2
        draw.rounded_rectangle(
            (x0, y0, x0 + bar_w, y0 + h),
            radius=max(1, bar_w // 2),
            fill=color,
        )

    return img


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assets_dir = repo_root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    base = draw_brand_icon(512)
    png_path = assets_dir / "icon.png"
    ico_path = assets_dir / "icon.ico"
    icns_path = assets_dir / "icon.icns"

    base.save(png_path, format="PNG")
    base.save(
        ico_path,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    try:
        base.save(icns_path, format="ICNS")
    except Exception:
        # Fallback if Pillow ICNS writer is unavailable on current host
        base.save(icns_path, format="PNG")

    print(f"Generated icons in {assets_dir}: icon.png, icon.ico, icon.icns")


if __name__ == "__main__":
    main()
