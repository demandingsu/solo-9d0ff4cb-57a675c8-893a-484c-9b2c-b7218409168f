#!/usr/bin/env python3
"""生成测试样例 TIFF（自包含，不依赖应用包）。

合卷样例（默认）
  front.tif   正面卷，64 页，每页 1024x1024 8 位灰度，未压缩，小端(II)
  back.tif    背面卷，64 页，同尺寸，未压缩，大端(MM)，纸序为固定洗牌
  manifest.json  两卷逐页纸号与期望合卷顺序

两卷像素负载各 64 MiB，合计正好 128 MiB（IFD/头部开销另计，约 2 KiB）。
同纸号的正/背页像素内容不同（背面页带“背面”特征），便于验证没有配错纸。

跨页样例（--mode spread-full / spread-tiny / spread-bad）
  spread.tif  跨页卷，一帧左右并排两页；spread-full 为单帧 8192x16384、
              总像素 128 MiB 的 PackBits 卷，左半页即一帧 64 MiB PackBits 大页；
  spread-bad 产出内层坏卷（PackBits 段截断 / 解压字节数不符 / 文件截断），
              用于验证“页面报原因、内层损坏标页码、不出成品”。
"""

from __future__ import annotations

import argparse
import json
import os
import random

PAGE_W = 1024
PAGE_H = 1024
ROW_BYTES = PAGE_W  # 8 位、单采样、无填充


def page_pixels(seed: int, is_back: bool) -> bytes:
    """生成确定性的逐页像素：每行 256 值块重复 4 次，背面行首置反。"""
    rng = random.Random(seed)
    base = bytes(rng.randrange(256) for _ in range(256))
    row = base * 4
    if is_back:
        row = bytes((255 - b) if col < 32 else b for col, b in enumerate(row))
    return row * PAGE_H


def packbits_encode(data: bytes) -> bytes:
    """标准 PackBits 编码（compression=32773）。"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        run = 1
        while i + run < n and data[i + run] == data[i] and run < 128:
            run += 1
        if run >= 3:
            out.append((-(run - 1)) & 0xFF)
            out.append(data[i])
            i += run
            continue
        literal_start = i
        i += 1
        while i < n and i - literal_start < 128:
            if i + 2 < n and data[i] == data[i + 1] == data[i + 2]:
                break  # 后面出现可打包的重复串，字面值到此为止
            i += 1
        literal = data[literal_start:i]
        out.append(len(literal) - 1)
        out.extend(literal)
    return bytes(out)


def build_tiff(
    path: str,
    endian: str,
    page_bytes_list: list[bytes],
    compressions: list[int] | None = None,
) -> None:
    """按经典 TIFF 写出多页文件，每页一条带，IFD 放在文件尾部。"""
    little = endian == "<"
    order = "little" if little else "big"
    count = len(page_bytes_list)
    compressions = compressions or [1] * count
    assert len(compressions) == count

    with open(path, "wb") as fp:
        fp.write((b"II" if little else b"MM") + (42).to_bytes(2, order))
        fp.write((0).to_bytes(4, order))  # 首个 IFD 偏移占位
        strip_infos: list[tuple[int, int]] = []
        for pixels, compression in zip(page_bytes_list, compressions):
            payload = packbits_encode(pixels) if compression == 32773 else pixels
            offset = fp.tell()
            fp.write(payload)
            if len(payload) % 2:
                fp.write(b"\x00")
            strip_infos.append((offset, len(payload)))

        ifd_offsets: list[int] = []
        # IFD 连续排在所有条带之后，位置可提前算定
        ifd_region_start = fp.tell()
        for i in range(count):
            ifd_offsets.append(ifd_region_start + i * (2 + 8 * 12 + 4))

        def pack_entry(tag: int, ftype: int, value: int) -> bytes:
            entry = tag.to_bytes(2, order) + ftype.to_bytes(2, order) + (1).to_bytes(4, order)
            if ftype == 3:
                entry += value.to_bytes(2, order) + b"\x00\x00"
            else:
                entry += value.to_bytes(4, order)
            return entry

        for i, (pixels, compression) in enumerate(
            zip(page_bytes_list, compressions)
        ):
            offset, byte_count = strip_infos[i]
            entries = [
                (256, 4, PAGE_W),
                (257, 4, PAGE_H),
                (258, 3, 8),
                (259, 3, compression),
                (262, 3, 1),
                (273, 4, offset),
                (277, 3, 1),
                (278, 4 if byte_count > 0xFFFF else 3, byte_count),
            ]
            fp.write(len(entries).to_bytes(2, order))
            for tag, ftype, value in sorted(entries):
                fp.write(pack_entry(tag, ftype, value))
            next_ifd = ifd_offsets[i + 1] if i + 1 < count else 0
            fp.write(next_ifd.to_bytes(4, order))

        fp.seek(4)
        fp.write(ifd_offsets[0].to_bytes(4, order))


def fixed_shuffle(n: int) -> list[int]:
    rng = random.Random(20261209)
    order = list(range(n))
    rng.shuffle(order)
    return order  # order[i] = 第 i 个背面页对应的 0 基纸序号


def generate_main(out_dir: str, pages_per_roll: int, packbits: bool) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    front_pixels = [page_pixels(1000 + i, is_back=False) for i in range(pages_per_roll)]
    back_pixels = [page_pixels(2000 + i, is_back=True) for i in range(pages_per_roll)]
    # 正面卷纸序就是 1..N；背面卷按固定洗牌排列
    front_numbers = [i + 1 for i in range(pages_per_roll)]
    shuffle = fixed_shuffle(pages_per_roll)
    back_numbers = [idx + 1 for idx in shuffle]
    back_pixels = [back_pixels[idx] for idx in shuffle]

    front_path = os.path.join(out_dir, "front.tif")
    back_path = os.path.join(out_dir, "back.tif")
    if packbits:
        build_tiff(front_path, "<", front_pixels, [32773] * pages_per_roll)
        build_tiff(back_path, ">", back_pixels, [32773] * pages_per_roll)
    else:
        build_tiff(front_path, "<", front_pixels)
        build_tiff(back_path, ">", back_pixels)

    expected_order: list[dict[str, int]] = []
    for paper in front_numbers:
        expected_order.append({"paper": paper, "side": "front"})
        expected_order.append({"paper": paper, "side": "back"})
    manifest = {
        "front": {
            "file": "front.tif",
            "endian": "II",
            "compression": 32773 if packbits else 1,
            "pages": pages_per_roll,
            "paper_numbers": front_numbers,
        },
        "back": {
            "file": "back.tif",
            "endian": "MM",
            "compression": 32773 if packbits else 1,
            "pages": pages_per_roll,
            "paper_numbers": back_numbers,
        },
        "expected_merged_order": expected_order,
        "strip_payload_bytes": pages_per_roll * ROW_BYTES * PAGE_H * 2,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, ensure_ascii=False, indent=2)
    return manifest


# ---- 坏档生成：每类一个目录，供端到端测试断言“不出成品” ----

def generate_bad_cases(out_dir: str) -> None:
    pixels = [page_pixels(9000 + i, False) for i in range(3)]
    d = os.path.join(out_dir, "bad_ifd_cycle")
    os.makedirs(d, exist_ok=True)
    good = os.path.join(d, "front.tif")
    build_tiff(good, "<", pixels)
    cyclic = os.path.join(d, "back.tif")
    build_tiff(cyclic, ">", pixels)
    with open(cyclic, "r+b") as fp:  # 把“下一 IFD 偏移”改成第一个 IFD，制造环
        fp.seek(4)
        first_ifd = int.from_bytes(fp.read(4), "big")
        fp.seek(first_ifd + 2 + 12 * 8)
        fp.write(first_ifd.to_bytes(4, "big"))

    d = os.path.join(out_dir, "bad_strip_oob")
    os.makedirs(d, exist_ok=True)
    build_tiff(os.path.join(d, "front.tif"), "<", pixels)
    oob = os.path.join(d, "back.tif")
    build_tiff(oob, ">", pixels)
    with open(oob, "r+b") as fp:  # 条带偏移改成接近文件尾的越界值
        fp.seek(4)
        first_ifd = int.from_bytes(fp.read(4), "big")
        fp.seek(first_ifd + 2 + 5 * 12 + 8)  # 第 6 个标签(StripOffsets)的值区
        fp.write((0xFFFFFFF0).to_bytes(4, "big"))

    # 重号 / 缺面 / 数量不符不需要坏 TIFF，用正常小档 + 错误纸号触发
    d = os.path.join(out_dir, "tiny_good")
    os.makedirs(d, exist_ok=True)
    build_tiff(os.path.join(d, "front.tif"), "<", pixels)
    build_tiff(os.path.join(d, "back.tif"), ">", pixels)
    with open(os.path.join(d, "paper_numbers.json"), "w", encoding="utf-8") as fp:
        json.dump(
            {
                "good_front": [1, 2, 3],
                "good_back": [3, 1, 2],
                "dup_front": [1, 1, 3],
                "missing_back": [3, 1, 1],  # 含重号；另备纯缺面
                "missing_only_back": [3, 1, 4],
                "count_mismatch_front": [1, 2],
            },
            fp,
            ensure_ascii=False,
            indent=2,
        )


# ---- 跨页样卷：大卷（128 MiB 像素，含 64 MiB PackBits 大页）与内层坏卷 ----


def build_tiff_generic(
    path: str,
    endian: str,
    pages: list[tuple[int, int]],
    row_iterables,
    compressions: list[int],
    raw_strips: list[bytes | None] | None = None,
) -> None:
    """通用经典 TIFF 构造器：逐页给 (宽, 高) 与逐行可迭代对象，边编边写。

    raw_strips[i] 给定时直接写该原始条带字节（用于制造内层坏卷），
    不再从行迭代器编码；对应行迭代器传 None。
    """
    little = endian == "<"
    order = "little" if little else "big"
    count = len(pages)
    assert len(compressions) == count
    raw_strips = raw_strips or [None] * count
    assert len(raw_strips) == count

    with open(path, "wb") as fp:
        fp.write((b"II" if little else b"MM") + (42).to_bytes(2, order))
        fp.write((0).to_bytes(4, order))  # 首个 IFD 偏移占位
        strip_infos: list[tuple[int, int]] = []
        for (width, height), rows, compression, raw in zip(
            pages, row_iterables, compressions, raw_strips
        ):
            offset = fp.tell()
            if raw is not None:
                fp.write(raw)
                payload_len = len(raw)
            else:
                payload_len = 0
                for row in rows:
                    payload = packbits_encode(row) if compression == 32773 else row
                    fp.write(payload)
                    payload_len += len(payload)
            if payload_len % 2:
                fp.write(b"\x00")
            strip_infos.append((offset, payload_len))

        ifd_region_start = fp.tell()
        ifd_offsets = [
            ifd_region_start + i * (2 + 8 * 12 + 4) for i in range(count)
        ]

        def pack_entry(tag: int, ftype: int, value: int) -> bytes:
            entry = tag.to_bytes(2, order) + ftype.to_bytes(2, order) + (1).to_bytes(4, order)
            if ftype == 3:
                entry += value.to_bytes(2, order) + b"\x00\x00"
            else:
                entry += value.to_bytes(4, order)
            return entry

        for i, ((width, height), compression) in enumerate(zip(pages, compressions)):
            offset, byte_count = strip_infos[i]
            entries = [
                (256, 4 if width > 0xFFFF else 3, width),
                (257, 4 if height > 0xFFFF else 3, height),
                (258, 3, 8),
                (259, 3, compression),
                (262, 3, 1),
                (273, 4, offset),
                (277, 3, 1),
                (278, 4 if byte_count > 0xFFFF else 3, byte_count),
            ]
            fp.write(len(entries).to_bytes(2, order))
            for tag, ftype, value in sorted(entries):
                fp.write(pack_entry(tag, ftype, value))
            next_ifd = ifd_offsets[i + 1] if i + 1 < count else 0
            fp.write(next_ifd.to_bytes(4, order))

        fp.seek(4)
        fp.write(ifd_offsets[0].to_bytes(4, order))


def _spread_rows(width: int, height: int, left_width: int, seed: int):
    """逐行生成跨页像素：左半页高重复（PackBits 压得很小），右半页近随机。

    左半页每 4096 字节才换一次重复值，PackBits 后约为原大小的 0.4%；
    右半页用确定性 LCG 逐字节生成，内存占用只有一行。
    """
    assert left_width <= width
    state = seed & 0xFFFFFFFF

    def lcg_next(value: int) -> int:
        return (1103515245 * value + 12345) & 0x7FFFFFFF

    for _ in range(height):
        row = bytearray(width)
        # 左半页：长重复串，按 4096 一组换值
        for start in range(0, left_width, 4096):
            state = lcg_next(state)
            value = (state >> 16) & 0xFF
            end = min(start + 4096, left_width)
            for col in range(start, end):
                row[col] = value
        # 右半页：近随机像素
        for col in range(left_width, width):
            state = lcg_next(state)
            row[col] = state & 0xFF
        yield bytes(row)


def _single_page_rows(width: int, height: int, seed: int):
    """单页卷逐行像素（小块重复，兼顾真实感与 PackBits 可压性）。"""
    state = seed & 0xFFFFFFFF
    block = 64
    for _ in range(height):
        row = bytearray(width)
        for start in range(0, width, block):
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            value = (state >> 16) & 0xFF
            for col in range(start, min(start + block, width)):
                row[col] = value
        yield bytes(row)


# 128 MiB 总像素跨页：单帧 8192x16384，左半 4096 列即 64 MiB PackBits 大页
SPREAD_FULL_W = 8192
SPREAD_FULL_H = 16384
SPREAD_FULL_LEFT = 4096
# 快速小样：单帧 64 列 x 8 行，左半 24 列
SPREAD_TINY_W = 64
SPREAD_TINY_H = 8
SPREAD_TINY_LEFT = 24


def generate_spread(out_dir: str, width: int, height: int, left_width: int,
                    compression: int, seed: int) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "spread.tif")
    build_tiff_generic(
        path,
        "<",
        [(width, height)],
        [_spread_rows(width, height, left_width, seed)],
        [compression],
    )
    manifest = {
        "file": "spread.tif",
        "endian": "II",
        "compression": compression,
        "frames": 1,
        "width": width,
        "height": height,
        "left_width": left_width,
        "right_width": width - left_width,
        "total_pixels": width * height,
        "left_page_pixels": left_width * height,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, ensure_ascii=False, indent=2)
    return manifest


def generate_spread_bad(out_dir: str) -> None:
    """生成内层损坏跨页/单页卷，每个目录一种坏法。"""
    os.makedirs(out_dir, exist_ok=True)
    tiny_pages = [(SPREAD_TINY_W, SPREAD_TINY_H)] * 3
    tiny_comp = [32773] * 3
    tiny_rows = [
        _spread_rows(SPREAD_TINY_W, SPREAD_TINY_H, SPREAD_TINY_LEFT, 7000 + i)
        for i in range(3)
    ]

    # 1) 第 2 页 PackBits 段截断：合法编码后砍掉末尾 4 字节
    good_encoded = [packbits_encode(b"".join(rows)) for rows in tiny_rows]
    cut_strips = [good_encoded[0], good_encoded[1][:-4], good_encoded[2]]
    d = os.path.join(out_dir, "bad_packbits_cut")
    os.makedirs(d, exist_ok=True)
    build_tiff_generic(
        os.path.join(d, "spread.tif"), "<", tiny_pages,
        [None, None, None], tiny_comp, raw_strips=cut_strips,
    )

    # 2) 第 3 页解压字节数异于宽×高：塞进一段解码后偏长 3 字节的 PackBits 流
    extra = good_encoded[2] + b"\xfe\x55"  # 重复头 254 => 再复制 3 个 0x55
    long_strips = [good_encoded[0], good_encoded[1], extra]
    d = os.path.join(out_dir, "bad_packbits_length")
    os.makedirs(d, exist_ok=True)
    build_tiff_generic(
        os.path.join(d, "spread.tif"), "<", tiny_pages,
        [None, None, None], tiny_comp, raw_strips=long_strips,
    )

    # 3) 文件截断：只保留 8 字节 TIFF 头，首个 IFD 偏移指向不存在的区域
    d = os.path.join(out_dir, "bad_file_truncated")
    os.makedirs(d, exist_ok=True)
    trunc_path = os.path.join(d, "spread.tif")
    build_tiff_generic(trunc_path, "<", tiny_pages, tiny_rows, tiny_comp)
    with open(trunc_path, "rb") as fp:
        header = fp.read(8)
    with open(trunc_path, "wb") as fp:
        fp.write(header)  # 头部完好、目录与条带全部丢失

    # 4) 单页卷并页用：正常偶数页卷（2 页），供坏档对照与并页正向用例
    d = os.path.join(out_dir, "good_even_pages")
    os.makedirs(d, exist_ok=True)
    single_pages = [(32, 8), (32, 8)]
    build_tiff_generic(
        os.path.join(d, "roll.tif"), ">", single_pages,
        [_single_page_rows(32, 8, 8100), _single_page_rows(32, 8, 8200)],
        [1, 32773],
    )
    # 奇页卷：并页必须拒绝
    d = os.path.join(out_dir, "good_odd_pages")
    os.makedirs(d, exist_ok=True)
    odd_pages = [(32, 8)] * 3
    build_tiff_generic(
        os.path.join(d, "roll.tif"), "<", odd_pages,
        [_single_page_rows(32, 8, 8300 + i) for i in range(3)],
        [1, 1, 32773],
    )
    # 配对不等高卷：2 页，高度不同
    d = os.path.join(out_dir, "bad_uneven_height")
    os.makedirs(d, exist_ok=True)
    build_tiff_generic(
        os.path.join(d, "roll.tif"), "<", [(32, 8), (32, 6)],
        [_single_page_rows(32, 8, 8400), _single_page_rows(32, 6, 8500)],
        [1, 1],
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="生成合卷样例 TIFF")
    ap.add_argument("--out", default="samples", help="输出目录")
    ap.add_argument(
        "--mode",
        choices=(
            "full", "tiny", "bad", "packbits",
            "spread-full", "spread-tiny", "spread-bad",
        ),
        default="full",
        help=(
            "full=128MiB 异序合卷样例；tiny=3 页合卷小样；packbits=3 页 PackBits 小样；"
            "bad=合卷坏档集合；spread-full=128MiB 总像素跨页 PackBits 大卷；"
            "spread-tiny=跨页小样；spread-bad=跨页/并页内层坏卷集合"
        ),
    )
    args = ap.parse_args()
    if args.mode == "full":
        manifest = generate_main(args.out, 64, packbits=False)
        print(
            f"已生成 128 MiB 异序样例于 {args.out}/：",
            f"条带负载 {manifest['strip_payload_bytes']} 字节",
        )
    elif args.mode == "tiny":
        manifest = generate_main(args.out, 3, packbits=False)
        print(f"已生成 3 页小样于 {args.out}/")
    elif args.mode == "packbits":
        manifest = generate_main(args.out, 3, packbits=True)
        print(f"已生成 PackBits 小样于 {args.out}/")
    elif args.mode == "spread-full":
        manifest = generate_spread(
            args.out, SPREAD_FULL_W, SPREAD_FULL_H, SPREAD_FULL_LEFT, 32773, 4242
        )
        print(
            f"已生成 128 MiB 总像素跨页样卷于 {args.out}/spread.tif：",
            f"{manifest['width']}x{manifest['height']}，左半页 "
            f"{manifest['left_page_pixels']} 像素（64 MiB PackBits 大页）",
        )
    elif args.mode == "spread-tiny":
        manifest = generate_spread(
            args.out, SPREAD_TINY_W, SPREAD_TINY_H, SPREAD_TINY_LEFT, 32773, 4243
        )
        print(f"已生成跨页小样于 {args.out}/spread.tif：{manifest}")
    elif args.mode == "spread-bad":
        generate_spread_bad(args.out)
        print(f"已生成跨页/并页坏档集合于 {args.out}/")
    else:
        generate_bad_cases(args.out)
        print(f"已生成坏档集合于 {args.out}/")


if __name__ == "__main__":
    main()
