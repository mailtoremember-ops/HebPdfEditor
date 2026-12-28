import base64
import functools
import inspect
import os
import sys
import threading

import pymupdf
import webview
from webview.dom import DOMEventHandler

import clip
import images
from engine import Editor, font_paths, fonts


def locked(method):
    """pywebview runs each call on its own thread, and PyMuPDF is not thread safe: one at a time."""
    @functools.wraps(method)
    def call(self, *args):
        with self._lock:
            return method(self, *args)
    call.__signature__ = inspect.signature(method)  # pywebview reads the parameter names
    return call


class Api:
    def __init__(self):
        self._lock = threading.RLock()
        self._docs = {}  # tab id -> {"ed", "path" (None: a new document), "name", "page"}, in tab order
        self._cur, self._last_id, self._new_count = None, 0, 0
        self._win = None
        self._scale = 1.6  # render resolution, raised when zooming in
        self._dropped = []  # (name, full path) of files dragged in, waiting to be opened
        self._copied = None  # (piece, box) of the last copied selection, for all tabs
        self._clip_seq = None  # the Windows clipboard as it was at that copy
        self._pending = None  # a cleaned signature waiting for its name
        self._drawn = (None, None)  # the last preview pictures, so moving a piece doesn't draw them again

    @property
    def _ed(self):
        return self._docs[self._cur]["ed"]

    @staticmethod
    def _same(a, b):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))

    def _add_tab(self, ed, path, name):
        self._last_id += 1
        self._docs[self._last_id] = {"ed": ed, "path": path, "name": name, "page": 0}
        return self._last_id

    def _add_new(self):
        self._new_count += 1
        name = "מסמך חדש" if self._new_count == 1 else f"מסמך חדש {self._new_count}"
        return self._add_tab(Editor(), None, name)

    def _is_open(self, path):
        """The tab showing this file, or None."""
        return next((k for k, d in self._docs.items() if d["path"] and self._same(d["path"], path)), None)

    def _tabs(self):
        self._win.confirm_close = any(d["ed"].dirty for d in self._docs.values())
        return [{"id": k, "name": d["name"], "dirty": d["ed"].dirty,
                 "count": 0 if d["ed"].is_empty else len(d["ed"])}
                for k, d in self._docs.items()]

    def _preview(self, i):
        """What the page shows while a floating piece is dragged: {"box", "under", "piece"} or None."""
        found = self._ed.floating(i)
        if not found:
            return None
        box, under, piece, source = found
        key = (under, piece, list(source), self._scale)
        if key != self._drawn[0]:
            zoom = pymupdf.Matrix(self._scale, self._scale)
            pictures = (pymupdf.open("pdf", under)[0].get_pixmap(matrix=zoom),
                        pymupdf.open("pdf", piece)[0].get_pixmap(matrix=zoom, clip=pymupdf.Rect(source), alpha=True))
            self._drawn = key, ["data:image/png;base64," + base64.b64encode(p.tobytes("png")).decode()
                                for p in pictures]
        return dict(zip(("under", "piece"), self._drawn[1]), box=list(box), picture=self._ed.is_picture(i))

    def _page(self, i):
        self._docs[self._cur]["page"] = i
        w, h = self._ed.size(i)
        data = base64.b64encode(self._ed.png(i, self._scale)).decode()
        return {"index": i, "count": len(self._ed), "w": w, "h": h,
                "img": "data:image/png;base64," + data, "float": self._preview(i), "undo": len(self._ed.history),
                "redo": len(self._ed.future),
                "id": self._cur, "tabs": self._tabs(), "keys": self._ed.keys(),
                "original": self._ed.original if self._docs[self._cur]["path"] else None,
                "versions": [self._ed.versions.get(k, 0) for k in self._ed.keys()]}

    @locked
    def open(self):
        sel = self._win.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True,
                                           file_types=("PDF (*.pdf)",))
        return self._open_files(sel) if sel else None

    @locked
    def new_doc(self):
        self._cur, self._scale = self._add_new(), 1.6
        return self._page(0)

    def _on_drop(self, event):
        """Files were released over the window. Only note them: the page opens them when it is free."""
        files = (event.get("dataTransfer") or {}).get("files") or []
        if isinstance(files, dict):
            files = list(files.values())
        if not files:  # a page thumbnail or some text was dragged, not a file
            return
        self._dropped += [(f.get("name", ""), f.get("pywebviewFullPath")) for f in files]
        self._win.run_js("openDropped()")

    @locked
    def open_dropped(self):
        dropped, self._dropped = self._dropped, []
        paths, errors = [], []
        for name, path in dropped:
            if not name.lower().endswith(".pdf"):
                errors.append(f"{name}: אינו קובץ PDF")
            elif not path:  # e.g. an attachment dragged straight out of a mail program
                errors.append(f"{name}: אי אפשר לפתוח בגרירה מכאן. שמור בתיקייה וגרור משם")
            else:
                paths.append(path)
        return self._open_files(paths, errors) if dropped else None

    def _open_files(self, paths, errors=()):
        """Open each file in a tab (or go to its tab) and show the last one."""
        errors, show = list(errors), None
        for path in paths:
            found = self._is_open(path)
            if found is None:
                try:
                    ed = Editor(path)
                except Exception as e:
                    errors.append(f"{os.path.basename(path)}: {e}")
                    continue
                found = self._add_tab(ed, path, os.path.basename(path))
            show = found
        if show is None:
            return {"error": " | ".join(errors)}
        self._cur, self._scale = show, 1.6
        return dict(self._page(self._docs[show]["page"]), warning=" | ".join(errors))

    @locked
    def switch(self, tab, zoom):
        self._cur = tab
        self._scale = min(4.0, 1.6 * max(1.0, zoom))
        return self._page(self._docs[tab]["page"])

    @locked
    def close(self, tab, zoom):
        """Close a tab. Returns the page to show, or None if the user changed their mind."""
        d = self._docs[tab]
        if d["ed"].dirty and not self._win.create_confirmation_dialog(
                "שינויים שלא נשמרו", f'לסגור את "{d["name"]}" בלי לשמור?'):
            return None
        keys = list(self._docs)
        at = keys.index(tab)
        keys.remove(tab)
        del self._docs[tab]
        if not keys:
            self._cur = None
            return {"empty": True, "tabs": self._tabs()}
        return self.switch(self._cur if self._cur in keys else keys[min(at, len(keys) - 1)], zoom)

    @locked
    def thumb(self, tab, key):
        d = self._docs.get(tab)  # the tab or the page may be gone by the time the request is served
        if d is None or key not in d["ed"].keys():
            return None
        data = d["ed"].thumb(d["ed"].keys().index(key))
        return "data:image/png;base64," + base64.b64encode(data).decode()

    @locked
    def move_page(self, i, to):
        self._ed.move_page(i, to)
        return self._page(to)

    @locked
    def move_pages(self, indices, to):
        return self._page(self._ed.move_pages(indices, to))

    @locked
    def rotate(self, indices, angle):
        self._ed.rotate(indices, angle)
        return self._page(self._docs[self._cur]["page"])

    @locked
    def delete_pages(self, indices):
        try:
            self._ed.delete_pages(indices)
        except ValueError as e:
            return {"error": str(e)}
        return self._page(min(min(indices), len(self._ed) - 1))

    @locked
    def insert_files(self, at):
        sel = self._win.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True,
                                           file_types=("PDF (*.pdf)",))
        if not sel:
            return None
        added, errors = self._ed.insert_files(sel, at)
        if not added:
            return {"error": " | ".join(errors)}
        at = min(at, len(self._ed) - added)  # the blank page of a new document may have made way
        return dict(self._page(at), message=" | ".join(errors) or ("נוסף עמוד אחד" if added == 1 else f"נוספו {added} עמודים"))

    @locked
    def copy_to(self, indices, tab, number):
        """Copy pages of the shown file into another open one (tab None: a new document), the first
        becoming page `number` there (None: at the end). The shown file stays as it is, and stays shown."""
        if tab is not None and (tab not in self._docs or tab == self._cur):
            return None
        try:
            pages = self._ed.extract(indices)
        except Exception as e:
            return {"error": str(e)}
        dest = self._docs[self._add_new() if tab is None else tab]
        ed = dest["ed"]
        at = len(ed) if number is None else max(0, min(number - 1, len(ed)))
        viewed = ed.keys()[dest["page"]]
        try:
            at = ed.insert_pages(pages, at)
        except Exception as e:
            return {"error": str(e)}
        # that tab keeps showing the same page, unless it was the blank one that made way
        dest["page"] = ed.keys().index(viewed) if viewed in ed.keys() else 0
        n, name = len(indices), dest["name"]
        message = (f'עמוד אחד הועתק אל "{name}", כעמוד {at + 1}' if n == 1 else
                   f'{n} עמודים הועתקו אל "{name}", כעמודים {at + 1} עד {at + n}')
        return {"tabs": self._tabs(), "message": message}

    @locked
    def print_pages(self, indices, dpi):
        """The pages as they look now, ready to print: [{"w", "h" (points), "src"}].
        indices None: all of them. dpi 0: vectors (SVG), otherwise pictures at this resolution."""
        try:
            doc = self._ed.extract(range(len(self._ed)) if indices is None else indices)
            # one paper orientation per job: pages that differ from most of them are turned
            wide = sum(p.rect.width > p.rect.height for p in doc) * 2 > len(doc)
            pages = []
            for page in doc:
                w, h = page.rect.width, page.rect.height
                if w != h and (w > h) != wide:
                    page.set_rotation((page.rotation + 90) % 360)
                if dpi:
                    mime, data = "image/png", page.get_pixmap(dpi=dpi).tobytes("png")
                else:
                    mime, data = "image/svg+xml", page.get_svg_image(text_as_path=True).encode()
                pages.append({"w": page.rect.width, "h": page.rect.height,
                              "src": f"data:{mime};base64," + base64.b64encode(data).decode()})
        except Exception as e:
            return {"error": str(e)}
        return {"pages": pages, "wide": wide}

    def _ask_target(self, suffix):
        """Ask where to save. None if cancelled, "" if it would overwrite an open file."""
        base = os.path.splitext(self._docs[self._cur]["name"])[0]
        name = f"{base} - {suffix}.pdf" if suffix else f"{base}.pdf"
        sel = self._win.create_file_dialog(webview.FileDialog.SAVE, save_filename=name,
                                           file_types=("PDF (*.pdf)",))
        if not sel:
            return None
        path = sel if isinstance(sel, str) else sel[0]
        return "" if self._is_open(path) is not None else path

    @locked
    def set_zoom(self, i, zoom):
        self._scale = min(4.0, 1.6 * max(1.0, zoom))  # capped, to keep every edit fast
        return self._page(i)["img"]

    @locked
    def page(self, i):
        return self._page(i)

    @locked
    def snap(self, i, y0, y1):
        return self._ed.snap(i, y0, y1)

    @locked
    def cut(self, i, y0, y1, close_gap):
        self._ed.cut(i, y0, y1, close_gap)
        return self._page(i)

    @locked
    def erase(self, i, x0, y0, x1, y1):
        self._ed.erase(i, x0, y0, x1, y1)
        return self._page(i)

    @locked
    def pick(self, i, x0, y0, x1, y1):
        return self._ed.pick(i, x0, y0, x1, y1)

    @locked
    def move(self, i, box, dx, dy, snap):
        new = self._ed.move(i, box, dx, dy, snap)
        return dict(self._page(i), box=new)

    @locked
    def resize(self, i, box, new):
        new = self._ed.resize(i, box, new)
        return dict(self._page(i), box=new)

    @locked
    def copy_box(self, i, box):
        self._copied = self._ed.copy(i, box)
        self._clip_seq = clip.sequence()

    def _place(self, i, data, center, width=None):
        box = self._ed.add_image(i, data, center, width)
        return dict(self._page(i), box=box)

    @locked
    def paste(self, i, cx, cy):
        """Whatever was copied last: a picture from Windows, or a selection from here."""
        try:
            if not self._copied or clip.sequence() != self._clip_seq:
                data = clip.image()
                if data:
                    return self._place(i, data, (cx, cy))
        except Exception as e:
            return {"error": f"הדבקת התמונה נכשלה: {e}"}
        if not self._copied:
            return None
        box = self._ed.paste(i, *self._copied)
        return dict(self._page(i), box=box)

    def _ask_image(self):
        sel = self._win.create_file_dialog(webview.FileDialog.OPEN,
                                           file_types=("Images (*.png;*.jpg;*.jpeg;*.bmp;*.gif;*.webp)",))
        return sel[0] if sel else None

    @locked
    def add_image(self, i, cx, cy):
        path = self._ask_image()
        if not path:
            return None
        try:
            return self._place(i, images.as_is(path), (cx, cy))
        except Exception as e:
            return {"error": f"הוספת התמונה נכשלה: {e}"}

    @locked
    def remove(self, i, box):
        self._ed.remove(i, box)
        return self._page(i)

    @locked
    def remove_background(self, i, box, everywhere):
        try:
            new = self._ed.recut(i, box, images.remove_white if everywhere else images.remove_surround)
        except Exception as e:
            return {"error": f"הסרת הרקע נכשלה: {e}"}
        return dict(self._page(i), box=new) if new else None

    @locked
    def signatures(self):
        return {"items": [{"name": n, "img": images.url(images.read(n))} for n in images.names()],
                "last": images.last()}

    @locked
    def sign(self, i, name, cx, cy):
        try:
            data = images.read(name)
            images.touch(name)
            return self._place(i, data, (cx, cy), width=120)
        except Exception as e:
            return {"error": f"הוספת החתימה נכשלה: {e}"}

    @locked
    def sign_new(self, from_clip):
        """Clean a new signature and return it for preview. None if cancelled."""
        try:
            source = clip.image() if from_clip else self._ask_image()
            if not source:
                return {"error": "אין תמונה בלוח"} if from_clip else None
            self._pending = images.clean(source)
        except Exception as e:
            return {"error": str(e)}
        return {"img": images.url(self._pending)}

    @locked
    def sign_save(self, name):
        try:
            return {"name": images.save(name, self._pending)}
        except Exception as e:
            return {"error": f"השמירה נכשלה: {e}"}

    @locked
    def sign_delete(self, name):
        if self._win.create_confirmation_dialog("מחיקת חתימה", f'למחוק את "{name}"?'):
            images.delete(name)

    @locked
    def fonts(self, everything=False):
        return fonts(everything)

    @locked
    def font_data(self, name):
        """The font's files (regular, then bold if there is one), for the preview in the text window."""
        paths = font_paths(name)
        if not paths:
            return None
        files = []
        for path in dict.fromkeys(paths):
            with open(path, "rb") as f:
                files.append(base64.b64encode(f.read()).decode())
        return files

    @locked
    def layout(self, i, x0, y0, x1, y1):
        return self._ed.layout(i, x0, y0, x1, y1)

    @locked
    def font_in(self, i, x0, y0, x1, y1):
        return self._ed.font_in(i, x0, y0, x1, y1)

    @locked
    def line_spacing(self, i, x0, y0, x1, y1):
        return self._ed.line_spacing(i, x0, y0, x1, y1)

    @locked
    def text_in(self, i, x0, y0, x1, y1):
        return self._ed.text_in(i, x0, y0, x1, y1)

    @locked
    def clip_get(self):
        return clip.get()

    @locked
    def clip_put(self, text):
        clip.put(text)

    @locked
    def guess_size(self, i, y):
        return self._ed.guess_size(i, y)

    @locked
    def add_text(self, i, box, text, size, font, bold, replace, spacing, align):
        self._ed.add_text(i, box, text, size, font, bold, replace, spacing, align)
        return self._page(i)

    @locked
    def nudge(self, i, dx, dy):
        self._ed.nudge(i, dx, dy)
        return self._page(i)

    @locked
    def undo(self):
        i = self._ed.undo()
        return None if i is None else self._page(i)

    @locked
    def redo(self):
        i = self._ed.redo()
        return None if i is None else self._page(i)

    @locked
    def save(self):
        d = self._docs[self._cur]
        path = self._ask_target("ערוך" if d["path"] else None)  # a new document has no source to keep
        if path is None:
            return None
        if not path:
            return {"error": "שמור בשם אחר, כדי לא לדרוס קובץ מקור פתוח"}
        try:
            self._ed.save(path)
        except Exception as e:
            return {"error": str(e)}
        if not d["path"]:  # its tab takes the name of the file; saving over it again is allowed
            d["name"] = os.path.basename(path)
        return {"ok": path, "tabs": self._tabs()}


def listen_for_drops(api):
    api._win.dom.document.events.drop += DOMEventHandler(api._on_drop)


if __name__ == "__main__":
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    api = Api()
    with open(os.path.join(here, "ui.html"), encoding="utf-8") as f:
        api._win = webview.create_window("עורך PDF", html=f.read(), js_api=api,
                                         width=1000, height=900)
    webview.start(listen_for_drops, api, localization={"global.quitConfirmation": "יש שינויים שלא נשמרו. לסגור בכל זאת?"})
