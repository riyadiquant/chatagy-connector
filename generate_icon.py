"""Generate crisp, studio-grade supersampled vector app icons for ChatAGY Connector."""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter


def render_icon(size: int = 512) -> Image.Image:
    # Draw at 2x resolution for crisp anti-aliasing across 16..256px Windows icons
    S = size * 2
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # 1. Deep pine-obsidian squircle background with subtle top sheen
    mask = Image.new("L", (S, S), 0)
    mdraw = ImageDraw.Draw(mask)
    pad = int(S * 0.045)
    radius = int(S * 0.235)
    mdraw.rounded_rectangle((pad, pad, S - pad, S - pad), radius=radius, fill=255)

    bg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(bg)
    top_rgb = (20, 56, 54)
    bot_rgb = (9, 22, 21)
    for y in range(S):
        t = y / max(1, S - 1)
        r = int(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)
        bdraw.line((0, y, S, y), fill=(r, g, b, 255))

    sheen = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(sheen)
    sdraw.ellipse(
        (-int(S * 0.14), -int(S * 0.22), int(S * 0.88), int(S * 0.66)),
        fill=(94, 206, 198, 48),
    )
    sheen = sheen.filter(ImageFilter.GaussianBlur(radius=int(S * 0.10)))
    bg = Image.alpha_composite(bg, sheen)
    img.paste(bg, (0, 0), mask)

    # Crisp subtle rim stroke
    rim = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(rim)
    rdraw.rounded_rectangle(
        (pad + 5, pad + 5, S - pad - 5, S - pad - 5),
        radius=radius - 4,
        outline=(122, 220, 212, 85),
        width=max(2, int(S * 0.008)),
    )
    img = Image.alpha_composite(img, rim)

    # 2. Clean symmetrical interlocking chain-connector emblem
    emblem = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    edraw = ImageDraw.Draw(emblem)
    sh = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    shd = ImageDraw.Draw(sh)

    cx, cy = S / 2, S / 2
    stroke = int(S * 0.068)
    off_white = (246, 245, 242, 255)
    teal = (77, 190, 182, 255)
    teal_hi = (132, 228, 220, 255)
    amber = (242, 184, 76, 255)
    dark_core = (12, 27, 26, 255)

    # Two symmetric pill-shaped connector prongs on left & right (rounded rectangle outlines)
    prong_w = int(S * 0.30)
    prong_h = int(S * 0.30)
    prong_r = int(prong_h * 0.44)
    offset_x = int(S * 0.195)

    left_rect = (cx - offset_x - prong_w / 2, cy - prong_h / 2, cx - offset_x + prong_w / 2, cy + prong_h / 2)
    right_rect = (cx + offset_x - prong_w / 2, cy - prong_h / 2, cx + offset_x + prong_w / 2, cy + prong_h / 2)

    shd.rounded_rectangle(left_rect, radius=prong_r, outline=(0, 0, 0, 135), width=stroke)
    shd.rounded_rectangle(right_rect, radius=prong_r, outline=(0, 0, 0, 135), width=stroke)

    edraw.rounded_rectangle(left_rect, radius=prong_r, outline=off_white, width=stroke)
    edraw.rounded_rectangle(right_rect, radius=prong_r, outline=teal, width=stroke)

    # Clean bridge cut-out band so the center bridge sits with crisp negative space
    gap_hw = int(S * 0.135)
    gap_hh = int(S * 0.095)
    edraw.rounded_rectangle((cx - gap_hw, cy - gap_hh, cx + gap_hw, cy + gap_hh), radius=int(gap_hh * 0.65), fill=dark_core)

    # Horizontal luminous bridge beam linking left and right prongs
    beam_hw = int(S * 0.185)
    beam_hh = int(S * 0.036)
    edraw.rounded_rectangle((cx - beam_hw, cy - beam_hh, cx + beam_hw, cy + beam_hh), radius=beam_hh, fill=teal_hi)

    # Crisp center lock/node badge with amber live indicator core
    ring_r = int(S * 0.088)
    edraw.ellipse(
        (cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r),
        fill=dark_core,
        outline=off_white,
        width=int(S * 0.022),
    )
    dot_r = int(S * 0.036)
    edraw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=amber)

    sh_shifted = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sh_shifted.paste(sh, (0, int(S * 0.022)))
    sh_shifted = sh_shifted.filter(ImageFilter.GaussianBlur(radius=int(S * 0.024)))
    img = Image.alpha_composite(img, sh_shifted)
    img = Image.alpha_composite(img, emblem)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    root = Path(__file__).resolve().parent
    vendor = root / "vendor"
    ui_dir = root / "app" / "ui"
    vendor.mkdir(parents=True, exist_ok=True)
    ui_dir.mkdir(parents=True, exist_ok=True)

    master = render_icon(512)
    master.save(vendor / "app_icon.png", format="PNG")
    master.resize((128, 128), Image.Resampling.LANCZOS).save(ui_dir / "app_icon.png", format="PNG")
    master.save(
        vendor / "app.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print("Generated crisp vendor/app.ico, vendor/app_icon.png, and app/ui/app_icon.png")


if __name__ == "__main__":
    main()
