"""Band-cutting PDF editor: moves page strips as vectors, never retypes text."""
import copy
import functools
import html
import os
import re
import unicodedata
import pymupdf

SCALE = 2  # pixels per point for the ink scan

# the system fonts, plus fonts installed for the current user only
FONT_DIRS = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts")]
FIRST = ["David", "Times New Roman", "FrankRuehl", "Arial", "Calibri"]  # listed at the top


@functools.lru_cache(maxsize=None)
def font_files():
    """{name: (regular path, bold path)} of every installed font that has Hebrew letters."""
    regular, bold = {}, {}
    for folder in FONT_DIRS:
        for root, _, files in os.walk(folder):
            for file in sorted(files):
                if not file.lower().endswith((".ttf", ".otf")):
                    continue
                path = os.path.join(root, file)
                try:
                    f = pymupdf.Font(fontfile=path)
                    if not f.has_glyph(0x05D0) or f.is_italic:
                        continue
                    name = re.sub(r"[ -](Regular|Book|Bold)\b", "", f.name).strip()
                    heavy = bool(f.is_bold) or bool(re.search(r"\bBold$", f.name))
                except Exception:
                    continue  # a damaged or unsupported font file
                (bold if heavy else regular).setdefault(name, path)
    return {n: (regular.get(n) or bold[n], bold.get(n) or regular[n]) for n in {*regular, *bold}}


QUICK = {  # common fonts, found by file name without scanning
    "David": ("david.ttf", "davidbd.ttf"),
    "Times New Roman": ("times.ttf", "timesbd.ttf"),
    "FrankRuehl": ("frank.ttf", "frank.ttf"),
    "Arial": ("arial.ttf", "arialbd.ttf"),
    "Calibri": ("calibri.ttf", "calibrib.ttf"),
}


def font_paths(name):
    """(regular, bold) files of a font, or None. Scans the computer only for uncommon fonts."""
    if name in QUICK:
        paths = tuple(os.path.join(FONT_DIRS[0], f) for f in QUICK[name])
        if os.path.exists(paths[0]):
            return paths
    return font_files().get(name)


@functools.lru_cache(maxsize=None)
def glyph_table(path):
    """{glyph id: what it really shows}, read from an installed font."""
    font, table = pymupdf.Font(fontfile=path), {}
    for code in [*range(0x20, 0x7f), *range(0x591, 0x5f5), *range(0xfb1d, 0xfb4f)]:
        if unicodedata.category(chr(code)) == "Cn" or code == 0x5c6:
            continue  # unused codes and the rare inverted nun would show as an empty square
        gid = font.has_glyph(code)
        if gid:  # presentation forms (shin with its dot, vav with holam) are split into their parts
            table.setdefault(gid, unicodedata.normalize("NFD", chr(code)))
    return table


def plain_name(name):
    """"TimesNewRomanPS-BoldMT", "Times New Roman" and "David,Bold" -> one spelling per family."""
    name = re.sub(r"[ ,_-]", "", name).lower()
    return re.sub(r"(psmt|bold|regular|italic|mt|ps)+$", "", name)


def installed_paths(name):
    """(regular, bold) files of the font a PDF calls by this name, or None."""
    wanted = plain_name(name)
    for known in QUICK:
        if plain_name(known) == wanted:
            return font_paths(known)
    return next((p for n, p in font_files().items() if plain_name(n) == wanted), None)


def installed_name(name):
    """The name in our font list of the font a PDF calls by this name, or None."""
    wanted = plain_name(name)
    for known in QUICK:  # no need to scan the computer for these
        if plain_name(known) == wanted and font_paths(known):
            return known
    return next((n for n in font_files() if plain_name(n) == wanted), None)


# internal labels some programs write instead of a font name: F1, TT2, T1_0, C2_0, TTE1A2B3C0t00
NAMELESS = re.compile(r"(F|TT|TTE|T|C|CID|R|G)\d[0-9A-F]*(t\d+)?|(T1|C2)_\d+|(Type3|Unnamed|GlyphLess).*", re.I)


def true_glyphs(name, glyphs):
    """Some PDFs label glyphs wrongly. If the same font is installed, ask it instead."""
    name = name.split("+")[-1]
    paths = installed_paths(name)
    if not paths:
        return {}
    table = glyph_table(paths["Bold" in name])
    # trust it only if the plain letters have the same glyph numbers in both
    letters = [(g, t) for g, t in glyphs if len(t) == 1 and "א" <= t <= "ת"]
    return table if letters and all(table.get(g, "").startswith(t) for g, t in letters) else {}


def fonts(everything=False):
    """The common fonts; all installed ones if asked for, or if already scanned."""
    if everything or font_files.cache_info().currsize:
        names = set(font_files())
    else:
        names = {n for n, (r, _) in QUICK.items() if os.path.exists(os.path.join(FONT_DIRS[0], r))}
    names = sorted(names, key=lambda n: (FIRST.index(n) if n in FIRST else len(FIRST), n.lower()))
    return names or ["ברירת מחדל"]


@functools.lru_cache(maxsize=None)
def rtl_sides_swapped():
    """MuPDF reads "text-align: left/right" backwards in right-to-left text.
    Checked by trying, in case a later version fixes it."""
    page = pymupdf.open().new_page(width=200, height=50)
    page.insert_htmlbox(page.rect, '<div dir="rtl">א</div>', css="div{text-align:left}")
    return page.get_text("words")[0][0] > 100


class Editor:
    def __init__(self, path=None):
        """Open a file, or with no path start a new document: one blank A4 page."""
        if path is None:
            self.src = pymupdf.open()
            self.src.new_page()
        else:
            self.src = pymupdf.open(path)
        self.blank = 0 if path is None else None  # key of a new document's blank page
        if self.src.needs_pass:
            raise ValueError("הקובץ מוגן בסיסמה")
        self.original = len(self.src)  # pages in the file as opened; later numbers are added pages
        for p in self.src:
            p.remove_rotation()
        # per page: segments [kind, top, bottom] in source coords, plus erased rects
        self.pages = [self._new_page(n) for n in range(len(self.src))]
        self.history, self.future, self.cache = [], [], {}
        self.images = {}  # floating pictures (clickable, never snapped): piece -> (original, part of it shown)
        self.versions = {}  # page key -> how many times its look changed
        self.rev = self.saved = self.last_rev = 0  # which state is shown, and which one is on disk

    @property
    def dirty(self):
        return self.rev != self.saved

    def _changed(self):
        """A new edit: give it its own number and forget what could be redone."""
        self.last_rev += 1
        self.rev = self.last_rev
        self.future.clear()

    def _new_page(self, n):
        """The state of source page n before any edit."""
        r = self.src[n].rect
        return {"src": n, "size": (r.width, r.height), "segs": [["src", 0.0, r.height]],
                "erased": [], "texts": [], "base": None}

    def _drop(self, key):
        self.cache.pop(key, None)
        self.versions[key] = self.versions.get(key, 0) + 1

    def __len__(self):
        return len(self.pages)

    @property
    def is_empty(self):
        """A new document that is still just its blank page: the first pages added take its place."""
        return self.blank is not None and self.keys() == [self.blank] and self._untouched(0)

    # ---------- composing ----------
    def _page_doc(self, i):
        st = self.pages[i]
        W, H = st["size"]
        out = pymupdf.open()
        page = out.new_page(width=W, height=H)
        y = 0.0
        for kind, a, b in st["segs"]:
            h = b - a
            if kind == "src" and h > 0.5:
                part = self._clean(i, a, b, st["erased"])
                page.show_pdf_page(pymupdf.Rect(0, y, W, y + h), part, 0,
                                   clip=pymupdf.Rect(0, a, W, b))
            y += h
        for t in st["texts"]:
            self._write(page, t)
        return out

    def _write(self, page, t):
        css, archive, family = "", None, "sans-serif"
        paths = font_paths(t["font"])
        if paths:
            archive, family = pymupdf.Archive(), "user"
            for alias, path, weight in zip(("r", "b"), paths, ("normal", "bold")):
                with open(path, "rb") as f:  # short alias: file names with spaces break the CSS
                    archive.add(f.read(), alias + os.path.splitext(path)[1])
                css += (f"@font-face{{font-family:user;font-weight:{weight};"
                        f"src:url({alias}{os.path.splitext(path)[1]});}}")
        align = t.get("align", "right")  # right is the natural side of the text: nothing to say
        if align == "left" and rtl_sides_swapped():
            align = "right"
        if t.get("align", "right") != "right":
            css += f"div{{text-align:{align};}}"
        css += (f"body{{margin:0;}} div{{font-family:{family};font-size:{t['size']}px;"
                f"line-height:{t.get('spacing', 1.2)};font-weight:{'bold' if t['bold'] else 'normal'};}}")
        body = ""
        for text, b, s, italic, underline in self._runs(t["text"], t["bold"], t["size"]):
            piece = html.escape(text).replace("  ", "\u00a0 ").replace("\n", "<br>")
            for tag, on in (("u", underline), ("i", italic), ("b", b)):
                if on:
                    piece = f"<{tag}>{piece}</{tag}>"
            body += f'<span style="font-size:{s}px">{piece}</span>'
        if "base" in t:  # trial render to learn where this font puts its baseline
            probe = pymupdf.open().new_page(width=page.rect.width, height=page.rect.height)
            probe.insert_htmlbox(pymupdf.Rect(t["x0"], 0, t["x1"], page.rect.height),
                                 f'<div dir="rtl">{body}</div>', css=css, archive=archive)
            spans = [s for b in probe.get_text("dict")["blocks"] for l in b.get("lines", [])
                     for s in l["spans"] if s["text"].strip()]
            base = t.pop("base")
            if spans:
                t["y"] = base - spans[0]["origin"][1]
        rect = pymupdf.Rect(t["x0"], t["y"], t["x1"], page.rect.height)
        spare, scale = page.insert_htmlbox(rect, f'<div dir="rtl">{body}</div>', css=css, archive=archive)
        t["h"] = rect.height - max(spare, 0)

    @staticmethod
    def _runs(text, bold, size):
        """text is a plain string, or a list of [text, bold, size, italic, underline] pieces."""
        if isinstance(text, str):
            return [(text, bool(bold), float(size), False, False)]
        runs = []
        for t, b, s, *style in text:
            italic, underline = (list(style) + [False, False])[:2]
            runs.append((str(t), bool(b), float(s), bool(italic), bool(underline)))
        return runs

    def add_text(self, i, box, text, size, font, bold, replace=False, spacing=1.2, align="right"):
        """box = [x0, y0, x1, y1] on the visible page. A tiny box means a click: its x is the right edge.
        align: "right", "center", "left" or "justify"."""
        x0, y0, x1, y1 = box
        x0, x1 = sorted((x0, x1))
        y0, y1 = sorted((y0, y1))
        if not "".join(r[0] for r in self._runs(text, bold, size)).strip():
            return
        anchor = self._anchor(i, x0, y0, x1, y1) if replace else None
        if replace:
            self.erase(i, x0, y0, x1, y1)  # records the undo step
        else:
            self._remember(i)
        if x1 - x0 < 15:
            x0, x1 = max(0, x1 - 400), max(x1, 60)
            if not replace:
                align = "right"  # a click gives no width to centre or justify in
        elif replace and align == "right":
            x0 = max(0, x0 - 150)  # text is right aligned; let a longer replacement run left
        self.pages[i]["texts"].append({"x0": x0, "x1": x1, "y": y0, "h": size * 1.4, "text": text,
                                       "size": float(size), "font": font, "bold": bool(bold), "spacing": float(spacing),
                                       "align": align})
        if anchor:  # line up with the replaced text: same baseline, and the same side or middle
            left, right, base = anchor
            page_width = self.pages[i]["size"][0]
            if align == "justify":  # exactly the width it had
                sides = left - .5, right
            elif align == "center":  # room to grow equally on both sides
                middle = (left + right) / 2
                half = max((right - left) / 2 + .5, min(200, middle, page_width - middle))
                sides = middle - half, middle + half
            elif align == "left":
                sides = left, max(right, min(page_width, left + 400))
            else:
                sides = max(0, right - max(400, x1 - x0)), right
            self.pages[i]["texts"][-1].update(x0=sides[0], x1=sides[1], base=base)

    def _anchor(self, i, x0, y0, x1, y1):
        """(left edge, right edge, baseline) of the glyphs whose centre is inside the box."""
        area = pymupdf.Rect(x0, y0, x1, y1)
        hits = [(ch["bbox"][0], ch["bbox"][2], ch["origin"][1])
                for b in self._doc(i)[0].get_text("rawdict")["blocks"] for l in b.get("lines", [])
                for s in l["spans"] for ch in s["chars"]
                if ch["c"].strip() and pymupdf.Point((ch["bbox"][0] + ch["bbox"][2]) / 2,
                                                     (ch["bbox"][1] + ch["bbox"][3]) / 2) in area]
        if not hits:
            return None
        bases = sorted(b for _, _, b in hits)
        first = [b for b in bases if b - bases[0] < 3]  # several lines: align by the top one
        return min(h[0] for h in hits), max(h[1] for h in hits), first[len(first) // 2]

    def line_spacing(self, i, x0, y0, x1, y1):
        """Distance between the baselines of the lines in the box, as a multiple of the letter size.
        None when there is only one line."""
        area = pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        chars = sorted((ch["origin"][1], s["size"])
                       for b in self._doc(i)[0].get_text("rawdict")["blocks"] for l in b.get("lines", [])
                       for s in l["spans"] for ch in s["chars"]
                       if ch["c"].strip() and pymupdf.Point((ch["bbox"][0] + ch["bbox"][2]) / 2,
                                                            (ch["bbox"][1] + ch["bbox"][3]) / 2) in area)
        if not chars:
            return None
        size = sorted(s for _, s in chars)[len(chars) // 2]
        bases = [chars[0][0]]
        for base, _ in chars:
            if base - bases[-1] > size * .6:
                bases.append(base)
        gaps = sorted(b - a for a, b in zip(bases, bases[1:]))
        if not gaps:
            return None
        return round(min(3.0, max(.8, gaps[len(gaps) // 2] / size)), 2)

    def layout(self, i, x0, y0, x1, y1):
        """How the marked text is set: {"align": "right"/"center"/"left"/"justify",
        "ends": for each line but the last, whether a paragraph ends there (justifying keeps that break)}."""
        area = pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        chars = []  # (baseline, left, right, size)
        for span in self._doc(i)[0].get_texttrace():
            for code, _, origin, bbox in span["chars"]:
                q = pymupdf.Rect(bbox)
                if chr(code).strip() and (q.tl + q.br) / 2 in area:
                    chars.append((origin[1], q.x0, q.x1, span["size"]))
        lines = []  # [baseline, left, right]
        previous = None
        for base, left, right, size in sorted(chars):
            if previous is not None and base - previous < size * .4:
                line = lines[-1]
                line[1], line[2] = min(line[1], left), max(line[2], right)
            else:
                lines.append([base, left, right])
            previous = base
        if len(lines) < 2:  # one line says nothing about the alignment
            return {"align": "right", "ends": []}
        size = sorted(c[3] for c in chars)[len(chars) // 2]
        tol = max(1.5, size * .3)
        bases, lefts, rights = zip(*lines)
        start, end = min(lefts), max(rights)

        def same(values):
            return max(values) - min(values) <= tol

        full = sum(l - start <= tol and end - r <= tol for _, l, r in lines)
        # justified: most lines fill the width; the others are first or last lines of paragraphs
        if (full >= 2 and full * 2 >= len(lines) and (len(lines) > 2 or full == 2)
                and all(l - start <= tol or end - r <= tol for _, l, r in lines)):
            align = "justify"
        elif same(rights):
            align = "right"
        elif same(lefts):
            align = "left"
        elif same([(l + r) / 2 for l, r in zip(lefts, rights)]):
            align = "center"
        else:
            align = "right"
        # a line ends a paragraph if it stops short, or the next is indented or further down
        short = tol if align == "justify" else (end - start) * .2
        step = min(b - a for a, b in zip(bases, bases[1:]))
        ends = [lines[k][1] - start > short or end - lines[k + 1][2] > tol or bases[k + 1] - bases[k] > step * 1.5
                for k in range(len(lines) - 1)]
        return {"align": align, "ends": ends}

    def font_in(self, i, x0, y0, x1, y1):
        """The main font of the text in the box: {"status", "name", "original"}.
        status: "ok" (name is in our list), "missing" (not installed), "unknown" (the file
        doesn't say which font it is) or "none" (no real text there, e.g. a scanned page)."""
        area = pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        hebrew, other = {}, {}  # font name -> number of letters; Hebrew letters decide
        for span in self._doc(i)[0].get_texttrace():
            if span["type"] == 3 or span["opacity"] == 0:
                continue  # the hidden text of a scanned page says nothing about what is seen
            name = span["font"].split("+")[-1]
            for code, _, _, bbox in span["chars"]:
                q = pymupdf.Rect(bbox)
                if not chr(code).strip() or (q.tl + q.br) / 2 not in area:
                    continue
                count = hebrew if "\u05d0" <= chr(code) <= "\u05ea" else other
                count[name] = count.get(name, 0) + 1
        count = hebrew or other
        if not count:
            return {"status": "none", "name": None, "original": None}
        original = max(count, key=count.get)
        if not original or NAMELESS.fullmatch(original):
            return {"status": "unknown", "name": None, "original": original}
        name = installed_name(original)
        return {"status": "ok" if name else "missing", "name": name, "original": original}

    def text_in(self, i, x0, y0, x1, y1):
        """The text inside the box in reading order, as [text, bold, size, italic] runs.
        Order is taken from where the letters are drawn, not from their order in the file."""
        area = pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        chars = []  # (left, right, baseline, size, bold, text, italic), in the order of the file
        for span in self._doc(i)[0].get_texttrace():
            glyphs = []  # [glyph id, text, origin, bbox]; one glyph may stand for several characters
            for code, gid, origin, bbox in span["chars"]:
                if gid == -1 and glyphs:
                    glyphs[-1][1] += chr(code)
                else:
                    glyphs.append([gid, chr(code), origin, bbox])
            bold = bool(span["flags"] & 16) or "bold" in span["font"].lower()
            italic = bool(span["flags"] & 2)
            real = true_glyphs(span["font"], [(g[0], g[1]) for g in glyphs])
            for gid, text, origin, bbox in glyphs:
                q = pymupdf.Rect(bbox)
                if (q.tl + q.br) / 2 not in area:
                    continue
                new = real.get(gid, text)
                # a letter the file got right stays that letter, whatever the installed font says
                if not ("א" <= text <= "ת") or new.startswith(text):
                    text = new
                if len(text) > 1 and all(map(unicodedata.combining, text)):
                    text = text.replace("\u05bc", "")  # no single mark glyph draws a dagesh and a vowel
                # a point takes no width (one mislabelled as a space would otherwise seem to)
                chars.append((q.x0, q.x0 if unicodedata.combining(text[0]) else q.x1, origin[1], span["size"], bold, text, italic))
        # a "space" drawn underneath a letter is a point the file labelled wrongly
        solid = [c for c in chars if c[5].strip() and not unicodedata.combining(c[5][0])]
        chars = [c for c in chars if c[5].strip() or not any(
            abs(c[2] - k[2]) < 1 and k[0] + .5 < (c[0] + c[1]) / 2 < k[1] - .5 for k in solid)]
        lines = []
        for c in sorted(chars, key=lambda c: c[2]):
            if lines and c[2] - lines[-1][-1][2] < c[3] * .4:
                lines[-1].append(c)
            else:
                lines.append([c])
        runs = []

        def add(text, bold, size, italic):
            size = round(size * 2) / 2
            if runs and runs[-1][1:] == [bold, size, italic]:
                runs[-1][0] += text
            else:
                runs.append([text, bold, size, italic])

        for n, line in enumerate(lines):
            marks = [c for c in line if unicodedata.combining(c[5][0])]  # niqqud stays with its letter
            letters = [[c] for c in line if not unicodedata.combining(c[5][0])]
            for m in marks:
                if letters:
                    mid = (m[0] + m[1]) / 2
                    # a zero-width point is often placed exactly on its letter's right edge
                    under = [g for g in letters if g[0][0] + .2 < mid <= g[0][1] + .3]
                    min(under or letters, key=lambda g: abs((g[0][0] + g[0][1]) / 2 - mid)).append(m)
            rtl = any("\u0590" <= g[0][5][0][0] <= "\u08ff" for g in letters)
            letters.sort(key=lambda g: g[0][0] + g[0][1], reverse=rtl)
            if rtl:  # numbers and foreign words still read left to right
                kind = "".join("L" if unicodedata.bidirectional(g[0][5][0]) in ("L", "EN", "AN")
                               else "n" if g[0][5][0] in " .,:/-%'\"" else "R" for g in letters)
                for m in re.finditer(r"L(?:n*L)*", kind):
                    letters[m.start():m.end()] = letters[m.start():m.end()][::-1]
            if rtl:  # some files store brackets as drawn (mirrored): a line closing before it opens
                drawn = "".join(g[0][5] for g in letters)
                first = re.search(r"[()\[\]{}]", drawn)
                if first and first[0] in ")]}":
                    swap = dict(zip("()[]{}", ")(][}{"))
                    letters = [[g[0][:5] + (swap.get(g[0][5], g[0][5]),) + g[0][6:]] + g[1:] for g in letters]
            if n:
                add("\n", *runs[-1][1:]) if runs else None
            spaced = any(g[0][5] == " " for g in letters)  # guess spaces only if the file has none
            prev = None
            for g in letters:
                c = g[0]
                if prev and not spaced:
                    gap = max(c[0] - prev[1], prev[0] - c[1])
                    if gap > c[3] * .2:  # some files have no space characters at all
                        add(" ", c[4], c[3], c[6])
                word = "".join(dict.fromkeys("".join(x[5] for x in g))) if len(g) > 1 else c[5]
                if word[0] == "ש" and "\u05b9" in word and not set(word) & {"\u05c1", "\u05c2"}:
                    word = word.replace("\u05b9", "\u05c1")  # a shin always has its dot: mislabelled
                add(word, c[4], c[3], c[6])
                prev = c
        return runs

    def nudge(self, i, dx, dy):
        """Move the text added last on this page."""
        if not self.pages[i]["texts"]:
            return
        t = self.pages[i]["texts"][-1]
        t["x0"] += dx
        t["x1"] += dx
        t["y"] += dy
        self._changed()
        self._drop(self.pages[i]["src"])

    def guess_size(self, i, y):
        spans = [s for b in self._doc(i)[0].get_text("dict")["blocks"] for l in b.get("lines", [])
                 for s in l["spans"] if s["text"].strip()]
        if not spans:
            return 12
        near = min(spans, key=lambda s: abs((s["bbox"][1] + s["bbox"][3]) / 2 - y))
        return round(near["size"] * 2) / 2

    def _clean(self, i, a, b, erased):
        """Copy of source page i with everything outside [a,b] (and erased rects) removed."""
        base = self.pages[i]["base"]  # set after a move: the page as composed at that point
        if base:
            d = pymupdf.open("pdf", base)
        else:
            d = pymupdf.open()
            d.insert_pdf(self.src, from_page=self.pages[i]["src"], to_page=self.pages[i]["src"], annots=True)
            d.bake()
        p = d[0]
        rects = [pymupdf.Rect(r) for r in erased]
        # Erased areas with no text in them (underlines etc.); over text they would hit neighbours.
        free = [r for r in rects if not p.get_text(clip=r).strip()]
        # Which areas may also lose picture pixels (logo, scan). Decided before the text is removed:
        # text you can see on top of a large picture means a background, which must stay whole.
        seen = [pymupdf.Point((c[3][0] + c[3][2]) / 2, (c[3][1] + c[3][3]) / 2)
                for s in p.get_texttrace() if s["type"] != 3 and s["opacity"] > 0
                for c in s["chars"] if chr(c[0]).strip()]  # type 3 = the hidden text of a scanned page
        large = [q for q in (pymupdf.Rect(m["bbox"]) for m in p.get_image_info())
                 if abs((q & p.rect).get_area()) > .5 * p.rect.get_area()]
        wipe = [r for r in rects if not (any(c in r for c in seen) and any(q.intersects(r) for q in large))]
        self._strip(p, lambda c: not a <= c.y < b or any(c in r for r in rects))
        for r in free:
            p.add_redact_annot(r, fill=False)
        if free:
            p.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                               graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                               text=pymupdf.PDF_REDACT_TEXT_REMOVE)
        # Drawings wholly inside an erased area (vector logos, underlines) and the picture pixels in it.
        # Text is left alone here: it was removed above, letter by letter.
        self._redact(p, rects, pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
        self._redact(p, wipe, pymupdf.PDF_REDACT_LINE_ART_NONE, pymupdf.PDF_REDACT_IMAGE_PIXELS)
        return d

    def _doc(self, i):
        key = self.pages[i]["src"]
        if key not in self.cache:
            self.cache[key] = self._page_doc(i)
        return self.cache[key]

    def png(self, i, zoom=1.6):
        return self._doc(i)[0].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")

    def _untouched(self, i):
        n = self.pages[i]["src"]
        return self.pages[i] == self._new_page(n)

    def thumb(self, i, width=240):
        """A small picture of the page. Untouched pages are drawn from the source, so nothing is composed."""
        page = self.src[self.pages[i]["src"]] if self._untouched(i) else self._doc(i)[0]
        k = width / page.rect.width
        return page.get_pixmap(matrix=pymupdf.Matrix(k, k)).tobytes("png")

    def size(self, i):
        return self.pages[i]["size"]

    # ---------- selection ----------
    def _ink_blocks(self, i):
        """Vertical runs of non-white rows = text lines (niqqud gaps merged)."""
        pm = self._doc(i)[0].get_pixmap(matrix=pymupdf.Matrix(SCALE, SCALE),
                                        colorspace=pymupdf.csGRAY)
        s, w = pm.samples, pm.stride
        # Table borders are tall vertical lines; ignore those columns, or a whole table is one "line".
        tall = bytes([1]) * (45 * SCALE)
        dark = bytes(1 if v < 200 else 0 for v in range(256))
        borders = [x for x in range(pm.width) if tall in s[x::w].translate(dark)]
        blocks = []
        for row in range(pm.height):
            line = bytearray(s[row * w: row * w + pm.width])
            for x in borders:
                line[x] = 255
            if min(line) < 200:
                if blocks and row - blocks[-1][1] <= 4:
                    blocks[-1][1] = row + 1
                else:
                    blocks.append([row, row + 1])
        return [(a / SCALE, b / SCALE) for a, b in blocks]

    def snap(self, i, y0, y1):
        """Grow a rough drag to whole lines, including the space below them."""
        y0, y1 = sorted((y0, y1))
        blocks = self._ink_blocks(i)
        hit = [k for k, (a, b) in enumerate(blocks) if b > y0 and a < y1]
        if not hit:
            return None
        first, last = hit[0], hit[-1]
        top = max(0.0, blocks[first][0] - 1)
        after = last + 1
        # A hairline right after the selection is a table row border: remove it with the row.
        if after + 1 < len(blocks) and blocks[after][1] - blocks[after][0] <= 1.5:
            after += 1
        if after < len(blocks):
            bottom = blocks[after][0] - 1
        else:
            bottom = blocks[last][1] + 1
        return top, max(bottom, blocks[last][1])

    # ---------- moving ----------
    def pick(self, i, x0, y0, x1, y1):
        """Selection rect for a click (the word there) or a drag (grown to whole words)."""
        r = pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        floating = self.pages[i].get("float")
        if floating and floating[1] in self.images and r.width < 3 and r.height < 3 and r.tl in pymupdf.Rect(floating[3]):
            return list(floating[3])
        words = [pymupdf.Rect(w[:4]) for w in self._doc(i)[0].get_text("words")]
        if r.width < 3 and r.height < 3:
            hit = [w for w in words if r.tl in w]
            if not hit:
                return None
            r = pymupdf.Rect(hit[0])
            # vowel points can split one word into several pieces: join the ones that touch
            grown = True
            while grown:
                grown = False
                for w in words:
                    same_line = min(r.y1, w.y1) - max(r.y0, w.y0) > .5 * min(r.height, w.height)
                    if same_line and w.x0 <= r.x1 + 1 and w.x1 >= r.x0 - 1 and not r.contains(w):
                        r |= w
                        grown = True
            r += (-1, 0, 1, 0)
        else:
            for w in words:
                if (w.tl + w.br) / 2 in r:
                    r |= w
        return list(r)

    def _lift(self, data, r):
        """Cut r out of a one-page PDF: (the page without it, a page holding only it)."""
        hole, part = pymupdf.open("pdf", data), pymupdf.open("pdf", data)
        self._strip(hole[0], lambda c: c in r)
        # in the page: drop line art and images lying wholly inside the selection
        images = [pymupdf.Rect(m["bbox"]) for m in hole[0].get_image_info()]
        self._redact(hole[0], [r], pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
        self._redact(hole[0], [m for m in images if m in r], pymupdf.PDF_REDACT_LINE_ART_NONE,
                     pymupdf.PDF_REDACT_IMAGE_REMOVE)
        self._isolate(part[0], r, images)
        # drop the now-empty copies, otherwise every move doubles the page
        self._prune(hole[0])
        self._prune(part[0])
        self._flatten(hole[0])
        self._flatten(part[0])
        return hole, part

    def resize(self, i, box, new):
        """Stretch what is inside box into the box new, as vectors. It floats, like a pasted piece,
        and every further size is drawn from the same piece, so nothing piles up. Returns new."""
        floating, last = self.pages[i].get("float"), self.pages[i].get("last")
        if floating and self._same_box(floating[3], box):
            under, part, source, _ = floating
        else:
            if last and self._same_box(last[3], box):  # it was just moved: cut it where it came from
                data, source = last[0], last[1]
            else:
                data, source = self._doc(i).tobytes(), list(pymupdf.Rect(box))
            hole, piece = self._lift(data, pymupdf.Rect(source))
            under, part = hole.tobytes(garbage=3, deflate=True), piece.tobytes(garbage=3, deflate=True)
        return self._float(i, under, part, source, list(pymupdf.Rect(new)))

    def move(self, i, box, dx, dy, snap=True):
        """Move everything inside box, as vectors. Returns the new box."""
        r = pymupdf.Rect(box)
        doc = self._doc(i)
        floating = self.pages[i].get("float")
        if floating and self._same_box(floating[3], box):  # it floats: move it alone, not what is under it
            under, part, source, _ = floating
            if snap and part not in self.images:
                dx, dy = self._snap_move(doc[0], r, dx, dy)
            return self._float(i, under, part, source, list(r + (dx, dy, dx, dy)))
        page_rect = doc[0].rect
        if snap:
            dx, dy = self._snap_move(doc[0], r, dx, dy)
        data = doc.tobytes()
        # moving the same selection again: redo it from the page as it was, with the total offset
        last = self.pages[i].get("last")
        if last and self._same_box(last[3], box):
            data, r, (sx, sy) = last[0], pymupdf.Rect(last[1]), last[2]
            dx, dy = dx + sx, dy + sy
        hole, part = self._lift(data, r)
        under, piece = (d.tobytes(deflate=True, no_new_id=True) for d in (hole, part))
        # draw on the page itself, not on a wrapper around it, so layers don't pile up
        page = hole[0]
        new = r + (dx, dy, dx, dy)
        page.show_pdf_page(new, part, 0, clip=r)
        self._remember(i)
        self.pages[i] = {"src": self.pages[i]["src"], "size": self.pages[i]["size"], "segs": [["src", 0.0, page_rect.height]], "erased": [], "texts": [],
                         "base": hole.tobytes(garbage=3, deflate=True),
                         "last": (data, list(r), (dx, dy), list(new), under, piece)}
        return list(new)

    @staticmethod
    def _same_box(a, b):
        return max(abs(u - v) for u, v in zip(a, b)) < .01

    def _isolate(self, page, r, images):
        """Leave on the page only what is inside r. images: where the page has pictures."""
        self._strip(page, lambda c: c not in r)
        P = page.rect  # drop line art that reaches outside the selection
        outside = [pymupdf.Rect(P.x0, P.y0, P.x1, r.y0), pymupdf.Rect(P.x0, r.y1, P.x1, P.y1),
                   pymupdf.Rect(P.x0, r.y0, r.x0, r.y1), pymupdf.Rect(r.x1, r.y0, P.x1, r.y1)]
        # moving text must not copy a background image or logo along with it (that piles up too)
        if page.get_text().strip():
            images_too = pymupdf.PDF_REDACT_IMAGE_REMOVE
        else:
            images_too = pymupdf.PDF_REDACT_IMAGE_NONE
            outside_images = [m for m in images if not m.intersects(r)]
            self._redact(page, outside_images, pymupdf.PDF_REDACT_LINE_ART_NONE,
                         pymupdf.PDF_REDACT_IMAGE_REMOVE)
        self._redact(page, outside, pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED, images_too)

    # ---------- copy and paste ----------
    def copy(self, i, box):
        """The selection as vectors, for paste(): (a one-page PDF holding only it, its box)."""
        r = pymupdf.Rect(box)
        floating = self.pages[i].get("float")
        if floating and self._same_box(floating[3], box):  # copy it alone, not what is under it
            alone = pymupdf.open()
            W, H = self.pages[i]["size"]
            alone.new_page(width=W, height=H).show_pdf_page(r, pymupdf.open("pdf", floating[1]), 0,
                                                           clip=pymupdf.Rect(floating[2]), keep_proportion=False)
            data = alone.tobytes(garbage=3, deflate=True)
            if floating[1] in self.images:
                self.images[data] = self.images[floating[1]]
            return data, list(r)
        part = pymupdf.open("pdf", self._doc(i).tobytes())
        self._isolate(part[0], r, [pymupdf.Rect(m["bbox"]) for m in part[0].get_image_info()])
        self._prune(part[0])
        self._flatten(part[0])
        return part.tobytes(garbage=3, deflate=True), list(r)

    def paste(self, i, part, source):
        """Put a copied piece on page i, where it was copied from (kept inside the page).
        It floats over the page until another edit: move() carries it alone. Returns its box."""
        under = self._doc(i).tobytes(garbage=3, deflate=True)
        W, H = self.pages[i]["size"]
        r = pymupdf.Rect(source)
        x, y = r.x0, r.y0
        same = pymupdf.open("pdf", under)[0]
        if same.get_text(clip=r).strip():  # something is already there: offset, so the copy is seen
            x, y = x + 12, y + 12
        x, y = max(0, min(x, W - r.width)), max(0, min(y, H - r.height))
        return self._float(i, under, part, list(r), [x, y, x + r.width, y + r.height])

    def add_image(self, i, data, center, width=None):
        """Float a picture (PNG or JPEG bytes, embedded as they are) around center. Returns its box.
        width: in points; by default 96 pixels per inch. Never more than 60% of the page."""
        pix = pymupdf.Pixmap(data)
        W, H = self.pages[i]["size"]
        k = min((width or pix.width * .75) / pix.width, .6 * W / pix.width, .6 * H / pix.height)
        w, h = pix.width * k, pix.height * k
        part = self._picture(data, w, h, data, (0, 0, 1, 1))
        x = max(0, min(center[0] - w / 2, W - w))
        y = max(0, min(center[1] - h / 2, H - h))
        under = self._doc(i).tobytes(garbage=3, deflate=True)
        return self._float(i, under, part, [0, 0, w, h], [x, y, x + w, y + h])

    def _picture(self, data, w, h, original, shown):
        """A one-page piece holding the picture. shown: (left, top, right, bottom) fractions of original."""
        piece = pymupdf.open()
        piece.new_page(width=w, height=h).insert_image(pymupdf.Rect(0, 0, w, h), stream=data,
                                                       keep_proportion=False)
        part = piece.tobytes(garbage=3, deflate=True)
        self.images[part] = (original, shown)
        return part

    def is_picture(self, i):
        floating = self.pages[i].get("float")
        return bool(floating) and floating[1] in self.images

    def recut(self, i, box, cut):
        """Replace the floating picture by cut(its original) -> (PNG, part shown). What stays visible
        keeps its place and size. Returns the new box, or None if no floating picture is at box."""
        floating = self.pages[i].get("float")
        if not (self.is_picture(i) and self._same_box(floating[3], box)):
            return None
        original, (l, t, r, b) = self.images[floating[1]]
        data, shown = cut(original)
        w, h = (box[2] - box[0]) / (r - l), (box[3] - box[1]) / (b - t)  # the whole original, on the page
        x, y = box[0] - l * w, box[1] - t * h
        new = [x + shown[0] * w, y + shown[1] * h, x + shown[2] * w, y + shown[3] * h]
        size = new[2] - new[0], new[3] - new[1]
        part = self._picture(data, *size, original, shown)
        return self._float(i, floating[0], part, [0, 0, *size], new)

    def remove(self, i, box):
        """Delete the selection. A floating piece goes alone, leaving what is under it."""
        floating = self.pages[i].get("float")
        if floating and self._same_box(floating[3], box):
            under = floating[0]
        else:
            hole, _ = self._lift(self._doc(i).tobytes(), pymupdf.Rect(box))
            under = hole.tobytes(garbage=3, deflate=True)
        self._remember(i)
        W, H = self.pages[i]["size"]
        self.pages[i] = {"src": self.pages[i]["src"], "size": (W, H), "segs": [["src", 0.0, H]],
                         "erased": [], "texts": [], "base": under}

    def floating(self, i):
        """For the drag preview of a piece that lies over the page (pasted, resized or moved):
        (its box, the page without it, the piece, its box inside the piece). Otherwise None."""
        state = self.pages[i]
        if "float" in state:
            under, part, source, box = state["float"]
        elif "last" in state:
            _, source, _, box, under, part = state["last"]
        else:
            return None
        return box, under, part, source

    def _float(self, i, under, part, source, box):
        """Draw the piece at box over the page as it was without it."""
        page = pymupdf.open("pdf", under)[0]
        page.show_pdf_page(pymupdf.Rect(box), pymupdf.open("pdf", part), 0, clip=pymupdf.Rect(source),
                           keep_proportion=False)
        data = page.parent.tobytes(garbage=3, deflate=True)
        self._remember(i)
        W, H = self.pages[i]["size"]
        self.pages[i] = {"src": self.pages[i]["src"], "size": (W, H), "segs": [["src", 0.0, H]], "erased": [],
                         "texts": [], "base": data, "float": (under, part, source, box)}
        return list(box)

    @staticmethod
    def _prune(page):
        """Remove calls to form XObjects that no longer draw anything."""
        doc, blank = page.parent, {}
        # strings and comments may contain anything: skip them when looking for operators
        literals = re.compile(rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>|%[^\r\n]*")
        paints = re.compile(rb"(?<![^\s\]\)>])(?:S|s|f|F|f\*|B|B\*|b|b\*|Tj|TJ|'|\"|sh|BI|Do)(?![^\s\[\(</])")

        def clean(owner, streams):
            """Edit the owner's streams; True if nothing visible is left in them."""
            kind, value = doc.xref_get_key(owner, "Resources/XObject")
            refs = {}
            if kind == "dict":
                refs = {n.encode(): int(x) for n, x in re.findall(r"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R", value)}
            dead = {n for n, x in refs.items() if is_blank(x)}
            empty = True
            for x in streams:
                data = doc.xref_stream(x)
                if dead:
                    new = re.sub(rb"/([^\s/<>\[\]()]+)\s+Do\b",
                                 lambda m: b"" if m[1] in dead else m[0], data)
                    if new != data:
                        doc.update_stream(x, new)
                        data = new
                if paints.search(literals.sub(b" ", data)):
                    empty = False
            return empty

        def is_blank(x):
            if x not in blank:
                blank[x] = False  # also guards against reference loops
                if doc.xref_get_key(x, "Subtype")[1] == "/Form":
                    blank[x] = clean(x, [x])
            return blank[x]

        clean(page.xref, page.get_contents())

    @staticmethod
    def _flatten(page):
        """Inline the forms that only call other forms, so nesting doesn't grow with each move."""
        doc, found = page.parent, {}  # found: new name -> xref of a form or image still called

        def xobjects(owner):
            kind, value = doc.xref_get_key(owner, "Resources/XObject")
            if kind != "dict":
                return {}
            return {n.encode(): int(x) for n, x in re.findall(r"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R", value)}

        def is_wrapper(x):
            if doc.xref_get_key(x, "Subtype")[1] != "/Form" or not xobjects(x):
                return False
            return all(doc.xref_get_key(x, "Resources/" + k)[0] == "null"
                       for k in ("Font", "ExtGState", "ColorSpace", "Pattern", "Shading", "Properties"))

        def numbers(x, key):
            kind, value = doc.xref_get_key(x, key)
            return value.strip("[] ").encode() if kind == "array" else None

        def inline(data, refs):
            def call(m):
                x = refs.get(m[1])
                if x is None:
                    return m[0]
                if not is_wrapper(x):
                    name = "Fl%d" % x
                    found[name] = x
                    return b"/%s Do" % name.encode()
                out, matrix, box = b"q\n", numbers(x, "Matrix"), numbers(x, "BBox")
                if matrix:
                    out += matrix + b" cm\n"
                if box:
                    x0, y0, x1, y1 = map(float, box.split())
                    out += b"%f %f %f %f re W n\n" % (x0, y0, x1 - x0, y1 - y0)
                return out + inline(doc.xref_stream(x), xobjects(x)) + b"\nQ"

            return re.sub(rb"/([^\s/<>\[\]()]+)\s+Do\b", call, data)

        contents, refs = page.get_contents(), xobjects(page.xref)
        if not contents or not any(is_wrapper(x) for x in refs.values()):
            return
        data = inline(b"\n".join(doc.xref_stream(c) for c in contents), refs)

        def compact(data):
            """Drop q ... Q groups that draw nothing; they would pile up from move to move."""
            empty = re.compile(rb"(?<!\S)q(?:\s+(?:-?[\d.]+|cm|re|W\*?|n))*\s+Q(?!\S)")
            count = 1
            while count:
                data, count = empty.subn(b"", data)
            return data

        for x in found.values():
            if doc.xref_get_key(x, "Subtype")[1] == "/Form":
                doc.update_stream(x, compact(doc.xref_stream(x)))
        doc.update_stream(contents[0], compact(data))
        for c in contents[1:]:
            doc.update_stream(c, b" ")
        entries = " ".join(f"/{n} {x} 0 R" for n, x in found.items())
        doc.xref_set_key(page.xref, "Resources/XObject", f"<<{entries}>>")

    @staticmethod
    def _redact(page, rects, graphics, images=pymupdf.PDF_REDACT_IMAGE_NONE):
        added = False
        for q in rects:
            if not q.is_empty:
                page.add_redact_annot(q, fill=False)
                added = True
        if added:
            page.apply_redactions(images=images, graphics=graphics, text=pymupdf.PDF_REDACT_TEXT_NONE)

    @staticmethod
    def _strip(page, doomed):
        """Remove the glyphs whose centre satisfies doomed()."""
        lines, kept = [], []
        for b in page.get_text("rawdict")["blocks"]:
            for l in b.get("lines", []):
                marks = []
                for s in l["spans"]:
                    for ch in s["chars"]:
                        q = pymupdf.Rect(ch["bbox"])
                        c = (q.tl + q.br) / 2
                        dead = doomed(c)
                        marks.append((c, dead))
                        if not dead:
                            kept.append(c)
                lines.append(marks)
        found = False

        def around(points):
            xs, ys = [q.x for q in points], [q.y for q in points]
            return pymupdf.Rect(min(xs) - .1, min(ys) - .1, max(xs) + .1, max(ys) + .1)

        for marks in lines:
            run = []  # join neighbouring doomed glyphs: far faster than one mark each
            for c, dead in marks + [(None, False)]:
                if dead:
                    # the order of glyphs in the file need not be their order on screen (Hebrew),
                    # so only join while the mark covers nothing that should stay
                    if run:
                        area = around(run + [c])
                        if any(area.x0 - .5 <= k.x <= area.x1 + .5 and area.y0 - .5 <= k.y <= area.y1 + .5
                               for k in kept):
                            page.add_redact_annot(around(run), fill=False)
                            run, found = [], True
                    run.append(c)
                elif run:
                    page.add_redact_annot(around(run), fill=False)
                    run, found = [], True
        if found:
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                                  graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                                  text=pymupdf.PDF_REDACT_TEXT_REMOVE)

    @staticmethod
    def _snap_move(page, r, dx, dy, tol=3):
        """Pull the move onto a nearby baseline and right margin of the other text."""
        inside, others = [], []
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    if s["text"].strip():
                        q = pymupdf.Rect(s["bbox"])
                        (inside if (q.tl + q.br) / 2 in r else others).append((q.x1, s["origin"][1]))
        if inside and others:
            for k, delta in ((1, dy), (0, dx)):
                mine = max(v[k] for v in inside)
                best = min((v[k] - (mine + delta) for v in others), key=abs)
                if abs(best) <= tol:
                    if k:
                        dy += best
                    else:
                        dx += best
        return dx, dy

    # ---------- editing ----------
    def _remember(self, i):
        self.history.append((self.pages[i]["src"], copy.deepcopy(self.pages[i]), self.rev))
        self._changed()
        self.pages[i].pop("last", None)  # any other edit ends a run of moves
        self.pages[i].pop("float", None)  # and fixes a floating piece in place
        if self.pages[i]["texts"]:
            # earlier added text becomes ordinary page content, so it can be erased, cut and moved
            H = self.pages[i]["size"][1]
            self.pages[i] = {"src": self.pages[i]["src"], "size": self.pages[i]["size"], "segs": [["src", 0.0, H]], "erased": [], "texts": [],
                             "base": self._doc(i).tobytes(garbage=3, deflate=True)}
        self._drop(self.pages[i]["src"])

    def cut(self, i, y0, y1, close_gap=True):
        self._remember(i)
        out, pos = [], 0.0
        for kind, a, b in self.pages[i]["segs"]:
            h = b - a
            lo, hi = max(y0 - pos, 0), min(y1 - pos, h)
            if hi <= lo:
                out.append([kind, a, b])
            else:
                if lo > 0:
                    out.append([kind, a, a + lo])
                if not close_gap:
                    out.append(["blank", 0.0, hi - lo])
                if hi < h:
                    out.append([kind, a + hi, b])
            pos += h
        self.pages[i]["segs"] = out
        texts = []
        for t in self.pages[i]["texts"]:
            mid = t["y"] + t["h"] / 2
            if y0 <= mid < y1:
                continue
            if close_gap and mid >= y1:
                t["y"] -= y1 - y0
            texts.append(t)
        self.pages[i]["texts"] = texts

    def erase(self, i, x0, y0, x1, y1):
        """Remove part of a line; the space stays empty."""
        self._remember(i)
        area = pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        self.pages[i]["texts"] = [t for t in self.pages[i]["texts"]
                                  if pymupdf.Point((t["x0"] + t["x1"]) / 2, t["y"] + t["h"] / 2) not in area]
        pos = 0.0
        for kind, a, b in self.pages[i]["segs"]:
            h = b - a
            lo, hi = max(min(y0, y1) - pos, 0), min(max(y0, y1) - pos, h)
            if kind == "src" and hi > lo:
                self.pages[i]["erased"].append([min(x0, x1), a + lo, max(x0, x1), a + hi])
            pos += h

    def undo(self):
        return self._step(self.history, self.future)

    def redo(self):
        return self._step(self.future, self.history)

    def _step(self, source, target):
        """Restore the last state in source, keeping the present one in target. Returns the page to show."""
        if not source:
            return None
        key, state, rev = source.pop()
        if key is None:  # the order of the pages changed
            target.append((None, self._snapshot(state["order"], state["focus"]), self.rev))
            known = {p["src"]: p for p in self.pages} | state["removed"]
            self.pages = [known[k] for k in state["order"]]
            self.rev = rev
            keys = self.keys()
            return keys.index(state["focus"]) if state["focus"] in keys else min(state["at"], len(keys) - 1)
        if key == "many":  # several pages changed in one step
            target.append(("many", {p["src"]: p for p in self.pages if p["src"] in state}, self.rev))
            self.pages = [state.get(p["src"], p) for p in self.pages]
            self.rev = rev
            for k in state:
                self._drop(k)
            return next(n for n, p in enumerate(self.pages) if p["src"] in state)
        i = self.keys().index(key)
        target.append((key, self.pages[i], self.rev))
        self.pages[i], self.rev = state, rev
        self._drop(key)
        return i

    # ---------- page order ----------
    def keys(self):
        return [p["src"] for p in self.pages]

    def _snapshot(self, next_order, focus):
        """What is needed to come back to the present order: pages about to leave are kept whole."""
        return {"order": self.keys(), "focus": focus, "at": self.keys().index(focus) if focus in self.keys() else 0,
                "removed": {p["src"]: p for p in self.pages if p["src"] not in next_order}}

    def _reorder(self, order, focus):
        self.history.append((None, self._snapshot(order, focus), self.rev))
        self._changed()
        known = {p["src"]: p for p in self.pages}
        self.pages = [known[k] for k in order]

    def move_page(self, i, to):
        """Page i becomes page number `to`."""
        order = self.keys()
        key = order.pop(i)
        order.insert(to, key)
        if order != self.keys():
            self._reorder(order, key)

    def rotate(self, indices, angle):
        """Turn pages clockwise. Edits are flattened into the turned page, so later edits use what is seen."""
        turned = {}
        for i in set(indices):
            doc = pymupdf.open("pdf", self._doc(i).tobytes(garbage=3, deflate=True))
            page = doc[0]
            page.set_rotation(angle % 360)
            page.remove_rotation()
            key, size = self.pages[i]["src"], (page.rect.width, page.rect.height)
            turned[key] = {"src": key, "size": size, "segs": [["src", 0.0, size[1]]], "erased": [],
                           "texts": [], "base": doc.tobytes(garbage=3, deflate=True)}
        self.history.append(("many", {p["src"]: p for p in self.pages if p["src"] in turned}, self.rev))
        self._changed()
        self.pages = [turned.get(p["src"], p) for p in self.pages]
        for key in turned:
            self._drop(key)

    def move_pages(self, indices, to):
        """Gather these pages, in their present order, so the first becomes page number `to`."""
        keys = self.keys()
        block = [keys[i] for i in sorted(set(indices))]
        order = [k for k in keys if k not in block]
        to = max(0, min(to, len(order)))
        order[to:to] = block
        if order != keys:
            self._reorder(order, block[0])
        return to

    def delete_pages(self, indices):
        """One undo step for all of them."""
        gone = {self.pages[i]["src"] for i in indices}
        if len(gone) >= len(self):
            raise ValueError("אי אפשר למחוק את כל העמודים")
        order = [k for k in self.keys() if k not in gone]
        self._reorder(order, self.pages[min(indices)]["src"])

    def insert_files(self, paths, at):
        """Put the pages of other PDF files before page number `at`, as one undo step.
        They are added to the end of the in-memory source, so each gets a new identity of its own.
        Returns (number of pages added, error messages)."""
        errors, new = [], []
        for path in paths:
            try:
                with pymupdf.open(path) as other:
                    if other.needs_pass:
                        raise ValueError("הקובץ מוגן בסיסמה")
                    if not other.is_pdf:
                        raise ValueError("אינו קובץ PDF")
                    new += self._adopt(other)
            except Exception as e:
                errors.append(f"{os.path.basename(path)}: {e}")
        if new:
            self._insert(new, at)
        return len(new), errors

    def insert_pages(self, doc, at):
        """Put all the pages of an open document before page number `at`, as one undo step.
        Returns the page number the first of them got."""
        return self._insert(self._adopt(doc), at)

    def _adopt(self, doc):
        """Add the pages of doc to the end of the in-memory source. Returns their (not yet shown) states."""
        first = len(self.src)
        self.src.insert_pdf(doc)
        new = []
        for n in range(first, len(self.src)):
            self.src[n].remove_rotation()
            new.append(self._new_page(n))
        return new

    def _insert(self, new, at):
        replace = self.is_empty
        if replace:
            at = 0
        order = [] if replace else self.keys()
        order[at:at] = [p["src"] for p in new]
        state = self._snapshot(order, new[0]["src"])
        state["at"] = max(0, at - 1)
        self.history.append((None, state, self.rev))
        self._changed()
        if replace:
            self.pages = []
        self.pages[at:at] = new
        return at

    def save(self, path):
        self.export(path, range(len(self)))
        self.saved = self.rev

    def export(self, path, indices):
        """Write these pages, in this order, to a new file."""
        self._compose(indices).save(path, garbage=4, deflate=True)

    def extract(self, indices):
        """These pages, as they look now, in a document of their own: what export would write."""
        return pymupdf.open("pdf", self._compose(indices).tobytes(garbage=4, deflate=True))

    def _compose(self, indices):
        out = pymupdf.open()
        for i in indices:
            if self._untouched(i):
                n = self.pages[i]["src"]
                out.insert_pdf(self.src, from_page=n, to_page=n)
            else:
                out.insert_pdf(self._doc(i))
        return out
