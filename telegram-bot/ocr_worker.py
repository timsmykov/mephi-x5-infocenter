"""Short-lived Linux worker. Only file bytes on stdin, no bot credentials."""
import io
import json
import os
import re
import resource
import subprocess
import sys
import tempfile
from time import monotonic

from PIL import Image, ImageOps

MAX_PAGES = 5
MAX_PIXELS = 20_000_000
MAX_TEXT = 5000
DEADLINE = monotonic() + 12


class Unreadable(Exception):
    pass


def run_tool(command, content, limit=256_000):
    with tempfile.TemporaryFile() as output:
        subprocess.run(command, input=content, stdout=output, stderr=subprocess.DEVNULL,
                       check=True, timeout=max(0.1, DEADLINE - monotonic()))
        if output.tell() > limit:
            raise Unreadable("large")
        output.seek(0)
        return output.read()


def load_image(content, formats):
    with Image.open(io.BytesIO(content), formats=formats) as source:
        if source.width * source.height > MAX_PIXELS or getattr(source, "n_frames", 1) != 1:
            raise Unreadable("pixels")
        source.draft("RGB", (1800, 1800))
        image = ImageOps.exif_transpose(source)
        image.thumbnail((2200, 2200))
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        return image.convert("RGB")


def recognize(image):
    gray = ImageOps.autocontrast(image.convert("L"))
    if max(gray.size) < 1100:
        gray = gray.resize((gray.width * 2, gray.height * 2), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    gray.save(buffer, "PPM")
    data = run_tool(["tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm", "6", "tsv"],
                    buffer.getvalue(), 1_000_000)
    words = []
    confidence = []
    for line in data.decode().splitlines()[1:]:
        fields = line.split("\t", 11)
        if len(fields) == 12 and fields[0] == "5" and fields[11].strip():
            words.append(fields[11])
            confidence.append(float(fields[10]))
    if not confidence or sum(confidence) / len(confidence) < 55:
        return ""
    return " ".join(words)


def has_text(text):
    return len(re.findall(r"[a-zа-яё0-9]", text, re.I)) >= 4


def text_layer(content, page, number, total):
    # AnyDoc only handles the embedded text locally. Never opt into hosted OCR.
    try:
        part = content
        if total > 1:
            with tempfile.TemporaryDirectory() as work:
                run_tool(["pdfseparate", *page, "-", work + "/page-%d.pdf"], content)
                with open(f"{work}/page-{number}.pdf", "rb") as stream:
                    part = stream.read(16_000_001)
                if len(part) > 16_000_000:
                    raise Unreadable("large")
        # Release native thread pools before allocating Poppler raster buffers.
        parser = ("import sys,anydoc; sys.stdout.write(anydoc.to_markdown_bytes("
                  "sys.stdin.buffer.read(), format='pdf', ocr='reject'))")
        return run_tool([sys.executable, "-I", "-c", parser], part).decode()
    except (OSError, subprocess.CalledProcessError, ValueError):
        pass
    return run_tool(["pdftotext", *page, "-layout", "-", "-"], content).decode()


def read_pdf(content):
    info = run_tool(["pdfinfo", "-"], content).decode(errors="replace")
    pages = re.search(r"^Pages:\s+([0-9]+)", info, re.M)
    if not pages or not int(pages[1]):
        raise Unreadable("invalid")
    if int(pages[1]) > MAX_PAGES:
        raise Unreadable("pages")
    texts = []
    skipped = []
    for number in range(1, int(pages[1]) + 1):
        page = ["-f", str(number), "-l", str(number)]
        text = text_layer(content, page, number, int(pages[1]))
        text = " ".join(text.split())
        # A scan may also have an embedded page number or short running header.
        if len(text) < 40 or not has_text(text):
            bitmap = run_tool(["pdftoppm", *page, "-singlefile", "-scale-to", "1900", "-"],
                              content, 12_000_000)
            scanned = recognize(load_image(bitmap, ["PPM"]))
            if not has_text(text) or len(scanned) > len(text) + 10:
                text = scanned
        if has_text(text):
            texts.append(f"[Стр. {number}] {text}")
        else:
            skipped.append(number)
    return {"text": "\n".join(texts), "skipped": skipped}


def main():
    resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (13 << 20, 13 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    os.umask(0o077)
    content = sys.stdin.buffer.read()
    if content.startswith(b"%PDF-") and "--vision" not in sys.argv:
        result = read_pdf(content)
    else:
        image = load_image(content, ["JPEG", "PNG", "WEBP"])
        if "--vision" in sys.argv:
            image.thumbnail((1400, 1400))
            image.info.clear()
            image.save(sys.stdout.buffer, "JPEG", quality=86)
            return
        text = recognize(image)
        result = {"text": text if has_text(text) else "", "photo": True}
    if len(result["text"]) > MAX_TEXT:
        raise Unreadable("large")
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Unreadable as exc:
        sys.exit(str(exc))
    except subprocess.TimeoutExpired:
        sys.exit("timeout")
    except FileNotFoundError:
        sys.exit("missing")
    except (OSError, ValueError, subprocess.CalledProcessError, Image.DecompressionBombError):
        sys.exit("invalid")
