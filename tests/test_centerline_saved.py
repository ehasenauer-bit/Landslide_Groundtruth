"""Draw centerline saves the line as a GeoPackage in the project's gpkg_files folder;
an existing line can be picked and measured instead.

Run with tests/run_all.sh, or directly with QGIS's bundled python:
    /Applications/QGIS-LTR.app/Contents/Frameworks/bin/python3 tests/test_centerline_saved.py

The centerline used to go into a memory layer, lost with any QGIS restart. It is
now gpkg_files/<Slide>_centerline.gpkg beside the .qgz, layer “<Slide>_centerline”
— named for the Outlines box's Slide since 2026-12-08 (2026-12-02 to 12-08 it
was <Event ID>_centerline.gpkg, layer “<Event ID> centerline”; before that
landslide_centerlines.gpkg) — drawn as black round-capped dashes, with its style
inside it, like the outlines it is spined from.

Checks: the line is in the FILE the moment it is drawn (read back through a
separate layer), with its slide, length and method, in the dashed black style;
the layer is left in edit mode for trimming, with nothing unsaved; a trim's new
length waits for the trim's own Save, while numbers for an untouched line go
straight to disk; another slide's line goes to a file of its own and never saves
a trim behind the user's back; a delete doesn't lose the slide's line; a file
already in the folder is added to rather than written over (and a foreign file
of that name is left alone); an old memory layer of the same name is not reused;
the reopened project reads the file; an older project's centerline layer (a
landslide_centerlines shapefile) is left as it was; a corrected origin time
draws into the new Event ID's file; a 2026-12-02 file is renamed, and restyled
only if nobody restyled it.

"Centerline layer" (2026-12-08): a line layer already in the project — drawn by
hand, or in an earlier session — can be picked and Re-measured instead of
drawing one. Which line: the selected one, then the slide's own, then the only
or longest. Sample elevation reads the same line (measuring it first when the
row's length came from another), and Draw centerline goes back to Auto.
"""
import os, sys, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "qgis_plugin")
sys.path.insert(0, PKG)

from qgis.core import (QgsApplication, QgsProject, QgsVectorLayer, QgsFeature,
                       QgsGeometry, QgsCoordinateReferenceSystem, QgsPointXY,
                       QgsRasterLayer, QgsLineSymbol, QgsSingleSymbolRenderer)
QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], True); app.initQgis()
from qgis.PyQt.QtWidgets import QMainWindow, QWidget
from qgis.PyQt.QtCore import QObject, Qt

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


from qgis.core import QgsSettings
_KEYS = ("landslide/python", "landslide/project", "landslide/out")
_saved = {k: QgsSettings().value(k, "", type=str) for k in _KEYS}


def _restore_settings():
    s = QgsSettings()
    for k, v in _saved.items():
        s.setValue(k, v)
    s.sync()


import atexit
atexit.register(_restore_settings)

from landslide_groundtruth.dock import LandslideDock
from landslide_groundtruth import volume_tab as VT

dock = LandslideDock(FakeIface())
tab = dock.volume_tab
project = QgsProject.instance()
project.clear()
# The Detection box's origin time fixes the Event ID — the Slide unless renamed.
from qgis.PyQt.QtCore import QDateTime
dock.det_time_edit.setDateTime(
    QDateTime.fromString("2026-08-08 13:00:00", "yyyy-MM-dd HH:mm:ss"))
EID = dock.det_id_edit.text()
assert EID == "20260808_1300", EID
CL_FILE = f"{EID}_centerline"             # .gpkg
CL_NAME = f"{EID}_centerline"             # the layer: <Slide>_centerline


def on_disk(path):
    """The file's features as a fresh layer reads them — not the edit buffer."""
    probe = QgsVectorLayer(path, "probe", "ogr")
    return {f.id(): f for f in probe.getFeatures()} if probe.isValid() else {}


def outline(name, wkt):
    lyr = QgsVectorLayer("Polygon?crs=EPSG:3338", name, "memory")
    f = QgsFeature(); f.setGeometry(QgsGeometry.fromWkt(wkt))
    lyr.dataProvider().addFeatures([f])
    project.addMapLayer(lyr)
    return lyr


def lines_layer(name, lines, slides=None):
    """A memory line layer of `lines` (WKT), with a slide field when given."""
    uri = "LineString?crs=EPSG:3338" + ("&field=slide:string" if slides else "")
    lyr = QgsVectorLayer(uri, name, "memory")
    feats = []
    for i, wkt in enumerate(lines):
        f = QgsFeature(lyr.fields()); f.setGeometry(QgsGeometry.fromWkt(wkt))
        if slides:
            f.setAttribute("slide", slides[i])
        feats.append(f)
    lyr.dataProvider().addFeatures(feats)
    project.addMapLayer(lyr)
    return lyr


def measure(slide):
    tab.name_edit.setText(slide)
    tab._measure()
    return tab._current


def is_dashed_black(sym):
    """The drawn-centerline look: black, 0.66 mm, round caps/joins, 0.66;2 mm dashes."""
    sl = sym.symbolLayer(0)
    return (sl.layerType() == "SimpleLine" and sl.color().name() == "#000000"
            and abs(sl.width() - 0.66) < 1e-6
            and sl.penCapStyle() == Qt.PenCapStyle.RoundCap
            and sl.penJoinStyle() == Qt.PenJoinStyle.RoundJoin
            and sl.useCustomDashPattern()
            and [round(x, 3) for x in sl.customDashVector()] == [0.66, 2.0])


def pick(layer):
    """Choose `layer` under “Centerline layer” (None = Auto), as a click would."""
    combo = tab._cl_line_combo
    combo.setCurrentIndex(combo.findData(layer.id() if layer else None))


A = tempfile.mkdtemp(prefix="proj centerline ")    # a space, like the real folders
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
QGZ = os.path.join(A, "event A.qgz")
project.write(QGZ)
GPKG = os.path.join(A, "gpkg_files")
PATH = os.path.join(GPKG, f"{CL_FILE}.gpkg")

# a long, bent slide in Alaska Albers: 3 km down, a dog-leg, ~400 m wide
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "1400 1003000, 1100 1003300, 0 1002200, 0 1000000))")
source = outline("Source Area (best)", "POLYGON((0 1000000, 400 1000000, "
                                       "400 1000500, 0 1000500, 0 1000000))")

print("=== Draw centerline writes the line into gpkg_files/<Slide>_centerline.gpkg ===")
c = measure(EID)                              # the Slide is the Event ID by default
check("measured, so the centerline can be drawn",
      c is not None and tab.centerline_btn.isEnabled())
check("nothing to re-measure yet (no line drawn, none picked)",
      not tab.remeasure_btn.isEnabled() and not tab.sample_btn.isEnabled())
tab._draw_centerline()
cl = tab._existing_centerline_layer()
check(f"the file is gpkg_files/{CL_FILE}.gpkg in the project folder — the Slide's name",
      os.path.isfile(PATH))
check("the layer reads from it, as a GeoPackage",
      cl is not None and cl.providerType() == "ogr"
      and cl.dataProvider().storageType() == "GPKG"
      and cl.source().split("|", 1)[0] == PATH)
check(f"named “{CL_NAME}” — <Slide>_centerline", cl is not None and cl.name() == CL_NAME)
disk = on_disk(PATH)
f1 = disk.get(c.get("cl_fid"))
check(f"the line is IN the file already, under the row's id ({c.get('cl_fid')})",
      len(disk) == 1 and f1 is not None)
check(f"with its slide, length and method ({f1 and f1['slide']}, "
      f"{f1['length_m'] if f1 else 0:.1f} m, {f1 and f1['method']})",
      f1 is not None and f1["slide"] == EID
      and abs(f1["length_m"] - c["length"]) < 0.01 and f1["method"])
check("drawn as black round-capped dashes, 0.66 mm",
      is_dashed_black(cl.renderer().symbol()))
probe = QgsVectorLayer(PATH, "probe", "ogr")
check("the same style stored inside the file, with no .qml beside it",
      is_dashed_black(probe.renderer().symbol())
      and not os.path.exists(os.path.join(GPKG, f"{CL_FILE}.qml")))
del probe
check("left in edit mode for trimming, with nothing unsaved",
      cl.isEditable() and not cl.isModified()
      and dock.iface.activeLayer() is cl)
check("Re-measure and Sample elevation are ready",
      tab.remeasure_btn.isEnabled() and tab.sample_btn.isEnabled())
check("the log names the file", PATH in tab.log.toPlainText())

print("\n=== numbers for an untouched line go straight to the file ===")
tab._stamp_centerline(cl, {"drop_m": 812.5, "reach_deg": 14.2})
f1 = on_disk(PATH)[c["cl_fid"]]
check(f"drop and travel angle on disk ({f1['drop_m']}, {f1['reach_deg']})",
      abs(f1["drop_m"] - 812.5) < 1e-6 and abs(f1["reach_deg"] - 14.2) < 1e-6)
check("without touching the edit session", cl.isEditable() and not cl.isModified())

print("\n=== a trim's new length waits for the trim's own Save ===")
g = QgsGeometry(cl.getFeature(c["cl_fid"]).geometry())
n_v = len(list(g.vertices()))
g.deleteVertex(n_v - 1)                        # trim the toe end
cl.changeGeometry(c["cl_fid"], g)
before = c["length"]
tab._remeasure_centerline()
check(f"re-measured shorter ({before:.0f} → {c['length']:.0f} m)",
      c["length"] < before)
check(f"marked edited once ({c['length_method']!r})",
      c["length_method"].endswith(", edited")
      and c["length_method"].count("edited") == 1)
tab._remeasure_centerline()
check("a second Re-measure doesn't stack “edited”",
      c["length_method"].count("edited") == 1)
check("the file still holds the untrimmed line and length (nothing saved for you)",
      abs(on_disk(PATH)[c["cl_fid"]]["length_m"] - before) < 0.01
      and cl.isModified())
cl.commitChanges()
f1 = on_disk(PATH)[c["cl_fid"]]
check(f"saving the trim saves its length with it ({f1['length_m']:.0f} m)",
      abs(f1["length_m"] - c["length"]) < 0.01
      and abs(f1.geometry().length() - g.length()) < 0.01)

print("\n=== another slide's line goes to its own file; a pending trim is left alone ===")
cl.startEditing()
g = QgsGeometry(cl.getFeature(c["cl_fid"]).geometry())
g.deleteVertex(0)                              # trim the first slide's crown, unsaved
cl.changeGeometry(c["cl_fid"], g)
one_fid = c["cl_fid"]
c2 = measure("Slide two")
tab._draw_centerline()
cl2 = tab._existing_centerline_layer()
TWO = os.path.join(GPKG, "Slide_two_centerline.gpkg")
f2 = on_disk(TWO).get(c2.get("cl_fid"))
check("“Slide two_centerline”, in gpkg_files/Slide_two_centerline.gpkg",
      cl2 is not None and cl2 is not cl and cl2.name() == "Slide two_centerline"
      and cl2.source().split("|", 1)[0] == TWO
      and f2 is not None and f2["slide"] == "Slide two")
check("the first slide's file keeps its one line, its trim still pending",
      len(on_disk(PATH)) == 1 and cl.isModified()
      and one_fid in cl.editBuffer().changedGeometries()
      and abs(on_disk(PATH)[one_fid].geometry().length() - g.length()) > 1)
cl.rollBack()

print("\n=== a deleted attempt: the slide's line is still found ===")
first = c2["cl_fid"]
tab._draw_centerline()                         # a second attempt, same file
second = c2["cl_fid"]
check(f"drawn again, added to the same file ({len(on_disk(TWO))} lines)",
      len(on_disk(TWO)) == 2 and second != first
      and tab._existing_centerline_layer() is cl2)
cl2.deleteFeature(first)
cl2.commitChanges()
tab.log.clear()
tab._remeasure_centerline()
check("Re-measure still reads the slide's line",
      "gone" not in tab.log.toPlainText() and c2["cl_fid"] == second
      and tab._centerline_feature(cl2)["slide"] == "Slide two")

print("\n=== the file already there is added to, never written over ===")
project.removeMapLayer(cl2.id())
cl2 = None
check("removing the layer leaves the file", os.path.isfile(TWO))
c2 = measure("Slide two")
tab._draw_centerline()
cl2 = tab._existing_centerline_layer()
disk = on_disk(TWO)
check(f"the same file is reloaded and appended to ({len(disk)} lines)",
      cl2 is not None and cl2.source().split("|", 1)[0] == TWO and len(disk) == 2
      and {f["slide"] for f in disk.values()} == {"Slide two"})
check("no second file was started",
      not os.path.exists(os.path.join(GPKG, "Slide_two_centerline_2.gpkg")))

print("\n=== the reopened project reads the lines from the file ===")
cl2.commitChanges()
project.write(QGZ)
project.clear()
project.read(QGZ)
again = project.mapLayersByName("Slide two_centerline")
check("its centerline layer, from the file, with both lines",
      len(again) == 1 and again[0].providerType() == "ogr"
      and again[0].source().split("|", 1)[0] == TWO and again[0].featureCount() == 2)
check("still dashed black", is_dashed_black(again[0].renderer().symbol()))

print("\n=== an old scratch layer of the same name is not reused ===")
B = tempfile.mkdtemp(prefix="proj old ")
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
project.write(os.path.join(B, "event B.qgz"))
old = QgsVectorLayer("LineString?crs=EPSG:3338&field=slide:string&field=length_m:double",
                     VT.CENTERLINE_LAYER, "memory")
project.addMapLayer(old)
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "0 1002000, 0 1000000))")
measure("Slide B")
tab._draw_centerline()
cl = tab._existing_centerline_layer()
check("the line went to gpkg_files/ in this project's folder, not the memory layer",
      cl is not None and cl is not old and cl.providerType() == "ogr"
      and old.featureCount() == 0
      and len(on_disk(os.path.join(B, "gpkg_files", "Slide_B_centerline.gpkg"))) == 1)
check("and the log says the old layer was left alone",
      "older scratch layer" in tab.log.toPlainText())

print("\n=== a foreign file of that name is left alone ===")
C = tempfile.mkdtemp(prefix="proj foreign ")
os.makedirs(os.path.join(C, "gpkg_files"))
from qgis.core import QgsVectorFileWriter
pts = QgsVectorLayer("Point?crs=EPSG:3338&field=name:string", "pts", "memory")
p = QgsFeature(pts.fields()); p.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 1e6)))
pts.dataProvider().addFeatures([p])
opts = QgsVectorFileWriter.SaveVectorOptions(); opts.driverName = "GPKG"
opts.layerName = CL_FILE
foreign = os.path.join(C, "gpkg_files", f"{CL_FILE}.gpkg")
QgsVectorFileWriter.writeAsVectorFormatV3(pts, foreign, project.transformContext(), opts)
stamp = os.path.getmtime(foreign)
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
project.write(os.path.join(C, "event C.qgz"))
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "0 1002000, 0 1000000))")
measure(EID)
tab._draw_centerline()
cl = tab._existing_centerline_layer()
check(f"the point file is untouched and the line goes to {CL_FILE}_2.gpkg",
      os.path.getmtime(foreign) == stamp and len(on_disk(foreign)) == 1
      and cl is not None
      and os.path.basename(cl.source().split("|", 1)[0]) == f"{CL_FILE}_2.gpkg"
      and cl.name() == f"{CL_NAME}_2")

print("\n=== an older project's centerline file is left alone; new lines go to the slide's ===")
D = tempfile.mkdtemp(prefix="proj shp ")
os.makedirs(os.path.join(D, "shp_files"))
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
project.write(os.path.join(D, "event D.qgz"))
OLD_SHP = os.path.join(D, "shp_files", "landslide_centerlines.shp")
blank = QgsVectorLayer("LineString?crs=EPSG:3338&field=slide:string(254)"
                       "&field=length_m:double&field=method:string(254)"
                       "&field=z_top_m:double&field=z_bot_m:double"
                       "&field=drop_m:double&field=reach_deg:double", "blank", "memory")
opts = QgsVectorFileWriter.SaveVectorOptions(); opts.driverName = "ESRI Shapefile"
QgsVectorFileWriter.writeAsVectorFormatV3(blank, OLD_SHP, project.transformContext(), opts)
old_cl = QgsVectorLayer(OLD_SHP, VT.CENTERLINE_LAYER, "ogr")
project.addMapLayer(old_cl)
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "0 1002000, 0 1000000))")
D_GPKG = os.path.join(D, "gpkg_files", f"{CL_FILE}.gpkg")
tab.log.clear()
measure(EID)
tab._draw_centerline()
cl = tab._existing_centerline_layer()
check(f"the line went into gpkg_files/{CL_FILE}.gpkg ({len(on_disk(D_GPKG))})",
      cl is not None and cl.source().split("|", 1)[0] == D_GPKG
      and len(on_disk(D_GPKG)) == 1 and cl.name() == CL_NAME)
check("the older shapefile layer is untouched, still in the project",
      len(on_disk(OLD_SHP)) == 0 and project.mapLayer(old_cl.id()) is old_cl)
check("and the log says it was left as it was",
      "“Landslide centerlines” (landslide_centerlines.shp) is left as it was"
      in tab.log.toPlainText())

print("\n=== a corrected origin time draws into the new Event ID's file ===")
dock.det_time_edit.setDateTime(
    QDateTime.fromString("2026-08-08 13:05:00", "yyyy-MM-dd HH:mm:ss"))
check("the Slide followed the Event ID", tab.name_edit.text() == "20260808_1305")
tab._measure()
tab._draw_centerline()
cl2 = tab._existing_centerline_layer()
NEW = os.path.join(D, "gpkg_files", "20260808_1305_centerline.gpkg")
check("20260808_1305_centerline.gpkg, layer “20260808_1305_centerline”",
      cl2 is not None and cl2.source().split("|", 1)[0] == NEW
      and cl2.name() == "20260808_1305_centerline" and len(on_disk(NEW)) == 1)
check("the earlier ID's file keeps its line", len(on_disk(D_GPKG)) == 1)
dock.det_time_edit.setDateTime(
    QDateTime.fromString("2026-08-08 13:00:00", "yyyy-MM-dd HH:mm:ss"))

print("\n=== a 2026-12-02 file is renamed, and restyled only if nobody restyled it ===")
E = tempfile.mkdtemp(prefix="proj dec2 ")
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
project.write(os.path.join(E, "event E.qgz"))
os.makedirs(os.path.join(E, "gpkg_files"))


def dec2_file(path, colour):
    """A centerline file as the 2026-12-02 tab left it: “<Event ID> centerline”,
    one line, the style (`colour`, 0.7 mm solid) stored inside."""
    opts = QgsVectorFileWriter.SaveVectorOptions(); opts.driverName = "GPKG"
    opts.layerName = os.path.splitext(os.path.basename(path))[0]
    QgsVectorFileWriter.writeAsVectorFormatV3(blank, path, project.transformContext(), opts)
    lyr = QgsVectorLayer(f"{path}|layername={opts.layerName}", f"{EID} centerline", "ogr")
    f = QgsFeature(lyr.fields())
    f.setGeometry(QgsGeometry.fromWkt("LINESTRING(100 1000100, 100 1001900)"))
    f.setAttribute("slide", "Slide one"); f.setAttribute("length_m", 1800.0)
    lyr.dataProvider().addFeatures([f])
    lyr.setRenderer(QgsSingleSymbolRenderer(
        QgsLineSymbol.createSimple({"color": colour, "width": "0.7"})))
    lyr.saveStyleToDatabaseV2(lyr.name(), "", True, "")
    return QgsVectorLayer(f"{path}|layername={opts.layerName}", f"{EID} centerline", "ogr")


E_GPKG = os.path.join(E, "gpkg_files", f"{CL_FILE}.gpkg")
dec2 = dec2_file(E_GPKG, "255,32,32")
project.addMapLayer(dec2)
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "0 1002000, 0 1000000))")
check("(set-up: it opens red, under its old name)",
      dec2.renderer().symbol().color().name() == "#ff2020"
      and dec2.name() == f"{EID} centerline")
tab.log.clear()
measure(EID)
tab._draw_centerline()
cl = tab._existing_centerline_layer()
check(f"the line is added to it ({len(on_disk(E_GPKG))} lines)",
      cl is dec2 and len(on_disk(E_GPKG)) == 2)
check(f"renamed “{CL_NAME}”", dec2.name() == CL_NAME)
probe = QgsVectorLayer(f"{E_GPKG}|layername={CL_FILE}", "probe", "ogr")
check("restyled as black dashes, in the project and in the file",
      is_dashed_black(dec2.renderer().symbol())
      and is_dashed_black(probe.renderer().symbol()))
del probe
check("and the log says so", "renamed" in tab.log.toPlainText()
      and "restyled" in tab.log.toPlainText())
dec2.rollBack()

F = tempfile.mkdtemp(prefix="proj restyled ")
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
project.write(os.path.join(F, "event F.qgz"))
os.makedirs(os.path.join(F, "gpkg_files"))
mine = dec2_file(os.path.join(F, "gpkg_files", f"{CL_FILE}.gpkg"), "20,160,60")
project.addMapLayer(mine)
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "0 1002000, 0 1000000))")
measure(EID)
tab._draw_centerline()
check("a file restyled by hand keeps its own colour (renamed all the same)",
      tab._existing_centerline_layer() is mine
      and mine.renderer().symbol().color().name() == "#14a03c"
      and mine.name() == CL_NAME)
mine.rollBack()

print("\n=== “Centerline layer”: measure a line you already have ===")
G = tempfile.mkdtemp(prefix="proj existing ")
project.clear()
project.setCrs(QgsCoordinateReferenceSystem("EPSG:3338"))
project.write(os.path.join(G, "event G.qgz"))
total = outline("Total Area", "POLYGON((0 1000000, 400 1000000, 400 1002000, "
                              "0 1002000, 0 1000000))")
# drawn by hand: straight down the slide, 2 km, no fields at all
hand = lines_layer("My centerline", ["LINESTRING(200 1000000, 200 1002000)"])
labels = [tab._cl_line_combo.itemText(i) for i in range(tab._cl_line_combo.count())]
check(f"the picker lists line layers only ({labels})",
      labels[0].startswith("Auto") and "My centerline" in labels
      and "Total Area" not in labels)
c = measure("Slide G")
check("Auto, nothing drawn: Re-measure waits",
      not tab.remeasure_btn.isEnabled() and not tab.sample_btn.isEnabled())
pick(hand)
check("picking a line layer enables Re-measure and Sample elevation",
      tab.remeasure_btn.isEnabled() and tab.sample_btn.isEnabled())
tab.log.clear()
tab._remeasure_centerline()
check(f"Re-measure reads it: {c.get('length') or 0:.0f} m (~2000)",
      c.get("length") is not None and abs(c["length"] - 2000) < 40)
check(f"the row says where the length came from ({c.get('length_method')!r})",
      c["length_method"] == "from “My centerline”"
      and c["cl_layer_id"] == hand.id()
      and "from “My centerline”" in tab.log.toPlainText()
      and "from “My centerline”" in tab.length_out.text())
check("nothing written into a layer without the fields",
      hand.fields().count() == 0 and hand.featureCount() == 1
      and not hand.isModified())

print("\n=== which line, when the layer holds several ===")
mixed = lines_layer("Old centerlines",
                    ["LINESTRING(0 1000000, 0 1003000)",          # 3 km, another slide
                     "LINESTRING(100 1000000, 100 1001500)",      # 1.5 km, this slide
                     "LINESTRING(300 1000000, 300 1000500)"],     # 0.5 km
                    slides=["Other slide", "Slide G", "Other slide"])
pick(mixed)
tab._remeasure_centerline()
check(f"the one whose slide field names the slide ({c['length']:.0f} m ~1500)",
      abs(c["length"] - 1500) < 30)
short = [f.id() for f in mixed.getFeatures() if f.geometry().length() < 600]
mixed.selectByIds(short)
tab.log.clear()
tab._remeasure_centerline()
check(f"…but a line selected on the map wins ({c['length']:.0f} m ~500)",
      abs(c["length"] - 500) < 10 and "selected" in tab.log.toPlainText())
mixed.removeSelection()
bare = lines_layer("Sketches", ["LINESTRING(0 1000000, 0 1000500)",
                                "LINESTRING(50 1000000, 50 1002500)"])
pick(bare)
tab.log.clear()
tab._remeasure_centerline()
check(f"no slide field, nothing selected: the longest ({c['length']:.0f} m ~2500)",
      abs(c["length"] - 2500) < 50 and "longest" in tab.log.toPlainText())
empty = lines_layer("Empty lines", [])
pick(empty)
tab.log.clear()
tab._remeasure_centerline()
check("a layer with no line says so, and keeps the last length",
      "holds no line" in tab.log.toPlainText() and abs(c["length"] - 2500) < 50)

print("\n=== Sample elevation reads the picked line ===")
from osgeo import gdal, osr
DEM = os.path.join(G, "dem.tif")
ds = gdal.GetDriverByName("GTiff").Create(DEM, 40, 400, 1, gdal.GDT_Float32)
ds.SetGeoTransform((-500, 25, 0, 1004000, 0, -10))     # x -500..500, y 1000000..1004000
srs = osr.SpatialReference(); srs.ImportFromEPSG(3338)
ds.SetProjection(srs.ExportToWkt())
import numpy as np
rows = np.arange(400, dtype=np.float32)
y = 1004000 - 10 * (rows + 0.5)                     # each row's centre
z = np.repeat(((1004000 - y) / 4.0)[:, None], 40, axis=1).astype(np.float32)
band = ds.GetRasterBand(1)
band.SetNoDataValue(-9999)                          # before WriteArray (GDAL 3.12)
band.WriteArray(z)
ds.FlushCache(); ds = None
dem = QgsRasterLayer(DEM, "DEM", "gdal")
project.addMapLayer(dem)
pick(hand)
tab._remeasure_centerline()                          # back to the hand-drawn line
tab._dem_combo.setCurrentIndex(tab._dem_combo.findData(dem.id()))
check(f"picking the DEM samples along it: drop {c.get('drop') or 0:.0f} m (~500)",
      c.get("drop") is not None and abs(c["drop"] - 500) < 15
      and c.get("reach_angle") is not None)
pick(mixed)                                          # another line, not measured yet
tab.log.clear()
tab._sample_elevation_current()
check(f"Sample on a newly picked line measures it first "
      f"({c['length']:.0f} m, drop {c['drop']:.0f} m ~375)",
      abs(c["length"] - 1500) < 30 and abs(c["drop"] - 375) < 15
      and c["cl_layer_id"] == mixed.id()
      and "re-measured" in tab.log.toPlainText())

print("\n=== Draw centerline goes back to Auto; a removed pick falls back too ===")
pick(hand)
tab._draw_centerline()
check("drawing puts the picker back on Auto, reading the drawn line",
      tab._cl_line_combo.currentData() is None
      and tab._existing_centerline_layer().name() == "Slide G_centerline"
      and ("medial axis" in c["length_method"]
           or "major axis" in c["length_method"]))
tab._existing_centerline_layer().commitChanges()
pick(bare)
project.removeMapLayer(bare.id())
check("removing the picked layer puts the picker back on Auto",
      tab._cl_line_combo.currentData() is None
      and tab.remeasure_btn.isEnabled())

project.clear()
check("a new project: nothing to draw or re-measure",
      not tab.centerline_btn.isEnabled() and not tab.remeasure_btn.isEnabled())
dock.teardown()
_restore_settings()
print(f"\n{OK} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
# Shut down in QGIS's own order (see test_outline_saved.py): QGIS 4 segfaults
# if the dock's editing layers outlive their providers at interpreter exit.
del dock, tab
import gc; gc.collect()
app.exitQgis()
sys.exit(1 if FAIL else 0)
