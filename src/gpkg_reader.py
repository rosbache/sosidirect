"""
GeoPackage Reader and Geometry Helpers

Provides functions for reading GeoPackage files and extracting geometry
information such as placement points and text label values.

Functions:
    list_gpkg_layers: List all layers in a GeoPackage
    read_gpkg_layer: Read a layer into a GeoDataFrame
    filter_by_geometry_type: Filter features by geometry type
    get_placement_point: Extract placement coordinates from geometry
    build_label_text: Combine column values into a label string
    find_column: Fuzzy column name matching
    resolve_text_columns: Resolve requested column names

Author: Eirik Rosbach
Date: 2026
"""

import os
import math
import logging
from typing import Dict, List, Tuple, Optional

import geopandas as gpd

logger = logging.getLogger(__name__)

__all__ = [
    "list_gpkg_layers",
    "read_gpkg_layer",
    "filter_by_geometry_type",
    "get_placement_point",
    "get_line_placement_points",
    "build_label_text",
    "find_column",
    "resolve_text_columns",
    "repair_and_validate_geometries",
]


# ============================================================================
# GEOPACKAGE READING
# ============================================================================

def list_gpkg_layers(gpkg_path: str) -> List[Tuple[str, str]]:
    """
    List all layers in a GeoPackage file.

    Args:
        gpkg_path: Path to the .gpkg file

    Returns:
        List of (layer_name, geometry_type) tuples
    """
    try:
        import pyogrio
        layers = pyogrio.list_layers(gpkg_path)
        return [(name, geom_type) for name, geom_type in layers]
    except ImportError:
        # Fallback: read each layer with geopandas
        import sqlite3
        conn = sqlite3.connect(gpkg_path)
        cursor = conn.execute(
            "SELECT table_name, geometry_type_name FROM gpkg_geometry_columns"
        )
        layers = [(row[0], row[1]) for row in cursor.fetchall()]
        conn.close()
        return layers


def read_gpkg_layer(gpkg_path: str, layer_name: Optional[str] = None,
                    max_features: Optional[int] = None) -> gpd.GeoDataFrame:
    """
    Read a layer from a GeoPackage file.

    Args:
        gpkg_path: Path to the .gpkg file
        layer_name: Layer to read. If None, reads the first layer.
        max_features: Maximum number of features to read (None = all)

    Returns:
        GeoDataFrame with features

    Raises:
        FileNotFoundError: If gpkg_path does not exist
        ValueError: If layer_name is not found
    """
    if not os.path.exists(gpkg_path):
        raise FileNotFoundError(f"GeoPackage not found: {gpkg_path}")

    if layer_name is None:
        layers = list_gpkg_layers(gpkg_path)
        if not layers:
            raise ValueError(f"No layers found in {gpkg_path}")
        layer_name = layers[0][0]
        logger.info(f"No layer specified, using first layer: '{layer_name}'")

    kwargs = {"layer": layer_name}
    if max_features is not None:
        kwargs["rows"] = max_features

    try:
        gdf = gpd.read_file(gpkg_path, **kwargs)
    except UnicodeDecodeError:
        # Some GeoPackage files contain non-UTF-8 encoded strings
        # (e.g. Norwegian Å/Ø/Æ in ISO-8859-1). Retry with Latin-1.
        logger.warning(
            f"UTF-8 decoding failed for '{layer_name}' in {gpkg_path}. "
            f"Retrying with ISO-8859-1 (Latin-1) encoding."
        )
        gdf = gpd.read_file(gpkg_path, encoding="ISO-8859-1", **kwargs)
    logger.info(f"Read {len(gdf)} features from '{layer_name}' "
                f"(CRS: {gdf.crs}, geom types: {gdf.geometry.geom_type.unique().tolist()})")
    return gdf


def filter_by_geometry_type(gdf: gpd.GeoDataFrame,
                            geom_type: str) -> gpd.GeoDataFrame:
    """
    Filter GeoDataFrame to only include features matching a geometry type.

    Handles Multi- variants automatically (e.g. "Polygon" matches both
    "Polygon" and "MultiPolygon").

    Args:
        gdf: Input GeoDataFrame
        geom_type: Geometry type to keep ("Polygon", "LineString", "Point")

    Returns:
        Filtered GeoDataFrame
    """
    multi_type = f"Multi{geom_type}"
    mask = gdf.geometry.geom_type.isin([geom_type, multi_type])
    filtered = gdf[mask].copy()
    logger.info(f"Filtered to {len(filtered)} {geom_type} features "
                f"(from {len(gdf)} total)")
    return filtered


# ============================================================================
# GEOMETRY HELPERS
# ============================================================================

def get_placement_point(geometry, dem_sampler=None) -> Tuple[float, float, float]:
    """
    Extract placement coordinates from a Shapely geometry.

    - Polygon/MultiPolygon -> centroid
    - LineString/MultiLineString -> midpoint (interpolate at 50%)
    - Point/MultiPoint -> first point coordinates

    Z is preserved if the geometry has it, otherwise defaults to 0.0.

    For polygon/multipolygon centroids, Shapely always returns a 2D point
    (Z is lost). In that case Z is recovered by:
      1. Sampling the DEM at the centroid (x, y), if *dem_sampler* is provided.
      2. Averaging Z values from the polygon's exterior ring vertices, if the
         geometry carries Z data.
      3. Falling back to 0.0.

    Args:
        geometry: Shapely geometry object
        dem_sampler: Optional DEMSampler for elevation lookup at polygon
                     centroids (None = disabled)

    Returns:
        (x, y, z) tuple in the geometry's CRS
    """
    if geometry is None or geometry.is_empty:
        logger.warning(
            "Empty or missing geometry; defaulting placement to (0, 0, 0)"
        )
        return (0.0, 0.0, 0.0)

    geom_type = geometry.geom_type

    if geom_type in ("Polygon", "MultiPolygon"):
        centroid = geometry.centroid
        # Ensure centroid is inside polygon, else use representative_point
        if not geometry.contains(centroid):
            centroid = geometry.representative_point()
        x, y = centroid.x, centroid.y

        # Shapely centroid is always 2D — recover Z from DEM or vertices
        if dem_sampler is not None:
            z = dem_sampler.sample(x, y)
        elif geometry.has_z:
            # Average Z from exterior ring vertices
            if geom_type == "MultiPolygon":
                all_z = []
                for poly in geometry.geoms:
                    all_z.extend(
                        c[2] for c in poly.exterior.coords if len(c) > 2
                    )
            else:
                all_z = [
                    c[2] for c in geometry.exterior.coords if len(c) > 2
                ]
            z = sum(all_z) / len(all_z) if all_z else 0.0
        else:
            z = 0.0
        return (x, y, z)

    elif geom_type in ("LineString", "MultiLineString"):
        if geom_type == "MultiLineString":
            from shapely.ops import linemerge
            merged = linemerge(geometry)
            # linemerge returns MultiLineString when lines are disconnected;
            # interpolate on that can return an empty Point
            if merged.is_empty:
                pt = geometry.representative_point()
            elif merged.geom_type == "LineString":
                pt = merged.interpolate(0.5, normalized=True)
            else:
                # Still a MultiLineString — pick the longest sub-line
                longest = max(merged.geoms, key=lambda g: g.length)
                pt = longest.interpolate(0.5, normalized=True)
        else:
            pt = geometry.interpolate(0.5, normalized=True)
    elif geom_type in ("Point", "MultiPoint"):
        if geom_type == "MultiPoint":
            if not geometry.geoms:
                logger.warning(
                    "Empty MultiPoint geometry; defaulting placement to (0, 0, 0)"
                )
                return (0.0, 0.0, 0.0)
            pt = geometry.geoms[0]  # Use first point
        else:
            pt = geometry
    else:
        # Fallback: representative point (guaranteed inside the geometry)
        pt = geometry.representative_point()

    # Guard against empty Point (e.g. empty LineString or empty Point geometry)
    if pt.is_empty:
        logger.warning(
            "Empty placement point for %s geometry; defaulting to (0, 0, 0)",
            geom_type,
        )
        return (0.0, 0.0, 0.0)

    x, y = pt.x, pt.y
    z = pt.z if pt.has_z else 0.0
    return (x, y, z)


def get_line_placement_points(geometry, count: int = 1,
                              dem_sampler=None) -> List[Tuple[float, float, float]]:
    """
    Return *count* evenly-spaced placement points along a line geometry.

    Points are placed at normalised positions ``k / (count + 1)`` for
    k = 1 … count, so they never coincide with the start or end vertex.

    For non-line geometries or when *count* ≤ 1, a single midpoint is
    returned (identical to ``get_placement_point()``).

    Args:
        geometry: Shapely LineString or MultiLineString.
        count: Number of placement points (≥ 1).
        dem_sampler: Optional DEMSampler for elevation lookup (unused for
                     lines with native Z but kept for API consistency).

    Returns:
        List of ``(x, y, z)`` tuples.
    """
    geom_type = geometry.geom_type
    if count < 1:
        count = 1

    if geom_type not in ("LineString", "MultiLineString") or count <= 1:
        return [get_placement_point(geometry, dem_sampler=dem_sampler)]

    # Merge MultiLineString into a single line for interpolation
    line = geometry
    if geom_type == "MultiLineString":
        from shapely.ops import linemerge
        line = linemerge(geometry)

    points = []
    for k in range(1, count + 1):
        frac = k / (count + 1)
        pt = line.interpolate(frac, normalized=True)
        x, y = pt.x, pt.y
        z = pt.z if pt.has_z else 0.0
        points.append((x, y, z))
    return points


# ============================================================================
# LABEL TEXT BUILDING
# ============================================================================

def build_label_text(row, text_columns: List[str],
                     separator: str = "/",
                     prefix: str = "",
                     suffix: str = "") -> str:
    """
    Combine values from specified columns into a single label string.

    Numeric values are converted to int to drop .0 from float columns.
    Null/NaN values are replaced with "?".

    Args:
        row: Pandas Series (a row from the GeoDataFrame)
        text_columns: List of column names to combine
        separator: Separator between column values
        prefix: Text to prepend before the combined values
        suffix: Text to append after the combined values

    Returns:
        Combined label string (e.g. "11/5")
    """
    parts = []
    for col in text_columns:
        val = row.get(col)
        if val is None or (isinstance(val, float) and math.isnan(val)):
            parts.append("?")
        elif isinstance(val, float) and val == int(val):
            parts.append(str(int(val)))
        else:
            parts.append(str(val))
    return prefix + separator.join(parts) + suffix


def find_column(gdf: gpd.GeoDataFrame, name: str) -> Optional[str]:
    """
    Find a column by name, handling encoding issues with Norwegian characters.

    Tries exact match first, then partial match on the ASCII portion.

    Args:
        gdf: GeoDataFrame to search
        name: Column name to find (e.g. "gårdsnummer")

    Returns:
        Actual column name in the GeoDataFrame, or None if not found
    """
    # Exact match
    if name in gdf.columns:
        return name

    # Partial match (strip non-ASCII and match)
    ascii_name = ''.join(c for c in name if ord(c) < 128)
    for col in gdf.columns:
        ascii_col = ''.join(c for c in col if ord(c) < 128)
        if ascii_col == ascii_name:
            return col

    # Substring match
    for col in gdf.columns:
        if name in col or col in name:
            return col

    return None


def resolve_text_columns(gdf: gpd.GeoDataFrame,
                         requested_columns: List[str]) -> List[str]:
    """
    Resolve requested column names to actual column names in the GeoDataFrame.

    Handles encoding mismatches for Norwegian characters (å, ø, æ).

    Args:
        gdf: GeoDataFrame with the data
        requested_columns: Column names the user wants to use

    Returns:
        List of resolved column names that exist in the GeoDataFrame

    Raises:
        ValueError: If any requested column cannot be found
    """
    resolved = []
    for req in requested_columns:
        actual = find_column(gdf, req)
        if actual is None:
            available = [c for c in gdf.columns if c != 'geometry']
            raise ValueError(
                f"Column '{req}' not found in GeoDataFrame. "
                f"Available columns: {available}"
            )
        if actual != req:
            logger.info(f"Resolved column '{req}' -> '{actual}'")
        resolved.append(actual)
    return resolved


# ============================================================================
# GEOMETRY VALIDATION & REPAIR
# ============================================================================

def repair_and_validate_geometries(gdf, layer_name: str, rejected_gpkg_path: str):
    """
    Vectorised geometry validation and repair.

    1. Uses shapely.is_valid() on the whole geometry array (numpy ufunc – fast).
    2. Attempts shapely.make_valid() on any invalid geometries (also vectorised).
    3. Re-checks; geometries that are still invalid or became empty after repair
       are collected as rejected and written to *rejected_gpkg_path* so the user
       can inspect them outside the tool.
    4. Returns the GeoDataFrame with only valid, non-empty geometries.

    Args:
        gdf: Input GeoDataFrame.
        layer_name: Source layer name (used as the rejected layer name).
        rejected_gpkg_path: Path to the output GeoPackage for rejected features.

    Returns:
        GeoDataFrame with invalid/unfixable geometries removed.
    """
    import shapely
    import numpy as np

    geom_arr = gdf.geometry.values  # numpy array of shapely geometries

    # --- Step 1: vectorised validity check (fast, no Python loop) ---
    valid_mask = shapely.is_valid(geom_arr)
    n_invalid = int((~valid_mask).sum())
    if n_invalid == 0:
        return gdf  # all valid – nothing to do

    print(f"  Geometry repair: {n_invalid} invalid geometry(ies) found in '{layer_name}'. Attempting make_valid …")
    logger.info(f"Geometry repair: {n_invalid} invalid geometries in layer '{layer_name}'")

    # --- Step 2: vectorised repair ---
    invalid_idx = np.where(~valid_mask)[0]
    repaired = shapely.make_valid(geom_arr[invalid_idx])

    # Write repaired geometries back into a working copy of the array
    geom_arr = geom_arr.copy()
    geom_arr[invalid_idx] = repaired

    # --- Step 3: re-check (some make_valid results can be empty or degenerate) ---
    still_invalid = ~shapely.is_valid(geom_arr)
    now_empty = shapely.is_empty(geom_arr)
    reject_mask = still_invalid | now_empty

    n_reject = int(reject_mask.sum())
    n_fixed = n_invalid - n_reject
    if n_fixed:
        print(f"  Geometry repair: {n_fixed} geometry(ies) repaired successfully.")
    if n_reject:
        print(f"  Geometry repair: {n_reject} geometry(ies) could not be repaired – written to '{rejected_gpkg_path}' (layer: '{layer_name}').")
        logger.warning(f"Geometry repair: {n_reject} unrepairable geometries in '{layer_name}' written to '{rejected_gpkg_path}'")
        rejected_gdf = gdf.iloc[np.where(reject_mask)[0]].copy()
        try:
            rejected_gdf.to_file(
                rejected_gpkg_path,
                layer=layer_name,
                driver="GPKG",
                mode="a" if os.path.exists(rejected_gpkg_path) else "w",
            )
        except Exception as exc:
            logger.error(f"Failed to write rejected geometries: {exc}")

    # Apply repaired geometries and drop unrepairable rows
    gdf = gdf.copy()
    gdf["geometry"] = geom_arr
    gdf = gdf[~reject_mask].reset_index(drop=True)
    return gdf
