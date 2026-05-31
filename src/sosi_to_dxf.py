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

from src.sosi_parser import (  # noqa: E402  (after sys.path manipulation)
    SosiFile,
    SosiObject,
    densify_buep,
    parse_sosi_file,
    resolve_flate_rings,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_KOORDSYS_JSONC = _ROOT / "settings" / "sosi_koordsys.jsonc"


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
) -> None:
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
    if not coords:
        return
    n, e, h = coords[0]
    msp.add_point(_swap(n, e, h), dxfattribs={"layer": layer})


def _export_polyline(
    msp,
    pts_neh: List[Tuple[float, float, float]],
    layer: str,
) -> None:
    """Emit a KURVE/BUEP as LWPOLYLINE (2D) or 3DPOLYLINE (3D)."""
    if not pts_neh:
        return
    dxf_pts = [_swap(n, e, h) for n, e, h in pts_neh]
    if _all_zero_z(pts_neh):
        msp.add_lwpolyline(
            [(x, y) for x, y, _ in dxf_pts],
            dxfattribs={"layer": layer},
        )
    else:
        msp.add_polyline3d(dxf_pts, dxfattribs={"layer": layer})


def _export_kurve(
    msp,
    obj: SosiObject,
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
) -> None:
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
    _export_polyline(msp, coords, layer)


def _export_buep(
    msp,
    obj: SosiObject,
    enhet: float,
    origo_n: float,
    origo_e: float,
    layer: str,
) -> None:
    coords = densify_buep(obj, enhet, origo_n, origo_e)
    _export_polyline(msp, coords, layer)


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
    msp.add_text(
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

def sosi_to_dxf(
    sosi_path: str | os.PathLike,
    dxf_path: str | os.PathLike,
    koordsys_jsonc: Optional[str | os.PathLike] = None,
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
        ``settings/sosi_koordsys.jsonc`` relative to the project root.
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

    stats: Dict[str, int] = {}

    for obj in sosi.objects.values():
        otype = obj.object_type
        layer = _layer_name(obj)
        _ensure_layer(doc, layer)

        try:
            if otype == "PUNKT":
                _export_punkt(msp, obj, enhet, origo_n, origo_e, layer)
            elif otype == "KURVE":
                _export_kurve(msp, obj, enhet, origo_n, origo_e, layer)
            elif otype == "BUEP":
                _export_buep(msp, obj, enhet, origo_n, origo_e, layer)
            elif otype == "FLATE":
                _export_flate(msp, obj, sosi.objects, enhet, origo_n, origo_e, layer)
            elif otype == "TEKST":
                _export_tekst(msp, obj, enhet, origo_n, origo_e, layer)
            else:
                logger.debug("Skipping unsupported object type: %s (id=%d)", otype, obj.object_id)
                continue
        except Exception:
            logger.exception(
                "Error exporting %s object id=%d — skipping", otype, obj.object_id
            )
            continue

        stats[otype] = stats.get(otype, 0) + 1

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
