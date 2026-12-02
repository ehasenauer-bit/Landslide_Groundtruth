"""The Sentinel-2 / Landsat tab warns when a Run left out a scene that was ticked.

A ticked ID the catalogue no longer returns (or a scene corrupt on Planetary
Computer) is composited without, so the layer files name fewer dates than the
rows that were ticked. The pipeline reports them in result.json's `dropped`
(tests/test_s2_run_dates.py); this pins that the tab names each one in the
message bar by the date its row showed, and says nothing when nothing was dropped.

Run with tests/run_all.sh, or directly with QGIS's bundled python. No network.
"""
import os, sys, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from qgis.core import QgsApplication
QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], True); app.initQgis()
from qgis.PyQt.QtWidgets import QMainWindow, QWidget
from qgis.PyQt.QtCore import QObject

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
    def __init__(s): super().__init__(); s.msgs = []
    def pushMessage(s, *a, **k): s.msgs.append(("msg",) + a)
    def pushInfo(s, t, m): s.msgs.append(("info", t, m))
    def pushWarning(s, t, m): s.msgs.append(("warn", t, m))
    def pushCritical(s, t, m): s.msgs.append(("crit", t, m))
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
    def messageBar(s): return s._bar
    def mapCanvas(s): return s._c
    def mainWindow(s): return s._w
    def addDockWidget(s, *a): pass
    def removeDockWidget(s, *a): pass
    def activeLayer(s): return None


from landslide_groundtruth.dock import LandslideDock
iface = FakeIface()
dock = LandslideDock(iface)
dock.project_edit.setText(tempfile.mkdtemp(prefix="s2_dropped_"))
bar = iface._bar

GONE = "S2C_MSIL2A_20260720T213531_R086_T05VMG_20260721T004010"
KEPT = "S2C_MSIL2A_20260710T213531_R086_T05VMG_20260711T003308"
POST = "S2C_MSIL2A_20260809T213531_R086_T05VMG_20260810T001857"
dock._search_result = dict(
    pre=[dict(id=GONE, date="2026-07-20T21:35:31.024000", source="Sentinel-2"),
         dict(id=KEPT, date="2026-07-10T21:35:31.024000", source="Sentinel-2")],
    post=[dict(id=POST, date="2026-08-09T21:35:31.024000", source="Sentinel-2")])
dock._run_radius = 3.0
base = dict(status="ok", sensor="s2", n_pre_scenes=1, n_post_scenes=1,
            pre_scenes=[KEPT], post_scenes=[POST],
            pre_dates=["2026-07-10"], post_dates=["2026-08-09"], layers=[])

print("=== a Run that left a ticked scene out says which ===")
bar.msgs.clear()
dock._load_layers([], dict(base, dropped=[dict(id=GONE, side="pre",
                                              why="not found in sentinel-2-l2a")]))
warns = [m for k, t, m in bar.msgs if k == "warn" and "left out" in m]
check("one message-bar warning names it", len(warns) == 1)
check(f"... by the date its row showed: {warns[0] if warns else ''!r}",
      bool(warns) and "pre 2026-07-20" in warns[0])
log = dock.log.toPlainText()
check("the Run log has the ID and why", GONE in log and "not found in sentinel-2-l2a" in log)

print("\n=== nothing dropped, nothing said ===")
bar.msgs.clear()
dock._load_layers([], dict(base, dropped=[]))
check("no left-out warning", not any("left out" in m for _k, _t, m in bar.msgs))
bar.msgs.clear()
dock._load_layers([], base)                       # an older pipeline's result.json
check("an older result without `dropped` is fine too",
      not any("left out" in m for _k, _t, m in bar.msgs))

print(f"\n{OK} ok, {FAIL} failed")
sys.exit(1 if FAIL else 0)
