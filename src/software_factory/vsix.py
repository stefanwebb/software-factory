"""The VS Code extension's files: finding the factory's copy, its fingerprint, and building the .vsix.

`package.json`'s version never changes, so each build carries a fingerprint of its files instead
(`fingerprint.json`): `factory vscode` writes it, `factory doctor` compares the installed one with it, `/api/ping`
reports the server's copy and the extension offers an update when the two differ.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import zipfile
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape, quoteattr

FINGERPRINT_FILE = "fingerprint.json"
NAME = "software-factory"
PUBLISHER = "software-factory"
CODE_LOCATIONS = (
    "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    "~/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    "/usr/bin/code",
    "/usr/local/bin/code",
    "/snap/bin/code",
)
CONTENT_TYPES = {
    ".json": "application/json",
    ".js": "application/javascript",
    ".md": "text/markdown",
    ".vsixmanifest": "text/xml",
}


def candidates(package_dir: Path | None = None) -> list[Path]:
    """Where the factory's copy may be: inside an installed wheel, then in an editable checkout."""
    package_dir = package_dir or Path(__file__).parent
    return [package_dir / "vscode_extension", package_dir.parent.parent / "vscode"]


def _manifest(src: Path) -> dict | None:
    try:
        data = json.loads((src / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def source_dir(package_dir: Path | None = None) -> Path | None:
    """The factory's copy of the extension, or None when neither candidate holds it."""
    for folder in candidates(package_dir):
        data = _manifest(folder)
        if data and data.get("name") == NAME and data.get("publisher") == PUBLISHER:
            return folder
    return None


def shipped_files(src: Path) -> list[tuple[str, Path]]:
    """(relative path, file) of every file the extension ships, sorted by the path's UTF-8 bytes."""
    files = []
    for root, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
        for name in names:
            path = Path(root) / name
            rel = path.relative_to(src).as_posix()
            if name.startswith(".") or name.endswith(".vsix") or rel == FINGERPRINT_FILE or not path.is_file():
                continue
            files.append((rel, path))
    return sorted(files, key=lambda f: f[0].encode())


def _hash(files: list[tuple[str, Path]]) -> str:
    digest = hashlib.sha256()
    for rel, path in files:
        data = path.read_bytes()
        digest.update(rel.encode() + b"\0" + str(len(data)).encode() + b"\0")
        digest.update(data)
    return digest.hexdigest()[:16]


def fingerprint(src: Path) -> str:
    """The first 16 hex characters of a SHA-256 over the shipped files' paths, lengths and contents."""
    return _hash(shipped_files(src))


_cache: tuple[tuple, str] | None = None
_cache_lock = threading.Lock()


def current_fingerprint() -> str | None:
    """The fingerprint of the factory's copy as it is on disk now, or None when it isn't found. The files are
    listed and stat'ed on every call; they are hashed again only when a path, mtime or size changed."""
    global _cache
    src = source_dir()
    if src is None:
        return None
    try:
        files = shipped_files(src)
        stats = [(rel, path.stat()) for rel, path in files]
        key = (str(src),) + tuple((rel, st.st_mtime_ns, st.st_size) for rel, st in stats)
        with _cache_lock:
            if _cache and _cache[0] == key:
                return _cache[1]
        value = _hash(files)
    except OSError:  # a file went while it was being read
        return None
    with _cache_lock:
        _cache = (key, value)
    return value


def manifest_xml(data: dict, shipped: set[str]) -> str:
    """extension.vsixmanifest for the extension whose package.json is `data`."""
    def a(value: object) -> str:
        return quoteattr(str(value))

    readme = "README.md" in shipped
    license_ = "LICENSE" in shipped
    engine = (data.get("engines") or {}).get("vscode", "")
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" '
        'xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">',
        "  <Metadata>",
        f'    <Identity Language="en-US" Id={a(data.get("name", ""))} Version={a(data.get("version", ""))} '
        f'Publisher={a(data.get("publisher", ""))} />',
        f"    <DisplayName>{escape(str(data.get('displayName', data.get('name', ''))))}</DisplayName>",
        f'    <Description xml:space="preserve">{escape(str(data.get("description", "")))}</Description>',
        f"    <Categories>{escape(','.join(str(c) for c in data.get('categories') or []))}</Categories>",
        "    <GalleryFlags>Public</GalleryFlags>",
        "    <Properties>",
        f'      <Property Id="Microsoft.VisualStudio.Code.Engine" Value={a(engine)} />',
        '      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace" />',
        "    </Properties>",
    ]
    if license_:
        lines.append("    <License>extension/LICENSE</License>")
    lines += [
        "  </Metadata>",
        '  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code" /></Installation>',
        "  <Dependencies />",
        "  <Assets>",
        '    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />',
    ]
    if readme:
        lines.append('    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" '
                     'Addressable="true" />')
    if license_:
        lines.append('    <Asset Type="Microsoft.VisualStudio.Services.Content.License" Path="extension/LICENSE" '
                     'Addressable="true" />')
    lines += ["  </Assets>", "</PackageManifest>", ""]
    return "\n".join(lines)


def content_types_xml(entries: list[str]) -> str:
    """[Content_Types].xml giving every entry in the zip a content type."""
    defaults: dict[str, str] = {}
    overrides: list[str] = []
    for entry in entries:
        name = entry.rsplit("/", 1)[-1]
        ext = Path(name).suffix
        if ext:
            defaults.setdefault(ext[1:], CONTENT_TYPES.get(ext, "application/octet-stream"))
        else:
            overrides.append(entry)
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">']
    lines += [f"  <Default Extension={quoteattr(ext)} ContentType={quoteattr(t)} />" for ext, t in sorted(defaults.items())]
    lines += [f'  <Override PartName={quoteattr("/" + e)} ContentType="text/plain" />' for e in overrides]
    lines += ["</Types>", ""]
    return "\n".join(lines)


def build(src: Path, dest_dir: Path) -> Path:
    """Writes software-factory-<fingerprint>.vsix into dest_dir from the extension in src, and returns its path."""
    files = shipped_files(src)
    fp = _hash(files)
    data = _manifest(src) or {}
    entries = (["extension.vsixmanifest"] + [f"extension/{rel}" for rel, _ in files]
               + [f"extension/{FINGERPRINT_FILE}"])
    out = dest_dir / f"software-factory-{fp}.vsix"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("extension.vsixmanifest", manifest_xml(data, {rel for rel, _ in files}))
        z.writestr("[Content_Types].xml", content_types_xml(entries))
        for rel, path in files:
            z.write(path, f"extension/{rel}")
        z.writestr(f"extension/{FINGERPRINT_FILE}", json.dumps({"fingerprint": fp}) + "\n")
    return out


def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_code(given: str | None, env_path: str | None) -> tuple[str | None, list[str]]:
    """(VS Code's `code` program, []), or (None, the places looked): `given` only when there is one, else PATH and
    then CODE_LOCATIONS."""
    if given:
        path = os.path.expanduser(given)
        return (path, []) if _executable(path) else (None, [path])
    found = shutil.which("code", path=env_path)
    if found:
        return found, []
    looked = ["PATH"]
    for location in CODE_LOCATIONS:
        path = os.path.expanduser(location)
        if _executable(path):
            return path, []
        looked.append(path)
    return None, looked


def installed_state(home: Path, fp: str) -> Literal["up to date", "out of date", "not installed"]:
    """Whether VS Code's extensions folder under `home` holds this build of the extension, another one, or none."""
    folders = [p for p in (home / ".vscode" / "extensions").glob(f"{PUBLISHER}.{NAME}-*") if p.is_dir()]
    if not folders:
        return "not installed"
    for folder in folders:
        try:
            data = json.loads((folder / FINGERPRINT_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("fingerprint") == fp:
            return "up to date"
    return "out of date"
