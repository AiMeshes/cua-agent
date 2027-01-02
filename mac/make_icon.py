"""Generate app.icns (1024px rounded-square CUA icon) for the macOS client."""

import os
import subprocess

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
SIZE = 1024
OUT = os.path.join(HERE, "app.icns")


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def render_master():
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    # vertical gradient inside a rounded square
    grad = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    top = (37, 99, 235)
    bottom = (124, 58, 237)
    for y in range(SIZE):
        gd.line([(0, y), (SIZE, y)], fill=_lerp(top, bottom, y / (SIZE - 1)) + (255,))
    mask = Image.new("L", (SIZE, SIZE), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([72, 72, SIZE - 72, SIZE - 72], radius=228, fill=255)
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    font = ImageFont.truetype(
        "/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf", 330
    )
    text = "CUA"
    box = d.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    x = (SIZE - tw) / 2 - box[0]
    y = (SIZE - th) / 2 - box[1] - 8
    d.text((x, y), text, font=font, fill=(255, 255, 255, 255))
    return img


def main():
    master = render_master()
    iconset = os.path.join(HERE, "app.iconset")
    os.makedirs(iconset, exist_ok=True)
    specs = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]
    for name, px in specs:
        master.resize((px, px), Image.LANCZOS).save(os.path.join(iconset, name))
    subprocess.run(["iconutil", "-c", "icns", iconset, "-o", OUT], check=True)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
