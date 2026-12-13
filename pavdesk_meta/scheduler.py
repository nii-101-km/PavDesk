"""One idle worker per application. All queue decisions use the conversation condition."""
import json
from math import isfinite
from threading import Event, Thread
from time import monotonic

from pavdesk_config import local_model
from .settings import provider
from .sleep import prepare, propose


class Scheduler:
    def __init__(self, app, idle):
        if type(idle) not in (int, float) or not isfinite(idle) or not 0 <= idle <= 86400:
            raise ValueError("Sleep idle time must be between 0 and 86400 seconds")
        self.app = app
        self.idle = idle
        self.started = None
        self.last_activity = monotonic()
        self.paused = False
        self.active = None
        self.cancel = Event()
        self.requested = set()
        self.errors = {}
        self.thread = Thread(target=self._run, name="pavdesk-sleep", daemon=True)

    def enabled(self, key):
        # A remote or offline conversation cannot receive a rebuilt local core.
        backend = self.app._entries[key].chat.backend
        return local_model(getattr(backend, "base_url", None))

    def scope(self, key):
        return self.app._maintenance.scopes["meta" if key == "meta" else "chat:" + key]

    def foreground(self):
        self.last_activity = monotonic()
        if self.active is not None:
            self.cancel.set()

    def before_generation(self):
        # Wait in the conversation worker, never in the HTTP request thread.
        with self.app._condition:
            self.app._condition.wait_for(lambda: self.active is None or self.app._closed)

    def control(self, key, name):
        if not self.enabled(key):
            raise RuntimeError("Maintenance requires a local conversation.")
        if name == "sleep_now":
            self.errors.pop(key, None)
            self.requested.add(key)
            self.paused = False
        elif name == "sleep_pause":
            self.paused = True
            self.cancel.set()
        elif name == "sleep_resume":
            self.paused = False
            self.errors.clear()
        else:
            raise ValueError("Invalid maintenance command")
        self.app._changed()

    def forget(self, key):
        if self.active == key:
            self.cancel.set()
        self.errors.pop(key, None)
        self.requested.discard(key)

    def _state(self, key):
        chat = self.app._entries[key].chat
        checkpoint = self.scope(key).checkpoint()
        pending = chat.agent.committed_turn_id - checkpoint["through_turn"]
        budget = chat.budget.status() if chat.budget else {}
        same = chat.epoch == checkpoint["epoch"]
        due = False
        for field in ("turn", "token"):
            limit = budget.get(field + "_threshold")
            current = budget.get(field + "s")
            base = (checkpoint[field + "s"] or 0) if same else 0
            if limit and current is not None and current - base >= limit:
                due = True
        return checkpoint, pending, budget, due

    def snapshot(self, key):
        point, pending, budget, due = self._state(key)
        running = self.app._entries.get(self.active)
        recent = self.app.memory.recent_batches() if key == "meta" else self.scope(key).sleep_log(5)
        for row in recent:
            if row.get("metrics"):
                row["metrics"] = json.loads(row["metrics"])
            target = self.app._entries.get(row["scope"].removeprefix("chat:"))
            row["title"] = target.title if target else "Deleted"
        return dict(paused=self.paused, elapsed=round(monotonic()-self.started) if running else 0,
                    cancelling=bool(running and self.cancel.is_set()), active=running.title if running else None,
                    selected=self.active == key, failures=len(self.errors),
                    pending=pending, processed=point["through_turn"], offset=point["partial"],
                    due=due, mandatory=bool(budget.get("blocked")), error=self.errors.get(key),
                    recent=recent)

    def _choose(self):
        if self.paused or any(e.chat.cancel for e in self.app._entries.values()):
            return None, None
        delay = self.last_activity + self.idle - monotonic()
        choices = []
        timeout = None
        for key in self.app._entries:
            if key in self.errors or not self.enabled(key):
                continue
            point, pending, budget, due = self._state(key)
            mandatory = budget.get("blocked", False)
            if not pending and not mandatory:
                self.requested.discard(key)
                continue
            if mandatory:
                priority = 0
            elif key in self.requested:
                priority = 1
            elif due or point["partial"]:
                priority = 2
            elif delay <= 0:
                priority = 3
            else:
                timeout = delay
                continue
            choices.append((priority, point["seq"], key))
        return (min(choices)[2], None) if choices else (None, timeout)

    def _run(self):
        app = self.app
        with app._condition:
            while not app._closed:
                try:
                    key, timeout = self._choose()
                except Exception:
                    # Do not spin on a damaged/locked database.
                    self.paused = True
                    self.errors.update({k: "Queue unavailable. Check storage and resume." for k in app._entries})
                    app._changed()
                    continue
                if key is None:
                    app._condition.wait(timeout)
                    continue
                self.cancel = Event()
                self.active = key
                self.started = monotonic()
                app._changed()
                try:
                    self._process(key)
                except Exception:
                    if not self.cancel.is_set() and key in app._entries:
                        self.errors[key] = "Maintenance failed. Check the model and storage, then retry."
                        app.activity.record("sleep_error", self.scope(key).name, error=self.errors[key])
                finally:
                    self.active = None
                    app._changed()

    def _process(self, key):
        app = self.app
        point, pending, budget, due = self._state(key)
        chat = app._entries[key].chat
        scope = self.scope(key)
        if pending:
            if due:
                self.requested.add(key)
            settings = app._meta_settings["sleep"]
            batch = prepare(chat.agent, scope, point, steps=settings["steps"], characters=settings["characters"])
            model = provider(app._meta_backend, settings)
            # The inference has no database handles or access to the ordinary tools.
            metrics = {"effort": settings["effort"]}
            started = monotonic()
            app._condition.release()
            try:
                result = propose(model, batch, app._maintenance, self.cancel.is_set,
                                 self_review=key == "meta", metrics=metrics, isolated=app.isolate_meta)
                metrics["seconds"] = round(monotonic() - started, 2)
            finally:
                app._condition.acquire()
            if self.cancel.is_set() or app._closed:
                return
            scope.save_batch(point, batch.through, batch.partial, batch.core["version"], result["core"],
                             result["summary"], result.get("note"), chat.epoch, budget, metrics=metrics)
            if batch.through != chat.agent.committed_turn_id:
                return
        self.requested.discard(key)
        # Also handles a restart after a successful transaction but before reset.
        if budget.get("blocked"):
            chat.command("reset", {})
