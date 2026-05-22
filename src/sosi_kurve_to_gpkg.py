"""Export selected SOSI KURVE objects to GeoPackage centerlines and pipe meshes."""

from __future__ import annotations

import argparse
from collections import OrderedDict
import math
import os
import re
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import geopandas as gpd
from shapely.geometry import LineString, MultiPolygon, Polygon

from sosidirect2ifc.sosi_kurve_parser import SosiKurve, parse_curve_id_tokens, parse_sosi_kurver

Point3D = Tuple[float, float, float]


def export_kurves_to_gpkg(
    sosi_path: str,
    output_gpkg_path: str,
    curve_ids: Iterable[int],
    *,
    mesh_sides: int = 16,
    centerline_layer: str = "pipe_centerlines_3d",
    mesh_layer: str = "pipe_mesh_3d",
    epsg: Optional[int] = None,
) -> Dict[str, object]:
    """Export selected KURVE IDs to GeoPackage layers for QGIS workflows."""
    if mesh_sides < 8:
        raise ValueError("mesh_sides must be >= 8")

    ids = list(curve_ids)
    enhet, kurver, missing_ids = parse_sosi_kurver(sosi_path, ids)
    if not kurver:
        raise ValueError("None of the requested KURVE ids were found in the SOSI file")

    center_rows: List[Dict[str, object]] = []
    mesh_rows: List[Dict[str, object]] = []
    skipped: Dict[int, str] = {}

    for kurve_id in sorted(kurver):
        kurve = kurver[kurve_id]
        try:
            coords = kurve.interpolated_coordinates(enhet)
            # Match IFC export behavior for this dataset.
            coords = [(y, x, z) for x, y, z in coords]
            diameter_mm = kurve.dimension_mm()
            if diameter_mm <= 0:
                raise ValueError("DIMENSJON must be positive")

            radius_m = diameter_mm / 2000.0
            attrs = _build_feature_attributes(kurve, enhet, diameter_mm, radius_m)

            center_geom = LineString(coords)
            center_rows.append({**attrs, "geometry": center_geom})

            mesh_geom = _build_pipe_mesh(coords, radius_m, mesh_sides)
            mesh_rows.append({**attrs, "geometry": mesh_geom})

        except Exception as exc:  # pragma: no cover - defensive per-feature boundary
            skipped[kurve_id] = str(exc)

    crs = f"EPSG:{epsg}" if epsg is not None else None
    center_gdf = gpd.GeoDataFrame(center_rows, geometry="geometry", crs=crs)
    mesh_gdf = gpd.GeoDataFrame(mesh_rows, geometry="geometry", crs=crs)

    center_gdf.to_file(output_gpkg_path, layer=centerline_layer, driver="GPKG")
    mesh_gdf.to_file(output_gpkg_path, layer=mesh_layer, driver="GPKG", mode="a")

    return {
        "enhet": enhet,
        "requested_ids": sorted(ids),
        "found_ids": sorted(kurver.keys()),
        "missing_ids": missing_ids,
        "centerline_count": len(center_gdf),
        "mesh_count": len(mesh_gdf),
        "skipped": skipped,
        "output_gpkg": output_gpkg_path,
        "centerline_layer": centerline_layer,
        "mesh_layer": mesh_layer,
        "epsg": epsg,
    }


def _build_feature_attributes(
    kurve: SosiKurve,
    enhet: float,
    diameter_mm: float,
    radius_m: float,
) -> Dict[str, object]:
    flat = _flatten_kurve_properties(kurve)
    out: Dict[str, object] = {
        "KURVE_ID": kurve.kurve_id,
        "KURVE_TYPE": "KURVE",
        "SOSI_ENHET": float(enhet),
        "PIPE_DIAMETER_MM": float(diameter_mm),
        "PIPE_RADIUS_M": float(radius_m),
    }

    for raw_key, raw_val in flat.items():
        key = _sanitize_property_name(raw_key)
        out[key] = _coerce_scalar(raw_val)

    return out


def _flatten_kurve_properties(kurve: SosiKurve) -> OrderedDict[str, str]:
    flat: OrderedDict[str, str] = OrderedDict()
    for k, v in kurve.top_level.items():
        flat[k] = v
    for section, values in kurve.nested.items():
        for k, v in values.items():
            prefixed = f"{section}_{k}"
            flat[prefixed] = v
            if section == "EGS_LEDNING" and k not in flat:
                flat[k] = v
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


def _build_pipe_mesh(coords: Sequence[Point3D], radius: float, sides: int) -> MultiPolygon:
    if len(coords) < 2:
        raise ValueError("At least two vertices are required to build pipe mesh")

    rings = [_build_ring(coords, i, radius, sides) for i in range(len(coords))]
    tris: List[Polygon] = []

    for i in range(len(rings) - 1):
        ra = rings[i]
        rb = rings[i + 1]
        for j in range(sides):
            j1 = (j + 1) % sides
            tris.extend(_quad_to_triangles(ra[j], rb[j], rb[j1], ra[j1]))

    # End caps
    start_center = coords[0]
    end_center = coords[-1]
    start_ring = rings[0]
    end_ring = rings[-1]

    for j in range(sides):
        j1 = (j + 1) % sides
        tris.append(_triangle_polygon(start_center, start_ring[j1], start_ring[j]))
        tris.append(_triangle_polygon(end_center, end_ring[j], end_ring[j1]))

    tris = [p for p in tris if p is not None]
    if not tris:
        raise ValueError("Mesh construction produced no valid triangles")

    return MultiPolygon(tris)


def _build_ring(coords: Sequence[Point3D], idx: int, radius: float, sides: int) -> List[Point3D]:
    center = coords[idx]
    tangent = _vertex_tangent(coords, idx)

    ref = (0.0, 0.0, 1.0)
    if abs(_dot(tangent, ref)) > 0.95:
        ref = (1.0, 0.0, 0.0)

    u = _normalize(_cross(tangent, ref))
    v = _normalize(_cross(tangent, u))

    ring: List[Point3D] = []
    for k in range(sides):
        a = 2.0 * math.pi * (k / sides)
        ca = math.cos(a)
        sa = math.sin(a)
        offset = (
            radius * (ca * u[0] + sa * v[0]),
            radius * (ca * u[1] + sa * v[1]),
            radius * (ca * u[2] + sa * v[2]),
        )
        ring.append((center[0] + offset[0], center[1] + offset[1], center[2] + offset[2]))
    return ring


def _vertex_tangent(coords: Sequence[Point3D], idx: int) -> Point3D:
    if idx == 0:
        return _normalize(_sub(coords[1], coords[0]))
    if idx == len(coords) - 1:
        return _normalize(_sub(coords[-1], coords[-2]))

    prev_dir = _normalize(_sub(coords[idx], coords[idx - 1]))
    next_dir = _normalize(_sub(coords[idx + 1], coords[idx]))
    blend = (prev_dir[0] + next_dir[0], prev_dir[1] + next_dir[1], prev_dir[2] + next_dir[2])
    n = _norm(blend)
    if n == 0.0:
        return prev_dir
    return (blend[0] / n, blend[1] / n, blend[2] / n)


def _quad_to_triangles(a: Point3D, b: Point3D, c: Point3D, d: Point3D) -> List[Polygon]:
    return [_triangle_polygon(a, b, c), _triangle_polygon(a, c, d)]


def _triangle_polygon(p0: Point3D, p1: Point3D, p2: Point3D) -> Optional[Polygon]:
    if p0 == p1 or p1 == p2 or p0 == p2:
        return None
    return Polygon([p0, p1, p2, p0])


def _sub(a: Point3D, b: Point3D) -> Point3D:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Point3D, b: Point3D) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Point3D, b: Point3D) -> Point3D:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(v: Point3D) -> float:
    return math.sqrt(_dot(v, v))


def _normalize(v: Point3D) -> Point3D:
    n = _norm(v)
    if n == 0.0:
        return (0.0, 0.0, 1.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Export selected SOSI KURVE IDs to GeoPackage with "
            "3D centerlines and MultiPolygonZ pipe meshes."
        )
    )
    parser.add_argument("sosi_file", help="Path to SOSI text file")
    parser.add_argument("output_gpkg", help="Output GeoPackage path")
    parser.add_argument("--ids", nargs="+", required=True, help="Curve identifiers")
    parser.add_argument("--mesh-sides", type=int, default=16, help="Pipe mesh circle segmentation")
    parser.add_argument("--centerline-layer", default="pipe_centerlines_3d")
    parser.add_argument("--mesh-layer", default="pipe_mesh_3d")
    parser.add_argument("--epsg", type=int, default=None, help="Optional EPSG CRS code")
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    curve_ids = parse_curve_id_tokens(args.ids)
    summary = export_kurves_to_gpkg(
        args.sosi_file,
        args.output_gpkg,
        curve_ids,
        mesh_sides=args.mesh_sides,
        centerline_layer=args.centerline_layer,
        mesh_layer=args.mesh_layer,
        epsg=args.epsg,
    )

    print("SOSI to GeoPackage export summary")
    print(f"- ENHET: {summary['enhet']}")
    print(f"- Requested IDs: {summary['requested_ids']}")
    print(f"- Found IDs: {summary['found_ids']}")
    print(f"- Missing IDs: {summary['missing_ids']}")
    print(f"- Centerlines: {summary['centerline_count']}")
    print(f"- Meshes: {summary['mesh_count']}")
    if summary["skipped"]:
        print("- Skipped IDs:")
        for k, v in summary["skipped"].items():
            print(f"  - {k}: {v}")
    print(f"- Output GeoPackage: {summary['output_gpkg']}")
    print(f"- Centerline layer: {summary['centerline_layer']}")
    print(f"- Mesh layer: {summary['mesh_layer']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
