"""Coloured quote designs for the second page (no tweet header):

BOLD       flat solid colour (red, navy, mustard, brown, black) + handwritten font
SOFT       pink/orange watercolour + black brush capitals (comfort, letters)
EDITORIAL  grainy textured paper (deep blue, black, red) + cream serif type

All 1080x1350 (4:5) with wide margins, so Instagram's 3:4 grid crop never cuts text.
Only Pillow is needed. Fonts: Caveat, Permanent Marker, DM Serif Display (all free, OFL/Apache).
"""
import random
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageChops

A = Path(__file__).parent / "assets"
W, H, LEFT = 1080, 1350, 120
MAXW = W - 2 * LEFT

BOLD_COLOURS = {"red": "#b3261e", "navy": "#1c2b4a", "mustard": "#c99a1e", "brown": "#5c3b28", "black": "#141414"}
PAPER_COLOURS = {"deep blue": "#1d2f55", "black": "#161616", "red": "#7d1d1d"}
CREAM = "#f1e6cf"


def _font(name, size, bold=False):
    f = ImageFont.truetype(str(A / name), size)
    if bold:
        try: f.set_variation_by_name("Bold")
        except Exception: pass
    return f


def _wrap(d, text, f, maxw):
    out = []
    for para in text.split("\n"):
        if not para.strip(): out.append(""); continue
        cur = ""
        for w in para.split():
            t = (cur + " " + w).strip()
            if d.textlength(t, font=f) <= maxw or not cur: cur = t
            else: out.append(cur); cur = w
        out.append(cur)
    return out


def _fit(d, text, font_name, sizes, max_h, bold=False, spacing=1.25):
    want = len([l for l in text.split("\n") if l.strip()])
    if want >= 3:     # lists / number lines: keep each line on one row if the text can stay big enough
        for s in sizes:
            if s < 52: break
            f = _font(font_name, s, bold); lines = _wrap(d, text, f, MAXW); lh = int(s * spacing)
            h = sum(lh // 2 if not l else lh for l in lines)
            if len([l for l in lines if l]) == want and h <= max_h: return f, lines, lh, h
    for s in sizes:
        f = _font(font_name, s, bold)
        lines = _wrap(d, text, f, MAXW)
        lh = int(s * spacing)
        h = sum(lh // 2 if not l else lh for l in lines)
        if h <= max_h: return f, lines, lh, h
    return f, lines, lh, h


def _draw_block(img, text, font_name, sizes, colour, signoff, sign_font, sign_colour, bold=False, spacing=1.25,
                upper=False):
    d = ImageDraw.Draw(img)
    text = "\n".join(l.strip() for l in str(text).replace("\\n", "\n").split("\n"))
    if upper: text = text.upper()
    f, lines, lh, h = _fit(d, text, font_name, sizes, 820, bold, spacing)
    sf = _font(sign_font, 40)
    total = h + (110 if signoff else 0)
    y = max(170, (H - total) // 2)
    for l in lines:
        if not l: y += lh // 2; continue
        d.text((LEFT, y), l, font=f, fill=colour); y += lh
    if signoff:
        d.text((LEFT, y + 60), signoff, font=sf, fill=sign_colour)
    return img


def bold(text, out, colour="red", signoff=""):
    bg = BOLD_COLOURS.get(colour, colour)
    img = Image.new("RGB", (W, H), bg)
    ink = "#141414" if colour == "mustard" else "#fbf7ee"
    _draw_block(img, text, "Caveat.ttf", (110, 100, 92, 84, 76, 70, 64, 58), ink, signoff, "Caveat.ttf", ink,
                bold=True, spacing=1.12)
    img.save(out, quality=95); return out


def soft(text, out, colour="pink", signoff="", seed=None):
    rnd = random.Random(seed if seed is not None else text)
    base = (252, 236, 228) if colour == "pink" else (253, 236, 214)
    palette = ([(244, 170, 185), (250, 196, 170), (247, 150, 160), (255, 214, 196)] if colour == "pink" else
               [(250, 180, 120), (247, 150, 110), (252, 205, 150), (244, 170, 185)])
    small = Image.new("RGB", (W // 4, H // 4), base)
    for _ in range(14):                       # soft watercolour blobs, drawn small and blurred (fast)
        layer = Image.new("RGB", small.size, base)
        ld = ImageDraw.Draw(layer)
        cx, cy = rnd.randint(-30, W // 4 + 30), rnd.randint(-30, H // 4 + 30)
        r = rnd.randint(40, 120)
        ld.ellipse((cx - r, cy - int(r * rnd.uniform(.6, 1.2)), cx + r, cy + int(r * rnd.uniform(.6, 1.2))),
                   fill=rnd.choice(palette))
        layer = layer.filter(ImageFilter.GaussianBlur(rnd.randint(10, 22)))
        small = ImageChops.multiply(small, layer) if rnd.random() < .5 else Image.blend(small, layer, .45)
    img = small.resize((W, H), Image.BICUBIC)
    grain = Image.effect_noise((W, H), 18).convert("RGB")
    img = Image.blend(img, ImageChops.multiply(img, grain.point(lambda v: 200 + v // 5)), .5)
    _draw_block(img, text, "PermanentMarker.ttf", (86, 78, 70, 64, 58, 52, 48), "#141414", signoff,
                "PermanentMarker.ttf", "#141414", spacing=1.3, upper=True)
    img.save(out, quality=95); return out


def editorial(text, out, colour="deep blue", signoff=""):
    bg = PAPER_COLOURS.get(colour, colour)
    img = Image.new("RGB", (W, H), bg)
    grain = Image.effect_noise((W, H), 40).convert("RGB")             # paper grain
    fibre = Image.effect_noise((W // 3, H // 3), 60).convert("RGB").resize((W, H)).filter(ImageFilter.GaussianBlur(2))
    img = Image.blend(img, ImageChops.overlay(img, grain), .35)
    img = Image.blend(img, ImageChops.overlay(img, fibre), .25)
    _draw_block(img, text, "DMSerifDisplay.ttf", (84, 76, 70, 64, 58, 52, 48), CREAM, signoff,
                "DMSerifDisplay.ttf", CREAM, spacing=1.3)
    img.save(out, quality=95); return out


SOFT_WORDS = ("tired", "rest", "okay", "ok.", "hard day", "deserve", "proud of you", "still standing", "breathe", "heal",
              "gentle", "letter", "dear", "it's fine", "cry", "slow", "soft", "hug", "home", "safe", "alone")


def pick(text, n):
    """Which look for the n-th card: comfort lines get SOFT; the rest rotate tweet / BOLD / EDITORIAL."""
    t = text.lower()
    if any(w in t for w in SOFT_WORDS) or text.count("\n") >= 4:
        return ("soft", ["pink", "orange"][n % 2])
    order = ["tweet", "bold", "editorial", "bold", "tweet", "editorial"]
    k = order[n % len(order)]
    if k == "bold": return ("bold", list(BOLD_COLOURS)[n % len(BOLD_COLOURS)])
    if k == "editorial": return ("editorial", list(PAPER_COLOURS)[n % len(PAPER_COLOURS)])
    return ("tweet", "white")


def render_design(style, text, out, colour, signoff=""):
    return {"bold": bold, "soft": soft, "editorial": editorial}[style](text, out, colour=colour, signoff=signoff)
