"""Loopback HTTP transport for PavDesk."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import secrets

from pavdesk_config import CATALOG, ConfigError
from pavdesk_meta.settings import SettingsError
from pavlusha_core.types import AgentError


def create_server(app, port=8766):
    """Adapted from the base Pavlusha web launcher's host and token checks."""
    token = secrets.token_urlsafe(32)
    private = bool(app.has_meta or (app.configurator and (app.configurator.workspace or app.configurator.browser)))
    assets = {
        "/": ("index.html", "text/html"),
        "/app.js": ("app.js", "text/javascript"),
        "/meta.js": ("meta.js", "text/javascript"),
        "/style.css": ("style.css", "text/css"),
        "/config.js": ("config.js", "text/javascript"),
        "/club.webp": ("club.webp", "image/webp"),
        "/pavlusha.webp": ("pavlusha.webp", "image/webp"),
        "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def reply(self, status, value, mime="application/json"):
            if mime == "application/json":
                value = json.dumps(value)
            if isinstance(value, bytes):
                body = value
            else:
                body = value.encode()
                mime += "; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def allowed(self):
            host = self.headers.get("Host", "")
            return (host in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")
                    and self.headers.get("Origin", "http://" + host) == "http://" + host)

        def do_GET(self):
            if not self.allowed():
                return self.reply(403, {})
            if self.path not in assets:
                return self.reply(404, {})
            file, mime = assets[self.path]
            asset = files("pavdesk_web").joinpath(file)
            if mime.startswith("image/"):
                return self.reply(200, asset.read_bytes(), mime)
            text = asset.read_text(encoding="utf-8")
            self.reply(200, text.replace("__TOKEN__", "" if private else token), mime)

        def do_POST(self):
            if not self.allowed() or self.headers.get("X-PavDesk-Token") != token:
                return self.reply(403, {"error": "Open the private link printed at launch." if private else "Access denied. Reload the page."})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 512000 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError
                key = data.get("id")
                if key is not None and not isinstance(key, str):
                    raise ValueError
                if self.path == "/api/security":
                    return self.reply(200, app.security_view())
                if self.path == "/api/security-save":
                    try:
                        app.configure_security(data.get("settings"), data.get("previous"))
                    except ValueError as exc:
                        return self.reply(400, {"error": str(exc)})
                    return self.reply(200, {})
                if self.path == "/api/state":
                    args = {k: data[k] for k in ("after", "known", "epoch", "revision") if k in data}
                    if any(type(v) is not int for v in args.values()):
                        raise ValueError
                    return self.reply(200, app.snapshot(key, current_only=True, **args))
                if app.has_meta and key == "meta" and self.path == "/api/meta-view":
                    return self.reply(200, app.meta_view(data))
                if self.path == "/api/image":
                    return self.reply(200, app.image(key))
                if self.path == "/api/context":
                    return self.reply(200, app.prompt(key))
                config = app.configurator
                if config and self.path == "/api/config":
                    return self.reply(200, dict(initial=config.initial, current=app.profile(key),
                                                modules=CATALOG, gpu=bool(config.workspace and config.workspace.gpu_uuid),
                                                blocked=[name for spec in CATALOG.values() for name in spec["tools"]
                                                         if not app.security.ordinary(name)],
                                                dexter=bool(config.workspace and config.workspace.dexter_port),
                                                devices=bool(config.workspace and config.workspace.devices),
                                                browser=bool(config.browser),
                                                evaluate=bool(config.browser and config.browser.allow_evaluate),
                                                workspace=config.workspace.root.name if config.workspace else None,
                                                templates=config.templates.list()))
                if config and self.path == "/api/preview":
                    return self.reply(200, config.preview(data.get("profile"), tool_filter=app.security.ordinary))
                if config and self.path == "/api/save-template":
                    config.templates.save(data.get("name"), data.get("profile"), replace=data.get("replace"))
                    return self.reply(200, config.templates.list())
                if config and self.path == "/api/delete-template":
                    config.templates.delete(data.get("name"))
                    return self.reply(200, config.templates.list())
                if self.path == "/api/create":
                    return self.reply(200, {"id": app.create(profile=data.get("profile"))})
                if app.has_meta and key == "meta" and self.path == "/api/meta-settings":
                    app.configure_meta(data.get("settings"))
                elif self.path == "/api/rename":
                    app.rename(key, data.get("title"))
                elif self.path == "/api/delete":
                    app.delete(key)
                elif self.path in ("/api/chat", "/api/stop", "/api/reset", "/api/mode",
                                  "/api/sleep_now", "/api/sleep_pause", "/api/sleep_resume"):
                    app.command(key, self.path[5:], data)
                else:
                    return self.reply(404, {})
                self.reply(200, {})
            except (ConfigError, SettingsError) as exc:
                self.reply(400, {"error": str(exc)})
            except (AgentError, OSError):
                self.reply(500, {"error": "Conversation unavailable. Check storage and server settings."})
            except RuntimeError as exc:
                self.reply(409, {"error": str(exc)})
            except (ValueError, RecursionError):
                self.reply(400, {"error": "Invalid request."})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.launch_url = f"http://127.0.0.1:{server.server_port}/" + ("#" + token if private else "")
    return server
