# Software Factory for VS Code

The software factory's board in a VS Code editor tab. It frames the factory server's own page in its embedded
mode (`?embed=vscode`), so the board takes the editor's theme and outside links open in your browser.

- **Factory: Open Board** (or click **Factory** in the status bar, or the **Software Factory** icon in the activity
  bar) opens the board in one tab per window, on the repository the window's folder belongs to when it is on the
  machine's list.
- The activity bar icon's **Factory** view says whether the server is running and has buttons for **Open Board**,
  **Open Board in Browser** and, while the server is off, **Start server** (also **Factory: Start Server**).
- The status bar shows **Factory** while the server runs and **Factory off** while it doesn't.
- With no server running, the tab offers **Start server** (`factory serve --background`, which keeps running after
  VS Code closes, and on a Mac also brings up the menu bar icon) and **Start in a terminal**
  (`factory serve --foreground` in an editor terminal). The extension never stops a
  server: use `factory stop`.
- The tab's title bar has a button to open the board in your browser.
- Choosing a job on the board opens it in one job tab in the board's editor group, without splitting the editor,
  and without the side list of jobs, the link back to the board or the row of controls (repository drop-down, view
  tabs, Auto-refresh, Settings): use the board tab for those. Choosing another job reuses that tab, wherever it is,
  and the board marks the job open in it. Both tabs come back after a window reload.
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
It is independent of the window's zoom: zooming the window, by `window.zoomLevel`, **View: Zoom In/Out/Reset** or the
zoom keys with an editor focused, leaves the Factory tabs' size as it is, and so does moving the window to another
display. The tab measures the window's zoom from the display's pixel ratio, which can't tell a few cases apart.
These are taken as a move to another display, so the tab keeps its size and a zoom among them isn't offset:

- moving the window between displays whose scales differ by a zoom step (a factor of 1.2, 1.44, …), for example
  125% and 150%, or 250% and 300%: it looks like a zoom, so zooming the window the same way (one step in on a 125%
  display, which reads as a 150% display) isn't offset;
- changing `window.zoomLevel` by a fraction of a step while a Factory tab is open (a tab opened afterwards is
  offset);
- opening a tab while the window's own zoom differs from `window.zoomLevel` in a way that also reads as a display's
  scale, for example zoomed in one step on a 125% display.

The Factory zoom keys correct the size in any of these cases.

## Install and update

With the factory installed, run:

```bash
factory vscode
```

It builds the extension from the factory's own copy of these files and installs it with VS Code's `code` command
(`code --install-extension --force`). It needs no Node and no network. It looks for `code` on `PATH`, then in VS
Code's usual places; for another editor, such as VS Code Insiders or VSCodium, pass `--code /path/to/code`. Run
**Developer: Reload Window** in open windows to start using it.

Run the same command again after updating the factory. Each build carries a fingerprint of its files: when the
running server's copy of the extension differs from the installed one, the extension shows "A newer Software Factory
extension is available" with an **Update** button, which runs `factory vscode` and then offers **Reload Window**.
`factory doctor` also says whether the installed extension is up to date.

## Development

`extension.js` is the only module that uses the `vscode` API; the logic is in `lib/`. `tests/test_vscode.py` in the
repository runs it under node with a stand-in `vscode` module (`uv run pytest -q tests/test_vscode.py`).

To build the extension by hand instead, with Node, from this folder:

```bash
npx @vscode/vsce package
code --install-extension software-factory-*.vsix
```

Or run **Extensions: Install from VSIX…** in VS Code and pick the `.vsix` file. A hand-built extension has no
fingerprint (`fingerprint.json`), so it never shows the update notification.
