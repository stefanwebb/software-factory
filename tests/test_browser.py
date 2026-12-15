"""`browser run`'s driver without a browser: parsing, the pipe's framing, and the steps against a fake session."""

from __future__ import annotations

import base64
import io
import json
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from software_factory import browser_driver as bd
from software_factory.sandbox import BROWSER_FLAGS, find_browser
from software_factory.browser_driver import Failure, Options, ProtocolError, Step, UsageError, parse


def test_driver_parses_at_min_python():
    # [sandbox] python may name an older Python than the factory's: the driver must stay valid syntax for it.
    import ast
    ast.parse(Path(bd.__file__).read_text(), feature_version=bd.MIN_PYTHON)


def test_steps_take_a_fixed_number_of_arguments():
    options, steps = parse(["goto", "http://x/", "wait", "#a", "click", "button.b", "type", "#f", "it's \"quoted\" text",
                            "press", "Enter", "screenshot", "out.png", "dom", "text", "h1"])
    assert options == Options()
    assert [(s.name, s.args) for s in steps] == [
        ("goto", ["http://x/"]), ("wait", ["#a"]), ("click", ["button.b"]), ("type", ["#f", "it's \"quoted\" text"]),
        ("press", ["Enter"]), ("screenshot", ["out.png"]), ("dom", []), ("text", ["h1"])]
    assert steps[3].text == "type #f it's \"quoted\" text"
    # After the first step, an argument that looks like an option is just an argument.
    assert parse(["type", "#f", "--wait=3"])[1][0].args == ["#f", "--wait=3"]
    assert parse(["eval", "1 + 1"])[1] == [Step("eval", ["1 + 1"])]


def test_options_come_first_and_are_checked():
    options, _ = parse(["--wait=2.5", "--window-size=800,600", "dom"])
    assert (options.wait, options.width, options.height) == (2.5, 800, 600)
    assert parse(["--wait=60", "dom"])[0].wait == 60
    for bad in ("--wait=0", "--wait=-1", "--wait=61", "--wait=nan", "--wait=soon", "--wait"):
        with pytest.raises(UsageError, match="--wait"):
            parse([bad, "dom"])
    for bad in ("--window-size=800", "--window-size=0,600", "--window-size=a,b", "--window-size=-1,5"):
        with pytest.raises(UsageError, match="--window-size"):
            parse([bad, "dom"])
    with pytest.raises(UsageError, match="unknown option '--timeout=8000'"):
        parse(["--timeout=8000", "dom"])


@pytest.mark.parametrize("argv, message", [
    ([], "no steps"),
    (["--wait=3"], "no steps"),
    (["hover", "#a"], "unknown step 'hover'"),
    (["goto"], "goto needs 1 argument"),
    (["dom", "type", "#f"], "type needs 2 arguments"),
    (["dom", "eval"], "eval needs 1 argument"),
    (["press", "F5"], "doesn't know the key 'F5'"),
    (["press", "ab"], "doesn't know the key 'ab'"),
])
def test_usage_errors(argv, message):
    with pytest.raises(UsageError, match=message):
        parse(argv)


def test_keys():
    assert bd.key_event("Enter") == {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"}
    assert bd.key_event("Escape") == {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27}
    assert bd.key_event("Space")["key"] == " "
    assert bd.key_event("a") == {"key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "text": "a"}
    assert bd.key_event("7")["code"] == "Digit7" and bd.key_event("/")["text"] == "/"
    assert bd.key_event("F5") is None and bd.key_event(" ") is None and bd.key_event("\n") is None


def test_messages_are_nul_terminated_json():
    assert bd.encode({"id": 1, "method": "Page.enable"}) == b'{"id": 1, "method": "Page.enable"}\0'
    decoder = bd.Decoder()
    first, second = bd.encode({"id": 1, "result": {}}), bd.encode({"method": "Page.loadEventFired"})
    assert list(decoder.feed(first[:5])) == []
    assert list(decoder.feed(first[5:] + second + b'{"id": 3')) == [{"id": 1, "result": {}},
                                                                     {"method": "Page.loadEventFired"}]
    assert list(decoder.feed(b', "result": {"x": "a\\u0000b"}}\0')) == [{"id": 3, "result": {"x": "a\0b"}}]
    assert decoder.buffer == b""


def test_a_selector_goes_into_the_page_only_as_a_json_string():
    selector = """a[title='it\\'s'] > b[alt="say \\"hi\\""]"""
    js = bd.query(selector)
    assert js == f"document.querySelector({json.dumps(selector)})"
    assert json.loads(js.removeprefix("document.querySelector(").removesuffix(")")) == selector


class FakeSession:
    """Records the protocol calls; `matches` says which selectors are on the page, `values` what expressions return
    and `throws` the exception description of expressions that throw."""

    def __init__(self, matches=(), navigate=None, box=(10, 20, 100, 40), values=None, throws=None):
        self.calls, self.matches, self.navigate, self.box = [], set(matches), navigate or {}, box
        self.values, self.throws = values or {}, throws or {}

    def call(self, method, params=None, **_):
        self.calls.append((method, params or {}))
        if method == "Page.navigate":
            return self.navigate
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(b"\x89PNG fake").decode()}
        if method != "Runtime.evaluate":
            return {}
        expression = params["expression"]
        if expression in self.throws:
            return {"exceptionDetails": {"exception": {"description": self.throws[expression]}}}
        if expression in self.values:
            value = self.values[expression]
            return {"result": {"type": "undefined"} if value is None else {"value": value}}
        if "'!!'" in expression:
            return {"exceptionDetails": {"exception": {
                "description": "SyntaxError: '!!' is not a valid selector.\n    at <anonymous>:1:10"}}}
        if expression.endswith(" !== null"):
            return {"result": {"value": any(json.dumps(s) in expression for s in self.matches)}}
        if "getBoundingClientRect" in expression:
            return {"result": {"value": list(self.box)}}
        if "outerHTML" in expression:
            return {"result": {"value": "<html><body>page</body></html>"}}
        if "innerText" in expression:
            return {"result": {"value": "Saved"}}
        return {"result": {}}

    def methods(self):
        return [m if m != "Input.dispatchMouseEvent" else p["type"] for m, p in self.calls if m != "Runtime.evaluate"]


def run(session, *argv, wait=0.3):
    out = io.StringIO()
    error = None
    try:
        bd.run_steps(session, parse(list(argv))[1], wait, time.monotonic() + 30, out)
    except Failure as e:
        error = str(e)
    return out.getvalue(), error


def test_click_scrolls_then_presses_the_centre_of_the_box():
    session = FakeSession(matches={"#save"})
    assert run(session, "click", "#save") == ("", None)
    evaluated = [p["expression"] for m, p in session.calls if m == "Runtime.evaluate"]
    assert evaluated[0].endswith(" !== null") and "scrollIntoView" in evaluated[1]
    assert "getBoundingClientRect" in evaluated[2]
    mouse = [p for m, p in session.calls if m == "Input.dispatchMouseEvent"]
    assert [p["type"] for p in mouse] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert all((p["x"], p["y"]) == (60, 40) for p in mouse)
    assert mouse[1]["button"] == mouse[2]["button"] == "left" and mouse[1]["clickCount"] == 1


def test_click_refuses_an_element_with_no_size():
    _, error = run(FakeSession(matches={"#hidden"}, box=(0, 0, 0, 0)), "click", "#hidden")
    assert error.startswith("step 1 (click #hidden) failed: ") and "no size" in error


def test_type_focuses_then_inserts_and_press_sends_keys():
    session = FakeSession(matches={"#f"})
    assert run(session, "type", "#f", "it's \"x\"", "press", "Enter", "press", "Tab") == ("", None)
    assert "focus()" in session.calls[1][1]["expression"]
    assert session.calls[2] == ("Input.insertText", {"text": "it's \"x\""})
    keys = [p for m, p in session.calls if m == "Input.dispatchKeyEvent"]
    assert [(k["type"], k["key"], k.get("text")) for k in keys] == [
        ("keyDown", "Enter", "\r"), ("keyUp", "Enter", None), ("keyDown", "Tab", None), ("keyUp", "Tab", None)]


def test_a_wait_that_never_matches_names_the_step_and_selector():
    start = time.monotonic()
    out, error = run(FakeSession(), "goto", "http://x/", "dom", "wait", "button#save", wait=0.3)
    assert 0.3 <= time.monotonic() - start < 2
    assert out == "<html><body>page</body></html>\n"  # what earlier steps printed stays printed
    assert error == "step 3 (wait button#save) failed: no element matches 'button#save' after 0.3s"


def test_the_page_between_documents_is_retried_but_a_bad_selector_fails_at_once():
    session = FakeSession(matches={"#a"})
    replies = iter([ProtocolError("Execution context was destroyed."), None])
    real = session.call

    def flaky(method, params=None, **kw):
        if method == "Runtime.evaluate" and (reply := next(replies, None)):
            raise reply
        return real(method, params, **kw)
    session.call = flaky
    assert run(session, "wait", "#a") == ("", None)
    _, error = run(FakeSession(), "wait", "'!!'", wait=5)
    assert error == "step 1 (wait '!!') failed: SyntaxError: '!!' is not a valid selector."


def test_goto_fails_on_a_navigation_error_and_never_waits_for_load():
    session = FakeSession(navigate={"frameId": "f", "errorText": "net::ERR_CONNECTION_REFUSED"})
    _, error = run(session, "goto", "http://127.0.0.1:1/", "dom")
    assert error == ("step 1 (goto http://127.0.0.1:1/) failed: can't load http://127.0.0.1:1/: "
                     "net::ERR_CONNECTION_REFUSED")
    assert session.methods() == ["Page.navigate"]


def test_screenshot_dom_and_text(tmp_path):
    session = FakeSession(matches={"h1"})
    out, error = run(session, "screenshot", str(tmp_path / "shot.png"), "dom", "text", "h1")
    assert error is None and (tmp_path / "shot.png").read_bytes() == b"\x89PNG fake"
    assert out == "<html><body>page</body></html>\nSaved\n"
    _, error = run(session, "screenshot", str(tmp_path / "missing" / "shot.png"))
    assert error.startswith("step 1 (screenshot ") and "can't write" in error and "No such file" in error


def test_eval_prints_strings_raw_and_other_values_as_json():
    values = {"'hi there'": "hi there", "undefined": None, "1 + 2": 3, "5 / 2": 2.5, "1 < 2": True, "1 > 2": False,
              "[1, 'a']": [1, "a"], "({a: 1})": {"a": 1}}
    session = FakeSession(values=values)
    argv = [arg for expression in values for arg in ("eval", expression)]
    out, error = run(session, *argv)
    assert error is None
    assert out == 'hi there\n\n3\n2.5\ntrue\nfalse\n[1, "a"]\n{"a": 1}\n'
    # Each expression is evaluated once, as given, and nothing waits or polls.
    assert session.calls == [("Runtime.evaluate", {"expression": e, "returnByValue": True}) for e in values]


def test_an_eval_that_throws_fails_the_step():
    session = FakeSession(values={"1 + 1": 2},
                          throws={"nope": "ReferenceError: nope is not defined\n    at <anonymous>:1:1"})
    out, error = run(session, "eval", "1 + 1", "eval", "nope", "dom")
    assert out == "2\n"  # what earlier steps printed stays printed
    assert error == "step 2 (eval nope) failed: ReferenceError: nope is not defined"
    _, error = run(session, "eval", "nope")
    assert error == "step 1 (eval nope) failed: ReferenceError: nope is not defined"


def test_the_whole_run_has_a_deadline():
    out = io.StringIO()
    with pytest.raises(Failure, match=r"step 1 \(dom\) failed: out of time: the whole run is limited to 60 seconds"):
        bd.run_steps(FakeSession(), [Step("dom", [])], 10, time.monotonic() - 1, out)


def test_main_reports_a_usage_error_without_starting_chromium(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Chromium started"))
    assert bd.main(["/bin/chrome", "click"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("browser run: click needs 1 argument\nusage: browser run [--wait=<seconds>]")


def fake_browser(tmp_path, script):
    binary = tmp_path / "chrome"
    binary.write_text(f"#!/bin/sh\n{script}\n")
    binary.chmod(0o755)
    return str(binary)


def test_main_says_when_chromium_doesnt_start_and_reaps_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(bd, "START_SECONDS", 0.5)
    assert bd.main([fake_browser(tmp_path, "echo 'no display' >&2; exit 3"), "dom"]) == 1
    assert capsys.readouterr().err == "browser run: Chromium didn't start: no display\n"

    started = []
    real = bd.Pipe.__init__

    def record(self, *args):
        real(self, *args)
        started.append(self.process)
    monkeypatch.setattr(bd.Pipe, "__init__", record)
    assert bd.main([fake_browser(tmp_path, "echo starting >&2; exec sleep 30"), "dom"]) == 1
    assert capsys.readouterr().err == "browser run: Chromium didn't start: starting\n"
    assert started[0].poll() is not None  # it was stopped, not left running


@pytest.mark.skipif(find_browser() is None, reason="no headless browser installed")
def test_phone_width_pages_fit_the_window(tmp_path, monkeypatch):
    """At 390x844 the board and a job page never scroll sideways: what is wider scrolls in its own box."""
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
    except OSError as e:
        pytest.skip(f"can't bind a local port: {e}")
    script = Path(__file__).resolve().parent.parent / "scripts" / "demo_server.py"
    server = subprocess.Popen([sys.executable, str(script), "--port", str(port), "--dir", str(tmp_path / "demo")],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    pipe = None
    try:
        until = time.monotonic() + 90
        while True:
            try:
                urllib.request.urlopen(url + "/", timeout=2).close()
                break
            except OSError:
                assert server.poll() is None, "the demo server exited"
                assert time.monotonic() < until, "the demo server never answered"
                time.sleep(0.3)
        monkeypatch.setattr(bd, "FLAGS", BROWSER_FLAGS)
        options = Options(width=390, height=844)
        deadline = time.monotonic() + 50
        pipe = bd.Pipe(str(find_browser()), options, tmp_path / "profile")
        session = bd.Session(pipe, deadline)
        session.start(options)
        runner = bd.Runner(session, 10, deadline, io.StringIO())
        widths = "[document.documentElement.scrollWidth, innerWidth]"

        runner.goto(f"{url}/#/r/repo")
        runner.wait(".card")
        scroll, inner = bd.evaluate(session, widths)
        assert inner == 390 and scroll <= inner, "the board scrolls sideways"

        runner.click(".column .card[role=button]")
        runner.wait(".detail-head")
        scroll, inner = bd.evaluate(session, widths)
        assert scroll <= inner, "a job page scrolls sideways"
    finally:
        if pipe:
            pipe.close()
        server.terminate()
        server.wait(10)
