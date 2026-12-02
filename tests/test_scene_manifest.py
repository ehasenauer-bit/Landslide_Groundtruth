#!/usr/bin/env python3
"""The 3D viewer's metadata CSV: every scene the project used, SAR included, as
small per-mission tables someone outside the project can fetch the scenes from.

One CSV, <event ID>_remote_sensing.csv, with six columns (event_id, side,
acquired_utc, scene_id, archive, dataset), rows grouped by mission; how each
source was searched goes once per source into imagery_details.txt. Ethan cut it
to this on 2026-11-18 from per-mission tables of 26-28 columns.

scene_manifest reads what each imagery tab leaves in the project folder, not
the tables on screen (empty again after a reopen). These checks pin the ways a
row could go wrong without anyone noticing in the CSV itself:

  * the wrong scenes -- every scene the project downloaded or has a layer of
    (Ethan, 2026-11-30; it was the figure's plus every SAR scene), but from the
    shared folder only this event's; a search candidate never downloaded must
    not appear, and a downloaded one whose search entry is gone must not vanish;
    a SAR change map lists the scenes its name dates;
  * an empty cell -- a value the project never recorded reads "n/a";
  * the wrong identity -- the right archive + dataset, the Maxar catalog ID
    (not GEGD's UUID), the loaded Detection's event id on every row whatever a
    file was named under;
  * the wrong match -- a NISAR and a Sentinel-1 file on the same track number
    and date must each find their own radar's scene, and of two frames of one
    pass, the one that covers the AOI.

Synthetic fixtures only (the repo is public).
"""
import csv
import io
import json
import os
import re
import subprocess
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from landslide_groundtruth import scene_manifest as M                # noqa: E402
from landslide_groundtruth import web3d_export as W                  # noqa: E402

fails = []
NA = M.NA


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


def box_poly(minx, miny, maxx, maxy):
    return {"type": "Polygon", "coordinates": [[[minx, miny], [maxx, miny], [maxx, maxy],
                                                [minx, maxy], [minx, miny]]]}


def write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if isinstance(obj, (dict, list)):
            json.dump(obj, f)
        else:
            f.write(obj)
    return path


def ids(sections, key):
    return [r["scene_id"] for r in sections.get(key, [])]


def cells(r):
    return tuple(r[c] for c in M.COLUMNS)


LAT, LON, R = 60.0, -140.0, 10.0
BOX = M.aoi_box({"lat": LAT, "lon": LON, "params": {"radius_km": R}})
MINX, MINY, MAXX, MAXY = BOX
MIDX = (MINX + MAXX) / 2

# ---------------------------------------------------------------- coverage
full = box_poly(MINX - 1, MINY - 1, MAXX + 1, MAXY + 1)
half = box_poly(MINX - 1, MINY - 1, MIDX, MAXY + 1)
check("a footprint over the whole box covers 100%",
      abs(M.coverage_pct({"geometry": full}, BOX) - 100) < 1e-6)
check("a footprint over the west half covers 50%",
      abs(M.coverage_pct({"geometry": half}, BOX) - 50) < 1e-6)
check("a footprint stored as the str() of a dict still parses",
      abs(M.coverage_pct({"geometry": str(half)}, BOX) - 50) < 1e-6)
check("no geometry -> untestable (None), not 0",
      M.coverage_pct({}, BOX) is None)
diamond = {"type": "Polygon", "coordinates": [[[MIDX, MINY - 5], [MAXX + 5, (MINY + MAXY) / 2],
                                               [MIDX, MAXY + 5], [MINX - 5, (MINY + MAXY) / 2]]]}
check("a big tilted footprint around the box covers 100%",
      abs(M.coverage_pct({"geometry": diamond}, BOX) - 100) < 1e-6,
      M.coverage_pct({"geometry": diamond}, BOX))

# ---------------------------------------------------------------- the tables
check("six columns, the same in every table",
      M.COLUMNS == ("event_id", "side", "acquired_utc", "scene_id", "archive", "dataset"))
check("one table per mission, SAR split by radar",
      [k for k, _t in M.SECTIONS] == ["sentinel2", "landsat", "planetscope", "maxar",
                                      "sar_sentinel1", "sar_nisar"])

with tempfile.TemporaryDirectory() as proj:
    ev = "AK2099-0101"                  # the loaded Detection's id
    old = "event_990102_0000"           # what some files were written under
    params = {"radius_km": R, "pre_days": 30, "post_days": 60, "max_cloud": 50.0}
    # ------------------------------------------------ Sentinel-2 / Landsat
    S2_PRE = "S2A_MSIL2A_20990101T213529_R086_T05VPG_20990101T233244"
    S2_GONE = "S2B_MSIL2A_20990120T213531_R086_T05VPG_20990121T003818"
    LS_POST = "LC09_L2SP_062018_20990120_02_T1"
    pkg = os.path.join(proj, "qgis_packages")
    pre_tif = os.path.join(pkg, f"{old}_pre_2099-01-01_hdr.tif")
    post_tif = os.path.join(pkg, f"{old}_post_2099-01-20_hdr.tif")
    ls_tif = os.path.join(pkg, f"{old}_post_2099-01-20_l_hdr.tif")
    write(os.path.join(pkg, f"{old}_metadata.json"), {
        "event_id": old, "sensor": "s2", "datetime_utc": "2099-01-02 00:00:00",
        "pre_scenes": [S2_PRE], "post_scenes": [S2_GONE],
        "pre_dates": ["2099-01-01"], "post_dates": ["2099-01-20"],
        "layers": [pre_tif, post_tif, os.path.join(pkg, f"{old}_dbright_x_vs_y.tif"),
                   os.path.join(pkg, f"{old}_point.gpkg")]})
    write(os.path.join(pkg, f"{old}_l_metadata.json"), {
        "event_id": old, "sensor": "landsat", "datetime_utc": "2099-01-02 00:00:00",
        "pre_scenes": [], "post_scenes": [LS_POST], "post_dates": ["2099-01-20"],
        "layers": [ls_tif]})
    write(os.path.join(proj, "search.json"), {
        "lat": LAT, "lon": LON, "params": params, "event_id": old,
        "datetime_utc": "2099-01-02T00:00:00",
        "pre": [{"id": S2_PRE, "date": "2099-01-01T21:35:29.024", "gap_days": 1,
                 "aoi_cloud_pct": 3.4, "aoi_snow_pct": 80.0, "aoi_cloud_method": "ocm",
                 "cloud_pct": 40.0, "source": "Sentinel-2", "geometry": full,
                 "bbox": [-141.5, 59.5, -138.5, 60.5]},
                {"id": "S2A_NEVER_DOWNLOADED", "date": "2099-01-02T21:35:29",
                 "gap_days": 0, "source": "Sentinel-2", "geometry": full}],
        "post": [{"id": LS_POST, "date": "2099-01-20T21:40:00", "gap_days": 18,
                  "aoi_cloud_pct": None, "cloud_pct": 44.6, "source": "Landsat",
                  "geometry": half}]})

    # ------------------------------------------------ PlanetScope
    pdir = os.path.join(proj, "planet")
    p_single = write(os.path.join(pdir, f"{old}_pre_20981225_211844_55_2534_planet_hdr.tif"), "x")
    p_retone = write(os.path.join(pdir, f"{old}_pre_20981225_211844_55_2534_planet_knee.tif"), "x")
    p_multi = write(os.path.join(pdir, f"{old}_post_20990105_2scenes_1a2b3c4d_planet_hdr_toa.tif"), "x")
    p_lost = write(os.path.join(pdir, f"{old}_post_20990110_3scenes_deadbeef_planet_hdr.tif"), "x")
    write(os.path.join(pdir, f"{old}_dbright_a_vs_b.tif"), "x")      # a change product, not a scene
    write(os.path.join(pdir, "render.json"), {
        "pre": p_single, "post": p_multi,
        "scenes": {"pre": ["20981225_211844_55_2534"],
                   "post": ["20990105_200000_10_aaaa", "20990105_200001_10_bbbb"]}})
    write(os.path.join(pdir, "search.json"), {
        "lat": LAT, "lon": LON, "params": dict(params, max_cloud=100.0),
        "datetime_utc": "2099-01-02T00:00:00",
        "pre": [{"id": "20981225_211844_55_2534", "date": "2098-12-25T21:18:44.55",
                 "gap_days": 7, "cloud_pct": 20.0, "source": "PlanetScope",
                 "geometry": str(half)}],
        "post": [{"id": "20990105_200000_10_aaaa", "date": "2099-01-05T20:00:00",
                  "gap_days": 4, "cloud_pct": 1.0, "source": "PlanetScope", "geometry": full}]})

    # ------------------------------------------------ SAR
    S1_EDGE = "S1A_IW_GRDH_1SDV_20981228T030000_20981228T030025_012345_00ABCD_rtc"
    S1_FULL = "S1A_IW_GRDH_1SDV_20981228T030020_20981228T030045_012345_00ABCE_rtc"
    NI = "NISAR_L2_PR_GCOV_030_130_D_057_4005_DHDH_A_20981228T050257_20981228T050336_P05023_N_F_J_001"
    sdir = os.path.join(proj, "sar")
    s1 = write(os.path.join(sdir, "amplitude", "S1_2098-12-28_desc_t130_VV_20m.tif"), "x")
    ni = write(os.path.join(sdir, "amplitude", "NISAR_2098-12-28_desc_t130_HH_20m.tif"), "x")
    s1x = write(os.path.join(sdir, "amplitude", "S1_2099-01-09_asce_t64_VV_20m.tif"), "x")
    write(os.path.join(sdir, "change", "S1_change_log-ratio_x.tif"), "x")
    write(os.path.join(sdir, "search.json"), {
        "lat": LAT, "lon": LON, "params": dict(params, max_cloud=None), "event_id": old,
        "datetime_utc": "2099-01-02T00:00:00",
        "pre": [{"id": S1_EDGE, "date": "2098-12-28T03:00:00", "gap_days": 5,
                 "orbit_state": "descending", "relative_orbit": 130,
                 "polarizations": ["VV", "VH"], "source": "Sentinel-1", "geometry": half},
                {"id": S1_FULL, "date": "2098-12-28T03:00:20", "gap_days": 5,
                 "orbit_state": "descending", "relative_orbit": 130,
                 "polarizations": ["VV", "VH"], "source": "Sentinel-1", "geometry": full},
                {"id": NI, "date": "2098-12-28T05:02:57", "gap_days": 5,
                 "orbit_state": "descending", "relative_orbit": 130, "frame": 57, "cycle": 30,
                 "mode": "4005", "polarizations": ["HH", "HV"], "band": "L",
                 "product": "provisional", "collection": "NISAR_L2_GCOV_PROVISIONAL_V1",
                 "source": "NISAR", "geometry": full}],
        "post": []})

    # ------------------------------------------------ Maxar (cached search)
    FID_FIG, FID_OTHER, FID_LOST = "f1g-uuid", "0th-uuid", "lost-uuid"

    def feature(fid, acq, cat):
        return {"type": "Feature", "id": fid, "geometry": half, "properties": {
            "featureId": fid, "legacyIdentifier": cat, "acquisitionDate": acq,
            "source": "WV03_VNIR", "offNadirAngle": 21.04, "sunElevation": 12.3,
            "sunAzimuth": 171.4, "groundSampleDistance": 0.312, "processingLevel": "LV3D",
            "productName": "DAILY_TAKE", "cloudCover": 0.007}}
    write(os.path.join(proj, "gegd", old, "search.json"), {
        "format": "landslide-gegd-search", "version": 1, "searched_utc": "2099-01-30T00:00:00Z",
        "event_id": old, "lat": LAT, "lon": LON, "radius_km": R,
        "origin_utc": "2099-01-02T00:00:00.000000Z",
        "t0": "2098-01-02T00:00:00.000000Z", "t1": "2099-04-02T00:00:00.000000Z",
        "features": [feature(FID_FIG, "2099-01-04T12:00:00.000Z", "10400100ABCDEF00"),
                     feature(FID_OTHER, "2098-12-01T12:00:00.000Z", "10400100ABCDEF01")]})
    streams = [
        {"fid": FID_FIG, "side": "post", "in_figure": True},
        {"fid": FID_OTHER, "side": "pre", "in_figure": False},
        {"fid": FID_LOST, "side": "pre", "in_figure": True,
         "props": {"acq_utc": "2098-12-20T12:00:00Z", "sensor": "WV02", "ona": 9.87,
                   "level": "LV2A", "catalog_id": "10300100LOST000"}}]

    figure = {"Before": [pre_tif], "After": [p_multi]}
    secs = M.collect(proj, ev, viewer=figure, maxar=streams)
    every = M.collect(proj, ev, maxar=streams)

    # ---- the right scenes: everything the project used, not just the figure's
    check("every optical scene the project downloaded, in the figure or not",
          ids(secs, "sentinel2") == [S2_PRE, S2_GONE] and ids(secs, "landsat") == [LS_POST],
          {k: ids(secs, k) for k in ("sentinel2", "landsat")})
    check("a multi-scene Planet render lists each scene render.json names",
          {"20990105_200000_10_aaaa", "20990105_200001_10_bbbb"} <= set(ids(secs, "planetscope"))
          and len(secs["planetscope"]) == 3, ids(secs, "planetscope"))
    check("every downloaded SAR scene with a known ID, though none is in the figure",
          len(secs.get("sar_sentinel1", [])) == 1 and len(secs.get("sar_nisar", [])) == 1)
    check("Maxar: every strip streamed into the project (with a record or without)",
          sorted(ids(secs, "maxar")) == ["10300100LOST000", "10400100ABCDEF00",
                                         "10400100ABCDEF01"], ids(secs, "maxar"))
    check("the project's own folder is listed whole, figure or no figure",
          {k: ids(secs, k) for k in secs} == {k: ids(every, k) for k in every},
          {k: len(v) for k, v in every.items()})
    check("a search candidate that was never downloaded is not a row",
          "S2A_NEVER_DOWNLOADED" not in ids(every, "sentinel2"))
    check("a re-toned Planet render is the same scene, not a second row",
          ids(every, "planetscope").count("20981225_211844_55_2534") == 1)
    # a hash is not a scene ID an archive knows (it used to be listed as one), and a
    # row needs one: the render render.json no longer resolves is no row
    lost = [r for r in every.get("planetscope", []) if r["acquired_utc"][:10] == "2099-01-10"]
    check(f"a hashed Planet render render.json no longer knows: no row ({lost})",
          "20990110_3scenes_deadbeef" not in ids(every, "planetscope") and not lost)
    check("no row anywhere has an n/a scene ID",
          not [r for rows in every.values() for r in rows if r["scene_id"] == M.NA])
    check("tables come in SECTIONS order, empty ones left out",
          list(every) == [k for k, _t in M.SECTIONS if k in every]
          and "maxar" not in M.collect(proj, ev))

    # ---- no empty cell; the six columns plus the search line, nothing else
    for name, ss in (("figure", secs), ("everything", every)):
        bad = [(k, c) for k, rows in ss.items() for r in rows for c, v in r.items()
               if v in ("", None)]
        check(f"no empty cell anywhere ({name})", not bad, bad[:5])
        check(f"each row is the six columns plus its search line ({name})",
              all(set(r) == set(M.COLUMNS) | {"_search"} for rows in ss.values() for r in rows))
    check("every row has the loaded Detection's event id, not the file's",
          all(r["event_id"] == ev for rows in every.values() for r in rows))
    # With no Detection loaded the rows used to carry each run's own
    # 'event_990102_0000' (seen in a Wrangell export, 2026-12-01): the Event ID
    # column is the Detection box's YYYYMMDD_HHMM form, whatever a file was named for.
    check("a run's own event_YYMMDD_HHMM reads as YYYYMMDD_HHMM",
          M.event_label("event_260821_1318") == "20260821_1318"
          and M.event_label("20260821_1318") == "20260821_1318"
          and M.event_label("AK2099-0101") == "AK2099-0101" and M.event_label("") == "")
    no_det = M.collect(proj, "")
    labels = {r["event_id"] for rows in no_det.values() for r in rows}
    check(f"no Detection: no row says 'event_' ({sorted(labels)})",
          labels and not any(str(x).startswith("event_") for x in labels))
    check("a run's event id given in its own form is stamped in the Detection's",
          {r["event_id"] for rows in M.collect(proj, old).values() for r in rows}
          == {"20990102_0000"})

    # ---- the right values
    check("Sentinel-2 row",
          cells(secs["sentinel2"][0]) == (ev, "before", "2099-01-01T21:35:29Z", S2_PRE,
                                          M.ARCHIVE_MPC, "sentinel-2-l2a"),
          secs["sentinel2"][0])
    gone_row = next(r for r in every["sentinel2"] if r["scene_id"] == S2_GONE)
    check("a downloaded scene whose search entry is gone keeps the Run's date",
          cells(gone_row) == (ev, "after", "2099-01-20", S2_GONE, M.ARCHIVE_MPC,
                              "sentinel-2-l2a"), gone_row)
    check("Landsat row",
          cells(every["landsat"][0]) == (ev, "after", "2099-01-20T21:40:00Z", LS_POST,
                                         M.ARCHIVE_MPC, "landsat-c2-l2"), every["landsat"][0])
    pa = next(r for r in secs["planetscope"] if r["scene_id"] == "20990105_200000_10_aaaa")
    pb = next(r for r in secs["planetscope"] if r["scene_id"] == "20990105_200001_10_bbbb")
    check("PlanetScope row", cells(pa) == (ev, "after", "2099-01-05T20:00:00Z",
                                           "20990105_200000_10_aaaa", M.ARCHIVE_PLANET,
                                           "PSScene"), pa)
    check("a Planet id the search no longer lists still gets its time from the id",
          pb["acquired_utc"] == "2099-01-05T20:00:01Z", pb)
    s1rows = {r["acquired_utc"][:10]: r for r in secs["sar_sentinel1"]}
    check("an S1 file matches its own radar's scene, the frame that covers the AOI",
          cells(s1rows.get("2098-12-28", {c: "" for c in M.COLUMNS}))
          == (ev, "before", "2098-12-28T03:00:20Z", S1_FULL, M.ARCHIVE_MPC, "sentinel-1-rtc"),
          s1rows.get("2098-12-28"))
    check("a NISAR file on the same track number + date matches NISAR, ASF dataset",
          cells(secs["sar_nisar"][0]) == (ev, "before", "2098-12-28T05:02:57Z", NI,
                                          M.ARCHIVE_ASF, "NISAR_L2_GCOV_PROVISIONAL_V1"),
          secs["sar_nisar"][0])
    check("an unmatched SAR file (no search names its scene): no row, not an n/a one",
          "2099-01-09" not in s1rows, s1rows.get("2099-01-09"))
    mx = {r["scene_id"]: r for r in secs["maxar"]}
    check("Maxar from the cached search: the catalog ID, not GEGD's UUID",
          cells(mx.get("10400100ABCDEF00", {c: "" for c in M.COLUMNS}))
          == (ev, "after", "2099-01-04T12:00:00Z", "10400100ABCDEF00", M.ARCHIVE_GEGD,
              "Maxar:FinishedFeature"), mx)
    check("Maxar strip with no cached record: the layer's catalog ID and time",
          (mx.get("10300100LOST000") or {}).get("acquired_utc") == "2098-12-20T12:00:00Z")
    check("rows sort before -> after inside a table",
          [r["side"] for r in every["sentinel2"]] == ["before", "after"]
          and [r["side"] for r in every["maxar"]][-1] == "after")

    # ---- how each source was searched
    line = secs["sentinel2"][0]["_search"]
    check("optical search line: radius, centre, window from the event time, cloud limit",
          line == "within 10 km of 60.00000, -140.00000, 2098-12-03 to 2099-03-03 (UTC), "
                  "scenes up to 50% cloud", line)
    check("Planet at 100% says no cloud limit",
          pa["_search"].endswith("no cloud limit"), pa["_search"])
    check("SAR search line has no cloud limit at all",
          secs["sar_nisar"][0]["_search"]
          == "within 10 km of 60.00000, -140.00000, 2098-12-03 to 2099-03-03 (UTC)",
          secs["sar_nisar"][0]["_search"])
    check("Maxar search line uses the cached search's own window",
          mx["10400100ABCDEF00"]["_search"]
          == "within 10 km of 60.00000, -140.00000, 2098-01-02 to 2099-04-02 (UTC)",
          mx["10400100ABCDEF00"]["_search"])

    # ---- another event's run in the same folder is left out
    write(os.path.join(pkg, "AK2099-9999_metadata.json"), {
        "event_id": "AK2099-9999", "sensor": "s2",
        "pre_scenes": ["S2A_MSIL2A_20990101T213529_R086_T05VPH_20990101T233244"],
        "post_scenes": []})
    write(os.path.join(pkg, f"{old}_metadata.json"), dict(json.load(open(
        os.path.join(pkg, f"{old}_metadata.json"))), event_id=ev))
    check("another event's run is not listed",
          not any("T05VPH" in s for s in ids(M.collect(proj, ev), "sentinel2")))
    check("...unless no run matches the event at all",
          any("T05VPH" in s for s in ids(M.collect(proj, "AK2099-0000"), "sentinel2")))

    # ---- one CSV, grouped by mission
    titles = [t for k, t in M.SECTIONS if k in secs]
    text = M.to_csv(secs)
    back = list(csv.DictReader(io.StringIO(text)))
    flat = [r for k, _t in M.SECTIONS for r in secs.get(k, [])]
    check("one CSV: the six columns, every row of every mission, grouped in SECTIONS order",
          tuple(back[0]) == M.COLUMNS and len(back) == len(flat)
          and [tuple(b.values()) for b in back] == [cells(r) for r in flat])
    colls = [b["dataset"] for b in back]
    check("SAR rows come last, together",
          colls[-2:] == ["sentinel-1-rtc", "NISAR_L2_GCOV_PROVISIONAL_V1"],
          colls)
    check("no blank cell and no search line in the CSV",
          ",," not in text and not re.search(r",\r\n", text) and "within" not in text)
    lines = M.search_lines(secs)
    check("search lines: once per source, titled",
          lines[0] == f"Sentinel-2: {line}" and sum(l.startswith("Sentinel-2:") for l in lines) == 1
          and any(l.startswith("SAR - NISAR: within") for l in lines), lines)
    check("the Maxar search line says scene_id is the catalog ID",
          any(l.startswith("Maxar / WorldView: within") and "Maxar catalog ID" in l
              for l in lines), lines)

    # ---- what the viewer embeds
    pl = M.payload(secs, "20990102_0304")
    check("payload: <event ID>_remote_sensing.csv, the CSV, the count, the missions, "
          "the searches",
          pl["name"] == "20990102_0304_remote_sensing.csv" and pl["csv"] == text
          and pl["n"] == len(flat) and pl["tables"] == titles and pl["searches"] == lines)
    check("a date unfit for a file name is made safe; none at all still names the file",
          M.payload(secs, "2099/01/02")["name"] == "2099_01_02_remote_sensing.csv"
          and M.payload(secs, "")["name"] == "event_remote_sensing.csv")

    # ---- one tab's odd file never costs the others
    write(os.path.join(sdir, "search.json"), "{not json")
    rows3 = M.collect(proj, ev)
    check("an unreadable SAR search still lists the optical scenes (the SAR files, with "
          "no search to name their scenes, are no rows)",
          "sentinel2" in rows3 and not any(k.startswith("sar_") for k in rows3))

check("an empty / missing folder is no tables, not an error",
      M.collect("") == {} and M.collect("/nonexistent/folder/x") == {})

# ---------------------------------------------------------------- an older project
# Before results followed the project folder, a Run wrote into the SHARED results
# folder. A project from then still drapes those files, but its own folder has no
# qgis_packages: the CSV came out empty and the page's button greyed out. The
# shared search.json is whichever event searched there last.
with tempfile.TemporaryDirectory() as root:
    proj = os.path.join(root, "project")
    os.makedirs(proj)
    shared = os.path.join(root, "shared")
    pkg = os.path.join(shared, "qgis_packages")
    ev = "AK2099-0202"
    S2_PRE = "S2A_MSIL2A_20990101T213529_R086_T05VPG_20990101T233244"
    S2_POST = "S2B_MSIL2A_20990120T213531_R086_T05VPG_20990121T003818"
    S2_ELSE = "S2A_MSIL2A_20990201T213529_R086_T05VPH_20990201T233244"
    pre_tif = os.path.join(pkg, f"{ev}_pre_2099-01-01_highlight.tif")
    post_tif = os.path.join(pkg, f"{ev}_post_2099-01-20_highlight.tif")
    write(os.path.join(pkg, f"{ev}_metadata.json"), {
        "event_id": ev, "sensor": "s2", "lat": LAT, "lon": LON, "search_radius_km": R,
        "pre_scenes": [S2_PRE], "post_scenes": [S2_POST],
        "pre_dates": ["2099-01-01"], "post_dates": ["2099-01-20"],
        "layers": [pre_tif, post_tif]})
    other = {"event_id": "AK2099-0303", "lat": 61.0, "lon": -149.0,
             "params": {"radius_km": 15, "pre_days": 30, "post_days": 60, "max_cloud": 50.0},
             "datetime_utc": "2099-02-01T00:00:00", "pre": [], "post": []}
    write(os.path.join(pkg, "AK2099-0303_metadata.json"), {       # its Run, same folder
        "event_id": "AK2099-0303", "sensor": "s2", "pre_scenes": [S2_ELSE],
        "post_scenes": [], "layers": [os.path.join(pkg, "AK2099-0303_pre_x_hdr.tif")]})
    write(os.path.join(shared, "search.json"), other)
    pldir = os.path.join(shared, "planet")
    pl_tif = write(os.path.join(pldir, f"{ev}_post_20990105_200000_10_aaaa_planet_hdr.tif"), "x")
    write(os.path.join(pldir, "search.json"), other)
    fig = {"Before": [pre_tif], "After": [post_tif, pl_tif]}

    old_secs = M.collect(proj, ev, viewer=fig)
    check("an older project's figure, draped from the shared folder, lists its scenes",
          ids(old_secs, "sentinel2") == [S2_PRE, S2_POST]
          and ids(old_secs, "planetscope") == ["20990105_200000_10_aaaa"],
          {k: ids(old_secs, k) for k in old_secs})
    check("another event's Run in the shared folder stays out",
          S2_ELSE not in ids(old_secs, "sentinel2"))
    s2_line = (old_secs.get("sentinel2") or [{}])[0].get("_search")
    check("another event's shared search.json is not this Run's: the Run's own centre + radius",
          s2_line == "within 10 km of 60.00000, -140.00000", s2_line)
    pl_line = (old_secs.get("planetscope") or [{}])[0].get("_search")
    check("...and a Planet render with no search of its own says n/a", pl_line == NA, pl_line)
    check("without a figure the shared folder is never read", M.collect(proj, ev) == {})
    write(os.path.join(shared, "search.json"), dict(other, event_id=ev, lat=LAT, lon=LON))
    s2_line = (M.collect(proj, ev, viewer=fig).get("sentinel2") or [{}])[0].get("_search")
    check("a shared search.json that names this event is used",
          s2_line == "within 15 km of 60.00000, -140.00000, 2099-01-02 to 2099-04-02 (UTC), "
                     "scenes up to 50% cloud", s2_line)

    # A Run started from the command line with a relative --out records its layers
    # relative to wherever it ran ('out/interactive/qgis_packages/x.tif'). Inside QGIS
    # the working directory is '/', so they matched no figure and the CSV came out
    # empty (Knik-Barry, 2026-11-30). Run from '/' here too, as QGIS does.
    rel_ev = "event_990301_1200"
    S2_REL = "S2A_MSIL2A_20990301T213529_R086_T05VPG_20990301T233244"
    rel_tif = os.path.join(pkg, f"{rel_ev}_pre_2099-03-01_highlight.tif")
    write(os.path.join(pkg, f"{rel_ev}_metadata.json"), {
        "event_id": rel_ev, "sensor": "s2", "lat": LAT, "lon": LON, "search_radius_km": R,
        "pre_scenes": [S2_REL], "post_scenes": [], "pre_dates": ["2099-03-01"],
        "layers": ["out/interactive/qgis_packages/" + os.path.basename(rel_tif)]})
    here = os.getcwd()
    os.chdir("/")
    try:
        rel_secs = M.collect(proj, "20990301_1200", viewer={"Before": [rel_tif], "After": []})
    finally:
        os.chdir(here)
    check("a Run that recorded relative layer paths is read beside its metadata.json, "
          "whatever the working directory", ids(rel_secs, "sentinel2") == [S2_REL],
          {k: ids(rel_secs, k) for k in rel_secs})

# ---------------------------------------------------------------- SAR change maps
# A change map's name dates its scenes. Every naming the SAR tab has used (the
# skeletons of the files in Ethan's results folders, 2026-11-30).
for name, want in (
        ("S1_change_log-ratio_2026-07-28_to_2026-08-21_t160_VV_7x7_20m_lee5_rn_a8.tif",
         ("S1", "2026-07-28", "2026-08-21", "160")),
        ("NISAR_change_log-ratio_MERGED_desc_2026-08-01_to_2026-08-13_t14_HH_7x7_15km_20m_lee5_rn_a8.tif",
         ("NISAR", "2026-08-01", "2026-08-13", "14")),
        ("S1_MERGED_agreeing_only_log-ratio_asce+desc_2026-07-30_to_2026-08-23_t14+94_VV_7x7_10km_20m_lee5_rn_a8.tif",
         ("S1", "2026-07-30", "2026-08-23", "14+94")),
        ("S1_change_log-ratio_FILLED_asce_from_none_2026-08-01_to_2026-08-13_t65_VV_fill-asce_7x7_15km_20m_lee5_rn_a8.tif",
         ("S1", "2026-08-01", "2026-08-13", "65")),
        ("S1_change_MT_int-corr_3xpre_to_2026-08-21_t160_VH_7x7_20m_lee5_rn_a8.tif",
         ("S1", None, "2026-08-21", "160")),
        ("S1_change_log-ratio_x.tif", None)):
    m = M._SAR_CHANGE_RE.match(name)
    got = m and (m.group("tag"), m.group("pre"), m.group("post"), m.group("tracks"))
    check(f"change-map name read: {name[:48]}…", got == want, got)

# ---------------------------------------------------------------- every file the project uses
# Ethan, 2026-11-30: "make sure the csv logs all files used in the project
# including SAR images". An older project's SAR sits in the SHARED folder, under
# names with no event in them, often as change maps only (the amplitudes were
# not kept, or were overwritten); the 3D tab names this event's files (layers=).
with tempfile.TemporaryDirectory() as root:
    proj = os.path.join(root, "project")
    os.makedirs(proj)
    shared = os.path.join(root, "shared")
    pkg, sar = os.path.join(shared, "qgis_packages"), os.path.join(shared, "sar")
    ev = "20990115_1200"                # the Detection: 2099-01-15 12:00 UTC
    run = "event_990115_1200"
    S2_A = "S2A_MSIL2A_20990110T213529_R086_T05VPG_20990110T233244"
    S2_B = "S2B_MSIL2A_20990120T213531_R086_T05VPG_20990121T003818"
    hl_pre = os.path.join(pkg, f"{run}_pre_2099-01-10_highlight.tif")
    hl_post = os.path.join(pkg, f"{run}_post_2099-01-20_highlight.tif")
    dndsi = os.path.join(pkg, f"{run}_dndsi_2099-01-10_vs_2099-01-20.tif")
    write(os.path.join(pkg, f"{run}_metadata.json"), {
        "event_id": run, "sensor": "s2", "lat": LAT, "lon": LON, "search_radius_km": R,
        "pre_scenes": [S2_A], "post_scenes": [S2_B],
        "pre_dates": ["2099-01-10"], "post_dates": ["2099-01-20"],
        "layers": [hl_pre, hl_post, dndsi]})
    lr = write(os.path.join(sar, "change", "S1_change_log-ratio_2099-01-08_to_2099-01-20"
                                           "_t160_VV_7x7_20m_lee5_rn_a8.tif"), "x")
    ic = write(os.path.join(sar, "change", "S1_change_int-corr_3xpre_to_2099-01-20"
                                           "_t160_VV_7x7_20m_lee5_rn_a8.tif"), "x")
    mg = write(os.path.join(sar, "change", "NISAR_MERGED_agreeing_only_log-ratio_asce+desc"
                                           "_2099-01-06_to_2099-01-22_t14+94_HH_7x7_15km_20m"
                                           "_lee5_rn_a8.tif"), "x")
    amp = write(os.path.join(sar, "amplitude", "S1_2099-01-08_desc_t160_VV_20m.tif"), "x")
    write(os.path.join(sar, "change", "S1_change_log-ratio_2099-03-01_to_2099-03-13"
                                      "_t65_VV_7x7_20m_lee5_rn_a8.tif"), "x")   # another event's
    write(os.path.join(sar, "amplitude", "S1_2099-03-01_asce_t65_VV_20m.tif"), "x")
    S1_08 = "S1A_IW_GRDH_1SDV_20990108T030000_20990108T030025_012345_00ABCD_rtc"
    sar_search = {"event_id": "AK2099-0303", "lat": 61.0, "lon": -149.0,
                  "params": {"radius_km": 15, "pre_days": 30, "post_days": 60},
                  "datetime_utc": "2099-03-05T00:00:00",
                  "pre": [{"id": S1_08, "date": "2099-01-08T03:00:00",
                           "orbit_state": "descending", "relative_orbit": 160,
                           "source": "Sentinel-1", "geometry": full}], "post": []}
    write(os.path.join(sar, "search.json"), sar_search)       # another event searched last
    fig = {"Before": [hl_pre], "After": [hl_post]}

    def sar_rows(secs, key):
        return [(r["side"], r["acquired_utc"][:10], r["scene_id"]) for r in secs.get(key, [])]

    check("the shared folder's SAR is not read unless named",
          not any(k.startswith("sar_") for k in M.collect(proj, ev, viewer=fig)))
    used = M.collect(proj, ev, viewer=fig, layers=[lr, ic, mg, amp])
    # Their names date the scenes, but another event's search.json gives no ID, and
    # a row is a scene someone can fetch again: none, rather than n/a rows (Ethan,
    # 2026-12-01). The ID-bearing cases follow.
    check("shared SAR whose scene IDs no search gives: no rows (not n/a ones)",
          not any(k.startswith("sar_") for k in used), {k: sar_rows(used, k) for k in used})

    # Mt. Logan, 2026-12-01: the shared search was another event's, nearby. A
    # frame is the same frame whoever searched it, so the one covering a whole
    # file lends that file its id (but nothing else). Holding the figure's
    # centre is not enough: Logan's t123 frame stopped 2 km short of the scar,
    # and its files came from the frame north of it, which that search lacked.
    S1_20 = "S1A_IW_GRDH_1SDV_20990120T030000_20990120T030025_012520_00AC00_rtc"
    s1_20 = {"id": S1_20, "date": "2099-01-20T03:00:00", "orbit_state": "descending",
             "relative_orbit": 160, "source": "Sentinel-1", "geometry": full}

    def foreign(*frames):                           # another event searched last
        write(os.path.join(sar, "search.json"), dict(sar_search, pre=list(frames)))

    foreign(sar_search["pre"][0], s1_20)            # 01-20 is 'pre' to ITS event (03-05)
    amp20 = write(os.path.join(sar, "amplitude", "S1_2099-01-20_desc_t160_VV_20m.tif"), "x")
    on_box = {p: BOX for p in (lr, amp, amp20)}     # each file's lon/lat extent

    def s1(layers, extents=on_box):
        return sar_rows(M.collect(proj, ev, layers=layers, extents=extents), "sar_sentinel1")

    lent = M.collect(proj, ev, viewer=fig, layers=[lr, amp], extents=on_box)
    check("another event's search lends the id of the frame covering the whole file",
          sar_rows(lent, "sar_sentinel1") == [("before", "2099-01-08", S1_08),
                                              ("after", "2099-01-20", S1_20)],
          sar_rows(lent, "sar_sentinel1"))
    check("...but not its search line or its event id",
          all(r["_search"] == NA and r["event_id"] == ev
              for r in lent.get("sar_sentinel1", [])))
    check("...nor its side: an amplitude after this event is 'after', whatever that "
          "search called it", s1([amp20]) == [("after", "2099-01-20", S1_20)], s1([amp20]))
    check("without the files' extents nothing is lent, so no row", s1([amp], {}) == [])
    check("a frame elsewhere lends nothing",
          s1([amp], {amp: (MINX + 5, MINY, MAXX + 5, MAXY)}) == [])
    most = box_poly(MINX - 1, MINY - 1, MAXX - 0.1 * (MAXX - MINX), MAXY + 1)
    foreign(dict(sar_search["pre"][0], geometry=most))
    check("a frame holding the centre but not the whole file lends nothing (Logan's t123)",
          s1([amp]) == [], s1([amp]))
    foreign(sar_search["pre"][0], dict(sar_search["pre"][0], id=S1_08[:-4] + "_twin_rtc"))
    check("two frames of one pass that both cover it: no guess", s1([amp]) == [], s1([amp]))
    os.remove(amp20)
    write(os.path.join(sar, "search.json"), dict(sar_search, event_id=ev))
    trusted = M.collect(proj, ev, viewer=fig, layers=[lr, amp])
    check("a shared search.json that names this event gives the scene id, once; the "
          "scene it does not list is no row",
          sar_rows(trusted, "sar_sentinel1") == [("before", "2099-01-08", S1_08)],
          sar_rows(trusted, "sar_sentinel1"))
    check("every SAR row carries the Detection's event id",
          all(r["event_id"] == ev for r in trusted.get("sar_sentinel1", [])))
    check("a dNDSI layer from the shared folder uses both its scenes",
          ids(M.collect(proj, ev, layers=[dndsi]), "sentinel2") == [S2_A, S2_B])
    check("...and a single-side layer only its own",
          ids(M.collect(proj, ev, layers=[hl_post]), "sentinel2") == [S2_B])

    # the project's own sar/: every change map's scenes, no layer needed
    own_sar = os.path.join(proj, "sar")
    write(os.path.join(own_sar, "change", "S1_change_log-ratio_2099-01-08_to_2099-01-20"
                                          "_t160_VV_7x7_20m_lee5_rn_a8.tif"), "x")
    check("the project's own change maps, with no search to name their scenes: no rows",
          not any(k.startswith("sar_") for k in M.collect(proj, ev)))
    write(os.path.join(own_sar, "search.json"),
          dict(sar_search, event_id=ev, pre=[sar_search["pre"][0]], post=[s1_20]))
    check("the project's own change maps are listed without being named",
          sar_rows(M.collect(proj, ev), "sar_sentinel1")
          == [("before", "2099-01-08", S1_08), ("after", "2099-01-20", S1_20)],
          sar_rows(M.collect(proj, ev), "sar_sentinel1"))

# ---------------------------------------------------------------- the page
evil = M._row("sentinel2", NA, scene_id="</script><b>x")
evil.pop("_section")
scene_cfg = M.payload({"sentinel2": [evil]}, "AK2099-0101")
base = {"title": "t", "ncols": 2, "nrows": 2, "width_m": 1, "height_m": 1,
        "zmin": 0, "zmax": 1, "exaggeration": 1, "elev_b64": "",
        "before_uri": "", "after_uri": "", "event_id": "AK2099-0101",
        "scene_csv": scene_cfg}
html = W.build_viewer_html(base)
check("the page has the CSV button", 'id="csvBtn"' in html)
m = re.search(r'<script id="cfg" type="application/json">(.*?)</script>', html, re.S)
cfg = json.loads(m.group(1)) if m else {}
check("a '</script>' inside a scene id cannot end the payload early, and round-trips",
      (cfg.get("scene_csv") or {}).get("csv") == scene_cfg["csv"])
check("the event id rides along for imagery_details.txt", cfg.get("event_id") == "AK2099-0101")
check("the CSV button saves the one CSV, not a ZIP",
      '"\\ufeff" + S.csv' in html and "zipStore(S.files" not in html)
check("both figure ZIPs get imagery_details.txt from the Details rows",
      'name:"imagery_details.txt"' in html and "function detailsText()" in html
      and "figureDetailRows({})" in html)
check("imagery_details.txt ends with how each source was searched",
      "How each source was searched:" in html and "CFG.scene_csv.searches" in html)

node = shutil.which("node")
if node:
    js = html.split('<script>\n', 1)[1].rsplit("</script>", 1)[0]
    with tempfile.TemporaryDirectory() as d:
        p = write(os.path.join(d, "viewer.js"), js)
        r = subprocess.run([node, "--check", p], capture_output=True, text=True)
    check("the viewer script still parses", r.returncode == 0, r.stderr[-400:])

print(("FAILED: " + ", ".join(fails)) if fails else "all scene_manifest checks passed")
sys.exit(1 if fails else 0)
