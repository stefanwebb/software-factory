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

// A job's tab: the job alone, in the board's editor group.
function jobUrl(serverUrl, repo, job) {
  return serverUrl + "?embed=vscode&tab=job#/r/" + encodeURIComponent(repo) + "/job/" + encodeURIComponent(job);
}

// What the page's openJob message may name: a job id, a repository name, an issue number; and the tab title's length.
const JOB_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/;
const MAX_REPO = 100;
const MAX_ISSUE = 1e9;
const MAX_LABEL = 60;
// The longest job title, in whole characters, that is relayed or kept in a job tab's state; longer ones are cut.
const MAX_TITLE = 200;
const CONTROL = /\p{Cc}/u;

// The job tab's title: "#<issue> <title>" on one line, cut to MAX_LABEL characters.
function jobLabel(issue, title) {
  const chars = Array.from(`#${issue} ${title.replace(/\p{Cc}/gu, " ")}`.trim());  // whole characters, not halves
  return chars.length > MAX_LABEL ? chars.slice(0, MAX_LABEL - 1).join("") + "…" : chars.join("");
}

// An openJob message's (or a restored job tab's state's) { repo, job, issue, title, label }, or null unless the
// repository is one of `listedNames` and every field has its shape. It never reads an address: the caller builds it.
function jobTarget(message, listedNames) {
  if (!message || typeof message !== "object") return null;
  const { repo, job, issue, title } = message;
  if (typeof repo !== "string" || repo.length < 1 || repo.length > MAX_REPO || CONTROL.test(repo)) return null;
  if (!listedNames.includes(repo)) return null;
  if (typeof job !== "string" || !JOB_ID.test(job)) return null;
  if (!Number.isSafeInteger(issue) || issue < 1 || issue > MAX_ISSUE) return null;
  if (typeof title !== "string") return null;
  const cut = Array.from(title).slice(0, MAX_TITLE).join("");  // whole characters, not halves
  return { repo, job, issue, title: cut, label: jobLabel(issue, cut) };
}

module.exports = { readRepos, chooseRepo, boardUrl, jobUrl, jobTarget, JOB_ID, MAX_REPO, MAX_ISSUE, MAX_LABEL,
  MAX_TITLE };
