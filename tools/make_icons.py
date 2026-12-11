"""Generate PWA icons (no external assets needed)."""
from PIL import Image, ImageDraw

OUT = "app/static/icons"
ACCENT1 = (106, 92, 255)
ACCENT2 = (74, 139, 255)


def gradient(size):
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * size)
            px[x, y] = tuple(int(ACCENT1[i] + (ACCENT2[i] - ACCENT1[i]) * t) for i in range(3))
    return img


def rounded(img, radius):
    mask = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([0, 0, img.size[0] - 1, img.size[1] - 1], radius=radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def bubble(size, pad_ratio=0.24):
    s = size
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    pad = int(s * pad_ratio)
    box = [pad, int(s * 0.28), s - pad, int(s * 0.68)]
    r = int((box[3] - box[1]) * 0.42)
    d.rounded_rectangle(box, radius=r, fill=(255, 255, 255, 255))
    # tail
    cx = box[0] + int((box[2] - box[0]) * 0.26)
    d.polygon([(cx, box[3] - 2), (cx + int(s * 0.09), box[3] - 2), (cx + int(s * 0.01), int(s * 0.78))],
              fill=(255, 255, 255, 255))
    # dots
    dot_r = int(s * 0.028)
    gap = int(s * 0.085)
    cy = (box[1] + box[3]) // 2
    cx0 = s // 2 - gap
    for i in range(3):
        cxx = cx0 + i * gap
        d.ellipse([cxx - dot_r, cy - dot_r, cxx + dot_r, cy + dot_r], fill=ACCENT1 + (255,))
    return layer


def make(size, maskable=False):
    bg = gradient(size).convert("RGBA")
    if maskable:
        base = bg
    else:
        base = rounded(bg, int(size * 0.23))
    icon = bubble(size, 0.30 if maskable else 0.24)
    base.alpha_composite(icon)
    return base


if __name__ == "__main__":
    import os
    os.makedirs(OUT, exist_ok=True)
    make(192).save(f"{OUT}/icon-192.png")
    make(512).save(f"{OUT}/icon-512.png")
    make(512, maskable=True).save(f"{OUT}/icon-maskable-512.png")
    make(180).save(f"{OUT}/apple-touch-icon.png")
    make(64).save(f"{OUT}/favicon-64.png")
    print("icons written")
