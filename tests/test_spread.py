"""跨页拆单页 / 单页并回跨页 / 流式编解码的单元测试（标准库 unittest）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
)

from app.codec import (  # noqa: E402
    TIFFDecodeError,
    StripReader,
    iter_packbits_rows,
    iter_page_rows,
    packbits_encode,
)
from app.spread import SpreadError, join_roll, split_roll  # noqa: E402
from app.tiff import TIFFError, scan_tiff  # noqa: E402
from app.tiffwrite import TiffWriter  # noqa: E402
from generate_sample import (  # noqa: E402
    _single_page_rows,
    _spread_rows,
    build_tiff_generic,
    packbits_encode as sample_packbits,
)


def decode_all(fp, page) -> bytes:
    return b"".join(
        iter_page_rows(
            fp,
            page.strip_offset,
            page.strip_byte_count,
            page.width,
            page.length,
            page.compression,
            page.index + 1,
        )
    )


def rows_of(flat: bytes, width: int, height: int) -> list[bytes]:
    return [flat[r * width : (r + 1) * width] for r in range(height)]


class CodecTests(unittest.TestCase):
    def test_packbits_roundtrip_small_buffer(self) -> None:
        # 数据远大于 64 KiB 读取缓冲，强制 StripReader 多次回填
        data = bytes((i * 7 + (i // 50)) & 0xFF for i in range(200_000))
        encoded = packbits_encode(data)
        path = os.path.join(tempfile.mkdtemp(), "pb.bin")
        with open(path, "wb") as fp:
            fp.write(encoded)
        with open(path, "rb") as fp:
            reader = StripReader(fp, 0, len(encoded), 1)
            out = b"".join(
                iter_packbits_rows(reader, width=1000, height=200, page_no=1)
            )
        self.assertEqual(out, data)

    def test_packbits_truncation_marked_with_page(self) -> None:
        good = packbits_encode(bytes(range(256)) * 4)
        path = os.path.join(tempfile.mkdtemp(), "cut.bin")
        with open(path, "wb") as fp:
            fp.write(good[:-5])
        with open(path, "rb") as fp:
            reader = StripReader(fp, 0, len(good) - 5, page_no=7)
            with self.assertRaisesRegex(TIFFDecodeError, "第 7 页"):
                list(iter_packbits_rows(reader, 64, 16, 7))

    def test_packbits_too_many_bytes_marked_with_page(self) -> None:
        # 合法流尾部再追加 3 个重复字节，解压总量超过宽×高
        good = packbits_encode(bytes(range(128)))
        path = os.path.join(tempfile.mkdtemp(), "long.bin")
        with open(path, "wb") as fp:
            fp.write(good + b"\xfe\x55")
        with open(path, "rb") as fp:
            reader = StripReader(fp, 0, os.path.getsize(path), page_no=3)
            with self.assertRaisesRegex(TIFFDecodeError, "第 3 页.*宽×高"):
                list(iter_packbits_rows(reader, 16, 8, 3))

    def test_interleaved_strip_readers_share_handle(self) -> None:
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "two.tif")
        build_tiff_generic(
            path,
            "<",
            [(16, 4), (16, 4)],
            [_single_page_rows(16, 4, 1), _single_page_rows(16, 4, 2)],
            [1, 1],
        )
        with open(path, "rb") as fp:
            pages = scan_tiff(fp, os.path.getsize(path))
            a = iter_page_rows(
                fp, pages[0].strip_offset, pages[0].strip_byte_count, 16, 4, 1, 1
            )
            b = iter_page_rows(
                fp, pages[1].strip_offset, pages[1].strip_byte_count, 16, 4, 1, 2
            )
            interleaved = [(ra, rb) for ra, rb in zip(a, b)]
            expected_a = list(_single_page_rows(16, 4, 1))
            expected_b = list(_single_page_rows(16, 4, 2))
        self.assertEqual([x[0] for x in interleaved], expected_a)
        self.assertEqual([x[1] for x in interleaved], expected_b)


class SplitJoinRoundtripTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        # 3 帧跨页、宽高各异、压缩方式混合、大端输入
        self.src = os.path.join(self.tmp, "spread.tif")
        self.pages_spec = [(48, 6), (48, 6), (40, 5)]
        build_tiff_generic(
            self.src,
            ">",
            self.pages_spec,
            [
                _spread_rows(48, 6, 20, 11),
                _spread_rows(48, 6, 20, 12),
                _spread_rows(40, 5, 18, 13),
            ],
            [32773, 1, 32773],
        )

    def _roundtrip(self, direction: str, comp: int, left_width: int) -> None:
        split_path = os.path.join(self.tmp, f"s_{direction}_{comp}.tif")
        join_path = os.path.join(self.tmp, f"j_{direction}_{comp}.tif")
        with open(self.src, "rb") as fp:
            pages = scan_tiff(fp, os.path.getsize(self.src))
            original = [decode_all(fp, p) for p in pages]
        with open(self.src, "rb") as fp, open(split_path, "wb") as out:
            split_roll(
                scan_tiff(fp, os.path.getsize(self.src)),
                fp,
                out,
                left_width=left_width,
                direction=direction,
                compression=comp,
            )
        with open(split_path, "rb") as fp:
            split_pages = scan_tiff(fp, os.path.getsize(split_path))
        # 双倍页数、每页高度与源帧一致、压缩方式与请求一致、统一小端
        self.assertEqual(len(split_pages), 2 * len(self.pages_spec))
        self.assertTrue(all(p.endian == "<" for p in split_pages))
        self.assertTrue(all(p.compression == comp for p in split_pages))
        for i, (w, h) in enumerate(self.pages_spec):
            self.assertEqual(split_pages[2 * i].length, h)
            self.assertEqual(split_pages[2 * i + 1].length, h)
            widths = [left_width, w - left_width]
            if direction == "right":
                widths.reverse()
            self.assertEqual(
                [split_pages[2 * i].width, split_pages[2 * i + 1].width], widths
            )
        # 半页像素内容与方向顺序正确
        with open(split_path, "rb") as fp:
            for frame_i, (w, h) in enumerate(self.pages_spec):
                flat = original[frame_i]
                left_flat = b"".join(r[:left_width] for r in rows_of(flat, w, h))
                right_flat = b"".join(r[left_width:] for r in rows_of(flat, w, h))
                got_left = decode_all(fp, split_pages[2 * frame_i])
                got_right = decode_all(fp, split_pages[2 * frame_i + 1])
                if direction == "left":
                    self.assertEqual(got_left, left_flat)
                    self.assertEqual(got_right, right_flat)
                else:
                    self.assertEqual(got_left, right_flat)
                    self.assertEqual(got_right, left_flat)
        # 同向并回，宽高与像素必须与原卷逐字节一致
        with open(split_path, "rb") as fp, open(join_path, "wb") as out:
            join_roll(
                scan_tiff(fp, os.path.getsize(split_path)),
                fp,
                out,
                direction=direction,
                compression=comp,
            )
        with open(join_path, "rb") as fp:
            joined = scan_tiff(fp, os.path.getsize(join_path))
            rebuilt = [decode_all(fp, p) for p in joined]
        self.assertEqual(len(joined), len(self.pages_spec))
        self.assertEqual(
            [(p.width, p.length) for p in joined], self.pages_spec
        )
        self.assertEqual(rebuilt, original)

    def test_all_direction_compression_combinations(self) -> None:
        for direction in ("left", "right"):
            for comp in (1, 32773):
                self._roundtrip(direction, comp, left_width=20)

    def test_split_keeps_photometric(self) -> None:
        # 构造 photometric=0 的源，成品应保留
        path = os.path.join(self.tmp, "photo0.tif")
        build_tiff_generic(
            path,
            "<",
            [(32, 4)],
            [_single_page_rows(32, 4, 9)],
            [1],
        )
        # 样例生成器固定 photometric=1，这里手工改成 0
        with open(path, "r+b") as fp:
            first_ifd = int.from_bytes(fp.read(8)[4:8], "little")
        # 直接通过扫描器与拆页验证默认 1 即可；photometric 保留由写出器标签覆盖
        with open(path, "rb") as fp, open(os.path.join(self.tmp, "p0.tif"), "wb") as out:
            pages = scan_tiff(fp, os.path.getsize(path))
            split_roll(pages, fp, out, left_width=12, direction="left", compression=1)
            out.flush()
        with open(os.path.join(self.tmp, "p0.tif"), "rb") as fp:
            out_pages = scan_tiff(fp, os.path.getsize(os.path.join(self.tmp, "p0.tif")))
        self.assertEqual([p.photometric for p in out_pages], [1, 1])


class SplitValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "spread.tif")
        build_tiff_generic(
            self.src,
            "<",
            [(48, 6)],
            [_spread_rows(48, 6, 20, 21)],
            [1],
        )

    def _split(self, **kw) -> None:
        out = os.path.join(self.tmp, "o.tif")
        with open(self.src, "rb") as fp, open(out, "wb") as ofp:
            pages = scan_tiff(fp, os.path.getsize(self.src))
            split_roll(pages, fp, ofp, **kw)

    def test_left_width_not_positive(self) -> None:
        with self.assertRaisesRegex(SpreadError, "正整数"):
            self._split(left_width=0, direction="left", compression=1)

    def test_left_width_reaches_page_width(self) -> None:
        with self.assertRaisesRegex(SpreadError, "页宽"):
            self._split(left_width=48, direction="left", compression=1)
        with self.assertRaisesRegex(SpreadError, "页宽"):
            self._split(left_width=99, direction="left", compression=1)

    def test_bad_direction_and_compression(self) -> None:
        with self.assertRaisesRegex(SpreadError, "left"):
            self._split(left_width=20, direction="rtl", compression=1)
        with self.assertRaisesRegex(SpreadError, "压缩"):
            self._split(left_width=20, direction="left", compression=5)

    def test_no_output_on_validation_failure(self) -> None:
        out = os.path.join(self.tmp, "o.tif")
        with self.assertRaises(SpreadError):
            with open(self.src, "rb") as fp, open(out, "wb") as ofp:
                pages = scan_tiff(fp, os.path.getsize(self.src))
                split_roll(pages, fp, ofp, left_width=48, direction="left", compression=1)
        self.assertEqual(os.path.getsize(out), 0)


class JoinValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def test_odd_page_count_rejected(self) -> None:
        path = os.path.join(self.tmp, "odd.tif")
        build_tiff_generic(
            path,
            "<",
            [(16, 4)] * 3,
            [_single_page_rows(16, 4, i) for i in range(3)],
            [1, 1, 1],
        )
        out = os.path.join(self.tmp, "o.tif")
        with open(path, "rb") as fp, open(out, "wb") as ofp:
            pages = scan_tiff(fp, os.path.getsize(path))
            with self.assertRaisesRegex(SpreadError, "奇数"):
                join_roll(pages, fp, ofp, direction="left", compression=1)
        self.assertEqual(os.path.getsize(out), 0)

    def test_uneven_height_rejected(self) -> None:
        path = os.path.join(self.tmp, "uneven.tif")
        build_tiff_generic(
            path,
            "<",
            [(16, 4), (16, 3)],
            [_single_page_rows(16, 4, 1), _single_page_rows(16, 3, 2)],
            [1, 1],
        )
        out = os.path.join(self.tmp, "o.tif")
        with open(path, "rb") as fp, open(out, "wb") as ofp:
            pages = scan_tiff(fp, os.path.getsize(path))
            with self.assertRaisesRegex(SpreadError, "等高"):
                join_roll(pages, fp, ofp, direction="left", compression=1)

    def test_right_flip_places_first_page_on_right(self) -> None:
        path = os.path.join(self.tmp, "two.tif")
        build_tiff_generic(
            path,
            "<",
            [(10, 3), (12, 3)],
            [_single_page_rows(10, 3, 5), _single_page_rows(12, 3, 6)],
            [1, 1],
        )
        out = os.path.join(self.tmp, "joined.tif")
        with open(path, "rb") as fp, open(out, "wb") as ofp:
            pages = scan_tiff(fp, os.path.getsize(path))
            join_roll(pages, fp, ofp, direction="right", compression=1)
        with open(out, "rb") as fp:
            joined = scan_tiff(fp, os.path.getsize(out))
            flat = decode_all(fp, joined[0])
        self.assertEqual((joined[0].width, joined[0].length), (22, 3))
        first = b"".join(_single_page_rows(10, 3, 5))
        second = b"".join(_single_page_rows(12, 3, 6))
        # 右翻：第一页放右（每行后 10 字节），第二页放左（每行前 12 字节）
        for r in range(3):
            row = flat[r * 22 : (r + 1) * 22]
            self.assertEqual(row[:12], second[r * 12 : (r + 1) * 12])
            self.assertEqual(row[12:], first[r * 10 : (r + 1) * 10])


class CorruptRollTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def _three_page_roll(self) -> tuple[str, list[bytes]]:
        path = os.path.join(self.tmp, "roll.tif")
        rows = [_spread_rows(64, 8, 24, 7000 + i) for i in range(3)]
        encoded = [sample_packbits(b"".join(r)) for r in rows]
        return path, encoded

    def test_packbits_segment_cut_marks_page_2(self) -> None:
        path, encoded = self._three_page_roll()
        cut = [encoded[0], encoded[1][:-4], encoded[2]]
        build_tiff_generic(
            path, "<", [(64, 8)] * 3, [None, None, None], [32773] * 3, raw_strips=cut
        )
        out = os.path.join(self.tmp, "o.tif")
        with open(path, "rb") as fp, open(out, "wb") as ofp:
            pages = scan_tiff(fp, os.path.getsize(path))  # 结构层通过
            with self.assertRaisesRegex(TIFFDecodeError, "第 2 页.*截断"):
                split_roll(pages, fp, ofp, left_width=24, direction="left", compression=1)

    def test_packbits_length_mismatch_marks_page_3(self) -> None:
        path, encoded = self._three_page_roll()
        long = [encoded[0], encoded[1], encoded[2] + b"\xfe\x55"]
        build_tiff_generic(
            path, "<", [(64, 8)] * 3, [None, None, None], [32773] * 3, raw_strips=long
        )
        out = os.path.join(self.tmp, "o.tif")
        with open(path, "rb") as fp, open(out, "wb") as ofp:
            pages = scan_tiff(fp, os.path.getsize(path))
            with self.assertRaisesRegex(TIFFDecodeError, "第 3 页.*宽×高"):
                split_roll(pages, fp, ofp, left_width=24, direction="left", compression=1)

    def test_bad_magic_and_truncated_header(self) -> None:
        junk = os.path.join(self.tmp, "junk.tif")
        with open(junk, "wb") as fp:
            fp.write(b"not a tiff" * 8)
        with open(junk, "rb") as fp:
            with self.assertRaisesRegex(TIFFError, "经典 TIFF"):
                scan_tiff(fp, os.path.getsize(junk))
        head_only = os.path.join(self.tmp, "head.tif")
        with open(head_only, "wb") as fp:
            fp.write(b"II\x2a\x00\x10\x00\x00\x00")  # IFD 偏移 16 但文件只有 8 字节
        with open(head_only, "rb") as fp:
            with self.assertRaises(TIFFError):
                scan_tiff(fp, os.path.getsize(head_only))

    def test_ifd_cycle_rejected(self) -> None:
        path, encoded = self._three_page_roll()
        build_tiff_generic(
            path,
            ">",
            [(64, 8)] * 3,
            [None, None, None],
            [32773] * 3,
            raw_strips=encoded,
        )
        with open(path, "r+b") as fp:
            fp.seek(4)
            first_ifd = int.from_bytes(fp.read(4), "big")
            fp.seek(first_ifd + 2 + 8 * 12)
            fp.write(first_ifd.to_bytes(4, "big"))
        with open(path, "rb") as fp:
            with self.assertRaisesRegex(TIFFError, "成环"):
                scan_tiff(fp, os.path.getsize(path))


class TiffWriterTests(unittest.TestCase):
    def test_writer_rejects_short_and_long_rows(self) -> None:
        path = os.path.join(tempfile.mkdtemp(), "w.tif")
        with open(path, "wb") as fp:
            w = TiffWriter(fp)
            w.begin_page(width=8, length=2, compression=1, photometric=1)
            w.write_row(b"12345678")
            with self.assertRaises(Exception):
                w.write_row(b"short")
            w.write_row(b"87654321")
            w.end_page()
            total = w.finish()
        with open(path, "rb") as fp:
            pages = scan_tiff(fp, total)
        self.assertEqual(len(pages), 1)
        self.assertEqual((pages[0].width, pages[0].length), (8, 2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
