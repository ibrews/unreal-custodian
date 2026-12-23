"""Desktop UI for reviewing and reclaiming Unreal project caches.

Layout follows Marshall's (@nocxr) Unreal Project Launcher -- projects above,
engine installs below, double-click to launch -- with the custodian's size,
freshness and policy columns added.

One structural difference matters: the original scanned on the Tk main thread,
which was fine when the work was an instant Everything query. Measuring
directory sizes for a hundred projects is not instant, so scanning happens on
a worker and results are streamed into the table as they arrive. Doing it the
original way locks the window for minutes.

Engine installs are reclaimable from here too, not just displayed -- on the
machine this shipped against, engines held far more rebuildable output than
every project combined (146.8 GB on one source build vs. 121 GB across 96
projects). A launcher/binary install's Binaries are refused outright, same as
the CLI; a source build's Intermediate/Binaries stay behind an explicit
checkbox, because reclaiming them costs a multi-hour engine rebuild.
"""

from __future__ import annotations

import os
import queue
import random
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from . import policy as policy_mod
from . import runlog
from . import safedelete
from . import settings as settings_mod
from . import share as share_mod
from . import stats as stats_mod
from .discovery import EVERYTHING_DOWNLOAD_URL, find_engine_installs, find_projects, index_available
from .sizing import SCAN_WORKERS, EngineReport, ProjectReport, free_bytes, human, scan_engine, scan_project, total_reclaimable


def _display_name(report) -> str:
    return report.project.name if isinstance(report, ProjectReport) else report.engine.label


def _set_window_icon(root: tk.Tk) -> None:
    """Set the title-bar/taskbar icon explicitly.

    A packaged build's OS-level icon (Info.plist on macOS, --icon on
    PyInstaller) only decorates the app bundle/exe file -- the actual window
    decoration Windows and Linux draw comes from a WM_SETICON call, which Tk
    never makes unless told to. Without this, every platform but macOS shows
    Tk's own default icon regardless of packaging, source checkout included.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    base = Path(meipass) / "custodian" if meipass else Path(__file__).resolve().parent
    icon_path = base / "icon.png"
    try:
        photo = tk.PhotoImage(file=str(icon_path))
        root.iconphoto(True, photo)
        root._icon_ref = photo  # PhotoImage must outlive the call or Tk drops the icon
    except (tk.TclError, OSError):
        pass


_CONFETTI_COLORS = ("#f85149", "#3fb950", "#58a6ff", "#d29922", "#bc8cff", "#ff7b72")
_CONFETTI_GRAVITY = 260.0  # px/sec^2
_CONFETTI_FRAME_MS = 16  # ~60fps; a fixed dt is plenty smooth for a two-second flourish


class _ConfettiBurst:
    """A small burst of falling rectangles on a Canvas -- pure Tk, no deps.

    Physically negligible (rectangles under simple gravity, no real time
    tracking), which is exactly right for a two-second celebratory flourish:
    correctness doesn't matter here, only that it reads as "confetti" and
    never leaves stray pieces on screen once it's done.
    """

    def __init__(self, canvas: tk.Canvas, width: int, height: int, count: int = 70) -> None:
        self.canvas = canvas
        self.width = width
        self.height = height
        self.pieces = []
        for _ in range(count):
            x = random.uniform(0, width)
            y = random.uniform(-height, -10)  # start above the canvas, staggered
            size = random.uniform(4, 9)
            item = canvas.create_rectangle(
                x, y, x + size, y + size, fill=random.choice(_CONFETTI_COLORS), outline=""
            )
            self.pieces.append(
                {
                    "item": item,
                    "x": x,
                    "y": y,
                    "vx": random.uniform(-40, 40),
                    "vy": random.uniform(60, 140),
                    "size": size,
                }
            )

    def step(self, dt: float) -> bool:
        """Advance one frame. Returns True while any piece is still visible."""
        any_visible = False
        for p in self.pieces:
            p["vy"] += _CONFETTI_GRAVITY * dt
            p["x"] += p["vx"] * dt
            p["y"] += p["vy"] * dt
            self.canvas.coords(p["item"], p["x"], p["y"], p["x"] + p["size"], p["y"] + p["size"])
            if p["y"] < self.height + 20:
                any_visible = True
        return any_visible


class CustodianApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Unreal Custodian")
        # Width and height alone, with no position, let macOS fall back to a
        # cached frame from a previous window sharing the same app identity
        # (confirmed: a bare "1180x780" reliably reopened at ~108x130 after a
        # few relaunches under python.org's generic "Python" launcher) -- an
        # explicit position bypasses that restoration path entirely.
        w, h = 1180, 780
        root.update_idletasks()
        x = max(0, (root.winfo_screenwidth() - w) // 2)
        y = max(0, (root.winfo_screenheight() - h) // 3)
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.minsize(900, 580)
        _set_window_icon(root)

        self.reports: dict[str, ProjectReport] = {}
        self.engine_reports: dict[str, EngineReport] = {}
        self.results: queue.Queue = queue.Queue()
        self.scanning = False
        self.cleaning = False

        self.permanent = tk.BooleanVar(value=False)
        # Two independent checkboxes, not one: reclaiming Engine/Intermediate
        # never affects whether the editor launches (it's a compile cache).
        # Reclaiming Engine/Binaries does -- the editor will not start again
        # until the engine is rebuilt. Bundling them under one control would
        # let someone reach for the safe half and get the destructive half.
        self.engine_intermediate = tk.BooleanVar(value=False)
        self.engine_binaries = tk.BooleanVar(value=False)
        self.hide_clean = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="Ready.")
        self.summary = tk.StringVar(value="")

        # Which project-level folders (Intermediate, Saved/Cooked, DDC, ...)
        # get cleaned. A project's own .ueclean.json still overrides this per
        # project -- this is just the GUI's starting policy, same role as the
        # CLI's built-in defaults.
        self.target_vars: dict[str, tk.BooleanVar] = {
            t.key: tk.BooleanVar(value=t.default_on) for t in policy_mod.TARGETS
        }
        self.targets_summary = tk.StringVar(value="")
        self._refresh_targets_summary()

        self.roots_summary = tk.StringVar(value="")
        self._refresh_roots_summary()

        self.community_banner = tk.StringVar(value="")

        # Populated only if a newer GitHub release is found -- stays None
        # (and the label stays blank/unclickable) for the whole session on
        # a machine that's already current or offline at launch.
        self.update_info: dict | None = None
        self.update_available_text = tk.StringVar(value="")

        # Built lazily by _show_everything_notice -- most launches (macOS
        # entirely, and Windows with Everything already installed) never
        # create this frame at all.
        self.everything_notice_frame: ttk.Frame | None = None
        self.hide_everything_notice_var = tk.BooleanVar(value=False)

        self._build_layout()
        self.root.after(80, self._drain)
        self.rescan()
        self._refresh_community_banner()
        self._check_for_update()
        self._check_everything_index()

    # ---------------------------------------------------------------- layout

    def _build_layout(self) -> None:
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)
        # Stashed so a launch-time notice (see _show_everything_notice) can
        # pack itself in above everything else here without _build_layout
        # needing to know about it ahead of time.
        self.outer = outer

        # Community banner: blank until either a cached or freshly-fetched
        # public total exists (see _refresh_community_banner) -- an empty
        # StringVar just renders as a zero-height label, no layout gap.
        self.community_banner_label = ttk.Label(
            outer, textvariable=self.community_banner, font=("", 11, "bold"),
            foreground="#3fb950",
        )
        self.community_banner_label.pack(side=tk.TOP, anchor=tk.W, pady=(0, 6))

        # tk.PanedWindow rather than ttk.PanedWindow: with as few as two
        # engine installs, a fixed-height allocation for that section is
        # mostly empty background, so a draggable split matters -- but ttk's
        # version draws its sash as a near-invisible hairline on some
        # platforms/themes (reported on Windows: indistinguishable from no
        # sash at all). The classic tk widget supports a real raised, grip-
        # handled sash cross-platform, at the cost of it not picking up ttk
        # theming for that one groove.
        sash_bg = ttk.Style().lookup("TFrame", "background") or None
        paned = tk.PanedWindow(
            outer, orient=tk.VERTICAL, sashwidth=8, sashrelief=tk.RAISED,
            sashpad=1, showhandle=True, handlesize=12, bd=0, bg=sash_bg,
        )
        paned.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.paned = paned
        paned.bind("<Double-Button-1>", self._on_paned_double_click)

        self.top_frame = top = ttk.Frame(paned)
        bottom = ttk.Frame(paned)
        paned.add(top, minsize=200, stretch="always")
        paned.add(bottom, minsize=140, stretch="always")
        # Fit the projects pane to however many rows this machine actually
        # has (a handful on one machine, hundreds on another) rather than a
        # fixed guess that's wrong for most people either way. Re-run once
        # the first scan finishes, when the row count is known for real.
        self.root.after(60, self._autofit_sash)

        ttk.Label(top, text="Unreal Projects", font=("", 13, "bold")).pack(
            side=tk.TOP, anchor=tk.W, pady=(0, 4)
        )
        self._build_projects(top)

        ttk.Label(bottom, text="Engine Installations", font=("", 13, "bold")).pack(
            side=tk.TOP, anchor=tk.W, pady=(0, 4)
        )
        self._build_engines(bottom)

        # Clean Selected lives here, not inside either table's own button row:
        # it acts on whichever table has a selection, project or engine, so it
        # belongs to the panel as a whole rather than looking owned by one
        # side. Made deliberately larger/bolder -- it's the one button whose
        # consequence is irreversible-by-default-feeling even though it isn't.
        style = ttk.Style()
        style.configure("Clean.TButton", font=("", 12, "bold"), padding=(18, 10))

        bar = ttk.Frame(outer)
        bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))

        status_row = ttk.Frame(bar)
        status_row.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(status_row, textvariable=self.status).pack(side=tk.LEFT)
        ttk.Label(status_row, textvariable=self.summary, font=("", 11, "bold")).pack(
            side=tk.RIGHT
        )

        # Indeterminate, not determinate: discovery has no known total until
        # the "count" message arrives, and even that only covers projects,
        # not engines. Packed/unpacked around scans rather than left visible
        # -- a real first-launch report (empty tables, no rows, a discovery
        # walk silently taking several seconds on an unindexed drive) reads
        # as "broken" without this; a static label alone was easy to miss.
        self.scan_progress = ttk.Progressbar(bar, mode="indeterminate")

        action_row = ttk.Frame(bar)
        action_row.pack(side=tk.TOP, fill=tk.X, pady=(8, 0))
        # rescan() packs/unpacks scan_progress well after this point -- pack()
        # stacks TOP-side siblings in call order, not creation order, so
        # without an explicit `before` it would reappear below action_row
        # (below the Clean Selected button) instead of under the status line.
        self.action_row = action_row
        ttk.Checkbutton(
            action_row,
            text="Delete permanently instead of to Trash",
            variable=self.permanent,
            command=self._warn_permanent,
        ).pack(side=tk.LEFT)
        self.clean_button = ttk.Button(
            action_row, text="Clean Selected", style="Clean.TButton",
            command=self.clean_selected,
        )
        self.clean_button.pack(side=tk.RIGHT)

        credits_row = ttk.Frame(bar)
        credits_row.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        ttk.Label(
            credits_row, text=f"Unreal Custodian v{__version__}  —  made by",
            foreground="#8a8a8a", font=("", 9),
        ).pack(side=tk.LEFT)
        self._add_credit_link(credits_row, "@ibrews", "https://github.com/ibrews")
        ttk.Label(credits_row, text="&", foreground="#8a8a8a", font=("", 9)).pack(
            side=tk.LEFT, padx=(4, 4)
        )
        self._add_credit_link(credits_row, "@nocxr", "https://github.com/nocxr")

        # Blank until _check_for_update finds a newer release (see
        # __init__) -- an empty StringVar renders as a zero-width label, so
        # this costs no layout space on the common "already current" path.
        self.update_label = ttk.Label(
            credits_row, textvariable=self.update_available_text,
            foreground="#f0883e", font=("", 9, "bold"), cursor="hand2",
        )
        self.update_label.pack(side=tk.RIGHT)
        self.update_label.bind("<Button-1>", self._open_update_url)

    def _open_update_url(self, _event=None) -> None:
        if self.update_info is not None:
            webbrowser.open(self.update_info["url"])

    @staticmethod
    def _add_credit_link(parent: ttk.Frame, text: str, url: str) -> None:
        link = ttk.Label(
            parent, text=text, foreground="#58a6ff", font=("", 9, "underline"), cursor="hand2",
        )
        link.pack(side=tk.LEFT, padx=(4, 0))
        link.bind("<Button-1>", lambda _e: webbrowser.open(url))

    # Cap how many rows the projects pane will grow to fit -- a machine with
    # hundreds of projects should scroll, not squeeze the engines pane to a
    # sliver or blow past the screen.
    _AUTOFIT_MAX_ROWS = 18

    def _autofit_sash(self) -> None:
        """Size the projects pane to its actual row count, not a fixed guess."""
        visible_rows = len(self.tree.get_children())
        self.tree["height"] = max(3, min(visible_rows, self._AUTOFIT_MAX_ROWS))
        self.root.update_idletasks()
        total = self.paned.winfo_height()
        if total <= 100:
            return
        ideal_top = self.top_frame.winfo_reqheight()
        pos = max(160, min(ideal_top, total - 140))
        self.paned.sash_place(0, 0, pos)

    def _on_paned_double_click(self, event: tk.Event) -> None:
        """Double-clicking the sash itself snaps it back to auto-fit."""
        try:
            sash_y = self.paned.sash_coord(0)[1]
        except tk.TclError:
            return
        if abs(event.y - sash_y) <= 8:
            self._autofit_sash()

    def _build_projects(self, parent: ttk.Frame) -> None:
        frame = ttk.Frame(parent)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        columns = ("reclaim", "age", "kind", "engine", "status", "path")
        self.tree = ttk.Treeview(frame, columns=columns, show="tree headings")
        headings = {
            "#0": ("Project", 210),
            "reclaim": ("Reclaimable", 100),
            "age": ("Last touched", 100),
            "kind": ("Type", 60),
            "engine": ("Engine", 70),
            "status": ("Status", 210),
            "path": ("Location", 330),
        }
        for key, (label, width) in headings.items():
            self.tree.heading(key, text=label, command=lambda k=key: self._sort(self.tree, k, self.reports))
            anchor = tk.E if key in ("reclaim", "age") else tk.W
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "path"))

        vsb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky=tk.NSEW)
        vsb.grid(row=0, column=1, sticky=tk.NS)

        # Eligibility is the thing a user needs to read at a glance -- see the
        # legend row below the buttons, which is the only place that color is
        # actually explained.
        self.tree.tag_configure("eligible", foreground="#b3261e")
        self.tree.tag_configure("caution", foreground="#9a6700")
        self.tree.tag_configure("blocked", foreground="#8a8a8a")
        self.tree.tag_configure("placeholder", foreground="#8a8a8a", font=("", 10, "italic"))
        self.tree.bind("<Double-1>", lambda _e: self.launch_project())
        # Selecting in one tree clears the other -- "Clean Selected" always
        # acts on an unambiguous set rather than silently unioning both.
        # Also refreshes the summary line so "ready to reclaim" tracks the
        # live selection instead of every eligible row on the machine.
        self.tree.bind(
            "<<TreeviewSelect>>",
            lambda _e: (self._clear_selection(self.engines), self._refresh_summary()),
        )

        buttons = ttk.Frame(frame)
        buttons.grid(row=1, column=0, columnspan=2, sticky=tk.EW, pady=(6, 0))
        ttk.Button(buttons, text="Rescan", command=self.rescan).pack(side=tk.LEFT)
        self.roots_button = ttk.Button(
            buttons, textvariable=self.roots_summary, command=self.open_search_settings
        )
        self.roots_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Select All", command=self.select_all_projects).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(buttons, text="Select None", command=self.select_no_projects).pack(
            side=tk.LEFT, padx=(4, 0)
        )
        ttk.Button(buttons, text="Launch Project", command=self.launch_project).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(buttons, text="Reveal", command=self.reveal_project).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(
            buttons, text="Never clean this", command=self.toggle_opt_out
        ).pack(side=tk.LEFT, padx=(8, 0))
        self.targets_button = ttk.Button(
            buttons, textvariable=self.targets_summary, command=self.open_target_config
        )
        self.targets_button.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Checkbutton(
            buttons,
            text="Hide fully cleaned",
            variable=self.hide_clean,
            command=self._apply_project_filter,
        ).pack(side=tk.RIGHT)

        legend = ttk.Frame(frame)
        legend.grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        ttk.Label(legend, text="●", foreground="#b3261e").pack(side=tk.LEFT)
        ttk.Label(legend, text="candidate to clean").pack(side=tk.LEFT, padx=(2, 12))
        ttk.Label(legend, text="●", foreground="#9a6700").pack(side=tk.LEFT)
        ttk.Label(legend, text="ready, but used recently — selecting it still works").pack(
            side=tk.LEFT, padx=(2, 12)
        )
        ttk.Label(legend, text="●", foreground="#8a8a8a").pack(side=tk.LEFT)
        ttk.Label(
            legend, text="not eligible right now — see the Status column for why",
            foreground="#8a8a8a",
        ).pack(side=tk.LEFT, padx=(2, 0))

    def _build_engines(self, parent: ttk.Frame) -> None:
        frame = ttk.Frame(parent)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        columns = ("reclaim", "kind", "status", "path")
        self.engines = ttk.Treeview(frame, columns=columns, show="tree headings", height=5)
        headings = {
            "#0": ("Engine", 150),
            "reclaim": ("Reclaimable", 100),
            "kind": ("Install", 80),
            "status": ("Status", 260),
            "path": ("Location", 460),
        }
        for key, (label, width) in headings.items():
            self.engines.heading(
                key, text=label,
                command=lambda k=key: self._sort(self.engines, k, self.engine_reports),
            )
            self.engines.column(
                key, width=width, anchor=(tk.E if key == "reclaim" else tk.W),
                stretch=(key == "path"),
            )

        self.engines.tag_configure("eligible", foreground="#b3261e")
        self.engines.tag_configure("blocked", foreground="#8a8a8a")
        self.engines.tag_configure("placeholder", foreground="#8a8a8a", font=("", 10, "italic"))
        self.engines.bind("<Double-1>", lambda _e: self.launch_engine())
        self.engines.bind(
            "<<TreeviewSelect>>",
            lambda _e: (self._clear_selection(self.tree), self._refresh_summary()),
        )

        vsb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.engines.yview)
        self.engines.configure(yscrollcommand=vsb.set)
        self.engines.grid(row=0, column=0, sticky=tk.NSEW)
        vsb.grid(row=0, column=1, sticky=tk.NS)

        buttons = ttk.Frame(frame)
        buttons.grid(row=1, column=0, columnspan=2, sticky=tk.EW, pady=(6, 0))
        ttk.Button(buttons, text="Launch Engine", command=self.launch_engine).pack(
            side=tk.LEFT
        )

        # Split in two: reclaiming Intermediate never affects whether the
        # editor launches (it's the compile cache). Reclaiming Binaries does
        # -- the editor will not start until the engine is rebuilt. See the
        # class docstring / policy.ENGINE_TARGETS for the full reasoning.
        checks = ttk.Frame(frame)
        checks.grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))
        ttk.Checkbutton(
            checks,
            text="Include Intermediate on source-built engines "
                 "(tens of GB; editor still opens)",
            variable=self.engine_intermediate,
            command=self.rescan,
        ).pack(side=tk.TOP, anchor=tk.W)
        ttk.Checkbutton(
            checks,
            text="Include Binaries on source-built engines "
                 "(editor will NOT launch until the engine is rebuilt)",
            variable=self.engine_binaries,
            command=self.rescan,
        ).pack(side=tk.TOP, anchor=tk.W)

        legend = ttk.Frame(frame)
        legend.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))
        ttk.Label(legend, text="●", foreground="#b3261e").pack(side=tk.LEFT)
        ttk.Label(legend, text="candidate to clean").pack(side=tk.LEFT, padx=(2, 12))
        ttk.Label(legend, text="●", foreground="#8a8a8a").pack(side=tk.LEFT)
        ttk.Label(
            legend, text="not eligible right now — see the Status column for why",
            foreground="#8a8a8a",
        ).pack(side=tk.LEFT, padx=(2, 0))

    # ---------------------------------------------------------------- scanning

    def _clear_selection(self, tree: ttk.Treeview) -> None:
        if tree.selection():
            tree.selection_remove(*tree.selection())

    def rescan(self) -> None:
        if self.scanning:
            return
        self.scanning = True
        # Delete by tracked key, not tree.get_children() -- "Hide fully
        # cleaned" detaches rows rather than removing them, and get_children()
        # only returns attached (visible) items. Deleting only those would
        # leave detached rows behind with their old iids, which then collide
        # with the next scan's insert() for the same project.
        for key in list(self.reports):
            if self.tree.exists(key):
                self.tree.delete(key)
        for key in list(self.engine_reports):
            if self.engines.exists(key):
                self.engines.delete(key)
        self.reports.clear()
        self.engine_reports.clear()
        self.status.set("Searching for Unreal projects and engine installs...")
        self.summary.set("")
        self.scan_progress.pack(side=tk.TOP, fill=tk.X, pady=(4, 0), before=self.action_row)
        self.scan_progress.start(12)
        self._show_placeholder_row(self.tree, "__searching_projects__", "Searching...")
        self._show_placeholder_row(self.engines, "__searching_engines__", "Searching...")
        engine_keys = frozenset(
            t.key for t in policy_mod.ENGINE_TARGETS if t.default_on
        ) | ({"engine_intermediate"} if self.engine_intermediate.get() else set()) \
          | ({"engine_binaries"} if self.engine_binaries.get() else set())
        base_policy = policy_mod.DEFAULT_POLICY.with_overrides(
            {"targets": [key for key, var in self.target_vars.items() if var.get()]}
        )
        threading.Thread(
            target=self._scan_worker, args=(engine_keys, base_policy), daemon=True
        ).start()

    def _scan_worker(
        self, engine_keys: frozenset[str], base_policy: policy_mod.Policy
    ) -> None:
        """Runs off the main thread; every result goes back through the queue."""
        try:
            engines = find_engine_installs()
            for engine in engines:
                self.results.put(("engine", scan_engine(engine, engine_keys)))
            projects = find_projects(engine_installs=engines)
            self.results.put(("count", len(projects)))
            # Sizing each project is an os.walk over a directory tree that
            # can hold tens of thousands of build-cache files -- sizing them
            # one at a time here used to mean the CLI (which already
            # parallelizes this exact loop) finished in a fraction of the
            # GUI's time on the same machine. as_completed rather than
            # map(): rows should appear as each project actually finishes,
            # not held back for the slowest one in submission order.
            with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
                futures = [
                    # A project's own .ueclean.json still layers over
                    # base_policy and wins -- base_policy only supplies what
                    # the file doesn't say.
                    pool.submit(scan_project, project, base_policy)
                    for project in projects
                ]
                for future in as_completed(futures):
                    self.results.put(("project", future.result()))
        except Exception as exc:  # surfaced in the status bar, never silent
            self.results.put(("error", str(exc)))
        finally:
            self.results.put(("done", None))

    def _drain(self) -> None:
        """Pump worker results into the widgets on the main thread."""
        try:
            while True:
                kind, payload = self.results.get_nowait()
                if kind == "engine":
                    self._add_engine(payload)
                elif kind == "count":
                    self.status.set(f"Measuring {payload} projects...")
                elif kind == "project":
                    self._add_project(payload)
                elif kind == "error":
                    self.status.set(f"Error: {payload}")
                elif kind == "done":
                    self.scanning = False
                    self.scan_progress.stop()
                    self.scan_progress.pack_forget()
                    self._clear_placeholder_row(self.tree, "__searching_projects__", "No Unreal projects found on this machine.")
                    self._clear_placeholder_row(self.engines, "__searching_engines__", "No engine installs found.")
                    self._refresh_summary()
                    self._autofit_sash()
                elif kind == "clean_progress":
                    self._on_clean_progress(*payload)
                elif kind == "clean_done":
                    self._on_clean_done(*payload)
                elif kind == "community_stat":
                    self._update_banner_text(payload)
                elif kind == "update_available":
                    self._on_update_available(payload)
                elif kind == "everything_notice":
                    self._show_everything_notice()
        except queue.Empty:
            pass
        self.root.after(80, self._drain)

    def _show_placeholder_row(self, tree: ttk.Treeview, iid: str, text: str) -> None:
        # Re-running this resets the text even if the row is already there --
        # a second Rescan must not leave a stale "No projects found" from the
        # previous run sitting under a progress bar that says it's searching.
        if tree.exists(iid):
            tree.item(iid, text=text)
        else:
            tree.insert("", tk.END, iid=iid, text=text, tags=("placeholder",))

    def _clear_placeholder_row(self, tree: ttk.Treeview, iid: str, empty_text: str) -> None:
        """Drop the "Searching..." row once real data (or none) is known.

        A scan that finds nothing looks identical to one still in progress if
        this were left blank instead -- swap in an explicit empty-state
        message rather than just deleting it.
        """
        if not tree.exists(iid):
            return
        if any(c != iid for c in tree.get_children()):
            tree.delete(iid)
        else:
            tree.item(iid, text=empty_text)

    def _add_engine(self, report: EngineReport) -> None:
        if self.engines.exists("__searching_engines__"):
            self.engines.delete("__searching_engines__")
        key = str(report.engine.root)
        self.engine_reports[key] = report
        self.engines.insert(
            "", tk.END, iid=key, text=report.engine.label,
            values=self._engine_row(report), tags=(self._engine_tag(report),),
        )
        self._refresh_summary()

    def _engine_row(self, report: EngineReport) -> tuple:
        return (
            human(report.reclaimable_bytes),
            report.engine.kind,
            self._engine_status_text(report),
            str(report.engine.root),
        )

    def _engine_status_text(self, report: EngineReport) -> str:
        if report.skipped:
            return report.skipped[0][1]
        if report.reclaimable_bytes == 0:
            return "already clean"
        return "candidate to clean"

    def _engine_tag(self, report: EngineReport) -> str:
        return "eligible" if report.reclaimable_bytes > 0 else "blocked"

    def _add_project(self, report: ProjectReport) -> None:
        if self.tree.exists("__searching_projects__"):
            self.tree.delete("__searching_projects__")
        # Keyed by the .uproject, not the folder: a single directory can hold
        # more than one project, and keying by folder collides on those.
        key = str(report.project.uproject)
        self.reports[key] = report
        self.tree.insert(
            "", tk.END, iid=key, text=report.project.name,
            values=self._row(report), tags=(self._tag(report),),
        )
        if self.hide_clean.get() and report.reclaimable_bytes == 0:
            self.tree.detach(key)
        self._refresh_summary()

    def _apply_project_filter(self) -> None:
        """Detach (not delete) fully-cleaned rows so their data survives the toggle."""
        hide = self.hide_clean.get()
        visible = set(self.tree.get_children())
        for key, report in self.reports.items():
            is_clean = report.reclaimable_bytes == 0
            if hide and is_clean and key in visible:
                self.tree.detach(key)
            elif not (hide and is_clean) and key not in visible:
                # Reattach at the end; a header click re-sorts immediately after.
                self.tree.move(key, "", "end")

    def _row(self, report: ProjectReport) -> tuple:
        age = report.age_days
        return (
            human(report.reclaimable_bytes),
            f"{age:,.0f}d" if age is not None else "unknown",
            "C++" if report.project.is_cpp else "Blueprint",
            report.project.engine_association,
            self._status_text(report),
            str(report.project.root),
        )

    def _status_text(self, report: ProjectReport) -> str:
        if report.error:
            return report.error
        if not report.policy.enabled:
            return "never clean (.ueclean.json)"
        if report.skipped:
            return f"{report.skipped[0][1]}"
        if report.reclaimable_bytes == 0:
            return "already clean"
        if not report.age_eligible:
            # Informational, not a block -- explicitly selecting this row and
            # clicking Clean Selected still works. Silently dropping an
            # explicit selection here was the actual complaint this replaced:
            # a user picks a row, nothing happens, no explanation why.
            return f"candidate to clean (used within {report.policy.min_age_days}d — see note)"
        return "candidate to clean"

    def _is_actionable(self, report: ProjectReport) -> bool:
        """Would resolve_targets() give this project anything to delete at
        all -- age is deliberately NOT part of this. Recency is surfaced as
        a caution color/status, not a block on an explicit selection; the
        deeper per-target grace periods that ARE real hard blocks (autosaves
        held back 90 days as possibly-unrecoverable crash work) live inside
        resolve_targets() itself and are untouched by this."""
        return report.policy.enabled and report.reclaimable_bytes > 0 and not report.error

    def _tag(self, report: ProjectReport) -> str:
        if not self._is_actionable(report):
            return "blocked"
        return "eligible" if report.age_eligible else "caution"

    def _refresh_summary(self) -> None:
        proj_total = total_reclaimable(self.reports.values())
        eng_total = total_reclaimable(self.engine_reports.values())
        selected_bytes = total_reclaimable(self._eligible_selection())

        self.summary.set(
            f"{human(selected_bytes)} selected to reclaim  ·  "
            f"{human(proj_total + eng_total)} reclaimable found  ·  "
            f"{human(free_bytes(Path.home()))} free"
        )
        if not self.scanning:
            self.status.set(
                f"{len(self.reports)} projects, {len(self.engine_reports)} engines."
            )

    def _sort(self, tree: ttk.Treeview, column: str, reports: dict) -> None:
        def key(iid: str):
            report = reports[iid]
            if column == "reclaim":
                return -report.reclaimable_bytes
            if column == "age" and hasattr(report, "age_days"):
                return -(report.age_days or 0)
            if column == "#0":
                return tree.item(iid, "text").lower()
            index = tree["columns"].index(column)
            return str(tree.item(iid, "values")[index]).lower()

        for position, iid in enumerate(sorted(tree.get_children(), key=key)):
            tree.move(iid, "", position)

    # ---------------------------------------------------------------- actions

    def _selected_projects(self) -> list[ProjectReport]:
        return [self.reports[iid] for iid in self.tree.selection() if iid in self.reports]

    def _selected_engines(self) -> list[EngineReport]:
        return [
            self.engine_reports[iid]
            for iid in self.engines.selection()
            if iid in self.engine_reports
        ]

    def _eligible_selection(self) -> list[ProjectReport | EngineReport]:
        """Exactly what 'Clean Selected' would act on right now.

        Single source of truth for both the live summary figure and the
        actual clean action, so the number on screen can never drift from
        what clicking the button actually reclaims.
        """
        projects = [r for r in self._selected_projects() if self._tag(r) in ("eligible", "caution")]
        engines = [r for r in self._selected_engines() if self._engine_tag(r) == "eligible"]
        return [*projects, *engines]

    def select_all_projects(self) -> None:
        self.tree.selection_set(self.tree.get_children())

    def select_no_projects(self) -> None:
        self.tree.selection_remove(*self.tree.selection())

    def launch_project(self) -> None:
        for report in self._selected_projects()[:1]:
            path = report.project.uproject
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            elif sys.platform.startswith("win"):
                # startfile avoids the shell entirely, so a path containing '&'
                # or a space cannot be reinterpreted as a command.
                os.startfile(str(path))  # noqa: S606
            else:
                subprocess.Popen(["xdg-open", str(path)])
            self.status.set(f"Launched {path.name}")

    def reveal_project(self) -> None:
        for report in self._selected_projects()[:1]:
            path = report.project.uproject
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(path)])
            elif sys.platform.startswith("win"):
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path.parent)])

    def _engine_editor_executable(self, engine_root: Path) -> Path | None:
        """The editor binary this engine install would launch, if it has one."""
        if sys.platform == "darwin":
            candidate = engine_root / "Engine/Binaries/Mac/UnrealEditor.app"
        elif sys.platform.startswith("win"):
            candidate = engine_root / "Engine/Binaries/Win64/UnrealEditor.exe"
        else:
            candidate = engine_root / "Engine/Binaries/Linux/UnrealEditor"
        return candidate if candidate.exists() else None

    def launch_engine(self) -> None:
        """Launch the editor with no project -- the engine's own project browser."""
        for report in self._selected_engines()[:1]:
            executable = self._engine_editor_executable(report.engine.root)
            if executable is None:
                messagebox.showerror(
                    "Can't launch",
                    f"No editor executable found under {report.engine.root}.\n\n"
                    "If this engine's Binaries were reclaimed, it needs a rebuild "
                    "before it can launch.",
                )
                return
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(executable)])
            elif sys.platform.startswith("win"):
                os.startfile(str(executable))  # noqa: S606
            else:
                subprocess.Popen([str(executable)])
            self.status.set(f"Launched {report.engine.label}")

    def toggle_opt_out(self) -> None:
        """Write (or clear) `enabled: false` in the project's .ueclean.json.

        The config sits next to the .uproject, so projects sharing a directory
        share one policy -- toggling either toggles both.
        """
        try:
            for report in self._selected_projects():
                policy_mod.set_enabled(report.project.root, not report.policy.enabled)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could not change cleanup policy", str(exc))
        self.rescan()

    def _refresh_targets_summary(self) -> None:
        n = sum(1 for v in self.target_vars.values() if v.get())
        self.targets_summary.set(f"Clean targets ({n}/{len(self.target_vars)})…")

    def open_target_config(self) -> None:
        """Pick which reclaimable folders (Intermediate, Saved/Cooked, DDC, ...)
        are in scope for this session's cleanup.

        This is the GUI equivalent of a project's `.ueclean.json` `targets`
        list -- a project file still wins over this if one exists; this only
        sets what applies when a project has no file of its own.
        """
        dialog = tk.Toplevel(self.root)
        dialog.title("Cleanup targets")
        dialog.transient(self.root)
        dialog.resizable(False, True)

        ttk.Label(
            dialog,
            text="Which reclaimable folders should be in scope for projects "
                 "that don't have their own .ueclean.json:",
            wraplength=460, justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=14, pady=(14, 8))

        body = ttk.Frame(dialog)
        body.pack(fill=tk.BOTH, expand=True, padx=14)
        for target in policy_mod.TARGETS:
            row = ttk.Frame(body)
            row.pack(fill=tk.X, pady=2)
            ttk.Checkbutton(
                row, text=target.key, variable=self.target_vars[target.key]
            ).pack(side=tk.LEFT)
            ttk.Label(
                row, text=f"{target.description}  ·  costs: {target.rebuild_cost}",
                foreground="#666666",
            ).pack(side=tk.LEFT, padx=(8, 0))

        buttons = ttk.Frame(dialog)
        buttons.pack(fill=tk.X, padx=14, pady=12)
        ttk.Button(
            buttons, text="Defaults",
            command=lambda: [
                self.target_vars[t.key].set(t.default_on) for t in policy_mod.TARGETS
            ],
        ).pack(side=tk.LEFT)
        ttk.Button(
            buttons, text="Apply", command=lambda: self._apply_target_config(dialog)
        ).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

    def _apply_target_config(self, dialog: tk.Toplevel) -> None:
        self._refresh_targets_summary()
        dialog.destroy()
        self.rescan()

    @staticmethod
    def _format_global_stat(total_bytes: int, total_reports: int) -> str:
        gb = total_bytes / 1024**3
        return f"{gb:,.3f} GB saved globally from {total_reports:,} reported projects!"

    def _update_banner_text(self, global_stats: dict | None = None) -> None:
        """Local (this machine, always known instantly, no network) and
        global (everyone, cached-then-fetched) are deliberately worded and
        shown as two distinct clauses -- easy to conflate otherwise, and
        they're very different numbers answering different questions."""
        parts = []
        local_total = stats_mod.load_total_reclaimed()
        if local_total > 0:
            parts.append(f"{human(local_total)} reclaimed on this machine")
        stats = global_stats if global_stats is not None else stats_mod.load_cached_public_stats()
        if stats and stats["total_bytes"] > 0:
            parts.append(self._format_global_stat(stats["total_bytes"], stats["total_reports"]))
        self.community_banner.set("   ·   ".join(parts))

    def _refresh_community_banner(self) -> None:
        """Checked once per launch: shows the local total plus whatever
        global total is cached immediately (both instant, no network),
        then refreshes the global figure from the live public tally in the
        background. A machine with no internet right now still shows
        whatever global number was last successfully fetched -- never a
        blank or an error, just possibly a little stale."""
        self._update_banner_text()
        threading.Thread(target=self._fetch_community_stat_worker, daemon=True).start()

    def _fetch_community_stat_worker(self) -> None:
        result = share_mod.fetch_public_totals()
        if result is not None:
            stats_mod.save_cached_public_stats(result["total_bytes"], result["total_reports"])
            self.results.put(("community_stat", result))
        # None means offline/unreachable -- leave whatever's already shown
        # (cached value, or nothing) rather than clearing it or erroring.

    def _check_for_update(self) -> None:
        """Checked once per launch, same fail-silent-offline discipline as
        _refresh_community_banner: a machine with no internet, or one
        that's already current, just never shows the label -- no error, no
        interruption."""
        threading.Thread(target=self._check_for_update_worker, daemon=True).start()

    def _check_for_update_worker(self) -> None:
        release = share_mod.fetch_latest_release()
        if release is not None and share_mod.is_newer_version(release["version"], __version__):
            self.results.put(("update_available", release))
        # None, or not actually newer: leave the label blank -- nothing to say.

    def _on_update_available(self, release: dict) -> None:
        self.update_info = release
        self.update_available_text.set(f"Update available: v{release['version']} →")

    def _check_everything_index(self) -> None:
        """Windows-only: without Everything's CLI (es.exe) on PATH, discovery
        falls back to a filesystem walk that can take minutes instead of
        under a second. The CLI has warned about this since it existed
        (cli.py); the GUI never did, and multiple real users have hit this
        exact wall with no idea why the app was slow. Checked once per
        launch, same fail-silent discipline as the other launch-time
        checks -- and skipped entirely once dismissed for good."""
        if os.name != "nt" or settings_mod.load_settings().hide_everything_notice:
            return
        threading.Thread(target=self._check_everything_index_worker, daemon=True).start()

    def _check_everything_index_worker(self) -> None:
        if not index_available():
            self.results.put(("everything_notice", None))
        # Index is available: nothing to say, no message queued.

    def _show_everything_notice(self) -> None:
        if self.everything_notice_frame is not None:
            return  # already showing -- _drain can only reach here once anyway
        frame = ttk.Frame(self.outer, padding=8, relief=tk.GROOVE, borderwidth=1)
        ttk.Label(
            frame,
            text=(
                "No fast file index found -- Custodian is using a slower filesystem "
                "walk instead of Everything's index. This needs Everything's "
                "command-line tool (es.exe) on PATH, not just the Everything app -- "
                "having Everything installed/running isn't enough by itself. "
                "Installing es.exe makes discovery near-instant."
            ),
            wraplength=640, justify=tk.LEFT, foreground="#f0883e",
        ).pack(side=tk.TOP, anchor=tk.W)

        row = ttk.Frame(frame)
        row.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        link = ttk.Label(
            row, text="Get Everything's CLI (es.exe) →", foreground="#58a6ff",
            font=("", 9, "underline"), cursor="hand2",
        )
        link.pack(side=tk.LEFT)
        link.bind("<Button-1>", lambda _e: webbrowser.open(EVERYTHING_DOWNLOAD_URL))
        ttk.Checkbutton(
            row, text="Don't show this again", variable=self.hide_everything_notice_var,
        ).pack(side=tk.LEFT, padx=(16, 0))
        ttk.Button(row, text="Dismiss", command=self._dismiss_everything_notice).pack(side=tk.RIGHT)

        # before= keeps it above the community banner regardless of which
        # finished loading first -- this is the more actionable of the two,
        # it belongs on top.
        frame.pack(side=tk.TOP, fill=tk.X, pady=(0, 6), before=self.community_banner_label)
        self.everything_notice_frame = frame

    def _dismiss_everything_notice(self) -> None:
        if self.hide_everything_notice_var.get():
            settings_mod.save_settings(
                settings_mod.load_settings().with_everything_notice_hidden()
            )
        if self.everything_notice_frame is not None:
            self.everything_notice_frame.destroy()
            self.everything_notice_frame = None

    def _refresh_roots_summary(self) -> None:
        current = settings_mod.load_settings()
        if current.scan_all_drives:
            self.roots_summary.set("Search Settings (all drives)…")
        else:
            n = len(current.included_roots)
            noun = "folder" if n == 1 else "folders"
            self.roots_summary.set(f"Search Settings ({n} {noun})…")

    def open_search_settings(self) -> None:
        """Choose whether discovery searches every drive or only specific
        folders/drives you pick.

        Off by default -- most people want everything found. This exists
        for the machine where "everywhere" is actively wrong: a slow or
        unreliable network/backup drive that happens to be mounted, or
        simply wanting only the drive(s) Unreal projects actually live on
        considered. Persisted to settings.json; CUSTODIAN_PROJECT_SCAN_ROOT
        / CUSTODIAN_ENGINE_SCAN_ROOT env vars still override this when set.
        """
        current = settings_mod.load_settings()
        dialog = tk.Toplevel(self.root)
        dialog.title("Search Settings")
        dialog.transient(self.root)
        dialog.resizable(False, True)

        ttk.Label(
            dialog, text="Which drives and folders should be searched for "
            "Unreal projects and engine installs:",
            wraplength=440, justify=tk.LEFT,
        ).pack(anchor=tk.W, padx=14, pady=(14, 8))

        scan_all = tk.BooleanVar(value=current.scan_all_drives)
        ttk.Radiobutton(
            dialog, text="Search all drives (default)", variable=scan_all, value=True,
        ).pack(anchor=tk.W, padx=14)
        ttk.Radiobutton(
            dialog, text="Only search these folders/drives:", variable=scan_all, value=False,
        ).pack(anchor=tk.W, padx=14, pady=(2, 4))

        list_frame = ttk.Frame(dialog)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=14)
        listbox = tk.Listbox(list_frame, height=6, exportselection=False)
        for root in current.included_roots:
            listbox.insert(tk.END, root)
        vsb = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=listbox.yview)
        listbox.configure(yscrollcommand=vsb.set)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.LEFT, fill=tk.Y)

        def add_folder() -> None:
            chosen = filedialog.askdirectory(parent=dialog, title="Add a folder or drive")
            if chosen:
                listbox.insert(tk.END, chosen)
                scan_all.set(False)

        def remove_selected() -> None:
            for index in reversed(listbox.curselection()):
                listbox.delete(index)

        list_buttons = ttk.Frame(dialog)
        list_buttons.pack(fill=tk.X, padx=14, pady=(6, 0))
        ttk.Button(list_buttons, text="Add Folder...", command=add_folder).pack(side=tk.LEFT)
        ttk.Button(list_buttons, text="Remove Selected", command=remove_selected).pack(
            side=tk.LEFT, padx=(8, 0)
        )

        def save() -> None:
            if scan_all.get():
                settings_mod.save_settings(current.with_all_drives())
            else:
                roots = list(listbox.get(0, tk.END))
                if not roots:
                    messagebox.showinfo(
                        "Nothing to search",
                        "Add at least one folder, or choose “Search all drives”.",
                    )
                    return
                settings_mod.save_settings(current.with_included_roots(roots))
            self._refresh_roots_summary()
            dialog.destroy()
            self.rescan()

        buttons = ttk.Frame(dialog)
        buttons.pack(fill=tk.X, padx=14, pady=12)
        ttk.Button(buttons, text="Save", command=save).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

    def _warn_permanent(self) -> None:
        if not self.permanent.get():
            return
        keep = messagebox.askokcancel(
            "Delete permanently?",
            "Reclaimed folders will be deleted outright, with no way to undo.\n\n"
            "Trash is the default because a wrong policy then costs you a "
            "drag-and-drop. The tradeoff is that trashing frees no disk space "
            "on the same volume until you empty the bin.",
            icon=messagebox.WARNING,
        )
        if not keep:
            self.permanent.set(False)

    def clean_selected(self) -> None:
        if self.cleaning:
            return
        chosen = self._eligible_selection()
        if not chosen:
            messagebox.showinfo(
                "Nothing to clean",
                "Select one or more rows marked “candidate to clean”, "
                "in either the project list or the engine list.",
            )
            return

        total = total_reclaimable(chosen)
        where = "deleted permanently" if self.permanent.get() else "moved to the Trash"
        names = [(_display_name(r), r) for r in chosen]
        lines = "\n".join(f"  {name} — {human(r.reclaimable_bytes)}" for name, r in names[:12])
        if len(names) > 12:
            lines += f"\n  ... and {len(names) - 12} more"
        recent = [
            r for r in chosen
            if isinstance(r, ProjectReport) and not r.age_eligible
        ]
        caution = ""
        if recent:
            plural = "project was" if len(recent) == 1 else "of these projects were"
            caution = (
                f"\n\n{len(recent)} {plural} used within the last "
                f"{recent[0].policy.min_age_days} days -- reclaiming its cache now "
                "means a slower rebuild/DDC re-derive next time you open it."
            )
        if not messagebox.askokcancel(
            "Clean these?",
            f"{human(total)} will be {where}:\n\n{lines}\n\n"
            "Authored content, Config, save games, and a launcher-installed "
            f"engine's own binaries are never touched.{caution}",
            icon=messagebox.WARNING,
        ):
            return

        self._start_clean(chosen, total)

    def _start_clean(self, chosen: list, total_bytes: int) -> None:
        """Runs the actual reclaim off the main thread.

        A real cleanup takes one to five minutes -- doing this synchronously
        on the Tk main thread (the original implementation) freezes the whole
        window for that entire time with no way to tell "still working" from
        "hung". Same fix, same reason, as the scan getting a worker thread
        earlier: mirrors that exact architecture (worker -> queue -> `after`
        poll on the main thread) rather than inventing a second pattern.
        """
        self.cleaning = True
        self.cancel_requested = threading.Event()
        self.clean_button.configure(state=tk.DISABLED)

        self.progress_dialog = tk.Toplevel(self.root)
        self.progress_dialog.title("Cleaning")
        self.progress_dialog.transient(self.root)
        self.progress_dialog.protocol("WM_DELETE_WINDOW", lambda: None)  # no accidental close
        self.progress_dialog.resizable(False, False)

        ttk.Label(self.progress_dialog, text="Reclaiming disk space...", font=("", 11, "bold")).pack(
            padx=20, pady=(16, 6), anchor=tk.W
        )
        self.progress_label = tk.StringVar(value="Starting...")
        ttk.Label(self.progress_dialog, textvariable=self.progress_label).pack(
            padx=20, anchor=tk.W
        )
        self.progress_bar = ttk.Progressbar(
            self.progress_dialog, orient=tk.HORIZONTAL, length=380,
            mode="determinate", maximum=max(total_bytes, 1),
        )
        self.progress_bar.pack(padx=20, pady=(8, 4))
        self.progress_bytes_label = tk.StringVar(value=f"0 / {human(total_bytes)}")
        ttk.Label(self.progress_dialog, textvariable=self.progress_bytes_label).pack(
            padx=20, anchor=tk.E, pady=(0, 10)
        )
        ttk.Button(
            self.progress_dialog, text="Cancel remaining",
            command=self.cancel_requested.set,
        ).pack(pady=(0, 16))

        self.progress_dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - self.progress_dialog.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - self.progress_dialog.winfo_height()) // 2
        self.progress_dialog.geometry(f"+{x}+{y}")
        self.progress_dialog.grab_set()  # modal: block interaction with the tables mid-delete

        permanent = self.permanent.get()
        threading.Thread(
            target=self._clean_worker, args=(chosen, permanent), daemon=True
        ).start()

    def _clean_worker(self, chosen: list, permanent: bool) -> None:
        """Runs off the main thread; progress and the final result go through
        the same results queue the scan worker already uses."""
        try:
            log = runlog.RunLog()
        except OSError as exc:
            self.results.put(("clean_done", (0, [f"Could not create run log: {exc}"], [], None, [])))
            return
        reclaimed, failures, skipped = 0, [], []
        # (tree_attr, iid) for every row actually attempted (not skipped) --
        # the row-destruction flourish plays on exactly these before the
        # post-clean rescan wipes and repopulates the tables. Deliberately
        # not gated on "fully succeeded" -- a partial failure still visibly
        # changed that row, so it still gets the flourish; the completion
        # dialog is where the precise failure detail lives.
        attempted: list[tuple[str, str]] = []
        completed: set[Path] = set()
        try:
            for report in chosen:
                if self.cancel_requested.is_set():
                    log.write(f"CANCELLED before {_display_name(report)}")
                    break

                is_project = isinstance(report, ProjectReport)
                guard_root = report.project.root if is_project else report.engine.root
                label = _display_name(report)
                descriptor = report.project.uproject if is_project else None
                if safedelete.editor_is_running(guard_root, project_file=descriptor):
                    skipped.append(label)
                    log.write(f"SKIP {label}: editor activity or lock could not be ruled out")
                    continue

                key = str(report.project.uproject) if is_project else str(report.engine.root)
                attempted.append(("tree" if is_project else "engines", key))

                for size in report.sizes:
                    if size.path in completed:
                        continue
                    if self.cancel_requested.is_set():
                        break
                    self.results.put(("clean_progress", (label, size.path.name, size.bytes)))
                    try:
                        safedelete.reclaim_target(
                            report, size, dry_run=False, permanent=permanent,
                        )
                        completed.add(size.path)
                        reclaimed += size.bytes
                        log.write(f"  OK    {label}: {size.path} ({human(size.bytes)})")
                    except OSError as exc:
                        failures.append(f"{size.path}: {exc}")
                        log.write(f"  FAILED {label}: {size.path}: {exc}")
        finally:
            log.write(f"\nReclaimed {human(reclaimed)}. {len(failures)} failure(s).")
            try:
                log_path = log.close()
            except OSError as exc:
                log_path = None
                failures.append(f"Could not write run log: {exc}")
            self.results.put(("clean_done", (reclaimed, failures, skipped, log_path, attempted)))

    def _on_clean_progress(self, label: str, item_name: str, item_bytes: int) -> None:
        self.progress_label.set(f"{label} — {item_name}")
        new_value = self.progress_bar["value"] + item_bytes
        self.progress_bar["value"] = new_value
        self.progress_bytes_label.set(f"{human(int(new_value))} / {human(int(self.progress_bar['maximum']))}")

    def _on_clean_done(
        self, reclaimed: int, failures: list, skipped: list, log_path, attempted: list
    ) -> None:
        self.cleaning = False
        self.progress_dialog.grab_release()
        self.progress_dialog.destroy()
        self.clean_button.configure(state=tk.NORMAL)

        try:
            lifetime_total = stats_mod.record_reclaimed(reclaimed)
            self._update_banner_text()
        except (OSError, ValueError, OverflowError) as exc:
            lifetime_total = 0
            failures.append(f"Could not update the lifetime total: {exc}")

        # Destruction flourish plays on the visible table first -- behind a
        # modal completion dialog it would just be invisible until closed --
        # then the completion dialog (with its own confetti), then the
        # actual rescan that really removes/repopulates the rows.
        def after_destruction() -> None:
            self._show_done_dialog(
                reclaimed, lifetime_total, failures, skipped, log_path, len(attempted)
            )
            self.rescan()

        self._animate_destruction_then(attempted, after_destruction)

    _DESTRUCTION_FRAMES = (
        ("#ffffff", "💥 Poof!"),
        ("#ffb366", "💥 Poof!"),
        ("#8a8a8a", "✨ cleaned"),
    )
    _DESTRUCTION_FRAME_MS = 140

    def _animate_destruction_then(self, attempted: list[tuple[str, str]], on_done) -> None:
        """A quick, fun flash-and-fade on the rows just cleaned, before
        rescan() wipes and repopulates the tables -- so "gone" reads as a
        small zap rather than the rows just silently vanishing on the next
        scan. Falls straight through to on_done() if there's nothing to
        animate (everything was skipped, or the rows are already gone).
        """
        trees = {"tree": self.tree, "engines": self.engines}
        live = [(trees[name], iid) for name, iid in attempted if trees[name].exists(iid)]
        if not live:
            on_done()
            return

        def step(frame_index: int) -> None:
            if frame_index >= len(self._DESTRUCTION_FRAMES):
                on_done()
                return
            color, text = self._DESTRUCTION_FRAMES[frame_index]
            tag = f"_destroy_{frame_index}"
            for tree, iid in live:
                if not tree.exists(iid):
                    continue
                tree.tag_configure(tag, foreground=color)
                tree.set(iid, "status", text)
                tree.item(iid, tags=(tag,))
            self.root.after(self._DESTRUCTION_FRAME_MS, lambda: step(frame_index + 1))

        step(0)

    def _show_done_dialog(
        self, reclaimed: int, lifetime_total: int, failures: list, skipped: list, log_path,
        project_count: int = 1,
    ) -> None:
        """Replaces the old plain messagebox: same failure/skip/log detail,
        plus a confetti flourish and a way to share the number -- on social,
        or anonymously into the public "reclaimed since launch" tally.

        A real completion dialog (Toplevel), not messagebox.showinfo, because
        messagebox can't hold a Canvas or extra buttons.
        """
        dialog = tk.Toplevel(self.root)
        dialog.title("Done")
        dialog.transient(self.root)
        dialog.resizable(False, False)

        celebrate = reclaimed > 0 and not failures
        if celebrate:
            canvas = tk.Canvas(dialog, width=440, height=90, highlightthickness=0)
            canvas.pack(fill=tk.X)
            burst = _ConfettiBurst(canvas, 440, 90)

            def animate() -> None:
                if not dialog.winfo_exists():
                    return
                if burst.step(_CONFETTI_FRAME_MS / 1000):
                    dialog.after(_CONFETTI_FRAME_MS, animate)
                else:
                    canvas.delete("all")

            dialog.after(_CONFETTI_FRAME_MS, animate)

        ttk.Label(
            dialog, text=f"Reclaimed {human(reclaimed)}.", font=("", 14, "bold")
        ).pack(padx=20, pady=(14 if celebrate else 20, 2), anchor=tk.W)
        if lifetime_total > reclaimed:
            ttk.Label(
                dialog, text=f"{human(lifetime_total)} reclaimed on this machine, lifetime.",
                foreground="#666666",
            ).pack(padx=20, anchor=tk.W)

        detail = ""
        if skipped:
            detail += "Skipped (editor activity or lock): " + ", ".join(skipped)
        if failures:
            if detail:
                detail += "\n\n"
            detail += f"Failed (first 8 of {len(failures)}):\n" + "\n".join(failures[:8])
        if detail:
            ttk.Label(dialog, text=detail, wraplength=400, justify=tk.LEFT).pack(
                padx=20, pady=(8, 0), anchor=tk.W
            )
        if log_path is not None:
            ttk.Label(dialog, text=f"Full log: {log_path}", foreground="#8a8a8a").pack(
                padx=20, pady=(8, 0), anchor=tk.W
            )

        if reclaimed > 0:
            ttk.Separator(dialog, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=20, pady=(14, 10))
            ttk.Label(dialog, text="Share the space you saved?", font=("", 10, "bold")).pack(
                padx=20, anchor=tk.W
            )
            share_row = ttk.Frame(dialog)
            share_row.pack(padx=20, pady=(6, 4), anchor=tk.W)
            amount = human(reclaimed)
            ttk.Button(
                share_row, text="Share on 𝕏",
                command=lambda: webbrowser.open(share_mod.twitter_share_url(amount)),
            ).pack(side=tk.LEFT)
            ttk.Button(
                share_row, text="Share on LinkedIn",
                command=lambda: webbrowser.open(share_mod.linkedin_share_url()),
            ).pack(side=tk.LEFT, padx=(8, 0))

            report_status = tk.StringVar(value="")
            report_row = ttk.Frame(dialog)
            report_row.pack(padx=20, pady=(2, 4), anchor=tk.W)
            report_button = ttk.Button(
                report_row, text="Also count this in our public tally (anonymous)",
            )
            report_button.pack(side=tk.LEFT)
            ttk.Label(report_row, textvariable=report_status, foreground="#3fb950").pack(
                side=tk.LEFT, padx=(8, 0)
            )

            def do_report() -> None:
                report_button.configure(state=tk.DISABLED)
                report_status.set("Sending…")

                def worker() -> None:
                    ok = share_mod.report_anonymously(reclaimed, project_count)
                    dialog.after(0, lambda: on_reported(ok))

                def on_reported(ok: bool) -> None:
                    if not dialog.winfo_exists():
                        return
                    report_status.set("Thanks!" if ok else "Couldn't reach it -- no worries.")

                threading.Thread(target=worker, daemon=True).start()

            report_button.configure(command=do_report)
            ttk.Label(
                dialog, text="Just the number, nothing that identifies you or your projects.",
                foreground="#8a8a8a", font=("", 9),
            ).pack(padx=20, pady=(0, 4), anchor=tk.W)

        ttk.Button(dialog, text="Close", command=dialog.destroy).pack(pady=(10, 16))

        dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dialog.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dialog.winfo_height()) // 2
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()


def _warn_if_tk_too_old() -> None:
    """Tk 8.5 is known to render a blank window on modern macOS.

    No error, no crash -- the process runs fine and the window simply never
    draws. Found live: this shipped once already believed to be verified,
    because every earlier screenshot attempt had captured a different window
    and reported success. A user hitting a blank window has no way to know
    it is a Tk version problem rather than something they did, so this says
    so up front, in the terminal, before the window even opens.
    """
    version = tk.Tcl().eval("info patchlevel")
    major, minor = (int(p) for p in version.split(".")[:2])
    if (major, minor) < (8, 6):
        print(
            f"Warning: Tk {version} detected. Tk older than 8.6 is known to render "
            "a blank window on modern macOS -- the process runs fine, but nothing "
            "draws. If the window that opens is empty, this is why.\n"
            "Fix: brew install python-tk@3.12 && "
            "/opt/homebrew/opt/python@3.12/bin/python3.12 -m custodian.gui\n",
            file=sys.stderr,
        )


def main() -> int:
    _warn_if_tk_too_old()
    root = tk.Tk()
    CustodianApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
