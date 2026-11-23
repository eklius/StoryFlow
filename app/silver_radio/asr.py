"""FunASR 本地服务客户端（S2 用）：**只借时间，不借文字**。

服务端是本机 `D:/mywork/Tools/funasr/server/start_funasr.py`（加工版）：

    POST /asr   multipart 字段 file=<音频>  →  {text, timestamp, sentence_info}

`timestamp` 已被服务端收缩成「字符级 1:1」的 `[[start_ms, end_ms], ...]`：
清洗是纯删除（无插入），所以第 i 个字符的时间就是 `timestamp[i]`。

**为什么不用它的文字**：ASR 会错字、漏字、多字，而下游 S3 的
`srt.align_to_script()` 要求字幕与 script.txt 中文字符逐字一致。所以这里
只把「每个字符在音频里的起止秒」交出去，文字一律回 script.txt 切——
与 `srt.py` 的「文字唯一真相是 script.txt」同一口径。

索引TTS 合成的是整段音频，没有句级时间；FunASR 补的就是这一层。
服务没起时不抛到顶，由 `voice.run` 决定降级（见 voice.py 的 srt 三态）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
import wave
from pathlib import Path

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 7860,
    "path": "/asr",
    "timeout_s": 1800,
    "min_match": 0.85,
    # FunASR 服务端固定按 16kHz 换算时间戳（return_timestamps 的 ms 值 = 样本序号/16）。
    # 送 24kHz 的 wav 过去，每个字的时间会被放大到 1.5 倍（实测 30s 音频末戳 43.67s），
    # 对轴必然错位。所以发之前统一重采样到这个采样率。
    "sent_sr": 16000,
    "ffmpeg": "",
}


def _wav_info(path: Path) -> tuple[int, int, float]:
    """(采样率, 声道数, 时长秒)；非 wav / 读失败时给 (0, 0, 0.0)。"""
    try:
        with wave.open(str(path)) as w:
            sr = w.getframerate()
            n = w.getnframes()
            return sr, w.getnchannels(), (n / sr if sr else 0.0)
    except Exception:
        return 0, 0, 0.0


def _resample(src: Path, sr: int, ffmpeg: str) -> Path:
    """转成 16k 单声道 pcm_s16le 的临时 wav，调用方负责删。"""
    fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="asr16k_")
    os.close(fd)
    out = Path(tmp)
    subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(src),
                    "-ar", str(sr), "-ac", "1", "-c:a", "pcm_s16le", str(out)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return out



def _base(cfg: dict) -> str:
    return f"http://{cfg.get('host', DEFAULTS['host'])}:{int(cfg.get('port', DEFAULTS['port']))}"


def health(cfg: dict, timeout: float = 5) -> dict | None:
    """探 /health。返回 body 或 None（连不上 / 非 200 / 模型未就绪）。

    模型未就绪时 /health 也会回 200（body.model_loaded=false），那是「服务起来了
    但还在加载模型」，调用方应当继续等——所以这里返回 body，不在这里判死活。
    """
    try:
        with urllib.request.urlopen(_base(cfg) + "/health", timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def transcribe(audio: Path, cfg: dict) -> dict:
    """整段音频 → 逐字符时间轴。

    Returns:
        {
          "text": str,                    # ASR 原文（只用于诊断，不可信）
          "chars": [{"ch", "start_s", "end_s"}],   # 与 text 逐字符对齐
          "last_end_s": float,            # 最后一个字符的结束秒
          "exact": bool,                  # timestamp 是否与 text 1:1
          "warnings": [str],
        }
    """
    cfg = {**DEFAULTS, **(cfg or {})}
    audio = Path(audio)
    if not audio.is_file():
        raise FileNotFoundError(f"要给 FunASR 的音频不存在：{audio}")

    warnings: list[str] = []
    want_sr = int(cfg.get("sent_sr") or 16000)
    src_sr, src_ch, src_dur = _wav_info(audio)
    send, tmp = audio, None
    ts_scale = 1.0
    if src_sr and (src_sr != want_sr or src_ch > 1):
        # 配置里 ffmpeg.exe 常常只写命令名（"ffmpeg"），靠 PATH 解析，
        # 不能拿 Path(...).is_file() 直接判死活。
        ff = str(cfg.get("ffmpeg") or "").strip()
        if ff and not Path(ff).is_file():
            ff = shutil.which(ff) or ""
        if not ff:
            ff = shutil.which("ffmpeg") or ""
        if ff:
            try:
                tmp = _resample(audio, want_sr, ff)
                send = tmp
            except Exception as exc:
                warnings.append(
                    f"重采样到 {want_sr}Hz 失败（{type(exc).__name__}: {exc}），"
                    f"按原始 {src_sr}Hz 发送，时间戳将按 ×{src_sr / want_sr:.2f} 换算")
                ts_scale = want_sr / src_sr
        else:
            warnings.append(
                f"找不到 ffmpeg，按原始 {src_sr}Hz 发送；"
                f"时间戳按 ×{src_sr / want_sr:.2f} 换算（精度略降）")
            ts_scale = want_sr / src_sr

    boundary = "----silverradioasrboundary"
    try:
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{audio.name}\"\r\nContent-Type: audio/wav\r\n\r\n".encode("utf-8")
            + send.read_bytes()
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        req = urllib.request.Request(
            _base(cfg) + str(cfg.get("path") or "/asr"), data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=float(cfg.get("timeout_s", 1800))) as resp:
            raw = resp.read()
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
    data = json.loads(raw.decode("utf-8"))

    text = str(data.get("text") or "")
    stamp = data.get("timestamp") or []
    if not text:
        raise RuntimeError("FunASR 返回空文本：音频是静音，或服务端识别失败")

    # timestamp 每项理论上 [start_ms, end_ms]；3 元素（带 token 文本）时只取前两位。
    # ts_scale≠1 时说明没换成 16k，服务端按 16k 算出的时间要换算回真实秒数。
    pairs: list[tuple[float, float]] = []
    for item in stamp:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            pairs.append((float(item[0]) / 1000.0 * ts_scale,
                          float(item[1]) / 1000.0 * ts_scale))

    exact = len(pairs) == len(text)
    if not pairs:
        raise RuntimeError("FunASR 没返回时间戳：检查服务端是否带 return_timestamps=True")
    if not exact:
        warnings.append(
            f"timestamp 有 {len(pairs)} 项、text 有 {len(text)} 个字符，按比例映射"
            f"（时间精度会略降；服务端的字符级同步可能被跳过）")

    chars: list[dict] = []
    m, n = len(pairs), len(text)
    for i, ch in enumerate(text):
        j = i if exact else min(m - 1, int(round(i * m / n)))
        s, e = pairs[j]
        chars.append({"ch": ch, "start_s": round(s, 3), "end_s": round(e, 3)})

    # 最后一个字符的 end 必须接近音频末尾，否则说明时间戳不是从整段 0 点算的
    last_end = chars[-1]["end_s"] if chars else 0.0
    return {"text": text, "chars": chars, "last_end_s": last_end,
            "exact": exact, "warnings": warnings}
