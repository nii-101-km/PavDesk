"""One text chat and its background generation worker."""
from bisect import bisect_left
from copy import deepcopy
from threading import Condition, Event, Thread
from time import monotonic

from pavdesk_memory.budget import BudgetReached
from pavdesk_modules.isolated import SandboxError
from pavdesk_storage import resolve_storage
from pavlusha_core import Agent, ChatContext, FullContext
from pavlusha_core.model_backend import ProviderContextOverflow, WorkerStreamInterrupted
from pavlusha_core.types import OutputLimitReached, PostCommitError, StepLimitReached, ToolDenied

DENIED_MESSAGE = "Tool not permitted. Check the conversation permissions."
POLICIES = {"chat": ChatContext, "full": FullContext, "none": None}


class Conversation:
    def __init__(self, backend, mode="chat", capacity=None, *, storage=None, assembly=None, agent=None, task=False,
                 budget=None, trace=False, activity=None, condition=None, on_busy_change=None, before_generation=None):
        self.backend = backend
        self.mode = mode
        self.capacity = capacity
        self.task = task
        self.trace = trace
        self.activity = activity
        self.agent = agent if agent is not None else Agent(backend, context=POLICIES[mode], storage=resolve_storage(storage), assembly=assembly)
        self.condition = condition or Condition()
        self.on_busy_change = on_busy_change
        self.before_generation = before_generation
        self.version = 0
        state = self.agent.export_state()
        self.epoch = state["context_epoch"]
        self.budget = budget
        if budget and budget.epoch != self.epoch:
            budget.reset(self.epoch)
        self.cancel = None
        self.project = None
        self.last_image = None
        self.image_version = 0
        self.turns = []
        for record in state["history"]:
            if "response" not in record:
                # Original v1 turns have just a cursor and a sequence of messages.
                epoch = self.epoch if record["turn_id"] > state["context_start"] else max(0, self.epoch - 1)
                self._legacy_turns(record["messages"], epoch)
                continue
            response = record["response"]
            if record["user"] is not None or not self.turns:
                self.turns.append(dict(epoch=record["context_epoch"], user=record["user"], reasoning=""))
            turn = self.turns[-1]
            # A TaskLoop ends with a local Reply after the final tool round.
            # It has no provider response and keeps the last generation's usage.
            if response is None and record.get("result") is not None:
                turn.update(answer="", status="error", error=DENIED_MESSAGE)
                continue
            if response is None:
                turn.update(answer=record["reply"] or "", status="waiting" if turn.get("status") == "waiting" else "complete")
                continue
            result = record.get("result") or {}
            action = (record.get("action") or {}).get("action")
            self._track_project(action, result.get("value", {}))
            if self.trace and action:
                turn.setdefault("operations", []).append(dict(action=record["action"], result=result["value"]))
            answer = result.get("summary") if task else record["reply"]
            complete = result.get("finished") if task else True
            status = "waiting" if result.get("paused") else "complete" if complete else "incomplete"
            turn.update(answer=answer or "", status=status,
                        reasoning=turn["reasoning"] + response.get("reasoning_content", ""),
                        prompt_tokens=response.get("prompt_tokens"), completion_tokens=response.get("completion_tokens"),
                        reasoning_tokens=response.get("reasoning_tokens"))
        self.messages = []

    def _legacy_turns(self, messages, epoch):
        for message in messages:
            user = message["role"] == "user"
            if user or not self.turns or self.turns[-1]["epoch"] != epoch or self.turns[-1]["status"] != "incomplete":
                self.turns.append(dict(epoch=epoch, user="", answer="", reasoning="", status="incomplete"))
            turn = self.turns[-1]
            if user:
                turn["user"] = message["content"]
            else:
                turn.update(answer=message["content"], status="complete")

    def _track_project(self, action, result):
        if (action in ("project_init", "project_update", "project_review_complete")
                and result.get("status") == "accepted"):
            self.project = result["project_state"]

    def changed(self):
        self.version += 1
        self.condition.notify_all()

    def snapshot(self, after=-1, known=0, epoch=-1, current_only=False):
        with self.condition:
            self.condition.wait_for(lambda: self.version != after, timeout=15)
            # Finished turns never change. Send just the active tail on refresh.
            base = bisect_left(self.turns, self.epoch, key=lambda t: t["epoch"]) if current_only else 0
            start = max(0, min(known, len(self.turns) - base - 1)) if epoch == self.epoch else 0
            return dict(version=self.version, epoch=self.epoch, start=start, can_switch_mode=True, keeps_history=True,
                        turns=deepcopy(self.turns[base+start:]), mode=self.mode,
                        busy=self.cancel is not None, stopping=bool(self.cancel and self.cancel.is_set()),
                        backend=self.backend.backend_name, model=self.backend.model, loop="task" if self.task else "chat",
                        budget=self.budget.status() if self.budget else None,
                        capacity=self.capacity, message_count=len(self.messages),
                        image_version=self.image_version if self.last_image else 0,
                        project=deepcopy(self.project), waiting=self.waiting())

    def waiting(self):
        return bool(self.turns and self.turns[-1]["epoch"] == self.epoch and self.turns[-1]["status"] == "waiting")

    def command(self, name, data):
        with self.condition:
            if name == "stop":
                if self.cancel:
                    self.cancel.set()
            elif self.cancel:
                raise RuntimeError("Wait for the current response to finish.")
            elif name == "mode":
                mode = data.get("mode")
                if not isinstance(mode, str) or mode not in POLICIES:
                    raise ValueError("Invalid context mode.")
                self.agent.set_context(POLICIES[mode])
                self.mode = mode
            elif name == "reset":
                if "mode" in data and data["mode"] != self.mode:
                    raise ValueError("Mode changes use a separate endpoint")
                self.last_image = None
                try:
                    self.agent.reset_context()
                except PostCommitError:
                    self.messages = []
                    self.epoch += 1
                    self.changed()
                    raise RuntimeError("Context reset completed, but a module failed. Check module settings.") from None
                self.messages = []
                self.epoch += 1
                if self.activity:
                    self.activity.record("context_reset", epoch=self.epoch)
            elif name == "chat":
                text = data.get("text")
                if not isinstance(text, str) or not text.strip() or len(text) > 32000:
                    raise ValueError("Enter a message of up to 32,000 characters.")
                if self.budget:
                    self.budget.check(self.epoch)
                self.cancel = Event()
                self.turns.append(dict(epoch=self.epoch, user=text, answer="", reasoning="", status="generating"))
                try:
                    Thread(target=self.run, args=(text, self.cancel), daemon=True).start()
                except RuntimeError:
                    self.cancel = None
                    self.turns.pop()
                    raise
                if self.on_busy_change:
                    self.on_busy_change()
            else:
                raise ValueError("Unknown command.")
            self.changed()

    def observe(self, kind, data):
        with self.condition:
            turn = self.turns[-1]
            if kind == "request":
                self._requested_at = monotonic()
                self.messages = data["messages"]
                for message in self.messages:
                    content = message.get("content")
                    if isinstance(content, list):
                        for part in content:
                            if part.get("type") == "image_url":
                                url = part["image_url"]["url"]
                                if url.startswith(("data:image/png;base64,", "data:image/jpeg;base64,")):
                                    self.last_image = url
                                    self.image_version += 1
            elif kind == "continuation":
                turn["continued"] = True
                if turn["reasoning"]:
                    turn["reasoning"] += "\n"
            elif kind == "reasoning" or (kind == "content" and not self.task):
                turn["reasoning" if kind == "reasoning" else "answer"] += data["text"]
            elif kind == "action_completed":
                result = data["result"]
                self._track_project(data["action"], result["value"])
                if self.trace:
                    turn.setdefault("operations", []).append(dict(action=data["call"], result=result["value"]))
                if self.activity:
                    elapsed = round(monotonic() - self._requested_at, 2)
                    self.activity.completed(data["call"], result["value"], dict(turn, seconds=elapsed))
                if result["paused"]:
                    turn.update(status="waiting", answer=result["summary"])
            elif kind == "usage":
                turn.update(data)
            self.changed()

    def run(self, text, cancel):
        started = monotonic()
        result = dict(status="error", error="Generation failed. Check the model server and settings.")
        try:
            if self.before_generation:
                self.before_generation()
            answer = self.agent.chat(text, on_event=self.observe, should_cancel=cancel.is_set)
            result = dict(status="waiting" if self.waiting() else "complete", answer=answer)
        except PostCommitError as exc:
            result = dict(status="complete", answer=exc.turn.reply,
                          error="Reply recorded, but a module failed. Check module settings.")
        except ToolDenied:
            result = dict(status="error", error=DENIED_MESSAGE)
        except StepLimitReached:
            result = dict(status="incomplete", error="Loop step limit reached. Check completed actions before continuing.")
        except OutputLimitReached:
            result = dict(status="incomplete", error="Output token limit reached. Try a shorter request or raise Max output tokens.")
        except ProviderContextOverflow:
            result = dict(status="incomplete", error="Model context full. Shorten the request and retry.")
            if self.activity:
                self.budget.overflow()
        except SandboxError:
            result = dict(status="error", error="Isolated task failed. Check Bubblewrap and the model response.")
        except BudgetReached as exc:
            result = dict(status="incomplete", error=str(exc))
        except WorkerStreamInterrupted:
            result = dict(status="incomplete" if self.task else "stopped")
        except Exception as exc:
            # Do not expose provider error bodies or credentials in browser logs.
            result["error"] = f"{type(exc).__name__}. " + result["error"]
        finally:
            with self.condition:
                self.turns[-1].update(result, seconds=round(monotonic() - started, 2))
                self.cancel = None
                if self.activity and result.get("error"):
                    self.activity.record("chat_error", error=result["error"])
                if self.on_busy_change:
                    self.on_busy_change()
                self.changed()
