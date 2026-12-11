"""条带像素的流式编解码（未压缩 / PackBits），全程不载入整页像素。

设计要点
--------
* :class:`StripReader` 在源文件条带上维护一个固定小缓冲（约 64 KiB），
  PackBits 解码按字节推进、按行产出，任何时刻内存里只有一行多一点的数据。
* 解码做严格校验：PackBits 段提前结束报“段截断”，解压出的总字节数与
  宽×高不符报“解压字节数异于宽×高”；所有错误都带 1 基页码。
* PackBits 编码同样按行进行，调用方写一行编一行，输出侧也不缓存整页。
"""

from __future__ import annotations

from typing import BinaryIO, Iterator

# 条带读取缓冲块大小：远小于 32 MiB 的内存增量预算
_CHUNK = 64 * 1024


class StripReader:
    """条带字节的固定小缓冲读取器，条带结束后读到空 bytes。

    多个读取器可共用同一个文件句柄交错读取：每次取块前都按自身已消费
    字节数重新 seek，互不干扰（并页时左右两页正是这种场景）。
    """

    def __init__(self, fp: BinaryIO, offset: int, size: int, page_no: int):
        self._fp = fp
        self._offset = offset
        self._consumed = 0
        self._remaining = size
        self.page_no = page_no
        self._buf = bytearray()
        fp.seek(offset)

    def read(self, size: int) -> bytes:
        """最多读取 size 字节；条带耗尽时返回短数据或空 bytes。"""
        while len(self._buf) < size and self._remaining > 0:
            want = min(_CHUNK, self._remaining)
            self._fp.seek(self._offset + self._consumed)
            chunk = self._fp.read(want)
            if not chunk:
                raise TIFFDecodeError(
                    f"第 {self.page_no} 页条带在读取时提前结束，文件被截断"
                )
            self._consumed += len(chunk)
            self._remaining -= len(chunk)
            self._buf.extend(chunk)
        if len(self._buf) >= size:
            out = bytes(self._buf[:size])
            del self._buf[:size]
            return out
        out = bytes(self._buf)
        self._buf.clear()
        return out


class TIFFDecodeError(Exception):
    """条带内层损坏（截断 / 解压长度不符），消息可直接展示给用户。"""


def iter_raw_rows(
    reader: StripReader, width: int, height: int, page_no: int
) -> Iterator[bytes]:
    """逐行产出未压缩条带像素，短读即文件截断。"""
    for row_index in range(height):
        row = reader.read(width)
        if len(row) != width:
            raise TIFFDecodeError(
                f"第 {page_no} 页未压缩条带在第 {row_index + 1} 行提前结束，"
                "文件被截断"
            )
        yield row
    if reader.read(1):
        raise TIFFDecodeError(
            f"第 {page_no} 页未压缩条带比宽×高 {width}×{height} 更长，"
            "解压字节数异于宽×高"
        )


def iter_packbits_rows(
    reader: StripReader, width: int, height: int, page_no: int
) -> Iterator[bytes]:
    """流式解码 PackBits 条带并逐行产出像素。

    PackBits 的打包段允许跨越行边界，因此解码出的字节先进入行缓冲，
    凑满一行就产出；严格校验：段中途 EOF 报截断；解码总量超过或不足
    宽×高都报“解压字节数异于宽×高”。
    """
    expected_total = width * height
    produced = 0
    carry = bytearray()

    def _read_exact(count: int, what: str) -> bytes:
        data = reader.read(count)
        if len(data) != count:
            raise TIFFDecodeError(
                f"第 {page_no} 页 PackBits 段在读取{what}时提前结束，"
                "PackBits 段截断"
            )
        return data

    while produced < expected_total:
        header = reader.read(1)
        if not header:
            raise TIFFDecodeError(
                f"第 {page_no} 页 PackBits 段截断：已解压 {produced} 字节，"
                f"宽×高应为 {width}×{height}={expected_total} 字节"
            )
        n = header[0]
        if n <= 127:  # 字面值：后跟 n+1 个字节
            count = n + 1
            carry.extend(_read_exact(count, "字面值序列"))
        elif n >= 129:  # 重复：把下一个字节复制 257-n 次
            count = 257 - n
            value = _read_exact(1, "重复字节")
            carry.extend(bytes([value[0]]) * count)
        else:  # n == 128 是 PackBits 的空操作，不消耗数据也不产出像素
            continue
        produced += count
        if produced > expected_total:
            raise TIFFDecodeError(
                f"第 {page_no} 页解压字节数异于宽×高："
                f"已解压 {produced} 字节，超过 {width}×{height}={expected_total}"
            )
        while len(carry) >= width:
            yield bytes(carry[:width])
            del carry[:width]

    if carry:  # 总量已够但凑不满最后一行
        raise TIFFDecodeError(
            f"第 {page_no} 页解压尾部剩余 {len(carry)} 字节凑不满一行，"
            "解压字节数异于宽×高"
        )
    extra = reader.read(1)
    if extra:
        raise TIFFDecodeError(
            f"第 {page_no} 页 PackBits 流在宽×高 {width}×{height} 数据之后"
            "仍有多余字节，解压字节数异于宽×高"
        )


def iter_page_rows(
    fp: BinaryIO,
    offset: int,
    byte_count: int,
    width: int,
    height: int,
    compression: int,
    page_no: int,
) -> Iterator[bytes]:
    """在源文件条带上构造逐行像素迭代器（每次调用都会重新 seek 到条带起点）。"""
    reader = StripReader(fp, offset, byte_count, page_no)
    if compression == 1:
        return iter_raw_rows(reader, width, height, page_no)
    return iter_packbits_rows(reader, width, height, page_no)


def packbits_encode(data: bytes) -> bytes:
    """标准 PackBits 编码（compression=32773），按行调用即可。"""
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
