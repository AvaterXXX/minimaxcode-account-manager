#!/usr/bin/env python3
"""Draw the window icon with the standard library. No Pillow required."""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

SIZE = 256


def in_round_rect(x: float, y: float, x0: float, y0: float, x1: float, y1: float, radius: float) -> bool:
    if x < x0 or y < y0 or x > x1 or y > y1:
        return False
    dx = 0.0
    if x < x0 + radius:
        dx = x0 + radius - x
    elif x > x1 - radius:
        dx = x - (x1 - radius)
    dy = 0.0
    if y < y0 + radius:
        dy = y0 + radius - y
    elif y > y1 - radius:
        dy = y - (y1 - radius)
    return dx * dx + dy * dy <= radius * radius


# 坐标按 256 设计。后面的浅色人是另一个账户，前面的白色人是当前账户。
BLUE = (37, 99, 235, 255)
BACK = (219, 234, 254, 255)
FRONT = (255, 255, 255, 255)


def _in_circle(px: float, py: float, cx: float, cy: float, radius: float) -> bool:
    return (px - cx) ** 2 + (py - cy) ** 2 <= radius * radius


def _scale(value: float, size: int) -> float:
    return value * size / 256.0


def _color_at(px: float, py: float, size: int) -> tuple[int, int, int, int]:
    def s(value: float) -> float:
        return _scale(value, size)

    if _in_circle(px, py, s(164), s(104), s(30)) or in_round_rect(
        px, py, s(120), s(126), s(212), s(204), s(36)
    ):
        return FRONT
    if _in_circle(px, py, s(98), s(90), s(26)) or in_round_rect(
        px, py, s(64), s(108), s(134), s(182), s(32)
    ):
        return BACK
    if in_round_rect(px, py, s(20), s(20), s(236), s(236), s(52)):
        return BLUE
    return (0, 0, 0, 0)


def _coverage(x: int, y: int, size: int) -> tuple[int, int, int, int]:
    samples = 3
    total_r = 0
    total_g = 0
    total_b = 0
    total_a = 0
    for iy in range(samples):
        for ix in range(samples):
            red, green, blue, alpha = _color_at(
                x + (ix + 0.5) / samples,
                y + (iy + 0.5) / samples,
                size,
            )
            total_r += red * alpha
            total_g += green * alpha
            total_b += blue * alpha
            total_a += alpha
    if total_a == 0:
        return (0, 0, 0, 0)
    return (total_r // total_a, total_g // total_a, total_b // total_a, total_a // (samples * samples))


def draw(size: int) -> bytes:
    pixels = bytearray(size * size * 4)
    for y in range(size):
        for x in range(size):
            offset = (y * size + x) * 4
            pixels[offset:offset + 4] = bytes(_coverage(x, y, size))
    return bytes(pixels)


def write_png(path: Path, size: int, rgba: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = bytearray()
    row_bytes = size * 4
    for y in range(size):
        raw.append(0)
        raw.extend(rgba[y * row_bytes:(y + 1) * row_bytes])
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def scale(src: bytes, src_size: int, dst_size: int) -> bytes:
    if src_size == dst_size:
        return src
    out = bytearray(dst_size * dst_size * 4)
    for y in range(dst_size):
        y0 = y * src_size // dst_size
        y1 = max(y0 + 1, (y + 1) * src_size // dst_size)
        for x in range(dst_size):
            x0 = x * src_size // dst_size
            x1 = max(x0 + 1, (x + 1) * src_size // dst_size)
            total_a = 0
            total_r = 0
            total_g = 0
            total_b = 0
            count = (y1 - y0) * (x1 - x0)
            for sy in range(y0, y1):
                row = sy * src_size
                for sx in range(x0, x1):
                    i = (row + sx) * 4
                    alpha = src[i + 3]
                    total_r += src[i] * alpha
                    total_g += src[i + 1] * alpha
                    total_b += src[i + 2] * alpha
                    total_a += alpha
            if total_a == 0:
                continue
            dst_i = (y * dst_size + x) * 4
            out[dst_i] = total_r // total_a
            out[dst_i + 1] = total_g // total_a
            out[dst_i + 2] = total_b // total_a
            out[dst_i + 3] = total_a // count
    return bytes(out)


def dib32(size: int, rgba: bytes) -> bytes:
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
    xor = bytearray()
    for y in range(size - 1, -1, -1):
        for x in range(size):
            i = (y * size + x) * 4
            red, green, blue, alpha = rgba[i:i + 4]
            xor.extend((blue, green, red, alpha))
    mask_stride = ((size + 31) // 32) * 4
    return header + bytes(xor) + (b"\x00" * (mask_stride * size))


def write_ico(path: Path, images: list[tuple[int, bytes]]) -> None:
    count = len(images)
    header = struct.pack("<HHH", 0, 1, count)
    entries = bytearray()
    blobs = bytearray()
    offset = 6 + 16 * count
    for size, rgba in images:
        blob = dib32(size, rgba)
        blobs.extend(blob)
        entries.extend(
            struct.pack(
                "<BBBBHHII",
                size if size < 256 else 0,
                size if size < 256 else 0,
                0,
                0,
                1,
                32,
                len(blob),
                offset,
            )
        )
        offset += len(blob)
    path.write_bytes(header + bytes(entries) + bytes(blobs))


def main() -> None:
    root = Path(__file__).resolve().parent
    full = draw(SIZE)
    write_png(root / "app_icon.png", SIZE, full)
    images = []
    for size in (16, 32, 48, 256):
        images.append((size, full if size == SIZE else scale(full, SIZE, size)))
    write_ico(root / "app_icon.ico", images)
    print(f"wrote {root / 'app_icon.png'} and {root / 'app_icon.ico'}")


if __name__ == "__main__":
    main()
