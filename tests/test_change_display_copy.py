"""A layover-faded change map's layer reads a file in the project, not a tempfile.

Run with tests/run_all.sh, or directly with QGIS's bundled python:
    /Applications/QGIS-LTR.app/Contents/Frameworks/bin/python3 tests/test_change_display_copy.py

With the layover fade on, Compute change map writes two files: the signed
float32 analysis raster in sar/change/, and an RGBA copy with the colour ramp
and the fade baked in, which is what the layer actually reads. That RGBA copy
used to go to tempfile.mkstemp(), so QGIS flagged the layer 'temporary' (any
layer in the system temp folder is) and macOS swept the file after a few days,
leaving the saved project's map blank (Mt. Logan NISAR, 2026-12-01).

Pinned here: the copy goes to sar/change/display/ beside the durable file, the
metadata CSV does not mistake it for an analysis product, a tempfile is used
only when there is no project folder, and an unused copy leaves no empty folder.
"""
import ast, os, shutil, sys, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUG = os.path.join(ROOT, "qgis_plugin", "landslide_groundtruth")
sys.path.insert(0, os.path.join(ROOT, "qgis_plugin"))

from landslide_groundtruth import scene_manifest
from landslide_groundtruth.sar_tab import SarTab

fails = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        fails.append(name)


def touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").close()


proj = tempfile.mkdtemp(prefix="lg_display_copy_")
try:
    change = os.path.join(proj, "sar", "change")
    data = os.path.join(
        change, "NISAR_change_log-ratio_2026-08-17_to_2026-08-29_t63_HH_7x7_"
                "15km_20m_lee5_rn.tif")
    touch(data)

    print("=== 1. with a project folder: beside the durable file, in display/ ===")
    disp = SarTab._cd_display_path(data)
    check(f"in sar/change/display/  ({os.path.relpath(disp, proj)})",
          os.path.dirname(disp) == os.path.join(change, "display"), disp)
    check("named after the durable file + _faded",
          os.path.basename(disp) == os.path.basename(data)[:-4] + "_faded.tif", disp)
    check("the folder exists, ready for GDAL to write into",
          os.path.isdir(os.path.dirname(disp)))
    check("NOT the system temp folder's landslide_change_* name",
          not os.path.basename(disp).startswith("landslide_change_"), disp)

    print("\n=== 2. the metadata CSV still sees only the analysis raster ===")
    touch(disp)
    own = scene_manifest._own_files(proj)
    check("the durable float32 file is listed", data in own, own)
    check("the faded RGBA copy is not", disp not in own,
          "a picture would become a second remote-sensing row")

    print("\n=== 3. an unused copy (fade dimmed nothing) is removed, folder too ===")
    SarTab._drop_display_copy(disp)
    check("the copy is gone", not os.path.exists(disp))
    check("so is the then-empty display/ folder",
          not os.path.exists(os.path.dirname(disp)))
    check("the durable file is untouched", os.path.isfile(data))
    # another map's faded copy already lives there: the folder must stay
    keep = SarTab._cd_display_path(data.replace("log-ratio", "int-corr"))
    touch(keep)
    gone = SarTab._cd_display_path(data)
    touch(gone)
    SarTab._drop_display_copy(gone)
    check("a display/ folder holding another copy is kept",
          os.path.isfile(keep) and not os.path.exists(gone))

    print("\n=== 4. no project folder: a tempfile is still the fallback ===")
    tmp = SarTab._cd_display_path(None)
    check(f"in the temp folder ({os.path.basename(tmp)})",
          os.path.dirname(os.path.realpath(tmp))
          == os.path.realpath(tempfile.gettempdir())
          and os.path.basename(tmp).startswith("landslide_change_"), tmp)
    os.remove(tmp)
finally:
    shutil.rmtree(proj, ignore_errors=True)

print("\n=== 5. _cd_compute routes the display copy through _cd_display_path ===")
# if a bare mkstemp comes back here, the layer is 'temporary' again and nothing
# else would notice until macOS sweeps the file
src = open(os.path.join(PLUG, "sar_tab.py")).read()
fn = next((n for n in ast.walk(ast.parse(src))
           if isinstance(n, ast.FunctionDef) and n.name == "_cd_compute"), None)
check("found _cd_compute", fn is not None)
if fn:
    called = {c.func.attr for c in ast.walk(fn)
              if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}
    check("it calls _cd_display_path", "_cd_display_path" in called)
    check("it calls _write_change_with_fade", "_write_change_with_fade" in called)
    check("it no longer calls mkstemp itself", "mkstemp" not in called,
          "the faded copy would land in the temp folder again")

print()
if fails:
    print(f"{len(fails)} FAILED: " + "; ".join(fails))
    sys.exit(1)
print("CHANGE DISPLAY COPY VERIFIED")
