"""One stateless consultant. Browser profiles can only target a local model."""
from types import SimpleNamespace
from urllib.parse import urlsplit

from pavlusha_core.tools import Outcome, TEXT, declare
from ._expert import Expert
from .assembly import Contribution
from .builtin import StaticModule


def check_local(settings):
    if set(settings) != {"base_url", "model"}:
        raise ValueError("Provide the expert URL and model.")
    url = urlsplit(settings["base_url"])
    if (url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "localhost", "::1")
            or url.username is not None or url.query or url.fragment or not url.path.rstrip("/").endswith("/v1")
            or url.port == 0 or not settings["model"].strip()):
        raise ValueError("Use a local expert URL ending in /v1 and a model name.")


def create_extension(*, settings, context):
    local = context.get("local_expert", False)
    if local:
        check_local(settings)
        settings = dict(settings, allow_network=True, api_key_env=None)
    allowed = {"base_url", "model", "api_key_env", "max_tokens", "reasoning_effort",
               "max_calls", "timeout", "transport", "allow_network"}
    if set(settings) - allowed or type(settings.get("allow_network", False)) is not bool:
        raise ValueError("Invalid expert settings")
    options = {"expert_" + k: v for k, v in settings.items() if k != "allow_network"}
    expert = Expert(SimpleNamespace(**options, network=settings.get("allow_network", False)))

    def invoke(args, ctx):
        return Outcome(expert.ask(args["question"], args["context"]))

    tool = declare("ask_expert", "Ask a separate consultant a question with explicit text context.",
                   {"question": TEXT, "context": {"type": "string"}}, ("question", "context"), invoke)
    return StaticModule("expert", Contribution(tools=(tool,), system_instructions=(
        "Send only the question and relevant context. Verify the consultant's advice.")))
