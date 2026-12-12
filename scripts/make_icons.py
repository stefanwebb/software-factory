"""Draw the factory logo as PNG icons, with no dependencies: scanline fill at 4x, then average down."""
import struct, sys, zlib
from pathlib import Path

BG, FG = (194, 65, 12), (255, 255, 255)
GLYPH = [(8, 24), (8, 14), (13.5, 18), (13.5, 14), (19, 18), (19, 8), (24, 8), (24, 24)]  # in a 32-unit box
SS = 4


def spans(points, y):
    xs = []
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        if (y1 <= y < y2) or (y2 <= y < y1):
            xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
    xs.sort()
    return list(zip(xs[::2], xs[1::2]))


def icon(size, radius, glyph_scale):
    n = size * SS
    r = radius * n
    k = n / 32 * glyph_scale
    off = (n - 32 * k) / 2
    glyph = [(off + x * k, off + y * k) for x, y in GLYPH]
    rows = []
    for j in range(n):
        y = j + 0.5
        row = bytearray(n)
        dy = max(r - y, y - (n - r), 0)            # how far into a corner band this row is
        inset = r - (r * r - dy * dy) ** 0.5 if dy else 0
        a, b = max(0, round(inset)), min(n, round(n - inset))
        row[a:b] = b"\x01" * (b - a)
        for x1, x2 in spans(glyph, y):
            a, b = max(0, round(x1)), min(n, round(x2))
            row[a:b] = b"\x02" * (b - a)
        rows.append(row)
    out = bytearray()
    for j in range(size):
        out.append(0)
        block = rows[j * SS:(j + 1) * SS]
        for i in range(size):
            bg = fg = 0
            for row in block:
                cell = row[i * SS:(i + 1) * SS]
                bg += cell.count(1)
                fg += cell.count(2)
            cover = bg + fg
            if cover:
                out += bytes((c1 * bg + c2 * fg) // cover for c1, c2 in zip(BG, FG)) + bytes([255 * cover // (SS * SS)])
            else:
                out += b"\0\0\0\0"
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(out), 9)) + chunk(b"IEND", b""))


dest = Path(sys.argv[1])
for name, size, radius, scale in (("icon-192.png", 192, 0.22, 1.0), ("icon-512.png", 512, 0.22, 1.0),
                                  ("icon-maskable-512.png", 512, 0.0, 0.68), ("apple-touch-icon.png", 180, 0.0, 0.86)):
    (dest / name).write_bytes(icon(size, radius, scale))
    print(name, (dest / name).stat().st_size, "bytes")
