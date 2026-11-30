"""Cut the person out of a photo on a plain wall and render a 2x2-dot ordered-dither halftone in the
deck's ink (#1E1E1E) on transparent, like deck/assets/dither-blob.png.

usage: python portrait.py <photo> <out.png> [<preview.png>]
"""
import sys
import numpy as np
from PIL import Image, ImageFilter

src, out = sys.argv[1], sys.argv[2]
preview = sys.argv[3] if len(sys.argv) > 3 else None

photo = Image.open(src).convert("RGB")
W0, H0 = photo.size
# Head and shoulders down to the bottom edge; a little wall on each side.
crop = photo.crop((40, 280, W0, H0))

CELL = 2                      # one dot is 2x2 pixels, as in the existing halftones
NATIVE_W = 934                # shown at 560 px wide on the slide (scale 0.6, like the blob)
cw = NATIVE_W // CELL
ch = round(cw * crop.size[1] / crop.size[0])
small = np.asarray(crop.resize((cw, ch), Image.LANCZOS)).astype(float)
R, G, B = small[..., 0], small[..., 1], small[..., 2]
lum = 0.299 * R + 0.587 * G + 0.114 * B
sat = small.max(-1) - small.min(-1)

# 1. Wall: bright, unsaturated and not bluish (the shirt is bluish white).
wallish = (lum > 150) & (sat < 36) & ((B - R) < 7)
# 2. Keep only wall connected to the border (grow from the border inside `wallish`).
wall = np.zeros_like(wallish)
wall[0, :] = wallish[0, :]; wall[:, 0] = wallish[:, 0]; wall[:, -1] = wallish[:, -1]
while True:
    grown = wall.copy()
    grown[1:, :] |= wall[:-1, :]; grown[:-1, :] |= wall[1:, :]
    grown[:, 1:] |= wall[:, :-1]; grown[:, :-1] |= wall[:, 1:]
    grown &= wallish
    if (grown == wall).all():
        break
    wall = grown
person = ~wall
# 3. Smooth the outline: blur the mask and cut at the middle (closes specks, rounds jaggies).
m = Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(2.2))
person = np.asarray(m) > 128
# keep the biggest blob: drop islands by growing from the image centre bottom
seed = np.zeros_like(person); seed[-1, cw // 2] = True
keep = seed & person
while True:
    g = keep.copy()
    g[1:, :] |= keep[:-1, :]; g[:-1, :] |= keep[1:, :]
    g[:, 1:] |= keep[:, :-1]; g[:, :-1] |= keep[:, 1:]
    g &= person
    if (g == keep).all():
        break
    keep = g
person = keep

# 4. Tone: darkness inside the person, stretched, with edges sharpened so the face reads.
gray = Image.fromarray(lum.clip(0, 255).astype(np.uint8)).filter(ImageFilter.UnsharpMask(radius=3, percent=160, threshold=2))
L = np.asarray(gray).astype(float)
inside = L[person]
lo, hi = np.percentile(inside, 2), np.percentile(inside, 99)
dark = 1 - ((L - lo) / (hi - lo)).clip(0, 1)
dark = dark ** 0.85
# A soft rim just inside the outline, so a white shirt still reads against pink.
rim_src = Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(10))
rim = 1 - np.asarray(rim_src).astype(float) / 255      # 0 deep inside, rising toward the edge
dark = np.maximum(dark, 0.16 + 0.55 * rim)              # a floor plus the rim
dark = dark.clip(0, 1)

# 5. Ordered dither (Bayer 4x4) on the cell grid.
bayer = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]) / 16 + 1 / 32
thr = np.tile(bayer, (ch // 4 + 1, cw // 4 + 1))[:ch, :cw]
ink = (dark > thr) & person

big = np.kron(ink.astype(np.uint8), np.ones((CELL, CELL), np.uint8)).astype(bool)
rgba = np.zeros(big.shape + (4,), np.uint8)
rgba[big] = (30, 30, 30, 255)
Image.fromarray(rgba).save(out, optimize=True)
print(out, Image.fromarray(rgba).size, f"ink {big.mean():.2%}")

if preview:
    pink = np.zeros_like(rgba); pink[...] = (242, 125, 155, 255)  # close to --pink, for a look only
    pv = Image.fromarray(pink); pv.alpha_composite(Image.fromarray(rgba))
    pv.convert("RGB").save(preview)
