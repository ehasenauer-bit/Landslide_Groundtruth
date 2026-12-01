"""The PlanetScope tab: Planet's own Data / Tiles system, separate from the
Sentinel-2 / Landsat (Planetary Computer STAC) pipeline in dock.py.

Why a separate tab: PlanetScope uses different APIs and a different preview
mechanism than the STAC sources. Search runs through the SAME venv subprocess as
the rest of the plugin (`run_single.py --search-only --prefer planet`, which uses
the `planet` SDK), but the marquee feature — a FULL-RESOLUTION preview of a scene
straight on the QGIS canvas with no order and zero quota — is done in-process via
Planet's Data API tile service (the same one Planet Explorer uses):

  1. POST the scene ids to https://tiles.planet.com/data/v1/layers  -> a tile hash
     (the one call that needs the API key)
  2. add https://tiles{0-3}.planet.com/data/v1/layers/<hash>/{z}/{x}/{y} as an XYZ
     raster layer -- with NO key in it: the layer source is saved into the project.

v1 scope is BROWSE + MAP PREVIEW only (no ordering/download yet); ordering the
AOI-clipped SR+UDM2 bundle into the review package comes in a later pass.

Auth: the tile POST + browse thumbnails need a Planet API key. Priority is an
explicit account login (email/password -> the account's api_key) or a key pasted in
the field, and only then the PL_API_KEY env var as a fallback -- so signing in always
overrides a stray ambient key. The search subprocess authenticates the same way (the
effective key is exported as PL_API_KEY before it runs). The password only ever goes
to the login POST and is never saved: the key it recovers is all a later session
needs. The key is saved in the QGIS password store when there is a master password,
else in QgsSettings, and read back only when a request first needs it; see
planet_keystore.py.
"""
import base64
import json
import math
import os
import random
from urllib.parse import quote

from qgis.PyQt.QtCore import Qt, QUrl, QByteArray, QSize, QTimer
from qgis.PyQt.QtGui import QPixmap, QIcon, QBrush
from qgis.PyQt.QtNetwork import QNetworkRequest, QNetworkReply
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit,
    QPushButton, QComboBox, QDoubleSpinBox, QDateTimeEdit, QCheckBox,
    QProgressBar, QPlainTextEdit, QTableWidget, QTableWidgetItem, QSplitter,
    QScrollArea, QGridLayout, QToolButton, QSlider, QSizePolicy,
)
from qgis.core import (
    QgsProject, QgsApplication, QgsRasterLayer, QgsVectorLayer, QgsRectangle,
    QgsNetworkAccessManager, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsField, QgsFeature, QgsFillSymbol, QgsGeometry, QgsPointXY,
)
from qgis.gui import QgsCollapsibleGroupBox
from qgis.PyQt.QtCore import QMetaType

from .task import PipelineTask
from .flow_layout import FlowRow
from .step_box import step_box, tinted
from .table_fit import bound_height, fit_rows
from . import coord_paste
from . import layer_group as lg
from . import planet_keystore
from . import provenance

# Planet's Data API tile service (undocumented, but stable — it's what Planet
# Explorer's "Add preview to map" relies on). POST scene ids to get a tile hash,
# then stream XYZ tiles from a per-hash layer. {0} is a subdomain shard 0-3.
TILE_HASH_URL = "https://tiles.planet.com/data/v1/layers"
TILE_XYZ_URL = "https://tiles{shard}.planet.com/data/v1/layers/{hash}/{{z}}/{{x}}/{{y}}"
ITEM_TYPE = "PSScene"
# The search box a tile preview is clipped to, stored on the layer (layer CRS,
# "xmin,ymin,xmax,ymax"): QGIS does not save a layer's extent (see _clip_preview).
CLIP_PROP = "landslide/planet_clip"

# Planet account login (mirrors the `planet` SDK's PlanetLegacyAuthClient.login):
# POST {email, password} as JSON and get back a JSON body {"token": "<jwt>"}, whose
# base64url payload carries the user's api_key. We do it in QGIS's Python via Qt
# networking (no `planet` SDK import needed here), then feed the recovered key into
# the same PL_API_KEY path the rest of the tab already uses.
PLANET_LOGIN_URL = "https://api.planet.com/v0/auth/login"
# The SDK tags the calling app in an X-Planet-App header; mirror it so the request
# looks like a normal SDK login.
PLANET_APP_HEADER = "landslide-groundtruth-qgis"

# status-line colours shared by the login panel (green ok / red fail / amber hint)
STATUS_COLORS = {
    "success": "#2e7d32", "error": "#c62828",
    "warn": "#e65100", "info": "palette(mid)",
}

# The tab used to carry its own Planet-Explorer stylesheet (teal buttons, navy
# table header). Removed 2026-11-11 at Ethan's request: every tab now has the
# same native look, and the step tints (theme.STEP_TINTS) do the dividing.

# table row tints, matching the Sentinel tab (pre = blue, post = green), plus the
# cloud/coverage thresholds and colours so the "Cloud" and "Coverage" numbers read
# identically to the Sentinel/Landsat tab's (theme.py, re-exported by dock.py, is
# the single source of truth for both).
from .dock import (  # noqa: E402
    PRE_BG, POST_BG, ROW_FG, MUTED_FG,
    CLOUD_GREEN_MAX, CLOUD_AMBER_MAX, COVER_GREEN_MIN, COVER_AMBER_MIN,
    cloud_color, coverage_color,
)

# auto-resume wait after a Render-detail order times out, and a cap on how many
# times we'll auto-retry before falling back to the manual button (so a genuinely
# stuck order can't re-poll forever unattended).
_AUTO_RESUME_MS = 15 * 60 * 1000
_MAX_AUTO_RESUME = 3


class PlanetTab(QWidget):
    def __init__(self, dock):
        super().__init__()
        self.dock = dock                 # shared Environment fields + helpers live here
        self.iface = dock.iface
        self.canvas = dock.canvas
        self.settings = dock.settings
        self.task = None
        self._search_result = None       # last search.json (candidates + params)
        self._login_reply = None         # in-flight Planet login POST
        self._saved_key = ""             # the key last read from / written to the store
        self._preview_reply = None       # in-flight browse-thumbnail request
        self._preview_pix = None         # last loaded thumbnail, kept for rescaling
        self._tile_replies = []          # in-flight tile-hash POSTs
        self._detail_labels = None       # side -> layer label for the pending SR render
        self._detail_dates = None        # side -> acquisition date for the pending SR render (folder name)
        self._preview_group = None       # layer-tree folder the tile preview loads into
        self._preview_layers = []        # free XYZ tile previews; each Preview on map replaces them
        # SR detail layers (downloaded, paid-for renders) + their dBrightness. Kept apart
        # from the tile previews so a preview can never take them off the map, and never
        # cleared by a later render: another render adds beside them. See _on_detail_done.
        self._detail_layers = []
        self._preview_extent = None      # union of previewed scene footprints (EPSG:4326)
        self._footprint_layers = []      # scene-footprint vector layers on the map
        self._gallery_replies = []       # in-flight quicklook-thumbnail requests
        self._pending = None             # last render.json 'pending' block (resumable order)
        self._autoresume_tries = 0       # auto-resume retries used for the current pending
        # AOI/date the last SR detail render used, so Re-tone can find its downloaded
        # clips even after the form has changed. None until a render has been launched.
        self._last_render = None
        # single-shot timer that fires an auto-resume once the wait elapses (armed
        # only in "auto15" mode); created before _build_ui so the combo's restore can
        # arm/disarm it safely.
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.timeout.connect(self._auto_resume_fire)
        self._build_ui()
        # Tile previews lose their AOI clip on a project reopen and on QGIS 4's
        # reload(); put it back (see _clip_preview). Undone in teardown.
        self._clip_signals = [(QgsProject.instance().readProject, self._reclip_previews)]
        render_starting = getattr(self.canvas, "renderStarting", None)   # tests: a stub
        if render_starting is not None:
            self._clip_signals.append((render_starting, self._reclip_previews))
        for signal, slot in self._clip_signals:
            signal.connect(slot)

    # ---------- UI ----------
    def _build_ui(self):
        self.setObjectName("planetTab")
        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Top to bottom in the order the work is done, each box tinted for its
        # step (theme.STEP_TINTS), as on the Sentinel-2 tab:
        #   Planet Labs account (setup) / Event + Search window (inputs) /
        #   the button row / Scene filters + SR detail rendering (options) /
        #   Candidate scenes, gallery, preview (results) / Advanced / Log.
        # The groups are built in code order but ADDED in that order, at the end.
        self._group_frames = {}
        help_toggle = self.dock.help_toggle
        head = QHBoxLayout()
        head.addStretch(1)
        head.addWidget(help_toggle.button())
        root.addLayout(head)
        root.addWidget(help_toggle.label(
            "Search is free, and Preview on map streams the ticked scenes at "
            "full resolution with no order placed. Only Render detail places a "
            "Planet order and uses quota."))

        # --- Planet account login (drop-down) ---
        login_frame = tinted("setup", self._build_login_box())
        # Rarely changed: the timed-out-order policy.
        adv_form = self._options_group("Advanced", step="advanced")

        # --- Event (drop-down) — own copy; the button pulls from the other tab ---
        # "and", not "&": a group-box title takes & as a mnemonic marker too
        form = self._options_group("Event location and time", collapsed=False,
                                   step="inputs")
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
            "the Detection box sets this to 10 km.")
        # Search radius stays in the event box (Ethan, 2026-11-11): it is the AOI.
        form.addRow("Search radius", self.radius_spin)

        self.dt_edit = QDateTimeEdit()
        self.dt_edit.setCalendarPopup(True)
        self.dt_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.dt_edit.setDateTime(self.dock.dt_edit.dateTime())
        form.addRow("Event time (UTC)", self.dt_edit)

        # '&&' because a single & is a Qt mnemonic marker — it renders as "location _date"
        copy_btn = QPushButton("⟵ Copy location && date from Sentinel-2 / Landsat tab")
        copy_btn.setToolTip("Pull latitude, longitude, radius, event time and the "
                            "before/after windows from the other tab so you don't "
                            "re-enter the same event.")
        copy_btn.clicked.connect(self._copy_from_main)
        form.addRow(copy_btn)

        # --- Search window (drop-down) — what dates to look at, per event ---
        form = self._options_group("Search window", collapsed=True, step="inputs")
        window_form = form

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

        # --- Scene filters (drop-down) — which acquisitions the search will consider ---
        # Planet-specific; these were the old Advanced options.
        form = self._options_group("Scene filters")

        # Cloud cover as a teal slider, echoing Planet Explorer's slider filters.
        self.cloud_slider = QSlider(Qt.Orientation.Horizontal)
        self.cloud_slider.setRange(0, 100)
        # 100 = no cap. The search only LISTS scenes for you to judge by eye, and the
        # cap reads Planet's WHOLE-SCENE cloud_cover (a ~32x20 km strip), so it can't
        # know a scene is clear over a 5 km AOI. At 80 it emptied Azumi's whole post
        # window (all 4 scenes were 87-100% whole-scene cloud).
        self.cloud_slider.setValue(100)
        self.cloud_slider.setToolTip(
            "Maximum WHOLE-SCENE cloud cover to list (100 = no cap, the default). "
            "Planet's cloud_cover covers the full ~32x20 km strip, not your AOI, so a "
            "scene 90% cloudy overall can still be clear over your point — lower this "
            "only to thin a long list. Snow and ice are NOT counted as cloud.")
        self.cloud_lbl = QLabel("100%")
        self.cloud_lbl.setFixedWidth(38)
        self.cloud_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cloud_slider.valueChanged.connect(
            lambda v: self.cloud_lbl.setText(f"{v}%"))
        crow = QHBoxLayout()
        crow.addWidget(self.cloud_slider, 1)
        crow.addWidget(self.cloud_lbl)
        form.addRow("Max cloud", self._wrap(crow))

        self.coverage_combo = QComboBox()
        self.coverage_combo.addItem("AOI overlap (match Planet Explorer)", "aoi")
        self.coverage_combo.addItem("Cover the exact epicentre (stricter)", "point")
        # Exact epicentre is the default again since 2026-10-21 (it was 08-25..09-24):
        # every listed scene then shows the event point. Cloud and quality stay
        # wide open, since it was those three filters TOGETHER that emptied the St.
        # Elias post list. Same default as run_single --coverage.
        self.coverage_combo.setCurrentIndex(self.coverage_combo.findData("point"))
        self.coverage_combo.setToolTip(
            "Epicentre (the default): require the footprint to contain the point, "
            "so every scene listed shows the event — but it can miss the nearest "
            "scenes. AOI overlap: accept any scene overlapping the search box — "
            "recovers partial-coverage scenes near the event date, and matches "
            "Planet Explorer.")
        form.addRow("Coverage", self.coverage_combo)

        self.quality_combo = QComboBox()
        self.quality_combo.addItem("Standard quality only", "standard")
        self.quality_combo.addItem("Include test-quality (match Planet Explorer)", "any")
        self.quality_combo.setCurrentIndex(self.quality_combo.findData("any"))  # default
        self.quality_combo.setToolTip(
            "Near a fresh event the nearest/clearest scenes are often published as "
            "'test' quality (looser geo/radiometric calibration). Fine for a visual "
            "review; eyeball before trusting reflectance/NDVI.")
        form.addRow("Quality", self.quality_combo)

        # --- SR detail rendering (drop-down) — how the ordered reflectance is drawn ---
        # Everything in here is free to change after a render: the clips stay on disk,
        # so Re-tone re-draws them without another order (see _retone_detail).
        # Defaults since 2026-11-11 (Ethan): HDR (highlights only), no S-curve, no
        # auto-stretch, raw TOA + haze, no dBrightness layer. They are per-user
        # QgsSettings, so a machine that already chose otherwise keeps its choice.
        form = self._options_group("SR detail rendering")

        # Tone curve for the SR detail render. Both presets are detail-preserving; they
        # differ in WHAT they preserve, so this is a per-scene judgement call rather
        # than a better/worse setting. Keys must match run_single.py --planet-tone /
        # review_package.TONE_MODES (the plugin can't import the project, so the labels
        # are duplicated here — keep them in step).
        self.tone_combo = QComboBox()
        self.tone_combo.addItem("Highlight rolloff — untouched midtones, tamed "
                                "highlights", "knee")
        self.tone_combo.addItem("Highlight Optimized Natural Color — even detail, "
                                "softer contrast", "natural")
        self.tone_combo.addItem("None — plain linear stretch, no tone shaping", "linear")
        self.tone_combo.addItem("HDR (highlights only) — plain stretch on terrain, "
                                "snow compressed", "hdr")
        self.tone_combo.setToolTip(
            "Tone curve applied to the raw surface reflectance by 'Render detail'.\n"
            "• Highlight rolloff (knee). A plain linear stretch below "
            "0.165 reflectance, so midtones and shadows (vegetation, wet rock, shadowed "
            "slope, moraine) are arithmetically IDENTICAL to an unstretched render, and "
            "only brighter pixels get compressed — nothing clips to flat white. The cost "
            "is texture inside bright ice, which lands within ~10 DN of white; on a frame "
            "that is ALL ice, Auto-stretch below refits the curve so that stops mattering."
            "\n"
            "• Natural Color (cube root) — curves everywhere, so detail is even across "
            "the whole range: snow lands near DN 215 with real texture. The cost is "
            "global contrast — it brightens everything below 0.127 reflectance and "
            "darkens everything above, which reads as milky midtones.\n"
            "• None (linear) — turns OFF all of the above: a plain black/white stretch of "
            "the reflectance itself, no rolloff, cube root, desaturation, or S-curve. "
            "Bright ice clips to flat white, exactly as a naive stretch would — the point "
            "is to see the un-toned pixels. Honours the Manual stretch below, but not "
            "Auto-stretch or Contrast (neither applies).\n"
            "• HDR (highlights only) — THE DEFAULT. Below 0.165 reflectance the same plain linear "
            "stretch as the rolloff and as 'None', so shadows and terrain read as they do "
            "in Planet's own preview. Above it the highlights are compressed with a "
            "rolloff fitted to reach white at the scene's own bright tail, so snow keeps "
            "texture instead of blowing out (measured on a St. Elias frame: snow within 5 "
            "DN of white fell from 51% under the rolloff to 1.5%). Shadows are NOT "
            "lifted. The bright-tail anchor is fitted from the scene unless you set "
            "'white' in Manual stretch; Auto-stretch and the black point don't apply.\n"
            "Stay on rolloff to read a scar on terrain with ice as context; switch to "
            "Natural Color when the feature is ON the ice, or to read the whole scene at "
            "once; pick None to check what the raw reflectance looks like unshaped. rolloff "
            "and Natural Color get a gentle S-curve contrast nudge (see 'Contrast' below) "
            "that cannot clip either end.\n"
            "Switching this after a render is FREE — see 'Re-tone'.")
        tone_mode = self.settings.value("landslide/planet_tone", "hdr", type=str)
        idx = self.tone_combo.findData(tone_mode)
        self.tone_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.tone_combo.currentIndexChanged.connect(self._on_tone_changed)
        form.addRow("SR tone curve", self.tone_combo)

        # The gentle S-curve nudge both shaped curves get (run_single --planet-contrast,
        # review_package.CONTRAST = 1.15). ON keeps every pre-2026-11-11 render
        # byte-identical; OFF passes contrast 1.0 (identity). Greyed out for the None
        # curve, which never adds contrast.
        self.contrast_check = QCheckBox("Add S-curve contrast")
        self.contrast_check.setChecked(self.settings.value(
            "landslide/planet_contrast_scurve", False, type=bool))
        self.contrast_check.setToolTip(
            "ON: apply a gentle S-curve contrast nudge (strength 1.15, roughly a "
            "'+10' in photo-editor terms) to the Highlight rolloff and Natural Color "
            "renders. It pivots at mid-grey and pins BOTH ends, so it can never clip "
            "shadows to black or highlights to white.\n"
            "Turn it OFF to render the tone curve with nothing added on top — contrast "
            "1.0, an exact identity.\n"
            "No effect on the None tone curve, which never adds contrast. Switching this "
            "is FREE — see 'Re-tone'.")
        self.contrast_check.toggled.connect(self._on_tone_changed)
        form.addRow("Contrast", self.contrast_check)

        # The rolloff curve's fixed stretch assumes the frame contains terrain. On an AOI
        # that is ALL snow/ice there is nothing in its untouched linear zone, the whole
        # histogram lands in the shoulder, and the render comes out flat white. This lets
        # run_single fit the black/white points to the scene in that case — and only in
        # that case (see review_package.auto_stretch; a scene with dark ground keeps the
        # render it has today, byte for byte).
        self.autostretch_check = QCheckBox("Fit black/white points to an all-ice scene")
        self.autostretch_check.setChecked(self.settings.value(
            "landslide/planet_autostretch", False, type=bool))
        self.autostretch_check.setToolTip(
            "ON: before rendering, measure the scene and derive the rolloff "
            "curve's black and white points from it — but ONLY when the scene has no dark "
            "end to protect.\n"
            "• Under 0.5% of the AOI below 0.165 reflectance (an all-ice frame): the "
            "scene's own p0.1-p99 becomes the stretch. On a measured all-ice clip this "
            "took the image from 88% of pixels within 5 DN of white to 15x the contrast.\n"
            "• 5% or more below 0.165 (terrain, with or without ice in frame): left "
            "completely alone — the fixed curve is deliberately tuned for that case, and "
            "raising the white point there would dim every midtone to buy texture in ice "
            "that is only context. In between the two are blended.\n"
            "• Both sides are measured together, so before/after stay comparable under "
            "the Swipe tool.\n"
            "Turn it OFF to force the fixed 0.0-0.30 stretch back — mainly to read INSIDE "
            "a dark scar smaller than ~0.1% of the frame, which the fitted black point "
            "clips to near-black. Switching this is FREE — see 'Re-tone'.")
        self.autostretch_check.toggled.connect(self._on_tone_changed)
        form.addRow("Auto-stretch", self.autostretch_check)

        # Order the DN ('analytic') product and do our own TOA-reflectance + haze
        # conversion, instead of Planet's Surface Reflectance. SR over-corrects bright
        # snow/ice (impossible >1.0 reflectance, the cyan/pink cast); TOA applies no
        # atmospheric model so it can't over-correct, and dark-object subtraction removes
        # the residual blue haze (see run_single --planet-toa / planet_imagery). Unlike the
        # tone controls above this changes what is ORDERED, so it needs a fresh Render
        # detail (a Re-tone/Recall of an existing order can't apply it) and it USES QUOTA.
        self.toa_check = QCheckBox("Raw TOA + haze (skip Planet's SR correction)")
        self.toa_check.setChecked(self.settings.value(
            "landslide/planet_toa", True, type=bool))
        self.toa_check.setToolTip(
            "OFF: order Surface Reflectance (analytic_sr_udm2) — Planet's own "
            "atmospheric correction.\n"
            "ON: order the DN 'analytic' product (analytic_udm2) and convert it to "
            "top-of-atmosphere reflectance with a dark-object haze removal here, skipping "
            "Planet's SR correction. SR over-corrects bright snow/ice — impossible >1.0 "
            "reflectance and a cyan/pink cast — because atmospheric correction over bright "
            "targets is error-prone; TOA can't over-correct because it applies no model.\n"
            "This changes what is ORDERED, so it takes a fresh 'Render detail' and USES "
            "QUOTA — a Re-tone or Recall of an existing SR order can't switch to it.")
        self.toa_check.toggled.connect(
            lambda v: self.settings.setValue("landslide/planet_toa", v))
        form.addRow("Product", self.toa_check)

        # dBrightness change layer: post − pre broadband albedo (each 0–1), styled to
        # show ONLY where the ground DARKENED — a fresh scar exposing shadowed/wet debris,
        # or lost bright snow/vegetation. It's derived from the raw composites (not the
        # tone curve), so it's FREE and identical on every path; this only controls whether
        # it's loaded onto the map. Needs BOTH a pre and a post scene rendered (it's a
        # difference), so a one-sided render produces none.
        self.dbright_check = QCheckBox("Load brightness-change layer (dBrightness)")
        self.dbright_check.setChecked(self.settings.value(
            "landslide/planet_dbright", False, type=bool))
        self.dbright_check.setToolTip(
            "ON: alongside the before/after SR detail, load a dBrightness "
            "change layer — the pre→post change in broadband albedo (the mean of the "
            "four SR bands), the same product the Sentinel-2/Landsat tab exports.\n"
            "It's styled to show ONLY where brightness DECREASED (blue = strong "
            "darkening), so a fresh scar that exposes shadowed or wet debris, or that "
            "buries bright snow/vegetation, stands out while unchanged ground stays "
            "transparent.\n"
            "Derived from the raw surface-reflectance composites, so it does NOT depend "
            "on the tone curve and costs no extra quota — toggling this and hitting "
            "Re-tone (free) loads or drops it. Needs both a pre and a post scene "
            "rendered; a one-sided render has nothing to difference.")
        self.dbright_check.toggled.connect(
            lambda v: self.settings.setValue("landslide/planet_dbright", v))
        form.addRow("Change layer", self.dbright_check)

        # Hard override for the stretch, for when neither the fixed curve nor the fitted
        # one is what you want. 0 = leave it to the auto-stretch above.
        self.white_spin = QDoubleSpinBox()
        self.white_spin.setRange(0.0, 5.0)
        self.white_spin.setSingleStep(0.05)
        self.white_spin.setDecimals(3)
        self.white_spin.setSpecialValueText("auto")
        self.black_spin = QDoubleSpinBox()
        self.black_spin.setRange(0.0, 5.0)
        self.black_spin.setSingleStep(0.05)
        self.black_spin.setDecimals(3)
        self.black_spin.setSpecialValueText("auto")
        for sp, key in ((self.white_spin, "planet_white"),
                        (self.black_spin, "planet_black")):
            sp.setValue(self.settings.value(f"landslide/{key}", 0.0, type=float))
            sp.setToolTip(
                "Surface reflectance mapped to black and to white by the rolloff curve, "
                "overriding both the 0.0-0.30 default and the auto-stretch. 'auto' (0) "
                "leaves that end to the checkbox above; setting EITHER one takes the "
                "whole stretch under manual control. The knee stays where it is, so "
                "white is where the linear ramp ends and the highlight rolloff begins — "
                "pixels above it are compressed, never clipped. Free to change (Re-tone).")
            sp.valueChanged.connect(self._on_tone_changed)
        srow = QHBoxLayout()
        srow.setContentsMargins(0, 0, 0, 0)
        srow.addWidget(QLabel("black"))
        srow.addWidget(self.black_spin, 1)
        srow.addWidget(QLabel("white"))
        srow.addWidget(self.white_spin, 1)
        form.addRow("Manual stretch", self._wrap(srow))

        # --- Order handling — a set-once policy, hence in Advanced ---
        form = adv_form

        # What to do when a Render-detail order is still processing at the wait budget.
        # The order is already placed and paid for, so "resuming" only downloads it —
        # it never re-orders or spends more quota.
        self.autoresume_combo = QComboBox()
        self.autoresume_combo.addItem("Don't resume", "off")
        self.autoresume_combo.addItem("Resume manually (enable the button)", "manual")
        self.autoresume_combo.addItem("Auto-resume after 15 min", "auto15")
        self.autoresume_combo.setToolTip(
            "If a 'Render detail' order is still processing when the render times out "
            "(~30 min), the order is already placed and paid for. This picks how to "
            "finish it WITHOUT re-ordering:\n"
            "• Don't resume — leave it; recover it yourself in Planet Explorer.\n"
            "• Resume manually — enable the 'Resume order' button to download "
            "it when you're ready.\n"
            "• Auto-resume after 15 min — download it automatically 15 minutes later.\n"
            "Resuming never places a new order or uses extra quota.")
        # restore the saved choice WITHOUT firing the handler yet (the Resume button it
        # touches isn't built until the button row below) — connect at the end of _build_ui.
        mode = self.settings.value("landslide/planet_autoresume", "off", type=str)
        idx = self.autoresume_combo.findData(mode)
        self.autoresume_combo.setCurrentIndex(idx if idx >= 0 else 0)
        form.addRow("Timed-out orders", self.autoresume_combo)

        # --- buttons ---
        # A wrapping row, not a QHBoxLayout: seven labelled buttons never fit on one
        # line in a narrow dock, and the font here is rescaled with the panel size,
        # so any fixed arrangement clips the labels at some scale. FlowRow gives each
        # button its natural width and spills onto further lines instead.
        btn_row = FlowRow()
        self.search_btn = QPushButton("Search (free)")
        self.search_btn.setToolTip(
            "Free Data API search for candidate before/after PlanetScope scenes. No "
            "orders placed, no quota used.")
        self.search_btn.clicked.connect(self._search)
        self.map_preview_btn = QPushButton("Preview on map")
        self.map_preview_btn.setToolTip(
            "Stream the TICKED scene(s) onto the canvas at full resolution via "
            "Planet's tile service — no order, no download. Tick the scenes you "
            "want in the table, or double-click a row to preview just that scene. "
            "With nothing ticked, the nearest before & after scenes are used. "
            "Each preview is clipped to the search area. "
            "Toggle the layers to compare.")
        self.map_preview_btn.setEnabled(False)
        self.map_preview_btn.clicked.connect(self._preview_on_map)
        self.detail_btn = QPushButton("Render detail (quota)")
        # Primary commit button: the only action here that PLACES a Planet order and
        # uses quota, so it gets the bold + default emphasis (FlowRow has no stretch).
        f = self.detail_btn.font(); f.setBold(True); self.detail_btn.setFont(f); self.detail_btn.setDefault(True)
        self.detail_btn.setToolTip(
            "Planet's free tiles are pre-rendered 8-bit RGB that clips bright terrain "
            "(snow/ice) to flat white — no brightness slider can recover detail that "
            "was already thrown away. This instead ORDERS the raw surface-reflectance "
            "bundle for the ticked scene(s), clips it to the AOI, and renders it from "
            "the raw pixels with the tone curve chosen in 'SR tone curve' above. "
            "With nothing ticked, the nearest before & after scenes are used. Places a "
            "Planet order (USES QUOTA) and can take a few minutes. Changing the tone "
            "curve afterwards does NOT need another order — use 'Re-tone'.")
        self.detail_btn.setEnabled(False)
        self.detail_btn.clicked.connect(self._render_detail)
        self.recall_btn = QPushButton("Recall order (free)")
        self.recall_btn.setToolTip(
            "Load PlanetScope imagery you have ALREADY ORDERED for this event back onto "
            "the map — no new order, no quota. Every 'Render detail' order is kept in a "
            "shared cache, so a second look at an event is free forever, across projects "
            "and output folders.\n"
            "Uses the newest cached order for each side, or the one picked in 'Cached "
            "orders' below. Works offline when the clips are still on disk; if they were "
            "deleted, the order is downloaded again — also free.")
        self.recall_btn.clicked.connect(self._recall_detail)
        self.retone_btn = QPushButton("Re-tone (free)")
        self.retone_btn.setToolTip(
            "Re-render the LAST 'Render detail' with the tone curve currently selected "
            "above, reading the surface-reflectance clips already on disk. No new order, "
            "no quota, no network — seconds, not minutes. Use it to flip between the two "
            "curves on the same scene and keep whichever reads better.\n"
            "Re-tones the scene and AOI the render actually used, so it stays correct "
            "even if you've since changed the form fields.")
        self.retone_btn.setEnabled(False)
        self.retone_btn.clicked.connect(self._retone_detail)
        self.resume_btn = QPushButton("Resume order")
        self.resume_btn.setToolTip(
            "Finish a 'Render detail' order that was still processing when the render "
            "timed out. Downloads the already-placed order and loads it — no new "
            "order, no extra quota. Enabled once an order is pending, unless "
            "'Timed-out orders' (above) is set to 'Don't resume'.")
        self.resume_btn.setEnabled(False)
        self.resume_btn.clicked.connect(self._resume_detail)
        self.zoom_btn = QPushButton("Zoom to scene")
        self.zoom_btn.setToolTip(
            "Frame the previewed scene(s) on the canvas: the part of each scene "
            "inside the search area, which is all a preview draws.")
        self.zoom_btn.setEnabled(False)
        self.zoom_btn.clicked.connect(self._zoom_to_preview)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        # The main row is the same four as the other tabs. The order-recovery
        # and view buttons live in the Search window drop-down (Ethan, 2026-11-11).
        for b in (self.search_btn, self.map_preview_btn, self.detail_btn,
                  self.cancel_btn):
            btn_row.addWidget(b)
        more_row = FlowRow()
        for b in (self.recall_btn, self.retone_btn, self.resume_btn, self.zoom_btn):
            more_row.addWidget(b)

        # --- cached orders (already paid for) ---
        # A picker rather than only "newest": an event often has several orders (a
        # first look, a re-order after widening the AOI, both sides separately), and
        # any of them can be put back on the canvas for free. Populated from the
        # ledger by Search/Recall, so it also answers "have I already ordered here?"
        # BEFORE spending quota on Render detail.
        recall_row = QHBoxLayout()
        recall_row.addWidget(QLabel("Cached orders:"))
        self.recall_combo = QComboBox()
        self.recall_combo.addItem("Newest cached order per side", None)
        self.recall_combo.setToolTip(
            "PlanetScope orders already paid for near this location. Pick one and hit "
            "'Recall order (free)' to load exactly it, or leave it on 'Newest' to load "
            "the most recent before & after. Empty means nothing has been ordered here "
            "yet — the first 'Render detail' is the only one that costs quota.")
        self.recall_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        # The ledger is cumulative — every order this account has ever paid for near
        # the AOI shows up here — so cap the drop-down and let it scroll instead of
        # growing past the bottom of the screen. Needs 'combobox-popup: 0' in the
        # theme, or Qt ignores this and renders one unscrollable list.
        self.recall_combo.setMaxVisibleItems(12)
        self.recall_combo.setStyleSheet("QComboBox { combobox-popup: 0; }")
        self.recall_combo.setEnabled(False)
        self.recall_btn.setEnabled(False)
        recall_row.addWidget(self.recall_combo, 1)
        window_form.addRow(more_row)
        window_form.addRow(self._wrap(recall_row))

        self.footprint_check = QCheckBox("Show scene footprints on map")
        self.footprint_check.setToolTip(
            "Draw scene footprints (before = blue, after = green) plus the AOI "
            "box, so you can see whether a strip actually covers the epicentre. "
            "With table rows selected, only THOSE scenes' footprints are drawn — "
            "click a row to isolate its strip, Ctrl/Shift-click for several, "
            "click in empty table space to show all candidates again. A SuperDove "
            "scene is about 32 × 20 km, usually bigger than the search box — but "
            "the frames follow the satellite's track and sit on no tiling grid, so a "
            "scene can overlap the box and still miss the epicentre.")
        self.footprint_check.toggled.connect(self._on_footprint_toggle)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()

        # --- results: candidate table / gallery / browse image ---
        # A plain stack in one results-tinted frame, not a splitter: a splitter
        # keeps a pane's height when the box in it is closed (see dock.py).
        results_frame = tinted("results")
        split = results_frame.layout()

        tablebox = QWidget()
        tl = QVBoxLayout(tablebox)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addWidget(bound_height(self._section(
            "Candidate scenes  (★ = nearest each side; tick the scenes to preview on the map)")))
        tl.addWidget(self.footprint_check)      # right under the heading
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Side", "Date (UTC)", "Gap (d)", "Cloud", "Coverage", "Scene ID"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        # Extended selection: click a scene to preview exactly it, Ctrl/Shift-click to
        # preview several (e.g. a specific before + after, or two candidates to compare).
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._preview_selected)
        self.table.itemDoubleClicked.connect(self._preview_row_on_map)
        tl.addWidget(self.table)
        split.addWidget(tablebox, 1)
        # As tall as the rows the search found (table_fit), not the whole tab.
        fit_rows(self.table, 160, containers=(tablebox, results_frame))

        # Gallery and browse image: closed by default (Ethan, 2026-11-11) — the
        # Cloud and Coverage columns are the primary signal.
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

        previewbox = QgsCollapsibleGroupBox("Scene preview (browse image)")
        previewbox.setSaveCollapsedState(False)
        previewbox.setCollapsed(True)
        pl = QVBoxLayout(previewbox)
        self.preview = QLabel("Search, then select a scene to preview its browse image.")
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

        log_frame, logbox = step_box("advanced", "Log")
        lo = QVBoxLayout(logbox)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setMinimumHeight(80)
        lo.addWidget(self.log)

        # --- assemble, in work order ---
        g = self._group_frames
        root.addWidget(login_frame)
        root.addWidget(g["Event location and time"])
        root.addWidget(g["Search window"])
        root.addWidget(btn_row)
        root.addWidget(self.progress)
        root.addWidget(g["Scene filters"])
        root.addWidget(g["SR detail rendering"])
        root.addWidget(results_frame, 1)
        root.addWidget(g["Advanced"])
        root.addWidget(log_frame)
        root.addStretch()     # the height a short table gives up (table_fit)

        # Wire the auto-resume combo now that the Resume button it toggles exists.
        self.autoresume_combo.currentIndexChanged.connect(self._on_autoresume_changed)
        self._refresh_resume_btn()
        # Match the greying of Contrast/Auto-stretch to the restored tone curve (None
        # disables both) — the combo's setCurrentIndex above ran before the handler was
        # connected, so it didn't fire.
        self._sync_tone_controls()
        # Show what this account already owns from the moment the panel opens, so a
        # previously-ordered event can be recalled without searching first.
        self._refresh_recall_combo()

    def _wrap(self, layout):
        w = QWidget()
        w.setLayout(layout)
        return w

    def _options_group(self, title, collapsed=True, step="options"):
        """Make a collapsible, step-tinted options group; return its form. Its
        frame is kept in self._group_frames[title] for _build_ui to place.

        The options on this tab split into four kinds that are set on completely
        different schedules — the search window changes per event, the scene filters
        per site, the render settings once you've found a look you like, and the
        order-timeout policy essentially never. Flat in one form they were fifteen
        rows deep and the per-event fields were buried among knobs nobody touches
        twice, so each kind gets its own drop-down and only the per-event ones start
        open.

        setSaveCollapsedState(False) plus an explicit default matches
        _build_login_box and dock.py's boxes: the panel opens the same shape every
        time rather than inheriting a state set weeks ago on a different event."""
        frame, box = step_box(step, title, collapsed=collapsed)
        self._group_frames[title] = frame
        form = QFormLayout(box)
        form.setContentsMargins(6, 4, 6, 4)
        return form

    def _update_day_labels(self, *_):
        self.pre_lbl.setText(f"{self.pre_slider.value()} d")
        self.post_lbl.setText(f"{self.post_slider.value()} d")

    def _section(self, text):
        """A section heading (plain, like the other tabs' since 2026-11-11)."""
        return QLabel(text)

    # ---------- Planet account login (drop-down) ----------
    def _build_login_box(self):
        """A collapsible 'Planet account' panel modelled on the official
        qgis-planet-plugin login tab: sign in with your Planet email + password
        (which exchanges them for your API key), or paste an API key directly. The
        recovered key flows into the SAME PL_API_KEY / saved-key path everything
        else on this tab already uses, so login is just a friendlier front door to
        the existing key field."""
        box = QgsCollapsibleGroupBox("Planet Labs account")
        box.setSaveCollapsedState(False)
        # start collapsed only when actually signed in (an explicit account/pasted
        # key); a bare PL_API_KEY env var leaves the box open to prompt sign-in
        box.setCollapsed(self._has_stored_key())
        self.login_box = box
        form = QFormLayout(box)

        info = QLabel(
            'Sign in with your Planet Labs account to search PlanetScope and stream '
            'full-res previews. No account? '
            '<a href="https://www.planet.com/explorer/">planet.com</a>. You can also '
            'paste an API key directly instead of signing in.')
        info.setOpenExternalLinks(True)
        info.setWordWrap(True)
        info.setStyleSheet("QLabel { color: palette(mid); }")
        form.addRow(self.dock.help_toggle.adopt(info))     # behind "? Help"

        self.user_edit = QLineEdit(
            self.settings.value("landslide/planet_user", "", type=str))
        self.user_edit.setPlaceholderText("email")
        self.user_edit.returnPressed.connect(self._planet_login)
        form.addRow("Email", self.user_edit)

        # Never prefilled and never saved: signing in trades the password for the
        # account's API key, and the key alone keeps you signed in. Builds before
        # 2026-10-13 saved it in plain text in QGIS3.ini, so drop any copy they left.
        self.settings.remove("landslide/planet_pass")
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pass_edit.setPlaceholderText("password")
        self.pass_edit.returnPressed.connect(self._planet_login)
        form.addRow("Password", self.pass_edit)

        btns = QHBoxLayout()
        self.login_btn = QPushButton("Log in")
        self.login_btn.clicked.connect(self._planet_login)
        self.logout_btn = QPushButton("Log out")
        self.logout_btn.clicked.connect(self._planet_logout)
        btns.addWidget(self.login_btn)
        btns.addWidget(self.logout_btn)
        form.addRow(self._wrap(btns))

        # API key: the manual alternative to email/password, and where a successful
        # login drops the recovered key. This is the field _api_key()/_collect() read.
        # Starts empty even when a key is saved: _stored_key() fills it the first time
        # a request needs the key, because reading the password store can ask for the
        # master password and the plugin must never do that at startup.
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self.key_edit.setToolTip(
            "Needed for the full-res map preview and browse thumbnails, and passed "
            "to the search subprocess. Filled in automatically when you log in. "
            "Saved in the QGIS password store when you have a QGIS master password, "
            "otherwise in QGIS settings (plain text), and read back the first time "
            "it is needed. An account login or a key typed here takes priority over "
            "the PL_API_KEY environment variable, which is only used as a fallback "
            "when you haven't signed in.")
        self.key_edit.textEdited.connect(self._mark_manual_key)
        form.addRow("API key", self.key_edit)

        # A saved key is NOT exported to PL_API_KEY here: that would mean reading the
        # password store at startup. It still outranks an ambient PL_API_KEY, because
        # every consumer asks _api_key() (dock._auth_thumb_url too) and every subprocess
        # launch goes through _apply_key_to_env(self._api_key()) first.

        self.login_status = QLabel()
        self.login_status.setWordWrap(True)
        form.addRow("Status", self.login_status)
        self._refresh_login_state()
        if self._auth_source() == "env":
            self._set_login_status(
                "A PL_API_KEY environment variable is set and will be used as a "
                "fallback. Log in to use your Planet Labs account instead.", "warn")
        return box

    def _set_login_status(self, text, tone="info"):
        self.login_status.setText(text)
        self.login_status.setStyleSheet(
            f"QLabel {{ color: {STATUS_COLORS.get(tone, 'palette(mid)')}; }}")

    def _refresh_login_state(self):
        """Reflect the auth source honestly in the box title + Log out button: an
        account login and a pasted key read as 'signed in'; a bare PL_API_KEY env var
        reads as a fallback an account login would override, not as being signed in."""
        src = self._auth_source()
        user = self.settings.value("landslide/planet_user", "", type=str)
        # Log out only makes sense for an explicit stored key, not the env fallback.
        self.logout_btn.setEnabled(self._has_stored_key())
        self.key_edit.setPlaceholderText(
            "saved — read when first needed"
            if planet_keystore.has_key(self.settings)
            else "Planet API key (or set PL_API_KEY)")
        if src == "account":
            self.login_box.setTitle(
                f"Planet Labs account — signed in{f' ({user})' if user else ''}")
        elif src == "manual":
            self.login_box.setTitle("Planet Labs account — using a pasted API key")
        elif src == "env":
            self.login_box.setTitle(
                "Planet Labs account — using PL_API_KEY (env) · log in to use your account")
        else:
            self.login_box.setTitle("Planet Labs account — sign in")

    def _planet_login(self):
        if self._login_reply is not None:
            return                       # a login is already in flight
        user = self.user_edit.text().strip()
        pw = self.pass_edit.text()
        if not user or not pw:
            self._set_login_status(
                "Enter your Planet email and password (or paste an API key).", "warn")
            return
        planet_keystore.reset_refusal()  # pressing Log in may ask for the master password again
        self._set_login_status("Signing in…", "info")
        self.login_btn.setEnabled(False)
        body = QByteArray(json.dumps({"email": user, "password": pw}).encode())
        req = QNetworkRequest(QUrl(PLANET_LOGIN_URL))
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
        req.setRawHeader(b"X-Planet-App", PLANET_APP_HEADER.encode())
        reply = QgsNetworkAccessManager.instance().post(req, body)
        self._login_reply = reply
        reply.finished.connect(lambda r=reply, u=user: self._planet_login_done(r, u))

    def _planet_login_done(self, reply, user):
        if reply is not self._login_reply:
            reply.deleteLater()
            return
        self._login_reply = None
        self.login_btn.setEnabled(True)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        ok = reply.error() == QNetworkReply.NetworkError.NoError and status == 200
        data = bytes(reply.readAll())
        reply.deleteLater()
        if not ok:
            if status in (401, 403):
                self._set_login_status(
                    "Sign-in failed — check your email and password.", "error")
            else:
                self._set_login_status(
                    f"Sign-in failed (HTTP {status or '—'}).", "error")
            return
        api_key = self._api_key_from_jwt(data)
        if not api_key:
            self._set_login_status(
                "Signed in, but no API key came back — try pasting a key.", "error")
            return
        self.key_edit.setText(api_key)
        # Persist the email + recovered key so the next session comes back signed in.
        # The password has done its job: drop it (a re-login asks for it again). Tag
        # the source as 'account' so this key outranks any ambient PL_API_KEY env var.
        where = planet_keystore.save(self.settings, api_key)
        self._saved_key = api_key
        self.settings.setValue("landslide/planet_auth_source", "account")
        self.settings.setValue("landslide/planet_user", user)
        self.pass_edit.clear()
        os.environ["PL_API_KEY"] = api_key
        note, tone = {
            "vault": (" Key saved in the QGIS password store.", "success"),
            "settings": (" Key saved in QGIS settings, as plain text. Set a QGIS "
                         "master password (Settings ▸ Options ▸ Authentication) and "
                         "log in again to keep it encrypted instead.", "success"),
            "session": (" The QGIS password store stayed locked, so the key is kept "
                        "for this session only.", "warn"),
        }.get(where, ("", "success"))
        self._set_login_status(f"✓ Signed in as {user}.{note}", tone)
        self._refresh_login_state()
        self.login_box.setCollapsed(True)

    @staticmethod
    def _api_key_from_jwt(data):
        """Pull `api_key` out of the response Planet's /v0/auth/login returns.

        The endpoint returns JSON {"token": "<jwt>"} (matching the `planet` SDK's
        PlanetLegacyAuthClient); the JWT is header.payload.signature and its
        base64url-encoded middle part is a JSON payload carrying the account's
        api_key. Some responses may be a bare JWT string, so fall back to that."""
        try:
            text = data.decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        try:
            obj = json.loads(text)
            jwt = obj.get("token") if isinstance(obj, dict) else obj
        except ValueError:
            jwt = text.strip('"')          # bare JWT string, not a JSON envelope
        if not isinstance(jwt, str) or not jwt:
            return None
        try:
            payload = jwt.split(".")[1]
            payload += "=" * (-len(payload) % 4)   # restore base64 padding
            claims = json.loads(base64.urlsafe_b64decode(payload.encode()))
            return claims.get("api_key")
        except (ValueError, IndexError):
            return None

    def _planet_logout(self):
        self.key_edit.clear()
        self.pass_edit.clear()
        planet_keystore.forget(self.settings)   # never prompts
        self._saved_key = ""
        self.settings.remove("landslide/planet_auth_source")
        os.environ.pop("PL_API_KEY", None)
        # If a PL_API_KEY env var is set outside this process (e.g. via launchctl /
        # the shell), it reappears on the next QGIS launch and becomes the fallback
        # again — the panel will say so rather than pretending you're signed out.
        self._set_login_status("Signed out.", "info")
        self._refresh_login_state()

    # ---------- inputs ----------
    def _copy_from_main(self):
        """Pull the event from the Sentinel-2 / Landsat tab so the same landslide
        isn't typed twice."""
        d = self.dock
        self.lat_edit.setText(d.lat_edit.text())
        self.lon_edit.setText(d.lon_edit.text())
        self.radius_spin.setValue(d.radius_spin.value())
        self.dt_edit.setDateTime(d.dt_edit.dateTime())
        self.pre_slider.setValue(d.pre_slider.value())
        self.post_slider.setValue(d.post_slider.value())

    def _stored_key(self):
        """An *explicit* Planet API key the user provided — recovered from an account
        login or pasted by hand, and persisted (planet_keystore). Deliberately excludes
        the ambient PL_API_KEY env var so an account login takes priority over a stray
        environment key.

        The first call in a session reads the saved key, which may show QGIS's
        master-password prompt, and keeps it in the field so later calls don't.
        Only for the moment a request needs the key; for "is there one?" use
        _has_stored_key()."""
        field = getattr(self, "key_edit", None)
        if field is not None and field.text().strip():
            return field.text().strip()
        if not planet_keystore.has_key(self.settings):
            return ""
        key = planet_keystore.load(self.settings)
        if key:
            self._saved_key = key
            if field is not None:
                field.setText(key)
        else:
            self._report_store_problem()
        return key

    def _has_stored_key(self):
        """Whether there is an explicit key, typed or saved, WITHOUT reading it, so
        never a master-password prompt. Drives the panel's signed-in state."""
        field = getattr(self, "key_edit", None)
        if field is not None and field.text().strip():
            return True
        return planet_keystore.has_key(self.settings)

    def _report_store_problem(self):
        """Say why a saved key could not be read (planet_keystore.load came back empty)."""
        if getattr(self, "login_status", None) is None:
            return
        why = planet_keystore.problem()
        if why == "locked":
            self._set_login_status(
                "Your saved Planet key is in the QGIS password store, which stayed "
                "locked. Press Log in to be asked for the master password again.", "warn")
        elif why == "missing":
            self._set_login_status(
                "Your saved Planet key is no longer in the QGIS password store. "
                "Log in again.", "warn")
        self._refresh_login_state()

    def _env_key(self):
        """The ambient PL_API_KEY environment variable — used only as a fallback."""
        return os.environ.get("PL_API_KEY", "").strip()

    def _api_key(self):
        """Effective Planet API key for requests: an explicit account/pasted key wins
        over the ambient PL_API_KEY env var (which is a fallback only)."""
        return self._stored_key() or self._env_key()

    def _auth_source(self):
        """How the effective key was obtained: 'account' (email/password login),
        'manual' (pasted key), 'env' (PL_API_KEY fallback), or '' (nothing yet)."""
        src = self.settings.value("landslide/planet_auth_source", "", type=str)
        if self._has_stored_key():
            # a stored key with no recorded source is a pre-existing paste
            return src if src in ("account", "manual") else "manual"
        if self._env_key():
            return "env"
        return ""

    def _apply_key_to_env(self, key):
        """Publish `key` to the child subprocess + in-process SDK via PL_API_KEY, and
        persist it (planet_keystore) — but only when it's an explicit account/pasted
        key, never promoting the ambient env var into the stored (account) slot, and
        only when it changed, so a search doesn't rewrite the store every time."""
        if not key:
            return
        os.environ["PL_API_KEY"] = key
        if self._auth_source() != "env" and key != self._saved_key:
            planet_keystore.save(self.settings, key)
            self._saved_key = key

    def _mark_manual_key(self, text):
        """User is typing an API key by hand → record the source as a manual paste so
        the account/manual/env distinction in the login panel stays honest. (Fires on
        user edits only, not the setText() a successful login does, so it never
        clobbers the 'account' source.)"""
        if text.strip():
            self.settings.setValue("landslide/planet_auth_source", "manual")
        self._refresh_login_state()

    def _collect(self):
        """Validate inputs and build the run_single.py CLI args for a Planet-only
        search-only dry-run, or return None. Reuses the shared Environment fields
        (venv python / project / output) from the dock."""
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
        # own output subdir so a Planet search.json never clashes with the
        # Sentinel tab's search.json in the shared output directory
        out = os.path.join(base_out, "planet")
        launch = self.dock.pipeline_launch()  # opens Setup if it can't run
        if launch is None:
            return None
        python, script, project = launch
        # feed the effective key (an account/pasted key wins over the ambient
        # PL_API_KEY) to the child so `planet.Planet()` authenticates as that account
        # without a separate `planet auth login`
        self._apply_key_to_env(self._api_key())
        os.makedirs(out, exist_ok=True)

        when = self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm")
        args = [
            "--lat", f"{lat:.6f}", "--lon", f"{lon:.6f}",
            "--datetime", when, "--radius-km", f"{self.radius_spin.value():.2f}",
            "--pre-days", str(self.pre_slider.value()),
            "--post-days", str(self.post_slider.value()),
            "--prefer", "planet",
            "--max-cloud", str(self.cloud_slider.value()),
            "--coverage", self.coverage_combo.currentData(),
            "--quality", self.quality_combo.currentData(),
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
        self._preview_pix = None
        self.preview.setText("Search, then select a scene to preview its browse image.")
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

    def _on_search_done(self):
        self._busy(False)
        task, self.task = self.task, None
        result = getattr(task, "result", None)
        if not result:
            self._append_log("Search finished with no result.")
            if task is not None and not task.isCanceled():
                from .task import failure_message
                self._warn(failure_message("The PlanetScope search stopped without "
                                           "a result.", self.log.toPlainText()))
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
        self.detail_btn.setEnabled(bool(npre or npost))
        # Surface what's already been ordered here BEFORE offering to spend quota:
        # if this event has cached orders, Recall is the free way to see it again.
        cached = self._refresh_recall_combo() or 0
        if cached:
            self._append_log(
                f"{cached} PlanetScope order(s) here are already paid for — "
                f"'Recall order (free)' loads them back onto the map without touching "
                f"your quota.")
        failed = result.get("failed") or []
        if failed and not (npre or npost):
            # The search itself raised (Planet didn't answer, key rejected, …), so nothing
            # was searched. Saying "Found 0 scenes" here reads as an empty sky, and sends
            # you off loosening filters that were never applied.
            why = "; ".join(failed)
            self._append_log(f"Search FAILED — no scenes are listed because none were "
                             f"searched: {why}")
            self.iface.messageBar().pushWarning(
                "PlanetScope", f"Search failed, so no scenes are listed ({why}). Your "
                "filters aren't the cause: press Search again, and if it keeps failing "
                "check the Planet key/login."
                + (f" Recall still works offline: {cached} paid order(s) here."
                   if cached else ""))
            return
        locked = len(self._locked_ids())
        self.iface.messageBar().pushInfo(
            "PlanetScope", f"Found {npre} pre / {npost} post candidate scene(s) "
                           f"(no orders placed)."
            + (f" {locked} of them preview only: your account can't download them yet."
               if locked else "")
            + (f" {cached} order(s) here are already paid for — use Recall."
               if cached else ""))

    def _rank(self, cands):
        """Candidates ordered as a run would compose them: nearest day first under
        auto-window, else the gap + cloud_weight*cloud blend planet_imagery uses."""
        params = (self._search_result or {}).get("params", {})
        auto = bool(params.get("auto_window"))
        cw = params.get("cloud_weight", 0.5)
        cw = 0.5 if cw is None else cw

        def gap(c):
            g = c.get("gap_days")
            return 1e9 if g is None else g

        def cloud(c):
            v = c.get("aoi_cloud_pct")          # cloud over the AOI, when measured
            if v is None:
                v = c.get("cloud_pct")          # else the whole-scene metric
            return 100.0 if v is None else v

        if auto:
            return sorted(cands, key=lambda c: (round(gap(c)), cloud(c)))
        return sorted(cands, key=lambda c: gap(c) + cw * cloud(c))

    # ---------- AOI coverage for the "Coverage" column ----------
    # Mirrors dock.py's Sentinel/Landsat coverage helpers, but measured against
    # THIS tab's own search AOI: the Planet tab has its own lat/lon/radius inputs
    # (self._search_result), which need not match the Sentinel tab's, so dock's
    # AOI-bound versions can't be reused directly. The stateless GeoJSON→geometry
    # parser (dock._qgs_geom) is shared.
    def _aoi_bbox(self):
        """(minx, miny, maxx, maxy) of the Planet search AOI box in lon/lat, or None.

        Same lat/lon + radius_km box the search covers (see _aoi); degree
        conversion matches dock._aoi_bbox so both tabs measure coverage alike."""
        aoi = self._aoi()
        if aoi is None:
            return None
        lat, lon, radius = aoi
        dlat = radius / 111.32
        dlon = radius / (111.32 * math.cos(math.radians(lat)))
        return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)

    def _event_point(self):
        """QgsPointXY of the event epicentre from this tab's last search, or None."""
        aoi = self._aoi()
        if aoi is None:
            return None
        lat, lon, _ = aoi
        return QgsPointXY(lon, lat)

    def _covers_event(self, c):
        """True if the scene footprint actually contains the event point.

        A strip can clip a corner of the AOI box yet leave the epicentre in a
        nodata gap. Absent/unparseable geometry or point -> True (never flag a
        scene we cannot test). Mirrors dock._covers_event."""
        pt = self._event_point()
        if pt is None:
            return True
        g = self.dock._qgs_geom(c.get("geometry"))
        if g is None or g.isEmpty():
            return True
        return g.contains(pt)

    def _aoi_coverage(self, c):
        """Fraction (0..1) of the AOI box the scene footprint fills.

        area(footprint ∩ AOI) / area(AOI), taken in the AOI's own lon/lat space so
        the box's degree anisotropy cancels. 0.0 when geometry or AOI is missing.
        Mirrors dock._aoi_coverage against this tab's Planet AOI."""
        bbox = self._aoi_bbox()
        g = self.dock._qgs_geom(c.get("geometry"))
        if bbox is None or g is None or g.isEmpty():
            return 0.0
        minx, miny, maxx, maxy = bbox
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

    def _fill_table(self, result):
        pre = result.get("pre", [])
        post = result.get("post", [])
        top = {"pre": None, "post": None}
        for side, rows in (("pre", pre), ("post", post)):
            ranked = self._rank(rows)
            top[side] = ranked[0].get("id") if ranked else None
        rows = [("pre", c) for c in pre] + [("post", c) for c in post]
        self.table.setRowCount(len(rows))
        for r, (side, c) in enumerate(rows):
            cid = c.get("id")
            is_top = cid is not None and cid == top[side]
            date = (c.get("date") or "")[:16].replace("T", " ")
            gap = "" if c.get("gap_days") is None else str(c["gap_days"])
            # "Cloud" column = cloud over YOUR AOI (per-pixel) when it's known. For
            # PlanetScope that number is UDM2, which the free preview doesn't order,
            # so aoi_cloud is None and a leading "~" marks the whole-scene cloud_cover
            # fallback — never confusing the two. (See planet_imagery.search_event.)
            aoi_cloud = c.get("aoi_cloud_pct")
            scene_cloud = c.get("cloud_pct")
            if aoi_cloud is not None:
                cloud = f"{aoi_cloud:.0f}%"
            elif scene_cloud is not None:
                cloud = f"~{scene_cloud:.0f}%"
            else:
                cloud = ""
            # "Coverage" = how much of your AOI box this scene's footprint fills
            # (area of overlap ÷ AOI area), same client-side geometry measure as the
            # Sentinel/Landsat tab. A PlanetScope strip often clips the box, so this
            # flags the scenes with the fewest nodata gaps over your area.
            cover_frac = self._aoi_coverage(c)
            cover = f"{cover_frac*100:.0f}"
            marker = "★ " if is_top else "  "
            # Listed but not orderable on this account (yet): say so on the row, since
            # Render detail will skip it (see _detail_picks_by_side).
            locked = c.get("downloadable") is False
            cells = [marker + side + (" · preview only" if locked else ""),
                     date, gap, cloud, cover, cid or ""]
            bg = (PRE_BG if side == "pre" else POST_BG)
            if is_top:
                bg = bg.darker(112)
            for col, val in enumerate(cells):
                item = QTableWidgetItem(val)
                item.setBackground(bg)
                item.setForeground(ROW_FG if is_top else MUTED_FG)
                if is_top:
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                self.table.setItem(r, col, item)
            # colour the Cloud number itself + tooltip (col 3): green/amber/red by
            # the value the cell prints — AOI cloud when known, else the whole-scene
            # cloud_cover behind the "~" (always, in the free PlanetScope preview:
            # UDM2 is order-gated). Planet's cloud_cover is the UDM2 cloud percent
            # and doesn't count snow as cloud, so it is worth colouring.
            cloud_item = self.table.item(r, 3)
            shown_cloud = aoi_cloud if aoi_cloud is not None else scene_cloud
            cloud_item.setForeground(QBrush(cloud_color(shown_cloud)))
            if aoi_cloud is not None:
                tip = (f"Cloud, shadow & haze over your AOI: {aoi_cloud:.0f}%.\n"
                       f"Green ≤{CLOUD_GREEN_MAX:.0f}% · amber ≤{CLOUD_AMBER_MAX:.0f}% "
                       f"· red above.")
                if scene_cloud is not None:
                    tip += f"\nWhole scene (cloud_cover): {scene_cloud:.0f}%."
            else:
                tip = ("Whole-scene cloud cover (Planet cloud_cover), shown with a ~. "
                       "Cloud over just your AOI comes from the UDM2 mask, which Planet "
                       "delivers only with a paid order — so it isn't measured in this "
                       "free preview.\n"
                       f"Green ≤{CLOUD_GREEN_MAX:.0f}% · amber ≤{CLOUD_AMBER_MAX:.0f}% "
                       "· red above.\n")
                tip += (f"Whole scene (cloud_cover): {scene_cloud:.0f}%."
                        if scene_cloud is not None else "No cloud metric reported.")
            cloud_item.setToolTip(tip)
            # "Coverage" (col 4): AOI-box fill %, green/amber/red, with a flag when
            # the strip clips the box but leaves the epicentre itself in a nodata
            # gap. That case stays grey, as the Sentinel tab greys the whole row:
            # a high fill % is no use when the point itself has no pixels.
            covers_pt = self._covers_event(c)
            cover_item = self.table.item(r, 4)
            cover_item.setForeground(QBrush(
                coverage_color(cover_frac * 100) if covers_pt else MUTED_FG))
            cover_item.setToolTip(
                f"Footprint covers {cover}% of your AOI box — how much of the search "
                f"area has pixels, NOT how cloudy it is (that's the Cloud column).\n"
                f"Green ≥{COVER_GREEN_MIN:.0f}% · amber ≥{COVER_AMBER_MIN:.0f}% "
                f"· red below."
                + ("" if covers_pt else "\n⚠ Does NOT cover the event point itself, "
                   "so the number is greyed."))
            head = self.table.item(r, 0)
            head.setData(Qt.ItemDataRole.UserRole, c.get("thumb_url"))
            head.setData(Qt.ItemDataRole.UserRole + 1, cid)
            head.setData(Qt.ItemDataRole.UserRole + 2, side)
            # checkbox = include this scene in Preview on map. The ★ nearest
            # scene each side starts ticked; tick others to preview several at once.
            head.setFlags(head.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            head.setCheckState(Qt.CheckState.Checked if is_top else Qt.CheckState.Unchecked)
            if is_top:
                head.setToolTip(
                    "★ Nearest clear scene on this side — ticked by default for "
                    "the before/after preview. Tick more rows to preview several.")
            if locked:
                tip = self._locked_tip(c)
                for col in (0, 1, 2, 5):
                    cell = self.table.item(r, col)
                    cell.setToolTip(((cell.toolTip() + "\n\n") if cell.toolTip() else "")
                                    + tip)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

    @staticmethod
    def _locked_tip(c):
        """Tooltip for a listed scene this Planet account can't download yet."""
        return ("Your Planet account can't download this scene yet, so Render detail "
                "skips it. Its browse image and Preview on map are free and don't need "
                "download rights. On this account scenes have become downloadable about "
                "30 days after acquisition"
                + (f" (this one ≈ {c['orderable_after']})" if c.get("orderable_after")
                   else "") + ".")

    def _locked_ids(self):
        """Ids of listed scenes this account can't download yet (downloadable False in
        search.json). They are listed for the browse image and the tile preview, never
        put in an order. None (Planet didn't say, or a search.json from before the flag)
        counts as orderable."""
        result = self._search_result or {}
        return {c.get("id") for side in ("pre", "post") for c in result.get(side, [])
                if c.get("downloadable") is False}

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
                f"{'Before' if side == 'pre' else 'After'} ({len(cands)})"))
            grid_host = QWidget()
            grid = QGridLayout(grid_host)
            cols = 3
            for i, c in enumerate(cands):
                grid.addWidget(self._make_tile(c), i // cols, i % cols)
            self.gallery_layout.addWidget(grid_host)

    def _make_tile(self, c):
        date = (c.get("date") or "")[:10]
        # cloud over the AOI where measured; a leading "~" falls back to the whole-
        # scene metric, matching the table's Cloud column. PlanetScope's AOI number
        # needs a UDM2 order, so the free preview always shows the ~whole-scene value
        # (see planet_imagery.search_event).
        aoi_cloud = c.get("aoi_cloud_pct")
        scene_cloud = c.get("cloud_pct")
        if aoi_cloud is not None:
            cloud = f"{aoi_cloud:.0f}%"
        elif scene_cloud is not None:
            cloud = f"~{scene_cloud:.0f}%"
        else:
            cloud = "?"
        gap = "" if c.get("gap_days") is None else f"gap {c['gap_days']}d"
        cid = c.get("id")
        locked = c.get("downloadable") is False
        tile = QToolButton()
        tile.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        tile.setIconSize(QSize(128, 128))
        tile.setFixedWidth(150)
        tile.setAutoRaise(True)
        tile.setText(f"{date}\ncloud {cloud} · {gap}" + ("\npreview only" if locked else ""))
        cloud_tip = (f"cloud over AOI {cloud}" if aoi_cloud is not None
                     else f"whole-scene cloud {cloud}")
        tile.setToolTip(f"{cid}\n{date}  {cloud_tip}  {gap}"
                        + (f"\n\n{self._locked_tip(c)}" if locked else ""))
        tile.clicked.connect(lambda _=False, x=cid: self._select_row_by_id(x))
        url = self._auth_thumb(c.get("thumb_url"))
        if url:
            self._fetch_tile_thumb(tile, url)
        else:
            tile.setText(tile.text() + "\n(no preview)")
        return tile

    def _fetch_tile_thumb(self, tile, url):
        reply = QgsNetworkAccessManager.instance().get(QNetworkRequest(QUrl(url)))
        self._gallery_replies.append(reply)
        reply.finished.connect(lambda r=reply, t=tile: self._tile_thumb_loaded(r, t))

    def _tile_thumb_loaded(self, reply, tile):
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
        else:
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

    # ---------- browse-thumbnail preview pane ----------
    def _auth_thumb(self, url):
        """Planet browse PNGs need the API key appended."""
        if not url:
            return None
        key = self._api_key()
        if key and "api_key=" not in url:
            url += ("&" if "?" in url else "?") + "api_key=" + key
        return url

    def _preview_selected(self):
        # keep the footprint overlay in sync with the selection (selected rows
        # only; all candidates when nothing is selected)
        if self.footprint_check.isChecked():
            self._draw_footprints()
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        head = self.table.item(rows[0].row(), 0)
        url = self._auth_thumb(head.data(Qt.ItemDataRole.UserRole)) if head else None
        if not url:
            self._preview_pix = None
            self.preview.setText("No browse image available for this scene.")
            return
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
            self.preview.setText("Preview unavailable for this scene.")
            return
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

    # ---------- full-res preview on map (Planet tile service) ----------
    def _preview_picks(self):
        """[(layer_name, [scene id]), …] to stream onto the map.

        Preview the TICKED table rows — tick a scene's checkbox to include it, tick
        several to compare. With nothing ticked, fall back to the ★ nearest scene on
        each side so the button still gives a sensible before/after pair. Row
        selection only drives the browse-image preview pane.

        Ticked scenes from the same side AND the same day are stitched into ONE layer:
        the tile service mosaics every id in a request, and same-day PlanetScope
        frames are usually neighbours on one strip, each clipping part of the AOI.
        Different days stay separate layers so they can still be compared; to see a
        single frame on its own, double-click its row."""
        result = self._search_result or {}
        picks = []                          # [(side, cid), …] in table order
        for r in range(self.table.rowCount()):
            head = self.table.item(r, 0)
            if head is None or head.checkState() != Qt.CheckState.Checked:
                continue
            side = head.data(Qt.ItemDataRole.UserRole + 2)
            cid = head.data(Qt.ItemDataRole.UserRole + 1)
            if cid:
                picks.append((side, cid))
        if not picks:                       # nothing ticked -> nearest each side
            for side in ("pre", "post"):
                ranked = self._rank(result.get(side, []))
                if ranked and ranked[0].get("id"):
                    picks.append((side, ranked[0]["id"]))
        # Scenes the account can't download yet get a layer of their own: if Planet
        # ever refuses to stream one, it can't take an orderable neighbour down with it.
        locked = self._locked_ids()
        groups = {}                         # (side, date, locked) -> [ids], in table order
        for side, cid in picks:
            groups.setdefault((side, self._date_for(side, cid), cid in locked),
                              []).append(cid)
        out = []
        for (side, _date, is_locked), ids in groups.items():
            label = self._label_for(side, ids[0])
            if len(ids) > 1:
                label += f" ({len(ids)} scenes stitched)"
            if is_locked:
                label += " · preview only"
            out.append((label, ids))
        return out

    def _label_for(self, side, cid):
        date = self._date_for(side, cid)
        return f"PlanetScope {'before' if side == 'pre' else 'after'} {date}".strip()

    def _preview_row_on_map(self, item):
        """Double-click a row -> preview exactly that one scene (ignores ticks)."""
        head = self.table.item(item.row(), 0)
        if head is None:
            return
        side = head.data(Qt.ItemDataRole.UserRole + 2)
        cid = head.data(Qt.ItemDataRole.UserRole + 1)
        if cid:
            self._render_picks([(self._label_for(side, cid), [cid])])

    def _date_for(self, side, cid):
        for c in (self._search_result or {}).get(side, []):
            if c.get("id") == cid:
                return (c.get("date") or "")[:10]
        return self._date_from_id(cid)      # fall back to the id itself (no search needed)

    @staticmethod
    def _date_from_id(cid):
        """PlanetScope scene id -> acquisition date, e.g. '20240131_210809_72_2479' ->
        '2024-01-31'. '' if the id isn't date-prefixed. Lets a layer be dated straight from
        render.json's scene ids, with no dependency on the current search result."""
        p = (cid or "")[:8]
        return f"{p[:4]}-{p[4:6]}-{p[6:8]}" if len(p) == 8 and p.isdigit() else ""

    def _preview_on_map(self):
        self._render_picks(self._preview_picks())

    def _abort_tile_replies(self):
        """Abort in-flight tile-hash POSTs and forget them. blockSignals stops their
        finished() from decrementing the NEXT preview's _tile_pending — a row
        double-click can re-enter _render_picks mid-request, and a late finish would
        otherwise drive the counter negative and re-zoom/re-enable on a stale batch."""
        for reply in list(self._tile_replies):
            try:
                reply.blockSignals(True)
                reply.abort()
                reply.deleteLater()
            except Exception:
                pass
        self._tile_replies = []

    def _render_picks(self, picks):
        key = self._api_key()
        if not key:
            self._warn("Set a Planet API key (above) to stream tiles onto the map.")
            return
        if not picks:
            self._warn("Run Search first — no PlanetScope scene to preview.")
            return
        # Folder for the tile preview layers: "Planet <pre>/<post> <radius> preview"
        # when the picks give a clean before/after pair, else just "Planet preview".
        # The side comes from the label _label_for() built; the date from the search
        # result; the radius from this tab's own search AOI.
        pre = post = ""
        for label, ids in picks:
            side = "pre" if "before" in label else "post" if "after" in label else None
            if side and ids:
                if side == "pre":
                    pre = self._date_for("pre", ids[0])
                else:
                    post = self._date_for("post", ids[0])
        self._preview_group = lg.name("Planet", lg.date_pair(pre, post),
                                      lg.radius_tag(self.radius_spin.value()), "preview")
        self._clear_preview_layers()  # the previous TILE preview only — downloaded SR
                                      # renders stay on the map (see _clear_preview_layers)
        self._abort_tile_replies()   # a re-entry (row double-click mid-request) must
                                     # not share this batch's _tile_pending counter
        self._preview_extent = None
        self._append_log(f"Preview on map: requesting tiles for {len(picks)} scene(s)…")
        self.map_preview_btn.setEnabled(False)
        self._tile_pending = len(picks)
        for name, ids in picks:
            self._append_log(f"  {name}")
            self._request_tile_layer(name, ids, key)

    def _request_tile_layer(self, name, ids, key):
        """POST scene ids -> tile hash, then add the XYZ layer (async, off the GUI).

        The only tile-service call that needs the key, and it is never saved. It goes
        both as a query param (as Planet's own qgis-planet-plugin sends it) and as HTTP
        Basic; on 2026-10-13 each one alone got a 201 here."""
        item_type_ids = [f"{ITEM_TYPE}:{i}" for i in ids]
        body = QByteArray(("ids=" + quote(",".join(item_type_ids))).encode())
        req = QNetworkRequest(QUrl(TILE_HASH_URL + "?api_key=" + quote(key)))
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader,
                      "application/x-www-form-urlencoded")
        token = base64.b64encode(f"{key}:".encode()).decode()
        req.setRawHeader(b"Authorization", ("Basic " + token).encode())
        reply = QgsNetworkAccessManager.instance().post(req, body)
        self._tile_replies.append(reply)
        reply.finished.connect(
            lambda r=reply, n=name, i=tuple(ids): self._tile_hash_ready(r, n, i))

    def _tile_hash_ready(self, reply, name, ids=()):
        if reply in self._tile_replies:
            self._tile_replies.remove(reply)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        ok = reply.error() == QNetworkReply.NetworkError.NoError and status in (200, 201)
        data = bytes(reply.readAll())
        reply.deleteLater()
        tile_hash = None
        bounds = None
        if ok and data:
            try:
                obj = json.loads(data)
                tile_hash = obj.get("name")
                bounds = obj.get("bounds")   # [w, s, e, n] scene footprint
            except (ValueError, AttributeError):
                tile_hash = None
        if not tile_hash:
            # Surface Planet's own error text so a 401/403 tells us *why* (bad key vs
            # the account lacking tile/streaming rights to the scene) instead of a
            # generic guess.
            detail = ""
            if data:
                try:
                    msg = json.loads(data)
                    if isinstance(msg, dict):
                        detail = (msg.get("message") or msg.get("error") or "")
                except (ValueError, AttributeError):
                    detail = data[:200].decode("utf-8", "replace").strip()
            hint = ""
            if status in (401, 403) and ids and set(ids) <= self._locked_ids():
                hint = (" — Planet won't stream this scene to your account yet: it's one "
                        "of the scenes your plan can't download yet. Its browse image "
                        "(select the row) still shows it")
            elif status in (401, 403):
                hint = (" — the key was rejected: either it's invalid or your Planet "
                        "account isn't licensed to stream these PlanetScope scenes "
                        "(being able to search a scene doesn't grant tile access)")
            self._append_log(f"    tile request failed for {name} (HTTP {status})"
                             f"{f': {detail}' if detail else ''}{hint}")
        else:
            self._add_tile_layer(name, tile_hash, ids)
            self._grow_preview_extent(bounds)
        self._tile_pending -= 1
        if self._tile_pending <= 0:
            self.map_preview_btn.setEnabled(True)
            if self._preview_layers:
                # Frame the imagery actually drawn: the scene footprint cut to the
                # search box the tiles are clipped to. A PlanetScope scene (~32 x 20
                # km, framed along-track on no tiling grid) can overlap the AOI at one
                # corner only, and this frames just that corner.
                self.zoom_btn.setEnabled(True)
                if self._preview_extent is not None:
                    self._zoom_to_rect(self._preview_extent)
                else:
                    self._zoom_to_aoi()

    # ---------- SR detail render (order + Highlight Optimized Natural Color) ----------
    def _detail_picks_by_side(self):
        """{'pre': [ids], 'post': [ids]} to order & render, from the TICKED rows.

        Grouped by side because the SR render composites per side (one before layer,
        one after layer), unlike the tile preview which streams each scene alone.
        With nothing ticked, fall back to the ★ nearest scene each side — same
        default as the free tile preview — or, when the ★ is preview-only, to the
        nearest scene that can be ordered.

        Scenes the account can't download yet are left out (Planet would refuse the
        whole order over one of them) and returned as the second value, so the
        caller can say so. Returns (picks, skipped)."""
        result = self._search_result or {}
        locked = self._locked_ids()
        picks = {"pre": [], "post": []}
        skipped = []
        for r in range(self.table.rowCount()):
            head = self.table.item(r, 0)
            if head is None or head.checkState() != Qt.CheckState.Checked:
                continue
            side = head.data(Qt.ItemDataRole.UserRole + 2)
            cid = head.data(Qt.ItemDataRole.UserRole + 1)
            if cid and side in picks:
                if cid in locked:
                    skipped.append(cid)
                else:
                    picks[side].append(cid)
        if not picks["pre"] and not picks["post"] and not skipped:
            for side in ("pre", "post"):
                ranked = [c for c in self._rank(result.get(side, []))
                          if c.get("id") and c.get("id") not in locked]
                if ranked:
                    picks[side].append(ranked[0]["id"])
        return picks, skipped

    def _render_detail(self):
        """Order the ticked (or ★) scene(s), clip to the AOI, and load the Highlight
        Optimized Natural Color render from raw surface reflectance onto the map.

        This is the detail-preserving alternative to the free tile preview: it shells
        out to run_single.py --planet-render, which places a Planet order (uses quota)
        and renders the cube-root tone curve from the raw SR bands so bright terrain
        keeps its texture instead of clipping to white."""
        picks, skipped = self._detail_picks_by_side()
        if skipped:
            self._append_log(
                f"Render detail: skipping {len(skipped)} preview-only scene(s) your "
                f"Planet account can't download yet: {', '.join(skipped)}")
        if not picks["pre"] and not picks["post"]:
            if skipped:
                self._warn("None of the ticked scenes can be ordered yet: your Planet "
                           "account can't download them (marked 'preview only'). "
                           "Preview on map still shows them.")
            elif self._locked_ids():
                self._warn("No listed scene can be ordered yet: your Planet account "
                           "can't download any of them (marked 'preview only'). "
                           "Preview on map still shows them.")
            else:
                self._warn("Run Search first, then tick the scene(s) to render.")
            return
        aoi = self._aoi()
        if aoi is None:
            self._warn("Run Search first (need the AOI location).")
            return
        key = self._api_key()
        if not key:
            self._warn("Set a Planet API key (above) to order & render SR detail.")
            return
        base_out = self.dock.results_dir()     # this project's folder once it's saved
        out = os.path.join(base_out, "planet")
        launch = self.dock.pipeline_launch()  # opens Setup if it can't run
        if launch is None:
            return
        python, script, project = launch
        self._apply_key_to_env(key)
        os.makedirs(out, exist_ok=True)

        lat, lon, radius = aoi
        when = self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm")
        args = [
            "--lat", f"{lat:.6f}", "--lon", f"{lon:.6f}",
            "--datetime", when, "--radius-km", f"{radius:.2f}",
            "--prefer", "planet", "--planet-render", "--out", out,
        ] + self._tone_args()
        if self.toa_check.isChecked():
            args.append("--planet-toa")   # order DN + our TOA/haze instead of Planet SR
        if picks["pre"]:
            args += ["--pre-scene-ids", ",".join(picks["pre"])]
        if picks["post"]:
            args += ["--post-scene-ids", ",".join(picks["post"])]
        # Remember exactly what this render was for, so a later Re-tone reads the same
        # workdir even if the form has moved on since (event_id derives from --datetime).
        self._last_render = dict(lat=lat, lon=lon, radius=radius, when=when,
                                 event_id=None)
        # remember a label per side (built from our own search result) so the loaded
        # GeoTIFF layers get the same "PlanetScope before <date>" naming as the tiles
        self._detail_labels = {
            side: (self._label_for(side, ids[0]) if ids else None)
            for side, ids in picks.items()
        }
        # …and the acquisition date per side, so the loaded layers land in a folder
        # named for the pre/post dates (e.g. "Planet 7-20/7-21 HONC"). Kept across a
        # Re-tone (same scenes) so the tone switch only changes the product suffix.
        self._detail_dates = {
            side: (self._date_for(side, ids[0]) if ids else "")
            for side, ids in picks.items()
        }
        self._append_log(
            f"Render detail: ordering {len(picks['pre'])} pre + {len(picks['post'])} "
            f"post SR scene(s), clipping to the AOI, and rendering Highlight Optimized "
            f"Natural Color from the raw reflectance. This places a Planet order (uses "
            f"quota) and can take a few minutes…")
        # a fresh order supersedes any previous pending one (and its auto-resume state)
        self._pending = None
        self._autoresume_tries = 0
        if self._resume_timer.isActive():
            self._resume_timer.stop()
        self._busy(True)
        self.detail_btn.setEnabled(False)
        self.task = PipelineTask(python, script, project, args, out,
                                 result_name="render.json")
        self.task.logLine.connect(self._append_log)
        self.task.taskCompleted.connect(self._on_detail_done)
        self.task.taskTerminated.connect(self._on_detail_done)
        QgsApplication.taskManager().addTask(self.task)

    def _on_detail_done(self):
        self._busy(False)
        task, self.task = self.task, None
        result = getattr(task, "result", None)
        if not result:
            self._append_log("Render detail finished with no result.")
            if task is not None and not task.isCanceled():
                from .task import failure_message
                self._warn(failure_message("Render detail stopped without a result.",
                                           self.log.toPlainText()))
            # keep any prior pending order resumable (don't strand the button disabled)
            self._refresh_resume_btn()
            self._refresh_retone_btn()
            self._refresh_recall_combo()
            return
        for note in result.get("notes", []):
            self._append_log("note: " + note)
        # Say plainly which sides cost nothing, so it's obvious when a render was served
        # from the cache rather than bought again.
        reused = result.get("reused") or {}
        if reused:
            self._append_log(
                "  no quota spent — served from order(s) already paid for: "
                + ", ".join(f"{s} {o[:12]}" for s, o in reused.items()))
        # 'available' is present on recall runs; otherwise re-read the ledger so a
        # brand-new order joins the picker immediately.
        self._refresh_recall_combo(result.get("available"))
        # Which curve actually produced these GeoTIFFs. render.json records it, so a
        # stale combo selection can't mislabel the layers. The "natural" fallback is for
        # a render.json written before tone modes existed — those were always cube-root,
        # so it is NOT the current default leaking in here.
        tone = result.get("tone") or "natural"
        tone_word = {"knee": "rolloff", "natural": "natural",
                     "linear": "linear", "hdr": "HDR"}.get(tone, "natural")
        # Two rolloff renders of the same scene can now differ in their stretch as well
        # as their curve, so say which one this is in the layer name — otherwise a fitted
        # and an unfitted layer sit on the canvas under identical labels. A nonzero black
        # is scene-fitted on knee but a manual choice on linear (which never auto-fits).
        stretch = result.get("stretch") or {}
        if stretch.get("black"):
            kind = "stretch" if tone == "linear" else "fitted"
            tone_word += f", {kind} {stretch['black']:.2f}-{stretch.get('white', 0):.2f}"
        # DN/TOA render (--planet-toa) vs Planet SR: stamp it so a TOA layer is obvious
        # next to an SR one on the canvas. render.json carries the flag (set from the
        # actual product, so recall/re-tone of a TOA order are labelled too).
        toa = bool(result.get("toa"))
        if toa:
            tone_word += ", TOA"
        # Date the layers (and their folder) from the scenes render.json says were actually
        # composited, so a recall or re-tone still gets "PlanetScope before <date>" naming
        # even when we didn't launch it here (e.g. after a plugin reload cleared the labels
        # we cache at render time). The scene id carries the date, so no search is needed.
        scenes = result.get("scenes") or {}
        labels = dict(self._detail_labels or {})
        dates = dict(self._detail_dates or {})
        for s in ("pre", "post"):
            ids = scenes.get(s) or []
            if ids and not dates.get(s):
                d = self._date_from_id(ids[0])
                dates[s] = d
                labels.setdefault(
                    s, f"PlanetScope {'before' if s == 'pre' else 'after'} {d}".strip())
        product = {"knee": "Roll off", "natural": "HONC",
                   "linear": "None", "hdr": "HDR"}.get(tone, "HONC") + (" TOA" if toa else "")
        # radius the detail was rendered at (from _last_render); after a plugin reload
        # or recall that cache is gone, so fall back to the current search-AOI spinner.
        radius = (self._last_render or {}).get("radius", self.radius_spin.value())
        group = lg.name("Planet", lg.date_pair(dates.get("pre"), dates.get("post")),
                        lg.radius_tag(radius), product)
        # Add BESIDE what is already on the map — never clear it first. The SR layers
        # there are scenes already downloaded (paid for), and a render of other scenes
        # writes other files (run_single names each for its scenes, tone and product), so
        # every earlier render stays loaded. The only layer this replaces is one reading
        # the very file being loaded again (see _drop_layers_reading).
        loaded = 0
        # which scenes each rendered GeoTIFF shows, in the file and on its layer
        # (provenance.py): a multi-scene render is named by a hash render.json alone
        # resolves, and the next render overwrites render.json
        recs = {s: self._scene_records(scenes.get(s) or [], s) for s in ("pre", "post")}
        for side in ("pre", "post"):
            path = result.get(side)
            if not path or not os.path.exists(path):
                continue
            label = labels.get(side) \
                or f"PlanetScope {'before' if side == 'pre' else 'after'}"
            label += f" · SR detail ({tone_word})"
            provenance.stamp(path, recs[side])
            lyr = QgsRasterLayer(path, label)
            provenance.set_layer(lyr, recs[side])
            if lyr.isValid():
                self._drop_layers_reading(path)
                lg.add_to_group(lyr, group)
                self._detail_layers.append(lyr)
                loaded += 1
                self._append_log(f"  loaded {label}")
            else:
                self._append_log(f"  could not open the rendered {side} layer")
        # dBrightness change layer (post − pre albedo): only when both sides rendered
        # (run_single writes it into render.json in that case) and the user asked for it.
        # Same run folder as the RGB, styled to show only darkening (reuses the S2/Landsat
        # tab's ramp). Not counted in `loaded` — it's a change raster, not an SR-detail
        # tone layer — but kept like one: a later render or preview leaves it alone.
        dpath = result.get("dbright")
        if dpath and os.path.exists(dpath) and self.dbright_check.isChecked():
            dpair = lg.date_pair(dates.get("pre"), dates.get("post"))
            dlabel = "PlanetScope dBrightness" + (f" {dpair}" if dpair else "")
            provenance.stamp(dpath, recs["pre"] + recs["post"])
            dlyr = QgsRasterLayer(dpath, dlabel)
            provenance.set_layer(dlyr, recs["pre"] + recs["post"])
            if dlyr.isValid():
                self.dock._style_dbright(dlyr)
                self._drop_layers_reading(dpath)
                lg.add_to_group(dlyr, group)
                self._detail_layers.append(dlyr)
                self._append_log(f"  loaded {dlabel} (brightness decreases only)")
            else:
                self._append_log("  could not open the dBrightness layer")
        elif (self.dbright_check.isChecked() and not dpath
              and result.get("pre") and result.get("post")):
            # Both sides rendered and the user wanted dBrightness, but run_single refused
            # it — the two sides aren't the same product (SR vs TOA), so their brightness
            # difference wouldn't be comparable. Surface that rather than silently omitting
            # the layer (the exact reason is in the notes, already logged above).
            self.iface.messageBar().pushWarning(
                "PlanetScope", "dBrightness skipped: the before and after scenes aren't "
                "the same product (one SR, one TOA). Re-render both sides with the same "
                "'Raw TOA' setting to get a comparable brightness-change layer.")
        if loaded:
            # The render supersedes the free tile preview it was chosen from, so that goes
            # — tiles only; downloaded renders are never in _preview_layers. Only once
            # something loaded, so a failed render doesn't blank the preview as well.
            self._clear_preview_layers()
            self._preview_extent = None
            # The GeoTIFFs are clipped to the AOI box, so framing the AOI frames the
            # render exactly (no per-layer extent bookkeeping needed).
            self.zoom_btn.setEnabled(True)
            self._zoom_to_aoi()
            shown = {"knee": "Highlight rolloff",
                     "natural": "Highlight Optimized Natural Color",
                     "linear": "None (plain linear stretch)",
                     "hdr": "HDR (highlights only)"}.get(
                         tone, "Highlight Optimized Natural Color")
            other = "Natural Color" if tone == "knee" else "Highlight rolloff"
            self.iface.messageBar().pushInfo(
                "PlanetScope", f"Loaded {loaded} SR detail layer(s) — {shown}, "
                f"rendered from raw surface reflectance. Toggle before/after to "
                f"compare, or switch the tone curve and hit Re-tone to see {other} "
                f"on the same pixels (free).")
        elif not (result.get("pending") or {}).get("orders"):
            # nothing loaded AND nothing left processing -> a real failure
            self._warn("Render detail: no layer could be loaded (see the log).")
        # Capture any order still processing so the Resume button (or auto-resume) can
        # finish it later without re-ordering. render.json's 'pending' is {} when clear.
        pending = result.get("pending") or {}
        self._pending = pending if pending.get("orders") else None
        self._refresh_resume_btn()
        # clips are on disk now, so the free tone switch is available
        self._refresh_retone_btn()
        if self._has_pending():
            side_word = " & ".join(self._pending["orders"])
            self.iface.messageBar().pushInfo(
                "PlanetScope",
                f"A PlanetScope order ({side_word}) is still processing. It's saved "
                f"in your Planet Labs account — resume it (no re-order) to finish.")
            if self._autoresume_mode() == "auto15" and not self._resume_timer.isActive():
                self._arm_auto_resume()

    # ---------- recall orders already paid for (no order, no quota) ----------
    def _recall_aoi(self):
        """(lat, lon, radius_km) for a recall: the last search's AOI, else the form.

        Falling back to the form matters here — recalling imagery you already own
        shouldn't require running a search first, since the coordinates alone identify
        which event's orders to load."""
        aoi = self._aoi()
        if aoi is not None:
            return aoi
        try:
            return (float(self.lat_edit.text().strip()),
                    float(self.lon_edit.text().strip()),
                    float(self.radius_spin.value()))
        except (TypeError, ValueError):
            return None

    def _ledger(self):
        """The project's planet_cache module, or None.

        Imported straight into QGIS's Python — safe, unlike the imagery stack, because
        planet_cache is pure stdlib path/JSON bookkeeping. Loaded by explicit file path
        rather than via sys.path so it always tracks the pipeline folder in use (the
        plugin's own, or the advanced box's) instead of a stale copy from a previous
        one."""
        project = self.dock.pipeline_dir()
        path = os.path.join(project, "planet_cache.py")
        if not project or not os.path.exists(path):
            return None
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "_landslide_planet_cache", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        except Exception as e:
            self._append_log(f"could not read the Planet order cache: {e}")
            return None

    def _refresh_recall_combo(self, entries=None):
        """Fill 'Cached orders' with the orders already paid for, this AOI's first.

        Refreshed after a search — so you can see what this account already owns here
        BEFORE spending quota on Render detail — and after any render/recall, so a new
        order shows up straight away. `entries` comes from render.json's 'available'
        block when a run just produced one; otherwise the ledger is read directly.

        Orders whose delivered footprint COVERS the epicentre are listed first (the
        strict pc.entries(require_point=True) filter), so the picker answers "which
        paid-for orders actually image THIS event?" instead of the whole cumulative
        ledger. After them come orders that only overlap the search box, marked "misses
        epicentre": a strip that clipped one edge of the AOI is still this event's paid
        imagery, and Recall's own "newest per side" already loads such an order — hiding
        it here also disabled the Recall button whenever it was the only one. When no
        AOI is known yet (no lat/lon in the form, no prior search) there is nothing to
        filter on, so the entire ledger is shown. An order for a different location
        doesn't appear — set the form to that location to bring its orders into range."""
        combo = getattr(self, "recall_combo", None)
        if combo is None:
            return
        near = entries
        pc = self._ledger()
        if near is None:
            if pc is None:
                return
            aoi = self._recall_aoi()
            project = self.dock.project_edit.text().strip()
            # the OLD shared results folder, not this project's: orders made before the
            # shared cache existed can only be there (every order since lands in the
            # cache), and walking a project folder on a network drive from the GUI
            # thread would stall QGIS for nothing
            base_out = self.dock.shared_dir()
            try:
                # Pick up orders downloaded before the shared cache existed so they
                # appear in the picker too. Scoped to the output dirs, NOT the whole
                # project — this runs on the GUI thread and walking venv/ would stall it.
                # No tools folder set: nothing older to adopt (and joining "" would
                # scan a RELATIVE out/ wherever QGIS was launched from).
                legacy = ([os.path.join(project, "out"), os.path.join(project, "Output")]
                          if project else [])
                pc.adopt([base_out] + legacy, log=lambda *_: None)
                if aoi:
                    near = pc.entries(lat=aoi[0], lon=aoi[1], radius_km=aoi[2],
                                      require_point=True)
                    seen = {e.get("order_id") for e in near}
                    for e in pc.entries(lat=aoi[0], lon=aoi[1], radius_km=aoi[2]):
                        if e.get("order_id") not in seen:
                            near.append(dict(e, label=(e.get("label") or e.get(
                                "order_id") or "") + " · misses epicentre"))
                else:
                    near = pc.entries()
            except Exception as e:
                self._append_log(f"could not list cached Planet orders: {e}")
                return
        keep = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("Newest cached order per side", None)
        n = 0

        def _add(e):
            oid, side = e.get("order_id"), e.get("side")
            if not oid or side not in ("pre", "post"):
                return 0
            combo.addItem(e.get("label") or oid, (side, oid))
            return 1

        for e in near or []:
            n += _add(e)
        if keep is not None:
            idx = combo.findData(keep)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)
        combo.setEnabled(n > 0)
        self.recall_btn.setEnabled(n > 0 and self.task is None)
        return n

    def _recall_detail(self):
        """Load imagery ALREADY ORDERED for this event back onto the map via
        run_single.py --planet-recall. No search, no new order, no quota.

        Targets the AOI/date in the form (that is what identifies the event) and the
        order picked in 'Cached orders', if any — pinning one side still fills the
        other from the newest cached order, so you never lose a before/after pair by
        picking. Reuses _on_detail_done so a recalled render lands on the canvas
        exactly like a fresh one."""
        aoi = self._recall_aoi()
        if aoi is None:
            self._warn("Enter a valid latitude/longitude (or run Search) first — "
                       "Recall needs the location to know which orders to load.")
            return
        base_out = self.dock.results_dir()     # this project's folder once it's saved
        out = os.path.join(base_out, "planet")
        launch = self.dock.pipeline_launch()  # opens Setup if it can't run
        if launch is None:
            return
        python, script, project = launch
        # No key is required when the clips are still on disk, but pass one through if
        # we have it so a cached order whose files were deleted can be re-downloaded
        # (also free) instead of failing.
        self._apply_key_to_env(self._api_key())
        os.makedirs(out, exist_ok=True)

        lat, lon, radius = aoi
        when = self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm")
        args = [
            "--lat", f"{lat:.6f}", "--lon", f"{lon:.6f}",
            "--datetime", when, "--radius-km", f"{radius:.2f}",
            "--prefer", "planet", "--planet-recall", "--out", out,
        ] + self._tone_args()
        picked = self.recall_combo.currentData()
        if picked:
            side, oid = picked
            args += [f"--recall-{side}-order", oid]
        # a recalled order is what Re-tone should now target, same as a fresh render
        self._last_render = dict(lat=lat, lon=lon, radius=radius, when=when,
                                 event_id=None)
        # the recalled scenes need not be in the current search result, so let
        # _on_detail_done fall back to generic before/after labels — and clear the
        # stale date-pair too, or the recalled imagery is filed under the PREVIOUS
        # render's dates (its layer group name / folder come from _detail_dates).
        self._detail_labels = None
        self._detail_dates = None
        self._append_log(
            "Recall: loading PlanetScope scenes already ordered for this event"
            + (f" (order {picked[1][:12]})" if picked else "")
            + " — no search, no order, no quota…")
        self._busy(True)
        self.detail_btn.setEnabled(False)
        self.recall_btn.setEnabled(False)
        self.task = PipelineTask(python, script, project, args, out,
                                 result_name="render.json")
        self.task.logLine.connect(self._append_log)
        self.task.taskCompleted.connect(self._on_detail_done)
        self.task.taskTerminated.connect(self._on_detail_done)
        QgsApplication.taskManager().addTask(self.task)

    # ---------- resume a timed-out SR order (no re-order, no extra quota) ----------
    def _autoresume_mode(self):
        return self.settings.value("landslide/planet_autoresume", "off", type=str)

    # ---------- tone curve (free re-render of an SR detail already on disk) ----------
    def _tone_mode(self):
        return self.tone_combo.currentData() or "knee"

    def _tone_label(self):
        return self.tone_combo.currentText()

    def _tone_args(self):
        """The render-appearance arguments for run_single.py, as a list.

        One helper for all four paths that render (Render detail, Re-tone, Recall,
        Resume) because they must agree: a tone or stretch setting that reached only
        some of them would leave the layer on the canvas silently disagreeing with the
        controls that claim to describe it. Either spin box set above 0 is passed
        through and takes the stretch under manual control (run_single then skips the
        auto-stretch on its own, so the flags don't need to be mutually exclusive here)."""
        args = ["--planet-tone", self._tone_mode()]
        if not self.autostretch_check.isChecked():
            args.append("--planet-no-auto-stretch")
        # Off -> render with contrast 1.0 (identity); on -> omit so run_single keeps the
        # default 1.15 and the output stays byte-identical. Harmless for the None curve,
        # which ignores contrast either way.
        if not self.contrast_check.isChecked():
            args += ["--planet-contrast", "1.0"]
        if self.white_spin.value() > 0:
            args += ["--planet-white", f"{self.white_spin.value():.4f}"]
        if self.black_spin.value() > 0:
            args += ["--planet-black", f"{self.black_spin.value():.4f}"]
        return args

    def _sync_tone_controls(self):
        """Grey out the controls that do nothing for the selected curve. The None (linear)
        mode adds no contrast and never auto-fits, so its Contrast and Auto-stretch boxes
        would be misleading if left live; Manual stretch stays enabled, since linear
        honours it."""
        shaped = self._tone_mode() != "linear"
        self.contrast_check.setEnabled(shaped)
        self.autostretch_check.setEnabled(shaped)

    def _on_tone_changed(self, *_):
        """Remember the choice, and nudge toward the free re-render rather than letting
        the selection silently disagree with what's on the canvas."""
        self.settings.setValue("landslide/planet_tone", self._tone_mode())
        self.settings.setValue("landslide/planet_autostretch",
                               self.autostretch_check.isChecked())
        self.settings.setValue("landslide/planet_contrast_scurve",
                               self.contrast_check.isChecked())
        self.settings.setValue("landslide/planet_white", self.white_spin.value())
        self.settings.setValue("landslide/planet_black", self.black_spin.value())
        self._sync_tone_controls()
        if self._last_render and self.task is None:
            self._append_log(
                f"Tone curve set to '{self._tone_label()}' — click Re-tone to re-render "
                f"the loaded scene with it (free), or Render detail for a new scene.")

    def _refresh_retone_btn(self):
        """Re-tone needs a previous render to read clips from, and no running task."""
        if not hasattr(self, "retone_btn"):
            return
        self.retone_btn.setEnabled(bool(self._last_render) and self.task is None)

    def _retone_detail(self):
        """Re-render the last SR detail with the selected tone curve via run_single.py
        --planet-retone: reads the clips already downloaded under
        <out>/planet_render/<event_id>. No order, no quota, no network.

        Targets the AOI/date the render actually used (self._last_render) rather than
        the current form, for the same reason _resume_detail does — the user may have
        moved the form on since. Reuses _on_detail_done so the result loads exactly like
        a fresh render."""
        last = self._last_render
        if not last:
            self._warn("Run 'Render detail' once first — Re-tone re-renders the "
                       "surface-reflectance clips that render leaves on disk.")
            return
        base_out = self.dock.results_dir()     # this project's folder once it's saved
        out = os.path.join(base_out, "planet")
        launch = self.dock.pipeline_launch()  # opens Setup if it can't run
        if launch is None:
            return
        python, script, project = launch
        args = [
            "--lat", f"{last['lat']:.6f}", "--lon", f"{last['lon']:.6f}",
            "--datetime", last["when"], "--radius-km", f"{last['radius']:.2f}",
            "--prefer", "planet", "--planet-retone", "--out", out,
        ] + self._tone_args()
        if last.get("event_id"):
            args += ["--event-id", str(last["event_id"])]
        self._append_log(
            f"Re-tone: re-rendering the downloaded SR clips as '{self._tone_label()}' "
            f"— no order, no quota…")
        self._busy(True)
        self.detail_btn.setEnabled(False)
        self.retone_btn.setEnabled(False)
        # No API key needed: --planet-retone never constructs a Planet client.
        self.task = PipelineTask(python, script, project, args, out,
                                 result_name="render.json")
        self.task.logLine.connect(self._append_log)
        self.task.taskCompleted.connect(self._on_detail_done)
        self.task.taskTerminated.connect(self._on_detail_done)
        QgsApplication.taskManager().addTask(self.task)

    def _has_pending(self):
        return bool((self._pending or {}).get("orders"))

    def _refresh_resume_btn(self):
        """Enable Resume only when an order is pending, resume isn't switched off, and
        no task is already running."""
        if not hasattr(self, "resume_btn"):
            return
        self.resume_btn.setEnabled(
            self._has_pending() and self._autoresume_mode() != "off"
            and self.task is None)

    def _on_autoresume_changed(self, *_):
        mode = self.autoresume_combo.currentData() or "off"
        self.settings.setValue("landslide/planet_autoresume", mode)
        # switching away from auto disarms a waiting timer; switching to auto with an
        # order already pending arms one
        if mode != "auto15" and self._resume_timer.isActive():
            self._resume_timer.stop()
        elif (mode == "auto15" and self._has_pending() and self.task is None
              and not self._resume_timer.isActive()):
            self._arm_auto_resume()
        self._refresh_resume_btn()

    def _arm_auto_resume(self):
        self._append_log(
            "Auto-resume: the pending PlanetScope order will be downloaded in 15 min "
            "(no re-order). Click 'Resume order' to do it sooner.")
        self._resume_timer.start(_AUTO_RESUME_MS)

    def _auto_resume_fire(self):
        if (self._autoresume_mode() != "auto15" or not self._has_pending()
                or self.task is not None):
            return
        if self._autoresume_tries >= _MAX_AUTO_RESUME:
            self._append_log(
                "Auto-resume: still not ready after several tries — click 'Resume "
                "pending order' to keep waiting on it.")
            return
        self._autoresume_tries += 1
        self._append_log(f"Auto-resume: downloading the pending order "
                         f"(attempt {self._autoresume_tries})…")
        self._resume_detail()

    def _resume_detail(self):
        """Finish the pending order via run_single.py --planet-resume: download the
        already-placed order, composite, and load it — no new order, no extra quota.

        Resumes against the AOI the order was PLACED for (persisted in render.json's
        pending block), not the current form, since the user may have changed the
        form since. Reuses _on_detail_done to load the result exactly like a render."""
        pending = self._pending or {}
        orders = pending.get("orders") or {}
        if not orders:
            self._warn("No pending PlanetScope order to resume.")
            return
        lat, lon = pending.get("lat"), pending.get("lon")
        radius, event_id = pending.get("radius_km"), pending.get("event_id")
        if lat is None or lon is None or radius is None:
            self._warn("Pending order is missing its AOI — re-run Render detail.")
            return
        key = self._api_key()
        if not key:
            self._warn("Set a Planet API key (above) to resume the order.")
            return
        base_out = self.dock.results_dir()     # this project's folder once it's saved
        out = os.path.join(base_out, "planet")
        launch = self.dock.pipeline_launch()  # opens Setup if it can't run
        if launch is None:
            return
        python, script, project = launch
        self._apply_key_to_env(key)
        os.makedirs(out, exist_ok=True)

        when = self.dt_edit.dateTime().toString("yyyy-MM-dd HH:mm")
        args = [
            "--lat", f"{float(lat):.6f}", "--lon", f"{float(lon):.6f}",
            "--datetime", when, "--radius-km", f"{float(radius):.2f}",
            "--prefer", "planet", "--planet-resume", "--out", out,
        ]
        args += self._tone_args()
        if event_id:
            args += ["--event-id", str(event_id)]
        if orders.get("pre"):
            args += ["--resume-pre-order", orders["pre"]]
        if orders.get("post"):
            args += ["--resume-post-order", orders["post"]]
        # a resumed order is now the thing Re-tone should target (see _render_detail)
        self._last_render = dict(lat=float(lat), lon=float(lon), radius=float(radius),
                                 when=when, event_id=event_id)
        if self._resume_timer.isActive():
            self._resume_timer.stop()
        self._append_log(
            f"Resume pending order: downloading the already-placed SR order(s) "
            f"({' & '.join(orders)}) and rendering — no new order, no extra quota…")
        self._busy(True)
        self.detail_btn.setEnabled(False)
        self.resume_btn.setEnabled(False)
        self.task = PipelineTask(python, script, project, args, out,
                                 result_name="render.json")
        self.task.logLine.connect(self._append_log)
        self.task.taskCompleted.connect(self._on_detail_done)
        self.task.taskTerminated.connect(self._on_detail_done)
        QgsApplication.taskManager().addTask(self.task)

    def _scene_records(self, ids, side=""):
        """What a layer made from these PlanetScope scenes shows (provenance.py):
        each scene's side and time from this tab's search, else from its ID."""
        from . import scene_manifest as sm
        search = self._search_result or {}
        line = sm._tab_search(search, cloud=True) if search else ""
        out = []
        for sid in ids or ():
            c = provenance.candidate(search, sid)
            out.append(provenance.scene(sid, side or provenance.side_in(search, sid),
                                        c.get("date") or "", search=line if c else "",
                                        source="PlanetScope"))
        return out

    def _add_tile_layer(self, name, tile_hash, ids=()):
        # Build the XYZ datasource URI exactly like Planet's own qgis-planet-plugin
        # (planet_api/p_client.tile_service_url + pe_utils.tile_service_data_src_uri):
        # a RAW, unencoded tile URL placed last, with {z}/{x}/{y} kept as literal
        # braces. Percent-encoding the whole URL (quote(url)) yields a layer that is
        # 'valid' but renders NOTHING — verified against the QGIS 3.44 wms/xyz provider
        # (raw url -> tiles draw, encoded url -> blank). A random tiles{0-3} shard
        # spreads the tile requests the way Planet Explorer does.
        #
        # Clipped to the search box (_clip_preview), the way the Maxar tab clips its
        # streams: QGIS then fetches and draws tiles only inside the AOI.
        #
        # And NO api_key in the url. QGIS saves every layer source into the project,
        # so a key here sat in plain text in 22 of the 61 projects on the shared drive.
        # Planet doesn't need it: the tile hash is the credential. Tiles came back
        # byte-identical with no key, a bogus key and the real one (checked live
        # 2026-10-13); only the POST in _request_tile_layer is authenticated. If Planet
        # ever starts refusing keyless tiles, send the key as a request header (a
        # QgsNetworkAccessManager request preprocessor), never back in this uri.
        tile_url = TILE_XYZ_URL.format(shard=random.randint(0, 3), hash=tile_hash)
        uri = f"type=xyz&crs=EPSG:3857&format=&url={tile_url}"
        lyr = QgsRasterLayer(uri, name, "wms")
        if not lyr.isValid():
            self._append_log(f"    could not build the tile layer for {name}")
            return
        # A tile stream leaves no file, and its url names only a tile hash: the
        # layer is the one place to say which scenes it shows. Without it the
        # metadata CSV of a figure made from previews was empty (2026-06-15).
        side = "pre" if " before " in f" {name} " else "post" if " after " in f" {name} " else ""
        provenance.set_layer(lyr, self._scene_records(ids, side))
        self._clip_preview(lyr)
        lg.add_to_group(lyr, self._preview_group)
        self._preview_layers.append(lyr)
        self._append_log(f"    added: {name}")

    # ---------- tile previews clipped to the search box ----------
    # An XYZ layer's extent is the whole world, so a preview streamed every Planet
    # tile in view: the whole ~32 x 20 km scene, and more whenever the view went past
    # it. Setting the layer's extent to the search box makes QGIS request and draw
    # tiles only inside it (measured for the Maxar streams, and for this uri in
    # tests/test_planet_preview_clip.py). The box must be in the layer's own CRS
    # (EPSG:3857), not lon/lat. QGIS keeps the extent in memory only: a reopened
    # project starts at the whole world again, and so does QGIS 4's reload() (F5,
    # View > Refresh), with no signal. So the box is stored on the layer and put back
    # on project read and at the start of every canvas render (_reclip_previews).
    def _clip_preview(self, lyr):
        """Clip a tile preview to this tab's search box and store the box on it.
        No search AOI -> left unclipped (the whole world, as before)."""
        bbox = self._aoi_bbox()
        if bbox is None:
            return None
        try:
            rect = QgsCoordinateTransform(
                QgsCoordinateReferenceSystem("EPSG:4326"), lyr.crs(),
                QgsProject.instance()).transformBoundingBox(QgsRectangle(*bbox))
        except Exception:
            return None
        if rect.isEmpty():
            return None
        lyr.setCustomProperty(CLIP_PROP, ",".join(repr(v) for v in (
            rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())))
        lyr.setExtent(rect)
        return rect

    @staticmethod
    def _stored_clip(lyr):
        """The box _clip_preview stored on ``lyr`` (layer CRS), or None."""
        try:
            x0, y0, x1, y1 = (float(v) for v in
                              str(lyr.customProperty(CLIP_PROP, "")).split(","))
        except (ValueError, RuntimeError):
            return None
        rect = QgsRectangle(x0, y0, x1, y1)
        return None if rect.isEmpty() else rect

    @classmethod
    def _reapply_clip(cls, lyr):
        """Put the stored box back on a preview that lost it. True when it had to."""
        rect = cls._stored_clip(lyr)
        if rect is None:
            return False
        try:
            cur = lyr.extent()
            if all(abs(a - b) < 0.01 for a, b in (
                    (cur.xMinimum(), rect.xMinimum()), (cur.yMinimum(), rect.yMinimum()),
                    (cur.xMaximum(), rect.xMaximum()), (cur.yMaximum(), rect.yMaximum()))):
                return False
            lyr.setExtent(rect)
        except (RuntimeError, AttributeError):          # a deleted layer
            return False
        return True

    def _reclip_previews(self, *_):
        """Re-clip every clipped tile preview in the project, this session's or a
        reopened project's, and redraw the ones that had lost their box. On
        renderStarting the render that just started is replaced, so its whole-world
        tile requests are cancelled."""
        try:
            layers = list(QgsProject.instance().mapLayers().values())
        except RuntimeError:
            return
        for lyr in layers:
            try:
                if lyr.customProperty(CLIP_PROP, None) is None:
                    continue
                if self._reapply_clip(lyr):
                    lyr.triggerRepaint()
            except RuntimeError:
                continue

    def _grow_preview_extent(self, bounds):
        """Union a scene's [w, s, e, n] footprint, cut to the search box the tiles
        are clipped to, into the preview zoom extent."""
        if not bounds or len(bounds) != 4:
            return
        try:
            rect = QgsRectangle(float(bounds[0]), float(bounds[1]),
                                float(bounds[2]), float(bounds[3]))
        except (TypeError, ValueError):
            return
        bbox = self._aoi_bbox()
        if bbox is not None:
            cut = rect.intersect(QgsRectangle(*bbox))
            if not cut.isEmpty():
                rect = cut
        if self._preview_extent is None:
            self._preview_extent = rect
        else:
            self._preview_extent.combineExtentWith(rect)

    def _clear_preview_layers(self):
        """Take the free tile previews off the map — and only those.

        The SR detail layers are downloaded, paid-for renders. They are tracked apart,
        in _detail_layers, precisely so that a new Preview on map (or the render that
        supersedes a preview) can never remove them."""
        for lyr in self._preview_layers:
            lg.remove_layer(lyr)
        self._preview_layers = []
        if hasattr(self, "zoom_btn"):
            # still something to frame while downloaded renders remain
            self.zoom_btn.setEnabled(bool(self._live_detail_layers()))

    def _live_detail_layers(self):
        """_detail_layers minus any since removed from the project (by hand, or by
        _drop_layers_reading); the list is pruned to match."""
        project = QgsProject.instance()
        live = []
        for lyr in self._detail_layers:
            try:
                if project.mapLayer(lyr.id()) is not None:
                    live.append(lyr)
            except RuntimeError:          # the layer's C++ object is already gone
                pass
        self._detail_layers = live
        return live

    def _drop_layers_reading(self, path):
        """Remove any layer already showing exactly the file `path`, before it loads again.

        Only a render of the SAME scenes with the same tone and product writes the same
        file — a Re-tone with a new stretch, or a Recall/Resume of an order already on
        the map — and that write has just replaced the pixels under the old layer, so it
        is a stale copy of the layer about to be added, not a different scene. Every
        other layer, every other downloaded scene included, is left alone. Searches the
        whole project rather than _detail_layers, so a copy loaded before a plugin
        reload, or saved in the project, is caught too."""
        target = os.path.normcase(os.path.realpath(path))
        for lyr in list(QgsProject.instance().mapLayers().values()):
            try:
                if lyr.providerType() != "gdal":
                    continue
                src = lyr.source().split("|")[0]
                name = lyr.name()
            except (RuntimeError, AttributeError):
                continue
            if src and os.path.normcase(os.path.realpath(src)) == target:
                lg.remove_layer(lyr)
                self._append_log(f"  replaced the earlier copy of {name} "
                                 f"(same scenes, same file)")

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
        clicking a row isolates its strip instead of the full overlapping pile."""
        self._clear_footprints()
        result = self._search_result
        if not result:
            return
        sel = self._selected_ids()
        for side, outline in (("pre", "0,90,200"), ("post", "0,150,60")):
            cands = [c for c in result.get(side, []) if c.get("geometry")
                     and (not sel or c.get("id") in sel)]
            if not cands:
                continue
            lyr = QgsVectorLayer("Polygon?crs=EPSG:4326",
                                 f"PlanetScope footprints — {side}", "memory")
            pr = lyr.dataProvider()
            pr.addAttributes([
                QgsField("scene_id", QMetaType.Type.QString),
                QgsField("date", QMetaType.Type.QString),
                QgsField("gap_days", QMetaType.Type.Int),
                QgsField("cloud_pct", QMetaType.Type.Double),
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
                                 c.get("cloud_pct")])
                feats.append(f)
            if not feats:
                continue
            pr.addFeatures(feats)
            lyr.updateExtents()
            sym = QgsFillSymbol.createSimple({
                "style": "no", "outline_color": outline, "outline_width": "0.6"})
            lyr.renderer().setSymbol(sym)
            QgsProject.instance().addMapLayer(lyr)
            self._footprint_layers.append(lyr)

    # ---------- misc ----------
    def _aoi(self):
        """(lat, lon, radius_km) from the last search result, else the last render's
        AOI, else None.

        Recall / re-tone / resume set _last_render but run no search, so without the
        fallback _search_result is None and the imagery just loaded can't be framed
        (_zoom_to_aoi / 'Zoom to scene' would do nothing)."""
        result = self._search_result or {}
        try:
            return (float(result.get("lat")), float(result.get("lon")),
                    float(result.get("params", {}).get("radius_km")))
        except (TypeError, ValueError):
            pass
        last = self._last_render
        if last:
            try:
                return (float(last["lat"]), float(last["lon"]), float(last["radius"]))
            except (TypeError, ValueError, KeyError):
                pass
        return None

    def _zoom_to_preview(self):
        """Frame the previewed scene footprint(s); fall back to the AOI box."""
        if self._preview_extent is not None:
            self._zoom_to_rect(self._preview_extent)
        else:
            self._zoom_to_aoi()

    def _zoom_to_aoi(self):
        aoi = self._aoi()
        if aoi is None:
            return
        lat, lon, radius = aoi
        dlat = radius / 111.32
        dlon = radius / (111.32 * math.cos(math.radians(lat)))
        self._zoom_to_rect(QgsRectangle(lon - dlon, lat - dlat, lon + dlon, lat + dlat))

    def _zoom_to_rect(self, rect):
        """Zoom the canvas to an EPSG:4326 rectangle, reprojected to the canvas CRS."""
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

    def _busy(self, on):
        self.progress.setVisible(on)
        self.search_btn.setEnabled(not on)
        self.cancel_btn.setEnabled(on)
        have = bool(self._search_result and
                    (self._search_result.get("pre") or
                     self._search_result.get("post")))
        self.map_preview_btn.setEnabled((not on) and have)
        self.detail_btn.setEnabled((not on) and have)
        if on:
            self.resume_btn.setEnabled(False)
            if hasattr(self, "retone_btn"):
                self.retone_btn.setEnabled(False)
            if hasattr(self, "recall_btn"):
                self.recall_btn.setEnabled(False)
        else:
            self._refresh_resume_btn()
            self._refresh_retone_btn()
            # Recall depends only on the ledger, not on a search — enable it whenever
            # this location has a cached order to load.
            if hasattr(self, "recall_btn"):
                self.recall_btn.setEnabled(bool(getattr(self, "recall_combo", None))
                                           and self.recall_combo.count() > 1)

    def _append_log(self, line):
        self.log.appendPlainText(line)

    def _warn(self, text):
        self.iface.messageBar().pushWarning("PlanetScope", text)

    def teardown(self):
        if getattr(self, "_resume_timer", None) is not None:
            self._resume_timer.stop()
        for signal, slot in getattr(self, "_clip_signals", []):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._clip_signals = []
        for attr in ("_preview_reply", "_login_reply"):
            reply = getattr(self, attr, None)
            if reply is not None:
                try:
                    reply.abort()
                except RuntimeError:
                    pass
                setattr(self, attr, None)
        for reply in self._tile_replies + self._gallery_replies:
            try:
                reply.abort()
            except RuntimeError:
                pass
        self._tile_replies = []
        self._gallery_replies = []
        if self.task is not None:
            self.task.cancel()
