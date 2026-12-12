"""Loopback HTTP transport for PavDesk."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import secrets

from pavlusha_core.types import AgentError


def create_server(app, port=8766):
    """Adapted from the base Pavlusha web launcher's host and token checks."""
    token = secrets.token_urlsafe(32)
    assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
              "/style.css": ("style.css", "text/css")}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def reply(self, status, value, mime="application/json"):
            body = (json.dumps(value) if mime == "application/json" else value).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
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
            text = files("pavdesk_web").joinpath(file).read_text(encoding="utf-8")
            self.reply(200, text.replace("__TOKEN__", token), mime)

        def do_POST(self):
            if not self.allowed() or self.headers.get("X-PavDesk-Token") != token:
                return self.reply(403, {"error": "Access denied. Reload the page."})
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
                if self.path == "/api/state":
                    args = {k: data[k] for k in ("after", "known", "epoch", "revision") if k in data}
                    if any(type(v) is not int for v in args.values()):
                        raise ValueError
                    return self.reply(200, app.snapshot(key, **args))
                if self.path == "/api/context":
                    return self.reply(200, app.prompt(key))
                if self.path == "/api/create":
                    return self.reply(200, {"id": app.create()})
                if self.path == "/api/rename":
                    app.rename(key, data.get("title"))
                elif self.path == "/api/delete":
                    app.delete(key)
                elif self.path in ("/api/chat", "/api/stop", "/api/reset", "/api/mode"):
                    app.command(key, self.path[5:], data)
                else:
                    return self.reply(404, {})
                self.reply(200, {})
            except (AgentError, OSError):
                self.reply(500, {"error": "Conversation unavailable. Check storage and server settings."})
            except RuntimeError as exc:
                self.reply(409, {"error": str(exc)})
            except (ValueError, RecursionError):
                self.reply(400, {"error": "Invalid request."})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
