"""The machine's one web server: a JSON API, two SSE streams, the static UI and what makes it installable.

    GET  /api/ping                            is this a factory server, version, commit, its VS Code extension fingerprint
    GET  /api/state                           every repository on the list, with its jobs, queue and totals
    GET  /api/events                          SSE: every repository's job, run, issues and notice events
    POST /api/repos/sync                      re-read the machine's list of repositories
    POST /api/repos                           {"path"}: put a repository on the list (Settings view)
    POST /api/repos/remove                    {"name"}: take a repository off the list; its folder is untouched
    GET  /api/settings                        config.toml's settings with their defaults and serve flags, the
                                              machine folder, whether a login token is saved, whether this page may write
    POST /api/settings                        {"host"?, "port"?, "native"?}: change config.toml
    POST /api/shutdown                        {}: stop the server as `factory stop` does, ending the menu bar icon
                                              too (Settings view); answers 202 {"stopping": true}

Everything about one repository is under /api/repos/{repo}:

    GET  …/state                              jobs, queue, totals
    GET  …/denials                            every job's refused tool calls, grouped by pattern
    GET  …/requests                           how often each step stopped a job for a person, and why
    GET  …/pipeline                           the pipeline as this repository's config sets it up
    GET  …/tests                              the checks, path rules, reviewers and every wait for a PR's checks
    GET  …/usage?period=all|7d|30d            tokens, cost and time by step, model, round and job
    GET  …/jobs/{id}                          one job, with its files
    GET  …/jobs/{id}/changes                  the files the job's branch changes since its merge-base with the base
    GET  …/jobs/{id}/runs/{run}/stream        SSE: one run's output, replayed then live
    GET  …/jobs/{id}/files/{path}             a file the job wrote
    POST …/queue/refresh | …/issues/{n}/run
    POST …/queue/auto                         {"on": true | false}: turn the repository's auto-refresh on or off
    POST …/queue/order                        {"order": [n, …]}: save the Queue column's order; [] resets it
    POST …/jobs/{id}/{feedback|answer|reject|merge|cancel|pause|unpause|resume}
    POST …/jobs/{id}/follow-ups/{fid}         {"status": "open" | "dismissed"}: restore or dismiss a suggested follow-up
    POST …/jobs/{id}/follow-ups/{fid}/file    file a suggested follow-up as a queued GitHub issue
    POST …/outside-prs                        {"pr": n}: put a pull request made outside the factory in the merge
                                              queue; only with the machine's local token (`factory queue-pr`)
    GET  …/outside-prs/{n}                    where that pull request stands: queued, merging, needs-you, merged, removed
    POST …/outside-prs/{n}/{retry|remove}     queue it again after it needed you, or take it out of the queue

/manifest.webmanifest and /sw.js let a browser install the page as an app; the
service worker's only job is to show static/offline.html when the server isn't running.

The server binds to localhost and answers only to a loopback Host, plus the
machine's tailnet name while `factory serve --tailnet` shares it. Requests that change anything must be JSON and
come from the page itself, so another website can't drive the factory. The four
routes that change the machine (POST /api/repos, /api/repos/remove, /api/settings and /api/shutdown)
also refuse anything that doesn't come from this computer, by both its Host header and
its peer address: they decide where the server listens and which folders agents run in,
and `--host` lets a remote client send any Host it likes. While the page is shared on the
tailnet, or `factory serve --tailnet` has a `tailscale serve` that hasn't started sharing yet, they refuse
everything, because Tailscale's proxy makes every request look local.

POST …/outside-prs, which merges a pull request no agent looked at, goes by neither: it needs the machine's local
token (`machine.local_token`, a file only this computer's user can read, out of the agents' sandbox), which
`factory queue-pr` sends. So it works while the page is shared, and only for programs this user runs here.

While the page is shared, the `Tailscale-User-Login` header that `tailscale serve` adds says who is acting
(`actor`): if config.toml's `[server] tailnet_users` lists logins, any other login is refused on every path,
and each job records which login ran, answered, sent feedback on, rejected, merged, cancelled, paused,
unpaused or resumed it.
A request without the header (this computer, or a tagged device) is let through and recorded as no one.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import os
import signal
from collections.abc import Callable
from contextlib import asynccontextmanager
from email.header import decode_header, make_header
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from . import __version__, input_requests, machine, pipeline, revision, vsix
from .budget import RateLimited
from .config import ConfigError
from .factory import Factory
from .hub import Hub, UnknownRepo
from .machine import LOCAL_TOKEN_HEADER
from .store import Refused

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
UNCACHED = ("/", "/sw.js", "/manifest.webmanifest")
# Who may show the page in a frame, so another website can't frame it and trick a click on its buttons.
# 'self': the page itself. vscode-webview: the VS Code webview iframe that hosts the embed (?embed=vscode).
# vscode-file: frame-ancestors checks every ancestor, and desktop VS Code's workbench (the webview's parent)
# is served from vscode-file://vscode-app. A normal website can't be served from either VS Code scheme.
FRAME_ANCESTORS = "frame-ancestors 'self' vscode-webview: vscode-file:"
PAGE_PING = 5  # seconds between keep-alives on the page's stream: how soon a closed page stops counting
MAX_LOGIN = 256  # characters of a Tailscale login kept


class Text(BaseModel):
    text: str = ""


class Feedback(BaseModel):
    text: str = ""
    comments: list[dict[str, Any]] = []  # line comments, checked by Factory._check_comments


class FollowUpStatus(BaseModel):
    status: str = ""


NOT_WHILE_SHARED = ("Settings can't be changed from the page while the server runs with `factory serve --tailnet`, "
                    "shared on the tailnet yet or not. Use "
                    "`factory add` and `factory remove`, or edit config.toml in the machine's folder.")


class NotLocal(Exception):
    """A request to change the machine that didn't come from this computer."""


def _host(request: Request) -> str:
    """The Host header's name, without its port or IPv6 brackets."""
    return (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")


def actor(request: Request) -> str | None:
    """The Tailscale login acting, from the `Tailscale-User-Login` header `tailscale serve` adds; None for no
    known user (this computer, or a tagged device). The header is trusted only while the page is shared on the
    tailnet: otherwise anything could send it. The login is RFC 2047-decoded only when the whole value is encoded
    words, so a partly encoded login is kept as it came. The login is untrusted text, kept as data only."""
    if not getattr(request.app.state, "tailnet_host", None):
        return None
    raw = (request.headers.get("tailscale-user-login") or "").strip()
    login = raw
    try:
        if "=?" in raw:
            parts = decode_header(raw)
            if all(charset for _, charset in parts):  # wholly encoded; a plain part means keep it as it came
                login = str(make_header(parts))
    except Exception:  # noqa: BLE001 - a header that won't decode is kept as it came
        login = raw
    return login.strip()[:MAX_LOGIN] or None


def _tailnet_locked(app: FastAPI) -> bool:
    """Whether `factory serve --tailnet` shares the page, or has a `tailscale serve` that may start sharing it."""
    return bool(getattr(app.state, "tailnet_host", None) or getattr(app.state, "tailnet_locked", False))


def is_local(request: Request) -> bool:
    """Whether the request names this computer in its Host header and also comes from it.

    While `factory serve --tailnet` shares the page, no request does: `tailscale serve` is a proxy on this
    computer, so what comes from the tailnet arrives from a loopback address too, with any Host its sender chose.
    """
    if _tailnet_locked(request.app):
        return False
    if _host(request) not in LOOPBACK or request.client is None:
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    return (getattr(peer, "ipv4_mapped", None) or peer).is_loopback


NOT_THIS_USER = ("Only `factory queue-pr`, run on the computer the factory server runs on, can add a pull request "
                 "to the merge queue.")


def from_this_user(request: Request) -> bool:
    """Whether the request carries the machine's local token (`machine.local_token`): only a program run by this
    computer's user can read it. Unlike `is_local`, this holds while the page is shared on the tailnet too."""
    sent = request.headers.get(LOCAL_TOKEN_HEADER) or ""
    return bool(sent) and hmac.compare_digest(sent.encode(), machine.local_token().encode())


def local_only(request: Request) -> None:
    if not is_local(request):
        raise NotLocal()


async def _body(request: Request) -> Any:
    """The raw JSON body, so nothing is coerced on the way in."""
    try:
        return await request.json()
    except ValueError as e:
        raise ConfigError(f"send a JSON body ({e})") from e


def _settings_changes(body: Any) -> dict[str, Any]:
    """The settings a POST /api/settings body asks for, all checked; a ConfigError naming what's wrong otherwise."""
    if not isinstance(body, dict) or not body:
        raise ConfigError("send the settings to change: any of host, port and native")
    if unknown := sorted(set(body) - set(machine.SETTINGS)):
        raise ConfigError(f"unknown setting {', '.join(unknown)}; the page can change host, port and native")
    bad = []
    if "port" in body:
        port = body["port"]
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            bad.append("port must be a whole number from 1 to 65535")
    if "host" in body:
        host = body["host"]
        if not isinstance(host, str) or not host or any(c.isspace() for c in host):
            bad.append("host must be a host name or address, without spaces")
    if "native" in body and not isinstance(body["native"], bool):
        bad.append("native must be true or false")
    if bad:
        raise ConfigError("; ".join(bad))
    return dict(body)


def _queue_order(body: Any) -> list[int]:
    """The issue numbers a POST …/queue/order body gives, in order; a ConfigError saying what to send otherwise."""
    order = body.get("order") if isinstance(body, dict) else None
    if not isinstance(order, list) or not all(isinstance(n, int) and not isinstance(n, bool) for n in order):
        raise ConfigError('send {"order": [issue numbers]}; order must be a list of whole numbers')
    return order


def _auto(body: Any) -> bool:
    """The state a POST …/queue/auto body asks for; a ConfigError saying what to send otherwise."""
    on = body.get("on") if isinstance(body, dict) else None
    if not isinstance(on, bool):
        raise ConfigError('send {"on": true} or {"on": false}')
    return on


def request_exit() -> None:
    """Stop this server as Ctrl-C and `factory stop` do: uvicorn stops, the hub cancels running steps (resumable),
    and `factory serve` releases server.lock on its way out."""
    os.kill(os.getpid(), signal.SIGINT)


def create_app(target: Hub | Factory) -> FastAPI:
    """The app for a hub, or for one factory that already exists (it gets a hub of its own)."""
    hub = target if isinstance(target, Hub) else Hub.of(target)
    static = resources.files("software_factory").joinpath("static")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await hub.start()
        yield
        await hub.stop()

    app = FastAPI(title="Software factory", lifespan=lifespan)
    app.state.hub = hub
    app.state.commit = revision.running().commit  # the commit this server started from, for /api/ping
    app.state.tailnet_host = None  # the machine's tailnet name while `factory serve --tailnet` shares the page
    app.state.tailnet_locked = False  # True once `factory serve --tailnet` has a share, pending or not (cli.py)
    app.state.tailnet_users = ()  # config.toml's [server] tailnet_users: the logins allowed while shared (cli.py)
    app.state.flags = {"host": None, "port": None}  # `factory serve --host/--port`, when given (cli.py)
    app.state.stopping = False  # True once POST /api/shutdown asked to stop; `factory serve` then ends the icon too
    app.mount("/static", StaticFiles(directory=str(static)), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = _host(request).lower()
        tailnet_host = getattr(app.state, "tailnet_host", None)
        if (host not in LOOPBACK and not (tailnet_host and host == tailnet_host)
                and not getattr(app.state, "allow_remote", False)):
            return PlainTextResponse("forbidden host", status_code=403)
        if "tailscale-funnel-request" in request.headers:  # Tailscale marks requests from the public internet
            return PlainTextResponse("not served over Tailscale Funnel", status_code=403)
        users = getattr(app.state, "tailnet_users", ())
        if users and tailnet_host and (login := actor(request)) is not None and login.casefold() not in users:
            return PlainTextResponse("your Tailscale login isn't on this server's tailnet_users list", status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("cross-origin request refused", status_code=403)
            if not (request.headers.get("content-type") or "").startswith("application/json"):
                return PlainTextResponse("send JSON", status_code=415)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = FRAME_ANCESTORS
        if request.url.path in UNCACHED or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(Refused)
    async def refused(request: Request, exc: Refused):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(ConfigError)
    async def misconfigured(request: Request, exc: ConfigError):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(RateLimited)
    async def rate_limited(request: Request, exc: RateLimited):
        return JSONResponse({"error": str(exc)}, status_code=429)

    @app.exception_handler(UnknownRepo)
    async def unknown_repo(request: Request, exc: UnknownRepo):
        return JSONResponse({"error": f"no repository named {exc} on this server's list"}, status_code=404)

    @app.exception_handler(NotLocal)
    async def not_local(request: Request, exc: NotLocal):
        if _tailnet_locked(app):
            return JSONResponse({"error": NOT_WHILE_SHARED}, status_code=403)
        return JSONResponse({"error": "Settings can only be changed from the computer the factory server runs on."},
                            status_code=403)

    @app.exception_handler(Exception)
    async def failed(request: Request, exc: Exception):
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    # ---- the page, and what makes it installable ------------------------------------

    @app.get("/")
    async def index():
        return FileResponse(str(static.joinpath("index.html")))

    @app.get("/manifest.webmanifest")
    async def manifest():
        return FileResponse(str(static.joinpath("manifest.webmanifest")), media_type="application/manifest+json")

    @app.get("/sw.js")
    async def service_worker():
        # Served from the root so its scope is the whole site, not /static/.
        return FileResponse(str(static.joinpath("sw.js")), media_type="text/javascript")

    # ---- the machine ---------------------------------------------------------------

    @app.get("/api/ping")
    async def ping():
        return {"app": "software-factory", "version": __version__, "commit": app.state.commit,
                "vscode_extension": await asyncio.to_thread(vsix.current_fingerprint)}

    @app.get("/api/state")
    async def state():
        return hub.snapshot()

    @app.post("/api/repos/sync")
    async def sync():
        await hub.sync()
        return hub.snapshot()

    @app.post("/api/repos", dependencies=[Depends(local_only)])
    async def add_repo(request: Request):
        body = await _body(request)
        given = body.get("path") if isinstance(body, dict) else None
        if not isinstance(given, str) or not given.strip():
            raise ConfigError("give the repository's path")
        path = Path(given.strip()).expanduser()
        if not path.is_absolute():
            raise ConfigError(f"{given} isn't an absolute path; give the full path to the repository")
        if not path.is_dir():
            raise ConfigError(f"{given} isn't a folder")
        repo, added = machine.add(path)
        await hub.sync()
        return hub.snapshot() | {"name": repo.name, "added": added}

    @app.post("/api/repos/remove", dependencies=[Depends(local_only)])
    async def remove_repo(request: Request):
        body = await _body(request)
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or name not in {r.name for r in machine.repos()}:
            raise UnknownRepo(name)
        machine.remove(name)
        await hub.sync()
        return hub.snapshot() | {"name": name}

    def settings_view(request: Request) -> dict:
        values = machine.settings()
        return {
            "settings": {table: {key: {"value": values[table][key], "default": default,
                                       "flag": app.state.flags.get(key) if table == "server" else None}
                                 for key, default in defaults.items()}
                         for table, defaults in machine.DEFAULTS.items()},
            "home": str(machine.home()),
            "token_saved": (machine.home() / "oauth-token").is_file(),
            "writable": is_local(request),
            "tailnet": _tailnet_locked(app),  # shared on the tailnet, or about to be: never writable
        }

    @app.get("/api/settings")
    async def get_settings(request: Request):
        return settings_view(request)

    @app.post("/api/settings", dependencies=[Depends(local_only)])
    async def post_settings(request: Request):
        changes = _settings_changes(await _body(request))
        machine.save_settings(changes)
        if "native" in changes:
            hub.notifier.enabled = changes["native"]
        return settings_view(request)

    @app.post("/api/shutdown", dependencies=[Depends(local_only)])
    async def shutdown():
        first = not app.state.stopping
        app.state.stopping = True  # the 202 goes out first, then the signal; a second request does nothing more
        return JSONResponse({"stopping": True}, status_code=202,
                            background=BackgroundTask(lambda: request_exit()) if first else None)

    @app.get("/api/events")
    async def events(request: Request, notify: int = 0):
        """Every repository's events. `notify=1` says this page shows its own notifications (see notify.py)."""
        queue, unsubscribe = hub.bus.subscribe(lambda e: e["type"] != "log")

        def opened() -> None:
            hub.pages += 1 if notify else 0

        def closed() -> None:
            unsubscribe()
            hub.pages -= 1 if notify else 0

        return _sse(request, queue, closed, [{"type": "hub", "hub": hub.snapshot()}], opened=opened, ping=PAGE_PING)

    # ---- one repository ------------------------------------------------------------

    def repository(repo: str) -> Factory:
        return hub.get(repo)

    one = APIRouter(prefix="/api/repos/{repo}")

    @one.get("/state")
    async def repo_state(factory: Factory = Depends(repository)):
        return factory.snapshot()

    @one.get("/denials")
    async def denials(factory: Factory = Depends(repository)):
        return factory.denials()

    @one.get("/requests")
    async def repo_requests(factory: Factory = Depends(repository)):
        return input_requests.report(factory.store.jobs.values(), input_requests.stage_labels(factory.config))

    @one.get("/pipeline")
    async def repo_pipeline(factory: Factory = Depends(repository)):
        return pipeline.describe(factory.config)

    @one.get("/tests")
    async def tests(factory: Factory = Depends(repository)):
        return factory.tests()

    @one.get("/usage")
    async def usage(period: str = "all", factory: Factory = Depends(repository)):
        try:
            return factory.usage(period)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    @one.get("/jobs/{job_id}")
    async def job(job_id: str, factory: Factory = Depends(repository)):
        j = factory.store.get(job_id)
        return factory.public(j) | {"files": factory.files(j)}

    @one.get("/jobs/{job_id}/changes")
    async def job_changes(job_id: str, factory: Factory = Depends(repository)):
        return await factory.changes(factory.store.get(job_id))

    @one.get("/jobs/{job_id}/files/{path:path}")
    async def job_file(job_id: str, path: str, factory: Factory = Depends(repository)):
        return PlainTextResponse(factory.read_file(factory.store.get(job_id), path))

    @one.get("/jobs/{job_id}/runs/{run_id}/stream")
    async def run_stream(request: Request, job_id: str, run_id: str, factory: Factory = Depends(repository)):
        j = factory.store.get(job_id)
        queue, unsubscribe = factory.bus.subscribe(
            lambda e: e.get("job") == job_id and (
                (e["type"] == "log" and e["run"] == run_id) or (e["type"] == "run" and e["run"]["id"] == run_id)))
        replay = [{"type": "log", "job": job_id, "run": run_id, **chunk} for chunk in factory.run_log(j, run_id)]
        return _sse(request, queue, unsubscribe, replay)

    @one.post("/queue/refresh")
    async def refresh(factory: Factory = Depends(repository)):
        await factory.refresh_issues()
        return factory.snapshot()

    @one.post("/queue/auto")
    async def queue_auto(request: Request, factory: Factory = Depends(repository)):
        factory.set_auto(_auto(await _body(request)))
        return factory.snapshot()

    @one.post("/queue/order")
    async def queue_order(request: Request, factory: Factory = Depends(repository)):
        factory.set_queue_order(_queue_order(await _body(request)))
        return factory.snapshot()

    @one.post("/issues/{number}/run")
    async def run_issue(request: Request, number: int, factory: Factory = Depends(repository)):
        return factory.public(await factory.run_issue(number, by=actor(request)))

    @one.post("/jobs/{job_id}/feedback")
    async def feedback(request: Request, job_id: str, body: Feedback, factory: Factory = Depends(repository)):
        return factory.public(await factory.feedback(job_id, body.text, comments=body.comments, by=actor(request)))

    @one.post("/jobs/{job_id}/answer")
    async def answer(request: Request, job_id: str, body: Text, factory: Factory = Depends(repository)):
        return factory.public(await factory.answer(job_id, body.text, by=actor(request)))

    @one.post("/jobs/{job_id}/reject")
    async def reject(request: Request, job_id: str, body: Text, factory: Factory = Depends(repository)):
        return factory.public(await factory.reject(job_id, body.text, by=actor(request)))

    @one.post("/jobs/{job_id}/merge")
    async def merge(request: Request, job_id: str, factory: Factory = Depends(repository)):
        return factory.public(await factory.merge(job_id, by=actor(request)))

    @one.post("/jobs/{job_id}/approve")
    async def approve(request: Request, job_id: str, factory: Factory = Depends(repository)):
        return factory.public(await factory.approve(job_id, by=actor(request)))

    @one.post("/jobs/{job_id}/cancel")
    async def cancel(request: Request, job_id: str, factory: Factory = Depends(repository)):
        return factory.public(await factory.cancel(job_id, by=actor(request)))

    @one.post("/jobs/{job_id}/pause")
    async def pause(request: Request, job_id: str, factory: Factory = Depends(repository)):
        return factory.public(factory.pause(job_id, by=actor(request)))

    @one.post("/jobs/{job_id}/unpause")
    async def unpause(request: Request, job_id: str, factory: Factory = Depends(repository)):
        return factory.public(factory.unpause(job_id, by=actor(request)))

    @one.post("/jobs/{job_id}/resume")
    async def resume(request: Request, job_id: str, factory: Factory = Depends(repository)):
        return factory.public(await factory.resume(job_id, by=actor(request)))

    @one.post("/jobs/{job_id}/follow-ups/{follow_up_id}")
    async def follow_up(job_id: str, follow_up_id: str, body: FollowUpStatus, factory: Factory = Depends(repository)):
        return factory.public(factory.set_follow_up(job_id, follow_up_id, body.status))

    @one.post("/jobs/{job_id}/follow-ups/{follow_up_id}/file")
    async def file_follow_up(job_id: str, follow_up_id: str, factory: Factory = Depends(repository)):
        return factory.public(await factory.file_follow_up(job_id, follow_up_id))

    @one.post("/outside-prs")
    async def queue_outside(request: Request, factory: Factory = Depends(repository)):
        if not from_this_user(request):
            return JSONResponse({"error": NOT_THIS_USER}, status_code=403)
        body = await _body(request)
        number = body.get("pr") if isinstance(body, dict) else None
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ConfigError('send {"pr": <the pull request\'s number>}')
        return await factory.queue_outside(number, by=actor(request))

    @one.get("/outside-prs/{number}")
    async def outside_status(number: int, factory: Factory = Depends(repository)):
        return factory.outside_status(number)

    @one.post("/outside-prs/{number}/retry")
    async def retry_outside(request: Request, number: int, factory: Factory = Depends(repository)):
        return await factory.retry_outside(number, by=actor(request))

    @one.post("/outside-prs/{number}/remove")
    async def remove_outside(request: Request, number: int, factory: Factory = Depends(repository)):
        return await factory.remove_outside(number, by=actor(request))

    app.include_router(one)
    return app


def _sse(request: Request, queue: asyncio.Queue, closed: Callable[[], None], initial: list[dict], *,
         opened: Callable[[], None] | None = None, ping: float = 15) -> StreamingResponse:
    async def stream():
        if opened:
            opened()
        try:
            for event in initial:
                yield f"data: {json.dumps(event)}\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), ping)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            closed()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
