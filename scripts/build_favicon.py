"""Build the Obsidian E monogram favicon and raster fallbacks from shared geometry.

Run with Pillow installed: python scripts/build_favicon.py
"""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parents[1] / "static" / "images"

SVG_SOURCE = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-labelledby="title desc">
  <title id="title">Egbert's Blog — Obsidian E Monogram</title>
  <desc id="desc">Obsidian squircle with a machined titanium geometric E frame and a floating electric-indigo light bar.</desc>
  <defs>
    <linearGradient id="bg" x1="6" y1="4" x2="58" y2="60" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#191A28"/>
      <stop offset="55%" stop-color="#0E0F17"/>
      <stop offset="100%" stop-color="#08080C"/>
    </linearGradient>
    <radialGradient id="sheen" cx="16" cy="10" r="42" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#818CF8" stop-opacity="0.24"/>
      <stop offset="100%" stop-color="#818CF8" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="rim" x1="4" y1="4" x2="60" y2="60" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#DCE2FF" stop-opacity="0.54"/>
      <stop offset="50%" stop-color="#A5B4FC" stop-opacity="0.28"/>
      <stop offset="100%" stop-color="#818CF8" stop-opacity="0.18"/>
    </linearGradient>
    <linearGradient id="titanium" x1="14" y1="14" x2="48" y2="50" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF"/>
      <stop offset="100%" stop-color="#E2E4F0"/>
    </linearGradient>
    <linearGradient id="core" x1="26.2" y1="32" x2="46" y2="32" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#818CF8"/>
      <stop offset="55%" stop-color="#A5B4FC"/>
      <stop offset="100%" stop-color="#7DD3FC"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="15" fill="url(#bg)"/>
  <rect width="64" height="64" rx="15" fill="url(#sheen)"/>
  <rect x="0.8" y="0.8" width="62.4" height="62.4" rx="14.2" fill="none" stroke="url(#rim)" stroke-width="1.6"/>
  <path d="M18.7 14H44.8A3.7 3.7 0 0 1 44.8 21.4H24A2 2 0 0 0 22 23.4V40.6A2 2 0 0 0 24 42.6H44.8A3.7 3.7 0 0 1 44.8 50H18.7A4.2 4.2 0 0 1 14.5 45.8V18.2A4.2 4.2 0 0 1 18.7 14Z" fill="url(#titanium)"/>
  <rect x="26.2" y="28.3" width="19.8" height="7.4" rx="3.7" fill="url(#core)"/>
</svg>
"""


def build_master(canvas_size: int = 1024) -> Image.Image:
    sc = canvas_size / 64.0
    base = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    px = base.load()
    c0, c1, c2 = (25, 26, 40), (14, 15, 23), (8, 8, 12)
    glow = (129, 140, 248)
    for y in range(canvas_size):
        ty = y / (canvas_size - 1)
        for x in range(canvas_size):
            tx = x / (canvas_size - 1)
            t = 0.48 * tx + 0.52 * ty
            if t < 0.55:
                u = t / 0.55
                r, g, b = (c0[i] * (1 - u) + c1[i] * u for i in range(3))
            else:
                u = (t - 0.55) / 0.45
                r, g, b = (c1[i] * (1 - u) + c2[i] * u for i in range(3))
            dx = (x / sc - 16.0) / 42.0
            dy = (y / sc - 10.0) / 42.0
            d = max(0.0, 1.0 - (dx * dx + dy * dy) ** 0.5)
            ga = 0.24 * (d ** 1.25)
            px[x, y] = (
                min(255, int(round(r * (1 - ga) + glow[0] * ga))),
                min(255, int(round(g * (1 - ga) + glow[1] * ga))),
                min(255, int(round(b * (1 - ga) + glow[2] * ga))),
                255,
            )

    rad = int(round(15.0 * sc))
    outer_mask = Image.new("L", (canvas_size, canvas_size), 0)
    ImageDraw.Draw(outer_mask).rounded_rectangle((0, 0, canvas_size - 1, canvas_size - 1), radius=rad, fill=255)
    rim_w = int(round(1.6 * sc))
    inner_mask = Image.new("L", (canvas_size, canvas_size), 0)
    ImageDraw.Draw(inner_mask).rounded_rectangle(
        (rim_w, rim_w, canvas_size - 1 - rim_w, canvas_size - 1 - rim_w),
        radius=max(1, rad - rim_w),
        fill=255,
    )
    rim_layer = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    rpx, om_px, im_px = rim_layer.load(), outer_mask.load(), inner_mask.load()
    for y in range(canvas_size):
        ty = y / (canvas_size - 1)
        for x in range(canvas_size):
            ring = om_px[x, y] - im_px[x, y]
            if ring > 0:
                tx = x / (canvas_size - 1)
                diag = 0.5 * (tx + ty)
                op = (0.54 * (1 - diag * 2) + 0.28 * (diag * 2)) if diag < 0.5 else (0.28 * (1 - (diag - 0.5) * 2) + 0.18 * ((diag - 0.5) * 2))
                rpx[x, y] = (
                    int(round(220 * (1 - diag) + 129 * diag)),
                    int(round(226 * (1 - diag) + 140 * diag)),
                    int(round(255 * (1 - diag) + 248 * diag)),
                    int(round(ring * op)),
                )
    base.putalpha(outer_mask)
    master = Image.alpha_composite(base, rim_layer)

    c_mask = Image.new("L", (canvas_size, canvas_size), 0)
    cd = ImageDraw.Draw(c_mask)
    cd.rounded_rectangle((14.5 * sc, 14.0 * sc, 48.5 * sc, 21.4 * sc), radius=3.7 * sc, fill=255)
    cd.rounded_rectangle((14.5 * sc, 42.6 * sc, 48.5 * sc, 50.0 * sc), radius=3.7 * sc, fill=255)
    cd.rounded_rectangle((14.5 * sc, 14.0 * sc, 26.0 * sc, 50.0 * sc), radius=4.2 * sc, fill=255)
    cd.rounded_rectangle((22.0 * sc, 21.4 * sc, 52.0 * sc, 42.6 * sc), radius=2.0 * sc, fill=0)

    titanium = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    tpx, cm_px = titanium.load(), c_mask.load()
    for y in range(int(13 * sc), int(51 * sc)):
        for x in range(int(14 * sc), int(49.5 * sc)):
            a = cm_px[x, y]
            if a > 0:
                u = max(0.0, min(1.0, ((x / sc - 14.0) / 34.0 + (y / sc - 14.0) / 36.0) * 0.5))
                tpx[x, y] = (
                    int(round(255 * (1 - u) + 226 * u)),
                    int(round(255 * (1 - u) + 228 * u)),
                    int(round(255 * (1 - u) + 240 * u)),
                    a,
                )
    master = Image.alpha_composite(master, titanium)

    core_mask = Image.new("L", (canvas_size, canvas_size), 0)
    ImageDraw.Draw(core_mask).rounded_rectangle((26.2 * sc, 28.3 * sc, 46.0 * sc, 35.7 * sc), radius=3.7 * sc, fill=255)
    core = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    kpx, km_px = core.load(), core_mask.load()
    k0, k1, k2 = (129, 140, 248), (165, 180, 252), (125, 211, 252)
    for y in range(int(27 * sc), int(37 * sc)):
        for x in range(int(25 * sc), int(47 * sc)):
            a = km_px[x, y]
            if a > 0:
                u = max(0.0, min(1.0, (x / sc - 26.2) / 19.8))
                v = (u / 0.55) if u < 0.55 else ((u - 0.55) / 0.45)
                a0, a1 = (k0, k1) if u < 0.55 else (k1, k2)
                kpx[x, y] = (
                    int(round(a0[0] * (1 - v) + a1[0] * v)),
                    int(round(a0[1] * (1 - v) + a1[1] * v)),
                    int(round(a0[2] * (1 - v) + a1[2] * v)),
                    a,
                )
    return Image.alpha_composite(master, core)


def main():
    (OUT / "favicon.svg").write_text(SVG_SOURCE, encoding="utf-8")
    master = build_master()
    for size, filename in [
        (32, "favicon-32.png"),
        (180, "apple-touch-icon.png"),
        (192, "favicon-192.png"),
        (512, "favicon-512.png"),
    ]:
        master.resize((size, size), Image.Resampling.LANCZOS).save(OUT / filename, "PNG", optimize=True)
    master.resize((256, 256), Image.Resampling.LANCZOS).save(
        OUT / "favicon.ico",
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64)],
    )
    print("Built Obsidian E monogram SVG, PNG icons, and multi-resolution ICO.")


if __name__ == "__main__":
    main()
