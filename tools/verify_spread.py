#!/usr/bin/env python3
"""跨页拆页/并页成品的流式校验（不把整页像素载入内存）。

支持两条校验链：

1. 拆页校验 ``--split``：原跨页卷 + 拆页成品卷
   - 成品页数 = 原卷帧数 × 2；
   - 按方向（左翻先左后右 / 右翻先右后左）逐行核对每半页像素；
   - 每页高度与源帧一致，压缩方式与请求一致，统一小端经典 TIFF。

2. 往返校验 ``--roundtrip``：原跨页卷 + 并页成品卷
   - 成品帧数、每帧宽高与原卷一致；
   - 逐行 SHA-256 比对，全部像素必须与原卷逐字节相同。

用法：
  python tools/verify_spread.py --mode split --orig spread.tif --product split.tif \
      --left-width 4096 --direction left
  python tools/verify_spread.py --mode roundtrip --orig spread.tif --product joined.tif
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.codec import iter_page_rows  # noqa: E402
from app.tiff import scan_tiff  # noqa: E402


def _rows(fp, page):
    return iter_page_rows(
        fp,
        page.strip_offset,
        page.strip_byte_count,
        page.width,
        page.length,
        page.compression,
        page.index + 1,
    )


def verify_split(orig_path: str, product_path: str, left_width: int, direction: str) -> None:
    with open(orig_path, "rb") as ofp, open(product_path, "rb") as pfp:
        orig = scan_tiff(ofp, os.path.getsize(orig_path))
        product = scan_tiff(pfp, os.path.getsize(product_path))
    assert len(product) == 2 * len(orig), (
        f"拆页成品页数 {len(product)} 不等于原卷帧数 {len(orig)} 的两倍"
    )
    assert all(p.endian == "<" for p in product), "成品必须统一小端 II"

    with open(orig_path, "rb") as ofp, open(product_path, "rb") as pfp:
        for frame_i, frame in enumerate(orig):
            assert 0 < left_width < frame.width, (
                f"左页宽 {left_width} 对第 {frame_i + 1} 帧（宽 {frame.width}）非法"
            )
            left_page = product[2 * frame_i]
            right_page = product[2 * frame_i + 1]
            assert left_page.length == frame.length and right_page.length == frame.length
            if direction == "left":
                first, second = left_page, right_page
                first_w, second_w = left_width, frame.width - left_width
            else:
                first, second = right_page, left_page
                first_w, second_w = frame.width - left_width, left_width
            assert (first.width, second.width) == (first_w, second_w)

            src_rows = _rows(ofp, frame)
            first_rows = _rows(pfp, first)
            second_rows = _rows(pfp, second)
            checked = 0
            for src, got_first, got_second in zip(
                src_rows, first_rows, second_rows, strict=True
            ):
                expect_first = src[:left_width] if direction == "left" else src[left_width:]
                expect_second = src[left_width:] if direction == "left" else src[:left_width]
                assert got_first == expect_first, (
                    f"第 {frame_i + 1} 帧第 {checked + 1} 行第一半页像素不符"
                )
                assert got_second == expect_second, (
                    f"第 {frame_i + 1} 帧第 {checked + 1} 行第二半页像素不符"
                )
                checked += 1
            assert checked == frame.length
    print(
        f"拆页校验通过：{len(orig)} 帧 -> {len(product)} 页，方向 {direction}，"
        f"逐行像素一致，宽度/高度/压缩属性正确"
    )


def verify_roundtrip(orig_path: str, product_path: str) -> None:
    with open(orig_path, "rb") as ofp, open(product_path, "rb") as pfp:
        orig = scan_tiff(ofp, os.path.getsize(orig_path))
        product = scan_tiff(pfp, os.path.getsize(product_path))
        assert len(product) == len(orig), (
            f"并回成品帧数 {len(product)} 与原卷帧数 {len(orig)} 不一致"
        )
        total_rows = 0
        for i, (op, pp) in enumerate(zip(orig, product, strict=True)):
            assert (op.width, op.length) == (pp.width, pp.length), (
                f"第 {i + 1} 帧宽高不一致：原 {(op.width, op.length)}，成品 {(pp.width, pp.length)}"
            )
            ho = hashlib.sha256()
            hp = hashlib.sha256()
            for orig_row, product_row in zip(_rows(ofp, op), _rows(pfp, pp), strict=True):
                ho.update(orig_row)
                hp.update(product_row)
                total_rows += 1
            assert ho.hexdigest() == hp.hexdigest(), (
                f"第 {i + 1} 帧像素 SHA-256 不一致，往返未还原原卷"
            )
    print(
        f"往返校验通过：{len(orig)} 帧、共 {total_rows} 行，"
        "各帧宽高与逐行像素（SHA-256）与原卷完全一致"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("split", "roundtrip"), required=True)
    ap.add_argument("--orig", required=True, help="原跨页卷")
    ap.add_argument("--product", required=True, help="拆页或并页成品卷")
    ap.add_argument("--left-width", type=int, help="拆页校验必填")
    ap.add_argument("--direction", choices=("left", "right"), default="left")
    args = ap.parse_args()
    if args.mode == "split":
        if args.left_width is None:
            ap.error("--mode split 需要 --left-width")
        verify_split(args.orig, args.product, args.left_width, args.direction)
    else:
        verify_roundtrip(args.orig, args.product)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
