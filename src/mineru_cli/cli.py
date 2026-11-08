"""mineru — MinerU 云端解析的极简命令行封装。

用法:
    mineru --setkey key.env
    mineru paper.pdf --out ./out
    mineru --folder ./pdfs --out ./out

只依赖 Python 标准库，直接调用 MinerU Open API（/api/v4）。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath

from . import __version__

API_BASE = "https://mineru.net/api/v4"
MAX_ATTEMPTS = 3
RETRY_SLEEP = 8
RATE_LIMIT_SLEEP = 30


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------

class MineruError(Exception):
    """可预期的业务/网络错误。"""


class ApiError(MineruError):
    def __init__(self, message: str, *, code=None, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class TokenError(MineruError):
    pass


# --------------------------------------------------------------------------
# Token 存取
# --------------------------------------------------------------------------

def key_path() -> Path:
    """跨平台配置路径：Windows 用 %APPDATA%，其余用 XDG / ~/.config。"""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "mineru" / "token"


def read_key() -> str:
    env = os.environ.get("MINERU_TOKEN") or os.environ.get("MINERU_API_TOKEN")
    if env and env.strip():
        return env.strip()
    p = key_path()
    if not p.is_file():
        raise TokenError(
            f"未配置 Token。先执行: mineru --setkey <key.env>\n配置路径: {p}"
        )
    token = p.read_text(encoding="utf-8-sig").strip()
    if not token:
        raise TokenError(f"Token 文件为空: {p}")
    return token


def parse_key_file(path: Path) -> str:
    """读取 key 文件。

    兼容两种写法：
      - 文件里只有一行 key
      - 文件是 env 格式（MINERU_API_TOKEN=xxx）
    """
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise MineruError(f"读取文件失败: {path} ({e})") from None

    line = next(
        (ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")),
        "",
    )
    if "=" in line:
        line = line.split("=", 1)[1].strip()
    line = line.strip().strip('"').strip("'")
    if line.lower().startswith("bearer "):
        line = line[7:].strip()

    if not line:
        raise MineruError(f"文件里没有找到 key: {path}")
    if any(ch.isspace() for ch in line):
        raise MineruError("key 中不应包含空白字符，请检查文件内容")
    return line


def save_key(token: str) -> Path:
    p = key_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(token + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return p


def mask(token: str) -> str:
    if len(token) <= 10:
        return token[:2] + "***"
    return f"{token[:6]}...{token[-4:]}"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

_opener: urllib.request.OpenerDirector | None = None
_proxy_url: str | None = None


def _resolve_proxy(proxy: str | None = None) -> str | None:
    if proxy:
        return proxy
    for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        value = os.environ.get(name)
        if value:
            return value
    return None


def build_opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    """只读取显式代理设置，忽略操作系统代理。

    Python 在 macOS 上会自动套用系统代理，而系统代理（如 Clash）可能
    无法访问 CDN，导致 SSL EOF；这里默认直连，需要代理时用 --proxy 或
    HTTPS_PROXY 显式指定。
    """
    resolved = _resolve_proxy(proxy)
    proxies = {"http": resolved, "https": resolved} if resolved else {}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))


def set_opener(proxy: str | None = None) -> None:
    global _opener, _proxy_url
    _proxy_url = _resolve_proxy(proxy)
    _opener = build_opener(proxy)


def get_opener() -> urllib.request.OpenerDirector:
    global _opener
    if _opener is None:
        _opener = build_opener()
    return _opener


def _error_message(body: bytes) -> str:
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        return ""
    msg = obj.get("msg") or obj.get("message") or ""
    code = obj.get("code")
    if code not in (None, 0, "0"):
        return f"{msg} (code={code})" if msg else f"错误码 {code}"
    return str(msg)


def api_request(method: str, url: str, token: str, payload=None, timeout=60) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "*/*",
        "User-Agent": f"mineru-cli/{__version__}",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with get_opener().open(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        body = e.read()
        if e.code == 401:
            raise TokenError("Token 无效或已过期，请重新执行 mineru --setkey") from None
        raise ApiError(_error_message(body) or f"HTTP {e.code}", status=e.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ApiError(f"网络请求失败: {reason}") from None

    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        raise ApiError("服务端返回了非 JSON 响应") from None

    code = obj.get("code")
    if code not in (0, "0", None):
        msg = str(obj.get("msg") or f"错误码 {code}")
        if str(code) in ("A0202", "A0211"):
            raise TokenError(f"{msg}，请重新执行 mineru --setkey")
        raise ApiError(msg, code=code)
    return obj


def verify_token(token: str) -> bool:
    """用不存在的 task_id 探测鉴权；只有明确的鉴权错误才算无效。"""
    url = f"{API_BASE}/extract-results/batch/00000000-0000-0000-0000-000000000000"
    try:
        api_request("GET", url, token, timeout=15)
        return True
    except TokenError:
        return False
    except MineruError:
        # 业务错误（任务不存在等）说明 Token 已被接受
        return True


# --------------------------------------------------------------------------
# 上传 / 提交 / 轮询 / 下载
# --------------------------------------------------------------------------

def upload_file(upload_url: str, path: Path, timeout: int = 600) -> None:
    """PUT 到 OSS 预签名地址。显式带 Content-Length，不使用分块传输。"""
    parts = urllib.parse.urlsplit(upload_url)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    size = path.stat().st_size

    host, port = parts.hostname, parts.port
    tunnel = None
    if _proxy_url and parts.scheme == "https":
        p = urllib.parse.urlsplit(_proxy_url)
        if p.hostname:
            tunnel = (host, port or 443)
            host, port = p.hostname, p.port or 8080
            conn_cls = http.client.HTTPSConnection

    conn = conn_cls(host, port, timeout=timeout)
    try:
        if tunnel:
            conn.set_tunnel(*tunnel)
        conn.putrequest("PUT", target, skip_accept_encoding=True)
        conn.putheader("Content-Length", str(size))
        conn.endheaders()
        with path.open("rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status not in (200, 201, 204):
            raise ApiError(f"文件上传失败: HTTP {resp.status} {body[:200]!r}")
    finally:
        conn.close()


def create_batch(path: Path, token: str, lang: str, model: str, ocr: bool) -> tuple[str, str]:
    payload = {
        "files": [{"name": path.name, "is_ocr": bool(ocr)}],
        "language": lang,
        "model_version": model,
        "enable_formula": True,
        "enable_table": True,
    }
    obj = api_request("POST", f"{API_BASE}/file-urls/batch", token, payload, timeout=60)
    data = obj.get("data") or {}
    batch_id = data.get("batch_id")
    urls = data.get("file_urls") or []
    if not batch_id or not urls:
        raise ApiError("申请上传链接失败：响应缺少 batch_id / file_urls")
    return batch_id, urls[0]


def wait_for_result(batch_id: str, filename: str, token: str, timeout: int, on_phase=None) -> str:
    deadline = time.time() + timeout
    started = time.time()
    interval = 2.0
    while time.time() < deadline:
        url = f"{API_BASE}/extract-results/batch/{batch_id}"
        obj = api_request("GET", url, token, timeout=60)
        results = (obj.get("data") or {}).get("extract_result") or []
        item = next((r for r in results if r.get("file_name") == filename), None)
        if item is None and len(results) == 1:
            item = results[0]
        if item:
            state = item.get("state")
            if state == "done":
                zip_url = item.get("full_zip_url")
                if not zip_url:
                    raise ApiError("任务完成但未返回 full_zip_url")
                return zip_url
            if state == "failed":
                raise ApiError(f"解析失败: {item.get('err_msg') or '未知原因'}")
            if on_phase:
                prog = item.get("extract_progress") or {}
                if prog.get("total_pages"):
                    on_phase(f"{state} {prog.get('extracted_pages', 0)}/{prog['total_pages']}p")
                elif state:
                    on_phase(state)
        time.sleep(interval)
        if time.time() - started > 60:
            interval = 5.0
    raise ApiError(f"等待超时（{timeout}s），任务可能仍在排队")


def download_zip(url: str, dest: Path, timeout: int = 600) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": f"mineru-cli/{__version__}"})
    last: Exception | None = None
    for attempt in range(1, 4):
        try:
            with get_opener().open(req, timeout=timeout) as resp, dest.open("wb") as f:
                shutil.copyfileobj(resp, f, 1024 * 1024)
            return
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if attempt < 3:
                time.sleep(2 * attempt)
    reason = getattr(last, "reason", last)
    raise ApiError(f"下载结果失败: {reason}") from None


def save_result(zip_path: Path, md_path: Path, images_dir: Path) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        md_name = next((n for n in names if n == "full.md"), None)
        if md_name is None:
            md_name = next((n for n in names if n.endswith("/full.md")), None)
        if md_name is None:
            raise ApiError("结果包里没有 full.md")
        markdown = zf.read(md_name).decode("utf-8")

        for name in names:
            if not name.startswith("images/") or name.endswith("/"):
                continue
            info = zf.getinfo(name)
            target = images_dir / PurePosixPath(name).name
            if target.is_file() and target.stat().st_size == info.file_size:
                continue
            with zf.open(name) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)

    tmp = md_path.with_name(md_path.name + ".part")
    tmp.write_text(markdown, encoding="utf-8")
    os.replace(tmp, md_path)


def extract_one(path: Path, out_dir: Path, token: str, lang: str, model: str,
                ocr: bool, timeout: int, progress: "Progress") -> None:
    md_path = out_dir / f"{path.stem}.md"
    images_dir = out_dir / "images"
    progress.begin(path.name)
    last_err: Exception | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            progress.phase(path.name, "提交中")
            batch_id, upload_url = create_batch(path, token, lang, model, ocr)

            progress.phase(path.name, "上传中")
            upload_file(upload_url, path)

            zip_url = wait_for_result(
                batch_id, path.name, token, timeout,
                on_phase=lambda s: progress.phase(path.name, s),
            )

            with tempfile.TemporaryDirectory(prefix="mineru-") as td:
                images_dir.mkdir(parents=True, exist_ok=True)
                zip_path = Path(td) / "result.zip"
                progress.phase(path.name, "下载中")
                download_zip(zip_url, zip_path)
                progress.phase(path.name, "保存中")
                save_result(zip_path, md_path, images_dir)

            progress.finish(path.name, ok=True)
            return
        except TokenError:
            progress.finish(path.name, ok=False, message="Token 无效")
            raise
        except (ApiError, MineruError, OSError, zipfile.BadZipFile) as e:
            last_err = e
            if attempt < MAX_ATTEMPTS:
                sleep = RATE_LIMIT_SLEEP if getattr(e, "status", None) == 429 else RETRY_SLEEP
                progress.phase(path.name, f"重试 {attempt}/{MAX_ATTEMPTS - 1}")
                time.sleep(sleep)

    msg = str(last_err) if last_err else "未知错误"
    progress.finish(path.name, ok=False, message=msg)


# --------------------------------------------------------------------------
# 进度显示
# --------------------------------------------------------------------------

def _fmt_elapsed(seconds: float) -> str:
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class Progress:
    def __init__(self, total: int, skipped: int = 0):
        self.total = total
        self.ok = 0
        self.fail = 0
        self.skip = skipped
        self.errors: list[tuple[str, str]] = []
        self.active: dict[str, str] = {}
        self.lock = threading.Lock()
        self.started = time.time()
        self.tty = sys.stderr.isatty()

    def begin(self, name: str) -> None:
        with self.lock:
            self.active[name] = "排队中"
        if not self.tty:
            print(f"[start] {name}", file=sys.stderr, flush=True)

    def phase(self, name: str, text: str) -> None:
        with self.lock:
            self.active[name] = text

    def finish(self, name: str, *, ok: bool, message: str = "") -> None:
        with self.lock:
            self.active.pop(name, None)
            if ok:
                self.ok += 1
            else:
                self.fail += 1
                self.errors.append((name, message))
        if not self.tty:
            print(f"[{'ok' if ok else 'fail'}] {name}" + (f"  {message}" if message else ""),
                  file=sys.stderr, flush=True)

    def render(self, final: bool = False) -> None:
        if not self.tty:
            return
        with self.lock:
            done = self.ok + self.fail + self.skip
            pct = int(done * 100 / self.total) if self.total else 100
            width = 24
            filled = int(done * width / self.total) if self.total else width
            bar = "#" * filled + "-" * (width - filled)
            running = ", ".join(self.active)
            line = (f"[{bar}] {done}/{self.total} {pct:3d}%  ok {self.ok}"
                    f"  fail {self.fail}  skip {self.skip}  {_fmt_elapsed(time.time() - self.started)}")
            if running and not final:
                line += f"  | {running}"
            cols = shutil.get_terminal_size((100, 20)).columns
            if len(line) > cols - 1:
                line = line[: cols - 4] + "..."
            sys.stderr.write("\r" + line + ("\n" if final else ""))
            sys.stderr.flush()


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def collect_pdfs(folder: Path, out_dir: Path | None) -> list[Path]:
    if not folder.is_dir():
        raise MineruError(f"不是目录: {folder}")
    out_resolved = out_dir.resolve() if out_dir else None
    files = []
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.suffix.lower() != ".pdf" or p.name.startswith("."):
            continue
        if out_resolved and p.parent.resolve() == out_resolved:
            continue
        files.append(p)
    return files


def run(files: list[Path], out_dir: Path, args, token: str) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)

    todo: list[Path] = []
    skipped = 0
    for p in files:
        md = out_dir / f"{p.stem}.md"
        if md.is_file() and md.stat().st_size > 0 and not args.force:
            skipped += 1
            continue
        todo.append(p)

    total = len(todo) + skipped
    progress = Progress(total=total, skipped=skipped)

    if not todo:
        print(f"没有需要处理的文件（已跳过 {skipped} 个）。")
        return 0

    print(f"MinerU  |  model={args.model}  lang={args.lang}  jobs={args.jobs}", flush=True)
    print(f"输入: {total} 个文件（跳过 {skipped} 个已完成）", flush=True)
    print(f"输出: {out_dir.resolve()}", flush=True)
    print(flush=True)

    fatal = threading.Event()

    def worker(p: Path):
        try:
            extract_one(p, out_dir, token, args.lang, args.model, args.ocr,
                        args.timeout, progress)
        except TokenError:
            fatal.set()

    pool = ThreadPoolExecutor(max_workers=args.jobs)
    try:
        futures = {pool.submit(worker, p) for p in todo}
        pending = set(futures)
        while pending:
            _, pending = wait(pending, timeout=0.25)
            progress.render()
            if fatal.is_set():
                for f in list(pending):
                    f.cancel()
                pending = {f for f in pending if not f.cancelled()}
        progress.render(final=True)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    print(flush=True)
    print(f"完成: {progress.ok} 成功, {progress.fail} 失败, {progress.skip} 跳过"
          f"  用时 {_fmt_elapsed(time.time() - progress.started)}", flush=True)
    if progress.errors:
        print("失败清单:")
        for name, msg in progress.errors:
            print(f"  - {name}: {msg}")
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mineru",
        description="MinerU 云端解析：PDF -> Markdown + images",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  mineru --setkey ./minerU-apikey.env
  mineru paper.pdf --out ./out
  mineru --folder ./pdfs --out ./out
  mineru --folder ./pdfs --out ./out --lang ch --jobs 2
""",
    )
    parser.add_argument("files", nargs="*", help="PDF（或其他受支持文件）路径")
    parser.add_argument("--folder", metavar="DIR", help="批量模式：处理该目录第一层的所有 PDF")
    parser.add_argument("--out", metavar="DIR", default="./mineru-out", help="输出目录（默认 ./mineru-out）")
    parser.add_argument("--lang", default="en", help="文档语言（默认 en）")
    parser.add_argument("--model", default="pipeline", choices=["pipeline", "vlm"],
                        help="解析模型（默认 pipeline）")
    parser.add_argument("--jobs", type=int, default=4, help="并发数（默认 4）")
    parser.add_argument("--timeout", type=int, default=1800, help="单文件等待超时秒数（默认 1800）")
    parser.add_argument("--ocr", action="store_true", help="对扫描件开启 OCR")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的 .md")
    parser.add_argument("--proxy", metavar="URL", help="显式指定 HTTP(S) 代理，如 http://127.0.0.1:7890")
    parser.add_argument("--setkey", metavar="FILE", help="从文件读取并保存 API Token")
    parser.add_argument("--version", action="version", version=f"mineru {__version__}")
    return parser


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    set_opener(args.proxy)

    if args.jobs < 1:
        print("错误: --jobs 至少为 1", file=sys.stderr)
        return 2
    if args.timeout < 10:
        print("错误: --timeout 至少为 10 秒", file=sys.stderr)
        return 2

    try:
        if args.setkey:
            if args.files or args.folder:
                print("错误: --setkey 不能和输入文件/--folder 同时使用", file=sys.stderr)
                return 2
            src = Path(args.setkey).expanduser()
            token = parse_key_file(src)
            saved = save_key(token)
            print(f"Token 已保存: {saved}")
            print(f"Token: {mask(token)}")
            if verify_token(token):
                print("校验通过。")
            else:
                print("警告: Token 校验未通过，请检查是否填写正确。", file=sys.stderr)
            return 0

        if not args.files and not args.folder:
            parser.print_help()
            return 2
        if args.files and args.folder:
            print("错误: 单文件模式和 --folder 只能二选一", file=sys.stderr)
            return 2

        token = read_key()
        if not verify_token(token):
            print("错误: Token 无效或已过期，请执行 mineru --setkey <key.env>", file=sys.stderr)
            return 2

        out_dir = Path(args.out).expanduser()

        if args.folder:
            files = collect_pdfs(Path(args.folder).expanduser(), out_dir)
            if not files:
                print(f"目录里没有 PDF: {args.folder}", file=sys.stderr)
                return 2
        else:
            files = []
            for f in args.files:
                p = Path(f).expanduser()
                if not p.is_file():
                    print(f"错误: 文件不存在: {f}", file=sys.stderr)
                    return 2
                files.append(p)

        return run(files, out_dir, args, token)

    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except TokenError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 2
    except MineruError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 2
