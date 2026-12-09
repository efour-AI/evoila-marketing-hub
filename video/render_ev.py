"""
B10.36 Animation creator renderer (claude/prompt-b10-36-talking-head-animator.md).

Turns a plain talking-head clip, its timed words and a scene plan into a
branded 1080x1920 video. Kevin's hand-made sample (claude/talking-head-renderer-v1.py,
2026-11-12) was one look; Kevin (same evening): "They don't all need to be
this way... I'd almost want them all to be different." So every video gets a
look (plan.look, picked in lib/social/animation-core.ts):

  layout      where the speaker sits: top (the sample), corner_br (small bubble
              bottom right), corner_tl (top left, name beside it), split (video
              across the top half), full (full screen, scenes over the speaker)
  background  glow (the sample), sweep, ember: all the website's navy and orange
  skin        light or glass cards
  captions    pill (the sample), bold, underline
  motion      how scenes come in: rise, slide, zoom
  style       how each scene animates: classic (the sample), kinetic (words drop
              and slam, bars fill, a shine on the button), minimal (typewriter
              headlines, thin lines, a highlight box), depth (3D: each scene flips
              in on a turning card and sways, Kevin's right-fit video, 2026-12-02)

With animated scenes, layout "bubble" is the moving bubble over scenes: up in a
top corner while a scene plays, big in the middle between scenes (look["_mb"]).

Scenes are drawn on a virtual 1080x760 stage and placed into the layout's stage
box through Stage (offset and scale), so every template works in every layout.

    python3 render.py face  <source.mp4> <out.json>      # where the face is
    python3 render.py render <job.json>                  # the video
    python3 render.py frames <job.json> <t1> <t2> ...    # still frames (checking)

job.json: {source, duration, words:[{word,start,end}], plan:{look, scenes:[...]},
name_tag, face:{w,h,face:{cx,cy,fs}|null}, out, poster, workers}

Frames are drawn with Pillow in several processes at once (one per CPU) and
joined with the clip's sound by ffmpeg. Draw on RGB images only: on an RGBA
image Pillow replaces pixels instead of blending, which leaves ghost shapes.
"""
import json
import math
import os
import random
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")

W, H, FPS = 1080, 1920, 30

# Website colors (warm): navy background, orange accents, green only for fit chips.
INK = (31, 21, 52)  # evoila violet #1F1534
BRAND = (52, 34, 96)  # lighter violet for the gradient
TINT = (246, 240, 235)
ACC = (0, 117, 228)  # evoila blue #0075E4 (buttons, white text)
HOT = (11, 215, 161)  # evoila green #0BD7A1 (accent words, rings)
GLOW = (11, 255, 190)  # mint #0BFFBE
CREAM = (246, 240, 235)  # cream #F6F0EB
PRESS = (13, 9, 181)  # indigo #0D09B5
GREEN = (11, 215, 161)
GREY = (120, 110, 140)
WHITE = (255, 255, 255)

FONT_FILES = {
    "B": "lexend-deca-latin-800-normal.woff",
    "b": "lexend-deca-latin-700-normal.woff",
    "m": "lexend-deca-latin-600-normal.woff",
    "s": "lexend-deca-latin-500-normal.woff",
    "c": "lexend-deca-latin-600-normal.woff",
    "x": "ibm-plex-mono-latin-600-normal.woff",
}
_FONTS = {}
_FONT_KEY = {}


def font(kind, size):
    size = max(10, int(round(size)))
    k = (kind, size)
    if k not in _FONTS:
        f = ImageFont.truetype(os.path.join(HERE, "fonts", FONT_FILES[kind]), size)
        _FONTS[k] = f
        _FONT_KEY[id(f)] = k
    return _FONTS[k]


_MEASURE = ImageDraw.Draw(Image.new("RGB", (8, 8)))


def tlen(txt, f):
    return _MEASURE.textlength(txt, font=f)


def fit(txt, kind, size, maxw, floor=24):
    s = size
    while s > floor and tlen(txt, font(kind, s)) > maxw:
        s -= 2
    return font(kind, s)


def clamp(x, a=0.0, b=1.0):
    return max(a, min(b, x))


def prog(t, a, b):
    return clamp((t - a) / (b - a)) if b > a else (1.0 if t >= b else 0.0)


def eo(x):
    return 1 - (1 - x) ** 3


def eob(x):
    if x <= 0:
        return 0.0
    c = 1.70158
    x -= 1
    return 1 + (c + 1) * x ** 3 + c * x ** 2


def lerp(a, b, x):
    return a + (b - a) * x


def rgba(c, a):
    return (c[0], c[1], c[2], int(255 * clamp(a)))


# ---------------------------------------------------------------- looks
LAYOUTS = ["top", "corner_br", "corner_tl", "split", "full", "split_screen", "side", "bubble"]
BACKGROUNDS = ["glow", "sweep", "ember"]
SKINS = ["light", "glass"]
CAPTIONS = ["pill", "bold", "underline"]
MOTIONS = ["rise", "slide", "zoom"]
STYLES = ["classic", "kinetic", "minimal", "depth"]
SPOTS = ["right", "left", "center"]
JOINS = ["cut", "fade", "slide"]
DEFAULT_LOOK = {"layout": "top", "background": "glow", "skin": "light", "captions": "pill", "motion": "rise", "style": "classic", "spot": "right", "joins": "fade"}


def look_of(job):
    lk = dict(DEFAULT_LOOK)
    lk.update({k: v for k, v in (job.get("plan", {}).get("look") or {}).items() if v})
    for k, opts in (("layout", LAYOUTS), ("background", BACKGROUNDS), ("skin", SKINS), ("captions", CAPTIONS), ("motion", MOTIONS), ("style", STYLES), ("spot", SPOTS), ("joins", JOINS)):
        if lk[k] not in opts:
            lk[k] = DEFAULT_LOOK[k]
    if is_cutaways(job) and lk["layout"] != "bubble":
        lk["layout"] = "full"
    # The moving bubble over animated scenes (not over the app, slides or a video), and over your
    # own clips (Show something, Kevin 2026-12-02: the bubble talks while the clip plays).
    lk["_mb"] = lk["layout"] == "bubble" and ((job.get("backdrop") or {}).get("kind") or "scenes") in ("scenes", "cutaways")
    return lk


# Where things go in each layout. Bubble: center and diameter. Box: the speaker's
# rectangle. Stage: where the virtual 1080x760 stage lands (x, y, scale). cap_y: captions.
GEOM = {
    "top": {"bubble": (540, 470, 540), "tag": "below", "stage": (0, 880, 1.0), "cap_y": 1610, "logo": (60, 64)},
    "corner_br": {"bubble": (842, 1440, 330), "tag": "below", "stage": (0, 290, 1.0), "cap_y": 1120, "logo": (60, 64)},
    "corner_tl": {"bubble": (215, 330, 290), "tag": "right", "stage": (0, 610, 1.0), "cap_y": 1450, "logo": (W - 60, 64)},
    "split": {"box": (60, 170, 960, 720), "tag": "inside", "stage": (54, 935, 0.9), "cap_y": 1640, "logo": (60, 64)},
    "full": {"box": (0, 0, W, H), "tag": "top", "stage": (54, 930, 0.9), "cap_y": 1650, "logo": (60, 64)},
    # B10.38: B10.4's Split screen (you on top, 1080x608) and Side by side (you on the left, 540 wide),
    # and the moving bubble for Over the app (its place and size come from bubble_at()).
    "split_screen": {"box": (0, 0, W, 608), "tag": "inside", "stage": (0, 800, 1.0), "cap_y": 470, "logo": (W - 60, 40)},
    "side": {"box": (0, 0, 540, H), "tag": "inside", "stage": (558, 640, 0.48), "cap_y": 1700, "logo": (574, 64)},
    "bubble": {"bubble": (835, 1440, 330), "tag": "below", "stage": (0, 560, 1.0), "cap_y": 1145, "logo": (60, 64)},
}

# B10.38 where the backdrop (the app, the post's slides, a video) goes in each layout.
AREA = {
    "split": (0, 930, W, 990),
    "split_screen": (0, 608, W, H - 608),
    "side": (540, 0, 540, H),
}


def area_of(layout):
    return AREA.get(layout, (0, 0, W, H))

# Card colors by skin.
SKIN = {
    "light": {"card": WHITE, "card_a": 1.0, "text": INK, "sub": GREY, "dull": (205, 198, 214), "mark_bg": CREAM, "mark_text": INK, "outline": None, "dot": BRAND},
    "glass": {"card": (48, 33, 84), "card_a": 0.86, "text": WHITE, "sub": (190, 180, 210), "dull": (66, 52, 100), "mark_bg": (58, 40, 100), "mark_text": WHITE, "outline": HOT, "dot": ACC},
}
SK = SKIN["light"]
ST = "classic"  # the animation style, set per frame from the look


# ---------------------------------------------------------------- the stage (offset + scale)
class Stage:
    """Draws on the frame as if it were the 1080-wide virtual stage: every point is moved and scaled."""

    def __init__(self, d, img, ox, oy, k):
        self.d, self.img, self.ox, self.oy, self.k = d, img, ox, oy, k

    def P(self, x, y):
        return (self.ox + x * self.k, self.oy + y * self.k)

    def box(self, b):
        x0, y0 = self.P(b[0], b[1])
        x1, y1 = self.P(b[2], b[3])
        return (x0, y0, x1, y1)

    def F(self, f):
        kind, size = _FONT_KEY[id(f)]
        return font(kind, size * self.k)

    def ellipse(self, b, **kw):
        self.d.ellipse(self.box(b), **kw)

    def rectangle(self, b, **kw):
        self.d.rectangle(self.box(b), **kw)

    def rounded_rectangle(self, b, r, **kw):
        if "width" in kw:
            kw["width"] = max(1, int(kw["width"] * self.k))
        self.d.rounded_rectangle(self.box(b), r * self.k, **kw)

    def line(self, pts, fill=None, width=1):
        flat = []
        for i in range(0, len(pts), 2):
            flat += list(self.P(pts[i], pts[i + 1]))
        self.d.line(flat, fill=fill, width=max(1, int(width * self.k)))

    def polygon(self, pts, **kw):
        self.d.polygon([self.P(x, y) for x, y in pts], **kw)

    def text(self, xy, txt, font=None, fill=None):
        self.d.text(self.P(*xy), txt, font=self.F(font), fill=fill)

    def paste(self, rgba_img, xy):
        im = rgba_img
        if self.k != 1:
            im = im.resize((max(1, int(im.width * self.k)), max(1, int(im.height * self.k))), Image.LANCZOS)
        x, y = self.P(*xy)
        self.img.paste(im, (int(x), int(y)), im)


def text_c(d, cx, y, txt, f, col):
    d.text((cx - tlen(txt, f) / 2, y), txt, font=f, fill=col)


def card(d, x, y, w, h, a=1.0, fill=None, r=24):
    d.rounded_rectangle((x, y, x + w, y + h), r, fill=rgba(fill or SK["card"], a * SK["card_a"]))
    if SK["outline"]:
        d.rounded_rectangle((x, y, x + w, y + h), r, outline=rgba(SK["outline"], a * 0.8), width=3)


def chip(d, x, y, txt, col, a, f=None, tc=WHITE):
    f = f or font("m", 28)
    tw = tlen(txt, f)
    d.rounded_rectangle((x, y, x + tw + 30, y + 46), 23, fill=rgba(col, a))
    d.text((x + 15, y + 7), txt, font=f, fill=rgba(tc, a))
    return tw + 30


def tick(d, x, y, size, col, a, width=6):
    d.line((x, y + size * 0.5, x + size * 0.35, y + size * 0.85, x + size, y), fill=rgba(col, a), width=width)


# ---------------------------------------------------------------- background
SM = 4
ys, xs = np.mgrid[0 : H // SM, 0 : W // SM].astype(np.float32)
_v = ys / (H // SM)
_u = xs / (W // SM)


def _base(kind):
    if kind == "sweep":  # diagonal: brand top-left to ink bottom-right
        v = np.clip(_u * 0.45 + _v * 0.75, 0, 1)
    elif kind == "ember":  # darker at the top, warmer at the bottom
        v = np.clip(1 - _v * 0.9, 0, 1) * 0.85 + 0.15
    else:
        v = _v
    out = np.zeros(v.shape + (3,), np.float32)
    for i in range(3):
        out[..., i] = BRAND[i] * (1 - v) + INK[i] * v
    return out


_BASES = {}


def glow_small(cx, cy, r):
    return np.exp(-(((xs - cx / SM) ** 2 + (ys - cy / SM) ** 2) / (2 * (r / SM) ** 2)))


def _stripes(direction, alpha):
    st = Image.new("RGBA", (W * 2, H * 2), (0, 0, 0, 0))
    sd = ImageDraw.Draw(st)
    for k in range(-40, 40):
        x0 = k * 140
        if direction > 0:
            sd.polygon([(x0, 0), (x0 + 36, 0), (x0 + 36 + H * 2, H * 2), (x0 + H * 2, H * 2)], fill=(11, 215, 161, alpha))
        else:
            sd.polygon([(x0 + H * 2, 0), (x0 + H * 2 + 36, 0), (x0 + 36, H * 2), (x0, H * 2)], fill=(11, 215, 161, alpha))
    return st


_STRIPES = {}


def background(t, kind):
    if kind not in _BASES:
        _BASES[kind] = _base(kind)
    base = _BASES[kind]
    if kind == "sweep":
        g1 = glow_small(160 + 90 * math.sin(t * 0.3), 260 + 70 * math.cos(t * 0.33), 380)
        g2 = glow_small(940 + 90 * math.cos(t * 0.25), 1650 + 90 * math.sin(t * 0.31), 480)
        g = np.stack([g1 * HOT[i] * 0.45 + g2 * ACC[i] * 0.55 for i in range(3)], -1)
        sdir, sa = -1, 14
    elif kind == "ember":
        g1 = glow_small(540 + 160 * math.sin(t * 0.22), 2000, 760)
        g2 = glow_small(900 + 80 * math.cos(t * 0.3), 420 + 60 * math.sin(t * 0.27), 300)
        g = np.stack([g1 * ACC[i] * 0.75 + g2 * HOT[i] * 0.3 for i in range(3)], -1)
        sdir, sa = 0, 0
    else:
        g1 = glow_small(880 + 120 * math.sin(t * 0.35), 300 + 80 * math.cos(t * 0.3), 420)
        g2 = glow_small(120 + 100 * math.cos(t * 0.27), 1500 + 120 * math.sin(t * 0.33), 520)
        g = np.stack([g1 * HOT[i] * 0.55 + g2 * ACC[i] * 0.45 for i in range(3)], -1)
        sdir, sa = 1, 10
    small = np.clip(base + g * 0.55, 0, 255).astype(np.uint8)
    img = Image.fromarray(small, "RGB").resize((W, H), Image.BILINEAR)
    if sa:
        key = (sdir, sa)
        if key not in _STRIPES:
            _STRIPES[key] = _stripes(sdir, sa)
        off = int((t * 40) % 140) * sdir
        layer = _STRIPES[key].crop((off + 400, 200, off + 400 + W, 200 + H))
        img.paste(layer, (0, 0), layer)
    return img


_logo = Image.open(os.path.join(HERE, "white_logo.png")).convert("RGBA")
_bb = _logo.getbbox()
if _bb:
    _logo = _logo.crop(_bb)
LOGO = _logo.resize((max(1, int(_logo.width * 44 / _logo.height)), 44), Image.LANCZOS)


# ---------------------------------------------------------------- speaker pieces
def ring_image(size, ring):
    rs = size + 2 * ring
    rg = np.zeros((rs, rs, 4), np.uint8)
    y2, x2 = np.mgrid[0:rs, 0:rs]
    ang = (np.arctan2(y2 - rs / 2, x2 - rs / 2) + np.pi) / (2 * np.pi)
    for i, (c1, c2) in enumerate(zip(HOT, PRESS)):
        rg[..., i] = (c1 * (1 - ang) + c2 * ang).astype(np.uint8)
    m = Image.new("L", (rs * 2, rs * 2), 0)
    ImageDraw.Draw(m).ellipse((0, 0, rs * 2 - 1, rs * 2 - 1), fill=255)
    rg[..., 3] = np.asarray(m.resize((rs, rs), Image.LANCZOS))
    return Image.fromarray(rg, "RGBA")


def circle_mask(size):
    m = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(m).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    return m.resize((size, size), Image.LANCZOS)


def round_mask(w, h, r):
    m = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), r * 2, fill=255)
    return m.resize((w, h), Image.LANCZOS)


def shadow_for(w, h, r, blur=32):
    sh = Image.new("RGBA", (w + 200, h + 200), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((100, 120, 100 + w, 120 + h), r, fill=(0, 0, 0, 150))
    return sh.filter(ImageFilter.GaussianBlur(blur))


_PIECES = {}


def pieces(layout, dd=None):
    """Masks, ring and shadow for a layout, made once per process."""
    key = (layout, dd)
    if key in _PIECES:
        return _PIECES[key]
    g = GEOM[layout]
    p = {}
    if "bubble" in g:
        dd = dd or g["bubble"][2]
        ring = max(10, dd // 30)
        p.update(mask=circle_mask(dd), ring=ring_image(dd, ring), ring_w=ring, shadow=shadow_for(dd, dd, dd // 2))
    elif layout == "split":
        _, _, w, h = g["box"]
        p.update(mask=round_mask(w, h, 44), shadow=shadow_for(w, h, 44))
    elif layout == "full":
        # Navy over the speaker so scenes and captions read. B10.44b (Kevin, Nov 13: "the gradient
        # covers my face and it doesn't see me talking"): the face stays clear down to the chin
        # (dd = the chin's height on the frame), then the navy comes in below it.
        chin = dd or int(H * 0.45)
        v = np.arange(H, dtype=np.float32)[:, None]
        a = np.clip(0.06 + 0.76 * np.clip((v - chin) / 170, 0, 1), 0, 0.82)
        ov = np.zeros((H, W, 4), np.uint8)
        ov[..., 0], ov[..., 1], ov[..., 2] = INK
        ov[..., 3] = (np.repeat(a, W, 1) * 255).astype(np.uint8)
        p.update(tint=Image.fromarray(ov, "RGBA"))
    _PIECES[key] = p
    return p


FULL = {"chin": None, "job": None}


def fit_full(job):
    """B10.44b full screen: where the speaker's chin lands on the frame, and the stage and captions
    moved below it so no scene covers the face or mouth. Same answer for every frame of a job."""
    key = id(job)
    if FULL["job"] == key:
        return
    FULL["job"] = key
    info = job.get("face") or {}
    face = info.get("face")
    base = {"box": (0, 0, W, H), "tag": "top", "stage": (54, 930, 0.9), "cap_y": 1650, "logo": (60, 64)}
    if is_cutaways(job):
        # Cutaways (Kenneth's hand-cut video): the speaker plain, captions up where the platforms'
        # buttons don't reach, the end card above them. A light shade only behind the captions.
        FULL["chin"] = None
        GEOM["full"] = {**base, "stage": ((W - 1080 * 0.75) / 2, 860, 0.75), "cap_y": CUT_CAP_Y}
        return
    if not face:
        FULL["chin"] = None
        GEOM["full"] = base
        return
    x, y, cw, ch = crop_for(job, "full")
    k = H / max(1, ch)
    chin = int((face["cy"] + face["fs"] * 0.5 - y) * k)
    FULL["chin"] = max(500, min(H - 400, chin))
    top = max(930, FULL["chin"] + 30)
    cap_y = 1650 if top <= 1000 else 1690
    # The stage's words sit in its top ~680 of 760: scale to fit between the chin and the captions.
    sc = max(0.5, min(0.9, (cap_y - 30 - top) / 680))
    GEOM["full"] = {**base, "stage": ((W - 1080 * sc) / 2, top, sc), "cap_y": cap_y}


CUT_CAP_Y = 1400


def is_cutaways(job):
    return ((job.get("backdrop") or {}).get("kind")) == "cutaways"


_CUT = {}


def cut_shade():
    """Cutaways: a soft navy fade at the bottom so the captions read on any clip (the face stays clear)."""
    if "s" not in _CUT:
        v = np.arange(H, dtype=np.float32)[:, None]
        a = np.clip((v - 1180) / 520, 0, 1) ** 1.4 * 0.45
        ov = np.zeros((H, W, 4), np.uint8)
        ov[..., 0], ov[..., 1], ov[..., 2] = INK
        ov[..., 3] = (np.repeat(a, W, 1) * 255).astype(np.uint8)
        _CUT["s"] = Image.fromarray(ov, "RGBA")
    return _CUT["s"]


def cut_now(job, t):
    """The cutaway playing at t, or None (the speaker is on screen)."""
    for c in (job.get("backdrop") or {}).get("cuts") or []:
        if float(c["start"]) <= t < float(c["end"]):
            return c
    return None


def bubble_size(look):
    if look.get("_mb"):
        return MB_HEAD  # drawn at its biggest and shrunk for the corners
    return 420 if look.get("spot") == "center" else 330


def head_size(layout, look=None):
    g = GEOM[layout]
    if layout == "bubble":
        dd = bubble_size(look or DEFAULT_LOOK)
        return dd, dd
    if "bubble" in g:
        return g["bubble"][2], g["bubble"][2]
    return g["box"][2], g["box"][3]


def crop_for(job, layout):
    """ffmpeg crop (x, y, w, h) on the source for this layout: around the face when we found one."""
    info = job.get("face") or {}
    fw, fh = info.get("w") or 1080, info.get("h") or 1920
    face = info.get("face")
    tw, th = head_size(layout, look_of(job))
    aspect = tw / th
    bubble = "bubble" in GEOM[layout]
    if face and bubble:
        cw = ch = min(fw, fh, face["fs"] * 2.3)
        cx, cy = face["cx"], face["cy"] + face["fs"] * 0.18
    else:
        # The biggest box of the right shape, centered on the face (or the upper middle).
        cw = min(fw, fh * aspect)
        ch = cw / aspect
        if face:
            cx, cy = face["cx"], face["cy"] + ch * 0.12
        else:
            cx, cy = fw / 2, fh * 0.42
    x = clamp(cx - cw / 2, 0, max(0, fw - cw))
    y = clamp(cy - ch / 2, 0, max(0, fh - ch))
    ev = lambda n: int(n) - int(n) % 2
    return ev(x), ev(y), max(2, ev(cw)), max(2, ev(ch))


def head_frames(job, layout, start, count):
    tw, th = head_size(layout, look_of(job))
    if job.get("no_speaker") or not job.get("source"):
        # B10.38 an app-only how-to: no one on screen.
        for _ in range(count):
            yield None
        return
    x, y, w, h = crop_for(job, layout)
    p = subprocess.Popen(
        [FFMPEG, "-v", "error", "-ss", f"{start:.3f}", "-i", job["source"], "-vf", f"crop={w}:{h}:{x}:{y},scale={tw}:{th},fps={FPS}",
         "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    last = Image.new("RGB", (tw, th), BRAND)
    n = 0
    while n < count:
        b = p.stdout.read(tw * th * 3)
        if len(b) < tw * th * 3:
            break
        last = Image.frombuffer("RGB", (tw, th), b).copy()
        yield last
        n += 1
    p.stdout.close()
    p.wait()
    while n < count:
        yield last
        n += 1


def name_tag(d, txt, x, y, a, size=30, center=True):
    f = font("m", size)
    tw = tlen(txt, f)
    pad = size * 0.95
    hgt = size * 2
    x0 = x - (tw / 2 + pad) if center else x
    d.rounded_rectangle((x0, y, x0 + tw + 2 * pad, y + hgt), hgt / 2, fill=rgba(ACC, a))
    d.text((x0 + pad, y + size * 0.38), txt, font=f, fill=rgba(WHITE, a))


def draw_speaker(img, d, t, head, job, look, at=None):
    if head is None:
        return
    layout = look["layout"]
    g = GEOM[layout]
    tag = job.get("name_tag", "evoila")
    na = prog(t, 0.6, 1.0)
    if "bubble" in g:
        cx, cy, dd = at if (layout == "bubble" and at) else g["bubble"]
        cx, cy = int(cx), int(cy)
        base = head.width  # the head comes at the layout's size; the moving bubble over scenes grows and shrinks it
        pc = pieces(layout, base)
        s = eob(prog(t, 0.0, 0.6)) * dd / base
        if s <= 0.02:
            return
        if look.get("_mb"):
            na *= clamp((dd - 400) / 120)  # the name only while the bubble is big (in a corner it would sit on the scene)
        sz = max(8, int(base * s))
        sh = pc["shadow"].resize((max(1, int(pc["shadow"].width * s)), max(1, int(pc["shadow"].height * s))))
        img.paste(sh, (int(cx - sh.width / 2), int(cy - sh.height / 2)), sh)
        hr = (base / 2 + pc["ring_w"] + 14 + 8 * math.sin(t * 2.2)) * s
        d.ellipse((cx - hr, cy - hr, cx + hr, cy + hr), outline=rgba(HOT, 0.35), width=4)
        rb = pc["ring"].rotate(-t * 40, resample=Image.BICUBIC)
        rs = int(pc["ring"].width * s)
        rb = rb.resize((rs, rs), Image.LANCZOS)
        img.paste(rb, (int(cx - rs / 2), int(cy - rs / 2)), rb)
        hi = head.resize((sz, sz)) if sz != base else head
        mk = pc["mask"].resize((sz, sz)) if sz != base else pc["mask"]
        img.paste(hi, (int(cx - sz / 2), int(cy - sz / 2)), mk)
        if na > 0.01:
            if g["tag"] == "right":
                name_tag(d, tag, cx + dd / 2 + 40, cy - 30, na, 28, center=False)
            else:
                size = 30 if dd >= 500 else 26
                y = cy + dd / 2 + (40 if dd >= 500 else 26)
                tw = tlen(tag, font("m", size)) + 2 * size * 0.95
                name_tag(d, tag, min(cx, W - 24 - tw / 2), y, na, size)
    elif layout in ("split_screen", "side"):
        # B10.4's layouts: you fill your part of the frame, an orange line where it meets the backdrop.
        x, y, w, h = g["box"]
        img.paste(head, (x, y))
        a = prog(t, 0.0, 0.5)
        if layout == "split_screen":
            d.rectangle((0, h - 5, W, h + 5), fill=rgba(ACC, a))
            if na > 0:
                name_tag(d, tag, 28, 28, na, 26, center=False)
        else:
            d.rectangle((w - 5, 0, w + 5, H), fill=rgba(ACC, a))
            if na > 0:
                name_tag(d, tag, 24, 150, na, 22, center=False)
    elif layout == "split":
        pc = pieces(layout)
        x, y, w, h = g["box"]
        a = prog(t, 0.0, 0.5)
        dy = 40 * (1 - eo(a))
        img.paste(pc["shadow"], (x - 100, int(y - 100 + dy)), pc["shadow"])
        hv = head if a >= 1 else Image.blend(Image.new("RGB", head.size, INK), head, a)
        img.paste(hv, (x, int(y + dy)), pc["mask"])
        d.rounded_rectangle((x, y + dy, x + w, y + h + dy), 44, outline=rgba(HOT, a), width=6)
        if na > 0:
            # Top left of the video: clips often carry their own caption bar along the bottom.
            name_tag(d, tag, x + 28, y + 28 + dy, na, 28, center=False)
    elif layout == "full" and is_cutaways(job):
        img.paste(head, (0, 0))
        if na > 0 and t < 6:
            # The name for the first few seconds, then just the speaker (as a hand-cut video would).
            name_tag(d, tag, 60, 150, na * (1 - prog(t, 5.4, 6.0)), 30, center=False)
    elif layout == "full":
        pc = pieces(layout, FULL["chin"])
        img.paste(head, (0, 0))
        img.paste(pc["tint"], (0, 0), pc["tint"])
        d.rectangle((0, 0, 14, H), fill=rgba(ACC, 0.9))
        if na > 0:
            name_tag(d, tag, 60, 150, na, 30, center=False)


# ---------------------------------------------------------------- scenes (virtual stage: 1080 wide, y from 0)
random.seed(7)
DOTS = [(99 + i * 42, 10 + j * 42, random.random()) for i in range(22) for j in range(9)]


def number_value(txt):
    try:
        return float(str(txt).replace(",", ""))
    except ValueError:
        return None


def fmt_like(n, sample):
    dec = len(sample.split(".")[1]) if "." in sample else 0
    return f"{n:,.{dec}f}" if "," in sample or n >= 10000 else f"{n:.{dec}f}"


def scene_counter(d, p, L, s, ao):
    if ST not in ("classic", "depth"):
        return counter_alt(d, p, L, s, ao)
    lit = prog(p, 0.0, L * 0.45)
    narrow = prog(p, L * 0.6, L * 0.85)
    for x, y, r in DOTS:
        keep = r < 0.05
        if r < lit:
            a = (0.9 if keep else 0.45) * (1 - narrow * (0 if keep else 0.8))
            col = HOT if (keep and narrow > 0) else (GLOW if r < 0.3 else TINT)
            rad = 7 + (6 * narrow if keep else 0)
        else:
            a, col, rad = 0.12, TINT, 4
        behind = 0.3 if 20 < y < 400 else 0.6  # dim behind the number so it reads
        d.ellipse((x - rad, y - rad, x + rad, y + rad), fill=rgba(col, a * ao * behind))
    a = prog(p, 0.0, 0.35) * ao
    raw = str(s.get("number", ""))
    val = number_value(raw)
    shown = fmt_like(val * eo(prog(p, 0.15, min(1.6, L * 0.5))), raw) if val is not None else raw
    full = f"{raw}{s.get('suffix', '')}"
    f = fit(full, "B", 210, 960)
    text_c(d, 540, 40, f"{shown}{s.get('suffix', '')}", f, rgba(WHITE, a))
    uw = tlen(full, f) * eo(prog(p, min(1.4, L * 0.45), min(1.9, L * 0.6)))
    d.rounded_rectangle((540 - uw / 2, 285, 540 + uw / 2, 299), 7, fill=rgba(HOT, a))
    lab = str(s.get("label", ""))
    text_c(d, 540, 330, lab, fit(lab, "s", 46, 960), rgba(CREAM, a * prog(p, 0.6, 1.1)))


def counter_alt(d, p, L, s, ao):
    raw = str(s.get("number", ""))
    val = number_value(raw)
    suf = str(s.get("suffix", ""))
    full = f"{raw}{suf}"
    f = fit(full, "B" if ST == "kinetic" else "b", 210, 960)
    run = eo(prog(p, 0.15, min(1.6, L * 0.5)))
    shown = fmt_like(val * run, raw) if val is not None else raw
    a = prog(p, 0.0, 0.3) * ao
    lab = str(s.get("label", ""))
    if ST == "kinetic":
        sc = lerp(0.6, 1.0, eob(prog(p, 0.0, 0.5)))
        big = font(_FONT_KEY[id(f)][0], _FONT_KEY[id(f)][1] * sc)
        text_c(d, 540, 40 + (1 - sc) * 120, f"{shown}{suf if run >= 1 else ''}", big, rgba(WHITE, a))
        # a thick bar that fills as it counts
        d.rounded_rectangle((120, 300, 960, 324), 12, fill=rgba(WHITE, a * 0.18))
        d.rounded_rectangle((120, 300, 120 + max(24, 840 * run), 324), 12, fill=rgba(HOT, a))
        if run >= 1:
            pop = eob(prog(p, min(1.6, L * 0.5), min(1.6, L * 0.5) + 0.3))
            d.ellipse((960 - 22 * pop, 312 - 22 * pop, 960 + 22 * pop, 312 + 22 * pop), fill=rgba(GLOW, a))
        text_c(d, 540, 350, lab, fit(lab, "b", 46, 960), rgba(CREAM, a * prog(p, 0.5, 0.9)))
    else:  # minimal
        text_c(d, 540, 60, f"{shown}{suf}", f, rgba(WHITE, a))
        lw = 700 * eo(prog(p, 0.2, 1.0))
        d.line((540 - lw / 2, 300, 540 + lw / 2, 300), fill=rgba(HOT, a), width=4)
        lf = fit(lab, "s", 44, 900)
        text_c(d, 540, 330, lab, lf, rgba(TINT, a * prog(p, 0.6, 1.1)))


def scene_question(d, p, L, s, ao):
    if ST == "kinetic":
        return question_drop(d, p, L, s, ao)
    if ST == "minimal":
        return question_type(d, p, L, s, ao)
    yq = 180 + 30 * (1 - eo(prog(p, 0, 0.45)))
    l1, l2 = str(s.get("line1", "")), str(s.get("line2", ""))
    f = fit(max(l1, l2, key=len), "B", 96, 980)
    text_c(d, 540, yq, l1, f, rgba(WHITE, prog(p, 0.0, 0.45) * ao))
    text_c(d, 540, yq + f.size * 1.18, l2, f, rgba(HOT, prog(p, 0.2, 0.65) * ao))


def words_line(d, cx, y, words, f, col, p, start, ao=1.0, step=0.09, drop=90):
    """One line of words, each dropping in with a bounce, centered on cx."""
    total = tlen(" ".join(words), f)
    x = cx - total / 2
    for i, w in enumerate(words):
        e = prog(p, start + i * step, start + i * step + 0.35)
        if e > 0:
            d.text((x, y - drop * (1 - eob(e))), w, font=f, fill=rgba(col, clamp(e * 1.6) * ao))
        x += tlen(w + " ", f)


def question_drop(d, p, L, s, ao):
    l1, l2 = str(s.get("line1", "")), str(s.get("line2", ""))
    f = fit(max(l1, l2, key=len), "B", 96, 980)
    w1 = l1.split()
    words_line(d, 540, 180, w1, f, WHITE, p, 0.0, ao)
    words_line(d, 540, 180 + f.size * 1.18, l2.split(), f, HOT, p, 0.12 + len(w1) * 0.09, ao)


def question_type(d, p, L, s, ao):
    l1, l2 = str(s.get("line1", "")), str(s.get("line2", ""))
    f = fit(max(l1, l2, key=len), "b", 88, 980)
    cps = 22.0  # letters a second
    n1 = int(p * cps)
    n2 = max(0, int((p - len(l1) / cps - 0.15) * cps))
    t1, t2 = l1[:n1], l2[:n2]
    y = 200
    x1 = 540 - tlen(l1, f) / 2
    x2 = 540 - tlen(l2, f) / 2
    d.text((x1, y), t1, font=f, fill=rgba(WHITE, ao))
    d.text((x2, y + f.size * 1.2), t2, font=f, fill=rgba(HOT, ao))
    on = int(p * 2.5) % 2 == 0
    if on and ao > 0.5:
        if n1 < len(l1) or not l2:
            cx, cy = x1 + tlen(t1, f) + 6, y
        else:
            cx, cy = x2 + tlen(t2, f) + 6, y + f.size * 1.2
        d.rectangle((cx, cy + f.size * 0.12, cx + 8, cy + f.size * 1.05), fill=rgba(HOT, ao))


def scene_cards(d, p, L, s, ao):
    title = str(s.get("title", ""))
    text_c(d, 540, 0, title, fit(title, "B", 76, 980), rgba(CREAM, ao * prog(p, 0, 0.4)))
    names = list(s.get("schools", []))[:3]
    tag = str(s.get("tag", "")) or "No reply"
    closer = str(s.get("closer", ""))
    t_mail, t_tag, t_drop = L * 0.22, L * 0.55, L * 0.82
    for i, name in enumerate(names):
        x = 75 + i * 320
        pin = prog(p, 0.2 + i * 0.15, 0.6 + i * 0.15)
        drop = eo(prog(p, t_drop + i * 0.08, t_drop + 0.6)) * 140 if closer else 0
        y = 160 + drop + 40 * (1 - eob(pin))
        dull = prog(p, t_tag, t_tag + 0.6)
        fill = tuple(int(lerp(c, g, dull)) for c, g in zip(SK["card"], SK["dull"]))
        ca = ao * pin * (1 - (prog(p, t_drop + 0.1, t_drop + 0.6) if closer else 0))
        if ca <= 0.01:
            continue
        card(d, x, y, 290, 300, ca, fill)
        d.ellipse((x + 105, y + 40, x + 185, y + 120), fill=rgba(SK["dot"], ca * (1 - dull * 0.6)))
        text_c(d, x + 145, y + 150, name, fit(name, "m", 30, 260, 18), rgba(SK["text"], ca))
        e = prog(p, t_mail + i * 0.3, t_mail + 0.7 + i * 0.3)
        if 0 < e < 1:
            ex = lerp(540, x + 145, eo(e))
            ey = lerp(640, y + 230, eo(e))
            sc = 1 - 0.4 * e
            ew, eh = 100 * sc, 66 * sc
            d.rectangle((ex - ew / 2, ey - eh / 2, ex + ew / 2, ey + eh / 2), fill=rgba(HOT, ao))
            d.line((ex - ew / 2, ey - eh / 2, ex, ey + 4, ex + ew / 2, ey - eh / 2), fill=rgba(WHITE, ao), width=4)
        if e >= 1:
            text_c(d, x + 145, y + 210, "Email sent", font("s", 28), rgba(SK["sub"], ca))
        nr = prog(p, t_tag + i * 0.12, t_tag + 0.3 + i * 0.12)
        if nr > 0:
            tf = fit(tag, "m", 28, 250, 18)
            chip(d, x + 145 - (tlen(tag, tf) + 30) / 2, y - 22, tag, PRESS, ca * nr, tf)
    if closer:
        gu = prog(p, t_drop + 0.35, t_drop + 0.75) * ao
        if gu > 0:
            text_c(d, 540, 300, closer, fit(closer, "B", 80, 980), rgba(WHITE, gu))


def scene_match(d, p, L, s, ao):
    labels = list(s.get("mark_labels", []))[:3]
    values = list(s.get("mark_values", []))[:3]
    m = eo(prog(p, 0.0, 0.6))
    my = lerp(-60, 0, m)
    d.rounded_rectangle((70, my, 1010, my + 170), 24, fill=rgba(SK["mark_bg"], ao * m))
    if SK["outline"]:
        d.rounded_rectangle((70, my, 1010, my + 170), 24, outline=rgba(SK["outline"], ao * m), width=3)
    d.text((100, my + 20), "YOUR PROFILE", font=font("m", 28), fill=rgba(HOT if SK["outline"] else ACC, ao * m))
    for k, (lab, val) in enumerate(zip(labels, values)):
        ra = ao * prog(p, 0.4 + k * 0.15, 0.7 + k * 0.15)
        x = 100 + k * 310
        d.text((x, my + 62), lab, font=fit(lab, "s", 28, 280, 18), fill=rgba(SK["sub"], ra))
        d.text((x, my + 96), val, font=fit(val, "b", 50, 280, 24), fill=rgba(SK["mark_text"], ra))
    t_arrow = min(1.6, L * 0.15)
    ar = eo(prog(p, t_arrow, t_arrow + 0.4))
    if ar > 0:
        y1 = lerp(185, 235, ar)
        d.line((540, 185, 540, y1), fill=rgba(HOT, ao), width=8)
        if ar > 0.9:
            d.polygon([(540, y1 + 22), (520, y1 - 2), (560, y1 - 2)], fill=rgba(HOT, ao))
    names = list(s.get("schools", []))[:3]
    levels = list(s.get("levels", []))[:3]
    t_cards = t_arrow + 0.3
    t_chip1, t_chip2, t_sent = L * 0.42, L * 0.52, L * 0.72
    for i, (nm, lv) in enumerate(zip(names, levels)):
        pp = eob(prog(p, t_cards + i * 0.35, t_cards + 0.55 + i * 0.35))
        ca = ao * prog(p, t_cards + i * 0.35, t_cards + 0.3 + i * 0.35)
        if ca <= 0.01:
            continue
        x = lerp(220, 70, pp)
        y = 275 + i * 140
        card(d, x, y, 940, 124, ca)
        d.ellipse((x + 22, y + 24, x + 98, y + 100), fill=rgba(HOT, ca))
        text_c(d, x + 60, y + 44, lv, fit(lv, "b", 30, 64, 16), rgba(WHITE, ca))
        d.text((x + 120, y + 16), nm, font=fit(nm, "b", 36, 620, 22), fill=rgba(SK["text"], ca))
        c1 = prog(p, t_chip1 + i * 0.1, t_chip1 + 0.3 + i * 0.1)
        c2 = prog(p, t_chip2 + i * 0.1, t_chip2 + 0.3 + i * 0.1)
        if c1 > 0:
            chip(d, x + 120, y + 64, "Athletic fit", GREEN, ca * c1)
        if c2 > 0:
            chip(d, x + 310, y + 64, "Academic fit", GREEN, ca * c2)
        sent = prog(p, t_sent + i * 0.2, t_sent + 0.3 + i * 0.2)
        if sent > 0:
            w = chip(d, x + 770, y + 38, "Sent    ", ACC if SK["outline"] else BRAND, ca * sent)
            tick(d, x + 770 + w - 42, y + 52, 20, WHITE, ca * sent, 5)


def scene_notify(d, p, L, s, ao):
    to = eob(prog(p, 0.0, 0.45))
    ta = ao * prog(p, 0.0, 0.2)
    ty = lerp(-60, 200, to)
    title, sub = str(s.get("title", "")), str(s.get("sub", ""))
    d.rounded_rectangle((110, ty, 970, ty + 120), 60, fill=rgba(WHITE, ta))
    d.rounded_rectangle((110, ty, 970, ty + 120), 60, outline=rgba(HOT, ta), width=5)
    d.ellipse((134, ty + 26, 202, ty + 94), fill=rgba(GREEN, ta))
    tick(d, 150, ty + 46, 36, WHITE, ta, 7)
    d.text((224, ty + 16), title, font=fit(title, "b", 40, 720, 22), fill=rgba(INK, ta))
    d.text((224, ty + 68), sub, font=fit(sub, "s", 28, 720, 18), fill=rgba(GREY, ta))


def scene_punch(d, p, L, s, ao):
    if ST == "kinetic":
        return punch_slam(d, p, L, s, ao)
    if ST == "minimal":
        return punch_box(d, p, L, s, ao)
    p1 = eo(prog(p, 0.0, 0.5))
    l1, l2, pu = str(s.get("line1", "")), str(s.get("line2", "")), str(s.get("punch", ""))
    f = fit(max(l1, l2, key=len), "B", 100, 980)
    text_c(d, 540, 20 + 30 * (1 - p1), l1, f, rgba(CREAM, ao * prog(p, 0, 0.4)))
    text_c(d, 540, 20 + f.size * 1.15 + 30 * (1 - p1), l2, f, rgba(CREAM, ao * prog(p, 0.1, 0.5)))
    t2 = min(L * 0.4, 1.6)
    p2 = prog(p, t2, t2 + 0.25) * ao
    if p2 > 0:
        sc = lerp(1.3, 1.0, eo(prog(p, t2, t2 + 0.4)))
        pf = fit(pu, "B", 150, 960)
        tmp = Image.new("RGBA", (1040, 240), (0, 0, 0, 0))
        ImageDraw.Draw(tmp).text((520 - tlen(pu, pf) / 2, 20), pu, font=pf, fill=(HOT[0], HOT[1], HOT[2], 255))
        both = Image.alpha_composite(tmp.filter(ImageFilter.GaussianBlur(18)), tmp)
        if p2 < 1:
            both.putalpha(both.getchannel("A").point(lambda v: int(v * p2)))
        both = both.resize((int(1040 * sc), int(240 * sc)), Image.LANCZOS)
        d.paste(both, (540 - both.width / 2, 290 - (sc - 1) * 120))


def punch_slam(d, p, L, s, ao):
    l1, l2, pu = str(s.get("line1", "")), str(s.get("line2", "")), str(s.get("punch", ""))
    f = fit(max(l1, l2, key=len), "B", 100, 980)
    e1, e2 = eo(prog(p, 0.0, 0.4)), eo(prog(p, 0.15, 0.55))
    text_c(d, 540 - 160 * (1 - e1), 20, l1, f, rgba(CREAM, ao * e1))
    text_c(d, 540 + 160 * (1 - e2), 20 + f.size * 1.15, l2, f, rgba(CREAM, ao * e2))
    t2 = min(L * 0.4, 1.6)
    words = pu.split()
    pf = fit(pu, "B", 150, 960)
    x = 540 - tlen(pu, pf) / 2
    for i, w in enumerate(words):
        a = t2 + i * 0.16
        e = prog(p, a, a + 0.22)
        if e <= 0:
            x += tlen(w + " ", pf)
            continue
        sc = lerp(1.7, 1.0, eo(e))
        shake = 10 * math.sin((p - a) * 60) * (1 - prog(p, a + 0.22, a + 0.4)) if e >= 1 else 0
        wf = font("B", pf.size * sc)
        ww, base = tlen(w, wf), tlen(w, pf)
        d.text((x - (ww - base) / 2 + shake, 300 - (sc - 1) * 70), w, font=wf, fill=rgba(HOT, ao * clamp(e * 2)))
        x += tlen(w + " ", pf)


def punch_box(d, p, L, s, ao):
    l1, l2, pu = str(s.get("line1", "")), str(s.get("line2", "")), str(s.get("punch", ""))
    f = fit(max(l1, l2, key=len), "b", 90, 980)
    text_c(d, 540, 30, l1, f, rgba(TINT, ao * prog(p, 0, 0.4)))
    text_c(d, 540, 30 + f.size * 1.15, l2, f, rgba(TINT, ao * prog(p, 0.1, 0.5)))
    t2 = min(L * 0.4, 1.6)
    pf = fit(pu, "B", 128, 900)
    tw = tlen(pu, pf)
    wipe = eo(prog(p, t2, t2 + 0.35))
    if wipe > 0:
        x0 = 540 - tw / 2 - 30
        d.rounded_rectangle((x0, 300, x0 + (tw + 60) * wipe, 300 + pf.size * 1.25), 14, fill=rgba(ACC, ao))
    if wipe >= 0.6:
        text_c(d, 540, 300 + pf.size * 0.08, pu, pf, rgba(WHITE, ao * prog(p, t2 + 0.2, t2 + 0.4)))


TARGET_CTA_MIN = 2.4


def scene_cta(d, p, L, s, ao):
    """The end card. Kevin (2026-12-02): the ball landing in the target "would be great to have on
    most videos", so a card with room for it opens on the target, then the button comes in under it."""
    # Once per video (Kevin, Dec 2: the sample "did the whole targeting at the end twice"): no small target
    # when the video already has a Target scene.
    if L >= TARGET_CTA_MIN and isinstance(d, Stage) and not s.get("_had_target"):
        mini_target(d, p, ao)
        # The target sits in the room above the card's line and button; they come in once the ball lands.
        return cta_body(d, p - 0.6, L, s, ao)
    return cta_body(d, p, L, s, ao)


def mini_target(d, p, ao):
    cx, cy = 540, 70
    for i, r in enumerate((70, 44)):
        e = eob(prog(p, i * 0.08, 0.35 + i * 0.08))
        rr = r * e
        if rr > 1:
            d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=rgba(WHITE, ao * clamp(e)), width=6)
    e = eob(prog(p, 0.16, 0.5))
    rr = 20 * e
    if rr > 1:
        d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill=rgba(HOT, ao))
    ball(d, p, cx, cy, 0.25, 0.85, 22, (880, -60), ao, 90)


def ball(d, p, cx, cy, a, b, r, frm, ao, ring):
    """A white ball wobbling in from frm and landing on (cx, cy), with a ring flashing out when it lands."""
    q = prog(p, a, b)
    if q <= 0:
        return
    k = q * q * (3 - 2 * q)
    wob = (1 - k) * 45 * math.sin(p * 9)
    x = lerp(frm[0], cx, k) + wob
    y = lerp(frm[1], cy, k)
    bump = 1 + 0.22 * math.sin(clamp((p - b) / 0.35) * math.pi) if p > b else 1
    rr = r * bump
    d.ellipse((x - rr, y - rr, x + rr, y + rr), fill=rgba(WHITE, ao * clamp(q * 4)), outline=rgba(INK, ao * clamp(q * 4)), width=5)
    f = prog(p, b, b + 0.6)
    if 0 < f < 1:
        fr = lerp(r, ring, eo(f))
        d.ellipse((cx - fr, cy - fr, cx + fr, cy + fr), outline=rgba(HOT, ao * (1 - f)), width=6)


def cta_body(d, p, L, s, ao):
    line = str(s.get("line", ""))
    if line:
        text_c(d, 540, 200 + 24 * (1 - eo(prog(p, 0, 0.5))), line, fit(line, "B", 80, 980), rgba(CREAM, prog(p, 0, 0.4)))
    p3 = prog(p, 0.2 if line else 0.0, 0.7 if line else 0.5)
    link = str(s.get("link") or "button")
    if p3 > 0 and link in ("description", "bio"):
        # B10.44: the speaker said "link in the description" / "link in bio", so the
        # card says that with the REACH button, and the page address stays off screen.
        under = "Link in the description" if link == "description" else "Link in bio"
        by = (380 if line else 300) + 24 * (1 - eo(p3))
        bf = font("B", 64)
        bw, bh = max(420, tlen("evoila.com/us", bf) + 160), 116
        bx = 540 - bw / 2
        pulse = 1 + 0.03 * math.sin(max(0, p - 0.7) * 6)
        if ST != "minimal":
            d.rounded_rectangle((bx - 8 * pulse, by - 8 * pulse, bx + bw + 8 * pulse, by + bh + 8 * pulse), 62, fill=rgba(GLOW, p3 * 0.35))
        d.rounded_rectangle((bx, by, bx + bw, by + bh), 58, fill=rgba(ACC, p3))
        text_c(d, 540, by + (bh - bf.size) / 2 - 6, "evoila.com/us", bf, rgba(WHITE, p3))
        p4 = prog(p, 0.45 if line else 0.3, 0.9 if line else 0.75)
        if p4 > 0:
            uf = fit(under, "b", 54, 900)
            uy = by + bh + 40 + 16 * (1 - eo(p4))
            text_c(d, 540, uy, under, uf, rgba(CREAM, p4))
            if link == "description":
                # A small arrow pointing down at the description.
                cy = uy + uf.size * 1.35 + 10 * math.sin(max(0, p - 0.9) * 5)
                d.polygon([(516, cy), (564, cy), (540, cy + 30)], fill=rgba(HOT, p4))
        return
    if p3 > 0:
        url = str(s.get("url", "evoila.com/us"))
        bf = fit(url, "B", 56, 820)
        bw = min(980, max(640, tlen(url, bf) + 120))
        bh = 110
        bx = 540 - bw / 2
        by = (380 if line else 300) + 24 * (1 - eo(p3))
        pulse = 1 + 0.03 * math.sin(max(0, p - 0.7) * 6)
        if ST != "minimal":
            d.rounded_rectangle((bx - 8 * pulse, by - 8 * pulse, bx + bw + 8 * pulse, by + bh + 8 * pulse), 62, fill=rgba(GLOW, p3 * 0.35))
        if ST == "minimal":
            # The address itself, with an orange line drawing under it.
            mf = fit(url, "b", 64, 900)
            text_c(d, 540, by + 10, url, mf, rgba(WHITE, p3))
            uw = tlen(url, mf) * eo(prog(p, 0.3, 0.9))
            d.rounded_rectangle((540 - uw / 2, by + 100, 540 + uw / 2, by + 110), 5, fill=rgba(HOT, p3))
            return
        d.rounded_rectangle((bx, by, bx + bw, by + bh), 55, fill=rgba(ACC, p3))
        if ST == "kinetic":
            # A light sweeping across the button every two seconds.
            k = ((p - 0.6) % 2.0) / 0.6
            if 0 <= k <= 1:
                sx = bx + 40 + (bw - 120) * k
                d.rounded_rectangle((sx, by + 12, sx + 40, by + bh - 12), 20, fill=(255, 255, 255, int(70 * p3)))
        text_c(d, 540, by + (bh - bf.size) / 2 - 6, url, bf, rgba(WHITE, p3))


# ---- picture scenes (Kevin, 2026-12-02: "visualizing these design concepts based on the transcription")
def _int(v, dflt):
    try:
        return int(str(v).strip())
    except ValueError:
        return dflt


def centered_chip(d, cy, txt, col, a, size=32):
    f = fit(txt, "m", size, 900, 20)
    w = tlen(txt, f) + 30
    chip(d, 540 - w / 2, cy, txt, col, a, f)


def figure(d, cx, y, fw, col, a):
    """A person: a round head over shoulders (rounded on top, flat at the bottom), fw wide, 1.15 fw tall."""
    hr = fw * 0.25
    d.ellipse((cx - hr, y, cx + hr, y + 2 * hr), fill=rgba(col, a))
    top, bot = y + 2 * hr + 6, y + fw * 1.15
    d.rounded_rectangle((cx - fw / 2, top, cx + fw / 2, bot), fw * 0.4, fill=rgba(col, a))
    d.rectangle((cx - fw / 2, (top + bot) / 2, cx + fw / 2, bot), fill=rgba(col, a))


def scene_people(d, p, L, s, ao):
    of = max(2, min(8, _int(s.get("of"), 3)))
    n = max(1, min(of - 1, _int(s.get("number"), 1)))
    a0 = prog(p, 0.0, 0.35) * ao
    hf = font("B", 150)
    parts = [(str(n), HOT), (" in ", WHITE), (str(of), HOT)]
    x = 540 - sum(tlen(t, hf) for t, _ in parts) / 2
    sc = lerp(0.8, 1.0, eob(prog(p, 0.0, 0.45)))
    for t, c in parts:
        d.text((x, 10 + (1 - sc) * 60), t, font=hf, fill=rgba(c, a0))
        x += tlen(t, hf)
    lab = str(s.get("label", "")).upper()
    text_c(d, 540, 190, lab, fit(lab, "m", 40, 960, 22), rgba(CREAM, ao * prog(p, 0.3, 0.7)))
    rows = 3 if of <= 4 else 2
    sx = min(230, 900 / of)
    fw = min(108, sx * 0.55)
    leave_at = min(L * 0.45, 2.6)
    for r in range(rows):
        gone = {(r * 2 + j * of // n) % of for j in range(n)}
        for c in range(of):
            k = r * of + c
            a = prog(p, 0.15 + k * 0.035, 0.45 + k * 0.035) * ao
            if a <= 0:
                continue
            cx = 540 + (c - (of - 1) / 2) * sx
            y = 262 + r * 145 + 26 * (1 - eo(prog(p, 0.15 + k * 0.035, 0.5 + k * 0.035)))
            col = WHITE
            if c in gone:
                g = p - leave_at - r * 0.12
                if g > 0:
                    col = HOT
                    cx += eo(prog(g, 0.15, 1.5)) * 620 * (1 if c >= of / 2 else -1)
                    a *= 1 - prog(g, 0.7, 1.5)
            figure(d, cx, y, fw, col, a)
    tag = str(s.get("tag", ""))
    if tag:
        ta = ao * prog(p, leave_at + 0.6, leave_at + 0.9)
        if ta > 0:
            centered_chip(d, 706, tag.upper(), ACC, ta)


def scene_stamp(d, p, L, s, ao):
    e = eo(prog(p, 0.0, 0.4))
    a = ao * prog(p, 0.0, 0.3)
    dy = 50 * (1 - e)
    rise = eo(prog(p, 0.35, 0.95))
    ly = lerp(330, 130, rise) + dy
    # the letter, behind the envelope's front
    d.rounded_rectangle((300, ly, 780, ly + 330), 20, fill=rgba((246, 240, 235), a))
    head = str(s.get("from", "")).upper() or "TO THE ATHLETE"
    d.text((338, ly + 28), head, font=fit(head, "m", 28, 400, 18), fill=rgba(GREY, a))
    for i, wd in enumerate((404, 330, 370)):
        d.rounded_rectangle((338, ly + 80 + i * 34, 338 + wd, ly + 96 + i * 34), 8, fill=rgba((222, 214, 230), a))
    # the envelope
    d.rounded_rectangle((240, 300 + dy, 840, 680 + dy), 30, fill=rgba(WHITE, a))
    d.line((256, 318 + dy, 540, 500 + dy, 824, 318 + dy), fill=rgba(HOT, a), width=14)
    word = str(s.get("word", "")).upper()
    st = prog(p, 0.95, 1.25)
    if st > 0 and word:
        f = fit(word, "B", 66, 360, 30)
        w = int(tlen(word, f) + 70)
        im = Image.new("RGBA", (w + 20, 130), (0, 0, 0, 0))
        di = ImageDraw.Draw(im)
        di.rounded_rectangle((10, 10, w + 10, 118), 18, fill=(255, 255, 255, 235), outline=HOT + (255,), width=8)
        di.text((45, 64 - f.size * 0.62), word, font=f, fill=HOT + (255,))
        im = im.rotate(8, resample=Image.BICUBIC, expand=True)
        sc = lerp(1.7, 1.0, eo(st))
        im = im.resize((max(1, int(im.width * sc)), max(1, int(im.height * sc))), Image.LANCZOS)
        im.putalpha(im.getchannel("A").point(lambda v: int(v * clamp(st * 2) * ao)))
        d.paste(im, (540 - im.width / 2, ly + 120 - im.height / 2 + 30))
    line = str(s.get("line", ""))
    if line:
        la = ao * prog(p, 1.4, 1.7)
        if la > 0:
            centered_chip(d, 705, line.upper(), ACC, la)


def scene_target(d, p, L, s, ao):
    sp = min(1.0, L / 3.0)  # a short scene runs the same moves faster
    cx, cy = 540, 260
    for i, r in enumerate((250, 160)):
        e = eob(prog(p, i * 0.12 * sp, (0.45 + i * 0.12) * sp))
        rr = r * e
        if rr > 1:
            d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=rgba(WHITE, ao * clamp(e)), width=8)
    e = eob(prog(p, 0.24 * sp, 0.6 * sp))
    rr = 70 * e
    if rr > 1:
        d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill=rgba(HOT, ao))
    ball(d, p, cx, cy, 0.35 * sp, 1.2 * sp, 30, (930, -80), ao, 210)
    l1, l2 = str(s.get("line1", "")), str(s.get("line2", ""))
    full = (l1 + " " + l2).strip()
    f = fit(full, "B", 92, 980, 40)
    ta = ao * prog(p, 1.15 * sp, 1.5 * sp)
    if ta > 0:
        x = 540 - tlen(full, f) / 2
        y = 580 + 24 * (1 - eo(prog(p, 1.15 * sp, 1.6 * sp)))
        d.text((x, y), l1, font=f, fill=rgba(WHITE, ta))
        d.text((x + tlen(l1 + " ", f), y), l2, font=f, fill=rgba(HOT, ta))


def scene_compare(d, p, L, s, ao):
    title = str(s.get("title", ""))
    top = 0
    if title:
        text_c(d, 540, 0, title, fit(title, "B", 70, 980, 30), rgba(CREAM, ao * prog(p, 0, 0.4)))
        top = 110
    big, small = str(s.get("big", "")).upper(), str(s.get("small", "")).upper()
    a1 = ao * prog(p, 0.2, 0.5)
    d.text((90, top + 40), big, font=fit(big, "m", 40, 900, 22), fill=rgba(WHITE, a1))
    gw = 900 * (0.05 + 0.95 * eo(prog(p, 0.35, 1.8)))
    d.rounded_rectangle((90, top + 100, 90 + gw, top + 200), 22, fill=rgba(WHITE, a1))
    x = 90
    for i, tg in enumerate([str(t) for t in (s.get("tags") or []) if str(t)][:3]):
        ta = ao * prog(p, 0.8 + i * 0.25, 1.1 + i * 0.25)
        if ta > 0:
            x += chip(d, x, top + 220, tg.upper(), (66, 48, 110), ta, font("m", 26)) + 14
    t2 = min(L * 0.45, 2.2)
    a2 = ao * prog(p, t2, t2 + 0.3)
    hl = prog(p, t2 + 0.9, t2 + 1.2)
    col = tuple(int(lerp(c, h, hl)) for c, h in zip(WHITE, HOT))
    d.text((90, top + 330), small, font=fit(small, "m", 40, 900, 22), fill=rgba(col, a2))
    sw = 900 * 0.12 * eo(prog(p, t2 + 0.1, t2 + 0.6))
    pulse = 8 * math.sin(max(0, p - t2 - 0.9) * 8) * (1 - prog(p, t2 + 0.9, t2 + 2.2)) if p > t2 + 0.9 else 0
    if a2 > 0:
        d.rounded_rectangle((90, top + 390 - pulse, 90 + max(44, sw), top + 490 + pulse), 22, fill=rgba(HOT, a2))


def scene_steps(d, p, L, s, ao):
    steps = [str(x) for x in (s.get("steps") or []) if str(x)][:4]
    n = len(steps)
    if not n:
        return
    gap = min(165, 700 / n)
    y0 = (760 - (gap * (n - 1) + 104)) / 2 - 20
    span = max(0.4, (L * 0.7) / n)
    at = [float(x) for x in (s.get("at") or [])][:n]
    at += [i * span for i in range(len(at), n)]  # evoila: each step can light on its spoken word
    for i, txt in enumerate(steps):
        a = ao * prog(p, at[i], at[i] + 0.3)
        if a <= 0:
            continue
        y = y0 + i * gap + 34 * (1 - eo(prog(p, at[i], at[i] + 0.4)))
        if i > 0:
            c = eo(prog(p, at[i] - 0.15, at[i] + 0.2))
            d.rounded_rectangle((536, y - gap + 104, 544, y - gap + 104 + (gap - 104) * c), 4, fill=rgba(HOT, a))
        now = at[i] <= p < (at[i + 1] if i + 1 < n else 1e9)
        card(d, 170, y, 740, 104, a)
        if now:
            d.rounded_rectangle((170, y, 910, y + 104), 24, outline=rgba(HOT, a), width=6)
        d.ellipse((198, y + 20, 262, y + 84), fill=rgba(HOT, a))
        text_c(d, 230, y + 30, str(i + 1), font("b", 34), rgba(INK, a))
        d.text((292, y + 24), txt, font=fit(txt, "b", 48, 590, 24), fill=rgba(SK["text"], a))


def scene_scale(d, p, L, s, ao):
    a = ao * prog(p, 0.0, 0.35)
    heavy = 1 if str(s.get("heavy", "right")) == "right" else -1
    ang = math.radians(13) * heavy * eob(prog(p, min(1.0, L * 0.3), min(1.9, L * 0.6)))
    px, py, arm = 540, 220, 320
    d.polygon([(px - 120, 690), (px + 120, 690), (px, 610)], fill=rgba(WHITE, a))
    d.rounded_rectangle((px - 9, py, px + 9, 680), 9, fill=rgba(WHITE, a))
    ex, ey = arm * math.cos(ang), arm * math.sin(ang)
    d.line((px - ex, py - ey, px + ex, py + ey), fill=rgba(WHITE, a), width=16)
    d.ellipse((px - 22, py - 22, px + 22, py + 22), fill=rgba(HOT, a))
    for side, key in ((-1, "left"), (1, "right")):
        x, y = px + side * ex, py + side * ey
        txt = str(s.get(key, ""))
        hv = side == heavy
        pa = a * prog(p, 0.2 + (0.15 if side > 0 else 0), 0.5 + (0.15 if side > 0 else 0))
        d.line((x, y, x - 110, y + 120), fill=rgba(WHITE, pa), width=5)
        d.line((x, y, x + 110, y + 120), fill=rgba(WHITE, pa), width=5)
        f = fit(txt, "b", 40, 250, 20)
        tw = max(220, tlen(txt, f) + 50)
        hl = prog(p, min(1.9, L * 0.6), min(2.2, L * 0.6 + 0.3)) if hv else 0
        fill = tuple(int(lerp(c, h, hl)) for c, h in zip(SK["card"], HOT))
        card(d, x - tw / 2, y + 120, tw, 90, pa, fill)
        tc = tuple(int(lerp(c, w, hl)) for c, w in zip(SK["text"], WHITE))
        text_c(d, x, y + 140, txt, f, rgba(tc, pa))


def scene_features(d, p, L, s, ao):
    """evoila: a mono kicker, then feature tiles popping in one after another, each with a green tick."""
    kick = str(s.get("kicker", ""))
    if kick:
        kf = font("x", 34)
        ka = ao * prog(p, 0, 0.35)
        tw = tlen(kick, kf)
        d.rounded_rectangle((540 - tw / 2 - 22, 40, 540 + tw / 2 + 22, 100), 30, outline=rgba(HOT, ka), width=3)
        text_c(d, 540, 50, kick, kf, rgba(HOT, ka))
    items = [str(x) for x in (s.get("items") or []) if str(x)][:3]
    n = len(items)
    if not n:
        return
    gap = 190
    y0 = 170 + (3 - n) * 60
    span = max(0.5, (L * 0.55) / n)
    for i, txt in enumerate(items):
        t0 = 0.35 + i * span
        a = ao * prog(p, t0, t0 + 0.3)
        if a <= 0:
            continue
        y = y0 + i * gap + 40 * (1 - eob(prog(p, t0, t0 + 0.45)))
        card(d, 120, y, 840, 150, a)
        d.rounded_rectangle((120, y, 134, y + 150), 7, fill=rgba(HOT, a))
        tk = prog(p, t0 + 0.25, t0 + 0.55)
        d.ellipse((160, y + 39, 232, y + 111), fill=rgba(HOT, a))
        if tk > 0:
            tick(d, 178, y + 58, 36 * tk + 0.01, INK, a, 7)
        lines = txt.split("|")
        if len(lines) == 1:
            d.text((262, y + 46), lines[0], font=fit(lines[0], "b", 50, 660, 26), fill=rgba(SK["text"], a))
        else:
            d.text((262, y + 22), lines[0], font=fit(lines[0], "b", 46, 660, 24), fill=rgba(SK["text"], a))
            d.text((262, y + 82), lines[1], font=fit(lines[1], "s", 36, 660, 20), fill=rgba(SK["sub"], a))


# ---- 3D (style "depth"): the scene drawn flat, then turned in space and laid back on the frame
def persp_coeffs(out_pts, in_pts):
    m, v = [], []
    for (x, y), (u, w) in zip(out_pts, in_pts):
        m.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        m.append([0, 0, 0, x, y, 1, -w * x, -w * y])
        v += [u, w]
    return np.linalg.solve(np.array(m, float), np.array(v, float)).tolist()


def turn_layer(img, base, box, rect, yaw, pitch, focal=1700):
    """Turns what was drawn inside box (img vs base) by yaw/pitch degrees around rect's middle."""
    x0, y0, x1, y1 = box
    now = img.crop(box)
    was = base.crop(box)
    mask = ImageChops.difference(now, was).convert("L").point(lambda v: 255 if v > 3 else 0).filter(ImageFilter.MaxFilter(5))
    rx0, ry0, rx1, ry1 = (rect[0] - x0, rect[1] - y0, rect[2] - x0, rect[3] - y0)
    cx, cy = (rx0 + rx1) / 2, (ry0 + ry1) / 2
    cyw, syw = math.cos(math.radians(yaw)), math.sin(math.radians(yaw))
    cp, spt = math.cos(math.radians(pitch)), math.sin(math.radians(pitch))
    flat = [(rx0, ry0), (rx1, ry0), (rx1, ry1), (rx0, ry1)]
    out = []
    for X, Y in flat:
        X, Y = X - cx, Y - cy
        x2, z2 = X * cyw, X * syw
        y3, z3 = Y * cp - z2 * spt, Y * spt + z2 * cp
        k = focal / (focal + z3)
        out.append((cx + x2 * k, cy + y3 * k))
    co = persp_coeffs(out, flat)
    size = (x1 - x0, y1 - y0)
    tn = now.transform(size, Image.PERSPECTIVE, co, Image.BICUBIC)
    tm = mask.transform(size, Image.PERSPECTIVE, co, Image.BICUBIC).filter(ImageFilter.GaussianBlur(0.8))
    was.paste(tn, (0, 0), tm)
    img.paste(was, (x0, y0))


def depth_angles(i, p, t, b, cta):
    side = -1 if i % 2 else 1
    come = 1 - eo(prog(p, 0, 0.6))
    go = 0 if cta else eo(prog(t, b - 0.35, b))
    yaw = side * (68 * come - 50 * go) + (0 if cta else 4 * math.sin(p * 1.3))
    pitch = 20 * come + (1.5 if cta else 5) * math.sin(p * 1.1 + i)
    return yaw, pitch


SCENES = {
    "counter": scene_counter,
    "question": scene_question,
    "cards": scene_cards,
    "match": scene_match,
    "notify": scene_notify,
    "punch": scene_punch,
    "people": scene_people,
    "stamp": scene_stamp,
    "target": scene_target,
    "compare": scene_compare,
    "steps": scene_steps,
    "scale": scene_scale,
    "cta": scene_cta,
    "features": scene_features,
    "app": None,  # B10.38, set below (scene_app is defined with the backdrop code)
}


def draw_scenes(img, d, t, job, look, segs=None):
    ox, oy, k = MB_STAGE if look.get("_mb") else GEOM[look["layout"]]["stage"]
    # Cutaways: the speaker is plain full screen, so the end card's button sits on them without a panel (it would hide the face).
    over = ((job.get("backdrop") or {}).get("kind") or "scenes") not in ("scenes", "cutaways")
    for i, s in enumerate(job["plan"].get("scenes", [])):
        a, b = float(s["start"]), float(s["end"])
        if not (a <= t < b) or not SCENES.get(s["template"]):
            continue
        if s["template"] == "cta":
            s = {**s, "_had_target": any(x["template"] == "target" for x in job["plan"].get("scenes", []))}
        if s["template"] == "app":
            if not segs or str(i) not in segs:
                continue
            s = {**s, "_seg": segs[str(i)]}
        L = max(0.5, b - a)
        p = t - a
        cta = s["template"] == "cta"
        # Out in the scene's last 0.3 s, so it never overlaps the next one.
        ao = 1.0 if cta else 1 - prog(t, b - 0.3, b)
        if over:
            # B10.38: a scene popping in over the app, slides or video sits on a dark glass panel so it reads.
            pa = prog(p, 0, 0.25) * ao
            d.rounded_rectangle((ox + 24 * k, oy - 30 * k, ox + 1056 * k, oy + 790 * k), 44 * k, fill=rgba(INK, 0.84 * pa))
        # How the scene comes in, by the video's look.
        e = eo(prog(p, 0, 0.45))
        dx, kk = 0.0, 1.0
        if look["motion"] == "slide":
            dx = -140 * (1 - e) + (0 if cta else 90 * prog(t, b - 0.3, b))
        elif look["motion"] == "zoom":
            kk = lerp(0.9, 1.0, e)
        stage = Stage(d, img, ox + dx * k + 540 * k * (1 - kk), oy + 380 * k * (1 - kk), k * kk)
        if ST != "depth":
            SCENES[s["template"]](stage, p, L, s, ao)
            continue
        base = img.copy()
        SCENES[s["template"]](stage, p, L, s, ao)
        yaw, pitch = depth_angles(i, p, t, b, cta)
        if abs(yaw) > 0.2 or abs(pitch) > 0.2:
            m = 140 * k
            box = (int(max(0, ox - m)), int(max(0, oy - m)), int(min(W, ox + 1080 * k + m)), int(min(H, oy + 760 * k + m)))
            turn_layer(img, base, box, (ox, oy, ox + 1080 * k, oy + 760 * k), yaw, pitch)


# ---------------------------------------------------------------- captions
def cap_font(style):
    return font("B", 74) if style == "bold" else font("c", 54)


def cap_text(txt, style):
    return txt.upper() if style == "bold" else txt


def caption_spans(words, duration, style):
    f = cap_font(style)
    most = 3 if style == "bold" else 6
    chunks, cur = [], []
    for w in words:
        trial = " ".join(x["word"] for x in cur + [w])
        gap = w["start"] - cur[-1]["end"] if cur else 0
        if cur and (tlen(cap_text(trial, style), f) > 900 or gap > 0.55 or cur[-1]["word"][-1:] in ".?!," or len(cur) >= most):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    spans = []
    for i, c in enumerate(chunks):
        start = c[0]["start"] - 0.1
        end = chunks[i + 1][0]["start"] - 0.1 if i + 1 < len(chunks) else duration
        spans.append((start, min(end, c[-1]["end"] + 0.9), c))
    return spans


def draw_caption(d, t, spans, look, cap_y=None):
    style = look["captions"]
    y0 = cap_y if cap_y is not None else GEOM[look["layout"]]["cap_y"]
    f = cap_font(style)
    for a, b, ws in spans:
        if not (a <= t < b):
            continue
        txt = cap_text(" ".join(w["word"] for w in ws), style)
        tw = tlen(txt, f)
        x = 540 - tw / 2
        pop = clamp(eob(prog(t, a, a + 0.18)))
        if style == "pill":
            d.rounded_rectangle((x - 26, y0 - 16, x + tw + 26, y0 + 74), 22, fill=(20, 13, 36, int(200 * pop)))
        for k, w in enumerate(ws):
            word = cap_text(w["word"], style)
            lw = tlen(word, f)
            # Lit from its start until the next word starts (one word lit at a time).
            nxt = ws[k + 1]["start"] if k + 1 < len(ws) else w["end"] + 0.15
            now = w["start"] <= t < max(w["start"] + 0.05, min(nxt, w["end"] + 0.15))
            said = t >= w["start"]
            if style == "pill":
                if now:
                    d.rounded_rectangle((x - 8, y0 - 6, x + lw + 8, y0 + 66), 12, fill=rgba(HOT, 1))
                d.text((x, y0), word, font=f, fill=INK if now else (WHITE if said else (175, 165, 195)))
            elif style == "bold":
                yy = y0 - 10 - (10 * (1 - prog(t, w["start"], w["start"] + 0.12)) if now else 0)
                for ox, oy in ((4, 5), (0, 5), (4, 0)):
                    d.text((x + ox, yy + oy), word, font=f, fill=(14, 9, 26, int(220 * pop)))
                col = HOT if now else (WHITE if said else (215, 208, 228))
                d.text((x, yy), word, font=f, fill=rgba(col, pop))
            else:  # underline
                for ox, oy in ((2, 3), (-2, 3)):
                    d.text((x + ox, y0 + oy), word, font=f, fill=(14, 9, 26, 190))
                d.text((x, y0), word, font=f, fill=WHITE if said else (195, 186, 212))
                if now:
                    u = eo(prog(t, w["start"], w["start"] + 0.15))
                    d.rounded_rectangle((x, y0 + 70, x + max(10, lw * u), y0 + 80), 5, fill=rgba(HOT, 1))
            x += tlen(word + " ", f)
        return


# ---------------------------------------------------------------- B10.38 what's behind you
# job["backdrop"] = {
#   kind: scenes | app | slides | video,
#   cues: [{file, clip, start, end, from, dur, zoom, caption, taps:[...], zones:[...]}]   (app: the clip plan)
#   slides: [files], video: file, fit: normal | fit
#   scene_clips: {scene index: {file, dur, taps}}   (app scenes inside B10.36 layouts)
# }
# Before drawing, build_track() makes one 30 fps video of the whole backdrop
# (clips chained with their joins and holds, the video looped or fitted, the
# slides in turn), and each drawing process reads it frame by frame.

JOIN_SEC = 0.45


class Reader:
    """Frames of a video in order (re-opens when asked for a time that isn't next)."""

    def __init__(self, file, w, h):
        self.file, self.w, self.h = file, w, h
        self.p = None
        self.next = -1
        self.last = None

    def _open(self, i):
        self.close()
        self.p = subprocess.Popen(
            [FFMPEG, "-v", "error", "-ss", f"{i / FPS:.3f}", "-i", self.file, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.next = i

    def at(self, t):
        i = max(0, int(round(t * FPS)))
        if self.p is None or i < self.next or i > self.next + 90:
            self._open(i)
        size = self.w * self.h * 3
        while self.next <= i:
            b = self.p.stdout.read(size)
            if len(b) < size:
                self.next = 1 << 30  # past the end: keep the last frame
                break
            if self.next == i or self.last is None:
                self.last = Image.frombuffer("RGB", (self.w, self.h), b).copy()
            self.next += 1
        return self.last if self.last is not None else Image.new("RGB", (self.w, self.h), INK)

    def close(self):
        if self.p:
            try:
                self.p.stdout.close()
                self.p.kill()
            except Exception:
                pass
            self.p = None


def video_size(file):
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", file], capture_output=True, text=True)
    import re

    m = re.search(r"Video:.*?, (\d{2,5})x(\d{2,5})", r.stderr)
    return (int(m.group(1)), int(m.group(2))) if m else (W, H)


def video_seconds(file):
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", file], capture_output=True, text=True)
    import re

    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


ENC = ["-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p"]
NAVY_HEX = "0x1f1534"


def _segment(src, out, frm, length, w, h, cover=True):
    if cover == "width":
        # A phone screen recording: full width, kept from the top (the status bar and the app's header
        # stay; a taller recording loses some of its bottom instead, a shorter one sits centered on navy).
        fitv = f"scale={w}:-2,crop={w}:'min(ih,{h})':0:0,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={NAVY_HEX}"
    elif cover:
        fitv = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    else:
        fitv = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={NAVY_HEX}"
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-ss", f"{frm:.3f}", "-i", src, "-t", f"{length:.3f}",
         "-vf", f"{fitv},setsar=1,fps={FPS},tpad=stop_mode=clone:stop_duration={length + 1:.3f}", "-t", f"{length:.3f}", *ENC, out],
        check=True,
    )


def build_track(job, tmp):
    """The backdrop as one video (W x H for the app, the slides' or video's own shape otherwise). Returns (file, w, h) or None."""
    bd = job.get("backdrop") or {}
    kind = bd.get("kind", "scenes")
    dur = float(job["duration"])
    out = os.path.join(tmp, "track.mp4")
    if kind == "app" and bd.get("cues"):
        cues = bd["cues"]
        joins = (look_of(job).get("joins") or "fade")
        segs = []
        for i, c in enumerate(cues):
            length = float(c["end"]) - float(c["start"])
            extra = JOIN_SEC if (i + 1 < len(cues) and joins != "cut") else 0.0
            f = os.path.join(tmp, f"seg{i:02d}.mp4")
            _segment(c["file"], f, float(c.get("from") or 0), max(0.2, length + extra), W, H, cover=True)
            segs.append((f, length, extra))
        if len(segs) == 1:
            os.replace(segs[0][0], out)
        else:
            ins, parts, cur, label = [], [], 0.0, "[0:v]"
            for i, (f, length, extra) in enumerate(segs):
                ins += ["-i", f]
            cur = segs[0][1] + segs[0][2]
            for i in range(1, len(segs)):
                prev_extra = segs[i - 1][2]
                nxt = f"[x{i}]"
                if prev_extra > 0:
                    tr = "slideleft" if joins == "slide" else "fade"
                    parts.append(f"{label}[{i}:v]xfade=transition={tr}:duration={prev_extra:.3f}:offset={cur - prev_extra:.3f}{nxt}")
                    cur = cur - prev_extra + segs[i][1] + segs[i][2]
                else:
                    parts.append(f"{label}[{i}:v]concat=n=2:v=1:a=0{nxt}")
                    cur = cur + segs[i][1] + segs[i][2]
                label = nxt
            subprocess.run([FFMPEG, "-v", "error", "-y", *ins, "-filter_complex", ";".join(parts), "-map", label, "-t", f"{dur:.3f}", *ENC, out], check=True)
        return out, W, H
    if kind == "cutaways" and bd.get("cuts"):
        # Cutaways: each cut its own piece at 1080x1920, end to end; frame() maps video time onto it.
        # A clip close to upright fills the frame; a sideways one sits whole on navy.
        segs, off = [], 0.0
        for i, c in enumerate(bd["cuts"]):
            length = max(0.2, float(c["end"]) - float(c["start"]))
            sw, sh = video_size(c["file"])
            upright = sh > sw
            cover = ("width" if upright else False) if c.get("kind") == "screen" else abs((sw / max(1, sh)) - W / H) <= 0.22 * (W / H)
            f = os.path.join(tmp, f"cut{i:02d}.mp4")
            _segment(c["file"], f, float(c.get("from") or 0), length, W, H, cover=cover)
            c["off"] = off
            off += length
            segs.append(f)
        if len(segs) == 1:
            os.replace(segs[0], out)
        else:
            ins = [x for f in segs for x in ("-i", f)]
            chain = "".join(f"[{i}:v]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=1:a=0[v]"
            subprocess.run([FFMPEG, "-v", "error", "-y", *ins, "-filter_complex", chain, "-map", "[v]", *ENC, out], check=True)
        return out, W, H
    if kind == "video" and bd.get("video"):
        src = bd["video"]
        sw, sh = video_size(src)
        k = min(W / sw, H / sh, 1.0)
        tw, th = max(2, int(sw * k) // 2 * 2), max(2, int(sh * k) // 2 * 2)
        if bd.get("fit") == "fit":
            secs = video_seconds(src) or dur
            st = min(2.0, max(0.5, dur / secs))
            pre = ["-i", src]
            vf = f"setpts={st:.4f}*(PTS-STARTPTS),tpad=stop_mode=clone:stop_duration=60,scale={tw}:{th},setsar=1,fps={FPS}"
        else:
            pre = ["-stream_loop", "-1", "-i", src]
            vf = f"scale={tw}:{th},setsar=1,fps={FPS}"
        subprocess.run([FFMPEG, "-v", "error", "-y", *pre, "-vf", vf, "-t", f"{dur:.3f}", *ENC, out], check=True)
        return out, tw, th
    if kind == "slides" and bd.get("slides"):
        files = bd["slides"]
        each = max(1.0, dur / len(files))
        lst = os.path.join(tmp, "slides.txt")
        with open(lst, "w") as fh:
            for f in files:
                fh.write(f"file '{f}'\nduration {each:.3f}\n")
            fh.write(f"file '{files[-1]}'\n")
        sw, sh = video_size(files[0])
        tw, th = W, max(2, int(W * sh / max(1, sw)) // 2 * 2)
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-vf", f"scale={tw}:{th},setsar=1,fps={FPS}", "-t", f"{dur:.3f}", *ENC, out], check=True)
        return out, tw, th
    return None


def build_scene_clips(job, tmp):
    """App on a phone scenes: each its own small video (the phone's screen size)."""
    out = {}
    for i, s in enumerate(job["plan"].get("scenes", [])):
        info = (job.get("backdrop") or {}).get("scene_clips", {}).get(str(i))
        if s.get("template") != "app" or not info:
            continue
        f = os.path.join(tmp, f"scene{i:02d}.mp4")
        _segment(info["file"], f, 0.0, max(0.5, float(s["end"]) - float(s["start"])), PHONE[2], PHONE[3], cover=True)
        out[str(i)] = {"file": f, "dur": float(info.get("dur") or 0), "taps": info.get("taps") or []}
    return out


# The phone in an App on a phone scene, on the virtual stage: x, y, w, h.
PHONE = (343, 14, 394, 700)


def place(layout, kind, fw, fh):
    """Where a backdrop frame goes: (x, y, w, h) on the frame. The app and slides fit inside their area; a video fills it."""
    ax, ay, aw, ah = area_of(layout)
    if kind == "video":
        k = max(aw / fw, ah / fh)
    else:
        k = min(aw / fw, ah / fh)
    w, h = int(round(fw * k)), int(round(fh * k))
    return ax + (aw - w) // 2, ay + (ah - h) // 2, w, h, k


def cue_at(cues, t):
    for c in cues:
        if float(c["start"]) <= t < float(c["end"]):
            return c
    return cues[-1] if cues and t >= float(cues[-1]["end"]) else (cues[0] if cues else None)


def clip_effects(job):
    """Every tap and swipe of the app clips, at video time, inside the stretch its clip plays."""
    out = []
    for c in (job.get("backdrop") or {}).get("cues", []):
        a, b, frm = float(c["start"]), float(c["end"]), float(c.get("from") or 0)
        for tp in c.get("taps") or []:
            vt = a + float(tp["t"]) - frm
            if a <= vt < b - 0.2:
                out.append({**tp, "vt": vt, "zoom": bool(tp.get("zoom") or c.get("zoom"))})
        if c.get("caption"):
            out.append({"kind": "pill", "vt": a + 0.3, "caption": c["caption"]})
    return out


def zoom_now(job, t, effects):
    """(z, cx, cy) for the app at time t: a slow push-in while a short clip holds its last frame, and a tap zoom."""
    z, cx, cy = 1.0, W / 2, H / 2
    c = cue_at((job.get("backdrop") or {}).get("cues", []), t)
    if c and c.get("dur"):
        hold_from = float(c["start"]) + float(c["dur"]) - float(c.get("from") or 0)
        if t > hold_from:
            z = 1 + 0.06 * eo(prog(t, hold_from, hold_from + 5))
    for e in effects:
        if e.get("kind") != "tap" or not e.get("zoom"):
            continue
        vt = e["vt"]
        k = eo(prog(t, vt - 0.35, vt + 0.1)) * (1 - eo(prog(t, vt + 1.2, vt + 1.7)))
        if k > 0:
            z = max(z, 1 + 0.35 * k)
            cx, cy = lerp(W / 2, e["x"], k), lerp(H / 2, e["y"], k)
    return z, cx, cy


def zoomed(frame, z, cx, cy):
    if z <= 1.001:
        return frame, (0.0, 0.0, 1.0)
    fw, fh = frame.size
    w, h = fw / z, fh / z
    x0 = clamp(cx * fw / W - w / 2, 0, fw - w)
    y0 = clamp(cy * fh / H - h / 2, 0, fh - h)
    return frame.resize((fw, fh), Image.BILINEAR, box=(x0, y0, x0 + w, y0 + h)), (x0, y0, z)


_EDGE = {}


def app_edge():
    """A subtle navy edge and a darker top band (for the logo) over the full-screen app."""
    if "e" not in _EDGE:
        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        for i in range(80):
            od.rectangle((0, i * 3, W, i * 3 + 3), fill=(INK[0], INK[1], INK[2], int(215 * (1 - i / 80) ** 1.6)))
        m = Image.new("L", (W, H), 255)
        ImageDraw.Draw(m).rounded_rectangle((18, 18, W - 18, H - 18), 46, fill=0)
        edge = Image.new("RGBA", (W, H), (INK[0], INK[1], INK[2], 255))
        edge.putalpha(m)
        ov = Image.alpha_composite(ov, edge)
        _EDGE["e"] = ov
    return _EDGE["e"]


def draw_backdrop(img, t, job, look, reader, effects):
    """The app, slides or video behind the speaker, with the app's taps shown. Returns the placement for ripples."""
    bd = job.get("backdrop") or {}
    kind = bd.get("kind", "scenes")
    if kind in ("scenes", "cutaways") or reader is None:
        return None  # cutaways are drawn over the speaker in frame()
    frame = reader.at(t)
    zx = (0.0, 0.0, 1.0)
    if kind == "app":
        z, cx, cy = zoom_now(job, t, effects)
        frame, zx = zoomed(frame, z, cx, cy)
    x, y, w, h, k = place(look["layout"], kind, *frame.size)
    full = (w, h) == (W, H) and (x, y) == (0, 0)
    pic = frame if (w, h) == frame.size else frame.resize((w, h), Image.BILINEAR)
    if kind == "video":
        ax, ay, aw, ah = area_of(look["layout"])
        pic = pic.crop((ax - x, ay - y, ax - x + aw, ay - y + ah))
        img.paste(pic, (ax, ay))
    elif full:
        img.paste(pic, (0, 0))
    else:
        r = 34 if kind == "app" else 18
        img.paste(pic, (x, y), round_mask(w, h, r))
        if kind == "app":
            ImageDraw.Draw(img, "RGBA").rounded_rectangle((x - 3, y - 3, x + w + 3, y + h + 3), r + 3, outline=rgba(HOT, 0.9), width=5)
    if kind == "app" and full:
        e = app_edge()
        img.paste(e, (0, 0), e)
    # Track pixels -> frame pixels, through the zoom.
    fw = frame.size[0]
    sx = fw / W  # the app track is W x H, so 1
    return {"x": x, "y": y, "k": k, "zx": zx, "full": full, "sx": sx}


def track_point(pl, px, py):
    x0, y0, z = pl["zx"]
    return pl["x"] + (px - x0) * z * pl["k"], pl["y"] + (py - y0) * z * pl["k"]


def draw_taps(d, t, effects, pl, look, cap_y):
    """A ripple where the finger touched, a trail for a swipe, and the caption pill."""
    if pl is None:
        return
    for e in effects:
        vt = e["vt"]
        if e.get("kind") in ("tap", "swipe") and vt - 0.05 <= t < vt + 0.9:
            x, y = track_point(pl, e["x"], e["y"])
            if e.get("kind") == "swipe" and e.get("to"):
                k = eo(prog(t, vt, vt + 0.45))
                tx, ty = track_point(pl, e["to"]["x"], e["to"]["y"])
                x, y = lerp(x, tx, k), lerp(y, ty, k)
            p = prog(t, vt, vt + 0.6)
            r = lerp(26, 96, eo(p)) * pl["k"] * pl["zx"][2]
            d.ellipse((x - r, y - r, x + r, y + r), outline=rgba(HOT, 0.9 * (1 - p)), width=max(3, int(7 * pl["k"])))
            if t < vt + 0.35:
                rr = 24 * pl["k"]
                d.ellipse((x - rr, y - rr, x + rr, y + rr), fill=rgba(WHITE, 0.55 * (1 - prog(t, vt + 0.15, vt + 0.35))))
                d.ellipse((x - rr * 0.6, y - rr * 0.6, x + rr * 0.6, y + rr * 0.6), fill=rgba(HOT, 0.85 * (1 - prog(t, vt + 0.15, vt + 0.35))))
    # The pill: the newest caption that's still up.
    live = [e for e in effects if e.get("caption") and e["vt"] - 0.1 <= t < e["vt"] + 2.1]
    if not live:
        return
    e = live[-1]
    a = prog(t, e["vt"] - 0.1, e["vt"] + 0.15) * (1 - prog(t, e["vt"] + 1.8, e["vt"] + 2.1))
    txt = str(e["caption"])
    f = fit(txt, "m", 44, 900, 26)
    tw = tlen(txt, f)
    y = 196 if cap_y > 900 else cap_y + 150
    y += 18 * (1 - eob(prog(t, e["vt"] - 0.1, e["vt"] + 0.25)))
    d.rounded_rectangle((540 - tw / 2 - 34, y, 540 + tw / 2 + 34, y + 84), 42, fill=rgba(ACC, a))
    d.text((540 - tw / 2, y + 16), txt, font=f, fill=rgba(WHITE, a))


# ---- the moving bubble (Over the app): it glides away from where the action is.
SPOT_AT = {
    "right": {"top": (835, 1440), "middle": (835, 1440), "bottom": (835, 420)},
    "left": {"top": (245, 1440), "middle": (245, 1440), "bottom": (245, 420)},
    "center": {"top": (540, 1400), "middle": (540, 1400), "bottom": (540, 450)},
}


def zone_timeline(job):
    """[(time, zone)] over the video, from each clip's zones."""
    out = []
    for c in (job.get("backdrop") or {}).get("cues", []):
        a, b, frm = float(c["start"]), float(c["end"]), float(c.get("from") or 0)
        zs = c.get("zones") or [{"t": 0, "zone": "middle"}]
        cur = zs[0]["zone"]
        for z in zs:
            if float(z["t"]) <= frm:
                cur = z["zone"]
        out.append((a, cur))
        for z in zs:
            vt = a + float(z["t"]) - frm
            if a < vt < b:
                out.append((vt, z["zone"]))
    return out or [(0.0, "middle")]


def bubble_at(t, look, timeline):
    """(cx, cy, d) for the moving bubble at time t, gliding 0.8 s to its next place."""
    spots = SPOT_AT.get(look.get("spot"), SPOT_AT["right"])
    dd = bubble_size(look)
    prev = spots[timeline[0][1]]
    cur, since = prev, 0.0
    for at, zone in timeline:
        if at > t:
            break
        nxt = spots.get(zone, spots["middle"])
        if nxt != cur:
            prev, cur, since = cur, nxt, at
    k = eo(prog(t, since, since + 0.8)) if since > 0 else 1.0
    return lerp(prev[0], cur[0], k), lerp(prev[1], cur[1], k), dd


# ---- the moving bubble over animated scenes (Kevin's right-fit video, 2026-12-02)
MB_HEAD = 600
MB_STAGE = (0, 620, 1.0)
MB_CAP_Y = 1470
MB_AT = {
    "gap": (540, 880, 600),  # between scenes: big in the middle, the speaker is the show
    "left": (225, 420, 300),
    "right": (855, 420, 300),
    "center": (540, 420, 300),
    "cta": (540, 400, 380),
    "big": (540, 410, 400),  # asked for in the brief or on the edit screen: bigger, still above the scene
    "clip": (850, 1160, 300),  # one of your clips full screen: bottom right, just above the captions
}


def scene_places(job, look):
    """[(time, place)]: where the bubble heads for each scene, leaving a little before it starts."""
    sides = {"left": ["left", "right"], "right": ["right", "left"], "center": ["center", "center"]}[look.get("spot") or "right"]
    out = [(0.0, "gap")]
    k, last_end = 0, 0.0
    cuts = [{"template": "_clip", "start": c["start"], "end": c["end"]} for c in ((job.get("backdrop") or {}).get("cuts") or [])] if is_cutaways(job) else []
    for s in sorted(list(job["plan"].get("scenes", [])) + cuts, key=lambda x: float(x["start"])):
        a, b = float(s["start"]), float(s["end"])
        if a - last_end > 0.9:
            out.append((last_end, "gap"))
        if s["template"] == "_clip":
            out.append((max(0.0, a - 0.4), "clip"))
        elif s["template"] == "cta":
            out.append((max(0.0, a - 0.4), "cta"))
        elif s.get("bubble") in MB_AT:
            out.append((max(0.0, a - 0.4), s["bubble"]))
        else:
            out.append((max(0.0, a - 0.4), sides[k % 2]))
            k += 1
        last_end = b
    return out


def scene_bubble_at(t, places):
    prev = cur = MB_AT[places[0][1]]
    since = 0.0
    for at, pl in places:
        if at > t:
            break
        nxt = MB_AT[pl]
        if nxt != cur:
            prev, cur, since = cur, nxt, at
    k = eo(prog(t, since, since + 0.6)) if since > 0 else 1.0
    return tuple(lerp(a, b, k) for a, b in zip(prev, cur))


def caption_y(look, at):
    if look.get("_mb"):
        return MB_CAP_Y
    if look["layout"] != "bubble" or not at:
        return GEOM[look["layout"]]["cap_y"]
    cx, cy, dd = at
    return int(cy - dd / 2 - 140) if cy > H / 2 else 1500


def scene_app(d, p, L, s, ao):
    """App on a phone: the clip playing inside a phone on the stage, its taps rippling."""
    info = s.get("_seg")
    x, y, w, h = PHONE
    if info is None:
        return
    rd = info["reader"]
    fr = rd.at(p)
    m = round_mask(w, h, 46)
    a = eo(prog(p, 0, 0.4)) * ao
    yy = y + 40 * (1 - a)
    d.rounded_rectangle((x - 12, yy - 12, x + w + 12, yy + h + 12), 58, fill=rgba(INK, a))
    rgba_fr = fr.convert("RGBA")
    rgba_fr.putalpha(m.point(lambda v: int(v * a)))
    d.paste(rgba_fr, (x, yy))
    d.rounded_rectangle((x - 12, yy - 12, x + w + 12, yy + h + 12), 58, outline=rgba(HOT, a), width=5)
    k = w / W
    for tp in info["taps"]:
        tt = float(tp["t"])
        if tt - 0.05 <= p < tt + 0.8:
            pp = prog(p, tt, tt + 0.6)
            r = lerp(12, 44, eo(pp))
            cx, cy = x + tp["x"] * k, yy + tp["y"] * k
            d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=rgba(HOT, 0.9 * (1 - pp) * a), width=4)
    cap = str(s.get("caption") or "")
    if cap:
        f = fit(cap, "m", 36, 700, 22)
        tw = tlen(cap, f)
        d.rounded_rectangle((540 - tw / 2 - 26, yy + h - 96, 540 + tw / 2 + 26, yy + h - 30), 33, fill=rgba(ACC, a))
        d.text((540 - tw / 2, yy + h - 85), cap, font=f, fill=rgba(WHITE, a))


SCENES["app"] = scene_app


# ---------------------------------------------------------------- one frame
def frame(t, head, job, spans, look, ctx=None):
    global SK, ST
    ctx = ctx or {}
    look = {**DEFAULT_LOOK, **look}
    SK = SKIN[look["skin"]]
    ST = look["style"]
    layout = look["layout"]
    if layout == "full":
        fit_full(job)
    img = background(t, look["background"]) if layout != "full" else Image.new("RGB", (W, H), INK)
    d = ImageDraw.Draw(img, "RGBA")
    effects = ctx.get("effects") or []
    pl = draw_backdrop(img, t, job, look, ctx.get("reader"), effects)
    if look.get("_mb"):
        at = scene_bubble_at(t, ctx.get("places") or scene_places(job, look))
    else:
        at = bubble_at(t, look, ctx.get("timeline") or [(0.0, "middle")]) if layout == "bubble" else None
    cap_y = caption_y(look, at)
    draw_taps(d, t, effects, pl, look, cap_y)
    logo = True
    cut = cut_now(job, t) if is_cutaways(job) else None
    if look.get("_mb") and cut is not None and ctx.get("reader") is not None:
        # Show something: the clip fills the screen and the bubble keeps talking over it.
        img.paste(ctx["reader"].at(float(cut.get("off") or 0) + t - float(cut["start"])), (0, 0))
        logo = cut.get("kind") != "screen"
        sh = cut_shade()
        img.paste(sh, (0, 0), sh)
    if not job.get("no_speaker"):
        draw_speaker(img, d, t, head, job, look, at)
    if is_cutaways(job) and not look.get("_mb"):
        # Hard cut to the clip while it plays (the speaker's voice and the captions keep going).
        c = cut_now(job, t)
        if c is not None and ctx.get("reader") is not None:
            img.paste(ctx["reader"].at(float(c.get("off") or 0) + t - float(c["start"])), (0, 0))
            # A screen recording already shows the app's own REACH header: no second logo on top of it.
            logo = c.get("kind") != "screen"
        sh = cut_shade()
        img.paste(sh, (0, 0), sh)
    lx, ly = GEOM[layout]["logo"]
    if at and at[1] < H / 2 and at[0] < W / 2:
        lx = W - 60  # the bubble is top left: the logo goes top right
    if lx > W / 2:
        lx -= LOGO.width
    if logo:
        img.paste(LOGO, (lx, ly), LOGO)
    draw_scenes(img, d, t, job, look, ctx.get("segs"))
    draw_caption(d, t, spans, look, cap_y)
    dur = job["duration"]
    fo = prog(t, 0, 0.25) * (1 - prog(t, dur - 0.35, dur))
    if fo < 1:
        img = Image.blend(Image.new("RGB", (W, H), INK), img, fo)
    return img


# ---------------------------------------------------------------- render
def frame_ctx(job):
    """What each drawing process opens once: the backdrop track and App on a phone clips."""
    ctx = {"effects": clip_effects(job), "timeline": zone_timeline(job), "places": scene_places(job, look_of(job))}
    tr = job.get("_track")
    if tr:
        ctx["reader"] = Reader(tr["file"], tr["w"], tr["h"])
    segs = {}
    for k, v in (job.get("_scene_segs") or {}).items():
        segs[k] = {"reader": Reader(v["file"], PHONE[2], PHONE[3]), "taps": v["taps"]}
    ctx["segs"] = segs
    return ctx


def render_part(args):
    job, a, b, path = args
    look = look_of(job)
    spans = caption_spans(job["words"], job["duration"], look["captions"])
    ctx = frame_ctx(job)
    enc = subprocess.Popen(
        [FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
         # B10.38: capped so a busy backdrop (a video behind you) stays under the 50 MB storage limit at 90 s.
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-maxrate", "4M", "-bufsize", "8M", "-pix_fmt", "yuv420p", path],
        stdin=subprocess.PIPE,
    )
    for i, head in enumerate(head_frames(job, look["layout"], a / FPS, b - a)):
        enc.stdin.write(frame((a + i) / FPS, head, job, spans, look, ctx).tobytes())
    enc.stdin.close()
    if enc.wait() != 0:
        raise RuntimeError("ffmpeg could not encode a part of the video")
    return path


def render(job):
    from multiprocessing import Pool

    n = int(round(job["duration"] * FPS))
    workers = max(1, int(job.get("workers") or os.cpu_count() or 1))
    tmp = tempfile.mkdtemp(prefix="anim-")
    prepare(job, tmp)
    step = math.ceil(n / workers)
    parts = [(job, a, min(n, a + step), os.path.join(tmp, f"part{k:02d}.mp4")) for k, a in enumerate(range(0, n, step))]
    with Pool(len(parts)) as pool:
        paths = pool.map(render_part, parts)
    lst = os.path.join(tmp, "list.txt")
    with open(lst, "w") as fh:
        fh.write("".join(f"file '{p}'\n" for p in paths))
    # The speaker's sound; an app-only how-to gets a silent track (some platforms want one).
    audio = ["-i", job["source"]] if job.get("source") and not job.get("no_speaker") else ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, *audio, "-map", "0:v", "-map", "1:a?",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-t", f"{job['duration']:.3f}", "-movflags", "+faststart", job["out"]],
        check=True,
    )
    if job.get("poster"):
        still(job, poster_time(job), job["poster"])


def prepare(job, tmp):
    """Builds the backdrop track and App on a phone clips once, before drawing (B10.38)."""
    if job.get("_prepared"):
        return
    tr = build_track(job, tmp)
    if tr:
        job["_track"] = {"file": tr[0], "w": tr[1], "h": tr[2]}
    job["_scene_segs"] = build_scene_clips(job, tmp)
    job["_prepared"] = True


def still(job, t, path):
    look = look_of(job)
    if not job.get("_prepared"):
        prepare(job, tempfile.mkdtemp(prefix="anim-"))
    head = next(head_frames(job, look["layout"], t, 1))
    frame(t, head, job, caption_spans(job["words"], job["duration"], look["captions"]), look, frame_ctx(job)).save(path, quality=86)


def poster_time(job):
    for s in job["plan"].get("scenes", []):
        if s["template"] != "cta":
            return min(job["duration"] - 0.1, float(s["start"]) + min(2.5, (float(s["end"]) - float(s["start"])) * 0.7))
    return min(job["duration"] * 0.4, job["duration"] - 0.1)



# ================================================================ evoila look (v2, Kevin 2026-12-03)
# Kevin: "utilize their color palette... I don't want you using the same motion graphics and animation
# graphics that we use for Reach... these are tech type discussions... technology based visualizations...
# get rid of that target." Everything below replaces the REACH background, bubble ring, captions,
# scene transition and scenes. Only the locked evoila hexes are used.
EV_VIOLET = (31, 21, 52)      # #1F1534
EV_GREEN = (11, 215, 161)     # #0BD7A1
EV_MINT = (11, 255, 190)      # #0BFFBE
EV_BLUE = (0, 117, 228)       # #0075E4
EV_LBLUE = (1, 144, 255)      # #0190FF
EV_INDIGO = (13, 9, 181)      # #0D09B5
EV_CREAM = (246, 240, 235)    # #F6F0EB
EV_WHITE = (255, 255, 255)

EV = {"kicker": "VMWARE CLOUD FOUNDATION"}

_EVG = {}


def _ev_grid():
    """A faint dot grid: the 'technical drawing' layer under everything."""
    if "grid" not in _EVG:
        g = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(g)
        for y in range(30, H, 60):
            for x in range(30, W, 60):
                gd.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(255, 255, 255, 22))
        _EVG["grid"] = g
    return _EVG["grid"]


def _ev_form(t):
    """The brand form: one organic green-blue-indigo shape bleeding off the bottom right edge, slowly breathing."""
    sw, sh = W // SM, H // SM
    yy, xx = np.mgrid[0:sh, 0:sw].astype(np.float32)
    cx, cy = sw * 1.02, sh * 1.06
    dx, dy = xx - cx, yy - cy
    ang = np.arctan2(dy, dx)
    r = np.sqrt((dx / (sw * 0.95)) ** 2 + (dy / (sh * 0.24)) ** 2)
    wob = 0.06 * np.sin(ang * 3 + t * 0.6) + 0.04 * np.sin(ang * 5 - t * 0.45)
    edge = 1.0 + wob
    a = np.clip((edge - r) * 40, 0, 1)
    # gradient along the form: green (left/top) -> blue -> indigo (corner)
    u = np.clip((xx / sw) * 0.55 + (yy / sh) * 0.45 - 0.35 + 0.05 * math.sin(t * 0.3), 0, 1)
    u = (u - u.min()) / max(1e-6, (u.max() - u.min()))
    stops = [(0.0, EV_GREEN), (0.45, EV_BLUE), (1.0, EV_INDIGO)]
    col = np.zeros((sh, sw, 3), np.float32)
    for (u0, c0), (u1, c1) in zip(stops, stops[1:]):
        m = (u >= u0) & (u <= u1)
        k = ((u - u0) / (u1 - u0))[m]
        for i in range(3):
            col[..., i][m] = c0[i] * (1 - k) + c1[i] * k
    out = np.zeros((sh, sw, 4), np.uint8)
    out[..., :3] = col.astype(np.uint8)
    out[..., 3] = (a * 255).astype(np.uint8)
    im = Image.fromarray(out, "RGBA").resize((W, H), Image.BILINEAR)
    # one thin tracing line just outside the form
    return im


def background(t, kind):
    img = Image.new("RGB", (W, H), EV_VIOLET)
    g = _ev_grid()
    img.paste(g, (0, 0), g)
    f = _ev_form(t)
    img.paste(f, (0, 0), f)
    return img


# ---------------------------------------------------------------- speaker: gradient ring + HUD arcs (no spin, no halo)
def name_tag(d, txt, x, y, a, size=30, center=True):
    name, _, role = txt.partition("|")
    f1 = font("b", size * 1.15)
    f2 = font("x", size * 0.72)
    w1, w2 = tlen(name, f1), tlen(role, f2)
    x1 = x - w1 / 2 if center else x
    x2 = x - w2 / 2 if center else x
    d.text((x1, y), name, font=f1, fill=rgba(EV_WHITE, a))
    if role:
        d.text((x2, y + size * 1.6), role, font=f2, fill=rgba(EV_GREEN, a))


def draw_speaker(img, d, t, head, job, look, at=None):
    if head is None:
        return
    tag = job.get("name_tag", "evoila")
    na = prog(t, 0.6, 1.0)
    cx, cy, dd = at
    cx, cy = int(cx), int(cy)
    base = head.width
    pc = pieces("bubble", base)
    s = eo(prog(t, 0.0, 0.5)) * dd / base
    if s <= 0.02:
        return
    na *= clamp((dd - 400) / 120)
    sz = max(8, int(base * s))
    rr = sz / 2
    # gradient ring (green -> indigo), fixed
    rs = int(pc["ring"].width * s)
    rb = pc["ring"].resize((rs, rs), Image.LANCZOS)
    img.paste(rb, (int(cx - rs / 2), int(cy - rs / 2)), rb)
    hi = head.resize((sz, sz)) if sz != base else head
    mk = pc["mask"].resize((sz, sz)) if sz != base else pc["mask"]
    img.paste(hi, (int(cx - sz / 2), int(cy - sz / 2)), mk)
    # HUD: two short mint arcs travelling round a thin outer track, plus tick marks
    R = rs / 2 + 16 * s * base / 300
    d.ellipse((cx - R, cy - R, cx + R, cy + R), outline=rgba(EV_WHITE, 0.16), width=2)
    a0 = (t * 38) % 360
    for off in (0, 180):
        d.arc((cx - R, cy - R, cx + R, cy + R), a0 + off, a0 + off + 34, fill=rgba(EV_MINT, 0.95), width=5)
    for k in range(4):
        ang = math.radians(45 + k * 90)
        d.line((cx + (R + 6) * math.cos(ang), cy + (R + 6) * math.sin(ang), cx + (R + 18) * math.cos(ang), cy + (R + 18) * math.sin(ang)),
               fill=rgba(EV_GREEN, 0.8), width=3)
    if na > 0.01:
        name_tag(d, tag, cx, cy + dd / 2 + 44, na, 30)


# ---------------------------------------------------------------- captions: left-bar strip, word in mint
def draw_caption(d, t, spans, look, cap_y=None):
    y0 = cap_y if cap_y is not None else 1470
    f = font("m", 52)
    for a, b, ws in spans:
        if not (a <= t < b):
            continue
        txt = " ".join(w["word"] for w in ws)
        tw = tlen(txt, f)
        x = 540 - tw / 2
        pop = clamp(eo(prog(t, a, a + 0.15)))
        d.rectangle((x - 30, y0 - 18, x + tw + 30, y0 + 76), fill=rgba(EV_VIOLET, 0.82 * pop))
        d.rectangle((x - 30, y0 - 18, x - 22, y0 + 76), fill=rgba(EV_GREEN, pop))
        # progress line under the strip
        t0, t1 = ws[0]["start"], ws[-1]["end"]
        pr = prog(t, t0, t1)
        d.rectangle((x - 22, y0 + 72, x - 22 + (tw + 52) * pr, y0 + 76), fill=rgba(EV_MINT, pop))
        for k, w in enumerate(ws):
            nxt = ws[k + 1]["start"] if k + 1 < len(ws) else w["end"] + 0.15
            now = w["start"] <= t < max(w["start"] + 0.05, min(nxt, w["end"] + 0.15))
            said = t >= w["start"]
            col = EV_MINT if now else EV_WHITE
            d.text((x, y0), w["word"], font=f, fill=rgba(col, pop * (1.0 if said else 0.5)))
            x += tlen(w["word"] + " ", f)
        return


# ---------------------------------------------------------------- scene transition: a scan line builds the scene
def draw_scenes(img, d, t, job, look, segs=None):
    ox, oy, k = MB_STAGE
    for i, s in enumerate(job["plan"].get("scenes", [])):
        a, b = float(s["start"]), float(s["end"])
        fn = SCENES.get(s["template"])
        if not (a <= t < b) or not fn:
            continue
        L = max(0.5, b - a)
        p = t - a
        cta = s["template"] == "cta"
        base = img.copy()
        stage = Stage(d, img, ox, oy, k)
        fn(stage, p, L, s, 1.0)
        top, bot = int(oy - 60), int(min(H, oy + 820))
        hgt = bot - top
        rin = eo(prog(p, 0, 0.55))
        rout = 0.0 if cta else eo(prog(t, b - 0.4, b))
        y_in = top + hgt * rin
        y_out = top + hgt * rout
        if rin < 1 or rout > 0:
            m = Image.new("L", (W, hgt), 0)
            ImageDraw.Draw(m).rectangle((0, y_out - top, W, y_in - top), fill=255)
            reg = Image.composite(img.crop((0, top, W, bot)), base.crop((0, top, W, bot)), m)
            img.paste(reg, (0, top))
            for yl, on in ((y_in, rin < 1), (y_out, 0 < rout < 1)):
                if on:
                    d.rectangle((0, yl - 14, W, yl + 14), fill=rgba(EV_MINT, 0.08))
                    d.rectangle((0, yl - 2, W, yl + 2), fill=rgba(EV_MINT, 0.9))


# ---------------------------------------------------------------- helpers
def _mono(d, x, y, txt, size, col, a, center=False):
    f = font("x", size)
    if center:
        x -= tlen(txt, f) / 2
    d.text((x, y), txt, font=f, fill=rgba(col, a))


def _chip_icon(d, x, y, sz, col, a):
    """A small chip: a square with pins, the 'module' mark."""
    d.rounded_rectangle((x, y, x + sz, y + sz), 6, outline=rgba(col, a), width=4)
    d.rectangle((x + sz * 0.32, y + sz * 0.32, x + sz * 0.68, y + sz * 0.68), fill=rgba(col, a))
    for q in (0.3, 0.5, 0.7):
        for (x0, y0, x1, y1) in ((x - 8, y + sz * q, x, y + sz * q), (x + sz, y + sz * q, x + sz + 8, y + sz * q),
                                 (x + sz * q, y - 8, x + sz * q, y), (x + sz * q, y + sz, x + sz * q, y + sz + 8)):
            d.line((x0, y0, x1, y1), fill=rgba(col, a), width=3)


def _packets(d, pts, p, a, col=None, n=3, speed=0.6):
    """Dots flowing along a polyline (a data trace)."""
    col = col or EV_MINT
    segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    lens = [math.hypot(b[0] - a_[0], b[1] - a_[1]) for a_, b in segs]
    tot = sum(lens) or 1
    for j in range(n):
        u = ((p * speed + j / n) % 1.0) * tot
        for (p0, p1), ln in zip(segs, lens):
            if u <= ln:
                k = u / ln if ln else 0
                x, y = lerp(p0[0], p1[0], k), lerp(p0[1], p1[1], k)
                d.ellipse((x - 7, y - 7, x + 7, y + 7), fill=rgba(col, a))
                break
            u -= ln


def _trace(d, pts, frac, col, a, width=4):
    """Draws a polyline up to frac (0..1) of its length."""
    segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    lens = [math.hypot(b[0] - a_[0], b[1] - a_[1]) for a_, b in segs]
    left = sum(lens) * clamp(frac)
    for (p0, p1), ln in zip(segs, lens):
        if left <= 0:
            break
        k = min(1.0, left / ln) if ln else 1
        d.line((p0[0], p0[1], lerp(p0[0], p1[0], k), lerp(p0[1], p1[1], k)), fill=rgba(col, a), width=width)
        left -= ln


# ---------------------------------------------------------------- scenes (virtual stage 1080 x 760)
def scene_stack(d, p, L, s, ao):
    """The VCF stack builds bottom-up, then the new capabilities plug in as modules with live traces."""
    l1, l2 = str(s.get("line1", "")), str(s.get("line2", ""))
    hf = fit(l1 + " " + l2, "B", 64, 980)
    a1 = prog(p, 0.1, 0.5)
    text_c(d, 540, 0, l1, hf, rgba(EV_WHITE, a1))
    text_c(d, 540, hf.size * 1.2, l2, hf, rgba(EV_GREEN, prog(p, 0.5, 0.9)))
    layers = list(s.get("layers") or [])
    n = len(layers)
    x0, x1, lh, gap = 60, 520, 86, 14
    ybot = 740
    ys = {}
    for i, lab in enumerate(layers):
        t0 = 0.3 + i * 0.22
        e = eo(prog(p, t0, t0 + 0.35))
        if e <= 0:
            continue
        y = ybot - (i + 1) * (lh + gap) + 30 * (1 - e)
        ys[i] = y + lh / 2
        fill = (EV_INDIGO, EV_BLUE, EV_INDIGO, EV_BLUE)[i % 4]
        d.rectangle((x0, y, x1, y + lh), fill=rgba(fill, e))
        d.rectangle((x0, y, x0 + 8, y + lh), fill=rgba(EV_GREEN, e))
        name, _, sub = str(lab).partition("|")
        d.text((x0 + 32, y + 10), name, font=fit(name, "b", 36, 420, 20), fill=rgba(EV_WHITE, e))
        if sub:
            _mono(d, x0 + 32, y + 52, sub, 24, EV_MINT, e)
    _mono(d, x0, ybot - n * (lh + gap) - 34, "VCF STACK", 22, EV_GREEN, prog(p, 0.3, 0.7))
    for j, m in enumerate(s.get("modules") or []):
        t0 = float(m.get("at", 2.5))
        e = eo(prog(p, t0, t0 + 0.45))
        if e <= 0:
            continue
        my = float(m.get("y", 330))
        mx = 640 + 60 * (1 - e)
        layer_y = ys.get(int(m.get("layer", 0)), my)
        pts = [(x1, layer_y), (x1 + 50, layer_y), (x1 + 50, my + 60), (mx, my + 60)]
        _trace(d, pts, prog(p, t0 + 0.2, t0 + 0.7), EV_MINT, e, 4)
        if p > t0 + 0.7:
            _packets(d, pts, p, e)
        d.rectangle((mx, my, mx + 400, my + 120), fill=rgba(EV_VIOLET, e))
        d.rectangle((mx, my, mx + 400, my + 120), outline=rgba(EV_GREEN, e), width=3)
        _chip_icon(d, mx + 26, my + 34, 52, EV_GREEN, e)
        name, _, sub = str(m.get("label", "")).partition("|")
        d.text((mx + 104, my + 22), name, font=fit(name, "b", 34, 280, 18), fill=rgba(EV_WHITE, e))
        if sub:
            d.text((mx + 104, my + 66), sub, font=fit(sub, "s", 28, 280, 16), fill=rgba(EV_CREAM, e * 0.9))
        _mono(d, mx, my - 30, "NEW", 20, EV_MINT, e)


def scene_query(d, p, L, s, ao):
    """The CFO's question typed as a query, with the line items it can't price yet."""
    head = str(s.get("head", ""))
    q = str(s.get("query", ""))
    _mono(d, 90, 10, head, 30, EV_GREEN, prog(p, 0, 0.3))
    f = fit(q, "B", 76, 900)
    n = int(clamp((p - 0.2) * 26, 0, len(q)))
    shown = q[:n]
    d.text((90, 70), shown, font=f, fill=rgba(EV_WHITE, 1))
    if int(p * 2.6) % 2 == 0 or n < len(q):
        cx = 90 + tlen(shown, f) + 8
        d.rectangle((cx, 80, cx + 12, 70 + f.size * 1.05), fill=rgba(EV_MINT, 1))
    rows = list(s.get("rows") or [])
    mf = font("x", 34)
    for i, r in enumerate(rows):
        t0 = 0.5 + i * 0.25
        e = eo(prog(p, t0, t0 + 0.3))
        if e <= 0:
            continue
        y = 300 + i * 92
        d.line((90, y + 66, 990, y + 66), fill=rgba(EV_WHITE, 0.15 * e), width=2)
        d.text((90 + 20 * (1 - e), y), r, font=mf, fill=rgba(EV_CREAM, e))
        blink = 0.55 + 0.45 * math.sin(p * 6 + i)
        tw = tlen("$ ?", mf)
        d.text((990 - tw, y), "$ ?", font=mf, fill=rgba(EV_GREEN, e * blink))


def scene_graph(d, p, L, s, ao):
    """Many capabilities as a node graph; one lights up and a trace runs to the problem the customer already pays for."""
    rnd = random.Random(11)
    nodes = []
    for gy in range(4):
        for gx in range(5):
            nodes.append((120 + gx * 210 + rnd.uniform(-50, 50), 120 + gy * 170 + rnd.uniform(-40, 40)))
    pick = int(s.get("pick", 6))
    goal = int(s.get("goal", 13))
    t_pick, t_goal = float(s.get("at_pick", 1.4)), float(s.get("at_goal", 3.1))
    dim = 1 - 0.7 * prog(p, t_pick, t_pick + 0.5)
    ap = prog(p, 0, 0.5)
    for i, (x, y) in enumerate(nodes):
        for j in (i + 1, i + 5):
            if j < len(nodes) and (j != i + 1 or (i + 1) % 5):
                x2, y2 = nodes[j]
                d.line((x, y, x2, y2), fill=rgba(EV_WHITE, 0.14 * ap * dim), width=2)
    for i, (x, y) in enumerate(nodes):
        e = eo(prog(p, i * 0.025, i * 0.025 + 0.3))
        if i in (pick, goal):
            continue
        d.ellipse((x - 14, y - 14, x + 14, y + 14), fill=rgba(EV_VIOLET, e), outline=rgba(EV_LBLUE, e * dim), width=3)
    px_, py_ = nodes[pick]
    gx_, gy_ = nodes[goal]
    # the trace between the pick and the goal
    pts = [(px_, py_), (px_, gy_), (gx_, gy_)]
    fr = prog(p, t_goal, t_goal + 0.8)
    if fr > 0:
        _trace(d, pts, fr, EV_MINT, 1, 6)
        if fr >= 1:
            _packets(d, pts, p, 1, EV_MINT, 3, 0.7)
    for idx, col, t0, key, below in ((pick, EV_GREEN, t_pick, "pick_label", False), (goal, EV_BLUE, t_goal + 0.6, "goal_label", True)):
        x, y = nodes[idx]
        lit = eob(prog(p, t0, t0 + 0.4))
        r = 14 + 20 * lit
        d.ellipse((x - r, y - r, x + r, y + r), fill=rgba(col if lit > 0 else EV_VIOLET, 1), outline=rgba(EV_LBLUE if lit <= 0 else col, 1), width=3)
        if lit > 0:
            pr = r + 10 + 14 * ((p * 1.4) % 1.0)
            d.ellipse((x - pr, y - pr, x + pr, y + pr), outline=rgba(col, 0.6 * (1 - (p * 1.4) % 1.0)), width=3)
            lab = str(s.get(key, ""))
            lf = fit(lab, "b", 40, 760, 26)
            tw = tlen(lab, lf)
            lx = clamp(x - tw / 2, 30, 1050 - tw)
            ly = y + 48 if below else y - 48 - lf.size * 1.3
            d.rectangle((lx - 14, ly - 8, lx + tw + 14, ly + lf.size * 1.3), fill=rgba(EV_VIOLET, 0.92 * clamp(lit)))
            d.text((lx, ly), lab, font=lf, fill=rgba(EV_WHITE, clamp(lit)))


def scene_pipeline(d, p, L, s, ao):
    """A delivery pipeline: each stage goes green on its spoken word, data flowing along the line."""
    title = str(s.get("title", ""))
    text_c(d, 540, 10, title, fit(title, "B", 64, 980), rgba(EV_WHITE, prog(p, 0, 0.4)))
    stages = [str(x) for x in (s.get("stages") or [])][:4]
    at = [float(x) for x in (s.get("at") or [])] + [i * 0.8 for i in range(4)]
    n = len(stages)
    xs = [140 + i * (800 / max(1, n - 1)) for i in range(n)]
    y = 360
    d.line((xs[0], y, xs[-1], y), fill=rgba(EV_WHITE, 0.2 * prog(p, 0, 0.4)), width=6)
    done_x = xs[0]
    for i in range(n):
        if p >= at[i]:
            done_x = xs[i] if i == 0 else lerp(xs[i - 1], xs[i], eo(prog(p, at[i] - 0.25, at[i] + 0.1)))
    d.line((xs[0], y, done_x, y), fill=rgba(EV_GREEN, 1), width=6)
    if done_x > xs[0]:
        _packets(d, [(xs[0], y), (done_x, y)], p, 1, EV_MINT, 2, 0.9)
    for i, lab in enumerate(stages):
        lit = prog(p, at[i], at[i] + 0.25)
        cur = at[i] <= p < (at[i + 1] if i + 1 < n else 1e9)
        r = 44
        d.ellipse((xs[i] - r, y - r, xs[i] + r, y + r), fill=rgba(EV_GREEN if lit > 0 else EV_VIOLET, 1), outline=rgba(EV_GREEN if lit > 0 else EV_LBLUE, 1), width=4)
        if lit > 0:
            tick(d, xs[i] - 18, y - 12, 36 * lit + 0.01, EV_VIOLET, 1, 7)
        else:
            _mono(d, xs[i], y - 16, f"0{i + 1}", 26, EV_LBLUE, 1, center=True)
        if cur:
            pr = r + 10 + 16 * ((p * 1.3) % 1.0)
            d.ellipse((xs[i] - pr, y - pr, xs[i] + pr, y + pr), outline=rgba(EV_MINT, 0.7 * (1 - (p * 1.3) % 1.0)), width=3)
        for k, part in enumerate(lab.split("|")):
            f = font("b", 34)
            text_c(d, xs[i], y + 70 + k * 42, part, f, rgba(EV_WHITE if lit > 0 else EV_CREAM, 1 if lit > 0 else 0.55))
        _mono(d, xs[i], y - 96, f"STAGE {i + 1}", 18, EV_GREEN if lit > 0 else EV_LBLUE, 0.9, center=True)


def scene_cta(d, p, L, s, ao):
    """End card: no target. The ask, the address on a blue bar, and the name line in mono."""
    line = str(s.get("line", ""))
    lf = fit(line, "B", 72, 980)
    text_c(d, 540, 120 + 24 * (1 - eo(prog(p, 0, 0.5))), line, lf, rgba(EV_WHITE, prog(p, 0, 0.4)))
    url = str(s.get("url", "evoila.com/us"))
    p3 = prog(p, 0.3, 0.8)
    if p3 > 0:
        bf = font("B", 58)
        bw = tlen(url, bf) + 150
        bx, by, bh = 540 - bw / 2, 270 + 20 * (1 - eo(p3)), 112
        d.rectangle((bx, by, bx + bw, by + bh), fill=rgba(EV_BLUE, p3))
        d.rectangle((bx, by, bx + 10, by + bh), fill=rgba(EV_GREEN, p3))
        text_c(d, 540 + 5, by + (bh - bf.size) / 2 - 6, url, bf, rgba(EV_WHITE, p3))
    sub = str(s.get("sub", ""))
    if sub:
        _mono(d, 540, 430, sub, 26, EV_GREEN, prog(p, 0.6, 1.1), center=True)


SCENES.update({"stack": scene_stack, "query": scene_query, "graph": scene_graph, "pipeline": scene_pipeline, "cta": scene_cta})
MB_AT["cta"] = (540, 400, 360)


# ---------------------------------------------------------------- one frame (evoila layout: kicker top left, logo top right)
def frame(t, head, job, spans, look, ctx=None):
    ctx = ctx or {}
    look = {**DEFAULT_LOOK, **look}
    img = background(t, "evoila")
    d = ImageDraw.Draw(img, "RGBA")
    at = scene_bubble_at(t, ctx.get("places") or scene_places(job, look))
    draw_speaker(img, d, t, head, job, look, at)
    img.paste(LOGO, (W - 60 - LOGO.width, 60), LOGO)
    kf = font("x", 26)
    d.text((60, 66), str(job.get("kicker") or EV["kicker"]).upper()[:34], font=kf, fill=rgba(EV_GREEN, 1))
    d.rectangle((60, 106, 60 + 56, 110), fill=rgba(EV_GREEN, 1))
    draw_scenes(img, d, t, job, look, ctx.get("segs"))
    draw_caption(d, t, spans, look, MB_CAP_Y)
    dur = job["duration"]
    fo = prog(t, 0, 0.25) * (1 - prog(t, dur - 0.35, dur))
    if fo < 1:
        img = Image.blend(Image.new("RGB", (W, H), EV_VIOLET), img, fo)
    return img



# ---------------------------------------------------------------- face
def find_face(source, out):
    """Where the speaker's face is: the middle (median) face box over the clip, sampled twice a second."""
    import cv2

    cap = cv2.VideoCapture(source)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    casc = cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml"))
    boxes = []
    every = max(1, int(round(fps / 2)))
    i = 0
    while cap.grab():
        if i % every == 0:
            ok, img = cap.retrieve()
            if ok:
                g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                found = casc.detectMultiScale(g, scaleFactor=1.1, minNeighbors=6, minSize=(int(min(w, h) * 0.12),) * 2)
                if len(found):
                    boxes.append(max(found, key=lambda r: r[2] * r[3]))
        i += 1
    cap.release()
    res = {"w": w, "h": h, "found": len(boxes), "face": None}
    if len(boxes) >= 2:
        x, y, bw, bh = (float(np.median([b[k] for b in boxes])) for k in range(4))
        res["face"] = {"cx": x + bw / 2, "cy": y + bh / 2, "fs": max(bw, bh)}
    with open(out, "w") as fh:
        json.dump(res, fh)
    return res


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "face":
        print(json.dumps(find_face(sys.argv[2], sys.argv[3])))
    elif cmd == "render":
        render(json.load(open(sys.argv[2])))
    elif cmd == "frames":
        job = json.load(open(sys.argv[2]))
        for t in [float(x) for x in sys.argv[3:]]:
            still(job, t, os.path.join(os.path.dirname(job["out"]) or ".", f"frame_{t:05.2f}.jpg"))
    else:
        print(__doc__)
        sys.exit(2)
