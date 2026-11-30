"""Cut the speaker out of the on-stage photo (pointing at a screen) and render a 1-pixel ordered-dither
halftone in the deck's ink (#1E1E1E) on transparent, sized for the slide, like make-portrait.py.

The background here is mixed: a beige curtain and a cream wall (little colour for their brightness),
a blue TV screen, and the TV's black frame, which touches the fingertips. Dark pixels count as the
person only right of the TV; the person is the part connected to the shirt.

usage: python make-portrait-talk.py <photo> <out.png> <SHOW_W> [<preview.png>]
"""
import sys
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

src, out, SHOW_W = sys.argv[1], sys.argv[2], int(sys.argv[3])
preview = sys.argv[4] if len(sys.argv) > 4 else None

photo = Image.open(src).convert("RGB")
W0, H0 = photo.size

# The T-shirt print (a logo in a circle on the chest) is painted out: inside the circle every pixel that
# is not skin becomes the shirt's black, so the hand holding the microphone stays.
LOGO = (1150, 967, 168)           # centre x, centre y, radius, photo px
pa = np.asarray(photo).astype(float)
yy, xx = np.mgrid[0:H0, 0:W0]
in_logo = (xx - LOGO[0]) ** 2 + (yy - LOGO[1]) ** 2 < LOGO[2] ** 2
pl = 0.299 * pa[..., 0] + 0.587 * pa[..., 1] + 0.114 * pa[..., 2]
skin = ((pa[..., 0] - pa[..., 2]) > 30) & ((pa.max(-1) - pa.min(-1)) / np.maximum(pl, 1) > 0.28)
paint = in_logo & ~skin
pa[paint] = (4, 3, 3)
photo = Image.fromarray(pa.astype(np.uint8))
CROP = (140, 290, 1560, H0)       # outstretched hand to the far shoulder, hair to the bottom edge
TV_RIGHT = 252                    # x of the TV frame's right edge in the photo
# Everything under the outstretched arm and left of the body is curtain, wall plates and a cable. The
# shadowed curtain there is as warm as skin, so colour alone cannot tell; this outline marks it (photo px).
UNDER_ARM = [(0, 900), (240, 860), (330, 870), (450, 890), (560, 902), (690, 905), (700, 925), (870, 968), (885, 1373), (0, 1373)]
FADE = 0.0                        # the body stands on the slide's bottom edge: no fade

crop = photo.crop(CROP)
cw = SHOW_W
ch = round(cw * crop.size[1] / crop.size[0])
k = crop.size[0] / cw             # photo pixels per slide pixel
a = np.asarray(crop.resize((cw, ch), Image.LANCZOS)).astype(float)
R, G, B = a[..., 0], a[..., 1], a[..., 2]
lum = 0.299 * R + 0.587 * G + 0.114 * B
sat = a.max(-1) - a.min(-1)
ratio = sat / np.maximum(lum, 1)
xs = (np.arange(cw)[None, :] * k + CROP[0]).repeat(ch, 0)
over_tv = xs < TV_RIGHT

ys = (np.arange(ch)[:, None] * k + CROP[1]).repeat(cw, 1)
# Around the hand the curtain is almost colourless, so paler (lit, blurred) skin may count as hand.
HAND = (140, 600, 340, 880)
near_hand = (xs >= HAND[0]) & (xs < HAND[2]) & (ys >= HAND[1]) & (ys < HAND[3])
background = (lum > 90) & (ratio < np.where(near_hand, 0.15, 0.24))   # curtain, wall, door
background |= (B - R) > np.where(near_hand, 20, 35)                    # the screen
# Beside the body, under the sleeve, only the black shirt is the person.
background |= (xs >= 860) & (xs < 960) & (ys > 965) & (lum > 45)
background |= (xs >= 700) & (xs < 960) & (ys > 925) & (lum > 45)
background |= over_tv & (lum < 60)                # the TV frame
under = Image.new("L", (W0, H0), 0)
ImageDraw.Draw(under).polygon(UNDER_ARM, fill=255)
background |= np.asarray(under.crop(CROP).resize((cw, ch), Image.NEAREST)) > 0
person = ~background


def grow(seed, inside):
    cur = seed & inside
    while True:
        g = cur.copy()
        g[1:, :] |= cur[:-1, :]; g[:-1, :] |= cur[1:, :]
        g[:, 1:] |= cur[:, :-1]; g[:, :-1] |= cur[:, 1:]
        g &= inside
        if (g == cur).all():
            return cur
        cur = g


def blur_cut(mask, r, cut=128):
    return np.asarray(Image.fromarray((mask * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(r))) > cut


# close small gaps (bracelet, watch edge), smooth, keep the body connected to the shirt, fill holes
m = Image.fromarray((person * 255).astype(np.uint8))
m = m.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
person = blur_cut(np.asarray(m) > 0, 3.5)
seed = np.zeros_like(person); seed[int(ch * 0.85), int(cw * 0.75)] = True   # the shirt, low right
person = grow(seed, person)
edge = np.zeros_like(person); edge[0, :] = True; edge[:, 0] = True; edge[:, -1] = True
person = ~grow(edge, ~person)
person = np.asarray(Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.MinFilter(3))) > 0

# tone: the shirt is black, so it stays dense; skin and hair carry the detail
gray = Image.fromarray(lum.clip(0, 255).astype(np.uint8)).filter(ImageFilter.UnsharpMask(radius=3, percent=150, threshold=2))
L = np.asarray(gray).astype(float)
inside = L[person]
# stretch over the skin and hair only (the black shirt would flatten them into grey)
lo, hi = 35.0, np.percentile(inside, 99.5)
dark = (1 - ((L - lo) / (hi - lo)).clip(0, 1)) ** 1.35
dark = np.minimum(dark, 0.80)                     # leave some pink in the black shirt, like the blob's core
rim = 1 - np.asarray(Image.fromarray((person * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(10))).astype(float) / 255
dark = np.maximum(dark, 0.12).clip(0, 1)   # a light floor; no extra ring at the edge (it read as noise)

bayer = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]) / 16 + 1 / 32
thr = np.tile(bayer, (ch // 4 + 1, cw // 4 + 1))[:ch, :cw]
ink = (dark > thr) & person

rgba = np.zeros(ink.shape + (4,), np.uint8)
rgba[ink] = (30, 30, 30, 255)
img = Image.fromarray(rgba)
img.save(out, optimize=True)
print(out, img.size, "slide px per photo px", round(1 / k, 4))

if preview:
    pv = Image.new("RGBA", img.size, (243, 134, 161, 255))
    pv.alpha_composite(img)
    pv.convert("RGB").save(preview)
