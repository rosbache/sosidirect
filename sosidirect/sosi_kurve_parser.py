"""Shim: forward all names from the canonical src/sosi_kurve_parser module."""
import importlib.util, os, sys

_src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
_path = os.path.join(_src, "sosi_kurve_parser.py")

if "sosi_kurve_parser" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("sosi_kurve_parser", _path)
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["sosi_kurve_parser"] = _mod
    _spec.loader.exec_module(_mod)

from sosi_kurve_parser import *  # noqa: F401, F403
from sosi_kurve_parser import SosiKurve, parse_curve_id_tokens, parse_sosi_kurver  # noqa: F401
