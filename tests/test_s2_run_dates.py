"""A Sentinel-2 / Landsat Run composites the dates its rows showed, and says so
when it can't.

Checked live 2026-12-01 at Iliamna (2026-08-08 13:00): all 24 search rows' Date
(UTC) matched the scene ID's sensing time and the date a Run names its files with,
and a hand-picked 2 pre + 1 post Run wrote pre_2026-07-10_to_2026-07-20 /
post_2026-08-09, the rows ticked. Two gaps that check turned up are pinned here:

  1. a ticked ID the catalogue doesn't return was dropped WITHOUT A WORD whenever
     another scene on its side resolved, so the files named fewer dates than were
     ticked; now the result's `dropped` names it (and the corrupt scenes a Run
     drops), and process_one hands it to the plugin;
  2. the per-scene BOA offset was listed in `items` order but applied in the
     stack's date order. Hand-picked rows come nearest-first (newest-first before
     the event), so across the 2022-01-25 baseline change one date's offset landed
     on another date's pixels.

Synthetic stacks only (stackstac.stack is swapped for a fake): no network, no
real pixels. Needs the venv's xarray/stackstac, so re-execs there from QGIS's
Python.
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
        print("SKIP: no venv with stackstac; Run-dates check not run")
        sys.exit(0)
    env = dict(os.environ, _RELAUNCHED="1")
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    sys.exit(subprocess.call([venv, os.path.abspath(__file__)], env=env))

import datetime as dt
import warnings
from types import SimpleNamespace

import numpy as np
import xarray as xr
from affine import Affine

warnings.simplefilter("ignore")
sys.path.insert(0, ROOT)
import imagery as im

fails = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


N = 8
LAT, LON, R = 60.03, -153.06, 3.0


def scene(iid, when, baseline):
    return SimpleNamespace(id=iid, datetime=when,
                           properties={"s2:processing_baseline": baseline},
                           assets={}, geometry=None, bbox=None)


PIXELS = {}


def fake_stack(items, assets, epsg=None, resolution=None, bounds_latlon=None,
               chunksize=None, rescale=False, fill_value=np.nan, gdal_env=None):
    """stackstac.stack's one habit that matters here: the time axis is sorted by
    DATE, whatever order the items came in, and carries an `id` coord."""
    items = sorted(items, key=lambda i: i.datetime)
    cube = np.empty((len(items), len(assets), N, N))
    for t, it in enumerate(items):
        for b, a in enumerate(assets):
            cube[t, b] = 4 if a == "SCL" else PIXELS[it.id]   # SCL 4 = measured
    x0, y0 = 500000.0, 6650000.0
    return xr.DataArray(
        cube, dims=("time", "band", "y", "x"),
        coords=dict(time=[np.datetime64(i.datetime) for i in items],
                    id=("time", [i.id for i in items]), band=list(assets),
                    y=y0 - 10.0 * np.arange(N), x=x0 + 10.0 * np.arange(N)),
        attrs=dict(transform=Affine(10.0, 0.0, x0, 0.0, -10.0, y0))).chunk()


im.stackstac.stack = fake_stack

print("=== 1. the BOA offset follows each scene, not the ticked order ===")
# Three scenes straddling the 04.00 baseline (2022-01-25). True reflectance is
# 0.35 / 0.30 / 0.32, so the median is 0.32; DN = refl*10000 (+1000 from 04.00).
OLD = scene("S2A_old_0110", dt.datetime(2022, 1, 10, 21, 35), "03.01")
MID = scene("S2B_mid_0201", dt.datetime(2022, 2, 1, 21, 35), "04.00")
NEW = scene("S2A_new_0215", dt.datetime(2022, 2, 15, 21, 35), "04.00")
PIXELS.update({OLD.id: np.full((N, N), 3500.0), MID.id: np.full((N, N), 4000.0),
               NEW.id: np.full((N, N), 4200.0)})
for order, label in (([OLD, MID, NEW], "date order"),
                     ([NEW, MID, OLD], "table order, newest first")):
    red = float(im._composite(order, LAT, LON, R, "s2").sel(band="red").mean())
    check(abs(red - 0.32) < 1e-6,
          f"{label}: median reflectance {red:.3f} (true 0.320; the bug gave 0.300)")

print("\n=== 2. a ticked scene the catalogue doesn't return is named, not lost ===")
PRE_A = scene("S2C_MSIL2A_20260720T213531_R086_T05VMG_20260721T004010",
              dt.datetime(2026, 7, 20, 21, 35, 31), "05.12")
PRE_B = scene("S2C_MSIL2A_20260710T213531_R086_T05VMG_20260711T003308",
              dt.datetime(2026, 7, 10, 21, 35, 31), "05.12")
POST = scene("S2C_MSIL2A_20260809T213531_R086_T05VMG_20260810T001857",
             dt.datetime(2026, 8, 9, 21, 35, 31), "05.12")
GONE = "S2C_MSIL2A_20260720T213531_R086_T05VMG_20260721T000000"   # never existed
for it in (PRE_A, PRE_B, POST):
    PIXELS[it.id] = np.full((N, N), 3000.0)
CATALOGUE = {i.id: i for i in (PRE_A, PRE_B, POST)}
im._ids_collection = lambda prefer, ids: "sentinel-2-l2a"
im.fetch_items_by_ids = lambda coll, ids: [CATALOGUE[i] for i in ids if i in CATALOGUE]
EVENT = dt.datetime(2026, 8, 8, 13, 0)

res = im.fetch_event(LAT, LON, R, EVENT, prefer="s2",
                     pre_ids=[PRE_A.id, PRE_B.id], post_ids=[POST.id])
check(res["pre_dates"] == ["2026-07-20", "2026-07-10"] and res["post_dates"] == ["2026-08-09"],
      f"every ticked scene found -> its dates name the files: {res['pre_dates']} / "
      f"{res['post_dates']}")
check(res["dropped"] == [], "... and nothing is reported dropped")

res = im.fetch_event(LAT, LON, R, EVENT, prefer="s2",
                     pre_ids=[GONE, PRE_B.id], post_ids=[POST.id])
check(res is not None and res["pre_dates"] == ["2026-07-10"],
      f"one of two pre IDs missing -> the Run still composites the other: {res['pre_dates']}")
check([(d["id"], d["side"]) for d in res["dropped"]] == [(GONE, "pre")],
      f"... and names the missing one: {res['dropped']}")
check("not found" in res["dropped"][0]["why"], f"... with why: {res['dropped'][0]['why']!r}")

print("\n=== 3. a corrupt scene a Run drops is reported the same way ===")
WRAP = scene("S2C_wrapped_0812", dt.datetime(2026, 8, 12, 21, 45), "05.12")
PIXELS[WRAP.id] = np.full((N, N), 3000.0) % 256       # bands cut to 8 bits (MPC 2026-10-28)
CATALOGUE[WRAP.id] = WRAP
res = im.fetch_event(LAT, LON, R, EVENT, prefer="s2",
                     pre_ids=[PRE_B.id], post_ids=[WRAP.id, POST.id])
check(res["post_dates"] == ["2026-08-09"], f"the corrupt scene left the post dates: "
      f"{res['post_dates']}")
check([(d["id"], d["side"]) for d in res["dropped"]] == [(WRAP.id, "post")]
      and "corrupt" in res["dropped"][0]["why"],
      f"... and is in `dropped`: {res['dropped']}")

print("\n=== 4. process_one hands `dropped` to the plugin ===")
import run_groundtruth as rg
import review_package as rp
rp.export_review_package = lambda *a, **k: []
rp.write_metadata = lambda *a, **k: "meta.json"
canned = dict(res)
im.fetch_event = lambda *a, **k: canned
from argparse import Namespace
out = rg.process_one(dict(event_id="20260808_1300", datetime_utc=EVENT, lat=LAT, lon=LON,
                          search_radius_km=R),
                     Namespace(out=os.path.join(ROOT, "out", "_unused"), prefer="s2",
                               pre_days=30, post_days=30, radius_scale=1.0,
                               auto_window=False, cloud_weight=0.5, max_cloud=None,
                               coverage="point", quality="any", scenes=None,
                               pre_scene_ids=None, post_scene_ids=None))
check(out.get("dropped") == canned["dropped"], f"result.json carries it: {out.get('dropped')}")

print(f"\n{'ALL PASS' if not fails else f'{len(fails)} FAILED'}")
sys.exit(1 if fails else 0)
