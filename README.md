# mc-sosi

Tools for SOSI files: SOSI → GeoPackage, SOSI → DXF, GeoPackage → SOSI, and a
small web app.

The SOSI parser and the GeoPackage exporters (`sosidirect/`) are copied from the
[gpkg2ifc](../gpkg2ifc) repo, where they are maintained and tested. Don't edit
them here: change them in gpkg2ifc and run `python sync_sosidirect.py`.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install geopandas pyogrio shapely pyproj ezdxf fastapi uvicorn jinja2 python-multipart
```

## SOSI → GeoPackage (all files)

`sosi2gpkg.py` converts every SOSI file in a folder:

- every file with the general exporter → `output/<name>.gpkg`
  (layers `punkt`, `kurve`, `flate`, `tekst`);
- files with water/sewer (VA) objects (pipes, manholes, gullies) also with the
  VA exporter → `output/<name>_va.gpkg` (3D pipes with heights from `F_Z` /
  `T_Z`, manholes, gullies and the pipe network).

```powershell
python sosi2gpkg.py                                   # input/ -> output/
python sosi2gpkg.py D:\data\sosi -o D:\data\gpkg -r   # with sub-folders
python sosi2gpkg.py a.sos b.sos fkb.zip -o out\       # files and zip archives
python sosi2gpkg.py input\ --va never                 # general export only
python sosi2gpkg.py input\ --va only                  # VA export only
```

Merge many files (for example FKB tiles) into one GeoPackage, one layer per
OBJTYPE, without the objects repeated where tiles overlap:

```powershell
python sosi2gpkg.py tiles\ --merge fkb.gpkg --split-by objtype --dedupe-by IDENT_LOKALID
```

Other options: `--epsg` (source CRS for all inputs, overriding KOORDSYS),
`--target-epsg` (output CRS; inputs in another CRS are reprojected),
`--buep-segments`, `-v` (show parser warnings). A file that fails is reported
and the others are still converted.

Single files with all options:

```powershell
python -m sosidirect.sosi_to_gpkg input\Kulturminner.sos output\kulturminner.gpkg
python -m sosidirect.va_sosi_to_gpkg input\KabelkartVAgva.sos output\va.gpkg
```

Contour lines (`Høydekurve`) get their Z from `..HØYDE`. Details on layers,
attributes, column types, holes and CRS handling: [docs/sosidirect.md](docs/sosidirect.md).

## SOSI → DXF

Each object goes to the DXF layer named after its `..OBJTYPE`; coordinates are
swapped from SOSI `(N, E, H)` to DXF `(X=E, Y=N, Z=H)`.

```powershell
python src/sosi_to_dxf.py input/Kulturminner.sos --output output/Kulturminner.dxf
python src/sosi_to_dxf.py input/hofsfossveien_va.sos          # .dxf next to the input
python -m src.batch_sosi_to_dxf input --output output         # every .sos in a folder
```

| SOSI type | DXF entity | Notes |
|-----------|------------|-------|
| `.PUNKT`  | `POINT` | 3D point |
| `.KURVE`  | `LWPOLYLINE` / `3DPOLYLINE` | 2D when all Z=0, else 3D |
| `.BUEP`   | `LWPOLYLINE` / `3DPOLYLINE` | Arc densified to polyline |
| `.FLATE`  | `HATCH` + `LWPOLYLINE` outline | Holes supported |
| `.TEKST`  | `TEXT` | Placed at first coordinate |

Details: [docs/DOCS.md](docs/DOCS.md).

## GeoPackage → SOSI

```powershell
python src/gpkg_to_sosi.py --gpkg input/FKB_AR5.gpkg --output output/FKB_AR5.sos
python src/gpkg_to_sosi.py --gpkg input/FKB_AR5.gpkg --output output/FKB_AR5.sos ^
  --layer ArealressursFlate --objtype-column OBJTYPE
python src/gpkg_to_sosi.py --gpkg input/data.gpkg --output output/data.sos --epsg 25833 --koordsys 23
```

## Web app

```powershell
python -m uvicorn src.web_app:app --reload
```

Upload a SOSI file, inspect the header and object counts, and download the
GeoPackage (general or VA export).

## Files

| Path | What |
|------|------|
| `sosi2gpkg.py` | Entry script: all SOSI files → GeoPackage (general + VA) |
| `sync_sosidirect.py` | Copies `sosidirect/` and `docs/sosidirect.md` from gpkg2ifc |
| `sosidirect/` | SOSI parser, general and VA GeoPackage exporters (copied, don't edit) |
| `src/sosi_to_dxf.py`, `src/batch_sosi_to_dxf.py` | SOSI → DXF |
| `src/gpkg_to_sosi.py`, `src/gpkg_reader.py` | GeoPackage → SOSI |
| `src/web_app.py`, `src/templates/` | Web app |

## KOORDSYS → EPSG

`sosidirect/sosi_koordsys.jsonc` maps SOSI coordinate systems to EPSG:

| KOORDSYS | EPSG  | Name                        |
|----------|-------|-----------------------------|
| 1–8      | 27391–27398 | NGO1948 Gauss-Krüger zones |
| 21–25    | 25831–25835 | ETRS89 / UTM zones 31N–35N |

Vertical datums: NN2000 (EPSG 5941), NN1954 (EPSG 5776). Add codes in gpkg2ifc
and sync.
