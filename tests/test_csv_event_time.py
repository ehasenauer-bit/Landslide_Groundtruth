#!/usr/bin/env python3
"""The metadata CSV dates before/after itself, against the event time it is named
for -- not the side each tab gave a scene when it searched.

Valdez (2026-12-07): every search (Sentinel-2, Planet, SAR, Maxar) ran for an
event at 10:13 UTC; the Detection box later said 23:13:43, and the CSV, named
20260809_2313, kept the sides the old time gave. No Valdez scene sat between the
two times, so nothing was on the wrong side there -- but a strip taken in those
13 hours would have been, and nothing said the searches were for another time.

These checks pin:
  * a scene acquired between the old and the new event time moves to the side
    its acquisition gives, and the note names it;
  * a scene whose time cannot settle it keeps its tab's side: a date alone on
    the event day, a time inside the minute an Event ID names (no Detection);
  * one scene listed twice (a copy with no time) stays one row, on one side;
  * every saved search of a listed source made for another event time is
    reported once, with how far off; a source with no rows, or a search within
    the minute, is not;
  * no event time at all (an old-style Event ID): sides untouched, no notes.

Synthetic fixtures only (the repo is public).
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from landslide_groundtruth import scene_manifest as M                # noqa: E402
from landslide_groundtruth import provenance as P                    # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


def write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    return path


def sides(sections, key):
    return {r["scene_id"]: r["side"] for r in sections.get(key, [])}


OLD = "2099-03-01T10:13:00"          # what every search was made for
NEW = "2099-03-01T23:13:43"          # the Detection box's origin now
EV = "20990301_2313"                 # the Event ID it names

# ---------------------------------------------------------------- the rule itself
lo, hi = M._origin(NEW, EV)
check("the Detection's origin dates to the second", lo == hi and lo.second == 43)
lo_m, hi_m = M._origin(None, EV)
check("no Detection: the Event ID's minute, a minute wide",
      (hi_m - lo_m).total_seconds() == 60 and lo_m.minute == 13 and lo_m.second == 0)
check("an old-style Event ID names no time", M._origin(None, "AK2099-0301") == (None, None))
check("a run's own event_YYMMDD_HHMM still names its minute",
      M._origin(None, "event_990301_2313")[0] == lo_m)
check("a naive datetime is UTC (the Detection keeps its origin naive)",
      M._origin(lo.replace(tzinfo=None), EV)[0] == lo)
check("acquired a second before the origin is before",
      M._side_at("2099-03-01T23:13:42Z", lo, hi) == "before")
check("acquired at the origin is after (post starts at the event)",
      M._side_at("2099-03-01T23:13:43Z", lo, hi) == "after")
check("inside the Event ID's minute it cannot be told",
      M._side_at("2099-03-01T23:13:30Z", lo_m, hi_m) == "")
check("a date alone on the event day cannot be told; the day before can",
      M._side_at("2099-03-01", lo, hi) == "" and M._side_at("2099-02-28", lo, hi) == "before"
      and M._side_at("2099-03-02", lo, hi) == "after")
check("no time, no side", M._side_at(M.NA, lo, hi) == "" and M._side_at("", lo, hi) == "")

# ---------------------------------------------------------------- a project
LAT, LON, R = 60.0, -140.0, 10.0
params = {"radius_km": R, "pre_days": 30, "post_days": 30, "max_cloud": 50.0}
half = {"type": "Polygon", "coordinates": [[[-141, 59], [-139, 59], [-139, 61], [-141, 61],
                                            [-141, 59]]]}


def feature(fid, acq, cat):
    return {"type": "Feature", "id": fid, "geometry": half, "properties": {
        "featureId": fid, "legacyIdentifier": cat, "acquisitionDate": acq,
        "source": "WV03", "productName": "DAILY_TAKE"}}


with tempfile.TemporaryDirectory() as proj:
    run = "event_990301_1013"         # the tabs' own id for the OLD time
    # Maxar: three strips, sides given against 10:13 when they were streamed
    write(os.path.join(proj, "gegd", run, "search.json"), {
        "format": "landslide-gegd-search", "version": 1, "searched_utc": "2099-03-05T00:00:00Z",
        "event_id": run, "lat": LAT, "lon": LON, "radius_km": R,
        "origin_utc": OLD + ".000000Z", "t0": "2098-03-01T10:13:00Z", "t1": "2099-05-30T10:13:00Z",
        "features": [feature("between", "2099-03-01T15:00:00.000Z", "10400100BETWEEN0"),
                     feature("early", "2099-02-01T21:00:00.000Z", "10400100EARLY000"),
                     feature("late", "2099-03-04T21:00:00.000Z", "10400100LATE0000")]})
    streams = [{"fid": "between", "side": "post", "in_figure": True},     # wrong now
               {"fid": "early", "side": "pre", "in_figure": False},
               {"fid": "late", "side": "post", "in_figure": True}]
    # Sentinel-2: a Run whose post scene is known only by its date, on the event day
    S2_PRE = "S2A_MSIL2A_20990220T213529_R086_T05VPG_20990220T233244"
    S2_DAY = "S2B_MSIL2A_20990301T213531_R086_T05VPG_20990302T003818"
    pkg = os.path.join(proj, "qgis_packages")
    write(os.path.join(pkg, f"{run}_metadata.json"), {
        "event_id": run, "sensor": "s2", "datetime_utc": "2099-03-01 10:13:00",
        "pre_scenes": [S2_PRE], "post_scenes": [S2_DAY],
        "pre_dates": ["2099-02-20"], "post_dates": ["2099-03-01"], "layers": []})
    write(os.path.join(proj, "search.json"), {
        "lat": LAT, "lon": LON, "params": params, "event_id": run, "datetime_utc": OLD,
        "pre": [{"id": S2_PRE, "date": "2099-02-20T21:35:29", "source": "Sentinel-2"}],
        "post": []})
    # Planet searched too, but nothing of it is in the project: never named
    write(os.path.join(proj, "planet", "search.json"), {
        "lat": LAT, "lon": LON, "params": params, "datetime_utc": OLD, "pre": [], "post": []})

    notes = []
    secs = M.collect(proj, EV, maxar=streams, origin=NEW, notes=notes)
    mx = sides(secs, "maxar")
    check("a strip taken between the old and the new event time moves to before",
          mx.get("10400100BETWEEN0") == "before", mx)
    check("strips well clear of both times keep their side",
          mx.get("10400100EARLY000") == "before" and mx.get("10400100LATE0000") == "after", mx)
    s2 = sides(secs, "sentinel2")
    check("a date alone on the event day keeps the Run's side",
          s2.get(S2_DAY) == "after" and s2.get(S2_PRE) == "before", s2)
    check("rows still sort before -> after after a move",
          [r["side"] for r in secs["maxar"]] == ["before", "before", "after"],
          [r["side"] for r in secs["maxar"]])

    moved = [n for n in notes if "moved" in n]
    check("one note names the moved strip, its time and both sides",
          len(moved) == 1 and "10400100BETWEEN0" in moved[0]
          and "2099-03-01T15:00:00Z" in moved[0] and "is before, not after" in moved[0]
          and "Maxar / WorldView" in moved[0] and "EARLY" not in moved[0], moved)
    stale = [n for n in notes if "search" in n and "moved" not in n]
    check("one note for the other event time, naming each listed source once",
          len(stale) == 1 and "Sentinel-2 / Landsat and Maxar searches were" in stale[0]
          and stale[0].count("Sentinel-2 / Landsat") == 1, stale)
    check("it says when, how far off, and against what",
          stale and "2099-03-01 10:13 UTC" in stale[0] and "13 h before" in stale[0]
          and "2099-03-01 23:13:43 UTC" in stale[0], stale)
    check("a searched source with nothing in the CSV is not named",
          stale and "PlanetScope" not in stale[0], stale)

    # no Detection: the Event ID's minute; a strip inside it keeps its side
    write(os.path.join(proj, "gegd", run, "search.json"), dict(json.load(open(
        os.path.join(proj, "gegd", run, "search.json"))), features=[
        feature("inside", "2099-03-01T23:13:30.000Z", "10400100INSIDE00"),
        feature("before_min", "2099-03-01T23:12:59.000Z", "10400100BEFOREM0")]))
    notes = []
    secs = M.collect(proj, EV, maxar=[{"fid": "inside", "side": "pre"},
                                      {"fid": "before_min", "side": "post"}], notes=notes)
    mx = sides(secs, "maxar")
    check("no Detection: inside the Event ID's minute keeps its side, before it moves",
          mx.get("10400100INSIDE00") == "before" and mx.get("10400100BEFOREM0") == "before", mx)
    check("no Detection: the note gives the event time to the minute",
          any("2099-03-01 23:13 UTC" in n and "23:13:" not in n for n in notes), notes)

    # one scene listed twice -- a layer's record with no time, and the search's
    # timed copy -- is one row, on the side the time gives
    notes = []
    rec = {"layer:x": [P.scene("10400100BETWEEN0", side="post", archive=P.ARCHIVE_GEGD,
                               dataset="Maxar:FinishedFeature")]}
    write(os.path.join(proj, "gegd", run, "search.json"), dict(json.load(open(
        os.path.join(proj, "gegd", run, "search.json"))), features=[
        feature("between", "2099-03-01T15:00:00.000Z", "10400100BETWEEN0")]))
    secs = M.collect(proj, EV, maxar=[{"fid": "between", "side": "post"}], records=rec,
                     origin=NEW, notes=notes)
    rows = [r for r in secs.get("maxar", []) if r["scene_id"] == "10400100BETWEEN0"]
    check("a scene with an untimed copy is one row, on its time's side",
          len(rows) == 1 and rows[0]["side"] == "before"
          and rows[0]["acquired_utc"] == "2099-03-01T15:00:00Z", rows)
    check("and it is reported once", sum(n.count("10400100BETWEEN0") for n in notes) == 1, notes)

    # every search agrees with the Detection, to the minute: no note at all
    for p, field in ((os.path.join(proj, "search.json"), "datetime_utc"),
                     (os.path.join(pkg, f"{run}_metadata.json"), "datetime_utc"),
                     (os.path.join(proj, "gegd", run, "search.json"), "origin_utc")):
        d = json.load(open(p))
        d[field] = "2099-03-01T23:13:00"
        write(p, d)
    notes = []
    M.collect(proj, EV, maxar=[{"fid": "between", "side": "before"}], origin=NEW, notes=notes)
    check("searches made for the same minute: no note", notes == [], notes)

    # an old-style Event ID and no Detection: nothing to date against
    notes = []
    secs = M.collect(proj, "AK2099-0301", maxar=[{"fid": "between", "side": "post"}],
                     notes=notes)
    check("no event time: the tab's side stands and nothing is said",
          sides(secs, "maxar").get("10400100BETWEEN0") == "after" and notes == [], notes)
    check("notes is optional",
          bool(M.collect(proj, EV, maxar=[{"fid": "between", "side": "post"}], origin=NEW)))

# ---------------------------------------------------------------- the 3D tab
src = open(os.path.join(ROOT, "qgis_plugin", "landslide_groundtruth", "viewer3d_tab.py"),
           encoding="utf-8").read()
check("the 3D tab passes the Detection's origin and collects the notes",
      "origin=origin, notes=time_notes" in src
      and 'getattr(det, "origin_utc", None)' in src)
check("the export warns with them", "self._warn(self._csv_time_note)" in src)

print(("FAILED: " + ", ".join(fails)) if fails else "all CSV event-time checks passed")
sys.exit(1 if fails else 0)
