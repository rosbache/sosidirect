"""Convert a SOSI file to a DXF file.

Geometry types supported:
  PUNKT  → POINT
  KURVE  → 3D POLYLINE (LWPOLYLINE when all Z == 0)
  BUEP   → densified 3D POLYLINE
  FLATE  → HATCH (with inner holes) + boundary LWPOLYLINE
  TEKST  → TEXT

Coordinate axes:
  SOSI stores coordinates as (N, E, H) = (Northing, Easting, Height).
  DXF uses  (X, Y, Z) = (Easting, Northing, Height).
  This module swaps axes accordingly on export.

Layer names are taken from the SOSI ``..OBJTYPE`` attribute of each object;
if that is absent, the raw SOSI geometry type (KURVE, PUNKT, …) is used.

Usage (command line)::

    python -m src.sosi_to_dxf input/example.sos --output output/example.dxf

Usage (API)::

    from src.sosi_to_dxf import sosi_to_dxf
    sosi_to_dxf("input/example.sos", "output/example.dxf")
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import ezdxf
from ezdxf.document import Drawing

# Ensure the project root is on the path when run as a script.
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sosidirect.sosi_parser import (  # noqa: E402  (after sys.path manipulation)
    SosiFile,
    SosiObject,
    densify_buep,
    parse_sosi_file,
    resolve_flate_rings,
)
from sosidirect.sosi_to_gpkg import (  # noqa: E402
    _flatten_properties,
    _sanitize_property_name,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_KOORDSYS_JSONC = _ROOT / "sosidirect" / "sosi_koordsys.jsonc"


def _layer_name(obj: SosiObject) -> str:
    """Return the DXF layer name for *obj*.

    Preference: ``..OBJTYPE`` value → raw SOSI geometry type → ``"UNKNOWN"``.
    DXF layer names must not contain certain characters; replace spaces with
    underscores.
    """
    name = (obj.objtype or obj.object_type or "UNKNOWN").strip()
    # DXF layer names: replace characters that are invalid or confusing.
    for ch in ' \t\r\n/\\:*?"<>|':
        name = name.replace(ch, "_")
    return name or "UNKNOWN"


def _ensure_layer(doc: Drawing, name: str) -> None:
    """Create *name* layer in *doc* if it does not already exist."""
    if name not in doc.layers:
        doc.layers.add(name)


def _swap(n: float, e: float, h: float) -> Tuple[float, float, float]:
    """Swap SOSI (N, E, H) to DXF (X=E, Y=N, Z=H)."""
    return (e, n, h)


def _all_zero_z(pts: List[Tuple[float, float, float]]) -> bool:
    return all(z == 0.0 for _, _, z in pts)


_XDATA_APPID = "SOSI"
_XDATA_MAX_STR = 255  # ezdxf group-code 1000 limit


def _build_xdata(obj: SosiObject) -> list:
    """Build an ezdxf XDATA record for *obj* containing all SOSI properties.

    The record is wrapped in a ``{``/``}`` group (code 1002) under the
    ``SOSI`` application ID.  Each property is stored as a ``KEY=VALUE``
    string (code 1000).  Values longer than 255 characters are truncated.
    """
    items: list = [
        (1002, "{"),
        (1000, f"SOSI_TYPE={obj.object_type}"),
        (1000, f"SOSI_ID={obj.object_id}"),
    ]
    if obj.objtype:
        items.append((1000, f"OBJTYPE={obj.objtype}"))

    flat = _flatten_properties(obj)
    for raw_key, raw_val in flat.items():
        key = _sanitize_property_name(raw_key)
        value = str(raw_val).strip() if raw_val is not None else ""
        entry = f"{key}={value}"
        if len(entry) > _XDATA_MAX_STR:
            entry = entry[:_XDATA_MAX_STR]
        items.append((1000, entry))

    items.append((1002, "}"))
    return items


# ---------------------------------------------------------------------------
# Per-type export helpers
# ---------------------------------------------------------------------------

def _export_punkt(
    msp,
    obj: SosiObject,
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
):
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
    if not coords:
        return None
    n, e, h = coords[0]
    return msp.add_point(_swap(n, e, h), dxfattribs={"layer": layer})


def _export_polyline(
    msp,
    pts_neh: List[Tuple[float, float, float]],
    layer: str,
):
    """Emit a KURVE/BUEP as LWPOLYLINE (2D) or 3DPOLYLINE (3D)."""
    if not pts_neh:
        return None
    dxf_pts = [_swap(n, e, h) for n, e, h in pts_neh]
    if _all_zero_z(pts_neh):
        return msp.add_lwpolyline(
            [(x, y) for x, y, _ in dxf_pts],
            dxfattribs={"layer": layer},
        )
    else:
        return msp.add_polyline3d(dxf_pts, dxfattribs={"layer": layer})


def _resolve_z_override(
    obj: SosiObject,
    objtype_z_property: Optional[Dict[str, str]],
) -> Optional[float]:
    """Return a Z override value from a property if *obj* matches the map.

    *objtype_z_property* maps OBJTYPE strings (case-sensitive, as stored in
    the SOSI file) to normalised property keys (e.g. ``{"Høydekurve": "HOYDE"}``).  
    Returns *None* when no override applies.
    """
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


def _export_kurve(
    msp,
    obj: SosiObject,
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
    objtype_z_property: Optional[Dict[str, str]] = None,
):
    z_override = _resolve_z_override(obj, objtype_z_property)
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e, z_override=z_override)
    return _export_polyline(msp, coords, layer)


def _export_buep(
    msp,
    obj: SosiObject,
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
    objtype_z_property: Optional[Dict[str, str]] = None,
):
    z_override = _resolve_z_override(obj, objtype_z_property)
    coords = densify_buep(obj, enhet, origo_n, origo_e)
    if z_override is not None:
        coords = [(n, e, z_override) for n, e, _ in coords]
    return _export_polyline(msp, coords, layer)


def _export_flate(
    msp,
    obj: SosiObject,
    all_objects: Dict[int, SosiObject],
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
) -> None:
    outer_ring, holes = resolve_flate_rings(obj, all_objects, enhet, origo_n, origo_e)

    if outer_ring is None:
        logger.warning("FLATE %d: could not resolve outer ring — skipping", obj.object_id)
        return

    outer_dxf = [_swap(n, e, h) for n, e, h in outer_ring]
    holes_dxf = [[_swap(n, e, h) for n, e, h in hole] for hole in holes]

    # ---- HATCH (filled polygon with holes) --------------------------------
    hatch = msp.add_hatch(color=7, dxfattribs={"layer": layer})
    # Exterior boundary (flag EXTERNAL = 1)
    hatch.paths.add_polyline_path(
        [(x, y) for x, y, _ in outer_dxf],
        is_closed=True,
        flags=ezdxf.const.BOUNDARY_PATH_EXTERNAL,
    )
    # Interior holes (flag OUTERMOST = 16, treated as holes)
    for hole_pts in holes_dxf:
        hatch.paths.add_polyline_path(
            [(x, y) for x, y, _ in hole_pts],
            is_closed=True,
            flags=ezdxf.const.BOUNDARY_PATH_OUTERMOST,
        )

    # ---- Boundary outline (LWPOLYLINE for clean DXF viewing) --------------
    msp.add_lwpolyline(
        [(x, y) for x, y, _ in outer_dxf],
        close=True,
        dxfattribs={"layer": layer},
    )
    for hole_pts in holes_dxf:
        msp.add_lwpolyline(
            [(x, y) for x, y, _ in hole_pts],
            close=True,
            dxfattribs={"layer": layer},
        )
    return hatch


def _export_tekst(
    msp,
    obj: SosiObject,
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
) -> None:
    text = obj.streng
    if not text:
        return
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
    if not coords:
        return
    n, e, h = coords[0]
    # Try to read height from property; default to a sensible 1 m.
    raw_height = obj.get_property("HOYDE") or obj.get_property("HEIGHT") or ""
    try:
        height = float(raw_height.replace(",", "."))
    except (ValueError, AttributeError):
        height = 1.0
    return msp.add_text(
        text,
        dxfattribs={
            "layer": layer,
            "insert": _swap(n, e, h),
            "height": height,
        },
    )


# ---------------------------------------------------------------------------
# Main conversion function
# ---------------------------------------------------------------------------

_DEFAULT_OBJTYPE_Z_PROPERTY: Dict[str, str] = {
    "Høydekurve": "HØYDE",
}


def sosi_to_dxf(
    sosi_path: str | os.PathLike,
    dxf_path: str | os.PathLike,
    koordsys_jsonc: Optional[str | os.PathLike] = None,
    *,
    objtype_z_property: Optional[Dict[str, str]] = _DEFAULT_OBJTYPE_Z_PROPERTY,
) -> None:
    """Parse *sosi_path* and write a DXF file to *dxf_path*.

    Parameters
    ----------
    sosi_path:
        Path to the source ``.sos`` file.
    dxf_path:
        Destination ``.dxf`` file path (will be overwritten if it exists).
    koordsys_jsonc:
        Optional path to the KOORDSYS → EPSG mapping file.  Defaults to
        ``sosidirect/sosi_koordsys.jsonc`` relative to the project root.
    objtype_z_property:
        Mapping of OBJTYPE value (case-sensitive, as in the SOSI file) to a
        normalised property key whose float value should be used as the Z
        coordinate for all points in the object.  Use this when the geometry
        carries 2-D coordinates and the elevation is stored as a separate
        attribute (e.g. ``..HØYDE`` on ``Høydekurve`` contour lines).
        Defaults to ``{"Høydekurve": "HØYDE"}``.  Pass ``None`` to disable.
    """
    sosi_path = Path(sosi_path)
    dxf_path = Path(dxf_path)

    if koordsys_jsonc is None and _KOORDSYS_JSONC.exists():
        koordsys_jsonc = _KOORDSYS_JSONC

    logger.info("Parsing SOSI file: %s", sosi_path)
    sosi: SosiFile = parse_sosi_file(
        str(sosi_path),
        koordsys_jsonc=str(koordsys_jsonc) if koordsys_jsonc else None,
    )

    header = sosi.header
    enhet = header.enhet
    origo_n = header.origo_n
    origo_e = header.origo_e

    logger.info(
        "Header: enhet=%s  origo_n=%s  origo_e=%s  objects=%d",
        enhet, origo_n, origo_e, len(sosi.objects),
    )

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    doc.appids.add(_XDATA_APPID)

    stats: Dict[str, int] = {}
    # Maps layer name → set of property keys seen on that layer (for descriptions)
    layer_prop_keys: Dict[str, set] = {}

    for obj in sosi.objects.values():
        otype = obj.object_type
        layer = _layer_name(obj)
        _ensure_layer(doc, layer)

        try:
            if otype == "PUNKT":
                entity = _export_punkt(msp, obj, enhet, origo_n, origo_e, layer)
            elif otype == "KURVE":
                entity = _export_kurve(msp, obj, enhet, origo_n, origo_e, layer, objtype_z_property)
            elif otype == "BUEP":
                entity = _export_buep(msp, obj, enhet, origo_n, origo_e, layer, objtype_z_property)
            elif otype == "FLATE":
                entity = _export_flate(msp, obj, sosi.objects, enhet, origo_n, origo_e, layer)
            elif otype == "TEKST":
                entity = _export_tekst(msp, obj, enhet, origo_n, origo_e, layer)
            else:
                logger.debug("Skipping unsupported object type: %s (id=%d)", otype, obj.object_id)
                continue
        except Exception:
            logger.exception(
                "Error exporting %s object id=%d — skipping", otype, obj.object_id
            )
            continue

        # Attach all SOSI properties as XDATA on the primary entity.
        if entity is not None:
            try:
                entity.set_xdata(_XDATA_APPID, _build_xdata(obj))
            except Exception:
                logger.debug("Could not attach XDATA to %s id=%d", otype, obj.object_id)

        # Accumulate property keys per layer for layer descriptions.
        flat = _flatten_properties(obj)
        keys = layer_prop_keys.setdefault(layer, set())
        for raw_key in flat:
            keys.add(_sanitize_property_name(raw_key))

        stats[otype] = stats.get(otype, 0) + 1

    # For each layer: store the property schema both as XDATA and as the
    # AutoCAD layer description (AcLyrDescription XRECORD in extension dict).
    # The description is visible in every DXF viewer that shows layer properties;
    # the XDATA is accessible programmatically in AutoCAD/Civil 3D.
    for layer_name, prop_keys in layer_prop_keys.items():
        if not prop_keys:
            continue
        layer_ent = doc.layers.get(layer_name)
        schema_str = "Properties: " + ", ".join(sorted(prop_keys))

        # 1. XDATA (AutoCAD LIST command / programmatic access)
        try:
            layer_ent.set_xdata(
                _XDATA_APPID,
                [(1002, "{"), (1000, schema_str[:_XDATA_MAX_STR]), (1002, "}")],
            )
        except Exception:
            logger.debug("Could not set XDATA on layer %s", layer_name)

        # 2. AcLyrDescription XRECORD in extension dict — used by AutoCAD and
        #    many DXF viewers (QGIS, ODA File Converter, etc.) to show the layer
        #    description in the layer properties panel.
        try:
            ed = (
                layer_ent.get_extension_dict()
                if layer_ent.has_extension_dict
                else layer_ent.new_extension_dict()
            )
            xrec = ed.add_xrecord("AcLyrDescription")
            xrec.reset([(1, schema_str)])
        except Exception:
            logger.debug("Could not set AcLyrDescription on layer %s", layer_name)

    dxf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(dxf_path))
    logger.info("Saved DXF: %s", dxf_path)
    for otype, count in sorted(stats.items()):
        logger.info("  %-10s %d", otype, count)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sosi_to_dxf",
        description="Convert a SOSI (.sos) file to DXF.",
    )
    p.add_argument("input", metavar="INPUT.sos", help="Path to the source SOSI file.")
    p.add_argument(
        "--output", "-o",
        metavar="OUTPUT.dxf",
        help=(
            "Path for the output DXF file.  Defaults to the same name as "
            "INPUT with a .dxf extension placed in the same directory."
        ),
    )
    p.add_argument(
        "--koordsys",
        metavar="KOORDSYS.jsonc",
        default=None,
        help="Path to the KOORDSYS → EPSG mapping file (optional).",
    )
    p.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose logging.",
    )
    return p

    # Example usage:
    #   python -m src.sosi_to_dxf input/FKB_Hoydekurve_5m.sos --output output/FKB_Hoydekurve_5m.dxf
    #   python -m src.sosi_to_dxf input/FKB_Bygning.sos --output output/FKB_Bygning.dxf

    


def main(argv: Optional[List[str]] = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    input_path = Path(args.input)
    if args.output:
        output_path = Path(args.output)
    else:
        output_path = input_path.with_suffix(".dxf")

    sosi_to_dxf(input_path, output_path, args.koordsys)


if __name__ == "__main__":
    main()
