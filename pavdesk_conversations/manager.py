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

    def save(self, title, mode):
        if self.directory:
            temporary = self.directory / "conversation.tmp"
            with temporary.open("w", encoding="utf-8") as file:
                json.dump(dict(title=title, mode=mode, created=self.created), file)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.directory / "conversation.json")
        self.title = title


class Conversations:
    def __init__(self, backend, mode="chat", capacity=None, *, storage=None):
        if mode not in POLICIES:
            raise ValueError("Unknown context mode")
        self.backend = backend
        self.mode = mode
        self.capacity = capacity
        self._condition = Condition()
        self._entries = {}
        self._revision = 0
        self._closed = False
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
            chat = self._chat(meta["mode"], directory)
            self._entries[directory.name] = _Entry(_title(meta["title"]), meta["created"], chat, directory)

    def _chat(self, mode, directory):
        return Conversation(self.backend, mode, self.capacity, storage=directory,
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

    def create(self, title=None):
        with self._condition:
            self._check_open()
            if title is None:
                titles = {e.title for e in self._entries.values()}
                title = "New conversation"
                number = 2
                while title in titles:
                    title = f"New conversation {number}"
                    number += 1
            title = _title(title)
            key = uuid4().hex
            directory = self._root / key if self._root else None
            if directory:
                directory.mkdir(mode=0o700)
            entry = _Entry(title, time_ns(), self._chat(self.mode, directory), directory)
            entry.save(title, self.mode)
            self._entries[key] = entry
            self._changed()
            return key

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
            if entry.chat.cancel:
                raise RuntimeError("Stop generation before deleting this conversation.")
            if len(self._entries) == 1:
                self.create()
            if entry.directory:
                removed = entry.directory.with_name(".deleted-" + key)
                entry.directory.rename(removed)
            del self._entries[key]
            self._changed()
            if entry.directory:
                shutil.rmtree(removed)

    def command(self, key, name, data=None):
        with self._condition:
            entry = self._entry(key)
            chat = entry.chat
            previous = chat.mode
            chat.command(name, data or {})
            if chat.mode != previous:
                try:
                    entry.save(entry.title, chat.mode)
                except OSError:
                    chat.command("mode", {"mode": previous})
                    raise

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
            return dict(state, id=key, conversations=items, revision=self._revision)

    def close(self):
        with self._condition:
            self._closed = True
            for entry in self._entries.values():
                if entry.chat.cancel:
                    entry.chat.command("stop", {})
            self._changed()
            self._condition.wait_for(lambda: all(e.chat.cancel is None for e in self._entries.values()))
            if self._lock:
                self._lock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
