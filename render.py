"""Render a quote in the @digrajsir.says tweet-card template (1280x1280)."""
import sys, textwrap
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
FONT = str(HERE / "assets/LiberationSans-Regular.ttf")
SIZE, X, Y0, MAXW, LH, FS = 1280, 128, 642, 880, 72, 47

def wrap(draw, text, font):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= MAXW: cur = t
        else: lines.append(cur); cur = w
    lines.append(cur); return lines

HINDI_FONT = str(HERE / "assets/Poppins-Regular.ttf")

def render(text, out, font_path=None):
    if font_path is None:  # Hindi (Devanagari) text gets a font that supports it
        font_path = HINDI_FONT if any("ऀ" <= c <= "ॿ" for c in text) else FONT
    img = Image.new("RGB", (SIZE, SIZE), "black")
    img.paste(Image.open(HERE / "assets/header.png"), (100, 440))
    d = ImageDraw.Draw(img); f = ImageFont.truetype(font_path, FS)
    for i, line in enumerate(wrap(d, text, f)):
        d.text((X, Y0 + i * LH), line, font=f, fill="white")
    img.save(out, quality=95); return out

if __name__ == "__main__":
    render(sys.argv[1], sys.argv[2])
