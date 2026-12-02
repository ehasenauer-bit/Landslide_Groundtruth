"""The SAR tab (Sentinel-1 and NISAR): cloud-free amplitude previews for pre/post visual
change inspection, from Planetary Computer's `sentinel-1-rtc` collection.

Why SAR: radar sees through cloud and darkness, so where the optical tabs wait
weeks for a clear scene, Sentinel-1 delivers a usable image every pass (~6-12
days per track over Alaska). A fresh landslide changes surface roughness, which
reads as an amplitude (brightness/texture) change between the pre and post
grayscale images.

Why RTC: the collection is ALREADY radiometrically terrain corrected (gamma-
naught, terrain-flattened against a DEM), so brightness differences between
dates mean the ground changed — not the viewing geometry. That also means one
fixed brightness stretch works for every scene; there is no per-scene
adjustment (the stretch spinner here applies to all previews equally, keeping
pre and post directly comparable).

Pipeline shape mirrors the Sentinel-2/Landsat tab: search runs through the same
venv subprocess (`run_single.py --search-only --prefer s1`), previews render
in-process through the Planetary Computer data API (`/item/preview.png` for
thumbnails, `/item/bbox/....tif` for the on-canvas AOI render — grayscale,
10 m pixels). No Run/composite path; instead the Change-detection panel turns
same-track amplitude scenes into per-pixel change-possibility maps in-process
(multi-temporal intensity correlation when 3+ before-scenes share the track,
falling back to quick-product intensity-correlation / log-ratio — the
incoherent half of Jung & Yun 2020, doi:10.3390/rs12020265; the math lives in
sar_change.py). Those analysis fetches re-use the AOI-GeoTIFF endpoint WITHOUT
the display rescale, so they get raw float32 gamma-naught rather than the
byte-stretched render.

Auth: NONE REQUIRED. sentinel-1-rtc historically needed a Planetary Computer
account key (the collection description still says so), but Microsoft retired
the account-registration system and anonymous SAS tokens / data-API renders now
work (verified 2026-07; see github.com/microsoft/PlanetaryComputer issue #464).
A key, if you have one from the old registration, only grants higher rate
limits and longer-lived tokens — the optional field below stores it in
QgsSettings ('landslide/pc_subscription_key') and exports it as
PC_SDK_SUBSCRIPTION_KEY for the search subprocess. NOTE: this is Microsoft's
Planetary Computer — unrelated to the Planet account on the PlanetScope tab,
despite the similar name.

Orbit geometry: meaningful pre/post SAR comparison requires the same viewing
geometry. Scenes from the same RELATIVE ORBIT (track) look at the slope from
the same direction; comparing ascending vs descending scenes shows geometry
differences, not ground change. The default pairing therefore picks the post
scene nearest the event, then the nearest pre scene from the SAME track (the
'Pair by' control can relax this).

NISAR (L-band, from Oct 2025): when the search window reaches NISAR's archive
the same Search also lists NISAR GCOV scenes (nisar_imagery.py, NASA CMR), in
the same table with a Radar column. They are a second radar, not more
Sentinel-1: pairing, "same track" and the asc+desc merge never cross the two,
since a NISAR track number shares nothing with the Sentinel-1 track of the same
number and L-band HH is not C-band VV. Their pixels are read remotely from the
6 GB HDF5 behind NASA Earthdata Login (nisar_read.py, on a background task —
nisar_task.py) onto the same AOI grid the Planetary Computer render returns, so
the detectors below take them unchanged. Quicklooks are ASF's static browse
images. NISAR looks LEFT, so the layover fade and the merge's shadow/layover
masks cannot use the Sentinel-1 right-looking orbit model: they use the look
azimuth and incidence nisar_read measures from each granule's own radarGrid,
and are skipped for a scene whose geometry could not be read. Every NISAR
layer is named "NISAR …" and its detector settings are the C-band ones: one
event (Iliamna) says they transfer, which is not a validation.
"""
import hashlib
import json
import math
import os
import re
import tempfile
from urllib.parse import quote

from qgis.PyQt.QtCore import QMetaType, Qt, QUrl, QSize
from qgis.PyQt.QtGui import QPixmap, QIcon, QColor
from qgis.PyQt.QtNetwork import QNetworkRequest, QNetworkReply
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit,
    QPushButton, QComboBox, QDoubleSpinBox, QDateTimeEdit, QCheckBox,
    QProgressBar, QPlainTextEdit, QTableWidget, QTableWidgetItem, QSplitter,
    QScrollArea, QGridLayout, QToolButton, QSlider, QApplication, QSizePolicy,
)
from qgis.core import (Qgis, 
    QgsProject, QgsApplication, QgsRasterLayer, QgsVectorLayer, QgsRectangle,
    QgsNetworkAccessManager, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsField, QgsFeature, QgsFillSymbol, QgsGeometry, QgsPointXY,
    QgsSingleBandPseudoColorRenderer, QgsColorRampShader, QgsRasterShader,
)
from qgis.gui import QgsCollapsibleGroupBox

from . import coord_paste
from . import sar_change
from . import sar_pairing
from . import layover_dim
from . import nisar_read
from . import layer_group as lg
from . import provenance
from .flow_layout import FlowRow
from .step_box import step_box, tinted
from .table_fit import bound_height, fit_rows
from .task import PipelineTask
from .nisar_task import NisarReadTask
from .dock import PRE_BG, POST_BG, ROW_FG, MUTED_FG, STATUS_COLORS

COLLECTION = "sentinel-1-rtc"
# the two radars a search can return, as candidate["source"] spells them
S1 = "Sentinel-1"
NISAR = "NISAR"
PC_DATA_URL = "https://planetarycomputer.microsoft.com/api/data/v1"
# Requesting a SAS token for the collection is the cheapest authenticated call —
# 200 = the subscription key works, 401/403 = it doesn't. Used by 'Test & save'.
PC_TOKEN_URL = f"https://planetarycomputer.microsoft.com/api/sas/v1/token/{COLLECTION}"

# Default linear gamma-naught stretch, black -> white. 0..0.2 is what the
# Planetary Computer Explorer itself uses for the VV grayscale render; RTC
# normalization is why one fixed stretch reads well across scenes and dates.
DEFAULT_STRETCH = 0.20

# "Preview on map (quick)" renders a small fixed-size image for speed — coarse
# pixels, no client-side smoothing, thrown away after — so it appears almost
# immediately at any AOI size. "Run (full detail)" instead honors the Pixel size
# combo and saves a GeoTIFF. This is the quick preview's square dimension in px:
# small enough to render/download fast, big enough to read the scene at a glance.
PREVIEW_PX = 384

# selectable polarizations (VV is the standard choice for land/landslides; VH
# is more sensitive to volume scattering/vegetation structure)
POLARIZATIONS = [
    ("VV (recommended)", "vv"),
    ("VH", "vh"),
]

# how the default preview pairs the pre scene to the post scene
ORBIT_MODES = [
    ("Same track (recommended)", "track"),
    ("Both geometries (asc + desc pairs)", "both"),
    ("Same direction (asc/desc)", "direction"),
    ("Any orbit (not comparable!)", "any"),
]

# incoherent change-detection products (Jung & Yun 2020, doi:10.3390/rs12020265).
# The paper's coherent (phase) methods need SLC/InSAR data RTC doesn't carry —
# and its own finding is they fail over low-coherence natural terrain anyway.
# Each is a checkbox: tick which change maps to compute. Texture and brightness
# fail in opposite ways and are meant to be read together when both are ticked —
# see the tooltip in _build_change_box. Tuple is
# (key, checkbox label, before-scenes needed, checked by default).
CD_PRODUCTS = [
    # Log-ratio alone is ticked by default (Ethan, 2026-11-11); the other three
    # are opt-in. A project saved before then keeps the ticks it was saved with.
    ("mtcorr", "Texture — multi-temporal intensity correlation", 3, False),
    ("tsint", "Brightness — intensity z-score", 2, False),
    ("intcorr", "Norm. diff — intensity correlation", 2, False),
    ("logratio", "Log-ratio of intensity", 1, True),
]
# before-scenes each product needs, and human names, keyed for reuse in _cd_pick
CD_NEED = {k: n for k, _l, n, _d in CD_PRODUCTS}
CD_NAMES = {"mtcorr": "multi-temporal intensity correlation",
            "tsint": "multi-temporal intensity (brightness z)",
            "intcorr": "intensity correlation", "logratio": "log-ratio"}

# change-product color ramps as (lo, hi, [(value, hexcolor, alpha0_255), …]),
# mirroring _style_cd_layer. Used to bake a pseudocolor RGBA when the layover fade
# needs a per-pixel alpha (see sar_change.colorize / _write_change_with_fade).
CD_RAMP = {
    "logratio": (-6.0, 6.0, [(-6.0, "#b2182b", 255), (-1.5, "#f4a582", 120),
                             (0.0, "#f7f7f7", 0), (1.5, "#92c5de", 120),
                             (6.0, "#2166ac", 255)]),
    "tsint": (-5.0, 5.0, [(-5.0, "#2166ac", 255), (-2.0, "#92c5de", 120),
                          (0.0, "#f7f7f7", 0), (2.0, "#f4a582", 120),
                          (5.0, "#b2182b", 255)]),
    "intcorr": (0.0, 0.6, [(0.0, "#ffffff", 0), (0.15, "#fdae61", 90),
                           (0.30, "#f46d43", 180), (0.60, "#a50026", 255)]),
    "mtcorr": (0.0, 1.0, [(0.0, "#ffffff", 0), (0.60, "#ffffff", 0),
                          (0.80, "#fdae61", 120), (0.90, "#f46d43", 200),
                          (1.00, "#a50026", 255)]),
}

# Speckle filter applied to EACH change-detection input scene before the
# detectors run (Gap 1). Distinct from the display-only median filter in the
# Display panel: this one cleans the raw float γ⁰ that feeds the math. Value is
# None (off) or (kind, window). Lee is adaptive/edge-preserving; median is a
# simpler fallback. See sar_change.lee_filter / median_filter.
SPECKLE_FILTERS = [
    ("None (off)", None),
    ("Lee 5×5 (adaptive, recommended)", ("lee", 5)),
    ("Lee 7×7 (adaptive, stronger)", ("lee", 7)),
    ("Median 5×5", ("median", 5)),
]

# Minimum change-blob area (Gap 2): connected clusters of anomalous pixels
# smaller than this are treated as speckle and cleared. A slide is a connected
# patch; scattered single red pixels are noise. Value = pixel count (0 = off).
BLOB_MIN_AREAS = [
    ("Off", 0),
    ("4 px", 4),
    ("8 px (recommended)", 8),
    ("16 px", 16),
]

# multi-temporal cap: more before-scenes sharpen the reference distribution,
# but every scene adds a download and the reference-pair count grows as
# C(n,2); 6 scenes → 15 reference pairs is a good accuracy/cost balance
# (the paper used 16 scenes, offline)
MT_MAX_PRE = 6

# window for the local statistics (multilook mean / texture correlation), in
# pixels of the chosen render resolution. The paper multilooked 16×16 on 3 m
# data ≈ 48 m; 7×7 at 10 m px ≈ 70 m is the closest practical equivalent and
# gives the correlation estimate 49 samples.
CD_WINDOWS = [
    ("5×5 (sharper, noisier)", 5),
    ("7×7 (recommended)", 7),
    ("9×9 (smoother)", 9),
    ("11×11 (smoothest)", 11),
]

# which radar feeds Compute change map — one at a time: the detectors difference
# pixels of ONE sensor's same-track stack
CD_RADARS = [
    ("Sentinel-1 — C-band VV (benchmarked)", S1),
    ("NISAR — L-band HH (experimental: one event)", NISAR),
]


def _sensor(c):
    """The radar a candidate came from: NISAR, or Sentinel-1 for everything
    else (search results from before NISAR carry source='Sentinel-1')."""
    return NISAR if (c or {}).get("source") == NISAR else S1


def _tag(c):
    """Layer-name prefix: 'S1' / 'NISAR', so NISAR rasters can never be
    mistaken for the benchmarked C-band ones."""
    return "NISAR" if _sensor(c) == NISAR else "S1"


# the keys nisar_read measures from a granule's radarGrid and the NISAR read
# task hands back; copied onto the candidate / _cd_results entry they describe
NISAR_GEOM_KEYS = ("look_azimuth_deg", "incidence_deg", "geometry_note")


def _nisar_look(c):
    """(look azimuth, incidence, why-not) for a NISAR scene, as nisar_read
    measured them from the granule's own radarGrid at the AOI centre.

    The azimuth is None, with the reason, when there is no measured geometry —
    the scene has not been read yet, or its cube was missing or failed the
    reader's cross-checks. The callers then SKIP the layover fade and terrain
    masks rather than fall back to the Sentinel-1 orbit model: NISAR looks
    LEFT, so that model would fade and mask the opposite slopes."""
    c = c or {}
    az, inc = c.get("look_azimuth_deg"), c.get("incidence_deg")
    if az is None or inc is None:
        return None, None, (c.get("geometry_note")
                            or "its look geometry was not read from the granule")
    return float(az), float(inc), None


def _match_pol(want, pols):
    """`want` if the scene has it, else the same KIND (co-pol VV<->HH, cross-pol
    VH<->HV), else the scene's first. Sentinel-1 over Alaska is VV/VH and NISAR
    HH/HV, so 'VV (recommended)' means co-pol for both radars."""
    pols = [p.lower() for p in (pols or [])]
    if not pols or want in pols:
        return want
    kind = {"vv": "co", "hh": "co", "vh": "x", "hv": "x"}
    same = [p for p in pols if kind.get(p) == kind.get(want)]
    return same[0] if same else pols[0]


class SarTab(QWidget):
    def __init__(self, dock):
        super().__init__()
        self.dock = dock                 # shared Environment fields + helpers
        self.iface = dock.iface
        self.canvas = dock.canvas
        self.settings = dock.settings
        self.task = None
        self._search_result = None       # last search.json (candidates + params)
        self._key_reply = None           # in-flight subscription-key check
        self._preview_reply = None       # in-flight preview-pane request
        self._preview_pix = None         # last loaded preview, kept for rescaling
        self._preview_fallback = None    # baked thumb to retry if a render fails
        self._tif_replies = []           # in-flight AOI-GeoTIFF downloads
        self._tif_pending = 0
        self._preview_added = []         # raster layers added by the current preview/Run
        self._quick_layers = []          # quick-preview layers (replaced by the next render;
                                         # full-detail layers stay until re-run)
        self._amp_group = None           # layer-tree folder the amplitude preview loads into
        self._preview_failed = []
        self._preview_mode = "preview"   # 'preview' (quick) | 'run' (full detail + save)
        self._preview_res = None         # effective render resolution of the last render
        self._preview_smooth = 0         # median window applied to the last render (0=off)
        self._preview_saved = []         # GeoTIFF paths saved by the current Run
        self._raw_saved = []             # γ⁰ GeoTIFFs the current Run saved/reused
        self._raw_failed = []            # scenes whose γ⁰ the current Run could not save
        self._nisar_raw_jobs = {}        # job key -> (label, final γ⁰ path) of a Run
        self._gallery_replies = []       # in-flight quicklook-thumbnail requests
        self._footprint_layers = []      # scene-footprint vector layers on the map
        self._cd_paths = {}              # role ('pre0'…/'post') -> tif path
        self._cd_meta = None             # products/pol/window of the running compute
        self._cd_last_layers = []        # newest change maps (kept above amplitude previews)
        # recent per-geometry computed change arrays, for the asc+desc merge
        # (rec #5): each = {mkey, track, direction, out, gt, proj, thr, pre_d, post_d}
        self._cd_results = []
        # AOI-grid Copernicus DEM cache for the layover fade, keyed by (gt, shape)
        self._dem_cache = {}
        # NISAR reads run on background tasks (nisar_task); each batch is
        # numbered so the answers of an abandoned one are recognised and dropped
        self._nisar_batch = 0            # last batch number handed out
        self._nisar_amp_batch = -1       # the amplitude batch still listened to
        self._nisar_amp_task = None      # amplitude preview/Run reads in flight
        self._nisar_amp_jobs = {}        # job key -> (label, candidate)
        self._nisar_alive = []           # every NISAR task QGIS has not finished yet
        self._build_ui()

    # ---------- UI ----------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(8)

        intro = QLabel(
            "Sentinel-1 radar amplitude (10 m grayscale, terrain-corrected), "
            "plus NISAR L-band for events from October 2025 on. Sees through "
            "cloud — compare pre/post brightness and texture to spot a slide "
            "when optical scenes are clouded out.")
        intro.setWordWrap(True)
        intro.setStyleSheet("QLabel { color: palette(mid); }")
        # Work order, each box tinted for its step (theme.STEP_TINTS):
        #   key (setup) / event (inputs) / the button row / change detection
        #   (options) / candidate scenes, gallery, preview (results) / display
        #   and pairing options / noise reduction / Log.
        #   Prose sits behind "? Help".
        help_toggle = self.dock.help_toggle
        head = QHBoxLayout()
        head.addStretch(1)
        head.addWidget(help_toggle.button())
        root.addLayout(head)
        root.addWidget(help_toggle.adopt(intro))

        root.addWidget(tinted("setup", self._build_key_box()))

        # --- event inputs (own copy; button pulls from the Sentinel tab) ---
        event_frame, event_box = step_box("inputs", "Event location and time")
        form = QFormLayout(event_box)
        self.lat_edit = QLineEdit()
        self.lat_edit.setPlaceholderText("e.g. 59.906992  (or paste '59.9070, -149.8233')")
        self.lon_edit = QLineEdit()
        self.lon_edit.setPlaceholderText("e.g. -149.823317")
        coord_paste.link_pair(self.lat_edit, self.lon_edit)
        form.addRow("Latitude", self.lat_edit)
        form.addRow("Longitude", self.lon_edit)

        self.radius_spin = QDoubleSpinBox()
        self.radius_spin.setRange(0.2, 50.0)
        self.radius_spin.setSingleStep(0.5)
        self.radius_spin.setValue(5.0)
        self.radius_spin.setSuffix(" km")
        self.radius_spin.setToolTip(
            "How far around the epicentre to search. 'Use it in every tab' in "
            "the Detection box sets this to 15 km.")
        # Search radius stays in the event box (Ethan, 2026-11-11): it is the AOI.
        form.addRow("Search radius", self.radius_spin)

        self.dt_edit = QDateTimeEdit()
        self.dt_edit.setCalendarPopup(True)
        self.dt_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.dt_edit.setDateTime(self.dock.dt_edit.dateTime())
        form.addRow("Event time (UTC)", self.dt_edit)

        # "&&": a single & is a Qt mnemonic marker and renders as "location _date"
        copy_btn = QPushButton("⟵ Copy location && date from Sentinel-2 / Landsat tab")
        copy_btn.setToolTip("Pull latitude, longitude, radius, event time and the "
                            "before/after windows from the other tab so you don't "
                            "re-enter the same event.")
        copy_btn.clicked.connect(self._copy_from_main)
        form.addRow(copy_btn)

        # Window: how far before / after the event to search, as day sliders.
        self.pre_slider = QSlider(Qt.Orientation.Horizontal)
        self.pre_slider.setRange(1, 365)
        self.pre_slider.setValue(30)
        self.post_slider = QSlider(Qt.Orientation.Horizontal)
        self.post_slider.setRange(1, 365)
        self.post_slider.setValue(30)
        self.pre_lbl = QLabel()
        self.post_lbl = QLabel()
        for s in (self.pre_slider, self.post_slider):
            s.valueChanged.connect(self._update_day_labels)
        self._update_day_labels()
        days = QHBoxLayout()
        days.addWidget(QLabel("before"))
        days.addWidget(self.pre_slider, 1)
        days.addWidget(self.pre_lbl)
        days.addWidget(QLabel("after"))
        days.addWidget(self.post_slider, 1)
        days.addWidget(self.post_lbl)
        form.addRow("Window", self._wrap(days))

        self.nisar_check = QCheckBox("Also search NISAR L-band (events from Oct 2025)")
        self.nisar_check.setChecked(True)
        self.nisar_check.setToolTip(
            "Add NISAR GCOV scenes (NASA-ISRO, L-band ~24 cm, 12-day repeat, HH/HV) "
            "to the same table when the window reaches NISAR's archive — science "
            "acquisitions began 2025-10-17, so older events search Sentinel-1 "
            "only and say so in the Log.\n\n"
            "L-band sees through dry snow and firn that C-band reflects off, so "
            "it can catch a deposit Sentinel-1 misses — measured once, on "
            "Iliamna 2026-08-08, where HH log-ratio peaked 0.1 km from the "
            "seismic point. One event is not a validation: NISAR layers are "
            "named 'NISAR …' so they are never mistaken for Sentinel-1 ones.\n\n"
            "Searching is free; previews and change maps read the pixels from "
            "NASA Earthdata (log in once in the 'NASA Earthdata Login' box "
            "at the top of the Sentinel-2 / Landsat tab). Expect 10–25 s per NISAR scene, in the "
            "background.")
        form.addRow("", self.nisar_check)
        root.addWidget(event_frame)

        # --- collapsible option drop-downs (placed below, in work order) ---
        display_frame = tinted("options", self._build_display_box())
        change_frame = tinted("options", self._build_change_box())
        filter_frame = tinted("advanced", self._build_filter_box())

        # --- buttons ---
        # FlowRow (not a fixed QHBoxLayout) so the four buttons wrap onto a
        # second line instead of clipping their labels in a narrow dock.
        btn_row = FlowRow()
        self.search_btn = QPushButton("Search (free)")
        self.search_btn.setToolTip(
            "Free STAC search for candidate before/after Sentinel-1 RTC scenes "
            "(and NISAR GCOV granules from NASA CMR, when ticked and the window "
            "reaches its archive). Nothing is downloaded; no cloud filter is "
            "needed (radar sees through cloud).")
        self.search_btn.clicked.connect(self._search)
        self.map_preview_btn = QPushButton("Preview on map (quick)")
        self.map_preview_btn.setToolTip(
            "FAST, coarse look: render the TICKED scene(s) — or the best "
            "same-track before/after pair if nothing is ticked — as grayscale "
            "amplitude clipped to the AOI, at a small fixed resolution and with "
            "no smoothing, so it appears almost immediately. Double-click a row "
            "to preview just that scene. Use 'Run (full detail)' for the full-"
            "resolution render. Toggle the layers to compare before vs after.")
        self.map_preview_btn.setEnabled(False)
        self.map_preview_btn.clicked.connect(self._preview_on_map)
        self.run_btn = QPushButton("Run (full detail)")
        self.run_btn.setToolTip(
            "Full-resolution render of the same scene(s) at the Pixel size and "
            "speckle filter set in 'Display && pairing options'. SAVES each in "
            "the project folder — the amplitude image (sar/amplitude) and the raw "
            "gamma-naught that Compute change map reads (sar/full) — so it "
            "persists and is never downloaded twice. Lands in a 'SAR …/… "
            "amplitude full' layer folder, kept across quick previews. Compute "
            "change map uses ONLY scenes run here, at the current Pixel size. "
            "Slower than Preview — a full-size AOI render can take a few seconds "
            "when the endpoint is cold.")
        self.run_btn.setEnabled(False)
        self.run_btn.clicked.connect(self._run_full)
        f = self.run_btn.font()
        f.setBold(True)
        self.run_btn.setFont(f)
        self.run_btn.setDefault(True)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        for b in (self.search_btn, self.map_preview_btn, self.run_btn,
                  self.cancel_btn):
            btn_row.addWidget(b)
        root.addWidget(btn_row)

        self.footprint_check = QCheckBox("Show scene footprints on map")
        self.footprint_check.setToolTip(
            "Draw scene footprints (before = blue, after = green). With table "
            "rows selected, only THOSE scenes' footprints are drawn — click a row "
            "to isolate its outline, Ctrl/Shift-click for several, click in empty "
            "table space to clear the selection and show all candidates again. "
            "Sentinel-1 IW scenes are ~250 km wide, so your whole search area "
            "almost always sits inside one scene.")
        self.footprint_check.toggled.connect(self._on_footprint_toggle)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        root.addWidget(self.progress)
        # Change detection above the scenes, display options below them
        # (Ethan, 2026-11-11 — swapped from the first layout).
        root.addWidget(change_frame)

        # --- results: candidate table / gallery / preview ---
        # A plain stack in one results-tinted frame, not a splitter: a splitter
        # keeps a pane's height when the box in it is closed (see dock.py).
        results_frame = tinted("results")
        split = results_frame.layout()

        tablebox = QWidget()
        tl = QVBoxLayout(tablebox)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addWidget(bound_height(QLabel(
            "Candidate scenes  (★ = default same-track pair; tick the scenes to "
            "preview on the map)")))
        # seismic-time bracket summary for the starred pair (see sar_pairing)
        tl.addWidget(self.footprint_check)      # right under the heading
        self.pair_summary = QLabel("")
        self.pair_summary.setWordWrap(True)
        self.pair_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.pair_summary.setVisible(False)
        self.pair_summary.setStyleSheet("QLabel { font-style: italic; padding: 2px 0; }")
        tl.addWidget(bound_height(self.pair_summary))
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["Side", "Radar", "Date (UTC)", "Gap (d)", "Orbit", "Track", "AOI %",
             "Scene ID"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._preview_selected)
        self.table.itemDoubleClicked.connect(self._preview_row_on_map)
        tl.addWidget(self.table)
        split.addWidget(tablebox, 1)
        # As tall as the rows the search found (table_fit), not the whole tab.
        fit_rows(self.table, 160, containers=(tablebox, results_frame))

        # Gallery and preview: closed by default (Ethan, 2026-11-11).
        gallerybox = QgsCollapsibleGroupBox(
            "Quicklook gallery (click a thumbnail to select its scene)")
        gallerybox.setSaveCollapsedState(False)
        gallerybox.setCollapsed(True)
        gl = QVBoxLayout(gallerybox)
        self.gallery_scroll = QScrollArea()
        self.gallery_scroll.setWidgetResizable(True)
        self.gallery_scroll.setMinimumHeight(280)    # when open; closed = title bar
        self.gallery_inner = QWidget()
        self.gallery_layout = QVBoxLayout(self.gallery_inner)
        self.gallery_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.gallery_scroll.setWidget(self.gallery_inner)
        gl.addWidget(self.gallery_scroll, 1)
        split.addWidget(gallerybox)

        previewbox = QgsCollapsibleGroupBox("Scene preview (amplitude render)")
        previewbox.setSaveCollapsedState(False)
        previewbox.setCollapsed(True)
        pl = QVBoxLayout(previewbox)
        self.preview = QLabel("Search, then select a scene to preview it.")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setStyleSheet("QLabel { background: palette(base); }")
        # A fixed viewing height when open; Ignored because the pixmap is scaled
        # TO the label, so its size must not feed back into the layout.
        self.preview.setMinimumHeight(260)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored,
                                   QSizePolicy.Policy.Ignored)
        pl.addWidget(self.preview, 1)
        split.addWidget(previewbox)
        root.addWidget(results_frame, 1)

        # --- after the scenes: change detection, then the rarely-changed ---
        root.addWidget(display_frame)
        root.addWidget(filter_frame)

        log_frame, logbox = step_box("advanced", "Log")
        lo = QVBoxLayout(logbox)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setMinimumHeight(80)
        lo.addWidget(self.log)
        root.addWidget(log_frame)
        root.addStretch()     # the height a short table gives up (table_fit)

    def _wrap(self, layout):
        w = QWidget()
        w.setLayout(layout)
        return w

    def _update_day_labels(self, *_):
        self.pre_lbl.setText(f"{self.pre_slider.value()} d")
        self.post_lbl.setText(f"{self.post_slider.value()} d")

    # ---------- display & pairing options (drop-down) ----------
    def _build_display_box(self):
        """Collapsible panel of the manual render/pairing controls. The defaults
        are right for most sessions, so these live folded away: polarization,
        pre/post pairing rule, display scale and stretch, render pixel size and
        speckle filter. Polarization + Pair by also steer the change-detection
        panel's scene picks."""
        box = QgsCollapsibleGroupBox("Display && pairing options")
        box.setSaveCollapsedState(False)
        box.setCollapsed(True)
        form = QFormLayout(box)

        self.pol_combo = QComboBox()
        for label, value in POLARIZATIONS:
            self.pol_combo.addItem(label, value)
        self.pol_combo.setToolTip(
            "Which radar polarization to render. VV (vertical transmit/receive) "
            "is the standard for land surfaces and landslide scars; VH is more "
            "sensitive to vegetation structure. Both are grayscale. Change "
            "detection also compares this polarization.")
        self.pol_combo.currentIndexChanged.connect(self._on_render_changed)
        form.addRow("Polarization", self.pol_combo)

        self.orbit_combo = QComboBox()
        for label, value in ORBIT_MODES:
            self.orbit_combo.addItem(label, value)
        self.orbit_combo.setToolTip(
            "How the default preview pairs the pre scene with the post scene.\n\n"
            "Same track: both scenes from the same relative orbit — identical "
            "viewing geometry, so brightness change means GROUND change. Best.\n"
            "Both geometries: the best same-track pair on EACH orbit direction — "
            "four layers. Slopes smeared by layover in one geometry read cleanly "
            "in the other, and real change should appear in both pairs.\n"
            "Same direction: both ascending or both descending — similar but not "
            "identical geometry.\n"
            "Any orbit: no constraint — an ascending-vs-descending pair will show "
            "geometry differences that can masquerade as change. Avoid unless "
            "nothing else pairs.")
        self.orbit_combo.currentIndexChanged.connect(self._on_pairing_changed)
        form.addRow("Pair by", self.orbit_combo)

        self.scale_combo = QComboBox()
        self.scale_combo.addItem("dB (log — recommended)", "db")
        self.scale_combo.addItem("Linear γ⁰", "linear")
        self.scale_combo.setToolTip(
            "dB (logarithmic) compresses SAR's huge dynamic range into gray "
            "midtones — the standard way to display amplitude, and much less "
            "harsh than a linear stretch (which crushes water/ice to black and "
            "saturates bright slopes to white). Pre and post always share the "
            "same scale, so they stay directly comparable.")
        self.scale_combo.currentIndexChanged.connect(self._on_render_changed)
        form.addRow("Display scale", self.scale_combo)

        # dB display range: black point / white point. -25..0 dB covers typical
        # VV land backscatter (water/smooth ice ≈ -25, bright rock faces ≈ 0).
        self.db_min = QDoubleSpinBox()
        self.db_min.setRange(-40.0, -2.0)
        self.db_min.setDecimals(0)
        self.db_min.setValue(-25.0)
        self.db_min.setSuffix(" dB")
        self.db_max = QDoubleSpinBox()
        self.db_max.setRange(-30.0, 10.0)
        self.db_max.setDecimals(0)
        self.db_max.setValue(0.0)
        self.db_max.setSuffix(" dB")
        dbrow = QHBoxLayout()
        dbrow.addWidget(QLabel("black"))
        dbrow.addWidget(self.db_min, 1)
        dbrow.addWidget(QLabel("white"))
        dbrow.addWidget(self.db_max, 1)
        db_wrap = self._wrap(dbrow)
        db_wrap.setToolTip(
            "dB values mapped to black and white. Narrow the range for more "
            "contrast; widen it to tame saturation. -25 to 0 dB suits VV over "
            "land; try -30 to -5 dB for VH.")
        form.addRow("dB range", db_wrap)

        self.stretch_spin = QDoubleSpinBox()
        self.stretch_spin.setRange(0.02, 1.00)
        self.stretch_spin.setDecimals(2)
        self.stretch_spin.setSingleStep(0.02)
        self.stretch_spin.setValue(DEFAULT_STRETCH)
        self.stretch_spin.setToolTip(
            "LINEAR mode only: gamma-naught from 0 (black) to this value (white). "
            "0.20 matches the Microsoft Planetary Computer Explorer. Ignored in "
            "dB mode.")
        form.addRow("Stretch (max γ⁰)", self.stretch_spin)

        # Speckle control: SAR's salt-and-pepper noise averages out when pixels
        # are aggregated, at the cost of detail. 20 m halves the speckle while
        # staying sharper than Landsat; landslide scars >50 m stay obvious.
        self.detail_combo = QComboBox()
        self.detail_combo.addItem("10 m — full detail (most speckle)", 10)
        self.detail_combo.addItem("20 m — balanced (recommended)", 20)
        self.detail_combo.addItem("30 m — smoothest (least speckle)", 30)
        self.detail_combo.setCurrentIndex(1)
        self.detail_combo.setToolTip(
            "Pixel size of the on-map AOI render. Coarser pixels average away "
            "speckle (radar's inherent salt-and-pepper noise) but soften small "
            "features. Applies to the next Preview on map, and to change "
            "detection (10 m recommended there — its stat window already "
            "averages speckle).")
        form.addRow("Pixel size", self.detail_combo)

        # Median speckle filter, applied client-side to the downloaded AOI render
        # before it's loaded. Kills isolated bright/dark speckle pixels while
        # preserving edges (unlike a mean blur), and keeps the chosen pixel size.
        self.smooth_combo = QComboBox()
        self.smooth_combo.addItem("None", 0)
        self.smooth_combo.addItem("Median 3×3 (recommended)", 3)
        self.smooth_combo.addItem("Median 5×5 (strongest)", 5)
        self.smooth_combo.setCurrentIndex(1)
        self.smooth_combo.setToolTip(
            "Median speckle filter applied to the on-map render. 3×3 removes "
            "single-pixel speckle and keeps edges sharp; 5×5 smooths harder but "
            "can dim features smaller than ~3 pixels across (at 10 m px, ~30 m). "
            "Combines well with Pixel size: median at 10 m often reads better "
            "than unfiltered 20 m. Applies to the next Preview on map.")
        # Named "Render smoothing" (not "Speckle filter") to distinguish it from the
        # Noise reduction panel's analysis speckle filter, which feeds the detectors.
        form.addRow("Render smoothing", self.smooth_combo)
        return box

    # ---------- change detection (drop-down) ----------
    def _build_change_box(self):
        """Collapsible 'Change detection' panel: the incoherent (amplitude)
        detectors of Jung & Yun 2020 run on the same-track scenes of the last
        search — see sar_change.py for the math and _cd_pick for how scenes
        are chosen (ticked rows steer the pick; the reference stack is topped
        up from the same track when they are too few)."""
        box = QgsCollapsibleGroupBox("Change detection (find likely slide pixels)")
        box.setSaveCollapsedState(False)
        box.setCollapsed(True)
        form = QFormLayout(box)

        info = QLabel(
            "Computes per-pixel change maps from same-track scenes and adds "
            "them as colored overlays (red = likely surface change). 'Same "
            "track' means the same relative orbit number (t123), not merely "
            "ascending or descending — two ascending tracks see a slope from "
            "different angles, so only one track's scenes can feed a run. Run "
            "Search first, then tick which products to compute. Log-ratio is "
            "ticked by default and needs only one before-scene. Texture and "
            "brightness are complementary when there are enough before-scenes: "
            "texture (multi-temporal intensity correlation — the paper's most "
            "reliable detector) and brightness (z-score — catches debris that "
            "uniformly brightens smooth snow/ice, which texture methods cannot "
            "see). Speckle and "
            "false-positive filtering live in the Noise reduction panel below. "
            "Caution: wet snow, melt onset and freeze–thaw between the "
            "compared scenes also change radar brightness — compare scenes in "
            "the same snow state, and treat red areas as candidates to verify, "
            "not confirmed slides.")
        info.setWordWrap(True)
        info.setStyleSheet("QLabel { color: palette(mid); }")
        form.addRow(self.dock.help_toggle.adopt(info))     # behind "? Help"

        # One radar per run: the detectors difference ONE sensor's same-track
        # stack. Enabled once a search has returned NISAR scenes at all.
        self.cd_radar_combo = QComboBox()
        for label, value in CD_RADARS:
            self.cd_radar_combo.addItem(label, value)
        self.cd_radar_combo.setEnabled(False)
        self.cd_radar_combo.setToolTip(
            "Which radar's scenes feed the change map. Only one at a time — "
            "'same track' only means anything within one sensor.\n\n"
            "Sentinel-1: C-band VV, the configuration every threshold, filter "
            "and the six-event benchmark was tuned on.\n\n"
            "NISAR: L-band HH (cross-pol HV if you pick VH). Same detectors, same "
            "thresholds, unchanged — measured to work on ONE event (Iliamna "
            "2026-08-08: log-ratio peak 13.2 dB at 0.1 km from the seismic "
            "point, ~3x the scene background). Its 12-day repeat means fewer "
            "before-dates per track, so the 3-scene texture map often needs a "
            "wider before window. NISAR looks LEFT, so the layover fade and "
            "the merge's terrain masks use each granule's own look direction "
            "and incidence (read from the file), not Sentinel-1's. Layers are "
            "named 'NISAR change …'.\n\n"
            "Your ticks decide first: tick after-scenes of ONE radar and that "
            "radar is used (this box switches to match). This box only breaks "
            "the tie when both radars' after-scenes are ticked — as the default "
            "★ pairs are — or none are. Enabled when the last search returned "
            "NISAR scenes.")
        form.addRow("Radar", self.cd_radar_combo)

        # one checkbox per detector — tick which change maps to compute. Each
        # ticked product adds its own layer; texture and brightness fail in
        # opposite ways and are meant to be read together.
        cd_tips = {
            "mtcorr":
                "Texture: compares each before×after correlation against the "
                "distribution of ALL before×before pairs, pixel by pixel — "
                "natural variability is IN the reference distribution. The "
                "paper's most reliable detector (AUC 0.77–0.93). Needs 3+ "
                "before-scenes (uses up to 6). Blind to a debris sheet that "
                "uniformly brightens a smooth slope (no texture to lose) — "
                "that's what Brightness is for.",
            "tsint":
                "Brightness: how many σ the after-scene's backscatter sits "
                "outside the before-stack's own per-pixel distribution. Red = "
                "brighter after (fresh debris). Needs 2+ before-scenes. Sees "
                "the uniform brightening the mean-invariant correlations "
                "cannot; in turn fooled by scene-wide brightness drift the "
                "correlations shrug off — read the two together.",
            "intcorr":
                "Norm. diff: one reference before×before pair vs one "
                "before×after co-event pair (paper Eqs. 14–16). Texture-based "
                "2-scene fallback when there aren't enough scenes for the "
                "multi-temporal texture map.",
            "logratio":
                "Log-ratio: 10·log10(before/after) of window-averaged "
                "backscatter. Simplest 1-before-scene brightness fallback; "
                "red = brighter after, blue = darker after.",
        }
        self.cd_product_checks = {}
        checks_row = QVBoxLayout()
        checks_row.setContentsMargins(0, 0, 0, 0)
        for key, label, need, default in CD_PRODUCTS:
            # Surface the before-scene requirement in the label so it's visible
            # before ticking (the "before" count is what blocks a run). "N+" for
            # the detectors that also use extra before-scenes; a plain count for
            # log-ratio, which uses exactly one.
            req = "1 before" if need == 1 else f"{need}+ before"
            cb = QCheckBox(f"{label}  (needs {req})")
            cb.setChecked(default)
            cb.setToolTip(cd_tips[key])
            self.cd_product_checks[key] = cb
            checks_row.addWidget(cb)
        form.addRow("Compute", self._wrap(checks_row))

        self.cd_window_combo = QComboBox()
        for label, value in CD_WINDOWS:
            self.cd_window_combo.addItem(label, value)
        self.cd_window_combo.setCurrentIndex(1)
        self.cd_window_combo.setToolTip(
            "Window for the local statistics (multilook average / texture "
            "correlation), in pixels of the render resolution. Bigger = less "
            "speckle noise but change features smaller than the window fade. "
            "7×7 at 10 m px ≈ 70 m — close to the paper's 16×16 at 3 m.")
        form.addRow("Stat window", self.cd_window_combo)

        # compute the maps and log their statistics without adding any layer to
        # the canvas — for checking whether a method/window/filter combination
        # is worth rendering before you clutter the map with it
        self.cd_stats_only_check = QCheckBox("Compute stats only (no map layer)")
        self.cd_stats_only_check.setToolTip(
            "Run the detectors and print each product's coverage and anomaly "
            "spread to the Log, but don't add any raster layer to the map. "
            "Useful for comparing windows and filters quickly without piling "
            "up layers.")
        form.addRow(self.cd_stats_only_check)

        self.cd_btn = QPushButton("Compute change map")
        self.cd_btn.setEnabled(False)
        self.cd_btn.setToolTip(
            "Compute the ticked change products from the same-track scene pair "
            "— or stack — using ONLY scenes already rendered with 'Run (full "
            "detail)' at the current Pixel size (their raw gamma-naught is saved "
            "in the project folder, so nothing is downloaded here). Ticked table "
            "rows are honored when they fit the same-track rule (too few ticked "
            "before-scenes are topped up from the other full-detail scenes on "
            "that track, logged); otherwise the ★ defaults are used. Speckle / "
            "blob / normalization filtering is taken from the Noise reduction "
            "panel. Each run adds new layers, so you can compare products, "
            "windows and filters.")
        self.cd_btn.clicked.connect(self._run_change_detection)
        form.addRow(self.cd_btn)

        # How the two passes are combined. "Stronger" is the benchmarked default;
        # "fill only" keeps one pass's background and borrows the other only
        # where it was blind — measured 3x less false change on a quiet
        # Iliamna pair, not yet benchmarked for finding the scar.
        self.cd_merge_rule_combo = QComboBox()
        self.cd_merge_rule_combo.addItem("Stronger pass per pixel (benchmarked)", "max")
        self.cd_merge_rule_combo.addItem("Fill only: primary pass, gaps from the other",
                                         "fill")
        self.cd_merge_rule_combo.setToolTip(
            "How Merge combines the ascending and descending change maps.\n\n"
            "Stronger pass per pixel: at every pixel keep whichever pass shows the "
            "larger change. Catches a slide either pass saw, but also inherits "
            "BOTH passes' false change — on a quiet Iliamna pair it read 17.5% of "
            "the AOI as change, where either pass alone read 5.7% or 14.3%. This "
            "is the rule the six-event benchmark was run with.\n\n"
            "Fill only: use ONE pass everywhere it could see, and the other only "
            "where it could not (outside its frame, radar shadow, layover). The "
            "false change stays at the primary's own level — 5.5% on that same "
            "pair with ascending as primary. The price: a change the primary pass "
            "looked at and missed is not rescued by the other. Not benchmarked "
            "yet for finding the scar.")
        self.cd_merge_primary_combo = QComboBox()
        self.cd_merge_primary_combo.addItem("auto — the quieter pass", "auto")
        self.cd_merge_primary_combo.addItem("ascending", "ascending")
        self.cd_merge_primary_combo.addItem("descending", "descending")
        self.cd_merge_primary_combo.setToolTip(
            "Which pass leads a fill-only merge. It decides most of the result: "
            "on the Iliamna pair, ascending as primary gave 5.5% false change and "
            "descending 14.2%.\n\n"
            "auto picks the QUIETER pass — the smaller median change on ground "
            "both passes can see — among passes that see at least half the AOI "
            "(a pass that mostly misses the AOI is quiet only because it is "
            "missing). One primary is chosen for all four detectors, from the "
            "log-ratio maps, so every detector is led by the same pass. The "
            "choice and its numbers go to the Log.")
        self.cd_merge_rule_combo.currentIndexChanged.connect(self._merge_rule_changed)
        form.addRow("Merge rule", self.cd_merge_rule_combo)
        form.addRow("Primary pass", self.cd_merge_primary_combo)
        self._merge_rule_changed()

        # rec #5: merge the ascending + descending change maps so a scar lost to
        # layover in one geometry is recovered from the other. Workflow: compute
        # with an ascending after-scene, compute again with a descending one, then
        # Merge. Degrades honestly to one geometry where the terrain has only one.
        self.cd_merge_btn = QPushButton("Merge geometries (asc + desc)")
        self.cd_merge_btn.setEnabled(False)
        self.cd_merge_btn.setToolTip(
            "Combine the most recent ascending and descending change maps of each "
            "product into one, recovering scar pixels that layover blanked in a "
            "single orbit. Compute once with an ascending after-scene and once "
            "with a descending one first. If only one geometry has been computed "
            "(common in this terrain — many areas lack both passes), it still runs "
            "but flags that the opposite-facing slopes, possibly the source "
            "headscarp, are unrecovered.\n\n"
            "Radar SHADOW and LAYOVER are set aside per geometry first, "
            "predicted from the Copernicus DEM and each scene's look direction "
            "and incidence. Where one pass could not see the ground and the "
            "other saw a real change, that pixel counts as 'recovered' instead "
            "of 'disagree', so the agreeing-only heat map keeps it; and false "
            "change on those pixels drops (8.7% to 1.9% on a quiet Iliamna "
            "pair), because the blind pass no longer gets a vote. Most "
            "background is on ground both passes see, which this does not "
            "touch. On Iliamna ~10% "
            "of the AOI is blind to one pass and filled by the other; ~2% — "
            "steep east/west faces, shadowed from one side and laid over from "
            "the other — is blind to both and becomes NoData. Adds a few "
            "seconds and needs a DEM; without one the merge runs as it used "
            "to.\n\n"
            "Three layers come back per product. The heat map on top is "
            "AGREEING ONLY: pixels the two orbits contradict each other about "
            "(confidence class 3 — one orbit flags it and the other saw nothing "
            "there, or they claim opposite signs) are left out, because "
            "'strongest anomaly wins' otherwise paints them exactly like a real "
            "detection and over ice that is most of the AOI. Beneath it sits the "
            "full merged raster, unticked, which deliberately keeps the "
            "disagreements: over six truthed events they were enriched inside "
            "the scar.")
        self.cd_merge_btn.clicked.connect(self._merge_clicked)
        form.addRow(self.cd_merge_btn)
        return box

    # ---------- noise reduction (drop-down) ----------
    def _build_filter_box(self):
        """Collapsible 'Noise reduction' panel: the three SAR-specific noise
        levers that feed change detection, each switchable off. Speckle filter
        and radiometric normalization clean the analysis inputs/outputs; the
        blob sieve drops isolated single-pixel change flags. All three apply to
        the next Compute change map — see _cd_compute for where each hooks in."""
        box = QgsCollapsibleGroupBox("Noise reduction (speckle && false positives)")
        box.setSaveCollapsedState(False)
        box.setCollapsed(True)
        form = QFormLayout(box)

        info = QLabel(
            "Reduces the salt-and-pepper and whole-scene drift that make raw "
            "SAR change maps noisy. All three apply to Compute change map and "
            "can be turned off here. Read together with a bigger Stat window "
            "and coarser Pixel size (Display panel), which also cut speckle.")
        info.setWordWrap(True)
        info.setStyleSheet("QLabel { color: palette(mid); }")
        form.addRow(self.dock.help_toggle.adopt(info))     # behind "? Help"

        # fade radar-layover slopes: the layover-facing side (east on descending,
        # west on ascending) reads as false high amplitude / false change
        self.layover_check = QCheckBox(
            "Fade layover slopes (dim high signal on the layover-facing side)")
        self.layover_check.setChecked(False)
        self.layover_check.setToolTip(
            "Sentinel-1 is right-looking, so slopes facing the radar — east-facing "
            "on descending passes, west-facing on ascending — are foreshortened / "
            "laid over and read as artificially bright: false high amplitude and "
            "false change (the main artifact at single-geometry sites like interior "
            "Denali). With this on, those steep layover-facing pixels are dimmed to "
            "25% opacity on BOTH the amplitude preview and the change maps, from "
            "slope aspect off a Copernicus GLO-30 DEM fetched over the AOI. Only "
            "high-value pixels are dimmed; flat ground and the well-imaged slopes "
            "are untouched. The DEM downloads once per AOI the first time.\n\n"
            "NISAR looks LEFT — an ascending NISAR pass is lit from the east, "
            "like a descending Sentinel-1 one — so for NISAR scenes the side is "
            "taken from the granule's own line of sight instead.")
        form.addRow(self.layover_check)

        self.speckle_cd_combo = QComboBox()
        for label, value in SPECKLE_FILTERS:
            self.speckle_cd_combo.addItem(label, value)
        self.speckle_cd_combo.setCurrentIndex(1)     # Lee 5×5
        self.speckle_cd_combo.setToolTip(
            "Speckle filter applied to EACH scene before the detectors run — "
            "the single biggest noise lever, and the standard incoherent "
            "change-detection step. Lee is adaptive: it smooths flat areas "
            "fully but keeps edges and bright scars, and it matters most for "
            "the correlation detectors, where speckle artificially "
            "decorrelates windows and invents change. Median is a simpler "
            "fallback. Set to None to feed the raw γ⁰ (noisiest). Distinct "
            "from the Display panel's Render smoothing, which only cleans the "
            "on-screen amplitude preview.")
        form.addRow("Analysis speckle filter", self.speckle_cd_combo)

        self.blob_combo = QComboBox()
        for label, value in BLOB_MIN_AREAS:
            self.blob_combo.addItem(label, value)
        self.blob_combo.setCurrentIndex(2)           # 8 px
        self.blob_combo.setToolTip(
            "Minimum change-blob size. A slide is a connected patch of "
            "anomalous pixels; scattered single red pixels are residual "
            "speckle. Connected clusters smaller than this are cleared to "
            "no-change. 8 px at 10 m ≈ 800 m² — well below a mapped slide, "
            "well above single-pixel speckle. Off keeps every flagged pixel.")
        form.addRow("Min change area", self.blob_combo)

        self.radionorm_check = QCheckBox(
            "Radiometrically normalize brightness maps")
        self.radionorm_check.setChecked(True)
        self.radionorm_check.setToolTip(
            "Log-ratio and brightness-z only: subtract the scene-wide median "
            "so the unchanged background centers at zero. This removes the "
            "global brightness offset a whole-scene snow-state / soil-moisture "
            "shift introduces between the two acquisitions — the large red or "
            "blue washes that aren't real ground change. Assumes most of the "
            "scene is unchanged (robust to the minority that isn't). The "
            "correlation detectors are already mean-invariant, so this leaves "
            "them untouched.")
        form.addRow(self.radionorm_check)
        return box

    # ---------- Planetary Computer key (drop-down) ----------
    def _build_key_box(self):
        """A collapsible 'Planetary Computer account' panel. Sentinel-1 RTC is the
        one Planetary Computer collection this plugin uses that requires a (free)
        account subscription key to read pixels — the Sentinel-2/Landsat tab stays
        anonymous. NOT the same thing as the Planet account on the PlanetScope tab."""
        box = QgsCollapsibleGroupBox("Microsoft Planetary Computer key (optional)")
        box.setSaveCollapsedState(False)
        box.setCollapsed(True)
        self.key_box = box
        form = QFormLayout(box)

        info = QLabel(
            'No login needed — Sentinel-1 RTC works anonymously. If you have an '
            'old Microsoft Planetary Computer subscription key, storing it here '
            'raises API rate limits; otherwise leave this blank. (Unrelated to '
            'your Planet Labs account on the PlanetScope tab.)')
        info.setOpenExternalLinks(True)
        info.setWordWrap(True)
        info.setStyleSheet("QLabel { color: palette(mid); }")
        form.addRow(self.dock.help_toggle.adopt(info))     # behind "? Help"

        self.key_edit = QLineEdit(
            self.settings.value("landslide/pc_subscription_key", "", type=str))
        self.key_edit.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self.key_edit.setPlaceholderText(
            "Subscription key (or set PC_SDK_SUBSCRIPTION_KEY)")
        self.key_edit.returnPressed.connect(self._test_key)
        form.addRow("Key", self.key_edit)

        self.key_btn = QPushButton("Test && save key")
        self.key_btn.setToolTip(
            "Request a Sentinel-1 RTC access token with this key. If it works, "
            "the key is saved to QGIS settings and exported as "
            "PC_SDK_SUBSCRIPTION_KEY for the search subprocess.")
        self.key_btn.clicked.connect(self._test_key)
        form.addRow(self.key_btn)

        self.key_status = QLabel()
        self.key_status.setWordWrap(True)
        form.addRow("Status", self.key_status)
        if self._pc_key():
            self._set_key_status("Key on file (not re-tested this session).", "info")
        return box

    def _set_key_status(self, text, tone="info"):
        self.key_status.setText(text)
        self.key_status.setStyleSheet(
            f"QLabel {{ color: {STATUS_COLORS.get(tone, 'palette(mid)')}; }}")

    def _pc_key(self):
        """Subscription key from the field (if built yet), else settings, else env."""
        field = getattr(self, "key_edit", None)
        if field is not None and field.text().strip():
            return field.text().strip()
        return (self.settings.value("landslide/pc_subscription_key", "", type=str)
                or os.environ.get("PC_SDK_SUBSCRIPTION_KEY", ""))

    def _test_key(self):
        if self._key_reply is not None:
            return                       # a check is already in flight
        key = self.key_edit.text().strip()
        if not key:
            self._set_key_status("Paste your Microsoft Planetary Computer key first.", "warn")
            return
        self._set_key_status("Testing key against the token endpoint…", "info")
        self.key_btn.setEnabled(False)
        req = QNetworkRequest(QUrl(PC_TOKEN_URL))
        req.setRawHeader(b"Ocp-Apim-Subscription-Key", key.encode())
        reply = QgsNetworkAccessManager.instance().get(req)
        self._key_reply = reply
        reply.finished.connect(lambda r=reply, k=key: self._key_tested(r, k))

    def _key_tested(self, reply, key):
        if reply is not self._key_reply:
            reply.deleteLater()
            return
        self._key_reply = None
        self.key_btn.setEnabled(True)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        err = reply.error()
        reply.deleteLater()
        if err == QNetworkReply.NetworkError.NoError and status == 200:
            self._save_key(key)
            self._set_key_status("✓ Key works — saved for SAR previews.", "success")
            self.key_box.setCollapsed(True)
        elif status in (401, 403):
            self._set_key_status(
                "✗ Key rejected — check it against your Microsoft Planetary "
                "Computer account page.", "error")
        else:
            self._set_key_status(
                f"Could not verify (HTTP {status or '—'}); nothing saved. "
                "Check your connection and try again.", "error")

    def _save_key(self, key):
        self.settings.setValue("landslide/pc_subscription_key", key)
        # the planetary_computer SDK in the search subprocess reads this env var
        # to sign restricted collections (task._clean_env copies os.environ)
        os.environ["PC_SDK_SUBSCRIPTION_KEY"] = key

    # ---------- inputs ----------
    def _copy_from_main(self):
        d = self.dock
        self.lat_edit.setText(d.lat_edit.text())
        self.lon_edit.setText(d.lon_edit.text())
        self.radius_spin.setValue(d.radius_spin.value())
        self.dt_edit.setDateTime(d.dt_edit.dateTime())
        self.pre_slider.setValue(d.pre_slider.value())
        self.post_slider.setValue(d.post_slider.value())

    def _collect(self):
        """Validate inputs and build the run_single.py CLI args for a Sentinel-1
        (+ NISAR, when ticked) search-only dry-run, or return None. Reuses the
        shared Environment fields (venv python / project / output) from the dock."""
        try:
            lat = float(self.lat_edit.text().strip())
            lon = float(self.lon_edit.text().strip())
        except ValueError:
            self._warn("Enter valid numeric latitude and longitude.")
            return None
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            self._warn("Latitude must be -90..90 and longitude -180..180.")
            return None
        base_out = self.dock.results_dir()     # this project's folder once it's saved
        # own output subdir so this search.json never clashes with the other tabs'
        out = os.path.join(base_out, "sar")
        launch = self.dock.pipeline_launch()  # opens Setup if it can't run
        if launch is None:
            return None
        python, script, project = launch
        # persist the subscription key and feed it to the child so the
        # planetary_computer SDK can sign sentinel-1-rtc items
        key = self.key_edit.text().strip()
        if key:
            self._save_key(key)
        os.makedirs(out, exist_ok=True)

        when = self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm")
        args = [
            "--lat", f"{lat:.6f}", "--lon", f"{lon:.6f}",
            "--datetime", when, "--radius-km", f"{self.radius_spin.value():.2f}",
            "--pre-days", str(self.pre_slider.value()),
            "--post-days", str(self.post_slider.value()),
            # 'sar' = Sentinel-1 + NISAR; run_single drops NISAR itself when the
            # window ends before its archive starts, and says so in the notes
            "--prefer", "sar" if self.nisar_check.isChecked() else "s1",
            "--search-only", "--out", out,
        ]
        return python, script, project, out, args

    # ---------- search ----------
    def _search(self):
        c = self._collect()
        if c is None:
            return
        python, script, project, out, args = c
        self.log.clear()
        self.table.setRowCount(0)
        self._search_result = None
        # a new search = new AOI/event: drop any recorded per-geometry change maps
        # so the asc+desc merge can never combine rasters from different ground
        self._cd_results = []
        self.cd_merge_btn.setEnabled(False)
        self._cancel_nisar(forget=True)
        self._preview_pix = None
        self.preview.setText("Search, then select a scene to preview it.")
        self._clear_gallery()
        self._clear_footprints()
        self._busy(True)
        self.task = PipelineTask(python, script, project, args, out,
                                 result_name="search.json")
        self.task.logLine.connect(self._append_log)
        self.task.taskCompleted.connect(self._on_search_done)
        self.task.taskTerminated.connect(self._on_search_done)
        QgsApplication.taskManager().addTask(self.task)

    def _cancel(self):
        if self.task is not None:
            self.task.cancel()
        self._cancel_nisar()

    def _cancel_nisar(self, forget=False):
        """Stop any NISAR reads in flight. Their remaining jobs still answer
        (with 'cancelled'), so the pending counters reach zero and the buttons
        come back. `forget` (a new search) also stops listening to those
        batches, so whatever they still say about the OLD scenes is dropped."""
        t = getattr(self, "_nisar_amp_task", None)
        if t is not None:
            try:
                t.cancel()
            except RuntimeError:
                pass                      # task already deleted by the manager
        if forget:
            self._nisar_amp_batch = -1
            self._nisar_amp_task = None
            self._nisar_amp_jobs = {}
            self._nisar_raw_jobs = {}

    def _on_search_done(self):
        self._busy(False)
        task, self.task = self.task, None
        result = getattr(task, "result", None)
        if not result:
            self._append_log("Search finished with no result.")
            if task is not None and not task.isCanceled():
                from .task import failure_message
                self._warn(failure_message("The SAR search stopped without a result.",
                                           self.log.toPlainText()))
            return
        self._search_result = result
        self._fill_table(result)
        self._load_gallery(result)
        if self.footprint_check.isChecked():
            self._draw_footprints()
        for note in result.get("notes", []):
            self._append_log("note: " + note)
        npre, npost = len(result.get("pre", [])), len(result.get("post", []))
        self.map_preview_btn.setEnabled(bool(npre or npost))
        self.run_btn.setEnabled(bool(npre or npost))
        self.cd_btn.setEnabled(bool(npre and npost))
        counts, has_nisar = [], False
        for radar in (S1, NISAR):
            a = sum(1 for c in result.get("pre", []) if _sensor(c) == radar)
            b = sum(1 for c in result.get("post", []) if _sensor(c) == radar)
            has_nisar |= radar == NISAR and bool(a or b)
            if radar == S1 or a or b:
                counts.append(f"{a} pre / {b} post {radar}")
        # the Radar choice only means something once there is NISAR to choose
        self.cd_radar_combo.setEnabled(has_nisar)
        if not has_nisar:
            self.cd_radar_combo.setCurrentIndex(0)
        if has_nisar:
            how, detail = nisar_read.credentials()
            self._append_log(
                f"NISAR pixels will be read with your {detail}." if how else
                f"note: NISAR scenes found, but their pixels need a login — {detail}")
        self.iface.messageBar().pushInfo(
            "SAR", f"Found {' + '.join(counts)} scene(s) "
                   f"(no cloud filter — radar sees through cloud).")

    # ---------- default pre/post pairing (same viewing geometry) ----------
    @staticmethod
    def _gap(c):
        g = c.get("gap_days")
        return 1e9 if g is None else g

    def _covers_event(self, c):
        """Does this scene's footprint actually image the event point?

        Adjacent frames of ONE pass share track number and date but cover
        different along-track ground segments — pairing by track alone can
        star a frame whose coverage misses the event entirely and shares zero
        pixels with the other side's frame (observed: 0% overlap on a real
        pair). Scenes without footprint metadata are not excluded."""
        result = self._search_result or {}
        try:
            lat, lon = float(result.get("lat")), float(result.get("lon"))
        except (TypeError, ValueError):
            return True
        geom = self.dock._qgs_geom(c.get("geometry"))
        if geom is None or geom.isEmpty():
            return True
        return geom.contains(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))

    def _aoi_coverage(self, c):
        """Fraction (0..1) of the search-AOI box this scene's footprint fills:
        area(footprint ∩ AOI) / area(AOI), taken in the AOI's own lon/lat space
        so the box's degree anisotropy cancels. 0.0 when geometry or AOI is
        missing. Sentinel-1 IW frames are ~250 km wide, so this is usually 1.0;
        a value below it flags an edge frame that clips the search box. Reuses the
        tab's _aoi_bbox (the same box the amplitude render clips to), mirroring
        dock._aoi_coverage."""
        bbox = self._aoi_bbox()
        g = self.dock._qgs_geom(c.get("geometry"))
        if bbox is None or g is None or g.isEmpty():
            return 0.0
        minx, miny, maxx, maxy, _ = bbox
        aoi = QgsGeometry.fromRect(QgsRectangle(minx, miny, maxx, maxy))
        aoi_area = aoi.area()
        if aoi_area <= 0:
            return 0.0
        try:
            inter = g.intersection(aoi)
        except Exception:
            return 0.0
        if inter is None or inter.isEmpty():
            return 0.0
        return max(0.0, min(1.0, inter.area() / aoi_area))

    def _pair_for(self, pre_all, post_all, mode, direction=None):
        """(pre, post, note) — best matching-geometry pair, optionally restricted
        to one orbit direction ('ascending'/'descending').

        Post: the scene nearest the event (freshest look at the slide). Pre: the
        nearest pre-event scene with MATCHING geometry per `mode` — same relative
        orbit (track) preferred, since only same-geometry pairs make brightness
        change mean ground change. Falls back (with a note) when nothing on the
        pre side matches."""
        if direction is not None:
            pre_all = [c for c in pre_all if c.get("orbit_state") == direction]
            post_all = [c for c in post_all if c.get("orbit_state") == direction]
        post = min(post_all, key=self._gap) if post_all else None
        if post is None:
            return (min(pre_all, key=self._gap) if pre_all else None), None, None
        note = None
        if mode == "track":
            match = [c for c in pre_all
                     if c.get("relative_orbit") == post.get("relative_orbit")]
            if not match:  # degrade to same direction before giving up
                match = [c for c in pre_all
                         if c.get("orbit_state") == post.get("orbit_state")]
        elif mode == "direction":
            match = [c for c in pre_all
                     if c.get("orbit_state") == post.get("orbit_state")]
        else:
            match = pre_all
        if not match and pre_all and direction is None:
            match = pre_all
            note = ("no pre scene matches the post scene's orbit "
                    f"({post.get('orbit_state')} track {post.get('relative_orbit')}) "
                    "— pairing across orbits; expect geometry differences, widen "
                    "the before window for a same-track pair")
        pre = min(match, key=self._gap) if match else None
        return pre, post, note

    def _default_picks(self):
        """([(side, candidate), …], [notes]) — what a bare Preview on map renders
        and what the table stars.

        'Both geometries' previews the best same-track pair on EACH orbit
        direction (four layers): slopes lost to layover in one geometry read
        cleanly in the other, and real change should show up in both pairs. The
        other modes give a single pre/post pair (see _pair_for).

        One default PER RADAR: with NISAR in the search, the Sentinel-1 pair and
        the NISAR pair are both starred, so a bare Preview shows C-band and
        L-band side by side. Pairs never cross radars — a NISAR track number
        shares nothing with the Sentinel-1 track of the same number."""
        result = self._search_result or {}
        every = result.get("pre", []) + result.get("post", [])
        radars = [r for r in (S1, NISAR) if any(_sensor(c) == r for c in every)]
        picks, notes = [], []
        for radar in radars:
            p, n = self._default_picks_for(
                [c for c in result.get("pre", []) if _sensor(c) == radar],
                [c for c in result.get("post", []) if _sensor(c) == radar])
            picks += p
            notes += [f"{radar}: {x}" if len(radars) > 1 else x for x in n]
        return picks, notes

    def _default_picks_for(self, pre_all, post_all):
        """_default_picks for ONE radar's candidates."""
        notes = []
        # only frames that image the event point are comparable candidates —
        # adjacent same-track frames cover different ground (see _covers_event)
        pre_cov = [c for c in pre_all if self._covers_event(c)]
        post_cov = [c for c in post_all if self._covers_event(c)]
        if (pre_all and not pre_cov) or (post_all and not post_cov):
            notes.append("no scene footprint contains the event point — "
                         "pairing by time only (check the footprints overlay)")
        pre_all = pre_cov or pre_all
        post_all = post_cov or post_all
        mode = self.orbit_combo.currentData()
        picks = []
        if mode == "both":
            for direction in ("ascending", "descending"):
                pre, post, _ = self._pair_for(pre_all, post_all, "track", direction)
                if pre and post:
                    picks += [("pre", pre), ("post", post)]
                elif pre or post:
                    notes.append(f"no complete same-track {direction} pair in the "
                                 f"window — geometry skipped (widen the sliders "
                                 f"to pick it up)")
            if picks:
                return picks, notes
            mode = "track"   # neither direction pairs -> plain same-track pair
        pre, post, note = self._pair_for(pre_all, post_all, mode)
        if note:
            notes.append(note)
        picks = [(s, c) for s, c in (("pre", pre), ("post", post)) if c]
        return picks, notes

    def _on_pairing_changed(self, *_):
        if self._search_result:
            self._fill_table(self._search_result)   # re-star the default pair

    def _on_render_changed(self, *_):
        # polarization changed: refresh the gallery + preview renders
        if self._search_result:
            self._load_gallery(self._search_result)
            self._preview_selected()

    # ---------- candidate table ----------
    def _fill_table(self, result):
        pre = result.get("pre", [])
        post = result.get("post", [])
        default_picks, _notes = self._default_picks()
        # surface how the starred pair brackets the seismic event time (rec #1)
        try:
            ev = self.dt_edit.dateTime().toString("yyyy-MM-ddTHH:mm:ss")
            summary = sar_pairing.summarize(default_picks, ev)
        except Exception:
            summary = ""
        self.pair_summary.setText(("Event bracket —  " + summary.replace("\n", "\n                 "))
                                  if summary else "")
        self.pair_summary.setVisible(bool(summary))
        star = {(side, c.get("id")) for side, c in default_picks}
        rows = [("pre", c) for c in pre] + [("post", c) for c in post]
        self.table.setRowCount(len(rows))
        for r, (side, c) in enumerate(rows):
            cid = c.get("id")
            is_star = (side, cid) in star
            date = (c.get("date") or "")[:16].replace("T", " ")
            gap = "" if c.get("gap_days") is None else str(c["gap_days"])
            orbit = (c.get("orbit_state") or "")[:4]
            track = "" if c.get("relative_orbit") is None else str(c["relative_orbit"])
            # "AOI %" = how much of the search box this frame's footprint fills
            # (area of overlap ÷ AOI area), the same client-side geometry measure
            # the optical tabs use. Sentinel-1 IW frames are ~250 km wide so this
            # is usually 100; a lower value flags an along-track edge frame that
            # clips the box (and may leave the event point in the gap — see below).
            cover_frac = self._aoi_coverage(c)
            cover = f"{cover_frac*100:.0f}" if cover_frac > 0 else "—"
            marker = "★ " if is_star else "  "
            radar = "NISAR L" if _sensor(c) == NISAR else "S1 C"
            cells = [marker + side, radar, date, gap, orbit, track, cover, cid or ""]
            bg = (PRE_BG if side == "pre" else POST_BG)
            if is_star:
                bg = bg.darker(112)
            for col, val in enumerate(cells):
                item = QTableWidgetItem(val)
                item.setBackground(bg)
                item.setForeground(ROW_FG if is_star else MUTED_FG)
                if is_star:
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                self.table.setItem(r, col, item)
            # "AOI %" tooltip (col 6): the fraction of the search box with pixels,
            # with a flag when the frame clips the box but leaves the event point
            # itself outside its footprint (the pairing already demotes those).
            covers_pt = self._covers_event(c)
            cover_tip = (
                f"Footprint covers {cover}% of your search box — how much of the "
                f"AOI this frame images (radar has no cloud, so this is coverage, "
                f"not clarity). Sentinel-1 IW and NISAR frames are ~250 km wide, "
                f"so this is usually 100%; a lower value means an along-track edge "
                f"frame that clips the box."
                if cover_frac > 0 else
                "No footprint geometry reported for this scene — coverage unknown.")
            if not covers_pt:
                cover_tip += "\n⚠ Does NOT cover the event point itself."
            self.table.item(r, 6).setToolTip(cover_tip)
            self.table.item(r, 1).setToolTip(
                "NISAR — L-band (~24 cm), HH/HV, 12-day repeat; read from NASA "
                "Earthdata. Experimental here: one validated event."
                + (f"\nProduct: {c.get('product')}, frame {c.get('frame')}, "
                   f"mode {c.get('mode')}" if c.get("product") else "")
                if _sensor(c) == NISAR else
                "Sentinel-1 — C-band (~5.5 cm), VV/VH; Microsoft Planetary "
                "Computer RTC. The benchmarked radar.")
            head = self.table.item(r, 0)
            head.setData(Qt.ItemDataRole.UserRole, c.get("thumb_url"))
            head.setData(Qt.ItemDataRole.UserRole + 1, cid)
            head.setData(Qt.ItemDataRole.UserRole + 2, side)
            head.setData(Qt.ItemDataRole.UserRole + 3, c.get("polarizations"))
            # checkbox = include this scene in Preview on map. The ★ same-track
            # pair starts ticked; tick others to compare more scenes at once.
            head.setFlags(head.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            head.setCheckState(Qt.CheckState.Checked if is_star else Qt.CheckState.Unchecked)
            if is_star:
                head.setToolTip(
                    "★ The default preview pair: post = nearest scene after the "
                    "event, pre = nearest before-scene from the same track, so "
                    "both look at the slope with identical geometry.")
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

    # ---------- render URLs ----------
    def _pol_for(self, cand_pols):
        """The polarization asset to render for a scene: the combo's pick when the
        scene carries it, else the same kind — co-pol VV<->HH, cross-pol VH<->HV
        (NISAR is HH/HV over Alaska) — else the scene's first (see _match_pol)."""
        return _match_pol(self.pol_combo.currentData(), cand_pols)

    def _render_query(self, cand_pols, tif=False):
        """assets/expression + stretch query for the data API. Grayscale colormap
        for PNGs; the AOI GeoTIFF stays a single rescaled byte band (QGIS renders
        that as grayscale natively).

        dB mode maps 10*log10(γ⁰) — via natural log, the function PC's own
        Sentinel-1 render configs use (10/ln10 = 4.342944819) — onto the user's
        black/white dB range. Log display is the SAR standard: it hands the huge
        linear dynamic range back as midtones instead of crushed black/white."""
        pol = self._pol_for(cand_pols)
        if self.scale_combo.currentData() == "db":
            lo = self.db_min.value()
            hi = max(self.db_max.value(), lo + 1.0)
            expr = quote(f"4.342944819*log({pol})", safe="")
            q = (f"expression={expr}&asset_as_band=true"
                 f"&rescale={lo:g},{hi:g}&nodata=-32768")
        else:
            q = f"assets={pol}&rescale=0,{self.stretch_spin.value():g}&nodata=-32768"
        if not tif:
            q += "&colormap_name=gray"
        return q

    def _render_desc(self):
        """Human-readable render summary for labels/logs, e.g. 'dB -25–0'."""
        if self.scale_combo.currentData() == "db":
            return f"dB {self.db_min.value():g}–{self.db_max.value():g}"
        return f"γ⁰ 0–{self.stretch_spin.value():g}"

    def _with_key(self, url):
        key = self._pc_key()
        if key:
            url += ("&" if "?" in url else "?") + "subscription-key=" + key
        return url

    def _preview_url(self, cid, cand_pols, max_size=1024):
        _side, c = self._candidate_by_id(cid)
        if _sensor(c) == NISAR:
            # ASF's static browse images: anonymous, whole frame, fixed stretch —
            # there is no render service for NISAR, so the Display controls apply
            # to its map layers (rendered locally) but not to these quicklooks.
            # 100 px thumbnail for gallery tiles, the north-up browse otherwise.
            c = c or {}
            if max_size <= 512:
                return c.get("thumb_url") or c.get("browse_url")
            return c.get("browse_url") or c.get("thumb_url")
        return self._with_key(
            f"{PC_DATA_URL}/item/preview.png?collection={COLLECTION}&item={cid}"
            f"&{self._render_query(cand_pols)}&max_size={max_size}")

    # ---------- quicklook gallery ----------
    def _clear_gallery(self):
        for reply in self._gallery_replies:
            try:
                reply.abort()
            except RuntimeError:
                pass
        self._gallery_replies = []
        while self.gallery_layout.count():
            item = self.gallery_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _load_gallery(self, result):
        self._clear_gallery()
        for side in ("pre", "post"):
            cands = result.get(side, [])
            if not cands:
                continue
            self.gallery_layout.addWidget(QLabel(
                f"<b>{'Before' if side == 'pre' else 'After'}</b> ({len(cands)})"))
            host = QWidget()
            grid = QGridLayout(host)
            grid.setContentsMargins(0, 0, 0, 0)
            cols = 3
            for i, c in enumerate(cands):
                grid.addWidget(self._make_tile(c), i // cols, i % cols)
            self.gallery_layout.addWidget(host)

    def _make_tile(self, c):
        date = (c.get("date") or "")[:10]
        gap = "" if c.get("gap_days") is None else f"gap {c['gap_days']}d"
        orbit = (c.get("orbit_state") or "")[:4]
        track = "" if c.get("relative_orbit") is None else f"t{c['relative_orbit']}"
        cid = c.get("id")
        tile = QToolButton()
        tile.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        tile.setIconSize(QSize(128, 128))
        tile.setFixedWidth(150)
        tile.setAutoRaise(True)
        radar = "NISAR " if _sensor(c) == NISAR else ""
        tile.setText(f"{date}\n{radar}{orbit} {track} · {gap}")
        cover_frac = self._aoi_coverage(c)
        cover = f"AOI coverage {cover_frac*100:.0f}%" if cover_frac > 0 else "AOI coverage —"
        tip = f"{cid}\n{date}  {radar}{orbit} track {track}  {gap}\n{cover}"
        if radar:
            tip += ("\nQuicklook: ASF's browse image of the whole NISAR frame "
                    "(fixed stretch). Preview on map renders the AOI itself.")
        tile.setToolTip(tip)
        tile.clicked.connect(lambda _=False, x=cid: self._select_row_by_id(x))
        url = self._preview_url(cid, c.get("polarizations"), max_size=512) if cid else None
        if url:
            baked = (self._with_key(c["thumb_url"])
                     if c.get("thumb_url") and not radar else None)
            fb = baked if (baked and baked != url) else None
            self._fetch_tile_thumb(tile, url, fallback=fb)
        else:
            tile.setText(tile.text() + "\n(no preview)")
        return tile

    def _fetch_tile_thumb(self, tile, url, fallback=None):
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._gallery_replies.append(reply)
        reply.finished.connect(
            lambda r=reply, t=tile, fb=fallback: self._tile_thumb_loaded(r, t, fb))

    def _tile_thumb_loaded(self, reply, tile, fallback):
        if reply in self._gallery_replies:
            self._gallery_replies.remove(reply)
        ok = reply.error() == QNetworkReply.NetworkError.NoError
        data = reply.readAll()
        reply.deleteLater()
        pix = QPixmap()
        if ok and not data.isEmpty() and pix.loadFromData(data):
            try:
                tile.setIcon(QIcon(pix))
            except RuntimeError:
                pass  # tile torn down by a newer search
            return
        if fallback:   # render URL failed — try the baked thumbnail once
            self._fetch_tile_thumb(tile, fallback)
            return
        try:
            tile.setText(tile.text() + "\n(no preview)")
        except RuntimeError:
            pass

    def _select_row_by_id(self, cid):
        for r in range(self.table.rowCount()):
            head = self.table.item(r, 0)
            if head is not None and head.data(Qt.ItemDataRole.UserRole + 1) == cid:
                self.table.selectRow(r)
                return

    # ---------- preview pane ----------
    def _preview_selected(self):
        # keep the footprint overlay in sync with the selection (selected rows
        # only; all candidates when nothing is selected)
        if self.footprint_check.isChecked():
            self._draw_footprints()
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        head = self.table.item(rows[0].row(), 0)
        if head is None or not head.data(Qt.ItemDataRole.UserRole + 1):
            return
        url = self._preview_url(head.data(Qt.ItemDataRole.UserRole + 1),
                                head.data(Qt.ItemDataRole.UserRole + 3), max_size=1024)
        if not url:
            self._preview_pix = None
            self.preview.setText("No quicklook for this scene — Preview on map "
                                 "renders it over the AOI.")
            return
        _side, c = self._candidate_by_id(head.data(Qt.ItemDataRole.UserRole + 1))
        baked = (self._with_key(head.data(Qt.ItemDataRole.UserRole))
                 if head.data(Qt.ItemDataRole.UserRole) and _sensor(c) != NISAR else None)
        self._preview_fallback = baked if (baked and baked != url) else None
        self._fetch_preview(url)

    def _fetch_preview(self, url):
        self._preview_pix = None
        self.preview.setText("Loading preview…")
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._preview_reply = reply
        reply.finished.connect(lambda r=reply: self._preview_loaded(r))

    def _preview_loaded(self, reply):
        if reply is not self._preview_reply:
            reply.deleteLater()
            return
        self._preview_reply = None
        ok = reply.error() == QNetworkReply.NetworkError.NoError
        data = reply.readAll()
        reply.deleteLater()
        pix = QPixmap()
        if not ok or data.isEmpty() or not pix.loadFromData(data):
            fb = self._preview_fallback
            if fb:   # render failed — degrade to the baked thumbnail once
                self._preview_fallback = None
                self._fetch_preview(fb)
                return
            self.preview.setText("Preview unavailable for this scene.")
            return
        self._preview_fallback = None
        self._preview_pix = pix
        self._render_preview()

    def _render_preview(self):
        if self._preview_pix is None:
            return
        self.preview.setPixmap(self._preview_pix.scaled(
            max(self.preview.width(), 1), max(self.preview.height(), 1),
            Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._render_preview()

    # ---------- preview on map (grayscale AOI GeoTIFF) ----------
    def _candidate_by_id(self, cid):
        for side in ("pre", "post"):
            for c in (self._search_result or {}).get(side, []):
                if c.get("id") == cid:
                    return side, c
        return None, None

    def _labeled(self, picks):
        """[(side, candidate), …] -> [(layer label, candidate), …]."""
        out = []
        for side, c in picks:
            date = (c.get("date") or "")[:10]
            orbit = (c.get("orbit_state") or "")[:4]
            track = c.get("relative_orbit")
            pol = self._pol_for(c.get("polarizations")).upper()
            label = (f"{_tag(c)} {'before' if side == 'pre' else 'after'} {date} "
                     f"({orbit} t{track}, {pol})")
            out.append((label, c))
        return out

    def _preview_picks(self):
        """[(label, candidate), …] to render: the TICKED table rows, falling back
        to the default same-track before/after pair when nothing is ticked (see
        _default_pair). Row selection only drives the preview pane."""
        picks = []
        for r in range(self.table.rowCount()):
            head = self.table.item(r, 0)
            if head is None or head.checkState() != Qt.CheckState.Checked:
                continue
            side, c = self._candidate_by_id(head.data(Qt.ItemDataRole.UserRole + 1))
            if c:
                picks.append((side, c))
        if not picks:
            picks, notes = self._default_picks()
            for note in notes:
                self._append_log("note: " + note)
        return self._labeled(picks)

    def _preview_row_on_map(self, item):
        """Double-click a row -> quick-preview exactly that one scene (ignores ticks)."""
        head = self.table.item(item.row(), 0)
        if head is None:
            return
        side, c = self._candidate_by_id(head.data(Qt.ItemDataRole.UserRole + 1))
        if c:
            self._render_scenes(self._labeled([(side, c)]), mode="preview")

    def _aoi_bbox(self):
        """(minx, miny, maxx, maxy, radius_km) of the search AOI in lon/lat."""
        result = self._search_result or {}
        try:
            lat = float(result.get("lat"))
            lon = float(result.get("lon"))
            radius = float(result.get("params", {}).get("radius_km"))
        except (TypeError, ValueError):
            return None
        dlat = radius / 111.32
        dlon = radius / (111.32 * math.cos(math.radians(lat)))
        return (lon - dlon, lat - dlat, lon + dlon, lat + dlat, radius)

    def _preview_on_map(self):
        picks = self._preview_picks()
        if not picks:
            self._warn("Run Search first — no SAR scene to preview.")
            return
        self._render_scenes(picks, mode="preview")

    def _run_full(self):
        picks = self._preview_picks()
        if not picks:
            self._warn("Run Search first — no SAR scene to render.")
            return
        self._render_scenes(picks, mode="run")

    def _abort_tif_replies(self):
        """Abort in-flight AOI-amplitude downloads and forget them. blockSignals
        stops their finished() from decrementing the NEXT render's _tif_pending —
        a row double-click can re-enter _render_scenes mid-download, and a late
        finish would otherwise drive the counter negative and fire the completion
        handler early/twice, mixing layers from two operations."""
        for reply in list(self._tif_replies):
            try:
                reply.blockSignals(True)
                reply.abort()
                reply.deleteLater()
            except Exception:
                pass
        self._tif_replies = []

    def _render_scenes(self, picks, mode="preview"):
        """Download + load the AOI amplitude render for each (label, candidate).

        mode='preview' is the FAST coarse look: a small fixed image (PREVIEW_PX),
        no client-side smoothing, dropped in from a throwaway temp file.
        mode='run' is the full-detail render at the chosen Pixel size + median
        filter, and SAVES each GeoTIFF in the project folder (sar/amplitude) so
        it survives the session — plus the scene's raw γ⁰ on the same grid
        (sar/full, _full_path), which is all Compute change map reads. The
        folders say which is which: "SAR <pre>/<post> amplitude preview …" and
        "… amplitude full …". A quick preview replaces the previous quick
        preview only; full-detail layers stay until that scene is Run again.

        NISAR picks take the other road: no render service exists, so their
        pixels are read from the HDF5 on a background task (_start_nisar_amp)
        and stretched locally with the same Display settings. Both roads count
        down the one _tif_pending, so the batch finishes once."""
        bbox = self._aoi_bbox()
        if bbox is None:
            self._warn("Run Search first — no SAR scene to preview.")
            return
        self.dock._ensure_network_timeout()   # AOI renders can be slow when cold
        # Folder for the amplitude layers: "SAR <pre>/<post> amplitude <radius>km"
        # from the before/after dates in the picks (side read from the label
        # _labeled() built)…
        pre = post = ""
        for label, c in picks:
            d = (c.get("date") or "")[:10]
            if "before" in label:
                pre = d
            elif "after" in label:
                post = d
        # …the AOI radius and the ORBIT DIRECTION, because the dates do not
        # identify a run. Two renders of the same scene pair at different radii —
        # or, more often, the ascending and the descending render of one event,
        # which share their dates AND their radius — otherwise produce two
        # top-level folders with the SAME name, told apart only by the "(2)"
        # new_group appends, which lands on whichever was rendered second.
        minx, miny, maxx, maxy, radius = bbox
        only_nisar = all(_sensor(c) == NISAR for _label, c in picks)
        self._amp_group = lg.name("NISAR" if only_nisar else "SAR",
                                  lg.date_pair(pre, post), "amplitude",
                                  "full" if mode == "run" else "preview",
                                  lg.radius_tag(radius),
                                  lg.orbit_tag(*(c.get("orbit_state")
                                                 for _label, c in picks)))
        self._clear_preview_layers()
        if mode == "run":
            res, px = self._full_px(radius)
            k = self.smooth_combo.currentData()
            res_txt = f"{res} m px"
            # a re-run overwrites these scenes' files: take their old layers
            # off the map first, so nothing is reading a file being rewritten
            self._drop_layers_on([self._amp_save_path(c, res) for _l, c in picks])
        else:                                    # quick preview: fixed small image
            px = PREVIEW_PX
            res = max(1, round(radius * 2 * 1000 / px))   # effective, for the log
            k = 0                                         # skip smoothing for speed
            res_txt = f"~{res} m px"
        self._preview_mode = mode
        self._preview_res = res
        self._preview_smooth = k
        self._preview_saved = []
        self._raw_saved = []
        self._raw_failed = []
        smooth = f", median {k}×{k}" if k else ""
        head = "Run (full detail)" if mode == "run" else "Preview (quick)"
        self._append_log(
            f"{head}: rendering {len(picks)} amplitude scene(s) over the AOI "
            f"({self._render_desc()} grayscale, {res_txt}{smooth})…")
        self.map_preview_btn.setEnabled(False)
        self.run_btn.setEnabled(False)
        self._abort_tif_replies()    # a re-entry (row double-click while a render is
                                     # in flight) must not share this batch's counter
        self._abort_nisar_amp()
        self._preview_failed = []
        self._tif_pending = len(picks)
        nisar_picks = [(label, c) for label, c in picks if _sensor(c) == NISAR]
        for label, c in picks:
            self._append_log(f"  {label}")
            if _sensor(c) == NISAR:
                continue
            url = self._with_key(
                f"{PC_DATA_URL}/item/bbox/{minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}.tif"
                f"?collection={COLLECTION}&item={c['id']}"
                f"&{self._render_query(c.get('polarizations'), tif=True)}"
                f"&width={px}&height={px}")
            reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
            self._tif_replies.append(reply)
            reply.finished.connect(
                lambda r=reply, l=label, cand=c: self._tif_loaded(r, l, cand))
            if mode == "run":
                self._fetch_raw(label, c, (minx, miny, maxx, maxy), px)
        if nisar_picks:
            self._start_nisar_amp(nisar_picks, (minx, miny, maxx, maxy), px)

    # ---------- NISAR amplitude (background reads) ----------
    @staticmethod
    def _nisar_cache_dir():
        """Native-window cache for NISAR reads (nisar_read.read_aoi): one remote
        read per granule, polarization and AOI, however often the Pixel size or
        change-detection window changes. Raw radar data, not a result, so it
        lives in the temp dir rather than beside the project."""
        return os.path.join(tempfile.gettempdir(), "landslide_nisar_cache")

    def _nisar_auth(self, cands):
        """Point GDAL at Earthdata Login for these granules' host(s). Returns
        (how, None) or (None, why-not)."""
        how = None
        try:
            for c in cands:
                how = nisar_read.configure_auth(c.get("h5_url") or "")
        except PermissionError as e:
            return None, str(e)
        except Exception as e:                       # noqa: BLE001
            return None, f"{type(e).__name__}: {e}"
        return how, None

    def _keep_task(self, task):
        """Hold a Python reference to a running NISAR task until QGIS reports it
        over. Its run() is Python, and a QgsTask subclass collected while the
        manager still drives it is a known way to take QGIS down."""
        self._nisar_alive.append(task)

        def drop(*_args, t=task):
            if t in self._nisar_alive:
                self._nisar_alive.remove(t)
        task.taskCompleted.connect(drop)
        task.taskTerminated.connect(drop)

    def _abort_nisar_amp(self):
        """Abandon the amplitude reads of a previous Preview/Run (see
        _abort_tif_replies): cancel the task and stop listening to its batch."""
        if self._nisar_amp_task is not None:
            try:
                self._nisar_amp_task.cancel()
            except RuntimeError:
                pass
        self._nisar_amp_task = None
        self._nisar_amp_batch = -1
        self._nisar_amp_jobs = {}

    def _start_nisar_amp(self, picks, bbox, px):
        """Queue the NISAR half of a Preview/Run: each scene is read onto the
        AOI grid at `px`, stretched with the Display panel's settings into a
        byte GeoTIFF (saved like a Sentinel-1 Run, or a temp file for Preview),
        then loaded by _nisar_amp_done exactly like a downloaded render."""
        bad = [(label, c) for label, c in picks if not c.get("h5_url")]
        picks = [(label, c) for label, c in picks if c.get("h5_url")]
        for label, _c in bad:
            self._amp_failed(label, "the search listed no HTTPS file for it")
        if not picks:
            return
        how, why = self._nisar_auth([c for _l, c in picks])
        if how is None:
            self._warn("NISAR preview: " + why)
            for label, _c in picks:
                self._amp_failed(label, "no Earthdata login")
            return
        self._nisar_batch += 1
        batch = self._nisar_amp_batch = self._nisar_batch
        jobs, self._nisar_amp_jobs, self._nisar_raw_jobs = [], {}, {}
        for i, (label, c) in enumerate(picks):
            key = f"amp{i}"
            if self._preview_mode == "run":
                path = self._amp_save_path(c, self._preview_res)
            else:
                fd, path = tempfile.mkstemp(suffix=".tif", prefix="landslide_nisar_")
                os.close(fd)
            self._nisar_amp_jobs[key] = (label, c)
            jobs.append(dict(
                key=key, url=c["h5_url"], pol=self._pol_for(c.get("polarizations")),
                bbox=bbox, px=px, out_path=path, kind="display",
                cache_dir=self._nisar_cache_dir(),
                scale=self.scale_combo.currentData(), lo=self.db_min.value(),
                hi=self.db_max.value(), stretch=self.stretch_spin.value()))
            if self._preview_mode != "run":
                continue
            # the Run also keeps the raw γ⁰ for Compute change map (the
            # native window is cached, so this second read costs no download)
            final = self._full_path(c)
            if final and os.path.isfile(final):
                self._raw_saved.append(final)
                self._append_log(f"  γ⁰ for {label} already saved — reused")
                continue
            if not final:
                continue
            os.makedirs(os.path.dirname(final), exist_ok=True)
            rkey = f"raw{i}"
            self._nisar_raw_jobs[rkey] = (label, final)
            self._tif_pending += 1
            jobs.append(dict(
                key=rkey, url=c["h5_url"], pol=self._pol_for(c.get("polarizations")),
                bbox=bbox, px=px, out_path=final[:-4] + ".part.tif", kind="float",
                cache_dir=self._nisar_cache_dir()))
        self._append_log(
            f"  NISAR: reading {len(jobs)} scene(s) from NASA Earthdata ({how}) in "
            f"the background — ~10–25 s each the first time over this AOI, "
            f"instant after that")
        task = NisarReadTask(batch, jobs, "NISAR L-band amplitude")
        task.logLine.connect(self._append_log)
        task.jobDone.connect(self._nisar_amp_done)
        self._nisar_amp_task = task
        self._keep_task(task)
        QgsApplication.taskManager().addTask(task)

    def _nisar_amp_done(self, batch, key, path, err, geom=None):
        if batch != self._nisar_amp_batch:
            return                        # an abandoned Preview/Run still reporting
        if key in self._nisar_raw_jobs:
            label, final = self._nisar_raw_jobs.pop(key)
            if not self._nisar_amp_jobs and not self._nisar_raw_jobs:
                self._nisar_amp_task = None
            self._raw_done(label, final, path, err, geom)
            return
        label, cand = self._nisar_amp_jobs.pop(key, (key, {}))
        if geom:
            # a copy, so the layover fade sees this read's measured geometry
            # without the search result itself changing underneath the table
            cand = dict(cand, **{k: geom.get(k) for k in NISAR_GEOM_KEYS})
        if not self._nisar_amp_jobs and not self._nisar_raw_jobs:
            self._nisar_amp_task = None
        if path and self._amp_file_ready(path, label, cand):
            self._amp_one_done()
        else:
            self._amp_failed(label, err or "could not load the result")

    def _amp_failed(self, label, why):
        self._preview_failed.append(label)
        self._append_log(f"  could not render {label}: {why}")
        self._amp_one_done()

    def _amp_one_done(self):
        self._tif_pending -= 1
        if self._tif_pending <= 0:
            self._finish_map_preview()

    # ---------- full-detail γ⁰ (what Compute change map reads) ----------
    def _full_px(self, radius):
        """(requested m/px, grid size in px) for a full-detail render of a
        `radius` km AOI — shared by Run and Compute change map so the γ⁰ a Run
        saves is exactly the grid the change map wants. Capped at 2048 px (the
        data API's ceiling), which coarsens wide AOIs."""
        res = self.detail_combo.currentData() or 10
        return res, int(min(2048, max(128, round(radius * 2 * 1000 / res))))

    def _full_dir(self):
        """<results>/sar/full: raw γ⁰ GeoTIFFs saved by Run (full detail)."""
        return os.path.join(self.dock.results_dir(), "sar", "full")

    def _full_path(self, c, pol=None):
        """Where Run (full detail) keeps scene `c`'s raw γ⁰ for THIS AOI and
        Pixel size, or None without a search AOI. The name is readable
        (sensor/date/orbit/track/pol/res) plus a hash of scene id, pol, AOI box
        and grid size, so a different AOI or Pixel size is a different file and
        a stale one is never read as current."""
        bbox = self._aoi_bbox()
        if bbox is None:
            return None
        minx, miny, maxx, maxy, radius = bbox
        res, px = self._full_px(radius)
        pol = (pol or self._pol_for(c.get("polarizations")) or "").lower()
        key = (f"{c.get('id')}|{pol}|{minx:.5f},{miny:.5f},{maxx:.5f},{maxy:.5f}"
               f"|{px}")
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        date = (c.get("date") or "")[:10] or "undated"
        orbit = (c.get("orbit_state") or "")[:4] or "orb"
        return os.path.join(
            self._full_dir(),
            f"{_tag(c)}_{date}_{orbit}_t{c.get('relative_orbit')}_{pol.upper()}"
            f"_{res}m_{h}_g0.tif")

    def _has_full(self, c, pol=None):
        """True if scene `c` was Run in full detail at the current AOI/Pixel size."""
        p = self._full_path(c, pol)
        return bool(p) and os.path.isfile(p)

    def _drop_layers_on(self, paths):
        """Remove every map layer reading one of `paths` (before rewriting them)."""
        want = {os.path.normcase(os.path.abspath(p)) for p in paths if p}
        for lyr in list(QgsProject.instance().mapLayers().values()):
            try:
                src = lyr.source().split("|")[0]
            except (RuntimeError, AttributeError):
                continue
            if src and os.path.normcase(os.path.abspath(src)) in want:
                if lyr in self._quick_layers:
                    self._quick_layers.remove(lyr)
                lg.remove_layer(lyr)

    def _fetch_raw(self, label, c, box, px):
        """Run (full detail), Sentinel-1: save the scene's raw float γ⁰ on the
        Run's grid into the project folder — the same request Compute change map
        used to make — unless it is already there."""
        final = self._full_path(c)
        if not final:
            return
        if os.path.isfile(final):
            self._raw_saved.append(final)
            self._append_log(f"  γ⁰ for {label} already saved — reused")
            return
        minx, miny, maxx, maxy = box
        pol = self._pol_for(c.get("polarizations"))
        url = self._with_key(
            f"{PC_DATA_URL}/item/bbox/{minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}.tif"
            f"?collection={COLLECTION}&item={c['id']}"
            f"&assets={pol}&nodata=-32768&width={px}&height={px}")
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._tif_replies.append(reply)
        self._tif_pending += 1
        reply.finished.connect(
            lambda r=reply, l=label, f=final: self._raw_loaded(r, l, f))

    def _raw_loaded(self, reply, label, final):
        if reply in self._tif_replies:
            self._tif_replies.remove(reply)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        ok = reply.error() == QNetworkReply.NetworkError.NoError and status == 200
        data = bytes(reply.readAll())
        reply.deleteLater()
        part = None
        err = f"HTTP {status or '—'}"
        if ok and data:
            try:
                os.makedirs(os.path.dirname(final), exist_ok=True)
                part = final[:-4] + ".part.tif"
                with open(part, "wb") as f:
                    f.write(data)
            except OSError as e:
                part, err = None, str(e)
        self._raw_done(label, final, part, err, None)

    def _raw_done(self, label, final, part, err, geom):
        """One γ⁰ save finished (either radar). Written to a .part file and
        renamed only when complete, so an interrupted Run never leaves a file
        the change map would take for a finished one. A NISAR read's measured
        look geometry goes in a sidecar for the change map's layover fade."""
        try:
            if not part:
                raise OSError(err or "no data")
            os.replace(part, final)
            if geom:
                with open(final[:-4] + ".geom.json", "w") as f:
                    json.dump({k: geom.get(k) for k in NISAR_GEOM_KEYS}, f)
            self._raw_saved.append(final)
            self._append_log(f"  saved γ⁰ for {label} → {os.path.basename(final)}")
        except OSError as e:
            self._raw_failed.append(label)
            self._append_log(f"  could not save γ⁰ for {label} ({e}) — Compute "
                             f"change map will not be able to use it")
            if part:
                self._unlink_quiet(part)
        self._amp_one_done()

    @staticmethod
    def _unlink_quiet(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _full_geom(self, path):
        """The look geometry saved beside a NISAR γ⁰ file ({} if none)."""
        try:
            with open(path[:-4] + ".geom.json") as f:
                return {k: v for k, v in json.load(f).items() if k in NISAR_GEOM_KEYS}
        except (OSError, ValueError, AttributeError):
            return {}

    def _amp_out_dir(self):
        """Output folder for saved Run amplitude GeoTIFFs, mirroring _collect's
        search dir: <results>/sar/amplitude (dock.results_dir: the project's folder)."""
        return os.path.join(self.dock.results_dir(), "sar", "amplitude")

    def _amp_save_path(self, c, res):
        """Persistent path for a Run amplitude GeoTIFF. The filename encodes
        date/orbit/track/polarization/resolution, so re-running a scene at the
        same settings overwrites its file instead of piling up copies."""
        out = self._amp_out_dir()
        os.makedirs(out, exist_ok=True)
        date = (c.get("date") or "")[:10] or "undated"
        orbit = (c.get("orbit_state") or "")[:4] or "orb"
        track = c.get("relative_orbit")
        pol = self._pol_for(c.get("polarizations")).upper()
        return os.path.join(out, f"{_tag(c)}_{date}_{orbit}_t{track}_{pol}_{res}m.tif")

    def _tif_loaded(self, reply, label, cand):
        if reply in self._tif_replies:
            self._tif_replies.remove(reply)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        ok = reply.error() == QNetworkReply.NetworkError.NoError and status == 200
        data = bytes(reply.readAll())
        reply.deleteLater()
        path = None
        if ok and data:
            try:
                # Run saves a persistent GeoTIFF in the output folder; Preview
                # uses a throwaway temp file (fast, coarse look).
                if self._preview_mode == "run":
                    path = self._amp_save_path(cand, self._preview_res)
                    with open(path, "wb") as f:
                        f.write(data)
                else:
                    fd, path = tempfile.mkstemp(suffix=".tif",
                                                prefix="landslide_sar_")
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
            except OSError as e:
                self._append_log(f"  write failed for {label}: {e}")
                path = None
        if path and self._amp_file_ready(path, label, cand):
            self._amp_one_done()
            return
        hint = " — check the key" if status in (401, 403) else ""
        self._amp_failed(label, f"HTTP {status}{hint}")

    def _scene_of(self, c, side=""):
        """What a layer made from this radar scene shows (provenance.py): its side
        of the event from this tab's search, else from its date."""
        from . import scene_manifest as sm
        search = self._search_result or {}
        side = side or provenance.side_in(search, (c or {}).get("id"))
        if not side:
            t = sm._parse_time((c or {}).get("date"))
            ev = sm._parse_time(self.dt_edit.dateTime().toString("yyyy-MM-ddTHH:mm:ss"))
            if t is not None and ev is not None:
                side = "pre" if t < ev else "post"
        return provenance.from_candidate(
            c, side, sm._tab_search(search, cloud=False) if search else "")

    def _roles_scenes(self, roles):
        """Every scene a change map was computed from: 'post', and each 'pre<i>'."""
        return [self._scene_of(c, "post" if role == "post" else "pre")
                for role, c in (roles or {}).items() if isinstance(c, dict)]

    def _amp_file_ready(self, path, label, cand):
        """Load one amplitude GeoTIFF — a Planetary Computer render or a NISAR
        read, same from here on: optional median, optional layover fade, layer
        into the amplitude folder. True if the layer was added."""
        try:
            k = self._preview_smooth
            if k:
                self._apply_median(path, k)
            # optionally dim the layover-facing slopes (rewrites path as RGBA)
            self._apply_layover_amplitude(path, cand)
            # which scene this is, in the saved file and on its layer (provenance.py),
            # after the rewrites above so they cannot drop it
            rec = [self._scene_of(cand)]
            if self._preview_mode == "run":
                provenance.stamp(path, rec)
            lyr = QgsRasterLayer(path, label)
            if not lyr.isValid():
                return False
            provenance.set_layer(lyr, rec)
            lg.add_to_group(lyr, self._amp_group)
            self._preview_added.append(lyr)
            if self._preview_mode != "run":
                self._quick_layers.append(lyr)
            if self._preview_mode == "run":
                self._preview_saved.append(path)
                self._append_log(f"  loaded {label} → saved {os.path.basename(path)}")
            else:
                self._append_log(f"  loaded {label}")
            return True
        except OSError as e:
            self._append_log(f"  write failed for {label}: {e}")
            return False

    def _apply_median(self, path, k):
        """k×k median-filter band 1 of the downloaded AOI GeoTIFF, in place.

        Classic speckle suppression: the median kills isolated bright/dark
        pixels while preserving edges (a mean blur would smear them). Pure
        numpy — the window is gathered as k² shifted views and the median taken
        across them — since QGIS bundles numpy but not scipy. Only the data
        band is rewritten; the render's alpha/mask band (which carries the
        scene-footprint transparency) is left untouched. Best-effort: any
        failure just logs and leaves the unfiltered image."""
        try:
            import numpy as np
            from osgeo import gdal
            ds = gdal.Open(path, gdal.GA_Update)
            if ds is None:
                return
            band = ds.GetRasterBand(1)
            arr = band.ReadAsArray()
            if arr is None or arr.ndim != 2:
                return
            pad = k // 2
            padded = np.pad(arr, pad, mode="edge")
            stack = np.stack([padded[dy:dy + arr.shape[0], dx:dx + arr.shape[1]]
                              for dy in range(k) for dx in range(k)])
            med = np.median(stack, axis=0).astype(arr.dtype)
            band.WriteArray(med)
            band.FlushCache()
            ds = None
        except Exception as e:
            self._append_log(
                f"    median filter skipped ({type(e).__name__}: {e})")

    def _raise_cd_layer(self):
        """Keep the newest change maps above any amplitude preview layers.

        The change overlays live in their OWN top-level group, and a later
        Preview/Run builds a SEPARATE amplitude group that addMapLayer stacks on
        top. Raising the individual change layers within their group would not lift
        that group past the amplitude group, so hoist the whole top-level change
        group (the change layer's top-level ancestor) to the top of the tree."""
        root = QgsProject.instance().layerTreeRoot()
        moved = []
        for lyr in reversed(self._cd_last_layers):
            try:
                node = root.findLayer(lyr.id())
            except (RuntimeError, AttributeError):
                continue                  # layer was removed/deleted
            if node is None:
                continue
            # Walk up to the top-level node under root — the change GROUP, or the
            # layer itself if it sits directly under root — and move THAT to index 0.
            top = node
            while top.parent() is not None and top.parent() != root:
                top = top.parent()
            if top.parent() is None or any(top == m for m in moved):
                continue                  # detached, or this group already hoisted
            moved.append(top)
            clone = top.clone()
            root.insertChildNode(0, clone)
            root.removeChildNode(top)

    def _finish_map_preview(self):
        self.map_preview_btn.setEnabled(bool(self._search_result))
        self.run_btn.setEnabled(bool(self._search_result))
        self._raise_cd_layer()
        if self._preview_added:
            self._zoom_to_aoi()
            kind = "full-detail" if self._preview_mode == "run" else "quick"
            msg = (f"Loaded {len(self._preview_added)} {kind} SAR amplitude "
                   f"scene(s) over the AOI. Toggle the layers to compare before "
                   f"vs after.")
            if self._preview_saved:
                msg += (f" Saved {len(self._preview_saved)} GeoTIFF(s) to "
                        f"{self._amp_out_dir()}.")
            if self._raw_saved:
                msg += (f" {len(self._raw_saved)} scene(s) ready for Compute "
                        f"change map.")
            if self._raw_failed:
                msg += (f" γ⁰ could not be saved for {len(self._raw_failed)} "
                        f"scene(s) — Run them again before Compute change map.")
            if self._preview_failed:
                msg += f" {len(self._preview_failed)} scene(s) failed to load."
            self.iface.messageBar().pushInfo("SAR", msg)
        else:
            self._warn("Preview on map: no scene could be loaded.")

    def _clear_preview_layers(self):
        """Take the previous QUICK preview off the map. Full-detail layers are
        saved results and stay (a re-run of the same scene replaces its own
        layer, see _drop_layers_on)."""
        for lyr in self._quick_layers:
            lg.remove_layer(lyr)
        self._quick_layers = []
        self._preview_added = []

    def _zoom_to_aoi(self):
        bbox = self._aoi_bbox()
        if bbox is None:
            return
        minx, miny, maxx, maxy, _ = bbox
        rect = QgsRectangle(minx, miny, maxx, maxy)
        dst = self.canvas.mapSettings().destinationCrs()
        if dst.isValid() and dst.authid() != "EPSG:4326":
            try:
                rect = QgsCoordinateTransform(
                    QgsCoordinateReferenceSystem("EPSG:4326"), dst,
                    QgsProject.instance()).transformBoundingBox(rect)
            except Exception:
                pass
        self.canvas.setExtent(rect)
        self.canvas.refresh()

    # ---------- change detection (incoherent, Jung & Yun 2020) ----------
    def _cd_pick(self, requested):
        """(products, post scene, [pre scenes nearest-first]) or None (warns).

        `requested` is the list of ticked product keys (Texture/Brightness/…).

        Post = nearest after-scene (ticked table rows win); pre = the
        before-scenes on the post scene's track, nearest first. Same track =
        same RELATIVE ORBIT (t123), which is stricter than same direction: two
        ascending tracks see the same slope from different angles. It is a hard
        requirement here (unlike visual preview) because these detectors compare
        pixels, so the viewing geometry must be identical.

        Ticked before-rows are honored, but only as a preference: if the ticked
        subset is too thin for the requested products the reference stack is
        topped up from the rest of the same-track scenes (with a note) rather
        than failing — ticking rows is how you drive the *preview*, and it
        should not silently starve the multi-temporal reference.

        Each requested product is kept only if enough same-track before-scenes
        exist for it (texture needs 3, brightness/norm-diff 2, log-ratio 1);
        the rest are skipped with a note naming a lower-requirement product.
        Returns None only if NONE of the ticked products can run.

        Only one radar's scenes are considered — every list below, ticks
        included, is that radar's alone (see _cd_radar for which).

        And only scenes already rendered with Run (full detail) at the current
        AOI and Pixel size (_has_full): the change map reads their saved γ⁰,
        so it compares exactly the scenes you looked at in full, and downloads
        nothing. A ticked scene that was not Run is left out, logged."""
        result = self._search_result or {}
        radar = self._cd_radar()
        if (self.cd_radar_combo.isEnabled()
                and radar != self.cd_radar_combo.currentData()):
            # the ticks chose the other radar: say so, and let the box show it
            self._append_log(
                f"note: using {radar} — every ticked or full-detail after-scene "
                f"is {radar} "
                f"(the Radar box said {self.cd_radar_combo.currentData()}; "
                f"switched to match)")
            i = self.cd_radar_combo.findData(radar)
            if i >= 0:
                self.cd_radar_combo.setCurrentIndex(i)
        pre_all = [c for c in result.get("pre", []) if _sensor(c) == radar]
        post_all = [c for c in result.get("post", []) if _sensor(c) == radar]
        ticked_pre, ticked_post, other = [], [], 0
        for r in range(self.table.rowCount()):
            head = self.table.item(r, 0)
            if head is None or head.checkState() != Qt.CheckState.Checked:
                continue
            side, c = self._candidate_by_id(head.data(Qt.ItemDataRole.UserRole + 1))
            if c and _sensor(c) != radar:
                other += 1
            elif c:
                (ticked_pre if side == "pre" else ticked_post).append(c)
        if other:
            self._append_log(
                f"note: {other} ticked row(s) of the other radar left out — the "
                f"change map uses {radar} only (Radar, in this panel)")
        if not post_all:
            elsewhere = [c for c in result.get("post", []) if _sensor(c) != radar]
            self._warn(
                f"Change detection needs a {radar} scene AFTER the event — none in "
                f"the search window." +
                (f" The search has {len(elsewhere)} {_sensor(elsewhere[0])} "
                 f"after-scene(s): switch Radar in the Change detection panel."
                 if elsewhere else ""))
            return None
        # full-detail scenes only (see docstring)
        skipped = [c for c in ticked_pre + ticked_post if not self._has_full(c)]
        if skipped:
            self._append_log(
                f"note: {len(skipped)} ticked scene(s) not Run in full detail at "
                f"this Pixel size left out: " +
                ", ".join((c.get("date") or "")[:10] for c in skipped))
        pre_all = [c for c in pre_all if self._has_full(c)]
        post_all = [c for c in post_all if self._has_full(c)]
        ticked_pre = [c for c in ticked_pre if self._has_full(c)]
        ticked_post = [c for c in ticked_post if self._has_full(c)]
        if not post_all:
            self._warn(
                f"No {radar} after-scene has been Run in full detail at this Pixel "
                f"size ({self.detail_combo.currentData() or 10} m). Tick the after-scene and its same-track before-scene(s), "
                f"click 'Run (full detail)', then Compute change map.")
            return None
        post_pool = ticked_post or post_all
        # frames must image the event point: adjacent frames of one pass share
        # the track number but cover different ground — an off-event frame can
        # share ZERO pixels with the other side's frame (see _covers_event)
        cov = [c for c in post_pool if self._covers_event(c)]
        if cov:
            post_pool = cov
        else:
            self._append_log("note: no after-scene footprint contains the "
                             "event point — using the nearest anyway")
        need = max(CD_NEED[m] for m in requested)
        post = self._cd_post(post_pool, pre_all, need)
        track = post.get("relative_orbit")
        direction = post.get("orbit_state") or "?"
        same_track = [c for c in pre_all if c.get("relative_orbit") == track]
        cov = [c for c in same_track if self._covers_event(c)]
        off_frame = len(same_track) - len(cov)
        if cov:
            same_track = cov
        elif same_track:
            self._append_log("note: no same-track before-scene footprint "
                             "contains the event point — using nearest anyway")
            off_frame = 0
        pool = self._one_per_day(same_track, "same-track before-scene(s)")
        if not pool:
            self._warn(
                f"No before-scene on the post scene's relative orbit "
                f"(track t{track}, {direction}) has been Run in full detail at "
                f"this Pixel size — 'same track' means the same repeat orbit, not "
                f"just {direction}. Tick t{track} before-scene(s), click 'Run "
                f"(full detail)', then Compute change map.")
            return None
        # ticks steer the preview; honor them here but never let a thin tick set
        # block a product the search actually has scenes for (see docstring)
        in_pool = {c.get("id") for c in pool}
        chosen = self._one_per_day([c for c in ticked_pre
                                    if c.get("id") in in_pool])
        if ticked_pre and not chosen:
            self._append_log(
                f"note: no ticked before-scene is a usable t{track} frame — "
                f"using the same-track scenes instead")
        if chosen and len(chosen) < need:
            days = {(c.get("date") or "")[:10] for c in chosen}
            extra = [c for c in pool if (c.get("date") or "")[:10] not in days]
            if extra:
                self._append_log(
                    f"note: only {len(chosen)} ticked before-scene(s) on t{track}"
                    f" — added {len(extra)} more same-track scene(s) to the "
                    f"reference stack (the products need up to {need})")
                chosen = sorted(chosen + extra, key=self._gap)
        pre_pool = chosen or pool
        n = len(pre_pool)
        # keep each ticked product the same-track scene count can actually feed;
        # skip the rest with a note pointing at a lower-requirement detector so
        # the choice stays transparent (no silent auto-substitution)
        alt = {"mtcorr": "Norm. diff or Log-ratio", "tsint": "Log-ratio",
               "intcorr": "Log-ratio", "logratio": "more before-scenes"}
        products = []
        for m in requested:
            if n >= CD_NEED[m]:
                products.append(m)
            else:
                self._append_log(
                    f"note: {CD_NAMES[m]} needs {CD_NEED[m]} before-date(s) on "
                    f"track t{track} — only {n} Run in full detail; skipped (try "
                    f"{alt[m]}, or Run more before-scenes in full detail).")
        if not products:
            dates = ", ".join((c.get("date") or "")[:10] for c in pre_pool)
            self._append_log(
                f"Change detection stopped: the after-scene is on relative orbit "
                f"t{track} ({direction}), and only {n} before-date(s) on that "
                f"same orbit have been Run in full detail ({dates}). Scenes on the other tracks "
                f"in the table — even other {direction} ones — image these slopes "
                f"from a different angle, so they cannot be differenced pixel by "
                f"pixel." + (f" {off_frame} t{track} frame(s) were excluded: their "
                             f"footprint does not reach the event point."
                             if off_frame else ""))
            self._warn(
                f"Not enough full-detail before-scenes on the after-scene's own "
                f"repeat orbit (t{track}, {direction}): {n} date(s) Run in full "
                f"detail, and the ticked products need {need}. Run more t{track} "
                f"before-scenes in full detail, tick a lower-requirement product "
                f"(Log-ratio needs 1), or widen the before window. See the log.")
            return None
        count = (MT_MAX_PRE if any(m in ("mtcorr", "tsint") for m in products)
                 else max(CD_NEED[m] for m in products))
        return products, post, pre_pool[:count]

    def _cd_post(self, post_pool, pre_all, need):
        """Nearest after-scene, broken toward the track that can actually be
        differenced and has the freshest reference stack.

        Ordering is (after-scene DATE, staleness of the before-stack) over the
        tracks that have `need` before-DATES imaging the event point — the same
        test the reference stack is built with below, so this cannot prefer a
        track that then fails. An earlier after-date still wins outright; the
        before-stack only separates tracks that image on the same day.

        Both halves are needed, and one real event shows why. Knik-Barry is
        imaged on 2026-08-21 by t65 (ascending) AND t160 (descending), so the
        gap ties. On a 60-day before-window t65 has no usable before-scene at
        all and picking it starves every detector — that is the usability half.
        Widen the window to 150 days and t65 gains three before-dates 78-127
        days back, enough to look usable while spanning a seasonal snow change;
        t160 has the same after date with before-scenes 12-36 days back — that
        is the staleness half. Counting dates alone would pick t65 again, and so
        would sorting on gap, because t65's pass is a few hours earlier.

        Ticks still win: post_pool is already the ticked subset when the user
        ticked an after-row, and a single ticked scene is returned unchanged."""
        blind = min(post_pool, key=self._gap)
        by_track = {}
        for c in pre_all:
            if self._covers_event(c):
                by_track.setdefault(c.get("relative_orbit"), []).append(c)

        def stack(c):
            return self._one_per_day(by_track.get(c.get("relative_orbit"), []))

        def staleness(c):
            # how far back the reference stack has to reach. Only ever called
            # for a track already known to have `need` dates — the filter below
            # is the single gate, so this is allowed to index straight in.
            return self._gap(stack(c)[need - 1])

        def order(c):
            # Rank on the after-scene's DATE, not its rounded gap. Two tracks
            # imaging the same day differ only by time of day — Knik-Barry is
            # 11 days on t65 (03:35) and 12 on t160 (16:12), which is not a real
            # difference in recency, yet it is enough to stop a plain gap sort
            # from ever reaching the tie-break. Within one date the freshest
            # before-stack wins; _gap only settles the remainder.
            return ((c.get("date") or "9999")[:10], staleness(c), self._gap(c))

        usable = [c for c in post_pool if len(stack(c)) >= need]
        if not usable:
            return blind                      # the existing warning explains it
        post = min(usable, key=order)
        if post.get("id") == blind.get("id"):
            return post
        if len(stack(blind)) < need:
            why = (f"only {len(stack(blind))} of {need} before-date(s) imaging "
                   f"the event point")
        else:
            why = (f"its {need} nearest before-date(s) reach back "
                   f"{staleness(blind):.0f} days, against "
                   f"{staleness(post):.0f} days")
        self._append_log(
            f"note: the nearest after-scene is on t{blind.get('relative_orbit')} "
            f"({(blind.get('date') or '')[:10]}) — {why}. Using "
            f"t{post.get('relative_orbit')} "
            f"({(post.get('date') or '')[:10]}) instead. Tick an after-scene to "
            f"override.")
        return post

    def _one_per_day(self, cands, what=None):
        """`cands` nearest-first, one scene per acquisition day.

        Two frames from ONE acquisition (same day, same track — adjacent
        along-track scenes) are the same look at the ground, not extra temporal
        samples. A same-day reference pair would correlate near-perfectly and
        skew the multi-temporal reference distribution toward 'nothing ever
        changes', inflating false alarms. `what` names the scenes in the log
        note; pass None to collapse silently."""
        seen, out = set(), []
        for c in sorted(cands, key=self._gap):
            day = (c.get("date") or "")[:10]
            if day and day in seen:
                continue
            seen.add(day)
            out.append(c)
        if what and len(out) < len(cands):
            self._append_log(f"note: collapsed {len(cands) - len(out)} same-pass "
                             f"duplicate {what} — one scene per acquisition day")
        return out

    def _cd_radar(self):
        """The radar Compute change map runs on.

        Ticks first, as for every other pick in this panel: when the ticked
        AFTER-scenes are all one radar, that radar. Measured trap (Seaward,
        2026-10-19): with the Radar box left on NISAR, unticking every NISAR row
        still ran NISAR, and its reads failing read as 'change detection is
        broken' when Sentinel-1 was right there and ticked. The Radar box only
        breaks the tie — both radars' after-scenes ticked (the default ★ pairs)
        or none — and is Sentinel-1 until a search has offered NISAR.

        Only scenes Run in full detail count (_has_full), since those are all
        the change map can use. Measured trap (Mt. Vancouver, 2026-11-10): the
        Sentinel-1 t123 pair was Run in full detail, a NISAR after-scene was
        still ticked, the ticks picked NISAR and the run stopped with "no NISAR
        after-scene has been Run in full detail". So: ticked full-detail
        after-scenes first; else the one radar that has any full-detail
        after-scene; else the Radar box."""
        if not self.cd_radar_combo.isEnabled():
            return S1
        posts = set()
        for r in range(self.table.rowCount()):
            head = self.table.item(r, 0)
            if head is None or head.checkState() != Qt.CheckState.Checked:
                continue
            side, c = self._candidate_by_id(head.data(Qt.ItemDataRole.UserRole + 1))
            if c and side == "post" and self._has_full(c):
                posts.add(_sensor(c))
        if len(posts) == 1:
            return posts.pop()
        if not posts:
            full = {_sensor(c) for c in (self._search_result or {}).get("post", [])
                    if self._has_full(c)}
            if len(full) == 1:
                return full.pop()
        return self.cd_radar_combo.currentData() or S1

    def _cd_pol(self, cands):
        """One polarization present in EVERY scene — ratio/correlation must
        compare like with like. The display combo's choice when possible, else
        the same kind of polarization (co-pol VV -> HH for NISAR)."""
        sets = [set(p.lower() for p in (c.get("polarizations") or []))
                for c in cands]
        common = set.intersection(*sets) if sets else set()
        if not common:            # metadata absent — trust the combo choice
            return self.pol_combo.currentData()
        return _match_pol(self.pol_combo.currentData(), sorted(common))

    def _checked_products(self):
        """Ticked change-product keys, in CD_PRODUCTS order (texture first)."""
        return [k for k, cb in self.cd_product_checks.items() if cb.isChecked()]

    def _run_change_detection(self):
        if not self._search_result:
            self._warn("Run Search first — change detection uses the search "
                       "results.")
            return
        requested = self._checked_products()
        if not requested:
            self._warn("Tick at least one change product to compute "
                       "(Texture and Brightness are the recommended pair).")
            return
        picked = self._cd_pick(requested)
        if picked is None:
            return
        products, post, pres = picked
        bbox = self._aoi_bbox()
        if bbox is None:
            self._warn("Run Search first — no AOI to analyze.")
            return
        # roles: 'post' + 'pre0' (nearest before) … 'pre{n}'; pre_roles keeps
        # the nearest-first order the compute step relies on
        roles = {"post": post}
        pre_roles = []
        for i, c in enumerate(pres):
            roles[f"pre{i}"] = c
            pre_roles.append(f"pre{i}")
        pol = self._cd_pol(list(roles.values()))
        # every role's γ⁰ is the file its Run (full detail) saved — nothing is
        # downloaded here. _cd_pick only offers scenes that have one; this
        # catches a polarization other than the one they were Run at.
        paths, missing = {}, []
        for role, c in roles.items():
            path = self._full_path(c, pol)
            if path and os.path.isfile(path):
                paths[role] = path
                if _sensor(c) == NISAR:
                    # the read's measured look, onto this compute's own copy
                    # (feeds the layover fade and the merge's terrain masks)
                    geom = self._full_geom(path)
                    if geom:
                        roles[role] = dict(c, **geom)
            else:
                missing.append((c.get("date") or "")[:10])
        if missing:
            self._warn(
                f"Change detection: {', '.join(missing)} not Run in full detail "
                f"at {pol.upper()} — Run (full detail) those scenes first.")
            return
        k = self.cd_window_combo.currentData()
        minx, miny, maxx, maxy, radius = bbox
        res, px = self._full_px(radius)
        # What the render will ACTUALLY be. The 2048 cap is a hard ceiling on the
        # data API request, so past ~20 km radius at 20 m (or ~10 km at 10 m) the
        # Pixel size control stops having any effect and the grid coarsens
        # instead: a 28 km radius is 27.3 m whichever size was asked for, a 45 km
        # radius 44 m. Everything downstream that says "20 m" — the filename, the
        # log, the blob sieve's px — was quoting the request, not the result.
        eff_res = (2000.0 * radius / px) if px else float(res)
        capped = px >= 2048 and eff_res > res + 0.05
        # snapshot the Noise-reduction panel now, so tweaking it mid-download
        # can't change what this run computes
        self._cd_meta = dict(
            products=products, pol=pol, k=k, res=res, roles=roles,
            pre_roles=pre_roles,
            speckle=self.speckle_cd_combo.currentData(),
            min_area=self.blob_combo.currentData(),
            radionorm=self.radionorm_check.isChecked(),
            radius=radius, px=px, eff_res=eff_res,
            stats_only=self.cd_stats_only_check.isChecked())
        self._cd_paths = paths
        self._cd_last_layers = []
        radar = _sensor(post)
        self._append_log(
            ("Change detection — NISAR L-band, experimental (" if radar == NISAR
             else "Change detection (") +
            " + ".join(CD_NAMES[m] for m in products) +
            f", {pol.upper()}, {k}×{k} window at {eff_res:.3g} m px):")
        if capped:
            self._warn(
                f"A {radius:g} km radius will not fit at {res} m: the render is "
                f"capped at {px}×{px} pixels, so the change map comes back at "
                f"{eff_res:.3g} m per pixel, not {res} m. Every pixel-denominated "
                f"setting scales with it — the {k}×{k} window spans "
                f"{k * eff_res:.0f} m, and the min change area "
                f"{self._cd_meta['min_area'] or 0} px is "
                f"{(self._cd_meta['min_area'] or 0) * eff_res ** 2 / 1e4:.2f} ha. "
                "Reduce the radius to get the detail back.")
        spk = self._cd_meta["speckle"]
        self._append_log(
            "  filters: speckle " +
            (f"{spk[0]} {spk[1]}×{spk[1]}" if spk else "off") +
            f"; min change area {self._cd_meta['min_area'] or 'off'}"
            f"{' px' if self._cd_meta['min_area'] else ''}"
            f"; radiometric normalize "
            f"{'on' if self._cd_meta['radionorm'] else 'off'}" +
            ("; STATS ONLY (no layers)" if self._cd_meta["stats_only"] else ""))
        for role in pre_roles + ["post"]:
            c = roles[role]
            self._append_log(f"  {role}: {(c.get('date') or '')[:10]} "
                             f"t{c.get('relative_orbit')}  {c.get('id')}")
        base = (roles["pre0"].get("gap_days") or 0) + (roles["post"].get("gap_days") or 0)
        if base > 36:
            self._append_log(
                f"  note: {base} days between the compared scenes — snow-state "
                "or seasonal drift over that span can read as change")
        products_seen = {c.get("product") for c in roles.values() if c.get("product")}
        if len(products_seen) > 1:
            self._append_log(
                "  note: this stack mixes NISAR " + " and ".join(sorted(products_seen))
                + " products, which are calibrated differently — a radiometric "
                "offset between them can read as change")
        for role in pre_roles + ["post"]:
            self._append_log(f"  {role} γ⁰: {os.path.basename(paths[role])}")
        self._cd_compute()

    def _cd_compute(self):
        """Every role's saved γ⁰ is in _cd_paths: run the detectors and add the
        styled result."""
        import numpy as np
        meta = self._cd_meta or {}
        roles = meta.get("roles", {})
        self.cd_btn.setEnabled(True)
        if len(self._cd_paths) < len(roles):
            radar = _sensor(roles.get("post"))
            missing = len(roles) - len(self._cd_paths)
            if radar == NISAR:
                self._warn(
                    f"Change detection: {missing} of {len(roles)} NISAR scene(s) "
                    f"could not be read — the log says why. To use Sentinel-1 "
                    f"instead, tick a Sentinel-1 after-scene (and no NISAR one), "
                    f"or set Radar to Sentinel-1 in this panel.")
            else:
                self._warn(f"Change detection: {missing} of {len(roles)} Sentinel-1 "
                           f"scene(s) could not be downloaded — see the log.")
            return
        k = meta["k"]
        pre_roles = meta.get("pre_roles") or []
        products = meta.get("products") or []
        speckle = meta.get("speckle")
        try:
            arrs, valids, shape, gt, proj = {}, {}, None, None, None
            for role, path in self._cd_paths.items():
                arr, valid, g, p = sar_change.read_band(path)
                if shape is None:
                    shape, gt, proj = arr.shape, g, p
                elif arr.shape != shape:
                    raise ValueError(
                        f"scene grids differ ({role}: {arr.shape} vs {shape})")
                # Gap 1: speckle-filter EACH input scene before the detectors —
                # cleans the raw γ⁰ that feeds the ratio/correlation math
                if speckle:
                    kind, sk = speckle
                    arr = (sar_change.lee_filter(arr, valid, sk) if kind == "lee"
                           else sar_change.median_filter(arr, valid, sk))
                arrs[role], valids[role] = arr, valid
            self._append_log(
                "  scenes read" +
                (f", speckle-filtered ({speckle[0]} {speckle[1]}×{speckle[1]})"
                 if speckle else "") + " — computing…")
            pres = [arrs[r] for r in pre_roles]
            pvs = [valids[r] for r in pre_roles]
            outs = []
            for mkey in products:
                if mkey == "logratio":
                    out = sar_change.log_ratio(
                        pres[0], arrs["post"], pvs[0] & valids["post"], k)
                elif mkey == "intcorr":
                    # reference pair = the two before-scenes; co-event pair =
                    # the nearest before + the after scene (paper Eqs. 14-16)
                    rho_ref = sar_change.intensity_correlation(
                        pres[1], pres[0], pvs[1] & pvs[0], k)
                    rho_co = sar_change.intensity_correlation(
                        pres[0], arrs["post"], pvs[0] & valids["post"], k)
                    out = sar_change.corr_norm_diff(rho_ref, rho_co)
                elif mkey == "tsint":
                    # brightness anomaly vs the pre-stack's own distribution —
                    # the detector that SEES a uniform debris brightening,
                    # which the mean-invariant correlations are blind to
                    out = sar_change.intensity_zscore(
                        pres, arrs["post"], pvs, valids["post"], k)
                else:
                    # multi-temporal (paper §3.2.2): reference group = every
                    # before×before pair, co-event group = each before×after
                    refs, cos = [], []
                    for i in range(len(pres)):
                        for j in range(i + 1, len(pres)):
                            refs.append(sar_change.intensity_correlation(
                                pres[i], pres[j], pvs[i] & pvs[j], k))
                        cos.append(sar_change.intensity_correlation(
                            pres[i], arrs["post"], pvs[i] & valids["post"], k))
                    self._append_log(
                        f"  reference group: {len(refs)} before×before pairs; "
                        f"co-event group: {len(cos)} before×after pairs")
                    out = sar_change.multi_temporal_possibility(refs, cos)
                outs.append((mkey, out))
        except Exception as e:                       # noqa: BLE001 — surface, don't crash QGIS
            self._warn(f"Change detection failed: {type(e).__name__}: {e}")
            return
        # per-product 'anomalous' cut — the same threshold the stats below report
        # as candidates; the blob sieve keys off exactly these pixels
        SIG = {"logratio": ("abs", 3.0), "tsint": ("abs", 3.0),
               "intcorr": ("gt", 0.3), "mtcorr": ("gt", 0.8)}
        min_area = meta.get("min_area") or 0
        radionorm = meta.get("radionorm")
        stats_only = meta.get("stats_only")
        pol, track = meta["pol"].upper(), roles["post"].get("relative_orbit")
        pre_d = (roles[pre_roles[0]].get("date") or "")[:10]
        post_d = (roles["post"].get("date") or "")[:10]
        tail = f"(t{track} {pol}, {k}×{k})"
        # 'S1' / 'NISAR' leads every name, so a NISAR map is never mistaken for
        # a C-band one
        radar = _sensor(roles["post"])
        tg = _tag(roles["post"])
        # short product tag per change metric, for the layer-tree subfolder name
        CD_PRODUCT = {"logratio": "Log-ratio", "intcorr": "Int-corr",
                      "tsint": "Brightness-z", "mtcorr": "MT-corr"}
        cd_group = None                  # this compute's own folder (opened lazily)
        added = computed = 0
        for mkey, out in outs:
            if mkey == "logratio":
                label = f"{tg} change log-ratio {pre_d}→{post_d} {tail}"
            elif mkey == "intcorr":
                pre2_d = (roles[pre_roles[1]].get("date") or "")[:10]
                label = f"{tg} change int-corr {pre2_d}+{pre_d}→{post_d} {tail}"
            elif mkey == "tsint":
                label = (f"{tg} change brightness z {len(pre_roles)}×pre→"
                         f"{post_d} {tail}")
            else:
                label = (f"{tg} change MT int-corr {len(pre_roles)}×pre→"
                         f"{post_d} {tail}")

            # Gap 3: radiometric normalization — recenter the unchanged
            # background of the BRIGHTNESS maps to zero, cancelling the global
            # snow-state / soil-moisture brightness offset between the two
            # acquisitions (the correlation maps are already mean-invariant)
            if radionorm and mkey in ("logratio", "tsint"):
                f0 = out[np.isfinite(out)]
                if f0.size:
                    off = float(np.median(f0))
                    out = out - off
                    self._append_log(
                        f"  radiometric normalize: removed {off:+.2f}"
                        f"{' dB' if mkey == 'logratio' else 'σ'} global offset")

            # Gap 2: drop anomalous blobs smaller than the minimum area —
            # scattered single-pixel flags are residual speckle, not slides
            kind, thr = SIG[mkey]
            if min_area:
                sig = ((np.abs(out) > thr) if kind == "abs" else (out > thr))
                sig &= np.isfinite(out)
                before = int(sig.sum())
                # fill with each map's own 'normal' value (mtcorr centers on
                # ~0.5, the rest on 0) so cleared pixels read as no-change
                fill = 0.5 if mkey == "mtcorr" else 0.0
                out = sar_change.sieve_small_blobs(out, sig, min_area, fill=fill)
                kept = (((np.abs(out) > thr) if kind == "abs" else (out > thr))
                        & np.isfinite(out))
                self._append_log(
                    f"  min change area {min_area}px: removed "
                    f"{before - int(kept.sum())} of {before} anomalous pixel(s) "
                    f"in blobs smaller than {min_area}px")

            finite = out[np.isfinite(out)]
            cov = 100.0 * np.isfinite(out).mean() if out.size else 0.0

            if not stats_only:
                # Durable float32 export FIRST, before any display baking. The
                # layover fade writes RGBA and destroys the signed values, and a
                # tempfile does not survive the session — so the ANALYSIS product
                # is written unconditionally, under the layer's own name.
                data_path = self._cd_export_float(label, out, gt, proj, meta)
                # every scene it was computed from, in the file and on the layer
                # (provenance.py): an Nxpre stack's name does not date its pre scenes
                rec = self._roles_scenes(roles)
                provenance.stamp(data_path, rec)
                try:
                    opath = self._cd_display_path(data_path)
                    faded = self._write_change_with_fade(
                        opath, out, gt, proj,
                        roles["post"].get("orbit_state"), SIG[mkey][1], mkey,
                        radar=radar, geom=roles["post"])
                except Exception as e:               # noqa: BLE001
                    self._warn(f"Could not write {label}: {e}")
                    continue
                if faded:
                    # the RGBA copy is what the layer reads, so it carries the
                    # record too, like every other file a layer is made from
                    provenance.stamp(opath, rec)
                elif data_path:
                    # unfaded, the display copy is byte-identical to the durable
                    # one — point the layer at the durable copy instead
                    self._drop_display_copy(opath)
                    opath = data_path
                lyr = QgsRasterLayer(opath, label)
                if not lyr.isValid():
                    self._warn(f"{label}: result raster failed to load.")
                    continue
                provenance.set_layer(lyr, rec)       # opath may be the faded display copy
                if not faded:                        # RGBA (faded) is self-styled
                    self._style_cd_layer(lyr, mkey)
                if cd_group is None:
                    cd_group = lg.new_group(
                        lg.name("NISAR" if radar == NISAR else "SAR",
                                lg.date_pair(pre_d, post_d), "change",
                                lg.radius_tag(meta.get("radius")),
                                lg.orbit_tag(roles["post"].get("orbit_state"))))
                sub = lg.subgroup(cd_group, CD_PRODUCT.get(mkey, mkey))
                lg.add_to(lyr, sub)
                self._cd_last_layers.append(lyr)
                added += 1
            computed += 1
            # record this geometry's map for a later asc+desc merge (rec #5) — only
            # for real computes: stats-only asked for NO layers, and merge writes
            # layers. Keep the in-memory array (true signed values, not read_band's
            # γ⁰>0 validity) plus the keys the merge must check for commensurability:
            # shape/gt (same AOI grid) and k/pol/res (same detector settings).
            if not stats_only:
                self._cd_results.append(dict(
                    mkey=mkey, track=track, radar=radar,
                    direction=(roles["post"].get("orbit_state") or ""),
                    # the scene footprint is what fixes the incidence angle for
                    # the merge's radar-shadow mask (layover_dim.iw_incidence_deg);
                    # pre and post share a track, so either one's would do
                    footprint=roles["post"].get("geometry"),
                    # NISAR only: the look direction and incidence measured
                    # from the granule, which replace the footprint model
                    # above (None for Sentinel-1, and for an unread NISAR cube)
                    **{k: roles["post"].get(k) for k in NISAR_GEOM_KEYS},
                    out=out, gt=gt, proj=proj, shape=out.shape,
                    thr=float(SIG[mkey][1]), k=k, pol=pol, res=meta.get("res"),
                    radius=meta.get("radius"), pre_d=pre_d, post_d=post_d,
                    # the merge writes a durable raster of its own, and
                    # _cd_settings_tag has to name it after the WHOLE recipe or
                    # two runs that differ only in noise reduction overwrite each
                    # other — the same trap the tag was introduced to close
                    eff_res=meta.get("eff_res"), speckle=speckle,
                    radionorm=radionorm, min_area=min_area,
                    # its scenes, for what a merge or fill of it records
                    scenes=self._roles_scenes(roles)))
                self._cd_results = self._cd_results[-12:]
                self.cd_merge_btn.setEnabled(True)
            self._append_log(
                ("  layer added: " if not stats_only else "  computed: ") +
                f"{label} ({cov:.0f}% of AOI valid)")
            if cov < 5.0:
                self._warn(f"Change map: only {cov:.0f}% of the AOI has common "
                           "scene coverage — the compared frames barely "
                           "overlap. Turn on 'Show scene footprints' and tick "
                           "frames that cover your area of interest.")
            if not finite.size:
                continue
            # rec #2: for the signed brightness detectors, report the deposit
            # (backscatter↑) vs scar (↓) tail split so the analyst can key on the
            # fresh-debris signal (see sar_change.split_tails)
            _dep, _scar, _sm = sar_change.split_tails(out, mkey, SIG[mkey][1])
            if _sm["signed"]:
                self._append_log(
                    f"  sign split (|·|>{_sm['threshold']:.0f}): "
                    f"{_sm['n_deposit']} deposit px (backscatter↑, fresh debris) "
                    f"vs {_sm['n_scar']} scar px (↓) — favor deposit over smooth "
                    "snow/ice/bedrock; treat both as candidates over talus/vegetation")
            if mkey == "logratio":
                p2, p98 = np.percentile(finite, [2, 98])
                frac = 100.0 * (np.abs(finite) > 3.0).mean()
                self._append_log(
                    f"  spread: 2–98% = {p2:+.1f}…{p98:+.1f} dB; {frac:.1f}% "
                    "beyond ±3 dB (red = brighter after — fresh debris)")
            elif mkey == "tsint":
                p2, p98 = np.percentile(finite, [2, 98])
                frac = 100.0 * (np.abs(finite) > 3.0).mean()
                self._append_log(
                    f"  z spread: 2–98% = {p2:+.1f}σ…{p98:+.1f}σ; {frac:.1f}% "
                    "beyond ±3σ (red = brighter after — fresh debris)")
            elif mkey == "intcorr":
                p90, p99 = np.percentile(finite, [90, 99])
                frac = 100.0 * (finite > 0.3).mean()
                self._append_log(
                    f"  spread: 90% = {p90:.2f}, 99% = {p99:.2f}; {frac:.1f}% "
                    "above 0.3 (the colored candidates)")
            else:
                p90, p99 = np.percentile(finite, [90, 99])
                frac = 100.0 * (finite > 0.8).mean()
                self._append_log(
                    f"  possibility: 90% = {p90:.2f}, 99% = {p99:.2f}; "
                    f"{frac:.1f}% above 0.8 (the colored candidates — ~0.5 "
                    "is normal)")
        if stats_only:
            if computed:
                self.iface.messageBar().pushInfo(
                    "SAR", f"Computed {computed} change product(s) — stats only, "
                           "no layers added (see the Log).")
            return
        if not added:
            return
        self._zoom_to_aoi()
        self.iface.messageBar().pushInfo(
            "SAR", f"{added} change layer(s) added — colored = anomalous, "
                   "transparent = normal (per-layer stats in the Log). A "
                   "blank-looking map means 'no anomalies' — use Preview on "
                   "map for grayscale amplitude beneath. Wet snow / melt "
                   "between scenes also reads as change — verify candidates "
                   "against imagery.")

    def _style_cd_layer(self, lyr, method):
        """Pseudocolor with alpha: no-change fades out so the map shows through.

        Both brightness products (log-ratio, brightness z) share one
        convention: RED = brighter after the event (fresh debris is rougher →
        brighter), blue = darker after, transparent at no-change. The
        correlation methods get a transparent→red 'possibility' ramp — for
        the multi-temporal map anything below ~0.6 is the normal range of
        that pixel's own history, so it fades out entirely."""
        if method == "logratio":
            # log-ratio = 10·log10(pre/post): NEGATIVE means brighter after
            lo, hi = -6.0, 6.0
            stops = [(-6.0, "#b2182b", 255, "-6 dB (brighter after)"),
                     (-1.5, "#f4a582", 120, "-1.5"),
                     (0.0, "#f7f7f7", 0, "0 (no change)"),
                     (1.5, "#92c5de", 120, "+1.5"),
                     (6.0, "#2166ac", 255, "+6 dB (darker after)")]
        elif method == "tsint":
            lo, hi = -5.0, 5.0
            stops = [(-5.0, "#2166ac", 255, "-5σ (darker after)"),
                     (-2.0, "#92c5de", 120, "-2σ"),
                     (0.0, "#f7f7f7", 0, "0 (normal)"),
                     (2.0, "#f4a582", 120, "+2σ"),
                     (5.0, "#b2182b", 255, "+5σ (brighter after)")]
        elif method == "intcorr":
            lo, hi = 0.0, 0.6
            stops = [(0.0, "#ffffff", 0, "0 (unchanged)"),
                     (0.15, "#fdae61", 90, "0.15"),
                     (0.30, "#f46d43", 180, "0.30"),
                     (0.60, "#a50026", 255, "≥0.6 (strong change)")]
        else:
            lo, hi = 0.0, 1.0
            stops = [(0.0, "#ffffff", 0, "0"),
                     (0.60, "#ffffff", 0, "0.6 (normal range)"),
                     (0.80, "#fdae61", 120, "0.8"),
                     (0.90, "#f46d43", 200, "0.9"),
                     (1.00, "#a50026", 255, "1.0 (strong anomaly)")]
        items = []
        for value, color, alpha, text in stops:
            c = QColor(color)
            c.setAlpha(alpha)
            items.append(QgsColorRampShader.ColorRampItem(value, c, text))
        fn = QgsColorRampShader(lo, hi, None, Qgis.ShaderInterpolationMethod.Linear)
        fn.setColorRampItemList(items)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(fn)
        renderer = QgsSingleBandPseudoColorRenderer(lyr.dataProvider(), 1, shader)
        renderer.setClassificationMin(lo)
        renderer.setClassificationMax(hi)
        lyr.setRenderer(renderer)

    def _style_cd_confidence(self, lyr):
        """Discrete style for the asc+desc merge confidence raster: 1 recovered
        from a single orbit where the other was blind, 2 both orbits agree (high
        confidence), 3 orbits disagree (suspect); 0 (no change) fades out.

        Class 3 is where this layer earns its place: those pixels are the ones
        held out of the "agreeing only" heat map above it, so this is the only
        place on the map they can be seen at all."""
        stops = [(0.0, "#f7f7f7", 0, "0  no change"),
                 (1.0, "#fdae61", 160, "1  recovered (single orbit, other blind)"),
                 (2.0, "#b2182b", 255, "2  agreement (both orbits)"),
                 (3.0, "#762a83", 220,
                  "3  disagree (suspect) — held out of the heat map")]
        items = []
        for value, color, alpha, text in stops:
            c = QColor(color)
            c.setAlpha(alpha)
            items.append(QgsColorRampShader.ColorRampItem(value, c, text))
        fn = QgsColorRampShader(0.0, 3.0, None, Qgis.ShaderInterpolationMethod.Discrete)
        fn.setColorRampItemList(items)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(fn)
        renderer = QgsSingleBandPseudoColorRenderer(lyr.dataProvider(), 1, shader)
        renderer.setClassificationMin(0.0)
        renderer.setClassificationMax(3.0)
        lyr.setRenderer(renderer)

    # ---------- layover fade (dim the layover-facing slopes) ----------
    def _aoi_dem(self, gt, shape):
        """Copernicus GLO-30 DEM on the raster's EXACT grid, cached per
        (geotransform, shape). None if unavailable — caller then skips dimming."""
        key = (tuple(round(float(v), 6) for v in gt), tuple(shape))
        if key in self._dem_cache:
            return self._dem_cache[key]
        h, w = shape
        minx, maxy = gt[0], gt[3]
        maxx, miny = gt[0] + gt[1] * w, gt[3] + gt[5] * h
        dem = None
        try:
            self._append_log("  layover fade: fetching Copernicus DEM for the AOI…")
            dem = layover_dim.fetch_dem_on_grid(minx, miny, maxx, maxy, w, h)
            if dem is None:
                self._append_log("  layover fade: no Copernicus DEM covers this AOI")
        except Exception as e:                       # noqa: BLE001 — optional feature
            self._append_log(f"  layover fade: DEM fetch failed "
                             f"({type(e).__name__}: {e})")
        self._dem_cache[key] = dem
        return dem

    def _cd_out_dir(self):
        """Output folder for the durable float32 change rasters, mirroring
        _amp_out_dir: <results>/sar/change (dock.results_dir: the project's folder).

        "" when there is nowhere to put them (an unsaved project and neither
        Environment path set) — see dock.shared_dir for why that isn't the relative
        "out/interactive"."""
        base = self.dock.results_dir()
        return os.path.join(base, "sar", "change") if base else ""

    @staticmethod
    def _safe_name(label):
        """Layer name -> filesystem-safe basename. Kept recognisable rather than
        hashed: the file is meant to be findable by eye next to the layer it came
        from, so only the characters that cannot survive a filesystem change."""
        s = label.replace("\u2192", "_to_").replace("\u00d7", "x")
        s = re.sub(r"[^\w.+-]+", "_", s)
        return s.strip("_") or "change"

    @staticmethod
    def _cd_settings_tag(meta):
        """Compact tag for the settings that change the PIXELS but not the label.

        The layer label carries only dates, track, polarization and window k, but
        the grid and the values depend on much more, and anything left out of this
        tag is a file silently overwritten in place — with any layer already
        loaded from it then showing pixels that no longer match its name.

        RADIUS leads, because it is the only complete key for the grid. It was
        missing, and `res` did not cover for it: past the 2048-pixel render cap
        the requested resolution is ignored, so 20 km, 28 km and 45 km runs of one
        scene pair at "20 m" produced three different rasters under ONE name.
        (Measured: they all wrote
        S1_change_log-ratio_..._t116_VV_7x7_20m_lee5_rn_a8.tif.) Rounding the
        resolution alone would not do either — 27.8 km and 28.0 km radii both
        round to 27 m while covering different ground.

        The resolution that follows is the EFFECTIVE one, so the name states what
        the pixels are rather than what was asked for."""
        sp = meta.get("speckle")
        res = meta.get("eff_res") or meta.get("res")
        parts = []
        rt = lg.radius_tag(meta.get("radius"))
        if rt:
            parts.append(rt)
        parts += [f"{int(round(res))}m" if res else "nativem",
                  f"{sp[0]}{sp[1]}" if sp else "nosp"]
        if meta.get("radionorm"):
            parts.append("rn")
        if meta.get("min_area"):
            parts.append(f"a{int(meta['min_area'])}")
        return "_".join(parts)

    def _cd_export_float(self, label, out, gt, proj, meta=None):
        """Write the signed float32 change raster under the layer's own name.

        Always written, even when the layover fade is on: the fade bakes a colour
        ramp into RGBA, so true values would otherwise survive only in
        self._cd_results -- in memory, capped at 12 and cleared on the next
        Search. These files are the durable product, so a tempfile would not do.
        Returns the path, or None if the write failed (never fatal: the layer
        still loads from the temp copy)."""
        try:
            d = self._cd_out_dir()
            if not d:
                self._append_log("  not saved: save the project (its results go "
                                 "beside the .qgz), or set 'Results (unsaved projects)' "
                                 "in the Setup box, to keep change rasters")
                return None
            os.makedirs(d, exist_ok=True)
            tag = self._cd_settings_tag(meta or {})
            path = os.path.join(d, f"{self._safe_name(label)}_{tag}.tif")
            sar_change.write_gtiff(path, out, gt, proj)
            self._append_log(f"  saved: {path}")
            return path
        except Exception as e:                       # noqa: BLE001
            self._append_log("  could not save the float32 change raster: "
                             f"{type(e).__name__}: {e}")
            return None

    # the faded copies' own folder, under sar/change/ (see _cd_display_path)
    CD_DISPLAY_DIR = "display"

    @classmethod
    def _cd_display_path(cls, data_path):
        """Where a change map's display copy is written: the file its layer reads
        when the layover fade bakes the colour ramp into RGBA.

        Beside the durable float32 file, in sar/change/display/, named after it
        + "_faded". It used to be a tempfile, which QGIS marks 'temporary' and
        macOS sweeps after a few days, leaving the saved project's layer blank.
        A subfolder, because scene_manifest reads every .tif directly in
        sar/change/ as an analysis product, and a picture is not one.

        A tempfile only when there is no durable file to sit beside (an unsaved
        project with no results folder, or its write failed)."""
        if data_path:
            d = os.path.join(os.path.dirname(data_path), cls.CD_DISPLAY_DIR)
            os.makedirs(d, exist_ok=True)
            stem = os.path.splitext(os.path.basename(data_path))[0]
            return os.path.join(d, f"{stem}_faded.tif")
        fd, path = tempfile.mkstemp(suffix=".tif", prefix="landslide_change_")
        os.close(fd)
        return path

    @classmethod
    def _drop_display_copy(cls, path):
        """Remove a display copy the layer will not read (the fade dimmed nothing),
        and its display/ folder if that leaves it empty. Never fatal."""
        try:
            os.remove(path)
        except OSError:
            return
        d = os.path.dirname(path)
        if os.path.basename(d) == cls.CD_DISPLAY_DIR:
            try:
                os.rmdir(d)              # only succeeds when empty
            except OSError:
                pass

    def _write_change_with_fade(self, opath, out, gt, proj, orbit_state, thr, mkey,
                                radar=S1, geom=None):
        """Write a change raster. If the layover fade is on and a DEM is available,
        bake the pseudocolor ramp into an RGBA raster whose alpha dims the layover-
        facing steep high-anomaly pixels (QGIS renders RGBA alpha reliably, unlike a
        single-band renderer's alpha band). Returns True if an RGBA raster was
        written — the caller then does NOT apply the pseudocolor renderer.

        For NISAR the side comes from `geom` (the post scene, carrying what
        nisar_read measured — see _nisar_look); without it the fade is skipped."""
        import numpy as np
        fade, look_az = self.layover_check.isChecked(), None
        if fade and radar == NISAR:
            look_az, _inc, why = _nisar_look(geom)
            if look_az is None:
                fade = False
                self._append_log(
                    f"  layover fade: not applied to this NISAR scene — {why}. "
                    "NISAR looks LEFT, so Sentinel-1's orbit model would fade "
                    "the opposite slopes")
        if fade:
            dem = self._aoi_dem(gt, out.shape)
            if dem is not None:
                try:
                    a, meta = layover_dim.layover_alpha(
                        out, np.isfinite(out), dem, gt, orbit_state,
                        lat_hint=gt[3] + gt[5] * out.shape[0] / 2.0,
                        mode="change", thr=thr, dim=0.25, look_azimuth=look_az)
                    if meta["n_dimmed"]:
                        lo, hi, stops = CD_RAMP.get(mkey, CD_RAMP["mtcorr"])
                        rgba = sar_change.colorize(out, lo, hi, stops)
                        rgba[..., 3] *= a            # fold the layover alpha in
                        sar_change.write_rgba(
                            opath, np.clip(rgba, 0, 255).astype("uint8"), gt, proj)
                        self._append_log(f"  layover fade: {meta['note']} "
                                         f"({meta['n_dimmed']} px)")
                        return True
                except Exception as e:               # noqa: BLE001
                    self._append_log(f"  layover fade skipped: "
                                     f"{type(e).__name__}: {e}")
        sar_change.write_gtiff(opath, out, gt, proj)
        return False

    def _apply_layover_amplitude(self, path, cand):
        """In place, rewrite a grayscale amplitude GeoTIFF as RGBA whose alpha dims
        the layover-facing steep bright pixels (QGIS honors the alpha band). No-op
        unless the fade is on and a DEM is available. A NISAR scene uses the look
        direction its read measured (see _nisar_look), or is left unfaded."""
        if not self.layover_check.isChecked():
            return
        look_az = None
        if _sensor(cand) == NISAR:
            look_az, _inc, why = _nisar_look(cand)
            if look_az is None:
                self._append_log(
                    f"  layover fade: not applied to this NISAR scene — {why}. "
                    "NISAR looks LEFT, so Sentinel-1's orbit model would fade "
                    "the opposite slopes")
                return
        import numpy as np
        try:
            gray, gt, proj = sar_change.read_raster(path)
            valid = np.isfinite(gray) & (gray > 0)
            dem = self._aoi_dem(gt, gray.shape)
            if dem is None:
                return
            a, meta = layover_dim.layover_alpha(
                gray, valid, dem, gt, cand.get("orbit_state"),
                lat_hint=gt[3] + gt[5] * gray.shape[0] / 2.0,
                mode="amplitude", high_percentile=75.0, dim=0.25,
                look_azimuth=look_az)
            if not meta["n_dimmed"]:
                return
            gray_u8 = np.clip(np.nan_to_num(gray, nan=0.0), 0, 255).astype("uint8")
            sar_change.write_gray_rgba(
                path, gray_u8, layover_dim.as_alpha_band(a), gt, proj)
            self._append_log(f"  layover fade: {meta['note']} ({meta['n_dimmed']} px)")
        except Exception as e:                       # noqa: BLE001
            self._append_log(f"  layover fade skipped: {type(e).__name__}: {e}")

    def _terrain_masks(self, results, cache):
        """One mask per geometry in `results` — True where that pass could not
        see the ground, radar SHADOW or LAYOVER — or None if the DEM is
        unavailable (the merge then behaves exactly as it did before).

        The merge cannot find either on its own: `sentinel-1-rtc` leaves both
        finite and ordinary-looking, so the merge reads a blind pass as one that
        looked. Where it "saw no change" and the other pass saw a real one, the
        pixel is classed a disagreement (confidence 3), which the agreeing-only
        heat map hides; masked, the blind pass is set aside and the pixel is a
        recovery (confidence 1).

        The two have to go together. Measured on Iliamna, 97-98% of one pass's
        shadow is LAYOVER in the other — a slope steep enough to face away past
        90-θ faces the other look steeper than its θ — so a shadow mask alone
        "recovers" pixels from a pass that folded them over. With both, those
        become honest NoData (~2% of a mountain AOI, lost to Sentinel-1 from
        either side), and the real recoveries are layover pixels the other pass
        saw cleanly (77-85% of them). Blind pixels are no noisier than lit
        ground on average, but setting the blind pass aside cuts false change
        where it applies: on a quiet Iliamna pair, 8.7% -> 1.9% of the pixels
        blind to one pass, because the merge stops taking the louder of a blind
        and a seeing sample. The background left over is on ground both passes
        see, which this does not touch. See layover_dim.

        ~2-3 s per pass at a 17 km AOI, computed twice per Merge (once per
        geometry) and cached. Never fatal: a failure costs the confidence
        correction, not the merge.

        NISAR maps carry the look azimuth and incidence nisar_read measured
        from each granule (see _nisar_look), which replace the Sentinel-1
        orbit and footprint model; if any of the merged passes lacks them the
        whole merge runs unmasked, as one blind-but-unmasked pass would skew
        the confidence labels anyway."""
        r0 = results[0]
        nisar = r0.get("radar") == NISAR
        if nisar:
            why = next((_nisar_look(r)[2] for r in results
                        if _nisar_look(r)[0] is None), None)
            if why:
                self._append_log(
                    f"  shadow + layover masks: not applied to NISAR — {why}. "
                    "NISAR looks LEFT, so Sentinel-1's orbit model would mask "
                    "the opposite slopes; this merge runs unmasked")
                return None
        gt, shape = r0["gt"], r0["shape"]
        try:
            dem = self._aoi_dem(gt, shape)
        except Exception as e:                   # noqa: BLE001
            self._append_log(f"  radar shadow skipped: {type(e).__name__}: {e}")
            return None
        if dem is None:
            self._append_log("  radar shadow skipped: no DEM for this AOI, so "
                             "shadowed pixels stay in the merge")
            return None
        # the AOI centre, where the incidence is evaluated. Across a 17 km-radius
        # AOI the angle still drifts ~2 deg near-to-far range; the scar is usually
        # near the centre, which is where this number is right.
        lat_c = gt[3] + gt[5] * shape[0] / 2.0
        lon_c = gt[0] + gt[1] * shape[1] / 2.0
        masks = []
        for r in results:
            if nisar:
                # measured at the AOI centre from the granule's radarGrid
                az, inc, _why = _nisar_look(r)
                source = "from the granule's radar grid"
            else:
                # The incidence comes from THIS scene's footprint: where the AOI
                # sits across the swath swings the shadow cut from 61 deg slopes
                # (near range) to 44 deg (far range). The 39 deg constant is only
                # for a result recorded before footprints were kept, or an odd
                # footprint.
                az = None
                inc = layover_dim.iw_incidence_deg(
                    r.get("footprint"), lon_c, lat_c, r["direction"])
                source = "from the scene footprint"
                if inc is None:
                    inc, source = layover_dim.IW_INCIDENCE_DEG, "mid-swath default"
            # the look azimuth is in the key: a NISAR and a Sentinel-1 pass can
            # share a direction and an incidence while looking opposite ways
            key = (r["direction"], round(inc, 1),
                   None if az is None else round(az, 1),
                   tuple(round(float(v), 6) for v in gt), shape)
            if key not in cache:
                # a few seconds per pass on the GUI thread: say so, at least
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                try:
                    sh, smeta = layover_dim.radar_shadow(
                        dem, gt, r["direction"], incidence_deg=inc,
                        lat_hint=lat_c, look_azimuth=az)
                    lo, lmeta = layover_dim.radar_layover(
                        dem, gt, r["direction"], incidence_deg=inc,
                        lat_hint=lat_c, look_azimuth=az)
                except Exception as e:           # noqa: BLE001
                    self._append_log(
                        f"  terrain masks skipped: {type(e).__name__}: {e}")
                    return None
                finally:
                    QApplication.restoreOverrideCursor()
                cache[key] = sh | lo
                self._append_log(
                    f"  {r['direction'] or '?'} ({source}): look azimuth "
                    f"{smeta['range_azimuth']:.0f}°, {inc:.1f}° incidence — "
                    f"layover {lmeta['frac_layover']:.1%}, shadow "
                    f"{smeta['frac_shadow']:.1%} of the AOI")
            masks.append(cache[key])
        return masks

    def _merge_rule_changed(self, *_args):
        """The primary-pass choice only means something for a fill-only merge."""
        self.cd_merge_primary_combo.setEnabled(
            self.cd_merge_rule_combo.currentData() == "fill")

    def _fill_primary(self, by_prod, NAME, cache):
        """The geometry key ('ascending', 'descending', or 't<track>') that leads
        EVERY detector of this fill-only merge, or None to lead with each
        detector's first geometry.

        Decided once, from the log-ratio maps when there are any (the benchmarked
        detector), so all four detectors are led by the same pass and stay
        comparable with each other."""
        want = self.cd_merge_primary_combo.currentData() or "auto"
        mkey = "logratio" if "logratio" in by_prod else next(iter(by_prod))
        sel = by_prod[mkey]
        results = [sel[gk] for gk in sorted(sel)]
        keys = [r["direction"] or f"t{r['track']}" for r in results]
        if want in ("ascending", "descending"):
            for k in keys:
                if k.lower().startswith(want[:3]):
                    self._append_log(f"Fill-only: primary {k} (chosen by hand)")
                    return k
            self._warn(f"Fill-only: no {want} change map to lead with — choosing "
                       "automatically instead.")
        if len(results) < 2:
            self._append_log(f"Fill-only: only {keys[0]} was computed; nothing to "
                             "fill from")
            return keys[0]
        try:
            masks = self._terrain_masks(results, cache)
            idx, meta = sar_change.choose_primary(
                [r["out"] for r in results], mkey, masks)
        except Exception as e:                   # noqa: BLE001
            self._append_log(f"Fill-only: could not compare the passes "
                             f"({type(e).__name__}: {e}); leading with {keys[0]}")
            return keys[0]
        noise = ", ".join(
            f"{k} {n:.2f}" for k, n in zip(keys, meta["noise"]) if n is not None)
        cover = ", ".join(f"{k} {c:.0%}" for k, c in zip(keys, meta["coverage"]))
        self._append_log(f"Fill-only: primary {keys[idx]} — {meta['reason']} "
                         f"(median {NAME.get(mkey, mkey)} change: {noise or 'n/a'}; "
                         f"coverage: {cover})")
        return keys[idx]

    def _emit_filled(self, mkey, results, masks, primary_key, NAME, group):
        """Write and load one detector's fill-only merge: the filled change raster
        (the heat map) and its source map.
        Returns (group, added?).

        Named "S1 change <det> FILLED <primary> from <other> ... fill-<primary>"
        so a filled raster is never confused with a strongest-wins MERGED one,
        whose pixels were chosen differently."""
        keys = [r["direction"] or f"t{r['track']}" for r in results]
        p = keys.index(primary_key) if primary_key in keys else 0
        label_name = NAME.get(mkey, mkey)
        try:
            filled, source, fm = sar_change.fill_geometries(
                [r["out"] for r in results], p, masks)
        except Exception as e:                   # noqa: BLE001
            self._warn(f"Fill ({label_name}) failed: {type(e).__name__}: {e}")
            return group, False
        rp = results[p]
        # the primary's dates: nearly every pixel is its
        gt, proj, pre_d, post_d = rp["gt"], rp["proj"], rp["pre_d"], rp["post_d"]
        pdir = (rp["direction"] or f"t{rp['track']}")[:4]
        odir = "+".join(sorted({(r["direction"] or f"t{r['track']}")[:4]
                                for i, r in enumerate(results) if i != p})) or "none"
        tracks = "+".join(str(t) for t in sorted(
            {r["track"] for r in results if r.get("track") is not None}))
        tail = f"(t{tracks or '?'} {rp['pol'].upper()} fill-{pdir}, {rp['k']}×{rp['k']})"
        tg = "NISAR" if rp.get("radar") == NISAR else "S1"
        label = f"{tg} change {label_name} FILLED {pdir} from {odir} {pre_d}→{post_d} {tail}"
        slabel = f"{tg} FILLED source {pdir} from {odir} {pre_d}→{post_d} {tail}"
        total = max(1, filled.size)
        self._append_log(
            f"Fill {label_name} [primary {pdir}]: {fm['n_primary'] / total:.1%} of "
            f"the AOI from {pdir} · {fm['n_filled'] / total:.1%} filled from {odir} "
            f"· {fm['n_blind'] / total:.1%} blind to every pass (NoData)")
        if len(results) < 2:
            self._warn(f"Fill {label_name}: only one pass computed — nothing to "
                       "fill its blind spots from.")
        tag_meta = dict(radius=rp.get("radius"), eff_res=rp.get("eff_res"),
                        res=rp.get("res"), speckle=rp.get("speckle"),
                        radionorm=rp.get("radionorm"), min_area=rp.get("min_area"))
        fpath = self._cd_export_float(label, filled, gt, proj, tag_meta)
        spath = self._cd_export_float(slabel, source, gt, proj, tag_meta)
        try:
            if not fpath:                        # no Output/Project folder set
                fd, fpath = tempfile.mkstemp(suffix=".tif", prefix="landslide_fill_")
                os.close(fd)
                sar_change.write_gtiff(fpath, filled, gt, proj)
            if not spath:
                fd, spath = tempfile.mkstemp(suffix=".tif", prefix="landslide_fsrc_")
                os.close(fd)
                sar_change.write_gtiff(spath, source, gt, proj)
        except Exception as e:                   # noqa: BLE001
            self._warn(f"Could not write filled {label_name}: {e}")
            return group, False
        # made from every pass that went in: all of their scenes (provenance.py)
        rec = provenance.merged(*(r.get("scenes") for r in results))
        for p in (fpath, spath):
            provenance.stamp(p, rec)
        flyr = QgsRasterLayer(fpath, label)
        slyr = QgsRasterLayer(
            spath, f"{tg} FILLED source {pdir} from {odir} {pre_d}→{post_d}")
        if not flyr.isValid() or not slyr.isValid():
            self._warn(f"Filled {label_name}: raster failed to load.")
            return group, False
        for lyr in (flyr, slyr):
            provenance.set_layer(lyr, rec)
        self._style_cd_layer(flyr, mkey)
        self._style_fill_source(slyr, pdir, odir)
        if group is None:
            group = lg.new_group(lg.name(
                "NISAR" if rp.get("radar") == NISAR else "SAR",
                lg.date_pair(pre_d, post_d), "change filled",
                lg.radius_tag(rp.get("radius")),
                lg.orbit_tag(*(r["direction"] for r in results))))
        sub = lg.subgroup(group, label_name)
        node = lg.add_to(slyr, sub)               # source map underneath, unticked
        try:
            node.setItemVisibilityChecked(False)
        except (AttributeError, RuntimeError):
            pass
        lg.add_to(flyr, sub)                      # filled heat map on top
        self._cd_last_layers += [slyr, flyr]
        return group, True

    def _style_fill_source(self, lyr, pdir, odir):
        """Discrete style for a fill-only source map: 1 = the primary pass (left
        clear, it is most of the AOI), 2 = filled from the other pass; NoData,
        where no pass could see, stays transparent."""
        stops = [(1.0, "#f7f7f7", 0, f"1  from {pdir} (primary)"),
                 (2.0, "#fdae61", 200, f"2  filled from {odir}")]
        items = []
        for value, color, alpha, text in stops:
            c = QColor(color)
            c.setAlpha(alpha)
            items.append(QgsColorRampShader.ColorRampItem(value, c, text))
        fn = QgsColorRampShader(1.0, 2.0, None, Qgis.ShaderInterpolationMethod.Discrete)
        fn.setColorRampItemList(items)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(fn)
        renderer = QgsSingleBandPseudoColorRenderer(lyr.dataProvider(), 1, shader)
        renderer.setClassificationMin(1.0)
        renderer.setClassificationMax(2.0)
        lyr.setRenderer(renderer)

    def _merge_clicked(self):
        """Merge the most recent ascending + descending change maps of each product
        so a scar lost to layover in one viewing geometry is recovered from the
        other (report rec #5). Reads the in-memory computed arrays (true signed
        values, not read_band's γ⁰>0 validity). Degrades honestly to one geometry
        where only one pass was computed — common in this steep terrain.

        One radar at a time: Sentinel-1 maps merge with Sentinel-1 maps and
        NISAR with NISAR (_merge_geometries_action), never across — different
        wavelength, polarization and look direction, so 'the stronger pass'
        would be comparing two instruments, not two views."""
        if not self._cd_results:
            self._warn("Compute a change map first — ideally once with an "
                       "ascending after-scene and once with a descending one — "
                       "then Merge.")
            return
        rule = self.cd_merge_rule_combo.currentData() or "max"
        radars = []
        for r in reversed(self._cd_results):            # newest radar first
            if r.get("radar", S1) not in radars:
                radars.append(r.get("radar", S1))
        added = 0
        for radar in radars:
            added += self._merge_geometries_action(
                [r for r in self._cd_results if r.get("radar", S1) == radar],
                radar, rule)
        if added and rule == "fill":
            self.iface.messageBar().pushInfo(
                "SAR", f"Filled {added} product(s): one pass leads, the other only "
                "fills where it was blind. The 'source' layer shows which pixels "
                "came from where.")
        elif added:
            self.iface.messageBar().pushInfo(
                "SAR", f"Merged {added} product(s) across geometries — read the "
                "confidence layer: 2 = both orbits agree (strong), 1 = recovered "
                "from one orbit (other blind), 3 = orbits disagree and are left "
                "out of the heat map on top (the full raster is loaded unticked "
                "beneath it).")

    def _merge_geometries_action(self, cd_results, radar, rule):
        """One radar's merge (see _merge_clicked): every product's newest asc and
        desc maps, strongest-wins or fill-only per `rule`. Returns how many
        products were merged (or filled)."""
        tg = "NISAR" if radar == NISAR else "S1"
        # EXACTLY the spellings _cd_compute uses for the single-geometry layers,
        # so a merged layer is named like the layers it was merged from. They
        # used to read "brightness-z" / "MT-corr" here, which no other part of
        # the plugin says.
        NAME = {"logratio": "log-ratio", "intcorr": "int-corr",
                "tsint": "brightness z", "mtcorr": "MT int-corr"}
        # group by product, newest first; keep the latest result per orbit direction
        by_prod = {}
        for r in reversed(cd_results):
            sel = by_prod.setdefault(r["mkey"], {})
            # group by orbit direction; if the scene lacked orbit_state, fall back
            # to the track so two real geometries aren't collapsed under one key
            gk = r["direction"] or f"t{r['track']}"
            sel.setdefault(gk, r)                  # first (newest) per geometry wins
        merge_group = None
        added = 0
        # Shadow and layover are properties of (grid, orbit geometry) alone — the
        # four detectors of one merge share both, so they are computed twice per
        # Merge (once per geometry) rather than eight times.
        shadow_cache = {}
        fill_primary = (self._fill_primary(by_prod, NAME, shadow_cache)
                        if rule == "fill" else None)
        for mkey, sel in by_prod.items():
            # sorted, not dict order: the durable filename below is built from
            # results[0], and iteration order here could otherwise differ between
            # detectors of one merge run and name them after different geometries
            results = [sel[gk] for gk in sorted(sel)]
            # commensurability: 'strongest anomaly wins' only makes sense across
            # rasters on the SAME grid computed with the SAME detector settings.
            # The noise-reduction recipe and the significance threshold belong in
            # here too — they change the pixels, they are named in the durable
            # file's settings tag, and thr is what decides which pixels count as
            # anomalous in the confidence raster.
            def _grid(rr):
                return (rr["shape"], tuple(round(float(v), 6) for v in rr["gt"]),
                        rr["k"], rr["pol"], rr["res"], rr.get("thr"),
                        rr.get("speckle"), rr.get("radionorm"), rr.get("min_area"))
            if any(_grid(rr) != _grid(results[0]) for rr in results):
                self._warn(
                    f"Merge {NAME.get(mkey, mkey)}: geometries were computed with "
                    "different AOI / window / polarization / resolution / noise "
                    "reduction — recompute them with identical settings, then "
                    "merge. Skipped.")
                continue
            masks = self._terrain_masks(results, shadow_cache)
            if rule == "fill":
                merge_group, ok = self._emit_filled(
                    mkey, results, masks, fill_primary, NAME, merge_group)
                added += int(ok)
                continue
            try:
                merged, conf, meta = sar_change.merge_geometries(
                    [r["out"] for r in results], mkey, results[0]["thr"],
                    masks=masks)
            except Exception as e:               # noqa: BLE001 — surface, don't crash
                self._warn(f"Merge ({NAME.get(mkey, mkey)}) failed: "
                           f"{type(e).__name__}: {e}")
                continue
            dirs = "+".join(sorted({(r["direction"] or "?")[:4] for r in results}))
            r0 = results[0]
            gt, proj, pre_d, post_d = r0["gt"], r0["proj"], r0["pre_d"], r0["post_d"]
            self._append_log(
                f"Merge {NAME.get(mkey, mkey)} [{dirs}, "
                f"{meta['n_geometries']} geometry(ies)]: {meta['note']}")
            if meta["single_geometry"]:
                self._warn(
                    f"Merge {NAME.get(mkey, mkey)}: only one geometry available — "
                    "the opposite-facing slopes (possibly the source headscarp) "
                    "are unrecovered. Compute the other orbit direction if this "
                    "terrain has coverage.")
            else:
                self._append_log(
                    f"  recovered (single-orbit, other blind)={meta['n_single']} px · "
                    f"agree (both orbits)={meta['n_agree']} px · "
                    f"disagree/suspect={meta['n_conflict']} px")
            if "n_masked" in meta:
                self._append_log(
                    f"  shadow + layover: {meta['n_masked']} px set aside · "
                    f"{meta['n_mask_recovered']} px handed to the orbit that "
                    f"could see them · {meta['n_mask_blind']} px blind in "
                    f"every geometry (NoData — Sentinel-1 cannot see them)")
            # The tail mirrors a single-geometry layer's — "(t36 VV, 7×7)" — but
            # names EVERY track that went in, so the file becomes
            # S1_change_log-ratio_MERGED_..._to_<post>_t36+131_VV_7x7_….tif, and
            # a merged file is never confused with a single-geometry one.
            tracks = "+".join(str(t) for t in sorted(
                {r["track"] for r in results if r.get("track") is not None}))
            tail = f"(t{tracks or '?'} {r0['pol'].upper()}, {r0['k']}×{r0['k']})"
            label = (f"{tg} change {NAME.get(mkey, mkey)} MERGED {dirs} "
                     f"{pre_d}→{post_d} {tail}")
            # Durable float32 export FIRST, exactly as a single-geometry compute
            # does it. A merged raster used to exist only as a tempfile, so the
            # layer went stale when the temp dir was swept, and there was no
            # metadata beside it to date the event from.
            tag_meta = dict(radius=r0.get("radius"), eff_res=r0.get("eff_res"),
                            res=r0.get("res"), speckle=r0.get("speckle"),
                            radionorm=r0.get("radionorm"),
                            min_area=r0.get("min_area"))
            mpath = self._cd_export_float(label, merged, gt, proj, tag_meta)
            cpath = self._cd_export_float(
                f"{tg} MERGED confidence {dirs} {pre_d}→{post_d} {tail}",
                conf, gt, proj, tag_meta)
            # The heat map you READ is the agreeing-only copy: "strongest anomaly
            # wins" paints a conf-3 contradiction exactly like a real detection,
            # and over ice that is most of the AOI. The full max-pooled raster is
            # still written and still loaded — see sar_change.agreeing_only for
            # why dropping the disagreements from it was measured and rejected.
            shown, n_hidden = sar_change.agreeing_only(merged, conf)
            # NOT "S1 change ..." like every analysis product, so this filtered
            # view is never mistaken for the full raster it was cut from.
            dlabel = (f"{tg} MERGED agreeing only {NAME.get(mkey, mkey)} "
                      f"{dirs} {pre_d}→{post_d} {tail}")
            dpath = self._cd_export_float(dlabel, shown, gt, proj, tag_meta)
            try:
                if not mpath:                    # no Output/Project folder set
                    fd, mpath = tempfile.mkstemp(suffix=".tif",
                                                 prefix="landslide_merge_")
                    os.close(fd)
                    sar_change.write_gtiff(mpath, merged, gt, proj)
                if not cpath:
                    fd, cpath = tempfile.mkstemp(suffix=".tif",
                                                 prefix="landslide_conf_")
                    os.close(fd)
                    sar_change.write_gtiff(cpath, conf, gt, proj)
                if not dpath:
                    fd, dpath = tempfile.mkstemp(suffix=".tif",
                                                 prefix="landslide_agree_")
                    os.close(fd)
                    sar_change.write_gtiff(dpath, shown, gt, proj)
            except Exception as e:               # noqa: BLE001
                self._warn(f"Could not write merged {NAME.get(mkey, mkey)}: {e}")
                continue
            # made from every pass that went in: all of their scenes (provenance.py)
            rec = provenance.merged(*(r.get("scenes") for r in results))
            for p in (mpath, cpath, dpath):
                provenance.stamp(p, rec)
            mlyr = QgsRasterLayer(mpath, label)
            clyr = QgsRasterLayer(
                cpath, f"{tg} MERGED confidence {dirs} {pre_d}→{post_d}")
            dlyr = QgsRasterLayer(dpath, dlabel)
            if not mlyr.isValid() or not clyr.isValid() or not dlyr.isValid():
                self._warn(f"Merged {NAME.get(mkey, mkey)}: raster failed to load.")
                continue
            for lyr in (mlyr, clyr, dlyr):
                provenance.set_layer(lyr, rec)
            self._style_cd_layer(mlyr, mkey)
            self._style_cd_layer(dlyr, mkey)     # same ramp: only the holes differ
            self._style_cd_confidence(clyr)
            if merge_group is None:
                merge_group = lg.new_group(
                    lg.name("NISAR" if radar == NISAR else "SAR",
                            lg.date_pair(pre_d, post_d), "change merged",
                            lg.radius_tag(results[0].get("radius")),
                            lg.orbit_tag(*(r["direction"] for r in results))))
            sub = lg.subgroup(merge_group, NAME.get(mkey, mkey))
            lg.add_to(clyr, sub)          # confidence underneath
            # The full raster is LOADED but unticked: it is the unfiltered result,
            # but two near-identical heat maps drawn on top of each other is not
            # a map.
            node = lg.add_to(mlyr, sub)
            try:
                node.setItemVisibilityChecked(False)
            except (AttributeError, RuntimeError):
                pass                      # visibility is cosmetic; never fatal
            lg.add_to(dlyr, sub)          # agreeing-only heat map on top, ticked
            self._cd_last_layers += [clyr, mlyr, dlyr]
            self._append_log(
                f"  heat map shown: agreeing only ({n_hidden} disagreeing px "
                f"hidden); the full raster is loaded unticked beneath it")
            added += 1
        return added

    # ---------- scene footprints ----------
    def _on_footprint_toggle(self, checked):
        if checked:
            self._draw_footprints()
        else:
            self._clear_footprints()

    def _clear_footprints(self):
        for lyr in self._footprint_layers:
            try:
                QgsProject.instance().removeMapLayer(lyr.id())
            except (RuntimeError, AttributeError):
                pass
        self._footprint_layers = []

    def _selected_ids(self):
        """Scene ids of the currently selected table rows."""
        ids = set()
        for idx in self.table.selectionModel().selectedRows():
            head = self.table.item(idx.row(), 0)
            if head is not None and head.data(Qt.ItemDataRole.UserRole + 1):
                ids.add(head.data(Qt.ItemDataRole.UserRole + 1))
        return ids

    def _draw_footprints(self):
        """Draw footprints for the SELECTED table rows only — or for every
        candidate when nothing is selected. Redrawn on each selection change, so
        clicking a row isolates its outline instead of the full overlapping pile."""
        self._clear_footprints()
        result = self._search_result
        if not result:
            return
        sel = self._selected_ids()
        # one layer per radar and side, so NISAR's frames can be switched off
        # without losing Sentinel-1's; NISAR outlines dashed
        for (side, outline), radar in [(so, r) for r in (S1, NISAR)
                                       for so in (("pre", "0,90,200"),
                                                  ("post", "0,150,60"))]:
            cands = [c for c in result.get(side, []) if c.get("geometry")
                     and _sensor(c) == radar
                     and (not sel or c.get("id") in sel)]
            if not cands:
                continue
            lyr = QgsVectorLayer("Polygon?crs=EPSG:4326",
                                 f"{radar} footprints — {side}", "memory")
            pr = lyr.dataProvider()
            pr.addAttributes([
                QgsField("scene_id", QMetaType.Type.QString),
                QgsField("date", QMetaType.Type.QString),
                QgsField("gap_days", QMetaType.Type.Int),
                QgsField("orbit", QMetaType.Type.QString),
                QgsField("track", QMetaType.Type.Int),
            ])
            lyr.updateFields()
            feats = []
            for c in cands:
                g = self.dock._qgs_geom(c.get("geometry"))
                if g is None:
                    continue
                f = QgsFeature(lyr.fields())
                f.setGeometry(g)
                f.setAttributes([c.get("id"), c.get("date"), c.get("gap_days"),
                                 c.get("orbit_state"), c.get("relative_orbit")])
                feats.append(f)
            if not feats:
                continue
            pr.addFeatures(feats)
            lyr.updateExtents()
            sym = QgsFillSymbol.createSimple({
                "style": "no", "outline_color": outline, "outline_width": "0.6",
                "outline_style": "dash" if radar == NISAR else "solid"})
            lyr.renderer().setSymbol(sym)
            QgsProject.instance().addMapLayer(lyr)
            self._footprint_layers.append(lyr)

    # ---------- misc ----------
    def _busy(self, on):
        self.progress.setVisible(on)
        self.search_btn.setEnabled(not on)
        self.cancel_btn.setEnabled(on)
        have = bool(self._search_result and
                    (self._search_result.get("pre") or
                     self._search_result.get("post")))
        self.map_preview_btn.setEnabled((not on) and have)
        self.run_btn.setEnabled((not on) and have)
        self.cd_btn.setEnabled(
            (not on)
            and bool(self._search_result and
                     self._search_result.get("pre") and
                     self._search_result.get("post")))
        # merge is available only when idle and at least one geometry is recorded
        self.cd_merge_btn.setEnabled((not on) and bool(self._cd_results))

    def _append_log(self, line):
        self.log.appendPlainText(line)

    def _warn(self, text):
        self.iface.messageBar().pushWarning("SAR", text)

    def teardown(self):
        for attr in ("_preview_reply", "_key_reply"):
            reply = getattr(self, attr, None)
            if reply is not None:
                try:
                    reply.abort()
                except RuntimeError:
                    pass
                setattr(self, attr, None)
        for reply in self._tif_replies + self._gallery_replies:
            try:
                reply.abort()
            except RuntimeError:
                pass
        self._tif_replies = []
        self._gallery_replies = []
        if self.task is not None:
            self.task.cancel()
        self._cancel_nisar(forget=True)
