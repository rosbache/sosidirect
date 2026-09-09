"""Export all SOSI geometry types to GeoPackage layers.

Supports PUNKT, KURVE, BUEP, FLATE, and TEKST objects from any SOSI file.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from collections import OrderedDict
from typing import Dict, List, Optional, Sequence, Tuple

if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import geopandas as gpd
from shapely.geometry import LineString, Point, Polygon

from sosidirect2ifc.sosi_parser import (
    SosiFile,
    SosiObject,
    densify_buep,
    load_koordsys_map,
    parse_sosi_file,
    resolve_flate_geometry,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_DEFAULT_OBJTYPE_Z_PROPERTY: Dict[str, str] = {
    "Høydekurve": "HØYDE",
}


def _resolve_z_override(
    obj: SosiObject,
    objtype_z_property: Optional[Dict[str, str]],
) -> Optional[float]:
    """Return a Z override value from a property if *obj* matches the map."""
    if objtype_z_property is None or obj.objtype is None:
        return None
    prop_key = objtype_z_property.get(obj.objtype)
    if prop_key is None:
        return None
    raw = obj.get_property(prop_key)
    if raw is None:
        return None
    try:
        return float(raw.replace(",", "."))
    except (ValueError, AttributeError):
        return None


def export_sosi_to_gpkg(
    sosi_path: str,
    output_gpkg_path: str,
    *,
    epsg: Optional[int] = None,
    layers: Optional[Sequence[str]] = None,
    objtype_filter: Optional[Sequence[str]] = None,
    buep_segments: int = 16,
    objtype_z_property: Optional[Dict[str, str]] = _DEFAULT_OBJTYPE_Z_PROPERTY,
) -> Dict[str, object]:
    """Export all objects from a SOSI file to GeoPackage.

    Parameters
    ----------
    sosi_path:
        Path to the SOSI text file.
    output_gpkg_path:
        Output GeoPackage file path.
    epsg:
        Override EPSG code.  If *None*, auto-detected from header KOORDSYS.
    layers:
        Restrict export to these geometry layers.  Valid names:
        ``punkt``, ``kurve``, ``flate``, ``tekst``.  *None* exports all.
    objtype_filter:
        If given, only export objects whose ``OBJTYPE`` is in this list.
    buep_segments:
        Number of segments for BUEP arc densification.
    objtype_z_property:
        Mapping of OBJTYPE value (case-sensitive) to a normalised property key
        whose float value overrides the Z coordinate for all points in the
        object.  Use this when coordinates are 2-D and elevation is stored as a
        separate attribute (e.g. ``..HØYDE`` on ``Høydekurve`` contour lines).
        Defaults to ``{"Høydekurve": "HØYDE"}``.  Pass ``None`` to disable.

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

    layer_set = set(l.lower() for l in layers) if layers else None
    objtype_set = set(o.upper() for o in objtype_filter) if objtype_filter else None

    def _want_layer(name: str) -> bool:
        return layer_set is None or name in layer_set

    def _want_objtype(obj: SosiObject) -> bool:
        if objtype_set is None:
            return True
        return obj.objtype is not None and obj.objtype.upper() in objtype_set

    # Classify objects
    punkt_objs: List[SosiObject] = []
    kurve_objs: List[SosiObject] = []
    flate_objs: List[SosiObject] = []
    tekst_objs: List[SosiObject] = []
    skipped: Dict[int, str] = {}

    for obj in sosi.objects.values():
        if not _want_objtype(obj):
            continue
        otype = obj.object_type
        if otype == "PUNKT":
            punkt_objs.append(obj)
        elif otype in ("KURVE", "BUEP"):
            kurve_objs.append(obj)
        elif otype == "FLATE":
            flate_objs.append(obj)
        elif otype == "TEKST":
            tekst_objs.append(obj)

    written_layers: List[str] = []
    counts: Dict[str, int] = {}
    first_layer = True

    # --- PUNKT layer ---
    if _want_layer("punkt") and punkt_objs:
        rows = []
        for obj in punkt_objs:
            try:
                z_override = _resolve_z_override(obj, objtype_z_property)
                coords = obj.scaled_coordinates(enhet, origo_n, origo_e, z_override=z_override)
                if not coords:
                    continue
                n, e, h = coords[0]
                geom = Point(e, n, h)  # swap N,E → X(E), Y(N)
                attrs = _build_attributes(obj, enhet)
                rows.append({**attrs, "geometry": geom})
            except Exception as exc:
                skipped[obj.object_id] = str(exc)
        if rows:
            _write_layer(rows, output_gpkg_path, "punkt", crs, first_layer)
            first_layer = False
            written_layers.append("punkt")
            counts["punkt"] = len(rows)

    # --- KURVE + BUEP layer ---
    if _want_layer("kurve") and kurve_objs:
        rows = []
        for obj in kurve_objs:
            try:
                z_override = _resolve_z_override(obj, objtype_z_property)
                if obj.object_type == "BUEP":
                    coords = densify_buep(
                        obj, enhet, origo_n, origo_e,
                        num_segments=buep_segments,
                    )
                    if z_override is not None:
                        coords = [(n, e, z_override) for n, e, _ in coords]
                else:
                    coords = obj.scaled_coordinates(enhet, origo_n, origo_e, z_override=z_override)
                if len(coords) < 2:
                    continue
                line_coords = [(e, n, h) for n, e, h in coords]
                geom = LineString(line_coords)
                attrs = _build_attributes(obj, enhet)
                rows.append({**attrs, "geometry": geom})
            except Exception as exc:
                skipped[obj.object_id] = str(exc)
        if rows:
            _write_layer(rows, output_gpkg_path, "kurve", crs, first_layer)
            first_layer = False
            written_layers.append("kurve")
            counts["kurve"] = len(rows)

    # --- FLATE layer ---
    if _want_layer("flate") and flate_objs:
        rows = []
        for obj in flate_objs:
            try:
                ring = resolve_flate_geometry(
                    obj, sosi.objects, enhet, origo_n, origo_e
                )
                if ring is None or len(ring) < 4:
                    skipped[obj.object_id] = "Could not resolve FLATE boundary"
                    continue
                poly_coords = [(e, n, h) for n, e, h in ring]
                geom = Polygon(poly_coords)
                if geom.is_empty:
                    continue
                attrs = _build_attributes(obj, enhet)
                rows.append({**attrs, "geometry": geom})
            except Exception as exc:
                skipped[obj.object_id] = str(exc)
        if rows:
            _write_layer(rows, output_gpkg_path, "flate", crs, first_layer)
            first_layer = False
            written_layers.append("flate")
            counts["flate"] = len(rows)

    # --- TEKST layer ---
    if _want_layer("tekst") and tekst_objs:
        rows = []
        for obj in tekst_objs:
            try:
                coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
                if not coords:
                    continue
                n, e, h = coords[0]
                geom = Point(e, n, h)
                attrs = _build_attributes(obj, enhet)
                if obj.streng is not None:
                    attrs["STRENG"] = obj.streng
                rows.append({**attrs, "geometry": geom})
            except Exception as exc:
                skipped[obj.object_id] = str(exc)
        if rows:
            _write_layer(rows, output_gpkg_path, "tekst", crs, first_layer)
            first_layer = False
            written_layers.append("tekst")
            counts["tekst"] = len(rows)

    # If nothing written, create empty file so caller gets a valid GeoPackage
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


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _write_layer(
    rows: List[Dict],
    gpkg_path: str,
    layer_name: str,
    crs: Optional[str],
    is_first: bool,
) -> None:
    gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)
    if is_first:
        gdf.to_file(gpkg_path, layer=layer_name, driver="GPKG")
    else:
        gdf.to_file(gpkg_path, layer=layer_name, driver="GPKG", mode="a")


def _build_attributes(obj: SosiObject, enhet: float) -> Dict[str, object]:
    flat = _flatten_properties(obj)
    out: Dict[str, object] = {
        "SOSI_TYPE": obj.object_type,
        "SOSI_ID": obj.object_id,
        "SOSI_ENHET": float(enhet),
    }
    if obj.objtype:
        out["OBJTYPE"] = obj.objtype
    for raw_key, raw_val in flat.items():
        key = _sanitize_property_name(raw_key)
        if key in out:
            continue  # don't overwrite our special columns
        out[key] = _coerce_scalar(raw_val)
    return out


def _flatten_properties(obj: SosiObject) -> OrderedDict[str, str]:
    flat: OrderedDict[str, str] = OrderedDict()
    for k, v in obj.top_level.items():
        if k.upper() == "OBJTYPE":
            continue  # already a dedicated column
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


def _coerce_scalar(value: object) -> object:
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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export a SOSI file to GeoPackage with separate layers "
                    "for PUNKT, KURVE/BUEP, FLATE, and TEKST geometry."
    )
    parser.add_argument("sosi_file", help="Path to SOSI text file (.sos / .sosi)")
    parser.add_argument("output_gpkg", help="Output GeoPackage path")
    parser.add_argument(
        "--epsg", type=int, default=None,
        help="Override EPSG code (auto-detected from KOORDSYS if omitted)",
    )
    parser.add_argument(
        "--layers", default=None,
        help="Comma-separated layer names to export (punkt,kurve,flate,tekst)",
    )
    parser.add_argument(
        "--objtype-filter", nargs="+", default=None,
        help="Only export objects with these OBJTYPEs",
    )
    parser.add_argument(
        "--buep-segments", type=int, default=16,
        help="Number of segments for BUEP arc densification (default: 16)",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    layer_list = None
    if args.layers:
        layer_list = [l.strip() for l in args.layers.split(",")]

    summary = export_sosi_to_gpkg(
        args.sosi_file,
        args.output_gpkg,
        epsg=args.epsg,
        layers=layer_list,
        objtype_filter=args.objtype_filter,
        buep_segments=args.buep_segments,
    )

    hdr = summary["header"]
    print("SOSI to GeoPackage export summary")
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
        # Show first few
        for oid, reason in list(summary["skipped"].items())[:10]:
            print(f"    ID {oid}: {reason}")
        if n_skipped > 10:
            print(f"    ... and {n_skipped - 10} more")
    print(f"  Output: {summary['output_gpkg']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
