# Copied from gpkg2ifc (commit be32407) by sync_sosidirect.py - do not edit here.
"""Export SOSI geometry to GeoPackage layers.

Reads PUNKT, KURVE, BUEP, FLATE and TEKST objects from one or more SOSI
files.  Inputs can be files, folders (all ``.sos`` / ``.sosi`` files inside)
or ``.zip`` archives holding SOSI files, as delivered by Geonorge.

Each file is parsed and turned into geometry on its own, because object IDs,
FLATE references, ENHET, ORIGO and the character set are all per file.  The
results are then reprojected to one CRS, optionally de-duplicated (tiles that
overlap) and written as one GeoPackage.

Output layers are ``punkt``, ``kurve``, ``flate`` and ``tekst`` by default.
With ``split_by="objtype"`` they are ``<OBJTYPE>_<geometry>`` (for example
``Bygning_flate``), with ``split_by="file"`` they are ``<file>_<geometry>``.

Every feature gets ``SOURCE_FILE`` and ``SOSI_KEY`` (``<file>#<id>``), since
``SOSI_ID`` is only unique inside one file.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import re
import tempfile
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

import geopandas as gpd
import pandas as pd
from shapely import make_valid
from shapely.geometry import LineString, MultiPolygon, Point, Polygon

from sosidirect.sosi_parser import (
    SosiHeader,
    SosiObject,
    densify_buep,
    load_koordsys_map,
    parse_sosi_file,
    resolve_flate_rings,
)

logger = logging.getLogger(__name__)

PathLike = Union[str, os.PathLike]

SOSI_SUFFIXES = (".sos", ".sosi")
GEOMETRY_LAYERS = ("punkt", "kurve", "flate", "tekst")
SPLIT_MODES = ("objtype", "file")

# Columns set by the exporter itself; never re-typed from text.
_FIXED_COLUMNS = {
    "SOSI_TYPE", "SOSI_ID", "SOSI_ENHET", "OBJTYPE", "STRENG", "SOURCE_FILE", "SOSI_KEY",
}
_LAYER_COL = "__layer__"

# OBJTYPE -> property holding the height, for objects whose coordinates have
# no (or no useful) Z.  Contour lines carry their height in ..HØYDE.
DEFAULT_OBJTYPE_Z_PROPERTY: Dict[str, str] = {"Høydekurve": "HØYDE"}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@dataclass
class SosiInput:
    """One SOSI file to read: where it is on disk and the name to report."""

    path: str
    name: str


def find_sosi_inputs(
    paths: Union[PathLike, Sequence[PathLike]],
    *,
    recursive: bool = False,
    extract_dir: Optional[str] = None,
) -> List[SosiInput]:
    """Expand files, folders and ``.zip`` archives into a list of SOSI files.

    A file given by name is always used, whatever its extension.  Inside
    folders and zip archives only ``.sos`` / ``.sosi`` files are picked up.
    Zip members are extracted to *extract_dir* (required when a zip is given).

    Raises :class:`FileNotFoundError` for a path that does not exist.
    """
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]

    found: List[SosiInput] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            pattern = "**/*" if recursive else "*"
            files = sorted(
                f for f in p.glob(pattern)
                if f.is_file() and f.suffix.lower() in SOSI_SUFFIXES
            )
            if not files:
                logger.warning("No SOSI files in folder %s", p)
            for f in files:
                found.append(SosiInput(str(f), f.relative_to(p).as_posix()))
        elif p.is_file() and p.suffix.lower() == ".zip":
            if extract_dir is None:
                raise ValueError("extract_dir is required to read zip archives")
            found.extend(_extract_zip(p, extract_dir, len(found)))
        elif p.is_file():
            found.append(SosiInput(str(p), p.name))
        else:
            raise FileNotFoundError(f"SOSI input not found: {p}")
    return _unique_names(found)


def _unique_names(inputs: List[SosiInput]) -> List[SosiInput]:
    """Make the reported names unique (they become SOURCE_FILE / SOSI_KEY).

    A repeated name is first qualified with its parent folders, then numbered.
    """
    seen: set = set()
    for item in inputs:
        name = item.name
        parents = Path(item.path).resolve().parents
        depth = len(Path(name).parts) - 1  # skip folders already in the name
        while name in seen and depth < len(parents) and parents[depth].name:
            name = f"{parents[depth].name}/{name}"
            depth += 1
        n = 2
        base = name
        while name in seen:
            name = f"{base} ({n})"
            n += 1
        seen.add(name)
        item.name = name
    return inputs


def export_sosi_to_gpkg(
    sosi_path: Union[PathLike, Sequence[PathLike]],
    output_gpkg_path: PathLike,
    *,
    epsg: Optional[int] = None,
    target_epsg: Optional[int] = None,
    layers: Optional[Sequence[str]] = None,
    objtype_filter: Optional[Sequence[str]] = None,
    buep_segments: int = 16,
    recursive: bool = False,
    split_by: Optional[str] = None,
    dedupe_by: Optional[str] = None,
    objtype_z_property: Optional[Dict[str, str]] = DEFAULT_OBJTYPE_Z_PROPERTY,
) -> Dict[str, object]:
    """Export one or more SOSI files to a single GeoPackage.

    Parameters
    ----------
    sosi_path:
        A SOSI file, a folder, a ``.zip`` archive, or a list of these.
    output_gpkg_path:
        Output GeoPackage path.  An existing file is replaced.
    epsg:
        Source CRS for *all* inputs, overriding the KOORDSYS in their headers
        (for files whose KOORDSYS is missing or wrong).
    target_epsg:
        CRS of the output.  Inputs in another CRS are reprojected.  Defaults to
        the CRS of the first input that has one.
    layers:
        Restrict export to these geometry kinds: ``punkt``, ``kurve``,
        ``flate``, ``tekst``.  *None* exports all.
    objtype_filter:
        If given, only export objects whose ``OBJTYPE`` is in this list.
    buep_segments:
        Number of segments for BUEP arc densification.
    recursive:
        Also search sub-folders of folder inputs.
    split_by:
        *None* for the four geometry layers, ``"objtype"`` for one layer per
        OBJTYPE and geometry kind, ``"file"`` for one layer per input file and
        geometry kind.
    dedupe_by:
        Column whose value identifies an object across files, e.g.
        ``IDENT_LOKALID``.  When a value occurs in several files (in the same
        output layer), only the first file's features are kept.  Several
        features with one value inside a single file all stay.
    objtype_z_property:
        OBJTYPE (exact name) -> property whose number becomes the Z of every
        vertex of PUNKT, KURVE, BUEP and TEKST objects of that type.  Default
        ``{"Høydekurve": "HØYDE"}`` (contour lines); *None* turns it off.

    Returns
    -------
    dict
        Export summary.  ``header`` is the first readable file's header;
        ``files`` has one entry per input and ``failed_files`` the inputs that
        could not be read (the export carries on without them).
    """
    if split_by is not None and split_by not in SPLIT_MODES:
        raise ValueError(f"split_by must be one of {SPLIT_MODES} or None, got {split_by!r}")

    layer_set = {l.strip().lower() for l in layers} if layers else None
    if layer_set:
        unknown = layer_set - set(GEOMETRY_LAYERS)
        if unknown:
            raise ValueError(f"Unknown layer(s) {sorted(unknown)}; valid: {GEOMETRY_LAYERS}")
    objtype_set = {o.upper() for o in objtype_filter} if objtype_filter else None
    koordsys_map = load_koordsys_map().get("koordsys")

    with tempfile.TemporaryDirectory(prefix="sosi2gpkg_") as tmp:
        inputs = find_sosi_inputs(sosi_path, recursive=recursive, extract_dir=tmp)
        if not inputs:
            raise FileNotFoundError(f"No SOSI files found in {sosi_path}")

        results: List[_FileResult] = []
        failed: Dict[str, str] = {}
        for src in inputs:
            try:
                results.append(_collect_file(
                    src,
                    epsg_override=epsg,
                    koordsys_map=koordsys_map,
                    layer_set=layer_set,
                    objtype_set=objtype_set,
                    buep_segments=buep_segments,
                    objtype_z_property=objtype_z_property,
                ))
            except Exception as exc:  # one bad file must not stop the rest
                logger.error("Could not read %s: %s", src.name, exc)
                failed[src.name] = f"{type(exc).__name__}: {exc}"

    if target_epsg is None:
        target_epsg = next((r.epsg for r in results if r.epsg is not None), None)
    target_crs = f"EPSG:{target_epsg}" if target_epsg is not None else None

    _assign_output_layers(results, split_by)

    # Gather per-file frames in the target CRS.
    frames: Dict[str, List[gpd.GeoDataFrame]] = OrderedDict()
    for res in results:
        if res.epsg is None and target_crs is not None:
            res.crs_note = f"no KOORDSYS, assumed EPSG:{target_epsg}"
        for geom_layer in GEOMETRY_LAYERS:
            rows = res.rows.get(geom_layer)
            if not rows:
                continue
            src_crs = f"EPSG:{res.epsg}" if res.epsg is not None else target_crs
            gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=src_crs)
            if res.epsg is not None and target_crs is not None and res.epsg != target_epsg:
                gdf = gdf.to_crs(target_crs)
                res.crs_note = f"reprojected EPSG:{res.epsg} -> EPSG:{target_epsg}"
            for layer_name, part in gdf.groupby(_LAYER_COL, sort=False):
                frames.setdefault(str(layer_name), []).append(part)

    output = Path(output_gpkg_path)
    if output.exists():
        output.unlink()

    written: List[str] = []
    counts: Dict[str, int] = {}
    duplicates: Dict[str, int] = {}
    missing_dedupe_col = dedupe_by is not None

    for layer_name in _ordered_layers(frames, by_name=split_by != "file"):
        gdf = gpd.GeoDataFrame(
            pd.concat(frames[layer_name], ignore_index=True), geometry="geometry", crs=target_crs
        )
        if dedupe_by is not None and dedupe_by in gdf.columns:
            missing_dedupe_col = False
            # One object can be split into several parts with the same ID inside
            # a file; only copies from a *later file* count as duplicates.
            key = gdf[dedupe_by]
            first_file = gdf.loc[key.notna()].groupby(dedupe_by, sort=False)["SOURCE_FILE"].first()
            dup = key.notna() & (key.map(first_file) != gdf["SOURCE_FILE"])
            if dup.any():
                duplicates[layer_name] = int(dup.sum())
                gdf = gdf.loc[~dup].reset_index(drop=True)
        gdf = gdf.drop(columns=[_LAYER_COL])
        gdf = _type_columns(gdf)
        gdf.to_file(str(output), layer=layer_name, driver="GPKG", mode="a" if written else "w")
        written.append(layer_name)
        counts[layer_name] = len(gdf)

    if missing_dedupe_col and results:
        logger.warning("dedupe_by column %r not found in any layer; nothing de-duplicated", dedupe_by)

    if not written:
        # Create an empty file so the caller still gets a valid GeoPackage.
        gpd.GeoDataFrame(geometry=[], crs=target_crs).to_file(str(output), driver="GPKG")

    skipped: Dict[str, str] = {}
    repaired: List[str] = []
    for res in results:
        skipped.update(res.skipped)
        repaired.extend(res.repaired)

    first_header = results[0].header if results else SosiHeader()
    return {
        "header": _header_dict(first_header),
        "epsg": target_epsg,
        "total_objects": sum(r.total_objects for r in results),
        "layers": written,
        "counts": counts,
        "skipped": skipped,
        "repaired_polygons": repaired,
        "duplicates_removed": duplicates,
        "dedupe_column_missing": bool(missing_dedupe_col and results),
        "files": [
            {
                "source": r.name,
                "koordsys": r.header.koordsys,
                "epsg": r.epsg,
                "crs_note": r.crs_note,
                "total_objects": r.total_objects,
                "counts": {k: len(v) for k, v in r.rows.items() if v},
            }
            for r in results
        ],
        "failed_files": failed,
        "output_gpkg": str(output_gpkg_path),
    }


# ---------------------------------------------------------------------------
# Per-file collection
# ---------------------------------------------------------------------------

@dataclass
class _FileResult:
    name: str
    header: SosiHeader
    epsg: Optional[int]
    total_objects: int
    rows: Dict[str, List[Dict[str, object]]] = field(default_factory=dict)
    skipped: Dict[str, str] = field(default_factory=dict)
    repaired: List[str] = field(default_factory=list)
    crs_note: Optional[str] = None


def _collect_file(
    src: SosiInput,
    *,
    epsg_override: Optional[int],
    koordsys_map: Optional[Dict],
    layer_set: Optional[set],
    objtype_set: Optional[set],
    buep_segments: int,
    objtype_z_property: Optional[Dict[str, str]] = None,
) -> _FileResult:
    """Parse one SOSI file and build its feature rows (geometry in file CRS)."""
    sosi = parse_sosi_file(src.path)
    header = sosi.header
    enhet, origo_n, origo_e = header.enhet, header.origo_n, header.origo_e
    file_epsg = epsg_override if epsg_override is not None else header.epsg_code(koordsys_map)

    res = _FileResult(src.name, header, file_epsg, len(sosi.objects))

    def key(obj: SosiObject) -> str:
        return f"{src.name}#{obj.object_id}"

    def add(geom_layer: str, obj: SosiObject, geom) -> None:
        attrs = _build_attributes(obj, enhet)
        attrs["SOURCE_FILE"] = src.name
        attrs["SOSI_KEY"] = key(obj)
        if geom_layer == "tekst" and obj.streng is not None:
            attrs["STRENG"] = obj.streng
        attrs["geometry"] = geom
        res.rows.setdefault(geom_layer, []).append(attrs)

    for obj in sosi.objects.values():
        if objtype_set is not None and (obj.objtype is None or obj.objtype.upper() not in objtype_set):
            continue
        otype = obj.object_type
        geom_layer = {
            "PUNKT": "punkt", "KURVE": "kurve", "BUEP": "kurve", "FLATE": "flate", "TEKST": "tekst",
        }.get(otype)
        if geom_layer is None or (layer_set is not None and geom_layer not in layer_set):
            continue
        try:
            z_override = _z_override(obj, objtype_z_property) if geom_layer != "flate" else None
            if geom_layer in ("punkt", "tekst"):
                coords = obj.scaled_coordinates(enhet, origo_n, origo_e, z_override=z_override)
                if not coords:
                    continue
                n, e, h = coords[0]
                add(geom_layer, obj, Point(e, n, h))  # N,E -> X(E), Y(N)
            elif geom_layer == "kurve":
                if otype == "BUEP":
                    coords = densify_buep(obj, enhet, origo_n, origo_e, num_segments=buep_segments)
                    if z_override is not None:
                        coords = [(n, e, z_override) for n, e, _h in coords]
                else:
                    coords = obj.scaled_coordinates(enhet, origo_n, origo_e, z_override=z_override)
                if len(coords) < 2:
                    continue
                add(geom_layer, obj, LineString([(e, n, h) for n, e, h in coords]))
            else:
                outer, holes = resolve_flate_rings(
                    obj, sosi.objects, enhet, origo_n, origo_e, buep_segments=buep_segments
                )
                if outer is None or len(outer) < 4:
                    res.skipped[key(obj)] = "Could not resolve FLATE boundary"
                    continue
                geom, was_repaired = _polygon(outer, holes)
                if geom is None:
                    res.skipped[key(obj)] = "FLATE boundary has no area"
                    continue
                if was_repaired:
                    res.repaired.append(key(obj))
                add(geom_layer, obj, geom)
        except Exception as exc:
            res.skipped[key(obj)] = str(exc)

    if res.repaired:
        logger.info("%s: repaired %d invalid polygon(s)", src.name, len(res.repaired))
    return res


def _z_override(obj: SosiObject, objtype_z_property: Optional[Dict[str, str]]) -> Optional[float]:
    """Height from the object's property when its OBJTYPE is in the map."""
    if not objtype_z_property or obj.objtype is None:
        return None
    prop = objtype_z_property.get(obj.objtype)
    if prop is None:
        return None
    raw = obj.get_property(prop)
    if raw is None:
        return None
    try:
        return float(raw.strip().strip('"').replace(",", "."))
    except ValueError:
        return None


def _polygon(
    outer: List[Tuple[float, float, float]],
    holes: List[List[Tuple[float, float, float]]],
) -> Tuple[Optional[Union[Polygon, MultiPolygon]], bool]:
    """Build a polygon from (N, E, H) rings; repair it if invalid.

    Returns ``(geometry, repaired)``; geometry is *None* when nothing with
    an area is left.
    """
    shell = [(e, n, h) for n, e, h in outer]
    hole_rings = [[(e, n, h) for n, e, h in ring] for ring in holes if len(ring) >= 4]
    poly = Polygon(shell, hole_rings)
    if poly.is_empty:
        return None, False
    if poly.is_valid:
        return poly, False

    fixed = make_valid(poly)
    parts = _polygon_parts(fixed)
    if not parts:
        return None, True
    if len(parts) == 1:
        return parts[0], True
    return MultiPolygon(parts), True


def _polygon_parts(geom) -> List[Polygon]:
    if isinstance(geom, Polygon):
        return [geom] if not geom.is_empty else []
    if hasattr(geom, "geoms"):
        out: List[Polygon] = []
        for g in geom.geoms:
            out.extend(_polygon_parts(g))
        return out
    return []


def _assign_output_layers(results: List[_FileResult], split_by: Optional[str]) -> None:
    """Set the output layer name on every row."""
    file_labels = _unique_file_labels([r.name for r in results]) if split_by == "file" else {}
    for res in results:
        for geom_layer, rows in res.rows.items():
            for row in rows:
                if split_by == "objtype":
                    group = _layer_label(str(row.get("OBJTYPE") or "uten_objtype"))
                    row[_LAYER_COL] = f"{group}_{geom_layer}"
                elif split_by == "file":
                    row[_LAYER_COL] = f"{file_labels[res.name]}_{geom_layer}"
                else:
                    row[_LAYER_COL] = geom_layer


def _layer_label(text: str) -> str:
    """Layer-name-safe text; keeps letters such as æ, ø, å."""
    cleaned = re.sub(r"\W+", "_", text).strip("_")
    return cleaned or "Unknown"


def _unique_file_labels(names: Iterable[str]) -> Dict[str, str]:
    """Layer-name-safe label per input name, unique even for equal file stems."""
    labels: Dict[str, str] = {}
    used: Dict[str, int] = {}
    for name in names:
        base = _layer_label(Path(name).stem)
        n = used.get(base, 0)
        used[base] = n + 1
        labels[name] = base if n == 0 else f"{base}_{n + 1}"
    return labels


def _ordered_layers(frames: Dict[str, List[gpd.GeoDataFrame]], *, by_name: bool) -> List[str]:
    """Geometry kind order first (punkt, kurve, flate, tekst), then by name
    (or in input order when *by_name* is false)."""
    order = {name: i for i, name in enumerate(frames)}

    def sort_key(name: str) -> Tuple[int, object]:
        second = name.lower() if by_name else order[name]
        for i, geom_layer in enumerate(GEOMETRY_LAYERS):
            if name == geom_layer or name.endswith("_" + geom_layer):
                return i, second
        return len(GEOMETRY_LAYERS), second
    return sorted(frames, key=sort_key)


def _extract_zip(archive: Path, extract_dir: str, offset: int) -> List[SosiInput]:
    """Extract the SOSI members of *archive*; member paths are never trusted."""
    out: List[SosiInput] = []
    with zipfile.ZipFile(archive) as zf:
        members = sorted(
            m for m in zf.namelist()
            if not m.endswith("/") and Path(m).suffix.lower() in SOSI_SUFFIXES
        )
        if not members:
            logger.warning("No SOSI files in archive %s", archive)
        for i, member in enumerate(members):
            target = Path(extract_dir) / f"{offset + i:05d}_{Path(member).name}"
            with zf.open(member) as fh_in, open(target, "wb") as fh_out:
                fh_out.write(fh_in.read())
            out.append(SosiInput(str(target), f"{archive.name}/{member}"))
    return out


def _header_dict(header: SosiHeader) -> Dict[str, object]:
    return {
        "tegnsett": header.tegnsett,
        "koordsys": header.koordsys,
        "enhet": header.enhet,
        "vert_datum": header.vert_datum,
        "sosi_versjon": header.sosi_versjon,
    }


# ---------------------------------------------------------------------------
# Attributes
# ---------------------------------------------------------------------------

def _build_attributes(obj: SosiObject, enhet: float) -> Dict[str, object]:
    """Fixed columns plus every SOSI property as raw text (typed later)."""
    out: Dict[str, object] = {
        "SOSI_TYPE": obj.object_type,
        "SOSI_ID": obj.object_id,
        "SOSI_ENHET": float(enhet),
    }
    if obj.objtype:
        out["OBJTYPE"] = obj.objtype
    for raw_key, raw_val in _flatten_properties(obj).items():
        key = _sanitize_property_name(raw_key)
        if key in out or key in _FIXED_COLUMNS:
            continue  # don't overwrite our special columns
        out[key] = raw_val
    return out


def _flatten_properties(obj: SosiObject) -> OrderedDict[str, str]:
    flat: OrderedDict[str, str] = OrderedDict()
    for k, v in obj.top_level.items():
        if k.upper() in ("OBJTYPE", "STRENG"):
            continue  # already dedicated columns
        flat[k] = v
    for section, values in obj.nested.items():
        for k, v in values.items():
            prefixed = f"{section}_{k}"
            flat[prefixed] = v
    return flat


def _sanitize_property_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "Unknown"


_INT_RE = re.compile(r"[-+]?(?:0|[1-9]\d*)")
_FLOAT_RE = re.compile(r"[-+]?(?:(?:0|[1-9]\d*)(?:\.\d+)?|\.\d+)")
_INT64_MAX = 2**63 - 1


def _type_columns(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Give each property column one type, decided from all of its values.

    A column is boolean, integer or float only if *every* non-empty value
    fits; otherwise it stays text.  Numbers with leading zeros (``0301``)
    count as text, so codes like kommunenummer keep their zeros.
    """
    for col in gdf.columns:
        if col == gdf.geometry.name or col in _FIXED_COLUMNS:
            continue
        gdf[col] = _type_column(gdf[col])
    return gdf


def _type_column(series: pd.Series) -> pd.Series:
    texts: List[Optional[str]] = []
    for v in series:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            texts.append(None)
            continue
        t = str(v).strip()
        texts.append(t if t else None)
    present = [t for t in texts if t is not None]
    if not present:
        return pd.Series(texts, index=series.index, dtype=object)

    if all(t.lower() in ("true", "false") for t in present):
        return pd.Series(
            [None if t is None else t.lower() == "true" for t in texts],
            index=series.index, dtype="boolean",
        )
    if all(_INT_RE.fullmatch(t) and abs(int(t)) <= _INT64_MAX for t in present):
        return pd.Series(
            [None if t is None else int(t) for t in texts], index=series.index, dtype="Int64"
        )
    if all(_FLOAT_RE.fullmatch(t) for t in present):
        return pd.Series(
            [math.nan if t is None else float(t) for t in texts], index=series.index, dtype="float64"
        )
    return pd.Series(texts, index=series.index, dtype=object)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export SOSI files to one GeoPackage with layers for PUNKT, "
                    "KURVE/BUEP, FLATE and TEKST geometry.",
        epilog="Examples:\n"
               "  sosi_to_gpkg in.sos out.gpkg\n"
               "  sosi_to_gpkg a.sos b.sos tiles/ -o out.gpkg --recursive\n"
               "  sosi_to_gpkg fkb.zip -o out.gpkg --split-by objtype "
               "--dedupe-by IDENT_LOKALID",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "inputs", nargs="+",
        help="SOSI files, folders or .zip archives. Without -o the last "
             "argument is the output GeoPackage.",
    )
    parser.add_argument("-o", "--output", default=None, help="Output GeoPackage path")
    parser.add_argument(
        "-r", "--recursive", action="store_true",
        help="Also read SOSI files in sub-folders of folder inputs",
    )
    parser.add_argument(
        "--epsg", type=int, default=None,
        help="Source CRS for all inputs, overriding their KOORDSYS",
    )
    parser.add_argument(
        "--target-epsg", type=int, default=None,
        help="Output CRS; inputs in another CRS are reprojected "
             "(default: the first input's CRS)",
    )
    parser.add_argument(
        "--layers", default=None,
        help="Comma-separated geometry kinds to export (punkt,kurve,flate,tekst)",
    )
    parser.add_argument(
        "--objtype-filter", nargs="+", default=None,
        help="Only export objects with these OBJTYPEs",
    )
    parser.add_argument(
        "--split-by", choices=SPLIT_MODES, default=None,
        help="One layer per OBJTYPE or per input file (and geometry kind) "
             "instead of the four geometry layers",
    )
    parser.add_argument(
        "--dedupe-by", default=None, metavar="COLUMN",
        help="Drop features whose COLUMN value already came from an earlier file "
             "(e.g. IDENT_LOKALID for overlapping FKB tiles)",
    )
    parser.add_argument(
        "--z-property", action="append", default=None, metavar="OBJTYPE=PROPERTY",
        help="Take Z of OBJTYPE objects from PROPERTY (repeatable; replaces the "
             "default Høydekurve=HØYDE)",
    )
    parser.add_argument(
        "--no-z-property", action="store_true",
        help="Keep the coordinates' own Z everywhere (no Høydekurve=HØYDE)",
    )
    parser.add_argument(
        "--buep-segments", type=int, default=16,
        help="Number of segments for BUEP arc densification (default: 16)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    inputs = list(args.inputs)
    output = args.output
    if output is None:
        if len(inputs) < 2:
            parser.error("give the output GeoPackage as the last argument or with -o")
        output = inputs.pop()

    layer_list = [l.strip() for l in args.layers.split(",")] if args.layers else None

    z_map: Optional[Dict[str, str]] = DEFAULT_OBJTYPE_Z_PROPERTY
    if args.no_z_property:
        z_map = None
    elif args.z_property:
        z_map = {}
        for item in args.z_property:
            objtype, sep, prop = item.partition("=")
            if not sep or not objtype.strip() or not prop.strip():
                parser.error(f"--z-property expects OBJTYPE=PROPERTY, got {item!r}")
            z_map[objtype.strip()] = prop.strip()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    summary = export_sosi_to_gpkg(
        inputs,
        output,
        epsg=args.epsg,
        target_epsg=args.target_epsg,
        layers=layer_list,
        objtype_filter=args.objtype_filter,
        buep_segments=args.buep_segments,
        recursive=args.recursive,
        split_by=args.split_by,
        dedupe_by=args.dedupe_by,
        objtype_z_property=z_map,
    )

    files = summary["files"]
    print("SOSI to GeoPackage export summary")
    print(f"  Files read: {len(files)}")
    for f in files:
        note = f" ({f['crs_note']})" if f["crs_note"] else ""
        print(f"    {f['source']}: {f['total_objects']} objects, "
              f"KOORDSYS {f['koordsys']} -> EPSG:{f['epsg']}{note}")
    if summary["failed_files"]:
        print(f"  Failed files: {len(summary['failed_files'])}")
        for name, reason in summary["failed_files"].items():
            print(f"    {name}: {reason}")
    if len(files) == 1:
        hdr = summary["header"]
        print(f"  TEGNSETT:     {hdr['tegnsett']}")
        print(f"  ENHET:        {hdr['enhet']}")
        print(f"  VERT-DATUM:   {hdr['vert_datum']}")
        print(f"  SOSI-VERSJON: {hdr['sosi_versjon']}")
    print(f"  Output EPSG:  {summary['epsg']}")
    print(f"  Total objects: {summary['total_objects']}")
    print(f"  Layers written: {len(summary['layers'])}")
    for layer_name, count in summary["counts"].items():
        print(f"    {layer_name}: {count} features")
    if summary["duplicates_removed"]:
        total = sum(summary["duplicates_removed"].values())
        print(f"  Duplicates removed ({args.dedupe_by}): {total}")
        for layer_name, n in summary["duplicates_removed"].items():
            print(f"    {layer_name}: {n}")
    if summary["dedupe_column_missing"]:
        print(f"  WARNING: column {args.dedupe_by!r} not found; nothing de-duplicated")
    if summary["repaired_polygons"]:
        print(f"  Repaired invalid polygons: {len(summary['repaired_polygons'])}")
    if summary["skipped"]:
        n_skipped = len(summary["skipped"])
        print(f"  Skipped: {n_skipped} objects")
        for oid, reason in list(summary["skipped"].items())[:10]:
            print(f"    {oid}: {reason}")
        if n_skipped > 10:
            print(f"    ... and {n_skipped - 10} more")
    print(f"  Output: {summary['output_gpkg']}")
    return 1 if not files else 0


if __name__ == "__main__":
    raise SystemExit(main())
