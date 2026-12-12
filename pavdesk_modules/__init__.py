"""Optional module assembly for PavDesk."""
from .assembly import Assembly, Contribution, Event
from .loader import load_modules

__all__ = ["Assembly", "Contribution", "Event", "load_modules"]
