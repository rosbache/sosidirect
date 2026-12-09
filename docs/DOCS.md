# mc-sosi Technical Docs

The SOSI parser and the GeoPackage exporters are documented in
[sosidirect.md](sosidirect.md) (copied from gpkg2ifc by `sync_sosidirect.py`).

## DXF Exporter

Module: `sosi_to_dxf.py`
Dependency: [`ezdxf`](https://ezdxf.readthedocs.io/) ≥ 1.1

### Main API

```python
sosi_to_dxf(sosi_path, dxf_path, koordsys_jsonc=None) -> None
```

Parses *sosi_path* with `parse_sosi_file()` and writes a DXF R2010 file to
*dxf_path*.  The `koordsys_jsonc` argument defaults to
`sosidirect/sosi_koordsys.jsonc` relative to the project root when the file
exists.

### Coordinate axis order

SOSI stores coordinates as `(N, E, H)` — northing, easting, height.
The DXF exporter swaps axes so that:

```
DXF X = Easting (E)
DXF Y = Northing (N)
DXF Z = Height (H)
```

This matches standard GIS / CAD convention where X is the horizontal/east axis.

### Layer names

Each DXF entity is placed on a layer named from the source object's
`..OBJTYPE` property (e.g. `VannledningKurve`, `KumPunkt`).  If `..OBJTYPE`
is absent, the raw SOSI geometry type (`KURVE`, `PUNKT`, …) is used as a
fallback.  Characters that are invalid in DXF layer names are replaced with
underscores.

### Geometry type mapping

| SOSI type | DXF entity | Detail |
|-----------|------------|--------|
| `.PUNKT`  | `POINT` | 3D point at first coordinate |
| `.KURVE`  | `LWPOLYLINE` | When all Z values are 0 |
| `.KURVE`  | `3DPOLYLINE` | When any Z value is non-zero |
| `.BUEP`   | `LWPOLYLINE` / `3DPOLYLINE` | Arc densified via `densify_buep()` (16 segments by default) |
| `.FLATE`  | `HATCH` + `LWPOLYLINE` | Outer ring + holes (see below); boundary also emitted as polyline |
| `.TEKST`  | `TEXT` | Placed at first coordinate; height from `..HØYDE` or 1.0 m default |

### FLATE polygon with inner holes

Polygon topology is resolved via `resolve_flate_rings()` in
`sosidirect/sosi_parser.py` (see [sosidirect.md](sosidirect.md)):

1. Island groups in parentheses, `..REF :1 :2 (:3 :4)`, become holes.
2. The outer REF chain is split into closed loops; the loop with the largest
   area is the outer ring and the others are holes (for files that list holes
   without parentheses).
3. A negative ID only means the curve is used in reverse; referenced BUEP arcs
   are densified.
4. Returns `(outer_ring, [hole1, hole2, ...])` as `(N, E, H)` tuples.

The DXF HATCH entity is built with:
- Outer boundary: `flags = BOUNDARY_PATH_EXTERNAL`
- Each hole: `flags = BOUNDARY_PATH_OUTERMOST`

In addition to the HATCH, a `LWPOLYLINE` is emitted for the outer boundary
and each hole boundary so the outlines are visible in viewers that hide fills.

### `resolve_flate_rings()` signature

```python
resolve_flate_rings(
    flate: SosiObject,
    all_objects: Dict[int, SosiObject],
    enhet: float,
    origo_n: float = 0.0,
    origo_e: float = 0.0,
    *,
    buep_segments: int = 16,
) -> Tuple[Optional[List[Tuple[float,float,float]]], List[List[Tuple[float,float,float]]]]
```

Returns `(outer_ring, holes)`.  `outer_ring` is `None` if the ring could not
be built (missing references or fewer than 3 points).  `holes` is an empty
list when there are no interior rings.

### CLI

```text
python src/sosi_to_dxf.py INPUT.sos [--output OUTPUT.dxf] [--koordsys FILE.jsonc] [--verbose]
```

| Argument | Default | Description |
|----------|---------|-------------|
| `INPUT.sos` | required | Source SOSI file |
| `--output` / `-o` | `INPUT.dxf` (same directory) | Destination DXF file |
| `--koordsys` | `sosidirect/sosi_koordsys.jsonc` | KOORDSYS → EPSG mapping file |
| `--verbose` / `-v` | off | Enable DEBUG logging |

### Notes

- Objects whose type is not one of the five above are silently skipped
  (a DEBUG log message is emitted).
- Per-object errors are caught, logged as `ERROR`, and the object is skipped
  so one bad object does not abort the entire export.
- The output directory is created automatically if it does not exist.
