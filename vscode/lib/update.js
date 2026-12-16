"use strict";
// Updating the extension: its own build's fingerprint (fingerprint.json, written by `factory vscode`), whether the
// server's copy is a different build worth offering, and running `factory vscode` to install it.

const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");

// Whether x is a build fingerprint: 16 lowercase hex characters.
function validFingerprint(x) {
  return typeof x === "string" && /^[0-9a-f]{16}$/.test(x);
}

// The fingerprint in <dir>/fingerprint.json, or null when it is missing or not valid.
function readFingerprint(dir) {
  try {
    const data = JSON.parse(fs.readFileSync(path.join(dir, "fingerprint.json"), "utf8"));
    return data && validFingerprint(data.fingerprint) ? data.fingerprint : null;
  } catch {
    return null;
  }
}

// Whether to offer the server's build `served`: both builds known, different, and not already offered.
function shouldOffer(own, served, offered) {
  return validFingerprint(own) && validFingerprint(served) && own !== served && served !== offered;
}

// The last non-empty line of output, trimmed; "" when there is none.
function lastLine(output) {
  const lines = String(output || "").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  return lines.length ? lines[lines.length - 1] : "";
}

// Runs `<factoryPath> vscode` and waits for it, killing it after timeoutMs. Resolves { ok, output } and never
// rejects: on a failure with no output, output says why (the error, the timeout or the exit code).
function runUpdate(factoryPath, { env, cwd, timeoutMs }) {
  return new Promise((resolve) => {
    let done = false;
    let timer = null;
    function finish(result) {
      if (done) return;
      done = true;
      if (timer) clearTimeout(timer);
      resolve(result);
    }
    let child;
    try {
      child = spawn(factoryPath, ["vscode"], { cwd, env, stdio: ["ignore", "pipe", "pipe"] });
    } catch (err) {
      finish({ ok: false, output: String(err && err.message) });
      return;
    }
    let output = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => { output += chunk; });
    child.stderr.on("data", (chunk) => { output += chunk; });
    timer = setTimeout(() => {
      child.kill("SIGKILL");
      finish({ ok: false, output: lastLine(output) ? output : `timed out after ${timeoutMs / 1000} s` });
    }, timeoutMs);
    child.on("error", (err) => finish({ ok: false, output: output || String(err && err.message) }));
    child.on("close", (code) => finish({ ok: code === 0, output: code === 0 || lastLine(output) ? output : `exit ${code}` }));
  });
}

// The states the board's Settings view shows for the extension ({ type: "extension", state, detail? }), and the most
// characters (code points) of a failed update's detail that any step passes on.
const EXTENSION_STATES = ["current", "available", "updating", "updated", "failed", "hand-built"];
const MAX_DETAIL = 500;

// s cut to MAX_DETAIL characters.
function cutDetail(s) {
  return Array.from(s).slice(0, MAX_DETAIL).join("");
}

// What the page's Settings view says about this build `own` and the server's `served`, given the window's last update
// run ({ phase: "idle" | "updating" | "updated" | "failed", served, detail }): { state, detail? }, or null when the
// server's build isn't known. A finished run counts only while the server still has the build it ran against.
function pageState(own, served, run) {
  if (!validFingerprint(own)) return { state: "hand-built" };
  if (!validFingerprint(served)) return null;
  if (run.phase === "updating") return { state: "updating" };
  if (run.phase === "updated" && run.served === served) return { state: "updated" };
  if (run.phase === "failed" && run.served === served) return { state: "failed", detail: cutDetail(run.detail) };
  return { state: own === served ? "current" : "available" };
}

module.exports = {
  validFingerprint, readFingerprint, shouldOffer, lastLine, runUpdate, EXTENSION_STATES, MAX_DETAIL, cutDetail, pageState,
};
