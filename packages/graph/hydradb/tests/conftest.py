"""Shared pytest setup: make packages/shared (contract_suite) importable."""

import pathlib
import sys

_tests = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_tests))
sys.path.insert(0, str(_tests.parents[2] / "shared"))
