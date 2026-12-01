"""The Sentinel-2 / Landsat tab says what its search left out, and never calls a
failed search "Found 0".

Run with tests/run_all.sh, or directly with QGIS's bundled python:
    /Applications/QGIS-LTR.app/Contents/Frameworks/bin/python3 tests/test_s2_search_report.py

The 2026-11-20 audit of what keeps scenes from this tab found: a side that filled
dropped the rest of its window with no note (Willow 2026-10-29: 76 pre scenes
never read), the notes that did exist reached only the Log, a failed search read
"Found 0" because the tab never read search.json's 'failed' (planet_tab got that
fix in cd036e5), and unticking the cloud filter listed fewer usable scenes than
leaving it on (Willow 2026-11-14 at 0.0% dropped). Drives the real _on_search_done
and _search with search.json-shaped results; no network.
"""
import os, sys, tempfile
from types import SimpleNamespace
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "qgis_plugin")
sys.path.insert(0, PKG)

from qgis.core import QgsApplication
QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], True); app.initQgis()
from qgis.PyQt.QtWidgets import QLabel, QMainWindow, QWidget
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


from landslide_groundtruth import dock as dock_mod
from landslide_groundtruth.dock import LandslideDock
iface = FakeIface()
dock = LandslideDock(iface)
dock.project_edit.setText(tempfile.mkdtemp(prefix="s2_search_report_"))
dock.footprint_check.setChecked(False)
bar = iface._bar


def row(day, tile, cloud=5.0, src="Sentinel-2", month=11):
    return dict(id=f"S2B_MSIL2A_2026{month:02d}{day:02d}T212739_R043_{tile}",
                date=f"2026-{month:02d}-{day:02d}T21:27:39", gap_days=abs(day - 29),
                aoi_cloud_pct=cloud, cloud_pct=cloud, source=src, thumb_url=None,
                geometry=None, bbox=None)


def search_done(**result):
    bar.msgs.clear()
    base = dict(pre=[], post=[], notes=[], lat=61.729285, lon=-149.075769,
                params=dict(radius_km=15.0))
    base.update(result)
    dock.task = SimpleNamespace(result=base)
    dock._on_search_done()
    return [m for m in bar.msgs if m[0] in ("info", "warn")]


ERR = "s2: ConnectionError: planetarycomputer.microsoft.com did not answer"
PRE = [row(28, t, month=10) for t in ("06VVP", "06VUP", "05VPJ")]   # one pass, 3 tiles
POST = [row(2, "06VVP"), row(14, "06VVP", 0.0)]

print("=== a search that raised before searching anything ===")
msgs = search_done(notes=[ERR], failed=[ERR], withheld=[])
warns = [m for m in msgs if m[0] == "warn"]
check("it is reported as a FAILED search", warns and "Search failed" in warns[0][2])
check("with the reason", warns and "ConnectionError" in warns[0][2])
check("and never as 'Found 0 … scenes'", not any("Found 0" in m[2] for m in msgs))
check("the Log says so too", "Search FAILED" in dock.log.toPlainText())

print("\n=== Auto: Sentinel-2 answered, Landsat didn't ===")
LERR = "landsat: ReadTimeout: no answer in 60 s"
msgs = search_done(pre=PRE, post=POST, failed=[LERR], withheld=[])
check("a warning, not a quiet info", [m[0] for m in msgs] == ["warn"])
check("that still says what was found", msgs and "Found 3 pre / 2 post" in msgs[0][2])
check("and names what wasn't searched", msgs and "Not searched: " + LERR in msgs[0][2])

print("\n=== what the window held that isn't listed reaches the message bar ===")
W = [dict(source="Sentinel-2", side="pre", listed=3, listed_passes=1, hidden=9,
          unlisted=40, unlisted_passes=16, why="cap", limit=12, cap=50.0),
     dict(source="Sentinel-2", side="post", listed=2, listed_passes=2, hidden=2,
          unlisted=0, unlisted_passes=0, why=None, limit=18, cap=50.0)]
msgs = search_done(pre=PRE, post=POST, withheld=W,
                   notes=["Sentinel-2 before: 3 scene(s) on 1 date(s) listed. Not "
                          "listed: 9 cloudier than 50% over the AOI; 40 on 16 earlier "
                          "date(s) — the list stops once 12 dates have a scene under 50%."])
info = [m[2] for m in msgs if m[0] == "info"]
check("one info line", len(info) == 1 and not any(m[0] == "warn" for m in msgs))
check("counts dates, not tiles: 3 pre rows are 1 date",
      info and "Found 3 pre / 2 post candidate scenes on 1 / 2 dates" in info[0])
check("and says what is not listed, summed over the sides",
      info and "Not listed: 11 cloudier than 50%, 40 farther from the event" in info[0])
check("the per-side line is in the Log", "40 on 16 earlier date(s)" in dock.log.toPlainText())
heads = [w.text() for w in dock.findChildren(QLabel) if w.text().startswith("<b>Before")]
check(f"gallery header counts dates too: {heads}",
      heads and heads[-1] == "<b>Before</b> (3 scenes on 1 date)")

print("\n=== nothing withheld, or an older search.json ===")
msgs = search_done(pre=PRE, post=POST, withheld=[dict(W[1], hidden=0)])
check("no 'Not listed' when everything is listed",
      msgs and "Not listed" not in msgs[0][2] and msgs[0][0] == "info")
msgs = search_done(pre=PRE, post=POST)
check("no 'withheld' / 'failed' keys: the old 'Found' info, no crash",
      msgs and msgs[0][0] == "info" and "Found 3 pre / 2 post" in msgs[0][2])

print("\n=== an ordinary empty search still says 'Found 0' ===")
msgs = search_done(withheld=[])
check("'Found 0 pre / 0 post' as info, no warning",
      any(m[0] == "info" and "Found 0 pre / 0 post" in m[2] for m in msgs)
      and not any(m[0] == "warn" for m in msgs))

print("\n=== the unticked filter asks for MORE rows, and a Run is unchanged ===")
sent = []


class FakeTask:
    def __init__(s, python, script, project, args, out, result_name=None):
        sent.append(list(args))
        sig = SimpleNamespace(connect=lambda *a, **k: None)
        s.logLine = s.taskCompleted = s.taskTerminated = sig
    def cancel(s): pass


real_task, real_qgsapp = dock_mod.PipelineTask, dock_mod.QgsApplication
dock_mod.PipelineTask = FakeTask
dock_mod.QgsApplication = SimpleNamespace(
    taskManager=lambda: SimpleNamespace(addTask=lambda t: None))
dock.pipeline_launch = lambda: ("python", "run_single.py", ROOT)
dock.lat_edit.setText("61.729285")
dock.lon_edit.setText("-149.075769")
dock.cloud_spin.setValue(35)


def value(args, flag):
    return args[args.index(flag) + 1] if flag in args else None


try:
    dock.cloud_filter_check.setChecked(True)
    dock._search(); dock._busy(False)
    on = sent[-1]
    check("ticked: the spin's value, no --show-cloudy",
          value(on, "--max-cloud") == "35" and "--show-cloudy" not in on)
    dock.cloud_filter_check.setChecked(False)
    dock._search(); dock._busy(False)
    off = sent[-1]
    check("unticked: still searches out to the spin's value ...",
          value(off, "--max-cloud") == "35")
    check("... and asks for the cloudier ones near the event too", "--show-cloudy" in off)
    check("the search is a search", "--search-only" in off)
    c = dock._collect()
    check("a Run unticked keeps 'no cap' (--max-cloud 100), no --show-cloudy",
          c and value(c[4], "--max-cloud") == "100" and "--show-cloudy" not in c[4])
finally:
    dock_mod.PipelineTask, dock_mod.QgsApplication = real_task, real_qgsapp
    dock.task = None

dock.teardown()
print(f"\n{OK} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
