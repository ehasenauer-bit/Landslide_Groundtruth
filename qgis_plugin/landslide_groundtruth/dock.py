"""The dock panel: location pick, date, pre/post sliders, source preference, run."""
import base64
import json
import math
import os
import platform
import tempfile
from urllib.parse import quote

from qgis.PyQt.QtCore import QMetaType, Qt, QDateTime, QUrl, QUrlQuery, QSize
from qgis.PyQt.QtGui import QColor, QBrush, QPixmap, QIcon, QImage
from qgis.PyQt.QtNetwork import QNetworkRequest, QNetworkReply
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QHBoxLayout, QPushButton, QLabel,
    QLineEdit, QComboBox, QSlider, QDoubleSpinBox, QDateTimeEdit, QProgressBar,
    QPlainTextEdit, QFileDialog, QCheckBox, QTableWidget,
    QTableWidgetItem, QSplitter, QToolButton, QScrollArea, QGridLayout,
    QTabWidget, QSizePolicy,
)
from qgis.core import (Qgis, 
    QgsProject, QgsApplication, QgsRasterLayer, QgsVectorLayer, QgsSettings,
    QgsRectangle, QgsNetworkAccessManager,
    QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsField, QgsFeature, QgsGeometry, QgsPointXY, QgsFillSymbol,
    QgsMarkerSymbol,
    QgsSingleBandPseudoColorRenderer, QgsColorRampShader, QgsRasterShader,
)
from qgis.gui import (QgsDockWidget, QgsCollapsibleGroupBox,
                      QgsMapToolEmitPoint)

import numpy as np
from osgeo import gdal

from .task import PipelineTask
from . import coord_paste
from . import hdr_render
from . import layer_group as lg
from . import provenance
from .flow_layout import FlowRow
from .step_box import HelpToggle, advanced_box, step_box, tinted
from .table_fit import bound_height, fit_rows

# label -> --prefer value. PlanetScope lives in its own tab now (separate
# Data/Orders/Tiles system); this tab covers only the Planetary Computer STAC
# sources — Sentinel-2 and Landsat.
SOURCES = [
    ("Auto (Sentinel-2 → Landsat)", "auto"),
    ("Sentinel-2 (~10 m)", "s2"),
    ("Landsat (~30 m)", "landsat"),
]

# Downloadable review "scenes": (--scenes token, checkbox label, tooltip).
# Keys must match review_package.SCENE_KEYS.
#
# What a run downloads unless the user says otherwise: one picture and one
# change raster (chosen 2026-10-21). HDR is the picture — it keeps detail in
# deep shadow AND sunlit snow, where HONC's cube root flattens most of a glacier
# frame — and dBright is the change evidence. Before this it was HONC + dNDVI +
# dNDSI + dBright, and before that HONC alone, which could not answer the
# question the plugin exists to answer. dNDSI and dNDVI stay one tick away:
# dNDSI for snow and ice that dBright misses, dNDVI for the vegetated coastal
# events.
#
# swir_falsecolor is deliberately NOT here despite being excellent to look at.
# It is a single-date 3-band composite, not a change detector: it cannot be
# differenced, and PlanetScope — the primary source — has no SWIR bands at all,
# so defaulting it on does nothing on a Planet run. It stays one tick away for
# interpreting a scene by eye.
DEFAULT_SCENE = "highlight_natural"      # kept: project_state and older code read it
DEFAULT_SCENES = ("highlight_hdr", "dbright")
SCENES = [
    ("true_color", "True colour (RGB)",
     "Natural-colour red/green/blue, linear 0–0.3 stretch. The context layer and "
     "false-positive check (clearcut, burn, cloud)."),
    ("highlight_natural", "Highlight Optimized Natural Color",
     "Copernicus Browser's 'Highlight Optimized Natural Color' look: a cube-root "
     "tone curve, cbrt(0.6 × reflectance), on the true-colour bands. Lifts shadow "
     "detail and tames blown-out snow/cloud so one stretch reads across the whole "
     "scene. Sentinel Hub custom script by Marko Repše, CC BY-SA 4.0 — not a "
     "separate download, just a second rendering of the same scene."),
    ("highlight_hdr", "HDR (one global curve)",
     "The same true-colour bands as HONC, but pushed through a curve fitted to the "
     "scene — a highlight rolloff with a log shadow lift — so a frame with both "
     "deep shadow and sunlit snow keeps detail at BOTH ends, and no pixel comes out "
     "pure black or pure white on any scene. On glacier scenes it "
     "resolves noticeably more terrain than HONC inside the bright zone where the "
     "cube-root curve flattens out — which is most of the frame. It does NOT make "
     "a scar easier to spot than HONC; it makes the ground around one readable. "
     "Memory-hungry — it holds the whole AOI in float, several GB on a 20 km one — "
     "so it is the one layer that skips itself rather than failing the run when "
     "it can't fit."),
    ("false_color", "False colour (NIR-R-G)",
     "NIR-red-green: vegetation pops bright red, fresh bare scar reads dark."),
    ("swir_falsecolor", "SWIR false colour (12-11-4)",
     "SWIR2-SWIR1-Red (Sentinel-2 B12-B11-B4 / Landsat swir2-swir1-red): snow and "
     "clean ice read dark blue, fresh rock/ice-avalanche debris reads bright "
     "orange/brown — the highest-contrast combo for spotting debris on a glacier. "
     "PlanetScope has no SWIR, so this is Sentinel-2/Landsat only."),
    ("ndvi", "NDVI (pre & post)",
     "Raw NDVI before and after — the inputs behind dNDVI, for thresholding by eye."),
    ("dndvi", "NDVI change (dNDVI)",
     "pre→post NDVI change; vegetation loss is a strong negative."),
    ("dndsi", "NDSI change (dNDSI)",
     "pre→post snow-index change; new dark debris on snow/ice reads a strong "
     "negative — the debris-on-glacier signal where there's no vegetation to lose. "
     "Sentinel-2/Landsat only (needs SWIR)."),
    ("dbright", "Brightness change (dBrightness)",
     "pre→post broadband brightness/albedo change; bare rock/soil reads positive."),
]

# sensor code (from result.json) -> human-readable name shown in the run banner
SENSOR_LABEL = {
    "planet": "PlanetScope (~3 m)",
    "s2": "Sentinel-2 (~10 m)",
    "landsat": "Landsat (~30 m)",
}

# Short sensor tag for the layer-tree folder name (SENSOR_LABEL is too long there).
SENSOR_TAG = {"planet": "PlanetScope", "s2": "S2", "landsat": "Landsat"}

# Which product each run-output file is, keyed off the `kind` token review_package
# bakes into the filename. Ordered most-specific first so "dndvi" wins over "ndvi".
# The value becomes the folder's product suffix, e.g. "S2 7-20/7-21 NDVI".
CORE_PRODUCTS = [
    ("dndvi", "dNDVI"), ("dndsi", "dNDSI"), ("dbright", "dBright"),
    ("highlight", "HONC"), ("hdr", "HDR"), ("falsecolor", "False-color"),
    ("swir", "SWIR"), ("ndvi", "NDVI"), ("rgb", "TC"),
]


def _core_product(basename):
    """Product tag for a run-output filename, or '' if none matches (e.g. the
    predicted-epicentre point.gpkg, which then sits at the top level of the run's
    own folder rather than in a product subfolder)."""
    low = basename.lower()
    for token, tag in CORE_PRODUCTS:
        if f"_{token}_" in low or low.endswith("_" + token):
            return tag
    return ""


def _first_date(dates):
    """Earliest acquisition date in a side's list, for the folder name; '' if none."""
    uniq = sorted({d for d in (dates or []) if d})
    return uniq[0] if uniq else ""

# Every colour the plugin uses now lives in theme.py, named for what it means
# and with its contrast against both QGIS themes recorded. Re-exported here so
# sar_tab and planet_tab keep importing them from .dock unchanged.
from . import theme as _theme
from .theme import (            # noqa: F401  (re-exported for the other tabs)
    PRE_BG, POST_BG, ROW_FG, MUTED_FG,
    CLOUD_CLEAR, CLOUD_SOME, CLOUD_HEAVY, CLOUD_UNKNOWN,
    CLOUD_GREEN_MAX, CLOUD_AMBER_MAX, CLOUD_SNOW_MARK,
    COVER_GREEN_MIN, COVER_AMBER_MIN, cloud_color, coverage_color,
    STATUS_COLORS,
    status_css, status_text, status_html, invalid_field_css,
)

# Colour of the number in the "Cloud" column, by cloud over the AOI box: green
# clear / amber some / red heavy, grey when the per-pixel number couldn't be
# measured (footprint misses the box, or the read failed and we fell back to the
# whole-scene value shown with a ~). Darkened a touch from pure web hues so the
# text stays legible on the pale pre/post row backgrounds.
# Above this share of the AOI classed snow/ice, the SCL/QA_PIXEL cloud test can't
# be trusted: over bright glaciers the classifier routinely bins cloud tops AS
# snow (SCL 11 / QA bit 5), which the AOI-cloud count excludes, so a cloud-choked
# scene can read a falsely-clear few percent. We keep the number but mark it (❄,
# greyed) so it reads as "judge by the thumbnail", not a confident clear signal.
SNOW_UNRELIABLE_PCT = 50.0

# Planetary Computer's public asset-signing endpoint. Given a blob href it
# returns {"href": "<href>?<SAS>", "msft:expiry": ...}; the SAS token is short-
# lived, so we sign on demand at preview time rather than caching signed URLs.
PC_SIGN_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"

# Planetary Computer data API (public titiler; no SAS token needed — it signs
# blob reads server-side, same service the rendered_preview thumbnails come from).
# We use it to fetch BOTH the scene-preview image and the on-map AOI GeoTIFF from
# the raw surface-reflectance bands, so we control the stretch instead of
# inheriting a pre-baked 'visual' TCI, which clips bright snow/ice to flat white.
#
# Sentinel-2 comes back as RAW DN and is tone-mapped here by hdr_render — the same
# HDR curve as the PlanetScope tab (rolloff + tapered shadow lift, white anchored
# on the scene's bright tail), so shadowed slopes and sunlit snow both keep their
# texture. It used to be the data API's cube-root "Highlight Optimized Natural
# Color" formula, which on a same-day Denali pair kept ~30% less snow texture and
# painted MPC's un-removed +1000 BOA offset (baseline 04.00+) as a grey haze over
# every shadow. Landsat still uses that cube-root formula, server-side.
PC_DATA_URL = "https://planetarycomputer.microsoft.com/api/data/v1"
_HIGHLIGHT_FORMULA = "gamma RGB 3.0, saturation 1.2"

# Per-source render config for the data API; `query` is appended verbatim.
# `hdr` True = the query returns raw uint16 bands (+ a mask band) as GeoTIFF and the
# tone curve runs locally (hdr_render); False = the server renders a colour image.
# PlanetScope is absent: it has no single streamable COG.
#   Sentinel-2 L2A: uint16 DN = reflectance×10000, +1000 from baseline 04.00 on
#     (hdr_render.s2_boa_offset removes it per scene).
#   Landsat C2 L2: SR carries scale/offset (r = DN×2.75e-5 − 0.2); unscale=true so
#     the rescale below is in reflectance units (0..1/0.6). Tune it if Landsat
#     scenes read too dark/bright.
HIGHLIGHT_RENDER = {
    "Sentinel-2": {
        "collection": "sentinel-2-l2a",
        "query": "assets=B04&assets=B03&assets=B02&nodata=0",
        "hdr": True,
    },
    "Landsat": {
        "collection": "landsat-c2-l2",
        "query": ("assets=red&assets=green&assets=blue&unscale=true"
                  f"&color_formula={quote(_HIGHLIGHT_FORMULA)}"
                  "&rescale=0,1.6667&nodata=0"),
        "hdr": False,
    },
}
# sources renderable on the map / in the gallery via the data API (preview order)
STREAMABLE = ("Sentinel-2", "Landsat")

# QGIS network-request timeout (ms) while previewing PC tiler layers: the on-
# demand tiler can be slow to render the first tiles of a fresh scene, and the
# 60 s default aborts them ("Network request … timed out"). 3 minutes.
NETWORK_TIMEOUT_MS = 180000

# NASA Earthdata (URS) login, modelled on the qgis-nasa-earthdata-plugin settings
# tab. We validate a username/password with a Basic-auth GET to the URS token API
# (200 = valid, 401/403 = bad) and, on success, persist them to ~/.netrc + the
# EARTHDATA_* env vars — the exact form earthaccess / rasterio / the run subprocess
# read automatically. URS host is the machine name used in the .netrc entry.
EARTHDATA_TOKENS_URL = "https://urs.earthdata.nasa.gov/api/users/tokens"
EARTHDATA_HOST = "urs.earthdata.nasa.gov"
EARTHDATA_REGISTER_URL = "https://urs.earthdata.nasa.gov/"

# Responsive text: the dock rescales its base font with its own size so the panel
# stays readable whether it's a cramped side dock or a large floating window. The
# scale is the geometric mean of the width/height ratios vs this baseline (so both
# dimensions contribute — a change in the aspect ratio still moves it), clamped to
# [MIN, MAX] so text never becomes unreadably small or cartoonishly large.
FONT_BASE_W, FONT_BASE_H = 380, 720
FONT_SCALE_MIN, FONT_SCALE_MAX = 0.8, 1.5



def _change_kind(name):
    """Which change product a layer filename is, or '' — drives the colour ramp.

    Order matters: 'dndsi' must be tested before 'dndvi' would ever match a
    substring of it, and both before the looser checks."""
    n = (name or "").lower()
    for key in ("dbright", "dndsi", "dndvi"):
        if key in n:
            return key
    return ""


def count_dates(rows):
    """Distinct acquisition dates among candidate rows, per source. A Sentinel-2
    pass over the search box is 2-3 MGRS tile rows of one date (see
    imagery._group_passes), so the row count alone overstates the dates."""
    return len({(c.get("source"), (c.get("date") or "")[:10]) for c in rows})


def search_summary(result):
    """The message-bar line for a finished Sentinel-2 / Landsat search: scenes and
    dates found per side, then how many scenes the window held that are not listed
    (search.json 'withheld', summed over sources and sides; the Log carries the
    per-side lines from imagery._withheld_notes). Those used to reach only the Log,
    and a side that filled said nothing at all (2026-11-20 audit)."""
    pre, post = result.get("pre", []), result.get("post", [])
    msg = (f"Found {len(pre)} pre / {len(post)} post candidate scenes on "
           f"{count_dates(pre)} / {count_dates(post)} dates (no orders placed).")
    w = result.get("withheld") or []
    hidden = sum(r.get("hidden", 0) for r in w)
    far = sum(r.get("unlisted", 0) for r in w)
    if hidden or far:
        caps = {r.get("cap") for r in w if r.get("hidden")}
        than = f" than {caps.pop():.0f}%" if len(caps) == 1 else ""
        parts = ([f"{hidden} cloudier{than}"] if hidden else []) + (
            [f"{far} farther from the event"] if far else [])
        msg += (" Not listed: " + ", ".join(parts)
                + " (the Log says which side and why).")
    return msg


class LandslideDock(QgsDockWidget):
    def __init__(self, iface):
        super().__init__("Landslide Ground-Truthing")
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.task = None
        self.settings = QgsSettings()
        # One switch for every tab's "? Help" button (step_box.HelpToggle).
        self.help_toggle = HelpToggle(self.settings)
        self.detection = None        # the seismic record; see detection.py
        from collections import deque
        self._log_tail = deque(maxlen=80)   # for report_failure
        self._ed_reply = None        # in-flight Earthdata credential-check request
        self._preview_reply = None   # in-flight thumbnail request (if any)
        self._preview_pix = None     # last loaded preview, kept for rescaling
        self._preview_fallback = None  # baked thumb to retry if a render URL fails
        self._search_result = None   # last Search/Preview result (for map preview)
        self._search_sig = None      # inputs the current table was searched under
        self._run_radius = None      # search radius the in-flight Run used (group name)
        self._sign_replies = []      # in-flight COG-signing requests
        self._sign_pending = 0       # signs still outstanding this preview
        self._tif_replies = []       # in-flight AOI-GeoTIFF downloads
        self._tif_pending = 0        # AOI downloads still outstanding this preview
        self._tif_fallbacks = []     # (label, cog_url) whose AOI render failed
        self._hdr_raw = []           # (label, raw_path, offset, cog_url) awaiting HDR
        self._preview_added = []     # raster layers added by the current preview
        self._preview_tmpfiles = []  # temp GeoTIFFs backing those layers (to unlink)
        self._preview_failed = []    # labels that failed to sign/load
        self._gdal_tuned = False     # GDAL /vsicurl options set once
        self._gallery_replies = []   # in-flight quicklook-thumbnail requests
        self._footprint_layers = []  # scene-footprint vector layers on the map
        # baseline font the responsive rescaling is measured from (point size if
        # the theme uses one, else pixel size); _last_font_scale guards against
        # re-applying an unchanged size on every resize tick.
        base_font = self.font()
        self._base_font_pt = base_font.pointSizeF()
        self._base_font_px = base_font.pixelSize()
        self._last_font_scale = None
        self.setWidget(self._wrap_scrollable(self._build_dock()))
        self._init_project_state()
        self._init_results_dir()

    # ---------- per-project persistence ----------
    def _init_project_state(self):
        """Bind the dock's inputs to the CURRENT QGIS project, so every project
        keeps its own AOI/date/options (see project_state.py). Restores straight
        away because the dock is usually opened after the project, then follows
        the project signals: written into the .qgz as it saves, read back when
        another project is opened, reset to defaults on File > New."""
        from .project_state import ProjectState
        self.project_state = ProjectState(self)
        project = QgsProject.instance()
        project.writeProject.connect(self.project_state.save)
        project.readProject.connect(self.project_state.restore)
        project.cleared.connect(self.project_state.restore)
        self.project_state.restore()

    def _wrap_scrollable(self, inner):
        """Put the whole dock inside a scroll area so the panel can always be read
        top-to-bottom and left-to-right, even when the docked area is smaller than
        the content (narrow side dock, small screen, many stacked controls).

        setWidgetResizable(True) lets the content fill the viewport when there's
        room; a minimum width forces a HORIZONTAL scrollbar (rather than crushing
        the form/table) once the dock is narrower than that, and the VERTICAL
        scrollbar appears whenever the stacked controls are taller than the dock."""
        inner.setMinimumWidth(360)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setWidget(inner)
        return scroll

    # ---------- top-level layout: shared Environment + tabbed sources ----------
    def _build_dock(self):
        """Shared Setup header over a QTabWidget: a Sentinel-2/Landsat tab
        (the Planetary Computer STAC pipeline) and a PlanetScope tab (Planet's own
        Data/Orders/Tiles system). Setup is shared because every imagery tab
        launches the SAME pipeline subprocess (pipeline_launch)."""
        from .gegd_tab import GegdTab
        from .planet_tab import PlanetTab
        from .sar_tab import SarTab
        from .viewer3d_tab import Viewer3DTab
        from .volume_tab import VolumeTab
        container = QWidget()
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        # Tinted by workflow step (theme.STEP_TINTS): setup grey, inputs violet.
        outer.addWidget(tinted("setup", self._build_env_box()))
        outer.addWidget(tinted("inputs", self._build_detection_box()))

        tabs = QTabWidget()
        tabs.addTab(self._build_ui(), "Sentinel-2 / Landsat")
        self.planet_tab = PlanetTab(self)
        tabs.addTab(self.planet_tab, "PlanetScope")
        # Maxar/Vantor VHR through NGA's GEGD Pro: catalog search + streamed strips,
        # keyed by the user's own API key (gegd_auth), so no venv subprocess.
        self.gegd_tab = GegdTab(self)
        tabs.addTab(self.gegd_tab, "Maxar VHR (GEGD)")
        self.sar_tab = SarTab(self)
        tabs.addTab(self.sar_tab, "SAR")
        self.viewer3d_tab = Viewer3DTab(self)
        tabs.addTab(self.viewer3d_tab, "3D viewer")
        # The one tab that consumes the review step's output rather than
        # producing imagery: it measures the polygon you digitized and converts
        # scar area to volume. Runs entirely in-process — no venv subprocess.
        self.volume_tab = VolumeTab(self)
        tabs.addTab(self.volume_tab, "Volume from area")
        outer.addWidget(tabs, 1)
        return container

    def _build_env_box(self):
        """Setup: install the imagery tools once (environment.py), or use your own.

        This is a HARD GATE: the Sentinel-2/Landsat, PlanetScope, SAR and 3D
        DEM-fetch searches refuse to run until it passes (env_gate), and the first
        click a new user makes (the 3D tab's pre-selected "Auto-fetch a DEM")
        lands on one of them. So it opens itself until the tools can run, says up
        front what works without it and what the install costs, and does the
        install itself — one button, a progress bar, Cancel — instead of asking
        for a venv path a plugin-repository user has never heard of.

        "Use my own Python" keeps the old behaviour for a developer checkout:
        a filled-in Python wins over the managed install (pipeline_python)."""
        from . import environment
        env = QgsCollapsibleGroupBox("Setup — imagery tools")
        env.setSaveCollapsedState(False)
        self.env_box = env          # tabs call env_box.setCollapsed(False) to point here
        v = QVBoxLayout(env)
        intro = QLabel(
            "Sentinel-2/Landsat, PlanetScope, SAR and the 3D viewer's DEM download "
            "run in a separate Python that the plugin installs once: about "
            f"{environment.DOWNLOAD_MB} MB to download, "
            f"{environment.DISK_GB:.1f} GB on disk, usually under 10 minutes. "
            "Volume, Maxar VHR (with a GEGD key) and the 3D viewer on a DEM "
            "you load work without it.")
        intro.setWordWrap(True)
        v.addWidget(intro)
        # live status: says whether the tools can run right now, instead of
        # making the user press Search to find out.
        self.env_status = QLabel()
        self.env_status.setWordWrap(True)
        v.addWidget(self.env_status)

        self.setup_btn = QPushButton("Install imagery tools")
        f = self.setup_btn.font(); f.setBold(True); self.setup_btn.setFont(f)
        self.setup_btn.setToolTip(
            "Downloads uv (Astral's Python installer), a private Python "
            f"{environment.PYTHON_VERSION} and the pinned imagery packages into "
            f"{environment.data_dir()}. Nothing is installed into QGIS itself, "
            "and Remove deletes all of it.")
        self.setup_btn.clicked.connect(self._start_setup)
        self.setup_cancel_btn = QPushButton("Cancel")
        self.setup_cancel_btn.setToolTip("Stop the install. Nothing half-installed "
                                         "is left marked as ready.")
        self.setup_cancel_btn.clicked.connect(self._cancel_setup)
        self.setup_remove_btn = QPushButton("Remove…")
        self.setup_remove_btn.setToolTip(
            f"Delete the installed imagery tools ({environment.data_dir()}). Your "
            "results are not touched; you can install again at any time.")
        self.setup_remove_btn.clicked.connect(self._remove_setup)
        row = FlowRow()
        for b in (self.setup_btn, self.setup_cancel_btn, self.setup_remove_btn):
            row.addWidget(b)
        v.addWidget(row)
        self.setup_progress = QProgressBar()
        self.setup_progress.setRange(0, 100)
        v.addWidget(self.setup_progress)
        self.setup_log = QPlainTextEdit()
        self.setup_log.setReadOnly(True)
        self.setup_log.setMaximumHeight(140)
        self.setup_log.setPlaceholderText("Install log")
        v.addWidget(self.setup_log)
        self._setup_task = None

        self.python_edit = QLineEdit(self.settings.value(
            "landslide/python", "", type=str))
        self.project_edit = QLineEdit(self.settings.value(
            "landslide/project", "", type=str))
        self.out_edit = QLineEdit(self.settings.value(
            "landslide/out", "", type=str))
        adv = QgsCollapsibleGroupBox("Use my own Python (advanced)")
        adv.setSaveCollapsedState(False)
        self.env_adv_box = adv
        af = QFormLayout(adv)
        rows = (
            (af, "Python for the imagery tools", self.python_edit, self._pick_python,
             "leave blank to use the imagery tools installed above",
             "Only for running the pipeline from your own environment, e.g. a "
             "development checkout: the python program inside that venv — "
             "'python3' in venv/bin (macOS/Linux) or python.exe in venv\\Scripts "
             "(Windows). When this is filled in it is used instead of the "
             "installed imagery tools."),
            (af, "Folder with the imagery tools", self.project_edit, self._pick_project,
             "leave blank to use the scripts that come with the plugin",
             "A folder containing run_single.py (a checkout of the repository) to "
             "run instead of the copy shipped with the plugin."),
        )
        of = QFormLayout()
        rows += (
            (of, "Results (unsaved projects)", self.out_edit, self._pick_out,
             "leave blank for Documents/Landslide Ground-Truthing",
             "A SAVED project keeps every tab's results — PlanetScope, Sentinel-2/"
             "Landsat, SAR, volume, 3D — in its own folder, beside its "
             ".qgz, so switching projects switches the files with it. This folder "
             "is used only until the project is saved."),
        )
        for form, label, edit, picker, placeholder, tip in rows:
            edit.setPlaceholderText(placeholder)
            edit.setToolTip(tip)
            edit.textChanged.connect(self._refresh_env_status)
            edit.textChanged.connect(self._save_settings)
            line = QHBoxLayout()
            line.addWidget(edit)
            btn = QPushButton("Browse…")
            btn.setToolTip("Choose " + label[0].lower() + label[1:])
            btn.clicked.connect(picker)
            line.addWidget(btn)
            form.addRow(label, line)
        adv.setCollapsed(not (self.python_edit.text().strip()
                              or self.project_edit.text().strip()))
        # Where results land right now — this project's folder once it's saved (see
        # results_dir), so the field above only matters until then.
        self.results_label = QLabel()
        self.results_label.setWordWrap(True)
        self.results_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        of.addRow("Results now go to", self.results_label)
        v.addLayout(of)
        v.addWidget(adv)
        self._refresh_env_status()
        # Opens itself until the tools can run. setSaveCollapsedState(False) means
        # the collapse state is recomputed every session, so a configured user
        # still gets it out of the way and an unconfigured one cannot miss it.
        env.setCollapsed(self._env_ok()[0])
        return env

    # ---------- which Python runs the pipeline ----------
    def pipeline_python(self):
        """The user's own Python when one is set (advanced), else the installed one."""
        from . import environment
        return self.python_edit.text().strip() or environment.env_python()

    def pipeline_dir(self):
        """The folder holding run_single.py: the user's own (advanced), else the
        scripts shipped with the plugin."""
        from . import environment
        return self.project_edit.text().strip() or environment.bundled_pipeline_dir()

    def pipeline_launch(self):
        """(python, script, cwd) for a run_single.py subprocess, or None.

        None means the tools can't run yet; env_gate has already said why and
        opened the Setup box, so a caller just returns."""
        if not self.env_gate():
            return None
        d = self.pipeline_dir()
        return self.pipeline_python(), os.path.join(d, "run_single.py"), d

    def _env_ok(self):
        """(ok, message) for whatever will run the pipeline.

        Own Python set: check it the old way, in the order the fields are filled
        in, so the message names the FIRST thing still wrong. Otherwise: the state
        of the installed imagery tools (environment.status)."""
        from . import environment
        py = self.python_edit.text().strip()
        d = self.pipeline_dir()
        if py and not os.path.exists(py):
            return False, "There is no file at the Python path in 'Use my own Python'."
        if not d or not os.path.exists(os.path.join(d, "run_single.py")):
            return False, ("The folder in 'Use my own Python' has no run_single.py in "
                           "it — pick the folder that does, or clear it.")
        if py:
            return True, "Ready — using your own Python (advanced)."
        state, msg = environment.status()
        return environment.usable(state), msg

    def _refresh_env_status(self, *_):
        """Repaint the status line and the buttons, and clear any red border once a
        path is fixed."""
        from . import environment
        ok, msg = self._env_ok()
        state, _ = environment.status()
        running = self._setup_task is not None
        own = bool(self.python_edit.text().strip())
        kind = "success" if ok and state != environment.STALE else "warn"
        if running:
            kind, msg = "info", "Installing the imagery tools…"
        self.env_status.setText(status_text(kind, msg))
        self.env_status.setStyleSheet(status_css(kind))
        label = {environment.STALE: "Update imagery tools",
                 environment.BROKEN: "Repair imagery tools"}.get(
            state, "Install imagery tools")
        self.setup_btn.setText(label)
        self.setup_btn.setVisible(not own and state != environment.READY)
        self.setup_btn.setEnabled(not running)
        self.setup_cancel_btn.setVisible(running)
        self.setup_remove_btn.setVisible(
            not running and state != environment.MISSING)
        self.setup_progress.setVisible(running)
        self.setup_log.setVisible(running or bool(self.setup_log.toPlainText()))
        for edit in (self.python_edit, self.project_edit, self.out_edit):
            if edit.styleSheet() and edit.text().strip():
                edit.setStyleSheet("")
        self._refresh_results_dir()

    # ---------- installing the imagery tools ----------
    def _pipeline_running(self):
        """True while any tab's run_single.py subprocess is going."""
        from qgis.core import QgsTask
        for owner in (self, getattr(self, "planet_tab", None),
                      getattr(self, "sar_tab", None),
                      getattr(self, "viewer3d_tab", None)):
            t = getattr(owner, "task", None)
            try:
                if t is not None and t.status() in (QgsTask.TaskStatus.Queued,
                                                    QgsTask.TaskStatus.OnHold,
                                                    QgsTask.TaskStatus.Running):
                    return True
            except RuntimeError:        # finished task, C++ side already deleted
                pass
        return False

    def _start_setup(self):
        from .environment import SetupTask
        if self._setup_task is not None:
            return
        if self._pipeline_running():
            self._warn("Wait for the running search to finish, then install.")
            return
        task = SetupTask()
        task.logLine.connect(self._setup_line)
        task.progressChanged.connect(
            lambda p: self.setup_progress.setValue(int(p)))
        task.taskCompleted.connect(lambda: self._setup_done(True))
        task.taskTerminated.connect(lambda: self._setup_done(False))
        self._setup_task = task
        self.setup_log.clear()
        self.setup_progress.setValue(0)
        self._refresh_env_status()
        QgsApplication.taskManager().addTask(task)

    def _setup_line(self, line):
        self.setup_log.appendPlainText(line)

    def _cancel_setup(self):
        if self._setup_task is not None:
            self._setup_task.cancel()

    def _setup_done(self, ok):
        task, self._setup_task = self._setup_task, None
        cancelled = task is not None and task.isCanceled()
        error = getattr(task, "error", "") if task is not None else ""
        self._refresh_env_status()
        if ok:
            self.iface.messageBar().pushSuccess(
                "Landslide", "The imagery tools are installed — Sentinel-2/Landsat, "
                "PlanetScope, SAR and DEM download can run now.")
            self.env_box.setCollapsed(True)
        elif cancelled:
            self.iface.messageBar().pushInfo(
                "Landslide", "Install cancelled. Click Install imagery tools to "
                "start again; anything already downloaded is reused.")
        else:
            self._warn("Installing the imagery tools failed. " + (error or "")
                       + " The install log in the Setup box has the details.")

    def _remove_setup(self):
        from qgis.PyQt.QtWidgets import QMessageBox
        from . import environment
        if self._setup_task is not None:
            return
        if self._pipeline_running():
            self._warn("Wait for the running search to finish, then remove.")
            return
        size = environment.installed_size_bytes() / 1e9
        answer = QMessageBox.question(
            self, "Remove the imagery tools",
            f"Delete the imagery tools ({size:.1f} GB in {environment.data_dir()})?"
            "\n\nYour results are not touched, and you can install the tools "
            "again at any time.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            environment.remove()
        except OSError as e:
            self._warn(f"Could not remove everything: {e}")
        self.setup_log.clear()
        self._refresh_env_status()
        self.env_box.setCollapsed(False)

    # ---------- where results are saved ----------
    def results_dir(self):
        """Where every tab saves its results: the folder of the open QGIS project.

        Each project then keeps its files beside its .qgz, and opening another
        project moves new results with it. A project that hasn't been saved has no
        folder yet, so it falls back to shared_dir(). Tabs add their own subfolder
        (planet/, sar/, viewer3d/ …) exactly as they did under
        out/interactive."""
        project = QgsProject.instance()
        path = project.absolutePath()
        if project.fileName() and path:
            return path
        return self.shared_dir()

    def shared_dir(self):
        """The Setup box's 'Results (unsaved projects)' folder: results of a project
        not saved yet.

        Blank falls back to <tools folder>/out/interactive when an own tools folder
        is set (a development checkout, as before), else to
        Documents/Landslide Ground-Truthing — never to a path inside the plugin,
        which a plugin update replaces."""
        from . import environment
        out = self.out_edit.text().strip()
        proj = self.project_edit.text().strip()
        if out:
            return out
        if proj:
            return os.path.join(proj, "out", "interactive")
        return environment.default_results_dir()

    def _refresh_results_dir(self, *_):
        """Say where results go right now (see results_dir)."""
        label = getattr(self, "results_label", None)
        if label is None:
            return
        try:
            project = QgsProject.instance()
            saved = bool(project.fileName() and project.absolutePath())
            path = self.results_dir()
        except RuntimeError:            # project/widgets torn down mid-signal
            return
        if saved:
            label.setText(f"{path}\n(this project's folder — its results stay beside "
                          f"its .qgz)")
        elif path:
            label.setText(f"{path}\n(the project isn't saved yet — save it to keep its "
                          f"results in its own folder)")
        else:
            label.setText("— choose the folder with the imagery tools first")

    def _init_results_dir(self):
        """Keep 'Results now go to' in step with the project: opening one, saving it
        under a new name, or starting a new one all move where results land."""
        project = QgsProject.instance()
        self._results_signals = ((project.readProject, self._refresh_results_dir),
                                 (project.cleared, self._refresh_results_dir),
                                 (project.fileNameChanged, self._refresh_results_dir))
        for signal, slot in self._results_signals:
            signal.connect(slot)
        self._refresh_results_dir()

    def env_gate(self, edit=None):
        """Refuse an action that needs the imagery tools, and POINT AT the fix.

        One shared refusal for every tab: opens the Setup box and says what to do.
        Not installed yet: focuses Install imagery tools. Own Python set but
        broken: opens 'Use my own Python' and marks the offending field. Returns
        False so callers can `if not self.dock.env_gate(): return`."""
        from . import environment
        ok, msg = self._env_ok()
        if ok:
            return True
        own = bool(self.python_edit.text().strip() or self.project_edit.text().strip())
        if not own and environment.status()[0] == environment.MISSING:
            msg += (" Click Install imagery tools in the Setup box at the top of this "
                    "panel — a one-time download.")
        self._warn(msg)
        try:
            self.env_box.setCollapsed(False)
            if not own:
                self.setup_btn.setFocus()
                return False
            self.env_adv_box.setCollapsed(False)
            target = edit
            if target is None:
                py = self.python_edit.text().strip()
                target = (self.python_edit if py and not os.path.exists(py)
                          else self.project_edit)
            target.setStyleSheet(invalid_field_css())
            target.setFocus()
        except (AttributeError, RuntimeError):
            pass
        return False

    # ---------- the seismic detection record ----------
    def _build_detection_box(self):
        """The plugin's front door: the detection record, entered ONCE.

        The analyst arrives holding a seismic detection — epicentre and origin
        time. Before this box they had to be retyped into four separate tabs.
        The location error and seismic volume were taken here too until
        2026-10-30; each tab now gets a fixed radius (detection.SEARCH_RADIUS_KM).

        Typed fields rather than a paste box: the record arrives as a FIGURE (a
        station map with the numbers printed in the corner), so there is no text
        to paste. Reading them off an image is the analyst's job — but doing it
        ONCE here, instead of four times across four tabs, is the point."""
        box = QgsCollapsibleGroupBox("Detection — the seismic record")
        box.setSaveCollapsedState(False)
        self.detection_box = box
        v = QVBoxLayout(box)

        hint = QLabel(
            "Copy the time and epicentre off the detection figure once. 'Use it "
            "in every tab' fills them into every tab below, each with its own "
            "search radius.")
        hint.setWordWrap(True)
        hint.setStyleSheet("QLabel { color: palette(mid); }")
        v.addWidget(self.help_toggle.adopt(hint))     # behind "? Help"

        form = QFormLayout()
        # Read-only, so it is never saved into the project either (project_state
        # skips read-only fields): an old project's typed ID can't come back.
        self.det_id_edit = QLineEdit()
        self.det_id_edit.setReadOnly(True)
        self.det_id_edit.setPlaceholderText("YYYYMMDD_HHMM, from the origin time")
        self.det_id_edit.setToolTip(
            "The event's ID: its origin time (UTC) as YYYYMMDD_HHMM, set from the "
            "origin time below. It is stamped onto the output filenames and the "
            "metadata CSV (<Event ID>_remote_sensing.csv).")
        form.addRow("Event ID", self.det_id_edit)

        self.det_time_edit = QDateTimeEdit(QDateTime.currentDateTimeUtc())
        self.det_time_edit.setCalendarPopup(True)
        self.det_time_edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.det_time_edit.setToolTip(
            "The origin time, in UTC. Read the UTC line off the figure, not the "
            "Alaska one — they are often a different calendar day, and the local "
            "one shifts the before/after boundary by nine hours.")
        form.addRow("Origin time (UTC)", self.det_time_edit)

        self.det_lat_edit = QLineEdit()
        self.det_lat_edit.setPlaceholderText("60.50")
        self.det_lon_edit = QLineEdit()
        self.det_lon_edit.setPlaceholderText("-140.60   (negative in Alaska/Yukon)")
        coord_paste.link_pair(self.det_lat_edit, self.det_lon_edit)
        form.addRow("Latitude", self.det_lat_edit)
        form.addRow("Longitude", self.det_lon_edit)
        v.addLayout(form)

        for w in (self.det_lat_edit, self.det_lon_edit):
            w.textChanged.connect(self._read_detection)
        self.det_time_edit.dateTimeChanged.connect(self._read_detection)

        self.det_apply_btn = QPushButton("Use it in every tab")
        self.det_apply_btn.setEnabled(False)
        f = self.det_apply_btn.font(); f.setBold(True); self.det_apply_btn.setFont(f)
        self.det_apply_btn.setToolTip(
            "Copy the epicentre and the event time into the Sentinel-2, "
            "PlanetScope, Maxar VHR, SAR and 3D tabs, so they cannot drift apart, "
            "and set each one's search radius: Sentinel-2, Maxar, SAR and 3D "
            "15 km, PlanetScope 10 km.")
        self.det_apply_btn.clicked.connect(self._apply_detection)
        clear_btn = QPushButton("Clear")
        clear_btn.setToolTip("Forget the current detection.")
        clear_btn.clicked.connect(self._clear_detection)
        example_btn = QPushButton("Try an example")
        example_btn.setToolTip(
            "Fill in a real event — the 8 August 2026 landslide on Iliamna Volcano — "
            "and copy it into every tab, to see the workflow before using your own "
            "detection.")
        example_btn.clicked.connect(self._load_example)
        row = FlowRow()
        row.addWidget(self.det_apply_btn)
        row.addWidget(clear_btn)
        row.addWidget(example_btn)
        v.addWidget(row)

        self.det_summary = QLabel()
        self.det_summary.setWordWrap(True)
        self.det_summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.det_summary)
        self._read_detection()
        box.setCollapsed(False)
        return box

    def _num_or_none(self, edit, scale=1.0):
        """A line edit's contents as a float (times `scale`), or None if blank
        or not a number — so a half-typed field never reaches the arithmetic."""
        try:
            t = edit.text().strip()
            return float(t) * scale if t else None
        except (ValueError, AttributeError):
            return None

    def _read_detection(self, *_):
        """Rebuild the Detection from the fields, and echo it back."""
        from .detection import Detection, event_id_for
        lat = self._num_or_none(self.det_lat_edit)
        lon = self._num_or_none(self.det_lon_edit)
        warn = []
        if lat is not None and not (-90.0 <= lat <= 90.0):
            warn.append(f"Latitude {lat:g} is out of range."); lat = None
        if lon is not None and not (-180.0 <= lon <= 180.0):
            warn.append(f"Longitude {lon:g} is out of range."); lon = None
        # The classic error, and in Alaska/Yukon it lands the AOI in Siberia
        # without failing loudly anywhere.
        if lat is not None and lon is not None and lon > 0 and lat > 50:
            warn.append(f"Longitude {lon:+g} is POSITIVE (eastern hemisphere). "
                        "Alaska and the Yukon are negative — check for a dropped "
                        "minus sign.")
        det = Detection(origin_utc=self.det_time_edit.dateTime().toPyDateTime(),
                        lat=lat, lon=lon)
        det.event_id = event_id_for(det.origin_utc)
        self.det_id_edit.setText(det.event_id)
        self.detection = det if det.is_locatable() else None
        self._render_detection(warn)

    def _clear_detection(self):
        for w in (self.det_lat_edit, self.det_lon_edit):
            w.clear()
        self.detection = None
        self._render_detection()

    # "Try an example": the Iliamna Volcano landslide of 2026-08-08, the event the
    # plugin's Volume, Fusion and SAR work was developed on (origin time UTC, lat,
    # lon; its event ID follows from the time: 20260808_1300).
    EXAMPLE_EVENT = ("2026-08-08 13:00:00", "60.0265", "-153.0559")

    def _load_example(self):
        when, lat, lon = self.EXAMPLE_EVENT
        self.det_time_edit.setDateTime(QDateTime.fromString(when, "yyyy-MM-dd HH:mm:ss"))
        self.det_lat_edit.setText(lat)
        self.det_lon_edit.setText(lon)
        self._apply_detection()
        self.iface.messageBar().pushInfo(
            "Landslide", "Example loaded: the 8 August 2026 landslide on Iliamna "
            "Volcano. Next: the Sentinel-2 / Landsat tab → Search.")

    def _render_detection(self, warn=None):
        """Echo the record back — above all the LOCAL time.

        A record shows 08:48 UTC and 23:48 the previous day in Alaska. An analyst
        reading the local one off the figure and typing it into a field labelled
        UTC shifts the pre/post boundary nine hours, which silently reclassifies
        a bracketing Sentinel-1 scene from before the failure to after it. The
        change map then compares two pre-event scenes, finds nothing, and gives
        no way to find out why. So the conversion is stated, every time."""
        det = getattr(self, "detection", None)
        if det is None:
            self.det_summary.setText(
                "<i>Enter at least a latitude and longitude — the tabs otherwise "
                "use whatever you type into them individually.</i>")
            self.det_summary.setStyleSheet("QLabel { color: palette(mid); }")
            if hasattr(self, "det_apply_btn"):
                self.det_apply_btn.setEnabled(False)
            for w in (warn or []):
                self.det_summary.setText(
                    self.det_summary.text() + "<br>" + status_html("warn", w))
            return
        from .detection import radius_summary
        lines = ["<b>" + (det.event_id or "Detection") + "</b>"]
        if det.origin_utc:
            lines.append(f"{det.origin_utc:%Y-%m-%d %H:%M:%S} UTC   =   {det.local_str()}")
        lines.append(f"{det.lat:.4f}, {det.lon:.4f}")
        lines.append(f"<b>Search radius: {radius_summary()}</b>")
        html = "<br>".join(lines)
        for w in (warn or []):
            html += "<br>" + status_html("warn", w)
        self.det_summary.setText(html)
        self.det_summary.setStyleSheet("")
        if hasattr(self, "det_apply_btn"):
            self.det_apply_btn.setEnabled(True)

    def _apply_detection(self):
        """Push the record into every tab that has its own event fields.

        The four tabs keep independent lat/lon/time widgets and nothing syncs
        them, so this is the one place that makes them agree. Each tab's radius
        comes from SEARCH_RADIUS_KM rather than staying at its 5 km default."""
        from .detection import SEARCH_RADIUS_KM, radius_summary
        det = getattr(self, "detection", None)
        if det is None:
            self._warn("Read a detection record first.")
            return
        if not det.is_locatable():
            self._warn("That record has no usable latitude/longitude.")
            return
        when = None
        if det.origin_utc:
            when = QDateTime.fromString(
                det.origin_utc.strftime("%Y-%m-%d %H:%M:%S"), "yyyy-MM-dd HH:mm:ss")
        targets = [(self, "sentinel2")]
        for name, key in (("planet_tab", "planet"), ("gegd_tab", "maxar"),
                          ("sar_tab", "sar"), ("viewer3d_tab", "viewer3d")):
            t = getattr(self, name, None)
            if t is not None:
                targets.append((t, key))
        touched = 0
        for t, key in targets:
            try:
                if hasattr(t, "lat_edit"):
                    t.lat_edit.setText(f"{det.lat:.6f}")
                    t.lon_edit.setText(f"{det.lon:.6f}")
                if hasattr(t, "radius_spin"):
                    t.radius_spin.setValue(SEARCH_RADIUS_KM[key])
                if when is not None and when.isValid() and hasattr(t, "dt_edit"):
                    t.dt_edit.setDateTime(when)
                touched += 1
            except (AttributeError, RuntimeError):
                continue
        self.iface.messageBar().pushInfo(
            "Detection", f"{det.event_id or 'Detection'} applied to {touched} tabs — "
            f"search radius {radius_summary()}")
        self._append_log(f"Detection applied to {touched} tabs; radius {radius_summary()}.")

    # ---------- Sentinel-2 / Landsat tab ----------
    def _build_ui(self):
        """Top to bottom in the order the work is done, each box tinted for its
        step (theme.STEP_TINTS):

          Find scenes       where, when, which satellite, then the one button
                            row: Search / Preview, Preview on map, Run, Cancel
          Layers to export  which products the Run writes
          Mark a spot       a red X or blue circle at typed or clicked
                            coordinates; Show notes opens the table. Closed
          Candidate scenes  the table to tick, footprints, gallery, browse image
          Advanced          rarely-changed: the point/area layers
          Log

        NASA Earthdata (optional account, closed) sits first, above Find scenes.

        Prose sits behind "? Help"; tooltips carry the detail either way."""
        w = QWidget()
        root = QVBoxLayout(w)
        root.setSpacing(8)

        head = QHBoxLayout()
        head.addStretch(1)
        head.addWidget(self.help_toggle.button())
        root.addLayout(head)
        root.addWidget(self.help_toggle.label(
            "Search / Preview lists the scenes around the event — free, nothing "
            "is downloaded. Tick the before and after scenes you want, choose "
            "the layers to export, then Run."))

        # Optional account: first, as setup is on every tab, and closed.
        root.addWidget(tinted("setup", self._build_earthdata_box()))

        # --- event inputs ---
        find_frame, find_box = step_box("inputs", "Find scenes")
        form = QFormLayout(find_box)
        # Rarely changed: the point / area layers. Closed.
        adv_frame, adv_box = advanced_box()
        adv_form = QFormLayout(adv_box)
        self.lat_edit = QLineEdit()
        self.lat_edit.setPlaceholderText("e.g. 59.906992  (or paste '59.9070, -149.8233')")
        # No QDoubleValidator here on purpose. It rejected any string containing a
        # separator, and Qt drops a rejected paste SILENTLY — so pasting a
        # "lat, lon" pair from a detection record, a spreadsheet or a map site
        # left the box empty with no message at all. The pair is split by
        # coord_paste and the value is validated in _collect, which can explain
        # what is wrong.
        form.addRow("Latitude", self.lat_edit)

        self.lon_edit = QLineEdit()
        self.lon_edit.setPlaceholderText("e.g. -149.823317")
        form.addRow("Longitude", self.lon_edit)
        coord_paste.link_pair(self.lat_edit, self.lon_edit,
                              on_split=self._log_pasted_pair)

        # Pick the epicentre off the canvas. The docs have promised this since
        # the first release (metadata.txt, both READMEs) and it was never
        # implemented; typing was the only way in. It matters more than it
        # sounds: the detection's location error is often 10-20 km, so the
        # analyst hunts around inside that disc rather than knowing one point,
        # and README.md calls clicking the defence against the classic dropped
        # minus sign on longitude.
        self.pick_btn = QPushButton("Pick on map")
        self.pick_btn.setCheckable(True)
        self.pick_btn.setToolTip(
            "Click a point on the QGIS map to fill in the latitude and "
            "longitude. Click this button again (or press Esc) to stop.")
        self.pick_btn.toggled.connect(self._toggle_pick)
        centre_btn = QPushButton("Use map centre")
        centre_btn.setToolTip(
            "Fill in the latitude and longitude of the middle of the map view.")
        centre_btn.clicked.connect(self._use_map_centre)
        pick_row = FlowRow()
        pick_row.addWidget(self.pick_btn)
        pick_row.addWidget(centre_btn)
        form.addRow("", pick_row)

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

        self.dt_edit = QDateTimeEdit(QDateTime.currentDateTimeUtc())
        self.dt_edit.setCalendarPopup(True)
        self.dt_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        form.addRow("Event time (UTC)", self.dt_edit)

        # --- add the entered location to the map (drop-down + button) ---
        # "Add point" drops a marker at the lat/lon; "Add search area" draws a
        # translucent red circle of the search radius. Both are memory layers, so
        # nothing is written to disk. Placed right under the event time so the
        # location can be sanity-checked on the canvas before searching.
        self.point_area_combo = QComboBox()
        self.point_area_combo.addItem("Add point", "point")
        self.point_area_combo.addItem("Add search area", "area")
        self.point_area_combo.setToolTip(
            "Add a QGIS layer for the entered location: a marker at the "
            "latitude/longitude, or a translucent red circle of the search "
            "radius.")
        add_pa_btn = QPushButton("Add")
        add_pa_btn.setFixedWidth(56)
        add_pa_btn.clicked.connect(self._add_point_or_area)
        pa_row = QHBoxLayout()
        pa_row.addWidget(self.point_area_combo, 1)
        pa_row.addWidget(add_pa_btn)
        adv_form.addRow("Point and area", pa_row)

        self.pre_slider, self.pre_lbl = self._day_slider(60)
        self.post_slider, self.post_lbl = self._day_slider(90)
        for s in (self.pre_slider, self.post_slider):
            s.valueChanged.connect(self._update_day_labels)
        form.addRow("Days before", self._slider_row(self.pre_slider, self.pre_lbl))
        form.addRow("Days after", self._slider_row(self.post_slider, self.post_lbl))
        self._update_day_labels()

        # Warn as soon as the date makes the run impossible or pointless, rather
        # than after a download that returns nothing.
        self.window_warn = QLabel()
        self.window_warn.setWordWrap(True)
        self.window_warn.setStyleSheet(status_css("warn"))
        self.window_warn.setVisible(False)
        form.addRow("", self.window_warn)
        self.dt_edit.dateTimeChanged.connect(self._check_event_window)
        for sl in (self.pre_slider, self.post_slider):
            sl.valueChanged.connect(self._check_event_window)
        self._check_event_window()

        self.source_combo = QComboBox()
        for label, value in SOURCES:
            self.source_combo.addItem(label, value)
        form.addRow("Imagery source", self.source_combo)

        # Cloud filtering is ON by default at 50%, judged on the Cloud column —
        # the cloud over the AOI (imagery.search_event) — not the tile's
        # eo:cloud_cover: at low winter sun that calls clear snow cloud and hid
        # every November 2026 Iliamna scene (2026-11-16). Unticked, the search
        # also lists the cloudier scenes nearest the event (see _search), so
        # unticking only ever adds rows.
        self.cloud_filter_check = QCheckBox("Hide scenes cloudier than")
        self.cloud_filter_check.setChecked(True)
        self.cloud_filter_check.setToolTip(
            "On (default): hide scenes whose cloud OVER YOUR AOI — the Cloud "
            "column — exceeds the value on the right. The search then reads "
            "further out in the window until each side has enough dates, so a "
            "cloudy season makes it slower. The whole-scene cloud cover is not "
            "used: at low winter sun it counts clear snow as cloud.\n"
            "Off: the same search, plus the cloudier scenes on the dates nearest "
            "the event, so you can see the clouds and pick by eye. Unticking only "
            "adds rows: every clear scene the filter finds stays listed.\n"
            "Each side lists the 12-24 dates nearest the event (more for a longer "
            "window), every tile of each; the Log says what else the window held "
            "and why it isn't listed.\n"
            "Either way this only chooses WHICH scenes are listed: a Run downloads "
            "the scenes as acquired, with the cloud left in. No pixels are masked "
            "out for cloud, so you never get holes in the imagery.")
        self.cloud_spin = QDoubleSpinBox()
        self.cloud_spin.setRange(0.0, 100.0)
        self.cloud_spin.setDecimals(0)
        self.cloud_spin.setSingleStep(5.0)
        self.cloud_spin.setValue(50.0)
        self.cloud_spin.setSuffix(" %")
        self.cloud_spin.setEnabled(True)
        self.cloud_spin.setToolTip(self.cloud_filter_check.toolTip())
        self.cloud_filter_check.toggled.connect(self.cloud_spin.setEnabled)
        cloud_row = QHBoxLayout()
        cloud_row.addWidget(self.cloud_filter_check)
        cloud_row.addWidget(self.cloud_spin)
        cloud_row.addStretch(1)
        form.addRow("Cloud filter", cloud_row)

        # --- which review layers to export ---
        # These are OUTPUT products (renderings), not satellite acquisitions — the
        # "scene" word is reserved for the Candidate scenes table below. Each checked
        # product is written by the run; HDR and dBright are ticked by default
        # (DEFAULT_SCENES), so tick the extra products you want before running.
        # The predicted-epicentre point layer
        # is always included. Expanded by default so the choice is visible (a primary
        # control).
        # Closed by default (Ethan, 2026-11-11): HDR and dBright are already
        # ticked, so the box only needs opening to ask for something extra.
        layers_frame, scenes_box = step_box("options", "Layers to export",
                                            collapsed=True)
        sbox = QVBoxLayout(scenes_box)
        self.scene_checks = {}
        for key, label, tip in SCENES:
            cb = QCheckBox(label)
            cb.setChecked(key in DEFAULT_SCENES)
            cb.setToolTip(tip)
            self.scene_checks[key] = cb
            sbox.addWidget(cb)

        # (PlanetScope coverage/quality toggles moved to the PlanetScope tab.)

        # --- search (free dry-run) / run / cancel ---
        # One row under the inputs (Ethan, 2026-11-11: Run belongs beside Search,
        # not below the table).
        self.search_btn = QPushButton("Search / Preview")
        self.search_btn.setToolTip(
            "Free dry-run: list the candidate before/after scenes per source, "
            "nearest the event date first, and show them below with their browse "
            "images. Nothing is downloaded and no order is placed — use it to check "
            "coverage and pick the scenes before a full Run. Scenes over the cloud "
            "cap are hidden by default; untick the cloud filter to list the cloudier "
            "ones nearest the event too. The message bar and the Log say what "
            "each side left out.")
        self.search_btn.clicked.connect(self._search)
        self.map_preview_btn = QPushButton("Preview on map")
        self.map_preview_btn.setToolTip(
            "Render the TICKED scene(s) in true colour — Sentinel-2 with the HDR "
            "curve (shadow and snow detail both kept), Landsat in Highlight "
            "Optimized Natural Color — straight onto the QGIS canvas (clipped to the AOI) — no download, no "
            "order. Tick the scenes you want in the table, or double-click a row to "
            "preview just that one; with nothing ticked the ★ best before & after "
            "scenes are used. Works for Sentinel-2 and Landsat; run Search / "
            "Preview first to find the scenes. Toggle the layers' visibility to "
            "compare before vs after. (PlanetScope has its own tab.)")
        self.map_preview_btn.setEnabled(False)
        self.map_preview_btn.clicked.connect(self._preview_on_map)
        self.run_btn = QPushButton("Run")
        self.run_btn.setToolTip(
            "Download and export the TICKED scenes as the review layers checked "
            "above. Exactly the scenes you ticked are used — the ★ suggestion is "
            "not added, and ticking only one side (post alone, say) runs that side "
            "on its own, minus the change rasters that need both. With the table "
            "empty (no Search yet) the run falls back to picking scenes itself.")
        self.run_btn.clicked.connect(self._run)
        f = self.run_btn.font(); f.setBold(True); self.run_btn.setFont(f); self.run_btn.setDefault(True)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        search_row = FlowRow()
        search_row.addWidget(self.search_btn)
        search_row.addWidget(self.map_preview_btn)
        search_row.addWidget(self.run_btn)
        search_row.addWidget(self.cancel_btn)
        form.addRow(search_row)
        root.addWidget(find_frame)
        # What the Run writes, directly under the row that starts it.
        root.addWidget(layers_frame)

        # draw each candidate scene's footprint on the map (off by default)
        self.footprint_check = QCheckBox("Show scene footprints on map")
        self.footprint_check.setToolTip(
            "Draw scene footprint outlines on the canvas (before = blue, after = "
            "green) plus the search AOI box, so you can see whether a scene "
            "actually covers the AOI or leaves the epicentre in a diagonal nodata "
            "gap. With table rows selected, only THOSE scenes' footprints are "
            "drawn — click a row to isolate its granule, Ctrl/Shift-click for "
            "several, click in empty table space to show all candidates again. Off "
            "by default; refreshes after each Search / Preview.")
        self.footprint_check.toggled.connect(self._on_footprint_toggle)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)         # indeterminate
        self.progress.hide()

        # --- results: candidate scenes, gallery, browse image ---
        # A plain stack, not a splitter: a splitter keeps a pane's height when the
        # box inside it collapses, which left the closed gallery and preview as
        # blank tinted space. Stacked, a closed box is only its title bar.
        results_frame = tinted("results")
        out_split = results_frame.layout()

        scenes = QWidget()
        scenes_box = QVBoxLayout(scenes)
        scenes_box.setContentsMargins(0, 0, 0, 0)
        scenes_lbl = QLabel(
            "Candidate scenes  (tick the scenes to download; ★ = best-ranked, only "
            "a suggestion)")
        scenes_lbl.setToolTip(
            "Ticks choose the scenes: 'Preview on map' renders the TICKED rows and "
            "a Run downloads EXACTLY them — nothing starts ticked and nothing is "
            "added for you. Tick one scene per side for a plain before/after pair, "
            "several on a side to median-composite them, or only one side (e.g. "
            "post alone, when nothing usable was acquired before the event) to get "
            "just that side's imagery without the change rasters.\n\n"
            "Selecting a row (click; Ctrl/Shift-click for several) is separate: it "
            "drives the browse-image preview below and isolates that scene's "
            "footprint on the map. Double-click a row to preview just that scene.\n\n"
            "Hand-picking works for Sentinel-2 / Landsat; PlanetScope has its own "
            "tab.")
        scenes_box.addWidget(bound_height(scenes_lbl))
        scenes_box.addWidget(self.footprint_check)     # right under the heading
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["Side", "Date (UTC)", "Gap (d)", "Cloud", "Coverage", "Source", "Scene ID"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        # Extended, like the PlanetScope tab: select one scene to isolate its
        # footprint and browse image, Ctrl/Shift-click to compare several.
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._preview_selected)
        self.table.itemDoubleClicked.connect(self._preview_row_on_map)
        scenes_box.addWidget(self.table)
        out_split.addWidget(scenes, 1)
        # As tall as the rows the search found (table_fit), not the whole tab.
        fit_rows(self.table, 160, containers=(scenes, results_frame))

        # quicklook gallery: every candidate's browse thumbnail at once (before +
        # after) so you can scan for the cloud-free scene over the AOI in one
        # glance, instead of clicking the table row by row. Click a tile to select
        # its scene (drives the big preview + Preview on map). Collapsible and
        # collapsed by default: the Cloud column is the primary signal now, so the
        # thumbnails stay tucked away until you want to eyeball a scene.
        gallerybox = QgsCollapsibleGroupBox(
            "Quicklook gallery (click a thumbnail to select its scene)")
        gallerybox.setSaveCollapsedState(False)
        gallerybox.setCollapsed(True)
        g_layout = QVBoxLayout(gallerybox)
        self.gallery_scroll = QScrollArea()
        self.gallery_scroll.setWidgetResizable(True)
        self.gallery_scroll.setMinimumHeight(280)    # when open; closed = title bar
        self.gallery_inner = QWidget()
        self.gallery_layout = QVBoxLayout(self.gallery_inner)
        self.gallery_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.gallery_scroll.setWidget(self.gallery_inner)
        g_layout.addWidget(self.gallery_scroll, 1)
        out_split.addWidget(gallerybox)

        # preview pane: free browse image of the selected scene (no order placed).
        # Same deal — collapsible, collapsed by default; expand it when you want
        # to check a scene by eye rather than by the Cloud number.
        previewbox = QgsCollapsibleGroupBox("Scene preview")
        previewbox.setSaveCollapsedState(False)
        previewbox.setCollapsed(True)
        pv_layout = QVBoxLayout(previewbox)
        self.preview = QLabel("Select a scene to preview its browse image.")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setStyleSheet("QLabel { background: palette(base); }")
        # A fixed viewing height when open. Ignored policy: the pixmap is scaled
        # TO the label, so its size must not feed back into the layout.
        self.preview.setMinimumHeight(260)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored,
                                   QSizePolicy.Policy.Ignored)
        pv_layout.addWidget(self.preview, 1)
        out_split.addWidget(previewbox)

        root.addWidget(self.progress)
        root.addWidget(self._build_marks_box())
        root.addWidget(results_frame, 1)

        # --- out of the way: rarely-changed controls, the optional account, log ---
        root.addWidget(adv_frame)
        log_frame, logbox = step_box("advanced", "Log")
        log_layout = QVBoxLayout(logbox)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setMinimumHeight(80)
        log_layout.addWidget(self.log)
        root.addWidget(log_frame)
        # Stretch 0: gets the height only once the results box is at its cap,
        # i.e. when the table already shows every row (table_fit).
        root.addStretch()
        return w

    # ---------- Mark a spot (drop-down) ----------
    def _build_marks_box(self):
        """Typed coordinates -> a mark kept with the project (map_marks.py): a
        red X for "do not look here", a blue circle for "possible landslide,
        come back". Closed by default. The entry fields are private attributes
        on purpose: they are scratch input, not project state — the marks
        themselves are what is saved."""
        frame, box = step_box("inputs", "Mark a spot", collapsed=True)
        form = QFormLayout(box)
        form.addRow(self.help_toggle.label(
            "Type or paste a coordinate, or use Pick on map and click the "
            "spot, then mark it. Marks are saved as map_marks.gpkg in this "
            "project's folder and stay on the map. Show notes opens the table "
            "of every mark with its note."))
        self._mark_lat_edit = QLineEdit()
        self._mark_lat_edit.setPlaceholderText("e.g. 59.906992  (or paste '59.9070, -149.8233')")
        self._mark_lon_edit = QLineEdit()
        self._mark_lon_edit.setPlaceholderText("e.g. -149.823317")
        coord_paste.link_pair(self._mark_lat_edit, self._mark_lon_edit)
        form.addRow("Latitude", self._mark_lat_edit)
        form.addRow("Longitude", self._mark_lon_edit)
        self._mark_pick_btn = QPushButton("Pick on map")
        self._mark_pick_btn.setCheckable(True)
        self._mark_pick_btn.setToolTip(
            "Click a point on the QGIS map to fill in the latitude and "
            "longitude above, then add a note and choose ✗ or ○. Click this "
            "button again (or press Esc) to stop.")
        self._mark_pick_btn.toggled.connect(self._toggle_mark_pick)
        notes_btn = QPushButton("Show notes")
        notes_btn.setToolTip(
            "Open the Map marks attribute table: every mark with its kind, "
            "note, coordinates and time added. Select a row and use 'Zoom map "
            "to selected' to go back to it. You can also click a mark with "
            "QGIS's Identify tool.")
        notes_btn.clicked.connect(self._show_mark_notes)
        pick_row = FlowRow()
        pick_row.addWidget(self._mark_pick_btn)
        pick_row.addWidget(notes_btn)
        form.addRow("", pick_row)
        self._mark_note_edit = QLineEdit()
        self._mark_note_edit.setPlaceholderText("optional — why")
        self._mark_note_edit.setToolTip(
            "Stored with the mark (the layer's 'note' field), e.g. 'cloud "
            "shadow, not debris' or 'dark streak on the 8 Aug scene'.")
        form.addRow("Note", self._mark_note_edit)
        from . import map_marks
        not_btn = QPushButton("✗  Don't look here")
        not_btn.setToolTip(
            "Add a red X at these coordinates: checked, nothing there.")
        not_btn.clicked.connect(lambda: self._add_mark(map_marks.NOT_HERE))
        back_btn = QPushButton("○  Come back here")
        back_btn.setToolTip(
            "Add a blue circle at these coordinates: a possible landslide area "
            "to return to.")
        back_btn.clicked.connect(lambda: self._add_mark(map_marks.COME_BACK))
        row = FlowRow()
        row.addWidget(not_btn)
        row.addWidget(back_btn)
        form.addRow(row)
        self._mark_status = QLabel()
        self._mark_status.setWordWrap(True)
        self._mark_status.setVisible(False)
        form.addRow(self._mark_status)
        return frame

    def _add_mark(self, kind):
        from . import map_marks
        try:
            lat, lon = map_marks.parse_coords(self._mark_lat_edit.text(),
                                              self._mark_lon_edit.text())
            layer = map_marks.add_mark(self.results_dir(), kind, lat, lon,
                                       self._mark_note_edit.text().strip())
        except map_marks.MarkError as e:
            self._mark_status.setStyleSheet(status_css("error"))
            self._mark_status.setText(_theme.status_text("error", str(e)))
            self._mark_status.setVisible(True)
            return
        label = map_marks.KINDS[kind][0]
        where = layer.source().split("|")[0]
        self._mark_status.setStyleSheet(status_css("success"))
        self._mark_status.setText(_theme.status_text(
            "success", f"{label}: {lat:.6f}, {lon:.6f} — saved in {where}"))
        self._mark_status.setVisible(True)
        self._mark_note_edit.clear()
        self._append_log(f"Mark added ({label}) at {lat:.6f}, {lon:.6f} -> {where}")

    def _toggle_mark_pick(self, on):
        """Arm/disarm the click-to-pick tool for the Mark a spot fields. Its
        own tool, separate from the epicentre picker, so a click here never
        moves the event location."""
        if not on:
            self._end_mark_pick()
            return
        if getattr(self, "pick_btn", None) is not None and self.pick_btn.isChecked():
            self.pick_btn.setChecked(False)      # one picker armed at a time
        try:
            tool = QgsMapToolEmitPoint(self.canvas)
            tool.canvasClicked.connect(self._on_mark_pick)
            # another map tool chosen in QGIS (pan, identify…) un-arms us
            tool.deactivated.connect(self._on_mark_pick_deactivated)
            self._mark_pick_tool = tool
            self._mark_prev_tool = self.canvas.mapTool()
            self.canvas.setMapTool(tool)
            self.iface.messageBar().pushInfo(
                "Landslide", "Click the spot to mark on the map.")
        except Exception as e:
            self._append_log(f"Could not start the map picker: {e}")
            self._mark_pick_btn.setChecked(False)

    def _on_mark_pick_deactivated(self):
        if getattr(self, "_mark_pick_tool", None) is None:
            return                   # we are the ones switching it off
        self._mark_pick_tool = None
        self._mark_prev_tool = None
        try:
            self._mark_pick_btn.setChecked(False)
        except RuntimeError:
            pass

    def _end_mark_pick(self):
        """Put the previous map tool back, so the canvas is not left armed."""
        tool = getattr(self, "_mark_pick_tool", None)
        if tool is None:
            return
        self._mark_pick_tool = None
        prev, self._mark_prev_tool = getattr(self, "_mark_prev_tool", None), None
        for sig, slot in ((tool.canvasClicked, self._on_mark_pick),
                          (tool.deactivated, self._on_mark_pick_deactivated)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        try:
            if prev is not None:
                self.canvas.setMapTool(prev)
            else:
                self.canvas.unsetMapTool(tool)
        except (AttributeError, RuntimeError):
            pass

    def _on_mark_pick(self, point, button):
        """Write a clicked canvas point into the Mark a spot fields."""
        p = self._wgs84(point, self.canvas.mapSettings().destinationCrs())
        if p is None:
            self._warn("Could not convert that map position to latitude/longitude. "
                       "Check the project's coordinate system.")
            return
        self._mark_lat_edit.setText(f"{p.y():.6f}")
        self._mark_lon_edit.setText(f"{p.x():.6f}")
        self._mark_pick_btn.setChecked(False)    # one click, one point
        self._mark_note_edit.setFocus()          # next: type why, then ✗ / ○

    def _show_mark_notes(self):
        """The Map marks attribute table, where the notes live."""
        from . import map_marks
        layer = map_marks.find_layer()
        if layer is None:
            path = os.path.join(self.results_dir() or "", map_marks.FILE_NAME)
            if self.results_dir() and os.path.exists(path):
                try:     # saved marks not loaded in this project yet
                    layer = map_marks.ensure_layer(self.results_dir())
                except map_marks.MarkError as e:
                    self._warn(str(e))
                    return
        if layer is None:
            self._mark_status.setStyleSheet(status_css("info"))
            self._mark_status.setText(_theme.status_text(
                "info", "No marks yet — add one first."))
            self._mark_status.setVisible(True)
            return
        self.iface.showAttributeTable(layer)

    # ---------- NASA Earthdata login (drop-down) ----------
    def _build_earthdata_box(self):
        """A collapsible 'NASA Earthdata Login' panel modelled on the
        qgis-nasa-earthdata-plugin settings tab. The Sentinel-2 / Landsat pipeline
        here streams from Microsoft's Planetary Computer (no login needed), so these
        credentials are for NASA Earthdata-hosted products: enter a username +
        password, we validate them against NASA URS and, on success, persist them to
        ~/.netrc and the EARTHDATA_* env vars so any Earthdata download (earthaccess,
        rasterio, the run subprocess) can authenticate. Collapsed by default."""
        box = QgsCollapsibleGroupBox("NASA Earthdata Login")
        box.setSaveCollapsedState(False)
        box.setCollapsed(True)
        self.earthdata_box = box
        form = QFormLayout(box)

        info = QLabel(
            'Optional: store NASA Earthdata credentials for NASA-hosted imagery '
            'downloads. The Sentinel-2 / Landsat search above uses the Microsoft '
            'Planetary Computer and needs no login. Register at '
            f'<a href="{EARTHDATA_REGISTER_URL}">urs.earthdata.nasa.gov</a>.')
        info.setOpenExternalLinks(True)
        info.setWordWrap(True)
        info.setStyleSheet("QLabel { color: palette(mid); }")
        form.addRow(self.help_toggle.adopt(info))     # behind "? Help"

        self.ed_user_edit = QLineEdit(
            self.settings.value("landslide/earthdata_user", "", type=str))
        self.ed_user_edit.setPlaceholderText("NASA Earthdata username")
        form.addRow("Username", self.ed_user_edit)

        self.ed_pass_edit = QLineEdit()
        self.ed_pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_pass_edit.setPlaceholderText("NASA Earthdata password")
        self.ed_pass_edit.returnPressed.connect(self._earthdata_login)
        form.addRow("Password", self.ed_pass_edit)

        row = FlowRow()
        self.ed_login_btn = QPushButton("Test && save credentials")
        self.ed_login_btn.setToolTip(
            "Check the username/password against NASA URS. If valid, save them to "
            "~/.netrc and the EARTHDATA_* environment variables for downloads.")
        self.ed_login_btn.clicked.connect(self._earthdata_login)
        self.ed_check_btn = QPushButton("Check .netrc")
        self.ed_check_btn.setToolTip(
            "Report whether ~/.netrc already holds a NASA Earthdata entry.")
        self.ed_check_btn.clicked.connect(self._earthdata_check_netrc)
        row.addWidget(self.ed_login_btn)
        row.addWidget(self.ed_check_btn)
        form.addRow(row)

        self.ed_status = QLabel()
        self.ed_status.setWordWrap(True)
        form.addRow("Status", self.ed_status)
        return box

    def _set_ed_status(self, text, tone="info"):
        self.ed_status.setText(text)
        self.ed_status.setStyleSheet(
            f"QLabel {{ color: {STATUS_COLORS.get(tone, 'palette(mid)')}; }}")

    def _earthdata_login(self):
        if self._ed_reply is not None:
            return                       # a check is already in flight
        user = self.ed_user_edit.text().strip()
        pw = self.ed_pass_edit.text()
        if not user or not pw:
            self._set_ed_status(
                "Enter your NASA Earthdata username and password.", "warn")
            return
        self._set_ed_status("Testing credentials against NASA URS…", "info")
        self.ed_login_btn.setEnabled(False)
        req = QNetworkRequest(QUrl(EARTHDATA_TOKENS_URL))
        token = base64.b64encode(f"{user}:{pw}".encode()).decode()
        req.setRawHeader(b"Authorization", ("Basic " + token).encode())
        reply = QgsNetworkAccessManager.instance().get(req)
        self._ed_reply = reply
        reply.finished.connect(
            lambda r=reply, u=user, p=pw: self._earthdata_login_done(r, u, p))

    def _earthdata_login_done(self, reply, user, password):
        if reply is not self._ed_reply:
            reply.deleteLater()
            return
        self._ed_reply = None
        self.ed_login_btn.setEnabled(True)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        err = reply.error()
        reply.deleteLater()
        if err == QNetworkReply.NetworkError.NoError and status == 200:
            try:
                self._earthdata_save_netrc(user, password)
            except OSError as e:
                self._set_ed_status(
                    f"Credentials valid, but writing ~/.netrc failed: {e}", "error")
                return
            self.settings.setValue("landslide/earthdata_user", user)
            os.environ["EARTHDATA_USERNAME"] = user
            os.environ["EARTHDATA_PASSWORD"] = password
            self.ed_pass_edit.clear()
            self._set_ed_status(
                f"✓ Credentials valid — saved for {user} (~/.netrc + env vars).",
                "success")
        elif status in (401, 403):
            self._set_ed_status(
                "✗ Invalid NASA Earthdata username or password.", "error")
        else:
            self._set_ed_status(
                f"Could not verify (HTTP {status or '—'}); nothing saved. "
                "Check your connection and try again.", "error")

    def _earthdata_save_netrc(self, username, password):
        """Write the URS entry to ~/.netrc, replacing any existing one and keeping
        other machines' entries (mirrors the reference plugin). chmod 600 on POSIX
        so the stored password isn't world-readable."""
        from pathlib import Path
        netrc_path = Path.home() / ".netrc"
        existing = ""
        if netrc_path.exists():
            try:
                existing = netrc_path.read_text()
            except OSError:
                existing = ""
        # Keep every line except the old urs.earthdata.nasa.gov machine block.
        # A .netrc top-level entry is 'machine <host>', 'default', or 'macdef
        # <name>'; skipping must END at the NEXT top-level entry of ANY kind, not
        # only the next 'machine' — otherwise a 'default' (or 'macdef') block that
        # happens to follow the URS entry gets swallowed with it, silently dropping
        # other services' credentials/macros. Match the host as a whole token, not
        # a substring, so 'machine noturs.earthdata.nasa.gov.example' is preserved.
        kept = []
        skip = False
        for line in (existing.splitlines() if existing.strip() else []):
            tokens = line.split()
            keyword = tokens[0] if tokens else ""
            if keyword in ("machine", "default", "macdef"):
                skip = keyword == "machine" and EARTHDATA_HOST in tokens[1:2]
            if not skip:
                kept.append(line)
        entry = (f"machine {EARTHDATA_HOST}\n"
                 f"    login {username}\n    password {password}\n")
        head = "\n".join(kept).strip()
        netrc_path.write_text((head + "\n\n" if head else "") + entry)
        if platform.system() != "Windows":
            import stat
            os.chmod(netrc_path, stat.S_IRUSR | stat.S_IWUSR)

    def _earthdata_check_netrc(self):
        from pathlib import Path
        netrc_path = Path.home() / ".netrc"
        if not netrc_path.exists():
            self._set_ed_status("No ~/.netrc file found yet.", "warn")
            return
        try:
            import netrc as netrc_mod
            auth = netrc_mod.netrc(str(netrc_path)).authenticators(EARTHDATA_HOST)
        except Exception as e:  # netrc raises on malformed/permission issues
            self._set_ed_status(f"Could not read ~/.netrc: {e}", "error")
            return
        if auth and auth[0]:
            self._set_ed_status(
                f"✓ ~/.netrc has a NASA Earthdata entry for {auth[0]}.", "success")
        else:
            self._set_ed_status(
                "~/.netrc exists but has no NASA Earthdata entry.", "warn")

    def _day_slider(self, value):
        s = QSlider(Qt.Orientation.Horizontal)
        s.setRange(1, 365)
        s.setValue(value)
        return s, QLabel()

    def _update_day_labels(self, *_):
        self.pre_lbl.setText(f"{self.pre_slider.value()} d")
        self.post_lbl.setText(f"{self.post_slider.value()} d")

    def _slider_row(self, slider, lbl):
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(slider, 1)
        h.addWidget(lbl)
        return row

    # ---------- path pickers ----------
    def _pick_python(self):
        p, _ = QFileDialog.getOpenFileName(self, "Python for the imagery tools")
        if p:
            self.python_edit.setText(p)

    def _pick_project(self):
        p = QFileDialog.getExistingDirectory(self, "Folder with the imagery tools")
        if p:
            self.project_edit.setText(p)

    def _pick_out(self):
        p = QFileDialog.getExistingDirectory(self, "Results folder for unsaved projects")
        if p:
            self.out_edit.setText(p)

    def _check_event_window(self, *_):
        """Flag a date/window that cannot return imagery, before anything is run.

        Two cases actually bite. The event time defaults to NOW, so an untouched
        form asks for imagery from the future and comes back empty with no
        explanation. And a winter event at these latitudes gets dark,
        snow-covered optical imagery, which is worth saying up front."""
        from datetime import datetime, timedelta
        msgs = []
        try:
            when = self.dt_edit.dateTime().toPyDateTime()
        except (AttributeError, ValueError):
            self.window_warn.setVisible(False)
            return
        now = datetime.utcnow()
        post_end = when + timedelta(days=int(self.post_slider.value()))
        if when > now + timedelta(hours=12):
            msgs.append("The event time is in the future — no satellite has "
                        "imaged it yet.")
        elif post_end > now:
            days = max(0, (post_end - now).days)
            msgs.append(f"The 'after' window runs {days} day(s) past today, so "
                        "part of it cannot return imagery yet.")
        # Winter at high latitude: low sun, long nights, full snow cover.
        try:
            lat = abs(float(self.lat_edit.text().strip()))
        except (ValueError, AttributeError):
            lat = 0.0
        if when.month in (10, 11, 12, 1, 2, 3) and lat >= 55.0:
            msgs.append("A winter event this far north: optical imagery will be "
                        "dark and snow-covered. Consider the SAR tab, which "
                        "sees through cloud and darkness.")
        self.window_warn.setText("  ".join(msgs))
        self.window_warn.setVisible(bool(msgs))

    # ---------- picking the epicentre off the canvas ----------
    def _log_pasted_pair(self, lat, lon):
        """coord_paste split a pasted 'lat, lon' pair across the two boxes."""
        self._append_log(f"Pasted coordinate pair split: {lat:.6f}, {lon:.6f}")


    def _wgs84(self, point, src_crs):
        """A canvas point in EPSG:4326, or None if it cannot be transformed."""
        dst = QgsCoordinateReferenceSystem("EPSG:4326")
        if not src_crs.isValid():
            return None
        if src_crs == dst:
            return point
        try:
            tr = QgsCoordinateTransform(src_crs, dst, QgsProject.instance())
            return tr.transform(point)
        except Exception:
            return None

    def _toggle_pick(self, on):
        """Arm/disarm the click-to-pick map tool."""
        if not on:
            self._end_pick()
            return
        mark_btn = getattr(self, "_mark_pick_btn", None)
        if mark_btn is not None and mark_btn.isChecked():
            mark_btn.setChecked(False)           # one picker armed at a time
        try:
            self._pick_tool = QgsMapToolEmitPoint(self.canvas)
            self._pick_tool.canvasClicked.connect(self._on_map_pick)
            self._prev_tool = self.canvas.mapTool()
            self.canvas.setMapTool(self._pick_tool)
            self.iface.messageBar().pushInfo(
                "Landslide", "Click the event location on the map.")
        except Exception as e:
            self._append_log(f"Could not start the map picker: {e}")
            self.pick_btn.setChecked(False)

    def _end_pick(self):
        """Put the previous map tool back, so the canvas is not left armed."""
        tool = getattr(self, "_pick_tool", None)
        if tool is None:
            return
        try:
            tool.canvasClicked.disconnect(self._on_map_pick)
        except (TypeError, RuntimeError):
            pass
        try:
            prev = getattr(self, "_prev_tool", None)
            if prev is not None:
                self.canvas.setMapTool(prev)
            else:
                self.canvas.unsetMapTool(tool)
        except (AttributeError, RuntimeError):
            pass
        self._pick_tool = None
        self._prev_tool = None

    def _on_map_pick(self, point, button):
        """Write a clicked canvas point into the latitude/longitude fields."""
        p = self._wgs84(point, self.canvas.mapSettings().destinationCrs())
        if p is None:
            self._warn("Could not convert that map position to latitude/longitude. "
                       "Check the project's coordinate system.")
            return
        self._set_lat_lon(p.y(), p.x())
        self.pick_btn.setChecked(False)          # one click, one point

    def _use_map_centre(self):
        p = self._wgs84(self.canvas.center(),
                        self.canvas.mapSettings().destinationCrs())
        if p is None:
            self._warn("Could not convert the map centre to latitude/longitude. "
                       "Check the project's coordinate system.")
            return
        self._set_lat_lon(p.y(), p.x())

    def _set_lat_lon(self, lat, lon):
        self.lat_edit.setText(f"{lat:.6f}")
        self.lon_edit.setText(f"{lon:.6f}")
        self._append_log(f"Location picked: {lat:.6f}, {lon:.6f}")
        self.iface.messageBar().pushInfo(
            "Landslide", f"Location set to {lat:.5f}, {lon:.5f}")

    # ---------- run / search ----------
    def _collect(self):
        """Validate inputs and build the shared CLI args, or return None.

        Returns (python, script, project, out, args) where `args` is everything
        common to a full Run and a Search/Preview dry-run."""
        try:
            lat = float(self.lat_edit.text().strip())
            lon = float(self.lon_edit.text().strip())
        except ValueError:
            self._warn("Enter valid numeric latitude and longitude.")
            return None
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            self._warn("Latitude must be -90..90 and longitude -180..180.")
            return None
        out = self.results_dir()        # this project's folder once it's saved
        # One shared, actionable refusal that opens the Setup box, instead of
        # dead-end strings naming a "venv".
        launch = self.pipeline_launch()
        if launch is None:
            return None
        python, script, project = launch
        os.makedirs(out, exist_ok=True)

        when = self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm")
        # cloud filter off -> 100, which run_single/imagery read as "no cap" and
        # drop the eo:cloud_cover predicate entirely (not the same as 'lt 100',
        # which would still discard overcast and metadata-less scenes).
        max_cloud = (self.cloud_spin.value() if self.cloud_filter_check.isChecked()
                     else 100.0)
        args = [
            "--lat", f"{lat:.6f}", "--lon", f"{lon:.6f}",
            "--datetime", when, "--radius-km", f"{self.radius_spin.value():.2f}",
            "--pre-days", str(self.pre_slider.value()),
            "--post-days", str(self.post_slider.value()),
            "--prefer", self.source_combo.currentData(),
            "--max-cloud", f"{max_cloud:.0f}",
            "--out", out,
        ]
        # which review layers to download (ignored by the Search dry-run). Always
        # pass the explicit list so "all checked" and "none checked" stay distinct.
        scenes = [k for k, cb in self.scene_checks.items() if cb.isChecked()]
        if scenes:
            args += ["--scenes", ",".join(scenes)]
        # Stamp the catalogue key onto the outputs when a detection is loaded, so
        # the filenames and metadata.json can be joined back to the seismic
        # catalogue instead of carrying a datetime-derived id only this run knows.
        det = getattr(self, "detection", None)
        if det is not None and det.event_id:
            args += ["--event-id", det.event_id]
        return python, script, project, out, args

    def _busy(self, on):
        self.progress.setVisible(on)
        self.run_btn.setEnabled(not on)
        self.search_btn.setEnabled(not on)
        self.cancel_btn.setEnabled(on)
        # enabled only when idle AND a streamable scene (S2 or Landsat) is in hand
        self.map_preview_btn.setEnabled(
            (not on) and bool(self._best_streamable("pre") or self._best_streamable("post")))

    def _checked_scene_selection(self):
        """Hand-picked scenes to download, from the table's ticked checkboxes.

        Returns one of:
          dict(source, pre=[ids], post=[ids]) — the Sentinel-2 / Landsat scenes to
            run. EITHER side may be empty: a post-only (or pre-only) run is valid
            and produces that side's imagery, just no change rasters, which need
            both sides to subtract. That matters for a fresh event where nothing
            usable was acquired before it yet.
          None — nothing ticked at all, so the caller decides what to do;
          str  — an error message (mixed sources) to show and abort, so a
            half-made selection isn't silently ignored.
        Only Sentinel-2 / Landsat scenes are hand-pickable; PlanetScope is left to
        the automatic path (and ignored here even if ticked)."""
        picked = {"pre": [], "post": []}
        sources = set()
        for r in range(self.table.rowCount()):
            cell = self.table.item(r, 0)
            if cell is None or cell.checkState() != Qt.CheckState.Checked:
                continue
            source = cell.data(Qt.ItemDataRole.UserRole + 1)
            cid = cell.data(Qt.ItemDataRole.UserRole + 2)
            side = cell.data(Qt.ItemDataRole.UserRole + 3)
            if source not in STREAMABLE or not cid or side not in picked:
                continue   # PlanetScope / id-less rows aren't hand-pickable
            picked[side].append(cid)
            sources.add(source)
        if not picked["pre"] and not picked["post"]:
            return None   # nothing streamable ticked
        if len(sources) > 1:
            return ("Tick scenes from a single source — all Sentinel-2 OR all "
                    "Landsat. They can't be composited together.")
        return dict(source=next(iter(sources)), pre=picked["pre"], post=picked["post"])

    def _search_signature(self):
        """The inputs that define WHICH candidate scenes a Search lists and how
        they're labelled: location, event date, AOI radius, and the pre/post
        window. The table's rows (and their ticked scene IDs) are only meaningful
        for these exact values, so _run compares this against the signature
        captured at Search time to reject a stale table — see _run."""
        return (
            self.lat_edit.text().strip(),
            self.lon_edit.text().strip(),
            self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm"),
            f"{self.radius_spin.value():.2f}",
            self.pre_slider.value(),
            self.post_slider.value(),
        )

    def _run(self):
        if not any(cb.isChecked() for cb in self.scene_checks.values()):
            self._warn("Select at least one layer to export.")
            return
        # The listed scenes belong to the last Search / Preview. If the location or
        # event date has changed since then, the table is stale: a Run rebuilds its
        # --datetime and output folder from the CURRENT inputs, so it would download
        # those old scenes under the new date (mislabelling them). Force a fresh
        # Search rather than guess. An empty table is the automatic path — nothing
        # ticked to protect — and is left alone.
        if self.table.rowCount() > 0 and self._search_signature() != self._search_sig:
            self._warn("Location / event date changed since the last Search / "
                       "Preview, so the listed scenes are from the old search. Run "
                       "Search / Preview again so the candidates match the current "
                       "inputs before downloading.")
            return
        sel = self._checked_scene_selection()
        if isinstance(sel, str):
            self._warn(sel)
            return
        # Rows on the table but none ticked: don't quietly fall back to the
        # automatic ranking and download scenes that weren't chosen. Only an empty
        # table (no Search yet) leaves the run nothing to go on, and there the
        # automatic pick is the whole point.
        if sel is None and self.table.rowCount() > 0:
            self._warn("Tick the scene(s) you want to download in the table "
                       "(either side alone is fine), or run Search / Preview "
                       "again to let the Run pick automatically.")
            return
        c = self._collect()
        if c is None:
            return
        python, script, project, out, args = c
        # radius the run is actually launching with, so _load_layers can name the
        # run folder for it even if the spinner is nudged while the run executes.
        self._run_radius = self.radius_spin.value()
        if sel:
            # only pass the sides that were actually ticked — a missing side means
            # "don't fetch that side", not "fall back to the automatic search"
            for side in ("pre", "post"):
                if sel[side]:
                    args = args + [f"--{side}-scene-ids", ",".join(sel[side])]
        self.log.clear()
        if sel:
            parts = [f"{len(sel[s])} {s}" for s in ("pre", "post") if sel[s]]
            self._append_log(
                f"Manual scene selection: downloading {' + '.join(parts)} "
                f"{sel['source']} scene(s) you ticked — nothing else "
                f"(automatic ranking and PlanetScope skipped).")
            if not sel["pre"] or not sel["post"]:
                missing = "pre" if not sel["pre"] else "post"
                self._append_log(
                    f"  one-sided run: no {missing} scene ticked, so the {missing} "
                    f"imagery and the change rasters (dNDVI / dNDSI / dBrightness, "
                    f"which subtract one side from the other) are skipped.")
        self._busy(True)
        self.task = PipelineTask(python, script, project, args, out)
        self.task.logLine.connect(self._append_log)   # queued: worker -> GUI thread
        self.task.taskCompleted.connect(self._on_done)
        self.task.taskTerminated.connect(self._on_done)
        QgsApplication.taskManager().addTask(self.task)

    def _search(self):
        c = self._collect()
        if c is None:
            return
        python, script, project, out, args = c
        args = args + ["--search-only"]
        if not self.cloud_filter_check.isChecked():
            # Unticked: search as far out as the filter would and list the cloudier
            # scenes on the nearest dates too, so unticking only ever ADDS rows. It
            # used to list just the nearest scenes and dropped the clear ones the
            # filter had found further out (Willow 2026-11-14 at 0.0%, the only clear
            # post-event view; 2026-11-20 audit). A Run keeps --max-cloud 100.
            i = args.index("--max-cloud")
            args[i + 1] = f"{self.cloud_spin.value():.0f}"
            args.append("--show-cloudy")
        # remember what this search was run under; _run rejects the table once any
        # of these change (so old scenes can't download under a new date/location).
        self._search_sig = self._search_signature()
        self.log.clear()
        # drop the old result BEFORE emptying the table: clearing rows fires a
        # selection change, and the footprint refresh that hangs off it would
        # otherwise redraw every stale candidate on its way out.
        self._search_result = None    # invalidate map-preview until new results land
        self.table.setRowCount(0)
        self._preview_pix = None
        self.preview.setText("Select a scene to preview its browse image.")
        self._clear_gallery()
        self._clear_footprints()      # stale footprints go until the new search lands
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

    def _on_search_done(self):
        self._busy(False)
        result = getattr(self.task, "result", None)
        self.task = None
        if not result:
            self.report_failure("The scene search did not finish.")
            return
        self._search_result = result
        self._fill_table(result)
        self._load_gallery(result)
        if self.footprint_check.isChecked():
            self._draw_footprints(log=True)
        ocm_warn = None
        for note in result.get("notes", []):
            self._append_log("note: " + note)
            if note.lstrip().startswith("⚠") and "OmniCloudMask" in note:
                ocm_warn = note.lstrip("⚠ ").strip()
        # the map preview renders via the data API (Sentinel-2 or Landsat); enable
        # it only when there's a streamable scene on at least one side.
        has_streamable = bool(self._best_streamable("pre") or self._best_streamable("post"))
        self.map_preview_btn.setEnabled(has_streamable)
        npre, npost = len(result.get("pre", [])), len(result.get("post", []))
        failed = result.get("failed") or []
        why = "; ".join(failed)
        bar = self.iface.messageBar()
        if failed and not (npre or npost):
            # The search itself raised (no answer from Planetary Computer, …), so
            # nothing was searched. "Found 0 scenes" reads as an empty sky and sends
            # you off loosening filters that were never applied (planet_tab had the
            # same fix in cd036e5; this tab never read 'failed').
            self._append_log(f"Search FAILED — no scenes are listed because none "
                             f"were searched: {why}")
            bar.pushWarning(
                "Landslide", f"Search failed, so no scenes are listed ({why}). Your "
                "filters aren't the cause: press Search again, and if it keeps "
                "failing check your connection and the Log.")
            return
        summary = search_summary(result)
        if failed:
            # one source answered, the other didn't (Auto searches both)
            self._append_log(f"Search FAILED for part of it: {why}")
            bar.pushWarning("Landslide", f"{summary} Not searched: {why}.")
        else:
            bar.pushInfo("Landslide", summary)
        # A quiet fall-back to the SCL/QA lower bound is exactly what looked like
        # "the cloud % is inaccurate", so shout it in the message bar (not just the
        # log) with the reason and the fix. Pushed last, so it sits on top.
        if ocm_warn:
            bar.pushWarning("Landslide — cloud %", ocm_warn)

    def _fill_table(self, result):
        pre = result.get("pre", [])
        post = result.get("post", [])
        # The dry-run lists every acquisition near the event (clouds included — see
        # imagery.search_event). We mark the best review scene per side by what a
        # usable before/after actually needs (see _rank_like_run): ★ = covers the
        # event point, fills the most of the AOI box, and is least cloudy; ✓ = also
        # among the best-covering low-cloud scenes; plain/greyed = less coverage,
        # cloudier, or off-point entirely. The marks are a SUGGESTION — the ticks
        # decide, and a 'cloudy' (whole-scene) row is often clear over the point.
        sel = self._run_selection(pre, post, result.get("params", {}))
        rows = [("pre", c) for c in pre] + [("post", c) for c in post]
        self.table.setRowCount(len(rows))
        off_point = 0                    # scenes whose footprint misses the epicentre
        n_bad = 0                        # scenes whose pixels are corrupt (bad_data)
        for r, (side, c) in enumerate(rows):
            info = sel[side]
            cid = c.get("id")
            covers_pt = self._covers_event(c)
            if not covers_pt:
                off_point += 1
            cover_frac = self._aoi_coverage(c)          # 0..1 of the AOI box filled
            is_top = cid is not None and cid == info["top"]
            in_comp = cid in info["used"]
            date = (c.get("date") or "")[:16].replace("T", " ")
            gap = "" if c.get("gap_days") is None else str(c["gap_days"])
            # "Cloud" column = cloud over YOUR AOI (per-pixel). A leading "~"
            # marks the fallback to the whole-scene eo:cloud_cover when the AOI
            # number couldn't be measured, so the two are never confused. A
            # leading ❄ marks a snow-swamped AOI, where the number is only a
            # lower bound (cloud over snow reads as snow — see SNOW_UNRELIABLE_PCT).
            aoi_cloud = c.get("aoi_cloud_pct")
            aoi_snow = c.get("aoi_snow_pct")
            aoi_method = c.get("aoi_cloud_method")   # 'ocm' | 'scl' | None
            scene_cloud = c.get("cloud_pct")
            snow_swamped = (aoi_cloud is not None and aoi_snow is not None
                            and aoi_snow >= SNOW_UNRELIABLE_PCT)
            if aoi_cloud is not None:
                cloud = f"{aoi_cloud:.0f}%"
                if snow_swamped:
                    cloud = f"{CLOUD_SNOW_MARK} " + cloud
            elif scene_cloud is not None:
                cloud = f"~{scene_cloud:.0f}%"
            else:
                cloud = ""
            cover = f"{cover_frac*100:.0f}"
            marker = "★ " if is_top else ("✓ " if in_comp else "  ")
            cells = [marker + side, date, gap, cloud, cover,
                     c.get("source", ""), c.get("id", "")]
            base = PRE_BG if side == "pre" else POST_BG
            bg = base.darker(112) if is_top else base   # the run's pick a touch darker
            fg = ROW_FG if in_comp else MUTED_FG        # grey the rows a Run won't use
            for col, val in enumerate(cells):
                item = QTableWidgetItem(val)
                item.setBackground(QBrush(bg))
                item.setForeground(QBrush(fg))
                if is_top:
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                self.table.setItem(r, col, item)
            # stash the browse URL + source + scene id + side on the row, for the
            # preview and the manual run-selection checkbox.
            side_item = self.table.item(r, 0)
            side_item.setData(Qt.ItemDataRole.UserRole, c.get("thumb_url"))
            side_item.setData(Qt.ItemDataRole.UserRole + 1, c.get("source", ""))
            side_item.setData(Qt.ItemDataRole.UserRole + 2, c.get("id"))
            side_item.setData(Qt.ItemDataRole.UserRole + 3, side)
            # checkbox = use this scene — 'Preview on map' renders the ticked rows
            # and a Run downloads exactly them. NOTHING starts ticked: pre-ticking
            # the ★ meant a Run silently composited it alongside whatever you had
            # picked, so the only way to run one chosen scene was to notice the ★
            # and untick it. Hand-pickable for Sentinel-2 / Landsat.
            side_item.setFlags(side_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            side_item.setCheckState(Qt.CheckState.Unchecked)
            if c.get("thumb_url"):
                self.table.item(r, 6).setToolTip(c["thumb_url"])
            # colour the Cloud and Coverage numbers themselves, green/amber/red by
            # the value the cell prints (theme.cloud_color / coverage_color). A
            # "~" whole-scene cloud value is coloured too — the ~ already says it
            # is not the AOI number. Set here (before the off-point muting below),
            # so a scene that misses the point still greys out wholesale — its
            # colours are moot there anyway.
            cloud_item = self.table.item(r, 3)
            # Grey the number only when it is genuinely untrustworthy: a snow-swamped
            # AOI with a reassuring green/amber reading that came from the SCL/QA
            # FALLBACK (a lower bound over snow). OmniCloudMask accounts for
            # cloud-over-snow — that is the whole reason we switched — so an 'ocm'
            # number keeps its true green/amber/red colour even when snow-swamped.
            mask_color = (snow_swamped and aoi_cloud <= CLOUD_AMBER_MAX
                          and aoi_method != "ocm")
            shown_cloud = aoi_cloud if aoi_cloud is not None else scene_cloud
            cloud_item.setForeground(QBrush(
                CLOUD_UNKNOWN if mask_color else cloud_color(shown_cloud)))
            self.table.item(r, 4).setForeground(QBrush(coverage_color(cover_frac * 100)))
            if aoi_cloud is not None:
                tip = (f"Cloud, cirrus & shadow over your AOI: {aoi_cloud:.0f}%.\n"
                       f"Green ≤{CLOUD_GREEN_MAX:.0f}% · amber ≤{CLOUD_AMBER_MAX:.0f}% "
                       f"· red above.")
                if aoi_method == "ocm":
                    tip += ("\nMeasured by OmniCloudMask (neural cloud+shadow "
                            "mask that judges cloud by local contrast, so it is "
                            "not fooled by bright snow).")
                elif aoi_method == "scl":
                    tip += ("\nOmniCloudMask unavailable — from the SCL/QA "
                            "classification band, a LOWER BOUND over snow.")
                if scene_cloud is not None:
                    tip += f"\nWhole scene (eo:cloud_cover): {scene_cloud:.0f}%."
                if snow_swamped and aoi_method == "ocm":
                    # OCM already handles cloud-over-snow, so this is a residual-risk
                    # note, not a "don't trust the number" warning.
                    tip += (f"\n\n{CLOUD_SNOW_MARK} Snow-dominated AOI "
                            f"({aoi_snow:.0f}% snow/ice). This number is usable — "
                            f"but thin cirrus over bright ice is the residual blind "
                            f"spot of every optical mask, so give the thumbnail a "
                            f"glance here.")
                elif snow_swamped:
                    tip += (f"\n\n{CLOUD_SNOW_MARK} Snow-swamped AOI: "
                            f"{aoi_snow:.0f}% of the measured pixels are classed "
                            f"snow/ice. Over glaciers the classifier often labels "
                            f"cloud AS snow, which this count excludes — so the "
                            f"cloud % is only a LOWER BOUND and may look clear when "
                            f"it isn't. Judge this scene by its thumbnail, not the "
                            f"number.")
            else:
                tip = ("AOI cloud unavailable — the footprint may miss your AOI box, "
                       "or the classification read failed, so this is the WHOLE-scene "
                       "value (shown with a ~), coloured on the same scale: "
                       f"green ≤{CLOUD_GREEN_MAX:.0f}% · amber ≤{CLOUD_AMBER_MAX:.0f}% "
                       "· red above.\n")
                tip += (f"Whole scene (eo:cloud_cover): {scene_cloud:.0f}%."
                        if scene_cloud is not None else "No cloud metric reported.")
            cloud_item.setToolTip(tip)
            self.table.item(r, 4).setToolTip(
                f"Footprint covers {cover}% of the AOI box — how much of the area "
                f"has pixels, NOT how cloudy it is (that's the Cloud column).\n"
                f"Green ≥{COVER_GREEN_MIN:.0f}% · amber ≥{COVER_AMBER_MIN:.0f}% "
                f"· red below."
                + ("" if covers_pt else "\n⚠ Does NOT cover the event point itself."))
            if is_top:
                side_item.setToolTip(
                    f"★ Best scene on this side: covers the event point and the most "
                    f"of the AOI ({cover}%) with the least cloud. A suggestion, not a "
                    f"selection — it is NOT ticked for you.")
            elif in_comp:
                side_item.setToolTip(
                    "✓ Also among the best-covering, low-cloud scenes on this side, "
                    "so it's another reasonable pick.")
            else:
                side_item.setToolTip(
                    "Ranked below the suggestion (less AOI coverage, or cloudier "
                    "over the AOI). The Cloud column is measured over your AOI now, "
                    "not the whole scene — but still check the thumbnail, since a "
                    "few percent can sit right on the point.")
            side_item.setToolTip(
                side_item.toolTip() + "\n\nTick the checkbox to use this scene: a "
                "Run downloads EXACTLY the ticked rows (and 'Preview on map' "
                "renders them). Nothing else is added. Sentinel-2 / Landsat only — "
                "PlanetScope has its own tab.")
            if not covers_pt:
                # muted text flags it visually; the tooltip says why it's demoted
                for col in range(self.table.columnCount()):
                    it = self.table.item(r, col)
                    if it is not None:
                        it.setForeground(QBrush(MUTED_FG))
                side_item.setToolTip(
                    side_item.toolTip() + "\n\n⚠ This scene's footprint does NOT "
                    "cover the epicentre — its acquisition leaves the event point "
                    "in a nodata gap, so it is ranked last and won't be the "
                    "Preview-on-map default. It still lists in case you want the "
                    "surrounding area.")
            bad = c.get("bad_data")
            if bad:
                # Corrupt pixels (see imagery.WRAPPED_DN_MAX): never ★/✓ (dropped in
                # _rank_like_run) and not tickable — a Run on it can only fail. Its
                # cloud % was measured on noise, so the number is replaced, not shown.
                n_bad += 1
                for col in range(self.table.columnCount()):
                    it = self.table.item(r, col)
                    if it is not None:
                        it.setForeground(QBrush(MUTED_FG))
                cloud_item.setText("bad data")
                cloud_item.setForeground(QBrush(CLOUD_HEAVY))
                cloud_item.setToolTip(bad)
                side_item.setFlags(side_item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                side_item.setData(Qt.ItemDataRole.CheckStateRole, None)    # no checkbox at all
                side_item.setToolTip(f"✕ {bad}")
        if n_bad:
            self._append_log(
                f"note: {n_bad} of {len(rows)} candidate scene(s) are corrupt on "
                f"Planetary Computer (bands cut to 8 bits — they render black); "
                f"they are greyed out and can't be ticked or starred.")
        if off_point:
            self._append_log(
                f"note: {off_point} of {len(rows)} candidate scene(s) do not cover "
                f"the epicentre (footprint clips the AOI but misses the point); "
                f"they are ranked last so the ★ and Preview-on-map favour scenes "
                f"that actually cover the event point.")
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

    # ---------- replicate fetch_event's scene selection (for the ★/preview) ----------
    def _rank_like_run(self, cands, cloud_weight, auto_window):
        """Order candidates for the ★ / Preview-on-map: the scene that best covers
        the point AND the AOI, with the least cloud.

        Keys, in order:
          1. covers the epicentre (a scene that leaves the point in a nodata gap is
             useless for a before/after there, so it sinks below every one that
             covers it, whatever else it has going for it);
          2. AOI coverage, bucketed to 5% (the scene filling the most of the search
             box — fewest nodata gaps over the area);
          3. cloud cover over the AOI, least first (falls back to the whole-scene
             metric when the AOI number is missing; only breaks ties between
             similarly-covering scenes — which is why coverage is bucketed);
          4. gap_days, nearest the event last, as a final tiebreaker.
        cloud_weight / auto_window no longer reshuffle this: coverage of the point
        and the area is what makes a review scene usable, so it leads regardless of
        which Run mode produced the candidates.

        A scene flagged bad_data (corrupt pixels, see imagery.WRAPPED_DN_MAX) is left
        out entirely, so it can never be the ★, a ✓ or the Preview-on-map default —
        its cloud % was read off noise and once came out 0%, winning the ★."""
        cands = [c for c in cands if not c.get("bad_data")]

        def covers(c):
            return 0 if self._covers_event(c) else 1        # point-covering first

        def cov_bucket(c):
            return -round(self._aoi_coverage(c) * 20)       # 5% bins, most first

        def cloud(c):
            v = c.get("aoi_cloud_pct")          # cloud over the AOI, when measured
            if v is None:
                v = c.get("cloud_pct")          # else the whole-scene metric
            return 100.0 if v is None else v

        def gap(c):
            g = c.get("gap_days")
            return 1e9 if g is None else g

        return sorted(cands, key=lambda c: (covers(c), cov_bucket(c), cloud(c), gap(c)))

    def _run_selection(self, pre, post, params):
        """Which scenes to mark per side: {'pre'/'post': {top, used}}.

        Picks the source a Run would use (explicit --prefer, else the first of
        Planet→Sentinel-2→Landsat with scenes on both sides), then ranks that
        source's scenes by point+AOI coverage and cloud (see `_rank_like_run`).
        `top` (the ★) is the scene the preview should show — best coverage of the
        point and the box, least cloud; `used` (the ✓ set) is the top 1
        (auto-window) or top 6 of that ranking."""
        cw = params.get("cloud_weight", 0.5)
        cw = 0.5 if cw is None else cw
        auto = bool(params.get("auto_window"))
        prefer = params.get("prefer", "auto")
        label_for = {"planet": "PlanetScope", "s2": "Sentinel-2", "landsat": "Landsat"}

        def of(rows, src):
            return [c for c in rows if c.get("source") == src]

        if prefer in label_for:
            source = label_for[prefer]
        else:  # 'auto': fetch_event's source priority, first with both sides covered
            source = next((s for s in ("PlanetScope", "Sentinel-2", "Landsat")
                           if of(pre, s) and of(post, s)), None)
        out = {}
        for side, rows in (("pre", pre), ("post", post)):
            ranked = self._rank_like_run(of(rows, source), cw, auto) if source else []
            used = ranked[:1] if auto else ranked[:6]
            out[side] = dict(top=ranked[0].get("id") if ranked else None,
                             used={c.get("id") for c in used})
        return out

    # ---------- scene preview ----------
    def _preview_selected(self):
        # keep the footprint overlay in sync with the selection (selected rows
        # only; all candidates when nothing is selected)
        if self.footprint_check.isChecked():
            self._draw_footprints()
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        cell = self.table.item(rows[0].row(), 0)
        if not cell:
            return
        primary = self._scene_preview_url(cell)
        baked = cell.data(Qt.ItemDataRole.UserRole)
        baked = self._auth_thumb_url(baked, cell.data(Qt.ItemDataRole.UserRole + 1)) if baked else None
        url = primary or baked
        if not url:
            self._preview_pix = None
            self.preview.setText("No browse image available for this scene.")
            return
        # If we built a snow-safe render URL, keep the baked thumbnail as a fallback
        # so a render hiccup degrades to the old preview rather than to nothing.
        fb = baked if (primary and baked and primary != baked) else None
        self._fetch_preview(url, fallback=fb)

    def _preview_url_for(self, source, item_id, thumb_url, max_size=1024):
        """Browse-image URL for a scene, shared by the table preview and the gallery.

        Sentinel-2: the raw SR bands as a GeoTIFF, tone-mapped locally with the HDR
        curve when it lands (see _pixmap_from). Landsat: a data-API Highlight
        Optimized Natural Color PNG. Either way ice keeps its texture instead of a
        'visual' TCI's blown-out white, and no SAS signing is needed. PlanetScope
        (and anything with no data-API render): its baked rendered_preview/thumbnail,
        signed for Planet."""
        cfg = HIGHLIGHT_RENDER.get(source)
        if cfg and item_id:
            ext = "tif" if cfg.get("hdr") else "png"
            return (f"{PC_DATA_URL}/item/preview.{ext}?collection={cfg['collection']}"
                    f"&item={item_id}&{cfg['query']}&max_size={max_size}")
        return self._auth_thumb_url(thumb_url, source) if thumb_url else None

    def _scene_preview_url(self, cell):
        """Browse-image URL for the selected table row's scene (large preview)."""
        return self._preview_url_for(cell.data(Qt.ItemDataRole.UserRole + 1),
                                     cell.data(Qt.ItemDataRole.UserRole + 2),
                                     cell.data(Qt.ItemDataRole.UserRole), max_size=1024)

    def _auth_thumb_url(self, url, source):
        # Planet browse PNGs need the API key; STAC rendered previews are public.
        # Ask the PlanetScope tab, which owns the key and where it is saved: its
        # account/pasted key outranks a stray PL_API_KEY env var, as it does there.
        if source == "PlanetScope" and "api_key=" not in url:
            tab = getattr(self, "planet_tab", None)
            key = tab._api_key() if tab is not None else os.environ.get("PL_API_KEY")
            if key:
                url += ("&" if "?" in url else "?") + "api_key=" + key
        return url

    def _s2_offset_for(self, item_id):
        """BOA offset (DN) for a Sentinel-2 scene in the last search, by id."""
        info = self._candidate_by_id(item_id)
        return hdr_render.s2_boa_offset(info[1] if info else None)

    @staticmethod
    def _read_raw_rgb(ds, offset):
        """Reflectance (3, H, W), NaN = nodata, from a raw data-API GeoTIFF: three
        uint16 bands plus the mask band the API appends (0 = outside the scene)."""
        dn = ds.ReadAsArray()
        refl = hdr_render.s2_reflectance(dn[:3], offset)
        if dn.shape[0] >= 4:
            refl[:, dn[3] == 0] = np.nan
        return refl

    def _pixmap_from(self, data, qurl):
        """QPixmap for a preview/gallery reply, or None if it won't decode.

        A GeoTIFF is a raw Sentinel-2 band fetch (HIGHLIGHT_RENDER 'hdr'): tone-map it
        with the HDR curve, per-scene white anchor. Anything else is an already-
        rendered image (Landsat PNG, Planet thumbnail) and loads as-is."""
        raw = bytes(data)
        if raw[:4] not in (b"II*\x00", b"MM\x00*"):
            pix = QPixmap()
            return pix if pix.loadFromData(data) else None
        item_id = QUrlQuery(qurl).queryItemValue("item")
        vsi = f"/vsimem/landslide_preview_{id(raw)}.tif"
        try:
            gdal.FileFromMemBuffer(vsi, raw)
            ds = gdal.Open(vsi)
            if ds is None or ds.RasterCount < 3:
                return None
            refl = self._read_raw_rgb(ds, self._s2_offset_for(item_id))
            ds = None
        finally:
            gdal.Unlink(vsi)
        white, _ = hdr_render.hdr_white([refl])
        rgb = hdr_render.hdr_rgb(refl, white)
        h, w = rgb.shape[1:]
        rgba = np.empty((h, w, 4), dtype=np.uint8)
        rgba[..., :3] = np.moveaxis(rgb, 0, -1)
        rgba[..., 3] = np.where(np.any(rgb > 0, axis=0), 255, 0)
        img = QImage(rgba.tobytes(), w, h, 4 * w, QImage.Format.Format_RGBA8888)
        return QPixmap.fromImage(img.copy())   # copy: detach from the bytes buffer

    def _fetch_preview(self, url, fallback=None):
        self._preview_pix = None
        self._preview_fallback = fallback
        self.preview.setText("Loading preview…")
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._preview_reply = reply
        reply.finished.connect(lambda r=reply: self._preview_loaded(r))

    def _preview_loaded(self, reply):
        # ignore stale replies (user clicked another row before this one returned)
        if reply is not self._preview_reply:
            reply.deleteLater()
            return
        self._preview_reply = None
        ok = reply.error() == QNetworkReply.NetworkError.NoError
        data = reply.readAll()
        reply.deleteLater()
        pix = self._pixmap_from(data, reply.url()) if ok and not data.isEmpty() else None
        if pix is None:
            fb = self._preview_fallback
            if fb:  # render URL failed — fall back to the baked thumbnail once
                self._preview_fallback = None
                self._fetch_preview(fb)
                return
            self.preview.setText("Preview unavailable for this scene.")
            return
        self._preview_fallback = None
        self._preview_pix = pix
        self._render_preview()

    def _render_preview(self):
        if not getattr(self, "preview", None) or self._preview_pix is None:
            return
        self.preview.setPixmap(self._preview_pix.scaled(
            max(self.preview.width(), 1), max(self.preview.height(), 1),
            Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale_fonts()    # grow/shrink text with the dock size
        self._render_preview()   # keep the preview fit to the pane as it resizes

    def _rescale_fonts(self):
        """Scale the base font by how far the dock's size departs from the baseline.

        Driven off the dock's OWN width/height (a stable size set by the user
        dragging the dock), not the scrolled content — so changing the font can't
        feed back into another resize and oscillate. The new font is set on the
        dock, which Qt propagates to every child widget that hasn't overridden its
        own font."""
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        scale = math.sqrt((w / FONT_BASE_W) * (h / FONT_BASE_H))
        scale = max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, scale))
        if self._last_font_scale is not None and abs(scale - self._last_font_scale) < 0.02:
            return                       # negligible change -> skip the relayout
        self._last_font_scale = scale
        f = self.font()
        if self._base_font_pt > 0:
            f.setPointSizeF(round(self._base_font_pt * scale, 1))
        elif self._base_font_px > 0:
            f.setPixelSize(max(1, round(self._base_font_px * scale)))
        else:                            # neither reported -> assume 9 pt default
            f.setPointSizeF(round(9.0 * scale, 1))
        self.setFont(f)

    # ---------- quicklook gallery (all candidates' thumbnails at once) ----------
    def _clear_gallery(self):
        """Abort any in-flight thumbnail fetches and tear down the tile grid, so a
        fresh search rebuilds from scratch instead of stacking onto the old one."""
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
        """Fill the gallery with every pre and post candidate's browse thumbnail.

        Grouped Before/After; each tile is clickable and selects the matching table
        row (which drives the big preview and Preview on map). Thumbnails load
        asynchronously so the UI stays responsive."""
        self._clear_gallery()
        for side, title in (("pre", "Before"), ("post", "After")):
            cands = result.get(side, [])
            if not cands:
                continue
            nd = count_dates(cands)
            self.gallery_layout.addWidget(QLabel(
                f"<b>{title}</b> ({len(cands)} scene{'s' if len(cands) != 1 else ''} "
                f"on {nd} date{'s' if nd != 1 else ''})"))
            host = QWidget()
            grid = QGridLayout(host)
            grid.setContentsMargins(0, 0, 0, 0)
            cols = 3
            for i, c in enumerate(cands):
                grid.addWidget(self._make_gallery_tile(c), i // cols, i % cols)
            self.gallery_layout.addWidget(host)

    def _make_gallery_tile(self, c):
        date = (c.get("date") or "")[:10]
        # cloud over the AOI where measured; a leading "~" falls back to the
        # whole-scene metric and a leading ❄ marks a snow-dominated AOI — matching
        # the table's Cloud column.
        aoi_cloud = c.get("aoi_cloud_pct")
        aoi_snow = c.get("aoi_snow_pct")
        aoi_method = c.get("aoi_cloud_method")   # 'ocm' | 'scl' | None
        scene_cloud = c.get("cloud_pct")
        snow_swamped = (aoi_cloud is not None and aoi_snow is not None
                        and aoi_snow >= SNOW_UNRELIABLE_PCT)
        if aoi_cloud is not None:
            cloud = f"{aoi_cloud:.0f}%"
            if snow_swamped:
                cloud = f"{CLOUD_SNOW_MARK} " + cloud
        elif scene_cloud is not None:
            cloud = f"~{scene_cloud:.0f}%"
        else:
            cloud = "—"
        bad = c.get("bad_data")          # corrupt pixels: no cloud % worth showing
        if bad:
            cloud = "bad data"
        gap = "" if c.get("gap_days") is None else f"{c['gap_days']}d"
        src = c.get("source", "")
        cid = c.get("id")
        tile = QToolButton()
        tile.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        tile.setIconSize(QSize(128, 128))
        tile.setFixedWidth(150)
        tile.setAutoRaise(True)
        tile.setText(f"{date}\n{src}\ncloud {cloud} · {gap}")
        cloud_tip = (f"cloud over AOI {cloud}" if aoi_cloud is not None
                     else f"whole-scene cloud {cloud}")
        tip = f"{src}\n{cid}\n{date}   {cloud_tip}   gap {gap}"
        if snow_swamped and aoi_method == "ocm":
            tip += (f"\n{CLOUD_SNOW_MARK} snow-dominated AOI ({aoi_snow:.0f}% "
                    f"snow/ice) — number is usable; glance at the thumbnail for "
                    f"thin cirrus.")
        elif snow_swamped:
            tip += (f"\n{CLOUD_SNOW_MARK} snow-swamped AOI ({aoi_snow:.0f}% "
                    f"snow/ice) — cloud % is a lower bound; judge by the thumbnail.")
        if bad:
            tip = f"{src}\n{cid}\n{date}\n✕ {bad}"
        tile.setToolTip(tip)
        tile.clicked.connect(lambda _=False, x=cid: self._select_row_by_id(x))
        url = self._preview_url_for(src, cid, c.get("thumb_url"), max_size=512)
        if url:
            baked = (self._auth_thumb_url(c.get("thumb_url"), src)
                     if c.get("thumb_url") else None)
            fb = baked if (baked and baked != url) else None
            self._fetch_gallery_thumb(tile, url, fallback=fb)
        else:
            tile.setText(tile.text() + "\n(no preview)")
        return tile

    def _fetch_gallery_thumb(self, tile, url, fallback=None):
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._gallery_replies.append(reply)
        reply.finished.connect(
            lambda r=reply, t=tile, fb=fallback: self._gallery_thumb_loaded(r, t, fb))

    def _gallery_thumb_loaded(self, reply, tile, fallback):
        if reply in self._gallery_replies:
            self._gallery_replies.remove(reply)
        ok = reply.error() == QNetworkReply.NetworkError.NoError
        data = reply.readAll()
        reply.deleteLater()
        pix = self._pixmap_from(data, reply.url()) if ok and not data.isEmpty() else None
        if pix is not None:
            try:
                tile.setIcon(QIcon(pix))
            except RuntimeError:
                pass   # tile was torn down by a newer search
            return
        if fallback:   # render URL failed — try the baked thumbnail once
            self._fetch_gallery_thumb(tile, fallback)
            return
        try:
            tile.setText(tile.text() + "\n(no preview)")
        except RuntimeError:
            pass

    def _select_row_by_id(self, cid):
        """Select the table row for scene `cid` (called when a gallery tile is
        clicked), so the big preview and Preview on map follow the gallery pick."""
        if not cid:
            return
        for r in range(self.table.rowCount()):
            cell = self.table.item(r, 0)
            if cell and cell.data(Qt.ItemDataRole.UserRole + 2) == cid:
                self.table.selectRow(r)
                self.table.scrollToItem(cell)
                break

    # ---------- scene footprints on the map ----------
    def _on_footprint_toggle(self, checked):
        if checked:
            self._draw_footprints(log=True)
        else:
            self._clear_footprints()

    def _clear_footprints(self):
        for lyr in self._footprint_layers:
            try:
                QgsProject.instance().removeMapLayer(lyr.id())
            except (RuntimeError, AttributeError):
                pass
        self._footprint_layers = []

    def _qgs_geom(self, geom):
        """A GeoJSON Polygon/MultiPolygon dict -> QgsGeometry (lon/lat), or None."""
        if not geom:
            return None
        coords = geom.get("coordinates")
        gtype = geom.get("type")

        def ring(r):
            return [QgsPointXY(p[0], p[1]) for p in r]

        try:
            if gtype == "Polygon":
                return QgsGeometry.fromPolygonXY([ring(r) for r in coords])
            if gtype == "MultiPolygon":
                return QgsGeometry.fromMultiPolygonXY(
                    [[ring(r) for r in poly] for poly in coords])
        except (TypeError, IndexError):
            return None
        return None

    def _event_point(self):
        """QgsPointXY of the event epicentre from the last search, or None.

        The same lon/lat the search box is centred on (see `_aoi_bbox`)."""
        result = self._search_result or {}
        try:
            return QgsPointXY(float(result.get("lon")), float(result.get("lat")))
        except (TypeError, ValueError):
            return None

    def _covers_event(self, candidate):
        """True if the scene's footprint actually contains the event point.

        The STAC search returns every scene whose TILE footprint intersects the
        AOI box, so a scene can clip a corner of the box yet leave the epicentre
        in that acquisition's diagonal nodata gap — a Preview-on-map then paints
        imagery off to one side of the point (covering the AOI, not the point).
        This tests real coverage of the point so the ranking can sink those
        scenes. Absent/unparseable geometry -> True (never demote a scene we
        cannot test)."""
        pt = self._event_point()
        if pt is None:
            return True
        g = self._qgs_geom(candidate.get("geometry"))
        if g is None or g.isEmpty():
            return True
        return g.contains(pt)

    def _aoi_coverage(self, candidate):
        """Fraction (0..1) of the search-AOI box the scene footprint fills.

        area(footprint ∩ AOI) / area(AOI). Drives the ★/preview toward the scene
        that fills the MOST of the box (fewest nodata gaps over the area), which
        is the other half of 'covers the point AND the AOI'. The ratio is taken in
        the AOI's own lon/lat space, so the box's degree anisotropy cancels top
        and bottom. 0.0 when geometry or AOI is missing, so an untestable scene
        never wins on coverage."""
        bbox = self._aoi_bbox()
        g = self._qgs_geom(candidate.get("geometry"))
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

    def _selected_ids(self):
        """Scene ids of the currently selected table rows."""
        ids = set()
        for idx in self.table.selectionModel().selectedRows():
            cell = self.table.item(idx.row(), 0)
            if cell is not None and cell.data(Qt.ItemDataRole.UserRole + 2):
                ids.add(cell.data(Qt.ItemDataRole.UserRole + 2))
        return ids

    def _draw_footprints(self, log=False):
        """Draw footprints for the SELECTED table rows (before = blue, after =
        green) — or for every candidate when nothing is selected — plus the search
        AOI box, so you can see whether a scene covers the AOI or leaves the
        epicentre in a nodata gap. Redrawn on each selection change, so clicking a
        row isolates its granule instead of the full overlapping pile. Memory
        layers, tracked for clean removal."""
        self._clear_footprints()
        result = self._search_result
        if not result:
            return
        sel = self._selected_ids()
        added = 0
        for side, outline in (("pre", "0,90,200"), ("post", "0,150,60")):
            cands = [c for c in result.get(side, []) if c.get("geometry")
                     and (not sel or c.get("id") in sel)]
            if not cands:
                continue
            lyr = QgsVectorLayer("Polygon?crs=EPSG:4326",
                                 f"Scene footprints — {side}", "memory")
            pr = lyr.dataProvider()
            pr.addAttributes([
                QgsField("source", QMetaType.Type.QString),
                QgsField("scene_id", QMetaType.Type.QString),
                QgsField("date", QMetaType.Type.QString),
                QgsField("gap_days", QMetaType.Type.Int),
                QgsField("cloud_pct", QMetaType.Type.Double),
            ])
            lyr.updateFields()
            feats = []
            for c in cands:
                g = self._qgs_geom(c.get("geometry"))
                if g is None:
                    continue
                f = QgsFeature(lyr.fields())
                f.setGeometry(g)
                f.setAttributes([
                    c.get("source"), c.get("id"), c.get("date"),
                    c.get("gap_days"),
                    c.get("cloud_pct") if c.get("cloud_pct") is not None else None,
                ])
                feats.append(f)
            if not feats:
                continue
            pr.addFeatures(feats)
            lyr.updateExtents()
            sym = QgsFillSymbol.createSimple({
                "style": "no",                 # no fill, outline only
                "outline_color": outline,
                "outline_width": "0.6",
            })
            lyr.renderer().setSymbol(sym)
            QgsProject.instance().addMapLayer(lyr)
            self._footprint_layers.append(lyr)
            added += len(feats)

        # the search AOI box, so coverage gaps read against the actual search area
        bbox = self._aoi_bbox()
        if bbox is not None:
            minx, miny, maxx, maxy, _ = bbox
            aoi = QgsVectorLayer("Polygon?crs=EPSG:4326", "Search AOI", "memory")
            f = QgsFeature()
            f.setGeometry(QgsGeometry.fromRect(
                QgsRectangle(minx, miny, maxx, maxy)))
            aoi.dataProvider().addFeatures([f])
            aoi.updateExtents()
            sym = QgsFillSymbol.createSimple({
                "style": "no",
                "outline_color": "220,30,30",
                "outline_width": "0.8",
                "outline_style": "dash",
            })
            aoi.renderer().setSymbol(sym)
            QgsProject.instance().addMapLayer(aoi)
            self._footprint_layers.append(aoi)
        # Only announce the first draw after a search: this now also runs on every
        # selection change, and logging each one would bury the run output.
        if added and log:
            self._append_log(
                f"Drew {added} scene footprint(s) + AOI on the map. Select rows in "
                f"the table to show only those scenes' footprints.")

    # ---------- preview on map (true-colour AOI render) ----------
    def _best_streamable(self, side):
        """The scene Preview-on-map would lead with on `side` ('pre'/'post').

        Prefers the best Sentinel-2 candidate, then Landsat (the two sources the
        data API can render). Within a source, ranks by the SAME blend the run uses
        (not gap-sorted display order), so the preview shows the scene the run
        actually prioritises. PlanetScope is excluded (no single streamable COG)."""
        if not self._search_result:
            return None
        params = self._search_result.get("params", {})
        cw = params.get("cloud_weight", 0.5) or 0.5
        auto = bool(params.get("auto_window"))
        rows = self._search_result.get(side, [])
        for src in STREAMABLE:
            cands = [c for c in rows if c.get("source") == src and c.get("id")]
            ranked = self._rank_like_run(cands, cw, auto)
            if ranked:
                return ranked[0]
        return None

    def _candidate_by_id(self, cid):
        """(side, candidate) for scene `cid` in the last search result, or None."""
        if not cid or not self._search_result:
            return None
        for side in ("pre", "post"):
            for c in self._search_result.get(side, []):
                if c.get("id") == cid:
                    return side, c
        return None

    def _preview_picks(self):
        """[(side, candidate, why), …] for Preview on map, from the TICKED rows.

        Same rule as the PlanetScope tab: ticks choose the scenes — tick one to
        preview it, tick several to compare. With nothing streamable ticked, fall
        back to the ★ best-ranked scene on each side so the button still gives a
        sensible before/after pair. Row SELECTION only drives the browse-image
        pane and the footprint overlay. PlanetScope rows are skipped: the data API
        can't render them."""
        picks = []
        for r in range(self.table.rowCount()):
            cell = self.table.item(r, 0)
            if cell is None or cell.checkState() != Qt.CheckState.Checked:
                continue
            if cell.data(Qt.ItemDataRole.UserRole + 1) not in STREAMABLE:
                continue
            info = self._candidate_by_id(cell.data(Qt.ItemDataRole.UserRole + 2))
            if info:
                picks.append((info[0], info[1], "ticked"))
        if not picks:                    # nothing ticked -> the run's pick per side
            for side in ("pre", "post"):
                c = self._best_streamable(side)
                if c and c.get("id"):
                    picks.append((side, c, "★ best"))
        return picks

    def _clear_preview_layers(self):
        """Remove the rasters a previous Preview-on-map added, so each preview
        shows just the current pick instead of piling up."""
        for lyr in self._preview_added:
            lg.remove_layer(lyr)
        self._preview_added = []
        # Delete the temp GeoTIFFs those layers were reading — AFTER the layers are
        # removed so the file handle is released — so previews don't leak temp files.
        for path in self._preview_tmpfiles:
            self._unlink_quiet(path)
        self._preview_tmpfiles = []

    @staticmethod
    def _unlink_quiet(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _abort_tif_replies(self):
        """Abort any in-flight AOI-GeoTIFF downloads and forget them. blockSignals
        stops their finished() from decrementing THIS preview's _tif_pending — a
        double-click can re-enter _render_picks while a batch is still downloading,
        and a late finish would otherwise drive the counter negative and fire
        _after_tif_downloads early/twice."""
        for reply in list(self._tif_replies):
            try:
                reply.blockSignals(True)
                reply.abort()
                reply.deleteLater()
            except Exception:
                pass
        self._tif_replies = []

    def _preview_row_on_map(self, item):
        """Double-click a row -> preview exactly that one scene (ignores ticks)."""
        cell = self.table.item(item.row(), 0)
        if cell is None:
            return
        if cell.data(Qt.ItemDataRole.UserRole + 1) not in STREAMABLE:
            self._warn("Only Sentinel-2 / Landsat scenes can be rendered on the map.")
            return
        info = self._candidate_by_id(cell.data(Qt.ItemDataRole.UserRole + 2))
        if info:
            self._render_picks([(info[0], info[1], "double-clicked")])

    def _preview_on_map(self):
        """Render the ticked (or ★ best) scenes over the AOI."""
        self._render_picks(self._preview_picks())

    def _render_picks(self, picks):
        """Render [(side, candidate, why), …] onto the canvas, clipped to the AOI.

        Downloads a GeoTIFF clipped to the search box from the Planetary Computer
        data API (raw SR bands + our stretch — no 'visual' TCI white-out, no SAS
        signing): raw Sentinel-2 DN tone-mapped here with the HDR curve, or Landsat
        rendered server-side in Highlight Optimized Natural Color. Loads each as a
        georeferenced raster, then zooms to the AOI. Covers the AOI box only; Sentinel-2 falls
        back to the signed visual COG if the render fails (Landsat has none)."""
        bbox = self._aoi_bbox()
        if bbox is None:
            self._warn("Run Search / Preview first (need the AOI location).")
            return
        if not picks:
            self._warn("No streamable (Sentinel-2 / Landsat) scene to preview — "
                       "tick the scene(s) you want in the table.")
            return
        scenes = []
        off_point = 0
        # what each preview layer shows, by its label (_tag_preview): a preview reads
        # a temp file or a stream, so its layer is the only place that can say
        from . import scene_manifest as sm
        line = sm._tab_search(self._search_result, cloud=True) if self._search_result else ""
        self._preview_records = {}
        for side, c, why in picks:
            date = (c.get("date") or "")[:10]
            short = "S2" if c.get("source") == "Sentinel-2" else "Landsat"
            if not self._covers_event(c):
                off_point += 1
            label = f"{short} {side} {date}".strip()
            scenes.append((label, c["id"], c.get("cog_url"), c.get("source"), why))
            self._preview_records.setdefault(label, []).append(
                provenance.from_candidate(c, side, line))
        self._append_log(
            f"Preview on map: rendering true colour over the AOI for {len(scenes)} "
            f"scene(s) (Sentinel-2: HDR curve; Landsat: Highlight Optimized Natural "
            f"Color)…")
        if off_point:
            # the render still covers the AOI box, but this scene has no pixels at
            # the epicentre — say so rather than leave the user reading a nodata gap
            if off_point == len(scenes):
                msg = (f"None of the {len(scenes)} scene(s) being previewed cover the "
                       f"event point — their imagery sits to one side of the epicentre, "
                       f"which falls in the scene's nodata gap. No Sentinel-2 / Landsat "
                       f"scene in this window covers the point on that side.")
            else:
                msg = (f"{off_point} of {len(scenes)} previewed scene(s) do not cover the "
                       f"event point (epicentre in a nodata gap); the others do.")
            self._warn(msg)
        self._ensure_network_timeout()
        self.map_preview_btn.setEnabled(False)
        self._abort_tif_replies()      # a re-entry (double-click) must not share this
                                       # batch's counter with a stale in-flight one
        self._clear_preview_layers()   # replace the previous preview, don't pile up
        self._preview_failed = []
        self._tif_fallbacks = []
        for _l, stale, _o, _c in self._hdr_raw:   # parked by an aborted batch
            self._unlink_quiet(stale)
        self._hdr_raw = []
        self._tif_pending = len(scenes)
        for label, item_id, cog_url, source, why in scenes:
            self._append_log(f"  {label} ({why})")
            self._download_aoi_tif(label, item_id, cog_url, bbox, source)

    def _ensure_network_timeout(self, ms=NETWORK_TIMEOUT_MS):
        """Raise QGIS's network-request timeout so a slow AOI render survives.

        The data API renders the clipped GeoTIFF on demand, which can exceed the
        60 s default on a cold scene. Bump 'qgis/networkAndProxy/networkTimeout'
        (only ever upward, so a user's higher value is kept) and update the live
        network manager. Global QGIS setting — also helps other slow layers."""
        try:
            s = QgsSettings()
            cur = s.value("qgis/networkAndProxy/networkTimeout", 60000, type=int)
            if cur < ms:
                s.setValue("qgis/networkAndProxy/networkTimeout", ms)
                self._append_log(f"  raised network timeout {cur} → {ms} ms (3 min)")
            try:
                QgsNetworkAccessManager.instance().setTimeout(ms)
            except (AttributeError, TypeError):
                pass   # older QGIS: the setting above still applies
        except Exception:
            pass

    def _aoi_bbox(self):
        """(minx, miny, maxx, maxy, radius_km) for the search AOI in lon/lat, or None.

        Same box the run searches and `_zoom_to_aoi` frames; radius is returned so
        the render can be sized near Sentinel-2's native 10 m."""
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

    def _download_aoi_tif(self, label, item_id, cog_url, bbox, source):
        """Fetch a true-colour (or raw Sentinel-2) GeoTIFF clipped to the AOI.

        Single async GET to the data API's bbox endpoint (same mechanism as the
        working scene-preview pane), using the per-source render config (collection
        + bands + stretch), sized to ~10 m/px and capped so a wide AOI stays a sane
        download. The reply lands in `_tif_loaded`."""
        cfg = HIGHLIGHT_RENDER.get(source)
        if cfg is None:
            self._preview_failed.append(label)
            self._tif_pending -= 1
            if self._tif_pending <= 0:
                self._after_tif_downloads()
            return
        minx, miny, maxx, maxy, radius = bbox
        px = int(min(2048, max(256, round(radius * 2 * 100))))   # ~10 m/px, capped
        url = (f"{PC_DATA_URL}/item/bbox/{minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}.tif"
               f"?collection={cfg['collection']}&item={item_id}&{cfg['query']}"
               f"&width={px}&height={px}")
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._tif_replies.append(reply)
        hdr = (self._s2_offset_for(item_id) if cfg.get("hdr") else None)
        reply.finished.connect(
            lambda r=reply, l=label, cu=cog_url, o=hdr: self._tif_loaded(r, l, cu, o))

    def _tif_loaded(self, reply, label, cog_url, hdr_offset=None):
        """One AOI download landed. A rendered image loads straight onto the map;
        a raw Sentinel-2 fetch (`hdr_offset` not None) is parked in _hdr_raw until the
        whole batch is in, so pre and post share one HDR white anchor."""
        if reply in self._tif_replies:
            self._tif_replies.remove(reply)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        ok = reply.error() == QNetworkReply.NetworkError.NoError and status == 200
        data = bytes(reply.readAll())
        reply.deleteLater()
        added = False
        if ok and data:
            try:
                fd, path = tempfile.mkstemp(suffix=".tif", prefix="landslide_preview_")
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                if hdr_offset is not None:
                    self._hdr_raw.append((label, path, hdr_offset, cog_url))
                    self._tif_pending -= 1
                    if self._tif_pending <= 0:
                        self._after_tif_downloads()
                    return
                lyr = QgsRasterLayer(path, label)
                if lyr.isValid():
                    self._tag_preview(lyr, label)
                    lg.add_to_group(lyr, "Imagery preview")
                    self._preview_added.append(lyr)
                    self._preview_tmpfiles.append(path)   # unlinked on next clear
                    self._append_log(
                        f"  loaded {label} (AOI render, Highlight Optimized Natural Color)")
                    added = True
                else:
                    self._unlink_quiet(path)   # no layer owns it; don't leak the file
            except OSError:
                pass
        if not added:
            if cog_url:   # degrade to the previous signed-COG behaviour
                self._tif_fallbacks.append((label, cog_url))
            else:
                self._preview_failed.append(label)
                self._append_log(f"  could not render {label}")
        self._tif_pending -= 1
        if self._tif_pending <= 0:
            self._after_tif_downloads()

    def _render_hdr_batch(self):
        """Tone-map every parked raw Sentinel-2 AOI GeoTIFF with ONE pooled white
        anchor (hdr_render.hdr_white over the whole batch — a per-scene anchor would
        put a brightness step between before and after that no change on the ground
        made) and load each onto the map. A scene that won't read degrades to the
        signed-COG fallback like a failed download."""
        batch, self._hdr_raw = self._hdr_raw, []
        refls = []
        for label, path, offset, cog_url in batch:
            ds = gdal.Open(path)
            if ds is None or ds.RasterCount < 3:
                refls.append(None)
                continue
            refls.append((self._read_raw_rgb(ds, offset), ds.GetGeoTransform(),
                          ds.GetProjection()))
            ds = None
        white, note = hdr_render.hdr_white([r[0] for r in refls if r is not None])
        if any(r is not None for r in refls):
            self._append_log(f"  Sentinel-2 {note} (shared by the {len(batch)} scene(s))")
        for (label, path, _offset, cog_url), r in zip(batch, refls):
            self._unlink_quiet(path)
            lyr = None
            if r is not None:
                refl, gt, proj = r
                rgb = hdr_render.hdr_rgb(refl, white)
                fd, out = tempfile.mkstemp(suffix=".tif", prefix="landslide_preview_")
                os.close(fd)
                dst = gdal.GetDriverByName("GTiff").Create(
                    out, rgb.shape[2], rgb.shape[1], 3, gdal.GDT_Byte,
                    options=["COMPRESS=DEFLATE", "PHOTOMETRIC=RGB"])
                dst.SetGeoTransform(gt)
                dst.SetProjection(proj)
                for b in range(3):
                    band = dst.GetRasterBand(b + 1)
                    band.SetNoDataValue(0)   # BEFORE WriteArray (GDAL 3.12 drops
                    band.WriteArray(rgb[b])  # all-zero blocks otherwise)
                dst = None
                lyr = QgsRasterLayer(out, label)
                if lyr.isValid():
                    self._tag_preview(lyr, label)
                    lg.add_to_group(lyr, "Imagery preview")
                    self._preview_added.append(lyr)
                    self._preview_tmpfiles.append(out)
                    self._append_log(f"  loaded {label} (AOI render, HDR)")
                    continue
                self._unlink_quiet(out)
            if cog_url:
                self._tif_fallbacks.append((label, cog_url))
            else:
                self._preview_failed.append(label)
                self._append_log(f"  could not render {label}")

    def _after_tif_downloads(self):
        if self._hdr_raw:
            self._render_hdr_batch()
        if self._tif_fallbacks:
            self._append_log(f"  AOI render failed for {len(self._tif_fallbacks)} "
                             f"scene(s); falling back to signed COG stream")
            self._sign_pending = len(self._tif_fallbacks)
            for label, cog_url in self._tif_fallbacks:
                self._sign_cog(label, cog_url)
        else:
            self._finish_map_preview()

    def _sign_cog(self, label, cog_url):
        url = QUrl(PC_SIGN_URL)
        q = QUrlQuery()
        q.addQueryItem("href", cog_url)
        url.setQuery(q)
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(url))
        self._sign_replies.append(reply)
        reply.finished.connect(lambda r=reply, l=label: self._cog_signed(r, l))

    def _cog_signed(self, reply, label):
        if reply in self._sign_replies:
            self._sign_replies.remove(reply)
        ok = reply.error() == QNetworkReply.NetworkError.NoError
        data = bytes(reply.readAll())
        reply.deleteLater()
        href = None
        if ok:
            try:
                href = json.loads(data.decode("utf-8")).get("href")
            except (ValueError, UnicodeDecodeError):
                href = None
        if href:
            self._add_cog_layer(label, href)
        else:
            self._preview_failed.append(label)
            self._append_log(f"  could not sign {label} (asset-signing failed)")
        self._sign_pending -= 1
        if self._sign_pending <= 0:
            self._finish_map_preview()

    def _add_cog_layer(self, label, signed_href):
        self._tune_gdal_for_cog()
        lyr = QgsRasterLayer("/vsicurl/" + signed_href, label)
        if not lyr.isValid():
            self._preview_failed.append(label)
            self._append_log(f"  layer would not open for {label}")
            return
        self._tag_preview(lyr, label)
        lg.add_to_group(lyr, "Imagery preview")
        self._preview_added.append(lyr)
        self._append_log(f"  loaded {label} (streamed)")

    def _tag_preview(self, lyr, label):
        """Record on a preview layer which scene it shows (set in _render_picks)."""
        provenance.set_layer(lyr, (getattr(self, "_preview_records", None) or {}).get(label))

    def _tune_gdal_for_cog(self):
        """One-time GDAL tweaks so /vsicurl COG reads stay fast (skip directory
        listing, cache range reads). Best-effort — QGIS bundles osgeo, but don't
        fail the preview if it isn't importable."""
        if self._gdal_tuned:
            return
        self._gdal_tuned = True
        try:
            from osgeo import gdal
            gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
            gdal.SetConfigOption("VSI_CACHE", "TRUE")
            gdal.SetConfigOption("GDAL_HTTP_MAX_RETRY", "3")
            gdal.SetConfigOption("GDAL_HTTP_RETRY_DELAY", "1")
        except Exception:
            pass

    def _finish_map_preview(self):
        self.map_preview_btn.setEnabled(bool(self._search_result))
        if self._preview_added:
            self._zoom_to_aoi()
            n = len(self._preview_added)
            msg = (f"Loaded {n} scene(s) over the AOI (true colour). Toggle the "
                   f"layers to compare before vs after.")
            if self._preview_failed:
                msg += f" {len(self._preview_failed)} scene(s) failed to load."
            self.iface.messageBar().pushInfo("Landslide", msg)
        else:
            self._warn("Preview on map: no scene could be loaded.")

    # ---------- add point / search-area to the map ----------
    def _add_point_or_area(self):
        """Drop-down action: add the entered location to the map as either a point
        marker or a translucent search-radius circle. Memory layers only."""
        try:
            lat = float(self.lat_edit.text().strip())
            lon = float(self.lon_edit.text().strip())
        except ValueError:
            self._warn("Enter valid numeric latitude and longitude first.")
            return
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            self._warn("Latitude must be -90..90 and longitude -180..180.")
            return
        if self.point_area_combo.currentData() == "point":
            self._add_point_layer(lat, lon)
        else:
            self._add_area_layer(lat, lon, self.radius_spin.value())

    def _add_point_layer(self, lat, lon):
        """A red marker at the entered lat/lon (memory point layer)."""
        lyr = QgsVectorLayer("Point?crs=EPSG:4326", "Event point", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))
        lyr.dataProvider().addFeatures([f])
        lyr.updateExtents()
        sym = QgsMarkerSymbol.createSimple({
            "name": "circle",
            "color": "255,0,0",
            "outline_color": "255,255,255",
            "outline_width": "0.4",
            "size": "3.5",
        })
        lyr.renderer().setSymbol(sym)
        QgsProject.instance().addMapLayer(lyr)
        self._append_log(f"Added event point at {lat:.6f}, {lon:.6f}.")

    def _add_area_layer(self, lat, lon, radius_km):
        """A search-radius circle: red outline, 25%-opacity red fill (memory
        polygon layer). Built as an N-sided ring using the same degree scaling as
        the AOI box, so it stays round on the map at any latitude."""
        dlat = radius_km / 111.32
        dlon = radius_km / (111.32 * math.cos(math.radians(lat)))
        n = 72
        ring = [QgsPointXY(lon + dlon * math.cos(2 * math.pi * i / n),
                           lat + dlat * math.sin(2 * math.pi * i / n))
                for i in range(n + 1)]
        lyr = QgsVectorLayer("Polygon?crs=EPSG:4326",
                             f"Search area — {radius_km:g} km", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromPolygonXY([ring]))
        lyr.dataProvider().addFeatures([f])
        lyr.updateExtents()
        sym = QgsFillSymbol.createSimple({
            "color": "255,0,0,64",         # red fill @ ~25% opacity
            "outline_color": "255,0,0",
            "outline_width": "0.6",
        })
        lyr.renderer().setSymbol(sym)
        QgsProject.instance().addMapLayer(lyr)
        self._append_log(f"Added {radius_km:g} km search-area circle.")

    def _zoom_to_aoi(self):
        """Frame the canvas on the search AOI (lat/lon + radius box) so the
        landslide point is centred rather than lost in the full S2 granule."""
        result = self._search_result or {}
        try:
            lat = float(result.get("lat"))
            lon = float(result.get("lon"))
            radius = float(result.get("params", {}).get("radius_km"))
        except (TypeError, ValueError):
            return
        dlat = radius / 111.32
        dlon = radius / (111.32 * math.cos(math.radians(lat)))
        rect = QgsRectangle(lon - dlon, lat - dlat, lon + dlon, lat + dlat)
        dst = self.canvas.mapSettings().destinationCrs()
        if dst.isValid() and dst.authid() != "EPSG:4326":
            try:
                xform = QgsCoordinateTransform(
                    QgsCoordinateReferenceSystem("EPSG:4326"), dst,
                    QgsProject.instance())
                rect = xform.transformBoundingBox(rect)
            except Exception:
                pass
        self.canvas.setExtent(rect)
        self.canvas.refresh()

    def _zoom_to_layers(self, layers):
        """Frame the canvas on the combined extent of the just-created layers.

        Reprojects each layer's extent into the canvas CRS and unions them, so a
        Run lands on the imagery it produced — centred on the event AOI — instead
        of on the first layer's raw extent (which, for the lone epicentre point,
        collapses the zoom to a single coordinate). Zero-area layers are skipped;
        falls back to the search AOI if nothing usable remains."""
        dst = self.canvas.mapSettings().destinationCrs()
        union = None
        for lyr in layers:
            try:
                ext = lyr.extent()
            except (RuntimeError, AttributeError):
                continue
            if ext is None or ext.isEmpty() or ext.width() <= 0 or ext.height() <= 0:
                continue                       # skip the epicentre point (no area)
            src = lyr.crs()
            if dst.isValid() and src.isValid() and src != dst:
                try:
                    ext = QgsCoordinateTransform(
                        src, dst, QgsProject.instance()).transformBoundingBox(ext)
                except Exception:
                    continue
            if union is None:
                union = QgsRectangle(ext)
            else:
                union.combineExtentWith(ext)
        if union is None or union.isEmpty():
            self._zoom_to_aoi()                # nothing framable -> the search box
            return
        union.scale(1.05)                      # a little breathing room around it
        self.canvas.setExtent(union)
        self.canvas.refresh()

    def _on_done(self):
        self._busy(False)
        result = getattr(self.task, "result", None)
        self.task = None
        if not result:
            self.report_failure("The imagery run did not finish.")
            return
        status = result.get("status")
        if status == "error":
            self.report_failure("The imagery tools reported an error.",
                                str(result.get("error") or ""))
            return
        if status == "no_imagery":
            self._warn("No usable imagery found for that location/date/window.")
            return
        self._load_layers(result.get("layers", []), result)

    # Ramp per change product. All three are signed so that a landslide makes
    # them NEGATIVE (dBright and dNDSI drop over debris; dNDVI is post-minus-pre,
    # and a scar removes vegetation), so all three show only the negative side
    # and fade to transparent at 0. The `lo` values are scaled off the change
    # floors the removed Fusion tab used — dbright 0.05, dndsi 0.10 — and dNDVI
    # is given the wider NDVI range a real defoliation covers.
    #
    # Distinct hues, not one ramp reused: the three layers are meant to be
    # stacked and compared, and they must stay tellable apart in the legend.
    # Blue / orange / purple survive the common red-green colour deficiencies.
    # Break values are EXPLICIT rather than derived from `lo`, so the dBright
    # ramp stays exactly the one that is already in use and validated (-0.30 /
    # -0.15 / -0.05); deriving them shifted its last stop to -0.051.
    CHANGE_RAMPS = _theme.CHANGE_RAMPS     # see theme.py; used by _style_change

    def _style_dbright(self, lyr):
        """Backwards-compatible shim — see _style_change."""
        return self._style_change(lyr, "dbright")

    def _style_change(self, lyr, kind="dbright"):
        """Show ONLY where brightness DECREASED (dBright < 0); everything else clear.

        dBright = post − pre broadband albedo (each 0–1), so a negative value means
        the ground got darker after the event. An interpolated colour ramp runs from
        an opaque blue at the strong-darkening end up to a fully transparent stop at
        0. The ramp isn't clipped, so any value at or above 0 (no change, or a
        brightening) clamps to that transparent 0-stop and doesn't render, while
        values below the low bound clamp to the opaque end and stay visible."""
        breaks, colours, what = self.CHANGE_RAMPS.get(
            kind, self.CHANGE_RAMPS["dbright"])
        lo, mid, near = breaks
        stops = [
            (lo,   colours[0], 255, f"≤ {lo:g} (strong {what})"),
            (mid,  colours[1], 210, f"{mid:g}"),
            (near, colours[2], 110, f"{near:g}"),
            (0.0,  colours[2], 0,   "0 (no change — transparent)"),
        ]
        items = []
        for value, color, alpha, text in stops:
            c = QColor(color)
            c.setAlpha(alpha)
            items.append(QgsColorRampShader.ColorRampItem(value, c, text))
        fn = QgsColorRampShader(lo, 0.0, None, Qgis.ShaderInterpolationMethod.Linear)
        fn.setColorRampItemList(items)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(fn)
        renderer = QgsSingleBandPseudoColorRenderer(lyr.dataProvider(), 1, shader)
        renderer.setClassificationMin(lo)
        renderer.setClassificationMax(0.0)
        lyr.setRenderer(renderer)

    def _run_scenes(self, result):
        """{"pre": [scene, ...], "post": [...]}: the scenes a Run composited (its
        result names them), timed and described from the search they were picked
        from (provenance.scene)."""
        from . import scene_manifest as sm
        search = self._search_result or sm._load_json(
            os.path.join(self.results_dir(), "search.json")) or {}
        line = sm._tab_search(search, cloud=True) if search else ""
        source = {"landsat": "Landsat", "planet": "PlanetScope"}.get(result.get("sensor"), "")
        out = {}
        for side in ("pre", "post"):
            dates = list(result.get(f"{side}_dates") or [])
            out[side] = []
            for i, sid in enumerate(str(x) for x in result.get(f"{side}_scenes") or []):
                c = provenance.candidate(search, sid)
                when = c.get("date") or (dates[i] if i < len(dates) else "")
                out[side].append(provenance.scene(sid, side, when, search=line if c else "",
                                                  source=source))
        return out

    def _load_layers(self, layers, result):
        # Each Run opens its OWN folder — "S2 7-20/7-21 20km", or "… (2)" if that
        # event's folder already exists — so a new run never merges into a previous
        # one. Inside it: one subfolder per product (NDVI, dNDVI, HONC…), with the
        # predicted-epicentre point sitting at the run folder's top level.
        prefix = SENSOR_TAG.get(result.get("sensor"), "Imagery")
        dates = lg.date_pair(_first_date(result.get("pre_dates")),
                             _first_date(result.get("post_dates")))
        radius = lg.radius_tag(self._run_radius)   # e.g. "20km"; "" if unknown
        run_group = None                 # opened on the first valid layer (never if empty)
        subs = {}                        # product tag -> its subfolder within this run
        added = []
        scenes = self._run_scenes(result)
        for path in layers:
            name = os.path.splitext(os.path.basename(path))[0]
            if path.endswith(".tif"):
                # Which scenes each GeoTIFF shows, in the file and on its layer: the
                # <event>_metadata.json beside it is rewritten by the next Run of the
                # same event, and then nothing named this one's scenes any more
                # (provenance.py). A change product (dNDSI...) shows both sides.
                base = os.path.basename(path)
                rec = (scenes["pre"] if "_pre_" in base else scenes["post"] if "_post_" in base
                       else scenes["pre"] + scenes["post"])
                provenance.stamp(path, rec)
                lyr = QgsRasterLayer(path, name)
                provenance.set_layer(lyr, rec)
            elif path.endswith(".gpkg"):
                lyr = QgsVectorLayer(path, name, "ogr")
            else:
                continue
            if lyr.isValid():
                if run_group is None:
                    run_group = lg.new_group(lg.name(prefix, dates, radius))
                # Change rasters: show only the DECREASE that marks a scar.
                # Previously only dBright was styled, so dNDVI and dNDSI loaded
                # as flat grey and read as empty — the two layers the analyst is
                # actually supposed to compare looked like failed downloads.
                kind = _change_kind(name)
                if kind:
                    self._style_change(lyr, kind)
                product = _core_product(name)
                if product:
                    if product not in subs:
                        subs[product] = lg.subgroup(run_group, product)
                    lg.add_to(lyr, subs[product])
                else:
                    lg.add_to(lyr, run_group)   # the predicted-epicentre point
                added.append(lyr)
        if added:
            self._zoom_to_layers(added)   # frame the new outputs, not a stale extent

        # End-of-run banner: spell out WHICH satellite was actually used. In 'auto'
        # mode the pipeline falls back PlanetScope -> Sentinel-2 -> Landsat silently,
        # so make the source (and any drop in resolution) impossible to miss.
        sensor = result.get("sensor")
        label = SENSOR_LABEL.get(sensor, sensor or "unknown")
        npre, npost = result.get("n_pre_scenes"), result.get("n_post_scenes")
        self._append_log("")
        self._append_log("=" * 52)
        self._append_log(f"  SATELLITE USED:  {label}")
        self._append_log(f"  scenes composited: {npre} pre / {npost} post")
        # acquisition dates — also baked into each layer's name, so the log and the
        # legend agree on when the imagery is from
        for side in ("pre", "post"):
            dates = result.get(f"{side}_dates") or []
            if dates:
                self._append_log(f"  {side} date(s): " + ", ".join(sorted(set(dates))))
        self._append_log("  clouds kept as acquired (no cloud masking)")
        self._append_log("=" * 52)
        self._warn_dropped(result.get("dropped") or [])
        if sensor and sensor != "planet":
            warn = (f"Imagery source was {label} — NOT PlanetScope (~3 m). "
                    f"Small scars (smaller than ~50 m) may not resolve.")
            self._append_log("  ⚠ " + warn)
            # if Auto fell back off PlanetScope, spell out WHY so it's not a mystery
            note = result.get("fallback_note")
            if note:
                self._append_log(f"  why not PlanetScope: {note}")
                warn += f"  Reason: {note}"
            self.iface.messageBar().pushWarning("Landslide", warn)
        else:
            self.iface.messageBar().pushInfo(
                "Landslide", f"Done — satellite used: {label} "
                             f"({npre} pre / {npost} post scenes).")

    def _warn_dropped(self, dropped):
        """Name every scene a Run was asked for but left out, by the date its row
        showed: the layer files are named by the scenes actually composited, so
        without this a ticked date could silently go missing from them."""
        if not dropped:
            return
        from . import scene_manifest as sm
        search = self._search_result or sm._load_json(
            os.path.join(self.results_dir(), "search.json")) or {}
        parts = []
        for d in dropped:
            when = (provenance.candidate(search, d.get("id")).get("date") or "")[:10]
            parts.append(f"{d.get('side', '')} {when or d.get('id', '')}".strip())
            self._append_log(f"  ⚠ left out: {d.get('side', '')} {when} "
                             f"{d.get('id', '')} — {d.get('why', '')}")
        self.iface.messageBar().pushWarning(
            "Landslide", f"{len(dropped)} ticked scene(s) were left out of this Run, "
            f"so the layers do not include them: {', '.join(parts)}. See the Run log "
            f"for why; Search again to refresh the list.")

    # ---------- helpers ----------
    def _append_log(self, line):
        self.log.appendPlainText(line)
        # Keep the tail in memory too. The child's stdout and stderr are merged
        # into this widget, so when a run dies the cause is already here — what
        # was missing was anything that read it back to the user.
        try:
            self._log_tail.append(line)
        except AttributeError:
            from collections import deque
            self._log_tail = deque(maxlen=80)
            self._log_tail.append(line)

    def _log_tail_text(self, n=25):
        try:
            return "\n".join(list(self._log_tail)[-n:])
        except AttributeError:
            return ""

    def report_failure(self, what, extra=""):
        """Turn a dead-end into something the user can act on.

        Replaces the pattern of writing one line to a log nobody was told to
        look at and letting the progress bar simply vanish: names what failed,
        adds a next step when the log matches a known cause (task.failure_hint),
        and scrolls the log to the end so the traceback is on screen."""
        from .task import failure_hint
        tail = self._log_tail_text()
        hint = failure_hint(tail)
        msg = what
        if extra:
            msg += " " + extra
        if hint:
            msg += " " + hint
        else:
            msg += " See the Run log below for what it printed."
        self._warn(msg)
        try:
            self.log.verticalScrollBar().setValue(
                self.log.verticalScrollBar().maximum())
        except (AttributeError, RuntimeError):
            pass
        return msg

    def _warn(self, text):
        self.iface.messageBar().pushWarning("Landslide", text.replace("\n", " "))
        self._append_log(text)

    def _save_settings(self, *_):
        # On every edit: the paths live only here, not in the project (project_state)
        self.settings.setValue("landslide/python", self.python_edit.text().strip())
        self.settings.setValue("landslide/project", self.project_edit.text().strip())
        self.settings.setValue("landslide/out", self.out_edit.text().strip())

    def teardown(self):
        # hand the canvas back its previous tool: leaving the picker armed after
        # the plugin is unloaded would swallow the user's next click
        for end in ("_end_pick", "_end_mark_pick"):
            try:
                getattr(self, end)()
            except (AttributeError, RuntimeError):
                pass
        # drop the project-signal connections first: they'd otherwise fire into
        # deleted widgets when the plugin is unloaded/reloaded with QGIS open
        state = getattr(self, "project_state", None)
        if state is not None:
            project = QgsProject.instance()
            for signal, slot in ((project.writeProject, state.save),
                                 (project.readProject, state.restore),
                                 (project.cleared, state.restore)):
                try:
                    signal.disconnect(slot)
                except TypeError:
                    pass
            self.project_state = None
        for signal, slot in getattr(self, "_results_signals", ()):
            try:
                signal.disconnect(slot)
            except TypeError:
                pass
        self._results_signals = ()
        for attr in ("_preview_reply", "_ed_reply"):
            reply = getattr(self, attr, None)
            if reply is not None:
                try:
                    reply.abort()
                except RuntimeError:
                    pass
                setattr(self, attr, None)
        for reply in self._sign_replies + self._tif_replies + self._gallery_replies:
            try:
                reply.abort()
            except RuntimeError:
                pass
        self._sign_replies = []
        self._tif_replies = []
        self._gallery_replies = []
        if self.task is not None:
            self.task.cancel()
        if getattr(self, "planet_tab", None) is not None:
            self.planet_tab.teardown()
        if getattr(self, "gegd_tab", None) is not None:
            self.gegd_tab.teardown()
        if getattr(self, "sar_tab", None) is not None:
            self.sar_tab.teardown()
        if getattr(self, "viewer3d_tab", None) is not None:
            self.viewer3d_tab.teardown()
