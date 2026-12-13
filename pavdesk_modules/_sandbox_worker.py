"""Private Bubblewrap entry point. Only the standard library and two pure core modules."""
import json
import sys
from dataclasses import asdict

sys.path.insert(0, "/agent")
from context import ChatContext
from loops import Generated, Message, Result, TaskLoop

events = {cls.__name__: cls for cls in (Message, Generated, Result)}
loop = TaskLoop()
context = ChatContext()


def respond(request):
    if request["operation"] == "prompt":
        return context.build(request["instructions"], request["user"],
                             lambda _: request["history"], 0)
    event = events[request["event"]](**request["data"])
    if request["sleep"] and isinstance(event, Result) and not event.finished:
        raise ValueError("Invalid maintenance proposal")
    decision = loop.step(event)
    return [type(decision).__name__, asdict(decision)]


for line in sys.stdin.buffer:
    print(json.dumps(respond(json.loads(line)), ensure_ascii=False, allow_nan=False), flush=True)
