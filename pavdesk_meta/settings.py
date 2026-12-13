"""Local generation settings shared by the system conversation and its scheduler."""
from copy import copy
import json
import os

from pavdesk_memory.budget import Budget
from pavlusha_core.adapters import ChatProvider


OPTIONAL_TOOLS = ("web_get", "list_directory", "read_file", "find_text", "write_file",
                  "replace_text", "shell", "shell_gpu", "device_shell")


class SettingsError(ValueError):
    pass


def defaults():
    def generation():
        return dict(effort="low", max_tokens=2048, timeout=120)
    return dict(chat=generation(), sleep=dict(generation(), steps=8, characters=6000),
                budget=Budget().limits, tools=dict.fromkeys(OPTIONAL_TOOLS, False))


def validate(value):
    expected = defaults()
    if (not isinstance(value, dict) or value.keys() != expected.keys()
            or any(not isinstance(value[k], dict) or value[k].keys() != fields.keys()
                   for k, fields in expected.items())):
        raise SettingsError("Invalid MetaPavlusha settings.")
    if any(type(enabled) is not bool for enabled in value["tools"].values()):
        raise SettingsError("Tool permissions must be on or off.")
    for mode in ("chat", "sleep"):
        fields = value[mode]
        if fields["effort"] not in ("default", "none", "low", "medium", "high"):
            raise SettingsError("Unknown reasoning effort.")
        for name, limit in (("timeout", 3600), ("max_tokens", 1048576),
                            ("steps", 256), ("characters", 1048576)):
            if name in fields and (type(fields[name]) is not int or not 1 <= fields[name] <= limit):
                raise SettingsError(f"Set {name} between 1 and {limit}.")
    try:
        Budget(**value["budget"])
    except ValueError as exc:
        raise SettingsError(str(exc)) from exc
    return value


def load(directory, budget):
    path = directory / "settings.json" if directory else None
    value = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else defaults()
    if isinstance(value, dict) and "tools" not in value:
        value["tools"] = defaults()["tools"]
    validate(value)
    if budget:
        value["budget"].update(budget)
    return validate(value)


def save(directory, value):
    if directory:
        tmp = directory / "settings.tmp"
        with tmp.open("w", encoding="utf-8") as file:
            json.dump(value, file)
            file.flush()
            os.fsync(file.fileno())
        tmp.replace(directory / "settings.json")


def provider(backend, fields):
    if not isinstance(backend, ChatProvider):
        return backend
    model = copy(backend)
    model.max_tokens = fields["max_tokens"]
    model.timeout = fields["timeout"]
    model.generation_timeout = fields["timeout"]
    model.reasoning_effort = None if fields["effort"] == "default" else fields["effort"]
    return model
