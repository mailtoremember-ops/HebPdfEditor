"""Pictures to insert, and the saved signatures (one PNG file each)."""
import base64
import io
import os
import re

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

FOLDER = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "HebPdfEditor", "signatures")
TYPES = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")


def png(img):
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def url(data):
    return "data:image/png;base64," + base64.b64encode(data).decode()


def as_is(path):
    """The file's own bytes when possible; converted only if the PDF could not show it as seen."""
    with Image.open(path) as img:
        if img.format in ("PNG", "JPEG") and img.getexif().get(274, 1) == 1:  # 274: orientation
            with open(path, "rb") as f:
                return f.read()
        return png(ImageOps.exif_transpose(img).convert("RGBA"))


def _open(source):
    img = Image.open(io.BytesIO(source) if isinstance(source, bytes) else source)
    img = ImageOps.exif_transpose(img).convert("RGBA")
    return img, Image.alpha_composite(Image.new("RGBA", img.size, "white"), img)


def _cropped(img, alpha):
    """(PNG cut to what is visible, that part as fractions of the whole)."""
    img.putalpha(ImageChops.multiply(alpha, img.getchannel("A")))
    box = img.getchannel("A").getbbox()
    if not box:
        raise ValueError("לא נשאר תוכן אחרי הסרת הרקע")
    w, h = img.size
    return png(img.crop(box)), (box[0] / w, box[1] / h, box[2] / w, box[3] / h)


def remove_white(source, low=30, high=110):
    """All the paper goes, also inside letters and loops: for handwriting and signatures."""
    img, flat = _open(source)
    gray = flat.convert("L")
    # the paper's brightness around every point (the ink erased), so shadows go too
    k = max(1, max(img.size) // 300)
    back = gray.reduce(k).filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(4))
    ink = ImageChops.subtract(back.resize(img.size), gray)
    return _cropped(img, ink.point(lambda d: max(0, min(255, (d - low) * 255 // (high - low)))))


def remove_surround(source, light=225):
    """Only the light background reaching the edges goes; colors and enclosed white stay."""
    img, flat = _open(source)
    r, g, b = flat.convert("RGB").split()
    darkest = ImageChops.darker(ImageChops.darker(r, g), b)
    paper = darkest.point(lambda v: 255 if v >= light else 0)
    # flood from a frame around the picture; on a reduced copy when large, to stay quick
    k = max(1, -(-max(img.size) // 1600))
    small = ImageOps.expand(paper.reduce(k).point(lambda v: 255 if v > 127 else 0), 1, 255)
    ImageDraw.floodfill(small, (0, 0), 128)
    outside = small.crop((1, 1, small.width - 1, small.height - 1)).point(lambda v: 255 if v == 128 else 0)
    outside = outside.resize(img.size, Image.NEAREST)
    if k > 1:
        outside = ImageChops.multiply(outside.filter(ImageFilter.MaxFilter(2 * k + 1)), paper)
    alpha = ImageOps.invert(outside)
    edge = ImageChops.subtract(outside.filter(ImageFilter.MaxFilter(3)), outside)
    alpha.paste(darkest.point(lambda v: min(255, (255 - v) * 3)), mask=edge)  # no white fringe
    return _cropped(img, alpha)


def clean(source):
    """Signature from a path or bytes: background made transparent, empty margins cut."""
    return remove_white(source)[0]


def _path(name):
    return os.path.join(FOLDER, name + ".png")


def names():
    if not os.path.isdir(FOLDER):
        return []
    return sorted(f[:-4] for f in os.listdir(FOLDER) if f.lower().endswith(".png"))


def last():
    """The signature used most recently, or None."""
    return max(names(), key=lambda n: os.path.getmtime(_path(n)), default=None)


def read(name):
    with open(_path(name), "rb") as f:
        return f.read()


def touch(name):
    os.utime(_path(name))


def save(name, data):
    """Save under a free name, never over an existing signature. Returns the name used."""
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name or "").strip(" .")[:60] or "חתימה"
    name, n = base, 1
    while os.path.exists(_path(name)):
        n += 1
        name = f"{base} {n}"
    os.makedirs(FOLDER, exist_ok=True)
    with open(_path(name), "xb") as f:
        f.write(data)
    return name


def delete(name):
    os.remove(_path(name))

