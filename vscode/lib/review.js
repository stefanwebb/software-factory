"use strict";
// Reviewing a job's changes in the editor's diff: checking the page's message, the diff's entries, which commits and
// paths the extension may read, and reading them from the local repository with git (read-only). No vscode API:
// extension.js turns the { scheme, path, query } parts built here into URIs.

const { execFile } = require("child_process");

const SCHEME = "software-factory-git";
const STATUSES = new Set(["added", "modified", "deleted", "renamed"]);
const KEEP_REVIEWS = 20;
const MAX_BUFFER = 50 * 1024 * 1024;
const CONTROL = /[\u0000-\u001f\u007f-\u009f]/;

const isPlainObject = (value) => Object.prototype.toString.call(value) === "[object Object]";
// A repo name or job id the address may carry: never "." or "..", which new URL would read as a dot segment.
const isSafeId = (value) => typeof value === "string" && /^[A-Za-z0-9._-]{1,200}$/.test(value)
  && value !== "." && value !== "..";

// The page's { type: "review", repo, job, path? } as { repo, job, path } (path null for the whole job), or null when
// it isn't what the protocol says. Nothing else in the message is kept.
function parseMessage(message) {
  if (!isPlainObject(message) || message.type !== "review") return null;
  const { repo, job, path } = message;
  if (!isSafeId(repo) || !isSafeId(job)) return null;
  if (path !== undefined
      && (typeof path !== "string" || path.length < 1 || path.length > 4096 || CONTROL.test(path))) return null;
  return { repo, job, path: path === undefined ? null : path };
}

// A full commit id, as /changes gives it.
function isSha(value) {
  return typeof value === "string" && /^[0-9a-f]{40}$/.test(value);
}

// The /changes answer's text files, in its order, as { path, old_path, status }; null when `files` isn't a list.
// Binary files, and entries that aren't what the endpoint gives, are left out.
function textFiles(answer) {
  if (!isPlainObject(answer) || !Array.isArray(answer.files)) return null;
  return answer.files
    .filter((f) => isPlainObject(f) && typeof f.path === "string" && f.path && STATUSES.has(f.status)
      && (f.old_path === null || f.old_path === undefined || (typeof f.old_path === "string" && f.old_path))
      && f.binary === false)
    .map((f) => ({ path: f.path, old_path: typeof f.old_path === "string" ? f.old_path : null, status: f.status }));
}

// The (repo, commit, path) triples the extension opened in a diff: the content provider reads nothing else.
function createRegistry(keep = KEEP_REVIEWS) {
  const reviews = [];
  const key = (repo, sha, path) => JSON.stringify([repo, sha, path]);
  return {
    register(repo, base, head, files) {
      const allowed = new Set();
      for (const f of files) {
        if (f.status !== "added") allowed.add(key(repo, base, f.old_path ?? f.path));
        if (f.status !== "deleted") allowed.add(key(repo, head, f.path));
      }
      reviews.push(allowed);
      if (reviews.length > keep) reviews.shift();
    },
    allows(repo, sha, path) {
      if (!isSha(sha)) return false;
      const k = key(repo, sha, path);
      return reviews.some((allowed) => allowed.has(k));
    },
  };
}

// One side of a diff: `path` at commit `sha` in the repository `repo`, the base ("old") or head ("new") side of the
// job `job`'s diff. Only repo, sha and path decide what is served; job and side say what a line comment belongs to.
function sideUri(repo, sha, path, job, side) {
  const query = new URLSearchParams({ repo, sha });
  if (job !== undefined) query.set("job", job);
  if (side !== undefined) query.set("side", side);
  return { scheme: SCHEME, path: "/" + path, query: query.toString() };
}

// The missing side of an added or deleted file.
function emptyUri() {
  return { scheme: SCHEME, path: "/", query: "empty=1" };
}

// { empty: true }, { empty: false, repo, sha, path, job, side } (job and side null when missing), or null for a URI
// these functions didn't build.
function parseUri(uri) {
  if (!uri || uri.scheme !== SCHEME || typeof uri.path !== "string" || typeof uri.query !== "string") return null;
  const query = new URLSearchParams(uri.query);
  if (query.get("empty") === "1") return { empty: true };
  const repo = query.get("repo");
  const sha = query.get("sha");
  if (repo === null || sha === null || !uri.path.startsWith("/")) return null;
  return { empty: false, repo, sha, path: uri.path.slice(1), job: query.get("job"), side: query.get("side") };
}

// Each text file's { resource, left, right }: the base side at its old path, the head side at its path, an empty side
// for an added or deleted file; resource is the right side, or the left one for a deleted file. Each side also names
// the job and which side of its diff it is.
function diffEntries(repo, base, head, files, job) {
  return files.map((f) => {
    const left = f.status === "added" ? emptyUri() : sideUri(repo, base, f.old_path ?? f.path, job, "old");
    const right = f.status === "deleted" ? emptyUri() : sideUri(repo, head, f.path, job, "new");
    return { resource: f.status === "deleted" ? left : right, left, right };
  });
}

// The file `path` at commit `sha`, as UTF-8 text: `git show <sha>:<path>` in the repository's folder.
function gitShow(folder, sha, path, env) {
  return new Promise((resolve, reject) => {
    execFile("git", ["show", `${sha}:${path}`], { cwd: folder, env, maxBuffer: MAX_BUFFER, encoding: "buffer" },
      (err, stdout, stderr) => {
        if (err) reject(new Error(`Couldn't read ${path} at ${sha}: ${String(stderr || err.message).trim()}`));
        else resolve(stdout.toString("utf8"));
      });
  });
}

// Whether the commit `sha` is in the repository: `git cat-file -e <sha>^{commit}`. Never rejects.
function hasCommit(folder, sha, env) {
  return new Promise((resolve) => {
    execFile("git", ["cat-file", "-e", `${sha}^{commit}`], { cwd: folder, env }, (err) => resolve(!err));
  });
}

module.exports = {
  SCHEME, KEEP_REVIEWS, parseMessage, isSha, textFiles, createRegistry, sideUri, emptyUri, parseUri, diffEntries,
  gitShow, hasCommit,
};
