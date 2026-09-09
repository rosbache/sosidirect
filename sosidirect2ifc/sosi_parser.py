"""Shim: forward all names from the canonical src/sosi_parser module."""
import importlib.util, os, sys

_src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
_path = os.path.join(_src, "sosi_parser.py")

if "sosi_parser" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("sosi_parser", _path)
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["sosi_parser"] = _mod
    _spec.loader.exec_module(_mod)

from sosi_parser import *  # noqa: F401, F403
from sosi_parser import (  # noqa: F401
    SosiFile,
    SosiHeader,
    SosiObject,
    densify_buep,
    load_koordsys_map,
    parse_sosi_file,
    resolve_flate_geometry,
)
