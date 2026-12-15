"""Who is acting under `factory serve --tailnet`: the tailnet_users allowlist, and each job's record of actions."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from conftest import FAKE_BIN, settle
from software_factory import cli, machine
from software_factory.config import ConfigError
from software_factory.server import actor, create_app
from software_factory.store import Store

NAME = "mac.tail1234.ts.net"
REFUSED = "your Tailscale login isn't on this server's tailnet_users list"


def shared(app, users=("alice@example.com",)):
    app.state.tailnet_host = NAME
    app.state.tailnet_users = users
    return app


def client(app, login: str | None = None, host: str = NAME) -> TestClient:
    headers = {"origin": f"https://{host}"}
    if login is not None:
        headers["tailscale-user-login"] = login
    return TestClient(app, base_url=f"http://{host}", headers=headers)


def until(condition, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def idle(f) -> None:
    until(lambda: not f.tasks and not f._background)


def test_listed_login_is_allowed(sandbox):
    app = shared(create_app(sandbox.factory()))
    with client(app, "Alice@Example.com") as c:
        for path in ("/", "/api/state", "/static/app.js"):
            assert c.get(path).status_code == 200, path
        assert c.post("/api/repos/repo/queue/refresh", json={}).status_code == 200


def test_unlisted_login_is_refused_everywhere(sandbox):
    f = sandbox.factory()
    job = f.store.create({"number": 1, "title": "One", "url": "u"})
    job["stage"] = "approved"
    f.store.save(job)
    app = shared(create_app(f))
    with client(app, "mallory@example.com") as c:
        for path in ("/", "/static/app.js", "/sw.js", "/manifest.webmanifest", "/api/ping", "/api/state",
                     "/api/events", f"/api/repos/repo/jobs/{job['id']}", f"/api/repos/repo/jobs/{job['id']}/runs/x/stream"):
            r = c.get(path)
            assert (r.status_code, r.text) == (403, REFUSED), path
        for path in ("/api/repos/repo/queue/auto", f"/api/repos/repo/jobs/{job['id']}/merge"):
            r = c.post(path, json={"on": True})
            assert (r.status_code, r.text) == (403, REFUSED), path
    assert f.store.get(job["id"])["stage"] == "approved" and not f.tasks and not f.auto_on


def test_no_login_header_is_allowed(sandbox):
    app = shared(create_app(sandbox.factory()))
    for login in (None, "", "   "):
        with client(app, login) as c:
            assert c.get("/api/state").status_code == 200, login


@pytest.mark.parametrize("users", [(), None])
def test_empty_list_allows_everyone(sandbox, machine_home, users):
    if users is None:  # missing from config.toml
        users = machine.tailnet_users()
    else:
        (machine_home / "config.toml").write_text("[server]\ntailnet_users = []\n")
        assert machine.tailnet_users() == ()
    app = shared(create_app(sandbox.factory()), users)
    with client(app, "mallory@example.com") as c:
        assert c.get("/api/state").status_code == 200


def test_header_ignored_when_not_shared(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    app = create_app(f)
    app.state.tailnet_users = ("alice@example.com",)  # set, but the page isn't shared
    with client(app, "mallory@example.com", host="localhost") as c:
        assert c.get("/api/state").status_code == 200
        r = c.post("/api/repos/repo/issues/1/run", json={})
        assert r.status_code == 200
        idle(f)
    job = f.store.get(r.json()["id"])
    assert [(a["action"], a["by"]) for a in job["actions"]] == [("run", None)]


def request_with(app, login: str) -> Request:
    return Request({"type": "http", "app": app, "headers": [(b"tailscale-user-login", login.encode("latin-1"))]})


def test_login_header_is_decoded_trimmed_and_capped(sandbox):
    app = shared(create_app(sandbox.factory()), ("alïce@example.com",))
    assert actor(request_with(app, "=?utf-8?q?al=C3=AFce@example.com?=")) == "alïce@example.com"
    assert actor(request_with(app, "=?utf-8?b?YWzDr2NlQGV4YW1wbGUuY29t?=")) == "alïce@example.com"
    assert actor(request_with(app, "  bob@example.com \t")) == "bob@example.com"
    assert actor(request_with(app, "=?bogus?x?zz?=")) == "=?bogus?x?zz?="  # won't decode: kept as it came
    assert actor(request_with(app, "a" * 1000)) == "a" * 256
    assert actor(request_with(app, "   ")) is None
    app.state.tailnet_host = None
    assert actor(request_with(app, "bob@example.com")) is None  # not shared: never trusted
    app.state.tailnet_host = NAME
    with client(app, "=?utf-8?q?AL=C3=8FCE@example.com?=") as c:  # decoded, then matched case-insensitively
        assert c.get("/api/state").status_code == 200


def test_partly_encoded_login_is_kept_raw(sandbox):
    app = shared(create_app(sandbox.factory()))
    for login in ("=?utf-8?q?alice?=@example.com", "alice@=?utf-8?q?example.com?="):
        assert actor(request_with(app, login)) == login
    assert actor(request_with(app, "=?utf-8?q?a?= =?utf-8?q?b?=")) == "ab"  # wholly encoded words: decoded


def test_partly_encoded_login_is_refused(sandbox):
    app = shared(create_app(sandbox.factory()))
    for login in ("=?utf-8?q?alice?=@example.com", "alice@=?utf-8?q?example.com?="):
        with client(app, login) as c:
            r = c.get("/api/state")
            assert (r.status_code, r.text) == (403, REFUSED), login


@pytest.mark.parametrize("value", ['"alice"', "[1]", '[""]', '["  "]', "{a = 1}", "3"])
def test_bad_tailnet_users_stops_serve(sandbox, machine_home, monkeypatch, capsys, tmp_path, value):
    log = tmp_path / "tailscale.jsonl"
    monkeypatch.setenv("FACTORY_TAILSCALE", str(FAKE_BIN / "tailscale"))
    monkeypatch.setenv("FAKE_TAILSCALE_LOG", str(log))
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(app))
    monkeypatch.chdir(sandbox.repo)
    (machine_home / "config.toml").write_text(f"[server]\nport = 8799\ntailnet_users = {value}\n")
    with pytest.raises(ConfigError, match=r"tailnet_users must be a list"):
        machine.tailnet_users()
    assert cli.main(["serve", "--foreground", "--tailnet"]) == 1
    assert capsys.readouterr().err == f"factory: {machine.TAILNET_USERS_ERROR}\n"
    assert not log.exists() and started == []


def test_good_tailnet_users_reach_the_app_and_the_banner(sandbox, machine_home, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("FACTORY_TAILSCALE", str(FAKE_BIN / "tailscale"))
    monkeypatch.setenv("FAKE_TAILSCALE_LOG", str(tmp_path / "tailscale.jsonl"))
    monkeypatch.delenv("FAKE_TAILSCALE", raising=False)
    started = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(app.state.tailnet_users))
    monkeypatch.chdir(sandbox.repo)
    (machine_home / "config.toml").write_text('[server]\nport = 8799\ntailnet_users = [" Alice@Example.com", "b"]\n')
    assert cli.main(["serve", "--foreground", "--tailnet"]) == 0
    assert started == [("alice@example.com", "b")]
    out = capsys.readouterr().out
    assert "  only the 2 logins in [server] tailnet_users can use this page" in out and "warning: anyone" not in out


def actions(f, job_id: str) -> list[tuple[str, str | None]]:
    """The job's recorded actions, as saved in job.json."""
    saved = json.loads((f.paths.jobs / job_id / "job.json").read_text())
    assert all(a["at"] for a in saved["actions"])
    return [(a["action"], a["by"]) for a in saved["actions"]]


def test_actor_recorded_for_each_action(sandbox):
    for n in (1, 2, 3, 4):
        sandbox.add_issue(n, f"Issue {n}")
    sandbox.set_labels(3, [])  # #3 joins the queue later
    sandbox.set_labels(4, [])
    sandbox.scenario(intake=[{}, {"decision": "NEEDS-INFO", "questions": ["Which?"]}, {}],
                     approver=[{}, {"decision": "ESCALATE", "for_human": "OK?"}, {}],
                     builder=[{}, {}, {}, {"_sleep": 30}, {}])
    f = sandbox.factory()
    app = shared(create_app(f))
    alice = "alice@example.com"
    with client(app, alice) as c:
        def post(path: str, **body) -> dict:
            r = c.post(f"/api/repos/repo/{path}", json=body)
            assert r.status_code == 200, (path, r.text)
            return r.json()

        a = post("issues/1/run")["id"]  # run (a new job) → approved, then merge
        idle(f)
        assert f.store.get(a)["stage"] == "approved", f.store.get(a).get("error")
        post(f"jobs/{a}/merge")
        idle(f)
        assert f.store.get(a)["stage"] == "merged", f.store.get(a).get("error")
        assert actions(f, a) == [("run", alice), ("merge", alice)]

        b = post("issues/2/run")["id"]  # needs-info → answer → needs-human → feedback → approved → reject
        idle(f)
        assert f.store.get(b)["stage"] == "needs-info"
        post(f"jobs/{b}/answer", text="Blue.")
        idle(f)
        assert f.store.get(b)["stage"] == "needs-human", f.store.get(b).get("error")
        post(f"jobs/{b}/feedback", text="Fine.")
        idle(f)
        assert f.store.get(b)["stage"] == "approved", f.store.get(b).get("error")
        r = c.post(f"/api/repos/repo/jobs/{b}/answer", json={"text": "late"})  # refused: records nothing
        assert r.status_code == 409
        post(f"jobs/{b}/reject", text="No.")
        assert actions(f, b) == [("run", alice), ("answer", alice), ("feedback", alice), ("reject", alice)]

        sandbox.set_labels(3, ["factory"])
        sandbox.relabel(3)
        post("issues/3/run")  # creates #3's job, whose builder hangs → cancel → resume
        c3 = f.store.by_issue(3)["id"]
        until(lambda: any(r["agent"] == "builder" and r["status"] == "running" for r in f.store.get(c3)["runs"]))
        assert post(f"jobs/{c3}/pause")["pause_requested"]
        assert not post(f"jobs/{c3}/unpause")["pause_requested"]
        post(f"jobs/{c3}/cancel")
        assert f.store.get(c3)["stage"] == "cancelled"
        post(f"jobs/{c3}/resume")
        idle(f)
        assert f.store.get(c3)["stage"] == "approved", f.store.get(c3).get("error")
        assert actions(f, c3) == [("run", alice), ("pause", alice), ("unpause", alice), ("cancel", alice),
                                  ("resume", alice)]

        post(f"jobs/{c3}/reject", text="No.")
        sandbox.set_labels(4, ["factory"])
        sandbox.relabel(4)
        d = post("issues/4/run")["id"]
        post(f"jobs/{d}/cancel")
        post("issues/4/run")  # Run on an issue that has a job resumes it, recorded as run
        idle(f)
        assert actions(f, d) == [("run", alice), ("cancel", alice), ("run", alice)]


def test_refused_action_records_nothing(sandbox):
    sandbox.add_issue(2, "Not queued", labels=())
    f = sandbox.factory()
    job = f.store.create({"number": 1, "title": "One", "url": "u"})
    job["stage"] = "needs-human"
    f.store.save(job)
    app = shared(create_app(f))
    with client(app, "alice@example.com") as c:
        for path, body in (("merge", {}), ("cancel", {}), ("answer", {"text": "x"}), ("feedback", {"text": " "}),
                           ("reject", {"text": ""})):
            assert c.post(f"/api/repos/repo/jobs/{job['id']}/{path}", json=body).status_code == 409, path
        r = c.post("/api/repos/repo/issues/2/run", json={})  # not labelled for the queue
        assert r.status_code == 409 and "isn't labelled" in r.json()["error"]
    assert actions(f, job["id"]) == [] and f.store.by_issue(2) is None


def test_jobs_without_actions_still_load(sandbox):
    f = sandbox.factory()
    job = f.store.create({"number": 1, "title": "One", "url": "u"})
    path = f.paths.jobs / job["id"] / "job.json"
    old = json.loads(path.read_text())
    del old["actions"]
    path.write_text(json.dumps(old))
    store = Store(f.config)
    store.load_all()
    assert "actions" not in store.get(job["id"])
    g = sandbox.factory()
    with TestClient(create_app(g), base_url="http://localhost:8765") as c:
        r = c.get(f"/api/repos/repo/jobs/{job['id']}")
        assert r.status_code == 200 and r.json()["id"] == job["id"]


async def test_watch_tick_records_nothing(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    await f.watch_tick()
    await settle(f)
    job = f.store.by_issue(1)
    assert job["stage"] == "approved", job.get("error")
    assert job["actions"] == []
