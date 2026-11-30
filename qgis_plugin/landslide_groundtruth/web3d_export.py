"""Export a self-contained WebGL "before/after" 3D viewer from the plugin.

The native QGIS 3D view re-textures the DEM every time the drape changes, so a
before/after flip always reloads tiles. This module writes a standalone HTML
file instead: a DEM mesh with BOTH images uploaded to the GPU as textures up
front, so flipping between them is a zero-cost texture swap — instant, with free
orbit, and no tile loading after the one-time export.

The file is fully self-contained (vanilla WebGL, no external libraries; terrain
and both textures embedded as data), so it opens offline in any browser.

`build_viewer_html(cfg)` is pure-stdlib (json/base64) so it can be unit-tested
without QGIS; the QGIS side (viewer3d_tab) renders the imagery + reads the DEM
and hands the encoded assets here.
"""
import base64
import json
import math
import struct

__all__ = ["build_viewer_html", "encode_heightfield", "map_graticule"]


def encode_heightfield(rows):
    """Pack a 2D elevation grid (list of rows, north-first) into base64 Float32.

    Returns (b64, ncols, nrows, zmin, zmax). NaN/None cells are carried as NaN;
    the viewer fills them flat. Kept dependency-free (no numpy) so the same code
    path works in tests and in QGIS."""
    nrows = len(rows)
    ncols = len(rows[0]) if nrows else 0
    flat = []
    zmin = float("inf")
    zmax = float("-inf")
    for r in rows:
        for v in r:
            if v is None:
                flat.append(float("nan"))
                continue
            fv = float(v)
            flat.append(fv)
            if fv == fv:                      # not NaN
                if fv < zmin:
                    zmin = fv
                if fv > zmax:
                    zmax = fv
    if zmin == float("inf"):
        zmin, zmax = 0.0, 0.0
    raw = struct.pack("<%df" % len(flat), *flat)
    return base64.b64encode(raw).decode("ascii"), ncols, nrows, zmin, zmax


def _signed_area(ring):
    a = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        a += x1 * y2 - x2 * y1
    return a * 0.5


def _in_tri(p, a, b, c):
    def cr(o, u, v):
        return (u[0] - o[0]) * (v[1] - o[1]) - (u[1] - o[1]) * (v[0] - o[0])
    d1, d2, d3 = cr(p, a, b), cr(p, b, c), cr(p, c, a)
    return not (((d1 < 0) or (d2 < 0) or (d3 < 0)) and
                ((d1 > 0) or (d2 > 0) or (d3 > 0)))


def triangulate_ring(ring):
    """Ear-clip a simple polygon ring ([[x,y], ...], not closed) into a flat list
    of triangles [[x,y],[x,y],[x,y], ...] (every 3 points = one triangle).

    Best-effort and dependency-free: handles convex and concave rings; ignores
    holes and self-intersections (bails with what it has). Returns [] if the ring
    is degenerate."""
    pts = [list(p) for p in ring]
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts.pop()
    n = len(pts)
    if n < 3:
        return []
    idx = list(range(n))
    if _signed_area(pts) < 0:                 # ensure CCW winding
        idx.reverse()
    tris = []
    guard = 0
    while len(idx) > 3 and guard < 20000:
        guard += 1
        m = len(idx)
        clipped = False
        for k in range(m):
            i0, i1, i2 = idx[(k - 1) % m], idx[k], idx[(k + 1) % m]
            a, b, c = pts[i0], pts[i1], pts[i2]
            if (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) <= 0:
                continue                       # reflex corner, not an ear
            if any(j not in (i0, i1, i2) and _in_tri(pts[j], a, b, c) for j in idx):
                continue                       # another vertex inside
            tris.extend((a, b, c))             # flat point list: every 3 = a tri
            del idx[k]
            clipped = True
            break
        if not clipped:
            break                              # non-simple ring; stop early
    if len(idx) == 3:
        tris.extend((pts[idx[0]], pts[idx[1]], pts[idx[2]]))
    return tris


def densify_ring(ring, step):
    """Insert points along each closed-ring edge so no segment exceeds `step`.

    Draping only samples the terrain at vertices, so a sparse ring's long edges
    cut straight across relief. Densifying makes the OUTLINE hug the surface."""
    n = len(ring)
    if n < 2 or step <= 0:
        return [list(p) for p in ring]
    out = []
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        out.append([a[0], a[1]])
        dx, dy = b[0] - a[0], b[1] - a[1]
        d = (dx * dx + dy * dy) ** 0.5
        if d > step:
            k = int(d // step)
            for j in range(1, k + 1):
                t = j * step / d
                if t < 1.0:
                    out.append([a[0] + dx * t, a[1] + dy * t])
    return out


def subdivide_tris(tris, step):
    """Longest-edge-bisect flat triangles until every edge <= `step`.

    `tris` is the flat [p0,p1,p2, p3,p4,p5, ...] list from triangulate_ring;
    returns the same flat format with more, smaller triangles. Once each vertex
    is draped onto the terrain, a fine fill CONFORMS to the surface instead of
    spanning flat sheets between the polygon's boundary vertices (which is what
    makes a draped polygon float over a valley)."""
    if step <= 0 or not tris:
        return tris
    s2 = step * step
    out = []
    stack = [(tris[i], tris[i + 1], tris[i + 2])
             for i in range(0, len(tris) - 2, 3)]
    guard = 0
    while stack and guard < 4000000:
        guard += 1
        a, b, c = stack.pop()
        ab = (a[0]-b[0])**2 + (a[1]-b[1])**2
        bc = (b[0]-c[0])**2 + (b[1]-c[1])**2
        ca = (c[0]-a[0])**2 + (c[1]-a[1])**2
        m = max(ab, bc, ca)
        if m <= s2:
            out.extend((a, b, c))
            continue
        if m == ab:
            mid = [(a[0]+b[0])*0.5, (a[1]+b[1])*0.5]
            stack.append((a, mid, c)); stack.append((mid, b, c))
        elif m == bc:
            mid = [(b[0]+c[0])*0.5, (b[1]+c[1])*0.5]
            stack.append((b, mid, a)); stack.append((mid, c, a))
        else:
            mid = [(c[0]+a[0])*0.5, (c[1]+a[1])*0.5]
            stack.append((c, mid, b)); stack.append((mid, a, b))
    return out


def _wrap180(d):
    return (d + 180.0) % 360.0 - 180.0


def _deg_step(lo, hi, min_lines=3):
    """The coarsest 1/2/5 x 10^n degree spacing with >= min_lines lines in [lo, hi].

    No 2.5: a quarter step needs one more decimal on every label ("151.075° W")
    for no more lines. The finest this can be is ~2.5x too many lines (7); the
    viewer thins the labels to fit and keeps the rest as minor ticks."""
    for e in range(2, -7, -1):
        for k in (5, 2, 1):
            s = k * 10.0 ** e
            if math.floor(hi / s + 1e-9) - math.ceil(lo / s - 1e-9) + 1 >= min_lines:
                return s
    return 1e-6


def _deg_dec(step):
    """Decimals a label at this spacing needs: 0.02 -> 2, 0.005 -> 3, 1 -> 0."""
    d = 0
    while d < 6 and abs(step * 10 ** d - round(step * 10 ** d)) > 1e-6:
        d += 1
    return d


def map_graticule(to_local, to_lonlat, width_m, height_m, min_lines=3, n=12):
    """Meridians and parallels across the map figure's panels, in scene metres.

    The map panels are labelled in degrees, like the location panel beside them,
    rather than in distance from a corner. A meridian is only a vertical line in
    the scene's own CRS by coincidence: at 151° W in UTM zone 5 it leans ~1.7°
    off grid north, so across a 4 km scene its x at the top and at the bottom
    differ by ~120 m. The viewer therefore finds where each of these polylines
    actually crosses the edge it labels, instead of assuming one longitude per
    column (or latitude per row).

    to_local(lon, lat) -> (x, y): metres east/north of the scene centre, the
    frame every other overlay in the viewer uses. to_lonlat is its inverse.
    Returns [{"axis": "lon"|"lat", "lab": "151.08° W", "pts": [[x, y], ...]}].
    """
    hw, hh = width_m / 2.0, height_m / 2.0
    if not (hw > 0 and hh > 0):
        return []
    lon_c, _ = to_lonlat(0.0, 0.0)
    lons, lats = [], []
    for i in range(n + 1):                     # the frame's edges, not just corners
        t = -1.0 + 2.0 * i / n
        for x, y in ((t * hw, -hh), (t * hw, hh), (-hw, t * hh), (hw, t * hh)):
            lo, la = to_lonlat(x, y)
            lons.append(lon_c + _wrap180(lo - lon_c))   # unwrapped across 180°
            lats.append(la)
    lon_lo, lon_hi, lat_lo, lat_hi = min(lons), max(lons), min(lats), max(lats)
    dlon = _deg_step(lon_lo, lon_hi, min_lines)
    dlat = _deg_step(lat_lo, lat_hi, min_lines)
    # run each line well past the frame so it certainly crosses it; the viewer clips
    plo, pla = (lon_hi - lon_lo) * 0.25, (lat_hi - lat_lo) * 0.25
    out = []

    def line(axis, lab, pts):
        out.append({"axis": axis, "lab": lab,
                    "pts": [[round(x, 1), round(y, 1)] for x, y in pts]})

    def label(v, pos, neg, dec):
        if abs(v) < 1e-9 or abs(abs(v) - 180.0) < 1e-9:
            return "%.*f°" % (dec, abs(v))     # the equator and the 0/180 meridians
        return "%.*f° %s" % (dec, abs(v), pos if v >= 0 else neg)

    k = int(math.ceil(lon_lo / dlon - 1e-9))
    while k * dlon <= lon_hi + 1e-9:
        v = k * dlon
        a, b = lat_lo - pla, lat_hi + pla
        line("lon", label(_wrap180(v), "E", "W", _deg_dec(dlon)),
             [to_local(_wrap180(v), a + (b - a) * i / n) for i in range(n + 1)])
        k += 1
    k = int(math.ceil(lat_lo / dlat - 1e-9))
    while k * dlat <= lat_hi + 1e-9:
        v = k * dlat
        if -90.0 < v < 90.0:
            a, b = lon_lo - plo, lon_hi + plo
            line("lat", label(v, "N", "S", _deg_dec(dlat)),
                 [to_local(_wrap180(a + (b - a) * i / n), v) for i in range(n + 1)])
        k += 1
    return out


def build_viewer_html(cfg):
    """Assemble the standalone viewer HTML from a config dict.

    Required cfg keys: title, before_label, after_label, ncols, nrows, width_m,
    height_m, zmin, zmax, exaggeration, elev_b64, before_uri, after_uri.
    before_uri/after_uri are full data: URIs for the two RGB textures."""
    # The index page reads this block instead of the payload below it: the same
    # few facts, but a few hundred bytes at the TOP of the file, so listing a
    # folder of 9 MB viewers costs one short read each instead of a scrape.
    meta = cfg.get("index_meta") or {}
    if meta:
        cfg = dict(cfg)
        del cfg["index_meta"]          # not duplicated into the payload
    payload = json.dumps(cfg, separators=(",", ":"))
    # payload is embedded in a <script type=application/json>; base64 + numbers
    # only, so the sole thing that could break out is a literal </script>.
    payload = payload.replace("</", "<\\/")
    return (
        _HTML_HEAD
        + _escape_title(cfg.get("title", "3D before / after"))
        + "</title>\n"
        + (_meta_script(meta) if meta else "")
        + _HTML_MID
        + payload
        + _HTML_SCRIPT_OPEN
        + _VIEWER_JS
        + _HTML_TAIL
    )


# Kept here rather than imported from web3d_index, which reads it back: this
# module is imported top-level by some tests, so it must stay relative-import
# free. The two ends are bound by a round-trip check in test_web3d_index.
_META_ID = "l3d-meta"


def _meta_script(meta):
    """The <head> block the folder's index.html reads instead of the payload."""
    payload = json.dumps(meta, separators=(",", ":")).replace("</", "<\\/")
    return '<script type="application/json" id="%s">%s</script>\n' % (_META_ID, payload)


def _escape_title(t):
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


_HTML_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>"""

_HTML_MID = """
<style>
  :root { color-scheme: dark; }
  html, body { margin: 0; height: 100%; background: #0b0e13; overflow: hidden;
               font-family: -apple-system, Segoe UI, Roboto, sans-serif; }
  #gl { display: block; width: 100vw; height: 100vh; touch-action: none; cursor: grab; }
  #gl:active { cursor: grabbing; }
  #hud { position: fixed; left: 12px; top: 12px; display: flex; gap: 8px;
         align-items: center; }
  .btn { appearance: none; border: 1px solid #33405a; background: #161c27;
         color: #dfe6f2; padding: 8px 14px; border-radius: 8px; font-size: 14px;
         font-weight: 600; cursor: pointer; user-select: none; }
  .btn.active { background: #2d6cdf; border-color: #2d6cdf; color: #fff; }
  .btn:disabled { opacity: .45; cursor: default; }
  /* the back-link is navigation, not a control: quieter than the flip
     buttons so it never reads as the primary action. */
  .btn.ghost { background: transparent; color: #aeb9cc; font-weight: 500;
               text-decoration: none; padding: 8px 10px; }
  .btn.ghost:hover { color: #dfe6f2; border-color: #4a5a7a; }
  #tag { position: fixed; left: 12px; bottom: 12px; color: #aeb9cc;
         font-size: 13px; background: rgba(11,14,19,.6); padding: 6px 10px;
         border-radius: 6px; max-width: 60vw; }
  #help { position: fixed; right: 12px; bottom: 12px; color: #8593a8;
          font-size: 12px; text-align: right; line-height: 1.5; }
  #err { position: fixed; inset: 0; display: none; place-items: center;
         color: #ffb4b4; font-size: 15px; padding: 24px; text-align: center; }
  kbd { background: #202836; border: 1px solid #33405a; border-radius: 4px;
        padding: 1px 6px; font-size: 11px; }
  #labels { position: absolute; inset: 0; pointer-events: none; overflow: hidden; }
  .lbl { position: absolute; transform: translate(-50%, -150%);
         background: rgba(11,14,19,.74); color: #f2f5fb;
         border: 1px solid #99a; border-left-width: 3px; border-radius: 4px;
         padding: 1px 6px; font-size: 12px; font-weight: 600; white-space: nowrap; }
  #layers { position: fixed; right: 12px; top: 12px; max-height: 42vh;
            overflow: auto; background: rgba(11,14,19,.72);
            border: 1px solid #33405a; border-radius: 8px; padding: 8px 10px;
            font-size: 13px; }
  .lyr-title { color: #aeb9cc; font-weight: 600; margin-bottom: 4px; }
  .lyr-row { display: flex; align-items: center; gap: 6px; color: #dfe6f2;
             cursor: pointer; padding: 2px 0; }
  .lyr-sw { width: 12px; height: 12px; border-radius: 3px; display: inline-block; }
  #exportModal { position: fixed; inset: 0; z-index: 50; padding: 18px; gap: 12px;
                 background: rgba(0,0,0,.9); display: flex; flex-direction: column;
                 align-items: center; justify-content: center; }
  #exportModal img { max-width: 96vw; max-height: 82vh; border: 1px solid #333;
                     background: #0b0e13; }
  .exp-bar { display: flex; gap: 10px; }
  .exp-bar a.btn { text-decoration: none; }
  /* narrow screens / phones: keep the four corner overlays from colliding, and
     grow the tap targets. HUD stays a single row at top; the legend drops below
     it; the tag + help stack at the bottom instead of overlapping left/right. */
  @media (max-width: 700px) {
    #hud { left: 8px; top: 8px; gap: 6px; }
    .btn { padding: 10px 12px; font-size: 13px; }
    #layers { top: 56px; right: 8px; max-height: 34vh; font-size: 12px; }
    .lyr-row { padding: 6px 0; }
    .lyr-sw { width: 16px; height: 16px; }
    #tag { left: 8px; right: 8px; bottom: 8px; max-width: none; }
    #help { left: 8px; right: 8px; bottom: 42px; text-align: center; }
  }
</style>
</head>
<body>
<canvas id="gl"></canvas>
<div id="labels"></div>
<div id="layers"></div>
<div id="hud">
  <a id="indexLink" class="btn ghost" href="index.html"
     title="All exported 3D viewers in this folder">← All events</a>
  <button id="beforeBtn" class="btn active">◀ Before</button>
  <button id="afterBtn" class="btn">After ▶</button>
  <button id="exportBtn" class="btn">⬇ Export 3D figure</button>
  <button id="exportMapBtn" class="btn">⬇ Export map figure</button>
  <button id="csvBtn" class="btn">⬇ Export metadata CSV</button>
</div>
<div id="tag"></div>
<div id="help">
  left-drag orbit · middle/right/shift-drag pan · scroll zoom<br>
  <kbd>Space</kbd> flip · <kbd>B</kbd> before · <kbd>A</kbd> after
</div>
<div id="err"></div>
<script id="cfg" type="application/json">"""

_HTML_SCRIPT_OPEN = """</script>
<script>
"""

_HTML_TAIL = """
</script>
</body>
</html>
"""


# ---- the viewer: vanilla WebGL, no libraries. Kept as a static string (no
# ---- interpolation) so there is nothing to escape; all data arrives via #cfg.
_VIEWER_JS = r'''
(function () {
  "use strict";
  function fail(msg) {
    var e = document.getElementById("err");
    e.style.display = "grid";
    e.textContent = msg;
  }
  var CFG;
  try { CFG = JSON.parse(document.getElementById("cfg").textContent); }
  catch (ex) { return fail("Could not read scene data: " + ex); }

  // ---------- metadata CSV: the figure's scenes, plus every SAR scene ----------
  // CFG.scene_csv is built by the plugin at export time (scene_manifest.py): one
  // CSV, <event date>_remote_sensing.csv, six columns, rows grouped by mission. Wired
  // before WebGL starts, so the table still saves where the 3D view cannot run.
  (function () {
    var b = document.getElementById("csvBtn"), S = CFG.scene_csv;
    if (!S || !S.n || !S.csv) {
      b.disabled = true;
      b.title = S ? "None of the figure's layers was a downloaded scene, and the project had no SAR, when this viewer was exported."
                  : "This viewer was exported without a scene list.";
      return;
    }
    b.title = S.n + " scene" + (S.n === 1 ? "" : "s") + " (" + S.tables.join(", ") +
              "): event, before / after, acquisition time, scene ID, archive, dataset";
    b.onclick = function () {
      // The BOM is for Excel, which otherwise reads this UTF-8 as Latin-1.
      var blob = new Blob(["\ufeff" + S.csv], {type: "text/csv;charset=utf-8"});
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob); a.download = S.name || "remote_sensing.csv";
      document.body.appendChild(a); a.click();
      setTimeout(function () { document.body.removeChild(a); URL.revokeObjectURL(a.href); }, 1500);
    };
  })();

  var canvas = document.getElementById("gl");
  var glopt = { preserveDrawingBuffer: true, antialias: true };
  var gl = canvas.getContext("webgl", glopt) ||
           canvas.getContext("experimental-webgl", glopt);
  if (!gl) return fail("WebGL is not available in this browser.");

  // ---------- tiny mat4 (column-major) ----------
  function mIdent() { return [1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1]; }
  function mMul(a, b) {
    var o = new Array(16);
    for (var c = 0; c < 4; c++) for (var r = 0; r < 4; r++) {
      o[c*4+r] = a[0*4+r]*b[c*4+0] + a[1*4+r]*b[c*4+1] +
                 a[2*4+r]*b[c*4+2] + a[3*4+r]*b[c*4+3];
    }
    return o;
  }
  function mPersp(fovy, asp, near, far) {
    var f = 1 / Math.tan(fovy / 2), nf = 1 / (near - far);
    return [f/asp,0,0,0, 0,f,0,0, 0,0,(far+near)*nf,-1, 0,0,2*far*near*nf,0];
  }
  function sub(a,b){return [a[0]-b[0],a[1]-b[1],a[2]-b[2]];}
  function cross(a,b){return [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]];}
  function norm(a){var l=Math.hypot(a[0],a[1],a[2])||1;return [a[0]/l,a[1]/l,a[2]/l];}
  function dot(a,b){return a[0]*b[0]+a[1]*b[1]+a[2]*b[2];}
  function mLookAt(eye, center, up) {
    var z = norm(sub(eye, center));
    var x = norm(cross(up, z));
    var y = cross(z, x);
    return [ x[0],y[0],z[0],0,  x[1],y[1],z[1],0,  x[2],y[2],z[2],0,
             -dot(x,eye),-dot(y,eye),-dot(z,eye),1 ];
  }

  // ---------- decode elevation ----------
  function b64Floats(b64) {
    var bin = atob(b64), n = bin.length, u = new Uint8Array(n);
    for (var i = 0; i < n; i++) u[i] = bin.charCodeAt(i);
    return new Float32Array(u.buffer);
  }
  var NC = CFG.ncols|0, NR = CFG.nrows|0;
  var elev = b64Floats(CFG.elev_b64);
  if (elev.length < NC*NR) return fail("Elevation data is incomplete.");
  var W = +CFG.width_m, H = +CFG.height_m;
  var zmin = +CFG.zmin, zmax = +CFG.zmax;
  var zmid = (zmin + zmax) / 2;
  var exag = +CFG.exaggeration || 1;

  // fill NaN cells with zmid so the mesh stays continuous
  function z(i, j) {
    var v = elev[j*NC + i];
    return (v === v) ? v : zmid;
  }

  // ---------- build mesh (positions / uv / normals / indices) ----------
  var nv = NC * NR;
  var pos = new Float32Array(nv*3);
  var uv = new Float32Array(nv*2);
  var nrm = new Float32Array(nv*3);
  var dx = W/(NC-1 || 1), dy = H/(NR-1 || 1);
  for (var j = 0; j < NR; j++) {
    for (var i = 0; i < NC; i++) {
      var k = j*NC + i;
      var x = -W/2 + i*dx;                 // east
      var yy = H/2 - j*dy;                 // north (row 0 = north)
      var zz = (z(i,j) - zmid) * exag;
      pos[k*3] = x; pos[k*3+1] = yy; pos[k*3+2] = zz;
      uv[k*2] = i/(NC-1 || 1); uv[k*2+1] = j/(NR-1 || 1);
      // normal from central differences on the exaggerated surface
      var zl = (z(Math.max(i-1,0),j)-zmid)*exag, zr = (z(Math.min(i+1,NC-1),j)-zmid)*exag;
      var zd = (z(i,Math.max(j-1,0))-zmid)*exag, zu = (z(i,Math.min(j+1,NR-1))-zmid)*exag;
      var n = norm([-(zr-zl)/(2*dx), (zu-zd)/(2*dy), 1]);
      nrm[k*3] = n[0]; nrm[k*3+1] = n[1]; nrm[k*3+2] = n[2];
    }
  }
  var nCells = (NC-1)*(NR-1);
  var idx = (nv > 65535) ? new Uint32Array(nCells*6) : new Uint16Array(nCells*6);
  if (nv > 65535 && !gl.getExtension("OES_element_index_uint")) {
    return fail("Terrain grid too large for this browser (no 32-bit indices).");
  }
  var p = 0;
  for (var j2 = 0; j2 < NR-1; j2++) {
    for (var i2 = 0; i2 < NC-1; i2++) {
      var a = j2*NC + i2, b = a+1, c = a+NC, d = c+1;
      idx[p++]=a; idx[p++]=c; idx[p++]=b;
      idx[p++]=b; idx[p++]=c; idx[p++]=d;
    }
  }

  // ---------- shaders ----------
  function sh(type, src) {
    var s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS))
      throw new Error(gl.getShaderInfoLog(s));
    return s;
  }
  var VS =
    "attribute vec3 aPos; attribute vec2 aUV; attribute vec3 aNrm;" +
    "uniform mat4 uMVP; varying vec2 vUV; varying vec3 vN;" +
    "void main(){ vUV=aUV; vN=aNrm; gl_Position=uMVP*vec4(aPos,1.0); }";
  var FS =
    "precision mediump float; varying vec2 vUV; varying vec3 vN;" +
    "uniform sampler2D uTex; uniform vec3 uLight;" +
    "void main(){ vec3 n=normalize(vN); float d=max(dot(n,normalize(uLight)),0.0);" +
    "vec3 c=texture2D(uTex,vUV).rgb; gl_FragColor=vec4(c*(0.55+0.6*d),1.0); }";
  var prog;
  try {
    prog = gl.createProgram();
    gl.attachShader(prog, sh(gl.VERTEX_SHADER, VS));
    gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, FS));
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS))
      throw new Error(gl.getProgramInfoLog(prog));
  } catch (ex) { return fail("Shader error: " + ex.message); }
  gl.useProgram(prog);

  function buf(data, target) {
    var b = gl.createBuffer();
    gl.bindBuffer(target, b); gl.bufferData(target, data, gl.STATIC_DRAW);
    return b;
  }
  var aPos = gl.getAttribLocation(prog, "aPos");
  var aUV  = gl.getAttribLocation(prog, "aUV");
  var aNrm = gl.getAttribLocation(prog, "aNrm");
  var posB = buf(pos, gl.ARRAY_BUFFER);
  var uvB  = buf(uv,  gl.ARRAY_BUFFER);
  var nrmB = buf(nrm, gl.ARRAY_BUFFER);
  var idxB = buf(idx, gl.ELEMENT_ARRAY_BUFFER);
  var uMVP = gl.getUniformLocation(prog, "uMVP");
  var uLight = gl.getUniformLocation(prog, "uLight");
  var uTex = gl.getUniformLocation(prog, "uTex");

  // ---------- polygon overlays (draped on the terrain) ----------
  var oprog;
  try {
    oprog = gl.createProgram();
    gl.attachShader(oprog, sh(gl.VERTEX_SHADER,
      "attribute vec3 aPos; uniform mat4 uMVP; uniform float uPtSize; uniform vec2 uOffset;" +
      "void main(){ gl_Position = uMVP*vec4(aPos,1.0);" +
      "  gl_Position.xy += uOffset*gl_Position.w;" +   // screen-space nudge (line casing)
      "  gl_PointSize = uPtSize; }"));
    gl.attachShader(oprog, sh(gl.FRAGMENT_SHADER,
      "precision mediump float; uniform vec4 uColor; uniform float uPoint;" +
      "void main(){" +
      // uPoint>0.5: shape the point sprite as an upward triangle (a peak glyph)
      "  if (uPoint > 0.5 && abs(gl_PointCoord.x - 0.5) > 0.5*gl_PointCoord.y) discard;" +
      "  gl_FragColor = uColor; }"));
    gl.linkProgram(oprog);
    if (!gl.getProgramParameter(oprog, gl.LINK_STATUS)) oprog = null;
  } catch (ex) { oprog = null; }
  var oPos = oprog ? gl.getAttribLocation(oprog, "aPos") : -1;
  var oMVP = oprog ? gl.getUniformLocation(oprog, "uMVP") : null;
  var oColor = oprog ? gl.getUniformLocation(oprog, "uColor") : null;
  var oPtSize = oprog ? gl.getUniformLocation(oprog, "uPtSize") : null;
  var oPoint = oprog ? gl.getUniformLocation(oprog, "uPoint") : null;
  var oOffset = oprog ? gl.getUniformLocation(oprog, "uOffset") : null;

  // bilinear terrain height (in mesh Z space) at a mesh-local (x,y)
  function sampleZ(mx, my) {
    var gi = (mx + W/2)/dx, gj = (H/2 - my)/dy;
    gi = Math.max(0, Math.min(NC-1, gi)); gj = Math.max(0, Math.min(NR-1, gj));
    var i0 = Math.floor(gi), j0 = Math.floor(gj);
    var i1 = Math.min(NC-1, i0+1), j1 = Math.min(NR-1, j0+1);
    var fx = gi-i0, fy = gj-j0;
    function e(i,j){ var v = elev[j*NC+i]; return (v===v) ? v : zmid; }
    var z = e(i0,j0)*(1-fx)*(1-fy) + e(i1,j0)*fx*(1-fy) +
            e(i0,j1)*(1-fx)*fy + e(i1,j1)*fx*fy;
    return (z - zmid)*exag;
  }

  // multiply column-major mat4 by vec4 (to project label anchors to the screen)
  function mVec(m, v) {
    return [ m[0]*v[0]+m[4]*v[1]+m[8]*v[2]+m[12]*v[3],
             m[1]*v[0]+m[5]*v[1]+m[9]*v[2]+m[13]*v[3],
             m[2]*v[0]+m[6]*v[1]+m[10]*v[2]+m[14]*v[3],
             m[3]*v[0]+m[7]*v[1]+m[11]*v[2]+m[15]*v[3] ];
  }

  // build draw-ops for every overlay, draping each vertex onto the terrain:
  // polygons (translucent fill + outline), lines (polylines), points (a triangle
  // marker atop a short pole, plus an HTML label). Each op is tagged with its
  // layer name so the on-screen panel can toggle whole layers.
  var overlays = [], labelItems = [], vis = {}, layerMeta = [];
  function regLayer(name, color) {
    if (name && !(name in vis)) { vis[name] = true; layerMeta.push({name: name, color: color}); }
  }
  var lift = Math.max(0.4, (zmax - zmin)*exag*0.0025);   // tiny z-fight offset
  var poleH = Math.max(4, (zmax - zmin)*exag*0.06);
  function drape(list, liftMul) {
    var a = new Float32Array(list.length*3);
    for (var i=0;i<list.length;i++){ var p=list[i];
      a[i*3]=p[0]; a[i*3+1]=p[1]; a[i*3+2]=sampleZ(p[0],p[1])+lift*liftMul; }
    return a;
  }
  function op(arr, n, mode, color, alpha, noDepth, layer) {
    if (n > 0) overlays.push({ buf: buf(arr, gl.ARRAY_BUFFER), n: n, mode: mode,
      color: color, alpha: (alpha == null ? 1 : alpha), noDepth: !!noDepth,
      layer: layer });
  }
  // Line weights, in px at the figure's panel height (figPanelSize().pxH, the
  // 2x-supersampled slide cell), scaled to whatever is rendering -- live view,
  // figure panel, orbit GIF -- so a line reads the same weight in all of them.
  // WebGL draws lines 1 px wide whatever lineWidth says, so renderScene builds
  // the weight by redrawing at a disc of screen-space offsets (lineDisc).
  // outline: every polygon ring; line: centerlines; casing: the white halo a
  // line gets beyond its core.
  var LINE_W = { outline: 2.6, line: 1.95, casing: 1.3 };
  // planar area of a ring ([[x,y], ...]) -- used only to order fills + outlines
  function ringArea(r){ var s=0; for (var i=0;i<r.length;i++){
    var u=r[i], v=r[(i+1)%r.length]; s+=u[0]*v[1]-v[0]*u[1]; } return Math.abs(s)/2; }
  (CFG.polys || []).forEach(function (P) {
    // mirror the QGIS symbol: fill colour + outline colour are independent, and an
    // outline-only symbol (fill===false) draws just the ring — no translucent fill.
    var fc = P.color || [255, 80, 80];                 // fill colour
    var lc = P.line_color || fc;                       // outline colour
    var hasFill = (P.fill !== false);                  // false => outline-only in QGIS
    var hasLine = (P.outline !== false);
    var fa = (P.fill_alpha != null) ? P.fill_alpha : 0.55;
    regLayer(P.name, hasFill ? fc : lc);               // legend swatch = what's drawn
    (P.rings || []).forEach(function (R) {
      var tris = R.tris || [], out = R.outline || [], area = ringArea(out);
      if (hasFill && tris.length >= 3) {
        op(drape(tris, 1.0), tris.length, gl.TRIANGLES, fc, fa, true, P.name);
        overlays[overlays.length-1].area = area;   // for draw ordering
      }
      if (hasLine && out.length >= 2) {
        op(drape(out, 1.4), out.length, gl.LINE_LOOP, lc, 1.0, false, P.name);
        overlays[overlays.length-1].area = area;
        overlays[overlays.length-1].weight = LINE_W.outline;
      }
    });
  });
  // A line is draped at ~half the mesh spacing, not just at its own vertices:
  // a centerline's few, long straight segments cut under convex terrain between
  // vertices and the depth test hid whole stretches of the runout. Collinear
  // points only, so landslideMetrics (which reads CFG.lines) is unchanged.
  function densifyPath(pa, step) {
    var out = [pa[0]];
    for (var i = 1; i < pa.length; i++) {
      var a = pa[i-1], b = pa[i];
      var n = Math.max(1, Math.ceil(Math.hypot(b[0]-a[0], b[1]-a[1]) / step));
      for (var k = 1; k <= n; k++) out.push([a[0] + (b[0]-a[0])*k/n, a[1] + (b[1]-a[1])*k/n]);
    }
    return out;
  }
  (CFG.lines || []).forEach(function (L) {
    var c = L.color || [90, 190, 255]; regLayer(L.name, c);
    (L.paths || []).forEach(function (path) {
      if (path.length >= 2) {
        var dp = densifyPath(path, 0.5*Math.min(dx, dy));
        op(drape(dp, 1.4), dp.length, gl.LINE_STRIP, c, 1.0, false, L.name);
        overlays[overlays.length-1].casing = true;   // white halo -> readable on any terrain
        overlays[overlays.length-1].weight = LINE_W.line;
      }
    });
  });
  var labelsEl = document.getElementById("labels");
  (CFG.points || []).forEach(function (PT) {
    var c = PT.color || [255, 220, 60]; regLayer(PT.name, c);
    var coords = PT.coords || [], labels = PT.labels || [];
    if (!coords.length) return;
    var poles = new Float32Array(coords.length * 6);
    var marks = new Float32Array(coords.length * 3);
    for (var i=0;i<coords.length;i++){ var p=coords[i];
      var zb = sampleZ(p[0], p[1]) + lift, zt = zb + poleH;
      poles[i*6]=p[0]; poles[i*6+1]=p[1]; poles[i*6+2]=zb;
      poles[i*6+3]=p[0]; poles[i*6+4]=p[1]; poles[i*6+5]=zt;
      marks[i*3]=p[0]; marks[i*3+1]=p[1]; marks[i*3+2]=zt;
      var txt = labels[i];
      if (txt) {
        var el = document.createElement("div");
        el.className = "lbl"; el.textContent = txt;
        el.style.borderLeftColor = "rgb("+c[0]+","+c[1]+","+c[2]+")";
        labelsEl.appendChild(el);
        labelItems.push({ x: p[0], y: p[1], el: el, layer: PT.name });
      }
    }
    op(poles, coords.length*2, gl.LINES, c, 1.0, false, PT.name);
    op(marks, coords.length, gl.POINTS, c, 1.0, false, PT.name);
  });

  // Paint order, bottom to top (drawMapOverlays uses the same):
  //   polygon fills, largest first -- a source zone nested in the total area
  //     stays visible instead of being buried under the bigger fill;
  //   lines -- the centerline, so it runs UNDER the outlines;
  //   polygon outlines, largest first -- total area, then source area on top;
  //   point markers.
  // Overlays write no depth (see draw), so this order -- not a near-tie in depth
  // between two draped lines -- decides which overlay crosses over which, while
  // the terrain still hides anything behind a ridge.
  function paintRank(o) {
    if (o.mode === gl.TRIANGLES && o.noDepth) return 0;
    if (o.mode === gl.LINE_STRIP) return 1;
    if (o.mode === gl.LINE_LOOP) return 2;
    return 3;
  }
  overlays.sort(function (a, b) {          // stable: ties keep insertion order
    var ka = paintRank(a), kb = paintRank(b);
    if (ka !== kb) return ka - kb;
    return (b.area || 0) - (a.area || 0);
  });

  (function buildLayersPanel() {
    var panel = document.getElementById("layers");
    if (!layerMeta.length) { panel.style.display = "none"; return; }
    var title = document.createElement("div");
    title.className = "lyr-title"; title.textContent = "Overlays";
    panel.appendChild(title);
    layerMeta.forEach(function (m) {
      var row = document.createElement("label"); row.className = "lyr-row";
      var cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = true;
      cb.onchange = function () { vis[m.name] = cb.checked; draw(); };
      var sw = document.createElement("span"); sw.className = "lyr-sw";
      sw.style.background = "rgb("+m.color[0]+","+m.color[1]+","+m.color[2]+")";
      var tx = document.createElement("span"); tx.textContent = m.name;
      row.appendChild(cb); row.appendChild(sw); row.appendChild(tx);
      panel.appendChild(row);
    });
  })();

  // ---------- textures (both preloaded on the GPU) ----------
  function makeTex() {
    var t = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, t);
    // 1x1 grey placeholder until the image decodes
    gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,1,1,0,gl.RGBA,gl.UNSIGNED_BYTE,
                  new Uint8Array([90,90,90,255]));
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    return t;
  }
  var texes = [makeTex(), makeTex()];
  var srcImgs = [null, null];      // the decoded HTMLImageElements, kept for the map view
  var loaded = 0;
  function load(uri, slot) {
    var img = new Image();
    img.onload = function () {
      srcImgs[slot] = img;         // plan-view source for the 2D map figure
      gl.bindTexture(gl.TEXTURE_2D, texes[slot]);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,img);
      loaded++; draw();
    };
    img.onerror = function () { fail("Could not decode the " +
      (slot ? "after" : "before") + " image."); };
    img.src = uri;
  }
  load(CFG.before_uri, 0);
  load(CFG.after_uri, 1);

  // Esri World Imagery for the location panel, baked in at export time (a
  // same-origin data: URI, so the page still opens offline and the figure's
  // toDataURL stays untainted). Optional: absent on installs with no network at
  // export, in which case locatorPanel keeps its flat vector backdrop.
  var locBasemap = null;
  (function () {
    var u = CFG.locator && CFG.locator.basemap;
    if (!u) return;
    var im = new Image();
    im.onload = function () { locBasemap = im; };
    im.src = u;
  })();

  // ---------- camera (orbit, Z-up) ----------
  var span = Math.max(W, H);
  var cam = { az: -0.6, el: 0.75, dist: span*1.1,
              tgt: [0,0,0] };
  autoOrient();   // smart default facing (user can orbit freely from here)
  fitView();      // frame the whole box on load — no clipped corners
  function eyePos() {
    var ce = Math.cos(cam.el), se = Math.sin(cam.el);
    return [ cam.tgt[0] + cam.dist*ce*Math.cos(cam.az),
             cam.tgt[1] + cam.dist*ce*Math.sin(cam.az),
             cam.tgt[2] + cam.dist*se ];
  }

  // ---------- interaction (mouse + multitouch) ----------
  var drag = null;             // single-pointer orbit/pan (mouse or one finger)
  var ptrs = {};               // all active pointers, by id -> {x,y}
  var pinch = null;            // two-finger state: finger spread + midpoint
  function panBy(ddx, ddy) {
    // planar pan (inverted: the terrain follows the cursor). Move the look-at
    // target opposite the drag in the ground plane — screen-right maps to
    // (sin az, -cos az); screen-up (drag toward viewer) to (cos az, sin az).
    var ce = Math.cos(cam.az), se = Math.sin(cam.az), k = cam.dist / 700;
    cam.tgt[0] += se*ddx*k;  cam.tgt[1] -= ce*ddx*k;
    cam.tgt[0] -= ce*ddy*k;  cam.tgt[1] -= se*ddy*k;
  }
  canvas.addEventListener("pointerdown", function (e) {
    if (e.button === 1) e.preventDefault();     // middle: suppress autoscroll
    ptrs[e.pointerId] = { x: e.clientX, y: e.clientY };
    canvas.setPointerCapture(e.pointerId);
    var ids = Object.keys(ptrs);
    if (ids.length === 2) {                      // second finger down: begin pinch
      var a = ptrs[ids[0]], b = ptrs[ids[1]];
      pinch = { d: Math.hypot(a.x-b.x, a.y-b.y) || 1,
                cx: (a.x+b.x)/2, cy: (a.y+b.y)/2 };
      drag = null;
    } else {
      // middle OR right OR shift+left = pan; plain left / one finger = orbit
      drag = { x: e.clientX, y: e.clientY,
               pan: e.shiftKey || e.button === 1 || e.button === 2 };
    }
  });
  canvas.addEventListener("pointermove", function (e) {
    if (!(e.pointerId in ptrs)) return;
    ptrs[e.pointerId].x = e.clientX; ptrs[e.pointerId].y = e.clientY;
    var ids = Object.keys(ptrs);
    if (ids.length >= 2 && pinch) {              // pinch-zoom + two-finger pan
      var a = ptrs[ids[0]], b = ptrs[ids[1]];
      var nd = Math.hypot(a.x-b.x, a.y-b.y) || 1;
      var ncx = (a.x+b.x)/2, ncy = (a.y+b.y)/2;
      cam.dist *= pinch.d / nd;
      cam.dist = Math.max(span*0.15, Math.min(span*6, cam.dist));
      panBy(ncx - pinch.cx, ncy - pinch.cy);
      pinch.d = nd; pinch.cx = ncx; pinch.cy = ncy;
      draw(); return;
    }
    if (!drag) return;
    var ddx = e.clientX - drag.x, ddy = e.clientY - drag.y;
    drag.x = e.clientX; drag.y = e.clientY;
    if (drag.pan) { panBy(ddx, ddy); }
    else {
      cam.az -= ddx*0.006;
      cam.el += ddy*0.006;
      cam.el = Math.max(0.08, Math.min(1.5, cam.el));
    }
    draw();
  });
  function endPtr(e) {
    delete ptrs[e.pointerId];
    try { canvas.releasePointerCapture(e.pointerId); } catch (_) {}
    if (Object.keys(ptrs).length < 2) pinch = null;   // fall back to orbit
    drag = null;
  }
  canvas.addEventListener("pointerup", endPtr);
  canvas.addEventListener("pointercancel", endPtr);
  canvas.addEventListener("contextmenu", function (e) { e.preventDefault(); });
  canvas.addEventListener("wheel", function (e) {
    e.preventDefault();
    cam.dist *= Math.exp((e.deltaY > 0 ? 1 : -1) * 0.12);
    cam.dist = Math.max(span*0.15, Math.min(span*6, cam.dist));
    draw();
  }, { passive: false });

  // ---------- flip ----------
  var active = 0;
  var bBtn = document.getElementById("beforeBtn");
  var aBtn = document.getElementById("afterBtn");
  var tag = document.getElementById("tag");
  // "…_2026-08-01_…" -> "1 Aug 2026"; falls back to the raw label if no date is found.
  function prettyDate(s) {
    var m = /(\d{4})-(\d{2})-(\d{2})/.exec(s || "");
    if (!m) return s || "";
    var MO = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
    return (+m[3]) + " " + MO[+m[2]-1] + " " + m[1];
  }
  function setSide(s) {
    active = s;
    bBtn.classList.toggle("active", s === 0);
    aBtn.classList.toggle("active", s === 1);
    tag.textContent = (s === 0 ? "Before · " + prettyDate(CFG.before_date || CFG.before_label)
                               : "After · "  + prettyDate(CFG.after_date || CFG.after_label));
    draw();
  }
  // touch devices have no mouse buttons or keyboard: show gesture hints instead
  if (window.matchMedia && window.matchMedia("(pointer: coarse)").matches) {
    var helpEl = document.getElementById("help");
    if (helpEl) helpEl.textContent = "drag to orbit · pinch to zoom · two-finger drag to pan";
  }
  bBtn.onclick = function () { setSide(0); };
  aBtn.onclick = function () { setSide(1); };
  window.addEventListener("keydown", function (e) {
    if (e.code === "Space") { e.preventDefault(); setSide(1 - active); }
    else if (e.key === "b" || e.key === "B") setSide(0);
    else if (e.key === "a" || e.key === "A") setSide(1);
  });

  // ---------- draw ----------
  function resize() {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var w = Math.floor(canvas.clientWidth*dpr), h = Math.floor(canvas.clientHeight*dpr);
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    gl.viewport(0, 0, canvas.width, canvas.height);
  }
  gl.enable(gl.DEPTH_TEST);
  gl.clearColor(0.043, 0.055, 0.075, 1);
  var scheduled = false, lastMVP = null;

  // Redraw the bound overlay at a disc of screen-space offsets of radius R px
  // (rings ~0.65 px apart, 16 directions each): a solid line ~2R px wide.
  function lineDisc(o, R) {
    var nr = Math.ceil(R/0.65), W = Math.max(1, canvas.width), H = Math.max(1, canvas.height);
    for (var k = 1; k <= nr; k++) for (var t = 0; t < 16; t++) {
      var r = R*k/nr, a = t*Math.PI/8;
      gl.uniform2f(oOffset, 2*r*Math.cos(a)/W, 2*r*Math.sin(a)/H);
      gl.drawArrays(o.mode, 0, o.n);
    }
    gl.uniform2f(oOffset, 0, 0);
  }
  // synchronous GL render (also used per-panel by the figure export); returns mvp
  function renderScene(skipResize) {
    if (!skipResize) resize();
    var asp = canvas.width / Math.max(1, canvas.height);
    var far = cam.dist*4 + span*2 + (zmax - zmin)*exag*4 + 10;
    var proj = mPersp(45*Math.PI/180, asp, Math.max(0.5, cam.dist*0.002), far);
    var view = mLookAt(eyePos(), cam.tgt, [0,0,1]);
    var mvp = mMul(proj, view); lastMVP = mvp;
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.useProgram(prog);
    gl.uniformMatrix4fv(uMVP, false, new Float32Array(mvp));
    gl.uniform3fv(uLight, new Float32Array(norm([0.5, 0.6, 0.9])));
    gl.bindBuffer(gl.ARRAY_BUFFER, posB);
    gl.enableVertexAttribArray(aPos); gl.vertexAttribPointer(aPos,3,gl.FLOAT,false,0,0);
    gl.bindBuffer(gl.ARRAY_BUFFER, uvB);
    gl.enableVertexAttribArray(aUV); gl.vertexAttribPointer(aUV,2,gl.FLOAT,false,0,0);
    gl.bindBuffer(gl.ARRAY_BUFFER, nrmB);
    gl.enableVertexAttribArray(aNrm); gl.vertexAttribPointer(aNrm,3,gl.FLOAT,false,0,0);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, texes[active]);
    gl.uniform1i(uTex, 0);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, idxB);
    gl.drawElements(gl.TRIANGLES, idx.length,
      (idx instanceof Uint32Array) ? gl.UNSIGNED_INT : gl.UNSIGNED_SHORT, 0);
    if (oprog && overlays.length) {
      gl.useProgram(oprog);
      gl.uniformMatrix4fv(oMVP, false, new Float32Array(mvp));
      gl.uniform1f(oPtSize, Math.max(9, Math.min(20, canvas.height/50)));
      gl.uniform2f(oOffset, 0, 0);
      // depth-tested against the terrain but never written: overlays stack in the
      // paint order set where `overlays` is sorted (centerline under the outlines)
      gl.depthMask(false);
      for (var oi=0; oi<overlays.length; oi++) {
        var o = overlays[oi], c = o.color;
        if (o.layer && !vis[o.layer]) continue;
        if (o.noDepth) {
          gl.enable(gl.BLEND);
          gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
        }
        gl.uniform1f(oPoint, o.mode === gl.POINTS ? 1.0 : 0.0);
        gl.bindBuffer(gl.ARRAY_BUFFER, o.buf);
        gl.enableVertexAttribArray(oPos);
        gl.vertexAttribPointer(oPos, 3, gl.FLOAT, false, 0, 0);
        if (o.weight) {
          // LINE_W: o.weight px at the figure's panel height, scaled to this render.
          // A cased line gets its white halo first, so the dark core keeps its
          // colour but stays legible over bright OR shadowed terrain.
          var sc = canvas.height / figPanelSize().pxH, R = Math.max(1.0, o.weight*sc);
          if (o.casing) {
            gl.uniform4f(oColor, 1, 1, 1, 1);
            lineDisc(o, R + Math.max(0.6, LINE_W.casing*sc));
          }
          gl.uniform4f(oColor, c[0]/255, c[1]/255, c[2]/255, o.alpha);
          lineDisc(o, R);
        }
        gl.uniform4f(oColor, c[0]/255, c[1]/255, c[2]/255, o.alpha);
        gl.drawArrays(o.mode, 0, o.n);
        if (o.noDepth) gl.disable(gl.BLEND);
      }
      gl.depthMask(true);
      gl.useProgram(prog);
    }
    return mvp;
  }

  function positionLabels(mvp) {
    if (!labelItems.length) return;
    var cw = canvas.clientWidth, ch = canvas.clientHeight;
    for (var li=0; li<labelItems.length; li++) {
      var it = labelItems[li];
      if (it.layer && !vis[it.layer]) { it.el.style.display = "none"; continue; }
      var vv = mVec(mvp, [it.x, it.y, sampleZ(it.x, it.y)+lift+poleH, 1]);
      if (vv[3] <= 0) { it.el.style.display = "none"; continue; }
      it.el.style.display = "block";
      it.el.style.left = ((vv[0]/vv[3]*0.5+0.5)*cw) + "px";
      it.el.style.top = ((1-(vv[1]/vv[3]*0.5+0.5))*ch) + "px";
    }
  }

  function draw() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(function () {
      scheduled = false;
      positionLabels(renderScene());
    });
  }

  // ---------- figure export (annotated PNG) ----------
  // tight XY bounding box of the actual (non-NaN) terrain, in mesh metres, so the
  // axis box hugs the topography instead of the full (possibly nodata-padded) AOI.
  var _dbb = null;
  function dataBBox() {
    if (_dbb) return _dbb;
    var i0=NC, i1=-1, j0=NR, j1=-1;
    for (var j=0;j<NR;j++) for (var i=0;i<NC;i++) {
      var v = elev[j*NC+i];
      if (v===v) { if(i<i0)i0=i; if(i>i1)i1=i; if(j<j0)j0=j; if(j>j1)j1=j; }
    }
    if (i1<0) { _dbb = {x0:-W/2, x1:W/2, y0:-H/2, y1:H/2}; return _dbb; }
    var ddx=W/(NC-1||1), ddy=H/(NR-1||1);
    _dbb = { x0:-W/2+i0*ddx, x1:-W/2+i1*ddx, y0:H/2-j1*ddy, y1:H/2-j0*ddy };
    return _dbb;
  }
  // Cap the BOX + elevation-axis top near the top of the terrain (~96th percentile)
  // so the box hugs the surface and the empty upper-box air shrinks; the true summit
  // (mesh) still renders and emerges through the capped top. peakPt() is added to the
  // camera fit so that emerging summit is never clipped.
  var _zcap;
  function zCapTop(){
    if(typeof _zcap==="number") return _zcap;   // order-independent memo (init runs before the var)
    var vals=[]; for(var i=0;i<elev.length;i++){ var v=elev[i]; if(v===v) vals.push(v); }
    if(!vals.length){ _zcap=zmax; return _zcap; }
    vals.sort(function(a,b){return a-b;});
    _zcap=vals[Math.min(vals.length-1, Math.floor(vals.length*0.96))];
    if(_zcap<=zmin) _zcap=zmax;
    return _zcap;
  }
  // Pedestal floor: a flat base a bit BELOW the terrain minimum, so the axis box reads as a
  // solid plinth (a relief model on a base) instead of a skirt that pinches to zero at the
  // lowest corner. Shared by the camera fit and the axis/wall drawing so nothing clips.
  // 0.28 = pedestal depth as a fraction of the relief; inlined (not a top-level var) because
  // fitView() runs at init BEFORE mid-file var assignments would execute.
  function pedFloor(){ var zd=(zmin-zmid)*exag, zt=(zCapTop()-zmid)*exag; return zd-(zt-zd)*0.28; }
  function peakPt(){
    var mi=-1,mv=-1e18;
    for(var i=0;i<elev.length;i++){ var v=elev[i]; if(v===v && v>mv){mv=v;mi=i;} }
    if(mi<0) return null;
    var ddx=W/(NC-1||1), ddy=H/(NR-1||1), j=Math.floor(mi/NC), ii=mi-j*NC;
    return [-W/2+ii*ddx, H/2-j*ddy, (mv-zmid)*exag];
  }
  // Longest line overlay = the landslide centerline. Its endpoints (+ their
  // elevations) give a robust runout axis and downhill sense -- far steadier than
  // a single centroid gradient on rugged terrain.
  function centerlineAxis() {
    var best=null, bestLen=-1;
    (CFG.lines||[]).forEach(function(L){ (L.paths||[]).forEach(function(pa){
      if (!pa || pa.length<2) return;
      var d=0; for (var i=1;i<pa.length;i++){ d+=Math.hypot(pa[i][0]-pa[i-1][0], pa[i][1]-pa[i-1][1]); }
      if (d>bestLen){ bestLen=d; best=pa; }
    }); });
    if (!best) return null;
    var A=best[0], B=best[best.length-1];
    var zA=sampleZ(A[0],A[1]), zB=sampleZ(B[0],B[1]);
    var hi=(zA>=zB)?A:B, lo=(zA>=zB)?B:A;
    var axx=B[0]-A[0], axy=B[1]-A[1], am=Math.hypot(axx,axy)||1;
    var dhx=lo[0]-hi[0], dhy=lo[1]-hi[1], dm=Math.hypot(dhx,dhy)||1;
    return { ax:[axx/am, axy/am], down:[dhx/dm, dhy/dm], len:bestLen, drop:Math.abs(zA-zB) };
  }
  // Smart DEFAULT orientation only (the user orbits freely afterwards; the figure
  // export uses whatever they framed). Prefer the centerline; fall back to PCA of
  // the overlay polygon + local slope aspect for a broadside 3/4 view.
  function autoOrient() {
    var TILT_IN = 0.35, az0 = -2.2, el0 = 0.55, ov = [];
    var cl = centerlineAxis();
    if (cl) {
      var ux0=-cl.down[0], uy0=-cl.down[1];                 // uphill unit
      var vx0=-cl.ax[1], vy0=cl.ax[0];                      // broadside to the runout
      if (vx0*ux0 + vy0*uy0 < 0) { vx0=-vx0; vy0=-vy0; }    // ...from the downhill side
      vx0=vx0*(1-TILT_IN)+ux0*TILT_IN; vy0=vy0*(1-TILT_IN)+uy0*TILT_IN;
      var grad = cl.len>0 ? cl.drop/cl.len : 0;
      cam.az = Math.atan2(-vy0, -vx0);                       // slide faces the camera
      cam.el = grad>1e-6 ? Math.max(0.5, Math.min(0.85, Math.atan2(1, grad))) : 0.6;
      return;
    }
    (CFG.polys||[]).forEach(function(P){(P.rings||[]).forEach(function(R){(R.outline||[]).forEach(function(p){ov.push(p);});});});
    (CFG.points||[]).forEach(function(P){(P.coords||[]).forEach(function(p){ov.push(p);});});
    (CFG.lines||[]).forEach(function(L){(L.paths||[]).forEach(function(pa){pa.forEach(function(p){ov.push(p);});});});
    if (ov.length >= 2) {
      var ccx=0, ccy=0; ov.forEach(function(p){ccx+=p[0]; ccy+=p[1];}); ccx/=ov.length; ccy/=ov.length;
      var sxx=0, sxy=0, syy=0;
      ov.forEach(function(p){ var dx=p[0]-ccx, dy=p[1]-ccy; sxx+=dx*dx; sxy+=dx*dy; syy+=dy*dy; });
      sxx/=ov.length; sxy/=ov.length; syy/=ov.length;
      var tr=sxx+syy, dsc=Math.sqrt(Math.max(0, tr*tr/4 - (sxx*syy - sxy*sxy)));
      var l1=tr/2+dsc, l2=tr/2-dsc, ex, ey;
      if (Math.abs(sxy) > 1e-9) { ex=l1-syy; ey=sxy; }
      else if (sxx >= syy)      { ex=1; ey=0; }
      else                      { ex=0; ey=1; }
      var em=Math.hypot(ex,ey)||1; ex/=em; ey/=em;
      var eps=meshSpan()/120;
      var gx=(sampleZ(ccx+eps,ccy)-sampleZ(ccx-eps,ccy))/(2*eps);
      var gy=(sampleZ(ccx,ccy+eps)-sampleZ(ccx,ccy-eps))/(2*eps);
      var gm=Math.hypot(gx,gy), vx, vy;
      if (l1 > 1.6*Math.max(l2, 1e-9)) {
        vx=-ey; vy=ex;
        if (gm>1e-6 && (vx*gx+vy*gy) < 0) { vx=-vx; vy=-vy; }
        if (gm>1e-6) { var ux=gx/gm, uy=gy/gm; vx=vx*(1-TILT_IN)+ux*TILT_IN; vy=vy*(1-TILT_IN)+uy*TILT_IN; }
      } else if (gm>1e-6) { vx=gx/gm; vy=gy/gm; }
      else { vx=Math.cos(az0); vy=Math.sin(az0); }
      az0 = Math.atan2(-vy, -vx);
      el0 = (gm>1e-6) ? Math.max(0.42, Math.min(0.72, Math.atan2(1, gm))) : 0.55;
    }
    cam.az = az0; cam.el = el0;
  }
  // Frame the data box for the current az/el as LARGE as possible without clipping
  // ANYTHING: fit the projected box corners into an INNER rect that reserves margin
  // for the axis labels (left = elevation, bottom = distance), then pan the box
  // onto that rect's centre. m = margin fractions {L,R,T,B};
  // default ~symmetric (the live view draws no labels). The export passes larger
  // left/bottom margins so nothing runs off the panel.
  function fitView(m) {
    m = m || {L:0.06, R:0.06, T:0.06, B:0.06};
    var bb = dataBBox();
    var zB=pedFloor(), zT=(zCapTop()-zmid)*exag;   // capped box top, pedestal floor below
    cam.tgt=[(bb.x0+bb.x1)/2, (bb.y0+bb.y1)/2, (zB+zT)/2];
    // FIT to the box FLOOR + the TERRAIN SURFACE (the mountain silhouette), plus the
    // elevation-axis top corner (added per-iteration in boxScreen). We EXCLUDE the
    // other box-top corners so the empty upper box can't force dead air above the
    // terrain -- the summit fills the top of the frame instead.
    var fitPts=[];
    for (var a=0;a<2;a++) for (var b=0;b<2;b++) fitPts.push([a?bb.x1:bb.x0, b?bb.y1:bb.y0, zB]);
    var GS=12;
    for (var gy=0;gy<=GS;gy++) for (var gx=0;gx<=GS;gx++){
      var sx0=bb.x0+(bb.x1-bb.x0)*gx/GS, sy0=bb.y0+(bb.y1-bb.y0)*gy/GS;
      fitPts.push([sx0, sy0, sampleZ(sx0,sy0)]);          // terrain surface (exag mesh z)
    }
    var _pk=peakPt(); if(_pk) fitPts.push(_pk);            // exact summit vertex
    var topC=[];
    for (var a3=0;a3<2;a3++) for (var b3=0;b3<2;b3++) topC.push([a3?bb.x1:bb.x0, b3?bb.y1:bb.y0, zT]);
    var W=canvas.width, H=Math.max(1,canvas.height), asp=W/H, fovy=45*Math.PI/180;
    var innerW=(1-m.L-m.R)*W, innerH=(1-m.T-m.B)*H;
    var icx=(m.L+(1-m.R))*0.5*W, icy=(m.T+(1-m.B))*0.5*H;   // inner-rect centre (px)
    var rx=(bb.x1-bb.x0)/2, ry=(bb.y1-bb.y0)/2, rz=(zT-zB)/2;
    cam.dist=(Math.sqrt(rx*rx+ry*ry+rz*rz)||meshSpan()*0.5)/Math.sin(fovy/2);   // sphere seed
    function boxScreen(){
      var far=cam.dist*4+span*2+(zmax-zmin)*exag*4+10;
      var mvp=mMul(mPersp(fovy, asp, Math.max(0.5, cam.dist*0.002), far), mLookAt(eyePos(), cam.tgt, [0,0,1]));
      var minSx=1e9, axTop=null;                            // elevation axis = left-most vertical edge
      for (var k=0;k<4;k++){ var sb=project(mvp,[topC[k][0],topC[k][1],zB],W,H);
        if(sb && sb[0]<minSx){ minSx=sb[0]; axTop=topC[k]; } }
      var r={minx:1e9,maxx:-1e9,miny:1e9,maxy:-1e9,cx:0,cy:0,n:0};
      function acc(p){ var s=project(mvp,p,W,H); if(s){ r.n++; r.cx+=s[0]; r.cy+=s[1]; if(s[0]<r.minx)r.minx=s[0]; if(s[0]>r.maxx)r.maxx=s[0]; if(s[1]<r.miny)r.miny=s[1]; if(s[1]>r.maxy)r.maxy=s[1]; } }
      for (var ci=0;ci<fitPts.length;ci++) acc(fitPts[ci]);
      if(axTop) acc(axTop);
      if(r.n){ r.cx/=r.n; r.cy/=r.n; } return r;
    }
    // (A) size the box to the inner rect (it stays ~centred on the look-at point)
    for (var it=0; it<6; it++) {
      var r=boxScreen(); if(!r.n) break;
      var fill=Math.max((r.maxx-r.minx)/(innerW*0.99), (r.maxy-r.miny)/(innerH*0.99));
      if (fill<=1e-4) break; cam.dist *= fill;
    }
    // (B) pan the box centre onto the inner-rect centre (dist fixed -> size preserved)
    for (var it2=0; it2<4; it2++) {
      var r2=boxScreen(); if(!r2.n) break;
      var eye=eyePos(), wpp=2*cam.dist*Math.tan(fovy/2)/H;
      var vdir=norm([cam.tgt[0]-eye[0], cam.tgt[1]-eye[1], cam.tgt[2]-eye[2]]);
      var right=norm(cross(vdir,[0,0,1])), up=norm(cross(right,vdir));
      // centre the BOUNDING BOX (not the mass-weighted centroid) so a bottom-heavy
      // mountain isn't pushed down, leaving extra sky on top.
      var dsx=icx-(r2.minx+r2.maxx)/2, dsy=icy-(r2.miny+r2.maxy)/2;
      cam.tgt=[cam.tgt[0]+right[0]*(-dsx*wpp)+up[0]*(dsy*wpp),
               cam.tgt[1]+right[1]*(-dsx*wpp)+up[1]*(dsy*wpp),
               cam.tgt[2]+right[2]*(-dsx*wpp)+up[2]*(dsy*wpp)];
    }
  }
  function project(mvp, p, W, H) {
    var v = mVec(mvp, [p[0], p[1], p[2], 1]);
    if (v[3] <= 0) return null;
    return [ (v[0]/v[3]*0.5+0.5)*W, (1-(v[1]/v[3]*0.5+0.5))*H ];
  }
  function niceNum(range, round) {
    var e = Math.floor(Math.log(range)/Math.LN10), f = range/Math.pow(10, e), nf;
    if (round) nf = f<1.5?1:(f<3?2:(f<7?5:10));
    else nf = f<=1?1:(f<=2?2:(f<=5?5:10));
    return nf*Math.pow(10, e);
  }
  function niceTicks(lo, hi, n) {
    if (hi <= lo) return [lo];
    var step = niceNum((hi-lo)/((n||6)-1), true);   // ~n ticks across the range
    var out = [];
    for (var v=Math.ceil(lo/step)*step; v<=hi+step*0.5; v+=step) out.push(v);
    return out;
  }
  function drawTickAxis(ctx, mvp, W, H, ws, we, vs, ve, title, fs, boxCtr, fmt, n) {
    var ps = project(mvp, ws, W, H), pe = project(mvp, we, W, H);
    if (!ps || !pe) return;
    var axC = "rgba(246,249,253,0.97)", lw = Math.max(2, W/900);
    ctx.strokeStyle = axC; ctx.lineWidth = lw;
    ctx.beginPath(); ctx.moveTo(ps[0],ps[1]); ctx.lineTo(pe[0],pe[1]); ctx.stroke();
    var dx=pe[0]-ps[0], dy=pe[1]-ps[1], dl=Math.hypot(dx,dy)||1, nx=-dy/dl, ny=dx/dl;
    // orient ticks + labels OUTWARD (away from the box centre)
    var mx=(ps[0]+pe[0])/2, my=(ps[1]+pe[1])/2;
    if (boxCtr && ((mx+nx)-boxCtr[0])*nx + ((my+ny)-boxCtr[1])*ny < 0) { nx=-nx; ny=-ny; }
    var tl = Math.max(6, W/130);
    ctx.textBaseline = "middle"; ctx.textAlign = (nx < -0.2 ? "right" : (nx > 0.2 ? "left" : "center"));
    function label(x, y, txt, bold) {
      ctx.font = (bold?"bold ":"") + fs + "px sans-serif";
      ctx.lineWidth = Math.max(2.5, fs/4); ctx.strokeStyle = "rgba(0,0,0,0.7)";
      ctx.lineJoin = "round"; ctx.strokeText(txt, x, y);
      ctx.fillStyle = "#f6f9ff"; ctx.fillText(txt, x, y);
    }
    // draw ticks + numbers, tracking how far the numbers reach outward along the normal
    // so the axis TITLE can be parked a clear gap beyond them (not on top of them).
    var numReach = 0;
    niceTicks(Math.min(vs,ve), Math.max(vs,ve), n||6).forEach(function (v) {
      var f = (v - vs)/(ve - vs); if (f<-0.001 || f>1.001) return;
      var wp = [ws[0]+(we[0]-ws[0])*f, ws[1]+(we[1]-ws[1])*f, ws[2]+(we[2]-ws[2])*f];
      var p = project(mvp, wp, W, H); if (!p) return;
      ctx.strokeStyle = axC; ctx.lineWidth = lw;
      ctx.beginPath(); ctx.moveTo(p[0],p[1]); ctx.lineTo(p[0]+nx*tl, p[1]+ny*tl); ctx.stroke();
      var txt = (v*fmt.scale).toFixed(fmt.dec);
      label(p[0]+nx*(tl+5), p[1]+ny*(tl+5), txt, false);
      ctx.font = fs+"px sans-serif";                       // measure the number's box
      var nw = ctx.measureText(txt).width;
      var reach = tl+5 + Math.abs(nx)*nw + Math.abs(ny)*fs*0.72;   // extent along the normal
      if (reach > numReach) numReach = reach;
    });
    var mid = project(mvp, [(ws[0]+we[0])/2,(ws[1]+we[1])/2,(ws[2]+we[2])/2], W, H);
    if (mid) {
      ctx.textAlign="center"; ctx.font="bold "+fs+"px sans-serif";
      var tw = ctx.measureText(title).width;
      // park the title beyond the numbers: numbers' reach + half the (centred) title's own
      // extent along the normal + a fs*1.3 breathing gap.
      var off = numReach + 0.5*(Math.abs(nx)*tw + Math.abs(ny)*fs) + fs*1.3;
      label(mid[0]+nx*off, mid[1]+ny*off, title, true);
    }
  }
  function drawAxes(ctx, mvp, W, H) {
    var zTop = (zCapTop() - zmid)*exag;             // box top hugs the terrain
    var zData = (zmin - zmid)*exag;                 // true terrain minimum (elevation-axis base)
    var zBot = pedFloor();                          // pedestal floor a bit below the data
    var bb = dataBBox();                       // tight to the real terrain
    var spanE = bb.x1 - bb.x0, spanN = bb.y1 - bb.y0;
    function corner(ix,iy,iz){ return [ ix?bb.x1:bb.x0, iy?bb.y1:bb.y0, iz?zTop:zBot ]; }
    var Cp = {};
    for (var a=0;a<2;a++) for (var b=0;b<2;b++) for (var d=0;d<2;d++)
      Cp[a+""+b+d] = project(mvp, corner(a,b,d), W, H);
    // the bounding box, with terrain occlusion: hide edge segments the topography
    // is in FRONT of (ray-march eye->point vs the surface) so back edges don't
    // X-ray through the mountain.
    var eyeP = eyePos(), mgn = (zTop-zBot)*0.004 + 0.5;
    function occluded(P) {
      for (var t=0.14; t<0.995; t+=1/22) {
        var qx=eyeP[0]+(P[0]-eyeP[0])*t, qy=eyeP[1]+(P[1]-eyeP[1])*t, qz=eyeP[2]+(P[2]-eyeP[2])*t;
        if (qx<bb.x0 || qx>bb.x1 || qy<bb.y0 || qy>bb.y1) continue;
        if (sampleZ(qx,qy) > qz + mgn) return true;   // terrain in front of this point
      }
      return false;
    }
    function drawEdge3D(A, B) {
      var Nn=44, prev=null, prevVis=false;
      for (var i=0;i<=Nn;i++) {
        var t=i/Nn, Pw=[A[0]+(B[0]-A[0])*t, A[1]+(B[1]-A[1])*t, A[2]+(B[2]-A[2])*t];
        var vis=!occluded(Pw), scr=project(mvp, Pw, W, H);
        if (scr && prev && vis && prevVis) { ctx.beginPath(); ctx.moveTo(prev[0],prev[1]); ctx.lineTo(scr[0],scr[1]); ctx.stroke(); }
        prev=scr; prevVis=vis;
      }
    }
    // Render the patch as a CUT-OUT BLOCK: fill the front-facing perimeter walls from
    // the terrain surface down to the floor, so the axes sit flush on a solid block
    // rather than floating above a detached surface. (Corner drop-lines were invisible
    // here -- front corners are low, back corners hidden behind the mountain.)
    var eyeW = eyePos();
    [[bb.y0,bb.x0,bb.x1,"y", eyeW[1]<bb.y0],
     [bb.y1,bb.x0,bb.x1,"y", eyeW[1]>bb.y1],
     [bb.x0,bb.y0,bb.y1,"x", eyeW[0]<bb.x0],
     [bb.x1,bb.y0,bb.y1,"x", eyeW[0]>bb.x1]].forEach(function (Wl) {
      if (!Wl[4]) return;                                  // front-facing walls only
      var Nn=56, top=[], bot=[];
      for (var s=0;s<=Nn;s++){ var t=Wl[1]+(Wl[2]-Wl[1])*s/Nn;
        var px=(Wl[3]==="x")?Wl[0]:t, py=(Wl[3]==="x")?t:Wl[0];
        var ps=project(mvp,[px,py,sampleZ(px,py)],W,H), pf=project(mvp,[px,py,zBot],W,H);
        if(ps&&pf){ top.push(ps); bot.push(pf); }
      }
      if (top.length<2) return;
      ctx.beginPath(); ctx.moveTo(top[0][0],top[0][1]);
      for (var i=1;i<top.length;i++) ctx.lineTo(top[i][0],top[i][1]);
      for (var j=bot.length-1;j>=0;j--) ctx.lineTo(bot[j][0],bot[j][1]);
      // two-tone the two visible faces (E/W walls lighter, N/S walls darker) for solidity
      ctx.closePath();
      ctx.fillStyle = (Wl[3]==="x") ? "rgba(120,128,141,0.9)" : "rgba(92,99,112,0.9)";
      ctx.fill();
    });
    // FLOOR rectangle + vertical corner posts (floor -> surface): crisp box edges. Drawn
    // with terrain occlusion so hidden back edges don't X-ray through the mountain.
    ctx.strokeStyle = "rgba(234,240,250,0.62)"; ctx.lineWidth = Math.max(1.4, W/1050);
    [["000","100"],["010","110"],["000","010"],["100","110"]].forEach(function (e) {
      drawEdge3D(corner(+e[0][0],+e[0][1],+e[0][2]), corner(+e[1][0],+e[1][1],+e[1][2]));
    });
    [[0,0],[1,0],[0,1],[1,1]].forEach(function (c) {
      var x=c[0]?bb.x1:bb.x0, y=c[1]?bb.y1:bb.y0;
      drawEdge3D([x,y,zBot], [x,y,sampleZ(x,y)]);            // vertical plinth edge
    });
    // origin = the LOWEST bottom corner on screen (front apex of the outline), so the
    // two distance axes ride the outer lower-left / lower-right silhouette edges and
    // never cross the terrain -- consistent framing at any orbit.
    var O=null, best=-1e18;
    [[0,0],[1,0],[0,1],[1,1]].forEach(function (b) {
      var p = Cp[b[0]+""+b[1]+"0"];
      if (p && p[1] > best) { best=p[1]; O=b; }
    });
    if (!O) return;
    var ix=O[0], iy=O[1];
    var bc = project(mvp, [(bb.x0+bb.x1)/2, (bb.y0+bb.y1)/2, (zBot+zTop)/2], W, H);
    var fs = Math.max(13, Math.round(W/60));
    function fmtAxis(sp){ return sp>=3000 ? {scale:0.001,dec:1,unit:"km"} : {scale:1,dec:0,unit:"m"}; }
    var fE=fmtAxis(spanE), fN=fmtAxis(spanN);
    // horizontal axes = ground DISTANCE from the near corner (0..span, km/m), ~7 ticks
    drawTickAxis(ctx, mvp, W, H, corner(ix,iy,0), corner(1-ix,iy,0),
                 0, spanE, "Distance E ("+fE.unit+")", fs, bc, fE, 7);
    drawTickAxis(ctx, mvp, W, H, corner(ix,iy,0), corner(ix,1-iy,0),
                 0, spanN, "Distance N ("+fN.unit+")", fs, bc, fN, 7);
    // elevation (metres) on the LEFT-most vertical edge, so it never crowds the
    // Northing axis that shares the near corner.
    var Zc=null, zbest=1e18;
    [[0,0],[1,0],[0,1],[1,1]].forEach(function (b) {
      var pb=Cp[b[0]+""+b[1]+"0"], pt=Cp[b[0]+""+b[1]+"1"];
      if (pb && pt) { var sx=(pb[0]+pt[0])/2; if (sx<zbest) { zbest=sx; Zc=b; } }
    });
    // base at the true terrain minimum (zData), NOT the pedestal floor, so the tick values
    // line up with the surface; the plinth below is just the plain wall.
    if (Zc) drawTickAxis(ctx, mvp, W, H,
                 [Zc[0]?bb.x1:bb.x0, Zc[1]?bb.y1:bb.y0, zData], corner(Zc[0],Zc[1],1),
                 zmin, zCapTop(), "Elevation (m)", fs, bc, {scale:1,dec:0,unit:"m"}, 5);
  }
  function meshSpan(){ return Math.max(+CFG.width_m, +CFG.height_m); }
  function drawPeakLabels(ctx, mvp, W, H) {
    ctx.save(); ctx.font = "bold "+Math.max(11, Math.round(W/95))+"px sans-serif";
    ctx.textAlign="center"; ctx.textBaseline="middle";
    for (var li=0; li<labelItems.length; li++) {
      var it=labelItems[li]; if (it.layer && !vis[it.layer]) continue;
      var p=project(mvp, [it.x, it.y, sampleZ(it.x,it.y)+lift+poleH], W, H); if(!p) continue;
      var txt=it.el.textContent, w=ctx.measureText(txt).width, fh=Math.max(11,Math.round(W/95));
      ctx.fillStyle="rgba(11,14,19,0.78)"; ctx.fillRect(p[0]-w/2-5, p[1]-fh*1.9, w+10, fh*1.5);
      ctx.fillStyle="#f2f5fb"; ctx.fillText(txt, p[0], p[1]-fh*1.15);
    }
    ctx.restore();
  }
  // Crown/toe + drop + runout, computed from the longest centreline overlay.
  function landslideMetrics(){
    var best=null, bestLen=-1;
    (CFG.lines||[]).forEach(function(L){ (L.paths||[]).forEach(function(pa){
      if(!pa||pa.length<2) return;
      var dd=0; for(var i=1;i<pa.length;i++){ dd+=Math.hypot(pa[i][0]-pa[i-1][0], pa[i][1]-pa[i-1][1]); }
      if(dd>bestLen){ bestLen=dd; best=pa; }
    }); });
    if(!best) return null;
    var A=best[0], B=best[best.length-1];
    var crown=(sampleZ(A[0],A[1])>=sampleZ(B[0],B[1]))?A:B, toe=(crown===A)?B:A;
    var crownZ=sampleZ(crown[0],crown[1]), toeZ=sampleZ(toe[0],toe[1]);
    var crownElev=crownZ/exag+zmid, toeElev=toeZ/exag+zmid;
    return { crown:crown, toe:toe, crownZ:crownZ, toeZ:toeZ, crownElev:crownElev,
             toeElev:toeElev, drop:crownElev-toeElev, runout:bestLen, mid:best[(best.length/2)|0] };
  }
  // Where the metrics callout goes and how big it is, without drawing it, so the
  // figure can make room for it before anything is drawn (exportFigure). box is
  // the rect it pins itself to a top corner of; onLeft forces the side.
  function calloutGeom(ctx, mvp, W, H, box, onLeft){
    var m=landslideMetrics(); if(!m) return null;
    var pc=project(mvp,[m.crown[0],m.crown[1],m.crownZ],W,H);
    var pe=project(mvp,[m.toe[0],m.toe[1],m.toeZ],W,H);
    if(!pc && !pe) return null;
    box = box || {x0:0, y0:0, x1:W, y1:H};
    var fs=Math.max(12, Math.round(W/85));
    function ci(n){ return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ","); }
    var lines=[
      ["Crown · "+ci(m.crownElev)+" m", "#d6ecff"],
      ["Toe · "+ci(m.toeElev)+" m", "#d6ecff"],
      ["↕ "+ci(m.drop)+" m drop", "#d6ecff"],
      [(m.runout>=1000?(m.runout/1000).toFixed(2)+" km":ci(m.runout)+" m")+" runout", "#f6c9c9"]
    ];
    ctx.save(); ctx.font="bold "+fs+"px sans-serif";
    var tw=0; lines.forEach(function(l){ tw=Math.max(tw, ctx.measureText(l[0]).width); });
    ctx.restore();
    var padX=fs*0.7, padY=fs*0.55, lineH=fs*1.5, bw=tw+padX*2, bh=lines.length*lineH+padY*2;
    // place opposite the scar, in a top corner
    if (onLeft == null) {
      var midX=((pc?pc[0]:pe[0])+(pe?pe[0]:pc[0]))/2;
      onLeft = midX > (box.x0+box.x1)/2;
    }
    var inset=Math.round(H*0.02);
    var dy=inset;
    return { pc:pc, pe:pe, lines:lines, fs:fs, padX:padX, padY:padY, lineH:lineH,
             bw:bw, bh:bh, onLeft:onLeft, inset:inset, dy:dy,
             bx:onLeft ? box.x0+inset : box.x1-inset-bw, by:box.y0+dy };
  }
  function drawLandslideAnnotations(ctx, mvp, W, H, box, onLeft){
    var G=calloutGeom(ctx, mvp, W, H, box, onLeft); if(!G) return;
    var pc=G.pc, pe=G.pe, bx=G.bx, by=G.by, bw=G.bw, bh=G.bh, padX=G.padX, padY=G.padY, lineH=G.lineH;
    var CY="rgba(130,225,255,0.95)";
    ctx.save(); ctx.textBaseline="middle"; ctx.lineJoin="round";
    // ---- corner callout box: all metrics off the scar ----
    ctx.font="bold "+G.fs+"px sans-serif";
    ctx.fillStyle="rgba(11,14,19,0.86)"; ctx.strokeStyle="rgba(150,185,215,0.55)"; ctx.lineWidth=Math.max(1,W/1500);
    ctx.beginPath(); ctx.rect(bx,by,bw,bh); ctx.fill(); ctx.stroke();
    ctx.textAlign="left";
    G.lines.forEach(function(l,i){ ctx.fillStyle=l[1]; ctx.fillText(l[0], bx+padX, by+padY+lineH*(i+0.5)); });
    // ---- leader lines from the box edge to crown + toe dots ----
    var ax=G.onLeft ? bx+bw : bx, ay=by+bh/2;
    ctx.strokeStyle="rgba(130,225,255,0.75)"; ctx.lineWidth=Math.max(1.1,W/1300);
    function leader(p){ if(!p) return;
      ctx.beginPath(); ctx.moveTo(ax,ay); ctx.lineTo(p[0],p[1]); ctx.stroke();
      ctx.fillStyle=CY; ctx.beginPath(); ctx.arc(p[0],p[1],Math.max(2.5,W/520),0,2*Math.PI); ctx.fill(); }
    leader(pc); leader(pe);
    ctx.restore();
  }
  // ============ download bundle: hand-rolled ZIP + inline GIF encoder ============
  function dataURLBytes(url){ var b=atob(url.split(",")[1]), n=b.length, a=new Uint8Array(n);
    for(var i=0;i<n;i++) a[i]=b.charCodeAt(i); return a; }
  function pngBytes(cv){ return dataURLBytes(cv.toDataURL("image/png")); }
  var _crcT=null;
  function crc32(buf){ if(!_crcT){ _crcT=new Uint32Array(256);
      for(var n=0;n<256;n++){ var c=n; for(var k=0;k<8;k++) c=(c&1)?(0xEDB88320^(c>>>1)):(c>>>1); _crcT[n]=c>>>0; } }
    var crc=0xFFFFFFFF; for(var i=0;i<buf.length;i++) crc=_crcT[(crc^buf[i])&255]^(crc>>>8); return (crc^0xFFFFFFFF)>>>0; }
  function zipStore(files){                       // files: [{name, data:Uint8Array}], STORED (no compress)
    var parts=[], cds=[], off=0;
    function u16(v){ return [v&255,(v>>8)&255]; } function u32(v){ return [v&255,(v>>8)&255,(v>>16)&255,(v>>24)&255]; }
    files.forEach(function(f){
      var nm=[]; for(var i=0;i<f.name.length;i++) nm.push(f.name.charCodeAt(i)&255);
      var crc=crc32(f.data), sz=f.data.length;
      var lfh=[0x50,0x4b,0x03,0x04].concat(u16(20),u16(0),u16(0),u16(0),u16(0),u32(crc),u32(sz),u32(sz),u16(nm.length),u16(0),nm);
      parts.push(new Uint8Array(lfh)); parts.push(f.data);
      cds.push(new Uint8Array([0x50,0x4b,0x01,0x02].concat(u16(20),u16(20),u16(0),u16(0),u16(0),u16(0),
        u32(crc),u32(sz),u32(sz),u16(nm.length),u16(0),u16(0),u16(0),u16(0),u32(0),u32(off),nm)));
      off+=lfh.length+sz;
    });
    var cdSz=0; cds.forEach(function(c){ cdSz+=c.length; });
    var eocd=new Uint8Array([0x50,0x4b,0x05,0x06].concat(u16(0),u16(0),u16(files.length),u16(files.length),u32(cdSz),u32(off),u16(0)));
    var tot=off+cdSz+eocd.length, out=new Uint8Array(tot), pos=0;
    parts.forEach(function(c){ out.set(c,pos); pos+=c.length; });
    cds.forEach(function(c){ out.set(c,pos); pos+=c.length; }); out.set(eocd,pos);
    return out;
  }
  function quantize(px, maxC){                     // median-cut -> up to maxC colours
    function mk(a){ var r0=255,r1=0,g0=255,g1=0,b0=255,b1=0;
      for(var i=0;i<a.length;i++){ var p=a[i]; if(p[0]<r0)r0=p[0]; if(p[0]>r1)r1=p[0]; if(p[1]<g0)g0=p[1]; if(p[1]>g1)g1=p[1]; if(p[2]<b0)b0=p[2]; if(p[2]>b1)b1=p[2]; }
      return {a:a,rr:r1-r0,gr:g1-g0,br:b1-b0}; }
    var boxes=[mk(px)];
    while(boxes.length<maxC){
      var bi=-1,bs=-1; for(var i=0;i<boxes.length;i++){ var b=boxes[i], m=Math.max(b.rr,b.gr,b.br); if(b.a.length>1&&m>bs){bs=m;bi=i;} }
      if(bi<0) break; var b=boxes[bi], ch=(b.rr>=b.gr&&b.rr>=b.br)?0:(b.gr>=b.br?1:2);
      b.a.sort(function(p,q){ return p[ch]-q[ch]; }); var mid=b.a.length>>1;
      boxes.splice(bi,1,mk(b.a.slice(0,mid)),mk(b.a.slice(mid)));
    }
    return boxes.map(function(b){ var r=0,g=0,bl=0,n=b.a.length||1; for(var i=0;i<b.a.length;i++){ r+=b.a[i][0]; g+=b.a[i][1]; bl+=b.a[i][2]; }
      return [Math.round(r/n),Math.round(g/n),Math.round(bl/n)]; });
  }
  function gifEncode(frames, w, h, delayCs){
    var sample=[], tot=w*h, step=Math.max(1, ((tot*frames.length)/20000)|0);
    for(var fi=0;fi<frames.length;fi++){ var fr=frames[fi]; for(var i=0;i<tot;i+=step) sample.push([fr[i*4],fr[i*4+1],fr[i*4+2]]); }
    var pal=quantize(sample,256); while(pal.length<256) pal.push([0,0,0]);
    var lut=new Uint8Array(32768);
    for(var q=0;q<32768;q++){ var r=((q>>10)&31)<<3,g=((q>>5)&31)<<3,bb=(q&31)<<3,best=0,bd=1e12;
      for(var p=0;p<256;p++){ var dr=r-pal[p][0],dg=g-pal[p][1],db=bb-pal[p][2],dd=dr*dr+dg*dg+db*db; if(dd<bd){bd=dd;best=p;} } lut[q]=best; }
    var out=[]; function B(v){ out.push(v&255); } function S(s){ for(var i=0;i<s.length;i++) out.push(s.charCodeAt(i)); }
    S("GIF89a"); B(w);B(w>>8);B(h);B(h>>8); B(0xF7);B(0);B(0);
    for(var i=0;i<256;i++){ B(pal[i][0]);B(pal[i][1]);B(pal[i][2]); }
    B(0x21);B(0xFF);B(0x0B);S("NETSCAPE2.0");B(0x03);B(0x01);B(0);B(0);B(0);   // loop forever
    for(var fi2=0;fi2<frames.length;fi2++){
      B(0x21);B(0xF9);B(0x04);B(0x00);B(delayCs&255);B((delayCs>>8)&255);B(0);B(0);
      B(0x2C);B(0);B(0);B(0);B(0);B(w);B(w>>8);B(h);B(h>>8);B(0);
      var rgba=frames[fi2], idx=new Uint8Array(tot);
      for(var i=0;i<tot;i++) idx[i]=lut[((rgba[i*4]>>3)<<10)|((rgba[i*4+1]>>3)<<5)|(rgba[i*4+2]>>3)];
      B(8); var lz=lzwEncode(8, idx);
      for(var pp=0;pp<lz.length;){ var n=Math.min(255,lz.length-pp); B(n); for(var k=0;k<n;k++) B(lz[pp+k]); pp+=n; } B(0);
    }
    B(0x3B); return Uint8Array.from(out);
  }
  function lzwEncode(minCode, idx){
    var clr=1<<minCode, eoi=clr+1, out=[], cur=0, bits=0, cs, nxt;
    var dict=new Int32Array(4096*256);
    function outp(code){ cur|=code<<bits; bits+=cs; while(bits>=8){ out.push(cur&255); cur>>>=8; bits-=8; } }
    function rst(){ dict.fill(0); cs=minCode+1; nxt=eoi+1; }
    rst(); outp(clr); var pfx=idx[0];
    for(var i=1;i<idx.length;i++){ var c=idx[i], key=pfx*256+c, e=dict[key];
      if(e!==0){ pfx=e; }
      else { outp(pfx);
        if(nxt<4096){ if(nxt===(1<<cs)&&cs<12) cs++; dict[key]=nxt++; }
        else { outp(clr); rst(); }
        pfx=c; } }
    outp(pfx); outp(eoi); if(bits>0) out.push(cur&255); return out;
  }
  // Clean orbit frames (after imagery + overlays, no axes) for the GIF.
  function renderOrbitFrames(nF, gw, gh){
    var sw=canvas.width, sh=canvas.height, sa=active, saz=cam.az, sel=cam.el, sd=cam.dist, stg=cam.tgt.slice(), sv={};
    for(var k in vis) sv[k]=vis[k];
    canvas.width=gw; canvas.height=gh; gl.viewport(0,0,gw,gh);
    active=1; for(var k2 in vis) vis[k2]=true;
    var bb=dataBBox(), zB=(zmin-zmid)*exag, zT=(zmax-zmid)*exag;
    var rx=(bb.x1-bb.x0)/2, ry=(bb.y1-bb.y0)/2, rz=(zT-zB)/2, R=Math.sqrt(rx*rx+ry*ry+rz*rz)||meshSpan()*0.5;
    cam.tgt=[(bb.x0+bb.x1)/2,(bb.y0+bb.y1)/2,(zB+zT)/2]; cam.dist=R/Math.sin(45*Math.PI/180/2)*1.1; cam.el=0.52;
    var az0=cam.az, tmp=document.createElement("canvas"); tmp.width=gw; tmp.height=gh; var t2=tmp.getContext("2d");
    var frames=[];
    for(var f=0;f<nF;f++){ cam.az=az0+f*(2*Math.PI/nF); renderScene(true);
      t2.clearRect(0,0,gw,gh); t2.drawImage(canvas,0,0); frames.push(new Uint8Array(t2.getImageData(0,0,gw,gh).data)); }
    active=sa; for(var k3 in vis) vis[k3]=sv[k3];
    cam.az=saz; cam.el=sel; cam.dist=sd; cam.tgt=stg;
    canvas.width=sw; canvas.height=sh; gl.viewport(0,0,sw,sh); positionLabels(renderScene(true)); draw();
    return {frames:frames, w:gw, h:gh};
  }
  // burn the panel caption (e.g. "BEFORE · 2026-08-01") into a standalone slide so each
  // individual PNG in the bundle is labelled with the imagery date, not just the montage.
  function labelledPanel(s){
    var pw=s.img.width, ih=s.img.height, bar=Math.max(30, Math.round(ih*0.06));
    var key=s.ov ? panelKey(s.img) : null;
    var iw=pw + (key ? key.extraW : 0);
    var c=document.createElement("canvas"); c.width=iw; c.height=ih+bar;
    var g=c.getContext("2d");
    g.fillStyle="#0b0e13"; g.fillRect(0,0,c.width,c.height);
    g.drawImage(s.img,0,0);
    if (key) drawKey(g, key);
    g.fillStyle="#e6ecf6"; g.textAlign="center"; g.textBaseline="middle";
    g.font="600 "+Math.round(bar*0.5)+"px sans-serif";
    g.fillText(s.cap||"", pw/2, ih+bar*0.5);
    return c;
  }
  // The standalone "AFTER + overlays" PNG in the ZIP carries its own key (the
  // slide has the Details block's legend instead): it travels alone, and colour
  // is the only thing saying which outline is which. Short names, only here.
  function keyName(name) {
    if (/cent(er|re) ?lines?/i.test(name)) return "Centerline";
    return String(name).replace(/\s*\(best\)\s*$/i, "");
  }
  function keyGeom() {
    var rows = layerMeta.filter(function (mm) { return vis[mm.name] !== false; });
    if (!rows.length) return null;
    var fs = Math.max(12, Math.round(figPanelSize().pxW/85));   // = the callout's
    var tfs = Math.round(fs*1.1), sw = Math.round(fs*0.95), gap = Math.round(fs*0.55);
    var g = document.createElement("canvas").getContext("2d");
    g.font = "600 "+tfs+"px sans-serif";
    var tw = g.measureText("Key").width;
    g.font = fs+"px sans-serif";
    rows.forEach(function (mm) { tw = Math.max(tw, sw + gap + g.measureText(keyName(mm.name)).width); });
    var padX = fs*0.7, padY = fs*0.6, lineH = fs*1.5, titleH = tfs*1.6;
    return { rows: rows, fs: fs, tfs: tfs, sw: sw, gap: gap, padX: padX, padY: padY,
             lineH: lineH, titleH: titleH,
             bw: Math.ceil(tw + 2*padX), bh: Math.ceil(titleH + rows.length*lineH + 2*padY) };
  }
  // Where the key goes on panel image img: the first corner (top-right, top-left,
  // bottom-right, bottom-left) with no ink under it or within a small gap; when
  // every corner is taken (a map panel is imagery edge to edge), a column added
  // on the right. Returns the key geometry plus x, y and extraW, or null.
  function panelKey(img) {
    var K = keyGeom(); if (!K) return null;
    var W = img.width, H = img.height, inset = Math.round(H*0.02), gap = Math.round(H*0.012);
    var E = inkExtents([img]);
    var spots = [["right", "top"], ["left", "top"], ["right", "bottom"], ["left", "bottom"]];
    for (var i = 0; i < spots.length; i++) {
      var left = spots[i][0] === "left", top = spots[i][1] === "top";
      var x0 = left ? inset : W - inset - K.bw, y0 = top ? inset : H - inset - K.bh;
      if (x0 < 0 || y0 < 0) continue;
      var ya = top ? 0 : Math.max(0, y0 - gap), yb = top ? Math.min(H-1, y0 + K.bh + gap) : H-1;
      var free = true;
      for (var y = ya; y <= yb && free; y++)
        free = left ? (E.lo[y] > x0 + K.bw + gap) : (E.hi[y] < x0 - gap);
      if (free) { K.x = x0; K.y = y0; K.extraW = 0; return K; }
    }
    K.x = W + inset; K.y = inset; K.extraW = K.bw + 2*inset;
    return K;
  }
  function drawKey(g, K) {
    g.save();
    g.fillStyle = "rgba(11,14,19,0.86)"; g.strokeStyle = "rgba(150,185,215,0.55)";
    g.lineWidth = Math.max(1, K.fs/18);
    g.beginPath(); g.rect(K.x, K.y, K.bw, K.bh); g.fill(); g.stroke();
    var x = K.x + K.padX, y = K.y + K.padY;
    g.textAlign = "left"; g.textBaseline = "middle";
    g.fillStyle = "#aeb9cc"; g.font = "600 "+K.tfs+"px sans-serif";
    g.fillText("Key", x, y + K.titleH*0.45);
    y += K.titleH;
    g.font = K.fs+"px sans-serif";
    K.rows.forEach(function (mm) {
      var cy = y + K.lineH/2;
      g.fillStyle = "rgb("+mm.color[0]+","+mm.color[1]+","+mm.color[2]+")";
      g.fillRect(x, cy - K.sw/2, K.sw, K.sw);
      g.strokeStyle = "rgba(255,255,255,0.45)"; g.lineWidth = 1;   // a near-black
      g.strokeRect(x+0.5, cy - K.sw/2 + 0.5, K.sw-1, K.sw-1);      // swatch vanishes
      g.fillStyle = "#e6ecf6"; g.fillText(keyName(mm.name), x + K.sw + K.gap, cy);
      y += K.lineH;
    });
    g.restore();
  }
  function buildBundle(fig, shots, status, done, opts){
    opts = opts || {};
    var zipName = opts.zipName || "landslide_3d_bundle.zip";
    try {
      var files=[{name:"slide.png", data:pngBytes(fig)}];
      var nm=opts.panelNames || ["before.png","after.png","after_overlays.png"];
      shots.forEach(function(s,i){ files.push({name:nm[i]||("panel"+(i+1)+".png"), data:pngBytes(labelledPanel(s))}); });
      if (opts.withOrbit !== false) {          // the map figure has no camera to orbit
        var orb=renderOrbitFrames(24, 480, 270);
        files.push({name:"orbit.gif", data:gifEncode(orb.frames, orb.w, orb.h, 16)});   // 16cs/frame = half speed
      }
      files.push({name:"imagery_details.txt", data:new TextEncoder().encode(detailsText())});
      var blob=new Blob([zipStore(files)], {type:"application/zip"});
      var a=document.createElement("a"); a.href=URL.createObjectURL(blob); a.download=zipName;
      document.body.appendChild(a); a.click();
      setTimeout(function(){ document.body.removeChild(a); URL.revokeObjectURL(a.href); }, 1500);
      status.textContent="Done ✓  "+zipName;
    } catch(e){ status.textContent="Error: "+(e&&e.message||e); }
    done();
  }

  // ---------- 2D map view: the imagery as acquired, NOT draped on terrain ----------
  // CFG.before_uri / after_uri are already north-up QGIS renders covering exactly the
  // scene extent, so a map panel is just that image drawn flat with the overlays
  // projected linearly into it -- no camera, no mesh, no exaggeration. Deliberately
  // reuses the 3D slide template (BEFORE | AFTER / AFTER+overlays | Details) so the
  // two figures read as one document, and adds the cartographic furniture a plan view
  // needs and a perspective view cannot carry: a true scale bar and a fixed north arrow.

  // Tick + title metrics in ONE place, because mapLayout has to reserve exactly the
  // room drawMapAxes then uses. A flat percentage of the panel height did not: the
  // text scales with pxW and the margin scaled with pxH, so on a wide panel (the
  // slide cell is ~2:1) "Distance E (km)" was drawn past the bottom of the canvas
  // and the montage cropped it mid-glyph, right where the caption starts.
  function mapAxisMetrics(pxW) {
    var fs = Math.max(13, Math.round(pxW/60)), tl = Math.max(6, pxW/130);
    // Degrees (CFG.map_grat, from the plugin) need one row of numbers under the
    // frame and no axis title -- "151.10° W" already says what it is. Distance
    // (no graticule: a CRS that would not transform) puts its title 1.9em under
    // the numbers' top. Either way: tick (tl) + 5 gap + a top-baselined glyph box
    // ~1.15em deep + ~0.35em breathing room.
    var ll = !!(CFG.map_grat && CFG.map_grat.length);
    return { fs: fs, tl: tl, ll: ll, below: tl + 5 + fs*(ll ? 1.5 : 3.4) };
  }
  function mapLayout(pxW, pxH) {
    var Wm = +CFG.width_m, Hm = +CFG.height_m, A = mapAxisMetrics(pxW);
    // margins: left for the latitude (northing) labels, bottom for longitude
    // (easting), right for half the last longitude label. The figure crops off
    // whatever these leave empty (inkBox), so they only have to be big enough --
    // the compass and scale bar sit inside the frame.
    var mL = Math.round(Math.max(pxW*0.120, A.tl + 5 + A.fs*4.6));
    var mR = Math.round(Math.max(pxW*0.030, A.fs*2.8));
    var mT = Math.round(Math.max(pxH*0.030, A.fs*0.7));   // a top latitude label's upper half
    var mB = Math.ceil(A.below);
    var aw = Math.max(10, pxW-mL-mR), ah = Math.max(10, pxH-mT-mB);
    var sc = Math.min(aw/Wm, ah/Hm);                 // pixels per ground metre
    var iw = Wm*sc, ih = Hm*sc;                      // letterboxed: aspect preserved
    return { x0: mL+(aw-iw)/2, y0: mT+(ah-ih)/2, iw: iw, ih: ih, s: sc, Wm: Wm, Hm: Hm };
  }
  function mapPx(L, x, y) {          // world (east, north) metres -> panel pixels
    return [ L.x0 + (x + L.Wm/2)*L.s, L.y0 + (L.Hm/2 - y)*L.s ];
  }
  // same unit rule as the 3D axes, so the two figures label distance identically
  function mapFmt(sp) { return sp>=3000 ? {scale:0.001,dec:1,unit:"km"} : {scale:1,dec:0,unit:"m"}; }
  function mapHalo(ctx, txt, x, y, fs, bold, align, base) {
    ctx.textAlign = align; ctx.textBaseline = base;
    ctx.font = (bold?"bold ":"") + fs + "px sans-serif";
    ctx.lineWidth = Math.max(2.5, fs/4); ctx.strokeStyle = "rgba(0,0,0,0.7)";
    ctx.lineJoin = "round"; ctx.strokeText(txt, x, y);
    ctx.fillStyle = "#f6f9ff"; ctx.fillText(txt, x, y);
  }
  // Where each meridian leaves the frame's bottom edge and each parallel its left
  // edge, in panel px along that edge, sorted. Found by intersecting the real
  // polylines rather than assuming one longitude per column: the scene's grid
  // north is not true north (UTM convergence), so meridians lean.
  function mapGratHits(L, G) {
    var out = { lon: [], lat: [] };
    (G || []).forEach(function (ln) {
      var lon = ln.axis === "lon", pts = ln.pts || [];
      var c = lon ? L.y0 + L.ih : L.x0;
      var lo = lon ? L.x0 : L.y0, hi = lon ? L.x0 + L.iw : L.y0 + L.ih;
      for (var i = 1; i < pts.length; i++) {
        var a = mapPx(L, pts[i-1][0], pts[i-1][1]), b = mapPx(L, pts[i][0], pts[i][1]);
        var av = lon ? a[1] : a[0], bv = lon ? b[1] : b[0];
        if (av === bv || (av-c)*(bv-c) > 0) continue;
        var t = (c-av)/(bv-av), u = lon ? a[0]+(b[0]-a[0])*t : a[1]+(b[1]-a[1])*t;
        if (u >= lo-0.5 && u <= hi+0.5) (lon ? out.lon : out.lat).push({ u: u, lab: ln.lab });
        break;
      }
    });
    out.lon.sort(function (p, q) { return p.u - q.u; });
    out.lat.sort(function (p, q) { return p.u - q.u; });
    return out;
  }
  function drawMapAxes(ctx, L, pxW, pxH) {
    var A = mapAxisMetrics(pxW), fs = A.fs, tl = A.tl;   // same numbers mapLayout reserved
    var fE = mapFmt(L.Wm), fN = mapFmt(L.Hm);
    var axC = "rgba(246,249,253,0.97)", lw = Math.max(2, pxW/900);
    ctx.save();
    ctx.strokeStyle = axC; ctx.lineWidth = lw;
    ctx.strokeRect(L.x0, L.y0, L.iw, L.ih);          // the map frame
    function tick(x0, y0, x1, y1) {
      ctx.strokeStyle = axC; ctx.lineWidth = lw;
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
    }
    if (A.ll) {                                      // degrees, like the location panel
      var hits = mapGratHits(L, CFG.map_grat), yb = L.y0 + L.ih, right = -1e9, low = -1e9;
      // A label that would touch its neighbour is dropped and its line keeps a
      // shorter, unlabelled minor tick.
      hits.lon.forEach(function (h) {                // bottom: longitude, W -> E
        ctx.font = fs + "px sans-serif";
        var w = ctx.measureText(h.lab).width;
        if (h.u - w/2 < right + fs*0.8) { tick(h.u, yb, h.u, yb + tl*0.55); return; }
        right = h.u + w/2;
        tick(h.u, yb, h.u, yb + tl);
        mapHalo(ctx, h.lab, h.u, yb + tl + 5, fs, false, "center", "top");
      });
      hits.lat.forEach(function (h) {                // left: latitude, top -> bottom
        if (h.u - fs*0.6 < low) { tick(L.x0, h.u, L.x0 - tl*0.55, h.u); return; }
        low = h.u + fs*0.6;
        tick(L.x0, h.u, L.x0 - tl, h.u);
        mapHalo(ctx, h.lab, L.x0 - tl - 5, h.u, fs, false, "right", "middle");
      });
      ctx.restore();
      return;
    }
    niceTicks(0, L.Wm, 7).forEach(function (v) {     // bottom: distance east
      if (v < -1 || v > L.Wm+1) return;
      var px = L.x0 + v*L.s;
      ctx.strokeStyle = axC; ctx.lineWidth = lw;
      ctx.beginPath(); ctx.moveTo(px, L.y0+L.ih); ctx.lineTo(px, L.y0+L.ih+tl); ctx.stroke();
      mapHalo(ctx, (v*fE.scale).toFixed(fE.dec), px, L.y0+L.ih+tl+5, fs, false, "center", "top");
    });
    mapHalo(ctx, "Distance E ("+fE.unit+")", L.x0+L.iw/2, L.y0+L.ih+tl+5+fs*1.9,
            fs, true, "center", "top");
    niceTicks(0, L.Hm, 7).forEach(function (v) {     // left: distance north, 0 at the bottom
      if (v < -1 || v > L.Hm+1) return;
      var py = L.y0 + L.ih - v*L.s;
      ctx.strokeStyle = axC; ctx.lineWidth = lw;
      ctx.beginPath(); ctx.moveTo(L.x0, py); ctx.lineTo(L.x0-tl, py); ctx.stroke();
      mapHalo(ctx, (v*fN.scale).toFixed(fN.dec), L.x0-tl-5, py, fs, false, "right", "middle");
    });
    ctx.save();
    ctx.translate(L.x0-tl-5-fs*2.6, L.y0+L.ih/2); ctx.rotate(-Math.PI/2);
    mapHalo(ctx, "Distance N ("+fN.unit+")", 0, 0, fs, true, "center", "middle");
    ctx.restore();
    ctx.restore();
  }
  function drawMapNorthArrow(ctx, L, pxW) {
    // pad clears the "N" glyph too: it reaches ~R + 0.34R (arrowhead) + 0.35R (half
    // cap height) above the centre, so a 1.6R inset clipped it against the map frame.
    var R = Math.max(16, pxW/42), pad = 1.9*R+10;
    var cx = L.x0 + L.iw - pad, cy = L.y0 + pad, Ln = R*0.85, ah = Ln*0.4;
    ctx.save();
    ctx.lineWidth = Math.max(2, pxW/650);
    ctx.beginPath(); ctx.arc(cx, cy, R, 0, 2*Math.PI);
    ctx.fillStyle = "rgba(11,14,19,0.55)"; ctx.fill();     // plate: readable over snow
    ctx.strokeStyle = "rgba(255,255,255,0.35)"; ctx.stroke();
    ctx.strokeStyle = "rgba(240,244,250,0.95)";
    ctx.beginPath(); ctx.moveTo(cx, cy+Ln*0.6); ctx.lineTo(cx, cy-Ln); ctx.stroke();
    ctx.fillStyle = "rgba(240,244,250,0.95)";
    ctx.beginPath(); ctx.moveTo(cx, cy-Ln);
    ctx.lineTo(cx-ah*0.42, cy-Ln+ah); ctx.lineTo(cx+ah*0.42, cy-Ln+ah);
    ctx.closePath(); ctx.fill();
    // haloed: the "N" sits outside the compass plate, straight onto the imagery, and
    // a plain white glyph disappears on the snow these scenes are usually full of.
    mapHalo(ctx, "N", cx, cy-R-ah*0.5, Math.round(R*0.7), true, "center", "middle");
    ctx.restore();
  }
  function drawMapScaleBar(ctx, L, pxW, pxH) {
    // round ground distance nearest ~22% of the map width: 1/2/2.5/5/10 x 10^n
    var target = L.Wm*0.22;
    if (!(target > 0)) return;
    var pw = Math.pow(10, Math.floor(Math.log(target)/Math.LN10));
    var len = pw;
    [1,2,2.5,5,10].forEach(function (k) { if (k*pw <= target) len = k*pw; });
    var bw = len*L.s, h = Math.max(7, Math.round(pxH*0.013));
    var x = L.x0 + L.iw - bw - Math.round(pxW*0.018);
    var y = L.y0 + L.ih - h - Math.round(pxH*0.030);
    var txt = (len >= 1000) ? (len/1000) + " km" : Math.round(len) + " m";
    var fs = Math.max(12, Math.round(pxW/72));
    ctx.save();
    ctx.font = "bold "+fs+"px sans-serif";
    var tw = ctx.measureText(txt).width;
    var padx = Math.round(fs*0.5), pady = Math.round(fs*0.35);
    var plw = Math.max(bw, tw) + padx*2, plh = h + fs + pady*3, cx = x + bw/2;
    ctx.fillStyle = "rgba(11,14,19,0.62)";               // plate, so it reads on bright snow
    ctx.fillRect(cx-plw/2, y-fs-pady*2, plw, plh);
    ctx.fillStyle = "#f6f9ff"; ctx.fillRect(x, y, bw, h);
    ctx.fillStyle = "#0b0e13"; ctx.fillRect(x+bw/2, y, bw/2, h);   // alternating halves
    ctx.strokeStyle = "#f6f9ff"; ctx.lineWidth = Math.max(1, pxW/1400);
    ctx.strokeRect(x, y, bw, h);
    ctx.fillStyle = "#f6f9ff"; ctx.textAlign = "center"; ctx.textBaseline = "alphabetic";
    ctx.fillText(txt, cx, y-pady);
    ctx.restore();
  }
  // ---------- the location panel: where on Earth this scene is ----------
  // The map slide's fourth cell used to repeat the Details block the 3D slide
  // already carries; a reader who does not know the valley in the other three
  // panels needs the other thing entirely. Everything drawn here is baked into
  // CFG.locator by locator_map.py (metres in an equal-area projection centred ON
  // the event, y north), so the panel needs no basemap, no tiles and no network
  // -- this file still opens offline, and toDataURL stays untainted.
  function locLayout(pxW, pxH) {
    // Exactly as tall as, and level with, the map frame of the same-sized panel:
    // this frame sits beside the "AFTER + overlays" map, the figure crops all four
    // panels to the same rows, and a locator floating at its own height reads as
    // a mistake. Square window, centred in the panel.
    var W = 2*(+CFG.locator.half_m), M = mapLayout(pxW, pxH);
    var iw = Math.max(10, Math.min(M.ih, pxW*0.92));
    return { x0: (pxW-iw)/2, y0: M.y0 + (M.ih-iw)/2, iw: iw, ih: iw,
             s: iw/W, Wm: W, Hm: W };
  }
  function locTrace(g, L, pts) {
    for (var i=0;i<pts.length;i++) { var q = mapPx(L, pts[i][0], pts[i][1]);
      if (i) g.lineTo(q[0], q[1]); else g.moveTo(q[0], q[1]); }
  }
  // Where a graticule line leaves the frame, so its label can ride that edge:
  // parallels off the left (then right), meridians off the top (then bottom) --
  // the top edge, not the bottom, so the labels never fight the scale bar.
  function locFrameHit(L, pts, axis) {
    var edges = (axis === "lat")
      ? [["x", L.x0, "left"], ["x", L.x0+L.iw, "right"]]
      : [["y", L.y0, "top"], ["y", L.y0+L.ih, "bottom"]];
    for (var e=0;e<edges.length;e++) {
      var horiz = edges[e][0] === "x", c = edges[e][1];
      for (var i=1;i<pts.length;i++) {
        var a = mapPx(L, pts[i-1][0], pts[i-1][1]), b = mapPx(L, pts[i][0], pts[i][1]);
        var av = horiz ? a[0] : a[1], bv = horiz ? b[0] : b[1];
        if (av === bv || (av-c)*(bv-c) > 0) continue;
        var t = (c-av)/(bv-av);
        var x = horiz ? c : a[0]+(b[0]-a[0])*t, y = horiz ? a[1]+(b[1]-a[1])*t : c;
        if (x >= L.x0-0.5 && x <= L.x0+L.iw+0.5 && y >= L.y0-0.5 && y <= L.y0+L.ih+0.5)
          return { x: x, y: y, edge: edges[e][2] };
      }
    }
    return null;
  }
  function locStar(g, x, y, r) {
    g.beginPath();
    for (var i=0;i<10;i++) {
      var a = -Math.PI/2 + i*Math.PI/5, rr = (i%2) ? r*0.42 : r;
      var px = x + Math.cos(a)*rr, py = y + Math.sin(a)*rr;
      if (i) g.lineTo(px, py); else g.moveTo(px, py);
    }
    g.closePath();
  }
  function locatorPanel(pxW, pxH) {
    var LOC = CFG.locator || {};
    var cc = document.createElement("canvas"); cc.width = pxW; cc.height = pxH;
    var g = cc.getContext("2d");
    g.fillStyle = "#0b0e13"; g.fillRect(0, 0, pxW, pxH);
    var L = locLayout(pxW, pxH), fs = Math.max(12, Math.round(pxW/78));
    var haveIm = !!(locBasemap && locBasemap.complete && locBasemap.naturalWidth);
    g.save();
    g.beginPath(); g.rect(L.x0, L.y0, L.iw, L.ih); g.clip();
    if (haveIm) {                                                       // Esri imagery
      g.imageSmoothingEnabled = true; g.imageSmoothingQuality = "high";
      g.drawImage(locBasemap, L.x0, L.y0, L.iw, L.ih);
    } else {
      g.fillStyle = "#0d1622"; g.fillRect(L.x0, L.y0, L.iw, L.ih);      // sea
    }
    g.lineJoin = "round";
    // The rings run past the frame on purpose (locator_map clips generously in
    // lon/lat, not to the window), so the canvas clip above is what ends them --
    // a polygon cut exactly at the frame would draw its cut edge as coastline.
    // Over real imagery the coast is already visible, so the land is not filled
    // and only a thin outline rides it for legibility.
    (LOC.land || []).forEach(function (poly) {
      g.beginPath();
      poly.forEach(function (ring) { locTrace(g, L, ring); g.closePath(); });
      if (!haveIm) { g.fillStyle = "#36455a"; g.fill("evenodd"); }      // land + lakes
      g.strokeStyle = haveIm ? "rgba(255,255,255,0.38)" : "rgba(158,180,206,0.85)";
      g.lineWidth = Math.max(1, L.iw/(haveIm ? 760 : 620)); g.stroke();
    });
    g.strokeStyle = haveIm ? "rgba(255,255,255,0.24)" : "rgba(214,228,246,0.22)";
    g.lineWidth = Math.max(1, L.iw/900);
    (LOC.grat || []).forEach(function (ln) {
      g.beginPath(); locTrace(g, L, ln.pts); g.stroke();
    });
    g.restore();
    (LOC.grat || []).forEach(function (ln) {
      var h = locFrameHit(L, ln.pts, ln.axis); if (!h) return;
      if (h.edge === "left")  mapHalo(g, ln.lab, h.x+6, h.y, fs, false, "left", "middle");
      if (h.edge === "right") mapHalo(g, ln.lab, h.x-6, h.y, fs, false, "right", "middle");
      if (h.edge === "top")   mapHalo(g, ln.lab, h.x, h.y+6, fs, false, "center", "top");
      if (h.edge === "bottom")mapHalo(g, ln.lab, h.x, h.y-6, fs, false, "center", "alphabetic");
    });
    var q = mapPx(L, 0, 0), r = Math.max(9, L.iw/34);   // the event: always dead centre
    locStar(g, q[0], q[1], r);
    g.strokeStyle = "rgba(0,0,0,0.85)"; g.lineWidth = Math.max(1.5, r/5); g.stroke();
    g.fillStyle = "#ff4d4d"; g.fill();
    if (LOC.label) mapHalo(g, LOC.label, q[0], q[1]-r-5, fs, true, "center", "alphabetic");
    g.strokeStyle = "rgba(246,249,253,0.97)"; g.lineWidth = Math.max(2, pxW/900);
    g.strokeRect(L.x0, L.y0, L.iw, L.ih);
    drawMapScaleBar(g, L, pxW, pxH);
    // Imagery credit, required by Esri's terms — bottom-left, clear of the
    // scale bar in the opposite corner.
    if (haveIm && LOC.basemap_attrib)
      mapHalo(g, LOC.basemap_attrib, L.x0 + 6, L.y0 + L.ih - 6,
              Math.max(9, Math.round(pxW/112)), false, "left", "alphabetic");
    return cc;
  }
  function locatorCaption() {
    var LOC = CFG.locator || {}, la = +LOC.lat, lo = +LOC.lon, t = "LOCATION";
    if (LOC.place) t += " · " + LOC.place;
    if (la === la && lo === lo)
      t += " · " + Math.abs(la).toFixed(3) + "° " + (la >= 0 ? "N" : "S") + "  "
                 + Math.abs(lo).toFixed(3) + "° " + (lo >= 0 ? "E" : "W");
    return t;
  }
  function drawMapOverlays(ctx, L) {
    ctx.save();
    ctx.beginPath(); ctx.rect(L.x0, L.y0, L.iw, L.ih); ctx.clip();
    var lwB = Math.max(1.5, L.iw/420);
    function trace(pts) {
      ctx.beginPath();
      for (var i=0;i<pts.length;i++) { var q = mapPx(L, pts[i][0], pts[i][1]);
        if (i) ctx.lineTo(q[0], q[1]); else ctx.moveTo(q[0], q[1]); }
    }
    // Paint order, bottom to top -- the same as the 3D view (see paintRank):
    // fills largest-first, so a nested source zone stays visible on top of the
    // total-area polygon; then lines, so the centerline runs UNDER the outlines;
    // then outlines largest-first (total area, source area on top); then points.
    var rings = [];
    (CFG.polys || []).forEach(function (P) {
      if (P.name && !vis[P.name]) return;
      var fc = P.color || [255,80,80], lc = P.line_color || fc;
      var fa = (P.fill_alpha != null) ? P.fill_alpha : 0.55;
      (P.rings || []).forEach(function (R) {
        var out = R.outline || []; if (out.length < 2) return;
        var a = 0;
        for (var i=0;i<out.length;i++) { var u=out[i], v=out[(i+1)%out.length];
          a += u[0]*v[1] - v[0]*u[1]; }
        rings.push({ out: out, fc: fc, lc: lc, fa: fa, area: Math.abs(a)/2,
                     hasFill: (P.fill !== false), hasLine: (P.outline !== false) });
      });
    });
    rings.sort(function (a, b) { return b.area - a.area; });
    rings.forEach(function (F) {
      if (!F.hasFill) return;
      trace(F.out); ctx.closePath();
      ctx.fillStyle = "rgba("+F.fc[0]+","+F.fc[1]+","+F.fc[2]+","+F.fa+")"; ctx.fill();
    });
    (CFG.lines || []).forEach(function (LN) {          // centerline etc: white casing
      if (LN.name && !vis[LN.name]) return;
      var c = LN.color || [90,190,255];
      (LN.paths || []).forEach(function (path) {
        if (path.length < 2) return;
        trace(path);
        ctx.lineCap = "round"; ctx.lineJoin = "round";
        ctx.strokeStyle = "rgba(255,255,255,0.85)"; ctx.lineWidth = lwB*3.0; ctx.stroke();
        ctx.strokeStyle = "rgb("+c[0]+","+c[1]+","+c[2]+")"; ctx.lineWidth = lwB*1.6; ctx.stroke();
      });
    });
    rings.forEach(function (F) {
      if (!F.hasLine) return;
      trace(F.out); ctx.closePath();
      ctx.lineCap = "butt"; ctx.lineJoin = "miter";
      ctx.strokeStyle = "rgba(0,0,0,0.55)"; ctx.lineWidth = lwB*2.4; ctx.stroke();
      ctx.strokeStyle = "rgb("+F.lc[0]+","+F.lc[1]+","+F.lc[2]+")";
      ctx.lineWidth = lwB*1.3; ctx.stroke();
    });
    var fsP = Math.max(11, Math.round(L.iw/58));
    (CFG.points || []).forEach(function (PT) {          // crown/tip/epicentre markers
      if (PT.name && !vis[PT.name]) return;
      var c = PT.color || [255,220,60], co = PT.coords || [], lb = PT.labels || [];
      co.forEach(function (pt, i) {
        var q = mapPx(L, pt[0], pt[1]), r = Math.max(4, L.iw/150);
        ctx.beginPath(); ctx.arc(q[0], q[1], r, 0, 2*Math.PI);
        ctx.fillStyle = "rgb("+c[0]+","+c[1]+","+c[2]+")"; ctx.fill();
        ctx.strokeStyle = "rgba(0,0,0,0.75)"; ctx.lineWidth = Math.max(1, lwB); ctx.stroke();
        if (lb[i]) mapHalo(ctx, lb[i], q[0], q[1]-r-4, fsP, true, "center", "alphabetic");
      });
    });
    ctx.restore();
  }
  function mapPanel(side, showOv, pxW, pxH) {
    var cc = document.createElement("canvas"); cc.width = pxW; cc.height = pxH;
    var g = cc.getContext("2d");
    g.fillStyle = "#0b0e13"; g.fillRect(0, 0, pxW, pxH);
    var L = mapLayout(pxW, pxH), im = srcImgs[side];
    if (im) {
      g.imageSmoothingEnabled = true; g.imageSmoothingQuality = "high";
      g.drawImage(im, L.x0, L.y0, L.iw, L.ih);
    }
    if (showOv) drawMapOverlays(g, L);
    drawMapAxes(g, L, pxW, pxH);
    drawMapNorthArrow(g, L, pxW);
    drawMapScaleBar(g, L, pxW, pxH);
    return cc;
  }
  // ---------- fit-to-content: cut the dead air out of a figure ----------
  // Every panel is rendered at one fixed 2:1 size (figPanelSize) and nothing in
  // one is 2:1: a map panel is a square scene plus its labels, the 3D panel an
  // oblique block. A fixed 16:9 slide letterboxed every one of them in black, so
  // instead each figure's panels are cropped to what was actually drawn and the
  // slide is sized to the result (composeFigure).
  function figPanelSize() {
    // the old 1920x1080 slide's 2x2 cell, 2x supersampled -- kept because every
    // font and line weight is sized off the panel, so they come out as before
    var FW=1920, FH=1080, m=24, TH=54, capH=28;
    var colW = Math.floor((FW - 3*m)/2), rowH = Math.floor((FH - TH - 3*m)/2);
    return { pxW: colW*2, pxH: (rowH - capH)*2 };
  }
  // Per row, the left-most and right-most pixel that is not the background
  // (#0b0e13, also the WebGL clear colour), over the UNION of the panels: one
  // crop for all of them keeps a before/after pair pixel-registered.
  function inkExtents(canvases) {
    var W = canvases[0].width, H = canvases[0].height;
    var lo = new Int32Array(H).fill(W), hi = new Int32Array(H).fill(-1);
    function ink(d, i) {
      return Math.abs(d[i]-11) > 8 || Math.abs(d[i+1]-14) > 8 || Math.abs(d[i+2]-19) > 8;
    }
    canvases.forEach(function (c) {
      var d = c.getContext("2d").getImageData(0, 0, W, H).data;
      for (var y = 0; y < H; y++) {
        var r = y*W*4, x;
        for (x = 0; x < lo[y]; x++) if (ink(d, r + x*4)) { lo[y] = x; break; }
        for (x = W-1; x > hi[y]; x--) if (ink(d, r + x*4)) { hi[y] = x; break; }
      }
    });
    return { W: W, H: H, lo: lo, hi: hi };
  }
  function inkBox(E, pad) {                // bounding rect of all of it, + pad
    var x0 = E.W, x1 = -1, y0 = -1, y1 = -1;
    for (var y = 0; y < E.H; y++) if (E.hi[y] >= 0) {
      if (y0 < 0) y0 = y;
      y1 = y;
      if (E.lo[y] < x0) x0 = E.lo[y];
      if (E.hi[y] > x1) x1 = E.hi[y];
    }
    if (y0 < 0) return { x0: 0, y0: 0, x1: E.W, y1: E.H };      // blank: keep it all
    return { x0: Math.max(0, x0-pad), y0: Math.max(0, y0-pad),
             x1: Math.min(E.W, x1+1+pad), y1: Math.min(E.H, y1+1+pad) };
  }
  // Room for furniture pinned to a top corner of the crop instead of to the
  // terrain (the metrics callout): w px in from that side, h tall,
  // dy below the crop's top. If anything drawn in those rows would sit under
  // it, widen the crop sideways until it clears by gap -- the crop only ever
  // grows, so nothing that was drawn is cut.
  function reserveCorner(E, R, w, h, side, dy, gap) {
    var ya = Math.max(0, Math.floor(R.y0 + dy)), yb = Math.min(E.H, Math.ceil(R.y0 + dy + h));
    var lo = E.W, hi = -1;
    for (var y = ya; y < yb; y++) if (E.hi[y] >= 0) {
      if (E.lo[y] < lo) lo = E.lo[y];
      if (E.hi[y] > hi) hi = E.hi[y];
    }
    if (hi < 0) return R;
    if (side === "left") R.x0 = Math.max(0, Math.min(R.x0, lo - gap - w));
    else R.x1 = Math.min(E.W, Math.max(R.x1, hi + 1 + gap + w));
    return R;
  }
  function cropCanvas(src, R) {
    var c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(R.x1 - R.x0));
    c.height = Math.max(1, Math.round(R.y1 - R.y0));
    var g = c.getContext("2d");
    g.fillStyle = "#0b0e13"; g.fillRect(0, 0, c.width, c.height);
    g.drawImage(src, -Math.round(R.x0), -Math.round(R.y0));
    return c;
  }
  function exportMapFigure() {
    if (!srcImgs[0] || !srcImgs[1]) {
      alert("The before/after imagery is still decoding — try again in a moment.");
      return;
    }
    // the same panel size as exportFigure(), so the 3D and map figures match
    var P = figPanelSize(), pxW = P.pxW, pxH = P.pxH;
    var shots = [
      { cap: "BEFORE" + (CFG.before_date ? " · " + CFG.before_date : ""), side:0, ov:false },
      { cap: "AFTER" + (CFG.after_date ? " · " + CFG.after_date : ""), side:1, ov:false },
      { cap: "AFTER + overlays" + (CFG.after_date ? " · " + CFG.after_date : ""), side:1, ov:true }
    ].map(function (pn) { return { img: mapPanel(pn.side, pn.ov, pxW, pxH), cap: pn.cap, ov: pn.ov }; });
    // One crop for the three maps (they share mapLayout, so it only trims margins)...
    var pad = Math.round(pxH*0.02);
    var R = inkBox(inkExtents(shots.map(function (s) { return s.img; })), pad);
    shots.forEach(function (s) { s.img = cropCanvas(s.img, R); });
    // Fourth cell: the location map, when the export could build one. The dates
    // are already under each panel and the rest of the Details block is on the
    // 3D slide, so the cell is better spent saying WHERE this is. No locator
    // (no world map on this QGIS install) falls back to the old Details block.
    var hasLoc = !!(CFG.locator && +CFG.locator.half_m > 0);
    if (hasLoc) {
      // ...and the SAME rows for the locator (locLayout put its frame level with
      // the maps'), centred on its own frame.
      var LL = locLayout(pxW, pxH), w = Math.max(R.x1 - R.x0, Math.ceil(LL.iw) + 2*pad);
      var lx = Math.round(LL.x0 + LL.iw/2 - w/2);
      shots.push({ img: cropCanvas(locatorPanel(pxW, pxH), {x0: lx, y0: R.y0, x1: lx + w, y1: R.y1}),
                   cap: locatorCaption() });
    }
    composeFigure(shots, {
      title: (CFG.title || "Landslide") + " — map view",
      hideDetails: hasLoc,
      detailRows: [["Coordinate system", CFG.crs || "—"],
                   ["Before image", CFG.before_date || "—"],
                   ["After image", CFG.after_date || "—"]],
      fileName: "landslide_map_figure.png",
      zipName: "landslide_map_bundle.zip",
      zipLabel: "⬇ Download ZIP (slide + panels)",
      panelNames: ["map_before.png", "map_after.png", "map_after_overlays.png",
                   "map_location.png"],
      withOrbit: false
    });
  }
  function exportFigure() {
    // 2x2 grid: Before | After / After+overlays | Details, sized to fit (composeFigure)
    var P = figPanelSize(), pxW = P.pxW, pxH = P.pxH;
    var panels = [
      { cap: "BEFORE" + (CFG.before_date ? " · " + CFG.before_date : ""), side:0, ov:false },
      { cap: "AFTER" + (CFG.after_date ? " · " + CFG.after_date : ""), side:1, ov:false },
      { cap: "AFTER + overlays" + (CFG.after_date ? " · " + CFG.after_date : ""), side:1, ov:true }
    ];
    var sw=canvas.width, sh=canvas.height, sa=active, sv={}; for (var k in vis) sv[k]=vis[k];
    canvas.width=pxW; canvas.height=pxH; gl.viewport(0,0,pxW,pxH);   // fixed render size
    // Camera: keep the orientation the user framed in the live viewer (WYSIWYG).
    // Only distance + target are re-fitted (bounding-sphere) so the whole box stays
    // in frame at that angle -- no clipped corners, whatever angle they chose.
    var scam = { az:cam.az, el:cam.el, dist:cam.dist, tgt:cam.tgt.slice() };
    // reserve margin for the labels: left (elevation) + bottom (distance) big,
    // right + top small. Box fills the rest and is panned into it.
    fitView({L:0.13, R:0.075, T:0.07, B:0.085});
    var shots=[];
    panels.forEach(function (pn) {
      active = pn.side;
      for (var k in vis) vis[k] = pn.ov ? sv[k] : false;
      var mvp = renderScene(true);
      var cc = document.createElement("canvas"); cc.width=pxW; cc.height=pxH;
      var g = cc.getContext("2d"); g.drawImage(canvas, 0, 0);
      drawAxes(g, mvp, pxW, pxH);
      if (pn.ov) drawPeakLabels(g, mvp, pxW, pxH);
      shots.push({ img: cc, cap: pn.cap, ov: pn.ov, mvp: mvp });
    });
    active=sa; for (var k in vis) vis[k]=sv[k];
    cam.az=scam.az; cam.el=scam.el; cam.dist=scam.dist; cam.tgt=scam.tgt;
    canvas.width=sw; canvas.height=sh; gl.viewport(0,0,sw,sh);       // restore live view
    positionLabels(renderScene(true));
    draw();
    // Crop to what the three panels drew (terrain, block, axes, labels), then make
    // room for the one thing pinned to a CORNER rather than to the terrain: the
    // metrics callout (top, opposite the scar). No north arrow on the 3D figure.
    var E = inkExtents(shots.map(function (s) { return s.img; }));
    var pad = Math.round(pxH*0.02), gap = Math.round(pxH*0.012), R = inkBox(E, pad);
    var ovS = shots.filter(function (s) { return s.ov; })[0];
    var co = ovS ? calloutGeom(ovS.img.getContext("2d"), ovS.mvp, pxW, pxH, R) : null;
    if (co) reserveCorner(E, R, co.inset + co.bw, co.bh, co.onLeft ? "left" : "right", co.dy, gap);
    shots.forEach(function (s) {
      var g = s.img.getContext("2d");
      if (s.ov && co) drawLandslideAnnotations(g, s.mvp, pxW, pxH, R, co.onLeft);
      s.img = cropCanvas(s.img, R);
    });
    composeFigure(shots);
  }
  // The overlay legend normally lives in the Details block. When a slide spends
  // that cell on something else it moves up into the title bar -- beside the
  // title when there is room, on its own row under it when the slide is too
  // narrow -- rather than being dropped: colour is the ONLY thing identifying
  // what is outlined in the "+ overlays" panel.
  function legendWidth(g, fs) {
    var sw = Math.round(fs*0.95), gap = 9, sep = 26, total = -sep;
    g.font = fs + "px sans-serif";
    layerMeta.forEach(function (mm) { total += sw + gap + g.measureText(mm.name).width + sep; });
    return Math.max(0, total);
  }
  function drawFigureLegend(g, L, titleW) {
    if (!layerMeta.length) return;
    var row = L.legendRow, avail = row ? L.FW - L.m*2 : L.FW - L.m*2 - titleW - 40;
    var fs = (legendWidth(g, 16) > avail) ? 13 : 16, total = legendWidth(g, fs);
    var sw = Math.round(fs*0.95), gap = 9, sep = 26;
    var x = row ? L.m : L.FW - L.m - Math.min(total, avail), y = row ? L.TB + 14 : L.TB/2 + 4;
    g.font = fs + "px sans-serif"; g.textAlign = "left"; g.textBaseline = "middle";
    layerMeta.forEach(function (mm) {
      var w = sw + gap + g.measureText(mm.name).width;
      if (x + w > L.FW - L.m + 0.5) return;          // out of bar; drop the rest
      g.fillStyle = "rgb("+mm.color[0]+","+mm.color[1]+","+mm.color[2]+")";
      g.fillRect(x, y-sw/2, sw, sw);
      g.strokeStyle = "rgba(255,255,255,0.45)"; g.lineWidth = 1;   // a near-black
      g.strokeRect(x+0.5, y-sw/2+0.5, sw-1, sw-1);                 // swatch vanishes
      g.fillStyle = "#cbd5e6"; g.fillText(mm.name, x+sw+gap, y);
      x += w + sep;
    });
  }
  function figureDetailRows(opts) {
    return (opts.detailRows ||
            [["Coordinate system", CFG.crs||"—"],
             ["Vertical exaggeration", "×"+(+CFG.exaggeration||1)],
             ["Before image", CFG.before_date||"—"],
             ["After image", CFG.after_date||"—"]])
      .concat((CFG.extra_details||[]).filter(function (kv) { return !!kv[1]; }));
  }
  // The 3D slide's Details block as plain text, for imagery_details.txt in both figure
  // ZIPs: the full set of rows (the map slide prints fewer, or a locator instead),
  // the overlay names its legend shows, and how each source in the metadata CSV
  // was searched.
  function detailsText() {
    var L = ["Landslide figure details", ""];
    if (CFG.event_id) L.push("event_id: " + CFG.event_id);
    figureDetailRows({}).forEach(function (kv) { L.push(kv[0] + ": " + kv[1]); });
    if (layerMeta.length) {
      L.push("", "Overlays:");
      layerMeta.forEach(function (mm) { L.push("  " + mm.name); });
    }
    var srch = (CFG.scene_csv && CFG.scene_csv.searches) || [];
    if (srch.length) {                       // the CSV's rows, and how they were found
      L.push("", "How each source was searched:");
      srch.forEach(function (s) { L.push("  " + s); });
    }
    return L.join("\r\n") + "\r\n";
  }
  function detailsWidth(g, rows) {          // the Details cell's text, widest line
    g.font = "bold 22px sans-serif";
    var w = g.measureText("Details").width;
    g.font = "17px sans-serif";
    rows.forEach(function (kv) { w = Math.max(w, 210 + g.measureText(String(kv[1])).width); });
    g.font = "16px sans-serif";
    layerMeta.forEach(function (mm) { w = Math.max(w, 24 + g.measureText(mm.name).width); });
    return Math.ceil(w) + 16;
  }
  function composeFigure(shots, opts) {
    opts = opts || {};
    // The slide is sized to its panels instead of the panels being letterboxed
    // into a fixed 16:9 slide: 1080 px tall as before, and only as wide as the
    // cropped panels (or the Details text) need. Every panel is scaled to one
    // row height, so the four line up whatever their own widths.
    var FH = 1080, m = 24, TB = 54, capH = 28;
    var ttl = opts.title || (CFG.title||"Landslide 3D");
    var meas = document.createElement("canvas").getContext("2d");
    meas.font = "bold 26px sans-serif";
    var titleW = meas.measureText(ttl).width;
    var rows = opts.hideDetails ? [] : figureDetailRows(opts);
    var detW = opts.hideDetails ? 0 : detailsWidth(meas, rows);
    function geom(TH) {
      var rowH = Math.floor((FH - TH - 3*m)/2), imgH = rowH - capH, colW = detW;
      shots.forEach(function (s) {
        colW = Math.max(colW, Math.ceil(s.img.width * imgH / s.img.height)); });
      colW = Math.max(colW, Math.ceil((titleW - m)/2));          // the title fits
      return { FW: 3*m + 2*colW, FH: FH, m: m, TB: TB, TH: TH, capH: capH,
               colW: colW, rowH: rowH, imgH: imgH, legendRow: false };
    }
    var L = geom(TB);
    if (opts.hideDetails && layerMeta.length &&
        titleW + 40 + legendWidth(meas, 16) > L.FW - 2*m) {
      L = geom(TB + 28); L.legendRow = true;      // no room beside the title
    }
    var fig = document.createElement("canvas"); fig.width=L.FW; fig.height=L.FH;
    var g = fig.getContext("2d");
    g.fillStyle = "#0b0e13"; g.fillRect(0,0,L.FW,L.FH);
    g.fillStyle = "#f2f5fb"; g.font = "bold 26px sans-serif";
    g.textAlign = "left"; g.textBaseline = "middle";
    g.fillText(ttl, L.m, L.TB/2 + 4);
    if (opts.hideDetails) drawFigureLegend(g, L, titleW);
    var cells = [ [L.m, L.TH+L.m], [2*L.m+L.colW, L.TH+L.m],
                  [L.m, L.TH+2*L.m+L.rowH], [2*L.m+L.colW, L.TH+2*L.m+L.rowH] ];
    shots.forEach(function (s, i) {
      var x=cells[i][0], y=cells[i][1], dw=s.img.width*L.imgH/s.img.height;
      g.imageSmoothingEnabled = true; g.imageSmoothingQuality = "high";
      g.drawImage(s.img, x + (L.colW-dw)/2, y, dw, L.imgH);
      g.strokeStyle="rgba(255,255,255,0.18)"; g.lineWidth=1; g.strokeRect(x,y,L.colW,L.imgH);
      g.fillStyle="#e6ecf6"; g.font="600 17px sans-serif";
      g.textAlign="center"; g.textBaseline="middle";
      g.fillText(s.cap, x+L.colW/2, y+L.imgH+L.capH/2);
    });
    // details cell (bottom-right) — unless a fourth panel has claimed it
    if (!opts.hideDetails) {
      var ix=cells[3][0], iy=cells[3][1], yy=iy+8;
      g.textAlign="left"; g.textBaseline="top";
      g.fillStyle="#f2f5fb"; g.font="bold 22px sans-serif"; g.fillText("Details", ix, yy); yy+=38;
      g.font="17px sans-serif";
      rows.forEach(function (kv) {
        g.fillStyle="#8ea0bd"; g.fillText(kv[0]+":", ix, yy);
        g.fillStyle="#e6ecf6"; g.fillText(kv[1], ix+210, yy); yy+=27;
      });
      yy+=14;
      if (layerMeta.length) {
        g.fillStyle="#aeb9cc"; g.font="600 18px sans-serif"; g.fillText("Overlays", ix, yy); yy+=30;
        g.font="16px sans-serif";
        layerMeta.forEach(function (mm) {
          g.fillStyle="rgb("+mm.color[0]+","+mm.color[1]+","+mm.color[2]+")";
          g.fillRect(ix, yy, 16, 16);
          g.fillStyle="#e6ecf6"; g.fillText(mm.name, ix+24, yy+1); yy+=24;
        });
      }
    }
    var url = fig.toDataURL("image/png");
    var ov = document.createElement("div"); ov.id = "exportModal";
    var bar = document.createElement("div"); bar.className = "exp-bar";
    var zb = document.createElement("button"); zb.className = "btn";
    zb.textContent = opts.zipLabel || "⬇ Download ZIP (slide + panels + orbit GIF)";
    var st = document.createElement("span");
    st.style.cssText = "color:#cbd5e6;font:13px sans-serif;align-self:center;margin:0 6px;";
    var dl = document.createElement("a"); dl.className = "btn"; dl.textContent = "PNG only";
    dl.href = url; dl.download = opts.fileName || "landslide_3d_figure.png";
    var cl = document.createElement("button"); cl.className = "btn"; cl.textContent = "Close";
    cl.onclick = function () { document.body.removeChild(ov); };
    zb.onclick = function () {
      zb.disabled = true; st.textContent = "Rendering orbit + encoding GIF… (a few seconds)";
      setTimeout(function () { buildBundle(fig, shots, st, function () { zb.disabled = false; }, opts); }, 40);
    };
    var im = document.createElement("img"); im.src = url;
    bar.appendChild(zb); bar.appendChild(st); bar.appendChild(dl); bar.appendChild(cl);
    ov.appendChild(bar); ov.appendChild(im);
    document.body.appendChild(ov);
  }
  document.getElementById("exportBtn").onclick = exportFigure;
  document.getElementById("exportMapBtn").onclick = exportMapFigure;

  window.addEventListener("resize", draw);
  setSide(0);
  draw();
})();
'''
