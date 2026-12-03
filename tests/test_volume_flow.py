"""The Volume tab, driven the way it is used: one slide, two outlines, one Measure.

Run with tests/run_all.sh, or directly with QGIS's bundled python:
    /Applications/QGIS-LTR.app/Contents/Frameworks/bin/python3 tests/test_volume_flow.py

The tab was rebuilt (2026-10-23) around how it is actually used: the outlines
are drawn here, one slide per project. Since 2026-11-04 its volume is Larsen et
al. (2010) — area × thickness is parked at parked/thickness/ — and the source
low and high outlines sit beside total and best in the Outlines box, each giving
its own Larsen volume. So:

  * the sections run in working order — Outlines, Settings, Measure, Volumes,
    Centerline & drop, then Write to layer / Copy results — with the results
    table and log collapsed below (the Verdict box went on 2026-10-30);
  * one Measure runs Larsen on every source outline and records the row (no
    "Add to results"); re-measuring the same slide replaces its row and keeps
    its centerline;
  * Write to layer stamps everything onto the TOTAL outline;
  * the explanatory text sits behind one "? Help" toggle, remembered per user;
  * the Fit combo, ∫Δh, DEM differencing and area × thickness are gone.
"""
import os, sys
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "qgis_plugin")
sys.path.insert(0, PKG)

from qgis.core import (QgsApplication, QgsProject, QgsVectorLayer, QgsFeature,
                       QgsGeometry, QgsSettings)
QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], True); app.initQgis()
from qgis.PyQt.QtWidgets import QMainWindow, QWidget
from qgis.PyQt.QtCore import QObject
from qgis.gui import QgsCollapsibleGroupBox

OK = FAIL = 0


def check(msg, cond):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ok   {msg}")
    else:
        FAIL += 1
        print(f"  FAIL {msg}")


class FakeBar(QObject):
    def pushMessage(s, *a, **k): pass
    def pushInfo(s, *a): pass
    def pushWarning(s, *a): pass
    def pushCritical(s, *a): pass
class FakeCanvas(QWidget):
    def mapSettings(s):
        from qgis.core import QgsMapSettings
        return QgsMapSettings()
    def mapTool(s): return None
    def setMapTool(s, t): pass
    def unsetMapTool(s, t): pass
class FakeIface(QObject):
    def __init__(s):
        super().__init__(); s._bar = FakeBar(); s._c = FakeCanvas(); s._w = QMainWindow()
        s.active = None
    def messageBar(s): return s._bar
    def mapCanvas(s): return s._c
    def mainWindow(s): return s._w
    def addDockWidget(s, *a): pass
    def removeDockWidget(s, *a): pass
    def activeLayer(s): return s.active
    def setActiveLayer(s, l): s.active = l


from landslide_groundtruth import volume_tab as VT
from landslide_groundtruth import volume_calc as VC
_help_before = QgsSettings().value(VT.HELP_SETTING, None)


def _restore():
    s = QgsSettings()
    if _help_before is None:
        s.remove(VT.HELP_SETTING)
    else:
        s.setValue(VT.HELP_SETTING, _help_before)


import atexit
atexit.register(_restore)
QgsSettings().setValue(VT.HELP_SETTING, False)

from landslide_groundtruth.dock import LandslideDock
dock = LandslideDock(FakeIface())
# Draw centerline writes gpkg_files/<Event ID>_centerline.gpkg into the results
# folder — a throwaway one here, never a real project or the Documents folder.
import tempfile
RESULTS = tempfile.mkdtemp(prefix="volume flow ")
dock.results_dir = lambda: RESULTS
vol = dock.volume_tab
project = QgsProject.instance()
project.clear()
dock.project_state._restore_now()

print("=== the sections run in working order ===")
# each box sits in its step-tinted frame, and the FRAME is what the tab lays out
boxes = [w for w in vol.findChildren(QgsCollapsibleGroupBox)
         if w.parent().parent() is vol]
frames = [b.parent() for b in boxes]
titles = [b.title() for b in boxes]
print("  ", " → ".join(titles))
check("Outlines, Settings, Volumes, Centerline, Figure details, Results, Log — no Verdict box",
      titles == ["Outlines", "Settings", "Volumes", "Centerline && elevation drop",
                 "Figure details (3D web viewer / PNG)", "Results table", "Log"])
check("Figure details is the 3D viewer's own box, shown here, and its fields stay viewer3d/det_*",
      boxes[4].isAncestorOf(dock.viewer3d_tab.det_volume)
      and boxes[4].isAncestorOf(dock.viewer3d_tab.pull_vol_btn)
      and not dock.viewer3d_tab.isAncestorOf(dock.viewer3d_tab.det_volume)
      and any(k == "viewer3d/det_volume" for k, _w in dock.project_state._widgets))
check("no Verdict widgets are left on the tab",
      not any(hasattr(vol, a) for a in ("verdict_combo", "analyst_edit",
                                        "verdict_note", "verdict_summary")))
wi = vol.layout().indexOf(vol.write_btn.parentWidget())
check("Write to layer / Copy results sit between Centerline and the results table",
      vol.copy_btn.parentWidget() is vol.write_btn.parentWidget()
      and vol.layout().indexOf(frames[3]) < wi < vol.layout().indexOf(frames[4]))
order = [vol.layout().indexOf(w) for w in frames]
mi = vol.layout().indexOf(vol.measure_btn.parentWidget())
check("Measure sits between Settings and Volumes",
      order[1] < mi < order[2])
check("results table and log start collapsed; the working sections open",
      all(b.isCollapsed() for b in boxes[4:])      # figure details too
      and not any(b.isCollapsed() for b in boxes[:4]))
check("the material setting is ABOVE Measure (it used to sit below the answer)",
      vol.layout().indexOf(frames[1]) < mi
      and boxes[1].isAncestorOf(vol.material_combo))
check("no area × thickness widgets are left on the tab",
      not any(hasattr(vol, a) for a in ("thick_best_edit", "thick_low_edit",
                                        "thick_high_edit", "_thick_setting_combo",
                                        "_thick_note_lbl", "vol_thick_out")))
check("source low and high sit in the Outlines box itself, not a collapsed box",
      boxes[0].isAncestorOf(vol._low_combo) and boxes[0].isAncestorOf(vol._high_combo)
      and not boxes[0].findChildren(QgsCollapsibleGroupBox)
      and vol._low_combo.isVisibleTo(vol) and vol._high_combo.isVisibleTo(vol))
check("no Fit combo, no ∫Δh or DEM-differencing widgets, no Add-to-results",
      not any(hasattr(vol, a) for a in ("fit_combo", "_ddem_combo", "_pre_dem_combo",
                                        "diff_btn", "add_btn", "_layer_combo")))

print("\n=== every box on every tab is tinted for its workflow step ===")
from qgis.gui import QgsCollapsibleGroupBox as _Box
from qgis.PyQt.QtWidgets import QToolButton
from landslide_groundtruth import step_box as _SB, theme as _TH
def _step_of(w):
    p = w.parentWidget()
    while p is not None:
        if isinstance(p, _SB.StepFrame):
            return p.step
        p = p.parentWidget()
    return None
_inner = dock.widget().widget() if hasattr(dock.widget(), "widget") else dock.widget()
_boxes = _inner.findChildren(_Box)
_bare = [b.title() for b in _boxes if _step_of(b) is None]
check(f"all {len(_boxes)} collapsible boxes sit in a step frame (untinted: {_bare})",
      len(_boxes) >= 30 and not _bare)
check("every step colour is in use",
      {_step_of(b) for b in _boxes} == set(_TH.STEPS))
for _attr in ("planet_tab", "gegd_tab", "sar_tab", "viewer3d_tab", "volume_tab"):
    _tab = getattr(dock, _attr)
    check(f"{_attr}: has a ? Help button",
          any(b.text() == "? Help" for b in _tab.findChildren(QToolButton)))
_gal = [b for b in _boxes if b.title().startswith(("Quicklook gallery", "Scene preview"))]
check(f"galleries and scene previews are collapsible ({len(_gal)} boxes: S2, Planet, SAR)",
      len(_gal) == 6)
check("the SAR change detector defaults to Log-ratio alone",
      [k for k, c in dock.sar_tab.cd_product_checks.items() if c.isChecked()] == ["logratio"])

print("\n=== explanatory text behind one toggle ===")
check(f"the tab registers its prose ({len(vol._help_labels)} labels)",
      len(vol._help_labels) >= 4)
check("off: every help label hidden", not any(l.isVisibleTo(vol) for l in vol._help_labels))
vol._help_btn.setChecked(True)
check("on: every help label shown", all(l.isVisibleTo(vol) for l in vol._help_labels
                                        if l.parentWidget().isVisibleTo(vol)))
check("remembered per user, in QgsSettings", VT._truthy(QgsSettings().value(VT.HELP_SETTING)))
check("not in the project file",
      not [k for k, _w in dock.project_state._widgets if "help" in k])
vol._help_btn.setChecked(False)
check("live warnings are not help text", vol.vol_warn_lbl not in vol._help_labels
      and vol.role_lbl not in vol._help_labels)

print("\n=== the slide is named for the event ===")
from qgis.PyQt.QtCore import QDateTime, Qt
from landslide_groundtruth import project_state as PS


def _origin(iso):
    dock.det_time_edit.setDateTime(QDateTime.fromString(iso, "yyyy-MM-dd HH:mm:ss"))


from qgis.PyQt.QtTest import QTest


def _type(text):
    """Into the Slide field as a person does: select all, then type over it."""
    vol.name_edit.selectAll()
    QTest.keyClick(vol.name_edit, Qt.Key.Key_Backspace)
    if text:
        QTest.keyClicks(vol.name_edit, text)


check(f"a new project's slide is the Event ID, not “slide 1” ({vol.name_edit.text()!r})",
      vol.name_edit.text() == dock.det_id_edit.text() != "")
_origin("2026-08-08 13:00:00")
check("changing the origin time renames the slide with the Event ID",
      vol.name_edit.text() == "20260808_1300")
_type("Iliamna")
_origin("2026-08-08 13:01:00")
check("a name typed by hand is kept when the Event ID changes",
      vol.name_edit.text() == "Iliamna")
_type("")
check("cleared by hand it stays blank while you type (not refilled)",
      vol.name_edit.text() == "")
check("left blank, the Event ID is used (and shown as the placeholder)",
      vol._slide_name() == "20260808_1301"
      and vol.name_edit.placeholderText() == "20260808_1301")
_origin("2026-08-08 13:00:00")
check("a blank field takes the next Event ID", vol.name_edit.text() == "20260808_1300")


def _open_saved(name):
    """A project saved with origin 2026-07-01 10:20 UTC and this Slide name."""
    project.writeEntry(PS.SCOPE, "det_time_edit", "2026-07-01T10:20:00")
    project.writeEntry(PS.SCOPE, "volume/name_edit", name)
    dock.project_state._restore_now()
    return vol.name_edit.text()


# The Detection box is restored BEFORE the Slide field, so the saved name lands
# last; following only "the previous ID" left these stuck on it.
got = _open_saved("slide 1")
check(f"a project saved under the old “slide 1” opens on its Event ID ({got!r})",
      got == "20260701_1020" == dock.det_id_edit.text())
got = _open_saved("20261202_1100")       # the minute the dock was opened, saved
check(f"a project saved under a stale Event ID opens on its own ({got!r})",
      got == "20260701_1020")
got = _open_saved("Iliamna")
check(f"a project saved under a name of its own keeps it ({got!r})", got == "Iliamna")
for _k in ("det_time_edit", "volume/name_edit"):
    project.removeEntry(PS.SCOPE, _k)
dock.project_state._restore_now()          # no plugin state: File > New
check("a project without plugin state is back on the Event ID",
      vol.name_edit.text() == dock.det_id_edit.text() != "slide 1")


def poly(name, wkt):
    lyr = QgsVectorLayer("Polygon?crs=EPSG:3338", name, "memory")
    f = QgsFeature(); f.setGeometry(QgsGeometry.fromWkt(wkt))
    lyr.dataProvider().addFeatures([f])
    project.addMapLayer(lyr)
    return lyr


print("\n=== the outlines are matched by name and read live ===")
total = poly("Total Area", "POLYGON((0 1000000, 1000 1000000, 1000 1001000, "
                           "0 1001000, 0 1000000))")              # 1 km²
source = poly("Source Area (best)", "POLYGON((300 1000750, 700 1000750, "
                                    "700 1001000, 300 1001000, 300 1000750))")  # 0.1 km²
check("Total Area → total, Source Area (best) → best",
      vol._role_layer("total") is total and vol._role_layer("best") is source)
check(f"the readout shows both areas ({vol.role_lbl.text()!r})",
      "TOTAL 1 km²" in vol.role_lbl.text() and "src best 0.1 km²" in vol.role_lbl.text())

print("\n=== one Measure: Larsen et al., one row ===")
vol.name_edit.setText("Test slide")
vol._measure()
c = vol._current
want = VC.volume_source(1.0e5, material="bedrock")[0]
check(f"Larsen on the 0.1 km² scar: {c and c['v_larsen']:.4g} m³ "
      f"({c['v_larsen_lo']:.3g}–{c['v_larsen_hi']:.3g})",
      c is not None and abs(c["v_larsen"] - want) / want < 0.01
      and c["v_larsen_lo"] < c["v_larsen"] < c["v_larsen_hi"]
      and abs(c["larsen_area_m2"] - 1.0e5) / 1.0e5 < 0.01)
check("no area × thickness volume on the row",
      not [k for k in c if k.startswith(("v_thick", "thick", "t_"))])
check("recorded as the slide's row without another click",
      vol._rows == [c] and vol.table.rowCount() == 1)
check(f"on screen, bold ({vol.vol_scar_out.text()!r})",
      vol.vol_scar_out.text().startswith(f"{c['v_larsen'] / 1e6:,.3g} Mm³")
      and "bedrock" in vol.vol_scar_out.text() and vol.vol_scar_out.font().bold())
check(f"no source low/high yet, and the readouts say so "
      f"({vol.vol_src_low_out.text()!r})",
      c["v_larsen_srclo"] is None and c["v_larsen_srchi"] is None
      and "no source low outline" in vol.vol_src_low_out.text()
      and "no source high outline" in vol.vol_src_high_out.text())
check(f"implied depth spreads the scar volume over the TOTAL ({vol.depth_out.text()!r})",
      vol.depth_out.text().startswith(f"{c['v_larsen'] / 1.0e6:,.1f} m")
      and "total 1 km²" in vol.depth_out.text())
check("no warnings on a clean slide", not vol.vol_warn_lbl.isVisibleTo(vol))
check("the centerline can be drawn now", vol.centerline_btn.isEnabled())

print("\n=== the centerline lands on the row ===")
vol._draw_centerline()
check(f"length {c.get('length')} m, in the table too",
      c.get("length") and c.get("cl_fid") is not None
      and vol.table.item(0, VT.TABLE_COLS.index("Length (m)")).text() != "—")
_cl_file = f"{dock.det_id_edit.text()}_centerline.gpkg"
check(f"and saved as gpkg_files/{_cl_file} in the results folder — the Event ID's name",
      os.path.isfile(os.path.join(RESULTS, "gpkg_files", _cl_file))
      and not os.path.exists(os.path.join(RESULTS, "gpkg_files", "landslide_centerlines.gpkg"))
      and vol._existing_centerline_layer().name() == f"{dock.det_id_edit.text()} centerline")

print("\n=== re-measuring the same slide replaces its row and keeps the centerline ===")
vol.material_combo.setCurrentIndex(vol.material_combo.findText("Soil"))
length = c["length"]
vol.log.clear()
vol._measure()
c2 = vol._current
soil = VC.volume_source(1.0e5, material="soil")[0]
check(f"still one row, now soil ({c2['v_larsen']:.4g} m³)",
      len(vol._rows) == 1 and vol._rows[0] is c2
      and abs(c2["v_larsen"] - soil) / soil < 0.01 and c2["material"] == "soil")
check("the centerline length carried over", c2.get("length") == length
      and vol.remeasure_btn.isEnabled())
check("and the log says so", "centerline was kept" in vol.log.toPlainText())
vol.material_combo.setCurrentIndex(vol.material_combo.findText("Bedrock"))
vol._measure()
c2 = vol._current

print("\n=== Write to layer stamps everything on the TOTAL outline ===")
vol._write_to_layer()
f = next(total.getFeatures())
check(f"vsrc_m3 = {f['vsrc_m3']}", abs(f["vsrc_m3"] - c2["v_larsen"]) < 1)
check("with both areas, the length and the slide name",
      abs(f["src_m2"] - 1e5) < 1e3 and abs(f["total_m2"] - 1e6) < 1e4
      and f["length_m"] and f["slide"] == "Test slide")
check("no area × thickness fields are added",
      total.fields().indexOf("vthk_m3") < 0 and total.fields().indexOf("thick_m") < 0)
check("the source outline is left alone", source.fields().indexOf("vsrc_m3") < 0)

print("\n=== the 3D viewer pulls the Larsen volume ===")
v3 = dock.viewer3d_tab
v3._pull_volume_details()
txt = v3.det_volume.text()
check(f"figure volume: {txt!r}", "Larsen et al." in txt and "thickness" not in txt)

print("\n=== the location error: Detection lat/lon to the landslide's centre ===")
import re                                                               # noqa: E402
from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsPointXY  # noqa: E402
from landslide_groundtruth import verdict as V                         # noqa: E402
from landslide_groundtruth.detection import Detection                  # noqa: E402
to_ll = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:3338"),
                               QgsCoordinateReferenceSystem("EPSG:4326"), project)
check(f"no detection: the field stays empty and the log says why "
      f"({v3.det_seis_offset.text()!r})",
      dock.detection is None and v3.det_seis_offset.text() == ""
      and "Detection box" in v3.log.toPlainText())
# the seismic location 2 km due south (grid) of the total outline's centre (500, 1000500)
seis = to_ll.transform(QgsPointXY(500, 998500))
dock.detection = Detection(event_id="AK2099-0001", lat=seis.y(), lon=seis.x())
v3._pull_volume_details()
off = v3.det_seis_offset.text()
m = re.match(r"([\d.]+) km N of seismic location$", off)
check(f"2 km south of the TOTAL outline's centre reads ~2.00 km N ({off!r})",
      m is not None and abs(float(m.group(1)) - 2.0) < 0.02)
lat, lon, role = vol.landslide_centre()
c = to_ll.transform(QgsPointXY(500, 1000500))
check("landslide_centre is the total outline's centroid",
      role == "total" and abs(lat - c.y()) < 1e-6 and abs(lon - c.x()) < 1e-6)
s_lat, s_lon = vol._scar_centroid()
sc = to_ll.transform(QgsPointXY(500, 1000875))
check("the CSV's scar offset still measures to the SOURCE scar",
      abs(s_lat - sc.y()) < 1e-6 and abs(s_lon - sc.x()) < 1e-6)
_lat, _lon, role = vol._outline_centroid(("best",))
check("a source-only slide is measured to the source outline", role == "best")
v3.det_seis_offset.setText("typed by hand")
v3._fill_seismic_offset()
check("Pull refreshes a stale value", v3.det_seis_offset.text() == off)
check("a seismic location on the slide has no direction",
      V.seismic_offset_text(60.0, -150.0, 60.0002, -150.0) == "22 m from seismic location")
check("east, west, and km to one decimal past 10 km",
      V.seismic_offset_text(60.0, -150.0, 60.0, -149.9).endswith(" E of seismic location")
      and V.seismic_offset_text(60.0, -150.0, 60.0, -150.3).startswith("16.7 km W"))
check("no coordinates, no text", V.seismic_offset_text(None, -150.0, 60.0, -150.0) == "")
dock.detection = Detection(lat=seis.y(), lon=-seis.x())     # the dropped minus sign
warned = []
_orig_warn = v3._warn
v3._warn = warned.append
v3._fill_seismic_offset()
v3._warn = _orig_warn
check(f"an offset thousands of km long warns about the Detection box "
      f"({v3.det_seis_offset.text()!r})",
      len(warned) == 1 and "minus sign" in warned[0])
dock.detection = Detection(event_id="AK2099-0001", lat=seis.y(), lon=seis.x())
warned = []
v3._warn = warned.append
v3._fill_seismic_offset()
v3._warn = _orig_warn
check("a 2 km offset does not", not warned)
_lay = v3.det_seis_offset.parentWidget().layout()
_lbl = _lay.labelForField(v3.det_seis_offset) if hasattr(_lay, "labelForField") else None
check("the field is labelled 'Location error'",
      _lbl is not None and _lbl.text() == "Location error")
dock.detection = None

print("\n=== source low and high: their own volumes, and a wider best range ===")
low = poly("Source Area (low)", "POLYGON((350 1000800, 650 1000800, "
                                "650 1001000, 350 1001000, 350 1000800))")    # 0.06 km²
high = poly("Source Area (high)", "POLYGON((250 1000700, 750 1000700, "
                                  "750 1001000, 250 1001000, 250 1000700))")  # 0.15 km²
check("matched by name to Source (low) / Source (high)",
      vol._role_layer("low") is low and vol._role_layer("high") is high)
vol.log.clear()
vol._measure()
c5 = vol._current
lo_want = VC.volume_source(6.0e4, material="bedrock")[0]
hi_want = VC.volume_source(1.5e5, material="bedrock")[0]
check(f"low {c5['v_larsen_srclo']:.4g} < best {c5['v_larsen']:.4g} < "
      f"high {c5['v_larsen_srchi']:.4g} m³, each Larsen on its own outline",
      abs(c5["v_larsen_srclo"] - lo_want) / lo_want < 0.01
      and abs(c5["v_larsen_srchi"] - hi_want) / hi_want < 0.01
      and c5["v_larsen_srclo"] < c5["v_larsen"] < c5["v_larsen_srchi"])
check(f"the best estimate's range widens with the area span "
      f"({c2['v_larsen_lo']:.3g}–{c2['v_larsen_hi']:.3g} → "
      f"{c5['v_larsen_lo']:.3g}–{c5['v_larsen_hi']:.3g})",
      c5["v_larsen_lo"] < c2["v_larsen_lo"] and c5["v_larsen_hi"] > c2["v_larsen_hi"])
check(f"on screen ({vol.vol_src_low_out.text()!r} / {vol.vol_src_high_out.text()!r})",
      vol.vol_src_low_out.text().startswith(f"{lo_want / 1e6:,.3g} Mm³")
      and "0.06 km²" in vol.vol_src_low_out.text()
      and vol.vol_src_high_out.text().startswith(f"{hi_want / 1e6:,.3g} Mm³")
      and "0.15 km²" in vol.vol_src_high_out.text())
check("in the table", vol.table.item(0, VT.TABLE_COLS.index("V src low (m³)")).text()
      != "—" and vol.table.item(0, VT.TABLE_COLS.index("V src high (m³)")).text() != "—")
check("and the log", "the low estimate" in vol.log.toPlainText()
      and "the high estimate" in vol.log.toPlainText())
vol._write_to_layer()
f = next(total.getFeatures())
check(f"written back: vlowsrc_m3 {f['vlowsrc_m3']:.4g}, vhisrc_m3 {f['vhisrc_m3']:.4g}",
      abs(f["vlowsrc_m3"] - c5["v_larsen_srclo"]) < 1
      and abs(f["vhisrc_m3"] - c5["v_larsen_srchi"]) < 1)
vol._low_combo.setCurrentIndex(0)                  # — none — (and pinned there)
vol._high_combo.setCurrentIndex(0)
vol._measure()

print("\n=== a new slide name adds a row ===")
vol.name_edit.setText("Second slide")
vol._measure()
check("two rows now", len(vol._rows) == 2 and vol.table.rowCount() == 2)
check("a new slide starts without a centerline",
      vol._current.get("length") is None and not vol.remeasure_btn.isEnabled())

print("\n=== only a total outline: no volume, but the slide is still recorded ===")
vol._best_combo.setCurrentIndex(0)                 # — none —
check(f"the readout warns before Measure ({vol.role_lbl.text()[-60:]!r})",
      "No source (best) outline" in vol.role_lbl.text())
vol._measure()
c3 = vol._current
check("a row with the areas and no volume",
      c3["v_larsen"] is None and c3["a_total"] and c3["name"] == "Second slide")
check(f"the skipped fit is explained on screen ({vol.vol_warn_lbl.text()[:50]!r}…)",
      vol.vol_warn_lbl.isVisibleTo(vol) and "Larsen et al. (2010) skipped" in vol.vol_warn_lbl.text()
      and "not run" in vol.vol_scar_out.text())
check("its centerline can still be drawn", vol.centerline_btn.isEnabled())
vol._total_combo.setCurrentIndex(0)
vol._best_combo.setCurrentIndex(vol._best_combo.findData(source.id()))
vol._measure()
c4 = vol._current
check("no total: Larsen still runs, Write to layer falls back to the scar",
      c4["v_larsen"] and c4["out_role"] == "source")
check(f"and there is no implied depth to show ({vol.depth_out.text()!r})",
      "no total outline" in vol.depth_out.text())

print("\n=== swapped outlines are refused, not measured ===")
vol._total_combo.setCurrentIndex(vol._total_combo.findData(source.id()))
vol._best_combo.setCurrentIndex(vol._best_combo.findData(total.id()))
n = len(vol._rows)
before = vol._current
vol._measure()
check("nothing recorded", len(vol._rows) == n and vol._current is before)
check(f"and the readout says why ({vol.role_lbl.text()[-60:]!r})",
      "⚠" in vol.role_lbl.text())

print("\n=== removing the slide on screen clears it ===")
vol.table.selectRow(vol._rows.index(vol._current))
vol._remove_rows()
check("the readouts clear rather than edit a row that is gone",
      vol._current is None and vol.vol_scar_out.text() == "press Measure"
      and vol.vol_src_low_out.text() == ""
      and not vol.centerline_btn.isEnabled())

print("\n=== another project: the last one's slide does not follow it ===")
vol.name_edit.setText("Test slide")
vol._total_combo.setCurrentIndex(vol._total_combo.findData(total.id()))
vol._best_combo.setCurrentIndex(vol._best_combo.findData(source.id()))
vol._measure()
check("a slide on screen before the switch", vol._current is not None and vol._rows)

print("\n=== a Larsen volume too thick for a deposit on ice is flagged ===")
check("the threshold is strict: 5.0 m passes, 5.1 m is flagged",
      VC.implied_depth_note(5.0) is None and VC.implied_depth_note(5.1)
      and VC.implied_depth_note(None) is None)
check("the 0.1 km² scar over 1 km² (~2.6 m) carries no depth note",
      "probably too high" not in vol.vol_warn_lbl.text())
src_fid = next(source.getFeatures()).id()
small_scar = QgsGeometry(next(source.getFeatures()).geometry())
source.dataProvider().changeGeometryValues({src_fid: QgsGeometry.fromWkt(
    "POLYGON((0 1000000, 1000 1000000, 1000 1000500, 0 1000500, 0 1000000))")})  # 0.5 km²
vol._measure()
big = vol._current
depth = big["v_larsen"] / big["a_total"]
check(f"a 0.5 km² scar over the same 1 km² implies {depth:.1f} m, and says so on screen",
      depth > VC.LARSEN_DEPTH_FLAG_M and vol.vol_warn_lbl.isVisibleTo(vol)
      and f"{depth:.1f} m mean thickness" in vol.vol_warn_lbl.text()
      and "probably too high" in vol.vol_warn_lbl.text())
check("and in the log", "probably too high" in vol.log.toPlainText())
source.dataProvider().changeGeometryValues({src_fid: small_scar})
vol._measure()
check("back on the small scar the note goes away",
      "probably too high" not in vol.vol_warn_lbl.text())
project.clear()
check("rows and readouts cleared, so no export mixes two events",
      vol._rows == [] and vol._current is None
      and vol.vol_scar_out.text() == "press Measure")

print("\n=== an outline whose file was moved or renamed says so ===")
# Hubbard, 2026-12-01: both source outlines renamed in gpkg_files/ outside QGIS;
# the readout said "has no polygon yet" and the saved project pointed at nothing.
import shutil, tempfile
from qgis.core import QgsCoordinateTransformContext, QgsVectorFileWriter
tmp = tempfile.mkdtemp()


def gpkg_layer(name, stem, wkt):
    mem = QgsVectorLayer("Polygon?crs=EPSG:3338", stem, "memory")
    f = QgsFeature(); f.setGeometry(QgsGeometry.fromWkt(wkt))
    mem.dataProvider().addFeatures([f])
    path = os.path.join(tmp, stem + ".gpkg")
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName, opts.layerName = "GPKG", stem
    QgsVectorFileWriter.writeAsVectorFormatV3(mem, path, QgsCoordinateTransformContext(), opts)
    lyr = QgsVectorLayer(f"{path}|layername={stem}", name, "ogr")
    project.addMapLayer(lyr)
    return lyr, path


g_total, _p = gpkg_layer("Total Area", "total_area", "POLYGON((0 1000000, 1000 1000000, "
                         "1000 1001000, 0 1001000, 0 1000000))")             # 1 km²
g_best, _p = gpkg_layer("Source Area (best)", "source_area_best", "POLYGON((300 1000750, "
                        "700 1000750, 700 1001000, 300 1001000, 300 1000750))")  # 0.1 km²
g_low, low_path = gpkg_layer("slide 1 Source Area (low)", "slide_1_source_area_low",
                             "POLYGON((400 1000800, 600 1000800, 600 1001000, "
                             "400 1001000, 400 1000800))")                     # 0.04 km²
vol._low_combo.setCurrentIndex(vol._low_combo.findData(g_low.id()))
vol._update_role_label()
check(f"all three files there: no warning ({vol.role_lbl.text()!r})",
      "not found" not in vol.role_lbl.text() and "src low 0.04 km²" in vol.role_lbl.text())
renamed = os.path.join(tmp, "20990101_0000_source_area_low.gpkg")
os.rename(low_path, renamed)                       # what Finder does: the main file only
vol._update_role_label()
check(f"renamed in this session: the readout names the layer and its file "
      f"({vol.role_lbl.text()[-150:]!r})",
      "⚠" in vol.role_lbl.text() and "“slide 1 Source Area (low)” "
      "(slide_1_source_area_low.gpkg): its file not found" in vol.role_lbl.text()
      and "Change Data Source" in vol.role_lbl.text())
vol.name_edit.setText("Renamed slide")
vol._measure()
check(f"and Measure warns under the volumes ({vol.vol_warn_lbl.text()[:70]!r}…)",
      vol.vol_warn_lbl.isVisibleTo(vol)
      and "slide_1_source_area_low.gpkg): its file not found" in vol.vol_warn_lbl.text())
qgz = os.path.join(tmp, "renamed.qgz")
os.rename(renamed, low_path)
project.write(qgz)
os.rename(low_path, renamed)
project.read(qgz)                                  # reopened: the layer comes back broken
low_back = (project.mapLayersByName("slide 1 Source Area (low)") or [None])[0]
vol._refresh_layers()
vol._update_role_label()
check("reopened: the broken layer is still offered for its role",
      low_back is not None and not low_back.isValid() and vol._role_layer("low") is low_back)
check(f"… and the readout says its file is missing, not that it has no polygon "
      f"({vol.role_lbl.text()[:90]!r}…)",
      "src low: “slide 1 Source Area (low)” — its file is missing" in vol.role_lbl.text()
      and "has no polygon yet" not in vol.role_lbl.text())
os.rename(renamed, low_path)
project.clear()
shutil.rmtree(tmp, ignore_errors=True)

project.clear()
dock.teardown()
print(f"\n{OK} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
# Shut down in QGIS's own order (see test_outline_saved.py): once this file has
# had GeoPackage layers, QGIS 4 segfaults at interpreter exit (exit 139, after
# every check passed) unless the dock goes before the providers.
del dock, vol
import gc; gc.collect()
app.exitQgis()
sys.exit(1 if FAIL else 0)
