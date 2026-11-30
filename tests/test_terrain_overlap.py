#!/usr/bin/env python3
"""The 3D export must not ship an all-black figure over the wrong terrain.

Terrain warps were named terrain_<epsg>_<res>m_<src>.tif, so two events in one
UTM zone wrote the same file. An unsaved project writes into the shared results
folder, and its fetch silently replaced the terrain of an older project that
still pointed there: that project's 3D figure then rendered its imagery over a
DEM ~100 km away — every texture bare background, no warning.

Checks (1) two places never share a terrain file, and (2) imagery that misses
the DEM is caught with a message saying where each one is.
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from qgis.core import (QgsApplication, QgsCoordinateReferenceSystem,  # noqa: E402
                       QgsRectangle)

QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX", "/Applications/QGIS-LTR.app/Contents/MacOS"), True)
app = QgsApplication([], False)
app.initQgis()

from landslide_groundtruth.viewer3d_tab import Viewer3DTab            # noqa: E402

# ---- 1. the terrain file name carries the place ------------------------------
path = Viewer3DTab._terrain_path
a = path("/r/viewer3d", 32606, 10, "arcticdem", 61.5, -147.2)
b = path("/r/viewer3d", 32606, 10, "arcticdem", 61.73, -149.08)
assert a != b, "two events in one UTM zone must not share a terrain file"
assert os.path.basename(a) == "terrain_32606_10m_arcticdem_61.500_-147.200.tif", a
# the source still separates ArcticDEM from 3DEP at one place
assert path("/r", 32606, 10, "3dep-seamless", 61.5, -147.2) != \
    path("/r", 32606, 10, "arcticdem", 61.5, -147.2)
# the same place re-fetched replaces its own file (no pile-up per fetch)
assert path("/r", 32606, 10, "arcticdem", 61.5, -147.2) == \
    path("/r", 32606, 10, "arcticdem", 61.50004, -147.19996)

# ---- 2. imagery that misses the DEM is caught --------------------------------
UTM = QgsCoordinateReferenceSystem("EPSG:32606")


class Raster:                         # the accessors _imagery_extent / the message use
    def __init__(self, rect, name="img", source="/x/img.tif"):
        self._r, self._n, self._s = rect, name, source
    def extent(self):
        return QgsRectangle(self._r)
    def crs(self):
        return UTM
    def name(self):
        return self._n
    def source(self):
        return self._s


class Tab:                            # just enough of the tab for _terrain_miss
    _imagery_extent = Viewer3DTab._imagery_extent
    _terrain_miss = Viewer3DTab._terrain_miss

    def __init__(self, dem):
        self._dem_layer = dem


imagery = QgsRectangle(479265, 6808475, 499375, 6828555)        # ~20 km box
far_dem = QgsRectangle(385150, 6840610, 395490, 6850940)        # ~100 km west
near_dem = QgsRectangle(484000, 6813000, 494000, 6823000)       # inside it
partial_dem = QgsRectangle(495000, 6820000, 510000, 6835000)    # one corner

tab = Tab(Raster(far_dem, "ArcticDEM terrain", "/out/viewer3d/terrain_32606_10m_arcticdem.tif"))
imgs = [Raster(imagery), Raster(imagery), None]                 # None: a removed layer
msg = tab._terrain_miss(UTM, imgs, far_dem)
assert msg, "imagery ~100 km from the DEM must be refused"
assert "terrain_32606_10m_arcticdem.tif" in msg, msg            # names the file
assert "~103 km" in msg, msg                                    # says how far off
assert "61.500, -147.201" in msg, msg                           # where the imagery is
assert "61.729, -149.076" in msg, msg                           # where the DEM is
assert "Fetch terrain again" in msg, msg                        # says what to do

assert Tab(Raster(near_dem))._terrain_miss(UTM, imgs, near_dem) == ""
# a partial overlap still drapes something; the crop handles it, not a refusal
assert Tab(Raster(partial_dem))._terrain_miss(UTM, imgs, partial_dem) == ""
# nothing ticked (or only removed layers): nothing to judge, so no refusal
assert tab._terrain_miss(UTM, [], far_dem) == ""
assert tab._terrain_miss(UTM, [None], far_dem) == ""

print("PASS test_terrain_overlap")
app.exitQgis()
