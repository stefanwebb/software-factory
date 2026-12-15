"use strict";
// Line comments written in a job's diff, kept unsent until the job page sends them with its feedback: what a comment
// records, the store in the extension's globalState, and the messages to and from the page. No vscode API:
// extension.js draws the threads.

const { JOB_ID, MAX_REPO } = require("./repos");
const { isSha } = require("./review");

// The stages in which a job takes feedback, and so new comments.
const COMMENTABLE = ["needs-human", "approved"];
// globalState's key: { "<repo>\n<job>": [comment, …] }.
const KEY = "softwareFactory.comments";
const ID = /^[A-Za-z0-9-]{1,64}$/;
const CONTROL = /\p{Cc}/u;
const SIDES = ["new", "old"];

const isPlainObject = (value) => Object.prototype.toString.call(value) === "[object Object]";
const validRepo = (v) => typeof v === "string" && v.length >= 1 && v.length <= MAX_REPO && !CONTROL.test(v);
const validJob = (v) => typeof v === "string" && JOB_ID.test(v);
const validId = (v) => typeof v === "string" && ID.test(v);
const validPath = (v) => typeof v === "string" && v.length >= 1 && !CONTROL.test(v);
const validLine = (v) => Number.isInteger(v) && v >= 1;

// A comment's place and text, as the page sees them: { id, path, line, end_line, side, commit, text }.
function validComment(c) {
  return isPlainObject(c) && validId(c.id) && validPath(c.path) && validLine(c.line)
    && (c.end_line === null || (Number.isInteger(c.end_line) && c.end_line >= c.line))
    && SIDES.includes(c.side) && isSha(c.commit) && typeof c.text === "string";
}

// A new comment on lines `start`–`end` (0-based) of a diff side (review.parseUri's answer), or null when the side
// doesn't name a job and its side, or the text is only whitespace.
function makeComment(side, range, text, id) {
  if (!side || side.empty || !validRepo(side.repo) || !validJob(side.job) || !SIDES.includes(side.side)) return null;
  if (!isSha(side.sha) || !validPath(side.path) || !validId(id)) return null;
  if (typeof text !== "string" || !text.trim()) return null;
  const { start, end } = range;
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end < start) return null;
  return { id, repo: side.repo, job: side.job, path: side.path, line: start + 1, end_line: end > start ? end + 1 : null,
           side: side.side, commit: side.sha, text };
}

// The page's showComments, deleteComment or commentsSent as a new object with only its fields, or null when it isn't
// what the protocol says.
function parsePageMessage(msg) {
  if (!isPlainObject(msg) || !validRepo(msg.repo) || !validJob(msg.job)) return null;
  const { type, repo, job } = msg;
  if (type === "showComments") return { type, repo, job };
  if (type === "deleteComment" && validId(msg.id)) return { type, repo, job, id: msg.id };
  if (type === "commentsSent" && Array.isArray(msg.ids) && msg.ids.every(validId)) {
    return { type, repo, job, ids: msg.ids.slice() };
  }
  return null;
}

// The extension's comments message for a job: its unsent comments, without their repo and job.
function pageMessage(repo, job, list) {
  return {
    type: "comments", repo, job,
    comments: list.map(({ id, path, line, end_line, side, commit, text }) => ({ id, path, line, end_line, side, commit, text })),
  };
}

// The unsent comments, per repository and job, in a vscode Memento (context.globalState).
function createStore(memento) {
  const key = (repo, job) => `${repo}\n${job}`;
  const all = () => {
    const data = memento.get(KEY);
    return isPlainObject(data) ? data : {};
  };
  const save = (repo, job, list) => {
    const data = { ...all() };
    if (list.length) data[key(repo, job)] = list;
    else delete data[key(repo, job)];
    return memento.update(KEY, data);
  };
  const list = (repo, job) => {
    const stored = all()[key(repo, job)];
    return (Array.isArray(stored) ? stored : [])
      .filter((c) => validComment(c) && c.repo === repo && c.job === job)
      .map((c) => ({ ...c }));
  };
  return {
    list,
    add(comment) {
      return save(comment.repo, comment.job, [...list(comment.repo, comment.job), comment]);
    },
    edit(repo, job, id, text) {
      return save(repo, job, list(repo, job).map((c) => (c.id === id ? { ...c, text } : c)));
    },
    // Removes the comments with these ids; unknown ids are ignored.
    remove(repo, job, ids) {
      return save(repo, job, list(repo, job).filter((c) => !ids.includes(c.id)));
    },
  };
}

// The comments on one side of a diff: `path` at commit `sha`, on the base ("old") or head ("new") side.
function forSide(list, sha, path, side) {
  return list.filter((c) => c.commit === sha && c.path === path && c.side === side);
}

module.exports = {
  COMMENTABLE, KEY, validComment, makeComment, parsePageMessage, pageMessage, createStore, forSide,
};
