# 档案 TIFF 处理网页：合卷 / 跨页拆单页 / 单页并回跨页

档案扫描有两类常见形态：正反面分两次扫描的**正反卷**，以及装订档案按对开跨页
扫描、一帧左右并排两页的**跨页卷**。本应用提供三个互相独立的网页接口，输入输出
均为**同规格经典 TIFF**（8 位灰度、每页一条带、未压缩或 PackBits、魔数 42 的
32 位偏移 Classic TIFF）：

| 接口 | 作用 |
| --- | --- |
| `POST /merge` | 正反卷合卷：按正面卷纸序，每张纸先正面、后背面 |
| `POST /split` | 跨页拆单页：按左半页像素宽把每帧切成两页，下载双倍页数卷 |
| `POST /join`  | 单页并回跨页：偶数页卷按翻阅方向把相邻两页左右拼回跨页 |

## 跨页拆单页（/split）

- 输入跨页卷，填写**左半页像素宽** `left_width`（必须为正且小于每帧页宽）；
- **翻阅方向**决定两个半页在成品卷中的先后：
  - 左翻 `left`：先左后右；右翻 `right`：先右后左；
- 成品压缩可选**未压缩（1）**或 **PackBits（32773）**；
- 成品页数为输入帧数的两倍，每页高度与源帧一致，统一输出小端经典 TIFF，
  可直接用于 `/merge` 或 `/join`。

## 单页并回跨页（/join）

- 输入必须是**偶数页**卷，按翻阅方向把相邻两页左右拼回一帧：
  - 左翻：第 1 页放左、第 2 页放右；右翻：第 1 页放右、第 2 页放左；
- 配对两页**必须等高**（宽度可以不同，成品帧宽为两页宽度之和）；
- 同样可选未压缩或 PackBits 输出。

**往返一致性**：跨页卷拆开后再以**相同方向**并回，各帧宽高与全部像素与原卷
逐字节一致（见下文校验工具与实测）。

## 输入约定与错误处理

- 输入为每页一条带的 8 位灰度经典 TIFF，条带未压缩或 PackBits，两卷字节序
  （II/MM）可以不同，成品统一小端；
- 以下情况页面会用中文说明原因，**不产生成品**，服务继续可用：
  - 拆页左页宽非正或达到/超过页宽；
  - 并页输入为奇页卷、配对两页不等高；
  - 坏魔数、文件截断、PackBits 段截断、目录（IFD）成环、条带越界；
  - 解压字节数异于宽×高，以及非 8 位灰度、多通道、非单条带、非法压缩等；
- **内层条带损坏会标注 1 基页码**（如“第 2 页 PackBits 段截断”）。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

首页包含合卷、拆页、并页三个表单。停止服务：

```bash
docker compose down
```

可调环境变量：`PORT`（默认 8000）、`MAX_UPLOAD_MIB`（默认 384）、`DEBUG`（默认 0）。

## 不用 Docker，直接运行

仅需 Python 3.11+ 标准库，无第三方依赖：

```bash
python -m app.server              # 默认 0.0.0.0:8000
PORT=8011 MAX_UPLOAD_MIB=384 python -m app.server
```

健康检查：`GET /healthz` 返回 `ok`。

## 目录结构

```
app/
  tiff.py       经典 TIFF 目录流式解析与严格结构校验（不读像素）
  codec.py      条带流式 PackBits 解码/编码、固定小缓冲 StripReader
  tiffwrite.py  经典 TIFF 流式写出器（逐行写、尾部统一 IFD）
  spread.py     跨页拆单页 / 单页并回跨页
  merger.py     纸号核对、合卷计划、条带原样流式拷贝与成品写出
  server.py     标准库 HTTP 服务 + 固定小缓冲 multipart 流式解析
tools/
  generate_sample.py  生成 128MiB 合卷/跨页样例、小样与各类坏档
  e2e_check.py        合卷 HTTP 端到端校验
  e2e_spread_check.py 拆页/并页 HTTP 端到端校验（含错误输入与页码标注）
  verify_merged.py    合卷成品逐页条带 SHA-256 流式比对
  verify_spread.py    拆页/往返成品逐行像素流式比对
  measure_rss.py      测量合卷/拆页/并页处理期峰值 RSS 增量
tests/
  test_tiff.py        解析/校验/合卷单元测试
  test_spread.py      编解码/拆页/并页/坏卷单元测试
```

## 内存设计与实测

所有大文件路径都是流式的，服务进程任何时刻都不持有整页像素：

1. multipart 上传在边界状态机里以 64 KiB 缓冲边解析边写入临时目录
   （Compose 中挂为 tmpfs），文件内容不进内存；
2. TIFF 解析只读取头部/IFD/标签标量，条带内容完全不读；
3. 合卷条带按 64 KiB 块在源文件与成品文件之间拷贝（不解压、不重编码）；
4. 拆页/并页按行流式解码（`StripReader` 缓冲约 64 KiB，多个读取器可共用
   同一文件句柄交错读取），逐行重编码写出，内存占用为常数级；
5. HTTP 响应同样按 64 KiB 块回传。

在 **128 MiB 总像素跨页样卷**（8192×16384 单帧，左半页即一帧 64 MiB
PackBits 大页）上实测：

| 操作 | 空闲 RSS 基线 | 处理期峰值 | 峰值增量（预算 32 MiB） |
| --- | --- | --- | --- |
| 拆页（未压缩输出，下载 128 MiB 双倍页卷） | ≈ 20.4 MiB | ≈ 20.7 MiB | **≈ 0.32 MiB** |
| 并页（未压缩输出，下载 128 MiB 跨页卷） | ≈ 20.5 MiB | ≈ 20.8 MiB | **≈ 0.27 MiB** |
| 拆页（PackBits 输出） | ≈ 20.5 MiB | ≈ 20.9 MiB | **≈ 0.39 MiB** |

复现：

```bash
# 128 MiB 跨页样卷与内层坏卷
python tools/generate_sample.py --mode spread-full --out /tmp/spread128
python tools/generate_sample.py --mode spread-tiny --out /tmp/spread_tiny
python tools/generate_sample.py --mode spread-bad  --out /tmp/spread_bad

# 内存（先拆后并，并页输入复用拆页成品）
python tools/measure_rss.py --op split --sample-dir /tmp/spread128 --left-width 4096
python tools/measure_rss.py --op join  --sample-dir /tmp/spread128

# 逐行像素校验
python tools/verify_spread.py --mode split     --orig /tmp/spread128/spread.tif \
    --product /tmp/spread128/split.tif --left-width 4096 --direction left
python tools/verify_spread.py --mode roundtrip --orig /tmp/spread128/spread.tif \
    --product /tmp/spread128/joined.tif
```

## 样例说明

- `--mode spread-full`：单帧 8192×16384、总像素 128 MiB 的 PackBits 跨页卷，
  左半页 4096×16384 即 64 MiB 像素的 PackBits 大页；右半页近随机、压缩后约
  64 MiB，用于同时 exercise 高压缩与近随机两种条带；
- `--mode spread-tiny`：64×8 单帧小样，便于快速手工验证；
- `--mode spread-bad`：PackBits 段截断（第 2 页）、解压字节数不符（第 3 页）、
  文件截断、奇页卷、配对不等高、正常偶数页卷等坏档/对照档；
- `--mode full / tiny / packbits / bad`：原有正反卷合卷样例与坏档。

## 测试

```bash
python -m unittest discover -s tests   # 全部单元测试（解析、坏卷、拆并页、合卷）

# 端到端（先启动服务）：
python tools/e2e_spread_check.py --base-url http://127.0.0.1:8000 \
    --spread /tmp/spread_tiny/spread.tif --left-width 24 --bad-dir /tmp/spread_bad
python tools/e2e_check.py --base-url http://127.0.0.1:8000 \
    --front /tmp/smoke/front.tif --back /tmp/smoke/back.tif \
    --manifest /tmp/smoke/manifest.json --bad-dir /tmp/smoke/bad
```
