"""One text chat and its background generation worker."""
from threading import Condition, Event, Thread
from time import monotonic

from pavlusha_core import Agent, ChatContext, FullContext
from pavlusha_core.model_backend import WorkerStreamInterrupted

POLICIES = {"chat": ChatContext, "full": FullContext, "none": None}


class Conversation:
    def __init__(self, backend, mode="chat", capacity=None, *, storage=None, condition=None, on_busy_change=None):
        self.backend = backend
        self.mode = mode
        self.capacity = capacity
        self.agent = Agent(backend, context=POLICIES[mode], storage=storage)
        self.condition = condition or Condition()
        self.on_busy_change = on_busy_change
        self.version = 0
        state = self.agent.export_state()
        self.epoch = state["context_epoch"]
        self.cancel = None
        self.turns = []
        for record in state["history"]:
            response = record["response"]
            self.turns.append(dict(epoch=record["context_epoch"], user=record["user"],
                                   answer=record["reply"], reasoning=response["reasoning_content"],
                                   status="complete", prompt_tokens=response.get("prompt_tokens"),
                                   completion_tokens=response.get("completion_tokens"),
                                   reasoning_tokens=response.get("reasoning_tokens")))
        self.messages = []

    def changed(self):
        self.version += 1
        self.condition.notify_all()

    def snapshot(self, after=-1, known=0, epoch=-1):
        with self.condition:
            self.condition.wait_for(lambda: self.version != after, timeout=15)
            # Finished turns never change. Send just the active tail on refresh.
            start = max(0, min(known, len(self.turns) - 1)) if epoch == self.epoch else 0
            return dict(version=self.version, epoch=self.epoch, start=start, can_switch_mode=True, keeps_history=True,
                        turns=[dict(t) for t in self.turns[start:]], mode=self.mode,
                        busy=self.cancel is not None, stopping=bool(self.cancel and self.cancel.is_set()),
                        backend=self.backend.backend_name, model=self.backend.model,
                        capacity=self.capacity, message_count=len(self.messages))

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
                self.agent.reset_context()
                self.messages = []
                self.epoch += 1
            elif name == "chat":
                text = data.get("text")
                if not isinstance(text, str) or not text.strip() or len(text) > 32000:
                    raise ValueError("Enter a message of up to 32,000 characters.")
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
                self.messages = data["messages"]
            elif kind in ("reasoning", "content"):
                turn["reasoning" if kind == "reasoning" else "answer"] += data["text"]
            elif kind == "usage":
                turn.update(data)
            self.changed()

    def run(self, text, cancel):
        started = monotonic()
        result = dict(status="error", error="Generation failed. Check the model server and settings.")
        try:
            answer = self.agent.chat(text, on_event=self.observe, should_cancel=cancel.is_set)
            result = dict(status="complete", answer=answer)
        except WorkerStreamInterrupted:
            result = dict(status="stopped")
        except Exception as exc:
            # Do not expose provider error bodies or credentials in browser logs.
            result["error"] = f"{type(exc).__name__}. " + result["error"]
        finally:
            with self.condition:
                self.turns[-1].update(result, seconds=round(monotonic() - started, 2))
                self.cancel = None
                if self.on_busy_change:
                    self.on_busy_change()
                self.changed()
