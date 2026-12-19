"""Manage independent chats. Selection belongs to each caller."""
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
from threading import Condition
from time import time_ns
from uuid import uuid4

from pavlusha_core.types import AgentError
from pavdesk_memory import MemoryStore
from pavdesk_memory.budget import Budget
from .conversation import Conversation, POLICIES
from .security import Security


def _title(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100:
        raise ValueError("Enter a title of 1–100 characters.")
    value.encode("utf-8")
    return value.strip()


@dataclass
class _Entry:
    title: str
    created: int
    chat: Conversation
    directory: Path | None
    profile: dict | None = None
    workspace_id: str | None = None
    peer: str | None = None
    mailbox: object | None = None

    def save(self, title, mode):
        profile = dict(self.profile, context=mode) if self.profile is not None else None
        if self.directory:
            temporary = self.directory / "conversation.tmp"
            with temporary.open("w", encoding="utf-8") as file:
                json.dump(dict(title=title, mode=mode, created=self.created, profile=profile,
                               workspace_id=self.workspace_id, peer=self.peer), file)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.directory / "conversation.json")
        self.title = title
        self.profile = profile


class Conversations:
    def __init__(self, backend, mode="chat", capacity=None, *, storage=None, assembly_factory=None, configurator=None,
                 meta_backend=None, meta_budget=None, sleep_idle=None, isolate_meta=False, unlimited_steps=False):
        if mode not in POLICIES:
            raise ValueError("Unknown context mode")
        self.configurator = configurator
        self.unlimited_steps = unlimited_steps
        self._workspace = configurator.workspace if configurator else None
        self._assembly_factory = assembly_factory
        self.backend = backend
        self.mode = mode
        self.capacity = capacity
        self._condition = Condition()
        self._entries = {}
        self._unavailable = []
        self._revision = 0
        self._closed = False
        self.isolate_meta = isolate_meta
        self.has_meta = meta_backend is not None
        self._maintenance = None
        self.scheduler = None
        if sleep_idle is not None and not self.has_meta:
            raise ValueError("Sleep requires MetaPavlusha")
        self._memory_id = uuid4().hex
        self._lock = None
        self.memory = None
        self._root = Path(storage) if storage is not None else None
        try:
            if self._root:
                self._restore()
            else:
                self.security = Security(None, self._workspace)
                self.memory = MemoryStore()
            if not self._entries:
                self.create()
            if self.has_meta:
                self._start_meta(meta_backend, meta_budget)
                if sleep_idle is not None:
                    from pavdesk_meta.scheduler import Scheduler
                    self.scheduler = Scheduler(self, sleep_idle)
                    self.scheduler.thread.start()
                else:
                    with self._condition:
                        self._reset_full_meta()
        except BaseException:
            self.close()
            raise

    def _start_meta(self, backend, settings):
        from pavdesk_config import local_model
        from pavdesk_meta import MaintenanceTools, build_agent

        if not local_model(backend.base_url):
            raise ValueError("MetaPavlusha requires a loopback model")
        directory = self._root / "meta" if self._root else None
        from pavdesk_meta.settings import load, provider
        from pavdesk_meta.activity import Activity
        self._meta_settings = load(directory, settings)
        self._meta_backend = backend
        backend = provider(backend, self._meta_settings["chat"])
        budget = Budget(**self._meta_settings["budget"])
        self._maintenance = MaintenanceTools(self.memory)
        for key in self._entries:
            self._maintenance.scopes["chat:" + key] = self.memory.scope("chat:" + key)
        self.activity = Activity(self.memory, self._maintenance.scopes, self.list)
        from pavdesk_modules import gpu_shell, resources, workspace
        from pavdesk_meta.settings import OPTIONAL_TOOLS
        context = {"workspace": self.security.meta_workspace}
        factories = [resources.web_get]
        if self.security.meta_workspace:
            factories.extend((workspace.filesystem, workspace.shell, gpu_shell.create_extension, resources.device_shell))
        extras = [tool for factory in factories for tool in factory(settings={}, context=context).contribution.tools
                  if tool.name in OPTIONAL_TOOLS]

        def permitted(name):
            return self.security.meta(name) and self._meta_settings["tools"].get(name, True)

        agent = build_agent(backend, self._maintenance, self.list, self._history, storage=directory,
                            budget=budget, activity=self.activity, tool_filter=permitted, extra_tools=extras,
                            isolated=self.isolate_meta)
        chat = Conversation(backend, capacity=self.capacity, agent=agent, task=True, budget=budget, trace=True, activity=self.activity,
                            condition=self._condition, on_busy_change=self._meta_activity, before_generation=self._before_generation)
        self._entries["meta"] = _Entry("MetaPavlusha", 0, chat, directory)

    def _meta_activity(self):
        self._activity()
        self._reset_full_meta()

    def _reset_full_meta(self):
        chat = self._entries["meta"].chat
        if not self.scheduler and not chat.cancel and not self._closed and chat.budget.status()["blocked"]:
            try:
                chat.command("reset", {})
            except Exception:
                self.activity.record("chat_error", error="Context reset failed. Check storage and retry.")

    def meta_view(self, data):
        with self._condition:
            chat = self._entry("meta").chat
            view = data.get("view")
            if view == "archive":
                return self.activity.archive(chat, data.get("before"))
            if view == "log":
                return self.activity.log(data.get("before"))
            if view == "memory":
                return self.activity.memory(data.get("scope"), data.get("parent"),
                                            data.get("offset", 0), data.get("query", ""))
            raise ValueError("Invalid system view")

    def security_view(self):
        with self._condition:
            return dict(settings=self.security.settings, persistent=self._root is not None,
                        workspace=self._workspace.root.name if self._workspace else None,
                        gpu=bool(self._workspace and self._workspace.gpu_uuid),
                        devices=list(self._workspace.devices) if self._workspace else [],
                        meta=self.has_meta, sleep=self.scheduler is not None, isolated=self.isolate_meta)

    def configure_security(self, settings, previous):
        with self._condition:
            self._check_open()
            if any(entry.chat.cancel is not None for entry in self._entries.values()):
                raise RuntimeError("Wait for active chats to finish before changing security settings.")
            self.security.save(settings, previous)
            self._changed()

    def configure_meta(self, value):
        from pavdesk_meta.settings import provider, save, validate
        with self._condition:
            self._check_open()
            entry = self._entry("meta")
            if entry.chat.cancel:
                raise RuntimeError("Wait for the system chat to finish before saving.")
            settings = deepcopy(validate(value))
            model = provider(self._meta_backend, settings["chat"])
            save(entry.directory, settings)
            entry.chat.agent.model = entry.chat.backend = model
            entry.chat.budget.limits = settings["budget"].copy()
            self._meta_settings = settings
            self._reset_full_meta()
            self._changed()

    def _history(self, key, after):
        with self._condition:
            return self._entry(key).chat.agent.read_history(after)

    def _restore(self):
        import fcntl
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = (self._root / ".lock").open("a")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Conversation directory already in use.") from None
        self.security = Security(self._root, self._workspace)
        self.memory = MemoryStore(self._root)
        for directory in self._root.iterdir():
            if not re.fullmatch("[0-9a-f]{32}", directory.name) or directory.is_symlink():
                continue
            path = directory / "conversation.json"
            if not path.is_file():
                continue
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._unavailable.append(directory.name)
                continue
            if not isinstance(meta, dict) or not (directory / "pavdesk-v1/session.json").is_file():
                self._unavailable.append(directory.name)
                continue
            profile = meta.get("profile")
            workspace_id = meta.get("workspace_id")
            key, peer = directory.name, meta.get("peer")
            mailbox = self._mailbox(key, peer, profile)
            try:
                chat = self._chat(key, meta["mode"], directory, profile, restoring=True, workspace_id=workspace_id,
                                  mailbox=mailbox)
            except AgentError:
                if mailbox:
                    mailbox.close()
                self._unavailable.append(key)
                continue
            self._entries[key] = _Entry(_title(meta["title"]), meta["created"], chat, directory, profile,
                                        workspace_id, peer, mailbox)
        for key, entry in self._entries.items():
            if entry.peer and entry.peer not in self._entries:
                entry.mailbox.detach()
                entry.peer = None
            if entry.peer and self._entries[entry.peer].peer != key:
                raise RuntimeError("Invalid conversation pair.")

    def _mailbox(self, key, peer, profile):
        if not (profile and "collaboration" in profile["modules"]):
            if peer is not None:
                raise ValueError("Unexpected conversation partner")
            return None
        from pavdesk_modules.collaboration import Collaboration
        if peer is None:
            mailbox = Collaboration(":memory:", "A", "B", memory=True)
            mailbox.detach()
            return mailbox
        if not isinstance(peer, str) or not re.fullmatch("[0-9a-f]{32}", peer) or peer == key:
            raise ValueError("Invalid conversation partner")
        pair = "-".join(sorted((key, peer)))
        database = (self._root / (".pair-" + pair + ".sqlite3") if self._root else
                    f"file:pavdesk-{self._memory_id}-{pair}?mode=memory&cache=shared")
        lock = self._entries[peer].mailbox.lock if peer in self._entries and self._entries[peer].mailbox else None
        return Collaboration(database, *("AB" if key < peer else "BA"), memory=not self._root, lock=lock)

    def _chat(self, key, mode, directory, profile=None, *, restoring=False, workspace_id=None, mailbox=None):
        if profile is not None:
            if self.configurator is None:
                raise ValueError("A configurator is required to restore configured conversations")
            params = dict(profile, context=mode)
            budget = Budget(**profile.get("budget", {}))
            memory = {"global": self.memory.scope("global"), "conversation": self.memory.scope("chat:" + key)}
            if restoring:
                agent = self.configurator.restore(params, storage=directory, workspace_id=workspace_id,
                                                  collaboration=mailbox, memory=memory, budget=budget, tool_filter=self.security.ordinary)
            else:
                agent = self.configurator.build(params, storage=directory, collaboration=mailbox, memory=memory, budget=budget, tool_filter=self.security.ordinary)
            if self.unlimited_steps and profile["loop"] == "task":
                agent.max_steps = None
            same_model = all(profile[k] == self.configurator.initial[k] for k in ("backend", "model", "url"))
            return Conversation(agent.model, mode, self.capacity if same_model else None, agent=agent,
                                task=profile["loop"] == "task", budget=budget, condition=self._condition, on_busy_change=self._activity, before_generation=self._before_generation)
        assembly = self._assembly_factory() if self._assembly_factory is not None else None
        from pavdesk_config import local_model
        if local_model(getattr(self.backend, "base_url", None)):
            from pavdesk_modules import Assembly
            from pavdesk_modules.memory import MemoryCores
            if assembly is None:
                assembly = Assembly([])
            assembly.add(MemoryCores(self.memory.scope("chat:" + key)))
        return Conversation(self.backend, mode, self.capacity, storage=directory, assembly=assembly,
                            condition=self._condition, on_busy_change=self._activity, before_generation=self._before_generation)

    def _activity(self):
        if self.scheduler:
            self.scheduler.foreground()
        self._changed()

    def _before_generation(self):
        if self.scheduler:
            self.scheduler.before_generation()

    def _changed(self):
        self._revision += 1
        self._condition.notify_all()

    def _check_open(self):
        if self._closed:
            raise RuntimeError("Conversations are closed.")

    def _entry(self, key):
        self._check_open()
        if not isinstance(key, str) or key not in self._entries:
            raise RuntimeError("Conversation no longer available.")
        return self._entries[key]

    def profile(self, key):
        with self._condition:
            return deepcopy(self._entry(key).profile)

    def create(self, title=None, *, profile=None):
        with self._condition:
            self._check_open()
            if title is None:
                titles = {e.title for e in self._entries.values()}
                title = "New conversation"
                number = 2
                while title in titles or f"{title} · A" in titles or f"{title} · B" in titles:
                    title = f"New conversation {number}"
                    number += 1
            title = _title(title)
            if profile is not None:
                if self.configurator is None:
                    raise ValueError("Profiles unavailable")
                profile = self.configurator.validate(profile)
            mode = self.mode if profile is None else profile["context"]
            keys = [uuid4().hex]
            if profile and "collaboration" in profile["modules"]:
                keys = sorted([keys[0], uuid4().hex])
            workspace_id = self.configurator.workspace_id(profile) if profile else None
            directories = []
            try:
                for index, key in enumerate(keys):
                    peer = keys[1 - index] if len(keys) == 2 else None
                    mailbox = self._mailbox(key, peer, profile)
                    label = f"{title[:96]} · {mailbox.participant}" if peer else title
                    directory = self._root / key if self._root else None
                    if directory:
                        directory.mkdir(mode=0o700)
                        directories.append(directory)
                    chat = self._chat(key, mode, directory, profile, mailbox=mailbox)
                    entry = _Entry(label, time_ns(), chat, directory, profile, workspace_id, peer, mailbox)
                    self._entries[key] = entry
                    entry.save(label, mode)
            except Exception:
                for key in keys:
                    self.memory.forget_conversation(key)
                    entry = self._entries.pop(key, None)
                    if entry:
                        entry.chat.agent.close()
                for directory in directories:
                    shutil.rmtree(directory)
                raise
            if self._maintenance:
                for key in keys:
                    self._maintenance.scopes["chat:" + key] = self.memory.scope("chat:" + key)
            self._changed()
            return keys[0]

    def list(self):
        with self._condition:
            self._check_open()
            ordered = sorted(self._entries.items(), key=lambda pair: (pair[0] == "meta", pair[1].created), reverse=True)
            return [dict(id=key, title=e.title, busy=e.chat.cancel is not None) for key, e in ordered]

    def rename(self, key, title):
        with self._condition:
            entry = self._entry(key)
            if key == "meta":
                raise RuntimeError("The system conversation cannot be renamed.")
            entry.save(_title(title), entry.chat.mode)
            self._changed()

    def delete(self, key):
        with self._condition:
            entry = self._entry(key)
            if key == "meta":
                raise RuntimeError("The system conversation cannot be deleted.")
            if self.has_meta and self._entries["meta"].chat.cancel:
                raise RuntimeError("Wait for MetaPavlusha to finish before deleting a conversation.")
            peer = self._entries.get(entry.peer)
            if entry.chat.cancel or (peer and peer.chat.cancel):
                raise RuntimeError("Stop generation before deleting this conversation.")
            if len(self._entries) == 1 + int(self.has_meta):
                self.create()
            if entry.directory:
                removed = entry.directory.with_name(".deleted-" + key)
                entry.directory.rename(removed)
            if self.scheduler:
                self.scheduler.forget(key)
            entry.chat.agent.close()
            self.memory.forget_conversation(key)
            if self._maintenance:
                self._maintenance.scopes.pop("chat:" + key, None)
                self._maintenance.drafts.pop("chat:" + key, None)
            del self._entries[key]
            if peer:
                peer.mailbox.detach()
                peer.peer = None
                peer.save(peer.title, peer.chat.mode)
                if self._root:
                    entry.mailbox.database.unlink(missing_ok=True)
            self._changed()
            if entry.directory:
                shutil.rmtree(removed)

    def command(self, key, name, data=None):
        with self._condition:
            entry = self._entry(key)
            if name in ("sleep_now", "sleep_pause", "sleep_resume"):
                if not self.scheduler:
                    raise RuntimeError("Start with --sleep to enable maintenance.")
                return self.scheduler.control(key, name)
            if self.scheduler and self.scheduler.enabled(key) and name == "reset":
                state = self.scheduler.snapshot(key)
                if state["mandatory"] and state["pending"]:
                    raise RuntimeError("Finish mandatory maintenance before resetting context.")
                self.scheduler.foreground()
            if (name == "chat" and self.scheduler and self.scheduler.enabled(key)
                    and entry.chat.budget and entry.chat.budget.status()["blocked"]):
                raise RuntimeError("Maintenance required. Check the memory maintenance panel.")
            if key == "meta" and name == "mode":
                raise RuntimeError("The system conversation uses Chat context.")
            if name == "chat" and entry.profile and not self.configurator.available(entry.profile["url"]):
                raise RuntimeError("Launch with the original server URL to resume this conversation.")
            if name == "chat" and entry.profile and entry.workspace_id != self.configurator.workspace_id(entry.profile):
                raise RuntimeError("Launch with the original workspace and browser settings to resume this conversation.")
            chat = entry.chat
            if name == "chat" and data and data.get("both") is True:
                partner = self._entry(entry.peer)
                if chat.cancel or partner.chat.cancel:
                    raise RuntimeError("Wait until both conversations are ready.")
                if chat.budget:
                    chat.budget.check(chat.epoch)
                self.command(entry.peer, "chat", {"text": data.get("text")})
            if (name == "mode" and data and data.get("mode") == "none" and entry.profile
                    and "interactive" in entry.profile["modules"]):
                raise RuntimeError("Interactive requires Chat or Full context.")
            previous = chat.mode
            chat.command(name, data or {})
            if name == "reset":
                self._changed()
            if chat.mode != previous:
                try:
                    entry.save(entry.title, chat.mode)
                except OSError:
                    chat.command("mode", {"mode": previous})
                    raise

    def image(self, key):
        with self._condition:
            chat = self._entry(key).chat
            return dict(version=chat.image_version, image=chat.last_image)

    def prompt(self, key):
        with self._condition:
            return deepcopy(self._entry(key).chat.messages)

    def snapshot(self, key=None, *, after=-1, known=0, epoch=-1, revision=-1, current_only=False):
        """Wait for this chat or the list to change. Never redirect writes."""
        with self._condition:
            self._check_open()
            if key in self._entries:
                chat = self._entries[key].chat
                self._condition.wait_for(lambda: self._revision != revision or chat.version != after, 15)
            items = self.list()
            if key not in self._entries:
                key = next(item["id"] for item in items if item["id"] != "meta")
                known = 0
            state = self._entries[key].chat.snapshot(known=known, epoch=epoch, current_only=current_only and key == "meta")
            entry = self._entries[key]
            if key == "meta":
                state["can_switch_mode"] = False
                state["meta_settings"] = deepcopy(self._meta_settings)
                state["meta_blocked"] = [name for name in self._meta_settings["tools"] if not self.security.meta(name)]
                state["log_unavailable"] = self.activity.unavailable
            profile = entry.profile
            if self.scheduler and self.scheduler.enabled(key):
                state["sleep"] = self.scheduler.snapshot(key)
            return dict(state, id=key, conversations=items, revision=self._revision, unavailable=list(self._unavailable),
                        configurable=self.configurator is not None, peer=entry.peer,
                        shared=entry.mailbox.overview() if entry.peer else None,
                        interactive=bool(profile and "interactive" in profile["modules"]))

    def close(self):
        with self._condition:
            self._closed = True
            if self.scheduler:
                self.scheduler.cancel.set()
            for entry in self._entries.values():
                if entry.chat.cancel:
                    entry.chat.command("stop", {})
            self._changed()
            self._condition.wait_for(lambda: all(e.chat.cancel is None for e in self._entries.values()))
            if self.scheduler and self.scheduler.thread.is_alive():
                self._condition.wait_for(lambda: self.scheduler.active is None)
            from contextlib import ExitStack
            with ExitStack() as stack:
                if self._lock:
                    stack.callback(self._lock.close)
                if self.memory:
                    stack.callback(self.memory.close)
                for entry in self._entries.values():
                    stack.callback(entry.chat.agent.close)

        if self.scheduler and self.scheduler.thread.ident is not None:
            self.scheduler.thread.join()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
