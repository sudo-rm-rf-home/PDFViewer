from __future__ import annotations

import threading
from pathlib import Path

import pymupdf

class DocumentError(Exception):
    """Raised when a document cannot be opened or a request is invalid."""


class PasswordRequired(DocumentError):
    """Raised when the PDF is encrypted and no (or a wrong) password was given."""


class Document:
    """
    PyMuPDF does not allow concurrent use of one document, so
    every call that touches the underlying document is serialized with a
    lock. That makes it safe to render from a background thread while the
    UI thread queries text or links.
    """

    def __init__(self, path: str | Path, password: str | None = None):
        self.path = Path(path)
        self._lock = threading.RLock()
        try:
            self._doc = pymupdf.open(self.path)
        except Exception as exc:  # PyMuPDF raises several exception types
            raise DocumentError(f"Cannot open {self.path}: {exc}") from exc

        if not self._doc.is_pdf:
            self._doc.close()
            raise DocumentError(f"{self.path} is not a PDF file")

        if self._doc.needs_pass:
            if password is None or not self._doc.authenticate(password):
                self._doc.close()
                raise PasswordRequired(f"{self.path} is password protected")

    # ----------------------------------------------------------------- basics

    def __len__(self) -> int:
        return self.page_count

    def __enter__(self) -> "Document":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._doc.is_closed:
                self._doc.close()

    @property
    def is_closed(self) -> bool:
        return self._doc.is_closed

    @property
    def page_count(self) -> int:
        with self._lock:
            return self._doc.page_count

    @property
    def metadata(self) -> dict[str, str]:
        with self._lock:
            return {k: v for k, v in (self._doc.metadata or {}).items() if v}

    @property
    def title(self) -> str:
        """Document title from metadata, falling back to the file name."""
        return self.metadata.get("title") or self.path.name

    def _page(self, index: int) -> pymupdf.Page:
        if not 0 <= index < self._doc.page_count:
            raise DocumentError(
                f"Page index {index} out of range (0..{self._doc.page_count - 1})"
            )
        return self._doc[index]

    # -------------------------------------------------------------- rendering

    def page_size(self, index: int) -> tuple[float, float]:
        """Displayed page size in points (rotation applied)."""
        with self._lock:
            r = self._page(index).rect
            return r.width, r.height

    def render_page(self, index: int, zoom: float = 1.0, clip=None) -> pymupdf.Pixmap:
        """Rasterize a page. zoom=1.0 means 72 DPI.

        clip: optional rect-like (x0, y0, x1, y1) in page points; only that
        part of the page is rendered. The pixmap's x and y attributes give
        its pixel offset within the full page image at this zoom.

        For tkinter: tk.PhotoImage(data=pix.tobytes("ppm")).
        """
        if zoom <= 0:
            raise DocumentError(f"Zoom must be positive, got {zoom}")
        with self._lock:
            return self._page(index).get_pixmap(
                matrix=pymupdf.Matrix(zoom, zoom),
                clip=pymupdf.Rect(clip) if clip is not None else None,
                alpha=False,
            )

    # ------------------------------------------------------------------- text

    def page_text(self, index: int) -> str:
        with self._lock:
            return self._page(index).get_text("text")

    def words(self, index: int) -> list[tuple]:
        """All words on a page in reading order, for hit-testing and selection.

        PyMuPDF word tuples: (x0, y0, x1, y1, text, block_no, line_no, word_no),
        with coordinates converted to the displayed (rotated) page.
        """
        with self._lock:
            page = self._page(index)
            rot = page.rotation_matrix
            result = []
            for x0, y0, x1, y1, *rest in page.get_text("words", sort=True):
                r = pymupdf.Rect(x0, y0, x1, y1) * rot
                result.append((r.x0, r.y0, r.x1, r.y1, *rest))
            return result

    def search(
        self, query: str, page_index: int | None = None
    ) -> list[tuple[int, pymupdf.Rect]]:
        """Case-insensitive search. Searches one page, or all pages if None.

        Returns (page_index, rect) pairs. A match that wraps across lines is
        reported as one pair per line.
        """
        if not query:
            return []
        with self._lock:
            indices = (
                [page_index] if page_index is not None else range(self._doc.page_count)
            )
            hits: list[tuple[int, pymupdf.Rect]] = []
            for i in indices:
                page = self._page(i)
                rot = page.rotation_matrix
                for r in page.search_for(query):
                    hits.append((i, r * rot))
            return hits

    # ------------------------------------------------------------- navigation

    def toc(self) -> list[list]:
        """Table of contents (outline). Empty list if the PDF has none.

        PyMuPDF's [level, title, page] lists, except that page is converted
        from PyMuPDF's 1-based numbering to a 0-based index (-1 = no target).
        """
        with self._lock:
            count = self._doc.page_count
            return [
                [level, title, page - 1 if 1 <= page <= count else -1]
                for level, title, page in self._doc.get_toc(simple=True)
            ]

    def links(self, index: int) -> list[dict]:
        """Clickable links on a page: internal jumps and external URLs.

        PyMuPDF link dicts. Use link["from"] (a pymupdf.Rect, converted to the
        displayed page), link["kind"] (pymupdf.LINK_GOTO or pymupdf.LINK_URI),
        link["page"] (0-based target) or link["uri"].
        """
        with self._lock:
            page = self._page(index)
            rot = page.rotation_matrix
            result = []
            for link in page.get_links():
                kind = link.get("kind")
                if (kind == pymupdf.LINK_GOTO and link.get("page", -1) >= 0) or (
                    kind == pymupdf.LINK_URI and link.get("uri")
                ):
                    link["from"] = link["from"] * rot
                    result.append(link)
            return result

    def link_at(self, index: int, x: float, y: float) -> dict | None:
        """Link under a point given in page points, if any."""
        point = pymupdf.Point(x, y)
        for link in self.links(index):
            if point in link["from"]:
                return link
        return None
