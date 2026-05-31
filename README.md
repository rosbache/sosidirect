# sosidirect2ifc

Tools for parsing SOSI text files and exporting to IFC, GeoPackage, and GeoTIFF.

## What this does

### General SOSI parser

- Reads any SOSI text file with dot hierarchy (`.`, `..`, `...`)
- Parses the full `.HODE` header: `TEGNSETT`, `KOORDSYS`, `ENHET`, `VERT-DATUM`, `SOSI-VERSJON`, `SOSI-NIVÅ`, `KVALITET`, `ORIGO-NØ`, `OMRÅDE`
- Detects file encoding from `..TEGNSETT` (UTF-8, ISO8859-1, ANSI, etc.)
- Handles UTF-8 BOM
- Parses all geometry object types:
  - `.PUNKT` — point features (manholes, boundary points, buildings, …)
  - `.KURVE` — line features (pipes, boundary segments, …)
  - `.BUEP` — circular arc features (3-point arcs densified to polylines)
  - `.FLATE` — polygon features resolved from `..REF` lists referencing KURVE/BUEP objects
  - `.TEKST` — text label features with `..STRENG` content
- Supports coordinate variants: `..NØH` (3D), `..NØ` (2D), `..NOH`, `..NO`
- Strips `...KP` (knekkpunkt) annotations on coordinate lines
- Handles multiple `..NØ` blocks within a single object (appends coordinates)
- Auto-detects EPSG CRS from `...KOORDSYS` via `sosi_koordsys.jsonc` lookup

### Pipe-domain utilities

- Reads VA infrastructure KURVE objects with `EGS_LEDNING` nested properties
- Interpolates Z linearly from `F_Z` to `T_Z` along cumulative 2D chain length
- Extracts `DIMENSJON` (mm) as pipe diameter
- Creates `IfcPipeSegment` geometry as swept-disk solids

## Files

### General parser and exporter

- `sosi_parser.py` — General-purpose SOSI parser (`SosiHeader`, `SosiObject`, `SosiFile`)
- `sosi_to_gpkg.py` — CLI exporter: SOSI → GeoPackage (PUNKT, KURVE, BUEP, FLATE, TEKST)
- `sosi_to_dxf.py` — CLI exporter: SOSI → DXF (PUNKT, KURVE, BUEP, FLATE with holes, TEKST)
- `gpkg_to_sosi.py` — CLI exporter: GeoPackage → SOSI (PUNKT, KURVE, FLATE; inverse of `sosi_to_gpkg`)
- `sosi_koordsys.jsonc` — KOORDSYS → EPSG lookup table (horizontal CRS, vertical datum, TEGNSETT encoding)
- `sosi_pipe_utils.py` — Pipe-domain Z-interpolation and DIMENSJON extraction

### Pipe-specific exporters (legacy, still functional)

- `sosi_kurve_parser.py` — SOSI KURVE-only parser (pipe VA data)
- `sosi_kurve_to_ifc.py` — CLI exporter to IFC (pipe segments)
- `sosi_kurve_to_gpkg.py` — CLI exporter to GeoPackage (centerline + MultiPolygonZ mesh)
- `sosi_kurve_to_raster.py` — CLI exporter to GeoTIFF with pipe width burn-in

### Other tools

- `ifc_top_to_raster.py` — CLI exporter to GeoTIFF from IFC solid top/bottom surface

## Quick start

### Export all geometry from any SOSI file to GeoPackage

```powershell
python sosidirect/sosi_to_gpkg.py ^
  sosidirect/Kulturminner.sos ^
  output/kulturminner.gpkg
```

CRS is auto-detected from the header KOORDSYS. Override with `--epsg`:

```powershell
python sosidirect/sosi_to_gpkg.py ^
  sosidirect/Matrikkeldata_Matrikkelkart.sos ^
  output/matrikkel.gpkg ^
  --epsg 25832
```

Filter by layer type:

```powershell
python sosidirect/sosi_to_gpkg.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/va_punkt.gpkg ^
  --layers punkt,kurve
```

Filter by OBJTYPE:

```powershell
python sosidirect/sosi_to_gpkg.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/va_kum.gpkg ^
  --objtype-filter Kum Sluk
```

### Export any SOSI file to DXF

Convert all geometry to a `.dxf` file. The DXF file uses the SOSI `..OBJTYPE`
value as the layer name for each object. Coordinates are swapped from SOSI
`(N, E, H)` order to DXF `(X=Easting, Y=Northing, Z=Height)`.

```powershell
python src/sosi_to_dxf.py input/Kulturminner.sos --output output/Kulturminner.dxf
```

Default output path (`.dxf` next to the input file):

```powershell
python src/sosi_to_dxf.py input/hofsfossveien_va.sos
```

Enable verbose logging:

```powershell
python src/sosi_to_dxf.py input/KabelkartVAgva.sos --output output/KabelkartVAgva.dxf --verbose
```

Geometry type mapping:

| SOSI type | DXF entity | Notes |
|-----------|------------|-------|
| `.PUNKT`  | `POINT` | 3D point |
| `.KURVE`  | `LWPOLYLINE` / `3DPOLYLINE` | 2D when all Z=0, else 3D |
| `.BUEP`   | `LWPOLYLINE` / `3DPOLYLINE` | Arc densified to polyline |
| `.FLATE`  | `HATCH` + `LWPOLYLINE` outline | Inner holes supported |
| `.TEKST`  | `TEXT` | Placed at first coordinate |

---

### Export a GeoPackage to SOSI

Write all layers from a GeoPackage to a single SOSI file:

```powershell
python sosidirect/gpkg_to_sosi.py ^
  input/FKB_AR5.gpkg ^
  output/FKB_AR5.sos
```

Export a single layer and derive `..OBJTYPE` from a column:

```powershell
python sosidirect/gpkg_to_sosi.py ^
  input/FKB_AR5.gpkg ^
  output/FKB_AR5.sos ^
  --layer ArealressursFlate ^
  --objtype-column OBJTYPE
```

Override the output CRS:

```powershell
python sosidirect/gpkg_to_sosi.py ^
  input/data.gpkg ^
  output/data.sos ^
  --epsg 25833 ^
  --koordsys 23
```

### Export selected pipe segments to IFC

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_selected_kurver.ifc ^
  --ids 10976 9966 8715 7474
```

The `--ids` argument also accepts tokens like `"KURVE 10976"`.

### Export pipe segments to IFC with text labels

Add `--labels` to generate 3D text plate labels at the midpoint of each pipe
and above each manhole. By default the label text is taken from the `SID`
property:

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_kurver_with_labels.ifc ^
  --labels
```

Choose one or more SOSI properties to include in the label text:

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_kurver_with_labels.ifc ^
  --labels ^
  --label-properties SID OBJTYPE ^
  --label-separator " / "
```

Customise appearance and placement:

```powershell
python sosidirect/sosi_kurve_to_ifc.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_kurver_with_labels.ifc ^
  --labels ^
  --label-properties SID ^
  --label-height-offset 2.0 ^
  --label-text-height 0.8 ^
  --label-plate-color 30 30 30 ^
  --label-text-color 255 255 255 ^
  --label-text-direction 0 1 0 ^
  --label-char-data character_paths.json
```

**Label options:**

| Option | Default | Description |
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

### Export pipe segments to GeoPackage with mesh

```powershell
python sosidirect/sosi_kurve_to_gpkg.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_selected_kurver.gpkg ^
  --ids 10976 9966 8715 7474 ^
  --mesh-sides 16
```

### Export pipe segments to raster

```powershell
python sosidirect/sosi_kurve_to_raster.py ^
  sosidirect/KabelkartVAgva.sos ^
  output/sosi_selected_kurver_center.tif ^
  --ids 10976 9966 8715 7474 ^
  --pixel-size 0.25 ^
  --value-mode center
```

### Export IFC solid surface to raster

```powershell
python sosidirect/ifc_top_to_raster.py ^
  sosidirect/FM_EL_Rørpakke.ifc ^
  output/FM_EL_Rorpakke_top.tif ^
  --pixel-size 0.25
```

Bottom-surface variant:

```powershell
python sosidirect/ifc_top_to_raster.py ^
  sosidirect/FM_EL_Rørpakke.ifc ^
  output/FM_EL_Rorpakke_bottom.tif ^
  --pixel-size 0.25 ^
  --surface-mode bottom
```

## KOORDSYS → EPSG mapping

The file `sosi_koordsys.jsonc` maps SOSI coordinate system codes to EPSG.
Common Norwegian systems included:

| KOORDSYS | EPSG  | Name                        |
|----------|-------|-----------------------------|
| 1–8      | 27391–27398 | NGO1948 Gauss-Krüger zones |
| 21       | 25831 | ETRS89 / UTM zone 31N      |
| 22       | 25832 | ETRS89 / UTM zone 32N      |
| 23       | 25833 | ETRS89 / UTM zone 33N      |
| 24       | 25834 | ETRS89 / UTM zone 34N      |
| 25       | 25835 | ETRS89 / UTM zone 35N      |

Vertical datums:

| VERT-DATUM | EPSG | Name          |
|------------|------|---------------|
| NN2000     | 5941 | NN2000 height |
| NN1954     | 5776 | NN1954 height |

Extend `sosi_koordsys.jsonc` to add more codes as needed.
```

Create both top and bottom rasters in one command:

```powershell
c:/Users/eor/OneDrive - Multiconsult/Documents/GitHub/gpkg2ifc/venv/Scripts/python.exe \
  sosidirect2ifc/ifc_top_to_raster.py \
  sosidirect2ifc/FM_EL_Rørpakke.ifc \
  output/FM_EL_Rorpakke.tif \
  --pixel-size 0.25 \
  --surface-mode both
```

When `--surface-mode both` is used, the output path is treated as a base name and
two files are written: `*_top.tif` and `*_bottom.tif`.

## Output behavior

- Only requested IDs are exported
- Missing IDs are reported in summary
- Invalid curves are skipped and listed in summary
- IFC output contains:
  - `IfcPipeSegment` elements
  - swept-disk body (`IfcSweptDiskSolid`)
  - one metadata pset per element (`Pset_SOSI_KURVE`)

GeoPackage output contains two layers:

- `pipe_centerlines_3d`: one 3D LineString per KURVE
- `pipe_mesh_3d`: one MultiPolygonZ triangle mesh per KURVE (closed pipe skin)

Raster output contains one band where pipe corridors are burned with configurable width.
Useful value modes:

- `center`: interpolated centerline elevation
- `top`: centerline + radius
- `bottom`: centerline - radius

## Unit conventions

- SOSI coordinates are multiplied by `ENHET`
- `DIMENSJON` is interpreted as diameter in millimeters
- IFC geometry uses meters
- Radius in IFC is computed as:

```text
radius_m = DIMENSJON_mm / 2000
```

## Z interpolation rule

Z is always recomputed from start/end profile values:

- start Z = `F_Z`
- end Z = `T_Z`
- internal vertex Z values in `NØH` are not used directly
- interpolation is linear by cumulative 2D distance along the curve

## Limitations

Current scope is focused on KURVE pipe export:

- No network topology/connection modeling between pipes
- No point/polygon SOSI object export in this module
- Requires `DIMENSJON`, `F_Z`, `T_Z`, and at least 2 coordinates per exported KURVE
