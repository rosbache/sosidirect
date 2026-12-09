# Copied from gpkg2ifc (commit be32407) by sync_sosidirect.py - do not edit here.
"""
Network topology: connect line ends (pipes) to points and to each other.

Generic, used by the IFC pipe network (``pipe_network``) and by the SOSI VA
exporter (``sosidirect.va_sosi_to_gpkg`` via ``sosidirect.va_network``).
Every line end is connected, in this order:

1. ``sid``:  the point whose id (*id_key*) equals the line's from / to
   reference (*from_key* / *to_key*), when that point lies within
   *max_ref_distance* of the line end.  Ids are not always unique, so among
   points with the same id the nearest one is used.
2. ``snap``: otherwise the nearest point within *snap_tolerance*.
3. ``pipe``: otherwise other line ends within *snap_tolerance* (a joint
   without a point).
4. ``none``: a loose end (e.g. a service pipe ending at a house).

A reference that points to a missing or far-away point is reported in
``CONN_NOTE`` and the end falls through to snapping.  The from / to order is
the digitising direction, not necessarily the flow direction.

Columns added to the line rows:
    ``FROM_SID`` / ``TO_SID``     id of the connected point (or None)
    ``FROM_CONN`` / ``TO_CONN``   ``sid`` / ``snap`` / ``pipe`` / ``none``
    ``FROM_DIST`` / ``TO_DIST``   plan distance line end -> point (m)
    ``FROM_PIPES`` / ``TO_PIPES`` ids of lines joined end to end (``;``-separated)
    ``CONN_NOTE``                 references that could not be used

Columns added to the point rows:
    ``N_PIPES``                   number of line ends connected to the point
"""

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import shapely
from shapely import STRtree

DEFAULT_SNAP_TOLERANCE = 0.05
DEFAULT_MAX_REF_DISTANCE = 0.5

CONN_SID, CONN_SNAP, CONN_PIPE, CONN_NONE = "sid", "snap", "pipe", "none"

_ENDS = (("FROM", 0), ("TO", -1))


@dataclass
class NetworkSummary:
    """How the line ends were connected."""

    ends: Counter = field(default_factory=Counter)        # CONN_* -> count
    bad_refs: int = 0                                     # from/to references not usable
    # (line index, "FROM"/"TO") -> index of the connected point in the point rows
    end_points: Dict[Tuple[int, str], int] = field(default_factory=dict)
    # (line index, "FROM"/"TO") -> other line ends it joins, as (line index, "FROM"/"TO")
    end_joins: Dict[Tuple[int, str], List[Tuple[int, str]]] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, object]:
        return {"ends": dict(self.ends), "bad_refs": self.bad_refs}


def _sid(value):
    """An id / reference value: numbers as int (100 == 100.0 == "100"), other
    text as stripped text.  None, NaN, 0 and empty text mean no reference."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        text = str(value).strip()
        return text or None
    if not math.isfinite(f) or f == 0:
        return None
    return int(f) if f == int(f) else f


def _end_xyz(geom, ix: int) -> Tuple[float, float, float]:
    c = geom.coords[ix]
    return c[0], c[1], (c[2] if len(c) > 2 else float("nan"))


def resolve_network(
    pipe_rows: List[Dict],
    point_rows: Iterable[Dict],
    *,
    snap_tolerance: float = DEFAULT_SNAP_TOLERANCE,
    max_ref_distance: float = DEFAULT_MAX_REF_DISTANCE,
    from_key: Optional[str] = "FSID",
    to_key: Optional[str] = "TSID",
    id_key: str = "SID",
    pipe_id_key: str = "SID",
    summary: Optional[NetworkSummary] = None,
) -> NetworkSummary:
    """Connect pipe ends to points (see module docstring); updates the rows in place.

    *from_key* / *to_key* name the pipe attributes that reference the id
    (*id_key*) of the point at each end; ``None`` connects by snapping only.
    *pipe_id_key* names the pipes in ``FROM_PIPES`` / ``TO_PIPES``.
    *summary* collects the counts (a new :class:`NetworkSummary` when None).
    """
    ref_keys = {"FROM": from_key, "TO": to_key}
    points = list(point_rows)
    summary = summary if summary is not None else NetworkSummary()

    pt_xy = np.array([(r["geometry"].x, r["geometry"].y) for r in points], dtype=float) \
        .reshape(-1, 2)
    pt_geoms = shapely.points(pt_xy) if len(points) else np.array([])
    pt_tree = STRtree(pt_geoms)
    by_sid: Dict[int, List[int]] = defaultdict(list)
    for i, r in enumerate(points):
        s = _sid(r.get(id_key))
        if s is not None:
            by_sid[s].append(i)

    # All pipe ends, for pipe-to-pipe joints
    end_xy = []
    for r in pipe_rows:
        for _, ix in _ENDS:
            x, y, _ = _end_xyz(r["geometry"], ix)
            end_xy.append((x, y))
    end_geoms = shapely.points(np.array(end_xy, dtype=float).reshape(-1, 2))
    end_tree = STRtree(end_geoms)

    n_pipes_at = Counter()
    for pi, r in enumerate(pipe_rows):
        notes = []
        for k, (prefix, ix) in enumerate(_ENDS):
            x, y, _ = _end_xyz(r["geometry"], ix)
            conn, sid, dist, pipes = CONN_NONE, None, None, None
            ref_key = ref_keys[prefix]

            ref = _sid(r.get(ref_key)) if ref_key else None
            if ref is not None:
                cands = by_sid.get(ref, [])
                if cands:
                    d = [math.hypot(pt_xy[c, 0] - x, pt_xy[c, 1] - y) for c in cands]
                    best = int(np.argmin(d))
                    if d[best] <= max_ref_distance:
                        conn, sid, dist = CONN_SID, ref, d[best]
                        n_pipes_at[cands[best]] += 1
                        summary.end_points[(pi, prefix)] = cands[best]
                    else:
                        notes.append(f"{ref_key} {ref} is {d[best]:.2f} m from the pipe end")
                else:
                    notes.append(f"{ref_key} {ref} not found")
                if conn == CONN_NONE:
                    summary.bad_refs += 1

            if conn == CONN_NONE and len(points):
                here = shapely.Point(x, y)
                near = pt_tree.nearest(here)
                d = math.hypot(pt_xy[near, 0] - x, pt_xy[near, 1] - y)
                if d <= snap_tolerance:
                    conn, sid, dist = CONN_SNAP, _sid(points[near].get(id_key)), d
                    n_pipes_at[near] += 1
                    summary.end_points[(pi, prefix)] = int(near)

            if conn == CONN_NONE:
                own = 2 * pi + k
                hits = end_tree.query(shapely.Point(x, y), predicate="dwithin",
                                      distance=snap_tolerance)
                other_ends = sorted(int(h) for h in hits
                                    if int(h) != own and int(h) // 2 != pi)
                if other_ends:
                    conn = CONN_PIPE
                    summary.end_joins[(pi, prefix)] = [(h // 2, _ENDS[h % 2][0])
                                                       for h in other_ends]
                    others = sorted({h // 2 for h in other_ends})
                    pipes = ";".join(str(_sid(pipe_rows[o].get(pipe_id_key)) or f"#{o}")
                                     for o in others)

            r[f"{prefix}_SID"] = sid
            r[f"{prefix}_CONN"] = conn
            r[f"{prefix}_DIST"] = round(dist, 3) if dist is not None else None
            r[f"{prefix}_PIPES"] = pipes
            summary.ends[conn] += 1
        r["CONN_NOTE"] = "; ".join(notes) or None

    for i, r in enumerate(points):
        r["N_PIPES"] = n_pipes_at.get(i, 0)
    return summary
