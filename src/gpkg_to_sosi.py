"""Export GeoPackage layers to a SOSI text file.

Supports Point/MultiPoint → PUNKT, LineString/MultiLineString → KURVE,
and Polygon/MultiPolygon → KURVE (rings) + FLATE with REF topology.

The topological model mirrors what :mod:`sosi_parser` reads: polygon exterior
and interior rings are emitted as separate KURVE objects, and each FLATE
references them via ``..REF`` with signed IDs (negative = reversed).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import geopandas as gpd
import pandas as pd
from shapely.geometry import (
    LinearRing,
    LineString,
    MultiLineString,
    MultiPoint,
    MultiPolygon,
    Point,
    Polygon,
)
from shapely.geometry.base import BaseGeometry

from sosidirect2ifc.sosi_parser import load_koordsys_map

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_ENHET = 0.01  # centimetre precision
_DEFAULT_ENCODING = "ISO8859-1"
_SOSI_VERSION = "4.0"
_SOSI_NIVA = 2

# Geometry column name to exclude from property output
_GEOMETRY_COL = "geometry"

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def export_gpkg_to_sosi(
    gpkg_path: str,
    output_sosi_path: str,
    *,
    layer_name: Optional[str] = None,
    epsg: Optional[int] = None,
    koordsys_code: Optional[int] = None,
    objtype_column: Optional[str] = None,
    enhet: float = _DEFAULT_ENHET,
    encoding: str = _DEFAULT_ENCODING,
    exclude_columns: Optional[Sequence[str]] = None,
) -> Dict[str, object]:
    """Export one or all layers from a GeoPackage to a SOSI file.

    Parameters
    ----------
    gpkg_path:
        Path to the input ``.gpkg`` file.
    output_sosi_path:
        Path to the output ``.sos`` / ``.sosi`` file to create.
    layer_name:
        Name of a specific layer to export.  *None* exports all layers.
    epsg:
        Override EPSG code for CRS detection.  If *None*, inferred from the
        GeoDataFrame's CRS.
    koordsys_code:
        Override SOSI KOORDSYS code.  If *None*, derived from *epsg* via the
        ``sosi_koordsys.jsonc`` reverse lookup.
    objtype_column:
        Column name whose values are written as ``..OBJTYPE``.  If *None* or
        the column is absent, the layer name is used as a fallback.
    enhet:
        Scale factor for raw integer coordinates.  Default is ``0.01``
        (centimetre precision).
    encoding:
        Text encoding for the output file.  Default is ``ISO8859-1``.
    exclude_columns:
        Column names to omit from property output (in addition to
        ``"geometry"``).

    Returns
    -------
    dict
        Summary with ``layers``, ``counts``, and ``output_sosi``.
    """
    # gpkg_reader lives at the repo root (not inside the sosidirect package)
    import gpkg_reader  # type: ignore[import]

    if layer_name is not None:
        layer_names = [layer_name]
    else:
        layer_names = [name for name, _ in gpkg_reader.list_gpkg_layers(gpkg_path)]

    gdfs: Dict[str, gpd.GeoDataFrame] = {}
    for lname in layer_names:
        try:
            gdf = gpkg_reader.read_gpkg_layer(gpkg_path, lname)
            gdfs[lname] = gdf
        except Exception as exc:
            logger.warning("Skipping layer %s: %s", lname, exc)

    if not gdfs:
        raise ValueError(f"No readable layers found in {gpkg_path!r}")

    return _write_sosi_from_gdfs(
        gdfs,
        output_sosi_path,
        epsg=epsg,
        koordsys_code=koordsys_code,
        objtype_column=objtype_column,
        enhet=enhet,
        encoding=encoding,
        exclude_columns=exclude_columns,
    )


def export_gdf_to_sosi(
    gdf: gpd.GeoDataFrame,
    output_sosi_path: str,
    *,
    layer_name: str = "DATA",
    epsg: Optional[int] = None,
    koordsys_code: Optional[int] = None,
    objtype_column: Optional[str] = None,
    enhet: float = _DEFAULT_ENHET,
    encoding: str = _DEFAULT_ENCODING,
    exclude_columns: Optional[Sequence[str]] = None,
) -> Dict[str, object]:
    """Export a single GeoDataFrame to a SOSI file.

    Parameters
    ----------
    gdf:
        GeoDataFrame to export.
    output_sosi_path:
        Output file path.
    layer_name:
        Used as the ``..OBJTYPE`` fallback when *objtype_column* is absent.
    epsg, koordsys_code, objtype_column, enhet, encoding, exclude_columns:
        See :func:`export_gpkg_to_sosi`.

    Returns
    -------
    dict
        Summary dict.
    """
    return _write_sosi_from_gdfs(
        {layer_name: gdf},
        output_sosi_path,
        epsg=epsg,
        koordsys_code=koordsys_code,
        objtype_column=objtype_column,
        enhet=enhet,
        encoding=encoding,
        exclude_columns=exclude_columns,
    )


# ---------------------------------------------------------------------------
# Core writer
# ---------------------------------------------------------------------------


def _write_sosi_from_gdfs(
    gdfs: Dict[str, gpd.GeoDataFrame],
    output_sosi_path: str,
    *,
    epsg: Optional[int],
    koordsys_code: Optional[int],
    objtype_column: Optional[str],
    enhet: float,
    encoding: str,
    exclude_columns: Optional[Sequence[str]],
) -> Dict[str, object]:
    """Write multiple GeoDataFrames as a single SOSI file."""
    exclude_set = set(exclude_columns or [])
    exclude_set.add(_GEOMETRY_COL)

    # Resolve EPSG + KOORDSYS from first GDF with a CRS if not provided
    resolved_epsg = epsg
    if resolved_epsg is None:
        for gdf in gdfs.values():
            if gdf.crs is not None:
                resolved_epsg = gdf.crs.to_epsg()
                if resolved_epsg is not None:
                    break

    koordsys = koordsys_code
    if koordsys is None and resolved_epsg is not None:
        koordsys = _epsg_to_koordsys(resolved_epsg)

    # Process all layers — collect output lines and bounding box info
    id_counter = [1]  # mutable counter shared across layers
    all_lines: List[str] = []
    layer_summaries: List[Dict] = []

    bbox_values: List[Tuple[float, float]] = []  # (n, e) world coords

    for lname, gdf in gdfs.items():
        lines, counts = _process_layer(
            gdf,
            layer_name=lname,
            id_counter=id_counter,
            objtype_column=objtype_column,
            enhet=enhet,
            exclude_set=exclude_set,
        )
        all_lines.extend(lines)
        layer_summaries.append({"name": lname, "counts": counts})

        # Collect bounding box
        valid_geoms = gdf.geometry.dropna()
        if not valid_geoms.empty:
            total_bounds = valid_geoms.total_bounds  # (minx, miny, maxx, maxy) = (E, N, E, N)
            bbox_values.append((total_bounds[1], total_bounds[0]))  # (min_n, min_e)
            bbox_values.append((total_bounds[3], total_bounds[2]))  # (max_n, max_e)

    # Compute overall bounding box
    if bbox_values:
        min_n = min(v[0] for v in bbox_values)
        min_e = min(v[1] for v in bbox_values)
        max_n = max(v[0] for v in bbox_values)
        max_e = max(v[1] for v in bbox_values)
    else:
        min_n = min_e = max_n = max_e = 0.0

    header_lines = _build_header(
        koordsys=koordsys,
        enhet=enhet,
        encoding=encoding,
        min_n=min_n,
        min_e=min_e,
        max_n=max_n,
        max_e=max_e,
    )

    os.makedirs(os.path.dirname(os.path.abspath(output_sosi_path)), exist_ok=True)
    with open(output_sosi_path, "w", encoding=encoding, errors="replace") as fh:
        for line in header_lines:
            fh.write(line + "\n")
        for line in all_lines:
            fh.write(line + "\n")
        fh.write(".SLUTT\n")

    total_counts: Dict[str, int] = {}
    for summary in layer_summaries:
        for k, v in summary["counts"].items():
            total_counts[k] = total_counts.get(k, 0) + v

    return {
        "layers": [s["name"] for s in layer_summaries],
        "counts": total_counts,
        "epsg": resolved_epsg,
        "koordsys": koordsys,
        "output_sosi": output_sosi_path,
    }


# ---------------------------------------------------------------------------
# Header builder
# ---------------------------------------------------------------------------


def _build_header(
    *,
    koordsys: Optional[int],
    enhet: float,
    encoding: str,
    min_n: float,
    min_e: float,
    max_n: float,
    max_e: float,
) -> List[str]:
    """Return a list of SOSI header lines (without trailing newlines)."""
    # Map Python encoding → SOSI TEGNSETT name
    tegnsett = _encoding_to_tegnsett(encoding)

    min_n_i, min_e_i = _world_to_sosi_int_ne(min_n, min_e, enhet)
    max_n_i, max_e_i = _world_to_sosi_int_ne(max_n, max_e, enhet)

    lines = [
        ".HODE",
        f"..TEGNSETT {tegnsett}",
        f"..SOSI-VERSJON {_SOSI_VERSION}",
        f"..SOSI-NIVÅ {_SOSI_NIVA}",
        "..TRANSPAR",
        f"...KOORDSYS {koordsys}" if koordsys is not None else "...KOORDSYS 0",
        "...ORIGO-NØ 0 0",
        f"...ENHET {enhet:g}",
        "..OMRÅDE",
        f"...MIN-NØ {min_n_i} {min_e_i}",
        f"...MAX-NØ {max_n_i} {max_e_i}",
        "",
    ]
    return lines


# ---------------------------------------------------------------------------
# Layer processor
# ---------------------------------------------------------------------------


def _process_layer(
    gdf: gpd.GeoDataFrame,
    layer_name: str,
    id_counter: List[int],
    objtype_column: Optional[str],
    enhet: float,
    exclude_set: set,
) -> Tuple[List[str], Dict[str, int]]:
    """Convert a GeoDataFrame into SOSI object lines.

    Returns ``(lines, counts)`` where *lines* is the flat list of text lines
    and *counts* maps ``"punkt"`` / ``"kurve"`` / ``"flate"`` to object counts.
    """
    lines: List[str] = []
    counts: Dict[str, int] = {"punkt": 0, "kurve": 0, "flate": 0}

    for _, row in gdf.iterrows():
        geom = row.get(_GEOMETRY_COL) if hasattr(row, "get") else getattr(row, _GEOMETRY_COL, None)
        if geom is None or geom.is_empty:
            continue

        # Determine OBJTYPE value for this row
        objtype_val: Optional[str] = None
        if objtype_column and objtype_column in gdf.columns:
            raw = row[objtype_column]
            if raw is not None and not (isinstance(raw, float) and pd.isna(raw)):
                objtype_val = str(raw)
        if objtype_val is None:
            objtype_val = layer_name

        geom_type = geom.geom_type

        if geom_type == "Point":
            obj_id = _next_id(id_counter)
            lines.extend(_render_punkt(obj_id, geom, row, objtype_val, enhet, exclude_set))
            counts["punkt"] += 1

        elif geom_type == "MultiPoint":
            for part in geom.geoms:
                obj_id = _next_id(id_counter)
                lines.extend(_render_punkt(obj_id, part, row, objtype_val, enhet, exclude_set))
                counts["punkt"] += 1

        elif geom_type == "LineString":
            obj_id = _next_id(id_counter)
            lines.extend(_render_kurve(obj_id, geom, row, objtype_val, enhet, exclude_set))
            counts["kurve"] += 1

        elif geom_type == "MultiLineString":
            for part in geom.geoms:
                obj_id = _next_id(id_counter)
                lines.extend(_render_kurve(obj_id, part, row, objtype_val, enhet, exclude_set))
                counts["kurve"] += 1

        elif geom_type == "Polygon":
            ring_lines, flate_lines, kurve_count = _render_polygon(
                geom, row, objtype_val, enhet, exclude_set, id_counter
            )
            lines.extend(ring_lines)
            lines.extend(flate_lines)
            counts["kurve"] += kurve_count
            counts["flate"] += 1

        elif geom_type == "MultiPolygon":
            for part in geom.geoms:
                ring_lines, flate_lines, kurve_count = _render_polygon(
                    part, row, objtype_val, enhet, exclude_set, id_counter
                )
                lines.extend(ring_lines)
                lines.extend(flate_lines)
                counts["kurve"] += kurve_count
                counts["flate"] += 1

        else:
            logger.warning("Unsupported geometry type %s — skipping", geom_type)

    return lines, counts


# ---------------------------------------------------------------------------
# Geometry renderers
# ---------------------------------------------------------------------------


def _render_punkt(
    obj_id: int,
    geom: Point,
    row,
    objtype_val: str,
    enhet: float,
    exclude_set: set,
) -> List[str]:
    """Emit a SOSI PUNKT block."""
    coords = list(geom.coords)
    has_z = geom.has_z
    lines = [f".PUNKT {obj_id}:"]
    lines.append(f"..OBJTYPE {objtype_val}")
    lines.extend(_property_lines(row, exclude_set))
    lines.extend(_coord_block(coords, has_z, enhet))
    return lines


def _render_kurve(
    obj_id: int,
    geom: LineString,
    row,
    objtype_val: str,
    enhet: float,
    exclude_set: set,
    *,
    is_ring: bool = False,
) -> List[str]:
    """Emit a SOSI KURVE block.

    When *is_ring* is True, the KURVE is a polygon boundary and carries no
    properties (they belong to the FLATE object).
    """
    coords = list(geom.coords)
    has_z = geom.has_z
    lines = [f".KURVE {obj_id}:"]
    if not is_ring:
        lines.append(f"..OBJTYPE {objtype_val}")
        lines.extend(_property_lines(row, exclude_set))
    lines.extend(_coord_block(coords, has_z, enhet))
    return lines


def _render_polygon(
    geom: Polygon,
    row,
    objtype_val: str,
    enhet: float,
    exclude_set: set,
    id_counter: List[int],
) -> Tuple[List[str], List[str], int]:
    """Emit KURVE ring objects and a FLATE for a polygon.

    Returns ``(ring_lines, flate_lines, kurve_count)``.
    """
    ring_lines: List[str] = []
    ref_ids: List[int] = []

    # Exterior ring
    ext_id = _next_id(id_counter)
    ext_ring = LinearRing(geom.exterior.coords)
    ring_lines.extend(
        _render_kurve(ext_id, LineString(ext_ring.coords), row, objtype_val, enhet, exclude_set, is_ring=True)
    )
    ref_ids.append(ext_id)

    # Interior rings (holes) — negative REF IDs by convention
    for interior in geom.interiors:
        hole_id = _next_id(id_counter)
        ring_lines.extend(
            _render_kurve(hole_id, LineString(interior.coords), row, objtype_val, enhet, exclude_set, is_ring=True)
        )
        ref_ids.append(-hole_id)

    kurve_count = 1 + len(geom.interiors)

    # FLATE — references the ring curves
    flate_id = _next_id(id_counter)
    ref_str = " ".join(f":{r}" if r > 0 else str(r) for r in ref_ids)

    # Interior point for FLATE (centroid projected inside polygon)
    interior_pt = geom.representative_point()
    has_z = geom.has_z
    if has_z:
        # Average Z of exterior ring vertices
        z_vals = [c[2] for c in geom.exterior.coords if len(c) > 2]
        avg_z = sum(z_vals) / len(z_vals) if z_vals else 0.0
        int_n, int_e = interior_pt.y, interior_pt.x
        int_n_i, int_e_i, int_h_i = _world_to_sosi_int(int_e, int_n, avg_z, enhet)
        coord_key = "NØH"
        coord_line = f"...{coord_key}\n{int_n_i} {int_e_i} {int_h_i}"
    else:
        int_n, int_e = interior_pt.y, interior_pt.x
        int_n_i, int_e_i = _world_to_sosi_int_ne(int_n, int_e, enhet)
        coord_key = "NØ"
        coord_line = f"..{coord_key}\n{int_n_i} {int_e_i}"

    flate_lines = [
        f".FLATE {flate_id}:",
        f"..OBJTYPE {objtype_val}",
        *_property_lines(row, exclude_set),
        "..REF " + " ".join(f":{r}" for r in ref_ids),
    ]
    # Emit interior point using coord block helper for consistency
    if has_z:
        z_vals = [c[2] for c in geom.exterior.coords if len(c) > 2]
        avg_z = sum(z_vals) / len(z_vals) if z_vals else 0.0
        pt_coords = [(interior_pt.x, interior_pt.y, avg_z)]
    else:
        pt_coords = [(interior_pt.x, interior_pt.y)]
    flate_lines.extend(_coord_block(pt_coords, has_z, enhet))

    return ring_lines, flate_lines, kurve_count


# ---------------------------------------------------------------------------
# Coordinate helpers
# ---------------------------------------------------------------------------


def _world_to_sosi_int(
    x: float, y: float, z: float, enhet: float
) -> Tuple[int, int, int]:
    """Convert real-world (X=Easting, Y=Northing, Z) to SOSI integers.

    SOSI stores coordinates as (N, E, H) integer pairs scaled by *enhet*.
    Returned order is ``(int_n, int_e, int_h)``.
    """
    int_n = round(y / enhet)
    int_e = round(x / enhet)
    int_h = round(z / enhet)
    return int_n, int_e, int_h


def _world_to_sosi_int_ne(n: float, e: float, enhet: float) -> Tuple[int, int]:
    """Convert Northing/Easting (already in N,E order) to SOSI integers."""
    return round(n / enhet), round(e / enhet)


def _coord_block(
    coords: Sequence[Tuple],
    has_z: bool,
    enhet: float,
) -> List[str]:
    """Emit ``..NØH`` / ``..NØ`` key + coordinate integer lines."""
    if has_z:
        lines = ["..NØH"]
        for c in coords:
            x, y, z = c[0], c[1], c[2]
            int_n, int_e, int_h = _world_to_sosi_int(x, y, z, enhet)
            lines.append(f"{int_n} {int_e} {int_h}")
    else:
        lines = ["..NØ"]
        for c in coords:
            x, y = c[0], c[1]
            int_n, int_e = _world_to_sosi_int_ne(y, x, enhet)
            lines.append(f"{int_n} {int_e}")
    return lines


# ---------------------------------------------------------------------------
# Property helpers
# ---------------------------------------------------------------------------


def _property_lines(row, exclude_set: set) -> List[str]:
    """Yield ``..KEY value`` lines for all non-excluded row columns."""
    lines = []
    for col in row.index:
        if col in exclude_set:
            continue
        val = row[col]
        if val is None or (isinstance(val, float) and pd.isna(val)):
            continue
        # Format numeric values without unnecessary trailing zeros
        if isinstance(val, float) and val == int(val):
            formatted = str(int(val))
        else:
            formatted = str(val)
        # SOSI property name: uppercase the key, spaces → underscores
        key = str(col).upper().replace(" ", "_")
        lines.append(f"..{key} {formatted}")
    return lines


# ---------------------------------------------------------------------------
# EPSG ↔ KOORDSYS lookup
# ---------------------------------------------------------------------------


def _epsg_to_koordsys(epsg: int) -> Optional[int]:
    """Reverse-lookup: EPSG → SOSI KOORDSYS code."""
    try:
        koordsys_map = load_koordsys_map()
    except Exception:
        return None
    for code_str, entry in koordsys_map.get("koordsys", {}).items():
        if entry.get("epsg") == epsg:
            try:
                return int(code_str)
            except ValueError:
                pass
    return None


def _encoding_to_tegnsett(encoding: str) -> str:
    _map = {
        "iso8859-1": "ISO8859-1",
        "latin-1": "ISO8859-1",
        "latin1": "ISO8859-1",
        "utf-8": "UTF-8",
        "utf8": "UTF-8",
        "iso8859-10": "ISO8859-10",
    }
    return _map.get(encoding.lower(), encoding.upper())


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------


def _next_id(counter: List[int]) -> int:
    val = counter[0]
    counter[0] += 1
    return val


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Export a GeoPackage to a SOSI text file.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--gpkg", help="Input GeoPackage file path")
    p.add_argument("--output", help="Output SOSI file path")
    p.add_argument("--layer", default=None, help="Layer name (default: all layers)")
    p.add_argument("--epsg", type=int, default=None, help="Override EPSG code")
    p.add_argument("--koordsys", type=int, default=None, help="Override KOORDSYS code")
    p.add_argument("--objtype-column", default=None, help="Column for ..OBJTYPE values")
    p.add_argument("--enhet", type=float, default=_DEFAULT_ENHET, help="Coordinate scale factor")
    p.add_argument("--encoding", default=_DEFAULT_ENCODING, help="Output text encoding")
    p.add_argument("--exclude", nargs="*", default=None, help="Columns to exclude from properties")
    return p

    # Example usage:
    # python .\src\gpkg_to_sosi.py --gpkg ".\input\follum.gpkg" --output ".\output\follum.sos" --layer follum --epsg 25833 --koordsys 22 --objtype-column type --enhet 0.01 --encoding ISO8859-1 --exclude id timestamp


def main(argv: Optional[List[str]] = None) -> None:
    args = _build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    result = export_gpkg_to_sosi(
        args.gpkg,
        args.output,
        layer_name=args.layer,
        epsg=args.epsg,
        koordsys_code=args.koordsys,
        objtype_column=args.objtype_column,
        enhet=args.enhet,
        encoding=args.encoding,
        exclude_columns=args.exclude,
    )
    print(f"Written: {result['output_sosi']}")
    print(f"Layers:  {result['layers']}")
    print(f"Counts:  {result['counts']}")


if __name__ == "__main__":
    main()
