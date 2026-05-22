"""Pipe-domain utilities for SOSI VA (water/sewer) data.

Extracts pipe-specific logic (Z-interpolation, DIMENSJON, EGS_LEDNING
property lookup) that was previously embedded in sosi_kurve_parser.
"""

from __future__ import annotations

import math
from typing import List, Optional, Tuple

from sosidirect2ifc.sosi_parser import SosiObject


def pipe_get_property(obj: SosiObject, key: str) -> Optional[str]:
    """Lookup property with EGS_LEDNING preference (pipe-domain convention)."""
    if "EGS_LEDNING" in obj.nested and key in obj.nested["EGS_LEDNING"]:
        return obj.nested["EGS_LEDNING"][key]
    return obj.get_property(key)


def pipe_require_float(obj: SosiObject, key: str) -> float:
    """Return a float property or raise with a clear message."""
    raw = pipe_get_property(obj, key)
    if raw is None:
        raise ValueError(
            f"{obj.object_type} {obj.object_id} missing required property '{key}'"
        )
    try:
        return float(raw.replace(",", "."))
    except ValueError as exc:
        raise ValueError(
            f"{obj.object_type} {obj.object_id} has non-numeric value "
            f"for '{key}': {raw!r}"
        ) from exc


def pipe_dimension_mm(obj: SosiObject) -> float:
    """Return pipe dimension in millimetres from DIMENSJON property."""
    return pipe_require_float(obj, "DIMENSJON")


def interpolated_z(
    coords: List[Tuple[float, float, float]],
    f_z: float,
    t_z: float,
) -> List[Tuple[float, float, float]]:
    """Interpolate Z linearly between known anchor points.

    *f_z* / *t_z* are anchors at the first and last coordinates.
    Intermediate points with a non-zero scaled Z are kept as additional
    anchors. Points with Z == 0.0 are linearly interpolated between their
    surrounding anchors, proportional to cumulative 2D distance.
    """
    if len(coords) < 2:
        raise ValueError("Need at least 2 coordinate points for Z interpolation")

    # Cumulative 2D distance along the polyline
    chain = [0.0]
    for i in range(1, len(coords)):
        n0, e0, _ = coords[i - 1]
        n1, e1, _ = coords[i]
        chain.append(chain[-1] + math.hypot(n1 - n0, e1 - e0))

    if chain[-1] <= 0.0:
        return [(n, e, f_z) for n, e, _ in coords]

    # Anchors: endpoints use F_Z/T_Z; interior points with non-zero Z kept as-is
    last = len(coords) - 1
    anchors: List[Tuple[int, float]] = [(0, f_z)]
    for i, (_, _, z) in enumerate(coords[1:last], start=1):
        if z != 0.0:
            anchors.append((i, z))
    anchors.append((last, t_z))

    # Linear interpolation between each pair of anchors by distance
    out: List[Tuple[float, float, float]] = [None] * len(coords)  # type: ignore[list-item]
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


def pipe_interpolated_coordinates(
    obj: SosiObject,
    enhet: float,
    origo_n: float = 0.0,
    origo_e: float = 0.0,
) -> List[Tuple[float, float, float]]:
    """Build XYZ points with Z interpolated from F_Z to T_Z."""
    coords = obj.scaled_coordinates(enhet, origo_n, origo_e)
    f_z = pipe_require_float(obj, "F_Z")
    t_z = pipe_require_float(obj, "T_Z")
    return interpolated_z(coords, f_z, t_z)
