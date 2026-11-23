"""HTTP 传输层：curl 子进程 + 临时配置文件。

为什么不用 urllib / httpx：本机系统代理是 Clash（HTTPS_PROXY=127.0.0.1:7897），
2026-11-10 实测 Python urllib 走该隧道会偶发 502，而 curl 走同一代理稳定返回 200；
完全绕代理直连则域名解析不通。所以统一用 curl，让 curl 自己读环境变量里的代理。

密钥不出现在命令行：写进 curl 的 -K 配置文件（进程列表里看不到），用完即删。
body 走 --data-binary @file，避免中文 / 长 JSON 在 shell 里被转义破坏。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class NetError(RuntimeError):
    pass


@dataclass
class Response:
    status: int
    body: bytes
    seconds: float

    def json(self) -> dict:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NetError(f"响应不是 JSON：{self.body[:300]!r}") from exc


def _curl_exe() -> str:
    exe = shutil.which("curl")
    if not exe:
        raise NetError("找不到 curl.exe（Windows 10 1803+ / Git Bash 自带），请先安装")
    return exe


def post_json(
    url: str,
    payload: dict,
    *,
    api_key: str = "",
    timeout_s: float = 300,
    retries: int = 3,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    """POST 一个 JSON，返回 Response。5xx / 网络错误指数退避重试。"""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(extra_headers or {})

    with tempfile.TemporaryDirectory(prefix="silver_http_") as td:
        tmp = Path(td)
        body_file = tmp / "body.json"
        out_file = tmp / "resp.bin"
        cfg_file = tmp / "curl.cfg"
        body_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        cfg = [
            "silent", "show-error",
            f"max-time = {int(timeout_s)}",
            f"url = \"{url}\"",
            "request = \"POST\"",
            f"data-binary = \"@{body_file.as_posix()}\"",
            f"output = \"{out_file.as_posix()}\"",
            'write-out = "%{http_code}"',
        ]
        for k, v in headers.items():
            cfg.append(f"header = \"{k}: {v}\"")
        cfg_file.write_text("\n".join(cfg) + "\n", encoding="utf-8")

        last_err = ""
        for attempt in range(1, max(1, retries) + 1):
            t0 = time.time()
            try:
                proc = subprocess.run(
                    [_curl_exe(), "-K", str(cfg_file)],
                    capture_output=True, timeout=timeout_s + 30,
                )
            except subprocess.TimeoutExpired as exc:
                last_err = f"curl 超时 {timeout_s}s"
                if attempt == retries:
                    raise NetError(last_err) from exc
                time.sleep(min(2 ** attempt, 20))
                continue

            sec = round(time.time() - t0, 2)
            raw_status = proc.stdout.decode("utf-8", errors="replace").strip()[-3:]
            try:
                status = int(raw_status)
            except ValueError:
                status = 0
            body = out_file.read_bytes() if out_file.is_file() else b""
            resp = Response(status=status, body=body, seconds=sec)

            if status == 200:
                return resp
            if status in RETRY_STATUS or status == 0:
                last_err = f"HTTP {status}: {body[:200].decode('utf-8', errors='replace')}"
                if attempt == retries:
                    break
                time.sleep(min(2 ** attempt, 20))
                continue
            # 4xx 不重试：密钥错、模型无权限、参数错，重试结果一样
            raise NetError(f"HTTP {status}: {body[:500].decode('utf-8', errors='replace')}")

        raise NetError(f"重试 {retries} 次仍失败：{last_err}")


def chat_completion(
    *, base_url: str, api_key: str, model: str, messages: list[dict],
    temperature: float = 0.7, max_tokens: int = 16000, timeout_s: float = 600,
    retries: int = 2, dry_run: bool = False,
) -> str:
    """OpenAI 兼容 /chat/completions，返回 assistant 的正文。"""
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if dry_run:
        return ""
    resp = post_json(url, payload, api_key=api_key, timeout_s=timeout_s, retries=retries)
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise NetError(f"chat 响应没有 choices：{str(data)[:300]}")
    content = (choices[0].get("message") or {}).get("content") or ""
    if not content:
        raise NetError(f"chat 响应正文为空：{str(data)[:300]}")
    return content


# ------------------------------------------------------------ 响应内容识别

def sniff_image(data: bytes) -> str | None:
    """按魔数判断图片类型，不是图片返回 None。只看前 16 字节，不解码。"""
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] in (b"GIF8",):
        return "GIF"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WebP"
    if data[:2] == b"BM":
        return "BMP"
    return None


def describe_bytes(data: bytes) -> str:
    """把一段不明字节说成人话。

    2026-11-17 实测：中转站偶发对 /images/generations 返回 1.6MB 的
    ``RIFF....WAVE`` —— 一张 CD 音质的音频，不是图。原来只报「前 8 字节
    b'RIFF...'」，等于让人自己猜；这里认出类型，顺带把响应体存到临时目录，
    可以直接打开听/看，一眼就知道上游到底回了什么。
    """
    raw = bytes(data or b"")
    n = len(raw)
    if not n:
        return "空响应（0 字节）"
    size = f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return f"WAV 音频（{size}）—— 像是语音接口的返回，不是图"
    if raw[:4] == b"RIFF" and raw[8:12] == b"AVI ":
        return f"AVI 视频（{size}）"
    if raw.startswith(b"%PDF"):
        return f"PDF 文档（{size}）"
    kind = sniff_image(raw)
    if kind:
        return f"{kind} 图片（{size}）"
    head = raw[:120]
    for enc in ("utf-8", "gbk"):
        try:
            text = head.decode(enc).strip()
        except UnicodeDecodeError:
            continue
        if text.startswith("<!DOCTYPE") or text.lower().startswith("<html"):
            return f"HTML 网页（{size}）：{text[:80]}"
        if text[:1] in "{[":
            return f"JSON 文本（{size}）：{text[:120]}"
        if text.isprintable() or "\n" in text:
            return f"纯文本（{size}）：{text[:120]}"
    return f"无法识别的二进制（{size}，前 8 字节 {raw[:8]!r}）"


def ensure_png(data: bytes) -> tuple[bytes, str]:
    """把上游给的图片统一成 PNG 字节，返回 ``(png 字节, 说明)``。

    PNG 原样返回（说明为空串）；JPEG / WebP / GIF / BMP 用 Pillow 转成 PNG。
    这些本来就是**真图片**，只是封装不同 —— 2026-11-19 实测 213 张里 10 张
    上游回 WebP（1.5~1.8 MB），原来一律当失败扔掉，等于白花 10 次钱。

    转码对画质是无损的：WebP 那一步的有损压缩已经发生在上游，再存成 PNG
    不会二次降质，只是文件变大（1.6 MB → 3~5 MB）。下游按 .png 落盘、
    剪映草稿里按 PNG 读，都不受影响。

    真正不是图片的（WAV / HTML / 错误 JSON）照旧抛 ``NetError``，
    别把垃圾当图写进 images/。
    """
    import io

    raw = bytes(data or b"")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw, ""
    kind = sniff_image(raw)
    if not kind:
        raise NetError(f"返回的是 {describe_bytes(raw)}")

    try:
        from PIL import Image
    except ImportError as exc:      # Pillow 是可选依赖（pyproject 的 image extra）
        raise NetError(
            f"上游返回的是 {kind} 图片（{len(raw) / 1048576:.1f} MB），"
            "转成 PNG 需要 Pillow：py -m pip install \"Pillow>=10.0\"；"
            "或者直接重试（多数请求回的仍是 PNG）"
        ) from exc

    try:
        with Image.open(io.BytesIO(raw)) as im:
            im.load()           # 尽早暴露截断/损坏，别等存完才发现
            icc = im.info.get("icc_profile")
            alpha = im.mode in ("RGBA", "LA") or (
                im.mode == "P" and "transparency" in im.info)
            frame = im.convert("RGBA" if alpha else "RGB")
    except (OSError, ValueError) as exc:
        raise NetError(
            f"上游返回的 {kind} 图片解不开（{exc}）；"
            f"原样字节 {len(raw) / 1048576:.1f} MB，内容可能被截断") from exc

    buf = io.BytesIO()
    kwargs = {"format": "PNG"}
    if icc:
        kwargs["icc_profile"] = icc
    frame.save(buf, **kwargs)
    out = buf.getvalue()
    return out, (f"{kind}→PNG（{len(raw) / 1048576:.1f} MB → "
                 f"{len(out) / 1048576:.1f} MB）")


def _dump_bad_response(data: bytes) -> Path:
    """把「不是图」的响应原样存一份，供人直接打开确认。"""
    raw = bytes(data or b"")
    ext = ".bin"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        ext = ".wav"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"AVI ":
        ext = ".avi"
    elif raw.startswith(b"%PDF"):
        ext = ".pdf"
    elif raw.lstrip()[:1] in (b"{", b"["):
        ext = ".json"
    elif raw.lstrip()[:1] == b"<":
        ext = ".html"
    path = Path(tempfile.gettempdir()) / f"silver_bad_image_{int(time.time() * 1000)}{ext}"
    try:
        path.write_bytes(raw)
    except OSError as exc:
        raise NetError(f"上游返回的不是图片，且存盘失败（{exc}）：{describe_bytes(raw)}") from exc
    return path


def image_generation(
    *, base_url: str, api_key: str, model: str, prompt: str,
    size: str, quality: str, timeout_s: float = 300, retries: int = 3,
    dry_run: bool = False, bad_retries: int = 2,
) -> tuple[bytes | None, dict]:
    """OpenAI Images 协议 /images/generations，返回 (图片字节, usage)。

    实测约束（2026-11-10，kunrouai 中转站）：
    - -4k 档 size 必须 >= 2048，否则掉到 1280x720
    - 响应恒为 PNG（output_format 被忽略），data[0].b64_json 或 url
    - 响应里的 size 字段会照抄请求值，不是真实像素
    - 按次计费 ¥0.01，usage.output_tokens 静图恒 1158

    2026-11-17 起：**"200 但内容不是图片"也算可重试**。中转站偶发返回
    一段 WAV / HTML / 错误 JSON，这类响应不是「模型拒答」，换一次通常就好；
    原来一次就抛异常，一张图失败会把整个重出流程判死。
    ``bad_retries`` 是这种「内容不对」的重试次数（默认 2 次，含首次共 2 次请求），
    与 ``retries``（网络层 5xx/超时）分开，避免两层相乘把请求数放大。
    """
    url = base_url.rstrip("/") + "/images/generations"
    payload = {"model": model, "prompt": prompt, "n": 1, "size": size, "quality": quality}
    if dry_run:
        return None, {"dry_run": True}

    attempts = max(1, int(bad_retries))
    problems: list[str] = []
    usage: dict = {}
    for attempt in range(1, attempts + 1):
        resp = post_json(url, payload, api_key=api_key, timeout_s=timeout_s, retries=retries)
        data = resp.json()
        items = data.get("data") or []
        if not items:
            raise NetError(f"出图响应 data 为空（可能内容审核）：{str(data)[:300]}")
        item = items[0]
        usage = data.get("usage") or {}

        if item.get("b64_json"):
            import base64
            raw = base64.b64decode(item["b64_json"])
            origin = "b64_json"
        elif item.get("url"):
            raw = _download(item["url"], timeout_s)
            origin = "url"
        else:
            raise NetError("响应里既没有 b64_json 也没有 url")

        if sniff_image(raw):
            return raw, usage

        saved = _dump_bad_response(raw)
        problems.append(f"第 {attempt} 次拿到的是 {describe_bytes(raw)}（来自 {origin}）"
                        f"，已存 {saved}")
        if attempt < attempts:
            time.sleep(min(2 * attempt, 6))

    raise NetError(
        "上游连续没给图片：\n  " + "\n  ".join(problems)
        + "\n这既不是代码错也不是提示词错，图片文件没被改动，可以直接重试；"
          "如果每次都这样，先听/看存下来的那个文件确认上游回了什么，"
          "再检查 image.model 是否还可用、base_url 是否指对。"
    )


def _download(url: str, timeout_s: float) -> bytes:
    with tempfile.TemporaryDirectory(prefix="silver_dl_") as td:
        out = Path(td) / "img.bin"
        proc = subprocess.run(
            [_curl_exe(), "-sS", "-L", "--max-time", str(int(timeout_s)),
             "-o", str(out), url],
            capture_output=True, timeout=timeout_s + 30,
        )
        if proc.returncode != 0 or not out.is_file():
            raise NetError(f"下载图片失败：{proc.stderr.decode('utf-8', errors='replace')[:300]}")
        return out.read_bytes()
