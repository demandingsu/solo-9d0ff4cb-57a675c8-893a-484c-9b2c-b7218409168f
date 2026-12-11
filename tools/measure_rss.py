#!/usr/bin/env python3
"""测量服务处理大样例全流程时的峰值 RSS 增量（合卷 / 拆页 / 并页）。

流程：启动应用服务 → 采样空闲 RSS → 用 curl 发起真实 multipart 上传 →
处理期间高频读取 /proc/<pid>/status 的 VmRSS → 输出基线、峰值与增量。
客户端（curl）是独立进程，其内存不计入服务 RSS。

用法：
  python tools/measure_rss.py --op merge   --sample-dir /tmp/sample128
  python tools/measure_rss.py --op split   --sample-dir /tmp/spread128 --left-width 4096
  python tools/measure_rss.py --op join    --sample-dir /tmp/spread128
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_rss(pid: int) -> int:
    with open(f"/proc/{pid}/status", encoding="ascii") as fp:
        for line in fp:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])  # KiB
    raise RuntimeError("读不到 VmRSS")


def run_curl(curl_cmd: list[str], server_pid: int, baseline: int) -> tuple[int, str]:
    print("发起请求 …")
    curl = subprocess.Popen(curl_cmd, stdout=subprocess.PIPE, text=True)
    peak = baseline
    while curl.poll() is None:
        peak = max(peak, read_rss(server_pid))
        time.sleep(0.02)
    deadline = time.time() + 3  # 收尾阶段再补几秒采样
    while time.time() < deadline:
        peak = max(peak, read_rss(server_pid))
        time.sleep(0.05)
    out, _ = curl.communicate()
    if curl.returncode != 0:
        raise SystemExit(f"curl 失败，退出码 {curl.returncode}\n{out}")
    return peak, out.strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--op", choices=("merge", "split", "join"), default="merge")
    ap.add_argument("--sample-dir", default="/tmp/sample128")
    ap.add_argument("--port", type=int, default=8020)
    ap.add_argument("--left-width", type=int, default=None,
                    help="拆页左半页像素宽（缺省读 manifest 的 left_width）")
    ap.add_argument("--direction", default="left", choices=("left", "right"))
    ap.add_argument("--compression", type=int, default=1, choices=(1, 32773))
    args = ap.parse_args()

    env = dict(os.environ, PORT=str(args.port), HOST="127.0.0.1")
    server = subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(50):
            if server.poll() is not None:
                print(server.stdout.read())
                raise SystemExit("服务启动失败")
            try:
                import urllib.request

                urllib.request.urlopen(
                    f"http://127.0.0.1:{args.port}/healthz", timeout=1
                )
                break
            except OSError:
                time.sleep(0.1)

        time.sleep(1.0)
        baseline = max(read_rss(server.pid) for _ in range(5))
        print(f"空闲 RSS 基线：{baseline / 1024:.2f} MiB（5 次采样最大值）")

        if args.op == "merge":
            manifest = json.load(
                open(os.path.join(args.sample_dir, "manifest.json"), encoding="utf-8")
            )
            fn = " ".join(map(str, manifest["front"]["paper_numbers"]))
            bn = " ".join(map(str, manifest["back"]["paper_numbers"]))
            out_file = os.path.join(args.sample_dir, "merged.tif")
            curl_cmd = [
                "curl", "-sS", "--max-time", "300",
                "-F", f"front_file=@{os.path.join(args.sample_dir, 'front.tif')}",
                "-F", f"back_file=@{os.path.join(args.sample_dir, 'back.tif')}",
                "-F", f"front_numbers={fn}",
                "-F", f"back_numbers={bn}",
                "-o", out_file,
                "-w", "HTTP %{http_code}，下载 %{size_download} 字节，耗时 %{time_total}s",
                f"http://127.0.0.1:{args.port}/merge",
            ]
        else:
            manifest = json.load(
                open(os.path.join(args.sample_dir, "manifest.json"), encoding="utf-8")
            )
            in_file = os.path.join(args.sample_dir, "spread.tif")
            if args.op == "split":
                left_width = args.left_width or manifest["left_width"]
                out_file = os.path.join(args.sample_dir, "split.tif")
                curl_cmd = [
                    "curl", "-sS", "--max-time", "300",
                    "-F", f"tiff_file=@{in_file}",
                    "-F", f"left_width={left_width}",
                    "-F", f"direction={args.direction}",
                    "-F", f"compression={args.compression}",
                    "-o", out_file,
                    "-w", "HTTP %{http_code}，下载 %{size_download} 字节，耗时 %{time_total}s",
                    f"http://127.0.0.1:{args.port}/split",
                ]
            else:
                # 并页的输入是拆页成品
                in_file = os.path.join(args.sample_dir, "split.tif")
                if not os.path.exists(in_file):
                    raise SystemExit(f"并页输入 {in_file} 不存在，请先跑 --op split")
                out_file = os.path.join(args.sample_dir, "joined.tif")
                curl_cmd = [
                    "curl", "-sS", "--max-time", "300",
                    "-F", f"tiff_file=@{in_file}",
                    "-F", f"direction={args.direction}",
                    "-F", f"compression={args.compression}",
                    "-o", out_file,
                    "-w", "HTTP %{http_code}，下载 %{size_download} 字节，耗时 %{time_total}s",
                    f"http://127.0.0.1:{args.port}/join",
                ]

        peak, summary = run_curl(curl_cmd, server.pid, baseline)
        print(summary)
        size = os.path.getsize(out_file)
        delta = peak - baseline
        print(f"处理期峰值 RSS：{peak / 1024:.2f} MiB")
        print(f"峰值 - 空闲基线：{delta} KiB = {delta / 1024:.2f} MiB（预算 32 MiB）")
        print(f"成品大小：{size} 字节（{size / 1024 / 1024:.2f} MiB）")
        if delta > 32 * 1024:
            print("结论：超出 32 MiB 预算，不合格")
            return 1
        print("结论：内存增量在 32 MiB 预算内，合格")
        return 0
    finally:
        if server.poll() is None:
            server.send_signal(signal.SIGINT)
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
