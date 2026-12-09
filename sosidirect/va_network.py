# Copied from gpkg2ifc (commit be32407) by sync_sosidirect.py - do not edit here.
"""Pipe network for SOSI VA data (pipe ends -> manholes / points).

Used by ``va_sosi_to_gpkg``.  The matching itself is the generic
:func:`sosidirect.network_topology.resolve_network`, here with the SOSI VA
attribute names (``FSID`` / ``TSID`` -> ``SID``).  Every pipe end is
connected, in this order:

1. ``sid``:  the point named by the pipe's ``FSID`` / ``TSID`` (from / to
   point SID), when that point lies within *max_ref_distance* of the pipe end.
   ``SID`` is not unique across themes in every delivery, so among points
   with the same SID the nearest one is used.
2. ``snap``: otherwise the nearest point within *snap_tolerance*.
3. ``pipe``: otherwise other pipe ends within *snap_tolerance* (a pipe-to-pipe
   joint without a point).
4. ``none``: a loose end (e.g. a service pipe ending at a house).

A reference that points to a missing or far-away point is reported in
``CONN_NOTE`` and the end falls through to snapping.

The ``FSID`` / ``TSID`` direction is the digitising direction of the pipe,
not necessarily the flow direction.

Columns added to pipe rows:
    ``FROM_SID`` / ``TO_SID``     SID of the connected point (or None)
    ``FROM_CONN`` / ``TO_CONN``   ``sid`` / ``snap`` / ``pipe`` / ``none``
    ``FROM_DIST`` / ``TO_DIST``   plan distance pipe end -> point (m)
    ``FROM_PIPES`` / ``TO_PIPES`` SIDs of pipes joined end to end (``;``-separated)
    ``CONN_NOTE``                 references that could not be used

Columns added to point rows:
    ``N_PIPES``                   number of pipe ends connected to the point

Manholes and drains (rows with ``CYLINDER_HEIGHT``) also get, from the
heights of the connected pipe ends (``derive_manhole_bottoms``):
    ``MIN_PIPE_INVERT``           lowest connected pipe end height
    ``BOTTOM_Z``                  manhole bottom: HBUNN, else the lowest
                                  connected pipe end
    ``BOTTOM_NOTE``               why HBUNN was not used (e.g. not below the lid)
    ``INVERT_BELOW_BOTTOM``       how far a pipe end lies below HBUNN (m),
                                  when more than the tolerance
When a manhole has no usable HBUNN (missing, or not below TOPPLOKKH) but has
TOPPLOKKH, its bottom and ``CYLINDER_HEIGHT`` come from ``MIN_PIPE_INVERT``
with ``HEIGHT_SOURCE = "pipe_invert"``.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

from sosidirect.network_topology import (  # noqa: F401  (re-exported)
    CONN_NONE, CONN_PIPE, CONN_SID, CONN_SNAP,
    DEFAULT_MAX_REF_DISTANCE, DEFAULT_SNAP_TOLERANCE,
    NetworkSummary, _end_xyz, resolve_network as _resolve_network,
)

# A pipe end more than this below the manhole bottom (HBUNN) is flagged
INVERT_BELOW_TOLERANCE = 0.05


@dataclass
class VaNetworkSummary(NetworkSummary):
    """Network counts plus the manhole-bottom results."""

    manholes_from_pipes: int = 0                          # bottom from pipe invert
    inverts_below_bottom: int = 0                         # QA flags

    def as_dict(self) -> Dict[str, object]:
        return {**super().as_dict(),
                "manholes_from_pipes": self.manholes_from_pipes,
                "inverts_below_bottom": self.inverts_below_bottom}


def resolve_network(
    pipe_rows: List[Dict],
    point_rows: Iterable[Dict],
    *,
    snap_tolerance: float = DEFAULT_SNAP_TOLERANCE,
    max_ref_distance: float = DEFAULT_MAX_REF_DISTANCE,
) -> VaNetworkSummary:
    """Connect SOSI VA pipe ends (FSID / TSID) to points (SID); updates the rows."""
    return _resolve_network(
        pipe_rows, point_rows,
        snap_tolerance=snap_tolerance, max_ref_distance=max_ref_distance,
        from_key="FSID", to_key="TSID", id_key="SID", pipe_id_key="SID",
        summary=VaNetworkSummary(),
    )


def _height(value) -> Optional[float]:
    """A usable SOSI height (finite, not 0, not the -9999.9 sentinel), else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f != 0.0 and f > -9999.0 else None


def derive_manhole_bottoms(
    pipe_rows: List[Dict],
    point_rows: List[Dict],
    summary: VaNetworkSummary,
    *,
    below_tolerance: float = INVERT_BELOW_TOLERANCE,
) -> NetworkSummary:
    """Manhole bottoms from connected pipe ends.

    Run after :func:`resolve_network` with the same *pipe_rows* / *point_rows*
    (in the same order) and its *summary*.  Only rows with ``CYLINDER_HEIGHT``
    (manholes / drains) are changed.
    """
    inverts: Dict[int, List[float]] = defaultdict(list)       # point index -> end heights
    for (pi, prefix), pt in summary.end_points.items():
        ix = 0 if prefix == "FROM" else -1
        z = _end_xyz(pipe_rows[pi]["geometry"], ix)[2]
        if math.isfinite(z) and z != 0.0:
            inverts[pt].append(z)

    for i, r in enumerate(point_rows):
        if "CYLINDER_HEIGHT" not in r:
            continue
        # The lid is only trusted from TOPPLOKKH: when it is missing, the
        # point's own height is sometimes the bottom, not the lid.
        lid = _height(r.get("TOPPLOKKH"))
        bottom = _height(r.get("HBUNN"))
        note = None
        if bottom is not None and lid is not None and bottom >= lid:
            note = f"HBUNN {bottom:g} is not below TOPPLOKKH {lid:g}; ignored"
            bottom = None

        zs = inverts.get(i, [])
        invert = min(zs) if zs else None
        r["MIN_PIPE_INVERT"] = round(invert, 3) if invert is not None else None
        r["INVERT_BELOW_BOTTOM"] = None

        if bottom is None and invert is not None and lid is not None and invert < lid:
            bottom = invert
            r["CYLINDER_HEIGHT"] = round(lid - invert, 2)
            r["HEIGHT_SOURCE"] = "pipe_invert"
            summary.manholes_from_pipes += 1
        elif bottom is not None and invert is not None and invert < bottom - below_tolerance:
            r["INVERT_BELOW_BOTTOM"] = round(bottom - invert, 2)
            summary.inverts_below_bottom += 1

        r["BOTTOM_Z"] = round(bottom, 3) if bottom is not None else None
        r["BOTTOM_NOTE"] = note
    return summary
