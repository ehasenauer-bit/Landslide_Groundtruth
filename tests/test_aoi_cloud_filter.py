"""The search's cloud filter judges a scene by its cloud over the AOI, not the tile.

On 2026-11-16 Ethan saw a clear Sentinel-2 image of Iliamna (2026-11-15) in
Copernicus Browser that the plugin never listed. Planetary Computer had it, but
its tile eo:cloud_cover was 96.6 % with ~0 % snow: at low winter sun Sen2Cor
files clear snow as cloud, and the 50 % "Hide scenes cloudier than" cap was a STAC
predicate on that number, so the scene was dropped before OmniCloudMask (24-37 %
over the AOI) ever saw it. Every tile there from 10-28 to 11-15 read 88-99 %.

Pinned here offline (the STAC search and the cloud read are stubbed):
  1. a scene the tile calls overcast but the AOI calls clear is listed;
  2. one the AOI calls cloudy is hidden, and counted in the notes;
  3. the search reads further back, nearest-first, until the side's list is full,
     and stops after AOI_FILL_ROUNDS batches, saying how many went unchecked;
  4. with the filter off, the nearest scenes are listed in one batch, clouds and all;
  5. a scene with no AOI measurement falls back to the tile number; one with
     neither is kept.

Added 2026-12-01 (the 2026-11-20 audit of what the tab withholds):
  6. the per-side cap counts passes (dates), not tile granules, and lists every
     granule of a listed pass; a side that fills SAYS how much it left out;
  7. --show-cloudy (the unticked filter) lists everything the filtered search
     lists plus the cloudier scenes on the nearest dates, from the same reads;
  8. the after side's note says "later", not "older";
  9. _group_passes: one satellite's tiles/rows minutes apart are one pass, two
     satellites are two, nothing is dropped.

Needs the imagery stack (stackstac), which lives in the project venv, not in
QGIS's Python — so re-exec there if we were started under the wrong one.
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    import stackstac  # noqa: F401
except ModuleNotFoundError:                       # started under QGIS's Python
    venv = os.path.join(ROOT, "venv", "bin", "python")
    if not os.path.exists(venv) or os.environ.get("_RELAUNCHED"):
        print("SKIP: no venv with stackstac; AOI cloud filter check not run")
        sys.exit(0)
    env = dict(os.environ, _RELAUNCHED="1")
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    sys.exit(subprocess.call([venv, os.path.abspath(__file__)], env=env))

import datetime as dt
import warnings
from types import SimpleNamespace

warnings.simplefilter("ignore")
sys.path.insert(0, ROOT)
import imagery as im

fails = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


EVENT = dt.datetime(2026, 11, 13, 14, 33)
LAT, LON, R = 60.030282, -153.094067, 15.0


def scene(iid, when, tile_cloud):
    props = {} if tile_cloud is None else {"eo:cloud_cover": tile_cloud}
    return SimpleNamespace(id=iid, datetime=when, properties=props, assets={},
                           geometry=None, bbox=None)


# synthetic scenes: id -> (tile eo:cloud_cover, AOI cloud or None)
POST = [scene("post_1115", dt.datetime(2026, 11, 15, 21, 47), 96.6)]
PRE = [scene(f"pre_{d:02d}", EVENT - dt.timedelta(days=d), 90.0) for d in range(1, 61)]
AOI = {"post_1115": 24.4}
for i, s in enumerate(PRE):
    AOI[s.id] = 100.0 if i < 40 else (10.0 if i % 2 else 95.0)   # 40 cloudy, then mixed

reads = []                                       # one entry per _aoi_cloud_fractions call


def fake_fractions(items, lat, lon, radius_km, sensor, method="ocm"):
    reads.append([i.id for i in items])
    return {i.id: (AOI.get(i.id), 0.0, "ocm", None) for i in items}, None


def fake_search(lat, lon, r, start, end, coll, event_time, max_cloud=60, limit=6,
                cloud_weight=0.5):
    check(max_cloud is None, f"STAC search carries no tile-cloud predicate ({max_cloud})")
    pool = POST if start >= EVENT else PRE     # the post window starts AT the event
    return pool[:limit]


im._aoi_cloud_fractions = fake_fractions
im.search_scenes = fake_search

print("=== 1-3. filter on at 50 %, a cloudy month before the event ===")
res = im.search_event(LAT, LON, R, EVENT, pre_days=60, post_days=90, sensor="s2",
                      max_cloud_pct=50)
post_ids = [c["id"] for c in res["post"]]
check(post_ids == ["post_1115"],
      f"the 11-15 scene (tile 96.6 %, AOI 24.4 %) is listed: {post_ids}")
pre_ids = [c["id"] for c in res["pre"]]
lim = im._preview_limit_for(60)
check(all(AOI[i] <= 50 for i in pre_ids), "every listed pre scene is clear over the AOI")
check(pre_ids == sorted(pre_ids, key=lambda i: int(i.split("_")[1])),
      "pre scenes stay nearest-first")
# 12 per batch: 1-36 all cloudy, then 37-48 gives 4 clear (41, 43, 45, 47)
check(pre_ids == ["pre_42", "pre_44", "pre_46", "pre_48"],
      f"the pre list holds what the rounds found: {pre_ids}")
check(len(reads) <= im.AOI_FILL_ROUNDS,
      f"{len(reads)} read batches, at most AOI_FILL_ROUNDS={im.AOI_FILL_ROUNDS}")
read_ids = [i for b in reads for i in b]
check(len(read_ids) == len(set(read_ids)), "no scene is read twice")
check(reads[0] == [s.id for s in PRE[:lim]] + ["post_1115"],
      "the first batch is the nearest scenes, both sides together")
notes = " | ".join(res["notes"])
hidden_pre = sum(1 for i in read_ids if i.startswith("pre_") and AOI[i] > 50)
check(f"Sentinel-2 before: 4 scene(s) on 4 date(s) listed. Not listed: {hidden_pre} "
      f"cloudier than 50% over the AOI" in notes,
      f"hidden count noted, with the right count ({hidden_pre}): {notes[:120]}")
unchecked = len(PRE) - sum(1 for i in read_ids if i.startswith("pre_"))
check(unchecked == 12 and f"{unchecked} on {unchecked} earlier date(s), never checked"
      in notes, f"a short list says how many were left unchecked ({unchecked})")
check("Sentinel-2 after" not in notes, "the post side lists all it has: no line for it")
w = {r["side"]: r for r in res["withheld"]}
check(w["pre"]["hidden"] == hidden_pre and w["pre"]["unlisted"] == unchecked
      and w["pre"]["why"] == "rounds" and w["pre"]["cap"] == 50,
      f"the same counts reach 'withheld' for the message bar: {w['pre']}")
check(w["post"]["hidden"] == 0 and w["post"]["unlisted"] == 0 and w["post"]["why"] is None,
      "post: nothing withheld")
check(res["pre"][0]["aoi_cloud_pct"] is not None, "listed rows carry their AOI cloud")

print("\n=== 4. filter off ===")
reads.clear()
res = im.search_event(LAT, LON, R, EVENT, pre_days=60, post_days=90, sensor="s2",
                      max_cloud_pct=100)
check(len(reads) == 1, f"one read batch ({len(reads)})")
check([c["id"] for c in res["pre"]] == [s.id for s in PRE[:lim]],
      "the nearest scenes, clouds and all")
notes = " | ".join(res["notes"])
check("cloudier" not in notes, f"nothing hidden ({notes[:80]})")
check(f"{len(PRE) - lim} on {len(PRE) - lim} earlier date(s) — the list stops at the "
      f"{lim} dates nearest the event" in notes,
      f"but the rest of the window is accounted for, not dropped silently: {notes[:150]}")

print("\n=== 5. no AOI measurement ===")
NOAOI = [scene("tile_clear", EVENT - dt.timedelta(days=1), 10.0),
         scene("tile_cloudy", EVENT - dt.timedelta(days=2), 90.0),
         scene("no_metadata", EVENT - dt.timedelta(days=3), None)]
kept, frac, _n, rep = im._keep_by_aoi_cloud(
    {"pre": (NOAOI, 12)}, 50, LAT, LON, R, "s2")
ids = [i.id for i in kept["pre"]]
check(ids == ["tile_clear", "no_metadata"],
      f"tile number used where the AOI wasn't measured; unjudgeable kept: {ids}")
check(rep["pre"]["hidden"] == 1, "the tile-overcast one is hidden")


# --- passes: several granules (tiles) per overpass, as Sentinel-2 really is -------
def granules(tag, when, clouds, platform="Sentinel-2B"):
    """One pass: a granule per AOI-cloud value, all at the datatake's datetime."""
    out = []
    for k, c in enumerate(clouds):
        s = SimpleNamespace(id=f"{tag}_t{k}", datetime=when, assets={}, geometry=None,
                            bbox=None, properties={"platform": platform,
                                                   "eo:cloud_cover": 50.0})
        AOI[s.id] = c
        out.append(s)
    return out


print("\n=== 6. the cap counts dates, not tiles ===")
# 20 passes before the event, 3 tiles each (Willow: 06VVP, 06VUP, 05VPJ); the 3rd
# nearest pass has one cloudy tile; all others clear
P6 = []
for d in range(1, 21):
    P6 += granules(f"p6_{d:02d}", EVENT - dt.timedelta(days=d, hours=-7),
                   [10.0, 80.0, 5.0] if d == 3 else [1.0, 2.0, 3.0])
reads.clear()
kept, frac, _n, rep = im._keep_by_aoi_cloud({"pre": (P6, 12)}, 50, LAT, LON, R, "s2")
dates = sorted({i.id.split("_t")[0] for i in kept["pre"]})
check(len(dates) == 12, f"12 dates listed, not 12 tiles ({len(dates)} dates, "
      f"{len(kept['pre'])} tiles)")
check(len(kept["pre"]) == 35, f"every tile of each listed date but the cloudy one "
      f"({len(kept['pre'])} = 12 x 3 - 1)")
check(dates == [f"p6_{d:02d}" for d in range(1, 13)], "the 12 nearest dates")
check(rep["pre"]["hidden"] == 1 and rep["pre"]["listed_passes"] == 12,
      "a pass with one cloudy tile still counts; that tile is the one hidden")
check(rep["pre"]["unlisted"] == 24 and rep["pre"]["unlisted_passes"] == 8
      and rep["pre"]["why"] == "cap",
      f"the side filled, and says so: 24 tiles on 8 dates ({rep['pre']})")
check(len(reads) == 1 and len(reads[0]) == 36, f"one batch of 12 passes read "
      f"({[len(r) for r in reads]})")
note = " | ".join(im._withheld_notes("Sentinel-2", rep, 50, False))
check("24 on 8 earlier date(s) — the list stops once 12 dates have a scene under 50%"
      in note, f"the note names the cap: {note}")

print("\n=== 7. unticked = the filtered list plus the cloudy scenes nearest the event ===")
# Willow after the event, 2026-11-20: the nearest passes cloudy, a clear one further
# out (11-14 at 0.0%) that the old unticked list dropped
P7 = []
for d in range(1, 26):
    clouds = [0.0, 0.0] if d in (3, 5, 10, 14) else [99.0, 100.0]
    P7 += granules(f"p7_{d:02d}", EVENT + dt.timedelta(days=d, hours=7), clouds)
reads.clear()
on, _f, _n, rep_on = im._keep_by_aoi_cloud({"post": (P7, 4)}, 50, LAT, LON, R, "s2")
reads_on = [list(r) for r in reads]
reads.clear()
off, _f, _n, rep_off = im._keep_by_aoi_cloud({"post": (P7, 4)}, 50, LAT, LON, R, "s2",
                                             show_cloudy=True)
on_ids = [i.id for i in on["post"]]
off_ids = [i.id for i in off["post"]]
check(set(on_ids) == {f"p7_{d:02d}_t{k}" for d in (3, 5, 10, 14) for k in (0, 1)},
      f"filter on: the 4 clear dates, the farthest 14 days out ({sorted(on_ids)[-1]})")
check(set(on_ids) <= set(off_ids), "unticking drops NOTHING the filter lists")
near = {f"p7_{d:02d}_t{k}" for d in range(1, 5) for k in (0, 1)}
check(near <= set(off_ids), "and adds every tile of the 4 nearest dates, clouds and all")
check(set(off_ids) == set(on_ids) | near, "nothing else")
check([i.id for i in off["post"]] == sorted(off_ids, key=lambda i: int(i[3:5])),
      "still nearest-first")
check(reads == reads_on, "from exactly the same reads")
check(rep_off["post"]["hidden"] == rep_on["post"]["hidden"] - 6,
      f"the 6 cloudy tiles on the 4 nearest dates move from hidden to listed "
      f"({rep_on['post']['hidden']} -> {rep_off['post']['hidden']})")
check(rep_on["post"]["why"] == "cap" and rep_on["post"]["unlisted_passes"] == 11,
      f"filled at day 14; days 15-25 accounted for ({rep_on['post']})")

print("\n=== 8. the after side says 'later' ===")
note = " | ".join(im._withheld_notes("Sentinel-2", rep_on, 50, False))
check("Sentinel-2 after:" in note and "later date(s)" in note and "older" not in note
      and "earlier" not in note, f"post note: {note}")
note = " | ".join(im._withheld_notes("Sentinel-2", rep_off, 50, True))
check("(beyond the 4 dates nearest the event)" in note,
      f"unticked: the hidden ones are the far ones, and it says so: {note}")

print("\n=== 9. _group_passes ===")
t = dt.datetime(2026, 9, 6, 21, 45)
L = [SimpleNamespace(id=i, datetime=t + dt.timedelta(seconds=s), properties={"platform": p})
     for i, s, p in (("ls_r18", 0, "landsat-9"), ("s2c_a", 600, "Sentinel-2C"),
                     ("ls_r17", -24, "landsat-9"), ("s2b_a", 0, "Sentinel-2B"),
                     ("s2b_split", 0, "Sentinel-2B"), ("ls_next", 86400 * 8, "landsat-9"))]
g = im._group_passes(L)
check([[i.id for i in p] for p in g]
      == [["ls_r18", "ls_r17"], ["s2c_a"], ["s2b_a", "s2b_split"], ["ls_next"]],
      f"rows 24 s apart = one pass; two satellites = two; a split granule stays; "
      f"input order kept: {[[i.id for i in p] for p in g]}")
check(sum(len(p) for p in g) == len(L), "nothing dropped")

print(f"\n{'ALL PASS' if not fails else f'{len(fails)} FAILED'}")
sys.exit(1 if fails else 0)
