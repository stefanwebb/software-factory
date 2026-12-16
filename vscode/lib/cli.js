"use strict";
// The `factory` command: finding it, and starting the server with `factory serve --background`.

const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");

function isExecutableFile(file) {
  try {
    if (!fs.statSync(file).isFile()) return false;
    fs.accessSync(file, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function expandHome(file, homedir) {
  if (file === "~") return homedir;
  if (file.startsWith("~/")) return path.join(homedir, file.slice(2));
  return file;
}

// { path } of the factory command: the setting, then each PATH directory, then ~/.local/bin. When there is none,
// { looked }: the places it looked, in that order.
function findFactory(setting, env, homedir) {
  const looked = [];
  if (setting) {
    looked.push(setting);
    const file = expandHome(setting, homedir);
    if (isExecutableFile(file)) return { path: file };
  }
  for (const dir of (env.PATH || "").split(path.delimiter)) {
    if (!dir) continue;
    looked.push(dir);
    const file = path.join(dir, "factory");
    if (isExecutableFile(file)) return { path: file };
  }
  const local = path.join(homedir, ".local", "bin");
  looked.push(local);
  const file = path.join(local, "factory");
  if (isExecutableFile(file)) return { path: file };
  return { looked };
}

// The environment without VS Code's own variables, which would otherwise leak into the server and its agents.
function cleanEnv(env) {
  const clean = {};
  for (const [name, value] of Object.entries(env)) {
    if (!name.startsWith("ELECTRON_") && !name.startsWith("VSCODE_")) clean[name] = value;
  }
  return clean;
}

// Runs `<factoryPath> serve --background`, which exits once its server answers (or with 0 when one already runs),
// leaving the server in its own session. Resolves { ok, output } and never rejects; never kills anything.
function startServer(factoryPath, { env, cwd }) {
  return new Promise((resolve) => {
    let done = false;
    function finish(result) {
      if (done) return;
      done = true;
      resolve(result);
    }
    let child;
    try {
      child = spawn(factoryPath, ["serve", "--background"], {
        cwd, env, detached: true, stdio: ["ignore", "pipe", "pipe"],
      });
    } catch (err) {
      finish({ ok: false, output: String(err && err.message) });
      return;
    }
    let stdout = "";
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", (err) => finish({ ok: false, output: String(err && err.message) }));
    child.on("close", (code) => finish({ ok: code === 0, output: stdout + stderr }));
  });
}

// The lines `factory serve` prints when no menu bar icon started: menubar.unavailable (stdout), menubar._await and
// cli._start_menubar (stderr). The log tail that follows _await's line is indented and never matched.
const NO_ICON = "No menu bar icon:";
const MACOS_ONLY = "No menu bar icon: it's for macOS only.";
const DIDNT_START = "the menu bar icon didn't start";

// The warning to show for serve's output on this platform, or null when there is none (or not on a Mac). A "didn't
// start" line loses its prefix and its pointer to the log's end, and starts with a capital.
function iconWarning(output, platform) {
  if (platform !== "darwin") return null;
  const lines = String(output || "").split("\n").map((line) => line.replace(/\r$/, ""))
    .filter((line) => /^\S/.test(line));
  const noIcon = lines.find((line) => line.startsWith(NO_ICON) && line !== MACOS_ONLY);
  if (noIcon) return noIcon;
  const failed = lines.filter((line) => line.startsWith("factory: ") && line.includes(DIDNT_START));
  const line = failed.find((l) => l.includes(`${DIDNT_START} (`)) || failed[0];
  if (!line) return null;
  const prefix = line.startsWith("factory: warning: ") ? "factory: warning: " : "factory: ";
  const text = line.slice(prefix.length).replace(/; the end of .*:\s*$/, "");  // as menubar.py shortens it
  return text.charAt(0).toUpperCase() + text.slice(1);
}

module.exports = { findFactory, cleanEnv, startServer, iconWarning, isExecutableFile };
