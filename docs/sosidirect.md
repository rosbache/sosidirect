# sosidirect2ifc Technical Docs

This document describes parser and exporter behavior implemented in this folder.

## 1. General SOSI Parser

Module: `sosi_parser.py`

### Main API

- `parse_sosi_file(file_path, *, koordsys_jsonc=None) -> SosiFile`
  - Parses the entire SOSI file and returns a `SosiFile` containing a `SosiHeader` and all geometry objects.
- `load_koordsys_map(jsonc_path=None) -> Dict`
  - Loads the KOORDSYS → EPSG lookup from `sosi_koordsys.jsonc`.
- `resolve_flate_geometry(flate, all_objects, enhet, origo_n, origo_e, *, buep_segments=16) -> Optional[List[Tuple]]`
  - Builds the closed outer ring from a FLATE's REF list by concatenating referenced KURVE/BUEP coordinates.
- `resolve_flate_rings(flate, all_objects, enhet, origo_n, origo_e, *, buep_segments=16) -> (outer, holes)`
  - As above, plus one closed ring per island (hole).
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
| `refs`            | `List[int]`                       | Signed REF IDs of the FLATE outer boundary (negative = reversed) |
| `islands`         | `List[List[int]]`                 | Signed REF IDs per island (hole), from `(:a :b)` groups |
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
..REF :8460 :7232 :-5578 :9723 (:120 :-121) (:130)
```

- IDs in parentheses form an island (hole); a group may continue on the
  next line. They are stored in `SosiObject.islands`, the outer boundary in
  `SosiObject.refs`.
- Referenced BUEP arcs are densified (`buep_segments`)
- Closed loops inside the outer REF chain (holes listed without
  parentheses by some producers) are split off: the largest loop is the
  outer ring, the others are holes (`resolve_flate_rings`).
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

- `export_sosi_to_gpkg(sosi_path, output_gpkg_path, *, epsg, target_epsg, layers,
  objtype_filter, buep_segments, recursive, split_by, dedupe_by) -> Dict`
- `find_sosi_inputs(paths, *, recursive, extract_dir) -> List[SosiInput]`

`sosi_path` is a SOSI file, a folder, a `.zip` archive, or a list of these.
In folders and zip archives only `.sos` / `.sosi` files are read (sub-folders
only with `recursive=True`); a file named directly is always read.

### Several input files

Every file is parsed and turned into geometry on its own: object IDs, FLATE
`REF`s, `ENHET`, `ORIGO-NØ` and `TEGNSETT` all belong to one file. The
results are then merged:

- **CRS.** The output CRS is `target_epsg`, or else the CRS of the first input
  that has one. Inputs in another CRS are reprojected (Z is kept). Inputs with
  no usable `KOORDSYS` are assumed to be in the output CRS. `epsg` overrides
  the source CRS of *all* inputs (for a missing or wrong `KOORDSYS`).
- **Duplicates.** With `dedupe_by` (FKB: `IDENT_LOKALID`), a value that occurs
  in several files keeps only the first file's features. Several features
  with one value inside a single file (one object split into parts) all stay.
  Features without a value are never removed; in FKB that includes the
  `Flateavgrensning` boundary curves, which have no `LOKALID`.
- **Errors.** A file that cannot be read is listed in `failed_files` and the
  export carries on with the others. A path that does not exist raises
  `FileNotFoundError`.

### Output layers

| `split_by`  | Layer names                          | Example                  |
|-------------|--------------------------------------|--------------------------|
| *None*      | `punkt`, `kurve`, `flate`, `tekst`   | `flate`                  |
| `"objtype"` | `<OBJTYPE>_<geometry>`               | `Bygning_flate`          |
| `"file"`    | `<file name>_<geometry>`             | `32-1-506-213-30_kurve`  |

| Geometry | Type                          | Source objects      | Notes                          |
|----------|-------------------------------|--------------------|---------------------------------|
| `punkt`  | PointZ                        | `.PUNKT`           | First coordinate as point       |
| `kurve`  | LineStringZ                   | `.KURVE` + `.BUEP` | BUEP arcs densified             |
| `flate`  | PolygonZ (MultiPolygonZ)      | `.FLATE`           | Outer boundary and islands from `REF`; BUEP parts densified |
| `tekst`  | PointZ                        | `.TEKST`           | First coordinate; `STRENG` column added |

An invalid polygon (for example a self-intersecting boundary) is repaired with
`shapely.make_valid`; when that splits it, the feature becomes a
MultiPolygon. Repaired features are listed in `repaired_polygons`.

### Feature attributes

Each feature carries:

- `SOSI_TYPE` — object type (PUNKT, KURVE, etc.)
- `SOSI_ID` — numeric object ID (unique only inside one file)
- `SOURCE_FILE` — the input it came from (`tile.sos`, `sub/tile.sos`,
  `fkb.zip/tile.sos`); repeated names are made unique
- `SOSI_KEY` — `<SOURCE_FILE>#<SOSI_ID>`, unique over all inputs
- `SOSI_ENHET` — unit factor
- `OBJTYPE` — value of `..OBJTYPE`
- All `..KEY value` properties (sanitised names)
- All `...KEY value` properties with section prefix (e.g. `IDENT_LOKALID`)

Each property column gets one type from all of its values in the output
layer: boolean, integer or float only if every value fits, otherwise text.
Numbers with leading zeros (`0301`) are text, so codes keep their zeros.
Empty values are null.

### Heights from an attribute

`objtype_z_property` (CLI `--z-property OBJTYPE=PROPERTY`, repeatable) sets
the Z of every vertex of PUNKT, KURVE, BUEP and TEKST objects of an OBJTYPE
from one of their properties. The default `{"Høydekurve": "HØYDE"}` gives
contour lines (`..NØ` without heights) their height; `--no-z-property`
turns it off.

### Coordinate axis order

Parser stores (N, E, H). Exporter swaps to (E, N, H) for standard GIS X/Y order.

### CLI

```text
python -m sosidirect.sosi_to_gpkg <inputs ...> <output_gpkg>
python -m sosidirect.sosi_to_gpkg <inputs ...> -o <output_gpkg>
    [-r | --recursive]
    [--epsg N]                    source CRS for all inputs
    [--target-epsg N]             output CRS
    [--layers punkt,kurve,flate,tekst]
    [--objtype-filter TYPE1 TYPE2 ...]
    [--split-by objtype|file]
    [--dedupe-by COLUMN]
    [--z-property OBJTYPE=PROPERTY ...] [--no-z-property]
    [--buep-segments N]
```

Exit code 1 when no input file could be read, otherwise 0.
