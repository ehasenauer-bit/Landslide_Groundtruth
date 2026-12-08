"""The scenes behind an exported figure, as small tables someone else can search with.

The exported 3D viewer carries these tables behind its "Export metadata CSV"
button. They are written for a reader who has the figure but not this project
(an analyst, or an agent at another organisation) and wants to fetch the same
acquisitions again. So a row says only that: which event the scene was pulled
for, before or after, when it was acquired, its id, and the archive + dataset
that serve it. How each source was searched (centre, radius, dates, cloud limit)
is said once per source, in the figure ZIPs' imagery_details.txt, not on every
row. Nothing that only means something on this machine: no dock tab names, file
names or viewer state.

Ethan cut the tables to these six columns on 2026-11-18. Before that each table
had 26-28: footprint bounds, the search repeated on every row, and fields the
scene ID already spells out (mission, tile, orbit, frame).

Which scenes: every scene the project used (Ethan, 2026-11-30; until then only
the figure's before/after plus every SAR scene). That is everything each tab
downloaded into the project's own folder, every streamed Maxar strip, and, for
files outside that folder, the scenes behind the files the caller names: the
figure's, every layer in the project, and the shared-folder SAR it found for
this event. A change product (dNDSI, a SAR log-ratio) uses both its scenes.

Since 2026-12-01 each tab RECORDS which scenes a layer or GeoTIFF shows, where it
makes it (provenance.py: the layer's landslide/scenes property, the file's
LANDSLIDE_SCENES item), and the caller passes those records in; they are read
first. Everything below is the fallback for what was made before then -- the
audit that day found every gap was a layer this reading could not see (a
streamed preview, a renamed file, a run record a re-run overwrote).

Before or after is each scene's acquisition time against the event time the CSV
is named for (since 2026-12-07), not the side its tab gave it when it searched:
a search made before the Detection box's time changed dated it against the old
one. A saved search made for another event time is reported (collect's notes).

One CSV, rows grouped by mission (Sentinel-2, Landsat, PlanetScope, Maxar /
WorldView, SAR Sentinel-1, SAR NISAR); the dataset column says which. (It was
one CSV per mission in a ZIP until the columns became the same for all of them,
2026-11-18.) A value the project never recorded reads "n/a" -- except the scene
ID: a scene whose ID the project no longer knows is no row at all, since nobody
can fetch it again from a date (Ethan, 2026-12-01).

"Downloaded" is read from what each tab leaves in the project folder, not from
the tables on screen (empty again after a reopen):

  * Sentinel-2 / Landsat -- qgis_packages/<event>_metadata.json names the
    scenes each Run composited and the GeoTIFFs it wrote; search.json beside the
    project has their metadata.
  * PlanetScope -- the rendered GeoTIFFs in planet/ are named for their scene
    (one scene -> its id; several -> a hash, resolved through render.json).
  * SAR -- one amplitude GeoTIFF per downloaded scene in sar/amplitude, named
    radar_date_orbit_track_pol; matched back to sar/search.json. The change
    maps in sar/change name their scenes' dates and tracks (S1_change_log-ratio_
    2026-07-28_to_2026-08-21_t160_VV_...): a project whose amplitudes are gone
    (older ones never saved them, and the shared folder overwrites them) still
    lists each dated scene, its id from the search when that search is its own,
    or from another event's search only for the one frame whose footprint
    covers the whole file (radar frames are fixed, whoever searched them).
  * Maxar -- streamed, never written to disk: the plugin names the streamed
    strips (viewer3d_tab._maxar_streams); their records come from the Maxar
    tab's cached searches, gegd/<event>/search.json, else from the stream
    layer's own properties. Their scene_id is the Maxar catalog ID, which other
    archives know, not GEGD's own feature UUID.

A project from before results followed the project folder drapes files from
the SHARED results folder, which mixes every event: there only the files the
caller names count, and a search.json only when it names the same event (a
SAR one also lends the id of the one frame that covers a whole file).

No QGIS imports, so it is testable on its own (GDAL only to read a GeoTIFF's
record, and only when there is one to read).
"""
import ast
import csv
import glob
import io
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone

try:
    from . import provenance as prov
except ImportError:                      # imported as a top-level module
    import provenance as prov

__all__ = ["SECTIONS", "COLUMNS", "NA", "collect", "to_csv", "search_lines", "payload",
           "aoi_box", "coverage_pct", "layer_name_scenes", "maxar_delivery_scenes"]

NA = "n/a"          # the project never recorded it

COLUMNS = ("event_id", "side", "acquired_utc", "scene_id", "archive", "dataset")

# (key, title), in the order the tables are written.
SECTIONS = (
    ("sentinel2", "Sentinel-2"),
    ("landsat", "Landsat"),
    ("planetscope", "PlanetScope"),
    ("maxar", "Maxar / WorldView"),
    ("sar_sentinel1", "SAR - Sentinel-1"),
    ("sar_nisar", "SAR - NISAR"),
)
_TITLES = dict(SECTIONS)

ARCHIVE_MPC = prov.ARCHIVE_MPC
ARCHIVE_PLANET = prov.ARCHIVE_PLANET
ARCHIVE_GEGD = prov.ARCHIVE_GEGD
ARCHIVE_ASF = prov.ARCHIVE_ASF

# <event>_<side>[_<scene tag>]_planet_<tone>[_toa].tif  (run_single._write_render_json;
# renders from before the scene tag, e.g. event_260818_1022_post_planet_hdr.tif, have none)
_PLANET_RE = re.compile(
    r"^(?P<event>.+?)_(?P<side>pre|post)_(?:(?P<tag>.+)_)?planet_[a-z]+(?:_toa)?\.tif$")
# <event>_dbright_<pre tag>_vs_<post tag>[_toa].tif -- made from both renders
_PLANET_DB_RE = re.compile(
    r"^(?P<event>.+?)_dbright_(?P<pre>.+)_vs_(?P<post>.+?)(?:_toa)?\.tif$")
# <S1|NISAR>_<date>_<orbit>_t<track>_<pol>_<res>m.tif  (sar_tab._amp_save_path)
_SAR_RE = re.compile(
    r"^(?P<tag>S1|NISAR)_(?P<date>\d{4}-\d{2}-\d{2}|undated)_(?P<orbit>[a-z]+)"
    r"_t(?P<track>\w+?)_(?P<pol>[A-Za-z]+)_(?P<res>[\d.]+)m\.tif$")
# A change map names its scenes: <S1|NISAR>_..._<pre date|Nxpre>_to_<post date>_t<track[+track]>_<pol>_...
# (sar_tab._safe_name of the layer label, plus the settings tag). "3xpre" is a
# multi-temporal stack whose pre scenes the name does not date.
_SAR_CHANGE_RE = re.compile(
    r"^(?P<tag>S1|NISAR)_.*?(?:\d+xpre|(?P<pre>\d{4}-\d{2}-\d{2}))_to_"
    r"(?P<post>\d{4}-\d{2}-\d{2})_t(?P<tracks>[0-9+]+)_(?P<pol>[A-Za-z]+)_")
_ORBIT_RE = re.compile(r"_(asce\+desc|asce|desc)_")
_PLANET_ID_RE = re.compile(r"^(\d{8})_(\d{6})(?:_\d{2})?_([0-9a-f]{4})$")
_LANDSAT_ID_RE = re.compile(r"^L[COTEM]\d{2}_")


# ---------------------------------------------------------------- reading

def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _norm(path):
    return os.path.normcase(os.path.abspath(path)) if path else ""


def _in_folder(folder, path):
    """A file path a run recorded in its own JSON, made absolute. A run started from
    the command line with a relative --out writes 'out/interactive/qgis_packages/x.tif',
    relative to wherever it ran; inside QGIS the working directory is '/', so _norm
    resolved that to '/out/...' and the figure's file matched nothing (Knik-Barry,
    2026-11-30). The file sits beside the JSON that lists it: read it there."""
    path = str(path or "")
    if not path or os.path.isabs(path):
        return path
    return os.path.join(folder, os.path.basename(path))


def _search_index(search):
    """{scene id: (side, candidate)} over a tab's search.json."""
    out = {}
    for side in ("pre", "post"):
        for c in (search or {}).get(side) or []:
            if isinstance(c, dict) and c.get("id"):
                out[str(c["id"])] = (side, c)
    return out


# ---------------------------------------------------------------- coverage
# Only used to pick, of two frames of one SAR pass, the one that covers the AOI.

def aoi_box(search):
    """(minx, miny, maxx, maxy) of a tab's search box in lon/lat, or None.

    The same lat/lon +- radius_km box every tab's _aoi_bbox builds from its
    search result, so the percentages match the tables."""
    try:
        lat = float(search["lat"])
        lon = float(search["lon"])
        radius = float((search.get("params") or {})["radius_km"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    dlat = radius / 111.32
    dlon = radius / (111.32 * math.cos(math.radians(lat)))
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)


def _geometry(g):
    """A GeoJSON dict. search.json has stored some as the str() of one."""
    if isinstance(g, str):
        for parse in (json.loads, ast.literal_eval):
            try:
                g = parse(g)
                break
            except (ValueError, SyntaxError):
                continue
    return g if isinstance(g, dict) else None


def _polygons(g):
    g = _geometry(g)
    if not g:
        return []
    if g.get("type") == "Polygon":
        return [g.get("coordinates") or []]
    if g.get("type") == "MultiPolygon":
        return list(g.get("coordinates") or [])
    return []


def _ring_area(pts):
    a = 0.0
    for i in range(len(pts)):
        x0, y0 = pts[i - 1]
        x1, y1 = pts[i]
        a += x0 * y1 - x1 * y0
    return abs(a) / 2.0


def _clip(ring, box):
    """Sutherland-Hodgman: the part of `ring` inside the axis-aligned `box`."""
    minx, miny, maxx, maxy = box
    pts = [(float(p[0]), float(p[1])) for p in ring]
    edges = ((0, minx, True), (0, maxx, False), (1, miny, True), (1, maxy, False))
    for axis, v, keep_ge in edges:
        if not pts:
            break

        def inside(p):
            return p[axis] >= v if keep_ge else p[axis] <= v

        def cut(p, q):
            t = (v - p[axis]) / (q[axis] - p[axis])
            return (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)

        out = []
        for i in range(len(pts)):
            p, q = pts[i - 1], pts[i]
            if inside(q):
                if not inside(p):
                    out.append(cut(p, q))
                out.append(q)
            elif inside(p):
                out.append(cut(p, q))
        pts = out
    return pts


def coverage_pct(candidate, box):
    """% (0-100) of `box` the scene footprint fills, or None when untestable.

    area(footprint ∩ box) / area(box) in lon/lat, like the tabs' _aoi_coverage
    (the box's degree anisotropy cancels top and bottom)."""
    if box is None:
        return None
    polys = _polygons(candidate.get("geometry"))
    if not polys:
        return None
    box_area = (box[2] - box[0]) * (box[3] - box[1])
    if box_area <= 0:
        return None
    try:
        area = 0.0
        for rings in polys:
            if not rings:
                continue
            area += _ring_area(_clip(rings[0], box))
            for hole in rings[1:]:
                area -= _ring_area(_clip(hole, box))
    except (TypeError, IndexError, ValueError, ZeroDivisionError):
        return None
    return max(0.0, min(100.0, 100.0 * area / box_area))


# ---------------------------------------------------------------- cells

def _parse_time(text):
    """An aware UTC datetime from an ISO-ish string (or a date), or None."""
    s = str(text or "").strip()
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    for cut in (s, s[:26], s[:19], s[:10]):
        try:
            d = datetime.fromisoformat(cut)
        except ValueError:
            continue
        return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    return None


def _acquired(text):
    """'2026-09-13T20:40:41Z' -- or just the date when that is all there is."""
    s = str(text or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    d = _parse_time(s)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ") if d is not None else NA


def _side(side):
    return {"pre": "before", "post": "after"}.get(side, NA)


def _search_line(lat, lon, radius, start, end, cloud=False, max_cloud=None):
    """'within 15 km of 60.30452, -140.32928, 2026-07-28 to 2026-12-25 (UTC),
    scenes up to 50% cloud' -- the parts that were recorded."""
    parts = []
    try:
        parts.append(f"within {float(radius):g} km of {float(lat):.5f}, {float(lon):.5f}")
    except (TypeError, ValueError):
        pass
    if start is not None and end is not None:
        parts.append(f"{start:%Y-%m-%d} to {end:%Y-%m-%d} (UTC)")
    if cloud:
        try:
            mc = float(max_cloud)
            parts.append(f"scenes up to {mc:g}% cloud" if mc < 100 else "no cloud limit")
        except (TypeError, ValueError):
            parts.append("no cloud limit")
    return ", ".join(parts) or NA


def _tab_search(search, cloud):
    """The search line of one tab's search.json (event time -/+ pre/post days)."""
    s = search or {}
    p = s.get("params") or {}
    t = _parse_time(s.get("datetime_utc"))
    start = end = None
    if t is not None:
        try:
            start = t - timedelta(days=float(p["pre_days"]))
            end = t + timedelta(days=float(p["post_days"]))
        except (KeyError, TypeError, ValueError):
            start = end = None
    return _search_line(s.get("lat"), s.get("lon"), p.get("radius_km"), start, end,
                        cloud, p.get("max_cloud"))


def _row(section, search_line, **kv):
    """A row of COLUMNS, NA where empty; _section / _search ride along until written."""
    r = dict.fromkeys(COLUMNS, NA)
    r.update({k: (NA if v in (None, "") else str(v)) for k, v in kv.items() if k in r})
    r["_section"] = section
    r["_search"] = search_line
    return r


# ---------------------------------------------------------------- per tab

def _matching(docs, event_id):
    """The (path, doc) pairs for this event, or all of them when none match."""
    if event_id:
        mine = [(p, d) for p, d in docs if str(d.get("event_id") or "") == event_id]
        if mine:
            return mine
    return docs


def _dirs(results_dir, sub, extra):
    """(folder, own) to read one tab's files from: the project's own <sub>, then
    each other folder the figure's files sit in (own=False)."""
    own = os.path.join(results_dir, sub) if results_dir else ""
    out, seen = [], set()
    for d, is_own in [(own, True)] + [(e, False) for e in extra or ()]:
        if d and _norm(d) not in seen and os.path.isdir(d):
            seen.add(_norm(d))
            out.append((d, is_own))
    return out


def _search_for(search, own, event):
    """The search.json to describe `event`'s scenes with, or {} for none.

    A folder other than the project's own is the SHARED results folder an older
    project still drapes from, and its search.json is whichever event searched
    there last -- trusted only when it names this event."""
    if own or str((search or {}).get("event_id") or "") == str(event or ""):
        return search or {}
    return {}


def _optical_rows(results_dir, event_id, extra=()):
    """Sentinel-2 / Landsat: each Run's composited scenes.

    extra: other qgis_packages folders the figure's files are in -- a project from
    before results followed the project folder still drapes the Run it made in
    the shared out/interactive, and its CSV used to come out empty."""
    rows = []
    for pkg, own in _dirs(results_dir, "qgis_packages", extra):
        rows += _optical_pkg_rows(pkg, own, event_id)
    return rows


def _optical_pkg_rows(pkg, own, event_id):
    docs = []
    for p in sorted(glob.glob(os.path.join(pkg, "*_metadata.json"))):
        d = _load_json(p)
        if d is not None:
            docs.append((p, d))
    if not docs:
        return []
    folder_search = _load_json(os.path.join(os.path.dirname(pkg), "search.json")) or {}
    index = _search_index(folder_search)  # ids are unique: a hit is this scene, whoever searched
    rows = []
    for _path, meta in _matching(docs, event_id):
        search = _search_for(folder_search, own, meta.get("event_id"))
        # no trusted search: the parts the Run itself recorded (no window, no limit)
        line = (_tab_search(search, cloud=True) if search else
                _search_line(meta.get("lat"), meta.get("lon"),
                             meta.get("search_radius_km"), None, None))
        ev = event_id or str(meta.get("event_id") or "")
        layers = [_in_folder(pkg, x) for x in meta.get("layers") or []]
        tifs = [f for f in layers if f.lower().endswith(".tif")]
        # dNDSI / dBright / dNDVI: made from both sides, so either scene is used by it
        both = [f for f in tifs if not re.search(r"_(pre|post)_", os.path.basename(f))]
        for side in ("pre", "post"):
            ids = [str(x) for x in meta.get(f"{side}_scenes") or []]
            dates = list(meta.get(f"{side}_dates") or [])
            files = [f for f in tifs if f"_{side}_" in os.path.basename(f)] + both
            for i, sid in enumerate(ids):
                hit = index.get(sid)
                date = (hit[1].get("date") if hit else None) or (dates[i] if i < len(dates) else "")
                if _LANDSAT_ID_RE.match(sid):
                    landsat = True
                elif sid.startswith("S2"):
                    landsat = False
                else:
                    landsat = meta.get("sensor") == "landsat"
                row = _row("landsat" if landsat else "sentinel2", line,
                           event_id=ev, side=_side(side),
                           acquired_utc=_acquired(date) if date else NA, scene_id=sid,
                           archive=ARCHIVE_MPC,
                           dataset="landsat-c2-l2" if landsat else "sentinel-2-l2a")
                row["_files"] = files
                row["_own"] = own
                rows.append(row)
    return rows


def _planet_rows(results_dir, event_id, extra=()):
    """PlanetScope: one row per scene in each rendered GeoTIFF.

    extra: other planet folders the figure's files are in (see _optical_rows)."""
    rows = []
    for pdir, own in _dirs(results_dir, "planet", extra):
        rows += _planet_dir_rows(pdir, own, event_id)
    return rows


def _planet_dir_rows(pdir, own, event_id):
    found = []
    for p in sorted(glob.glob(os.path.join(pdir, "*.tif"))):
        m = _PLANET_RE.match(os.path.basename(p))
        if m:
            found.append((p, m.group("event"), m.group("side"), m.group("tag")))
            continue
        m = _PLANET_DB_RE.match(os.path.basename(p))
        if m:                           # dBrightness: both of its renders' scenes
            found.append((p, m.group("event"), "pre", m.group("pre")))
            found.append((p, m.group("event"), "post", m.group("post")))
    if not found:
        return []
    if event_id and any(f[1] == event_id for f in found):
        found = [f for f in found if f[1] == event_id]
    search = _load_json(os.path.join(pdir, "search.json")) or {}
    index = _search_index(search)       # ids are unique: a hit is this scene, whoever searched
    lines = {}                          # file's event -> its search line

    def line_for(ev):
        if ev not in lines:
            s = _search_for(search, own, ev)
            lines[ev] = _tab_search(s, cloud=True) if s else NA
        return lines[ev]
    render = _load_json(os.path.join(pdir, "render.json")) or {}
    rscenes = render.get("scenes") or {}
    by_scene = {}                       # (side, id) -> row; a re-tone is the same scene
    for path, ev, side, tag in found:
        rendered = {_norm(_in_folder(pdir, render.get(k))) for k in (side, "dbright")
                    if render.get(k)}
        if tag and tag in index:
            ids = [tag]
        elif _norm(path) in rendered and rscenes.get(side):
            ids = [str(x) for x in rscenes[side]]
        elif tag and prov.planet_time(tag):
            ids = [tag]                 # a scene ID no search lists any more
        else:
            ids = []                    # a hash, or no tag at all, that render.json no
                                        # longer resolves: the file's own record, if any,
                                        # is read later (collect's leftovers)
        for sid in ids:
            key = (side, sid)
            if key in by_scene:
                by_scene[key]["_files"].append(path)
                continue
            hit = index.get(sid)
            date = hit[1].get("date") if hit else None
            m = _PLANET_ID_RE.match(sid)
            if not date and m:
                d, t = m.group(1), m.group(2)
                date = f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:]}"
            row = _row("planetscope", line_for(ev), event_id=event_id or ev, side=_side(side),
                       acquired_utc=_acquired(date) if date else NA, scene_id=sid,
                       archive=ARCHIVE_PLANET, dataset="PSScene")
            row["_files"] = [path]
            row["_own"] = own
            by_scene[key] = row
    return list(by_scene.values())


_RUN_EVENT_RE = re.compile(r"^event_(\d{6})_(\d{4})$")


def event_label(event_id):
    """The Event ID as the Detection box writes it, YYYYMMDD_HHMM: a run's own
    'event_260821_1318' (its files are named for it) becomes '20260821_1318'.
    Anything else is returned as it is. A CSV exported with no Detection loaded
    carried the run's form in its event_id column (Wrangell, seen 2026-12-01)."""
    s = str(event_id or "")
    m = _RUN_EVENT_RE.match(s)
    return f"20{m.group(1)}_{m.group(2)}" if m else s


def _event_day(event_id):
    """'2026-08-09' from a Detection event ID (YYYYMMDD_HHMM, the origin time), or ""."""
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})_\d{4}", str(event_id or ""))
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


LEND_MIN_PCT = 99.0   # how much of a SAR file another event's frame must cover


def _sar_rows(results_dir, event_id, extra=(), extents=None):
    """SAR: one row per saved amplitude GeoTIFF (one scene each), and one per
    dated scene a change map names.

    extra: other sar folders the caller's files are in (the shared one, for a
    project from before results followed the project folder). extents:
    {_norm(path): (minx, miny, maxx, maxy) lon/lat} of those files, to borrow
    ids from another event's search."""
    rows = []
    for sdir, own in _dirs(results_dir, "sar", extra):
        rows += _sar_dir_rows(sdir, own, event_id, extents)
    return rows


def _sar_dir_rows(sdir, own, event_id, extents=None):
    amps, changes = [], []
    for p in sorted(glob.glob(os.path.join(sdir, "amplitude", "*.tif"))):
        m = _SAR_RE.match(os.path.basename(p))
        if m:
            amps.append((p, m))
    for p in sorted(glob.glob(os.path.join(sdir, "change", "*.tif"))):
        m = _SAR_CHANGE_RE.match(os.path.basename(p))
        if m:
            changes.append((p, m))
    if not amps and not changes:
        return []
    # A project's own sar/ holds its files only and they carry no event id, so
    # the loaded detection names them; the search's own id is often a datetime
    # one from before the detection was loaded. A shared sar/search.json is
    # whichever event searched there last: trusted only when it names this one.
    raw = _load_json(os.path.join(sdir, "search.json")) or {}
    search = _search_for(raw, own, event_id)
    # Another event's search can still name this event's scenes: a radar frame
    # is the same frame whoever searched it, so the one frame of the pass that
    # covers the whole file is its scene. Covering the figure's centre is not
    # enough: at Mt. Logan (2026-12-01; the shared search was an event's ~45 km
    # south) the t123 frame stops 2 km short of the scar and its files came from
    # the frame north of it, which that search never listed. Only the ids are
    # borrowed -- not its sides (dated from ITS event), search line or event id.
    extents = {_norm(p): b for p, b in (extents or {}).items() if b}
    foreign = not search and bool(raw) and bool(extents)
    box = aoi_box(search)
    ev = str(event_id or search.get("event_id") or "")
    event_day = str(search.get("datetime_utc") or "")[:10] or _event_day(event_id)
    line = _tab_search(search, cloud=False)
    cands = [(side, c) for side in ("pre", "post")
             for c in (raw if foreign else search).get(side) or [] if isinstance(c, dict)]

    def find(tag, date, orbit, tracks, path):
        hits = [(side, c) for side, c in cands
                if (tag == "NISAR") == (c.get("source") == "NISAR")
                and (c.get("date") or "")[:10] == date
                and (not orbit or (c.get("orbit_state") or "")[:4] == orbit)
                and str(c.get("relative_orbit")) in tracks]
        if foreign:
            file_box = extents.get(_norm(path))
            hits = [h for h in hits if file_box
                    and (coverage_pct(h[1], file_box) or 0.0) >= LEND_MIN_PCT]
            # none: the file is another frame; two: it could be either
            return ("", hits[0][1]) if len(hits) == 1 else ("", {})
        if not hits:
            return "", {}
        # Two frames of one pass can both match; the file is clipped to the
        # AOI, so it is the one that covers it.
        return max(hits, key=lambda h: coverage_pct(h[1], box) or 0.0)

    def row(tag, side, when, c, path):
        common = dict(event_id=ev, side=_side(side),
                      acquired_utc=_acquired(when) if when else NA, scene_id=c.get("id"))
        if tag == "NISAR":
            r = _row("sar_nisar", line, archive=ARCHIVE_ASF,
                     dataset=c.get("collection") or "NISAR_L2_GCOV", **common)
        else:
            r = _row("sar_sentinel1", line, archive=ARCHIVE_MPC,
                     dataset="sentinel-1-rtc", **common)
        r["_files"] = [path]
        r["_own"] = own
        return r

    rows = []
    for path, m in amps:
        tag, date, orbit, track = (m.group("tag"), m.group("date"), m.group("orbit"),
                                   m.group("track"))
        side, c = find(tag, date, orbit, {track}, path)
        if not side:                    # this event's own search did not date it
            side = ""
            if event_day and date != "undated":
                side = "pre" if date < event_day else ("post" if date > event_day else "")
        rows.append(row(tag, side, c.get("date") or ("" if date == "undated" else date),
                        c, path))
    for path, m in changes:
        tag, tracks = m.group("tag"), set(m.group("tracks").split("+"))
        om = _ORBIT_RE.search(os.path.basename(path))
        orbit = om.group(1) if om and "+" not in om.group(1) else ""
        for side in ("pre", "post"):
            date = m.group(side)
            if not date:                # '3xpre': the name does not date its pre scenes
                continue
            _s, c = find(tag, date, orbit, tracks, path)
            rows.append(row(tag, side, c.get("date") or date, c, path))
    return rows


def _gegd_index(results_dir):
    """{featureId: (feature, search doc)} over every cached Maxar search."""
    out = {}
    docs = []
    for p in glob.glob(os.path.join(results_dir, "gegd", "*", "search.json")):
        d = _load_json(p)
        if d is not None and d.get("format") == "landslide-gegd-search":
            docs.append(d)
    docs.sort(key=lambda d: str(d.get("searched_utc") or ""))      # newest wins
    for d in docs:
        for f in d.get("features") or []:
            if not isinstance(f, dict):
                continue
            props = f.get("properties") or {}
            fid = str(props.get("featureId") or f.get("id") or "").strip()
            if fid:
                out[fid] = (f, d)
    return out


def _maxar_rows(results_dir, event_id, streams):
    """Maxar: one row per streamed strip, its record from the cached search."""
    if not streams:
        return []
    index = _gegd_index(results_dir) if results_dir and os.path.isdir(results_dir) else {}
    rows = []
    for s in streams:
        fid = str(s.get("fid") or "")
        if not fid:
            continue
        feat, doc = index.get(fid, (None, None))
        lp = s.get("props") or {}
        if feat is not None:
            p = feat.get("properties") or {}
            line = _search_line(doc.get("lat"), doc.get("lon"), doc.get("radius_km"),
                                _parse_time(doc.get("t0")), _parse_time(doc.get("t1")))
            row = _row("maxar", line, event_id=event_id or doc.get("event_id"),
                       side=_side(s.get("side")),
                       acquired_utc=_acquired(p.get("acquisitionDate")),
                       scene_id=p.get("legacyIdentifier") or lp.get("catalog_id") or fid,
                       archive=ARCHIVE_GEGD, dataset="Maxar:FinishedFeature")
        else:                           # the search is gone: what the layer remembers
            row = _row("maxar", NA, event_id=event_id or lp.get("event_id"),
                       side=_side(s.get("side")),
                       acquired_utc=_acquired(lp.get("acq_utc")) if lp.get("acq_utc") else NA,
                       scene_id=lp.get("catalog_id") or fid,
                       archive=ARCHIVE_GEGD, dataset="Maxar:FinishedFeature")
        row["_in_figure"] = bool(s.get("in_figure"))
        rows.append(row)
    return rows


# ---------------------------------------------------------------- records

def _record_rows(records, event_id):
    """Rows from what layers and files RECORD they show (provenance.py), keyed by
    the file or layer they came from."""
    rows = []
    for key, scenes in (records or {}).items():
        for s in scenes or ():
            sec = prov.section_of(s.get("dataset"), s.get("archive"))
            if not sec:
                continue
            row = _row(sec, s.get("search") or NA, event_id=event_id, side=_side(s.get("side")),
                       acquired_utc=_acquired(s.get("acquired")) if s.get("acquired") else NA,
                       scene_id=s.get("id"), archive=s.get("archive"),
                       dataset=s.get("dataset"))
            row["_files"] = [key]
            row["_own"] = True
            rows.append(row)
    return rows


def _event_time(event_id):
    """The aware UTC origin time a Detection event ID (YYYYMMDD_HHMM) spells, or None."""
    m = re.fullmatch(r"(\d{8})_(\d{4})", str(event_id or ""))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


def _side_for(acquired, event_id):
    """'pre' / 'post' for an acquisition time against the event's, or ""."""
    t, ev = _parse_time(acquired), _event_time(event_id)
    if t is None or ev is None:
        return ""
    return "pre" if t < ev else "post"


# ---------------------------------------------------------------- the event time
# Each tab dates a scene before/after when it searches or streams it, against the
# event time it had THEN. Valdez (2026-12-07): every search ran for 10:13 UTC, the
# Detection box later said 23:13:43 -- 13 h on, and the CSV, named for the new
# time, still carried the sides the old one gave. So the CSV dates each row
# itself, and says when a search was made for another event time.

STALE_S = 60.0       # a search's event time this far off is another event time


def _as_utc(when):
    """An aware UTC datetime from a datetime (a naive one is UTC, as the Detection
    keeps its origin) or an ISO string; None when there is nothing to read."""
    if isinstance(when, datetime):
        return (when.replace(tzinfo=timezone.utc) if when.tzinfo is None
                else when.astimezone(timezone.utc))
    return _parse_time(when) if when else None


def _origin(origin, event_id):
    """(lo, hi): the event time the CSV dates rows against. Acquired before lo is
    before, at or after hi is after, in between cannot be told. The Detection's
    origin (to the second) gives lo == hi; without it the Event ID (YYYYMMDD_HHMM)
    only names the minute, and a scene inside it keeps its tab's side. (None,
    None) when neither is known."""
    t = _as_utc(origin)
    if t is not None:
        return t, t
    ev = _event_time(event_label(event_id))
    return (ev, ev + timedelta(minutes=1)) if ev is not None else (None, None)


def _side_at(acquired, lo, hi):
    """'before' / 'after' for an acquired_utc cell against the event time (see
    _origin), or "" when it cannot be told: no time, a date alone on the event's
    own day, a time inside the Event ID's minute. Post starts at the event (the
    tabs' windows meet there: pre ends one second before)."""
    if lo is None or acquired in (None, "", NA):
        return ""
    s = str(acquired)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):        # a date alone
        day = f"{lo:%Y-%m-%d}"
        return "before" if s < day else ("after" if s > day else "")
    t = _parse_time(s)
    if t is None:
        return ""
    return "before" if t < lo else ("after" if t >= hi else "")


def _when(t, exact):
    return f"{t:%Y-%m-%d %H:%M:%S} UTC" if exact else f"{t:%Y-%m-%d %H:%M} UTC"


def _span(seconds):
    """'13 h', '40 min', '3 days' -- how far apart two event times are."""
    s = abs(seconds)
    if s < 90 * 60:
        return f"{round(s / 60)} min"
    if s < 48 * 3600:
        h = round(s / 3600, 1)
        return f"{h:g} h"
    return f"{round(s / 86400)} days"


def _search_times(results_dir):
    """[(section keys, source, event time)]: the event time each search saved in
    the project's own folder was made for. Only the project's own -- the shared
    folder's are whichever event searched there last."""
    if not results_dir:
        return []
    out = []
    optical = ("sentinel2", "landsat")

    def add(keys, title, path, field):
        t = _as_utc((_load_json(path) or {}).get(field))
        if t is not None:
            out.append((keys, title, t))
    add(optical, "Sentinel-2 / Landsat", os.path.join(results_dir, "search.json"),
        "datetime_utc")
    for p in sorted(glob.glob(os.path.join(results_dir, "qgis_packages", "*_metadata.json"))):
        add(optical, "Sentinel-2 / Landsat", p, "datetime_utc")         # each Run
    add(("planetscope",), "PlanetScope", os.path.join(results_dir, "planet", "search.json"),
        "datetime_utc")
    add(("sar_sentinel1", "sar_nisar"), "SAR",
        os.path.join(results_dir, "sar", "search.json"), "datetime_utc")
    for p in sorted(glob.glob(os.path.join(results_dir, "gegd", "*", "search.json"))):
        if (_load_json(p) or {}).get("format") == "landslide-gegd-search":
            add(("maxar",), "Maxar", p, "origin_utc")
    return out


def _stale_notes(results_dir, sections, lo, exact):
    """One sentence per other event time a listed source's search was made for."""
    if lo is None:
        return []
    by_time = {}
    for keys, title, t in _search_times(results_dir):
        if abs((t - lo).total_seconds()) > STALE_S and any(sections.get(k) for k in keys):
            by_time.setdefault(t.replace(second=0, microsecond=0), []).append(title)
    notes = []
    for t, titles in sorted(by_time.items()):
        titles = list(dict.fromkeys(titles))
        names = (titles[0] if len(titles) == 1 else
                 ", ".join(titles[:-1]) + " and " + titles[-1])
        diff = (t - lo).total_seconds()
        notes.append(
            f"The {names} search{'es were' if len(titles) > 1 else ' was'} made for an "
            f"event at {_when(t, False)}, {_span(diff)} {'before' if diff < 0 else 'after'} "
            f"the CSV's event time ({_when(lo, exact)}). The CSV dates before/after "
            "against its own event time; if that is the right one, search "
            f"{'those tabs' if len(titles) > 1 else 'that tab'} again so the date "
            "windows match it.")
    return notes


def _moved_note(moved, lo, exact):
    if not moved:
        return ""
    parts = [f"{_TITLES.get(sec, sec)} {sid} (acquired {when}) is {new}, not {old}"
             for sec, sid, old, new, when in moved]
    n = len(moved)
    return (f"{n} scene{'s' if n > 1 else ''} the tabs had on the other side of the event "
            f"{'were' if n > 1 else 'was'} moved, dated against {_when(lo, exact)}: "
            + "; ".join(parts) + ".")


# 26AUG10213657-M2AS_R1C1-200014600605_01_P001.TIF: one tile of a Maxar order
# delivery. Its catalog ID is in the strip's .IMD beside it (the tile part dropped).
_MAXAR_TILE_RE = re.compile(
    r"^(?P<strip>\d{2}[A-Z]{3}\d{8}-[A-Z0-9]+)_R\d+C\d+-(?P<order>\d+_\d{2}_P\d{3})\.TIF$",
    re.IGNORECASE)


def maxar_delivery_scenes(path, event_id=""):
    """The scene of a GeoTIFF from a Maxar order delivery, read from the .IMD (or
    .XML) the delivery puts beside it: catalog ID, satellite, acquisition time.
    [] for any other file, or when that metadata is missing."""
    name = os.path.basename(str(path or ""))
    m = _MAXAR_TILE_RE.match(name)
    if not m:
        return []
    stem = os.path.join(os.path.dirname(path), f"{m.group('strip')}-{m.group('order')}")
    text = ""
    for ext in (".IMD", ".imd", ".XML", ".xml"):
        try:
            with open(stem + ext, encoding="utf-8", errors="replace") as f:
                text = f.read()
            break
        except OSError:
            continue

    def field(imd, xml):
        hit = re.search(imd + r'\s*=\s*"?([^";\n]+)"?;', text) or re.search(
            rf"<{xml}>([^<]+)</{xml}>", text)
        return hit.group(1).strip() if hit else ""
    cat = field("CatId", "CATID")
    if not cat:
        return []
    when = field("firstLineTime", "FIRSTLINETIME")
    return [prov.scene(cat, _side_for(when, event_id), when, prov.ARCHIVE_MAXAR,
                       field("satId", "SATID") or "Maxar")]


_PLANET_NAME_RE = re.compile(
    r"^PlanetScope (?P<side>before|after) (?P<date>\d{4}-\d{2}-\d{2})"
    r"(?: \((?P<n>\d+) scenes stitched\))?")
_OPTICAL_NAME_RE = re.compile(r"^(?P<src>S2|Landsat) (?P<side>pre|post) (?P<date>\d{4}-\d{2}-\d{2})")
# a signed Sentinel-2 COG: .../S2B_MSIL2A_20260801T212519_N0512_R043_T06VWP_20260801T232136.SAFE/...
_S2_SAFE_RE = re.compile(r"/(S2[A-D]_MSIL2A_\d{8}T\d{6})_N\d{4}_(R\d{3}_T\w{5}_\d{8}T\d{6})\.SAFE/")


def layer_name_scenes(name, source="", planet_search=None, optical_search=None):
    """The scenes a layer that records nothing names by its name (or stream URL)
    alone -- a layer added before the tabs recorded their scenes (2026-12-01):

      * a Planet tile preview "PlanetScope before 2026-06-04 [(2 scenes stitched)]"
        -> the Planet search's scenes of that side and day;
      * a Sentinel-2 / Landsat preview "S2 pre 2026-08-01" -> the one scene of that
        side, day and source in the search; a streamed COG names its scene in the
        URL.

    [] when the searches do not settle which scene it is: a CSV row needs the ID,
    and a day alone is not one (Ethan, 2026-12-01). [] for any other name."""
    name, source = str(name or ""), str(source or "")
    m = _S2_SAFE_RE.search(source)
    if m:
        sid = f"{m.group(1)}_{m.group(2)}"
        side = prov.side_in(optical_search, sid)
        c = prov.candidate(optical_search, sid)
        return [prov.scene(sid, side, c.get("date") or "", search=_tab_search(
            optical_search, cloud=True) if c else "")]
    m = _PLANET_NAME_RE.match(name)
    if m:
        side = "pre" if m.group("side") == "before" else "post"
        day = m.group("date")
        line = _tab_search(planet_search, cloud=True) if planet_search else ""
        hits = [c for c in (planet_search or {}).get(side) or []
                if isinstance(c, dict)
                and str(c.get("date") or prov.planet_time(c.get("id")))[:10] == day]
        # the preview showed exactly this many of that day's scenes; when the search
        # lists another number, which ones is a guess
        if hits and len(hits) == int(m.group("n") or 1):
            return [prov.scene(c.get("id"), side, c.get("date") or "", search=line,
                               source="PlanetScope") for c in hits]
        return []
    m = _OPTICAL_NAME_RE.match(name)
    if m:
        side, day = m.group("side"), m.group("date")
        src = "Sentinel-2" if m.group("src") == "S2" else "Landsat"
        hits = [c for c in (optical_search or {}).get(side) or []
                if isinstance(c, dict) and str(c.get("date") or "")[:10] == day
                and (c.get("source") or src) == src]
        if len(hits) == 1:
            return [prov.from_candidate(hits[0], side, _tab_search(optical_search, cloud=True))]
    return []


def _file_rows(path, event_id):
    """Rows for one GeoTIFF that nothing else placed: the record it carries, else
    a Maxar delivery's .IMD. A file with neither -- a Run's whose metadata.json a
    re-run under the same event ID overwrote -- names no scene ID, so no row."""
    scenes = prov.file_scenes(path) or maxar_delivery_scenes(path, event_id)
    return _record_rows({path: scenes}, event_id) if scenes else []


def _own_files(results_dir):
    """Every GeoTIFF the tabs saved in the project's own folder."""
    if not results_dir:
        return []
    out = []
    for sub in ("qgis_packages", "planet", os.path.join("sar", "amplitude"),
                os.path.join("sar", "change")):
        out += sorted(glob.glob(os.path.join(results_dir, sub, "*.tif")))
    return out


# ---------------------------------------------------------------- together

def collect(results_dir, event_id="", viewer=None, maxar=(), layers=None, extents=None,
            records=None, origin=None, notes=None):
    """{section key: [rows]} in SECTIONS order; tables with no rows are left out.

    Each row is COLUMNS plus "_search", the line saying how its source was
    searched (for search_lines; to_csv leaves it out of the CSV).

    Every scene the project used is a row: all that each tab downloaded into
    results_dir (the project's own folder), every strip in `maxar`, and the
    scenes behind the files in `viewer` and `layers` wherever they are.
    viewer: {"Before": [paths], "After": [paths]} -- the files draped in the
    figure. layers: every other file the project uses (each layer's, and the
    shared-folder SAR found for this event). A file outside results_dir is
    read only when named here: the shared folder mixes every event.
    maxar: the streamed strips, [{"fid", "side", "in_figure", "props"}] (props:
    the layer's landslide/gegd_* values -- event_id, acq_utc, catalog_id -- the
    fallback when no cached search knows the strip). event_id: stamped on every
    row (the loaded Detection's), whatever id a file was written under.
    extents: {path: (minx, miny, maxx, maxy) in lon/lat} of the shared SAR
    files; one whose search was another event's takes the id of the one frame
    there covering all of it.
    records: {file path, or a key for a layer with no file: [scene, ...]} -- what
    each layer and file RECORDS it shows (provenance.py). Read first; everything
    else is the fallback for what was made before the tabs recorded it.
    results_dir "" (an unsaved project): no folder is the project's own, so only
    the named files count -- the shared folder an unsaved project writes to
    holds every event's.
    origin: the event's origin time (the Detection's, a datetime or ISO string;
    naive = UTC). Before/after is each scene's acquisition against it, whatever
    side its tab gave it when it searched for an older event time; without it,
    the minute event_id names. A scene whose time cannot settle it (none, a date
    alone on the event day) keeps its tab's side.
    notes: a list to append a sentence to for scenes moved to the other side,
    and for each other event time a listed source's saved search was made for.
    Rows sort before -> after, then by acquisition time."""
    named = [p for label in ("Before", "After") for p in (viewer or {}).get(label) or [] if p]
    named += [p for p in layers or () if p]
    named += [p for p in records or () if p and os.path.isabs(p)]
    used = {_norm(p) for p in named}
    extra = {"qgis_packages": [], "planet": [], "sar": []}   # folders those files are in
    for p in named:
        d = os.path.dirname(p)
        if os.path.basename(d) in ("qgis_packages", "planet"):
            extra[os.path.basename(d)].append(d)
        elif (os.path.basename(d) in ("amplitude", "change")
              and os.path.basename(os.path.dirname(d)) == "sar"):
            extra["sar"].append(os.path.dirname(d))
    if not (results_dir and os.path.isdir(results_dir)):
        results_dir = ""
    rows = _record_rows(records, event_id or "")     # what the layers say, first

    def sar(results_dir, event_id, more):
        return _sar_rows(results_dir, event_id, more, extents)

    for build, more in ((_optical_rows, extra["qgis_packages"]),
                        (_planet_rows, extra["planet"]), (sar, extra["sar"])):
        try:
            rows += build(results_dir, event_id or "", more)
        except Exception:               # one tab's odd file never costs the others
            continue
    try:
        rows += _maxar_rows(results_dir, event_id or "", maxar)
    except Exception:
        pass
    # another event's file in the shared folder counts only when a layer reads it
    rows = [r for r in rows if r.get("_own", True)
            or any(_norm(f) in used for f in r.get("_files") or [])]
    # What no reader placed: a GeoTIFF in the project's folder, or one a layer
    # reads, that carries its own record -- or, made before records, says what it
    # can by its name (a Run whose metadata.json a re-run overwrote, a Maxar
    # delivery's .IMD).
    placed = {_norm(f) for r in rows for f in r.get("_files") or []}
    for p in _own_files(results_dir) + [p for p in named if p.lower().endswith(".tif")]:
        if _norm(p) in placed:
            continue
        placed.add(_norm(p))
        try:
            rows += _file_rows(p, event_id or "")
        except Exception:               # an unreadable file never costs the rest
            continue
    # Before/after from the acquisition, not the side each tab gave it: that was
    # dated against the event time the tab had when it searched (see _origin).
    # Every copy of a scene takes the side its best-known time gives, so a copy
    # with no time cannot stay behind on the old side as a second row.
    lo, hi = _origin(origin, event_id)
    exact = _as_utc(origin) is not None
    moved = []
    if lo is not None:
        best = {}
        for r in rows:
            k = (r["_section"], r["scene_id"])
            if r["acquired_utc"] != NA and len(r["acquired_utc"]) > len(best.get(k, "")):
                best[k] = r["acquired_utc"]
        told = set()
        for r in rows:
            k = (r["_section"], r["scene_id"])
            side = _side_at(best.get(k), lo, hi)
            if not side or side == r["side"]:
                continue
            if r["side"] != NA and k not in told and r["scene_id"] not in (NA, None, ""):
                told.add(k)
                moved.append((k[0], k[1], r["side"], side, best[k]))
            r["side"] = side
    out = {key: [] for key, _t in SECTIONS}
    seen = {}
    stamp = event_label(event_id)
    for r in rows:
        sec = r.pop("_section")
        r.pop("_files", None)
        r.pop("_own", None)
        r.pop("_in_figure", None)       # every streamed strip is in the project
        # A row is a scene someone can fetch again: one whose ID the project no
        # longer knows (a SAR change map's undated-ID scene, a run whose record a
        # re-run overwrote) is left out, not listed as n/a (Ethan, 2026-12-01).
        if r["scene_id"] in (NA, None, ""):
            continue
        # one event ID on every row: the caller's, in the Detection box's form --
        # never a run's own 'event_260821_1318' or whatever a file was written under
        r["event_id"] = stamp or event_label(r["event_id"]) or NA
        key = (sec, r["side"], r["scene_id"])
        first = seen.get(key)
        if first is not None:           # one scene in two runs' composites, or a
            # record and a file read of it: keep one row, with the best of each
            if first.get("_search") in (None, NA) and r.get("_search") not in (None, NA):
                first["_search"] = r["_search"]
            if len(first["acquired_utc"]) < len(r["acquired_utc"]) or first["acquired_utc"] == NA:
                if r["acquired_utc"] != NA:
                    first["acquired_utc"] = r["acquired_utc"]
            continue
        seen[key] = r
        out[sec].append(r)
    order = {"before": 0, "after": 1}
    for sec in out:
        out[sec].sort(key=lambda r: (order.get(r["side"], 2), r["acquired_utc"], r["scene_id"]))
    out = {k: v for k, v in out.items() if v}
    if notes is not None:
        note = _moved_note(moved, lo, exact)
        notes.extend(([note] if note else []) + _stale_notes(results_dir, out, lo, exact))
    return out


def count(sections):
    return sum(len(v) for v in sections.values())


def to_csv(sections):
    """One CSV text: COLUMNS, then every row, grouped by mission in SECTIONS
    order (before -> after inside each). No BOM: the viewer adds it when it
    saves the file, for Excel."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(COLUMNS)
    for key, _t in SECTIONS:
        for r in sections.get(key, []):
            w.writerow([r.get(c, NA) for c in COLUMNS])
    return buf.getvalue()


def search_lines(sections):
    """['Sentinel-2: within 15 km of ..., 2026-07-28 to 2026-12-25 (UTC), ...'],
    one per source searched, for imagery_details.txt."""
    out = []
    for key, title in SECTIONS:
        lines = list(dict.fromkeys(r.get("_search") or NA for r in sections.get(key, [])))
        if len(lines) > 1:              # a row whose search is unknown adds nothing
            lines = [x for x in lines if x != NA]
        for line in lines:
            note = "; scene_id in the CSV is the Maxar catalog ID" if key == "maxar" else ""
            out.append(f"{title}: {line}{note}")
    return out


def payload(sections, event_id):
    """The viewer's scene_csv config: {"name" (<event_id>_remote_sensing.csv, the
    file the button saves; the Detection's event ID is YYYYMMDD_HHMM), "csv", "n"
    (scenes), "tables" (the missions in it), "searches" (for imagery_details.txt)}."""
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(event_id or "")).strip("._") or "event"
    return {"name": stem + "_remote_sensing.csv", "csv": to_csv(sections), "n": count(sections),
            "tables": [t for k, t in SECTIONS if k in sections],
            "searches": search_lines(sections)}
