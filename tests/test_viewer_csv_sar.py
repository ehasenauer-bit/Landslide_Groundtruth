#!/usr/bin/env python3
"""The metadata CSV lists the SAR an older project left in the SHARED folder.

Before results followed the project folder, the SAR tab wrote into the shared
out/interactive/sar beside the figure's Run. That folder holds every event's
files, under names with no event or place in them, and a project's change
layers often read a temp copy or have left the project. So the 3D tab picks
this event's files by date (from the name) and by place (the raster has to
cover the figure's centre) -- a same-named file may since hold another place.

Synthetic GeoTIFFs only (the repo is public).
"""
import json
import os
import sys
import tempfile
from datetime import date, datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from qgis.core import QgsApplication, QgsProject, QgsRasterLayer       # noqa: E402

QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], False)
app.initQgis()

from osgeo import gdal, osr                                             # noqa: E402
from landslide_groundtruth.viewer3d_tab import Viewer3DTab             # noqa: E402
from landslide_groundtruth import scene_manifest as M                  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


WHERE = (-147.97, 61.24)              # (lon, lat): the figure's centre, UTM 6N ~ (448 km, 6790 km)


def tif(path, x0, y0, size=16000.0, epsg=32606):
    """A 4x4 float GeoTIFF whose extent starts at (x0, y0) metres."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ds = gdal.GetDriverByName("GTiff").Create(path, 4, 4, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((x0, size / 4, 0.0, y0 + size, 0.0, -size / 4))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    ds.SetProjection(srs.ExportToWkt())
    ds = None
    return path


HERE, AWAY = (440000.0, 6782000.0), (600000.0, 6782000.0)


class Det:
    origin_utc = datetime(2099, 1, 15, 12, 0)
    event_id = "20990115_1200"


class Dock:
    detection = Det()

    def __init__(self, results):
        self._r = results

    def results_dir(self):
        return self._r


class Tab:                            # just enough of the tab for _used_files
    _used_files = Viewer3DTab._used_files
    _own_results_dir = Viewer3DTab._own_results_dir
    _event_day = Viewer3DTab._event_day
    _event_sar = Viewer3DTab._event_sar
    _raster_covers = staticmethod(Viewer3DTab._raster_covers)

    def __init__(self, results):
        self.dock = Dock(results)


with tempfile.TemporaryDirectory() as root:
    proj = os.path.join(root, "project")
    os.makedirs(proj)
    shared = os.path.join(root, "shared")
    sar = os.path.join(shared, "sar")

    # this event's: brackets 2099-01-15 and covers the slide
    lr = tif(os.path.join(sar, "change", "S1_change_log-ratio_2099-01-08_to_2099-01-20"
                                         "_t160_VV_7x7_20m_lee5_rn_a8.tif"), *HERE)
    mt = tif(os.path.join(sar, "change", "S1_change_MT_int-corr_3xpre_to_2099-01-20"
                                         "_t160_VV_7x7_20m_lee5_rn_a8.tif"), *HERE)
    amp = tif(os.path.join(sar, "amplitude", "S1_2099-01-08_desc_t160_VV_20m.tif"), *HERE)
    # the right dates, but the file now holds another place (same name, overwritten)
    moved = tif(os.path.join(sar, "change", "NISAR_change_log-ratio_2099-01-06_to_2099-01-22"
                                            "_t14_HH_7x7_20m_lee5_rn_a8.tif"), *AWAY)
    # the right place, but another event's dates
    later = tif(os.path.join(sar, "change", "S1_change_log-ratio_2099-03-01_to_2099-03-13"
                                            "_t160_VV_7x7_20m_lee5_rn_a8.tif"), *HERE)
    before_ev = tif(os.path.join(sar, "change", "S1_change_log-ratio_2098-12-01_to_2098-12-13"
                                                "_t160_VV_7x7_20m_lee5_rn_a8.tif"), *HERE)
    far_amp = tif(os.path.join(sar, "amplitude", "S1_2099-09-01_desc_t160_VV_20m.tif"), *HERE)
    # the figure's Run, beside it in the shared folder
    pre = tif(os.path.join(shared, "qgis_packages", "event_990115_1200_pre_2099-01-10_hdr.tif"),
              *HERE)

    tab = Tab(proj)
    # a saved project: its folder is its own (an unsaved one has none, below)
    QgsProject.instance().setFileName(os.path.join(proj, "project.qgz"))
    picked = tab._event_sar(sar, WHERE, date(2099, 1, 15))
    names = sorted(os.path.basename(p) for p in picked)
    check("this event's change maps and amplitude: dates fit and the raster covers the slide",
          names == sorted(os.path.basename(p) for p in (lr, mt, amp)), names)
    check("a same-named file that now holds another place is left out",
          moved not in picked)
    check("change maps that do not bracket the event, and far-off amplitudes, are left out",
          not {later, before_ev, far_amp} & set(picked))

    lyr = QgsRasterLayer(pre, "event_990115_1200_pre_2099-01-10_hdr")
    check("fixture layer loads", lyr.isValid())
    QgsProject.instance().addMapLayer(lyr)
    used = tab._used_files([lyr], [], WHERE)
    check("_used_files: the project's layer files plus this event's shared SAR",
          pre in used and {lr, mt, amp} <= set(used) and moved not in used, used)
    check("...no shared SAR without the figure's centre",
          not any(os.sep + "sar" + os.sep in p for p in tab._used_files([lyr], [], None)))

    # the project's own sar/ is the manifest's to read whole; never picked twice
    own = Tab(shared)                 # a project whose own folder IS that one
    check("a project's own sar/ is not treated as a shared one",
          not any(os.sep + "sar" + os.sep in p for p in own._used_files([lyr], [], WHERE)))
    # ...but an UNSAVED project's results go to the shared folder, which is not its
    # own: read whole, its CSV listed every event there (196 scenes, 2026-12-01)
    QgsProject.instance().setFileName("")
    check("an unsaved project has no folder of its own", own._own_results_dir() == "")
    picked_unsaved = set(own._used_files([lyr], [], WHERE))
    check("… so the shared SAR it writes to is filtered to this event, like any shared one",
          {lr, mt, amp} <= picked_unsaved and not {later, before_ev, far_amp, moved}
          & picked_unsaved)
    QgsProject.instance().setFileName(os.path.join(proj, "project.qgz"))

    # a search of this event's names the two scenes (a row needs the scene ID)
    with open(os.path.join(sar, "search.json"), "w") as f:
        json.dump({"event_id": Det.event_id, "datetime_utc": "2099-01-15T12:00:00",
                   "pre": [{"id": "S1A_IW_GRDH_1SDV_20990108T030000_X_rtc",
                            "date": "2099-01-08T03:00:00", "orbit_state": "descending",
                            "relative_orbit": 160, "source": "Sentinel-1"}],
                   "post": [{"id": "S1A_IW_GRDH_1SDV_20990120T030000_X_rtc",
                             "date": "2099-01-20T03:00:00", "orbit_state": "descending",
                             "relative_orbit": 160, "source": "Sentinel-1"}]}, f)
    secs = M.collect(proj, Det.event_id, viewer={"Before": [pre], "After": []}, layers=used)
    s1 = [(r["side"], r["acquired_utc"][:10]) for r in secs.get("sar_sentinel1", [])]
    check("the CSV lists the event's two S1 scenes and no other SAR",
          s1 == [("before", "2099-01-08"), ("after", "2099-01-20")]
          and "sar_nisar" not in secs, secs)

    # another event's search in the shared folder lends the id of the one frame
    # covering a whole file (Mt. Logan, 2026-12-01); the 3D tab measures the files
    box = Viewer3DTab._raster_lonlat_box(amp)
    check("a SAR file's lon/lat extent holds the figure's centre",
          box is not None and box[0] < WHERE[0] < box[2] and box[1] < WHERE[1] < box[3], box)
    check("...and an unreadable file has none",
          Viewer3DTab._raster_lonlat_box(os.path.join(sar, "missing.tif")) is None)
    S1_08 = "S1A_IW_GRDH_1SDV_20990108T030000_20990108T030025_012345_00ABCD_rtc"

    def frame(minx, miny, maxx, maxy):
        return {"id": S1_08, "date": "2099-01-08T03:00:00", "orbit_state": "descending",
                "relative_orbit": 160, "source": "Sentinel-1", "geometry": {
                    "type": "Polygon", "coordinates": [[[minx, miny], [maxx, miny],
                                                        [maxx, maxy], [minx, maxy],
                                                        [minx, miny]]]}}

    def lent(fr):
        with open(os.path.join(sar, "search.json"), "w") as f:
            json.dump({"event_id": "AK2099-0303", "datetime_utc": "2099-03-05T00:00:00",
                       "pre": [fr], "post": []}, f)
        secs = M.collect(proj, Det.event_id, layers=[amp],
                         extents={amp: Viewer3DTab._raster_lonlat_box(amp)})
        return [r["scene_id"] for r in secs.get("sar_sentinel1", [])]

    check("the frame covering the whole file lends its id",
          lent(frame(box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1)) == [S1_08])
    check("a frame stopping inside the file, past the centre, does not",
          lent(frame(box[0] - 1, box[1] - 1, box[2] + 1, (WHERE[1] + box[3]) / 2))
          == [])
    QgsProject.instance().removeAllMapLayers()

print()
if fails:
    print(f"FAILED: {len(fails)} check(s)")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL PASS")
