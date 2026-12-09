"""Loopback dashboard backed by the same private coordinator commands as the CLI."""

from __future__ import annotations

import hmac
import json
import secrets
import socket
import stat
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from .workspace import Denied, private_directory, project_directory

MAX_BODY = 16 * 1024
READ = {
    "project-info",
    "work-show",
    "work-list",
    "dashboard-overview",
    "dashboard-graph",
    "workflow-roles",
    "workflow-show",
    "workflow-events",
}
ACTION = {
    "work-propose",
    "work-send",
    "work-build",
    "work-validate",
    "work-integrate",
    "work-replan",
    "work-repair",
    "workflow-approve",
    "workflow-run",
    "workflow-pause",
    "model-cancel",
    "change-cancel",
    "engineering-propose",
    "role-configure",
    "role-model",
}
Rpc = Callable[[Path, dict[str, str | int]], object]
Manage = Callable[[str, dict[str, str | int]], object]
PROJECT_ACTIONS = {"project-open", "project-create", "project-register"}


class DashboardServer(ThreadingHTTPServer):
    request_queue_size = 8
    daemon_threads = True

    def __init__(self, state: Path, rpc: Rpc, port: int, manager: Manage | None = None) -> None:
        self.state = state
        self.rpc = rpc
        self.manager = manager
        self.bootstrap = secrets.token_urlsafe(32)
        self.session = ""
        self.csrf = ""
        self.expires = 0.0
        self.guard = threading.Lock()
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        sock, address = super().get_request()
        sock.settimeout(5)
        return sock, address

    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        if not self.slots.acquire(blocking=False):
            if isinstance(request, socket.socket):
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def login(self, token: str) -> tuple[str, str]:
        with self.guard:
            if not self.bootstrap or not hmac.compare_digest(self.bootstrap, token):
                raise Denied("dashboard sign-in failed")
            self.bootstrap = ""
            self.session = secrets.token_urlsafe(32)
            self.csrf = secrets.token_urlsafe(32)
            self.expires = time.monotonic() + 8 * 60 * 60
            return self.session, self.csrf

    def projects(self) -> list[str]:
        names = []
        for path in self.state.iterdir():
            try:
                private_directory(project_directory(self.state, path.name))
                if self.manager is not None and (path / "state.sqlite3").is_file():
                    names.append(path.name)
                elif stat.S_ISSOCK((path / "control.sock").lstat().st_mode):
                    names.append(path.name)
            except (Denied, OSError):
                continue
        return sorted(names)[:100]


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "AgentHarness"
    sys_version = ""

    @property
    def dashboard(self) -> DashboardServer:
        return cast(DashboardServer, self.server)

    def log_message(self, *args: object) -> None:
        return

    def reply(
        self,
        status: int,
        payload: bytes | object,
        content_type: str = "application/json",
        *,
        cookie: str | None = None,
    ) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self) -> bool:
        return self.headers.get_all("Host") == [self.dashboard.host]

    def authenticated(self) -> bool:
        headers = self.headers.get_all("Cookie") or []
        if len(headers) != 1 or len(headers[0]) > 4096:
            return False
        try:
            cookie: SimpleCookie = SimpleCookie(headers[0])
            candidate = cookie.get("ah_session")
        except CookieError:
            return False
        server = self.dashboard
        with server.guard:
            return bool(
                candidate
                and server.session
                and time.monotonic() < server.expires
                and hmac.compare_digest(candidate.value, server.session)
            )

    def do_GET(self) -> None:
        if not self.host_ok():
            self.reply(HTTPStatus.FORBIDDEN, {"error": "invalid host"})
            return
        path = urlsplit(self.path).path
        assets = {
            "/": ("dashboard.html", "text/html; charset=utf-8"),
            "/dashboard.js": ("dashboard.js", "application/javascript; charset=utf-8"),
            "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
        }
        if path in assets:
            name, content_type = assets[path]
            self.reply(200, Path(__file__).with_name(name).read_bytes(), content_type)
        elif path == "/projects" and self.authenticated():
            self.reply(
                200,
                {
                    "projects": self.dashboard.projects(),
                    "management": self.dashboard.manager is not None,
                },
            )
        else:
            self.reply(HTTPStatus.NOT_FOUND, {"error": "route unavailable"})

    def body(self) -> object:
        lengths = self.headers.get_all("Content-Length") or []
        if (
            self.headers.get("Transfer-Encoding") is not None
            or self.headers.get_all("Content-Type") != ["application/json"]
            or len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or not 0 < int(lengths[0]) <= MAX_BODY
        ):
            raise Denied("invalid request body")
        return json.loads(self.rfile.read(int(lengths[0])))

    def do_POST(self) -> None:
        if not self.host_ok() or self.headers.get_all("Origin") != [self.dashboard.origin]:
            self.reply(HTTPStatus.FORBIDDEN, {"error": "invalid request origin"})
            return
        try:
            if self.path == "/session":
                payload = self.body()
                token = payload.get("token") if isinstance(payload, dict) else None
                if not isinstance(token, str) or not token.isascii() or len(token) != 43:
                    raise Denied("dashboard sign-in failed")
                session, nonce = self.dashboard.login(token)
                self.reply(
                    200,
                    {"csrf": nonce},
                    cookie=f"ah_session={session}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800",
                )
                return
            if self.path != "/rpc" or not self.authenticated():
                self.reply(HTTPStatus.UNAUTHORIZED, {"error": "sign-in required"})
                return
            csrf = self.headers.get_all("X-AH-CSRF") or []
            if (
                len(csrf) != 1
                or not csrf[0].isascii()
                or not hmac.compare_digest(csrf[0], self.dashboard.csrf)
            ):
                self.reply(HTTPStatus.FORBIDDEN, {"error": "invalid request token"})
                return
            message = self.body()
            if not isinstance(message, dict) or message.keys() != {"project", "request"}:
                raise Denied("invalid coordinator request")
            project, payload = message["project"], message["request"]
            if not isinstance(project, str) or not isinstance(payload, dict):
                raise Denied("invalid coordinator request")
            operation = payload.get("op")
            if (
                not isinstance(operation, str)
                or operation not in READ | ACTION | PROJECT_ACTIONS
                or not all(
                    isinstance(key, str) and type(value) in {str, int}
                    for key, value in payload.items()
                )
            ):
                raise Denied("operation unavailable in the dashboard")
            directory = project_directory(self.dashboard.state, project)
            if operation in PROJECT_ACTIONS:
                if self.dashboard.manager is None:
                    raise Denied("Use the start command to manage projects in the dashboard")
                result = self.dashboard.manager(project, payload)
            else:
                result = self.dashboard.rpc(directory, payload)
            self.reply(200, {"result": result})
        except (Denied, OSError, ValueError, RecursionError) as error:
            public = (
                str(error)
                if isinstance(error, Denied)
                else "invalid request or coordinator unavailable"
            )
            self.reply(HTTPStatus.BAD_REQUEST, {"error": public})


def serve_dashboard(
    state: Path, rpc: Rpc, port: int, launch_file: Path, manager: Manage | None = None
) -> None:
    private_directory(state)
    parent = launch_file.parent.resolve(strict=True)
    if not parent.is_relative_to(state.resolve()):
        raise Denied("launch link must be written inside private harness state")
    private_directory(parent)
    with DashboardServer(state, rpc, port, manager) as server:
        with launch_file.open("x") as handle:
            launch_file.chmod(0o600)
            handle.write(f"{server.origin}/#token={server.bootstrap}\n")
        print(f"Dashboard launched. Open the link in {launch_file}.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            launch_file.unlink(missing_ok=True)
