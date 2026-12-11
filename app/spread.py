"""跨页拆单页与单页并回跨页（流式，全程不持有整页像素）。

拆页 :func:`split_roll`
-----------------------
输入跨页卷（一帧左右并排两页），按左半页像素宽 ``left_width`` 切开：

* 左翻（``left``）先左后右；右翻（``right``）先右后左，决定两页在成品
  双倍页数卷中的页序；
* 成品每页是 8 位灰度单条带经典 TIFF，压缩方式可选未压缩（1）或
  PackBits（32773），每页 IFD 在全部条带落盘后统一写出。

实现上每个源页走两遍流式解码（两遍都从条带起点重新 seek）：第一遍只
产出左半页并写出，第二遍只产出右半页并写出，因此不需要在磁盘上缓存
中间页，内存占用为常数级。

并页 :func:`join_roll`
----------------------
输入偶数页卷，按翻阅方向把相邻两页左右拼回跨页：左翻先左后右，右翻
先右后左。两页必须等高；拼帧按行交错读取两个源条带，逐行拼接后写出，
任何时刻内存里只有数行像素。

跨页卷拆开再同向并回，各帧宽高与像素与原卷完全一致。
"""

from __future__ import annotations

from typing import BinaryIO

from .codec import TIFFDecodeError, iter_page_rows
from .tiff import PageInfo, scan_tiff
from .tiffwrite import TiffWriter, TiffWriteError

# 翻阅方向：左翻先左后右 / 右翻先右后左
DIRECTIONS = frozenset({"left", "right"})
# 成品压缩：未压缩 / PackBits
COMPRESSIONS = {1, 32773}


class SpreadError(Exception):
    """拆页 / 并页条件不满足，消息可直接展示给用户。"""


def scan_roll(fp: BinaryIO, file_size: int) -> list[PageInfo]:
    """扫描输入卷，复用经典 TIFF 严格结构校验。"""
    return scan_tiff(fp, file_size)


def _write_half(
    src: BinaryIO,
    page: PageInfo,
    writer: TiffWriter,
    *,
    half_width: int,
    start: int,
    compression: int,
) -> None:
    """重新解码源页条带一遍，只写出 [start, start+half_width) 的半页。"""
    page_no = page.index + 1
    rows = iter_page_rows(
        src,
        page.strip_offset,
        page.strip_byte_count,
        page.width,
        page.length,
        page.compression,
        page_no,
    )
    writer.begin_page(
        width=half_width,
        length=page.length,
        compression=compression,
        photometric=page.photometric,
    )
    for row in rows:
        writer.write_row(row[start : start + half_width])
    writer.end_page()


def split_roll(
    pages: list[PageInfo],
    src_fp: BinaryIO,
    out_fp: BinaryIO,
    *,
    left_width: int,
    direction: str,
    compression: int,
) -> int:
    """把跨页卷拆成双倍页数的单页卷，返回成品字节数。

    先校验全部输入条件（不满足直接抛错，不动成品），再开始写出。
    """
    if direction not in DIRECTIONS:
        raise SpreadError(f"翻阅方向 {direction!r} 非法，只接受 left 或 right")
    if compression not in COMPRESSIONS:
        raise SpreadError(f"成品压缩方式 {compression} 非法，只接受 1 或 32773")
    if not isinstance(left_width, int) or left_width <= 0:
        raise SpreadError("左页宽必须为正整数")
    for page in pages:
        if left_width >= page.width:
            raise SpreadError(
                f"左页宽 {left_width} 必须小于第 {page.index + 1} 帧的页宽 "
                f"{page.width}（左页宽非正或达到页宽均无法拆页）"
            )

    writer = TiffWriter(out_fp)
    try:
        for page in pages:
            right_width = page.width - left_width
            if direction == "left":  # 先左后右
                _write_half(
                    src_fp, page, writer,
                    half_width=left_width, start=0, compression=compression,
                )
                _write_half(
                    src_fp, page, writer,
                    half_width=right_width, start=left_width, compression=compression,
                )
            else:  # right：先右后左
                _write_half(
                    src_fp, page, writer,
                    half_width=right_width, start=left_width, compression=compression,
                )
                _write_half(
                    src_fp, page, writer,
                    half_width=left_width, start=0, compression=compression,
                )
        return writer.finish()
    except (TIFFDecodeError, TiffWriteError):
        raise
    except ValueError as exc:  # 切片/编码阶段的意外输入问题
        raise SpreadError(f"拆页失败：{exc}") from exc


def join_roll(
    pages: list[PageInfo],
    src_fp: BinaryIO,
    out_fp: BinaryIO,
    *,
    direction: str,
    compression: int,
) -> int:
    """把偶数页卷按翻阅方向相邻两页拼回跨页卷，返回成品字节数。"""
    if direction not in DIRECTIONS:
        raise SpreadError(f"翻阅方向 {direction!r} 非法，只接受 left 或 right")
    if compression not in COMPRESSIONS:
        raise SpreadError(f"成品压缩方式 {compression} 非法，只接受 1 或 32773")
    if len(pages) % 2:
        raise SpreadError(
            f"并页输入卷有 {len(pages)} 页（奇数）：并页必须传偶数页卷"
        )

    pair_count = len(pages) // 2
    # 先做完全部配对校验，再开始写成品，保证出错时不出任何成品文件
    for pair in range(pair_count):
        first = pages[2 * pair]
        second = pages[2 * pair + 1]
        if first.length != second.length:
            raise SpreadError(
                f"第 {pair + 1} 对（输入卷第 {first.index + 1}、"
                f"{second.index + 1} 页）不等高：{first.length} ≠ {second.length}"
            )

    writer = TiffWriter(out_fp)
    try:
        for pair in range(pair_count):
            first = pages[2 * pair]
            second = pages[2 * pair + 1]
            if direction == "left":  # 先左后右：第一页放左，第二页放右
                left_page, right_page = first, second
            else:  # right：先右后左
                left_page, right_page = second, first

            left_rows = iter_page_rows(
                src_fp,
                left_page.strip_offset,
                left_page.strip_byte_count,
                left_page.width,
                left_page.length,
                left_page.compression,
                left_page.index + 1,
            )
            right_rows = iter_page_rows(
                src_fp,
                right_page.strip_offset,
                right_page.strip_byte_count,
                right_page.width,
                right_page.length,
                right_page.compression,
                right_page.index + 1,
            )
            spread_width = left_page.width + right_page.width
            writer.begin_page(
                width=spread_width,
                length=left_page.length,
                compression=compression,
                photometric=left_page.photometric,
            )
            for left_row, right_row in zip(left_rows, right_rows, strict=True):
                writer.write_row(left_row + right_row)
            writer.end_page()
        return writer.finish()
    except (TIFFDecodeError, TiffWriteError):
        raise
    except ValueError as exc:
        raise SpreadError(f"并页失败：{exc}") from exc
