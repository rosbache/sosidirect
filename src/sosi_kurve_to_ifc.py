"""Export selected SOSI KURVE objects as IfcPipeSegment elements."""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass
import logging
import math
import os
import re
import sys
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Allow direct execution: `python sosidirect2ifc/sosi_kurve_to_ifc.py ...`
if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import ifcopenshell
from shapely.geometry import LineString
from tqdm import tqdm

from config_utils import load_character_data
from ifc_geometry_utils import convert_rgb_255_to_01, generate_ifc_guid
from ifc_project_builder import create_facility, create_ifc_project
from label_builder import create_horizontal_placement
from line_mesh import LineMeshConverter
from solid_text_plate import SolidTextPlate
from sosidirect.sosi_kurve_parser import parse_curve_id_tokens
from sosidirect.sosi_parser import SosiObject, parse_sosi_file

_MANHOLE_OBJTYPES = {"Kum", "Sluk"}
# KURVE objtypes that get full pipe geometry (swept disk, F_Z/T_Z interpolation).
# All other KURVE objtypes (HjelpelinjeVA, Signalkabeltrase, …) get a basic polyline annotation.
_PIPE_OBJTYPES = {"Vannledning", "Spillvannsledning", "Overvannsledning", "AnnenLedningVA"}
_DEFAULT_KUMBREDDE_MM = 1000.0
_DEFAULT_MANHOLE_HEIGHT = 2.0  # metres — last-resort fallback when no depth data is available
_VA_POINT_SPHERE_RADIUS_M = 0.5  # radius for non-manhole VA point sphere geometry

# ---------------------------------------------------------------------------
# Label configuration defaults
# ---------------------------------------------------------------------------

_LABEL_DEFAULTS = {
    "label_properties": ["SID"],          # SOSI properties to include in label text
    "label_separator": " | ",             # separator between multiple property values
    "label_height_offset": 1.5,           # metres above midpoint Z
    "label_text_height": 0.5,             # character height (metres)
    "label_plate_color": (128, 128, 128), # RGB 0-255 grey background
    "label_text_color": (252, 61, 181),   # RGB 0-255 pink text
    "label_plate_thickness": 0.05,
    "label_text_extrusion": 0.02,
    "label_padding": 0.08,
    "label_width_factor": 0.6,
    "label_text_direction": (1.0, 0.0, 0.0),
    "label_character_data_path": None,    # path to character_paths.json or None
}


# ---------------------------------------------------------------------------
# Label creation helpers
# ---------------------------------------------------------------------------

def _label_text_for_object(obj: SosiObject, properties: List[str], separator: str) -> Optional[str]:
    """Build a label string from the specified SOSI *properties* of *obj*.

    For each requested property, the value is fetched with ``get_property``.
    Properties that are absent or empty are skipped.  Returns ``None`` when
    no property yields a value.
    """
    parts = []
    for prop in properties:
        val = obj.get_property(prop)
        if val is not None and val.strip():
            parts.append(val.strip())
    return separator.join(parts) if parts else None


def _kurve_midpoint(
    obj: SosiObject, enhet: float, origo_n: float, origo_e: float
) -> Optional[Tuple[float, float, float]]:
    """Return the geometric midpoint (IFC X=E, Y=N) of a KURVE polyline."""
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)  # (N, E, H)
    if not coords:
        return None
    if len(coords) == 1:
        n, e, h = coords[0]
        return (e, n, h)
    # Find the point at 50 % cumulative length
    chain = [0.0]
    for i in range(1, len(coords)):
        n0, e0, _ = coords[i - 1]
        n1, e1, _ = coords[i]
        chain.append(chain[-1] + math.hypot(n1 - n0, e1 - e0))
    half = chain[-1] / 2.0
    for i in range(1, len(chain)):
        if chain[i] >= half:
            n0, e0, h0 = coords[i - 1]
            n1, e1, h1 = coords[i]
            span = chain[i] - chain[i - 1]
            t = 0.0 if span == 0.0 else (half - chain[i - 1]) / span
            return (e0 + (e1 - e0) * t, n0 + (n1 - n0) * t, h0 + (h1 - h0) * t)
    n, e, h = coords[-1]
    return (e, n, h)


def _create_sosi_label(
    model,
    owner_history,
    context_3d,
    text: str,
    x: float,
    y: float,
    z: float,
    label_cfg: Dict,
    char_data: Dict,
    label_index: int,
):
    """Create a single SolidTextPlate label element at (*x*, *y*, *z*).

    Args:
        model: IFC model
        owner_history: IfcOwnerHistory
        context_3d: 3D representation context
        text: Text string (will be uppercased)
        x, y, z: World position (metres, IFC axes)
        label_cfg: Dict with label_* keys (merged defaults + user overrides)
        char_data: Character path dict (may be empty)
        label_index: Sequence number used for element name
    Returns:
        IfcAnnotation entity
    """
    display_text = text.upper()
    placement = create_horizontal_placement(
        model, x, y, z, label_cfg["label_text_direction"]
    )
    plate = SolidTextPlate(
        model,
        text=display_text,
        text_height=label_cfg["label_text_height"],
        plate_color=convert_rgb_255_to_01(label_cfg["label_plate_color"], name="label_plate_color"),
        text_color=convert_rgb_255_to_01(label_cfg["label_text_color"], name="label_text_color"),
        plate_thickness=label_cfg["label_plate_thickness"],
        text_extrusion=label_cfg["label_text_extrusion"],
        padding=label_cfg["label_padding"],
        width_factor=label_cfg["label_width_factor"],
        char_paths=char_data if char_data else None,
    )
    element = plate.create_ifc_element(
        name=f"Label_{label_index}_{display_text}",
        description=f"SOSI label '{text}'",
        placement=placement,
        owner_history=owner_history,
        context_3d=context_3d,
        entity_type="IfcAnnotation",
        object_type="TextLabel",
    )
    return element


def export_kurves_to_ifc(
    sosi_path: str,
    output_ifc_path: str,
    curve_ids: Optional[Iterable[int]] = None,
    label_config: Optional[Dict] = None,
) -> Dict[str, object]:
    """Export KURVE and manhole PUNKT objects from a SOSI file to IFC.

    If *curve_ids* is None or empty, all KURVEs in the file are exported.
    Manhole/drain objects (OBJTYPE Kum or Sluk) are always exported.

    Args:
        sosi_path: Path to input SOSI file.
        output_ifc_path: Path for the output IFC file.
        curve_ids: Optional iterable of KURVE object IDs to filter.
        label_config: Optional dict of label overrides (see ``_LABEL_DEFAULTS``).
            Set ``"enabled": True`` to activate label generation.
            Set ``"label_properties"`` to a list of SOSI property names whose
            values will be concatenated as the label text, e.g. ``["SID"]``.
    """
    ids: Optional[List[int]] = list(curve_ids) if curve_ids is not None else None
    id_set: Optional[set] = set(ids) if ids else None

    # --- Merge label configuration with defaults ---
    label_cfg: Dict = {**_LABEL_DEFAULTS, **(label_config or {})}
    labels_enabled: bool = bool(label_cfg.get("enabled", False))
    char_data: Dict = {}
    if labels_enabled:
        char_data_path = label_cfg.get("label_character_data_path")
        if char_data_path:
            char_data = load_character_data(char_data_path)

    tqdm.write(f"Reading SOSI file: {sosi_path}")
    sosi_file = parse_sosi_file(sosi_path)
    enhet = sosi_file.header.enhet
    origo_n = sosi_file.header.origo_n
    origo_e = sosi_file.header.origo_e

    # Partition objects into KURVEs and manholes/drains
    all_kurver: Dict[int, SosiObject] = {
        oid: obj
        for oid, obj in sosi_file.objects.items()
        if obj.object_type == "KURVE"
    }
    all_manholes: Dict[int, SosiObject] = {
        oid: obj
        for oid, obj in sosi_file.objects.items()
        if obj.object_type == "PUNKT" and obj.objtype in _MANHOLE_OBJTYPES
    }
    all_va_points: Dict[int, SosiObject] = {
        oid: obj
        for oid, obj in sosi_file.objects.items()
        if obj.object_type == "PUNKT" and obj.objtype not in _MANHOLE_OBJTYPES
    }

    # Apply ID filter to KURVEs
    if id_set is not None:
        kurver = {oid: obj for oid, obj in all_kurver.items() if oid in id_set}
        missing_ids = sorted(id_set - set(kurver))
    else:
        kurver = all_kurver
        missing_ids = []

    tqdm.write(
        f"  Found {len(all_kurver)} KURVE(s), {len(all_manholes)} manhole(s), "
        f"{len(all_va_points)} VA point(s)"
    )

    if not kurver and not all_manholes:
        raise ValueError("No KURVE or manhole objects found in the SOSI file")

    model, owner_history, context_3d, site, _project = create_ifc_project(
        project_name="SOSI KURVE Pipe Export",
        description="IfcPipeSegment export from SOSI KURVE objects",
    )

    facility = create_facility(
        model,
        owner_history,
        name="SOSI Pipe Network",
        description="Pipes generated from SOSI KURVE objects",
        object_type="PipeNetwork",
    )

    model.create_entity(
        "IfcRelAggregates",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        RelatingObject=site,
        RelatedObjects=[facility],
    )

    converter = LineMeshConverter(
        model=model,
        context_3d=context_3d,
        owner_history=owner_history,
        mode="swept_disk",
        radius=0.1,
        entity_type="IfcPipeSegment",
        object_type="Pipe",
    )

    # --- Pipes (KURVE objects) ---
    created = []
    annotations_created = []
    skipped = {}
    labels_created = []
    label_index = 1

    for kurve_id in tqdm(sorted(kurver), desc="Processing lines (KURVE)", unit="line"):
        obj = kurver[kurve_id]
        try:
            objtype = obj.top_level.get("OBJTYPE") or ""
            raw_sosi_coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
            if len(raw_sosi_coords) < 2:
                raise ValueError(f"KURVE {kurve_id} has fewer than 2 coordinates")

            if objtype in _PIPE_OBJTYPES:
                # --- Full pipe geometry: swept disk + F_Z/T_Z interpolation ---
                coords = _interpolated_coords(obj, enhet, origo_n, origo_e)
                # SOSI axis order: (N, E, H). Swap to IFC (X=E, Y=N).
                coords = [(e, n, z) for n, e, z in coords]
                diameter_mm = _dimension_mm(obj)
                if diameter_mm <= 0:
                    raise ValueError(f"KURVE {kurve_id} has non-positive DIMENSJON")

                line = LineString(coords)
                radius = diameter_mm / 2000.0
                name = f"KURVE {kurve_id}"

                with converter.override(radius=radius, object_type=objtype):
                    result = converter.linestring_to_element(
                        line,
                        name=name,
                        description=f"SOSI {name}",
                        color_override=_pipe_color(objtype),
                    )
                if result is None:
                    raise ValueError(f"KURVE {kurve_id} could not be represented")

                element, _cx, _cy, _cz = result
                _attach_kurve_pset(model, owner_history, element, obj, enhet, diameter_mm)

                # --- Pset_DataQuality for pipe segments ---
                fz_raw = obj.get_property("F_Z")
                tz_raw = obj.get_property("T_Z")
                has_mid_z = any(
                    h != 0.0 for _, _, h in raw_sosi_coords[1:-1]
                ) if len(raw_sosi_coords) > 2 else False
                all_mid_zero = len(raw_sosi_coords) > 2 and not has_mid_z
                pipe_geom_dim = "2D" if all_mid_zero else "3D"
                _attach_data_quality_pset(
                    model, owner_history, element,
                    {
                        "OriginalGeometryDimension": pipe_geom_dim,
                        "HeightSource": "F_Z_T_Z",
                        "OriginalFromZ": fz_raw if fz_raw is not None else "",
                        "OriginalToZ": tz_raw if tz_raw is not None else "",
                        "HeightValid": "True",
                    },
                )
                created.append(element)

                ann = _create_pipe_annotation(
                    model, owner_history, context_3d, kurve_id, coords,
                    obj, enhet, diameter_mm,
                )
                annotations_created.append(ann)

            else:
                # --- Basic line geometry: raw polyline annotation ---
                coords_ifc = [(e, n, z) for n, e, z in raw_sosi_coords]
                ann = _create_basic_line_annotation(
                    model, owner_history, context_3d, kurve_id, coords_ifc, obj, objtype,
                )
                _attach_kurve_pset(model, owner_history, ann, obj, enhet)
                has_mid_z = any(
                    h != 0.0 for _, _, h in raw_sosi_coords[1:-1]
                ) if len(raw_sosi_coords) > 2 else False
                all_mid_zero = len(raw_sosi_coords) > 2 and not has_mid_z
                _attach_data_quality_pset(
                    model, owner_history, ann,
                    {
                        "OriginalGeometryDimension": "2D" if all_mid_zero else "3D",
                        "HeightSource": "RawCoordinates",
                        "HeightValid": "True",
                    },
                )
                annotations_created.append(ann)

            # Optional: create text label at midpoint of this KURVE
            if labels_enabled:
                label_text = _label_text_for_object(
                    obj,
                    label_cfg["label_properties"],
                    label_cfg["label_separator"],
                )
                if label_text:
                    mid = _kurve_midpoint(obj, enhet, origo_n, origo_e)
                    if mid is not None:
                        lx, ly, lz = mid
                        lz += label_cfg["label_height_offset"]
                        lbl = _create_sosi_label(
                            model, owner_history, context_3d,
                            label_text, lx, ly, lz,
                            label_cfg, char_data, label_index,
                        )
                        labels_created.append(lbl)
                        label_index += 1

        except Exception as exc:  # pragma: no cover - defensive boundary
            skipped[kurve_id] = str(exc)

    if created:
        model.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=generate_ifc_guid(),
            OwnerHistory=owner_history,
            RelatedElements=created,
            RelatingStructure=facility,
        )

    # --- Manholes / drains (PUNKT objects with OBJTYPE Kum or Sluk) ---
    manholes_created = []
    manholes_skipped = {}

    # Build FNODE/TNODE → invert-Z index from all KURVE pipes so that
    # manholes with invalid HBUNN can fall back to connected pipe data.
    node_invert_index = _build_node_invert_index(all_kurver)

    # Compute average depth across manholes whose TOPPLOKKH and HBUNN are both valid.
    # Used as Tier-2 fallback when a manhole has no pipe connections in this file.
    _valid_depths: List[float] = []
    for _o in all_manholes.values():
        _t = _manhole_topplokkh(_o, enhet)
        _b_raw = _o.get_property("HBUNN")
        if _b_raw is None or _is_invalid_z(_t):
            continue
        try:
            _b = float(_b_raw.replace(",", "."))
        except ValueError:
            continue
        if _b > -9999.0 and _b < _t:
            _valid_depths.append(_t - _b)
    avg_manhole_height: Optional[float] = (
        sum(_valid_depths) / len(_valid_depths) if _valid_depths else None
    )
    if avg_manhole_height is not None:
        logger.debug(
            "Average manhole depth: %.3f m (from %d valid manholes)",
            avg_manhole_height, len(_valid_depths),
        )

    for punkt_id, punkt_obj in tqdm(sorted(all_manholes.items()), desc="Processing manholes", unit="point"):
        try:
            height_result = _resolve_manhole_height(
                punkt_obj, enhet, node_invert_index, avg_manhole_height
            )
            manhole_el = _create_manhole_element(
                model, owner_history, context_3d, punkt_obj, enhet,
                top_z=height_result.top_z,
                bottom_z=height_result.bottom_z,
            )
            _attach_punkt_pset(model, owner_history, manhole_el, punkt_obj)
            _attach_data_quality_pset(
                model, owner_history, manhole_el,
                {
                    "OriginalGeometryDimension": height_result.geometry_dim,
                    "HeightSource": height_result.source,
                    "OriginalTopZ": str(height_result.orig_top_z) if height_result.orig_top_z is not None else "",
                    "OriginalBottomZ": str(height_result.orig_bottom_z) if height_result.orig_bottom_z is not None else "",
                    "AdjustedTopZ": str(height_result.top_z),
                    "AdjustedBottomZ": str(height_result.bottom_z),
                    "HeightAdjustmentReason": height_result.reason,
                    "HeightValid": str(height_result.height_valid),
                },
            )
            manholes_created.append(manhole_el)

            n_raw, e_raw, _ = punkt_obj.raw_coordinates[0]
            ann_x = e_raw * enhet + origo_e
            ann_y = n_raw * enhet + origo_n
            ann_z = height_result.top_z
            ann = _create_manhole_annotation(
                model, owner_history, context_3d,
                punkt_obj.object_id, ann_x, ann_y, ann_z,
                punkt_obj,
            )
            annotations_created.append(ann)

            # Optional: create text label above this manhole
            if labels_enabled:
                label_text = _label_text_for_object(
                    punkt_obj,
                    label_cfg["label_properties"],
                    label_cfg["label_separator"],
                )
                if label_text and punkt_obj.raw_coordinates:
                    n_raw, e_raw, _ = punkt_obj.raw_coordinates[0]
                    lx = e_raw * enhet + origo_e
                    ly = n_raw * enhet + origo_n
                    lz = height_result.top_z + label_cfg["label_height_offset"]
                    lbl = _create_sosi_label(
                        model, owner_history, context_3d,
                        label_text, lx, ly, lz,
                        label_cfg, char_data, label_index,
                    )
                    labels_created.append(lbl)
                    label_index += 1

        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.warning("PUNKT %s skipped: %s", punkt_id, exc)
            manholes_skipped[punkt_id] = str(exc)

    if manholes_created:
        model.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=generate_ifc_guid(),
            OwnerHistory=owner_history,
            RelatedElements=manholes_created,
            RelatingStructure=facility,
        )

    # --- Other VA points (non-manhole PUNKT objects: Kran, Septiktank, Pumpestasjon, …) ---
    va_points_created = []
    va_points_skipped = {}

    for punkt_id, punkt_obj in tqdm(sorted(all_va_points.items()), desc="Processing VA points", unit="point"):
        try:
            va_el = _create_va_point_element(
                model, owner_history, context_3d, punkt_obj, enhet,
            )
            _attach_punkt_pset(model, owner_history, va_el, punkt_obj)
            top_z = _manhole_topplokkh(punkt_obj, enhet)
            has_elev = top_z is not None and not _is_invalid_z(top_z)
            _attach_data_quality_pset(
                model, owner_history, va_el,
                {
                    "OriginalGeometryDimension": "3D" if has_elev else "2D",
                    "HeightSource": "TOPPLOKKH" if has_elev else "RawCoordinates",
                    "HeightValid": str(has_elev),
                },
            )
            va_points_created.append(va_el)

            if punkt_obj.raw_coordinates:
                n_raw, e_raw, _ = punkt_obj.raw_coordinates[0]
                ann_x = e_raw * enhet + origo_e
                ann_y = n_raw * enhet + origo_n
                ann_z = top_z if has_elev else 0.0
                ann = _create_manhole_annotation(
                    model, owner_history, context_3d,
                    punkt_obj.object_id, ann_x, ann_y, ann_z,
                    punkt_obj,
                )
                annotations_created.append(ann)

        except Exception as exc:
            logger.warning("PUNKT %s (VA point) skipped: %s", punkt_id, exc)
            va_points_skipped[punkt_id] = str(exc)

    if va_points_created:
        model.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=generate_ifc_guid(),
            OwnerHistory=owner_history,
            RelatedElements=va_points_created,
            RelatingStructure=facility,
        )


        model.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=generate_ifc_guid(),
            OwnerHistory=owner_history,
            RelatedElements=labels_created,
            RelatingStructure=facility,
        )

    if annotations_created:
        model.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=generate_ifc_guid(),
            OwnerHistory=owner_history,
            RelatedElements=annotations_created,
            RelatingStructure=facility,
        )

    tqdm.write(f"Writing IFC file: {output_ifc_path}")
    model.write(output_ifc_path)

    return {
        "enhet": enhet,
        "requested_ids": sorted(ids) if ids is not None else None,
        "found_ids": sorted(kurver.keys()),
        "missing_ids": missing_ids,
        "created_count": len(created),
        "skipped": skipped,
        "manholes_created_count": len(manholes_created),
        "manholes_skipped": manholes_skipped,
        "va_points_created_count": len(va_points_created),
        "va_points_skipped": va_points_skipped,
        "labels_created_count": len(labels_created),
        "annotations_created_count": len(annotations_created),
        "output_ifc": output_ifc_path,
    }


# ---------------------------------------------------------------------------
# Coordinate / dimension helpers (operate on SosiObject)
# ---------------------------------------------------------------------------

def _interpolated_coords(
    obj: SosiObject,
    enhet: float,
    origo_n: float = 0.0,
    origo_e: float = 0.0,
) -> List[Tuple[float, float, float]]:
    """Return 3-D coords with Z linearly interpolated from F_Z to T_Z."""
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)  # (N, E, H)
    if len(coords) < 2:
        raise ValueError(
            f"KURVE {obj.object_id} has fewer than 2 coordinates"
        )

    f_z_raw = obj.get_property("F_Z")
    t_z_raw = obj.get_property("T_Z")
    if f_z_raw is None:
        raise ValueError(f"KURVE {obj.object_id} missing required property 'F_Z'")
    if t_z_raw is None:
        raise ValueError(f"KURVE {obj.object_id} missing required property 'T_Z'")

    f_z = float(f_z_raw.replace(",", "."))
    t_z = float(t_z_raw.replace(",", "."))

    # Cumulative 2D distance along the polyline
    chain = [0.0]
    for i in range(1, len(coords)):
        n0, e0, _ = coords[i - 1]
        n1, e1, _ = coords[i]
        chain.append(chain[-1] + math.hypot(n1 - n0, e1 - e0))

    if chain[-1] <= 0.0:
        return [(n, e, f_z) for n, e, _ in coords]

    # Anchors: endpoints use F_Z/T_Z; interior points with non-zero H kept as-is
    last = len(coords) - 1
    anchors = [(0, f_z)]
    for i, (_, _, h) in enumerate(coords[1:last], start=1):
        if h != 0.0:
            anchors.append((i, h))
    anchors.append((last, t_z))

    # Linear interpolation between each pair of anchors by distance
    out = [None] * len(coords)
    for k in range(len(anchors) - 1):
        ia, za = anchors[k]
        ib, zb = anchors[k + 1]
        da, db = chain[ia], chain[ib]
        span = db - da
        for j in range(ia, ib + 1):
            t = 0.0 if span == 0.0 else (chain[j] - da) / span
            n, e, _ = coords[j]
            out[j] = (n, e, za + (zb - za) * t)
    return out


# RGB colours (0-1 range) per pipe category
_PIPE_COLORS: Dict[str, Tuple[float, float, float]] = {
    "Vannledning":       (0.0,  0.45, 1.0),   # blue
    "Overvannsledning":  (0.1,  0.1,  0.1),   # black
    "Spillvannsledning": (0.0,  0.6,  0.2),   # green
}
_PIPE_COLOR_DEFAULT: Tuple[float, float, float] = (0.5, 0.5, 0.5)  # grey


def _pipe_color(objtype: str) -> Tuple[float, float, float]:
    """Return RGB colour for a given SOSI OBJTYPE."""
    return _PIPE_COLORS.get(objtype, _PIPE_COLOR_DEFAULT)


def _create_pipe_annotation(
    model, owner_history, context_3d, kurve_id: int,
    coords: List[Tuple[float, float, float]],
    obj: SosiObject,
    enhet: float,
    diameter_mm: float,
) -> object:
    """Create an IfcAnnotation polyline for a pipe KURVE."""
    ifc_pts = [
        model.create_entity("IfcCartesianPoint", Coordinates=(x, y, z))
        for x, y, z in coords
    ]
    polyline = model.create_entity("IfcPolyline", Points=ifc_pts)
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=context_3d,
        RepresentationIdentifier="Annotation",
        RepresentationType="Curve3D",
        Items=[polyline],
    )
    product_shape = model.create_entity(
        "IfcProductDefinitionShape", Representations=[shape_rep]
    )
    origin = model.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0))
    placement = model.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.create_entity("IfcAxis2Placement3D", Location=origin),
    )
    ann = model.create_entity(
        "IfcAnnotation",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name=f"KURVE {kurve_id}",
        Description=f"SOSI pipe annotation {kurve_id}",
        ObjectType="SURVEYSTRINGLINE_PIPE",
        ObjectPlacement=placement,
        Representation=product_shape,
        PredefinedType="USERDEFINED",
    )
    _attach_kurve_pset(model, owner_history, ann, obj, enhet, diameter_mm)
    return ann


def _create_manhole_annotation(
    model, owner_history, context_3d, punkt_id: int,
    ifc_x: float, ifc_y: float, z: float,
    obj: SosiObject,
) -> object:
    """Create an IfcAnnotation point for a manhole/drain PUNKT."""
    pt = model.create_entity("IfcCartesianPoint", Coordinates=(ifc_x, ifc_y, z))
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=context_3d,
        RepresentationIdentifier="Annotation",
        RepresentationType="Point",
        Items=[pt],
    )
    product_shape = model.create_entity(
        "IfcProductDefinitionShape", Representations=[shape_rep]
    )
    origin = model.create_entity("IfcCartesianPoint", Coordinates=(ifc_x, ifc_y, z))
    placement = model.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.create_entity("IfcAxis2Placement3D", Location=origin),
    )
    ann = model.create_entity(
        "IfcAnnotation",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name=f"PUNKT {punkt_id}",
        Description=f"SOSI manhole annotation {punkt_id}",
        ObjectType="SURVEYPOINT_MANHOLE",
        ObjectPlacement=placement,
        Representation=product_shape,
        PredefinedType="USERDEFINED",
    )
    _attach_punkt_pset(model, owner_history, ann, obj)
    return ann


def _dimension_mm(obj: SosiObject) -> float:
    """Return DIMENSJON value in mm for a KURVE object."""
    dim = obj.get_property("DIMENSJON")
    if dim is None:
        raise ValueError(
            f"KURVE {obj.object_id} missing required property 'DIMENSJON'"
        )
    try:
        return float(dim.replace(",", "."))
    except ValueError as exc:
        raise ValueError(
            f"KURVE {obj.object_id} has non-numeric DIMENSJON: {dim!r}"
        ) from exc


def _create_basic_line_annotation(
    model, owner_history, context_3d,
    kurve_id: int,
    coords_ifc: List[Tuple[float, float, float]],
    obj: SosiObject,
    objtype: str,
) -> object:
    """Create an IfcAnnotation with raw polyline geometry for non-pipe KURVE objects.

    No F_Z/T_Z interpolation is performed; coordinates are used as-is from the
    SOSI file.  Used for Signalkabeltrase, HjelpelinjeVA, and any other KURVE
    objtypes that are not in ``_PIPE_OBJTYPES``.
    """
    ifc_pts = [
        model.create_entity("IfcCartesianPoint", Coordinates=(x, y, z))
        for x, y, z in coords_ifc
    ]
    polyline = model.create_entity("IfcPolyline", Points=ifc_pts)
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=context_3d,
        RepresentationIdentifier="Annotation",
        RepresentationType="Curve3D",
        Items=[polyline],
    )
    product_shape = model.create_entity(
        "IfcProductDefinitionShape", Representations=[shape_rep]
    )
    origin = model.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0))
    placement = model.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.create_entity("IfcAxis2Placement3D", Location=origin),
    )
    return model.create_entity(
        "IfcAnnotation",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name=f"KURVE {kurve_id}",
        Description=f"SOSI {objtype} {kurve_id}",
        ObjectType=objtype,
        ObjectPlacement=placement,
        Representation=product_shape,
        PredefinedType="USERDEFINED",
    )


def _create_va_point_element(
    model, owner_history, context_3d, obj: SosiObject, enhet: float,
):
    """Create an IfcBuildingElementProxy with sphere geometry for a non-manhole VA point.

    Used for PUNKT objtypes such as Kran, Septiktank, Pumpestasjon,
    TrasepunktLedn, AnnetPunktVA, Utslipp, etc.  The sphere is centered at
    (X, Y, Z) where Z is taken from TOPPLOKKH when available, otherwise from
    the raw SOSI coordinate height.
    """
    if not obj.raw_coordinates:
        raise ValueError(f"PUNKT {obj.object_id} has no coordinate")

    n_raw, e_raw, _ = obj.raw_coordinates[0]
    # SOSI axis order: N = northing, E = easting → swap to IFC X/Y
    ifc_x = e_raw * enhet
    ifc_y = n_raw * enhet

    top_z = _manhole_topplokkh(obj, enhet)
    ifc_z = top_z if (top_z is not None and not _is_invalid_z(top_z)) else 0.0

    origin = model.create_entity(
        "IfcCartesianPoint", Coordinates=(ifc_x, ifc_y, ifc_z)
    )
    axis_placement = model.create_entity("IfcAxis2Placement3D", Location=origin)
    obj_placement = model.create_entity(
        "IfcLocalPlacement", RelativePlacement=axis_placement
    )

    local_origin = model.create_entity(
        "IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)
    )
    sphere = model.create_entity(
        "IfcSphere",
        Position=model.create_entity("IfcAxis2Placement3D", Location=local_origin),
        Radius=_VA_POINT_SPHERE_RADIUS_M,
    )
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=context_3d,
        RepresentationIdentifier="Body",
        RepresentationType="CSG",
        Items=[sphere],
    )
    product_shape = model.create_entity(
        "IfcProductDefinitionShape", Representations=[shape_rep]
    )

    objtype = obj.objtype or ""
    return model.create_entity(
        "IfcBuildingElementProxy",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name=f"PUNKT {obj.object_id}",
        Description=f"SOSI {objtype} {obj.object_id}",
        ObjectType=objtype,
        ObjectPlacement=obj_placement,
        Representation=product_shape,
        PredefinedType="USERDEFINED",
    )


def _create_manhole_element(
    model, owner_history, context_3d, obj: SosiObject, enhet: float,
    top_z: float, bottom_z: float,
):
    """Create an IfcDistributionChamberElement (cylinder) for a PUNKT manhole/drain.

    *top_z* and *bottom_z* are the already-resolved elevations in metres.
    Height resolution and fallback logic live in :func:`_resolve_manhole_height`.
    """
    if not obj.raw_coordinates:
        raise ValueError(f"PUNKT {obj.object_id} has no coordinate")

    n_raw, e_raw, _ = obj.raw_coordinates[0]
    # SOSI axis order: N = northing, E = easting → swap to IFC X/Y
    ifc_x = e_raw * enhet
    ifc_y = n_raw * enhet

    height = top_z - bottom_z  # guaranteed > 0 by _resolve_manhole_height

    radius = _manhole_kumbredde_mm(obj) / 2000.0  # mm → m (diameter → radius)

    # Placement at XY plan position, Z at bottom of cylinder
    origin = model.create_entity(
        "IfcCartesianPoint", Coordinates=(ifc_x, ifc_y, bottom_z)
    )
    axis_placement = model.create_entity("IfcAxis2Placement3D", Location=origin)
    obj_placement = model.create_entity(
        "IfcLocalPlacement", RelativePlacement=axis_placement
    )

    # Cylinder geometry: base at local Z=0, extends upward by height
    local_origin = model.create_entity(
        "IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)
    )
    cyl_placement = model.create_entity("IfcAxis2Placement3D", Location=local_origin)
    cylinder = model.create_entity(
        "IfcRightCircularCylinder",
        Position=cyl_placement,
        Height=height,
        Radius=radius,
    )

    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=context_3d,
        RepresentationIdentifier="Body",
        RepresentationType="CSG",
        Items=[cylinder],
    )
    product_shape = model.create_entity(
        "IfcProductDefinitionShape",
        Representations=[shape_rep],
    )

    objtype = obj.objtype or ""
    predefined_type = "SUMP" if objtype == "Sluk" else "MANHOLE"
    name = f"PUNKT {obj.object_id}"

    element = model.create_entity(
        "IfcDistributionChamberElement",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name=name,
        Description=f"SOSI {objtype} {obj.object_id}",
        ObjectType=objtype,
        ObjectPlacement=obj_placement,
        Representation=product_shape,
        PredefinedType=predefined_type,
    )
    return element


def _is_invalid_z(v: Optional[float]) -> bool:
    """Return True if *v* is None, 0.0, or a SOSI sentinel value (≤ -9999.0)."""
    return v is None or v == 0.0 or v <= -9999.0


@dataclass
class ManholeHeightResult:
    """Resolved top/bottom elevation for a manhole, with provenance tracking."""

    top_z: float
    bottom_z: float
    source: str          # 'Original' | 'PipeEndpoint'
    reason: str          # Human-readable explanation
    height_valid: bool   # True when no fallback was applied
    orig_top_z: Optional[float]
    orig_bottom_z: Optional[float]
    geometry_dim: str    # '2D' | '3D'


def _manhole_topplokkh(obj: SosiObject, enhet: float) -> Optional[float]:
    raw = obj.get_property("TOPPLOKKH")
    if raw is not None:
        try:
            return float(raw.replace(",", "."))
        except ValueError:
            pass
    if obj.raw_coordinates:
        _, _, h = obj.raw_coordinates[0]
        return h * enhet
    return None


def _manhole_hbunn(obj: SosiObject) -> float:
    raw = obj.get_property("HBUNN")
    if raw is None:
        return 0.0
    try:
        v = float(raw.replace(",", "."))
        return v if v > 0.0 else 0.0
    except ValueError:
        return 0.0


def _manhole_kumbredde_mm(obj: SosiObject) -> float:
    raw = obj.get_property("KUMBREDDE")
    if raw is None:
        return _DEFAULT_KUMBREDDE_MM
    try:
        v = float(raw.replace(",", "."))
        return v if v > 0.0 else _DEFAULT_KUMBREDDE_MM
    except ValueError:
        return _DEFAULT_KUMBREDDE_MM


def _build_node_invert_index(
    all_kurver: Dict[int, SosiObject],
) -> Dict[int, List[float]]:
    """Build an index mapping manhole SID → list of pipe invert-Z values.

    For each KURVE with FNODE/TNODE and F_Z/T_Z properties, the invert
    elevation at the start node is added under key ``FNODE`` and the invert
    elevation at the end node is added under key ``TNODE``.  The SIDs in
    the index correspond to ``EGS_PUNKT.SID`` on manhole PUNKT objects.
    """
    index: Dict[int, List[float]] = {}
    for obj in all_kurver.values():
        fnode_raw = obj.get_property("FNODE")
        tnode_raw = obj.get_property("TNODE")
        fz_raw = obj.get_property("F_Z")
        tz_raw = obj.get_property("T_Z")
        try:
            if fnode_raw is not None and fz_raw is not None:
                sid = int(fnode_raw)
                fz = float(fz_raw.replace(",", "."))
                if not _is_invalid_z(fz):
                    index.setdefault(sid, []).append(fz)
            if tnode_raw is not None and tz_raw is not None:
                sid = int(tnode_raw)
                tz = float(tz_raw.replace(",", "."))
                if not _is_invalid_z(tz):
                    index.setdefault(sid, []).append(tz)
        except (ValueError, TypeError):
            pass
    return index


def _resolve_manhole_height(
    obj: SosiObject,
    enhet: float,
    node_invert_index: Dict[int, List[float]],
    avg_manhole_height: Optional[float] = None,
) -> ManholeHeightResult:
    """Resolve the effective top/bottom elevation for a manhole PUNKT.

    Resolution cascade (first success wins):
    1. Both TOPPLOKKH and HBUNN are valid and height > 0 → use as-is.
    2. HBUNN invalid → look up the manhole's SID in *node_invert_index*
       and use the minimum pipe invert-Z (from FNODE/TNODE) as HBUNN.
    3. No pipe data → subtract *avg_manhole_height* (mean depth of all
       valid manholes in the file) from TOPPLOKKH.
    4. No average available → subtract ``_DEFAULT_MANHOLE_HEIGHT`` (2 m).

    Returns a :class:`ManholeHeightResult` describing the resolved values
    and the provenance of any adjustments made.
    """
    raw_coord_z = None
    if obj.raw_coordinates:
        _, _, h = obj.raw_coordinates[0]
        z_raw = h * enhet
        raw_coord_z = None if _is_invalid_z(z_raw) else z_raw

    orig_top = _manhole_topplokkh(obj, enhet)
    orig_bottom_raw = obj.get_property("HBUNN")
    try:
        orig_bottom: Optional[float] = (
            float(orig_bottom_raw.replace(",", ".")) if orig_bottom_raw is not None else None
        )
    except ValueError:
        orig_bottom = None

    # Determine whether original data is fully usable
    top_ok = not _is_invalid_z(orig_top)
    # HBUNN is invalid when missing, a true sentinel (≤ -9999), or not below TOPPLOKKH.
    # 0.0 is explicitly allowed: it means "extrude to sea level".
    bottom_ok = (
        orig_bottom is not None
        and orig_bottom > -9999.0
        and (orig_top is None or orig_bottom < orig_top)
    )

    geom_dim = "3D" if raw_coord_z is not None else "2D"

    if top_ok and bottom_ok:
        return ManholeHeightResult(
            top_z=orig_top,           # type: ignore[arg-type]
            bottom_z=orig_bottom,     # type: ignore[arg-type]
            source="Original",
            reason="TOPPLOKKH and HBUNN both valid.",
            height_valid=True,
            orig_top_z=orig_top,
            orig_bottom_z=orig_bottom,
            geometry_dim=geom_dim,
        )

    # --- Fallback: look up connected pipe invert elevations via FNODE/TNODE ---
    manhole_sid_raw = obj.get_property("SID")
    if manhole_sid_raw is not None:
        try:
            manhole_sid = int(manhole_sid_raw)
        except ValueError:
            manhole_sid = None
    else:
        manhole_sid = None

    pipe_inverts: List[float] = []
    if manhole_sid is not None:
        pipe_inverts = node_invert_index.get(manhole_sid, [])

    # --- Tier 2: average height fallback (inner helper) ---
    def _try_avg_fallback(top: float) -> Optional[ManholeHeightResult]:
        if avg_manhole_height is None or avg_manhole_height <= 0:
            return None
        fb_bottom = top - avg_manhole_height
        rsn = (
            f"HBUNN={orig_bottom} is invalid and no pipe endpoint data found; "
            f"bottom estimated using average manhole depth across the file "
            f"({avg_manhole_height:.3f} m) → {fb_bottom:.3f} m."
        )
        logger.warning("PUNKT %s: %s", obj.object_id, rsn)
        return ManholeHeightResult(
            top_z=top,
            bottom_z=fb_bottom,
            source="AverageHeight",
            reason=rsn,
            height_valid=False,
            orig_top_z=orig_top,
            orig_bottom_z=orig_bottom,
            geometry_dim=geom_dim,
        )

    # --- Tier 3: constant default height fallback (inner helper) ---
    def _default_fallback(top: float) -> ManholeHeightResult:
        fb_bottom = top - _DEFAULT_MANHOLE_HEIGHT
        rsn = (
            f"HBUNN={orig_bottom} is invalid; no pipe endpoint or average height "
            f"data available. Using default height of {_DEFAULT_MANHOLE_HEIGHT} m."
        )
        logger.warning("PUNKT %s: %s", obj.object_id, rsn)
        return ManholeHeightResult(
            top_z=top,
            bottom_z=fb_bottom,
            source="DefaultHeight",
            reason=rsn,
            height_valid=False,
            orig_top_z=orig_top,
            orig_bottom_z=orig_bottom,
            geometry_dim=geom_dim,
        )

    if not top_ok:
        # Cannot create geometry without a valid top elevation — pipe data required
        if not pipe_inverts:
            raise ValueError(
                f"PUNKT {obj.object_id} (SID={manhole_sid}): missing/invalid "
                f"TOPPLOKKH={orig_top} and no connected pipe data to fall back on"
            )
        # Use the maximum pipe invert as a rough top estimate
        fallback_top = max(pipe_inverts)
        fallback_bottom = min(pipe_inverts)
        if fallback_top <= fallback_bottom:
            fallback_top = fallback_bottom + _DEFAULT_MANHOLE_HEIGHT
        reason = (
            f"TOPPLOKKH={orig_top} is invalid; "
            f"top estimated from max pipe invert ({fallback_top:.3f} m), "
            f"bottom from min pipe invert ({fallback_bottom:.3f} m) "
            f"via SID {manhole_sid} node index."
        )
        logger.warning("PUNKT %s: %s", obj.object_id, reason)
        return ManholeHeightResult(
            top_z=fallback_top,
            bottom_z=fallback_bottom,
            source="PipeEndpoint",
            reason=reason,
            height_valid=False,
            orig_top_z=orig_top,
            orig_bottom_z=orig_bottom,
            geometry_dim=geom_dim,
        )

    # top_ok is True, bottom is invalid — cascade through tiers
    if pipe_inverts:
        fallback_bottom = min(pipe_inverts)
        if fallback_bottom < orig_top:  # type: ignore[operator]
            reason = (
                f"HBUNN={orig_bottom} is invalid; "
                f"bottom estimated from minimum pipe invert elevation "
                f"({fallback_bottom:.3f} m) via SID {manhole_sid} node index."
            )
            logger.warning("PUNKT %s: %s", obj.object_id, reason)
            return ManholeHeightResult(
                top_z=orig_top,           # type: ignore[arg-type]
                bottom_z=fallback_bottom,
                source="PipeEndpoint",
                reason=reason,
                height_valid=False,
                orig_top_z=orig_top,
                orig_bottom_z=orig_bottom,
                geometry_dim=geom_dim,
            )

    avg_result = _try_avg_fallback(orig_top)  # type: ignore[arg-type]
    if avg_result is not None:
        return avg_result

    return _default_fallback(orig_top)  # type: ignore[arg-type]


def _attach_punkt_pset(model, owner_history, element, obj: SosiObject) -> None:
    flat: Dict[str, str] = {}

    for k, v in obj.top_level.items():
        flat[k] = v if v is not None else ""

    for section, values in obj.nested.items():
        for k, v in values.items():
            prefixed = f"{section}_{k}"
            flat[prefixed] = v if v is not None else ""
            if section == "EGS_PUNKT" and k not in flat:
                flat[k] = v if v is not None else ""

    flat["PUNKT_ID"] = str(obj.object_id)
    flat["PUNKT_TYPE"] = "PUNKT"

    props = [
        model.create_entity(
            "IfcPropertySingleValue",
            Name=_sanitize_property_name(raw_key),
            NominalValue=_ifc_nominal_value(model, raw_val),
        )
        for raw_key, raw_val in flat.items()
    ]

    pset = model.create_entity(
        "IfcPropertySet",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name="Pset_SOSI_PUNKT",
        HasProperties=props,
    )
    model.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        RelatedObjects=[element],
        RelatingPropertyDefinition=pset,
    )


def _attach_data_quality_pset(
    model,
    owner_history,
    element,
    props: Dict[str, object],
) -> None:
    """Create and attach a ``Pset_DataQuality`` property set to *element*.

    *props* is a plain dict of ``{property_name: value}`` where values may be
    str, float, int, or bool.  The resulting pset records the original state
    of the source data, what was changed, and why.
    """
    ifc_props = [
        model.create_entity(
            "IfcPropertySingleValue",
            Name=_sanitize_property_name(k),
            NominalValue=_ifc_nominal_value(model, v),
        )
        for k, v in props.items()
    ]
    pset = model.create_entity(
        "IfcPropertySet",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name="Pset_DataQuality",
        HasProperties=ifc_props,
    )
    model.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        RelatedObjects=[element],
        RelatingPropertyDefinition=pset,
    )


def _attach_kurve_pset(
    model,
    owner_history,
    element,
    obj: SosiObject,
    enhet: float,
    diameter_mm: Optional[float] = None,
) -> None:
    flat = _flatten_kurve_properties(obj)

    flat["KURVE_ID"] = str(obj.object_id)
    flat["KURVE_TYPE"] = "KURVE"
    flat["SOSI_ENHET"] = str(enhet)
    if diameter_mm is not None:
        flat["PIPE_DIAMETER_MM"] = str(diameter_mm)
        flat["PIPE_RADIUS_M"] = str(diameter_mm / 2000.0)

    props = [
        model.create_entity(
            "IfcPropertySingleValue",
            Name=_sanitize_property_name(raw_key),
            NominalValue=_ifc_nominal_value(model, raw_val if raw_val is not None else ""),
        )
        for raw_key, raw_val in flat.items()
    ]

    pset = model.create_entity(
        "IfcPropertySet",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        Name="Pset_SOSI_KURVE",
        HasProperties=props,
    )

    model.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=generate_ifc_guid(),
        OwnerHistory=owner_history,
        RelatedObjects=[element],
        RelatingPropertyDefinition=pset,
    )


def _flatten_kurve_properties(obj: SosiObject) -> OrderedDict[str, str]:
    flat: OrderedDict[str, str] = OrderedDict()

    for k, v in obj.top_level.items():
        flat[k] = v

    for section, values in obj.nested.items():
        for k, v in values.items():
            prefixed = f"{section}_{k}"
            flat[prefixed] = v
            if section == "EGS_LEDNING" and k not in flat:
                flat[k] = v

    return flat


def _ifc_nominal_value(model, value: object):
    int32_min = -(2**31)
    int32_max = 2**31 - 1

    if isinstance(value, bool):
        return model.create_entity("IfcBoolean", wrappedValue=value)
    if isinstance(value, int):
        if value < int32_min or value > int32_max:
            return model.create_entity("IfcText", wrappedValue=str(value))
        return model.create_entity("IfcInteger", wrappedValue=value)
    if isinstance(value, float):
        if math.isfinite(value):
            return model.create_entity("IfcReal", wrappedValue=value)
        return model.create_entity("IfcText", wrappedValue=str(value))

    text = str(value)
    if text.lower() in {"true", "false"}:
        return model.create_entity("IfcBoolean", wrappedValue=(text.lower() == "true"))

    if re.fullmatch(r"[-+]?\d+", text):
        parsed = int(text)
        if parsed < int32_min or parsed > int32_max:
            return model.create_entity("IfcText", wrappedValue=text)
        return model.create_entity("IfcInteger", wrappedValue=parsed)

    if re.fullmatch(r"[-+]?\d*(?:\.\d+)?", text) and text not in {"", ".", "+", "-"}:
        return model.create_entity("IfcReal", wrappedValue=float(text))

    return model.create_entity("IfcText", wrappedValue=text)


def _sanitize_property_name(name: str) -> str:
    # IFC property names are text, but normalizing gives stable and readable keys.
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "Unknown"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create IfcPipeSegment geometry from selected SOSI KURVE IDs. "
            "Coordinates are scaled with ...ENHET and Z is linearly interpolated from F_Z to T_Z."
        )
    )
    parser.add_argument("sosi_file", help="Path to SOSI text file")
    parser.add_argument("output_ifc", help="Output IFC file path")
    parser.add_argument(
        "--ids",
        nargs="+",
        default=None,
        help='Curve identifiers, e.g. --ids 10976 9966 "KURVE 8715" "KURVE 7474". Omit to export all KURVEs.',
    )

    # --- Label options ---
    label_group = parser.add_argument_group(
        "labels",
        "Generate 3D text plate labels (disabled by default)",
    )
    label_group.add_argument(
        "--labels",
        action="store_true",
        default=False,
        help="Enable text label generation for pipes and manholes.",
    )
    label_group.add_argument(
        "--label-properties",
        nargs="+",
        default=["SID"],
        metavar="PROP",
        help=(
            "SOSI property names whose values are concatenated as the label text. "
            "Default: SID. Example: --label-properties SID OBJTYPE"
        ),
    )
    label_group.add_argument(
        "--label-separator",
        default=" | ",
        metavar="SEP",
        help="Separator between multiple property values. Default: ' | '",
    )
    label_group.add_argument(
        "--label-height-offset",
        type=float,
        default=1.5,
        metavar="M",
        help="Metres above the element midpoint to place the label. Default: 1.5",
    )
    label_group.add_argument(
        "--label-text-height",
        type=float,
        default=0.5,
        metavar="M",
        help="Character height in metres. Default: 0.5",
    )
    label_group.add_argument(
        "--label-plate-color",
        nargs=3,
        type=int,
        default=[128, 128, 128],
        metavar=("R", "G", "B"),
        help="Background plate colour as RGB 0-255. Default: 128 128 128 (grey)",
    )
    label_group.add_argument(
        "--label-text-color",
        nargs=3,
        type=int,
        default=[252, 61, 181],
        metavar=("R", "G", "B"),
        help="Text colour as RGB 0-255. Default: 252 61 181 (pink)",
    )
    label_group.add_argument(
        "--label-width-factor",
        type=float,
        default=0.6,
        metavar="F",
        help="Character width/height ratio. Default: 0.6",
    )
    label_group.add_argument(
        "--label-text-direction",
        nargs=3,
        type=float,
        default=[1.0, 0.0, 0.0],
        metavar=("DX", "DY", "DZ"),
        help=(
            "Direction the text reads left-to-right (IFC XYZ). "
            "Default: 1 0 0 (east). Use 0 1 0 for north."
        ),
    )
    label_group.add_argument(
        "--label-char-data",
        default=None,
        metavar="PATH",
        help="Path to character_paths.json for SVG high-fidelity characters.",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    logging.disable(logging.WARNING)

    curve_ids = parse_curve_id_tokens(args.ids) if args.ids else None

    label_config: Optional[Dict] = None
    if args.labels:
        label_config = {
            "enabled": True,
            "label_properties": args.label_properties,
            "label_separator": args.label_separator,
            "label_height_offset": args.label_height_offset,
            "label_text_height": args.label_text_height,
            "label_plate_color": tuple(args.label_plate_color),
            "label_text_color": tuple(args.label_text_color),
            "label_width_factor": args.label_width_factor,
            "label_text_direction": tuple(args.label_text_direction),
            "label_character_data_path": args.label_char_data,
        }

    summary = export_kurves_to_ifc(args.sosi_file, args.output_ifc, curve_ids, label_config)

    print("SOSI to IFC export summary")
    print(f"- ENHET: {summary['enhet']}")
    if summary['requested_ids'] is not None:
        print(f"- Requested IDs: {summary['requested_ids']}")
        print(f"- Missing IDs: {summary['missing_ids']}")
    print(f"- Found IDs: {summary['found_ids']}")
    print(f"- Created pipe elements: {summary['created_count']}")
    if summary["skipped"]:
        print("- Skipped pipe IDs:")
        for k, v in summary["skipped"].items():
            print(f"  - {k}: {v}")
    print(f"- Created manholes/drains: {summary['manholes_created_count']}")
    if summary["manholes_skipped"]:
        print("- Skipped manhole IDs:")
        for k, v in summary["manholes_skipped"].items():
            print(f"  - {k}: {v}")
    if summary["labels_created_count"]:
        print(f"- Created labels: {summary['labels_created_count']}")
    print(f"- Output IFC: {summary['output_ifc']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
