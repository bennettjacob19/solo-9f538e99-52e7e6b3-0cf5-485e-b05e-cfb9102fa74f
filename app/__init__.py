"""崩溃转储归档台应用包。"""
from __future__ import annotations

from .config import Settings
from .server import create_app

__all__ = ["Settings", "create_app"]
__version__ = "1.0.0"
