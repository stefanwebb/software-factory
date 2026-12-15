---
name: major-release
description: Use when releasing a new major version of software-factory on GitHub (e.g. 0.3.1 → 1.0.0)
---

# Major release

Releases a new **major** version: increments the first digit of the semver and resets minor and patch to 0
(e.g. `0.3.1` → `1.0.0`). Use it when a change breaks existing setups: a config key renamed or removed, a
changed CLI, an HTTP API or `job.json` change that old data or scripts can't use. For other releases use
`/release` or `/patch`.

The package isn't on PyPI. A release is a version bump merged to `main`, an annotated tag on that commit, and a
GitHub release whose notes are the changelog entry. People install a release with
`uv tool install git+https://github.com/stefanwebb/software-factory@vX.Y.Z`.

## Steps

### 1. Check main and find the versions

- `main` is protected: every change goes through a pull request whose `tests (…)` checks pass, up to date with
  `main`. So the release is a PR too.
- Main's own checks must be green before releasing:
  `gh run list --branch main --workflow ci.yml --limit 1`. If the last run failed, stop and tell the user.
- The current version is `version = "X.Y.Z"` in `pyproject.toml`. The next version is `(X+1).0.0`.
- The previous release is the newest tag: `git fetch --tags origin && git tag --list 'v*' --sort=-v:refname | head -1`.
  If there is none, this is the first release and its changelog covers the whole history.

### 2. Work in a separate worktree

The factory's server may be running from the main checkout, so don't switch branches there:

```bash
git fetch origin
git worktree add -b release-v(X+1).0.0 "$TMPDIR/release-v(X+1).0.0" origin/main
cd "$TMPDIR/release-v(X+1).0.0"
```

### 3. Update the version

The version is in three places; change all of them:

- `pyproject.toml`: `version = "(X+1).0.0"`
- `src/software_factory/__init__.py`: `__version__ = "(X+1).0.0"`
- `uv.lock`: run `uv lock`, then check with `git diff uv.lock` that only the `software-factory` package's
  `version` line changed. If `uv lock` changed anything else, undo it (`git checkout uv.lock`) and edit that one
  line by hand.

### 4. Update CHANGELOG.md

If `CHANGELOG.md` doesn't exist, create it with a `# Changelog` heading. Put the new entry first, under that
heading:

```markdown
## (X+1).0.0 — YYYY-MM-DD

### Breaking changes
...

### New features
...

### Improvements (if applicable)
...

### Fixes (if applicable)
...
```

Summarise what was merged since the previous tag (the whole history for the first release):

```bash
git log vX.Y.Z..origin/main --oneline
```

Most commits are squash-merged pull requests whose title ends in `(#N)`. Keep the PR number on each line
(`- Pause a job after its current step (#174)`), so GitHub links it. Group related PRs into one line where that
reads better. Describe each change as a user of the factory sees it, in one plain sentence, not the commit title
verbatim. Put CI, test-only and tooling changes under Infrastructure, or leave out trivial ones.

Write the body of the new entry (everything under its `## (X+1).0.0` heading, without the heading) to
`$TMPDIR/release-notes.md` too: it becomes the GitHub release's notes.

### 5. Open the release PR and merge it

```bash
git add pyproject.toml src/software_factory/__init__.py uv.lock CHANGELOG.md
git commit -m "Release v(X+1).0.0: <one-line summary>"
git push -u origin release-v(X+1).0.0
gh pr create --base main --title "Release v(X+1).0.0" --body-file "$TMPDIR/release-notes.md"
factory queue-pr <pr> --wait
```

`factory queue-pr` (`uv run factory queue-pr` in a checkout without the `factory` command) puts the PR in the
factory's merge queue, so it merges in turn with the factory's own PRs instead of racing them for an up-to-date
`main`: the factory brings `main` in, waits for the checks and merges. It exits 0 once merged. Exit 1 means the
PR needs you, with the reason: find out why before doing anything else. Re-run a failed check
(`gh run rerun <run> --failed`) only when the failure clearly has nothing to do with the release, say so in your
report, then queue it again. Exit 2 means no factory server is running: then wait for the checks
(`gh pr checks <pr> --watch`) and merge with `gh pr merge <pr> --squash`, after `gh pr update-branch <pr>` and
another wait if `main` moved meanwhile. Delete the branch afterwards (`git push origin --delete release-v(X+1).0.0`).

### 6. Tag the merge commit

Tag the commit the PR merged as, not whatever `main` points at by now:

```bash
sha=$(gh pr view <pr> --json mergeCommit -q .mergeCommit.oid)
git fetch origin
git tag -a v(X+1).0.0 "$sha" -m "<same one-line summary>"
git push origin v(X+1).0.0
```

### 7. Publish the GitHub release

```bash
gh release create v(X+1).0.0 --verify-tag --title "v(X+1).0.0" --notes-file "$TMPDIR/release-notes.md"
```

### 8. Clean up

Leave the worktree and remove it: `cd` back to the main checkout, then
`git worktree remove "$TMPDIR/release-v(X+1).0.0"` and `git branch -D release-v(X+1).0.0` if it's still there.

## Report

Give the version, the release PR, the tag's commit and the release's link, and the install line
`uv tool install git+https://github.com/stefanwebb/software-factory@v(X+1).0.0`. Mention any check you re-ran.
