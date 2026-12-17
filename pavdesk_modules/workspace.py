"""Workspace modules adapted from Pavlusha. Only registered operations reach the worker."""
from pavlusha_core.tools import Outcome, TEXT, declare
from pavlusha_core.types import AgentError
from .assembly import Contribution
from .builtin import StaticModule
from ._blocks import ReasoningCodeStore, extract_code_block, validate_reference
from ._operations import OperationLoopDetector

STRING = {"type": "string"}
POSITIVE = {"type": "integer", "minimum": 1}
LIMIT = dict(POSITIVE, maximum=200)
CELL = {"type": "string", "pattern": "^[A-Z]{1,3}[1-9][0-9]{0,6}$"}
EDITS = {"type": "array", "minItems": 1, "maxItems": 128,
         "items": {"type": "object", "additionalProperties": False, "required": ["sheet", "cell"],
                   "properties": {"sheet": TEXT, "cell": CELL,
                                  "formula": dict(TEXT, description="Calc syntax with = and semicolons, e.g. =MAX(0;D2-C2)"),
                                  "value": {"type": ["string", "number", "null"]}}}}
PROPS = {
    "list_directory": ("List up to 200 entries in a folder. Default is the workspace root.", {"path": TEXT}, ()),
    "read_file": ("Read up to 200 numbered lines from a UTF-8 file. Lines start at 1.",
                  {"path": TEXT, "start": POSITIVE, "count": LIMIT}, ("path",)),
    "find_text": ("Find lines matching a regular expression in one UTF-8 file.",
                  {"path": TEXT, "pattern": TEXT, "limit": LIMIT}, ("path", "pattern")),
    "write_file": ("Create a new UTF-8 file. Existing files are never replaced.",
                   {"path": TEXT, "text": STRING}, ("path", "text")),
    "replace_text": ("Replace exactly one occurrence of old with new in a UTF-8 file.",
                     {"path": TEXT, "old": TEXT, "new": STRING}, ("path", "old", "new")),
    "drawio_save": ("Create a new .drawio file using uncompressed mxfile XML with mxGraphModel/root.",
                    {"output_path": TEXT, "xml": TEXT}, ("output_path", "xml")),
    "odt_create": ("Create a new Writer document from paragraphs.",
                   {"output_path": TEXT, "paragraphs": {"type": "array", "minItems": 1, "maxItems": 64,
                    "items": {"type": "object", "additionalProperties": False, "required": ["text"],
                              "properties": {"text": TEXT, "role": {"enum": ["title", "body"]},
                                             "align": {"enum": ["left", "right", "center", "justify"]}}}}},
                   ("output_path", "paragraphs")),
    "ods_create": ("Create a blank Calc workbook. Default sheet name is Sheet1.",
                   {"output_path": TEXT, "sheet": TEXT}, ("output_path",)),
    "ods_inspect": ("List Calc sheets, dimensions and revision.", {"path": TEXT}, ("path",)),
    "ods_read": ("Read a small A1 cell range in a Calc sheet.",
                 {"path": TEXT, "sheet": TEXT, "range": TEXT}, ("path", "sheet", "range")),
    "ods_edit": ("Edit cells in a new Calc copy. Use the source revision and one value or formula per cell.",
                 {"path": TEXT, "output_path": TEXT, "revision": TEXT,
                  "edits": EDITS},
                 ("path", "output_path", "revision", "edits")),
}
WRITES = {"write_file", "replace_text", "drawio_save", "odt_create", "ods_create", "ods_edit"}
GROUPS = {
    "filesystem": ("list_directory", "read_file", "find_text", "write_file", "replace_text"),
    "drawio": ("drawio_save",),
    "office": ("odt_create", "ods_create", "ods_inspect", "ods_read", "ods_edit"),
}


def _workspace(context):
    if context.get("workspace") is None:
        raise ValueError("This module requires --workdir.")
    return context["workspace"]


def _group(name, settings, context):
    if settings:
        raise ValueError(f"{name} takes no settings")
    workspace = _workspace(context)

    def tool(operation):
        description, fields, required = PROPS[operation]
        if operation == "ods_create" and "ods_edit" in context.get("allow", ()):
            description = ("Create a new Calc workbook with initial values and formulas in edits. "
                           "Default sheet is Sheet1. Supply all cells now. Existing files cannot be overwritten.")
            fields = dict(fields, edits=EDITS)

        def invoke(args, ctx):
            if operation == "ods_create" and "edits" in args:
                permitted = context.get("tool_filter")
                if "edits" not in fields or (permitted and not permitted("ods_edit")):
                    return Outcome({"error": "Initial cells require ods_edit permission."})
            return Outcome(workspace.call(operation, args, writable=operation in WRITES,
                                          timeout=55 if name == "office" else 15))
        return declare(operation, description, fields, required, invoke, programmatic=True)

    return StaticModule(name, Contribution(tools=tuple(tool(op) for op in GROUPS[name]),
                        system_instructions="Use relative paths under /work. Inspect results before claiming success."))


def filesystem(*, settings, context):
    return _group("filesystem", settings, context)


def drawio(*, settings, context):
    return _group("drawio", settings, context)


def office(*, settings, context):
    return _group("office", settings, context)


def shell(*, settings, context):
    if settings:
        raise ValueError("Shell takes no settings")
    tool = declare("shell", "Run Bash in /work under the current folder and network policy. No GPU or KVM. Timeout in seconds.",
                   {"command": TEXT, "timeout": dict(POSITIVE, maximum=120)}, ("command",), _workspace(context).shell, programmatic=True)
    return StaticModule("shell", Contribution(tools=(tool,), system_instructions=(
        "Use python3. Each command starts fresh. Check exit_code and timed_out. "
        "If output_withheld is true, use a narrower query.")))


class ProjectMap:
    name = "project_map"

    def __init__(self, workspace, ignored, preview):
        self.workspace, self.ignored, self.preview = workspace, ignored, preview
        self.epoch = None

    def on_event(self, event):
        if event.kind == "session_started":
            return Contribution()
        if event.kind == "prepare_turn" and self.epoch != event.context_epoch:
            result = {} if self.preview else self.workspace.call("project_map", {"ignore_dirs": self.ignored})
            self.epoch = event.context_epoch
            return Contribution(system_instructions="Project Map is a Python navigation snapshot. Verify current files before editing.",
                                prefix={"navigation": result.get("text") or result.get("error", "Preview only")})


def project_map(*, settings, context):
    ignored = settings.get("ignore_dirs", [])
    if set(settings) - {"ignore_dirs"} or type(ignored) is not list or any(
            type(n) is not str or not n or "/" in n for n in ignored):
        raise ValueError("Use a list of directory names for ignore_dirs")
    return ProjectMap(_workspace(context), ignored, context.get("preview", False))


class ReasoningCode:
    name = "reasoning_code"

    def __init__(self, workspace):
        self.workspace = workspace
        self.store = ReasoningCodeStore()
        self.tool = declare("write_code_from_reasoning", "Write one fenced block to a relative file path.",
                            {"destination": TEXT, "mode": {"enum": ["create", "overwrite"]},
                             "block_index": POSITIVE, "block_ref": TEXT}, ("destination", "mode"), self.write)

    def on_event(self, event):
        if event.kind == "context_reset":
            self.store.clear()
        elif event.kind == "turn_completed":
            self.store.capture((event.data["turn"].response or {}).get("reasoning_content") or "")
        elif event.kind != "session_started":
            return
        return Contribution(tools=(self.tool,), system_instructions=(
            "Use a closed Markdown fence from your current reasoning. Select block_index starting at 1 "
            "when multiple blocks exist, or use a saved block_ref. Overwrite replaces the entire file."),
            message="Saved block references: " + ", ".join(self.store.blocks) if self.store.blocks else "")

    def write(self, args, ctx):
        try:
            validate_reference(dict(args, action="write_code_from_reasoning"))
            text = (self.store.get(args["block_ref"]) if "block_ref" in args else
                    extract_code_block(ctx.response.get("reasoning_content") or "", args.get("block_index")))
        except AgentError as exc:
            return Outcome({"error": str(exc)})
        return Outcome(self.workspace.call("write_file", {"path": args["destination"], "mode": args["mode"],
                                                          "text": text}, writable=True))


def reasoning_code(*, settings, context):
    if settings:
        raise ValueError("Reasoning Code takes no settings")
    return ReasoningCode(_workspace(context))


class LoopDetection:
    name = "loop_detection"

    def __init__(self):
        self.detector = OperationLoopDetector()

    def on_event(self, event):
        if event.kind in ("session_started", "context_reset"):
            self.detector.clear()
            return Contribution()
        if event.kind == "turn_completed":
            turn = event.data["turn"]
            if not turn.action or turn.result["finished"]:
                self.detector.clear()
            elif self.detector.feed(turn.action["action"], turn.action, turn.result["value"], step=turn.turn_id):
                self.detector.clear()
                return Contribution(message="The same action/result cycle repeated three times. Inspect the evidence and change approach.")
            return Contribution()


def loop_detection(*, settings, context):
    if settings:
        raise ValueError("Loop detection takes no settings")
    return LoopDetection()


class Images:
    name = "images"

    def __init__(self, workspace):
        self.workspace = workspace
        self.pending = None
        self.tool = declare("view_image", "Inspect a PNG, JPEG or WebP in the workspace.",
                            {"path": TEXT}, ("path",), self.view)

    def view(self, args, ctx):
        from pavlusha_core.tools import Observation
        result = self.workspace.call("view_image", args)
        image = result.pop("image", None)
        if image:
            self.pending = Observation(text="Image: " + args["path"][:512], image=image)
        return Outcome(result)

    def on_event(self, event):
        if event.kind in ("session_started", "context_reset", "turn_completed"):
            observations = (self.pending,) if self.pending and event.kind == "turn_completed" else ()
            self.pending = None
            return Contribution(tools=(self.tool,), observations=observations,
                                system_instructions="A successful view_image adds a scaled preview to the next request.")


def images(*, settings, context):
    if settings:
        raise ValueError("Images takes no settings")
    return Images(_workspace(context))
