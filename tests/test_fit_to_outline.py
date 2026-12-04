#!/usr/bin/env python3
"""3D viewer 'Fit to Total Area outline': the terrain fetch must hold the slide.

The button centres the 3D viewer's terrain on the Volume tab's Total area
outline and sets the Search radius to just hold it, plus 0.2 km (Ethan,
2026-12-04). Two easy ways to get that wrong, both checked here:

  * the radius is a HALF-WIDTH of a lat/lon square (imagery._bbox and
    _warp_selected_strip fetch lat ± r/111.32 by lon ± r/(111.32·cos lat)),
    not a circle — so the check is that every outline vertex falls inside
    that exact square, with ~0.2 km to spare on the tight side;
  * centring on the centroid instead of the box's middle: a long runout pulls
    the centroid toward its wide end, and the square must grow to reach the
    far one.

Also: the Source (best) outline stands in when no total is drawn (and says
so), no outline changes nothing, and the time is never touched.

Run with tests/run_all.sh, or directly with QGIS's bundled python.
"""
import math
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from qgis.core import (QgsApplication, QgsCoordinateReferenceSystem,  # noqa: E402
                       QgsCoordinateTransform, QgsFeature, QgsGeometry,
                       QgsPointXY, QgsProject, QgsVectorLayer)

QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], True)
app.initQgis()
from qgis.PyQt.QtCore import QObject                                   # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow, QWidget                   # noqa: E402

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
    def __init__(s):
        super().__init__()
        s.info, s.warnings = [], []
    def pushMessage(s, *a, **k): pass
    def pushInfo(s, title, msg): s.info.append(msg)
    def pushWarning(s, title, msg): s.warnings.append(msg)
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


from landslide_groundtruth.dock import LandslideDock                   # noqa: E402
from landslide_groundtruth.viewer3d_tab import FIT_PAD_KM, fit_aoi     # noqa: E402

iface = FakeIface()
dock = LandslideDock(iface)
dock.results_dir = lambda: tempfile.mkdtemp(prefix="fit to outline ")
project = QgsProject.instance()
project.clear()
dock.project_state._restore_now()
vol, v3 = dock.volume_tab, dock.viewer3d_tab
bar = iface.messageBar()

ALBERS = QgsCoordinateReferenceSystem("EPSG:3338")
to_ll = QgsCoordinateTransform(ALBERS, QgsCoordinateReferenceSystem("EPSG:4326"), project)


def poly(name, wkt):
    lyr = QgsVectorLayer("Polygon?crs=EPSG:3338", name, "memory")
    f = QgsFeature(); f.setGeometry(QgsGeometry.fromWkt(wkt))
    lyr.dataProvider().addFeatures([f])
    project.addMapLayer(lyr)
    app.processEvents()
    return lyr


def margins(lat, lon, radius, pts):
    """(north-south, east-west) km from each point to the edge of the square
    the fetch takes — exactly as _warp_selected_strip builds it — minimum over
    the points; negative = a point outside."""
    dlat = radius / 111.32
    dlon = radius / (111.32 * math.cos(math.radians(lat)))
    ns = min(min(lat + dlat - p.y(), p.y() - (lat - dlat)) for p in pts) * 111.32
    ew = min(min(lon + dlon - p.x(), p.x() - (lon - dlon)) for p in pts) \
        * 111.32 * math.cos(math.radians(lat))
    return ns, ew


def fields():
    return (float(v3.lat_edit.text()), float(v3.lon_edit.text()),
            v3.radius_spin.value())


# ---- 1. the arithmetic alone ---------------------------------------------------
print("=== fit_aoi ===")
lat, lon, r = fit_aoi(61.0, -147.02, 61.01, -147.0)    # ~1.08 km E–W × 1.11 km N–S
check("centred on the box's middle", abs(lat - 61.005) < 1e-12 and abs(lon + 147.01) < 1e-12)
check(f"radius = the larger half-extent + {FIT_PAD_KM:g} km, rounded up to 0.01 ({r})",
      r == math.ceil((0.005 * 111.32 + FIT_PAD_KM) * 100) / 100)
check("a point outline still gets the pad", fit_aoi(61, -147, 61, -147)[2] == FIT_PAD_KM)

# ---- 2. a long runout, off the Albers central meridian ---------------------------
# A triangle 3 km E–W × 1 km N–S near lon -148.7, where Albers grid north is a
# few degrees off true north. Its centroid sits a kilometre from the box's
# middle, toward the wide end.
print("\n=== Fit to Total Area outline ===")
X0, Y0 = 300000, 1000000
ring = [(X0, Y0), (X0 + 3000, Y0), (X0, Y0 + 1000)]
total = poly("Total Area", "POLYGON((" + ", ".join(f"{x} {y}" for x, y in ring + ring[:1]) + "))")
check("the Total Area layer is the Volume tab's total outline", vol._role_layer("total") is total)
pts = [to_ll.transform(QgsPointXY(x, y)) for x, y in ring]
when = v3.dt_edit.dateTime()
v3.lat_edit.setText("60.0"); v3.lon_edit.setText("-150.0"); v3.radius_spin.setValue(15.0)
v3.fit_btn.click()
lat, lon, r = fields()
ns, ew = margins(lat, lon, r, pts)
print(f"     centre {lat:.6f}, {lon:.6f}  radius {r:.2f} km  margins N–S {ns:.3f} / E–W {ew:.3f} km")
check("every outline vertex is inside the square the fetch takes", ns > 0 and ew > 0)
check(f"… with at least {FIT_PAD_KM:g} km to spare on each side",
      min(ns, ew) >= FIT_PAD_KM - 1e-6)
check("… and not much more on the tight side (rounding adds < 0.01 km)",
      min(ns, ew) < FIT_PAD_KM + 0.011)
check("the radius is about half the 3 km length + 0.2 km", 1.6 < r < 1.8)
c = next(total.getFeatures()).geometry().centroid().asPoint()
c = to_ll.transform(c)
_ns, _ew = margins(c.y(), c.x(), r, pts)
check("the box's middle, not the centroid: the same radius at the centroid would "
      "leave the far end outside", min(_ns, _ew) < 0)
check("the event time is left alone", v3.dt_edit.dateTime() == when)
check("the message bar says it fitted the TOTAL outline",
      bar.info and "Total area outline" in bar.info[-1] and not bar.warnings)
check("the log gives the size and says to fetch next",
      "km E–W ×" in v3.log.toPlainText() and "Fetch / build terrain" in v3.log.toPlainText())

# ---- 3. only a source outline drawn ---------------------------------------------
print("\n=== no Total area drawn ===")
source = poly("Source Area (best)", f"POLYGON(({X0} {Y0}, {X0 + 400} {Y0}, {X0 + 400} "
                                    f"{Y0 + 400}, {X0} {Y0 + 400}, {X0} {Y0}))")
vol._total_combo.setCurrentIndex(0)                  # unassign the total
check("total unassigned, source assigned",
      vol._role_layer("total") is None and vol._role_layer("best") is source)
bar.warnings.clear()
v3.fit_btn.click()
lat, lon, r = fields()
spts = [to_ll.transform(QgsPointXY(X0 + dx, Y0 + dy)) for dx in (0, 400) for dy in (0, 400)]
ns, ew = margins(lat, lon, r, spts)
check(f"fitted to the source outline instead (radius {r:.2f} km)",
      min(ns, ew) >= FIT_PAD_KM - 1e-6 and r < 0.5)
check("… and the warning says no Total area is drawn",
      bar.warnings and "no Total area drawn" in bar.warnings[-1])

# ---- 4. no outline at all ---------------------------------------------------------
print("\n=== no outline ===")
vol._best_combo.setCurrentIndex(0)
v3.lat_edit.setText("60.5"); v3.lon_edit.setText("-149.5"); v3.radius_spin.setValue(15.0)
bar.warnings.clear()
v3.fit_btn.click()
check("nothing changes", fields() == (60.5, -149.5, 15.0))
check("… and it says to draw the Total area outline",
      bar.warnings and "Total area outline" in bar.warnings[-1])

# ---- 5. an outline too big for the radius box -----------------------------------
print("\n=== too big ===")
huge = poly("Huge", f"POLYGON(({X0} {Y0}, {X0 + 120000} {Y0}, {X0} {Y0 + 1000}, {X0} {Y0}))")
vol._total_combo.setCurrentIndex(vol._total_combo.findData(huge.id()))
bar.warnings.clear()
v3.fit_btn.click()
check("a 120 km outline is refused, not clamped to 50 km",
      fields() == (60.5, -149.5, 15.0) and bar.warnings and "Nothing changed" in bar.warnings[-1])

project.clear()
dock.teardown()
print(f"\n{OK} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
del dock, vol, v3
import gc; gc.collect()                                              # noqa: E401,E702
app.exitQgis()
sys.exit(1 if FAIL else 0)
