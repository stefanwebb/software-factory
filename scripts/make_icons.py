"""Draw the logo, a factory between curly braces, as PNG icons, with no dependencies: scanline fill at 4x, then
average down.

Small sizes use a bolder version of the same drawing, in a 32-unit box: `docs/favicon.svg`, the docs logos,
and inline in `static/index.html` (the tab icon and the top bar) and `static/offline.html`; `menubar_app.py` draws it
without its tile for the menu bar, and `vscode/media/` has it without its tile for VS Code. Change them together.
Run as `python scripts/make_icons.py src/software_factory/static/icons`.
"""
import struct, sys, zlib
from pathlib import Path

BG, FG, ACCENT = (30, 64, 175), (255, 255, 255), (147, 197, 253)  # #1E40AF, #FFFFFF, #93C5FD
PALETTE = (BG, FG, ACCENT)  # a cell of a row holds 0 for nothing, or 1 + an index into this
SS = 4

# A shape is a function from a row's y to the (x1, x2) spans it covers on that row, in a 512-unit box.


def poly(points):
    def spans(y):
        xs = []
        for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
            if (y1 <= y < y2) or (y2 <= y < y1):
                xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
        xs.sort()
        return list(zip(xs[::2], xs[1::2]))
    return spans


def box(x1, y1, x2, y2, r):
    """A filled rectangle with rounded corners."""
    def spans(y):
        if not y1 <= y < y2:
            return []
        dy = max(y1 + r - y, y - (y2 - r), 0)  # how far into a corner band this row is
        inset = r - (r * r - dy * dy) ** 0.5 if dy else 0
        return [(x1 + inset, x2 - inset)]
    return spans


def disc(cx, cy, r):
    return box(cx - r, cy - r, cx + r, cy + r, r)


def bend(cx, cy, r, w, right, down):
    """A quarter of a ring `w` wide around (cx, cy): the part to the right or left of it, and below or above it."""
    outer, inner = r + w / 2, r - w / 2
    def spans(y):
        dy = y - cy
        if (dy >= 0) != down or abs(dy) >= outer:
            return []
        far = (outer * outer - dy * dy) ** 0.5
        near = (inner * inner - dy * dy) ** 0.5 if abs(dy) < inner else 0
        return [(cx + near, cx + far)] if right else [(cx - far, cx - near)]
    return spans


def rounded(corners):
    """A polygon whose corners, given as (x, y, radius), are rounded off."""
    points = []
    for i, (px, py, r) in enumerate(corners):
        ends = []
        for qx, qy, _ in (corners[i - 1], corners[(i + 1) % len(corners)]):
            length = ((qx - px) ** 2 + (qy - py) ** 2) ** 0.5
            ends.append((px + (qx - px) / length * r, py + (qy - py) / length * r))
        (ax, ay), (bx, by) = ends
        for step in range(9):  # a quadratic curve from one end to the other, bent towards the corner
            t = step / 8
            points.append(((1 - t) ** 2 * ax + 2 * t * (1 - t) * px + t * t * bx,
                           (1 - t) ** 2 * ay + 2 * t * (1 - t) * py + t * t * by))
    return poly(points)


def brace(left, w=28):
    """A curly brace as a stroke `w` wide with round ends: the left one, or its mirror image."""
    h = w / 2
    def x(v):
        return v if left else 512 - v
    def bar(x1, y1, x2, y2):
        return box(min(x(x1), x(x2)), y1, max(x(x1), x(x2)), y2, 0)
    return [disc(x(172), 128, h), bar(164, 128 - h, 172, 128 + h), bend(x(164), 160, 32, w, not left, False),
            bar(132 - h, 160, 132 + h, 216), bend(x(92), 216, 40, w, left, True), disc(x(92), 256, h),
            bend(x(92), 296, 40, w, left, False), bar(132 - h, 296, 132 + h, 352),
            bend(x(164), 352, 32, w, not left, True), bar(164, 384 - h, 172, 384 + h), disc(x(172), 384, h)]


# Painted in this order: the two braces, then between them a flat-roofed factory with a chimney, then its three
# windows in the tile's colour.
DRAWING = (
    [(3, shape) for shape in brace(True) + brace(False)]
    + [(2, rounded([(182, 340, 6), (182, 236, 10), (284, 236, 8), (284, 172, 10), (330, 172, 10), (330, 340, 6)]))]
    + [(1, box(x, 264, x + 28, 292, 4)) for x in (200, 242, 284)]
)


def icon(size, radius, glyph_scale):
    n = size * SS
    r = radius * n
    k = n / 512 * glyph_scale
    off = (n - 512 * k) / 2
    rows = []
    for j in range(n):
        y = j + 0.5
        row = bytearray(n)
        dy = max(r - y, y - (n - r), 0)            # how far into a corner band this row is
        inset = r - (r * r - dy * dy) ** 0.5 if dy else 0
        a, b = max(0, round(inset)), min(n, round(n - inset))
        row[a:b] = b"\x01" * (b - a)
        for cell, shape in DRAWING:
            for x1, x2 in shape((y - off) / k):
                a, b = max(0, round(off + x1 * k)), min(n, round(off + x2 * k))
                if b > a:
                    row[a:b] = bytes([cell]) * (b - a)
        rows.append(row)
    out = bytearray()
    for j in range(size):
        out.append(0)
        block = rows[j * SS:(j + 1) * SS]
        for i in range(size):
            counts = [0] * len(PALETTE)
            for row in block:
                cell = row[i * SS:(i + 1) * SS]
                for c in range(len(PALETTE)):
                    counts[c] += cell.count(c + 1)
            cover = sum(counts)
            if cover:
                out += bytes(sum(rgb[ch] * count for rgb, count in zip(PALETTE, counts)) // cover for ch in range(3))
                out.append(255 * cover // (SS * SS))
            else:
                out += b"\0\0\0\0"
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(out), 9)) + chunk(b"IEND", b""))


dest = Path(sys.argv[1])
# At scale 1.0 the drawing is about 70% of the box wide, and its farthest points (the braces' outer bends) are about
# 35% of the box from the centre. The icons are scaled so the drawing is about 80% of the tile's width, with about 10%
# margin each side; the maskable one a little less, so that it stays inside the safe circle (40% radius).
for name, size, radius, scale in (("icon-192.png", 192, 0.22, 1.15), ("icon-512.png", 512, 0.22, 1.15),
                                  ("icon-maskable-512.png", 512, 0.0, 1.11), ("apple-touch-icon.png", 180, 0.0, 1.15)):
    (dest / name).write_bytes(icon(size, radius, scale))
    print(name, (dest / name).stat().st_size, "bytes")
