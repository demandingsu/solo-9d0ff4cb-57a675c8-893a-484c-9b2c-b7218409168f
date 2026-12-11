"""经典 TIFF（统一小端 II）的流式写出器，拆页 / 并页成品共用。

布局与合卷成品保持一致：8 字节头（先占位）→ 逐页条带（字对齐填充）→
连续 IFD 区，最后回填首个 IFD 偏移。调用方每次只写一条行像素，
页级元数据在 :meth:`TiffWriter.begin_page` 时登记，整页像素从不进内存。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import BinaryIO

from .codec import packbits_encode
from .tiff import (
    TAG_BITS_PER_SAMPLE,
    TAG_COMPRESSION,
    TAG_IMAGE_LENGTH,
    TAG_IMAGE_WIDTH,
    TAG_PHOTOMETRIC,
    TAG_SAMPLES_PER_PIXEL,
    TAG_STRIP_BYTE_COUNTS,
    TAG_STRIP_OFFSETS,
)

_IFD_BYTES = 2 + 8 * 12 + 4  # 条目数 + 8 个标签 + 下一 IFD 偏移
# 经典 TIFF 偏移是 uint32，成品不得超过 4 GiB
_MAX_OUTPUT_SIZE = 0xFFFFFFFF


class TiffWriteError(Exception):
    """成品写出条件不满足，消息可直接展示给用户。"""


@dataclass
class _PlacedPage:
    width: int
    length: int
    photometric: int
    strip_offset: int
    strip_count: int
    compression: int


def _pack_ifd(page: _PlacedPage, next_ifd: int) -> bytes:
    values = {
        TAG_IMAGE_WIDTH: page.width,
        TAG_IMAGE_LENGTH: page.length,
        TAG_BITS_PER_SAMPLE: 8,
        TAG_COMPRESSION: page.compression,
        TAG_PHOTOMETRIC: page.photometric,
        TAG_STRIP_OFFSETS: page.strip_offset,
        TAG_SAMPLES_PER_PIXEL: 1,
        TAG_STRIP_BYTE_COUNTS: page.strip_count,
    }
    types = {
        TAG_IMAGE_WIDTH: 4 if page.width > 0xFFFF else 3,
        TAG_IMAGE_LENGTH: 4 if page.length > 0xFFFF else 3,
        TAG_BITS_PER_SAMPLE: 3,
        TAG_COMPRESSION: 3,
        TAG_PHOTOMETRIC: 3,
        TAG_STRIP_OFFSETS: 4,
        TAG_SAMPLES_PER_PIXEL: 3,
        TAG_STRIP_BYTE_COUNTS: 4 if page.strip_count > 0xFFFF else 3,
    }
    out = bytearray()
    out += len(values).to_bytes(2, "little")
    for tag in sorted(values):
        ftype = types[tag]
        out += tag.to_bytes(2, "little")
        out += ftype.to_bytes(2, "little")
        out += (1).to_bytes(4, "little")  # count 恒为 1
        value = values[tag]
        if ftype == 3:  # SHORT，值在左前两字节，后两字节补 0
            if value > 0xFFFF:
                raise TiffWriteError("内部错误：SHORT 值超界")
            out += value.to_bytes(2, "little") + b"\x00\x00"
        else:  # LONG
            out += value.to_bytes(4, "little")
    out += next_ifd.to_bytes(4, "little")
    assert len(out) == _IFD_BYTES
    return bytes(out)


class TiffWriter:
    """顺序写出多页经典 TIFF；先逐页写条带，:meth:`finish` 补 IFD 与头。"""

    def __init__(self, fp: BinaryIO):
        self._fp = fp
        self._pages: list[_PlacedPage] = []
        self._current: _PlacedPage | None = None
        self._rows_written = 0
        fp.write(b"\x00" * 8)  # 头部占位，最后回填

    def begin_page(
        self, width: int, length: int, compression: int, photometric: int
    ) -> None:
        if self._current is not None:
            raise TiffWriteError("内部错误：上一页尚未结束就开始新页")
        if width <= 0 or length <= 0:
            raise TiffWriteError("成品页宽或高为 0")
        if compression not in (1, 32773):
            raise TiffWriteError(f"不支持的成品压缩方式 {compression}")
        if photometric not in (0, 1):
            raise TiffWriteError(f"不支持的成品光度解释 {photometric}")
        self._current = _PlacedPage(
            width=width,
            length=length,
            photometric=photometric,
            strip_offset=self._fp.tell(),
            strip_count=0,
            compression=compression,
        )
        self._rows_written = 0

    def write_row(self, row: bytes) -> None:
        if self._current is None:
            raise TiffWriteError("内部错误：未开始页面就写入行像素")
        if len(row) != self._current.width:
            raise TiffWriteError(
                f"输出行宽 {len(row)} 与页宽 {self._current.width} 不一致"
            )
        if self._rows_written >= self._current.length:
            raise TiffWriteError("写入行数超过页高")
        payload = (
            packbits_encode(row)
            if self._current.compression == 32773
            else row
        )
        self._fp.write(payload)
        self._current.strip_count += len(payload)
        self._rows_written += 1

    def end_page(self) -> None:
        if self._current is None:
            raise TiffWriteError("内部错误：没有进行中的页面")
        if self._rows_written != self._current.length:
            raise TiffWriteError(
                f"成品页只写入 {self._rows_written} 行，应为 {self._current.length} 行"
            )
        if self._current.strip_count % 2:  # TIFF 约定字对齐（不计入字节数）
            self._fp.write(b"\x00")
        if self._fp.tell() > _MAX_OUTPUT_SIZE - _IFD_BYTES * 2:
            raise TiffWriteError("成品超过经典 TIFF 的 4 GiB 上限")
        self._pages.append(self._current)
        self._current = None

    def finish(self) -> int:
        """写出全部 IFD 并回填头，返回成品总字节数。"""
        if self._current is not None:
            raise TiffWriteError("内部错误：最后一页未结束")
        if not self._pages:
            raise TiffWriteError("没有任何可写出的页面")
        ifd_region_start = self._fp.tell()
        total_ifd_bytes = len(self._pages) * _IFD_BYTES
        if ifd_region_start + total_ifd_bytes > _MAX_OUTPUT_SIZE:
            raise TiffWriteError("成品超过经典 TIFF 的 4 GiB 上限")
        ifd_positions = [
            ifd_region_start + i * _IFD_BYTES for i in range(len(self._pages))
        ]
        for i, page in enumerate(self._pages):
            next_ifd = ifd_positions[i + 1] if i + 1 < len(self._pages) else 0
            self._fp.write(_pack_ifd(page, next_ifd))
        total = self._fp.tell()
        self._fp.seek(0)
        header = b"II" + (42).to_bytes(2, "little") + ifd_positions[0].to_bytes(4, "little")
        self._fp.write(header)
        self._fp.seek(total)
        return total
