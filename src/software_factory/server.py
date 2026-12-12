"""The orchestrator's web server: a JSON API, two SSE streams and the static UI.

    GET  /api/state                         jobs, queue, totals
    GET  /api/denials                       every job's refused tool calls, grouped by pattern
    GET  /api/events                        SSE: job, run, issues and notice events
    GET  /api/jobs/{id}/runs/{run}/stream   SSE: one run's output, replayed then live
    GET  /api/jobs/{id}/files/{path}        a file the job wrote
    POST /api/queue/refresh | /api/queue/run | /api/issues/{n}/run
    POST /api/jobs/{id}/{feedback|answer|reject|merge|cancel|resume}
    POST /api/jobs/{id}/follow-ups/{fid}     set a suggested follow-up open, filed or dismissed

The server binds to localhost. Requests that change anything must be JSON and
come from the page itself, so another website can't drive the factory.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from importlib import resources
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .factory import Factory
from .store import Refused

LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class Text(BaseModel):
    text: str = ""


class FollowUpStatus(BaseModel):
    status: str = ""


def create_app(factory: Factory) -> FastAPI:
    static = resources.files("software_factory").joinpath("static")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        factory.startup()
        factory.start_watch()
        yield
        await factory.shutdown()

    app = FastAPI(title="Software factory", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(static)), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in LOOPBACK and not getattr(app.state, "allow_remote", False):
            return PlainTextResponse("forbidden host", status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("cross-origin request refused", status_code=403)
            if not (request.headers.get("content-type") or "").startswith("application/json"):
                return PlainTextResponse("send JSON", status_code=415)
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(Refused)
    async def refused(request: Request, exc: Refused):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(Exception)
    async def failed(request: Request, exc: Exception):
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    @app.get("/")
    async def index():
        return FileResponse(str(static.joinpath("index.html")))

    @app.get("/api/state")
    async def state():
        return factory.snapshot()

    @app.get("/api/denials")
    async def denials():
        return factory.denials()

    @app.get("/api/jobs/{job_id}")
    async def job(job_id: str):
        j = factory.store.get(job_id)
        return factory.public(j) | {"files": factory.files(j)}

    @app.get("/api/jobs/{job_id}/files/{path:path}")
    async def job_file(job_id: str, path: str):
        return PlainTextResponse(factory.read_file(factory.store.get(job_id), path))

    @app.get("/api/events")
    async def events(request: Request):
        queue, unsubscribe = factory.bus.subscribe(lambda e: e["type"] != "log")
        return _sse(request, queue, unsubscribe, [{"type": "state", "state": factory.snapshot()}])

    @app.get("/api/jobs/{job_id}/runs/{run_id}/stream")
    async def run_stream(request: Request, job_id: str, run_id: str):
        j = factory.store.get(job_id)
        queue, unsubscribe = factory.bus.subscribe(
            lambda e: e.get("job") == job_id and (
                (e["type"] == "log" and e["run"] == run_id) or (e["type"] == "run" and e["run"]["id"] == run_id)))
        replay = [{"type": "log", "job": job_id, "run": run_id, **chunk} for chunk in factory.run_log(j, run_id)]
        return _sse(request, queue, unsubscribe, replay)

    @app.post("/api/queue/refresh")
    async def refresh():
        await factory.refresh_issues()
        return factory.snapshot()

    @app.post("/api/queue/run")
    async def run_queue():
        await factory.run_queue()
        return factory.snapshot()

    @app.post("/api/issues/{number}/run")
    async def run_issue(number: int):
        return factory.public(await factory.run_issue(number))

    @app.post("/api/jobs/{job_id}/feedback")
    async def feedback(job_id: str, body: Text):
        return factory.public(await factory.feedback(job_id, body.text))

    @app.post("/api/jobs/{job_id}/answer")
    async def answer(job_id: str, body: Text):
        return factory.public(await factory.answer(job_id, body.text))

    @app.post("/api/jobs/{job_id}/reject")
    async def reject(job_id: str, body: Text):
        return factory.public(await factory.reject(job_id, body.text))

    @app.post("/api/jobs/{job_id}/merge")
    async def merge(job_id: str):
        return factory.public(await factory.merge(job_id))

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel(job_id: str):
        return factory.public(await factory.cancel(job_id))

    @app.post("/api/jobs/{job_id}/resume")
    async def resume(job_id: str):
        return factory.public(await factory.resume(job_id))

    @app.post("/api/jobs/{job_id}/follow-ups/{follow_up_id}")
    async def follow_up(job_id: str, follow_up_id: str, body: FollowUpStatus):
        return factory.public(factory.set_follow_up(job_id, follow_up_id, body.status))

    return app


def _sse(request: Request, queue: asyncio.Queue, unsubscribe, initial: list[dict]) -> StreamingResponse:
    async def stream():
        try:
            for event in initial:
                yield f"data: {json.dumps(event)}\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), 15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            unsubscribe()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
