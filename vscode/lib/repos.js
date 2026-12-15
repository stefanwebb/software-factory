"use strict";
// The machine's list of repositories, and which one the window's folders belong to.

const fs = require("fs");
const path = require("path");

// repos.json's [{ name, path }]: empty when it is missing, unreadable or malformed; bad entries skipped.
function readRepos(home) {
  let data;
  try {
    data = JSON.parse(fs.readFileSync(path.join(home, "repos.json"), "utf8"));
  } catch {
    return [];
  }
  const list = data && Array.isArray(data.repos) ? data.repos : [];
  return list
    .filter((r) => r && typeof r.name === "string" && typeof r.path === "string")
    .map((r) => ({ name: r.name, path: r.path }));
}

function realPath(file) {
  try {
    return fs.realpathSync(file);
  } catch {
    return null;
  }
}

// The name of the listed repository the first matching folder is in (the deepest one when they nest), or null.
function chooseRepo(repos, folderPaths) {
  const listed = [];
  for (const r of repos) {
    const real = realPath(r.path);
    if (real) listed.push({ name: r.name, real });
  }
  for (const folder of folderPaths) {
    const real = realPath(folder);
    if (!real) continue;
    let best = null;
    for (const r of listed) {
      const prefix = r.real.endsWith(path.sep) ? r.real : r.real + path.sep;
      if ((real === r.real || real.startsWith(prefix)) && (!best || r.real.length > best.real.length)) best = r;
    }
    if (best) return best.name;
  }
  return null;
}

// The board's address: the server's, embedded or not, opened on the repository `name` when there is one.
function boardUrl(serverUrl, name, embed) {
  return serverUrl + (embed ? "?embed=vscode" : "") + (name ? "#/r/" + encodeURIComponent(name) : "");
}

module.exports = { readRepos, chooseRepo, boardUrl };
