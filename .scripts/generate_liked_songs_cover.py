"""Cover of the "Liked Songs" entry: white heart on a violet gradient"""

import math
import os

from PIL import Image, ImageDraw, ImageFilter

SIZE = 640
SCALE = 4  # supersampling for smooth edges
TOP = (69, 10, 245)
BOTTOM = (196, 239, 217)
OUT = os.path.join(os.path.dirname(__file__), "..", "resources", "cover_liked_songs.png")


def gradient(size):
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            # diagonal from top left to bottom right
            t = (x + y) / (2 * (size - 1))
            px[x, y] = tuple(round(a + (b - a) * t) for a, b in zip(TOP, BOTTOM))
    return img


def heart_points(cx, cy, scale, steps=400):
    points = []
    for i in range(steps):
        t = 2 * math.pi * i / steps
        x = 16 * math.sin(t) ** 3
        y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
        points.append((cx + x * scale, cy - y * scale))
    return points


def main():
    big = SIZE * SCALE
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).polygon(heart_points(big / 2, big / 2 - big * 0.02, big / 95), fill=255)
    mask = mask.resize((SIZE, SIZE), Image.LANCZOS).filter(ImageFilter.SMOOTH)
    img = gradient(SIZE)
    img.paste((255, 255, 255), (0, 0), mask)
    img.save(OUT, optimize=True)


if __name__ == "__main__":
    main()
