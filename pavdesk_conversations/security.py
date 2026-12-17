"""Global restrictions on the tools presented to each foreground agent."""
from copy import copy
import json
import os
from tempfile import NamedTemporaryFile

from pavdesk_config.catalog import CATALOG
from pavdesk_modules.sandbox import Sandbox

GROUPS = {
    "workspace": {tool for spec in CATALOG.values() if spec["workspace"] for tool in spec["tools"]},
    "browser": set(CATALOG["browser"]["tools"]),
    "memory": set(CATALOG["memory"]["tools"]),
}
META_GROUPS = {
    "history": {"history_list", "history_read", "history_search"},
    "notes": {"memory_create", "memory_update", "memory_move", "memory_link", "memory_archive",
              "memory_restore", "memory_delete", "memory_revert"},
    "publish": {"context_prepare", "context_validate", "context_commit"},
}


ANDROID_COMMANDS = set(CATALOG["android9"]["tools"]) - {"android_check", "android_logs", "android_stop"}
PROGRAM_TOOLS = ANDROID_COMMANDS | {"shell", "shell_gpu", "device_shell", "process_start", "execute_program",
                                   "delegate_agent", "gui_start", "gui_act", "browser_evaluate"}
NETWORK_TOOLS = (ANDROID_COMMANDS - {"android_build_check"}) | {"web_get", "gui_act", "browser_evaluate", "ask_expert"}
META_DEFAULT = Sandbox(mode="selected", gpu=False, programs=False)


def validate(settings):
    if (type(settings) is not dict or settings.keys() != GROUPS.keys() | META_GROUPS.keys()
            or any(type(value) is not bool for value in settings.values())):
        raise ValueError("Invalid security settings")
    return settings.copy()


def allows(policy, workspace, tool):
    if tool in NETWORK_TOOLS and not policy.shell_network:
        return False
    if tool in PROGRAM_TOOLS and not policy.programs:
        return False
    if tool == "shell_gpu":
        return bool(workspace and workspace.gpu_uuid and policy.gpu)
    if tool == "device_shell":
        return bool(workspace and set(policy.devices).intersection(workspace.devices))
    # Android also probes its SDK on the host.
    if policy.mode != "all" and tool in CATALOG["android9"]["tools"]:
        return False
    return True


class Security:
    def __init__(self, root, workspace=None):
        self.path = root / "security.json" if root else None
        self.workspace = workspace
        self.meta_workspace = copy(workspace)
        self._switches = dict.fromkeys(GROUPS.keys() | META_GROUPS.keys(), True)
        data = self._switches.copy()
        if self.path and self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Invalid security settings")
        self.profiles = data.pop("sandboxes", {})
        if not isinstance(self.profiles, dict):
            raise ValueError("Invalid sandbox profiles")
        self.standalone = {key: data.pop(key, False) for key in ("network", "meta_network")}
        if any(type(value) is not bool for value in self.standalone.values()):
            raise ValueError("Invalid network settings")
        self._switches = validate(data)
        if workspace:
            saved = self.profiles.get(workspace.identity, {})
            if not isinstance(saved, dict):
                raise ValueError("Invalid sandbox profile")
            if "mode" in saved:  # Older files held a single ordinary workspace policy.
                saved = {"sandbox": dict(Sandbox().settings(), **saved)}
            if saved and saved.keys() not in ({"sandbox"}, {"sandbox", "meta_sandbox"}):
                raise ValueError("Invalid sandbox profile")
            workspace.sandbox = Sandbox.parse(saved.get("sandbox", Sandbox().settings()))
            self.meta_workspace.sandbox = Sandbox.parse(saved.get("meta_sandbox", META_DEFAULT.settings()))

    @property
    def settings(self):
        if not self.workspace:
            return dict(self._switches, **self.standalone)
        return dict(self._switches, sandbox=self.workspace.sandbox.settings(),
                    meta_sandbox=self.meta_workspace.sandbox.settings())

    def save(self, settings, previous):
        if not isinstance(settings, dict) or not isinstance(previous, dict):
            raise ValueError("Invalid security settings")
        if previous != self.settings:
            raise RuntimeError("Security settings changed in another window. Reopen Security and try again.")
        data = settings.copy()
        profiles = self.profiles.copy()
        standalone = self.standalone.copy()
        if self.workspace:
            policies = {}
            for key in ("sandbox", "meta_sandbox"):
                policy = Sandbox.parse(data.pop(key, None), self.workspace.root)
                if set(policy.devices) - set(self.workspace.devices) - set(previous[key]["devices"]):
                    raise ValueError("Device unavailable at launch.")
                policies[key] = policy
            profiles[self.workspace.identity] = {k: v.settings() for k, v in policies.items()}
        else:
            standalone = {key: data.pop(key, None) for key in standalone}
            if any(type(value) is not bool for value in standalone.values()):
                raise ValueError("Invalid network settings")
        updated = validate(data)
        data.update(standalone)
        if profiles:
            data["sandboxes"] = profiles
        if self.path:
            with NamedTemporaryFile("w", dir=self.path.parent, delete=False, encoding="utf-8") as file:
                try:
                    json.dump(data, file, sort_keys=True)
                    file.flush()
                    os.fsync(file.fileno())
                    os.replace(file.name, self.path)
                except OSError:
                    os.unlink(file.name)
                    raise
        self._switches = updated
        self.profiles = profiles
        self.standalone = standalone
        if self.workspace:
            self.workspace.sandbox = policies["sandbox"]
            self.meta_workspace.sandbox = policies["meta_sandbox"]

    def ordinary(self, tool):
        policy = self.workspace.sandbox if self.workspace else Sandbox(shell_network=self.standalone["network"])
        return allows(policy, self.workspace, tool) and all(
            self._switches[key] or tool not in names for key, names in GROUPS.items())

    def meta(self, tool):
        if self.meta_workspace:
            if not allows(self.meta_workspace.sandbox, self.meta_workspace, tool):
                return False
        elif tool in GROUPS["workspace"] or (tool in NETWORK_TOOLS and not self.standalone["meta_network"]):
            return False
        return all(self._switches[key] or tool not in names for key, names in META_GROUPS.items())
