"""Copy the SOSI modules from the gpkg2ifc repo into ``sosidirect/``.

The SOSI parser and the GeoPackage exporters are maintained in gpkg2ifc
(``src/gpkg2ifc/sosidirect``).  This repo keeps a copy so it runs without
installing gpkg2ifc (and its IFC dependencies).  Do not edit the copies in
``sosidirect/``; change them in gpkg2ifc and run this script again::

    python sync_sosidirect.py                       # gpkg2ifc next to this repo
    python sync_sosidirect.py --source C:/path/to/gpkg2ifc
    python sync_sosidirect.py --check               # exit 1 if out of date
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "sosidirect"

# file in gpkg2ifc/src/gpkg2ifc  ->  file in this repo
FILES = {
    "sosidirect/sosi_parser.py": "sosidirect/sosi_parser.py",
    "sosidirect/sosi_to_gpkg.py": "sosidirect/sosi_to_gpkg.py",
    "sosidirect/va_sosi_to_gpkg.py": "sosidirect/va_sosi_to_gpkg.py",
    "sosidirect/pipe_z.py": "sosidirect/pipe_z.py",
    "sosidirect/va_network.py": "sosidirect/va_network.py",
    "sosidirect/sosi_koordsys.jsonc": "sosidirect/sosi_koordsys.jsonc",
    "network_topology.py": "sosidirect/network_topology.py",
    "sosidirect/DOCS.md": "docs/sosidirect.md",
}

# Import paths are rewritten so the copies only depend on each other.
REWRITES = [
    ("gpkg2ifc.sosidirect.", "sosidirect."),
    ("gpkg2ifc.network_topology", "sosidirect.network_topology"),
]


def _source_version(source: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(source), *args], capture_output=True, text=True, check=True
        ).stdout.strip()
    try:
        commit = git("rev-parse", "--short", "HEAD")
        dirty = bool(git("status", "--porcelain", "--", "src/gpkg2ifc/sosidirect",
                         "src/gpkg2ifc/network_topology.py"))
    except (OSError, subprocess.CalledProcessError):
        return "unknown version"
    return f"commit {commit}" + (" + uncommitted changes" if dirty else "")


def _render(src: Path, version: str) -> str:
    text = src.read_text(encoding="utf-8")
    for old, new in REWRITES:
        text = text.replace(old, new)
    if src.suffix == ".py":
        note = (f"# Copied from gpkg2ifc ({version}) by sync_sosidirect.py - "
                "do not edit here.\n")
        text = note + text
    return text


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=ROOT.parent / "gpkg2ifc",
                        help="gpkg2ifc repo (default: next to this repo)")
    parser.add_argument("--check", action="store_true",
                        help="Only report whether the copies differ from the source")
    args = parser.parse_args(argv)

    package = args.source / "src" / "gpkg2ifc"
    if not package.is_dir():
        parser.error(f"gpkg2ifc package not found at {package}")
    version = _source_version(args.source)

    TARGET.mkdir(exist_ok=True)
    changed = []
    for rel, name in FILES.items():
        new = _render(package / rel, version)
        dest = ROOT / name
        old = dest.read_text(encoding="utf-8") if dest.exists() else None
        # The version note alone does not count as a change (but is refreshed).
        strip = lambda t: t.split("\n", 1)[1] if t and t.startswith("# Copied from") else t
        if old is None or strip(old) != strip(new):
            changed.append(name)
        if old != new and not args.check:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(new, encoding="utf-8", newline="\n")
    init = TARGET / "__init__.py"
    if not args.check and not init.exists():
        init.write_text('"""SOSI parser and GeoPackage exporters (copied from gpkg2ifc)."""\n',
                        encoding="utf-8")

    if args.check:
        print("out of date: " + ", ".join(changed) if changed else "up to date")
        return 1 if changed else 0
    print(f"Synced from gpkg2ifc ({version}): "
          + (", ".join(changed) if changed else "no changes"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
