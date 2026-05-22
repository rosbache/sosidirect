# sosidirect2ifc Technical Docs

This document describes parser and exporter behavior implemented in this folder.

## 1. General SOSI Parser

Module: `sosi_parser.py`

### Main API

- `parse_sosi_file(file_path, *, koordsys_jsonc=None) -> SosiFile`
  - Parses the entire SOSI file and returns a `SosiFile` containing a `SosiHeader` and all geometry objects.
- `load_koordsys_map(jsonc_path=None) -> Dict`
  - Loads the KOORDSYS → EPSG lookup from `sosi_koordsys.jsonc`.
- `resolve_flate_geometry(flate, all_objects, enhet, origo_n, origo_e) -> Optional[List[Tuple]]`
  - Builds a closed polygon ring from a FLATE's REF list by concatenating referenced KURVE/BUEP coordinates.
- `densify_buep(obj, enhet, origo_n, origo_e, num_segments) -> List[Tuple]`
  - Densifies a BUEP 3-point arc into a polyline.

### Dataclasses

#### `SosiHeader`

Structured `.HODE` block:

| Field         | Type            | Source                  | Example         |
|---------------|-----------------|-------------------------|-----------------|
| `tegnsett`    | `str`           | `..TEGNSETT`            | `"UTF-8"`       |
| `sosi_versjon`| `Optional[str]` | `..SOSI-VERSJON`        | `"4.5"`         |
| `sosi_niva`   | `Optional[int]` | `..SOSI-NIVÅ`           | `4`             |
| `koordsys`    | `Optional[int]` | `...KOORDSYS`           | `22`            |
| `origo_n`     | `float`         | `...ORIGO-NØ` (1st)     | `0.0`           |
| `origo_e`     | `float`         | `...ORIGO-NØ` (2nd)     | `0.0`           |
| `enhet`       | `float`         | `...ENHET`              | `0.01`          |
| `vert_datum`  | `Optional[str]` | `...VERT-DATUM`         | `"NN2000"`      |
| `min_n`       | `Optional[float]`| `...MIN-NØ` (1st)      | `6670453.0`     |
| `min_e`       | `Optional[float]`| `...MIN-NØ` (2nd)      | `564475.0`      |
| `max_n`       | `Optional[float]`| `...MAX-NØ` (1st)      | `6676434.0`     |
| `max_e`       | `Optional[float]`| `...MAX-NØ` (2nd)      | `573492.0`      |
| `kvalitet`    | `Optional[str]` | `..KVALITET`            | `"30 36"`       |

Method: `epsg_code(koordsys_map) -> Optional[int]` — looks up the horizontal EPSG code.

#### `SosiObject`

One geometry object (`.PUNKT`, `.KURVE`, `.BUEP`, `.FLATE`, `.TEKST`):

| Field             | Type                              | Description                              |
|-------------------|-----------------------------------|------------------------------------------|
| `object_type`     | `str`                             | `"PUNKT"`, `"KURVE"`, `"BUEP"`, `"FLATE"`, `"TEKST"` |
| `object_id`       | `int`                             | Numeric ID from `.KURVE 100:` etc.       |
| `objtype`         | `Optional[str]`                   | Value of `..OBJTYPE`                     |
| `top_level`       | `Dict[str, str]`                  | Two-dot properties                       |
| `nested`          | `Dict[str, Dict[str, str]]`       | Three-dot properties keyed by section    |
| `raw_coordinates` | `List[Tuple[float, float, float]]`| Raw (N, E, H) coordinate tuples         |
| `coord_type`      | `Optional[str]`                   | `"NØH"`, `"NØ"`, etc.                   |
| `refs`            | `List[int]`                       | Signed REF IDs for FLATE (negative = reversed) |
| `streng`          | `Optional[str]`                   | Text string for TEKST objects            |

Method: `get_property(key) -> Optional[str]` — looks up top-level then nested sections.
Method: `scaled_coordinates(enhet, origo_n, origo_e) -> List[Tuple]` — returns coordinates scaled by ENHET and shifted by ORIGO.

#### `SosiFile`

| Field     | Type                      |
|-----------|---------------------------|
| `header`  | `SosiHeader`              |
| `objects` | `Dict[int, SosiObject]`   |

### Parsing model

- `.HODE` is parsed into `SosiHeader` (TEGNSETT, TRANSPAR, OMRÅDE subsections)
- `.<TYPE> <id>:` starts a geometry object (any uppercase keyword)
- `..KEY value` is a top-level property on the active object
- `...KEY value` is a nested property under the last `..` section
- `..NØH` / `..NØ` / `..NOH` / `..NO` starts coordinate collection mode
- Coordinate rows: `N E H` (3D) or `N E` (2D, H defaults to 0)
- `...KP <n>` annotations on coordinate lines are stripped
- Multiple `..NØ` blocks per object append coordinates (Kulturminner pattern)
- `..REF :id1 :id2 :-id3` on FLATE objects (negative = reversed direction)
- `..STRENG "text"` on TEKST objects
- `.SLUTT` terminates the file

### Encoding detection

1. First-pass reads ~30 lines with `latin-1` (always safe for single-byte)
2. Extracts `..TEGNSETT` value
3. Maps to Python encoding via `sosi_koordsys.jsonc` `"tegnsett"` section:
   - `UTF-8` → `utf-8`
   - `ISO8859-1` → `latin-1`
   - `ANSI` → `cp1252`
   - `DOSN8` / `ND7` → `cp865`
4. Re-reads entire file with the detected encoding
5. Falls back to `utf-8` → `latin-1` if decode errors occur
6. Strips UTF-8 BOM (`\ufeff`) if present

### Coordinate handling

Raw SOSI coordinates are stored as `(N, E, H)` — northing, easting, height.
Scaling applies ENHET and ORIGO offset:

```text
N_m = N_raw × ENHET + origo_n
E_m = E_raw × ENHET + origo_e
H_m = H_raw × ENHET
```

Axis swap (N,E → X,Y) is done only in the exporter layer, not in the parser.

### FLATE topology resolution

FLATE objects contain `..REF` lists referencing KURVE and BUEP IDs:

```text
..REF :8460 :7232 :-5578 :9723
```

- Positive IDs: coordinates used in original order
- Negative IDs: coordinates reversed
- Junction points are de-duplicated
- Ring is closed if not already
- Missing references produce a warning and are skipped

### BUEP arc densification

BUEP objects carry 3 coordinate points (start, point-on-arc, end).
A circumcentre is computed from the 2D positions and the arc is densified
into `num_segments` evenly spaced points. Z is linearly interpolated.
Falls back to straight polyline if points are collinear.

## 2. KOORDSYS → EPSG Lookup

File: `sosi_koordsys.jsonc`

JSONC configuration mapping three categories:

### `"koordsys"` — horizontal CRS

Maps SOSI KOORDSYS code (string) to `{ "epsg": <int>, "name": <str> }`.

### `"vert_datum"` — vertical CRS

Maps VERT-DATUM string to `{ "epsg": <int>, "name": <str> }`.

### `"tegnsett"` — character encoding

Maps TEGNSETT string to Python encoding name.

## 3. General GeoPackage Exporter

Module: `sosi_to_gpkg.py`

### Main API

- `export_sosi_to_gpkg(sosi_path, output_gpkg_path, *, epsg, layers, objtype_filter, buep_segments) -> Dict`

### Output layers

| Layer    | Geometry     | Source objects      | Notes                          |
|----------|-------------|--------------------|---------------------------------|
| `punkt`  | PointZ       | `.PUNKT`           | First coordinate as point       |
| `kurve`  | LineStringZ  | `.KURVE` + `.BUEP` | BUEP arcs densified             |
| `flate`  | PolygonZ     | `.FLATE`           | Resolved from REF list          |
| `tekst`  | PointZ       | `.TEKST`           | First coordinate; `STRENG` column added |

### Feature attributes

Each feature carries:

- `SOSI_TYPE` — object type (PUNKT, KURVE, etc.)
- `SOSI_ID` — numeric object ID
- `SOSI_ENHET` — unit factor
- `OBJTYPE` — value of `..OBJTYPE`
- All `..KEY value` properties (sanitised names)
- All `...KEY value` properties with section prefix (e.g. `EGS_LEDNING_DIMENSJON`)

### Coordinate axis order

Parser stores (N, E, H). Exporter swaps to (E, N, H) for standard GIS X/Y order.

### CRS handling

- If `--epsg` is given, uses that directly
- Otherwise auto-detects from header `...KOORDSYS` via `sosi_koordsys.jsonc`
- Applied to all output layers

### CLI

```text
sosi_to_gpkg.py <sosi_file> <output_gpkg>
    [--epsg N]
    [--layers punkt,kurve,flate,tekst]
    [--objtype-filter TYPE1 TYPE2 ...]
    [--buep-segments N]
```

## 4. Pipe Domain Utilities

Module: `sosi_pipe_utils.py`

### Functions

- `pipe_get_property(obj, key)` — property lookup with EGS_LEDNING preference
- `pipe_require_float(obj, key)` — float property extraction with clear errors
- `pipe_dimension_mm(obj)` — returns DIMENSJON in mm
- `interpolated_z(coords, f_z, t_z)` — replaces Z values with linear interpolation
- `pipe_interpolated_coordinates(obj, enhet, origo_n, origo_e)` — full pipeline

### Z interpolation

```text
Z(d) = F_Z + (T_Z − F_Z) × (d / total_2d_length)
```

Where `d` is the cumulative 2D distance along the polyline.

## 5. Pipe KURVE Parser (legacy)

Module: `sosi_kurve_parser.py`

### Main API

- `parse_sosi_kurver(file_path, target_ids=None)`
  - Returns `(enhet, kurver_by_id, missing_ids)`
- `parse_curve_id_tokens(tokens)`
  - Parses mixed ID tokens (for example `10976`, `KURVE 10976`)

### Parsing model

- `.KURVE <id>:` starts a curve object
- `..KEY value` is top-level metadata in the object
- `...KEY value` is nested metadata under last `..` section
- `..NØH` / `..N�H` starts coordinate collection mode
- Coordinate rows are parsed as:
  - `X Y Z` or
  - `X Y` (then Z defaults to 0)

### Header handling

- Reads `...ENHET` in `.HODE`
- `ENHET` is mandatory
- Coordinate scaling:

```text
x_m = x_raw * ENHET
y_m = y_raw * ENHET
z_m = z_raw * ENHET
```

### Encoding strategy

Input file is opened with fallback encodings in this order:

1. `utf-8`
2. `cp1252`
3. `latin-1`

## 6. Geometry preparation

Class: `SosiKurve`

- `scaled_coordinates(enhet)` returns ENHET-scaled raw points
- `interpolated_coordinates(enhet)` recomputes Z profile using:
  - `F_Z` as start elevation
  - `T_Z` as end elevation
  - linear interpolation by cumulative 2D chain length

If total 2D length is zero, all vertices are assigned `F_Z`.

## 7. IFC export

Module: `sosi_kurve_to_ifc.py`

### Main API

- `export_kurves_to_ifc(sosi_path, output_ifc_path, curve_ids, label_config)`

### IFC entities and structure

- Creates project/site context using existing project builder
- Creates one `IfcFacility` container for the export
- Creates one `IfcPipeSegment` per exported KURVE
- Creates one `IfcDistributionChamberElement` per manhole/drain PUNKT
- Geometry mode is swept disk (`IfcSweptDiskSolid`)
- XY axis swap is applied before LineString creation:

```text
(x, y, z) -> (y, x, z)
```

Diameter conversion:

```text
diameter_m = DIMENSJON_mm / 1000
radius_m   = DIMENSJON_mm / 2000
```

### Property sets

Each pipe gets one `IfcPropertySet` named:

- `Pset_SOSI_KURVE`

Properties include:

- Flattened top-level SOSI keys (`OBJTYPE`, `GUID`, etc.)
- Flattened nested keys from section namespaces (for example `EGS_LEDNING_DIMENSJON`)
- Convenience metadata (`KURVE_ID`, `PIPE_DIAMETER_MM`, `PIPE_RADIUS_M`, `SOSI_ENHET`)

### Value typing

Exporter tries to map values to IFC simple types:

- `IfcBoolean`
- `IfcInteger` (only when inside 32-bit range)
- `IfcReal`
- fallback `IfcText`

Large integer-like values (for example long timestamps) are stored as `IfcText` to avoid IFC integer overflow.

### Text label generation

Optional 3D text plate labels can be generated alongside pipes and manholes.
Each label is an `IfcAnnotation` with a `SolidTextPlate` body (grey background,
pink SVG-quality characters) placed horizontally at the midpoint of the
corresponding element.

Activated by passing a `label_config` dict (or via `--labels` on the CLI).

#### `label_config` keys

| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `False` | Master switch; must be `True` to generate labels |
| `label_properties` | `list[str]` | `["SID"]` | SOSI property names whose values are joined as label text |
| `label_separator` | `str` | `" \| "` | Separator between multiple property values |
| `label_height_offset` | `float` | `1.5` | Metres above element midpoint Z |
| `label_text_height` | `float` | `0.5` | Character height in metres |
| `label_plate_color` | `tuple[int,int,int]` | `(128,128,128)` | Background RGB 0-255 |
| `label_text_color` | `tuple[int,int,int]` | `(252,61,181)` | Text RGB 0-255 |
| `label_plate_thickness` | `float` | `0.05` | Background plate thickness (m) |
| `label_text_extrusion` | `float` | `0.02` | Text extrusion depth above plate (m) |
| `label_padding` | `float` | `0.08` | Padding around text (m) |
| `label_width_factor` | `float` | `0.6` | Character width/height ratio |
| `label_text_direction` | `tuple[float,float,float]` | `(1,0,0)` | Left-to-right reading direction (IFC XYZ) |
| `label_character_data_path` | `str\|None` | `None` | Path to `character_paths.json` for SVG outlines |

#### Label placement

- **KURVE**: label placed at the geometric midpoint of the polyline (50 % cumulative 2D length), offset upward by `label_height_offset`.
- **PUNKT** (manhole/drain): label placed at the XY position of the PUNKT, at `TOPPLOKKH + label_height_offset`.

## 8. CLI

Script: `sosi_kurve_to_ifc.py`

### Positional arguments

| Argument | Description |
|---|---|
| `sosi_file` | Path to SOSI text file |
| `output_ifc` | Output IFC file path |

### Optional arguments

| Argument | Default | Description |
|---|---|---|
| `--ids ID …` | all KURVEs | Filter to these KURVE IDs |

### Label arguments (group `labels`)

| Argument | Default | Description |
|---|---|---|
| `--labels` | off | Enable label generation |
| `--label-properties PROP …` | `SID` | SOSI property names to use as label text |
| `--label-separator SEP` | `" \| "` | Separator between multiple property values |
| `--label-height-offset M` | `1.5` | Metres above element midpoint |
| `--label-text-height M` | `0.5` | Character height in metres |
| `--label-plate-color R G B` | `128 128 128` | Background colour (RGB 0-255) |
| `--label-text-color R G B` | `252 61 181` | Text colour (RGB 0-255) |
| `--label-width-factor F` | `0.6` | Character width/height ratio |
| `--label-text-direction DX DY DZ` | `1 0 0` | Left-to-right reading direction |
| `--label-char-data PATH` | none | `character_paths.json` for SVG outlines |

### Examples

Export all pipes (no ID filter):

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_pipes.ifc
```

Export selected pipes:

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_selected.ifc ^
  --ids 10976 9966 8715 7474
```

Export with SID labels (default appearance):

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_labeled.ifc ^
  --labels
```

Export with custom label properties and appearance:

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_labeled.ifc ^
  --labels ^
  --label-properties SID OBJTYPE ^
  --label-separator " / " ^
  --label-height-offset 2.0 ^
  --label-text-height 0.8 ^
  --label-plate-color 30 30 30 ^
  --label-text-color 255 255 255 ^
  --label-text-direction 0 1 0 ^
  --label-char-data character_paths.json
```

## 9. Validation and tests

Test files:

- `tests/test_sosi_kurve_parser.py`
- `tests/test_sosi_kurve_to_ifc.py`

Covered behavior:

- ENHET parsing and scaling
- ID filtering and missing ID reporting
- Z interpolation logic
- IFC export with `IfcPipeSegment`
- Presence of `Pset_SOSI_KURVE`

## 10. GeoPackage exporter

Module: `sosi_kurve_to_gpkg.py`

### Main API

- `export_kurves_to_gpkg(sosi_path, output_gpkg_path, curve_ids, ...)`

### Output layers

- `pipe_centerlines_3d`: LineStringZ centerlines
- `pipe_mesh_3d`: MultiPolygonZ pipe meshes (triangle faces)

Each exported feature carries flattened SOSI attributes plus:

- `KURVE_ID`
- `PIPE_DIAMETER_MM`
- `PIPE_RADIUS_M`
- `SOSI_ENHET`

### Mesh generation approach

- Build a local orthonormal frame at each vertex from the path tangent
- Generate a circular ring (`mesh_sides` segments) with radius from `DIMENSJON`
- Connect consecutive rings as quads split into triangles
- Add start/end caps as triangle fans
- Store triangles as MultiPolygonZ geometry

### CLI example

```powershell
c:/Users/eor/OneDrive - Multiconsult/Documents/GitHub/gpkg2ifc/venv/Scripts/python.exe \
  sosidirect2ifc/sosi_kurve_to_gpkg.py \
  sosidirect2ifc/KabelkartVAgva.sos \
  output/sosi_selected_kurver.gpkg \
  --ids 10976 9966 8715 7474 \
  --mesh-sides 16
```

## 11. Raster exporter

Module: `sosi_kurve_to_raster.py`

### Main API

- `export_kurves_to_raster(sosi_path, output_tif_path, curve_ids, ...)`

### Purpose

Creates a GeoTIFF for profile tools that only read raster data.
Each line segment is buffered and burned into raster cells to represent
pipe width, not just a single-pixel centerline.

### Width and values

- Base width is derived from `DIMENSJON` (diameter)
- Burn corridor width is scaled with `--width-factor`
- Elevation value per segment is configurable via `--value-mode`:
  - `center`
  - `top`
  - `bottom`

### CLI example

```powershell
c:/Users/eor/OneDrive - Multiconsult/Documents/GitHub/gpkg2ifc/venv/Scripts/python.exe \
  sosidirect2ifc/sosi_kurve_to_raster.py \
  sosidirect2ifc/KabelkartVAgva.sos \
  output/sosi_selected_kurver_center.tif \
  --ids 10976 9966 8715 7474 \
  --pixel-size 0.25 \
  --width-factor 1.0 \
  --value-mode center
```

## 12. IFC top-surface raster exporter

Module: `ifc_top_to_raster.py`

### Purpose

Creates a top-surface elevation raster directly from IFC solids by:

1. Tessellating IFC product geometry to triangles (world coordinates)
2. Projecting triangles to XY
3. Writing max Z per raster cell where triangles cover the pixel center

This is useful when source is already IFC (for example `FM_EL_Rørpakke.ifc`) and
profile tools require raster input.

The exporter supports both envelopes via `--surface-mode`:

- `top` (default): highest envelope using upward-facing faces
- `bottom`: lowest envelope using downward-facing faces
- `both`: writes both envelopes in one run

### CLI example

```powershell
c:/Users/eor/OneDrive - Multiconsult/Documents/GitHub/gpkg2ifc/venv/Scripts/python.exe \
  sosidirect2ifc/ifc_top_to_raster.py \
  sosidirect2ifc/FM_EL_Rørpakke.ifc \
  output/FM_EL_Rorpakke_top.tif \
  --pixel-size 0.25
```

Both envelopes in one run:

```powershell
c:/Users/eor/OneDrive - Multiconsult/Documents/GitHub/gpkg2ifc/venv/Scripts/python.exe \
  sosidirect2ifc/ifc_top_to_raster.py \
  sosidirect2ifc/FM_EL_Rørpakke.ifc \
  output/FM_EL_Rorpakke.tif \
  --pixel-size 0.25 \
  --surface-mode both
```

`both` mode treats the provided output as a base name and writes:

- `*_top.tif`
- `*_bottom.tif`

Optional filters:

- `--include-entity IfcFlowSegment`
- `--include-entity IfcBuildingElementProxy`
