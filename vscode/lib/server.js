"use strict";
// Finding the machine's one factory server: server.lock says where it is, /api/ping confirms it is there.

const fs = require("fs");
const http = require("http");
const https = require("https");
const path = require("path");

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

// Whether a factory server answers GET <url>api/ping within timeoutMs. Never rejects.
function ping(url, timeoutMs) {
  return new Promise((resolve) => {
    let target;
    try {
      target = new URL("api/ping", url);
    } catch {
      resolve(false);
      return;
    }
    let req = null;
    let done = false;
    const timer = setTimeout(() => finish(false), timeoutMs);
    function finish(answer) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (req) req.destroy();
      resolve(answer);
    }
    const get = target.protocol === "https:" ? https.get : target.protocol === "http:" ? http.get : null;
    if (!get) {
      finish(false);
      return;
    }
    req = get(target, (res) => {
      if (res.statusCode !== 200) {
        finish(false);
        return;
      }
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (chunk) => {
        body += chunk;
        if (body.length > 65536) finish(false);
      });
      res.on("end", () => {
        let data;
        try {
          data = JSON.parse(body);
        } catch {
          finish(false);
          return;
        }
        finish(!!data && typeof data === "object" && !Array.isArray(data) && data.app === "software-factory");
      });
      res.on("error", () => finish(false));
    });
    req.on("error", () => finish(false));
  });
}

const PING_TIMEOUT = 2000;

// { running: true, url, origin } when the lock names a server that answers as a factory, else { running: false }.
async function findServer(home) {
  const lock = readLock(home);
  if (lock && (await ping(lock.url, PING_TIMEOUT))) return { running: true, url: lock.url, origin: lock.origin };
  return { running: false };
}

module.exports = { factoryHome, readLock, ping, findServer, PING_TIMEOUT };
