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

from .conversation import Conversation, POLICIES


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
    def __init__(self, backend, mode="chat", capacity=None, *, storage=None, assembly_factory=None, configurator=None):
        if mode not in POLICIES:
            raise ValueError("Unknown context mode")
        self.configurator = configurator
        self._assembly_factory = assembly_factory
        self.backend = backend
        self.mode = mode
        self.capacity = capacity
        self._condition = Condition()
        self._entries = {}
        self._revision = 0
        self._closed = False
        self._memory_id = uuid4().hex
        self._lock = None
        self._root = Path(storage) if storage is not None else None
        try:
            if self._root:
                self._restore()
            if not self._entries:
                self.create()
        except BaseException:
            self.close()
            raise

    def _restore(self):
        import fcntl
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = (self._root / ".lock").open("a")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Conversation directory already in use.") from None
        for directory in self._root.iterdir():
            if not re.fullmatch("[0-9a-f]{32}", directory.name) or directory.is_symlink():
                continue
            path = directory / "conversation.json"
            if not path.is_file():
                continue
            meta = json.loads(path.read_text(encoding="utf-8"))
            if not (directory / "pavdesk-v1/session.json").is_file():
                raise RuntimeError("Missing conversation session.")
            profile = meta.get("profile")
            workspace_id = meta.get("workspace_id")
            key, peer = directory.name, meta.get("peer")
            mailbox = self._mailbox(key, peer, profile)
            chat = self._chat(meta["mode"], directory, profile, restoring=True, workspace_id=workspace_id,
                              mailbox=mailbox)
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

    def _chat(self, mode, directory, profile=None, *, restoring=False, workspace_id=None, mailbox=None):
        if profile is not None:
            if self.configurator is None:
                raise ValueError("A configurator is required to restore configured conversations")
            params = dict(profile, context=mode)
            if restoring:
                agent = self.configurator.restore(params, storage=directory, workspace_id=workspace_id,
                                                  collaboration=mailbox)
            else:
                agent = self.configurator.build(params, storage=directory, collaboration=mailbox)
            same_model = all(profile[k] == self.configurator.initial[k] for k in ("backend", "model", "url"))
            return Conversation(agent.model, mode, self.capacity if same_model else None, agent=agent,
                                task=profile["loop"] == "task", condition=self._condition, on_busy_change=self._changed)
        assembly = self._assembly_factory() if self._assembly_factory is not None else None
        return Conversation(self.backend, mode, self.capacity, storage=directory, assembly=assembly,
                            condition=self._condition, on_busy_change=self._changed)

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
                    chat = self._chat(mode, directory, profile, mailbox=mailbox)
                    entry = _Entry(label, time_ns(), chat, directory, profile, workspace_id, peer, mailbox)
                    self._entries[key] = entry
                    entry.save(label, mode)
            except Exception:
                for key in keys:
                    entry = self._entries.pop(key, None)
                    if entry:
                        entry.chat.agent.close()
                for directory in directories:
                    shutil.rmtree(directory)
                raise
            self._changed()
            return keys[0]

    def list(self):
        with self._condition:
            self._check_open()
            ordered = sorted(self._entries.items(), key=lambda pair: pair[1].created, reverse=True)
            return [dict(id=key, title=e.title, busy=e.chat.cancel is not None) for key, e in ordered]

    def rename(self, key, title):
        with self._condition:
            entry = self._entry(key)
            entry.save(_title(title), entry.chat.mode)
            self._changed()

    def delete(self, key):
        with self._condition:
            entry = self._entry(key)
            peer = self._entries.get(entry.peer)
            if entry.chat.cancel or (peer and peer.chat.cancel):
                raise RuntimeError("Stop generation before deleting this conversation.")
            if len(self._entries) == 1:
                self.create()
            if entry.directory:
                removed = entry.directory.with_name(".deleted-" + key)
                entry.directory.rename(removed)
            entry.chat.agent.close()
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
            if name == "chat" and entry.profile and not self.configurator.available(entry.profile["url"]):
                raise RuntimeError("Launch with the original server URL to resume this conversation.")
            if name == "chat" and entry.profile and entry.workspace_id != self.configurator.workspace_id(entry.profile):
                raise RuntimeError("Launch with the original workspace and browser settings to resume this conversation.")
            chat = entry.chat
            if name == "chat" and data and data.get("both") is True:
                partner = self._entry(entry.peer)
                if chat.cancel or partner.chat.cancel:
                    raise RuntimeError("Wait until both conversations are ready.")
                self.command(entry.peer, "chat", {"text": data.get("text")})
            if (name == "mode" and data and data.get("mode") == "none" and entry.profile
                    and "interactive" in entry.profile["modules"]):
                raise RuntimeError("Interactive requires Chat or Full context.")
            previous = chat.mode
            chat.command(name, data or {})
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

    def snapshot(self, key=None, *, after=-1, known=0, epoch=-1, revision=-1):
        """Wait for this chat or the list to change. Never redirect writes."""
        with self._condition:
            self._check_open()
            if key in self._entries:
                chat = self._entries[key].chat
                self._condition.wait_for(lambda: self._revision != revision or chat.version != after, 15)
            items = self.list()
            if key not in self._entries:
                key = items[0]["id"]
                known = 0
            state = self._entries[key].chat.snapshot(known=known, epoch=epoch)
            entry = self._entries[key]
            profile = entry.profile
            return dict(state, id=key, conversations=items, revision=self._revision,
                        configurable=self.configurator is not None, peer=entry.peer,
                        shared=entry.mailbox.overview() if entry.peer else None,
                        interactive=bool(profile and "interactive" in profile["modules"]))

    def close(self):
        with self._condition:
            self._closed = True
            for entry in self._entries.values():
                if entry.chat.cancel:
                    entry.chat.command("stop", {})
            self._changed()
            self._condition.wait_for(lambda: all(e.chat.cancel is None for e in self._entries.values()))
            from contextlib import ExitStack
            with ExitStack() as stack:
                if self._lock:
                    stack.callback(self._lock.close)
                for entry in self._entries.values():
                    stack.callback(entry.chat.agent.close)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
