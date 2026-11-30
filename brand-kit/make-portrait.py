"""Cut the person out of a photo on a plain wall and render a 1-pixel-dot ordered-dither halftone in the
deck's ink (#1E1E1E) on transparent, like deck/assets/dither-blob.png.

The PNG is made at the size it is shown on the 1920x1080 slide, so the dots are not resampled
(resampled dots make a visible grid pattern). The bottom dissolves into the background.

usage: python make-portrait.py <photo> <out.png> [<preview.png>]
"""
import sys
import numpy as np
from PIL import Image, ImageFilter

src, out = sys.argv[1], sys.argv[2]
preview = sys.argv[3] if len(sys.argv) > 3 else None

photo = Image.open(src).convert("RGB")
W0, H0 = photo.size
CROP = (60, 300, W0 - 20, 1560)   # head and shoulders to mid chest
SHOW_W = 600                      # width on the slide, in slide pixels
CELL = 1                          # one dot is one slide pixel, about what dither-blob.png shows at its scale
FADE = 0.30                       # the bottom 30% dissolves

crop = photo.crop(CROP)
cw = SHOW_W // CELL
ch = round(cw * crop.size[1] / crop.size[0])
small = np.asarray(crop.resize((cw, ch), Image.LANCZOS)).astype(float)
R, G, B = small[..., 0], small[..., 1], small[..., 2]
lum = 0.299 * R + 0.587 * G + 0.114 * B
sat = small.max(-1) - small.min(-1)
ratio = sat / np.maximum(lum, 1)

# 1. Wall, shadow included: bright enough, little colour for its brightness, not bluish (the shirt is
#    bluish white). Skin is about 0.6 saturation per brightness, the warm shadow by the jaw about 0.15.
wallish = (lum > 140) & (ratio < 0.24) & ((B - R) < 7)


def grow(seed, inside):
    """Everything in `inside` connected to `seed` (4-neighbour flood fill on the grid)."""
    cur = seed & inside
    while True:
        g = cur.copy()
        g[1:, :] |= cur[:-1, :]; g[:-1, :] |= cur[1:, :]
        g[:, 1:] |= cur[:, :-1]; g[:, :-1] |= cur[:, 1:]
        g &= inside
        if (g == cur).all():
            return cur
        cur = g


border = np.zeros_like(wallish)
border[0, :] = True; border[:, 0] = True; border[:, -1] = True
person = ~grow(border, wallish)

# 2. Smooth the outline, pull it in by about one dot, keep the one body touching the bottom.
m = Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(3))
person = np.asarray(m) > 150
person = np.asarray(Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.MinFilter(5))) > 0
seed = np.zeros_like(person); seed[-1, :] = True
person = grow(seed, person)
# fill holes (eyes, collar shadows that touched no border)
person = ~grow(border | np.pad(np.zeros((ch - 1, cw), bool), ((0, 1), (0, 0))), ~person)

# 3. Tone: darkness inside the person, stretched, edges sharpened so the face reads.
gray = Image.fromarray(lum.clip(0, 255).astype(np.uint8)).filter(ImageFilter.UnsharpMask(radius=3, percent=150, threshold=2))
L = np.asarray(gray).astype(float)
inside = L[person]
lo, hi = np.percentile(inside, 2), np.percentile(inside, 99)
dark = (1 - ((L - lo) / (hi - lo)).clip(0, 1)) ** 0.85
rim = 1 - np.asarray(Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(12))).astype(float) / 255
dark = np.maximum(dark, 0.16 + 0.55 * rim).clip(0, 1)
# the bottom dissolves: density falls to nothing over the last FADE of the height
y = np.linspace(0, 1, ch)[:, None]
dark = dark * ((1 - y) / FADE).clip(0, 1)

# 4. Ordered dither (Bayer 4x4) on the dot grid.
bayer = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]) / 16 + 1 / 32
thr = np.tile(bayer, (ch // 4 + 1, cw // 4 + 1))[:ch, :cw]
ink = (dark > thr) & person

big = np.kron(ink.astype(np.uint8), np.ones((CELL, CELL), np.uint8)).astype(bool)
rgba = np.zeros(big.shape + (4,), np.uint8)
rgba[big] = (30, 30, 30, 255)
img = Image.fromarray(rgba)
img.save(out, optimize=True)
print(out, img.size)

if preview:
    pv = Image.new("RGBA", img.size, (243, 134, 161, 255))   # --pink
    pv.alpha_composite(img)
    pv.convert("RGB").resize((img.size[0] * 2, img.size[1] * 2), Image.NEAREST).save(preview)
