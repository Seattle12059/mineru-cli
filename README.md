# mineru-cli

一个极简的 MinerU 云端 PDF 解析命令行工具：**PDF → 同名 Markdown + images 目录**。

- 纯 Python 标准库实现，**零第三方依赖**，macOS / Windows / Linux 通用
- 直接调用 MinerU Open API（`/api/v4`），不需要安装官方 `mineru-open-api` CLI
- 默认 `pipeline` 模型、英文文档、4 并发
- 批量模式只扫描指定目录的**第一层** PDF
- 实时进度条；已完成的 `.md` 自动跳过，可断点续跑
- 云端返回的 zip 只在内存/系统临时目录中短暂存在，**不会留在输出目录**

## 安装

```bash
# 推荐：uv（与 pp-ocr 一致）
uv tool install --editable .

# 或 pipx
pipx install .
```

从 GitHub 安装：

```bash
uv tool install git+https://github.com/Seattle12059/mineru-cli
# 或
pipx install git+https://github.com/Seattle12059/mineru-cli
```

Windows 上同样使用 `uv tool install` / `pipx install`，无需 WSL。

## 配置 Token

Token 在 [MinerU API 管理页](https://mineru.net/apiManage/token) 创建。把 key 存进一个文件：

```text
sk-xxxxxxxxxxxxxxxx
```

或直接使用现有的 env 文件（`MINERU_API_TOKEN=sk-xxx` 也能识别）：

```bash
mineru --setkey ./minerU-apikey.env
```

Token 保存位置：

| 平台 | 路径 |
|---|---|
| macOS / Linux | `~/.config/mineru/token`（权限 600） |
| Windows | `%APPDATA%\mineru\token` |

保存后会立即联网校验一次。也可以用环境变量 `MINERU_TOKEN` 临时覆盖。

## 用法

```bash
# 单个文件
mineru paper.pdf --out ./out

# 多个文件
mineru a.pdf b.pdf --out ./out

# 批量：目录第一层的所有 PDF
mineru --folder ./pdfs --out ./out

# 中文文档
mineru --folder ./pdfs --out ./out --lang ch

# 扫描件 / 复杂版面
mineru scan.pdf --out ./out --ocr
mineru scan.pdf --out ./out --model vlm
```

### 输出结构

```text
out/
├── 1.md
├── 2.md
├── 3.md
└── images/        # 所有 md 引用的图片
```

Markdown 里的图片引用就是 `images/xxx.jpg`，和输出目录结构一致，可直接用 Typora / VS Code 打开。

### 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `FILE...` | — | 一个或多个文件路径 |
| `--folder DIR` | — | 批量模式，只处理该目录第一层的 `.pdf` |
| `--out DIR` | `./mineru-out` | 输出目录 |
| `--lang` | `en` | 文档语言，可选 `ch`、`en`、`japan`、`korean`、`latin` 等 |
| `--model` | `pipeline` | `pipeline`（稳定快速）或 `vlm`（复杂版面更准） |
| `--jobs` | `4` | 并发数；遇到 429 限频可降到 2 |
| `--timeout` | `1800` | 单文件等待超时（秒） |
| `--ocr` | 关 | 对扫描件开启 OCR |
| `--force` | 关 | 覆盖已存在的 `.md`（默认跳过） |
| `--proxy URL` | 无 | 显式代理，如 `http://127.0.0.1:7890` |
| `--setkey FILE` | — | 读取并保存 Token |

## 限制

- 单个文件 ≤ 200MB、≤ 200 页（以账号实际额度为准）
- 批量模式下 `--folder` **不递归**子目录
- 同名 PDF 会得到同名 `.md`；不同目录的 `x.pdf` 请分次输出到不同 `--out`
- 图片目录是共享的：MinerU 的图片名基于内容哈希，不同 PDF 的图片通常不会冲突

## 常见问题

- **macOS 上出现 `SSL: UNEXPECTED_EOF_WHILE_READING`**：系统代理（Clash / Surge 等）
  被 Python 自动套用，但代理可能无法访问 CDN。本工具默认忽略系统代理、直连；
  如果网络必须走代理，用 `--proxy http://127.0.0.1:7890` 显式指定。
- **HTTP 429 / 限频**：把 `--jobs` 降到 2。
- **扫描件没有文字**：加 `--ocr`。
- **想重跑某个文件**：加 `--force`，或先删掉对应的 `.md`。

## 与官方 CLI 的关系

本工具不调用 `mineru-open-api` 二进制，而是直接按官方 Open API 文档实现同样的流程：

```text
POST /api/v4/file-urls/batch   → batch_id + 预签名上传 URL
PUT  <upload_url>              → 上传 PDF
GET  /api/v4/extract-results/batch/{batch_id}  → 轮询
下载 full_zip_url → 取 full.md 和 images/
```

因此只需要 Python 3.9+，不需要 Node / Go 运行时。

## 开发

```bash
python -m pytest        # 或 python -m unittest discover -s tests
python -m mineru_cli --help
```
