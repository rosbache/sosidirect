"""FastAPI web application for SOSI → GeoPackage conversion.

Run with:
    uvicorn src.web_app:app --reload
or from the repo root:
    python -m uvicorn src.web_app:app --reload
"""

from __future__ import annotations

import os
import sys
import uuid
import shutil
import tempfile
import logging
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

# ---------------------------------------------------------------------------
# Path bootstrap – must happen before any local module imports
# ---------------------------------------------------------------------------
_HERE = Path(__file__).parent            # src/
_ROOT = _HERE.parent                     # repo root

for _p in [str(_HERE), str(_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# FastAPI + stdlib
# ---------------------------------------------------------------------------
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.requests import Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Local SOSI modules
# ---------------------------------------------------------------------------
from sosidirect.sosi_parser import SosiFile, SosiHeader, load_koordsys_map, parse_sosi_file
from sosidirect.sosi_to_gpkg import export_sosi_to_gpkg
from sosidirect.va_sosi_to_gpkg import export_va_sosi_to_gpkg

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# ---------------------------------------------------------------------------
# Directory constants
# ---------------------------------------------------------------------------
_TEMPLATES_DIR = _HERE / "templates"
_INPUT_DIR = _ROOT / "input"
_OUTPUT_DIR = _ROOT / "output"
_OUTPUT_DIR.mkdir(exist_ok=True)

# In-process store: file_id (str) → absolute Path
_uploaded: Dict[str, Path] = {}   # uploaded .sos files
_results: Dict[str, Path] = {}    # processed .gpkg files

# ---------------------------------------------------------------------------
# App init
# ---------------------------------------------------------------------------
app = FastAPI(title="SOSI Converter")
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sosi_preview(path: Path) -> dict:
    """Return header info, object-type counts, and first 60 raw lines."""
    # Raw lines snippet
    try:
        with open(path, "rb") as f:
            raw = f.read(8192)
        # Try UTF-8, fall back to latin-1
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        raw_lines = text.splitlines()[:60]
    except Exception as exc:
        raw_lines = [f"(could not read file: {exc})"]

    # Parsed header + counts
    header_info: dict = {}
    counts: dict = {}
    epsg_detected: Optional[int] = None
    try:
        koordsys_jsonc = str(_ROOT / "sosidirect" / "sosi_koordsys.jsonc")
        sosi = parse_sosi_file(str(path), koordsys_jsonc=koordsys_jsonc)
        h = sosi.header
        kmap = load_koordsys_map(koordsys_jsonc).get("koordsys", {})
        epsg_detected = h.epsg_code(kmap)
        header_info = {
            "SOSI versjon": h.sosi_versjon,
            "KOORDSYS": h.koordsys,
            "EPSG (auto)": epsg_detected,
            "Enhet": h.enhet,
            "Origo N": h.origo_n,
            "Origo E": h.origo_e,
            "Vert. datum": h.vert_datum,
            "Tegnsett": h.tegnsett,
            "Min N": h.min_n,
            "Max N": h.max_n,
            "Min E": h.min_e,
            "Max E": h.max_e,
        }
        counts = dict(Counter(o.object_type for o in sosi.objects.values()))
        # Add OBJTYPE breakdown
        objtype_counts = Counter(
            o.objtype for o in sosi.objects.values() if o.objtype
        )
        counts["_objtype_counts"] = dict(objtype_counts.most_common(30))
    except Exception as exc:
        header_info["parse_error"] = str(exc)

    return {
        "header": {k: v for k, v in header_info.items() if v is not None},
        "type_counts": counts,
        "raw_lines": raw_lines,
        "epsg_detected": epsg_detected,
    }


def _rename_gpkg_layers(gpkg_path: Path, layer_map: Dict[str, str]) -> None:
    """Rename layers inside a GeoPackage using pyogrio + geopandas."""
    import geopandas as gpd
    import pyogrio

    # Only rename layers that exist and have a new name different from current
    available = {info["layer_name"] for info in pyogrio.list_layers(str(gpkg_path))}
    temp = gpkg_path.with_suffix(".tmp.gpkg")

    for old_name, new_name in layer_map.items():
        if old_name not in available or old_name == new_name or not new_name.strip():
            continue
        gdf = gpd.read_file(str(gpkg_path), layer=old_name)
        gdf.to_file(str(gpkg_path), layer=new_name, driver="GPKG")
        # Remove old layer by rewriting the whole file without it
        # (pyogrio has no direct rename; we write new name then drop old)
        # Read all remaining layers back and rewrite to temp
    # Simpler: just write all desired layers to a temp file then replace
    layers_to_write = {}
    for info in pyogrio.list_layers(str(gpkg_path)):
        lname = info["layer_name"]
        reverse = {v: k for k, v in layer_map.items()}
        if lname in layer_map and layer_map[lname] != lname and layer_map[lname].strip():
            # This old layer will be renamed – skip it (we already wrote it under new name)
            continue
        layers_to_write[lname] = gpd.read_file(str(gpkg_path), layer=lname)

    # Write all layers (new names already written above) to temp, then replace
    # Actually the simpler approach: read everything, rewrite with new names
    all_layers: dict = {}
    for info in pyogrio.list_layers(str(gpkg_path)):
        lname = info["layer_name"]
        gdf = gpd.read_file(str(gpkg_path), layer=lname)
        # Apply rename
        target = layer_map.get(lname, lname)
        out_name = target if target.strip() else lname
        all_layers[out_name] = gdf

    first = True
    for lname, gdf in all_layers.items():
        mode = "w" if first else "a"
        gdf.to_file(str(temp), layer=lname, driver="GPKG", mode=mode)
        first = False

    gpkg_path.unlink()
    temp.rename(gpkg_path)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.get("/api/folder-files")
async def list_folder_files(folder: Optional[str] = Query(default=None)):
    """List .sos files in the given folder (defaults to input/)."""
    base = Path(folder) if folder else _INPUT_DIR
    if not base.exists():
        return JSONResponse({"files": [], "error": f"Folder not found: {base}"})
    files = sorted(
        [{"name": p.name, "path": str(p), "size_kb": round(p.stat().st_size / 1024, 1)}
         for p in base.glob("*.sos")],
        key=lambda x: x["name"].lower(),
    )
    return JSONResponse({"files": files, "folder": str(base)})


@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    """Accept a .sos upload, save to temp dir, return file_id."""
    if not file.filename.lower().endswith((".sos", ".sosi")):
        raise HTTPException(400, "Only .sos / .sosi files are accepted")
    file_id = str(uuid.uuid4())
    tmp_dir = Path(tempfile.mkdtemp(prefix="sosi_"))
    dest = tmp_dir / file.filename
    with open(dest, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    _uploaded[file_id] = dest
    return JSONResponse({"file_id": file_id, "filename": file.filename})


@app.post("/api/register-path")
async def register_path(body: dict):
    """Register a server-side file path, returning a file_id."""
    path = Path(body.get("path", ""))
    if not path.exists() or not path.is_file():
        raise HTTPException(404, f"File not found: {path}")
    if not path.suffix.lower() in (".sos", ".sosi"):
        raise HTTPException(400, "Only .sos / .sosi files are accepted")
    file_id = str(uuid.uuid4())
    _uploaded[file_id] = path
    return JSONResponse({"file_id": file_id, "filename": path.name})


@app.get("/api/preview/{file_id}")
async def preview_file(file_id: str):
    """Return parsed preview data for the given file_id."""
    path = _uploaded.get(file_id)
    if path is None:
        raise HTTPException(404, "Unknown file_id")
    data = _sosi_preview(path)
    return JSONResponse(data)


class ProcessRequest(BaseModel):
    file_id: str
    mode: str = "standard"           # "standard" | "va"
    layer_names: Dict[str, str] = {} # e.g. {"punkt": "My Points", "kurve": "Lines"}
    epsg: Optional[int] = None
    buep_segments: int = 16


@app.post("/api/process")
async def process_file(req: ProcessRequest):
    """Run SOSI → GeoPackage conversion and return a result_id for download."""
    path = _uploaded.get(req.file_id)
    if path is None:
        raise HTTPException(404, "Unknown file_id")

    stem = Path(path).stem
    short_id = req.file_id[:8]
    out_name = f"{stem}_{short_id}.gpkg"
    out_path = _OUTPUT_DIR / out_name

    try:
        if req.mode == "va":
            result = export_va_sosi_to_gpkg(
                str(path),
                str(out_path),
                epsg=req.epsg,
                buep_segments=req.buep_segments,
            )
        else:
            result = export_sosi_to_gpkg(
                str(path),
                str(out_path),
                epsg=req.epsg,
                buep_segments=req.buep_segments,
            )
    except Exception as exc:
        logger.exception("Processing failed")
        raise HTTPException(500, f"Processing error: {exc}")

    # Rename layers if user supplied custom names
    if req.layer_names and req.mode != "va":
        default_map = {
            "punkt": req.layer_names.get("punkt", ""),
            "kurve": req.layer_names.get("kurve", ""),
            "flate": req.layer_names.get("flate", ""),
            "tekst": req.layer_names.get("tekst", ""),
        }
        rename_map = {k: v for k, v in default_map.items() if v and v != k}
        if rename_map:
            try:
                _rename_gpkg_layers(out_path, rename_map)
            except Exception as exc:
                logger.warning("Layer rename failed (continuing): %s", exc)

    result_id = req.file_id  # reuse for simplicity
    _results[result_id] = out_path

    return JSONResponse({
        "result_id": result_id,
        "filename": out_name,
        "summary": result,
    })


@app.get("/api/download/{result_id}")
async def download_result(result_id: str):
    """Stream the processed GeoPackage."""
    path = _results.get(result_id)
    if path is None or not path.exists():
        raise HTTPException(404, "Result not found – process the file first")
    return FileResponse(
        str(path),
        media_type="application/x-sqlite3",
        filename=path.name,
    )


# ---------------------------------------------------------------------------
# Entry point (python src/web_app.py)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("web_app:app", host="0.0.0.0", port=8000, reload=True)
