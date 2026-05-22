"""Convert a SOSI VA file to an enriched 3D GeoPackage.

Parses SOSI PUNKT and KURVE objects from VA (water/wastewater) data and
writes them as GeoPackage layers with:

  - **Pipes** (``ledning`` layer):  3D LineString geometry with Z linearly
    interpolated from ``F_Z`` to ``T_Z`` (invert elevations at start/end).
    Interior vertices with non-zero H are kept as anchor points.
  - **Manholes** (``kum`` layer):  3D Point geometry with Z = TOPPLOKKH.
    ``CYLINDER_HEIGHT`` column computed as TOPPLOKKH − HBUNN (or 2.0 m
    default when heights are unavailable/invalid).
  - **Drainage inlets** (``sluk`` layer): 3D Point geometry.
  - **Other VA points** (``va_punkt`` layer): remaining point OBJTYPEs.

The output GeoPackage is designed to be processed directly by
``geopkg2ifc.py`` with ``config-va-sosi.jsonc``.

Usage::

    python sosidirect/va_sosi_to_gpkg.py sosidirect/KabelkartVAgva.sos output/va_data.gpkg
    python sosidirect/va_sosi_to_gpkg.py --epsg 25832 input.sos output.gpkg

Dependencies:
    - geopandas (+ pyogrio for GPKG I/O)
    - shapely
    - sosi_parser (local module)
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import re
import sys
from collections import OrderedDict
from typing import Dict, List, Optional, Sequence, Tuple

# Allow running from repo root or sosidirect/ directory
if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    sys.path.insert(0, os.path.dirname(__file__))

import geopandas as gpd
from shapely.geometry import LineString, Point

from sosidirect.sosi_parser import (
    SosiObject,
    densify_buep,
    load_koordsys_map,
    parse_sosi_file,
)

logger = logging.getLogger(__name__)

# Sentinel threshold — SOSI uses -9999.90 for missing Z values
_INVALID_Z_THRESHOLD = -9999.0

# Default cylinder height (metres) when TOPPLOKKH/HBUNN are missing
_DEFAULT_CYLINDER_HEIGHT = 2.0

# OBJTYPEs that go into separate point layers
_KUM_TYPES = {"Kum", "Sandfangskum"}
_SLUK_TYPES = {"Sluk", "Gategutt"}

# OBJTYPEs that are pipe/ledning objects (KURVE geometry)
_PIPE_TYPES = {
    "Spillvannsledning", "Vannledning", "Overvannsledning",
    "Drensledning", "AnnenLedningVA", "AvløpFelles",
}


# ============================================================================
# Z-interpolation for pipes
# ============================================================================

def _interpolated_coords(
    obj: SosiObject,
    enhet: float,
    origo_n: float = 0.0,
    origo_e: float = 0.0,
) -> Tuple[List[Tuple[float, float, float]], bool]:
    """Return 3D coords with Z linearly interpolated from F_Z to T_Z.

    Ported from sosi_kurve_to_ifc.py.

    Returns:
        Tuple of (coords_list, has_valid_fz_tz) where coords are (N, E, H)
        and the boolean indicates whether F_Z/T_Z interpolation was applied.
    """
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)  # (N, E, H)
    if len(coords) < 2:
        return coords, False

    f_z_raw = obj.get_property("F_Z")
    t_z_raw = obj.get_property("T_Z")

    if f_z_raw is None or t_z_raw is None:
        return coords, False

    try:
        f_z = float(f_z_raw.replace(",", "."))
        t_z = float(t_z_raw.replace(",", "."))
    except (ValueError, AttributeError):
        return coords, False

    # Check for sentinel values
    if f_z <= _INVALID_Z_THRESHOLD or t_z <= _INVALID_Z_THRESHOLD:
        return coords, False

    # Cumulative 2D distance along the polyline
    chain = [0.0]
    for i in range(1, len(coords)):
        n0, e0, _ = coords[i - 1]
        n1, e1, _ = coords[i]
        chain.append(chain[-1] + math.hypot(n1 - n0, e1 - e0))

    if chain[-1] <= 0.0:
        return [(n, e, f_z) for n, e, _ in coords], True

    # Anchors: endpoints use F_Z/T_Z; interior points with non-zero H kept
    last = len(coords) - 1
    anchors = [(0, f_z)]
    for i in range(1, last):
        _, _, h = coords[i]
        if h != 0.0:
            anchors.append((i, h))
    anchors.append((last, t_z))

    # Linear interpolation between each pair of anchors by distance
    out: List[Optional[Tuple[float, float, float]]] = [None] * len(coords)
    for k in range(len(anchors) - 1):
        ia, za = anchors[k]
        ib, zb = anchors[k + 1]
        da, db = chain[ia], chain[ib]
        span = db - da
        for j in range(ia, ib + 1):
            t = 0.0 if span == 0.0 else (chain[j] - da) / span
            n, e, _ = coords[j]
            out[j] = (n, e, za + (zb - za) * t)

    return out, True


# ============================================================================
# Attribute extraction helpers
# ============================================================================

def _sanitize_name(name: str) -> str:
    """Clean a property name for GeoPackage column use."""
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "Unknown"


def _coerce_scalar(value: object) -> object:
    """Convert a string value to the most appropriate Python type."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return ""
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    if re.fullmatch(r"[-+]?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    if re.fullmatch(r"[-+]?\d*(?:\.\d+)?", text) and text not in {"", ".", "+", "-"}:
        try:
            return float(text)
        except ValueError:
            return text
    return text


def _build_punkt_attributes(obj: SosiObject) -> Dict[str, object]:
    """Build attribute dict for a PUNKT object."""
    out: Dict[str, object] = {
        "SOSI_TYPE": obj.object_type,
        "SOSI_ID": obj.object_id,
    }
    if obj.objtype:
        out["OBJTYPE"] = obj.objtype

    # Top-level properties
    for k, v in obj.top_level.items():
        if k.upper() == "OBJTYPE":
            continue
        key = _sanitize_name(k)
        if key not in out:
            out[key] = _coerce_scalar(v)

    # Nested section properties (e.g. EGS_PUNKT → SID, FUNKSJON, etc.)
    for section, values in obj.nested.items():
        for k, v in values.items():
            key = _sanitize_name(k)
            if key not in out:
                out[key] = _coerce_scalar(v)

    return out


def _build_kurve_attributes(obj: SosiObject) -> Dict[str, object]:
    """Build attribute dict for a KURVE object."""
    out: Dict[str, object] = {
        "SOSI_TYPE": obj.object_type,
        "SOSI_ID": obj.object_id,
    }
    if obj.objtype:
        out["OBJTYPE"] = obj.objtype

    # Top-level
    for k, v in obj.top_level.items():
        if k.upper() == "OBJTYPE":
            continue
        key = _sanitize_name(k)
        if key not in out:
            out[key] = _coerce_scalar(v)

    # Nested (EGS_LEDNING → SID, L_TEMA, DIMENSJON, F_Z, T_Z, etc.)
    for section, values in obj.nested.items():
        for k, v in values.items():
            key = _sanitize_name(k)
            if key not in out:
                out[key] = _coerce_scalar(v)

    return out


def _resolve_manhole_height(obj: SosiObject, z_from_geom: float) -> Tuple[float, float, str]:
    """Compute manhole Z placement and cylinder height.

    Returns:
        (top_z, cylinder_height, height_source) where:
        - top_z: elevation of the manhole top
        - cylinder_height: depth from top to bottom
        - height_source: description of how values were determined
    """
    topplokkh_raw = obj.get_property("TOPPLOKKH")
    hbunn_raw = obj.get_property("HBUNN")

    topplokkh = None
    hbunn = None

    if topplokkh_raw is not None:
        try:
            val = float(topplokkh_raw.replace(",", "."))
            if val > _INVALID_Z_THRESHOLD and val != 0.0:
                topplokkh = val
        except (ValueError, AttributeError):
            pass

    if hbunn_raw is not None:
        try:
            val = float(hbunn_raw.replace(",", "."))
            if val > _INVALID_Z_THRESHOLD and val != 0.0:
                hbunn = val
        except (ValueError, AttributeError):
            pass

    # Determine top Z
    if topplokkh is not None:
        top_z = topplokkh
    elif z_from_geom > _INVALID_Z_THRESHOLD and z_from_geom != 0.0:
        top_z = z_from_geom
    else:
        top_z = 0.0

    # Determine cylinder height
    if topplokkh is not None and hbunn is not None:
        depth = topplokkh - hbunn
        if depth > 0.0:
            return top_z, depth, "TOPPLOKKH-HBUNN"

    return top_z, _DEFAULT_CYLINDER_HEIGHT, "default_2m"


# ============================================================================
# GeoPackage writer
# ============================================================================

def _write_layer(
    rows: List[Dict],
    gpkg_path: str,
    layer_name: str,
    crs: Optional[str],
    is_first: bool,
) -> None:
    """Write rows to a GeoPackage layer."""
    gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)
    if is_first:
        gdf.to_file(gpkg_path, layer=layer_name, driver="GPKG")
    else:
        gdf.to_file(gpkg_path, layer=layer_name, driver="GPKG", mode="a")


# ============================================================================
# Main export function
# ============================================================================

def export_va_sosi_to_gpkg(
    sosi_path: str,
    output_gpkg_path: str,
    *,
    epsg: Optional[int] = None,
    buep_segments: int = 16,
) -> Dict[str, object]:
    """Export a SOSI VA file to an enriched 3D GeoPackage.

    Parameters
    ----------
    sosi_path:
        Path to the SOSI text file.
    output_gpkg_path:
        Output GeoPackage file path.
    epsg:
        Override EPSG code.  If *None*, auto-detected from header KOORDSYS.
    buep_segments:
        Number of segments for BUEP arc densification.

    Returns
    -------
    dict
        Export summary with counts and metadata.
    """
    sosi = parse_sosi_file(sosi_path)
    header = sosi.header
    enhet = header.enhet
    origo_n = header.origo_n
    origo_e = header.origo_e

    # CRS resolution
    if epsg is None:
        koordsys_map_data = load_koordsys_map()
        epsg = header.epsg_code(koordsys_map_data.get("koordsys"))
    crs = f"EPSG:{epsg}" if epsg is not None else None

    # Classify objects
    kurve_objs: List[SosiObject] = []
    punkt_objs: List[SosiObject] = []
    skipped: Dict[int, str] = {}

    for obj in sosi.objects.values():
        otype = obj.object_type
        if otype in ("KURVE", "BUEP"):
            kurve_objs.append(obj)
        elif otype == "PUNKT":
            punkt_objs.append(obj)

    written_layers: List[str] = []
    counts: Dict[str, int] = {}
    first_layer = True

    # ------------------------------------------------------------------
    # LEDNING layer (all pipe KURVE objects in one layer)
    # ------------------------------------------------------------------
    if kurve_objs:
        rows = []
        interpolated_count = 0
        raw_count = 0

        for obj in kurve_objs:
            try:
                # Get coordinates — BUEP needs arc densification
                if obj.object_type == "BUEP":
                    coords = densify_buep(
                        obj, enhet, origo_n, origo_e,
                        num_segments=buep_segments,
                    )
                    has_fz_tz = False
                else:
                    coords, has_fz_tz = _interpolated_coords(
                        obj, enhet, origo_n, origo_e,
                    )

                if len(coords) < 2:
                    skipped[obj.object_id] = "fewer than 2 coordinates"
                    continue

                if has_fz_tz:
                    interpolated_count += 1
                else:
                    raw_count += 1

                # Swap (N, E, H) → (E, N, H) for standard XY axes
                line_coords = [(e, n, h) for n, e, h in coords]
                geom = LineString(line_coords)

                attrs = _build_kurve_attributes(obj)
                attrs["HAS_FZ_TZ"] = has_fz_tz
                rows.append({**attrs, "geometry": geom})

            except Exception as exc:
                skipped[obj.object_id] = str(exc)

        if rows:
            _write_layer(rows, output_gpkg_path, "ledning", crs, first_layer)
            first_layer = False
            written_layers.append("ledning")
            counts["ledning"] = len(rows)
            logger.info(
                f"  ledning: {len(rows)} pipes "
                f"({interpolated_count} with F_Z/T_Z interpolation, "
                f"{raw_count} raw coordinates)"
            )

    # ------------------------------------------------------------------
    # PUNKT layers (split by OBJTYPE category)
    # ------------------------------------------------------------------
    kum_rows: List[Dict] = []
    sluk_rows: List[Dict] = []
    va_punkt_rows: List[Dict] = []

    for obj in punkt_objs:
        try:
            coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
            if not coords:
                skipped[obj.object_id] = "no coordinates"
                continue

            n, e, h = coords[0]
            z_from_geom = h  # raw Z from SOSI coordinate (scaled)
            objtype = obj.objtype or ""

            attrs = _build_punkt_attributes(obj)

            if objtype in _KUM_TYPES:
                top_z, cyl_h, h_source = _resolve_manhole_height(obj, z_from_geom)
                geom = Point(e, n, top_z)  # swap N,E → E,N
                attrs["CYLINDER_HEIGHT"] = round(cyl_h, 2)
                attrs["HEIGHT_SOURCE"] = h_source
                attrs["TOP_Z"] = round(top_z, 2)
                kum_rows.append({**attrs, "geometry": geom})

            elif objtype in _SLUK_TYPES:
                top_z, cyl_h, h_source = _resolve_manhole_height(obj, z_from_geom)
                geom = Point(e, n, top_z)
                attrs["CYLINDER_HEIGHT"] = round(cyl_h, 2)
                attrs["HEIGHT_SOURCE"] = h_source
                attrs["TOP_Z"] = round(top_z, 2)
                sluk_rows.append({**attrs, "geometry": geom})

            else:
                # Other VA point types — use raw Z or TOPPLOKKH
                topplokkh_raw = obj.get_property("TOPPLOKKH")
                z = z_from_geom
                if topplokkh_raw is not None:
                    try:
                        val = float(topplokkh_raw.replace(",", "."))
                        if val > _INVALID_Z_THRESHOLD and val != 0.0:
                            z = val
                    except (ValueError, AttributeError):
                        pass
                geom = Point(e, n, z)
                va_punkt_rows.append({**attrs, "geometry": geom})

        except Exception as exc:
            skipped[obj.object_id] = str(exc)

    # Write point layers
    if kum_rows:
        _write_layer(kum_rows, output_gpkg_path, "kum", crs, first_layer)
        first_layer = False
        written_layers.append("kum")
        counts["kum"] = len(kum_rows)

    if sluk_rows:
        _write_layer(sluk_rows, output_gpkg_path, "sluk", crs, first_layer)
        first_layer = False
        written_layers.append("sluk")
        counts["sluk"] = len(sluk_rows)

    if va_punkt_rows:
        _write_layer(va_punkt_rows, output_gpkg_path, "va_punkt", crs, first_layer)
        first_layer = False
        written_layers.append("va_punkt")
        counts["va_punkt"] = len(va_punkt_rows)

    # If nothing written, create empty file
    if first_layer:
        empty = gpd.GeoDataFrame(geometry=[], crs=crs)
        empty.to_file(output_gpkg_path, driver="GPKG")

    return {
        "header": {
            "tegnsett": header.tegnsett,
            "koordsys": header.koordsys,
            "enhet": header.enhet,
            "vert_datum": header.vert_datum,
            "sosi_versjon": header.sosi_versjon,
        },
        "epsg": epsg,
        "total_objects": len(sosi.objects),
        "layers": written_layers,
        "counts": counts,
        "skipped": skipped,
        "output_gpkg": output_gpkg_path,
    }


# ============================================================================
# CLI
# ============================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert a SOSI VA file to an enriched 3D GeoPackage "
                    "suitable for processing by geopkg2ifc.py."
    )
    parser.add_argument("sosi_file", help="Path to SOSI text file (.sos / .sosi)")
    parser.add_argument("output_gpkg", help="Output GeoPackage path")
    parser.add_argument(
        "--epsg", type=int, default=None,
        help="Override EPSG code (auto-detected from KOORDSYS if omitted)",
    )
    parser.add_argument(
        "--buep-segments", type=int, default=16,
        help="Number of segments for BUEP arc densification (default: 16)",
    )
    return parser


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = build_arg_parser()
    args = parser.parse_args()

    summary = export_va_sosi_to_gpkg(
        args.sosi_file,
        args.output_gpkg,
        epsg=args.epsg,
        buep_segments=args.buep_segments,
    )

    hdr = summary["header"]
    print("SOSI VA to GeoPackage export summary")
    print(f"  TEGNSETT:     {hdr['tegnsett']}")
    print(f"  KOORDSYS:     {hdr['koordsys']}")
    print(f"  ENHET:        {hdr['enhet']}")
    print(f"  VERT-DATUM:   {hdr['vert_datum']}")
    print(f"  SOSI-VERSJON: {hdr['sosi_versjon']}")
    print(f"  EPSG:         {summary['epsg']}")
    print(f"  Total objects: {summary['total_objects']}")
    print(f"  Layers written: {summary['layers']}")
    for layer_name, count in summary["counts"].items():
        print(f"    {layer_name}: {count} features")
    if summary["skipped"]:
        n_skipped = len(summary["skipped"])
        print(f"  Skipped: {n_skipped} objects")
        for oid, reason in list(summary["skipped"].items())[:10]:
            print(f"    ID {oid}: {reason}")
        if n_skipped > 10:
            print(f"    ... and {n_skipped - 10} more")
    print(f"  Output: {summary['output_gpkg']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
