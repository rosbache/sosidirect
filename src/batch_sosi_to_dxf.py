"""Batch convert all SOSI files in a folder to DXF.

Usage::

    python -m src.batch_sosi_to_dxf "C:/path/to/folder"
    python -m src.batch_sosi_to_dxf "C:/path/to/folder" --output "C:/path/to/output"
    python -m src.batch_sosi_to_dxf "C:/path/to/folder" --output "C:/path/to/output" --koordsys 25832
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional

# Ensure the project root is on the path when run as a script.
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.sosi_to_dxf import sosi_to_dxf


def batch_sosi_to_dxf(
    input_folder: Path,
    output_folder: Optional[Path] = None,
    koordsys: Optional[int] = None,
) -> None:
    sos_files = sorted(input_folder.glob("*.sos")) + sorted(input_folder.glob("*.SOS"))
    if not sos_files:
        logging.warning("No .sos files found in %s", input_folder)
        return

    if output_folder is None:
        output_folder = input_folder
    output_folder.mkdir(parents=True, exist_ok=True)

    ok = 0
    failed = 0
    for sos_file in sos_files:
        out_file = output_folder / sos_file.with_suffix(".dxf").name
        logging.info("Converting %s -> %s", sos_file.name, out_file.name)
        try:
            sosi_to_dxf(sos_file, out_file, koordsys)
            ok += 1
        except Exception as exc:
            logging.error("Failed to convert %s: %s", sos_file.name, exc)
            failed += 1

    logging.info("Done: %d converted, %d failed.", ok, failed)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Batch convert all SOSI files in a folder to DXF."
    )
    parser.add_argument("input", help="Folder containing .sos files")
    parser.add_argument(
        "--output",
        help="Output folder for .dxf files (default: same as input folder)",
        default=None,
    )
    parser.add_argument(
        "--koordsys",
        type=int,
        default=None,
        help="Override KOORDSYS code (e.g. 25832 for UTM32N)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable debug logging"
    )
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    input_folder = Path(args.input)
    if not input_folder.is_dir():
        logging.error("Input path is not a directory: %s", input_folder)
        sys.exit(1)

    output_folder = Path(args.output) if args.output else None

    batch_sosi_to_dxf(input_folder, output_folder, args.koordsys)


if __name__ == "__main__":
    main()
