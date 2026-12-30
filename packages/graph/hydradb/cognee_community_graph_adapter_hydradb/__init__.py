"""Cognee community graph adapter for HydraDB."""

from .hydradb_adapter import HydraDBAdapter
from .register import register

__version__ = "0.1.0"
__all__ = ["HydraDBAdapter", "register"]
