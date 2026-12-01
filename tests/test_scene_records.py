"""Every layer and GeoTIFF the tabs make records which scenes it shows.

The metadata CSV used to work its scenes out at export time from file names and
the JSON beside them. The audit of the 17 projects with exported viewers
(2026-12-01) found every gap was a layer that could not see: a streamed Planet
preview (2026-06-15's whole figure: an empty CSV), a run whose metadata.json a
re-run under the same event ID overwrote (Illiamna's 2026-08-09 after), and an
unsaved project reading the shared folder as its own (196 scenes of every
event). So each tab records its scenes where it makes them (provenance.py), and
the CSV reads that first. Pinned here:

  * the record: archive/dataset from the ID, a Planet ID's own time, JSON round
    trip, a GeoTIFF's LANDSLIDE_SCENES item, a layer's landslide/scenes property;
  * the CSV: records first; an unsaved project lists only what its layers read;
    a run whose metadata.json was overwritten keeps its IDs (record) or at least
    its side and day (no record); a Maxar delivery's .IMD; what an old layer's
    name says (Planet preview, Sentinel-2 preview, streamed COG, SAR change);
  * the tabs: a Run's GeoTIFFs and layers, a Sentinel-2 preview, a Planet tile
    preview and render (dBrightness: both sides), a SAR amplitude and a change
    map's scenes, and the 3D tab gathering it all -- an old Planet preview with
    no record found again through the project's Planet search.

Synthetic data only (the repo is public).
"""
import json
import os
import shutil
import sys
import tempfile
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from qgis.core import QgsApplication, QgsProject, QgsRasterLayer   # noqa: E402
QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
# That prefix leaves only the gdal provider; a Planet tile preview is an XYZ layer
# and needs the real 'wms' one (as in test_planet_preview_clip.py).
for _plug in ([os.path.join(os.environ["QGIS_PREFIX"], "..", "PlugIns", "qgis")]
              if os.environ.get("QGIS_PREFIX") else []) + [
        "/Applications/QGIS-LTR.app/Contents/PlugIns/qgis",
        "/Applications/QGIS.app/Contents/PlugIns/qgis"]:
    if os.path.isdir(_plug):
        QgsApplication.setPluginPath(_plug)
        break
app = QgsApplication([], True)
app.initQgis()
from qgis.PyQt.QtCore import QObject                                  # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow, QWidget                  # noqa: E402
from osgeo import gdal, osr                                           # noqa: E402

from landslide_groundtruth import provenance as P                    # noqa: E402
from landslide_groundtruth import scene_manifest as M                # noqa: E402

OK = FAIL = 0


def check(msg, cond):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ok   {msg}")
    else:
        FAIL += 1
        print(f"  FAIL {msg}")


def tif(path, bands=1):
    """A small real GeoTIFF (UTM 6N), so GDAL can open and stamp it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ds = gdal.GetDriverByName("GTiff").Create(path, 8, 8, bands, gdal.GDT_Byte)
    ds.SetGeoTransform((440000.0, 10.0, 0.0, 6790080.0, 0.0, -10.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32606)
    ds.SetProjection(srs.ExportToWkt())
    for b in range(bands):
        ds.GetRasterBand(b + 1).Fill(100)
    ds = None
    return path


def ids(sections, key):
    return [r["scene_id"] for r in sections.get(key, [])]


TMP = tempfile.mkdtemp(prefix="scene records ")
EV = "20990115_1200"                     # 2099-01-15 12:00 UTC
S2_PRE = "S2B_MSIL2A_20990110T212519_R043_T06VVN_20990110T232136"
S2_POST = "S2C_MSIL2A_20990120T211511_R143_T06VVN_20990121T001714"
PL_PRE = "20990104_205129_85_2560"
PL_POST = "20990125_214057_38_2523"
S1_PRE = "S1D_IW_GRDH_1SDV_20990108T161227_20990108T161252_003876_006FF2_rtc"
S1_POST = "S1D_IW_GRDH_1SDV_20990120T161228_20990120T161253_004051_007607_rtc"

print("=== the record ===")
check("archive and dataset come from the ID",
      P.infer(S2_PRE) == (P.ARCHIVE_MPC, "sentinel-2-l2a")
      and P.infer("LC09_L2SP_067017_20990110_02_T1") == (P.ARCHIVE_MPC, "landsat-c2-l2")
      and P.infer(S1_PRE) == (P.ARCHIVE_MPC, "sentinel-1-rtc")
      and P.infer(PL_PRE) == (P.ARCHIVE_PLANET, "PSScene")
      and P.infer("NISAR_L2_PR_GCOV_X", collection="NISAR_L2_GCOV_V1")
      == (P.ARCHIVE_ASF, "NISAR_L2_GCOV_V1"))
check("a PlanetScope ID carries its own acquisition time",
      P.scene(PL_PRE, "pre")["acquired"] == "2099-01-04T20:51:29")
rec = [P.scene(PL_PRE, "pre", search="within 10 km"), P.scene("", "pre", "2099-01-04")]
back = P.loads(P.dumps(rec))
check("JSON round trip keeps the scenes that have an ID, and only those",
      len(back) == 1 and back[0]["id"] == PL_PRE and back[0]["search"] == "within 10 km")
check("unreadable or empty records are no scenes",
      P.loads("") == [] and P.loads("{not json") == [] and P.loads('{"a": 1}') == [])
check("a merged record lists each scene once per side",
      [s["id"] for s in P.merged([P.scene(S1_PRE, "pre")], [P.scene(S1_PRE, "pre"),
                                                            P.scene(S1_POST, "post")])]
      == [S1_PRE, S1_POST])

f = tif(os.path.join(TMP, "stamp", "x.tif"))
check("a GeoTIFF without a record has none", P.file_scenes(f) == [])
check("stamping writes the record into the GeoTIFF",
      P.stamp(f, [P.scene(S2_PRE, "pre")]) and [s["id"] for s in P.file_scenes(f)] == [S2_PRE])
junk = os.path.join(TMP, "stamp", "not_a_raster.tif")
with open(junk, "w") as fh:
    fh.write("x")
check("a file that is not a raster has no record, quietly", P.file_scenes(junk) == [])
lyr = QgsRasterLayer(f, "x")
check("a layer reading a stamped file shows its scenes", [s["id"] for s in P.of_layer(lyr)] == [S2_PRE])
P.set_layer(lyr, [P.scene(S2_POST, "post")])
check("…but its own record comes first", [s["id"] for s in P.of_layer(lyr)] == [S2_POST])

print("\n=== the CSV reads records first ===")
proj = os.path.join(TMP, "project")
os.makedirs(proj)
recs = {"layer:abc": [P.scene(PL_PRE, "pre", search="within 10 km of 61.1, -147.9")]}
secs = M.collect(proj, EV, records=recs)
r = (secs.get("planetscope") or [{}])[0]
check(f"a streamed preview's record is a row ({r})",
      r.get("scene_id") == PL_PRE and r.get("side") == "before"
      and r.get("acquired_utc") == "2099-01-04T20:51:29Z" and r.get("event_id") == EV)
check("… and its search line reaches imagery_details.txt",
      M.search_lines(secs) == ["PlanetScope: within 10 km of 61.1, -147.9"])

# an unsaved project: results land in the SHARED folder, which holds every event
shared = os.path.join(TMP, "shared")
pkg = os.path.join(shared, "qgis_packages")
mine = tif(os.path.join(pkg, "event_990115_1200_pre_2099-01-10_hdr.tif"))
other = tif(os.path.join(pkg, "event_980601_0000_pre_2098-05-30_hdr.tif"))
for ev, path, sid in (("event_990115_1200", mine, S2_PRE),
                      ("event_980601_0000", other, "S2A_MSIL2A_20980530T000000_R001_T06VVN_20980530T000001")):
    with open(os.path.join(pkg, f"{ev}_metadata.json"), "w") as fh:
        json.dump({"event_id": ev, "pre_scenes": [sid], "post_scenes": [],
                   "pre_dates": [os.path.basename(path)[22:32]], "layers": [path]}, fh)
everything = M.collect(shared, EV)
unsaved = M.collect("", EV, layers=[mine])
check("read as a project's own, the shared folder lists every event's scenes",
      len(ids(everything, "sentinel2")) == 2)
check("an unsaved project (no folder of its own) lists only what its layers read",
      ids(unsaved, "sentinel2") == [S2_PRE])

# a re-run under the same event ID overwrote metadata.json: run A's files remain
pkg = os.path.join(proj, "qgis_packages")
run_a_rec = tif(os.path.join(pkg, f"{EV}_post_2099-01-20_hdr.tif"))
P.stamp(run_a_rec, [P.scene(S2_POST, "post", "2099-01-20T21:15:11Z")])
run_a_old = tif(os.path.join(pkg, f"{EV}_post_2099-01-18_highlight.tif"))    # no record
run_b = tif(os.path.join(pkg, f"{EV}_pre_2099-01-10_hdr.tif"))
with open(os.path.join(pkg, f"{EV}_metadata.json"), "w") as fh:
    json.dump({"event_id": EV, "pre_scenes": [S2_PRE], "post_scenes": [],
               "pre_dates": ["2099-01-10"], "layers": [run_b]}, fh)
secs = M.collect(proj, EV)
s2 = {(r["side"], r["scene_id"], r["acquired_utc"][:10]) for r in secs.get("sentinel2", [])}
check(f"a run's metadata.json overwritten: its GeoTIFF's record still names it ({s2})",
      ("after", S2_POST, "2099-01-20") in s2 and ("before", S2_PRE, "2099-01-10") in s2)
check("… and one from before records keeps its side and day, ID n/a",
      ("after", M.NA, "2099-01-18") in s2)
# the same day's scene with an ID makes an ID-less row of that day redundant
tif(os.path.join(pkg, f"{EV}_post_2099-01-20_highlight.tif"))
secs = M.collect(proj, EV)
check("an ID-less row is dropped where that side and day has a row with an ID",
      [r["scene_id"] for r in secs["sentinel2"] if r["acquired_utc"][:10] == "2099-01-20"]
      == [S2_POST])

# a Maxar order delivery: the catalog ID is in the strip's .IMD
mdir = os.path.join(TMP, "maxar", "990116_01_P001_MUL")
mx = tif(os.path.join(mdir, "99JAN16213657-M2AS_R1C1-099999999999_01_P001.TIF"))
with open(os.path.join(mdir, "99JAN16213657-M2AS-099999999999_01_P001.IMD"), "w") as fh:
    fh.write('BEGIN_GROUP = IMAGE_1\n\tsatId = "WV03";\n\tCatId = "B0400000FAKE0010";\n'
             '\tfirstLineTime = 2099-01-16T21:36:51.129577Z;\nEND_GROUP = IMAGE_1\n')
secs = M.collect(proj, EV, layers=[mx])
r = (secs.get("maxar") or [{}])[0]
check(f"a Maxar delivery's tile names its strip's catalog ID, satellite and time ({r})",
      r.get("scene_id") == "B0400000FAKE0010" and r.get("dataset") == "WV03"
      and r.get("side") == "after" and r.get("acquired_utc") == "2099-01-16T21:36:51Z")

print("\n=== an old layer, by its name ===")
psearch = {"lat": 61.1, "lon": -147.9, "datetime_utc": "2099-01-15T12:00:00",
           "params": {"radius_km": 10, "pre_days": 30, "post_days": 30},
           "pre": [{"id": PL_PRE, "date": "2099-01-04T20:51:29Z"}],
           "post": [{"id": PL_POST, "date": "2099-01-25T21:40:57Z"},
                    {"id": "20990125_214059_11_2523", "date": "2099-01-25T21:40:59Z"}]}
got = M.layer_name_scenes("PlanetScope before 2099-01-04", planet_search=psearch)
check("a Planet preview: the search's scene of that side and day",
      [s["id"] for s in got] == [PL_PRE] and got[0]["side"] == "pre" and got[0]["search"])
got = M.layer_name_scenes("PlanetScope after 2099-01-25 (2 scenes stitched) · preview only",
                          planet_search=psearch)
check("… two stitched, two that day: both", sorted(s["id"] for s in got)
      == sorted([PL_POST, "20990125_214059_11_2523"]))
got = M.layer_name_scenes("PlanetScope after 2099-01-25", planet_search=psearch)
check("… one shown but two that day: which is a guess, so the day alone",
      [(s["id"], s["acquired"]) for s in got] == [("", "2099-01-25")])
osearch = {"pre": [{"id": S2_PRE, "date": "2099-01-10T21:25:19Z", "source": "Sentinel-2"}]}
got = M.layer_name_scenes("S2 pre 2099-01-10", optical_search=osearch)
check("a Sentinel-2 preview: the one scene of that day", [s["id"] for s in got] == [S2_PRE])
url = ("/vsicurl/https://x.blob.core.windows.net/sentinel2-l2/06/V/VN/2099/01/10/"
       "S2B_MSIL2A_20990110T212519_N0512_R043_T06VVN_20990110T232136.SAFE/GRANULE/x.tif?sig=1")
got = M.layer_name_scenes("S2 pre 2099-01-10", url)
check("a streamed COG names its scene in the URL", [s["id"] for s in got] == [S2_PRE])
got = M.layer_name_scenes("S1 change log-ratio 2099-01-08→2099-01-20 (t160 VV, 7×7)")
check("a SAR change layer (a faded temp copy): its two dates",
      [(s["side"], s["acquired"], s["dataset"]) for s in got]
      == [("pre", "2099-01-08", "sentinel-1-rtc"), ("post", "2099-01-20", "sentinel-1-rtc")])
check("any other name: nothing", M.layer_name_scenes("Hillshade (multidirectional)") == [])

print("\n=== the tabs record what they make ===")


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
    def setExtent(s, r): pass
    def refresh(s): pass


class FakeIface(QObject):
    def __init__(s):
        super().__init__(); s._bar = FakeBar(); s._c = FakeCanvas(); s._w = QMainWindow()
    def messageBar(s): return s._bar
    def mapCanvas(s): return s._c
    def mainWindow(s): return s._w
    def addDockWidget(s, *a): pass
    def removeDockWidget(s, *a): pass
    def activeLayer(s): return None


from landslide_groundtruth.dock import LandslideDock                   # noqa: E402
project = QgsProject.instance()
project.clear()
dock = LandslideDock(FakeIface())
RESULTS = os.path.join(TMP, "dock project")
os.makedirs(RESULTS)
dock.results_dir = lambda: RESULTS
project.setFileName(os.path.join(RESULTS, "p.qgz"))

# a Sentinel-2 Run
rpkg = os.path.join(RESULTS, "qgis_packages")
pre_t = tif(os.path.join(rpkg, f"{EV}_pre_2099-01-10_hdr.tif"), 3)
post_t = tif(os.path.join(rpkg, f"{EV}_post_2099-01-20_hdr.tif"), 3)
dndsi = tif(os.path.join(rpkg, f"{EV}_dndsi_2099-01-10_vs_2099-01-20.tif"))
dock._search_result = {"lat": 61.1, "lon": -147.9, "datetime_utc": "2099-01-15T12:00:00",
                       "params": {"radius_km": 15, "pre_days": 30, "post_days": 30,
                                  "max_cloud": 50},
                       "pre": [{"id": S2_PRE, "date": "2099-01-10T21:25:19Z",
                                "source": "Sentinel-2"}],
                       "post": [{"id": S2_POST, "date": "2099-01-20T21:15:11Z",
                                 "source": "Sentinel-2"}]}
dock._load_layers([pre_t, post_t, dndsi],
                  {"sensor": "s2", "pre_scenes": [S2_PRE], "post_scenes": [S2_POST],
                   "pre_dates": ["2099-01-10"], "post_dates": ["2099-01-20"]})
by_file = {os.path.basename(p): [s["id"] for s in P.file_scenes(p)] for p in (pre_t, post_t, dndsi)}
check(f"a Run's GeoTIFFs carry their scenes; the change product both ({by_file})",
      by_file == {os.path.basename(pre_t): [S2_PRE], os.path.basename(post_t): [S2_POST],
                  os.path.basename(dndsi): [S2_PRE, S2_POST]})
run_layers = [l for l in project.mapLayers().values() if l.source() == pre_t]
r0 = P.layer_scenes(run_layers[0]) if run_layers else []
check("… and so do their layers, with the time and the search",
      [s["id"] for s in r0] == [S2_PRE] and r0[0]["acquired"] == "2099-01-10T21:25:19Z"
      and "within 15 km" in r0[0]["search"])

# a Sentinel-2 preview (a temp file, gone after a restart: the layer must say)
dock._preview_records = {"S2 post 2099-01-20": [P.from_candidate(
    dock._search_result["post"][0], "post")]}
prev = QgsRasterLayer(tif(os.path.join(TMP, "tmp", "landslide_preview_x.tif"), 3),
                      "S2 post 2099-01-20")
dock._tag_preview(prev, "S2 post 2099-01-20")
check("a Sentinel-2 preview layer records its scene", [s["id"] for s in P.layer_scenes(prev)]
      == [S2_POST])

# a Planet tile preview and a Planet render (no tile is ever fetched here)
pt = dock.planet_tab
pt._search_result = psearch
pt._preview_group = "Planet preview"
pt._add_tile_layer("PlanetScope before 2099-01-04", "fakehash0000", (PL_PRE,))
tiles = [l for l in project.mapLayers().values() if l.providerType() == "wms"]
tr = P.layer_scenes(tiles[0]) if tiles else []
check("a Planet tile preview (a stream: no file) records its scene, side and time",
      [(s["id"], s["side"], s["acquired"]) for s in tr]
      == [(PL_PRE, "pre", "2099-01-04T20:51:29Z")] and "no key" not in json.dumps(tr))
check("… and its layer source still holds no key", "api_key" not in tiles[0].source())
pdir = os.path.join(RESULTS, "planet")
ppre = tif(os.path.join(pdir, f"event_990115_1200_pre_{PL_PRE}_planet_hdr.tif"), 3)
ppost = tif(os.path.join(pdir, "event_990115_1200_post_20990125_2scenes_abcd1234_planet_hdr.tif"), 3)
pdb = tif(os.path.join(pdir, "event_990115_1200_dbright_x_vs_y.tif"))
pt.task = SimpleNamespace(result={"pre": ppre, "post": ppost, "dbright": pdb, "tone": "hdr",
                                  "scenes": {"pre": [PL_PRE],
                                             "post": [PL_POST, "20990125_214059_11_2523"]}},
                          isCanceled=lambda: False)
pt.dbright_check.setChecked(True)
pt._on_detail_done()
check("the render replaced the tile preview it was picked from (as before)",
      not pt._preview_layers)
got = {k: sorted(s["id"] for s in P.file_scenes(p)) for k, p in
       (("pre", ppre), ("post", ppost), ("dbright", pdb))}
check(f"a Planet render's GeoTIFFs carry their scenes; dBrightness both sides ({got})",
      got == {"pre": [PL_PRE], "post": sorted([PL_POST, "20990125_214059_11_2523"]),
              "dbright": sorted([PL_PRE, PL_POST, "20990125_214059_11_2523"])})

# SAR: an amplitude scene, and a change map's roles
st = dock.sar_tab
st._search_result = {"lat": 61.1, "lon": -147.9, "datetime_utc": "2099-01-15T12:00:00",
                     "params": {"radius_km": 15, "pre_days": 30, "post_days": 30},
                     "pre": [{"id": S1_PRE, "date": "2099-01-08T16:12:40Z",
                              "source": "Sentinel-1"}],
                     "post": [{"id": S1_POST, "date": "2099-01-20T16:12:40Z",
                               "source": "Sentinel-1"}]}
check("a radar scene's side comes from the search",
      st._scene_of(st._search_result["post"][0])["side"] == "post")
st.dt_edit.setDateTime(st.dt_edit.dateTime().fromString("2099-01-15 12:00", "yyyy-MM-dd HH:mm"))
check("… and, not in it, from its date against the event",
      st._scene_of({"id": "S1A_IW_GRDH_1SDV_20990101T000000_X", "date": "2099-01-01T00:00:00Z",
                    "source": "Sentinel-1"})["side"] == "pre")
roles = {"post": st._search_result["post"][0], "pre0": st._search_result["pre"][0]}
check("a change map records every scene it was computed from",
      sorted((s["side"], s["id"]) for s in st._roles_scenes(roles))
      == [("post", S1_POST), ("pre", S1_PRE)])
amp = tif(os.path.join(RESULTS, "sar", "amplitude", "S1_2099-01-08_desc_t160_VV_20m.tif"))
st._preview_mode, st._preview_smooth = "run", 0
st._amp_group, st._preview_added, st._quick_layers, st._preview_saved = "SAR", [], [], []
st.layover_check.setChecked(False)
ok = st._amp_file_ready(amp, "S1 before 2099-01-08", st._search_result["pre"][0])
check("a Run's amplitude GeoTIFF and layer record their scene",
      ok and [s["id"] for s in P.file_scenes(amp)] == [S1_PRE]
      and [s["id"] for s in P.layer_scenes(st._preview_added[-1])] == [S1_PRE])

print("\n=== the 3D tab gathers them, and finds an old preview again ===")
v3d = dock.viewer3d_tab
os.makedirs(pdir, exist_ok=True)
with open(os.path.join(pdir, "search.json"), "w") as fh:
    json.dump(psearch, fh)
# a Planet preview from before records: a stream, its name the only clue
old_uri = ("type=xyz&crs=EPSG:3857&format=&url=https://tiles1.planet.com/data/v1/layers/"
           "oldhash/{z}/{x}/{y}")
old = QgsRasterLayer(old_uri, "PlanetScope after 2099-01-25 (2 scenes stitched)", "wms")
project.addMapLayer(old)
recs = v3d._layer_records()
check("records from every imagery layer, keyed by file (or the layer, for a stream)",
      pre_t in recs and dndsi in recs and amp in recs and ppre in recs
      and f"layer:{old.id()}" in recs)
check("an old Planet preview with no record: its scenes from the project's Planet search",
      sorted(s["id"] for s in recs.get(f"layer:{old.id()}", []))
      == sorted([PL_POST, "20990125_214059_11_2523"]))
secs = M.collect(v3d._own_results_dir(), EV, records=recs)
check(f"so a figure made of previews has a CSV ({ {k: len(v) for k, v in secs.items()} })",
      PL_PRE in ids(secs, "planetscope") and PL_POST in ids(secs, "planetscope")
      and S2_PRE in ids(secs, "sentinel2") and S1_PRE in ids(secs, "sar_sentinel1"))
project.setFileName("")
check("an unsaved project has no folder of its own", v3d._own_results_dir() == "")

project.clear()
dock.teardown()
shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{OK} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
# Shut down in QGIS's own order (see test_outline_saved.py): QGIS segfaults at
# exit if the dock's layers outlive their providers -- and so do the layers this
# file made itself and never handed to the project.
del dock, v3d, pt, st, lyr, prev, old, tiles, run_layers
import gc; gc.collect()
app.exitQgis()
sys.exit(1 if FAIL else 0)
