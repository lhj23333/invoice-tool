from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk

from .theme import COLORS, FONT, fit_window, wrap_label


class PopoverMenu:
    """支持键盘导航的浮动菜单。"""

    def __init__(self, master, *, theme):
        self.master = master
        self.theme = theme
        self._items = []
        self._popup = None
        self._previous_grab = None
        self._previous_focus = None

    def clear(self):
        self.close()
        self._items.clear()

    def add_command(self, *, label, command=None, state="normal"):
        self._items.append(("command", label, command, state))

    def add_separator(self):
        self._items.append(("separator", "", None, "normal"))

    def close(self, event=None):
        popup = self._popup
        self._popup = None
        previous = self._previous_grab
        self._previous_grab = None
        focus = self._previous_focus
        self._previous_focus = None
        if popup is not None:
            try:
                popup.grab_release()
            except tk.TclError:
                pass
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except tk.TclError:
                pass
        if previous is not None:
            try:
                if previous.winfo_exists():
                    previous.grab_set()
            except tk.TclError:
                pass

        if focus is not None and focus.winfo_exists():
            focus.focus_set()
        return "break"

    def show(self, x, y):
        self.close()
        if not self._items:
            return
        p = self.theme.px
        space = self.theme.space
        popup = tk.Toplevel(self.master, background=COLORS.canvas)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self.master.winfo_toplevel())
        self._popup = popup
        card = ttk.Frame(popup, style="SettingsCard.TFrame", padding=(space.tiny, space.tiny))
        card.pack(fill="both", expand=True)

        def run(action):
            self.close()
            if action:
                action()
            return "break"

        choices = []
        for kind, label, command, state in self._items:
            if kind == "separator":
                tk.Frame(card, height=1, background=COLORS.line).pack(fill="x", padx=space.small, pady=space.tiny)
                continue
            disabled = state == "disabled"
            fg = COLORS.muted if disabled else COLORS.text
            row = tk.Label(
                card, text=label, anchor="w", font=(FONT, 10),
                background=COLORS.canvas, foreground=fg,
                padx=space.medium, pady=p(6), cursor="" if disabled else "hand2",
            )
            row.pack(fill="x")
            if not disabled:
                choices.append(row)
                row.bind("<Enter>", lambda e: e.widget.focus_set())
                row.bind("<FocusIn>", lambda e: e.widget.configure(background=COLORS.hover))
                row.bind("<FocusOut>", lambda e: e.widget.configure(background=COLORS.canvas))
                row.bind("<ButtonRelease-1>", lambda e, fn=command: run(fn))
                row.bind("<Return>", lambda e, fn=command: run(fn))
                row.bind("<space>", lambda e, fn=command: run(fn))

        def move(event, direction):
            if choices:
                current = choices.index(event.widget) if event.widget in choices else (-1 if direction > 0 else 0)
                choices[(current + direction) % len(choices)].focus_set()
            return "break"

        popup.update_idletasks()
        width, height = max(p(148), popup.winfo_reqwidth()), popup.winfo_reqheight()
        screen_w, screen_h = popup.winfo_screenwidth(), popup.winfo_screenheight()
        px = min(max(p(8), x), max(p(8), screen_w - width - p(8)))
        py = min(max(p(8), y), max(p(8), screen_h - height - p(8)))
        popup.geometry(f"{width}x{height}+{px}+{py}")
        popup.deiconify()
        popup.lift()
        self._previous_grab = self.master.grab_current()
        self._previous_focus = self.master.focus_get()
        try:
            popup.grab_set()
        except tk.TclError:
            pass
        (choices[0] if choices else popup).focus_set()

        def outside_click(event):
            if self._popup is None:
                return
            rx, ry = event.x_root, event.y_root
            x0, y0 = popup.winfo_rootx(), popup.winfo_rooty()
            if not (x0 <= rx <= x0 + popup.winfo_width() and y0 <= ry <= y0 + popup.winfo_height()):
                self.close()

        popup.bind("<Escape>", self.close)
        popup.bind("<Down>", lambda event: move(event, 1))
        popup.bind("<Up>", lambda event: move(event, -1))
        popup.bind("<ButtonPress-1>", outside_click)
        popup.bind("<ButtonPress-3>", outside_click)
        popup.bind("<FocusOut>", lambda event: popup.after(20, lambda: self.close() if self._popup is popup and popup.focus_displayof() is None else None))


class StatusPill(ttk.Label):
    def __init__(self, master, *, tone="occupied", surface=False, **options):
        self._suffix = "SurfaceStatusPill.TLabel" if surface else "StatusPill.TLabel"
        super().__init__(master, style=f"{tone}.{self._suffix}", **options)

    def set_tone(self, tone):
        self.configure(style=f"{tone}.{self._suffix}")


class ActivityBar(tk.Canvas):
    """圆角轻简风格的平滑不确定进度条，替代 clam 默认黑色方块 Progressbar。"""

    def __init__(self, master, *, theme, width=88, height=5, track=COLORS.line, bar=COLORS.info,
                 background=COLORS.canvas):
        p = theme.px
        self._theme = theme
        self._bar_height = max(p(4), p(height))
        self._track_color = track
        self._bar_color = bar
        self._running = False
        self._after_id = None
        self._phase = 0.0
        self._interval = 32
        super().__init__(master, width=p(width), height=max(p(14), self._bar_height + p(4)),
                         background=background, highlightthickness=0, borderwidth=0)
        self.bind("<Configure>", lambda event: self._draw())
        self.bind("<Destroy>", self._on_destroy)
        self._draw()

    def start(self, interval=32):
        self._interval = max(25, int(interval))
        if self._running:
            return
        self._running = True
        self._phase = 0.0
        self._draw()
        self._tick()

    def stop(self):
        self._running = False
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        if self.winfo_exists():
            self._draw()

    def _on_destroy(self, event):
        if event.widget is self:
            self._running = False
            if self._after_id is not None:
                try:
                    self.after_cancel(self._after_id)
                except tk.TclError:
                    pass
                self._after_id = None

    def _tick(self):
        self._after_id = None
        if not self._running:
            return
        self._phase = (self._phase + 0.032) % 1.0
        self._draw()
        try:
            self._after_id = self.after(self._interval, self._tick)
        except tk.TclError:
            self._running = False

    def _draw(self):
        self.delete("all")
        width = self.winfo_width() if self.winfo_width() > 1 else int(float(self.cget("width")))
        height = self.winfo_height() if self.winfo_height() > 1 else int(float(self.cget("height")))
        cap = self._bar_height / 2
        y = height / 2
        left, right = cap + 1, width - cap - 1
        if right <= left:
            return
        self.create_line(left, y, right, y, fill=self._track_color, width=self._bar_height, capstyle="round")
        if not self._running:
            return
        eased = 0.5 - 0.5 * math.cos(self._phase * 2 * math.pi)
        span = right - left
        seg = max(cap * 2, span * 0.36)
        start = left + (span - seg) * eased
        self.create_line(start, y, start + seg, y, fill=self._bar_color, width=self._bar_height, capstyle="round")


class CollapsibleSection(ttk.Frame):
    def __init__(self, master, title, *, theme, expanded=False):
        super().__init__(master, style="Surface.TFrame", padding=theme.space.tiny)
        self.title = title
        self.gap = theme.space.small
        self.header = ttk.Button(self, style="Disclosure.TButton", command=self.toggle)
        self.header.pack(fill="x")
        self.header.bind("<Return>", lambda event: self.toggle())
        self.content = ttk.Frame(self, style="Surface.TFrame")
        self.set_expanded(expanded)

    def toggle(self):
        self.set_expanded(not self.expanded)
        return "break"

    def set_expanded(self, expanded):
        self.expanded = expanded
        self.header.configure(text=f"{'▾' if expanded else '▸'}  {self.title}")
        if expanded:
            self.content.pack(fill="x", pady=(self.gap, 0))
        else:
            self.content.pack_forget()


class SegmentedControl(ttk.Frame):
    def __init__(self, master, labels, *, variable=None, command=None, theme, capsule=False):
        super().__init__(master, style="Capsule.Segments.TFrame" if capsule else "Sidebar.TFrame",
                         padding=theme.space.tiny)
        self.variable = variable if variable is not None else tk.StringVar(self, value=labels[0])
        self.buttons = []
        style = "Capsule.Pill.TRadiobutton" if capsule else "Pill.TRadiobutton"
        for index, label in enumerate(labels):
            button = ttk.Radiobutton(self, text=label, value=label, variable=self.variable, style=style, command=command)
            button.grid(row=0, column=index, sticky="ew")
            self.columnconfigure(index, weight=1, uniform="segments")
            self.buttons.append(button)
            button.bind("<Right>", lambda event, n=index: self._move(n, 1))
            button.bind("<Left>", lambda event, n=index: self._move(n, -1))

    def _move(self, index, direction):
        button = self.buttons[(index + direction) % len(self.buttons)]
        button.focus_set()
        button.invoke()
        return "break"

    def set_compact(self, compact, *, labels=None):
        style = "Compact.Pill.TRadiobutton" if compact else "Pill.TRadiobutton"
        for button in self.buttons:
            button.configure(style=style)
        if labels is not None:
            for button, label in zip(self.buttons, labels):
                button.configure(text=label)


class SegmentedPages(ttk.Frame):
    def __init__(self, master, labels, *, theme, capsule=False):
        super().__init__(master)
        self.labels = tuple(labels)
        self.variable = tk.StringVar(self, value=labels[0])
        self.bar = ttk.Frame(self)
        self.bar.pack(fill="x", pady=(0, theme.space.medium))
        self.control = SegmentedControl(self.bar, labels, variable=self.variable,
                                        command=self._changed, theme=theme, capsule=capsule)
        self.control.pack(side="left", fill="x", expand=True)
        self.body = ttk.Frame(self)
        self.body.pack(fill="both", expand=True)
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)
        self.frames = [ttk.Frame(self.body) for _ in labels]
        self.current_index = 0
        self.frames[0].grid(row=0, column=0, sticky="nsew")

    def select(self, index):
        self.variable.set(self.labels[index])
        self._changed()

    def _changed(self):
        index = self.labels.index(self.variable.get())
        if index == self.current_index:
            return
        self.frames[self.current_index].grid_remove()
        self.current_index = index
        self.frames[index].grid(row=0, column=0, sticky="nsew")
        self.event_generate("<<SegmentedPageChanged>>", when="tail")


class WorkbenchDialog(tk.Toplevel):
    def __init__(self, owner, title):
        super().__init__(owner, background=COLORS.canvas)
        self.withdraw()
        self.title(title)
        self.transient(owner)
        self.theme = owner.theme
        space = self.theme.space
        panel = ttk.Frame(self, padding=(space.extra_large, space.large))
        panel.pack(fill="both", expand=True)
        self.actions = ttk.Frame(panel)
        self.actions.pack(side="bottom", fill="x", pady=(space.large, 0))
        self.body = ttk.Frame(panel)
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda event: self.destroy())

    def add_actions(self, accept_text, accept):
        ttk.Button(self.actions, text=accept_text, style="Primary.TButton", command=accept).pack(side="right")
        ttk.Button(self.actions, text="取消", command=self.destroy).pack(
            side="right", padx=(0, self.theme.space.small))

    def show(self, width, height, minimum_width, minimum_height, *, focus=None, modal=False):
        fit_window(self, self.theme, width, height, minimum_width, minimum_height, parent=self.master)
        self.deiconify()
        if modal:
            self.grab_set()
        if focus is not None:
            focus.focus_set()


class ScrollableFrame(ttk.Frame):
    def __init__(self, master, *, theme, background=COLORS.canvas, style="TFrame"):
        super().__init__(master, style=style)
        self.canvas = tk.Canvas(self, background=background, highlightthickness=0,
                                width=1, height=1, yscrollincrement=theme.px(24))
        scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        scroll.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.content = ttk.Frame(self.canvas, style=style)
        self._window = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.content.bind("<Configure>", lambda event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self._fit_content(event.width))
        # 切回页面且视口尺寸相同时，也需要重新显示 Canvas 内嵌窗口。
        self.canvas.bind("<Map>", lambda event: self._fit_content(self.canvas.winfo_width()))
        self.wheel_tag = f"InvoiceScroll:{self}"
        self.bind_class(self.wheel_tag, "<MouseWheel>", self._wheel)
        self.bind("<Map>", lambda event: self._tag_children(self))
        self.bind("<Destroy>", self._cleanup)

    def _fit_content(self, width):
        if width > 1:
            self.canvas.itemconfigure(self._window, width=width)

    def _tag_children(self, widget):
        for child in (widget, *widget.winfo_children()):
            tags = child.bindtags()
            if self.wheel_tag not in tags:
                child.bindtags((tags[0], self.wheel_tag, *tags[1:]))
            if child is not widget:
                self._tag_children(child)

    def enable_scrolling(self):
        self._tag_children(self)

    def _wheel(self, event):
        if self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def _cleanup(self, event):
        if event.widget is self:
            self.unbind_class(self.wheel_tag, "<MouseWheel>")


def table_scrollers(parent, tree):
    parent.columnconfigure(0, weight=1)
    parent.rowconfigure(0, weight=1)
    tree.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
    horizontal = ttk.Scrollbar(parent, orient="horizontal", command=tree.xview)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)


def hover_rows(tree):
    tree.tag_configure("hover", background=COLORS.hover)
    hovered = None

    def update(event=None):
        nonlocal hovered
        current = tree.identify_row(event.y) if event is not None else None
        if current == hovered and (not current or tree.tag_has("hover", current)):
            return
        if hovered and tree.exists(hovered):
            tree.item(hovered, tags=tuple(tag for tag in tree.item(hovered, "tags") if tag != "hover"))
        hovered = current
        if current:
            tree.item(current, tags=("hover", *tree.item(current, "tags")))

    tree.bind("<Motion>", update, add="+")
    tree.bind("<Leave>", lambda event: update(), add="+")
