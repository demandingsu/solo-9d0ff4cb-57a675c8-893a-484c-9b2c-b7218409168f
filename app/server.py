"""档案 TIFF 处理网页服务（仅 Python 标准库）：合卷 / 跨页拆单页 / 单页并回跨页。

内存策略
--------
* multipart 上传在边界状态机里边解析边写入临时目录，磁盘文件不进内存；
  文本字段有 2 MiB 上限，总上传量有上限（默认 384 MiB）。
* TIFF 目录解析只读小标量；合卷时条带按 64 KiB 分块在两个源文件与
  成品文件之间流式拷贝。
* 拆页 / 并页需要重编码，条带按行流式解码（固定约 64 KiB 小缓冲），
  每行写一行，任何阶段都不载入整页像素。
"""

from __future__ import annotations

import html
import os
import re
import shutil
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import BinaryIO

from .codec import TIFFDecodeError
from .merger import MergeError, build_plan, parse_paper_numbers, write_merged
from .spread import SpreadError, join_roll, split_roll
from .tiff import TIFFError, scan_tiff
from .tiffwrite import TiffWriteError

_SOCKET_READ = 64 * 1024
_TEXT_FIELD_CAP = 2 * 1024 * 1024
# 各接口允许的表单字段
_MERGE_FIELDS = frozenset(
    {"front_file", "back_file", "front_numbers", "back_numbers"}
)
_SPLIT_FIELDS = frozenset({"tiff_file", "left_width", "direction", "compression"})
_JOIN_FIELDS = frozenset({"tiff_file", "direction", "compression"})
_MERGE_FILE_FIELDS = frozenset({"front_file", "back_file"})
_SPREAD_FILE_FIELDS = frozenset({"tiff_file"})
# 上传文件部件落盘时使用的固定文件名（与接口解耦）
_FILE_SINK_NAMES = {
    "front_file": "front.tif",
    "back_file": "back.tif",
    "tiff_file": "input.tif",
}

_FORM_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>档案 TIFF 处理：合卷 / 跨页拆单页 / 单页并回跨页</title>
<style>
  body { font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
         max-width: 920px; margin: 2rem auto; line-height: 1.6; padding: 0 1rem; }
  fieldset { margin: 1rem 0; padding: 1rem 1.2rem; }
  legend { font-size: 1.15rem; font-weight: 700; }
  label { display: block; margin: 0.6rem 0 0.2rem; font-weight: 600; }
  textarea { width: 100%; height: 6rem; font-family: monospace; }
  input[type=file], input[type=number], select { width: 100%; max-width: 28rem; }
  .inline label { display: inline-block; font-weight: 400; margin-right: 1.4rem; }
  button { font-size: 1.05rem; padding: 0.5rem 1.6rem; margin-top: 1rem; }
  .note { color: #555; font-size: 0.92rem; }
  .err { border: 1px solid #b00; background: #fdecea; padding: 0.8rem 1rem;
         white-space: pre-wrap; }
  code { background: #f2f2f2; padding: 0 0.3rem; }
  nav a { margin-right: 1.2rem; }
</style>
</head>
<body>
<h1>档案 TIFF 处理</h1>
<nav><a href="#merge">合卷</a><a href="#split">跨页拆单页</a><a href="#join">单页并回跨页</a></nav>
<p>所有接口的输入输出均为<strong>同规格经典 TIFF</strong>（8 位灰度、每页一条带、
未压缩或 PackBits，魔数 42 的 32 位偏移 Classic TIFF）。校验不通过时页面说明原因，
<strong>不会产生成品</strong>；内层条带损坏会标注页码。</p>

<fieldset id="merge">
  <legend>正反卷合卷（/merge）</legend>
  <p>正面卷与背面卷分别上传并逐页填写纸号，按<strong>正面卷的纸序</strong>合卷，
  每张纸先正面、后背面。合卷只搬运条带原始字节，不重编码。</p>
  <form method="post" action="/merge" enctype="multipart/form-data">
    <label for="front_file">正面卷 TIFF</label>
    <input id="front_file" name="front_file" type="file" accept=".tif,.tiff" required>
    <label for="front_numbers">正面卷逐页纸号（每行一个或空白分隔）</label>
    <textarea id="front_numbers" name="front_numbers" required placeholder="3&#10;1&#10;2"></textarea>
    <label for="back_file">背面卷 TIFF（字节序可与正面卷不同）</label>
    <input id="back_file" name="back_file" type="file" accept=".tif,.tiff" required>
    <label for="back_numbers">背面卷逐页纸号</label>
    <textarea id="back_numbers" name="back_numbers" required placeholder="3&#10;2&#10;1"></textarea>
    <button type="submit">合卷并下载成品 TIFF</button>
  </form>
</fieldset>

<fieldset id="split">
  <legend>跨页拆单页（/split）</legend>
  <p>装订档案按对开跨页扫描，一帧左右并排两页。按<strong>左半页像素宽</strong>
  切开，下载页数翻倍的单页卷，成品可直接用于 /merge 或并页。</p>
  <form method="post" action="/split" enctype="multipart/form-data">
    <label for="split_file">跨页卷 TIFF（每页一帧跨页）</label>
    <input id="split_file" name="tiff_file" type="file" accept=".tif,.tiff" required>
    <label for="left_width">左半页像素宽（必须为正且小于每帧页宽）</label>
    <input id="left_width" name="left_width" type="number" min="1" required>
    <label>翻阅方向（决定两页在成品卷中的先后）</label>
    <div class="inline">
      <label><input type="radio" name="direction" value="left" checked> 左翻：先左后右</label>
      <label><input type="radio" name="direction" value="right"> 右翻：先右后左</label>
    </div>
    <label for="split_compression">成品压缩方式</label>
    <select id="split_compression" name="compression">
      <option value="1" selected>未压缩（compression=1）</option>
      <option value="32773">PackBits（compression=32773）</option>
    </select>
    <br><button type="submit">拆页并下载双倍页数卷</button>
  </form>
</fieldset>

<fieldset id="join">
  <legend>单页并回跨页（/join）</legend>
  <p>上传<strong>偶数页</strong>单页卷，按翻阅方向把相邻两页左右拼回跨页。
  左翻先左后右（第 1 页放左、第 2 页放右），右翻先右后左；配对两页必须等高。</p>
  <form method="post" action="/join" enctype="multipart/form-data">
    <label for="join_file">单页卷 TIFF（页数必须为偶数）</label>
    <input id="join_file" name="join_file" type="file" accept=".tif,.tiff" required>
    <label>翻阅方向（须与拆页时同向才能还原原卷）</label>
    <div class="inline">
      <label><input type="radio" name="direction" value="left" checked> 左翻：先左后右</label>
      <label><input type="radio" name="direction" value="right"> 右翻：先右后左</label>
    </div>
    <label for="join_compression">成品压缩方式</label>
    <select id="join_compression" name="compression">
      <option value="1" selected>未压缩（compression=1）</option>
      <option value="32773">PackBits（compression=32773）</option>
    </select>
    <br><button type="submit">并页并下载跨页卷</button>
  </form>
</fieldset>

<p class="note">典型错误（页面报原因且不出成品）：左页宽非正或达到页宽、并页为奇页、
配对页不等高、坏魔数、文件及 PackBits 段截断、目录成环、条带越界、
解压字节数异于宽×高；内层条带损坏会明确标注页码。</p>
</body>
</html>
"""


class UploadError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


class _BoundaryReader:
    """固定小缓冲的 multipart 边界读取器。

    缓冲中始终只保留至多一次 socket 读取量 + 边界长度减 1 字节，
    文件内容通过 sink 直接落盘，不会在内存中堆积。
    """

    def __init__(self, rfile: BinaryIO, boundary: bytes, max_bytes: int, body_length: int | None):
        self._rfile = rfile
        self._buf = bytearray()
        self._eof = False
        self._total = 0
        self.boundary = boundary
        self.max_bytes = max_bytes
        # HTTP/1.1 keep-alive 下 socket 不会在 body 结束时 EOF，
        # 必须以 Content-Length 作为请求体的硬边界。
        self.body_length = body_length

    def _fill(self) -> None:
        if self._eof:
            return
        if self.body_length is not None and self._total >= self.body_length:
            self._eof = True
            return
        if self.body_length is not None:
            size = min(_SOCKET_READ, self.body_length - self._total)
        else:
            size = _SOCKET_READ
        chunk = self._rfile.read(size)
        if not chunk:
            self._eof = True
            return
        self._total += len(chunk)
        if self._total > self.max_bytes:
            raise UploadError(
                f"上传体积超过 {self.max_bytes // (1024 * 1024)} MiB 上限",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
        self._buf.extend(chunk)

    def read_exact(self, size: int, what: str = "multipart 分隔符") -> bytes:
        while len(self._buf) < size and not self._eof:
            self._fill()
        if len(self._buf) < size:
            raise UploadError(f"请求在读取{what}时结束，multipart 报文被截断")
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def read_until(
        self,
        delim: bytes,
        *,
        sink: BinaryIO | None = None,
        cap: int | None = None,
    ) -> bytearray | None:
        """读取直到 delim（delim 本身一并消费）。

        sink 给定时内容写入 sink（无大小上限，受全局上传量限制）；
        否则内容收进返回值并受 cap 限制。
        """
        collected = None if sink is not None else bytearray()
        while True:
            idx = self._buf.find(delim)
            if idx >= 0:
                self._emit(self._buf[:idx], sink, collected, cap)
                del self._buf[: idx + len(delim)]
                return collected
            # 边界可能跨读取块，保留末尾 len(delim)-1 字节
            keep = min(len(self._buf), len(delim) - 1)
            take = len(self._buf) - keep
            if take == 0:
                if self._eof:
                    raise UploadError("未找到 multipart 边界，请求被截断或不是 multipart 报文")
                self._fill()
                continue
            self._emit(self._buf[:take], sink, collected, cap)
            del self._buf[:take]
            if self._eof and not self._buf:
                raise UploadError("未找到 multipart 边界，请求被截断")

    @staticmethod
    def _emit(
        data: bytearray,
        sink: BinaryIO | None,
        collected: bytearray | None,
        cap: int | None,
    ) -> None:
        if not data:
            return
        if sink is not None:
            sink.write(bytes(data))
        else:
            assert collected is not None
            if cap is not None and len(collected) + len(data) > cap:
                raise UploadError("文本字段超过 2 MiB 上限")
            collected.extend(data)


_PARAM_RE = re.compile(r'([\w-]+)\s*=\s*(?:"([^"]*)"|([^\s;]+))')


def _parse_header_params(header_value: str) -> dict[str, str]:
    """解析 Content-Type / Content-Disposition 参数，兼容引号与裸 token。"""
    params: dict[str, str] = {}
    for match in _PARAM_RE.finditer(header_value):
        params[match.group(1)] = match.group(2) if match.group(2) is not None else match.group(3)
    return params


def _parse_part_headers(reader: _BoundaryReader) -> dict[str, str]:
    headers: dict[str, str] = {}
    while True:
        line = reader.read_until(b"\r\n", cap=8192)
        if not line:
            return headers
        try:
            text = bytes(line).decode("ascii")
        except UnicodeDecodeError:
            raise UploadError("multipart 部件头不是 ASCII 文本")
        if ":" not in text:
            raise UploadError(f"格式错误的部件头：{text!r}")
        name, value = text.split(":", 1)
        headers[name.strip().lower()] = value.strip()


def _parse_multipart(
    rfile: BinaryIO,
    content_type: str,
    content_length: int | None,
    max_bytes: int,
    dest_dir: str,
    allowed_fields: frozenset[str],
    file_fields: frozenset[str],
) -> dict[str, dict[str, object]]:
    if not content_type.startswith("multipart/form-data"):
        raise UploadError("请求必须是 multipart/form-data 表单")
    if content_length is not None:
        try:
            content_length = int(content_length)
        except ValueError:
            raise UploadError("Content-Length 不是整数")
        if content_length > max_bytes:
            raise UploadError(
                f"上传体积 {content_length} 字节超过 {max_bytes // (1024 * 1024)} MiB 上限",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
    params = _parse_header_params(content_type)
    boundary_raw = params.get("boundary")
    if not boundary_raw or len(boundary_raw) > 70:
        raise UploadError("缺少或非法的 multipart boundary")

    boundary = boundary_raw.encode("ascii")
    reader = _BoundaryReader(rfile, boundary, max_bytes, content_length)
    first_mark = b"--" + boundary
    # 跳过 preamble，直到第一个边界
    reader.read_until(first_mark)
    suffix = reader.read_exact(2)
    if suffix == b"--":  # 空表单
        raise UploadError("表单为空：请选择两个 TIFF 并填写纸号")
    if suffix != b"\r\n":
        raise UploadError("multipart 首边界后缺少 CRLF")

    parts: dict[str, dict[str, object]] = {}
    body_delim = b"\r\n" + first_mark
    while True:
        headers = _parse_part_headers(reader)
        cd = headers.get("content-disposition", "")
        if not cd.startswith("form-data"):
            raise UploadError("部件缺少 Content-Disposition: form-data")
        cd_params = _parse_header_params(cd)
        name = cd_params.get("name")
        if not name:
            raise UploadError("表单部件缺少 name")
        if name not in allowed_fields:
            raise UploadError(f"未知表单字段：{name}")
        if name in parts:
            raise UploadError(f"表单字段 {name} 重复出现")
        filename = cd_params.get("filename")

        if name in file_fields:
            if filename is None:
                raise UploadError(f"字段 {name} 必须是文件部件")
            path = os.path.join(dest_dir, _FILE_SINK_NAMES[name])
            with open(path, "wb") as sink:
                reader.read_until(body_delim, sink=sink)
            if os.path.getsize(path) == 0:
                raise UploadError(f"字段 {name} 的上传文件为空")
            parts[name] = {"path": path, "filename": filename}
        else:
            if filename is not None:
                raise UploadError(f"字段 {name} 必须是文本部件")
            raw = reader.read_until(body_delim, cap=_TEXT_FIELD_CAP)
            parts[name] = {"text": bytes(raw).decode("utf-8", errors="strict")}

        tail = reader.read_exact(2)
        if tail == b"--":  # 闭合边界，消费紧随其后的 CRLF，报文结束
            try:
                reader.read_until(b"\r\n")  # 宽容处理缺失结尾 CRLF 的客户端
            except UploadError:
                pass
            break
        if tail != b"\r\n":
            raise UploadError("multipart 边界后缀非法（应为 CRLF 或 --）")
    return parts


class MergeHandler(BaseHTTPRequestHandler):
    server_version = "TiffMerge/1.0"

    def log_message(self, fmt: str, *args: object) -> None:  # 简洁日志
        self.server.debug and print(f"[{self.log_date_time_string()}] {fmt % args}")

    def _send_html(self, status: int, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_error_page(self, status: int, reason: str) -> None:
        text = html.escape(reason)
        body = (
            "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
            "<title>处理失败</title>"
            "<body style=\"max-width:760px;margin:2rem auto;font-family:sans-serif\">"
            f"<h2>未生成成品</h2><div class=\"err\">{text}</div>"
            "<p><a href=\"/\">返回重新上传</a></p></body>"
        )
        self._send_html(status, body)

    def _stream_file(self, out_path: str, download_name: str, total: int) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/tiff")
        self.send_header("Content-Length", str(total))
        self.send_header(
            "Content-Disposition", f'attachment; filename="{download_name}"'
        )
        self.end_headers()
        try:
            with open(out_path, "rb") as result_fp:
                while True:
                    chunk = result_fp.read(_SOCKET_READ)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802 (stdlib 命名)
        if self.path in ("/", "/index.html"):
            self._send_html(HTTPStatus.OK, _FORM_HTML)
        elif self.path == "/healthz":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self._send_error_page(HTTPStatus.NOT_FOUND, "页面不存在")

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in ("/merge", "/split", "/join"):
            self._send_error_page(HTTPStatus.NOT_FOUND, "接口不存在")
            return
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            self._send_error_page(
                HTTPStatus.LENGTH_REQUIRED,
                "服务只接受带 Content-Length 的表单上传，请直接使用网页表单提交",
            )
            return

        if self.path == "/merge":
            allowed, file_fields = _MERGE_FIELDS, _MERGE_FILE_FIELDS
        elif self.path == "/split":
            allowed, file_fields = _SPLIT_FIELDS, _SPREAD_FILE_FIELDS
        else:
            allowed, file_fields = _JOIN_FIELDS, _SPREAD_FILE_FIELDS

        max_bytes = self.server.max_upload_bytes
        work_dir = tempfile.mkdtemp(prefix="tiffmerge_")
        try:
            parts = _parse_multipart(
                self.rfile,
                self.headers.get("Content-Type", ""),
                self.headers.get("Content-Length"),
                max_bytes,
                work_dir,
                allowed,
                file_fields,
            )
            missing = allowed - parts.keys()
            if missing:
                raise UploadError("缺少表单字段：" + ", ".join(sorted(missing)))

            if self.path == "/merge":
                self._handle_merge(work_dir, parts)
            elif self.path == "/split":
                self._handle_split(work_dir, parts)
            else:
                self._handle_join(work_dir, parts)
        except (
            UploadError,
            TIFFError,
            MergeError,
            SpreadError,
            TIFFDecodeError,
            TiffWriteError,
        ) as exc:
            status = getattr(exc, "status", HTTPStatus.BAD_REQUEST)
            self._safe_error_page(status, str(exc))
        except (UnicodeDecodeError, ValueError) as exc:
            self._safe_error_page(HTTPStatus.BAD_REQUEST, f"输入无法解析：{exc}")
        except OSError as exc:
            self._safe_error_page(
                HTTPStatus.INTERNAL_SERVER_ERROR, f"服务器读写失败：{exc}"
            )
            self.close_connection = True
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _handle_merge(self, work_dir: str, parts: dict) -> None:
        front_numbers = parse_paper_numbers(parts["front_numbers"]["text"])
        back_numbers = parse_paper_numbers(parts["back_numbers"]["text"])

        with open(parts["front_file"]["path"], "rb") as front_fp, open(
            parts["back_file"]["path"], "rb"
        ) as back_fp:
            front_pages = scan_tiff(front_fp, os.fstat(front_fp.fileno()).st_size)
            back_pages = scan_tiff(back_fp, os.fstat(back_fp.fileno()).st_size)
            plan = build_plan(front_pages, front_numbers, back_pages, back_numbers)
            out_path = os.path.join(work_dir, "merged.tif")
            with open(out_path, "wb") as out_fp:
                total = write_merged(plan, front_fp, back_fp, out_fp)
        self._stream_file(out_path, "merged.tif", total)

    @staticmethod
    def _parse_direction(raw: str) -> str:
        direction = raw.strip()
        if direction not in ("left", "right"):
            raise UploadError("翻阅方向必须是 left（左翻先左后右）或 right（右翻先右后左）")
        return direction

    @staticmethod
    def _parse_compression(raw: str) -> int:
        value = raw.strip()
        if value not in ("1", "32773"):
            raise UploadError("成品压缩方式必须是 1（未压缩）或 32773（PackBits）")
        return int(value)

    def _handle_split(self, work_dir: str, parts: dict) -> None:
        direction = self._parse_direction(parts["direction"]["text"])
        compression = self._parse_compression(parts["compression"]["text"])
        width_raw = parts["left_width"]["text"].strip()
        if not width_raw.isascii() or not width_raw.isdigit():
            raise UploadError("左半页像素宽必须是正整数")
        left_width = int(width_raw)

        in_path = parts["tiff_file"]["path"]
        out_path = os.path.join(work_dir, "split.tif")
        with open(in_path, "rb") as in_fp, open(out_path, "wb") as out_fp:
            pages = scan_tiff(in_fp, os.fstat(in_fp.fileno()).st_size)
            total = split_roll(
                pages, in_fp, out_fp,
                left_width=left_width,
                direction=direction,
                compression=compression,
            )
        self._stream_file(out_path, "split.tif", total)

    def _handle_join(self, work_dir: str, parts: dict) -> None:
        direction = self._parse_direction(parts["direction"]["text"])
        compression = self._parse_compression(parts["compression"]["text"])

        in_path = parts["tiff_file"]["path"]
        out_path = os.path.join(work_dir, "joined.tif")
        with open(in_path, "rb") as in_fp, open(out_path, "wb") as out_fp:
            pages = scan_tiff(in_fp, os.fstat(in_fp.fileno()).st_size)
            total = join_roll(
                pages, in_fp, out_fp,
                direction=direction,
                compression=compression,
            )
        self._stream_file(out_path, "joined.tif", total)

    def _safe_error_page(self, status: int, reason: str) -> None:
        """发送错误页；客户端已断开时安静关闭连接，不让异常逃出请求线程。"""
        try:
            self._send_error_page(status, reason)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True


def create_server(host: str, port: int, max_upload_mib: int, debug: bool = False) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), MergeHandler)
    server.daemon_threads = True
    server.max_upload_bytes = max_upload_mib * 1024 * 1024
    server.debug = debug
    return server


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    max_upload_mib = int(os.environ.get("MAX_UPLOAD_MIB", "384"))
    debug = os.environ.get("DEBUG", "") == "1"
    httpd = create_server(host, port, max_upload_mib, debug)
    print(
        f"TIFF 处理服务（/merge 合卷、/split 拆页、/join 并页）"
        f"监听 http://{host}:{port}（上传上限 {max_upload_mib} MiB）"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
