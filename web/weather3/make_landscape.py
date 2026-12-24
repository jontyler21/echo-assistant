#!/usr/bin/env python3
"""Draws the hills behind the home page (land-*.webp and their blurred copies). Needs Pillow. Run: python3 make_landscape.py [folder]"""
import math
import os
import sys

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

W, H, S = 960, 480, 2
# far hills, middle hills, near meadow, tree line; then brightness and colour strength
LOOKS = {"day": ((150, 178, 196), (118, 158, 140), (96, 142, 88), (62, 98, 66), 1.0, 1.0), "dawn": ((190, 160, 170), (150, 130, 130), (120, 120, 90), (74, 80, 66), .95, 1.0),
         "dusk": ((140, 108, 130), (98, 82, 104), (72, 70, 76), (44, 46, 54), .85, 1.0), "night": ((40, 52, 78), (30, 42, 62), (22, 34, 46), (14, 22, 32), .8, .9),
         "overcast": ((146, 158, 166), (118, 134, 132), (98, 118, 96), (66, 84, 70), .85, .6), "rain": ((118, 132, 144), (94, 110, 114), (78, 98, 84), (52, 70, 62), .75, .55),
         "storm": ((86, 96, 110), (68, 80, 90), (54, 68, 66), (36, 48, 48), .65, .5), "snow": ((206, 216, 228), (222, 230, 238), (238, 243, 248), (120, 136, 146), 1.0, .5),
         "fog": ((196, 202, 206), (180, 188, 190), (160, 170, 166), (130, 140, 138), .95, .4)}
NIGHT = {"overcast-night": "overcast", "fog-night": "fog", "snow-night": "snow", "storm-night": "storm"}


def ridge(x, base, *waves):
    return base - sum(a * math.sin(x / W * 2 * math.pi * f + p) for a, f, p in waves)


def draw(look):
    far, mid, near, trees, bright, strength = look
    im = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for colour, base, waves in ((far, 300, ((26, 1.3, .4), (10, 3.1, 1.9))), (mid, 344, ((22, 1.1, 2.6), (8, 2.7, .3))), (near, 398, ((12, .8, 5.1), (5, 2.3, 1.2)))):
        top = [(x * S, ridge(x, base, *waves) * S) for x in range(0, W + 8, 8)]
        d.polygon([*top, (W * S, H * S), (0, H * S)], fill=(*colour, 255))
        if colour is mid:
            for i in range(46):
                x = (i * 137 + 31) % W
                r = 7 + (i * 53) % 9
                y = ridge(x, 392, (12, .8, 5.1), (5, 2.3, 1.2)) - r * .3
                d.ellipse([(x - r) * S, (y - r) * S, (x + r) * S, (y + r * .9) * S], fill=(*trees, 255))
    alpha = im.getchannel("A")
    rgb = ImageEnhance.Color(ImageEnhance.Brightness(im.convert("RGB")).enhance(bright)).enhance(strength)
    rgb.putalpha(alpha)
    return rgb.resize((W, H), Image.LANCZOS)


def main(out):
    looks = dict(LOOKS)
    for name, day in NIGHT.items():
        far, mid, near, trees, b, s = LOOKS[day]
        dark = [tuple(int(c * .3 + n * .35) for c, n in zip(col, (30, 42, 66))) for col in (far, mid, near, trees)]
        looks[name] = (*dark, 1.0, s)
    for name, look in looks.items():
        im = draw(look)
        im.save(os.path.join(out, f"land-{name}.webp"), quality=80, method=6)
        im.filter(ImageFilter.GaussianBlur(14)).resize((320, 160), Image.LANCZOS).save(os.path.join(out, f"land-{name}-b.webp"), quality=70, method=6)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__)))
