import bisect
import sys
import tkinter as tk
from tkinter import simpledialog
from typing import Callable

from document import Document, DocumentError, PasswordRequired

RIBBON_HEIGHT = 50    # pixels
PAGE_GAP = 8          # pixels between pages
RENDER_MARGIN = 0.5   # render this many view sizes beyond each edge of the view
MIN_ZOOM = 1.0        # 100% = pages fit the window width
MAX_ZOOM = 5.0        # 500%
ZOOM_STEP = 0.25      # 25 percentage points per wheel notch / key press


class Ribbon(tk.Frame):
    """Top bar: current page indicator, zoom button and jump-to-page entry."""

    def __init__(self, parent: tk.Misc, page_count: int,
                 on_jump: Callable[[int], None],
                 on_reset_zoom: Callable[[], None]):
        super().__init__(parent, height=RIBBON_HEIGHT)
        self.pack_propagate(False)  # keep the fixed height regardless of contents
        self.page_count = page_count
        self.on_jump = on_jump

        self.page_label = tk.Label(self)
        self.page_label.pack(side="left", padx=10)

        self.jump_entry = tk.Entry(self, width=6)
        self.jump_entry.pack(side="right", padx=(0, 10))
        tk.Label(self, text="Go to page:").pack(side="right")
        self.jump_entry.bind("<Return>", self._on_return)

        # Placed rather than packed so it stays centred whatever the sides hold;
        # width is in characters, so the button doesn't change size with its text.
        self.zoom_button = tk.Button(self, width=6, command=on_reset_zoom)
        self.zoom_button.place(relx=0.5, rely=0.5, anchor="center")
        self.show_zoom(MIN_ZOOM)

    def show_page(self, index: int) -> None:
        self.page_label.config(text=f"Page {index + 1} of {self.page_count}")

    def show_zoom(self, zoom: float) -> None:
        self.zoom_button.config(text=f"{round(zoom * 100)}%")

    def _on_return(self, event: tk.Event) -> None:
        text = self.jump_entry.get().strip()
        self.jump_entry.delete(0, "end")
        if text.isdigit() and 1 <= int(text) <= self.page_count:
            self.on_jump(int(text) - 1)
        else:
            self.bell()


class Viewer(tk.Frame):
    """Scrollable, continuous view of all pages.

    At zoom 1.0 every page fits the canvas width; zoom multiplies that.
    Only the part of each page near the view is rendered, so high zoom
    levels don't need full-page images of hundreds of megabytes.
    """

    def __init__(self, parent: tk.Misc, doc: Document,
                 on_page_change: Callable[[int], None],
                 on_zoom_change: Callable[[float], None]):
        super().__init__(parent)
        self.doc = doc
        self.on_page_change = on_page_change
        self.on_zoom_change = on_zoom_change

        self.zoom = MIN_ZOOM
        self.fit_width = 0                 # canvas width; page width at 100%
        self.content_width = 0             # page width at the current zoom
        self.fit_zooms: list[float] = []   # render zoom that fits each page at 100%
        self.page_zooms: list[float] = []  # render zoom of each page now
        self.page_tops: list[int] = []     # canvas y of each page's top edge
        self.page_heights: list[int] = []  # pixel height of each page
        self.total_height = 1
        # Rendered part of each page: the image and the canvas rect it covers.
        self.tiles: dict[int, tuple[tk.PhotoImage, tuple[int, int, int, int]]] = {}
        self.current_page: int | None = None  # page at the middle of the view
        self._update_pending = False

        self.vscroll = tk.Scrollbar(self, orient="vertical")
        self.hscroll = tk.Scrollbar(self, orient="horizontal")
        self.canvas = tk.Canvas(
            self, highlightthickness=0,
            yscrollcommand=self._on_yscroll, xscrollcommand=self._on_xscroll,
        )
        self.vscroll.config(command=self.canvas.yview)
        self.hscroll.config(command=self.canvas.xview)

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vscroll.grid(row=0, column=1, sticky="ns")
        self.hscroll.grid(row=1, column=0, sticky="ew")
        self.hscroll.grid_remove()  # hidden at 100%; grid() brings it back

        # Windows / macOS report wheel motion as <MouseWheel>; X11 as buttons
        # 4/5. Shift+wheel scrolls horizontally.
        self.bind_all("<MouseWheel>", lambda e: self._scroll_y(-e.delta))
        self.bind_all("<Button-4>", lambda e: self._scroll_y(-1))
        self.bind_all("<Button-5>", lambda e: self._scroll_y(1))
        self.bind_all("<Shift-MouseWheel>", lambda e: self._scroll_x(-e.delta))
        self.bind_all("<Shift-Button-4>", lambda e: self._scroll_x(-1))
        self.bind_all("<Shift-Button-5>", lambda e: self._scroll_x(1))

        # Zoom: Ctrl+wheel (around the mouse pointer) and Ctrl +/-/0.
        self.bind_all("<Control-MouseWheel>", lambda e: self._wheel_zoom(e, e.delta))
        self.bind_all("<Control-Button-4>", lambda e: self._wheel_zoom(e, 1))
        self.bind_all("<Control-Button-5>", lambda e: self._wheel_zoom(e, -1))
        for key in ("<Control-plus>", "<Control-equal>", "<Control-KP_Add>"):
            self.bind_all(key, lambda e: self.set_zoom(self.zoom + ZOOM_STEP))
        for key in ("<Control-minus>", "<Control-KP_Subtract>"):
            self.bind_all(key, lambda e: self.set_zoom(self.zoom - ZOOM_STEP))
        self.bind_all("<Control-0>", lambda e: self.reset_zoom())

        # The view's size changes when the horizontal scrollbar comes and goes.
        self.canvas.bind("<Configure>", lambda e: self._schedule_update())

    # ------------------------------------------------------------- public API

    def layout(self) -> None:
        """Lay out the pages. Call once the viewer is placed and sized."""
        self.fit_width = self.canvas.winfo_width()
        self.fit_zooms = [
            self.fit_width / self.doc.page_size(i)[0]
            for i in range(self.doc.page_count)
        ]
        self._relayout()
        self.on_zoom_change(self.zoom)

    def go_to_page(self, index: int) -> None:
        """Scroll so the top of page `index` is at the top of the view.

        Near the end of the document the view cannot scroll past the last
        page, so a short final page ends up lower than the top.
        """
        self.canvas.yview_moveto(self.page_tops[index] / self.total_height)

    def set_zoom(self, zoom: float, anchor: tuple[float, float] | None = None) -> None:
        """Zoom to `zoom` (clamped to 100%..500%).

        anchor: point in view coordinates that stays over the same spot of
        the page; the centre of the view if omitted.
        """
        zoom = min(max(zoom, MIN_ZOOM), MAX_ZOOM)
        if zoom == self.zoom:
            return
        ax, ay = anchor or (self.canvas.winfo_width() / 2,
                            self.canvas.winfo_height() / 2)

        # Remember the anchor's position relative to the page under it...
        cx, cy = self.canvas.canvasx(ax), self.canvas.canvasy(ay)
        page = self._page_at(cy)
        frac_y = min((cy - self.page_tops[page]) / self.page_heights[page], 1.0)
        frac_x = cx / self.content_width

        self.zoom = zoom
        if zoom > MIN_ZOOM:
            self.hscroll.grid()
        else:
            self.hscroll.grid_remove()
        self._relayout()

        # ...and scroll so the same spot is under the anchor again.
        new_cx = frac_x * self.content_width
        new_cy = self.page_tops[page] + frac_y * self.page_heights[page]
        self.canvas.xview_moveto((new_cx - ax) / self.content_width)
        self.canvas.yview_moveto((new_cy - ay) / self.total_height)
        self.on_zoom_change(zoom)

    def reset_zoom(self) -> None:
        self.set_zoom(MIN_ZOOM)

    # ---------------------------------------------------------------- layout

    def _relayout(self) -> None:
        """Stack all pages vertically at the current zoom."""
        self.canvas.delete("all")
        self.tiles.clear()
        self.page_tops.clear()
        self.page_heights.clear()
        self.page_zooms = [z * self.zoom for z in self.fit_zooms]
        self.content_width = round(self.fit_width * self.zoom)

        y = 0
        for i in range(self.doc.page_count):
            page_h = self.doc.page_size(i)[1]
            h = round(page_h * self.page_zooms[i])
            self.page_tops.append(y)
            self.page_heights.append(h)
            # White placeholder, visible until the page is rendered.
            self.canvas.create_rectangle(
                0, y, self.content_width, y + h, fill="white", outline=""
            )
            y += h + PAGE_GAP
        self.total_height = max(y - PAGE_GAP, 1)
        self.canvas.config(
            scrollregion=(0, 0, self.content_width, self.total_height)
        )

    def _page_at(self, y: float) -> int:
        """Page at canvas height y; a gap counts as the page above it."""
        return min(max(bisect.bisect_right(self.page_tops, y) - 1, 0),
                   self.doc.page_count - 1)

    # ------------------------------------------------------------- scrolling

    def _on_yscroll(self, first: str, last: str) -> None:
        self.vscroll.set(first, last)
        self._schedule_update()

    def _on_xscroll(self, first: str, last: str) -> None:
        self.hscroll.set(first, last)
        self._schedule_update()

    def _scroll_y(self, direction: int) -> None:
        self.canvas.yview_scroll(1 if direction > 0 else -1, "units")

    def _scroll_x(self, direction: int) -> None:
        if self.zoom > MIN_ZOOM:
            self.canvas.xview_scroll(1 if direction > 0 else -1, "units")

    def _wheel_zoom(self, event: tk.Event, direction: int) -> None:
        # Pointer position relative to the canvas, whichever widget got the event.
        ax = event.x_root - self.canvas.winfo_rootx()
        ay = event.y_root - self.canvas.winfo_rooty()
        inside = (0 <= ax < self.canvas.winfo_width()
                  and 0 <= ay < self.canvas.winfo_height())
        step = ZOOM_STEP if direction > 0 else -ZOOM_STEP
        self.set_zoom(self.zoom + step, (ax, ay) if inside else None)

    # ------------------------------------------------------------- rendering

    def _schedule_update(self) -> None:
        if not self._update_pending:
            self._update_pending = True
            self.after_idle(self._update_view)

    def _update_view(self) -> None:
        self._update_pending = False
        if not self.page_tops:  # not laid out yet
            return
        view_w, view_h = self.canvas.winfo_width(), self.canvas.winfo_height()
        left, top = self.canvas.canvasx(0), self.canvas.canvasy(0)
        self._render_near((left, top, left + view_w, top + view_h))

        middle = self._page_at(top + view_h / 2)
        if middle != self.current_page:
            self.current_page = middle
            self.on_page_change(middle)

    def _render_near(self, view: tuple[float, float, float, float]) -> None:
        """Make sure the visible part of every page is rendered.

        Each page near the view keeps one image covering its visible part
        plus a margin, so small scrolls need no new rendering. Pages that
        fall outside the margin are freed.
        """
        vx0, vy0, vx1, vy1 = view
        mx = (vx1 - vx0) * RENDER_MARGIN
        my = (vy1 - vy0) * RENDER_MARGIN
        area = (vx0 - mx, vy0 - my, vx1 + mx, vy1 + my)

        wanted = range(self._page_at(area[1]), self._page_at(area[3]) + 1)
        for i in list(self.tiles):
            if i not in wanted:
                self.canvas.delete(f"page{i}")
                del self.tiles[i]

        for i in wanted:
            page = (0, self.page_tops[i],
                    self.content_width, self.page_tops[i] + self.page_heights[i])
            target = _intersect(page, area)
            if target is None:
                continue
            visible = _intersect(page, view)
            tile = self.tiles.get(i)
            if tile and (visible is None or _covers(tile[1], visible)):
                continue
            self._render_tile(i, target)

    def _render_tile(self, i: int, rect: tuple[float, float, float, float]) -> None:
        """Render the part of page i that lies in `rect` (canvas pixels)."""
        zoom, top = self.page_zooms[i], self.page_tops[i]
        x0, y0, x1, y1 = rect
        clip = (x0 / zoom, (y0 - top) / zoom, x1 / zoom, (y1 - top) / zoom)
        pix = self.doc.render_page(i, zoom, clip)
        img = tk.PhotoImage(data=pix.tobytes("ppm"))
        x, y = pix.x, top + pix.y  # where this piece sits in the full page
        self.canvas.delete(f"page{i}")
        self.canvas.create_image(x, y, anchor="nw", image=img, tags=f"page{i}")
        # Keep a reference, or Tk drops the image.
        self.tiles[i] = (img, (x, y, x + pix.width, y + pix.height))


def _intersect(a, b):
    """Intersection of two (x0, y0, x1, y1) rects, or None if empty."""
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    return (x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None


def _covers(outer, inner, slack: int = 2) -> bool:
    """Whether `outer` contains `inner`, allowing for pixel rounding."""
    return (outer[0] <= inner[0] + slack and outer[1] <= inner[1] + slack
            and outer[2] >= inner[2] - slack and outer[3] >= inner[3] - slack)


class App:
    """Main window: ribbon on top, viewer filling the rest."""

    def __init__(self, root: tk.Tk, doc: Document):
        root.title(doc.title)
        width = root.winfo_screenwidth() // 2
        height = root.winfo_screenheight() * 85 // 100
        root.geometry(f"{width}x{height}")
        root.resizable(False, False)

        # Row 0 (ribbon) keeps its fixed height; row 1 (viewer) takes all the
        # remaining space, and both stretch with the window's width.
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        self.ribbon = Ribbon(root, doc.page_count,
                             on_jump=self.jump_to_page,
                             on_reset_zoom=self.reset_zoom)
        self.ribbon.grid(row=0, column=0, sticky="ew")

        self.viewer = Viewer(root, doc,
                             on_page_change=self.ribbon.show_page,
                             on_zoom_change=self.ribbon.show_zoom)
        self.viewer.grid(row=1, column=0, sticky="nsew")

        root.update_idletasks()  # so the viewer knows its real size
        self.viewer.layout()

    def jump_to_page(self, index: int) -> None:
        self.viewer.go_to_page(index)

    def reset_zoom(self) -> None:
        self.viewer.reset_zoom()


def open_document(root: tk.Tk, path: str) -> Document:
    """Open the PDF, asking for a password if it is encrypted."""
    try:
        return Document(path)
    except PasswordRequired:
        prompt = "This PDF is password protected.\nPassword:"
        while True:
            password = simpledialog.askstring("Password", prompt, show="*", parent=root)
            if password is None:
                sys.exit(1)
            try:
                return Document(path, password)
            except PasswordRequired:
                prompt = "Wrong password. Try again:"


def main() -> None:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} FILE.pdf", file=sys.stderr)
        sys.exit(2)

    root = tk.Tk()
    root.withdraw()  # stay hidden while opening (and maybe asking for a password)
    try:
        doc = open_document(root, sys.argv[1])
    except DocumentError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)

    root.deiconify()
    App(root, doc)
    try:
        root.mainloop()
    finally:
        doc.close()


if __name__ == "__main__":
    main()
