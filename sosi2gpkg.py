"""Convert all SOSI files in a folder to GeoPackage.

Every SOSI file is written with the general exporter to ``<output>/<name>.gpkg``
(layers ``punkt``, ``kurve``, ``flate``, ``tekst``).  Files with water/sewer
(VA) objects - pipes, manholes, gullies - are also written with the VA
exporter to ``<output>/<name>_va.gpkg``: 3D pipes with heights from
F_Z / T_Z, manholes, and the pipe network.

Usage::

    python sosi2gpkg.py                          # input/ -> output/
    python sosi2gpkg.py D:/data/sosi -o D:/data/gpkg -r
    python sosi2gpkg.py a.sos b.sos fkb.zip -o out/
    python sosi2gpkg.py tiles/ --merge fkb.gpkg --dedupe-by IDENT_LOKALID
    python sosi2gpkg.py input/ --va never         # general export only
    python sosi2gpkg.py input/ --va only          # VA export only, VA files only

Inputs can be SOSI files, folders and .zip archives.  A file that fails is
reported and the others are still converted (exit code 1 if any failed).
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sosidirect.sosi_parser import parse_sosi_file  # noqa: E402
from sosidirect.sosi_to_gpkg import (  # noqa: E402
    SPLIT_MODES,
    SosiInput,
    export_sosi_to_gpkg,
    find_sosi_inputs,
)
from sosidirect.va_sosi_to_gpkg import (  # noqa: E402
    _KUM_TYPES,
    _PIPE_TYPES,
    _SLUK_TYPES,
    export_va_sosi_to_gpkg,
)

VA_OBJTYPES = {t.upper() for t in (*_PIPE_TYPES, *_KUM_TYPES, *_SLUK_TYPES)}


def has_va_objects(path: str) -> bool:
    """True if the file has any pipe, manhole or gully object."""
    sosi = parse_sosi_file(path)
    return any(o.objtype and o.objtype.upper() in VA_OBJTYPES for o in sosi.objects.values())


def output_stem(src: SosiInput) -> str:
    """File-name-safe stem from the (unique) input name, e.g. ``sub/a.sos`` -> ``sub_a``."""
    name = re.sub(r"\.(sosi?|SOSI?)$", "", src.name)
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_") or "sosi"


def run(args: argparse.Namespace) -> int:
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    common = dict(epsg=args.epsg, buep_segments=args.buep_segments)
    failed: Dict[str, str] = {}
    lines: List[str] = []

    with tempfile.TemporaryDirectory(prefix="sosi2gpkg_") as tmp:
        inputs = find_sosi_inputs(args.inputs, recursive=args.recursive, extract_dir=tmp)
        if not inputs:
            print("No SOSI files found.")
            return 1
        print(f"{len(inputs)} SOSI file(s) -> {out_dir}")

        # --- general export -------------------------------------------------
        general = dict(
            common,
            target_epsg=args.target_epsg,
            split_by=args.split_by,
            dedupe_by=args.dedupe_by,
        )
        if args.va != "only":
            if args.merge:
                target = out_dir / args.merge
                t0 = time.time()
                summary = export_sosi_to_gpkg([s.path for s in inputs], target, **general)
                failed.update(summary["failed_files"])
                n = sum(summary["counts"].values())
                lines.append(f"  merged    {target.name}: {n} features in "
                             f"{len(summary['layers'])} layers ({time.time() - t0:.1f}s)")
                if summary["duplicates_removed"]:
                    lines.append(f"            duplicates removed: "
                                 f"{sum(summary['duplicates_removed'].values())}")
            else:
                for src in inputs:
                    target = out_dir / f"{output_stem(src)}.gpkg"
                    try:
                        summary = export_sosi_to_gpkg(src.path, target, **general)
                    except Exception as exc:  # keep going with the other files
                        failed[src.name] = f"{type(exc).__name__}: {exc}"
                        continue
                    if summary["failed_files"]:
                        failed[src.name] = next(iter(summary["failed_files"].values()))
                        continue
                    counts = ", ".join(f"{k} {v}" for k, v in summary["counts"].items()) or "empty"
                    lines.append(f"  general   {target.name}: {counts}")

        # --- VA export --------------------------------------------------------
        if args.va != "never":
            for src in inputs:
                try:
                    if args.va != "always" and not has_va_objects(src.path):
                        continue
                    target = out_dir / f"{output_stem(src)}_va.gpkg"
                    summary = export_va_sosi_to_gpkg(src.path, str(target), **common)
                except Exception as exc:
                    failed[f"{src.name} (VA)"] = f"{type(exc).__name__}: {exc}"
                    continue
                counts = ", ".join(f"{k} {v}" for k, v in summary["counts"].items()) or "empty"
                lines.append(f"  VA        {target.name}: {counts}")
                if summary.get("z_suspect_count"):
                    lines.append(f"            {summary['z_suspect_count']} pipe(s) flagged Z_SUSPECT")

    print("\n".join(lines) if lines else "  nothing written")
    if failed:
        print(f"Failed ({len(failed)}):")
        for name, reason in failed.items():
            print(f"  {name}: {reason}")
        return 1
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert SOSI files to GeoPackage (general export for every "
                    "file, VA export for files with pipes/manholes).",
        epilog=__doc__.split("Usage::", 1)[1].split("Inputs can", 1)[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("inputs", nargs="*", default=[str(ROOT / "input")],
                        help="SOSI files, folders or .zip archives (default: input/)")
    parser.add_argument("-o", "--output", default=str(ROOT / "output"),
                        help="Output folder (default: output/)")
    parser.add_argument("-r", "--recursive", action="store_true",
                        help="Also read SOSI files in sub-folders")
    parser.add_argument("--va", choices=("auto", "always", "never", "only"), default="auto",
                        help="VA export: auto = files with VA objects (default), always = "
                             "every file, never = none, only = VA export only")
    parser.add_argument("--merge", metavar="NAME.gpkg", default=None,
                        help="Write the general export of all files into one GeoPackage")
    parser.add_argument("--split-by", choices=SPLIT_MODES, default=None,
                        help="General export: one layer per OBJTYPE or per input file")
    parser.add_argument("--dedupe-by", metavar="COLUMN", default=None,
                        help="General export with --merge: drop objects repeated in "
                             "later files (FKB: IDENT_LOKALID)")
    parser.add_argument("--epsg", type=int, default=None,
                        help="Source CRS for all inputs, overriding KOORDSYS")
    parser.add_argument("--target-epsg", type=int, default=None,
                        help="General export: output CRS (inputs are reprojected)")
    parser.add_argument("--buep-segments", type=int, default=16,
                        help="Segments per BUEP arc (default: 16)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show warnings from the parser")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.verbose else logging.ERROR,
                        format="%(levelname)s: %(message)s")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
