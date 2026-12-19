"""KiranaCredit production micro-lending platform."""

from .app import create_app
from .config import Settings

__all__ = ["Settings", "create_app"]
