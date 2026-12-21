"""Build crisp multi-size app icons and GitHub header banner for ChatAGY Connector."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont


def _load_font(filename: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path(r"C:\Windows\Fonts") / filename,
        Path(filename),
    ]
    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _squircle_mask(size: int, pad_ratio: float = 0.032, radius_ratio: float = 0.228) -> Image.Image:
    """Create a 4x supersampled rounded-square alpha mask."""
    S = size * 4
    mask = Image.new("L", (S, S), 0)
    draw = ImageDraw.Draw(mask)
    pad = int(S * pad_ratio)
    radius = int(S * radius_ratio)
    draw.rounded_rectangle((pad, pad, S - pad, S - pad), radius=radius, fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def render_icon(source_path: Path, size: int = 512) -> Image.Image:
    """Mask and polish the master emblem artwork into a crisp Windows/UI squircle icon."""
    src = Image.open(source_path).convert("RGBA")
    w, h = src.size
    side = min(w, h)
    # Slight balanced crop so the interlocking mark reads crisply at 16px-32px
    margin = int(side * 0.06)
    left = (w - side) // 2 + margin
    top = (h - side) // 2 + margin
    cropped = src.crop((left, top, left + side - 2 * margin, top + side - 2 * margin))

    # Work at 2x target size for ultra-clean edges
    work_size = size * 2
    art = cropped.resize((work_size, work_size), Image.Resampling.LANCZOS)
    art = ImageEnhance.Sharpness(art).enhance(1.12)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    mask = _squircle_mask(work_size, pad_ratio=0.032, radius_ratio=0.228)
    canvas = Image.new("RGBA", (work_size, work_size), (0, 0, 0, 0))
    canvas.paste(art, (0, 0), mask)

    # Subtle directional hairline rim so the dark edge separates cleanly on dark & light backgrounds
    rim = Image.new("RGBA", (work_size, work_size), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(rim)
    pad = int(work_size * 0.032) + 2
    radius = int(work_size * 0.228) - 2
    rdraw.rounded_rectangle(
        (pad, pad, work_size - pad, work_size - pad),
        radius=radius,
        outline=(168, 224, 218, 72),
        width=max(2, int(work_size * 0.0045)),
    )
    canvas = Image.alpha_composite(canvas, rim)

    # Soft bottom specular bevel fade on the rim (keep top-left crisper)
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def render_banner(icon_512: Image.Image, out_path: Path) -> None:
    """Render a minimal 1280x320 GitHub README banner aligned with the app's visual system."""
    W, H = 1280, 320
    # Draw subtle diagonal pine-slate gradient at 1x (smooth enough with float lerp)
    bg = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    px = bg.load()
    c_tl = (20, 56, 53)
    c_br = (10, 24, 23)
    for y in range(H):
        ty = y / max(1, H - 1)
        for x in range(W):
            tx = x / max(1, W - 1)
            t = min(1.0, max(0.0, 0.58 * tx + 0.42 * ty))
            r = int(c_tl[0] + (c_br[0] - c_tl[0]) * t)
            g = int(c_tl[1] + (c_br[1] - c_tl[1]) * t)
            b = int(c_tl[2] + (c_br[2] - c_tl[2]) * t)
            px[x, y] = (r, g, b, 255)

    # Restrained ambient top-left glow behind the icon
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse((-40, -90, 420, 370), fill=(73, 190, 181, 34))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=64))
    bg = Image.alpha_composite(bg, glow)

    # Subtle architectural hairline grid on the far right (very low opacity)
    grid = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    grdraw = ImageDraw.Draw(grid)
    for gx in range(860, W, 48):
        alpha = int(16 * ((gx - 840) / max(1, W - 840)))
        grdraw.line((gx, 0, gx, H), fill=(156, 214, 208, alpha), width=1)
    for gy in range(0, H, 48):
        grdraw.line((880, gy, W, gy), fill=(156, 214, 208, 10), width=1)
    bg = Image.alpha_composite(bg, grid)

    # Soft drop shadow under squircle icon
    icon_size = 188
    icon_x, icon_y = 86, (H - icon_size) // 2
    icon_img = icon_512.resize((icon_size, icon_size), Image.Resampling.LANCZOS)
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    s_alpha = icon_img.split()[-1]
    s_fill = Image.new("RGBA", (icon_size, icon_size), (0, 0, 0, 120))
    shadow.paste(s_fill, (icon_x, icon_y + 10), s_alpha)
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=16))
    bg = Image.alpha_composite(bg, shadow)
    bg.alpha_composite(icon_img, (icon_x, icon_y))

    # Crisp typography & chips on an alpha-composited overlay so translucent fills blend cleanly
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    tx = icon_x + icon_size + 52

    font_kicker = _load_font("consolab.ttf", 15)
    font_title = _load_font("segoeuib.ttf", 58)
    font_sub = _load_font("segoeui.ttf", 22)
    font_chip = _load_font("consola.ttf", 14)

    off_white = (244, 243, 239, 255)
    muted = (193, 208, 205, 255)
    teal = (108, 212, 204, 255)
    gold = (232, 178, 76, 255)

    # Kicker line with small gold diamond mark
    d_cx, d_cy, d_r = tx + 6, 78, 5
    draw.polygon([(d_cx, d_cy - d_r), (d_cx + d_r, d_cy), (d_cx, d_cy + d_r), (d_cx - d_r, d_cy)], fill=gold)
    draw.text((tx + 22, 69), "WINDOWS PORTABLE MCP HUB  /  V1.1.0", font=font_kicker, fill=teal)

    # Main title
    draw.text((tx, 96), "ChatAGY Connector", font=font_title, fill=off_white)

    # Concise subtitle (no hype words, no em dash)
    draw.text(
        (tx, 174),
        "Jembatan MCP portabel dengan custom subdomain & kunci domain permanen.",
        font=font_sub,
        fill=muted,
    )

    # Minimal mono spec tags
    chips = ["Tailscale Funnel", "Cloudflare Tunnel", "OAuth 2.1", "MIT License"]
    cx = tx
    cy = 224
    for label in chips:
        bbox = draw.textbbox((0, 0), label, font=font_chip)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pw, ph = 14, 7
        rect = (cx, cy, cx + tw + pw * 2, cy + th + ph * 2 + 2)
        draw.rounded_rectangle(rect, radius=6, fill=(255, 255, 255, 18), outline=(140, 208, 202, 92), width=1)
        draw.text((cx + pw, cy + ph - 1), label, font=font_chip, fill=(228, 236, 234, 255))
        cx = rect[2] + 12

    # Crisp subtle outer border frame
    draw.rectangle((0, 0, W - 1, H - 1), outline=(120, 196, 190, 56), width=2)
    bg = Image.alpha_composite(bg, overlay)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    bg.convert("RGB").save(out_path, format="PNG", optimize=True)


def main() -> None:
    root = Path(__file__).resolve().parent
    assets = root / "assets"
    vendor = root / "vendor"
    ui_dir = root / "app" / "ui"
    vendor.mkdir(parents=True, exist_ok=True)
    ui_dir.mkdir(parents=True, exist_ok=True)

    source_jpg = assets / "icon_source.jpg"
    source_png = assets / "icon_source.png"
    source = source_jpg if source_jpg.is_file() else source_png
    if not source.is_file():
        raise FileNotFoundError(f"Master icon source not found at {source_jpg} or {source_png}")

    master = render_icon(source, 512)
    master.save(vendor / "app_icon.png", format="PNG", optimize=True)
    master.resize((128, 128), Image.Resampling.LANCZOS).save(ui_dir / "app_icon.png", format="PNG", optimize=True)

    # Generate multi-size ICO with per-size gentle sharpening for crisp 16..48px taskbar rendering
    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    master.save(
        vendor / "app.ico",
        format="ICO",
        sizes=[(s, s) for s in ico_sizes],
    )

    render_banner(master, assets / "banner.png")
    print("Generated vendor/app.ico, vendor/app_icon.png, app/ui/app_icon.png, and assets/banner.png")


if __name__ == "__main__":
    main()
