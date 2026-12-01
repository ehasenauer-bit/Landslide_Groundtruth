"""Which scenes a layer or a GeoTIFF shows, recorded where it is made.

The metadata CSV (scene_manifest) used to work this out at export time, from file
names and the JSON each tab leaves beside its files. Every gap it had was a layer
that path could not see: a streamed Planet or Sentinel-2 preview (no file), a
file renamed or moved, a run whose <event>_metadata.json a re-run under the same
event ID overwrote (audit of the 17 projects with exported viewers, 2026-12-01).
So each tab now says, as it adds imagery, which scenes it shows:

  * on the LAYER, as the custom property landslide/scenes -- saved in the .qgz,
    so it outlives the session, the temp file a preview read, and any rename;
  * in the GEOTIFF the tab or its run wrote, as the metadata item
    LANDSLIDE_SCENES -- so a file dragged back in by hand, or only sitting in the
    project folder, still names its scenes.

A record is a list of scenes, each a dict:
    id        the scene's ID in its archive ("" when only the date is known)
    side      "pre" / "post" / "" (which side of the event)
    acquired  ISO UTC time, or a date
    archive   who serves it (Microsoft Planetary Computer, Planet Labs, ...)
    dataset   the collection / item type (sentinel-2-l2a, PSScene, ...)
    search    how its source was searched, for imagery_details.txt ("" if unknown)
A change product (dNDSI, dBrightness, a SAR log-ratio) lists every scene it was
made from.

The record functions need no QGIS; set_layer / layer_scenes need a layer, and
stamp / file_scenes GDAL (both imported only when called).
"""
import json
import os
import re

PROP = "landslide/scenes"
TAG = "LANDSLIDE_SCENES"

ARCHIVE_MPC = "Microsoft Planetary Computer"
ARCHIVE_PLANET = "Planet Labs"
ARCHIVE_GEGD = "NGA GEGD Pro"
ARCHIVE_ASF = "NASA ASF DAAC"
ARCHIVE_MAXAR = "Maxar (delivered order)"

_PLANET_ID = re.compile(r"^(\d{8})_(\d{6})(?:_\d{2})?_[0-9a-f]{4}$")
_LANDSAT_ID = re.compile(r"^L[COTEM]\d{2}_")
_S1_ID = re.compile(r"^S1[A-D]_")

# the metadata CSV's table for each dataset
_SECTION = {"sentinel-2-l2a": "sentinel2", "landsat-c2-l2": "landsat",
            "PSScene": "planetscope", "sentinel-1-rtc": "sar_sentinel1",
            "Maxar:FinishedFeature": "maxar"}


def infer(scene_id, source="", collection=""):
    """(archive, dataset) for a scene, from its ID -- or the search's `source`
    ("Sentinel-2", "Landsat", "Sentinel-1", "NISAR", "PlanetScope") when the ID
    says nothing. ("", "") when neither does."""
    sid, src = str(scene_id or ""), str(source or "")
    if sid.startswith("S2") or src == "Sentinel-2":
        return ARCHIVE_MPC, "sentinel-2-l2a"
    if _LANDSAT_ID.match(sid) or src == "Landsat":
        return ARCHIVE_MPC, "landsat-c2-l2"
    if sid.startswith("NISAR") or src == "NISAR":
        return ARCHIVE_ASF, str(collection or "") or "NISAR_L2_GCOV"
    if _S1_ID.match(sid) or src == "Sentinel-1":
        return ARCHIVE_MPC, "sentinel-1-rtc"
    if _PLANET_ID.match(sid) or src == "PlanetScope":
        return ARCHIVE_PLANET, "PSScene"
    return "", ""


def section_of(dataset, archive=""):
    """The metadata CSV's table for a scene: sentinel2, landsat, planetscope,
    maxar, sar_sentinel1, sar_nisar -- or "" for none of them."""
    d = str(dataset or "")
    if d.upper().startswith("NISAR"):
        return "sar_nisar"
    if archive == ARCHIVE_MAXAR or archive == ARCHIVE_GEGD:
        return "maxar"
    return _SECTION.get(d, "")


def planet_time(scene_id):
    """'2026-08-02T20:33:18' from a PlanetScope ID (it starts with its own
    acquisition time), else ""."""
    m = _PLANET_ID.match(str(scene_id or ""))
    if not m:
        return ""
    d, t = m.group(1), m.group(2)
    return f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:]}"


def scene(scene_id, side="", acquired="", archive="", dataset="", search="",
          source="", collection=""):
    """One scene of a record; archive and dataset inferred when not given."""
    sid = str(scene_id or "")
    a, d = infer(sid, source, collection)
    return {"id": sid,
            "side": side if side in ("pre", "post") else "",
            "acquired": str(acquired or "") or planet_time(sid),
            "archive": archive or a, "dataset": dataset or d,
            "search": str(search or "")}


def from_candidate(c, side="", search=""):
    """The scene of one search candidate (any tab's search.json entry)."""
    c = c or {}
    return scene(c.get("id"), side, c.get("date"), source=c.get("source"),
                 collection=c.get("collection"), search=search)


def side_in(search, scene_id):
    """'pre' / 'post' -- the side of a search.json that lists this scene -- or ""."""
    for side in ("pre", "post"):
        for c in (search or {}).get(side) or []:
            if isinstance(c, dict) and str(c.get("id")) == str(scene_id):
                return side
    return ""


def candidate(search, scene_id):
    """A search.json's entry for this scene ID, or {}."""
    for side in ("pre", "post"):
        for c in (search or {}).get(side) or []:
            if isinstance(c, dict) and str(c.get("id")) == str(scene_id):
                return c
    return {}


def dumps(scenes):
    """A record as compact JSON; scenes without an ID are left out (a record
    names scenes -- a date alone is the CSV's fallback, not something to keep)."""
    keep = [{k: str(s.get(k) or "") for k in
             ("id", "side", "acquired", "archive", "dataset", "search")}
            for s in scenes or () if isinstance(s, dict) and s.get("id")]
    return json.dumps(keep, separators=(",", ":"), sort_keys=True) if keep else ""


def loads(text):
    """A record from its JSON; [] for nothing or anything unreadable."""
    if not text:
        return []
    try:
        doc = json.loads(str(text))
    except (TypeError, ValueError):
        return []
    if not isinstance(doc, list):
        return []
    out = []
    for s in doc:
        if isinstance(s, dict) and s.get("id"):
            out.append(scene(s.get("id"), s.get("side"), s.get("acquired"),
                             s.get("archive"), s.get("dataset"), s.get("search")))
    return out


def merged(*records):
    """One record from several (a change product made from them), each scene once
    per side."""
    out, seen = [], set()
    for rec in records:
        for s in rec or ():
            key = (s.get("id"), s.get("side"))
            if s.get("id") and key not in seen:
                seen.add(key)
                out.append(s)
    return out


# ---------------------------------------------------------------- layers

def set_layer(lyr, scenes):
    """Record on a map layer which scenes it shows (saved in the .qgz). True if
    there was anything to record."""
    text = dumps(scenes)
    if not text or lyr is None:
        return False
    try:
        lyr.setCustomProperty(PROP, text)
    except RuntimeError:                 # the layer was deleted under us
        return False
    return True


def layer_scenes(lyr):
    """The scenes a layer says it shows; [] when it says nothing."""
    try:
        return loads(lyr.customProperty(PROP, ""))
    except (RuntimeError, AttributeError):
        return []


# ---------------------------------------------------------------- GeoTIFFs

def stamp(path, scenes):
    """Write the record into the GeoTIFF itself (metadata item LANDSLIDE_SCENES).

    Done before the file is opened as a layer. Where the file cannot be updated
    in place, GDAL keeps the item in its .aux.xml beside it instead, which
    file_scenes reads the same way. True if it was written."""
    text = dumps(scenes)
    if not text or not path or not os.path.isfile(path):
        return False
    try:
        from osgeo import gdal
    except ImportError:
        return False
    for mode in (gdal.GA_Update, gdal.GA_ReadOnly):     # read-only -> .aux.xml
        try:
            ds = gdal.Open(path, mode)
        except RuntimeError:
            ds = None
        if ds is None:
            continue
        try:
            ok = ds.SetMetadataItem(TAG, text) == 0
        except RuntimeError:
            ok = False
        ds = None                        # closing writes it
        if ok and file_scenes(path):
            return True
    return False


def file_scenes(path):
    """The record a GeoTIFF carries; [] when it carries none or cannot be read."""
    if not path or not os.path.isfile(path):
        return []
    try:
        from osgeo import gdal
    except ImportError:
        return []
    gdal.PushErrorHandler("CPLQuietErrorHandler")   # not a raster: just no record
    try:
        try:
            ds = gdal.Open(path)
        except RuntimeError:
            ds = None
        if ds is None:
            return []
        try:
            text = ds.GetMetadataItem(TAG)
        except RuntimeError:
            text = None
        ds = None
    finally:
        gdal.PopErrorHandler()
    return loads(text)


def tag(lyr, scenes, path=None):
    """Both at once: the file (when given) and the layer."""
    if path:
        stamp(path, scenes)
    return set_layer(lyr, scenes)


def layer_source_file(lyr):
    """The local file a layer reads, or "" (a stream, a web service, a database)."""
    try:
        path = (lyr.source() or "").split("|")[0]
    except (RuntimeError, AttributeError):
        return ""
    return path if path and os.path.isabs(path) and os.path.isfile(path) else ""


def of_layer(lyr):
    """What a layer shows: its own record, else the one in the file it reads."""
    return layer_scenes(lyr) or file_scenes(layer_source_file(lyr))
