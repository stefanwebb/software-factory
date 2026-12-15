"use strict";
// Finding the machine's one factory server (server.lock says where it is, /api/ping confirms it is there), and reading
// JSON from it.

const fs = require("fs");
const http = require("http");
const https = require("https");
const path = require("path");

const { validFingerprint } = require("./update");

// The machine folder: $FACTORY_HOME, or ~/.software-factory when that is unset or empty.
function factoryHome(env, homedir) {
  return env.FACTORY_HOME ? env.FACTORY_HOME : path.join(homedir, ".software-factory");
}

// server.lock's { url, origin }, or null when it is missing, not JSON or has no http(s) url. Never deleted by the
// server, so what it says may be stale: only a ping confirms it.
function readLock(home) {
  let info;
  try {
    info = JSON.parse(fs.readFileSync(path.join(home, "server.lock"), "utf8"));
  } catch {
    return null;
  }
  if (!info || typeof info !== "object" || typeof info.url !== "string") return null;
  let url;
  try {
    url = new URL(info.url);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  return { url: url.href, origin: url.origin };
}

// GET url within timeoutMs and at most maxBytes: { ok: true, data } when it answers 200 with a JSON object, else
// { ok: false, error }. Never rejects.
function fetchJson(url, timeoutMs, maxBytes) {
  return new Promise((resolve) => {
    let target;
    try {
      target = new URL(url);
    } catch {
      resolve({ ok: false, error: "not a valid address" });
      return;
    }
    let req = null;
    let done = false;
    const timer = setTimeout(() => finish({ ok: false, error: "no answer in time" }), timeoutMs);
    function finish(answer) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (req) req.destroy();
      resolve(answer);
    }
    const get = target.protocol === "https:" ? https.get : target.protocol === "http:" ? http.get : null;
    if (!get) {
      finish({ ok: false, error: "not an http(s) address" });
      return;
    }
    req = get(target, (res) => {
      if (res.statusCode !== 200) {
        finish({ ok: false, error: `the server answered ${res.statusCode}` });
        return;
      }
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (chunk) => {
        body += chunk;
        if (body.length > maxBytes) finish({ ok: false, error: "the answer was too large" });
      });
      res.on("end", () => {
        let data;
        try {
          data = JSON.parse(body);
        } catch {
          finish({ ok: false, error: "the answer wasn't JSON" });
          return;
        }
        if (!data || typeof data !== "object" || Array.isArray(data)) {
          finish({ ok: false, error: "the answer wasn't a JSON object" });
          return;
        }
        finish({ ok: true, data });
      });
      res.on("error", (err) => finish({ ok: false, error: String(err && err.message) }));
    });
    req.on("error", (err) => finish({ ok: false, error: String(err && err.message) }));
  });
}

// The answer to GET <url>api/ping within timeoutMs when a factory server gives it, else null. Never rejects.
async function pingData(url, timeoutMs) {
  let target;
  try {
    target = new URL("api/ping", url).href;
  } catch {
    return null;
  }
  const answer = await fetchJson(target, timeoutMs, 65536);
  return answer.ok && answer.data.app === "software-factory" ? answer.data : null;
}

// Whether a factory server answers GET <url>api/ping within timeoutMs. Never rejects.
async function ping(url, timeoutMs) {
  return (await pingData(url, timeoutMs)) !== null;
}


const GET_JSON_TIMEOUT = 5000;
const GET_JSON_MAX_BYTES = 4 * 1024 * 1024;

// GET url (an http(s) address on the server): { ok: true, data } for a 200 answer with a JSON object, else
// { ok: false, error }. At most 4 MB, within timeoutMs (5 s by default). Never rejects.
function getJson(url, timeoutMs = GET_JSON_TIMEOUT) {
  return fetchJson(url, timeoutMs, GET_JSON_MAX_BYTES);
}

const PING_TIMEOUT = 2000;

// { running: true, url, origin, extension } when the lock names a server that answers as a factory, else
// { running: false }. `extension` is the fingerprint of the server's copy of this extension, or null.
async function findServer(home) {
  const lock = readLock(home);
  const data = lock ? await pingData(lock.url, PING_TIMEOUT) : null;
  if (!data) return { running: false };
  const extension = validFingerprint(data.vscode_extension) ? data.vscode_extension : null;
  return { running: true, url: lock.url, origin: lock.origin, extension };
}

module.exports = { factoryHome, readLock, ping, getJson, findServer, PING_TIMEOUT };
