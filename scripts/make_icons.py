"""Draw the conveyor logo as PNG icons, with no dependencies: scanline fill at 4x, then average down.

Small sizes use a bolder version of the same drawing, in a 32-unit box: `docs/favicon.svg`, the docs logos,
and inline in `static/index.html` (the tab icon and the top bar) and `static/offline.html`; `menubar_app.py` draws it
without its tile for the menu bar. Change them together.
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


def minus(shape, hole):
    """What `shape` covers and `hole` doesn't. `hole` has at most one span on a row."""
    def spans(y):
        cut = hole(y)
        if not cut:
            return shape(y)
        (c1, c2), out = cut[0], []
        for x1, x2 in shape(y):
            if c1 > x1:
                out.append((x1, min(x2, c1)))
            if c2 < x2:
                out.append((max(x1, c2), x2))
        return out
    return spans


def outline(x1, y1, x2, y2, r, w):
    """A rounded rectangle's outline, `w` wide, centred on its edge."""
    h = w / 2
    return minus(box(x1 - h, y1 - h, x2 + h, y2 + h, r + h), box(x1 + h, y1 + h, x2 - h, y2 - h, r - h))


def corners(x1, y1, x2, y2, r, w, leg):
    """The four corners of an outline, each side `leg` long, with round ends: a box that isn't built yet."""
    sides = minus(outline(x1, y1, x2, y2, r, w), lambda y: [(x1 + leg, x2 - leg)])
    ends = [disc(x, y, w / 2) for x in (x1 + leg, x2 - leg) for y in (y1, y2)]
    ends += [disc(x, y, w / 2) for x in (x1, x2) for y in (y1 + leg, y2 - leg)]
    return [lambda y: [] if y1 + leg < y < y2 - leg else sides(y)] + ends


def line(x1, y1, x2, y2, w):
    """A straight stroke with round ends."""
    length = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
    nx, ny = -(y2 - y1) / length * w / 2, (x2 - x1) / length * w / 2
    return [poly([(x1 + nx, y1 + ny), (x2 + nx, y2 + ny), (x2 - nx, y2 - ny), (x1 - nx, y1 - ny)]),
            disc(x1, y1, w / 2), disc(x2, y2, w / 2)]


# Painted in this order: a belt on three rollers, and on it a box in outline corners, a box in outline
# and a finished box with a check.
DRAWING = (
    [(2, outline(84, 264, 428, 344, 40, 20))]
    + [(2, disc(x, 304, 13)) for x in (124, 256, 388)]
    + [(2, shape) for shape in corners(104, 156, 184, 236, 12, 14, 24)]
    + [(2, outline(216, 156, 296, 236, 12, 14))]
    + [(3, box(321, 149, 415, 243, 19))]
    + [(1, shape) for shape in line(346, 197, 362, 213, 14) + line(362, 213, 391, 181, 14)]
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
# At scale 1.0 the drawing's farthest point (the belt's rounded ends) is about 37% of the box from the centre, so it
# fits the maskable icon's safe circle (40% radius). The others are scaled so the drawing is about 80% of the tile's
# width, with about 10% margin each side.
for name, size, radius, scale in (("icon-192.png", 192, 0.22, 1.12), ("icon-512.png", 512, 0.22, 1.12),
                                  ("icon-maskable-512.png", 512, 0.0, 1.0), ("apple-touch-icon.png", 180, 0.0, 1.12)):
    (dest / name).write_bytes(icon(size, radius, scale))
    print(name, (dest / name).stat().st_size, "bytes")
