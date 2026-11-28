# -*- coding: utf-8 -*-
"""测试用的小工具：真 PNG、真 JPEG 头、以及把 AstrBot 临时目录关进沙箱。"""

from __future__ import annotations

import base64
import contextlib
import os
import struct
import tempfile
import zlib
from pathlib import Path


def make_png(width: int = 4, height: int = 3, color: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    """生成一张真实可解码的 PNG（RGB，无滤波），返回原始字节。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        crc = zlib.crc32(body) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + bytes(color) * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


# 最小 JPEG 头（SOI + APP0/JFIF + SOF0 片段已足够让 mime 嗅探判定为 jpeg）
_JPEG_BYTES = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xc0\x00\x0b\x08\x00\x02\x00\x03\x01\x01\x11\x00"
    b"\xff\xd9"
)


def make_jpeg() -> bytes:
    """返回一段能以 magic number 判定为 JPEG 的字节。"""
    return _JPEG_BYTES


def to_data_uri(payload: bytes, mime: str = "image/png") -> str:
    """把字节包成 data URI。"""
    return f"data:{mime};base64," + base64.b64encode(payload).decode("ascii")


def png_data_uri(payload: bytes | None = None, mime: str = "image/png") -> str:
    """真 PNG 的 data URI。"""
    return to_data_uri(make_png() if payload is None else payload, mime)


@contextlib.contextmanager
def astrbot_root(path: str | os.PathLike[str] | None = None):
    """把 ``ASTRBOT_ROOT`` 指向一个一次性目录，避免测试写进生产 ``data/temp``。

    ``get_astrbot_temp_path()`` 在**调用时**读环境变量，所以只要在这个上下文里
    调用被测函数即可。
    """
    previous = os.environ.get("ASTRBOT_ROOT")
    created = None
    if path is None:
        created = tempfile.mkdtemp(prefix="imgslim_root_")
        path = created
    os.environ["ASTRBOT_ROOT"] = str(Path(path).resolve())
    try:
        yield Path(os.environ["ASTRBOT_ROOT"])
    finally:
        if previous is None:
            os.environ.pop("ASTRBOT_ROOT", None)
        else:
            os.environ["ASTRBOT_ROOT"] = previous
        if created:
            import shutil

            shutil.rmtree(created, ignore_errors=True)


def count_files(directory: Path) -> int:
    """递归数文件个数（目录不存在算 0）。"""
    if not directory.exists():
        return 0
    return sum(1 for item in directory.rglob("*") if item.is_file())
