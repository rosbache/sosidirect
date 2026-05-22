"""Parse SOSI KURVE blocks and prepare 3D coordinates for IFC export."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Dict, Iterable, List, Optional, Tuple


_HEADER_ENHET_RE = re.compile(r"^\.\.\.ENHET\s+([0-9]+(?:[\.,][0-9]+)?)\s*$")
_KURVE_START_RE = re.compile(r"^\.KURVE\s+(\d+)\s*:\s*$")
_PUNKT_START_RE = re.compile(r"^\.PUNKT\s+(\d+)\s*:\s*$")


_MANHOLE_OBJTYPES = {"Kum", "Sluk"}

DEFAULT_KUMBREDDE_MM = 1000.0  # 1 m diameter fallback


@dataclass
class SosiPunkt:
    """Structured representation of one `.PUNKT <id>:` object."""

    punkt_id: int
    top_level: Dict[str, str] = field(default_factory=dict)
    nested: Dict[str, Dict[str, str]] = field(default_factory=dict)
    raw_coordinate: Optional[Tuple[float, float, float]] = None

    def get_property(self, key: str) -> Optional[str]:
        """Return property from nested EGS_PUNKT first, then top-level."""
        if "EGS_PUNKT" in self.nested and key in self.nested["EGS_PUNKT"]:
            return self.nested["EGS_PUNKT"][key]
        return self.top_level.get(key)

    def objtype(self) -> str:
        return self.top_level.get("OBJTYPE", "")

    def topplokkh(self, enhet: float) -> Optional[float]:
        """Top of manhole cover elevation in metres."""
        raw = self.get_property("TOPPLOKKH")
        if raw is not None:
            try:
                return float(raw.replace(",", "."))
            except ValueError:
                pass
        # Fall back to scaled coordinate Z
        if self.raw_coordinate is not None:
            return self.raw_coordinate[2] * enhet
        return None

    def hbunn(self) -> float:
        """Bottom of manhole elevation in metres. Returns 0.0 if missing or zero."""
        raw = self.get_property("HBUNN")
        if raw is None:
            return 0.0
        try:
            v = float(raw.replace(",", "."))
            return v if v > 0.0 else 0.0
        except ValueError:
            return 0.0

    def kumbredde_mm(self) -> float:
        """Manhole internal diameter in mm. Returns 1000 mm if missing or invalid."""
        raw = self.get_property("KUMBREDDE")
        if raw is None:
            return DEFAULT_KUMBREDDE_MM
        try:
            v = float(raw.replace(",", "."))
            return v if v > 0.0 else DEFAULT_KUMBREDDE_MM
        except ValueError:
            return DEFAULT_KUMBREDDE_MM

    def scaled_xy(self, enhet: float) -> Optional[Tuple[float, float]]:
        """Return (N*enhet, E*enhet) plan coordinates, or None if no coordinate."""
        if self.raw_coordinate is None:
            return None
        n, e, _ = self.raw_coordinate
        return n * enhet, e * enhet

    def is_manhole_type(self) -> bool:
        return self.objtype() in _MANHOLE_OBJTYPES


def parse_sosi_punkter(
    file_path: str,
    objtype_filter: Optional[Iterable[str]] = None,
) -> Tuple[float, Dict[int, "SosiPunkt"]]:
    """
    Parse a SOSI file and return ENHET + all PUNKT objects matching *objtype_filter*.

    If *objtype_filter* is None, all PUNKT objects are returned.

    Returns:
        (enhet, punkter_by_id)
    """
    filter_set = set(objtype_filter) if objtype_filter is not None else None
    enhet = _read_enhet(file_path)

    punkter: Dict[int, SosiPunkt] = {}
    active: Optional[SosiPunkt] = None
    active_section: Optional[str] = None
    in_coords = False

    for raw_line in _read_lines(file_path):
        line = raw_line.strip()
        if not line:
            continue

        m = _PUNKT_START_RE.match(line)
        if m:
            if active is not None:
                _maybe_store_punkt(active, punkter, filter_set)
            active = SosiPunkt(punkt_id=int(m.group(1)))
            active_section = None
            in_coords = False
            continue

        if line.startswith(".") and not line.startswith(".."):
            if active is not None:
                _maybe_store_punkt(active, punkter, filter_set)
            active = None
            active_section = None
            in_coords = False
            continue

        if active is None:
            continue

        if line.startswith("..."):
            key, value = _parse_key_value(line[3:])
            if active_section is None:
                active_section = "ROOT"
            bucket = active.nested.setdefault(active_section, {})
            bucket[key] = value
            continue

        if line.startswith(".."):
            key, value = _parse_key_value(line[2:])
            key_norm = _normalize_sosi_key(key)
            if key_norm in {"NO", "NOH", "NH", "N"}:
                in_coords = True
                active_section = None
                continue
            active.top_level[key] = value
            active_section = key
            in_coords = False
            continue

        if in_coords and active.raw_coordinate is None:
            parts = line.split()
            if len(parts) >= 2:
                try:
                    n = float(parts[0])
                    e = float(parts[1])
                    h = float(parts[2]) if len(parts) >= 3 else 0.0
                    active.raw_coordinate = (n, e, h)
                except ValueError:
                    pass

    if active is not None:
        _maybe_store_punkt(active, punkter, filter_set)

    return enhet, punkter


def _maybe_store_punkt(
    punkt: "SosiPunkt",
    store: Dict[int, "SosiPunkt"],
    filter_set: Optional[set],
) -> None:
    if filter_set is None or punkt.objtype() in filter_set:
        store[punkt.punkt_id] = punkt


@dataclass
class SosiKurve:
    """Structured representation of one `.KURVE <id>:` object."""

    kurve_id: int
    top_level: Dict[str, str] = field(default_factory=dict)
    nested: Dict[str, Dict[str, str]] = field(default_factory=dict)
    raw_coordinates: List[Tuple[float, float, float]] = field(default_factory=list)

    def get_property(self, key: str) -> Optional[str]:
        """Return property from nested EGS_LEDNING first, then top-level."""
        if "EGS_LEDNING" in self.nested and key in self.nested["EGS_LEDNING"]:
            return self.nested["EGS_LEDNING"][key]
        return self.top_level.get(key)

    def require_float(self, key: str) -> float:
        raw = self.get_property(key)
        if raw is None:
            raise ValueError(f"KURVE {self.kurve_id} missing required property '{key}'")
        try:
            return float(raw.replace(",", "."))
        except ValueError as exc:
            raise ValueError(
                f"KURVE {self.kurve_id} has non-numeric value for '{key}': {raw!r}"
            ) from exc

    def scaled_coordinates(self, enhet: float) -> List[Tuple[float, float, float]]:
        return [(x * enhet, y * enhet, z * enhet) for x, y, z in self.raw_coordinates]

    def interpolated_coordinates(self, enhet: float) -> List[Tuple[float, float, float]]:
        """
        Build XYZ points where Z is interpolated linearly from F_Z to T_Z
        along cumulative 2D line length.
        """
        coords = self.scaled_coordinates(enhet)
        if len(coords) < 2:
            raise ValueError(f"KURVE {self.kurve_id} has fewer than 2 coordinates")

        f_z = self.require_float("F_Z")
        t_z = self.require_float("T_Z")

        # Cumulative 2D distance along the polyline
        chain = [0.0]
        for i in range(1, len(coords)):
            x0, y0, _ = coords[i - 1]
            x1, y1, _ = coords[i]
            chain.append(chain[-1] + math.hypot(x1 - x0, y1 - y0))

        if chain[-1] <= 0.0:
            return [(x, y, f_z) for x, y, _ in coords]

        # Anchors: endpoints use F_Z/T_Z; interior points with non-zero Z kept as-is
        last = len(coords) - 1
        anchors = [(0, f_z)]
        for i, (_, _, z) in enumerate(coords[1:last], start=1):
            if z != 0.0:
                anchors.append((i, z))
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
                x, y, _ = coords[j]
                out[j] = (x, y, za + (zb - za) * t)
        return out

    def dimension_mm(self) -> float:
        dim = self.get_property("DIMENSJON")
        if dim is None:
            raise ValueError(f"KURVE {self.kurve_id} missing required property 'DIMENSJON'")
        try:
            return float(dim.replace(",", "."))
        except ValueError as exc:
            raise ValueError(
                f"KURVE {self.kurve_id} has non-numeric DIMENSJON: {dim!r}"
            ) from exc


def parse_sosi_kurver(
    file_path: str,
    target_ids: Optional[Iterable[int]] = None,
) -> Tuple[float, Dict[int, SosiKurve], List[int]]:
    """
    Parse a SOSI file and return ENHET + selected KURVE objects.

    Returns:
        (enhet, kurver_by_id, missing_ids)
    """
    target_set = set(target_ids) if target_ids is not None else None
    enhet = _read_enhet(file_path)

    kurver: Dict[int, SosiKurve] = {}
    active: Optional[SosiKurve] = None
    active_section: Optional[str] = None
    in_coords = False

    for raw_line in _read_lines(file_path):
        line = raw_line.strip()
        if not line:
            continue

        m = _KURVE_START_RE.match(line)
        if m:
            if active is not None:
                kurver[active.kurve_id] = active
            kurve_id = int(m.group(1))
            if target_set is None or kurve_id in target_set:
                active = SosiKurve(kurve_id=kurve_id)
            else:
                active = None
            active_section = None
            in_coords = False
            continue

        if line.startswith(".") and not line.startswith(".."):
            # Any other top-level object ends active KURVE block.
            if active is not None:
                kurver[active.kurve_id] = active
            active = None
            active_section = None
            in_coords = False
            continue

        if active is None:
            continue

        if line.startswith("..."):
            key, value = _parse_key_value(line[3:])
            if active_section is None:
                active_section = "ROOT"
            bucket = active.nested.setdefault(active_section, {})
            bucket[key] = value
            continue

        if line.startswith(".."):
            key, value = _parse_key_value(line[2:])
            key_norm = _normalize_sosi_key(key)
            if key_norm in {"NO", "NOH"}:
                in_coords = True
                active_section = None
                continue
            active.top_level[key] = value
            active_section = key
            in_coords = False
            continue

        if in_coords:
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                x = float(parts[0])
                y = float(parts[1])
                z = float(parts[2]) if len(parts) >= 3 else 0.0
            except ValueError:
                continue
            active.raw_coordinates.append((x, y, z))

    if active is not None:
        kurver[active.kurve_id] = active

    missing = []
    if target_set is not None:
        missing = sorted(target_set - set(kurver))

    return enhet, kurver, missing


def parse_curve_id_tokens(tokens: Iterable[str]) -> List[int]:
    """Parse tokens like '10976' or 'KURVE 10976' into integer IDs."""
    out: List[int] = []
    for token in tokens:
        token = token.strip()
        m = re.search(r"(\d+)", token)
        if not m:
            raise ValueError(f"Could not parse curve id from token: {token!r}")
        out.append(int(m.group(1)))
    return out


def _read_enhet(file_path: str) -> float:
    for line in _read_lines(file_path):
        m = _HEADER_ENHET_RE.match(line.strip())
        if not m:
            continue
        return float(m.group(1).replace(",", "."))
    raise ValueError("SOSI header is missing ...ENHET value")


def _read_lines(file_path: str) -> List[str]:
    """Read file with robust fallback for SOSI encodings."""
    encodings = ("utf-8", "cp1252", "latin-1")
    last_error: Optional[Exception] = None
    for enc in encodings:
        try:
            with open(file_path, "r", encoding=enc) as f:
                return f.readlines()
        except UnicodeDecodeError as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    raise RuntimeError("Unexpected file read failure")


def _parse_key_value(content: str) -> Tuple[str, str]:
    content = content.strip()
    if not content:
        return "", ""
    parts = content.split(maxsplit=1)
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[1].strip()


def _normalize_sosi_key(key: str) -> str:
    key = key.upper().replace("Ø", "O").replace("Æ", "AE").replace("Å", "A")
    return re.sub(r"[^A-Z0-9]", "", key)
