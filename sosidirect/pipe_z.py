# Copied from gpkg2ifc (commit be32407) by sync_sosidirect.py - do not edit here.
"""Pipe heights from SOSI KURVE objects (F_Z / T_Z and vertex H).

Used by ``va_sosi_to_gpkg`` (SOSI → GeoPackage).

Heights are collected per vertex ("anchors") and never invented:

* start vertex: ``F_Z`` if valid, else the vertex's own H if valid
* end vertex:   ``T_Z`` if valid, else the vertex's own H if valid
* interior:     the vertex's own H if valid

A height is valid when it is a number, not 0 and above the SOSI "unknown"
sentinel (-9999.9).  Vertices between two anchors get Z linearly
interpolated by 2D distance along the line.  Vertices before the first or
after the last anchor have no height and get ``NaN``: the GeoPackage
converter fills those from the DEM minus the style rule's depth
(``missing_elevation_depth``).  A pipe without any anchor gets Z = 0 for
every vertex, which the converter treats as "no height" as before.

The F_Z / T_Z values may describe the pipe bottom, centre or top depending
on the data source; the line is used as delivered (no offset).

Interior heights far outside the range of the end heights are kept but
flagged (``suspect``), as are endpoint H values that disagree with
F_Z / T_Z (F_Z / T_Z win).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

# SOSI writes -9999.9 for an unknown height
INVALID_Z_THRESHOLD = -9999.0

# Interior H more than this far outside [min(F_Z, T_Z), max(F_Z, T_Z)] is suspect
SUSPECT_INTERIOR_TOLERANCE = 1.0
# Endpoint H differing from F_Z / T_Z by more than this is reported
ENDPOINT_CONFLICT_TOLERANCE = 0.5

# Z_SOURCE values
Z_FZ_TZ = "FZ_TZ"          # both ends from F_Z and T_Z
Z_FZ_TZ_H = "FZ_TZ+H"      # both ends known, one from F_Z/T_Z and one from vertex H
Z_H = "H"                  # both ends known from vertex H only
Z_PARTIAL = "PARTIAL"      # some heights known, one or both ends missing (NaN)
Z_NONE = "NONE"            # no height at all (Z = 0)

Coord = Tuple[float, float, float]


def parse_height(value) -> Optional[float]:
    """Return *value* as a float height, or None when missing / 0 / sentinel."""
    if value is None:
        return None
    try:
        z = float(str(value).strip().replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(z) or z == 0.0 or z <= INVALID_Z_THRESHOLD:
        return None
    return z


@dataclass
class PipeZResult:
    """Pipe coordinates (N, E, Z) with Z filled where it is known."""

    coords: List[Coord]
    source: str
    suspect: bool = False
    notes: List[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when every vertex has a real height."""
        return self.source in (Z_FZ_TZ, Z_FZ_TZ_H, Z_H)

    @property
    def note(self) -> str:
        return "; ".join(self.notes)


def pipe_coords_with_z(
    coords: Sequence[Coord],
    f_z_raw=None,
    t_z_raw=None,
    *,
    suspect_tolerance: float = SUSPECT_INTERIOR_TOLERANCE,
    conflict_tolerance: float = ENDPOINT_CONFLICT_TOLERANCE,
) -> PipeZResult:
    """Fill Z for *coords* ((N, E, H) tuples) from F_Z / T_Z and vertex H.

    *f_z_raw* / *t_z_raw* are the raw property values (strings or None).
    The returned coordinates keep the (N, E) order of the input.
    """
    coords = [tuple(c) for c in coords]
    n_vert = len(coords)
    if n_vert == 0:
        return PipeZResult([], Z_NONE)
    last = n_vert - 1
    f_z = parse_height(f_z_raw)
    t_z = parse_height(t_z_raw)
    raw_h = [parse_height(c[2]) for c in coords]
    notes: List[str] = []

    known: List[Optional[float]] = list(raw_h)
    from_attr = [False] * n_vert
    for idx, attr_z, name in ((0, f_z, "F_Z"), (last, t_z, "T_Z")):
        if attr_z is None:
            continue
        vertex_h = raw_h[idx]
        if vertex_h is not None and abs(vertex_h - attr_z) > conflict_tolerance:
            notes.append(f"{name}={attr_z:g} differs from vertex H={vertex_h:g} "
                         f"(F_Z/T_Z used)")
        known[idx] = attr_z
        from_attr[idx] = True

    anchors = [i for i in range(n_vert) if known[i] is not None]
    if not anchors:
        return PipeZResult([(n, e, 0.0) for n, e, _ in coords], Z_NONE, notes=notes)

    # Interior heights far outside the end heights: keep, but flag
    suspect = False
    if known[0] is not None and known[last] is not None and n_vert > 2:
        lo = min(known[0], known[last]) - suspect_tolerance
        hi = max(known[0], known[last]) + suspect_tolerance
        bad = [i for i in range(1, last) if known[i] is not None and not lo <= known[i] <= hi]
        if bad:
            suspect = True
            shown = ", ".join(f"#{i}={known[i]:g}" for i in bad[:5])
            more = f" (+{len(bad) - 5} more)" if len(bad) > 5 else ""
            notes.append(f"interior H outside end heights +/-{suspect_tolerance:g} m: "
                         f"{shown}{more}")

    # Cumulative 2D distance along the line
    chain = [0.0]
    for i in range(1, n_vert):
        chain.append(chain[-1] + math.hypot(coords[i][0] - coords[i - 1][0],
                                            coords[i][1] - coords[i - 1][1]))

    z_out = [math.nan] * n_vert
    for i in anchors:
        z_out[i] = known[i]
    for a, b in zip(anchors, anchors[1:]):
        span = chain[b] - chain[a]
        for j in range(a + 1, b):
            t = (chain[j] - chain[a]) / span if span > 0.0 else (j - a) / (b - a)
            z_out[j] = known[a] + (known[b] - known[a]) * t

    if known[0] is None or known[last] is None:
        source = Z_PARTIAL
    elif from_attr[0] and from_attr[last]:
        source = Z_FZ_TZ
    elif from_attr[0] or from_attr[last]:
        source = Z_FZ_TZ_H
    else:
        source = Z_H

    out = [(n, e, z) for (n, e, _), z in zip(coords, z_out)]
    return PipeZResult(out, source, suspect=suspect, notes=notes)


def arc_coords_for_z(densified: Sequence[Coord], raw: Sequence[Coord]) -> List[Coord]:
    """Prepare a densified BUEP arc for :func:`pipe_coords_with_z`.

    The densified interior Z values are themselves interpolated, not
    measured, so only the arc's endpoint H (from the raw SOSI points) is
    kept; interior Z is set to 0 (unknown) and gets interpolated along the
    arc length.
    """
    pts = [(n, e, 0.0) for n, e, _ in densified]
    if pts and raw:
        pts[0] = (pts[0][0], pts[0][1], raw[0][2])
        pts[-1] = (pts[-1][0], pts[-1][1], raw[-1][2])
    return pts
