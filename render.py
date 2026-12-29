"""Render a quote in the @digrajsir.says tweet-card style.

Instagram's own size: 1080 x 1350 (4:5). Everything stays inside the centre
so nothing gets cut when the profile grid shows posts as 3:4 rectangles.
"""
import os
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
A = HERE / "assets"
FONT = str(A / "LiberationSans-Regular.ttf")
BOLD = str(A / "LiberationSans-Bold.ttf")
HINDI_FONT = str(A / "Poppins-Regular.ttf")

W, H = 1080, 1350
LEFT = 110                    # grid crop removes ~34 px each side; keep a wide margin
MAXW = W - 2 * LEFT           # 860 px for the text
NAME, HANDLE = "Digraj Singh Rajput", "@DigrajSinghRajput"


def is_hindi(t):
    return any("ऀ" <= c <= "ॿ" for c in t)


def wrap(draw, text, font, maxw):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= maxw or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    lines.append(cur)
    return lines


def circle(img, size):
    img = img.resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    return img, mask.resize((size, size), Image.LANCZOS)


def render(text, out, font_path=None):
    # Keep the writer's line breaks (stacked lines like "You can lose and still continue.\nYou can...")
    paras = [" ".join(p.split()) for p in str(text).replace("\\n", "\n").split("\n")]
    paras = [p for p in paras if p] or [""]
    text = " ".join(paras)
    font_path = font_path or (HINDI_FONT if is_hindi(text) else
                              (str(A / os.environ["CARD_FONT"]) if os.environ.get("CARD_FONT") else FONT))
    # Each page can have its own look (set in its .env): CARD_THEME=white|black, CARD_NAME, CARD_HANDLE, CARD_AVATAR
    white = os.environ.get("CARD_THEME", "black").lower() == "white"
    bg, fg, sub = ("white", "#0f1419", "#536471") if white else ("black", "white", "#e7e7e7")
    name = os.environ.get("CARD_NAME", NAME); handle = os.environ.get("CARD_HANDLE", HANDLE)
    avatar = Path(os.environ.get("CARD_AVATAR", "")) if os.environ.get("CARD_AVATAR") else A / "avatar.png"
    if not avatar.is_absolute(): avatar = HERE / avatar
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)

    # Bigger text for short quotes, smaller for long ones - always readable in the grid
    # Bigger text for short quotes; longer "tweet-style" quotes get smaller text and more lines
    for size, max_lines in ((68, 6), (62, 7), (56, 8), (52, 9), (48, 10), (44, 11), (40, 13)):
        f = ImageFont.truetype(font_path, size)
        lines = []
        for i, p in enumerate(paras):
            if i: lines.append(None)                      # small gap between stacked lines
            lines += wrap(d, p, f, MAXW)
        if sum(0.5 if l is None else 1 for l in lines) <= max_lines: break
    lh = int(size * 1.42)

    # Header (photo, name, blue tick, handle)
    av = 124
    bold_path = str(A / os.environ["CARD_FONT_BOLD"]) if os.environ.get("CARD_FONT_BOLD") else BOLD
    name_f, handle_f = ImageFont.truetype(bold_path, 40), ImageFont.truetype(bold_path, 31)
    header_h, gap = av, 64
    block = header_h + gap + int(sum(lh * (0.5 if l is None else 1) for l in lines))
    top = max(150, (H - block) // 2 - 20)   # centred, a touch above the middle

    pic, mask = circle(Image.open(avatar).convert("RGB"), av)
    img.paste(pic, (LEFT, top), mask)
    tx = LEFT + av + 28
    d.text((tx, top + 18), name, font=name_f, fill=fg)
    nw = d.textlength(name, font=name_f)
    badge, bmask = circle(Image.open(A / "badge.png").convert("RGB"), 40)
    img.paste(badge, (int(tx + nw + 14), top + 20), bmask)
    d.text((tx, top + 72), handle, font=handle_f, fill=sub)

    # Quote
    y = top + header_h + gap
    for line in lines:
        if line is None:
            y += lh // 2; continue
        d.text((LEFT, y), line, font=f, fill=fg)
        y += lh

    img.save(out, quality=95)
    return out


if __name__ == "__main__":
    render(sys.argv[1], sys.argv[2])
