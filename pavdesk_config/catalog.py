"""The fixed web catalog. Profiles cannot supply import paths."""
from pavdesk_modules import android9, browser, builtin, collaboration, expert, gpu_shell, gui, interactive, memory, orchestration, processes, programmatic, project_state, workspace
from pavdesk_modules.workspace import GROUPS
from pavdesk_modules import dexter, resources

FACTORIES = {
    "web_get": resources.web_get, "device_shell": resources.device_shell,
    "memory": memory.create_extension,
    "android9": android9.create_extension,
    "browser": browser.create_extension,
    "gui": gui.create_extension,
    "dexter": dexter.create_extension,
    "collaboration": collaboration.create_extension,
    "processes": processes.create_extension, "gpu_shell": gpu_shell.create_extension,
    "orchestration": orchestration.create_extension, "programmatic": programmatic.create_extension,
    "guidance": builtin.guidance, "count": builtin.count, "finish": builtin.finish,
    "project_state": project_state.create_extension, "interactive": interactive.create_extension,
    "filesystem": workspace.filesystem, "project_map": workspace.project_map, "shell": workspace.shell,
    "reasoning_code": workspace.reasoning_code, "loop_detection": workspace.loop_detection,
    "expert": expert.create_extension, "images": workspace.images,
    "drawio": workspace.drawio, "office": workspace.office,
}


def module(label, description, *tools, fields=(), workspace=False, task=False):
    return dict(label=label, description=description, fields=list(fields), tools=list(tools),
                workspace=workspace, task=bool(tools) or task)


CATALOG = {
    "web_get": module("Web GET", "Read text from HTTP(S) URLs. Requires network access in Security.", "web_get"),
    "device_shell": module("Device Shell", "Run Bash with one authorized device.", "device_shell", workspace=True),
    "memory": module("Memory", "Read global and current conversation notes. Results can reach the model and saved history.",
                     "memory_list", "memory_search", "memory_read"),
    "guidance": module("Guidance", "Add instructions to the system prompt.", fields=("instructions",)),
    "count": module("Count", "Count characters in text.", "count"),
    "finish": module("Finish", "End a task without a project plan.", "finish"),
    "project_state": module("Project State", "Plan, review and finish a project. Replaces standalone Finish.",
                            "project_init", "project_update", "project_review_complete", "finish", fields=("review_every",)),
    "collaboration": module("Collaboration", "Create two linked conversations with this profile. Share messages, a plan and finish votes.",
                            *collaboration.TOOLS),
    "interactive": module("Interactive", "Pause for a user decision and continue on the next message.", "ask_user"),
    "filesystem": module("Files", "Read, search or change UTF-8 files.", *GROUPS["filesystem"], workspace=True),
    "project_map": module("Project Map", "Include Python paths and symbols in the prompt. Refresh after reset.",
                          fields=("ignore_dirs",), workspace=True),
    "shell": module("Shell", "Run Bash. Check folder and network access in Security → Sandbox.",
                    "shell", workspace=True),
    "processes": module("Processes", "Run persistent commands with workspace write access. No network.",
                        "process_start", "process_status", "process_logs", "process_stop", workspace=True),
    "gpu_shell": module("GPU Shell", "Run commands with workspace write access on the --gpu-uuid device.",
                        "shell_gpu", workspace=True),
    "orchestration": module("Orchestration", "Delegate selected files to a child. Collect can overwrite or delete files.",
                            "delegate_agent", "collect_agent", workspace=True),
    "programmatic": module("Programmatic", "Python can read, overwrite and delete workspace files directly. No network.",
                           "execute_program", fields=(*programmatic.LIMITS, "allowed_tools"), workspace=True),
    "reasoning_code": module("Reasoning Code", "Create or overwrite files from fenced model output.",
                             "write_code_from_reasoning", workspace=True),
    "loop_detection": module("Loop Detection", "Warn about repeated action and result cycles.", task=True),
    "expert": module("Expert", "Ask a separate local model using explicit context. Five calls per instance.",
                     "ask_expert", fields=("base_url", "model")),
    "android9": module("Android 9", "Headless emulator. Launch settings control host network, KVM and ADB changes. Prepare accepts SDK licenses.",
                       *("android_" + action for action in (
                           "check", "build_check", "prepare", "start", "status", "logs", "stop", "view",
                           "hierarchy", "tap_element", "tap", "text", "key", "adb")), workspace=True),
    "gui": module("GUI", "Run commands with workspace write access on a private display. Requires vision. No host network.",
                  *gui.SPECS, workspace=True),
    "dexter": module("Dexter", "Perform one mouse gesture by instruction on the private GUI. Sends frames to local Dexter. Requires GUI, Network, Run programs and --dexter-port.",
                     "gui_act", workspace=True),
    "browser": module("Browser", "Use the page selected by --browser-config. Diagnostics may contain private data. JavaScript can change the page.",
                      "browser_diagnostics", "browser_evaluate"),
    "images": module("Images", "Send an image preview on the next request. Requires vision support.",
                     "view_image", workspace=True),
    "drawio": module("Draw.io", "Create editable diagram files from XML.", *GROUPS["drawio"], workspace=True),
    "office": module("Office", "Create Writer documents and work with Calc sheets using LibreOffice.",
                     *GROUPS["office"], workspace=True),
}


CATALOG["programmatic"]["limits"] = programmatic.LIMITS
CATALOG["programmatic"]["targets"] = ["browser_diagnostics"] + [
    tool for name in ("count", "filesystem", "shell", "office", "drawio", "orchestration")
    for tool in CATALOG[name]["tools"]
]


def needs_workspace(profile):
    return any(CATALOG[name]["workspace"] for name in profile["modules"])
