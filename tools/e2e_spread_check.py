#!/usr/bin/env python3
"""跨页拆页 / 并页的 HTTP 端到端校验（标准库，无第三方依赖）。

覆盖：
1. /split 正常下载双倍页数卷，/join 同向并回，成品像素与原卷逐行一致；
2. 左翻 / 右翻两种方向、未压缩 / PackBits 两种成品压缩；
3. 全部错误输入返回 4xx 错误页且不出 TIFF，内层损坏错误带页码；
4. 坏请求之后 /healthz 仍然可用（服务继续可用）。

用法：
  python tools/e2e_spread_check.py --base-url http://127.0.0.1:8000 \
      --spread /tmp/spread_work/tiny/spread.tif --left-width 24 \
      --bad-dir /tmp/spread_work/bad
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.codec import iter_page_rows  # noqa: E402
from app.tiff import scan_tiff  # noqa: E402


def _multipart(fields: dict[str, str], files: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----spread-e2e-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for name, path in files.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{os.path.basename(path)}"\r\n'.encode()
        )
        chunks.append(b"Content-Type: image/tiff\r\n\r\n")
        with open(path, "rb") as fp:
            while True:
                chunk = fp.read(64 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


def post(base_url: str, path: str, fields: dict[str, str], files: dict[str, str]):
    body, boundary = _multipart(fields, files)
    req = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def expect_failure(label: str, status: int, payload: bytes, *needles: str) -> None:
    assert status >= 400, f"{label}：应失败却返回 {status}"
    text = payload.decode("utf-8", errors="replace")
    for needle in needles:
        assert needle in text, f"{label}：错误页缺少“{needle}”，实际：{text[:200]}"
    print(f"  ✓ {label}：HTTP {status}，提示含 {needles}")


def _decode(path: str):
    with open(path, "rb") as fp:
        pages = scan_tiff(fp, os.path.getsize(path))
        flats = [
            b"".join(
                iter_page_rows(
                    fp, p.strip_offset, p.strip_byte_count, p.width, p.length,
                    p.compression, p.index + 1,
                )
            )
            for p in pages
        ]
    return pages, flats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--spread", required=True, help="正常跨页卷")
    ap.add_argument("--left-width", type=int, required=True)
    ap.add_argument("--bad-dir", help="generate_sample.py --mode spread-bad 的输出目录")
    args = ap.parse_args()

    work = tempfile.mkdtemp(prefix="spread_e2e_")
    src_pages, src_flats = _decode(args.spread)
    src_frame = src_pages[0]

    for direction in ("left", "right"):
        for compression in (1, 32773):
            tag = f"{direction}/comp={compression}"
            split_path = os.path.join(work, f"split_{direction}_{compression}.tif")
            join_path = os.path.join(work, f"join_{direction}_{compression}.tif")

            print(f"1) 拆页 {tag}")
            status, payload, headers = post(
                args.base_url, "/split",
                {
                    "left_width": args.left_width,
                    "direction": direction,
                    "compression": compression,
                },
                {"tiff_file": args.spread},
            )
            assert status == 200, f"拆页失败 {status}: {payload[:200]!r}"
            assert headers.get("Content-Type", "").startswith("image/tiff")
            with open(split_path, "wb") as fp:
                fp.write(payload)

            split_pages, split_flats = _decode(split_path)
            assert len(split_pages) == 2 * len(src_pages)
            assert all(p.compression == compression and p.endian == "<" for p in split_pages)
            w, h, lw = src_frame.width, src_frame.length, args.left_width
            assert [p.width for p in split_pages] == (
                [lw, w - lw] if direction == "left" else [w - lw, lw]
            )
            assert all(p.length == h for p in split_pages)
            orig_rows = [
                src_flats[0][r * w : (r + 1) * w] for r in range(h)
            ]
            for r in range(h):
                left_half = orig_rows[r][:lw]
                right_half = orig_rows[r][lw:]
                if direction == "left":
                    assert split_flats[0][r * lw : (r + 1) * lw] == left_half
                    assert split_flats[1][r * (w - lw) : (r + 1) * (w - lw)] == right_half
                else:
                    assert split_flats[0][r * (w - lw) : (r + 1) * (w - lw)] == right_half
                    assert split_flats[1][r * lw : (r + 1) * lw] == left_half
            print(f"  ✓ 拆页 {tag}：{len(split_pages)} 页，半页像素与方向顺序正确")

            print(f"2) 并页 {tag}")
            status, payload, headers = post(
                args.base_url, "/join",
                {"direction": direction, "compression": compression},
                {"tiff_file": split_path},
            )
            assert status == 200, f"并页失败 {status}: {payload[:200]!r}"
            with open(join_path, "wb") as fp:
                fp.write(payload)
            join_pages, join_flats = _decode(join_path)
            assert len(join_pages) == len(src_pages)
            assert (join_pages[0].width, join_pages[0].length) == (w, h)
            assert join_flats[0] == src_flats[0], f"{tag} 往返像素不一致"
            print(f"  ✓ 并页 {tag}：帧宽高与全部像素还原原卷")

    print("3) 错误输入必须被拒绝且不出 TIFF")
    bad_cases = [
        ("/split", {"left_width": 0, "direction": "left", "compression": 1},
         "正整数"),
        ("/split", {"left_width": src_frame.width, "direction": "left", "compression": 1},
         "页宽"),
        ("/join", {"direction": "left", "compression": 1},
         "奇数"),
    ]
    for path, fields, needle in bad_cases:
        if path == "/join" and "奇数" in needle:
            target = os.path.join(args.bad_dir, "good_odd_pages", "roll.tif")
        else:
            target = args.spread
        status, payload, _ = post(
            args.base_url, path, fields, {"tiff_file": target}
        )
        expect_failure(f"{path} {needle}", status, payload, needle)

    # 非 TIFF / 坏魔数
    junk = os.path.join(work, "junk.tif")
    with open(junk, "wb") as fp:
        fp.write(b"this is not a tiff" * 12)
    status, payload, _ = post(
        args.base_url, "/split",
        {"left_width": 4, "direction": "left", "compression": 1},
        {"tiff_file": junk},
    )
    expect_failure("坏魔数", status, payload, "经典 TIFF")

    if args.bad_dir:
        print("4) 内层 / 结构性坏卷必须被拒绝（内层损坏标页码）")
        cut = os.path.join(args.bad_dir, "bad_packbits_cut", "spread.tif")
        status, payload, _ = post(
            args.base_url, "/split",
            {"left_width": args.left_width, "direction": "left", "compression": 1},
            {"tiff_file": cut},
        )
        expect_failure("PackBits 段截断", status, payload, "第 2 页", "截断")

        long = os.path.join(args.bad_dir, "bad_packbits_length", "spread.tif")
        status, payload, _ = post(
            args.base_url, "/split",
            {"left_width": args.left_width, "direction": "left", "compression": 1},
            {"tiff_file": long},
        )
        expect_failure("解压字节数不符", status, payload, "第 3 页", "宽×高")

        truncated = os.path.join(args.bad_dir, "bad_file_truncated", "spread.tif")
        status, payload, _ = post(
            args.base_url, "/split",
            {"left_width": args.left_width, "direction": "left", "compression": 1},
            {"tiff_file": truncated},
        )
        expect_failure("文件截断", status, payload, "文件")

        uneven = os.path.join(args.bad_dir, "bad_uneven_height", "roll.tif")
        status, payload, _ = post(
            args.base_url, "/join",
            {"direction": "left", "compression": 1},
            {"tiff_file": uneven},
        )
        expect_failure("配对不等高", status, payload, "等高")

    print("5) 坏请求之后服务继续可用")
    with urllib.request.urlopen(args.base_url.rstrip("/") + "/healthz", timeout=5) as resp:
        assert resp.status == 200 and resp.read() == b"ok"
    print("  ✓ /healthz 仍返回 ok")

    print("\n全部跨页端到端校验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
