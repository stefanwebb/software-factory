# Software Factory for VS Code

The software factory's board in a VS Code editor tab. It frames the factory server's own page in its embedded
mode (`?embed=vscode`), so the board takes the editor's theme and outside links open in your browser.

- **Factory: Open Board** (or click **Factory** in the status bar) opens the board in one tab per window, on the
  repository the window's folder belongs to when it is on the machine's list.
- The status bar shows **Factory** while the server runs and **Factory off** while it doesn't.
- With no server running, the tab offers **Start server** (`factory serve --background`, which keeps running after
  VS Code closes) and **Start in a terminal** (`factory serve` in an editor terminal). The extension never stops a
  server: use `factory stop`.
- The tab's title bar has a button to open the board in your browser.
- Choosing a job on the board opens it in one job tab beside the board, without the side list of jobs or the link
  back to the board. Choosing another job reuses that tab, wherever it is, and the board marks the job open beside
  it. Both tabs come back after a window reload.
- On a job's page, **Review changes** opens the job's changes in VS Code's multi-file diff editor, and a click on a
  changed file opens its diff. Both are read from the local repository; when that can't be done, a message says
  why and offers the pull request on GitHub.
- While a job waits in `needs-human` or `approved`, you can comment on lines on either side of its diff. The
  comments stay unsent, per job and across restarts, until **Send feedback to the builder** on the job's page sends
  them with your text.

It works in desktop VS Code on macOS and Linux, in windows on local folders. It isn't published to the Marketplace.

## Settings

`softwareFactory.path`: the full path to the `factory` command, for when VS Code's `PATH` doesn't include it.
Empty by default: the extension then looks on `PATH` and in `~/.local/bin`. It is a machine setting, so a
workspace's settings can't change it.

`softwareFactory.zoom`: the Factory tabs' own zoom, as a percentage from 50 to 200 (100 by default), set with
Ctrl/Cmd `+`, `-` and `0` while a Factory tab has focus, or with **Factory: Zoom In**, **Zoom Out** and **Reset Zoom**.
It is compensated for `window.zoomLevel`, so at 100 a Factory tab looks as it does at the window's normal zoom.

## Build and install

Plain JavaScript, no dependencies and no build step. From this folder:

```bash
npx @vscode/vsce package
code --install-extension software-factory-*.vsix
```

Or run **Extensions: Install from VSIX…** in VS Code and pick the `.vsix` file.

## Development

`extension.js` is the only module that uses the `vscode` API; the logic is in `lib/`. `tests/test_vscode.py` in the
repository runs it under node with a stand-in `vscode` module (`uv run pytest -q tests/test_vscode.py`).
