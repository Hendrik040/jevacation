import numpy as np
from PIL import Image, ImageFilter
import sys
out = sys.argv[1]
rng = np.random.default_rng(7)

# 8x8 Bayer matrix for ordered 1-bit dithering
def bayer(n):
    m = np.array([[0, 2], [3, 1]])
    while m.shape[0] < n:
        m = np.block([[4*m, 4*m+2], [4*m+3, 4*m+1]])
    return m / m.size
B = bayer(8)

def dither(field, scale=2):
    h, w = field.shape
    thr = np.tile(B, (h//8+1, w//8+1))[:h, :w]
    on = field > thr
    img = np.zeros((h, w, 4), np.uint8)
    img[on] = [30, 30, 30, 255]
    im = Image.fromarray(img, 'RGBA')
    return im.resize((w*scale, h*scale), Image.NEAREST)

# 1) Dithered blob: soft organic mass, dense in the middle, fading out
h, w = 300, 400
y, x = np.mgrid[0:h, 0:w]
f = np.zeros((h, w))
for cx, cy, r, a in [(150, 170, 120, 1.0), (260, 140, 90, 0.8), (300, 230, 70, 0.6)]:
    f += a * np.exp(-(((x-cx)**2 + (y-cy)**2) / (2*r*r)))
f = f / f.max()
f = np.clip(f*1.2 - 0.12 + rng.normal(0, 0.05, f.shape), 0, 1) ** 1.3
dither(f).save(f'{out}/dither-blob.png', optimize=True)

# 2) Dither ramp: horizontal fade, for slide edges and footers
h, w = 60, 480
ramp = np.tile(np.linspace(1, 0, w), (h, 1)) ** 1.6
dither(ramp).save(f'{out}/dither-ramp.png', optimize=True)

# 3) Sky wash: grainy magenta and blue clouds over white, faded to white at the bottom
h, w = 540, 960
def noise(scale):
    small = rng.random((h//scale+2, w//scale+2))
    im = Image.fromarray((small*255).astype(np.uint8)).resize((w, h), Image.BICUBIC)
    return np.asarray(im, float) / 255
n = 0.6*noise(120) + 0.3*noise(48) + 0.1*noise(16)
n = (n - n.min()) / (n.max() - n.min())
magenta = np.array([232, 96, 196], float)
pink = np.array([243, 134, 161], float)
blue = np.array([140, 182, 226], float)
white = np.array([254, 254, 254], float)
t = n[..., None]
col = np.where(t > 0.55, blue*(t-0.55)/0.45 + pink*(1-(t-0.55)/0.45),
               pink*(t/0.55) + magenta*(1-t/0.55))
fade = np.clip((np.linspace(0, 1, h) - 0.35) / 0.6, 0, 1)[:, None, None] ** 1.2
col = col*(1-fade) + white*fade
col += rng.normal(0, 9, col.shape)          # film grain
col = np.clip(col, 0, 255).astype(np.uint8)
Image.fromarray(col, 'RGB').save(f'{out}/sky-wash.jpg', quality=86)

# 4) Pink dot grid tile (the fine dotted ground on their pink sections)
tile = np.zeros((8, 8, 4), np.uint8); tile[3, 3] = [30, 30, 30, 90]
Image.fromarray(tile, 'RGBA').resize((16, 16), Image.NEAREST).save(f'{out}/dot-grid.png')
print('ok')
