"""Role-checked source links and raster previews of indexed excerpts."""
from dataclasses import dataclass
from io import BytesIO
import re
from textwrap import wrap

REFERENCE = re.compile(r"(src|snap)_([a-z0-9-]+)_([a-z0-9-]+)_([1-9][0-9]{0,15})")


@dataclass(frozen=True)
class Citation:
    source_id: str
    slug: str
    chunk_id: int
    title: str

    @property
    def chunk_key(self):
        return f"{self.slug}#{self.chunk_id}"

    def url(self, username, *, snapshot=False):
        if not re.fullmatch(r"[a-z0-9_]{5,32}", username or ""):
            return None
        mode = "snap" if snapshot else "src"
        payload = f"{mode}_{self.source_id}_{self.slug}_{self.chunk_id}"
        if len(payload) <= 64 and REFERENCE.fullmatch(payload):
            return f"https://t.me/{username}?start={payload}"
        return None


def excerpt_preview(title, text):
    from PIL import Image, ImageDraw, ImageFont

    regular = ImageFont.truetype("DejaVuSans.ttf", 23)
    heading = ImageFont.truetype("DejaVuSans-Bold.ttf", 26)
    title_lines = wrap(title, width=59)[:3]
    lines = []
    for line in text.splitlines():
        lines.extend(wrap(line, width=65) or [""])
    cropped = len(lines) > 25
    lines = lines[:25]
    height = 138 + 35 * len(title_lines) + 32 * len(lines)
    image = Image.new("RGB", (1100, height), "#faf9f7")
    draw = ImageDraw.Draw(image)
    draw.text((40, 30), "ФРАГМЕНТ ИЗ БАЗЫ ЗНАНИЙ", fill="#61556a", font=regular)
    y = 69
    for line in title_lines:
        draw.text((40, y), line, fill="#252235", font=heading)
        y += 35
    y += 15
    for line in lines:
        draw.text((40, y), line, fill="#342e3c", font=regular)
        y += 32
    if cropped:
        draw.text((40, y + 6), "Продолжение доступно по ссылке на фрагмент.", fill="#61556a", font=regular)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
