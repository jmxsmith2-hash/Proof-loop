"""Guards for the always-on server (``proofloop printers serve``, Docker), which listens on the network.

Without an access token, anyone who can reach that server can use it. These keep out two things that
need no access to your network at all: another website you have open, driving the server from your
browser; and a backup (it holds your printers' access codes and every password) being downloaded or
restored from another computer. With ``app_token`` set, the token does both jobs.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from proofloop.monitor.service import App

# Names that only your own network (or your own Tailscale) can give an address. Any other name with a
# dot in it may belong to a website, which can point it at this computer (DNS rebinding).
HOME_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localhost", ".fritz.box", ".ts.net")
READ_ONLY = ("GET", "HEAD", "OPTIONS")
SECRET_PATHS = ("/api/backup", "/api/restore")


def _own_names() -> set[str]:
    return {socket.gethostname().lower(), socket.getfqdn().lower()}


def home_address(host_header: str, own_names: set[str]) -> bool:
    """Is this ``Host`` an address on your network, not a name a website could point at it?"""
    try:
        host = (urlsplit("//" + host_header).hostname or "").rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        return "." not in host or host.endswith(HOME_SUFFIXES) or host in own_names


def _from_this_page(request: Request) -> bool:
    """Browsers say where a change was asked from; programs (curl, the MCP server) say nothing."""
    if request.headers.get("sec-fetch-site") == "same-origin":
        return True
    origin = request.headers.get("origin")
    return origin is None or urlsplit(origin).netloc.lower() == request.headers.get("host", "").lower()


def _this_computer(request: Request) -> bool:
    try:
        return request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def protect(api: FastAPI, app: App) -> FastAPI:
    own = _own_names()

    def refuse(detail: str) -> JSONResponse:
        return JSONResponse({"detail": detail}, status_code=403)

    @api.middleware("http")
    async def guard(request: Request, call_next):
        if not app.settings.app_token:
            if not home_address(request.headers.get("host", ""), own):
                return refuse("open ProofLoop by this computer's IP address or local name, or set app_token "
                              "in settings.json to use another name")
            if request.method not in READ_ONLY and not _from_this_page(request):
                return refuse("requests must come from ProofLoop's own page")
            if request.scope["path"] in SECRET_PATHS and not _this_computer(request):
                return refuse("a backup holds your printers' access codes: set app_token in settings.json to "
                              "download or restore one from another computer")
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    return api
