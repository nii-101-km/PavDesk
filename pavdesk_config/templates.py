"""Named profiles with atomic, private JSON persistence."""
from copy import deepcopy
import json
import os
from pathlib import Path
from threading import RLock


class ConfigError(ValueError):
    """A validation message suitable for the local UI."""


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 or not value.isprintable():
        raise ConfigError("Enter a template name of 1–80 printable characters.")
    return value.strip()


class Templates:
    def __init__(self, directory, validate, *, on_load=None):
        self._lock = RLock()
        self._validate = validate
        self._path = None
        self._items = {}
        if directory is not None:
            root = Path(directory)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._path = root / "templates.json"
            if self._path.exists():
                data = json.loads(self._path.read_text(encoding="utf-8"))
                if type(data) is not dict:
                    raise ConfigError("Invalid templates file.")
                check = on_load or validate
                self._items = {_name(k): check(v) for k, v in data.items()}

    def list(self):
        with self._lock:
            return deepcopy(self._items)

    def save(self, name, profile, *, replace=False):
        with self._lock:
            name = _name(name)
            if name in self._items and replace is not True:
                raise ConfigError("Name already in use. Select the template to update it.")
            self._write({**self._items, name: self._validate(profile)})

    def delete(self, name):
        with self._lock:
            name = _name(name)
            items = self._items.copy()
            if items.pop(name, None) is None:
                raise ConfigError("Template no longer exists.")
            self._write(items)

    def _write(self, items):
        if self._path:
            temporary = self._path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(items, handle, ensure_ascii=False, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self._path)
        self._items = items
