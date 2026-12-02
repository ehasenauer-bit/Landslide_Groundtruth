"""Fetch pre/post satellite imagery around a landslide event via STAC.

Data sources (all free, no full-scene downloads — COGs streamed by window):
  - Sentinel-2 L2A   (2015-07 onward; ~10 m)   Microsoft Planetary Computer
  - Landsat C2 L2    (Landsat 8: 2013-03 on, 9: 2021-11 on; ~30 m)  Planetary Computer

Strategy per event:
  pre  window: [t - pre_days, t - 1 day]
  post window: [t + 1 day, t + post_days]
  Rank scenes in each window by a blend of temporal distance to the event and
  cloud cover (gap_days + cloud_weight * cloud_pct) so the composite stays close
  to the event date, take the best N, median-composite them AS ACQUIRED,
  compute NDVI, then dNDVI = post - pre.

  No cloud removal: pixels are never dropped for cloud, shadow or cirrus (only
  scene fill/nodata is), so a downloaded layer shows the scene the way it was
  acquired — clouds included — instead of holes where a mask fired. See
  `_composite`.

Alaska caveats handled here:
  - Winter/shoulder-season events: snow makes dNDVI useless. Widen post_days
    to reach the next snow-reduced period after the event, or use SAR.
  - Pre-2015 events fall back to Landsat automatically.
"""
from __future__ import annotations
import datetime as dt
import threading
import time
import warnings
import dask
import numpy as np
import xarray as xr
import pystac_client
from pystac_client.exceptions import APIError
from pystac_client.stac_api_io import StacApiIO
from urllib3.util.retry import Retry
import planetary_computer as pc
import rasterio
import stackstac
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
import rioxarray  # noqa: F401  (registers .rio accessor)
from pyproj import CRS

PC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"

# The Planetary Computer STAC API intermittently returns a server-side timeout
# ("The request exceeded the maximum allowed time"). urllib3's default retry
# does not cover POST search requests or these status codes, so be explicit:
# retry the transient 5xx/429/408 responses on every method (incl. POST) with
# exponential backoff, and cap how long a single request may hang.
_RETRY = Retry(
    total=5,
    backoff_factor=2,                       # 0, 2, 4, 8, 16 s between tries
    status_forcelist=[408, 429, 500, 502, 503, 504],
    allowed_methods=None,                   # retry all methods, including POST
    respect_retry_after_header=True,
)
_TIMEOUT = (15, 120)                         # (connect, read) seconds


_local = threading.local()


def _client():
    """Open (once per thread) and reuse the Planetary Computer STAC client.

    Opening a client fetches the catalog landing page + conformance over HTTP, so
    a fresh client per search added a redundant round-trip on every call: 2 per
    STAC run (pre+post), and up to 4 more when `_ids_collection` probes
    collections for hand-picked scene IDs. The client is reused for the life of
    the (short-lived) process. The cache is thread-local so the parallel dry-run
    preview, which searches Sentinel-2 and Landsat on separate threads, never
    shares one client's `requests` session across threads."""
    c = getattr(_local, "client", None)
    if c is None:
        stac_io = StacApiIO(timeout=_TIMEOUT, max_retries=_RETRY)
        c = pystac_client.Client.open(PC_URL, modifier=pc.sign_inplace,
                                      stac_io=stac_io, timeout=_TIMEOUT)
        _local.client = c
    return c


def _search_items(cat, *, attempts=3, **search_kwargs):
    """Run a STAC search and fully materialize its items, retrying the whole
    paged fetch on transient APIErrors that slip past the HTTP-level retry."""
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return list(cat.search(**search_kwargs).items())
        except APIError as e:
            last_exc = e
            if attempt < attempts:
                wait = 2 ** attempt
                print(f"    [stac] search timed out ({type(e).__name__}); "
                      f"retry {attempt}/{attempts - 1} in {wait}s")
                time.sleep(wait)
    raise last_exc

S2_BANDS = ["B04", "B08", "B03", "B02", "B11", "B12", "SCL"]   # red, nir, green, blue, swir1, swir2, scene class
LS_BANDS = ["red", "nir08", "green", "blue", "swir16", "swir22", "qa_pixel"]

# Scene-classification values that mean "there is no measurement here": 0 nodata,
# 1 saturated/defective. Those are the ONLY classes dropped — the cloud classes
# (3 shadow, 8/9 cloud medium/high, 10 cirrus) and 11 snow/ice are deliberately
# kept, so a run downloads the scene as acquired rather than a cloud-masked one.
S2_NODATA_SCL = [0, 1]

# Scene-classification values that count as cloud contamination when measuring
# cloud OVER THE AOI (see _aoi_cloud_fractions): 3 cloud shadow, 8/9 cloud
# medium/high, 10 thin cirrus. Snow/ice (11) is deliberately NOT counted — over
# glaciated Alaska terrain it is the ground, not weather, and would swamp the
# number. This is the per-pixel counterpart to the whole-tile eo:cloud_cover.
S2_CLOUD_SCL = [3, 8, 9, 10]
# Landsat C2 QA_PIXEL cloud-contamination bits: 1 dilated cloud, 2 cirrus,
# 3 cloud, 4 cloud shadow. Bit 0 (fill) and bit 5 (snow) are not counted; fill
# marks the non-measured pixels instead (the AOI-cloud denominator).
LS_CLOUD_BITS = 0b11110
# Snow/ice classes, measured ALONGSIDE cloud (not as cloud) so the plugin can
# warn when the AOI is snow-dominated: over bright glaciers Sen2Cor/Fmask
# routinely misclassify cloud tops AS snow, and since snow is excluded from the
# cloud count above, a cloud-choked scene can then report a falsely-clear
# AOI-cloud %. The snow fraction lets the caller flag the cloud number as only a
# lower bound there — see _aoi_cloud_fractions.
S2_SNOW_SCL = [11]           # SCL 11 = snow / ice
LS_SNOW_BIT = 0b100000       # QA_PIXEL bit 5 = snow / ice

# A reflectance band whose every pixel over the AOI is <= WRAPPED_DN_MAX has lost its
# high byte. Planetary Computer served the whole 2026-10-28 S2C R086 datatake that way —
# every band was the true DN mod 256 (checked pixel-for-pixel against AWS Earth Search's
# copy) — so the -1000 BOA offset drove every pixel negative and the HDR came out black,
# while its AOI cloud % (OmniCloudMask on noise) read 0% and won the ★. The test only
# runs where reflectance 0 sits far above the threshold (S2 baseline >= 04.00 at DN
# 1000, Landsat C2 at DN 7273), so a scene trips it only if EVERY pixel in the box would
# be a reflectance below about -0.05 — never a dark lake. Pre-04.00 S2 (zero at DN 0)
# is not checked: there a dark-water box can honestly sit that low. 511 rather than 255
# leaves room for the overview resampling the coarse search read goes through (seen at
# 267).
WRAPPED_DN_MAX = 511
WRAPPED_MIN_PIXELS = 100     # fewer valid pixels than this and we don't judge
WRAPPED_NOTE = ("Planetary Computer's copy of this scene is corrupt: no reflectance "
                "value over the AOI exceeds {peak:.0f} (the 16-bit data was cut to its "
                "low byte), so it renders black. Pick another scene.")


class CorruptSceneError(RuntimeError):
    """Every scene asked for on one side came back with wrapped bands (see
    WRAPPED_DN_MAX). `ids` are those scenes. Raised rather than returned so a
    hand-picked run reports WHY it produced nothing, not just "no imagery"."""

    def __init__(self, ids):
        self.ids = list(ids)
        super().__init__(
            f"Planetary Computer's copy of {', '.join(self.ids)} is corrupt — its "
            f"reflectance bands were cut to their low byte (no value above "
            f"{WRAPPED_DN_MAX}), so it would render black. Untick it and pick "
            f"another scene.")


def _zero_dn(item, sensor):
    """Raw DN of zero surface reflectance for one scene (see WRAPPED_DN_MAX)."""
    if sensor == "s2":
        return -_s2_boa_offset(item)       # 1000 from baseline 04.00, else 0
    return 0.2 / 0.0000275                 # Landsat C2 L2: DN * 2.75e-5 - 0.2


def _is_wrapped(peak, n_valid, zero_dn):
    """True when a scene's brightest valid raw DN over the AOI (`peak`, across its
    reflectance bands) proves the bands were cut to 8 bits — see WRAPPED_DN_MAX.
    False whenever it can't tell: too few pixels, no data, or a scene whose zero
    reflectance sits too close to the threshold to separate dark ground from damage."""
    return bool(zero_dn > WRAPPED_DN_MAX and n_valid >= WRAPPED_MIN_PIXELS
                and np.isfinite(peak) and peak <= WRAPPED_DN_MAX)

# Dry-run (search_event) candidate cap per side, mirroring sar_imagery: the
# preview's job is to show what was actually acquired near the event so the
# scenes can be judged by eye, so it lists more than the 6 a Run composites, and
# the cap grows with the window. Each extra candidate costs one more server-side
# quicklook render in the plugin's gallery, hence the ceiling. Sentinel-2's
# revisit is ~5 days (longer where neighbouring orbits don't overlap), so days/5
# tracks the real supply.
#
# The cap counts PASSES (dates), not STAC items: see _group_passes. It used to
# count items, and one Sentinel-2 pass over a 15 km box is 2-3 MGRS tile granules,
# so "12" listed only 4-6 dates. Measured 2026-12-01: Willow 2026-10-29 had 35
# passes (92 granules) in its 60-day pre window and the old cap listed 5 of them.
PREVIEW_LIMIT = 12
PREVIEW_MAX_LIMIT = 24


def _preview_limit_for(days):
    """Passes (dates) the dry-run lists per side for a `days`-long window."""
    return max(PREVIEW_LIMIT, min(PREVIEW_MAX_LIMIT, round(days / 5)))


# Granules of one platform this close in time are one pass. On Planetary Computer
# every Sentinel-2 granule of a datatake carries the SAME datetime (the datatake
# start); Landsat rows along one path are ~24 s apart; the next pass of the same
# satellite over the same box is ~100 min later at best (and in practice days).
PASS_GAP_S = 30 * 60


def _group_passes(items):
    """Group STAC items (nearest-first) into passes: the granules one satellite
    imaged on one overpass — Sentinel-2 MGRS tiles, Landsat WRS rows.

    Returns a list of passes, each a list of items, in the order each pass first
    appears in `items` (so a nearest-first list gives nearest-first passes) and
    with each pass's items in their input order. Every item lands in exactly one
    pass: nothing is deduplicated (the 2026-09-06 S2B R129 two-granule split over
    Iliamna is real on every catalogue). Items without a platform share one group,
    so they split by time alone."""
    order = {id(i): n for n, i in enumerate(items)}
    by_platform = {}
    for i in items:
        by_platform.setdefault(i.properties.get("platform"), []).append(i)
    passes = []
    for its in by_platform.values():
        its = sorted(its, key=lambda i: i.datetime)
        cur = [its[0]]
        for i in its[1:]:
            if (i.datetime - cur[-1].datetime).total_seconds() <= PASS_GAP_S:
                cur.append(i)
            else:
                passes.append(cur)
                cur = [i]
        passes.append(cur)
    for p in passes:
        p.sort(key=lambda i: order[id(i)])
    passes.sort(key=lambda p: order[id(p[0])])
    return passes


def _no_cloud_cap(max_cloud):
    """True when 'max cloud %' means no filtering at all (None or >= 100)."""
    return max_cloud is None or max_cloud >= 100


def _utm_epsg(lat, lon):
    zone = int((lon + 180) // 6) + 1
    return CRS.from_dict({"proj": "utm", "zone": zone, "south": lat < 0}).to_epsg()


def _bbox(lat, lon, radius_km):
    dlat = radius_km / 111.32
    dlon = radius_km / (111.32 * np.cos(np.radians(lat)))
    return [lon - dlon, lat - dlat, lon + dlon, lat + dlat]


def windows(event_time: dt.datetime, pre_days=60, post_days=60):
    """Pre/post search windows (pre0, pre1, post0, post1) for an event.

    Shared by every source (Sentinel-2/Landsat preview and Run, PlanetScope,
    Sentinel-1, DEM strips) so the day sliders mean the same thing in every tab.
    The pre window is always the pre_days before the event: the old --seasonal
    shift to a year-earlier window was removed (it handed Mt. Logan 2026-10-06
    only 2025 pre scenes, gap 336-394 d).

    The two sides meet AT the event time: pre ends one second before it, post starts
    on it. They used to stop a day short each way (pre at event-1 d, post at
    event+1 d), and the searches sent whole dates, so every scene from the day before
    the event through the day after it was searched by neither side — the scenes
    nearest the slide (St. Elias 2026-08-18 had a PlanetScope scene 11 h after it).
    The event time is the seismic detection's, to the minute, so it splits before
    from after by itself. Send these to a STAC search with stac_range, never as
    whole dates: those would put an event-day scene on both sides.

    The outer ends stay whole days (00:00 of the first pre day, 23:59:59 of the last
    post day), exactly what the date-only searches covered, so nothing that used to
    be listed at the far end of a window drops off."""
    first = (event_time - dt.timedelta(days=pre_days)).date()
    last = (event_time + dt.timedelta(days=post_days)).date()
    pre0 = dt.datetime.combine(first, dt.time.min)
    pre1 = event_time - dt.timedelta(seconds=1)
    post0 = event_time
    post1 = dt.datetime.combine(last, dt.time(23, 59, 59))
    return pre0, pre1, post0, post1


def stac_range(start, end):
    """A STAC datetime interval to the second, in UTC (the event time and every
    window bound here are naive UTC). Use this, not f"{start.date()}/{end.date()}":
    whole dates widen both ends to full days, so the pre and post windows from
    `windows` would overlap on the event day and list its scenes on both sides."""
    return f"{start:%Y-%m-%dT%H:%M:%SZ}/{end:%Y-%m-%dT%H:%M:%SZ}"


def search_scenes(lat, lon, radius_km, start, end, collection, event_time,
                  max_cloud=60, limit=6, cloud_weight=0.5):
    """Cloud-acceptable scenes in [start, end], ranked best-first.

    All candidates are first filtered to eo:cloud_cover < max_cloud, then ranked
    against the event date by `cloud_weight`:
      float -> BLEND by a combined cost  gap_days + cloud_weight * cloud_pct,
        where gap_days = |acquired - event_time|. A small weight favours scenes
        near the event date; a large weight recovers the old least-cloudy order.
      None  -> rank by temporal proximity to event_time alone (the tightest
        --auto-window mode: pick the single nearest acceptably-clear scene).

    max_cloud None or >= 100 drops the cloud predicate ENTIRELY rather than
    querying 'lt 100'. The two are not the same: a property query also discards
    items that don't carry eo:cloud_cover at all, and an overcast scene reports
    exactly 100. "No cap" has to mean every acquisition in the window is
    listed — that's what lets a scene be judged by eye instead of by metadata.
    """
    cat = _client()
    query = None if _no_cloud_cap(max_cloud) else {"eo:cloud_cover": {"lt": max_cloud}}
    items = _search_items(
        cat,
        collections=[collection],
        bbox=_bbox(lat, lon, radius_km),
        datetime=stac_range(start, end),
        query=query,
    )
    items = [i for i in items if i.datetime is not None]

    def gap_days(i):
        return abs((i.datetime.replace(tzinfo=None) - event_time).total_seconds()) / 86400.0

    def cloud_pct(i):                                   # eo:cloud_cover is already 0-100
        c = i.properties.get("eo:cloud_cover")
        return 100.0 if c is None else c

    if cloud_weight is None:
        # auto_window: nearest day first, then clearest among same-day acquisitions
        items.sort(key=lambda i: (round(gap_days(i)), cloud_pct(i)))
    else:
        items.sort(key=lambda i: gap_days(i) + cloud_weight * cloud_pct(i))
    return items[:limit]


def fetch_items_by_ids(collection, ids):
    """Materialize specific STAC items by ID from one collection (signed).

    Used by the manual-selection path: when the caller hand-picks exact scene IDs
    to composite, we fetch just those instead of running the windowed search.
    Items come back in the requested order; IDs not present in the collection are
    silently dropped, so probing a Sentinel-2 ID against the Landsat collection
    simply returns nothing (which is how `_ids_collection` finds the right one)."""
    ids = [i for i in ids if i]
    if not ids:
        return []
    cat = _client()
    items = _search_items(cat, collections=[collection], ids=ids)
    by_id = {i.id: i for i in items}
    return [by_id[i] for i in ids if i in by_id]


def _ids_collection(prefer, ids):
    """The STAC collection that holds `ids`, probing only the streamable sources.

    Tries prefer's collection first when it's Sentinel-2 / Landsat, otherwise
    probes Sentinel-2 then Landsat. Returns the collection name, or None when no
    requested ID is found in either (e.g. a stale or PlanetScope id)."""
    streamable = {"s2": "sentinel-2-l2a", "landsat": "landsat-c2-l2"}
    order = ([streamable[prefer]] if prefer in streamable
             else ["sentinel-2-l2a", "landsat-c2-l2"])
    # if prefer pinned one collection, still fall back to the other as a safety net
    for coll in order + [c for c in streamable.values() if c not in order]:
        if fetch_items_by_ids(coll, ids):
            return coll
    return None


# label per collection, for the preview's "source" column
_STAC_SOURCE = {"sentinel-2-l2a": "Sentinel-2", "landsat-c2-l2": "Landsat"}


_OCM_STATE = {}   # process-level lazy cache of the OmniCloudMask ensemble

# Every touch of that ensemble — the lazy load AND each predict — is serialised
# on this lock, because torch's MPS backend is NOT thread-safe: it caches its
# compiled Metal kernels in a plain hash map that it mutates without any lock of
# its own, so two threads dispatching at once tear the map and segfault the
# interpreter (EXC_BAD_ACCESS inside MetalShaderLibrary::exec_unary_kernel — a
# hard crash, not a Python exception, so no try/except can catch it).
# run_single._search_candidates fans the Sentinel-2 and Landsat previews out
# across threads and BOTH land here, which is exactly that race. The lock covers
# only the torch work: the STAC searches and the stackstac reads — the slow,
# network-bound part the fan-out exists for — still overlap freely.
_OCM_LOCK = threading.Lock()


def _ocm_models():
    """Load the OmniCloudMask ensemble ONCE per process, cached in _OCM_STATE.

    Returns (device, models). The first call downloads ~58 MB of model weights
    from HuggingFace (cached offline after) and picks the inference device (MPS
    on Apple Silicon, else CUDA/CPU). Raises on import/download failure — the
    caller catches it and falls back to the SCL/QA cloud count. Cached so a
    search's pre + post sides (same subprocess) load the net just once, not once
    per candidate; the cache is filled under _OCM_LOCK so the parallel preview's
    two threads can't both download and build the ensemble."""
    with _OCM_LOCK:
        if "models" not in _OCM_STATE:
            import torch
            from omnicloudmask.cloud_mask import collect_models
            from omnicloudmask.model_utils import default_device
            dev = default_device()
            _OCM_STATE["device"] = dev
            _OCM_STATE["models"] = collect_models(
                custom_models=None, inference_device=dev,
                inference_dtype=torch.float32, source="hugging_face")
        return _OCM_STATE["device"], _OCM_STATE["models"]


# _aoi_cloud_fractions fans the per-scene AOI reads across this many threads. The
# reads are network-bound and independent; measured throughput plateaus by ~8, so
# more workers don't help. The plugin already threads the S2 and Landsat previews,
# so this nests under that.
_AOI_READ_WORKERS = 8

# The search's COG reads give up on a stalled connection instead of waiting for ever.
# GDAL's default is no timeout, and on 2026-11-02 a dropped Azure connection hung a
# search for 20+ minutes; the retries also cover the truncated tile reads seen that day.
_SEARCH_GDAL = dict(GDAL_HTTP_TIMEOUT="60", GDAL_HTTP_MAX_RETRY="3",
                    GDAL_HTTP_RETRY_DELAY="2")
_SEARCH_ENV = stackstac.DEFAULT_GDAL_ENV.updated(always=_SEARCH_GDAL)

# Sentinel-2's R/G/NIR for OmniCloudMask come from the COG's own overview — the coarsest
# whose pixel is at most _OVR_MAX_FRACTION of the AOI grid (40 m on the 100 m grid, 20 m
# on 50 m) — area-averaged onto the grid, instead of every full-res 10 m pixel being
# downloaded and nearest-sampled. Measured 2026-11-02 on 127 scenes over six AOIs
# (Willow2, University Peak, Mt. Logan, Bering, Barry Arm, Talkeetna) against OCM run at
# twice the grid's resolution: mean error 4.2 points vs 5.6 for the full-res read, 8
# green/amber/red changes vs 13, and 6.1x less read time (Willow2's search 196 s -> ~50 s).
# The gain is on slivers — a tile covering <5% of the box — where every-10th-pixel
# sampling was noisy. The 80 m overview is NOT good enough: one sliver read 3% against a
# 57% reference. SCL keeps its full-res nearest read, because its overviews hold class
# values that do not exist. This is now the FALLBACK for a scene the data API (see
# PC_DATA_URL) could not serve; Landsat's fallback is still the stackstac read.
_OVR_MAX_FRACTION = 0.5


def _overview_level(factors, native, res):
    """Index of the coarsest overview whose pixel is <= res * _OVR_MAX_FRACTION, or None
    for full resolution. `factors` is rasterio's overviews() list, e.g. [2, 4, 8, 16]."""
    level = None
    for i, f in enumerate(factors):
        if native * f <= res * _OVR_MAX_FRACTION:
            level = i
    return level


def _overview_read(href, epsg, transform, shape, res):
    """One band on the grid (epsg, transform, (h, w)), read from the overview
    _overview_level picks and area-averaged onto it; 0 off the footprint."""
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", **_SEARCH_GDAL):
        with rasterio.open(href) as src:
            level = _overview_level(src.overviews(1), src.res[0], res)
        opts = {} if level is None else {"OVERVIEW_LEVEL": level}
        # src_nodata=0 is not redundant: MPC's COGs declare no nodata value, and
        # without it the warper treats the off-swath zeros as data, averages them to
        # 0 and then nudges that to 1 so it can't be mistaken for the output nodata.
        # OCM then saw a swath-edge sliver as a full frame of valid DN 1 and read a
        # 32%-cloudy scene (S2B 2026-07-29 R143 T06VUP, 4.6% of the Willow2 box) as 0.5%.
        with rasterio.open(href, **opts) as src, WarpedVRT(
                src, crs=f"EPSG:{epsg}", transform=transform, width=shape[1],
                height=shape[0], resampling=Resampling.average, src_nodata=0,
                nodata=0) as vrt:
            return vrt.read(1)


# The search's AOI reads go through Planetary Computer's data API first: it reads the
# COGs inside Azure and sends back only the AOI grid, as a lossless PNG. Measured
# 2026-11-09 from Fairbanks at Willow2 (15 km): the link did 8.9 MB/s to a CDN but only
# ~0.5 MB/s per connection to the West Europe blob store the COGs live in, and a
# Sentinel-2 scene's direct read is ~10 MB (R/G/NIR overview tiles) against ~1-2 MB here
# (class band ~0.05 MB). The pixels are the same: R/G/NIR asked for at HALF the grid's
# pixel with average resampling makes the server pick the same overview _overview_level
# does, and a local 2x2 mean then lands within 1 DN of _overview_read (corr 1.0000); the
# class band asked for at native resolution, nearest, matched the stackstac read 100%.
# Landsat goes the same way, which makes its R/G/NIR area-averaged where the stackstac
# read point-sampled every 3rd pixel: over 30 Willow2 scenes its cloud % moved by a mean
# of 1.9 points (max 9.5).
# Any failure (HTTP error, a grid too big for one request) falls back to the direct read
# for that scene, so the API being down only costs speed.
PC_DATA_URL = "https://planetarycomputer.microsoft.com/api/data/v1"
_API_TIMEOUT = (10, 60)                      # (connect, read) seconds
_API_MAX_PX = 4096                           # longest side of one request
_API_RETRY = Retry(total=2, backoff_factor=1, status_forcelist=[429, 502, 503, 504],
                   respect_retry_after_header=True)


def _api_session():
    """One `requests` session per thread (sessions are not thread-safe), so the
    per-scene reads reuse a connection to the data API."""
    s = getattr(_local, "api", None)
    if s is None:
        import requests
        from requests.adapters import HTTPAdapter
        s = requests.Session()
        s.mount("https://", HTTPAdapter(max_retries=_API_RETRY))
        _local.api = s
    return s


def _api_read(collection, item_id, assets, epsg, transform, shape, width, height,
              resampling, mask):
    """`assets` over the grid's extent (epsg, transform, (h, w)) resampled to
    (height, width) px by the data API, as an (n, height, width) array. mask=True
    appends a band that is nonzero where the scene has data; otherwise no-data is 0.
    Raises on anything but a well-formed answer — the caller falls back."""
    if max(width, height) > _API_MAX_PX:
        raise ValueError(f"{width}x{height} px is too big for one data-API request")
    res = transform.a
    x0, y1 = transform.c, transform.f
    x1, y0 = x0 + shape[1] * res, y1 - shape[0] * res
    params = ([("collection", collection), ("item", item_id)]
              + [("assets", a) for a in assets]
              + [("coord_crs", f"epsg:{epsg}"), ("dst_crs", f"epsg:{epsg}"),
                 ("resampling", resampling), ("reproject", resampling),
                 ("return_mask", "true" if mask else "false")]
              + ([] if mask else [("nodata", "0")]))
    r = _api_session().get(
        f"{PC_DATA_URL}/item/bbox/{x0},{y0},{x1},{y1}/{width}x{height}.png",
        params=params, timeout=_API_TIMEOUT)
    r.raise_for_status()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")           # a PNG carries no georeferencing
        with rasterio.MemoryFile(r.content) as mem, mem.open() as src:
            a = src.read()
    if a.shape != (len(assets) + bool(mask), height, width):
        raise ValueError(f"data API returned {a.shape}")
    return a


def _api_rgn(collection, item_id, bands, epsg, transform, shape):
    """R/G/NIR area-averaged onto the grid, float32 (3, h, w), 0 = no data. Asked for
    at half the grid's pixel and 2x2-averaged here (ignoring no-data), which is what
    reproduces _overview_read — asked for at the grid itself the server drops to the
    next coarser overview (80 m on a 100 m grid), the one measured as not good enough."""
    h, w = shape
    a = _api_read(collection, item_id, bands, epsg, transform, shape, 2 * w, 2 * h,
                  "average", mask=False).astype("float32")
    a = a.reshape(len(bands), h, 2, w, 2)
    n = (a > 0).sum(axis=(2, 4))
    return (a.sum(axis=(2, 4)) / np.maximum(n, 1)).astype("float32")


def _api_class(collection, item_id, band, epsg, transform, shape, native, fill):
    """The classification band nearest-sampled onto the grid, `fill` off the footprint.
    Asked for at the band's NATIVE pixel and sampled at each grid cell's centre here,
    because the COG's overviews hold class values that do not exist. A grid whose
    native-resolution request would pass _API_MAX_PX (a ~40 km radius and up) is
    asked for in equal tiles."""
    h, w = shape
    k = max(1.0, transform.a / native)
    n = int(np.ceil(max(h, w) * k / _API_MAX_PX))
    out = None
    for r0, r1 in zip(*_splits(h, n)):
        for c0, c1 in zip(*_splits(w, n)):
            hh, ww = int(round((r1 - r0) * k)), int(round((c1 - c0) * k))
            a = _api_read(collection, item_id, [band], epsg,
                          transform * transform.translation(c0, r0), (r1 - r0, c1 - c0),
                          ww, hh, "nearest", mask=True)
            cls = np.where(a[1] > 0, a[0], fill).astype(a.dtype)
            rows = np.minimum(((np.arange(r1 - r0) + 0.5) * hh / (r1 - r0)).astype(int), hh - 1)
            cols = np.minimum(((np.arange(c1 - c0) + 0.5) * ww / (c1 - c0)).astype(int), ww - 1)
            if out is None:
                out = np.empty((h, w), a.dtype)
            out[r0:r1, c0:c1] = cls[np.ix_(rows, cols)]
    return out


def _splits(size, n):
    """(starts, stops) cutting range(size) into n near-equal runs."""
    edges = [round(i * size / n) for i in range(n + 1)]
    return edges[:-1], edges[1:]


def _aoi_cloud_fractions(items, lat, lon, radius_km, sensor, method="ocm"):
    """Per-item (cloud%, snow%, source, bad_data) over the AOI box, keyed by item id.

    cloud_pct is the honest "cloud over your point" number the whole-tile
    eo:cloud_cover cannot give. With method='ocm' (default) it is measured by
    OmniCloudMask — a neural cloud+shadow mask that judges cloud by LOCAL
    contrast, not absolute brightness, so over glaciers it does NOT dump bright
    cloud tops into the snow bin the way the SCL/QA thresholds do; 'source' is
    'ocm'. On any OCM unavailability/failure it falls back to a windowed count of
    the classification band (Sentinel-2 SCL / Landsat QA_PIXEL) cloud classes,
    'source' 'scl' — a conservative LOWER BOUND over snow. snow_pct is always the
    classification-band snow share (drives the ❄ snow-swamped flag; OCM has no
    snow class). All three are None where the AOI has no measured pixels (the
    footprint misses the box) so the caller can fall back to the tile metric.

    bad_data is None, or WRAPPED_NOTE when the R/G/NIR read shows the scene's bands
    were cut to their low byte (see WRAPPED_DN_MAX) — checked on the pixels OCM reads
    anyway, so it costs nothing. Such a scene is NOT fed to OCM (its cloud % on that
    noise read 0% and won the ★); its cloud % falls back to the SCL count.

    Returns (fractions, note): fractions is {item.id: (cloud%, snow%, source, bad_data)};
    note is None, or a one-line reason when method='ocm' was asked but OCM fell
    back to SCL for the batch (so the plugin can say WHY, not fail silently).

    Each scene is read on its own thread (network-bound, so fanning out is ~2x
    faster than one big read); OCM inference then runs serially under _OCM_LOCK.
    Per scene the classification and R/G/NIR reads share ONE grid (same
    epsg/bounds/resolution, run coarse — ~100 m / ~200 px; see the res comment
    below), so the OCM mask and the SCL 'valid'/'snow' masks align
    pixel-for-pixel. Both come through Planetary Computer's data API (see
    PC_DATA_URL), which sends only the grid; a scene whose API read fails is read
    directly instead — Sentinel-2's R/G/NIR from the COG overview (see
    _OVR_MAX_FRACTION), everything else through stackstac. Single-item reads also
    make the old stackstac-sorts-by-time mislabeling impossible. Never raises: any
    read/inference error downgrades to None/fallback so the preview still lists its
    scenes."""
    if not items:
        return {}, None
    native = 20 if sensor == "s2" else 30
    # Coarse read (~100 m / ~200 px): OmniCloudMask is nominally trained for
    # 10-50 m, but measured on these glaciated Alaska scenes its cloud% is
    # unchanged from 50 m to 100 m (a 73%-cloud scene stays 73%, a clear one stays
    # 0%) — the thick-cloud-over-snow signal is coarse, so fewer pixels cuts the
    # read without moving the number. Coarsening can soften only THIN cirrus, where
    # the ❄ flag already says "check the thumbnail". 200 px is well above OCM's
    # ~96 px context knee. Floor at the sensor's native GSD so a tiny AOI is never
    # upsampled.
    res = min(100.0, max(float(native), (2 * radius_km * 1000.0) / 200.0))
    epsg = _utm_epsg(lat, lon)
    bounds = _bbox(lat, lon, radius_km)
    coll = "sentinel-2-l2a" if sensor == "s2" else "landsat-c2-l2"
    cls_band = "SCL" if sensor == "s2" else "qa_pixel"
    # fill_value marks off-footprint pixels as this sensor's own "no measurement"
    # code, so they drop out of the denominator: SCL 0 = nodata, QA_PIXEL bit 0 = fill.
    cls_fill = 0 if sensor == "s2" else 1
    rgn_bands = ["B04", "B03", "B08"] if sensor == "s2" else ["red", "green", "nir08"]

    def _read(item):
        """(id, classification 2-D, R/G/NIR 3-D or None). Never raises — a failed
        read returns None so that scene falls back (SCL) or drops out entirely.
        Data API first, the direct read (stackstac; the overview read for
        Sentinel-2's R/G/NIR) if that fails. Single-item reads mean `isel(time=0)`
        is unambiguous, so the stackstac-sorts-by-datetime mislabeling simply
        cannot happen here."""
        try:
            # Lazy: building the stack touches no pixels, it only fixes the grid
            # (transform + shape) that every read below lands on.
            c = stackstac.stack(
                [item], assets=[cls_band], epsg=epsg, resolution=res,
                bounds_latlon=bounds, chunksize=2048, rescale=False,
                fill_value=cls_fill, gdal_env=_SEARCH_ENV).squeeze("band", drop=True)
            grid, shape = c.attrs["transform"], tuple(c.shape[-2:])
            # Both data-API requests are in flight at once; the R/G/NIR one is
            # collected below.
            rgn_fut = (rgn_ex.submit(_api_rgn, coll, item.id, rgn_bands, epsg, grid,
                                     shape) if method == "ocm" else None)
            try:
                cls_arr = _api_class(coll, item.id, cls_band, epsg, grid, shape,
                                     native, cls_fill)
            except Exception as e:
                print(f"    [aoi-cloud] {sensor} {item.id} data-API {cls_band} read "
                      f"failed ({type(e).__name__}); direct read")
                cls_arr = np.asarray(
                    c.compute(scheduler="synchronous").isel(time=0).values)
        except Exception as e:
            print(f"    [aoi-cloud] {sensor} {getattr(item, 'id', '?')} read failed "
                  f"({type(e).__name__}: {e})")
            return item.id, None, None
        rgn_arr = None
        if method == "ocm":
            try:
                rgn_arr = rgn_fut.result()
            except Exception as e:
                print(f"    [aoi-cloud] {sensor} {item.id} data-API R/G/NIR read "
                      f"failed ({type(e).__name__}); direct read")
        if method == "ocm" and rgn_arr is None:
            try:
                # Raw DN, fill=0: OCM z-score-normalises each band over its NONZERO
                # pixels, so DN scaling is irrelevant but 0 must mean no-data.
                if sensor == "s2":
                    rgn_arr = np.stack([
                        _overview_read(item.assets[b].href, epsg, grid, shape, res)
                        for b in rgn_bands]).astype("float32")             # (3,H,W)
                else:
                    r = stackstac.stack(
                        [item], assets=rgn_bands, epsg=epsg, resolution=res,
                        bounds_latlon=bounds, chunksize=2048, rescale=False,
                        fill_value=0, gdal_env=_SEARCH_ENV).compute(
                            scheduler="synchronous")
                    rgn_arr = np.asarray(r.isel(time=0).values, dtype="float32")
            except Exception as e:
                print(f"    [aoi-cloud] {sensor} {item.id} R/G/NIR read failed "
                      f"({type(e).__name__}: {e}); SCL/QA fallback for this scene")
        return item.id, cls_arr, rgn_arr

    # The reads are network-bound and independent, so fan the scenes across a small
    # thread pool. The direct blob reads' throughput plateaus at ~8 workers (measured),
    # and the plugin already runs the S2 and Landsat previews on their own threads, so
    # this nests under that; rgn_ex only ever carries the small data-API requests.
    # While the reads are in flight this thread loads OmniCloudMask and then takes each
    # scene as its read lands, so neither the model load nor the inference waits for
    # the last read.
    from concurrent.futures import ThreadPoolExecutor
    by_id = {i.id: i for i in items}
    reads, bad, ocm_masks, ocm_note = [], {}, {}, None
    workers = min(_AOI_READ_WORKERS, len(items))
    with ThreadPoolExecutor(max_workers=workers) as ex, \
            ThreadPoolExecutor(max_workers=workers) as rgn_ex:
        futures = [ex.submit(_read, i) for i in items]

        # ocm_note is set only when OCM can't load AT ALL (the actionable "wrong venv"
        # case) so the plugin can shout it; a per-scene read/inference miss just falls
        # that one scene back to SCL.
        predict_from_array = None
        if method == "ocm":
            try:
                dev, models = _ocm_models()
                from omnicloudmask import predict_from_array
            except Exception as e:
                ocm_note = (f"OmniCloudMask could not load ({type(e).__name__}: {e}) — "
                            f"cloud % is the SCL/QA lower bound. Check that the plugin's "
                            f"venv python has omnicloudmask installed.")
                print(f"    [aoi-cloud] !! {ocm_note}")

        for fut in futures:
            iid, cls_arr, rgn_arr = fut.result()          # _read never raises
            reads.append((iid, cls_arr, rgn_arr))
            if rgn_arr is None:
                continue
            # Corrupt-band check on the R/G/NIR just read (raw DN, 0 = off-footprint).
            v = rgn_arr[rgn_arr > 0]
            peak = float(v.max()) if v.size else float("nan")
            if _is_wrapped(peak, v.size, _zero_dn(by_id[iid], sensor)):
                bad[iid] = WRAPPED_NOTE.format(peak=peak)
                print(f"    [aoi-cloud] !! {iid}: bands wrapped to 8 bits (peak DN "
                      f"{peak:.0f}) — corrupt on Planetary Computer, flagged")
                continue
            if predict_from_array is None:
                continue
            # OmniCloudMask inference, SERIAL under _OCM_LOCK (torch's MPS backend is
            # not thread-safe).
            try:
                with _OCM_LOCK:   # concurrent MPS dispatch segfaults; see _OCM_LOCK
                    mask = predict_from_array(rgn_arr, custom_models=models,
                                              inference_device=dev)
                m = np.asarray(mask).squeeze()   # (H,W): 0 clear, 1/2/3 cloud/shadow
                ocm_masks[iid] = np.isin(m, (1, 2, 3))
            except Exception as e:
                print(f"    [aoi-cloud] OCM inference failed for {iid} "
                      f"({type(e).__name__}: {e}); SCL/QA fallback for this scene")

    out = {}
    for iid, cls_arr, _rgn in reads:
        if cls_arr is None:
            out[iid] = (None, None, None, bad.get(iid))
            continue
        if sensor == "s2":
            a = cls_arr.astype("int16")
            valid = ~np.isin(a, S2_NODATA_SCL)
            cloudy = np.isin(a, S2_CLOUD_SCL)
            snowy = np.isin(a, S2_SNOW_SCL)
        else:
            a = cls_arr.astype("uint16")
            valid = (a & 1) == 0                       # bit 0 = fill
            cloudy = (a & LS_CLOUD_BITS) > 0
            snowy = (a & LS_SNOW_BIT) > 0
        n = int(valid.sum())
        if not n:
            out[iid] = (None, None, None, bad.get(iid))
            continue
        snow_pct = 100.0 * float((snowy & valid).sum()) / n
        m = ocm_masks.get(iid)
        if m is not None and m.shape == valid.shape:
            out[iid] = (100.0 * float((m & valid).sum()) / n, snow_pct, "ocm",
                        bad.get(iid))
        else:
            out[iid] = (100.0 * float((cloudy & valid).sum()) / n, snow_pct, "scl",
                        bad.get(iid))
    return out, ocm_note


def _stac_candidate(item, event_time, source, aoi_cloud_pct=None, aoi_snow_pct=None,
                    aoi_cloud_method=None, bad_data=None):
    """One STAC item -> a JSON-able candidate row for the dry-run preview.

    thumb_url is the item's free rendered preview / browse PNG (no download or
    order needed); the plugin can render it later for a visual preview.
    boa_offset is the Sentinel-2 BOA offset in DN (see _s2_boa_offset), None for
    other sources.
    cog_url is the true-colour COG (Sentinel-2 'visual'/TCI asset) for the
    on-map preview, stored UNSIGNED (query string stripped): Planetary Computer
    SAS tokens expire in ~30-60 min, so the plugin re-signs this fresh at
    preview time via the public /api/sas/v1/sign endpoint. None when the source
    has no single true-colour COG (e.g. Landsat, PlanetScope).
    geometry/bbox are the scene footprint (GeoJSON + lon/lat bounds); the plugin
    draws them on the map so you can see whether the scene actually covers the
    AOI (vs. leaving the epicentre in a diagonal nodata gap).
    bad_data is None, or why the scene's pixels are unusable (see WRAPPED_DN_MAX);
    the plugin greys such a row out and never stars or ticks it."""
    d = item.datetime.replace(tzinfo=None) if item.datetime is not None else None
    cloud = item.properties.get("eo:cloud_cover")
    thumb = None
    for key in ("rendered_preview", "thumbnail"):
        asset = item.assets.get(key)
        if asset is not None:
            thumb = asset.href
            break
    visual = item.assets.get("visual")
    cog = visual.href.split("?")[0] if visual is not None else None
    return dict(id=item.id, date=d.isoformat() if d else None,
                cloud_pct=round(cloud, 1) if cloud is not None else None,
                aoi_cloud_pct=round(aoi_cloud_pct, 1) if aoi_cloud_pct is not None else None,
                aoi_snow_pct=round(aoi_snow_pct, 1) if aoi_snow_pct is not None else None,
                aoi_cloud_method=aoi_cloud_method, bad_data=bad_data,
                gap_days=round(abs((d - event_time).total_seconds()) / 86400.0) if d else None,
                source=source, thumb_url=thumb, cog_url=cog,
                # DN offset the plugin's HDR preview adds before /10000 (Sentinel-2
                # only; the plugin falls back to the date rule when this is absent)
                boa_offset=_s2_boa_offset(item) if source == "Sentinel-2" else None,
                geometry=item.geometry, bbox=list(item.bbox) if item.bbox else None)


# The search's cloud filter judges each scene by its cloud OVER THE AOI (the
# plugin's Cloud column), not the tile's eo:cloud_cover. Measured 2026-11-16 at
# Iliamna: at low winter sun Sen2Cor files clear snow as cloud. Every tile there
# from 2026-10-28 to 11-15 read 88-99% cloud with ~0% snow, so a 50% tile cap hid
# them all, including a clear 2026-11-15 scene OmniCloudMask put at 24-37% over
# the AOI. A hidden scene still costs its cloud read, so the search measures
# nearest-first, a batch of passes per side at a time, until each side's list is
# full, and gives up after AOI_FILL_ROUNDS batches (a cloudy season then reads up
# to about that many lists' worth per side, and the farther rest goes unchecked —
# which the result's notes say, per side).
AOI_FILL_ROUNDS = 4


def _filter_cloud(item, fractions):
    """The cloud % the search filter judges `item` by: its AOI cloud, or the tile's
    eo:cloud_cover where the AOI has no measurement (footprint misses the box or
    every read failed). None when neither exists."""
    aoi = (fractions.get(item.id) or (None,))[0]
    return aoi if aoi is not None else item.properties.get("eo:cloud_cover")


def _keep_by_aoi_cloud(sides, cap, lat, lon, radius_km, sensor, show_cloudy=False):
    """The scenes on each side's nearest passes whose cloud over the AOI is at most
    `cap`.

    sides: {name: (items nearest-first, limit)}. `limit` counts PASSES (dates, see
    _group_passes), not items, and every granule of a listed pass that passes the
    filter is listed; a pass counts toward the limit once one of its granules is
    kept. Reads nearest-first, a batch of passes at a time (see AOI_FILL_ROUNDS),
    and stops a side once it holds `limit` passes. cap None or >= 100 is no
    filter: the nearest `limit` passes, clouds and all, in one batch.

    show_cloudy (the plugin's unticked cloud filter): the same reads as with the
    filter on, but the scenes the cap hides on the side's `limit` NEAREST passes are
    listed too, so the list is everything the filtered search lists plus the
    cloudier scenes nearest the event. Unticking used to list only the nearest
    passes and so dropped the clear scenes the filter had found further out (Willow
    2026-11-14 at 0.0% cloud, the only clear post-event view; 2026-11-20 audit).

    A scene with no measurement at all (no AOI cloud, no eo:cloud_cover) is kept:
    it can't be judged, so it is shown.

    Returns (kept, fractions, note, report): kept {name: [items]} nearest-first;
    fractions {id: (cloud, snow, source, bad_data)} for every scene read; note the
    first OmniCloudMask fallback note (or None); report {name: dict} accounting for
    every scene in the side's window:
      listed, listed_passes      items / passes listed
      hidden                     read, cloudier than `cap`, not listed
      unlisted, unlisted_passes  not listed for lying farther from the event than
                                 the list reaches (read after the side filled, or
                                 never read)
      why    'cap' (the side filled) | 'rounds' (the reads ran out with the side
             short) | None (nothing unlisted)
      limit  the side's pass limit"""
    nocap = _no_cloud_cap(cap)
    kept = {s: [] for s in sides}
    queue = {s: _group_passes(list(items)) if items else []
             for s, (items, _lim) in sides.items()}
    clear = {s: 0 for s in sides}        # passes holding a scene under the cap
    seen = {s: 0 for s in sides}         # passes judged so far, nearest-first
    listed_passes = {s: 0 for s in sides}
    hidden = {s: 0 for s in sides}
    late = {s: [0, 0] for s in sides}    # [items, passes] read after the side filled
    fractions, note = {}, None

    def over_cap(i):
        c = None if nocap else _filter_cloud(i, fractions)
        return c is not None and c > cap

    for _ in range(1 if nocap else AOI_FILL_ROUNDS):
        batch = {}
        for s, (_items, lim) in sides.items():
            need = lim - clear[s]
            if need > 0 and queue[s]:
                # a full list's worth on the first pass, then twice the shortfall
                take = lim if nocap else max(4, min(lim, 2 * need))
                batch[s], queue[s] = queue[s][:take], queue[s][take:]
        if not batch:
            break
        f, n = _aoi_cloud_fractions([i for b in batch.values() for p in b for i in p],
                                    lat, lon, radius_km, sensor)
        fractions.update(f)
        note = note or n
        for s, passes in batch.items():
            lim = sides[s][1]
            for p in passes:
                if clear[s] >= lim:
                    late[s][0] += len(p)
                    late[s][1] += 1
                    continue
                near = seen[s] < lim
                seen[s] += 1
                ok = [i for i in p if not over_cap(i)]
                if ok:
                    clear[s] += 1
                shown = p if (show_cloudy and near) else ok
                hidden[s] += len(p) - len(shown)
                if shown:
                    kept[s].extend(shown)
                    listed_passes[s] += 1
    report = {}
    for s, (_items, lim) in sides.items():
        unlisted = late[s][0] + sum(len(p) for p in queue[s])
        report[s] = dict(listed=len(kept[s]), listed_passes=listed_passes[s],
                         hidden=hidden[s], unlisted=unlisted,
                         unlisted_passes=late[s][1] + len(queue[s]),
                         why=(None if not unlisted
                              else "cap" if clear[s] >= lim else "rounds"),
                         limit=lim)
    return kept, fractions, note, report


def _withheld_notes(src, report, cap, show_cloudy):
    """One line per side saying which of the window's scenes are NOT listed and why,
    or nothing for a side that lists everything. A side that filled used to drop
    the rest of its window without a word (Willow 2026-10-29: 76 pre scenes never
    read, among them 2026-09-13 at 0.6% cloud; 2026-11-20 audit)."""
    nocap = _no_cloud_cap(cap)
    notes = []
    for side, label, way in (("pre", "before", "earlier"), ("post", "after", "later")):
        r = report.get(side)
        if not r:
            continue
        parts = []
        if r["hidden"]:
            parts.append(f"{r['hidden']} cloudier than {cap:.0f}% over the AOI"
                         + (f" (beyond the {r['limit']} dates nearest the event)"
                            if show_cloudy else ""))
        if r["why"] == "cap":
            stop = (f"the list stops at the {r['limit']} dates nearest the event"
                    if nocap else
                    f"the list stops once {r['limit']} dates have a scene under "
                    f"{cap:.0f}%")
            parts.append(f"{r['unlisted']} on {r['unlisted_passes']} {way} date(s) — {stop}")
        elif r["why"] == "rounds":
            parts.append(f"{r['unlisted']} on {r['unlisted_passes']} {way} date(s), never "
                         f"checked — the search stopped after {AOI_FILL_ROUNDS} rounds "
                         f"of cloud reads with the list still short")
        if parts:
            notes.append(f"{src} {label}: {r['listed']} scene(s) on "
                         f"{r['listed_passes']} date(s) listed. Not listed: "
                         + "; ".join(parts) + ".")
    return notes


def search_event(lat, lon, radius_km, event_time: dt.datetime, pre_days=60,
                 post_days=60, auto_window=False, sensor="s2",
                 cloud_weight=0.5, max_cloud_pct=None, show_cloudy=False):
    """Free dry-run: candidate Sentinel-2 OR Landsat scenes per side, no download.

    Searches exactly one sensor ('s2' or 'landsat') over the SAME window as
    fetch_event. Returns dict(source, pre=[...], post=[...]). STAC search is
    free; no scenes are streamed or composited here. The caller chooses which
    sensor(s) to query (e.g. both, for prefer='auto').

    Deliberately does NOT reuse the run's cloud-weighted ranking to choose WHICH
    candidates to list. That blend (gap_days + cloud_weight*cloud_pct) is the
    right way to auto-pick scenes to composite, but as a listing rule it hides
    the cloudy near-date acquisitions — the very scenes you need to see to judge
    whether a run's automatic pick was sensible, or to hand-pick a scene whose
    cloud sits off the AOI. So the preview lists the scenes on the nearest-in-time
    _preview_limit_for(days) passes (dates) per side, every granule of each;
    `cloud_weight` is accepted for symmetry with fetch_event but not applied here —
    the plugin re-ranks the returned rows with that same blend to mark the run's
    pick (★) among them.

    max_cloud_pct: cloud cap (0-100) over the AOI — the candidate's aoi_cloud_pct,
    the fraction of the AOI box that is cloud/cirrus/shadow (OmniCloudMask, see
    _aoi_cloud_fractions) — NOT the tile's eo:cloud_cover, which at low sun calls
    snow cloud (see AOI_FILL_ROUNDS). Scenes over the cap are read and dropped,
    and the search reads further out until each side's list is full. None or
    >= 100 -> no cap, the nearest passes are listed clouds and all. show_cloudy
    keeps the cap's reach but lists the cloudier scenes on the nearest passes too
    (see _keep_by_aoi_cloud). It only picks which scenes are LISTED: a Run
    composites the scenes as acquired, with no per-pixel cloud masking (see
    _composite), so what you see listed is what you get.

    The result's `notes` say, per side, every scene in the window that is not
    listed and why; `withheld` carries the same counts per side for the plugin's
    message bar (dicts from _keep_by_aoi_cloud's report plus source, side, cap)."""
    coll = "sentinel-2-l2a" if sensor == "s2" else "landsat-c2-l2"
    src = _STAC_SOURCE[coll]
    pre0, pre1, post0, post1 = windows(event_time, pre_days, post_days)
    # cloud_weight=None -> nearest day first, clearest as the tie-break: both what
    # auto_window's single pick needs (it is fetch_event's own rule there) and what
    # the browse listing wants.
    pre_lim = 1 if auto_window else _preview_limit_for(pre_days)
    post_lim = 1 if auto_window else _preview_limit_for(post_days)
    cloud = 20 if (max_cloud_pct is None and auto_window) else max_cloud_pct
    # The two sides' STAC searches run at once (each thread opens its own client, see
    # _client), and both sides' scenes then go through ONE read batch, so the short
    # side's reads never leave workers idle while the other side waits its turn.
    from concurrent.futures import ThreadPoolExecutor
    # No cloud predicate on the STAC search: every acquisition in the window,
    # nearest first; the cap is applied to the AOI cloud below.
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_pre = ex.submit(search_scenes, lat, lon, radius_km, pre0, pre1, coll,
                          event_time, max_cloud=None, limit=None, cloud_weight=None)
        f_post = ex.submit(search_scenes, lat, lon, radius_km, post0, post1, coll,
                           event_time, max_cloud=None, limit=None, cloud_weight=None)
        pre_all, post_all = f_pre.result(), f_post.result()
    show_cloudy = bool(show_cloudy) and not _no_cloud_cap(cloud)
    kept, aoi, note, report = _keep_by_aoi_cloud(
        {"pre": (pre_all, pre_lim), "post": (post_all, post_lim)},
        cloud, lat, lon, radius_km, sensor, show_cloudy=show_cloudy)
    pre_items, post_items = kept["pre"], kept["post"]
    notes = _withheld_notes(src, report, cloud, show_cloudy)
    withheld = [dict(report[s], source=src, side=s, cap=cloud, show_cloudy=show_cloudy)
                for s in ("pre", "post")]
    pre_aoi = post_aoi = aoi
    return dict(source=src, notes=notes, withheld=withheld,
                pre=[_stac_candidate(i, event_time, src,
                                     *(pre_aoi.get(i.id) or (None, None, None, None)))
                     for i in pre_items],
                post=[_stac_candidate(i, event_time, src,
                                      *(post_aoi.get(i.id) or (None, None, None, None)))
                      for i in post_items],
                aoi_cloud_note=note)


def _s2_boa_offset(item):
    """BOA additive offset (in DN) for one Sentinel-2 L2A scene: -1000 for processing
    baseline >= 04.00 (≈2022-01-25 onward), which MPC serves un-harmonized, else 0.

    Falls back to the acquisition date when the s2:processing_baseline property is
    missing or unparseable — 04.00 rolled out on 2022-01-25."""
    bl = item.properties.get("s2:processing_baseline")
    try:
        return -1000.0 if float(bl) >= 4.0 else 0.0
    except (TypeError, ValueError):
        d = item.datetime.replace(tzinfo=None) if item.datetime is not None else None
        return -1000.0 if (d is not None and d >= dt.datetime(2022, 1, 25)) else 0.0


def _composite(items, lat, lon, radius_km, sensor):
    """Median composite of the scenes AS ACQUIRED — no cloud removal.

    Returns a dataset with red/nir/green/blue/swir1/swir2 (reflectance 0-1).

    Cloud, cloud-shadow and cirrus pixels are kept: the scenes are chosen by eye
    in the plugin (or by the cloud-weighted ranking), and a mask that punches
    them out leaves transparent holes exactly where you are trying to look, which
    reads as terrain change rather than as weather. Only pixels that carry no
    measurement at all — the scene fill/nodata classes — are dropped, so an
    acquisition's diagonal nodata gap stays transparent instead of turning into a
    black wedge of "reflectance 0". With one scene per side (--auto-window, or a
    single ticked scene) the output is therefore that scene verbatim.

    Raises CorruptSceneError naming every scene whose bands came back wrapped to 8
    bits (see WRAPPED_DN_MAX); _composite_result drops them and composites the rest.
    The check rides on the median's own read, so a clean scene costs nothing extra."""
    epsg = _utm_epsg(lat, lon)
    bands = S2_BANDS if sensor == "s2" else LS_BANDS
    res = 10 if sensor == "s2" else 30
    stack = stackstac.stack(
        items, assets=bands, epsg=epsg, resolution=res,
        bounds_latlon=_bbox(lat, lon, radius_km),
        chunksize=2048, rescale=False,
    )
    if sensor == "s2":
        scl = stack.sel(band="SCL")
        measured = ~scl.isin(S2_NODATA_SCL)   # fill/defective only — never cloud
        # B11/B12 are natively 20 m; stackstac has resampled them to the 10 m grid
        # above, so they align with red/nir/green/blue for the SWIR products.
        raw = stack.sel(band=["B04", "B08", "B03", "B02", "B11", "B12"]).where(measured)
        # Processing baseline 04.00+ (≈2022-01-25 onward) bakes BOA_ADD_OFFSET = -1000
        # into the DN, and MPC serves L2A UN-harmonized (verified: post-04.00 dark
        # pixels floor at ~1000 DN, pre-04.00 at ~0). So true reflectance is
        # (DN-1000)/10000 for those scenes and DN/10000 for older ones. Apply the
        # offset PER SCENE — matched to the stack's time order — so a window that
        # straddles the 2022 boundary lands both sides on ONE reflectance scale
        # instead of showing the +0.1 step as spurious change (see _s2_boa_offset).
        # Matched by the stack's id coord, not by position in `items`: stackstac
        # sorts by date, and hand-picked scenes arrive in table order (nearest the
        # event first, so newest-first before it), which put one scene's offset
        # on another date's pixels.
        off = {it.id: _s2_boa_offset(it) for it in items}
        boa = xr.DataArray([off[str(i)] for i in raw["id"].values],
                           coords={"time": raw.time}, dims="time")
        data = (raw + boa) / 10000.0
        data = data.assign_coords(band=["red", "nir", "green", "blue", "swir1", "swir2"])
    else:
        qa = stack.sel(band="qa_pixel").astype("uint16")
        # QA_PIXEL bit 0 = fill (outside the imaged swath) — the only bit applied.
        # The cloud bits (1 dilated cloud, 3 cloud, 4 cloud shadow) are left alone
        # on purpose, as is bit 5 snow; see the docstring.
        fill = (qa & 1) > 0
        # swir16/swir22 are Landsat's SWIR1/SWIR2; same C2 L2 scale/offset as the
        # other surface-reflectance bands, so they rescale together below.
        raw = stack.sel(band=["red", "nir08", "green", "blue", "swir16", "swir22"]).where(~fill)
        data = raw * 0.0000275 - 0.2  # Landsat C2 L2 scale/offset
        data = data.assign_coords(band=["red", "nir", "green", "blue", "swir1", "swir2"])
    # Per scene: the brightest raw DN over the AOI across all six bands, and how many
    # pixels it was taken over — computed in the SAME dask pass as the median, so the
    # source chunks are read once.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        comp, peak, n_valid = dask.compute(
            data.median(dim="time", skipna=True),
            raw.max(dim=("band", "y", "x"), skipna=True),
            raw.count(dim=("band", "y", "x")))
    # stackstac orders the stack by date, not by `items`, so match on its id coord.
    zero = {it.id: _zero_dn(it, sensor) for it in items}
    bad = [str(i) for i, p, n in zip(peak["id"].values, peak.values, n_valid.values)
           if _is_wrapped(float(p), int(n), zero[str(i)])]
    if bad:
        raise CorruptSceneError(bad)
    comp = comp.rio.write_crs(epsg)
    return comp


def _ndvi(comp):
    r, n = comp.sel(band="red"), comp.sel(band="nir")
    return ((n - r) / (n + r)).clip(-1, 1)


def _has_swir(comp):
    """True if the composite carries the SWIR bands (both S2 and Landsat do now).

    A guard for the old manual-selection / cached paths and any future sensor that
    might composite without SWIR, so the SWIR products degrade to 'skip' instead of
    raising a KeyError deep in the export."""
    return "swir1" in list(comp.coords["band"].values)


def _ndsi(comp):
    """Normalised-Difference Snow Index, (green - swir1) / (green + swir1).

    Snow/ice is bright in green and near-zero in SWIR1, so clean snow sits high
    (~0.4-1.0); bare rock, fresh landslide/rock-avalanche debris and debris-covered
    ice sit low. On a glacier a pre->post NDSI DROP is therefore a direct 'new dark
    debris on snow' signal — the complement to the brightness/NDVI change, and the
    one that works where there is no vegetation to lose (Sentinel-2 uses B03/B11,
    Landsat green/swir16)."""
    g, s = comp.sel(band="green"), comp.sel(band="swir1")
    return ((g - s) / (g + s)).clip(-1, 1)


def _brightness(comp):
    """Broadband surface reflectance brightness (albedo proxy), 0-1.

    Mean of the four surface-reflectance bands. Fresh landslide scars expose
    bare soil/rock, which is markedly brighter than the vegetation it replaced,
    so a positive pre->post brightness change is an independent scar signal that
    complements the NDVI drop (and catches sparsely-vegetated rock/scree where
    the NDVI signal alone is weak)."""
    return comp.sel(band=["red", "green", "blue", "nir"]).mean(dim="band").clip(0, 1)


def _has_coverage(comp):
    """True if the composite has any usable (finite) pixels over the AOI.

    A scene can be returned by the STAC search because its TILE FOOTPRINT bbox
    intersects the AOI, yet the AOI falls in that acquisition's diagonal nodata
    gap — the composite is then all-NaN. That must not be treated as a successful
    fetch, or we emit a blank (all-black) review package."""
    return bool(np.isfinite(comp.sel(band="red").values).any())


def _item_dates(items):
    """Acquisition dates ('YYYY-MM-DD') of the given STAC items, in item order.

    The review package puts these in the exported layer FILENAMES (and hence the
    QGIS layer names), so a layer says which day it was imaged without opening the
    metadata; items with no datetime are skipped rather than named 'None'."""
    return [i.datetime.strftime("%Y-%m-%d") for i in items if i.datetime is not None]


def _composite_result(pre_items, post_items, lat, lon, radius_km, sensor,
                      fallback_note=None, auto_window=False, dropped=None):
    """Composite the given pre/post items and derive the review products.

    Shared by the ranked search path and the manual-selection path so both produce
    the identical result dict. Returns None (caller falls back / reports
    no_imagery) when a requested composite has no usable pixels over the AOI.

    One side may be empty (a hand-picked one-sided run — see fetch_event). That
    side's composite and NDVI/NDSI come back None, and so do the three change
    rasters, which are differences and need both sides to exist.

    dropped: scenes the caller asked for but could not get (see fetch_event), as
    dicts(id, side, why); the corrupt scenes dropped here are added, and the result
    carries the list so the plugin can say which ticked scenes a Run left out."""
    dropped = list(dropped or [])

    def usable(items, side):
        """(composite, items) with any corrupt scene dropped (see CorruptSceneError);
        re-raises only when that leaves the side empty."""
        if not items:
            return None, items
        try:
            return _composite(items, lat, lon, radius_km, sensor), items
        except CorruptSceneError as e:
            keep = [i for i in items if i.id not in e.ids]
            print(f"    [{sensor}] !! {side}: dropped {len(e.ids)} scene(s) corrupt on "
                  f"Planetary Computer (bands wrapped to 8 bits): {', '.join(e.ids)}")
            if not keep:
                raise
            dropped.extend(dict(id=i, side=side, why="corrupt on Planetary Computer")
                           for i in e.ids)
            return _composite(keep, lat, lon, radius_km, sensor), keep

    pre, pre_items = usable(pre_items, "pre")
    post, post_items = usable(post_items, "post")
    for side, comp in (("pre", pre), ("post", post)):
        if comp is not None and not _has_coverage(comp):
            hint = " — try without --auto-window to composite more scenes" if auto_window else ""
            print(f"    [{sensor}] {side} scenes found but no usable pixels over "
                  f"the AOI (scene nodata gap){hint}")
            return None
    ndvi_pre = _ndvi(pre) if pre is not None else None
    ndvi_post = _ndvi(post) if post is not None else None
    bright_pre = _brightness(pre) if pre is not None else None
    bright_post = _brightness(post) if post is not None else None
    # NDSI is per-side; guarded on the SWIR bands so a SWIR-less composite still
    # returns a valid (SWIR-free) result.
    ndsi_pre = _ndsi(pre) if pre is not None and _has_swir(pre) else None
    ndsi_post = _ndsi(post) if post is not None and _has_swir(post) else None
    # change rasters — differences, so every one of them needs both sides
    both = pre is not None and post is not None
    dndvi = (ndvi_post - ndvi_pre).rename("dndvi") if both else None
    dbright = (bright_post - bright_pre).rename("dbright") if both else None
    dndsi = ((ndsi_post - ndsi_pre).rename("dndsi")
             if both and ndsi_pre is not None and ndsi_post is not None else None)
    return dict(pre=pre, post=post, ndvi_pre=ndvi_pre, ndvi_post=ndvi_post,
                dndvi=dndvi, bright_pre=bright_pre, bright_post=bright_post,
                dbright=dbright, ndsi_pre=ndsi_pre, ndsi_post=ndsi_post,
                dndsi=dndsi, sensor=sensor,
                pre_scenes=[i.id for i in pre_items],
                post_scenes=[i.id for i in post_items],
                pre_dates=_item_dates(pre_items),
                post_dates=_item_dates(post_items),
                fallback_note=fallback_note, dropped=dropped)


def fetch_event(lat, lon, radius_km, event_time: dt.datetime,
                pre_days=60, post_days=60, prefer="auto",
                workdir=None, auto_window=False, cloud_weight=0.5,
                max_cloud_pct=None, require_point=False, allow_test_quality=False,
                pre_ids=None, post_ids=None):
    """Returns dict with pre/post composites, ndvi_pre/post, dndvi, sensor, scene lists.

    prefer: 'auto' | 's2' | 'landsat'. 'auto' uses Sentinel-2 (~10 m) when the
    event is in the Sentinel-2 era (>= 2016) and falls back to Landsat (~30 m),
    otherwise Landsat. (PlanetScope now lives in the plugin's own PlanetScope tab,
    a separate Data/Orders/Tiles system, and is no longer part of this pipeline;
    workdir/require_point/allow_test_quality are accepted but unused here.)
    auto_window: if True, use only the single clear scene nearest the event on
    each side (tightest possible window) instead of compositing the whole window;
    pre_days/post_days then act as the maximum search range each side.
    cloud_weight: gap-days one will travel from the event date to avoid 1% cloud
    when ranking which scenes to composite (gap_days + cloud_weight * cloud_pct);
    a small weight keeps the composite close to the event date. Ignored when
    auto_window is set (that mode ranks by proximity only).
    max_cloud_pct: whole-scene/tile cloud-cover cap (0-100); None -> the source
    default. Scene-wide metric, so a higher cap recovers scenes clear over the AOI
    but cloudy elsewhere; the scenes it admits are composited as acquired (no
    per-pixel cloud masking — see _composite).
    require_point: PlanetScope only — require each scene to cover the exact
    epicentre (True) vs. merely overlap the AOI box (False, default). Passed
    through to planet_imagery.fetch_event; ignored by the STAC sources.
    allow_test_quality: PlanetScope only — also order 'test'-quality scenes, not
    just 'standard'. Passed through; the STAC sources have no quality filter.
    pre_ids/post_ids: hand-picked scene IDs to composite for each side, overriding
    the automatic ranking. Given EITHER or both, we composite exactly those scenes
    (Sentinel-2 OR Landsat — the streamable STAC sources) and skip PlanetScope and
    the windowed search entirely; `prefer` then only hints which collection to
    probe first. One side alone yields a one-sided result: that side's composite
    and indices, with the pre->post change rasters None (see _composite_result).

    Returns None (caller falls back / reports no_imagery) when no window has
    scenes OR when the chosen scenes composite to no usable pixels over the AOI
    (a scene-nodata gap) — never a blank composite.
    """
    # --- manual override: composite exactly the hand-picked scenes -------------
    # Either side alone is enough. A one-sided run is the honest answer when only
    # one side of the event has usable imagery (commonly a fresh event with no
    # pre-scene yet): it exports that side and skips the change rasters, instead of
    # refusing to run or quietly substituting a scene nobody picked.
    if pre_ids or post_ids:
        coll = _ids_collection(prefer, list(pre_ids or []) + list(post_ids or []))
        if coll is None:
            print("    [manual] none of the requested scene IDs were found on the "
                  "Planetary Computer (Sentinel-2 / Landsat)")
            return None
        sensor = "s2" if coll == "sentinel-2-l2a" else "landsat"
        pre_items = fetch_items_by_ids(coll, pre_ids) if pre_ids else []
        post_items = fetch_items_by_ids(coll, post_ids) if post_ids else []
        # only the sides that were ASKED for have to resolve
        if (pre_ids and not pre_items) or (post_ids and not post_items):
            print(f"    [manual] requested scene IDs not all found in {coll} "
                  f"({len(pre_items)} pre, {len(post_items)} post)")
            return None
        # A ticked ID the catalogue no longer returns (withdrawn, or reprocessed
        # under a new ID since the Search) used to vanish without a word whenever
        # another scene on its side resolved: the Run composited fewer dates than
        # were ticked and named its files by those, so they no longer matched the
        # rows you picked. Say which, and carry them to the plugin.
        dropped = [dict(id=i, side=side, why=f"not found in {coll}")
                   for side, ids, got in (("pre", pre_ids, pre_items),
                                          ("post", post_ids, post_items))
                   for i in (ids or []) if i not in {it.id for it in got}]
        for d in dropped:
            print(f"    [manual] !! {d['side']}: ticked scene {d['id']} {d['why']} — "
                  f"left out of this run")
        sides = " + ".join(f"{len(i)} {s}" for s, i in
                           (("pre", pre_items), ("post", post_items)) if i)
        print(f"    [manual] compositing {sides} hand-picked {sensor} scene(s)")
        if not pre_items or not post_items:
            print(f"    [manual] one-sided run ({'post' if post_items else 'pre'} "
                  f"only) — dNDVI / dNDSI / dBrightness need both sides and are "
                  f"skipped")
        return _composite_result(pre_items, post_items, lat, lon, radius_km, sensor,
                                 dropped=dropped)

    # PlanetScope has been split out of this pipeline into the plugin's dedicated
    # PlanetScope tab (its own Data/Orders/Tiles system). This module now handles
    # only the Planetary Computer STAC sources — Sentinel-2 and Landsat. A stray
    # prefer='planet' (there should be none) degrades to the S2->Landsat default.
    if prefer == "planet":
        print("    [imagery] prefer='planet' is not handled here anymore "
              "(PlanetScope lives in its own tab); using Sentinel-2 -> Landsat")
        prefer = "auto"

    use_s2 = prefer in ("auto", "s2") and event_time >= dt.datetime(2016, 1, 1)
    # sensors to try in order: the chosen optical source, then Landsat as a
    # fallback when 'auto'. This covers BOTH "no scenes found" and "scenes found
    # but their nodata gap falls over the AOI" (an all-NaN composite).
    first = "s2" if use_s2 else "landsat"
    candidates = [first] + (["landsat"] if prefer == "auto" and first == "s2" else [])

    pre0, pre1, post0, post1 = windows(event_time, pre_days, post_days)

    # default: blend ranking (gap + cloud_weight*cloud) keeps the composite near
    # the event date. auto_window instead picks the single nearest scene on each
    # side, among reasonably clear ones only (stricter cloud cap) so "nearest"
    # doesn't grab a clouded-over scene one day closer than a clear one.
    weight = None if auto_window else cloud_weight
    lim = 1 if auto_window else 6
    cloud = max_cloud_pct if max_cloud_pct is not None else (20 if auto_window else 60)

    for sensor in candidates:
        coll = "sentinel-2-l2a" if sensor == "s2" else "landsat-c2-l2"
        pre_items = search_scenes(lat, lon, radius_km, pre0, pre1, coll, event_time,
                                  max_cloud=cloud, limit=lim, cloud_weight=weight)
        post_items = search_scenes(lat, lon, radius_km, post0, post1, coll, event_time,
                                   max_cloud=cloud, limit=lim, cloud_weight=weight)
        if not pre_items or not post_items:
            continue
        try:
            res = _composite_result(pre_items, post_items, lat, lon, radius_km, sensor,
                                    fallback_note=None, auto_window=auto_window)
        except CorruptSceneError as e:
            # every ranked scene on one side is corrupt — as good as no scenes
            print(f"    [{sensor}] {e}")
            continue
        if res is not None:
            return res
        # scenes found but their nodata gap fell over the AOI — try the next sensor
    return None
