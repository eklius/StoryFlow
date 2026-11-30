"""S2 配音：拿到整段配音 + 实测时长。

  jianying — **直接读剪映专业版草稿**（配音在剪映里用「文本朗读」做的）
  existing — 你已做好的配音文件，复制进工程，ffprobe 读真实时长
  indextts — 调本机 IndexTTS 服务（127.0.0.1:8081）合成整段文稿
  estimate — 两者都没配（或 dry-run）时，按实测语速估算时长
  （Phase A：5.2 字/秒旧兜底已删，没有实测语速直接报错，不估算）

`jianying` 模式（2026-11-12 新增）：
  草稿里已经同时有「配音 + 字幕 + 时间轴」三样东西，本阶段只做三件事——
  读、校验、导出。不合成、不复制 mp3、不改草稿。

    剪映草稿（<draft_root>/<draft_name>/draft_content.json）
      → jianying_draft.read_draft()      180 段起止 + mp3 路径 + 字幕文字
      → srt.align_to_script()            与 script.txt 中文字逐字校验
      → workspace/<名>/voice.srt         （S3 读它，做语义边界与真实时间轴）
      → workspace/<名>/voice.json        （S6 读它，铺画面 + 对音效落点）

  草稿名从配置 `voice.draft_name` 来（只存名字），
  草稿箱目录从 `jianying.draft_root` 来（设置页「自动识别」写进去的）。

字幕导入（existing 模式）：配 voice.srt_path（或 CLI 传 --srt）时，本阶段会校验
它与 script.txt 的中文字符逐字一致，通过后才复制成工程内 voice.srt 供 S3 使用；
对不上直接报错，绝不拿错位的时间轴去出图。
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import shutil
import subprocess
import time
import urllib.request
import wave
from datetime import datetime
from pathlib import Path

try:                        # 3.13 起标准库移除了 audioop，退到纯 Python 实现
    import audioop as _audioop
except ImportError:         # pragma: no cover
    _audioop = None

from . import voice_cues
from . import voices
from .config import load_raw
from .project import Project


def probe_duration(audio: Path, ffprobe: str = "ffprobe") -> float:
    cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration",
           "-of", "default=nw=1:nk=1", str(audio)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 读不出时长：{proc.stderr[:300]}")
    return round(float(proc.stdout.strip()), 3)


def speed_source(voice_cfg: dict) -> tuple[float, str]:
    """``(倍率, 来源)``。来源 = ``"indextts.voice_speed"`` 或 ``"tts_speed"``。

    映射命中时语速由音色决定，`tts_speed` 会被忽略，
    所以必须让界面说实话，不能让用户改完发现没反应。

    Phase A（2026-11-30）：选定了参考音频、但 `voice_speed` 表里没有这个音色
    的映射时，直接 raise，不再退回 `tts_speed` 兜底——没有实测语速的音色
    不能靠一个通用倍率蒙过去，先跑语速实测（`voices_speed.json`）再配。
    只有还没选参考音频时才退回 `tts_speed`（配置体检 / 未建工程的场景）。
    """
    cfg = voice_cfg or {}
    tts = cfg.get("indextts") or {}
    table = tts.get("voice_speed")
    ref = str(tts.get("reference_audio") or "").strip()
    if ref:
        if isinstance(table, dict):
            keys = {Path(ref).name.lower(), Path(ref).stem.lower()}
            for name, val in table.items():
                if str(name).strip().lower() in keys:
                    try:
                        return float(val), "indextts.voice_speed"
                    except (TypeError, ValueError):
                        break
        raise ValueError(
            f"参考音频 {Path(ref).name} 在 voice.indextts.voice_speed 表里没有映射："
            "该音色没有实测语速，先跑语速实测（voices_speed.json）并在 def_config.json "
            "的 voice_speed 表里补上这一行，不要用通用倍率估算。")
    try:
        return float(cfg.get("tts_speed") or 1.0), "tts_speed"
    except (TypeError, ValueError):
        return 1.0, "tts_speed"


def effective_speed(voice_cfg: dict) -> float:
    """成片语速倍率。**按当前音色查 ``voice.indextts.voice_speed``**。

    2026-11-23 用户定案：语速跟**音色**绑、不跟剧绑。
    2026-11-28 用户修订：老年国保改回 **1.0，以后不做加速处理** —— 表里两个音色现在
    都是 1.0，`_finish` 直接跳过 atempo。以后要改某个音色的语速，只改 def_config
    那张表，不用再问，也别去动 tts_speed（两处口径打架时以这张表为准）。

    为什么必须按音色分：同一部剧换配音人时，若沿用上一个音色的倍率，说话快的音色会被
    带着赶、说话慢的会被拖着走，听感全错 —— 而倍率本身是音色属性，不是稿子属性。

    Phase A：音色没有映射时 `speed_source()` 直接 raise，不再退回 `tts_speed`。
    """
    return speed_source(voice_cfg)[0]


def _health(host, port, path: str = "/health", timeout: float = 1.5) -> bool:
    """探本地服务的 /health。只给 dry-run 体检用：连不上就 False，不抛异常。"""
    try:
        url = f"http://{host}:{int(port)}{path or '/health'}"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _indextts_call(text: str, out: Path, tts: dict) -> None:
    """IndexTTS 本地服务：multipart 上传参考音频 + text，返回 wav 字节。

    multipart 写法：
    精简掉三态健康检查 / 429 队列退避（本流程按块串行合成）。
    """
    base = f"http://{tts['host']}:{tts['port']}"
    ref = Path(tts["reference_audio"])
    if not ref.is_file():
        raise FileNotFoundError(f"IndexTTS 参考音频不存在：{ref}")

    boundary = "----silverradioformboundary"
    fields = [("text", text), ("infer_mode", tts.get("infer_mode", "普通推理"))]
    # 采样参数：服务端出厂 do_sample=True / temperature=1.0 / top_p=0.8 / top_k=30，
    # 也就是每次合成都在随机采样 —— 同一段 80 字跑 3 遍，时长 20.69~23.04s（差 11%），
    # 这就是「同一稿每次读得都不一样」的来源。服务端**没有 seed**，只能减小波动、
    # 做不到逐次复现；要 100% 复现只能 do_sample=False（贪婪），但那样读错的字
    # 每次都错，不划算。
    # 实测收紧到 t=0.5 / p=0.6 / k=10 后时长极差 2.35s→0.77s（三档 A/B 用户选定这档）。
    # 配置里没写就不传，走服务端默认；想回到出厂行为把这三项删掉即可。
    for key, cast in (("temperature", float), ("top_p", float), ("top_k", int)):
        val = tts.get(key)
        if val is not None:      # top_k=0 是合法值（表示不用 top-k），不能用 if val
            fields.append((key, str(cast(val))))
    # 长文本内部按句分段的 token 上限：调大 = 单次上下文更长、语气更连贯，
    # 但过长容易重复/崩；服务端默认 120，配置里没写就不传，走服务端默认。
    tok = tts.get("max_text_tokens_per_sentence")
    if tok:
        fields.append(("max_text_tokens_per_sentence", str(int(tok))))
    # 快速推理的进程内批处理宽度：一次 forward 塞几句。6GB 卡实测 4 最优（8 反而更慢）。
    # num_beams 在采样模式下几乎不起作用，想提速可以设 1。
    for key in ("sentences_bucket_max_size", "num_beams"):
        val = tts.get(key)
        if val:
            fields.append((key, str(int(val))))
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
            .encode("utf-8")
        )
    _mime = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac"}
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"prompt_audio\"; "
        f"filename=\"{ref.name}\"\r\nContent-Type: {_mime.get(ref.suffix.lower(), 'audio/wav')}\r\n\r\n".encode("utf-8")
        + ref.read_bytes() + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        base + tts.get("synthesize_endpoint", "/tts"), data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=tts.get("timeout_s", 600)) as resp:
        raw = resp.read()
        ctype = resp.headers.get("Content-Type", "")
    if not raw or "application/json" in ctype:
        raise RuntimeError(f"IndexTTS 没返回音频：{raw[:300]!r}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(raw)


def _wav_info(path: Path, ffprobe: str) -> tuple[int, int]:
    """读 (采样率, 声道数)。拼接前必须知道，否则静音片段的格式对不上。"""
    cmd = [ffprobe, "-v", "error", "-select_streams", "a:0",
           "-show_entries", "stream=sample_rate,channels", "-of", "csv=p=0", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 读不出音频参数：{proc.stderr[:200]}")
    sr, ch = proc.stdout.strip().split(",")[:2]
    return int(sr), int(ch)


def _make_silence(out: Path, seconds: float, sr: int, ch: int, ffmpeg: str) -> Path:
    """生成一小段静音 wav，用在合成块之间做停顿。"""
    layout = "mono" if ch == 1 else "stereo"
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
           "-i", f"anullsrc=r={sr}:cl={layout}", "-t", f"{max(0.0, seconds):.3f}",
           "-c:a", "pcm_s16le", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 生成静音失败：{proc.stderr[:300]}")
    return out


def _concat_wavs(parts: list[Path], out: Path, ffmpeg: str, workdir: Path) -> None:
    """按顺序无损拼接 wav（同一服务输出，参数一致，可直接 -c copy）。"""
    lst = workdir / "concat.txt"
    lines = ["file '" + p.resolve().as_posix().replace("'", "'\\''") + "'" for p in parts]
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
           "-i", str(lst), "-c", "copy", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 拼接配音失败：{proc.stderr[:400]}")


def _swap_in(tmp: Path, path: Path, *, log=None) -> None:
    """把临时文件换成正式文件；被别的程序占用时退化成原位覆盖。

    Windows 上剪映正开着 `voice.wav` 时 `Path.replace` 会报 WinError 5。
    变速前后时长不同，原位覆盖会留下旧文件的尾巴，所以这里**必须**换成成功，
    覆盖只在前者失败时兜底（同一目录、同一卷，正常情况不会走到）。
    """
    try:
        tmp.replace(path)
        return
    except PermissionError:
        pass
    with open(tmp, "rb") as src, open(path, "r+b") as dst:
        dst.seek(0)
        shutil.copyfileobj(src, dst, 1 << 20)
        dst.truncate()
    try:
        tmp.unlink()
    except OSError:
        pass
    if log:
        log(f"[voice] {path.name} 被其他程序占用，改为原位覆盖（内容一致）")


def _atempo(src: Path, dst: Path, speed: float, ffmpeg: str) -> None:
    """改语速、不动音高（ffmpeg atempo）。speed>1 变快、<1 变慢。

    atempo 单次只保证 0.5~2.0，超出就串联；配置范围 0.5~2.0 一般只走一级。
    """
    chain: list[float] = []
    rest = float(speed)
    while rest > 2.0:
        chain.append(2.0)
        rest /= 2.0
    while rest < 0.5:
        chain.append(0.5)
        rest /= 0.5
    chain.append(rest)
    af = ",".join(f"atempo={x:.4f}" for x in chain)
    proc = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(src),
                           "-filter:a", af, "-c:a", "pcm_s16le", str(dst)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 变速失败：{proc.stderr[:300]}")


def _normalize_loudness(src: Path, dst: Path, ffmpeg: str, target: float,
                        *, true_peak: float = -1.5, force: bool = False) -> dict:
    """响度归一化：量出当前 LUFS，做整体线性增益，再用限幅器兜住峰值。

    不用 loudnorm 落地，是因为它会把 wav 写成 WAVE_FORMAT_EXTENSIBLE（65534），
    项目里到处是 `wave.open()`，读不了这种文件。配音动态本来就很平（LRA 3~4 LU），
    线性增益 + alimiter 足够了，也保住了原来的起伏。
    """
    probe = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-i", str(src),
         "-af", f"loudnorm=I={target}:TP={true_peak}:print_format=json",
         "-f", "null", "-"], capture_output=True, text=True)
    err = probe.stderr or ""
    s, e = err.rfind("{"), err.rfind("}")
    if probe.returncode != 0 or s < 0 or e <= s:
        raise RuntimeError(f"响度测量失败：{err[-300:]}")
    m = json.loads(err[s:e + 1])
    cur_i, cur_tp = float(m["input_i"]), float(m["input_tp"])
    gain = target - cur_i
    if abs(gain) < 0.5 and not force:
        # 已经贴在目标上（典型场景：对已经归一化过的工程再跑一次 S2）。
        # 原样复制、不叠第二层限幅——限幅削掉的瞬态是永久损失，能不削就不削。
        shutil.copyfile(src, dst)
        return {"in_I": cur_i, "in_TP": cur_tp, "gain_db": 0.0,
                "in_LRA": float(m["input_lra"]), "target": float(target),
                "skipped": True}
    lim = 10 ** (true_peak / 20)          # alimiter 的 limit 是线性幅度
    af = f"volume={gain:.2f}dB,alimiter=limit={lim:.4f}:level=disabled"
    run = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(src),
                          "-af", af, "-c:a", "pcm_s16le", str(dst)],
                         capture_output=True, text=True)
    if run.returncode != 0:
        raise RuntimeError(f"响度归一化失败：{run.stderr[:300]}")
    return {"in_I": cur_i, "in_TP": cur_tp, "gain_db": round(gain, 2),
            "in_LRA": float(m["input_lra"]), "target": float(target)}


# 静音判定：IndexTTS 输出的空白是「真零」（实测峰值 6/32768 ≈ -74 dBFS），
# -50 dBFS 足够严，又不会把换气声/气口尾音当成静音剪掉。
SILENCE_DB = -50.0


def _tts_leaks(text: str, asr_text: str, min_run: int = 12) -> list[str]:
    """找「这段文字整段没被念出来」的地方。

    IndexTTS 在长块上偶发跳句（本片 300 字块里漏过整整 31 字），而语速、总时长
    都看不出异常——只有把音频识别回来跟原文比对才暴露。判据用「连续 ≥min_run
    个字对不上」：识别错字是零散分布的，不会连续十几个字全丢，所以这个规则
    几乎不会误报。
    """
    from difflib import SequenceMatcher
    S = [c for c in text if voice_cues.KEEP.match(c)]
    A = [c for c in asr_text if voice_cues.KEEP.match(c)]
    if not S:
        return []
    if not A:
        return ["".join(S)]
    sm = SequenceMatcher(None, S, A, autojunk=False)
    return ["".join(S[i1:i2]) for tag, i1, i2, _j1, _j2 in sm.get_opcodes()
            if tag == "delete" and i2 - i1 >= min_run]


def _head_tail_silence(path: Path, *, threshold_db: float = SILENCE_DB,
                       hop_s: float = 0.01, window_s: float = 3.0) -> tuple[float, float]:
    """量一段 wav 开头 / 结尾各有多少秒静音。只扫头尾各 window_s，够用且快。

    为什么要量：每一片 TTS 输出自带 0.22~0.30s 头静音 + 0.23~0.45s 尾静音，
    直接拼会把这些空白全带上——块间硬生生多出 0.6~0.7s 死静音，切得越细
    停顿越密，听感就是「一句一句往外蹦」。
    """
    with wave.open(str(path)) as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        total = w.getnframes() / float(sr or 1)
        n = int(min(total, window_s) * sr)
        head_raw = w.readframes(n)
        tail_start = max(0, w.getnframes() - n)
        w.setpos(tail_start)
        tail_raw = w.readframes(n)

    if sw != 2:                     # 只处理 16bit PCM（IndexTTS 固定输出这个）
        return 0.0, 0.0

    def frames_db(raw: bytes) -> list[float]:
        a = array.array("h")
        a.frombytes(raw)
        if ch > 1:
            a = array.array("h", a[::ch])
        hop = max(1, int(sr * hop_s))
        out = []
        for i in range(len(a) // hop):
            seg = a[i * hop:(i + 1) * hop]
            peak = max((abs(x) for x in seg), default=0) / 32768.0
            out.append(20 * math.log10(peak) if peak > 0 else -120.0)
        return out

    def lead_silence(db: list[float]) -> float:
        k = 0
        for v in db:
            if v > threshold_db:
                break
            k += 1
        return k * hop_s

    head = lead_silence(frames_db(head_raw))
    tail = lead_silence(frames_db(tail_raw)[::-1])
    # 整片都是静音（异常情况）就别裁，交给上层报错
    if head + tail >= total - 0.05:
        return 0.0, 0.0
    return round(head, 3), round(tail, 3)


# 裁静音时两端各留一点余量：留太多等于没裁，留 0 会把字头的气声/尾音的余韵切掉。
TRIM_HEAD_PAD = 0.03
TRIM_TAIL_PAD = 0.05


def _trim_part(src: Path, dst: Path, ffmpeg: str, *,
               head_pad: float = TRIM_HEAD_PAD, tail_pad: float = TRIM_TAIL_PAD) -> float:
    """裁掉一片音频的头尾静音，只留 head_pad / tail_pad 的余量。返回裁后时长。"""
    head, tail = _head_tail_silence(src)
    with wave.open(str(src)) as w:
        total = w.getnframes() / float(w.getframerate() or 1)
    if head <= 0.001 and tail <= 0.001:
        shutil.copy2(src, dst)
        return round(total, 3)

    start = max(0.0, head - head_pad)
    end = min(total, total - max(0.0, tail - tail_pad))
    if end - start < 0.05:                       # 极短片段：不裁，避免裁没
        shutil.copy2(src, dst)
        return round(total, 3)
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(src),
           "-af", f"atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS",
           "-c:a", "pcm_s16le", str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 裁静音失败：{proc.stderr[:300]}")
    return round(end - start, 3)


# ── 块尾孤立脉冲（IndexTTS 收尾伪影）──────────────────────────────────
# 形态固定：语音自然收尾 → 几十毫秒真静音（峰值个位数）→ 突然冲到
# 3000~14000 → 立刻归零。人耳听作短促的"咔"，比削掉半个字更刺耳。
# 实测（2026-11-21，4 个工程 / 2 个音色 / 5 份配音）：
#   · 全部落在 voice_parts 分块的**最后 40ms**，是声码器在 padding 帧上的
#     边界振铃，与文本、音色、推理模式都无关；
#   · 换配音人照样出现，换块大小只会改变出现次数（块越少、总量越少）；
#   · 不处理的话，918 字一集约 3 处。
# ⚠ PULSE_MIN_PEAK 比的是**峰值**（帧内 max|x|），不是 RMS。曾误用 RMS 当门限：
#   峰 1439 的轻脉冲 RMS 只有 419，直接被 1000 的门限跳过，用户仍听得见那声"咔"
#   （2026-11-21 整集复听复发，2:15.6 / 2:54.8 两处）。改判峰值后归零。
PULSE_MIN_PEAK = 700.0    # 峰值门限 ≈ -33dBFS
PULSE_MAX_WIDTH = 0.09    # 爆发最宽 90ms；正常音节 150~300ms
PULSE_QUIET = 200.0       # 前后背景 RMS 中位数上限 ≈ -44dBFS。判别力的主力是
                          # PULSE_RATIO（实测真脉冲 75~20000 倍、字的起音 0.07 倍），
                          # 这一条只用来挡"底噪本来就脏"的录音；设 60 会漏掉底噪
                          # 60~160 的 44.1kHz 素材（老年国保版实测漏 2/5）。
PULSE_RATIO = 6.0         # 峰值还须超过前后背景中位数 6 倍（相对突增兜底）
PULSE_PRE = 0.020         # 清除窗口左扩
PULSE_POST = 0.030        # 右扩
PULSE_RAMP = 0.004        # 窗口两端线性过渡，避免切出新台阶


def _find_pulses(path: Path) -> list[tuple[float, float, float]]:
    """找出音频里的孤立瞬态脉冲，返回 [(起点秒, 宽度秒, 峰值)]。

    五道判据全中才算，缺一不可：
      1. 爆发宽度 ≤ PULSE_MAX_WIDTH；
      2. **峰值** > PULSE_MIN_PEAK（注意是峰值，不是 RMS，详见常量注释）；
      3. 前 60~140ms 的 RMS 中位数 ≤ PULSE_QUIET（必须是真静音）；
      4. 后 60~200ms 的 RMS 中位数 ≤ PULSE_QUIET（越界按静音算）；
      5. 峰值 > 前/后背景中位数 × PULSE_RATIO。

    第 3、4 条是核心：真脉冲"前面静、爆完就停"，而字的起音"爆完继续有声"。
    只用相对比值会放过静音里的轻脉冲（背景接近 0 时 max(x,1) 让比值失去意义），
    所以加了绝对静音门限。
    """
    with wave.open(str(path)) as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2 or not sr or not ch:
        return []
    a = array.array("h")
    a.frombytes(raw)
    hop = int(sr * 0.005) * ch
    if hop <= ch or len(a) < hop * 40:
        return []
    # 帧长取整后必须回算真实秒数：44.1kHz 下 int(44100*0.005)=220（真值 220.5），
    # 直接按 0.005 计时每帧差 0.23%，到 274 秒处会累积出 0.5 秒的定位偏差。
    dt = hop / float(sr * ch)
    n = len(a) // hop
    r: list[float] = []      # 每帧 RMS：只用来判断背景静不静
    p: list[float] = []      # 每帧峰值：用来判断爆发够不够强
    for i in range(n):
        seg = a[i * hop:(i + 1) * hop]
        r.append(math.sqrt(sum(x * x for x in seg) / len(seg)))
        p.append(max(abs(x) for x in seg))

    def med(lo: int, hi: int) -> float:
        lo, hi = max(0, lo), min(n, hi)
        if hi <= lo:
            return 0.0
        vals = sorted(r[lo:hi])
        return vals[len(vals) // 2]

    b0, b1 = int(0.14 / dt), int(0.06 / dt)   # 前 60~140ms：紧邻脉冲的那段必须静
    f0, f1 = int(0.06 / dt), int(0.20 / dt)   # 后 60~200ms
    hits: list[tuple[float, float, float]] = []
    i = 0
    while i < n:
        if p[i] < PULSE_MIN_PEAK:
            i += 1
            continue
        thr = p[i] * 0.2
        j = i
        while j < n and p[j] > thr:
            j += 1
        pk = max(p[i:j])
        pi = i + p[i:j].index(pk)
        width = (j - i) * dt
        before, after = med(pi - b0, pi - b1), med(pi + f0, pi + f1)
        if (width <= PULSE_MAX_WIDTH
                and before <= PULSE_QUIET and after <= PULSE_QUIET
                and pk > max(before, 1.0) * PULSE_RATIO
                and pk > max(after, 1.0) * PULSE_RATIO):
            hits.append((i * dt, width, pk))
        i = max(j, i + 1)
    return hits


def _kill_pulses(path: Path) -> int:
    """把块尾脉冲的清零窗口原地写回，返回清除处数。

    只置零、不删帧：时长保持不变，所以 `part_durs`、`voice_track.json` 的
    start_s/end_s、以及 S3 的字幕轴全都不受影响——这也是这里不裁切的原因。
    窗口内本来就是瞬态本身加两侧静音，清零后前后都是静音，听不出接缝。
    """
    hits = _find_pulses(path)
    if not hits:
        return 0
    wins: list[list[float]] = []
    for t, width, _ in hits:
        lo, hi = max(0.0, t - PULSE_PRE), t + width + PULSE_POST
        if wins and lo - wins[-1][1] < 0.06:      # 相邻命中合并，不拆成两个窗
            wins[-1][1] = max(wins[-1][1], hi)
        else:
            wins.append([lo, hi])
    with wave.open(str(path)) as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        params = w.getparams()
        if sw != 2:
            return 0
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    ramp = max(1, int(sr * PULSE_RAMP)) * ch
    for lo, hi in wins:
        s = max(0, int(lo * sr) * ch)
        e = min(len(a), int(hi * sr) * ch)
        for k in range(s, e):
            a[k] = 0
        for k in range(max(0, s - ramp), s):
            a[k] = int(a[k] * (s - k) / ramp)
        for k in range(e, min(len(a), e + ramp)):
            a[k] = int(a[k] * (1.0 - (k - e) / ramp))
    tmp = path.with_name(path.stem + ".pulsefix.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(a.tobytes())
    tmp.replace(path)
    return len(wins)


def _ffprobe_of(ffmpeg: str) -> str:
    """同目录下的 ffprobe；找不到就退回 PATH 里的 ffprobe。"""
    p = Path(ffmpeg).with_name("ffprobe.exe" if ffmpeg.lower().endswith(".exe") else "ffprobe")
    return str(p) if p.is_file() else "ffprobe"


def _ffprobe_of(ffmpeg: str) -> str:
    """同目录下的 ffprobe；找不到就退回 PATH 里的 ffprobe。"""
    p = Path(ffmpeg).with_name("ffprobe.exe" if ffmpeg.lower().endswith(".exe") else "ffprobe")
    return str(p) if p.is_file() else "ffprobe"


def _para_gap_in_text(script: str, pos: list[int], b: int, a: int) -> bool:
    """第 b 个计时字符之后、第 a 个计时字符之前，原文里有没有换行。

    换行不是计时字符（`KEEP` 只收汉字/字母/数字），所以没进 pos，只能回原文
    下标区间去看。b/a 是**计时字符序号**，pos[b-1] 是前一段最后一个真字符的原文下标。
    """
    if b <= 0 or a <= 0 or a > len(pos) or b > len(pos):
        return False
    return "\n" in script[pos[b - 1] + 1: pos[a]]


def _part_spans(script: str, spans: list[list[int]], split: str,
                chunk_chars: int) -> tuple[list[list[int]], list[str]]:
    """决定「一次 TTS 请求合成哪几段文字」，并给每段标结尾类型。

    whole    → 整篇一次（IndexTTS 内部按句自动分段）
    chunk    → 按**句末**累加到约 chunk_chars 字一块（默认；长文稿最稳，失败可重试单块）
    sentence → 一句一次（时间轴直接来自片段长度，不依赖 ASR，但语气最断）

    chunk 的边界必须落在句号上：IndexTTS 一次请求内部会连贯地读这一段，
    块与块之间由我们插静音。若按字幕 cue（会在逗号处断）切块，就会在一句话
    中间插 0.35 秒停顿，听感非常不自然。

    返回的 kinds 只有 `para` / `sent` 两种，给 `_gap_after` 决定段后停顿多长：
    **段落边界无条件断块**（哪怕这一块才 20 字也要断），否则跨段的话会被模型
    一口气连读，段与段之间那口长换气就永远出不来。
    """
    if split == "whole" or not spans:
        return [[0, len(voice_cues.kept_positions(script))]], ["sent"]
    if split == "sentence":
        parts = [list(s) for s in spans]
        pos = voice_cues.kept_positions(script)
        kinds = ["para" if (i + 1 < len(parts)
                            and _para_gap_in_text(script, pos, parts[i][1], parts[i + 1][0]))
                 else "sent" for i in range(len(parts))]
        return parts, kinds

    limit = max(20, chunk_chars)
    units: list[list[int]] = []
    for a, b in voice_cues.sentence_spans(script):
        if b - a > limit:                       # 单句就超上限：只能在逗号处再切
            units.extend(voice_cues.split_long(script, a, b, limit))
        else:
            units.append([a, b])

    pos = voice_cues.kept_positions(script)
    parts: list[list[int]] = []
    kinds: list[str] = []
    cur: list[int] | None = None
    for a, b in units:
        if cur is None:
            cur = [a, b]
        elif _para_gap_in_text(script, pos, cur[1], a):
            parts.append(cur)                   # 段落边界：先收掉当前块，不往后累加
            kinds.append("para")
            cur = [a, b]
        elif b - cur[0] <= limit:
            cur[1] = b
        else:
            parts.append(cur)
            kinds.append("sent")
            cur = [a, b]
    if cur:
        parts.append(cur)
        kinds.append("sent")
    return parts, kinds


def _plan_parts(script: str, spans: list[list[int]], split: str,
                chunk_chars: int, clause_chars: int) -> tuple[list[list[int]], list[str]]:
    """合成段 + 每段结尾类型（决定段后停顿多长）。"""
    if split == "clause":
        parts, kinds = voice_cues.clause_spans(script, clause_chars)
        return parts, list(kinds)
    return _part_spans(script, spans, split, chunk_chars)


def _gap_after(kind: str, gap_sent: float, gap_clause: float,
               gap_para: float = 0.0) -> float:
    """段后停顿：句内标点短、句末长、段落边界最长。段落不同，听感全靠这个区别。"""
    if kind == "para":
        return gap_para
    return gap_clause if kind == "soft" else gap_sent


def probe_voice(text: str, out: Path, voice_cfg: dict | None = None) -> dict:
    """用当前音色合成一小段，给「试听」用（不写工程、不改 state）。

    选配音人是要用耳朵定的：几百字的参考音频听不出成片效果，
    但把第一句真合成出来就能听出音色、语速、断句是否像解说。
    `tts_split=clause` 时**走和正式合成同一条路**（切呼吸单元 → 裁头尾静音
    → 按标点插停顿），否则试听会好听、成片却断句乱。
    """
    cfg = load_raw()
    vcfg = voice_cfg if voice_cfg is not None else cfg["voice"]
    tts = vcfg.get("indextts") or cfg["voice"]["indextts"]
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    split = str(vcfg.get("tts_split") or "chunk").strip().lower()

    def _finish(n_parts: int) -> dict:
        """按有效语速收尾。试听必须和成片同一个倍率 —— 否则男声 ×1.1 的工程
        试听是原速，人听着觉得「不拖」，跑完成片才发现快了一档，白配一遍。"""
        spd = effective_speed(vcfg)
        if abs(spd - 1.0) > 0.001 and out.is_file():
            tmp_sp = out.with_name(out.stem + ".speed.wav")
            _atempo(out, tmp_sp, spd, cfg["ffmpeg"]["exe"])
            _swap_in(tmp_sp, out)
        return {"path": str(out), "bytes": out.stat().st_size, "parts": n_parts,
                "duration_s": probe_duration(out, cfg["ffmpeg"]["probe"]),
                "speed": spd}

    if split != "clause":
        _indextts_call(text, out, tts)
        return _finish(1)

    ffmpeg = cfg["ffmpeg"]["exe"]
    gap_sent = max(0.0, float(vcfg.get("tts_gap_s") or 0.0))
    gap_clause = max(0.0, float(vcfg.get("tts_gap_clause_s") or 0.0))
    parts, kinds = voice_cues.clause_spans(text, int(vcfg.get("tts_clause_chars") or 18))
    workdir = out.parent / "_probe_parts"
    workdir.mkdir(parents=True, exist_ok=True)
    seq: list[Path] = []
    total = 0.0
    for i, (a, b) in enumerate(parts):
        raw = workdir / f"{i:03d}.wav"
        _indextts_call(voice_cues.slice_text(text, a, b).strip(), raw, tts)
        piece = _trim_part(raw, workdir / f"{i:03d}_t.wav", ffmpeg)
        seq.append(workdir / f"{i:03d}_t.wav")
        total += piece
        if i < len(parts) - 1:
            g = _gap_after(kinds[i], gap_sent, gap_clause)
            if g > 0:
                sr, ch = _wav_info(raw, cfg["ffmpeg"]["probe"])
                seq.append(_make_silence(workdir / f"_g{i}.wav", g, sr, ch, ffmpeg))
                total += g
    if len(seq) == 1:
        shutil.copy2(seq[0], out)
    else:
        _concat_wavs(seq, out, ffmpeg, workdir)
    for f in workdir.glob("*"):
        try:
            f.unlink()
        except Exception:
            pass
    try:
        workdir.rmdir()
    except OSError:
        pass
    return _finish(len(parts))


# ----------------------------------------------------------- 口径：哪条来源要 FunASR
#
# 三种配音来源对 FunASR 的依赖不是「有/无」两态：只有 IndexTTS 克隆会用到，而且
# 只有 chunk / whole 切块才会用到。界面（S2 下拉标记、提示行）和 CLI 体检都调
# `funasr_need()`，别在别处另写一套说法——否则一处写「不需要」、程序却去连
# 7860，就是最烦人的那种不一致。
SOURCE_LABELS: dict[str, str] = {
    "jianying": "剪映草稿（读配音 + 字幕 + 时间轴）",
    "indextts": "IndexTTS 克隆（按 script.txt 合成，自动补 srt）",
    "existing": "工程内已有配音（existing）",
}


def funasr_need(mode: str, voice_cfg: dict | None = None) -> dict:
    """这套配音设置会不会调 FunASR、调来干什么。

    判定与 ``run()`` 的分支、``_synthesize_audio()`` 的 ``qa_on``、
    ``_srt_for_audio()`` 的 split 分支**逐条对应**（改那三处要同步改这里）：

    * ``jianying`` —— 不调。``_jianying_run()`` 只读草稿 JSON，字幕时间轴直接
      从草稿来，与 ASR 无关。
    * ``existing`` —— 不调。只把 ``voice.existing_path`` 复制进工程；srt 要么沿用
      工程内已有 ``voice.srt``，要么由 ``voice.srt_path`` 指定后复制。
    * ``indextts`` —— 看切块方式：``chunk`` / ``whole`` 会调（漏读质检 + 字幕对轴，
      各自受 ``tts_leak_check`` / ``srt_from_asr`` 控制）；``clause`` / ``sentence``
      不调，每段时长是合成完实测的，时间轴不必再对轴。

    返回 ``{"needs", "label", "uses", "why", "degrade", "mode", "split"}``。
    ``needs`` 为真时 ``degrade`` 写清「服务没起会退成什么样」——它是**软依赖**：
    缺了 S2 照样跑完，只少两道保险。
    """
    mode = str(mode or "existing").strip().lower()
    vc = voice_cfg or {}
    split = str(vc.get("tts_split") or "chunk").strip().lower()
    if split not in ("whole", "chunk", "sentence", "clause"):
        split = "chunk"

    uses: list[dict] = []
    if mode == "indextts" and split in ("chunk", "whole"):
        if bool(vc.get("tts_leak_check", True)):
            uses.append({"key": "qa", "label": "漏读质检",
                         "why": "每块合成完听一遍，整段文字没念出来就地重合成（最多 3 次）"})
        if bool(vc.get("srt_from_asr", True)):
            uses.append({"key": "srt", "label": "字幕对轴",
                         "why": "拿逐字时间对齐回 script.txt，生成 voice.srt 给 S3 用"})

    if uses:
        why = ""
        degrade = ("会跳过漏读质检，字幕退成「块锚定」"
                   "（块边界用拼接实测时刻，块内按字数插值）")
    elif mode == "jianying":
        why = "字幕与时间轴直接来自剪映草稿，全程只读，不经过 ASR"
        degrade = ""
    elif mode == "existing":
        why = ("只复制工程内已有音频；字幕沿用工程内 voice.srt，"
               "或由 voice.srt_path 指定后复制——都不经过 ASR")
        degrade = ""
    else:                                   # indextts + clause / sentence
        why = (f"切块方式是 {split} 逐段合成，每段时长是合成完实测的，时间轴不必对轴；"
               "漏读质检也只对 chunk / whole 开")
        degrade = ""
    return {"mode": mode, "split": split, "needs": bool(uses),
            "label": "需要 FunASR" if uses else "不需要 FunASR",
            "uses": uses, "why": why, "degrade": degrade}


def funasr_uses_text(info: dict) -> str:
    """把 ``funasr_need()`` 的结果压成一行给界面用：需要则列用途，不需要则给理由。"""
    if info["needs"]:
        return " + ".join(u["label"] for u in info["uses"])
    return info["why"]


def plan_parts(script: str, voice_cfg: dict,
               spans: list[list[int]] | None = None) -> list[list[int]]:
    """一次请求合成哪几段。--dry-run 体检、真合成共用这一处口径，
    避免界面说 21 块、实际发 22 次这种对不上。

    `spans` 是已经算好的 cue 跨度（字幕条数也要它），传进来就不重复切一遍。
    """
    split = str(voice_cfg.get("tts_split") or "chunk").strip().lower()
    if split not in ("whole", "chunk", "sentence", "clause"):
        split = "chunk"
    if spans is None:
        # clause / whole 根本不看 cue 跨度（clause 自己按呼吸单元切、whole 整篇一次），
        # 这里再切一遍 cue 纯属白算 —— 6211 字要多花几十毫秒。
        spans = ([] if split in ("clause", "whole")
                 else voice_cues.split_cues(script,
                                            int(voice_cfg.get("cue_max_chars") or 14),
                                            int(voice_cfg.get("cue_min_chars") or 6)))
    parts, _ = _plan_parts(script, spans, split,
                           int(voice_cfg.get("tts_chunk_chars") or 300),
                           int(voice_cfg.get("tts_clause_chars") or 18))
    return parts


# ---------------------------------------------------------------- 配音分段清单
#
# IndexTTS 是「整篇」合成，以前每块 wav 拼完就删，于是「第 47 段那个字念错了」
# 只能整篇重跑（40 分钟）。现在块留在工程里，配一份 voice_track.json 记下
# 段号 / 字符区间 / 文本 / 时长 / 在整段音频里的起止秒。有了它才能：
#   · 只重配某一段（redo_part）
#   · 改了台词只重配改到的那几段（按文本 hash 复用，重跑 S2 也是增量的）
#   · 界面上给出「配音段落表」，人话对齐编号
#
# 清单是**事实**不是缓存：段号一旦发给用户（界面 / CLI）就不能随便变，
# 所以重排时按文本 hash 尽量让同一句话留在同一段。

PARTS_DIR = "voice_parts"


def track_path(project: Project) -> Path:
    return project.root / "voice_track.json"


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def voice_fingerprint(voice: dict) -> dict:
    """决定「旧块还能不能复用」的一组参数。

    参考音频（音色）、推理模式、分句上限、beams 任一变了，合成结果就不是同一条
    声音，必须整篇重来。段间停顿 / 响度是**拼接期**参数，不进指纹：它们只影响
    拼装，不影响已经合成好的块。
    """
    tts = voice.get("indextts") or {}
    ref = str(tts.get("reference_audio") or "").strip()
    st = Path(ref).stat() if ref and Path(ref).is_file() else None
    return {
        "split": str(voice.get("tts_split") or "chunk"),
        "chunk_chars": int(voice.get("tts_chunk_chars") or 300),
        "clause_chars": int(voice.get("tts_clause_chars") or 18),
        "trim": bool(voice.get("tts_trim_silence", True)),
        "ref": ref,
        "ref_size": int(st.st_size) if st else 0,
        "ref_mtime": int(st.st_mtime) if st else 0,
        "infer_mode": str(tts.get("infer_mode") or ""),
        "bucket": tts.get("sentences_bucket_max_size"),
        "beams": tts.get("num_beams"),
        "tokens": tts.get("max_text_tokens_per_sentence"),
        # 采样参数动过 = 合成结果不是同一条声音，旧块必须作废。
        # 漏了这三项的话，改完 temperature 重跑会命中磁盘复用，听上去「参数没生效」。
        "temperature": tts.get("temperature"),
        "top_p": tts.get("top_p"),
        "top_k": tts.get("top_k"),
    }


def load_track(project: Project) -> dict | None:
    """读分段清单；不存在或读坏了都返回 None（当「没有清单」处理，不阻断 S2）。"""
    p = track_path(project)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data.get("parts"), list) else None


def _save_track(project: Project, track: dict) -> Path:
    p = track_path(project)
    p.write_text(json.dumps(track, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


# 句间停顿里的「克隆底噪」：IndexTTS 做零样本克隆时，会把参考音频的房间低频
# 一起学过去，漏在每一处停顿里（实测 rms 100~130，即 -50~-48 dBFS，能量集中在
# 60~120 Hz）。而最软的真语音帧也有 400 以上（p20 = 404），两者之间有清晰空档，
# 所以用「幅度门限」而不是滤波器——语音基频同样低到 90~120 Hz，高通会把嗓子削薄。
#
# 2026-11-19 放宽：净化参考音频后，残留下来的嗡声更轻（rms 150~220），却因为
# 段内有几帧超过旧退出阈值（380）而被判成「不是停顿」，于是越干净的配音反而越
# 漏过去。退出阈值提到 550 并允许最短 0.10 s，才能把这类轻残留一起收掉；整轨
# 实测静音比例 16.8% → 18.0%，多出来的 1.2% 全部在 -35 dBFS 以下。
PAUSE_ENTER_RMS = 300       # 低于它算进入停顿（约 -41 dBFS）
PAUSE_EXIT_RMS = 550        # 高于它算离开（滞回，避免在气口尾音上来回抖）
PAUSE_MIN_S = 0.10          # 再短的不算停顿，免得啃到字头的气声
PAUSE_RAMP_S = 0.008        # 两端余弦过渡，长度够压掉台阶又不留可听残响


def _rms16(buf: bytes) -> int:
    """一小段 16bit PCM 的 rms（交织多声道也照算，只用来判有没有声）。"""
    if _audioop is not None:
        return _audioop.rms(buf, 2)
    a = array.array("h")
    a.frombytes(buf)
    if not a:
        return 0
    return int(math.sqrt(sum(x * x for x in a) / len(a)))


def _pause_runs(env: list[int], hop_s: float, *,
                enter: int = PAUSE_ENTER_RMS, exit_: int = PAUSE_EXIT_RMS,
                min_s: float = PAUSE_MIN_S) -> list[tuple[int, int]]:
    """滞回找「静音段」的帧区间，返回 [(起帧, 止帧))。

    进入用低门限、退出用高门限：一段停顿里偶尔有个 300 的小起伏不该被切成两半；
    退出后再往回退到最后一个仍低于 enter 的帧，保证被静音的帧都在 -42 dBFS 以下。
    """
    runs: list[tuple[int, int]] = []
    min_frames = max(1, int(round(min_s / hop_s)))
    in_quiet, start = False, 0
    for k, r in enumerate(env):
        if not in_quiet:
            if r < enter:
                in_quiet, start = True, k
        elif r > exit_:
            end = k
            while end > start and env[end - 1] >= enter:
                end -= 1
            if end - start >= min_frames:
                runs.append((start, end))
            in_quiet = False
    if in_quiet:
        end = len(env)
        while end > start and env[end - 1] >= enter:
            end -= 1
        if end - start >= min_frames:
            runs.append((start, end))
    return runs


def mute_pauses(path: Path, *, log=None, keep_original: bool = False) -> dict:
    """把停顿段里的残留噪声静音，**时长一个样本都不变**。

    只压幅度、不挪时间轴，所以 S3/S4/S5 已经算好的时间全部有效；改完重导一次
    草稿即可。判据见 PAUSE_* 常量，实测口径：噪声 -50 dB、最软语音 -38 dB。
    """
    log = log or (lambda msg: print(msg, flush=True))
    with wave.open(str(path)) as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = bytearray(w.readframes(n))
    if sw != 2:
        log(f"[voice] 停顿降噪跳过：{path.name} 不是 16bit PCM（{sw*8}bit）")
        return {"skipped": True}

    hop = max(1, int(round(sr * 0.01)))
    block = hop * ch * 2                       # 每帧字节数
    env = [_rms16(bytes(raw[i:i + block])) for i in range(0, len(raw) - block + 1, block)]
    runs = _pause_runs(env, hop / sr)
    if not runs:
        log("[voice] 停顿降噪：没找到可静音的停顿，未改动")
        return {"skipped": False, "runs": 0, "muted_s": 0.0}

    ramp = max(1, int(sr * PAUSE_RAMP_S))
    muted = 0
    for s, e in runs:
        p0, p1 = s * hop * ch, min(n, e * hop * ch)
        muted += p1 - p0
        span = p1 - p0
        r = min(ramp, span // 2)
        for i in range(r):
            g = 0.5 + 0.5 * math.cos(math.pi * (i + 1) / r)   # 1 → 0
            for c in (0, 1):
                off = (p0 + i) * 2 if c == 0 else (p1 - 1 - i) * 2
                v = int.from_bytes(raw[off:off + 2], "little", signed=True)
                raw[off:off + 2] = int(v * g).to_bytes(2, "little", signed=True)
        raw[(p0 + r) * 2:(p1 - r) * 2] = bytes((p1 - p0 - 2 * r) * 2)

    if keep_original:
        bak = path.with_name(path.stem + ".preclean" + path.suffix)
        if not bak.exists():
            shutil.copy2(path, bak)
    tmp = path.with_name(path.stem + ".clean" + path.suffix)
    with wave.open(str(tmp), "wb") as o:
        o.setnchannels(ch)
        o.setsampwidth(sw)
        o.setframerate(sr)
        o.writeframes(bytes(raw))
    with wave.open(str(tmp)) as chk:
        if chk.getnframes() != n:              # 保命：时长变了就别替换
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"停顿降噪后时长变了（{chk.getnframes()} ≠ {n}），已放弃")
    try:
        tmp.replace(path)
    except PermissionError:
        # Windows 上常见：剪映还开着这个 wav，改名被拒（WinError 5）。
        # 长度一字节没变，原位覆盖是安全的写法。
        with open(tmp, "rb") as src, open(path, "r+b") as dst:
            dst.seek(0)
            shutil.copyfileobj(src, dst, 1 << 20)
            dst.truncate()
        try:
            tmp.unlink()
        except OSError:
            pass
        log(f"[voice] {path.name} 被其他程序占用，改为原位覆盖（内容一致）")

    secs = muted / float(sr * ch)
    log(f"[voice] 停顿降噪：静音 {len(runs)} 段共 {secs:.1f}s"
        f"（占 {100.0 * muted / max(n * ch, 1):.1f}%），时长不变 {n/sr:.2f}s")
    return {"skipped": False, "runs": len(runs), "muted_s": round(secs, 2),
            "duration_s": round(n / sr, 3)}


def _concat_and_normalize(files: list[Path], gaps: list[float], out: Path,
                          cfg: dict, log=print,
                          tmpdir: Path | None = None) -> float:
    """按 gaps 把各段 wav 拼成整段，依次变速 / 停顿降噪 / 响度归一化。

    `tmpdir` 只放拼接用的静音块和 concat.txt，别丢在工程根目录里。
    返回实际用的语速（1.0 = 原速），调用方拿它把分段时长换算到成片时间轴。
    """
    voice = cfg["voice"]
    ffmpeg = cfg["ffmpeg"]["exe"]
    ffprobe = cfg["ffmpeg"]["probe"]
    tmpdir = tmpdir or out.parent
    if len(files) == 1:
        shutil.copy2(files[0], out)
    else:
        sr, ch = _wav_info(files[0], ffprobe)
        # 同服务、同参数合成出来必然同格式；万一不同（换模型/换推理模式），
        # -c copy 会拼出一段放不出来的音频，宁可在这里停。
        for p in files[1:]:
            if _wav_info(p, ffprobe) != (sr, ch):
                raise RuntimeError(
                    f"各合成块音频参数不一致（{p.name} 与 {files[0].name} 的采样率/声道不同），"
                    "无法无损拼接。检查 IndexTTS 是否中途换了模型或推理模式")
        seq: list[Path] = []
        cache: dict[float, Path] = {}
        tmp: list[Path] = []
        for i, p in enumerate(files):
            if i:
                g = gaps[i - 1]
                if g > 0:
                    if g not in cache:
                        f = tmpdir / f"_gap{g:.2f}.wav"
                        cache[g] = _make_silence(f, g, sr, ch, ffmpeg)
                        tmp.append(f)
                    seq.append(cache[g])
            seq.append(p)
        try:
            _concat_wavs(seq, out, ffmpeg, tmpdir)
        finally:
            for f in tmp + [tmpdir / "concat.txt"]:
                try:
                    f.unlink()
                except OSError:
                    pass

    # 语速：整段拼好后一次性变速（音高不变）。放在停顿降噪之前——变速会把停顿
    # 一起压短，先变再判停顿，10ms 门限才对得上新的时间轴。分块不动，所以改语速
    # 只需重拼、不需要重合成（51 块仍按文本复用）。
    speed = effective_speed(voice)
    if abs(speed - 1.0) > 0.001:
        before = probe_duration(out, ffprobe)
        sped = out.with_name(out.stem + ".speed.wav")
        try:
            _atempo(out, sped, speed, ffmpeg)
            _swap_in(sped, out, log=log)
        except Exception as exc:
            raise RuntimeError(
                f"语速 ×{speed:g} 处理失败（{type(exc).__name__}: {exc}）；"
                "分块都在 voice_parts 里，修好后重跑 S2 只需重拼") from exc
        finally:
            try:
                if sped.exists():
                    sped.unlink()
            except OSError:
                pass
        after = probe_duration(out, ffprobe)
        log(f"[voice] 语速 ×{speed:g}：{before:.1f}s → {after:.1f}s"
            f"（{100.0 * after / before:.1f}%，音高不变）")

    # 停顿降噪：先把句间停顿里的克隆底噪抹掉，再做响度归一化（顺序不能反——
    # 归一化会整体加 5~6 dB，噪声一起被抬上去，门限就不好定了）。
    if bool(voice.get("tts_mute_pauses", True)):
        try:
            mute_pauses(out, log=log)
        except Exception as exc:            # 宁可留点底噪，也别让 S2 整段失败
            log(f"[voice] 停顿降噪失败（{type(exc).__name__}: {exc}），保留原样")

    # 响度归一化：IndexTTS 原始输出普遍偏轻（本片实测 -21.4 LUFS，比 YouTube 的
    # 归一化基准 -14 低 7.4 dB，听感就是「声音太小」）。
    # 取值语义：缺键 / null → 默认 -16；显式 0 才是关闭；要别的档就写数字。
    # 不能用 `or 0.0` —— 那会把 null 也压成 0，等于悄悄关掉（2026-11-23 修）。
    raw_target = voice.get("loudness_target", None)
    target = -16.0 if raw_target is None else float(raw_target)
    if target:
        norm = out.with_name(out.stem + ".norm.wav")
        try:
            got = _normalize_loudness(out, norm, ffmpeg, target)
            norm.replace(out)
            if got.get("skipped"):
                log(f"[voice] 响度已达标（{got['in_I']:.1f} LUFS，目标 {target:.0f}），"
                    f"跳过归一化，原样保留")
            else:
                log(f"[voice] 响度归一化：{got['in_I']:.1f} → {target:.0f} LUFS"
                    f"（{got['gain_db']:+.1f} dB，原峰值 {got['in_TP']:.1f} dBFS，"
                    f"LRA {got['in_LRA']:.1f}）"
                    f"；剪映里配音轨音量保持 100%，不用再手工拉")
        except Exception as exc:
            log(f"[voice] 响度归一化失败（{type(exc).__name__}: {exc}），保留原音量")
            try:
                if norm.exists():
                    norm.unlink()
            except BaseException:
                pass
    else:
        log("[voice] 响度归一化已关闭（voice.loudness_target = 0）")
    return speed


def _synthesize_audio(project: Project, script: str, out: Path, cfg: dict,
                      spans: list[list[int]], *, log=print,
                      progress=None, force: set[int] | None = None,
                      cancel=None) -> dict:
    """把 script.txt 变成整段 voice.wav，同时落一份可回溯的分段清单。

    **增量合成**：上一次的 voice_track.json 若指纹相同，文本没变的段直接复用
    wav，不重新请求 IndexTTS。所以「改了第 12 段一句台词再跑 S2」只花那一段的
    时间，不是 40 分钟。`force` 里的段号强制重合成（单段重配就是靠它）。

    `cancel` 是停止钩子：每一段开始前问一次，命中就带着
    `cancelled=True` 返回——不拼整篇、不写清单，已合成好的分块留在磁盘上。

    返回里的 part_spans / part_durs / part_gaps 是字幕对轴的依据
    （clause / sentence 模式直接拿它算时间，不需要 ASR）。
    """
    voice = cfg["voice"]
    tts = voice["indextts"]
    ffmpeg = cfg["ffmpeg"]["exe"]
    ffprobe = cfg["ffmpeg"]["probe"]
    split = str(voice.get("tts_split") or "chunk").strip().lower()
    if split not in ("whole", "chunk", "sentence", "clause"):
        split = "chunk"
    gap = max(0.0, float(voice.get("tts_gap_s") or 0.0))
    gap_clause = max(0.0, float(voice.get("tts_gap_clause_s") or 0.0))
    # 段落级长换气。两层来源：
    #   ① 稿子里有换行 → kinds 里有 "para"，段落边界给 gap_para；
    #   ② 稿子是一整行（现在这种洗稿稿子就是这样）→ 按块序号兜底，每 para_every 块一次。
    # 兜底那层不是「代替段落」，是把呼吸节奏先造出来：80 字一块约 24 秒，
    # 2 块一次 ≈ 48 秒，和成片样本的「每 40~60 秒一次长换气」对得上。
    gap_para = max(0.0, float(voice.get("tts_gap_para_s") or 0.0))
    para_every = int(voice.get("tts_gap_para_every") or 0)
    chunk_chars = int(voice.get("tts_chunk_chars") or 300)
    do_trim = bool(voice.get("tts_trim_silence", True))

    pos = voice_cues.kept_positions(script)
    parts, kinds = _plan_parts(script, spans, split, chunk_chars,
                               int(voice.get("tts_clause_chars") or 18))
    workdir = project.root / PARTS_DIR
    workdir.mkdir(parents=True, exist_ok=True)

    # 旧清单只在「指纹一致」时用来复用。指纹不一致（换了音色/推理模式/切块方式）
    # 一律当成全新的，旧块从磁盘清掉，免得留着几百 MB 没人用的音频。
    fp = voice_fingerprint(voice)
    prev = load_track(project)
    reusable: dict[str, str] = {}
    if prev and prev.get("fp") == fp:
        for pp in prev["parts"]:
            name = str(pp.get("file") or "")
            if pp.get("hash") and name and (workdir / name).is_file():
                # 同一句话出现多次时保留第一个；内容一样，复用哪个都行
                reusable.setdefault(pp["hash"], name)
    else:
        prev = None
    force = set(int(x) for x in (force or ()))
    same_fp = prev is not None

    if prev is None:
        for old in list(workdir.glob("*.wav")):
            try:
                old.unlink()
            except Exception:      # 清不掉就留着，不能因此中断合成
                pass

    files: list[Path] = []
    durs: list[float] = []
    gaps: list[float] = []
    texts = [voice_cues.slice_text(script, a, b, pos).strip() for a, b in parts]
    total = len(parts)
    # 合成质检：每块合成完先让 FunASR 听一遍，整段文字没念出来就重生成。
    # 服务没起就跳过（不因为质检不可用而阻断合成）。复用的块不再质检：
    # 它上次已经过了一遍，重听只会白等。
    qa_on = bool(voice.get("tts_leak_check", True)) and split in ("chunk", "whole")
    qa_ok = False
    if qa_on:
        from . import asr as _asr
        qa_ok = bool(_health((voice.get("asr") or {}).get("host", "127.0.0.1"),
                             (voice.get("asr") or {}).get("port", 7860), "/health"))
        if not qa_ok:
            log("[voice] FunASR 不在线，跳过漏读质检")
    leaks_all: list[str] = []
    reused = 0
    for i, (a, b) in enumerate(parts, 1):
        text = texts[i - 1]
        p = workdir / f"{i:04d}.wav"
        if i >= total:
            g = 0.0
        elif kinds[i - 1] == "para":
            g = _gap_after("para", gap, gap_clause, gap_para)
        elif para_every > 0 and i % para_every == 0:
            # 稿子没有段落标记时的兜底节奏。段落边界优先，绝不会和上一行同时命中
            # （kinds 是 para 就走上面那支），所以不会叠出 2 倍长停顿。
            g = gap_para
        else:
            g = _gap_after(kinds[i - 1], gap, gap_clause, gap_para)
        if cancel is not None and cancel():
            log(f"[voice] ⏹ 已停止：合成到第 {i}/{total} 段就停了"
                + ("（已合成的分块重跑时会按文本复用）" if same_fp else
                   "（换过音色时旧分块已在本次开头清空，重跑会从头合成）"))
            return {"cancelled": True, "done": len(files), "total": total,
                    "parts": len(files), "part_durs": durs,
                    "part_spans": [list(x) for x in parts[:len(files)]],
                    "part_gaps": gaps, "part_kinds": kinds[:len(files)],
                    "reused": reused, "workdir": str(workdir)}
        if progress:
            progress(i - 1, total, f"IndexTTS 合成 {i}/{total}")

        # ① 能复用就复用：同一句原文上次已经合成过，块还在磁盘上。
        src_name = reusable.get(_text_hash(text))
        if i not in force and src_name:
            src = workdir / src_name
            if src != p:
                shutil.copy2(src, p)
            files.append(p)
            durs.append(round(probe_duration(p, ffprobe), 3))
            gaps.append(g)
            reused += 1
            log(f"[voice] 复用 {i}/{total}（文本未变，跳过合成）")
            continue

        # ② 真要合成：先写 .raw.wav，裁完头尾静音再落到 0001.wav，
        #    这样 0001.wav 永远是可直接拼接的成品，单段重配也只替换它。
        log(f"[voice] 合成 {i}/{total}（{b - a} 字）…")
        raw = workdir / f"{i:04d}.raw.wav"
        # 单块失败不该整篇重来：IndexTTS 是串行队列，长文稿跑 20 分钟，
        # 429/超时/偶发 CUDA 抖动都很常见，给两次退避重试。
        for attempt in range(1, 4):
            try:
                _indextts_call(text, raw, tts)
                if qa_ok:
                    from . import asr as _asr
                    heard = _asr.transcribe(raw, {**(voice.get("asr") or {}),
                                                  "ffmpeg": ffmpeg})["text"]
                    leaks = _tts_leaks(text, heard)
                    if leaks:
                        n_leak = sum(len(x) for x in leaks)
                        if attempt < 3:
                            log(f"[voice]   第 {i} 块漏读 {n_leak} 字"
                                f"「{leaks[0][:18]}…」，重新生成（第 {attempt} 次）")
                            continue
                        log(f"[voice]   第 {i} 块重试 3 次仍漏读 {n_leak} 字，保留并在结果里告警")
                        leaks_all.append(f"第 {i} 块漏读 {n_leak} 字：{leaks[0][:20]}")
                break
            except Exception as exc:
                if attempt == 3:
                    raise RuntimeError(
                        f"IndexTTS 第 {i}/{total} 块连续失败（{type(exc).__name__}: {exc}）；"
                        f"已完成的块留在 {workdir}，修好服务后重跑会复用它们、从第 {i} 块继续") from exc
                wait = 2 * attempt
                log(f"[voice]   第 {i} 块失败（{type(exc).__name__}: {exc}），{wait}s 后重试")
                time.sleep(wait)
        # 每片自带 0.22~0.30s 头静音 + 0.23~0.45s 尾静音，不裁就拼进成片：
        # 块间会凭空多出半秒多死静音（切得越细越明显），所以先裁再拼。
        if do_trim and len(parts) > 1:
            durs.append(_trim_part(raw, p, ffmpeg))
        else:
            shutil.move(str(raw), str(p))
            durs.append(probe_duration(p, ffprobe))
        try:
            raw.unlink()
        except OSError:
            pass
        files.append(p)
        gaps.append(g)

    # 块尾脉冲清理：必须在 _concat_and_normalize 之前——那里会做 atempo，
    # 变速会把 40ms 的瞬态拉宽变形，判据里的「宽度 ≤ 90ms」和定位都会失准。
    # 放在循环外而不是循环内，是为了把「复用」路径的分块也覆盖到（复用块
    # 上次可能还没清过）。不改时长，所以 durs / 分段清单 / 字幕轴都不用重算。
    pulses_fixed = 0
    if voice.get("tts_pulse_guard", True):
        for f in files:
            try:
                pulses_fixed += _kill_pulses(f)
            except Exception as exc:   # 单块失败不该拖垮整篇配音
                log(f"[voice] 脉冲清理跳过 {f.name}（{type(exc).__name__}: {exc}）")
        if pulses_fixed:
            log(f"[voice] 清除块尾脉冲 {pulses_fixed} 处（置零，时长不变）")

    speed = _concat_and_normalize(files, gaps, out, cfg, log=log, tmpdir=workdir)
    if abs(speed - 1.0) > 0.001:
        # 分块时长是「合成时原速」的，成片已变速：换算到新时间轴，分段清单与
        # clause/sentence 模式算出的字幕时间才对得上音频（1.1 倍 → 都除以 1.1）。
        durs = [d / speed for d in durs]
        gaps = [g / speed for g in gaps]
        gap /= speed
        gap_clause /= speed

    if progress:
        progress(total, total, "配音合成完成")
    n_soft = sum(1 for k in kinds[:-1] if k == "soft")
    log(f"[voice] 合成完成：{total} 段（复用 {reused} 段、新合成 {total - reused} 段）、"
        f"{sum(durs):.1f}s 语音、段间停顿 {gap}s（句内 {gap_clause}s×{n_soft}）"
        + ("，已裁头尾静音" if do_trim and total > 1 else "")
        + (f"，语速 ×{speed:g}" if abs(speed - 1.0) > 0.001 else ""))

    # 段数变少时清掉多余的块：工程里不该一直躺着没人引用的音频
    keep = {f"{i:04d}.wav" for i in range(1, total + 1)}
    for f in list(workdir.glob("*.wav")):
        if f.name not in keep:
            try:
                f.unlink()
            except OSError:
                pass

    _save_track(project, _track_doc(voice, fp, split, parts, kinds, texts,
                                   durs, gaps, gap, gap_clause, do_trim, out))

    return {"split": split, "parts": len(files), "part_durs": durs,
            "part_spans": [list(p) for p in parts],
            "part_gaps": gaps, "part_kinds": kinds,
            "leaks": leaks_all, "reused": reused,
            "speed": speed,
            "pulses_fixed": pulses_fixed,
            "gap_s": gap if len(files) > 1 else 0.0,
            "gap_clause_s": gap_clause,
            "trimmed": bool(do_trim and len(files) > 1),
            "workdir": str(workdir),
            "track": str(track_path(project))}


def _track_doc(voice: dict, fp: dict, split: str, parts: list[list[int]],
               kinds: list[str], texts: list[str], durs: list[float],
               gaps: list[float], gap: float, gap_clause: float,
               do_trim: bool, out: Path) -> dict:
    """把「刚合成完的这一版」写成清单文档（段号 / 区间 / 文本 / 起止秒）。"""
    rows = []
    at = 0.0
    for i, (a, b) in enumerate(parts):
        rows.append({
            "i": i + 1, "a": a, "b": b, "chars": b - a, "text": texts[i],
            "hash": _text_hash(texts[i]), "dur": round(float(durs[i]), 3),
            "gap_after": round(float(gaps[i]), 3), "kind": kinds[i],
            "file": f"{i + 1:04d}.wav",
            "start_s": round(at, 3), "end_s": round(at + float(durs[i]), 3),
        })
        at += float(durs[i]) + float(gaps[i])
    tts = voice.get("indextts") or {}
    ref = str(tts.get("reference_audio") or "")
    return {
        "version": 1,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "split": split, "fp": fp,
        "gap_s": gap, "gap_clause_s": gap_clause,
        "trimmed": bool(do_trim),
        "speed": round(effective_speed(voice), 3),
        "duration": round(at, 3),
        "chars": sum(r["chars"] for r in rows),
        "voice": {"ref": ref, "name": Path(ref).stem if ref else "",
                  "infer_mode": str(tts.get("infer_mode") or "")},
        "parts": rows,
    }


def _srt_from_block_asr(project: Project, script: str, cfg: dict,
                        spans: list[list[int]], synth: dict, duration: float,
                        log=print) -> tuple[list[dict], dict]:
    """逐块 ASR 对轴：块内逐字时间来自识别，块起点用拼接时的实测边界。

    为什么不整段识别：FunASR 在半小时级音频上匹配率会掉到六成（本片 1806s
    实测 57.7%），而同一段音频切成 22 块逐块识别能回到九成以上——它适合
    一分钟以内的输入。块边界本来就是我们自己拼的时候算出来的，正好当硬锚点，
    长音频的时间漂移就被彻底截断在每块内部。
    """
    from . import asr
    voice = cfg["voice"]
    ffmpeg = cfg["ffmpeg"]["exe"]
    asr_cfg = {**(voice.get("asr") or {}), "ffmpeg": ffmpeg}
    blocks = synth.get("part_spans") or []
    bdurs = synth.get("part_durs") or []
    gaps = synth.get("part_gaps") or []
    if not blocks or len(blocks) != len(bdurs):
        raise ValueError("缺少分块信息，无法逐块对轴")
    pos = voice_cues.kept_positions(script)
    n = len(pos)

    edges, t = [], 0.0
    for i, ((a, b), d) in enumerate(zip(blocks, bdurs)):
        edges.append((t, t + float(d), a, b))
        t += float(d) + (float(gaps[i]) if i < len(gaps) else 0.0)

    times: list[tuple[float, float] | None] = [None] * n
    workdir = project.root / "voice_asr"
    workdir.mkdir(parents=True, exist_ok=True)
    rates: list[float] = []
    for i, (s0, e0, a, b) in enumerate(edges, 1):
        cut = workdir / f"{i:03d}.wav"
        subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-ss", f"{s0:.3f}",
             "-t", f"{max(0.2, e0 - s0):.3f}", "-i", str(project.voice),
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(cut)],
            check=True, capture_output=True)
        got = asr.transcribe(cut, {**asr_cfg, "sent_sr": 16000})
        text = voice_cues.slice_text(script, a, b, pos).strip()
        ai = voice_cues.align_to_audio(got["chars"], text, min_match=0.0,
                                      total_s=e0 - s0)
        tb = ai["times"]
        if len(tb) != b - a:
            log(f"[voice]   块 {i}/{len(edges)} 字符数不符"
                f"（对齐 {len(tb)} vs 原文 {b - a}），该块退回字数插值")
            continue
        for k, (ss, ee) in enumerate(tb):
            times[a + k] = (round(ss + s0, 3), round(ee + s0, 3))
        rates.append(float(ai["match_rate"]))
        log(f"[voice]   块 {i}/{len(edges)} 对轴 {ai['match_rate'] * 100:.0f}%")

    # 少数块没对上（ASR 返回字数异常）：用前后已知时间线性补齐，时间轴不能有洞
    k = 0
    while k < n:
        if times[k] is not None:
            k += 1
            continue
        j = k
        while j < n and times[j] is None:
            j += 1
        if k == 0 and j >= n:
            raise RuntimeError("逐块对轴全部失败")
        left = times[k - 1][1] if k > 0 else times[j][0]
        right = times[j][0] if j < n else left + 0.25 * (j - k)
        step = (right - left) / max(1, j - k)
        for m in range(k, j):
            times[m] = (round(left + step * (m - k), 3),
                        round(left + step * (m - k + 1), 3))
        k = j

    shutil.rmtree(workdir, ignore_errors=True)
    cues = voice_cues.cues_from_times(script, spans, times, duration)
    avg = sum(rates) / len(rates) if rates else 0.0
    return cues, {"blocks": len(edges), "block_match_avg": round(avg, 4),
                  "block_match_min": round(min(rates), 4) if rates else 0.0}


def _srt_from_slices(project: Project, script: str, cfg: dict,
                     spans: list[list[int]], duration: float,
                     log=print) -> tuple[list[dict], dict]:
    """按固定窗口切片识别：**每片起点是硬锚点，片内误差不跨片累积**。

    为什么必须切片（2026-11-17 实测，《尸女》1926s）：
    同一条 voice.wav，整段一次性喂 FunASR，逐字时间在片头 0 → 中段 −6s →
    片尾 0 之间乱漂（文字照样 95% 对得上，但「第几秒」全偏了，字幕平均提前
    2.5 秒上屏）；切成 60 秒分别识别，与剪映「识别字幕」的结果只差 0.24 秒，
    97.8% 的字在 1 秒内；切 30 秒更稳（|误差|>1s 的字 0~6%，60 秒时 9~18%）。
    paraformer 擅长一分钟以内的输入，长音频的 VAD 分段
    拼接才是漂移来源——所以把「切」这件事我们自己做了，片起点由切片决定，
    不依赖模型给的分段偏移。

    与 `_srt_from_block_asr` 的区别：那条要 TTS 的分块信息（part_durs），
    只能在刚合成完的同一个进程里用；这条**只读 voice.wav**，所以能给几天前
    合成的工程重新对轴（`resync_srt`）。
    """
    from . import asr
    voice = cfg["voice"]
    ffmpeg = cfg["ffmpeg"]["exe"]
    asr_cfg = {**(voice.get("asr") or {}), "ffmpeg": ffmpeg}
    win = max(10.0, float(voice.get("asr_slice_s") or 30.0))
    total = float(duration or 0.0)
    if total <= 0:
        raise ValueError("没有配音时长，无法分片对轴")

    workdir = project.root / "voice_asr"
    workdir.mkdir(parents=True, exist_ok=True)
    n = max(1, int(math.ceil(total / win)))
    chars: list[dict] = []
    for i in range(n):
        t0 = i * win
        if t0 >= total - 0.05:
            break
        seg = min(win, total - t0)
        cut = workdir / f"slice_{i + 1:03d}.wav"
        subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-ss", f"{t0:.3f}", "-t", f"{seg:.3f}",
             "-i", str(project.voice), "-ar", "16000", "-ac", "1",
             "-c:a", "pcm_s16le", str(cut)],
            check=True, capture_output=True)
        got = asr.transcribe(cut, {**asr_cfg, "sent_sr": 16000})
        for c in got.get("chars") or []:
            chars.append({"ch": c["ch"],
                          "start_s": round(float(c["start_s"]) + t0, 3),
                          "end_s": round(float(c["end_s"]) + t0, 3)})
        log(f"[voice]   分片 {i + 1}/{n}：{t0:.0f}–{t0 + seg:.0f}s，"
            f"{len(got.get('chars') or [])} 字")
    shutil.rmtree(workdir, ignore_errors=True)
    if not chars:
        raise RuntimeError("分片识别没有返回任何字符时间")

    ai = voice_cues.align_to_audio(
        chars, script, min_match=float(asr_cfg.get("min_match", 0.85)), total_s=total)
    if not ai["ok"]:
        raise ValueError(
            f"分片对轴只对上 {ai['match_rate'] * 100:.1f}% 的字"
            f"（低于 {asr_cfg.get('min_match', 0.85) * 100:.0f}%）")
    cues = voice_cues.cues_from_times(script, spans, ai["times"], total)
    log(f"[voice] 分片对轴完成：{n} 片，匹配率 {ai['match_rate'] * 100:.1f}%"
        f"（{ai['chars']} 字 vs ASR {ai['asr_chars']} 字）")
    return cues, {"slices": n, "slice_s": win,
                  "match_rate": ai["match_rate"], "asr_chars": ai["asr_chars"]}


def _srt_for_audio(project: Project, script: str, cfg: dict,
                   spans: list[list[int]], *, duration: float,
                   synth: dict, log=print) -> tuple[dict | None, list[str]]:
    """配音已就位后补 voice.srt。六种来源，按可靠性从高到低：

      clause       细粒度（按呼吸单元）合成 —— 时间直接来自每段音频，不需要 ASR
      sentence     逐句合成 —— 同上
      asr-slice    分片识别（默认）—— 每片起点是硬锚点，片内 ASR 误差 ±0.3s
      asr-block    逐块识别 —— 块边界用拼接实测时刻，依赖 TTS 分块信息
      block-map    分块合成 —— 块边界实测，块内按字数插值
      asr          **整段识别 —— 长音频时间戳会漂（本片 −6s），只当兜底**
      proportional 最后的兜底 —— 语义边界对，时间整篇按字数比例分（会累积漂移）

    返回 (srt_info, warnings)。srt_info 为 None 表示这次没生成（下游退回均匀切）。
    """
    voice = cfg["voice"]
    warnings: list[str] = []
    split = synth.get("split") or "chunk"
    part_durs = synth.get("part_durs") or []
    gap = float(synth.get("gap_s") or 0.0)

    if split == "clause":
        # 细粒度合成的时间是「片段实测 + 我们插的停顿」，比 ASR 还准，不必再对轴。
        parts = synth.get("part_spans") or spans
        cues = voice_cues.cues_from_parts(
            script, parts, part_durs,
            kinds=synth.get("part_kinds"), gaps=synth.get("part_gaps"),
            cue_max_chars=int(voice.get("cue_max_chars") or 14),
            cue_min_chars=int(voice.get("cue_min_chars") or 6),
            total_s=duration)
        source, extra = "clause", {"split": "clause"}
    elif split == "sentence":
        cues = voice_cues.cues_from_layout(
            script, spans, part_durs, total_s=duration, gap_s=gap, apply_gap=True)
        source, extra = "sentence", {"split": "sentence"}
    else:
        asr_cfg = voice.get("asr") or {}
        blocks = synth.get("part_spans") or []
        block_durs = synth.get("part_durs") or []
        cues, source, extra = None, "", {}
        if bool(voice.get("srt_from_asr", True)):
            mode = str(voice.get("srt_asr_mode") or "slice").lower()
            # 先试谁、失败了退到谁：分片最稳（片起点是硬锚点），整段只当最后的兜底。
            order = {"slice": ["slice", "block", "whole"],
                     "block": ["block", "whole"]}.get(mode, ["whole"])
            # 服务没起就别三步各超时一次：先探一下，直接退块锚定。
            if not _health(asr_cfg.get("host", "127.0.0.1"),
                           asr_cfg.get("port", 7860)):
                warnings.append("FunASR 不在线，字幕退回「块锚定」"
                                "（块边界是拼接实测时刻，块内按字数插值）")
                order = []
            for step in order:
                if step == "slice" and cues is None:
                    log(f"[voice] 分片 ASR 对轴（每片 {voice.get('asr_slice_s') or 30}s，"
                        "片起点是硬锚点）…")
                    try:
                        cues, extra = _srt_from_slices(
                            project, script, cfg, spans, duration, log)
                        source = "asr-slice"
                    except Exception as exc:
                        warnings.append(f"分片对轴失败（{type(exc).__name__}: {exc}），"
                                        "改逐块 / 整段对轴")
                elif step == "block" and cues is None and \
                        blocks and len(blocks) == len(block_durs):
                    log(f"[voice] 逐块 ASR 对轴（{len(blocks)} 块，块边界用实测）…")
                    try:
                        cues, extra = _srt_from_block_asr(
                            project, script, cfg, spans, synth, duration, log)
                        source = "asr-block"
                        log(f"[voice] 逐块对轴完成：平均匹配率 "
                            f"{extra['block_match_avg'] * 100:.1f}%"
                            f"（最低块 {extra['block_match_min'] * 100:.1f}%）")
                    except Exception as exc:
                        warnings.append(
                            f"逐块对轴失败（{type(exc).__name__}: {exc}），改整段对轴")
                elif step == "whole" and cues is None:
                    try:
                        from . import asr
                        log("[voice] 调 FunASR 整段对轴（长音频时间戳会漂，仅兜底）…")
                        got = asr.transcribe(project.voice,
                                             {**asr_cfg, "ffmpeg": cfg["ffmpeg"]["exe"]})
                        ai = voice_cues.align_to_audio(
                            got["chars"], script,
                            min_match=float(asr_cfg.get("min_match", 0.85)),
                            total_s=duration)
                        warnings.extend(got.get("warnings") or [])
                        if ai["ok"]:
                            cues = voice_cues.cues_from_times(script, spans, ai["times"], duration)
                            source = "asr"
                            extra = {"match_rate": ai["match_rate"], "asr_chars": ai["chars"]}
                            log(f"[voice] 对轴成功：匹配率 {ai['match_rate'] * 100:.1f}%"
                                f"（{ai['chars']} 字 vs ASR {ai['asr_chars']} 字）")
                        else:
                            warnings.append(
                                f"FunASR 只对上 {ai['match_rate'] * 100:.1f}% 的字"
                                f"（低于 {asr_cfg.get('min_match', 0.85) * 100:.0f}%），"
                                "改按块锚定分时（块边界实测，块内按字数插值）")
                    except Exception as exc:
                        warnings.append(f"FunASR 对轴失败（{type(exc).__name__}: {exc}），"
                                        "改按块锚定分时")

        # ASR 不可用时的兜底：块边界是拼接时算出来的实测时刻，精确到毫秒；
        # 块内按字数线性插值，误差不会跨块累积（远好于整篇按字数比例）。
        if cues is None and bool(voice.get("srt_from_blocks", True)) and blocks and \
                len(blocks) == len(block_durs):
            cues = voice_cues.cues_from_block_map(
                script, spans, blocks, block_durs,
                synth.get("part_gaps"), duration)
            source = "block-map"
            extra = {"split": split, "blocks": len(blocks)}
            log(f"[voice] 字幕按块锚定：{len(blocks)} 块边界实测，块内按字数插值")

        if cues is None:
            durs = voice_cues.proportional_durations(spans, duration)
            cues = voice_cues.cues_from_layout(script, spans, durs, total_s=duration,
                                              gap_s=0.0, apply_gap=False)
            source = "proportional"

    info = voice_cues.verify(cues, script)   # 与 S3 同一条硬校验，不通过直接抛
    voice_cues.write_srt(cues, project.voice_srt)
    srt_info = {
        "path": str(project.voice_srt), "cue_count": info["cue_count"],
        "zh_chars": info["zh_chars"], "start_s": info["start_s"], "end_s": info["end_s"],
        "source": (f"IndexTTS + FunASR 分片对轴（{extra.get('slices', 0)} 片，"
                   f"匹配率 {extra.get('match_rate', 0) * 100:.1f}%）")
                  if source == "asr-slice" else
                  (f"IndexTTS + FunASR 逐块对轴（平均匹配率 "
                   f"{extra.get('block_match_avg', 0) * 100:.1f}%）")
                  if source == "asr-block" else
                  (f"IndexTTS + FunASR 整段对轴（匹配率 "
                   f"{extra.get('match_rate', 0) * 100:.1f}%）")
                  if source == "asr" else
                  ("IndexTTS 按呼吸单元合成（时间来自每段音频）" if source == "clause"
                   else "IndexTTS 逐句合成（时间来自每段音频）" if source == "sentence"
                   else "字幕按块锚定（块边界实测，块内字数插值）" if source == "block-map"
                   else "按字数比例分时（ASR 不可用）"),
        "source_kind": source, **extra,
    }
    # 收尾核对：字幕末时间与音频总长的差，超过 1 秒要人看一眼
    if duration and abs(duration - info["end_s"]) > 1.0:
        warnings.append(
            f"字幕末时间 {info['end_s']}s 与配音总长 {duration}s 相差 "
            f"{abs(duration - info['end_s']):.1f}s，建议试听/核对片尾")
    return srt_info, [w for w in warnings if w]


def _jianying_run(project: Project, cfg: dict, draft_name: str, script: str,
                  *, dry_run: bool) -> dict:
    """读剪映草稿取配音/字幕/时间轴。不合成、不复制素材、不改草稿。"""
    from . import jianying_draft as jd
    from . import srt as srt_mod

    root_txt = str((cfg.get("jianying") or {}).get("draft_root") or "").strip()
    root = Path(root_txt) if root_txt else jd.detect_draft_root()
    if root is None:
        raise FileNotFoundError(
            "没配剪映草稿目录，也自动找不到。到「设置」点『自动识别剪映草稿目录』，"
            "或手动选到 ...\\JianyingPro\\User Data\\Projects\\com.lveditor.draft")
    if not draft_name:
        raise ValueError(
            "voice.mode=jianying 时必须指定草稿名（配置 voice.draft_name，"
            "或命令行 --draft）")

    draft_dir = jd.resolve_draft(root, draft_name)
    dr = jd.read_draft(draft_dir)

    if dry_run:
        # 只读不写：把草稿里量到的东西原样报出来，方便先确认选对了草稿
        _need = funasr_need("jianying", cfg.get("voice") or {})
        return {"mode": "jianying", "dry_run": True, "draft": dr["name"],
                "draft_path": dr["path"], "duration_s": dr["duration_s"],
                "segment_count": dr["stats"]["segment_count"],
                "srt": None, "warnings": dr["warnings"],
                "funasr": {"needs": _need["needs"], "label": _need["label"],
                           "split": _need["split"],
                           "uses": [u["label"] for u in _need["uses"]],
                           "why": _need["why"]}}

    # 先写成 voice.srt 再校验：align_to_script 要吃文件内容，
    # 但一旦对不上必须把这份 srt 删掉，绝不能留错位时间轴给 S3。
    # 这里 repair=False：配音刚合成，对不上就是真漏读/读岔，不能靠改字幕蒙过去
    # （改完字幕和声音就永久对不上了，正是「音字不一致」的来源）。
    srt_path = jd.write_srt(dr, project.voice_srt)
    try:
        cues = srt_mod.parse_srt(srt_path)
        info = srt_mod.align_to_script(cues, script, repair=False)
    except Exception:
        try:
            srt_path.unlink()
        except OSError:
            pass
        raise

    srt_info = {"path": str(project.voice_srt), "cue_count": info["cue_count"],
                "zh_chars": info["zh_total"], "start_s": info["start_s"],
                "end_s": info["end_s"], "source": f"剪映草稿：{dr['path']}"}

    payload = jd.to_voice_json(dr)
    payload["script_zh_chars"] = info["zh_total"]
    project.voice_json.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    project.mark("voice", mode="jianying", duration_s=dr["duration_s"], has_audio=True,
                 audio_source="jianying",
                 draft={"name": dr["name"], "path": dr["path"],
                        "segments": dr["stats"]["segment_count"],
                        "canvas": dr["canvas"], "fps": dr["fps"]},
                 srt=srt_info, warnings=dr["warnings"])
    return {"mode": "jianying", "duration_s": dr["duration_s"], "has_audio": True,
            "audio": "", "audio_source": "jianying",
            "draft": dr["name"], "draft_path": dr["path"],
            "segment_count": dr["stats"]["segment_count"],
            "missing_audio": dr["stats"]["missing_audio"],
            "srt": srt_info, "voice_json": str(project.voice_json),
            "warnings": dr["warnings"]}


def _reject_section_leaks(project: Project, script: str, *, force: bool) -> None:
    """S2 前置硬闸：稿子里还夹着「第N拍/章」这类标题就拒绝配音（2026-11-24）。

    起因：《房本上的名字》按「拍」分节的 markdown 稿，S1 归一化漏掉了
    `## 第一拍`，标题被念了 33 秒、还切进了字幕——等 S2 跑完 50 分钟才发现，
    返工要重配 15 段再重拼，代价极高。同类问题应该在**开口之前**拦住。

    判定用 `polish.section_marks(strict=True)`：只认「句首 + 紧跟分隔符」的，
    正文里「他第一回合就输了」这类说法不会误伤。确认那几个字真的是台词
    （比如人物自己数「第一拍」）时，加 `--force` 放行。
    """
    if force:
        return
    from . import polish          # 局部导入：polish 侧不依赖 voice，但别把两个大模块绑死

    hits = polish.section_marks(script, strict=True)
    if not hits:
        return
    lines = "\n".join(f"  · {mark}   ←  …{ctx}…" for mark, ctx in hits[:6])
    more = f"\n  （还有 {len(hits) - 6} 处，略）" if len(hits) > 6 else ""
    raise ValueError(
        "S2 拦下：script.txt 里还夹着小节标记，直接配音会把标题念出来、还切进字幕。\n"
        f"{lines}{more}\n"
        "  这类标记本该由 S1 归一化清掉，说明定稿是在修复前落的。重跑 S1（不花 LLM 钱）：\n"
        f"    run.bat polish {project.root.name} --original --from <原稿路径>\n"
        "  确认这些字确实是正文/台词，再在这条命令后加 --force 强行配音。")


def run(project: Project, *, dry_run: bool = False, srt_override: str = "",
        draft_override: str = "", log=None, progress=None,
        cancel=None, force: bool = False) -> dict:
    """S2 入口。

    log      日志回调（默认 print）；调用方按需传
    progress 进度回调 (done, total, label)；只有 IndexTTS 合成分块会上报
    cancel   停止钩子；命中就停下，配音与状态都不改（旧 voice.wav 原样保留）
    force    跳过「稿子还夹着小节标记」的硬闸（确认那几个字确实是台词才用）
    """
    log = log or (lambda msg: print(msg, flush=True))
    cfg = load_raw()
    voice = cfg["voice"]
    ffprobe = cfg["ffmpeg"]["probe"]
    project.require(project.script)

    script = project.script.read_text(encoding="utf-8").strip()
    _reject_section_leaks(project, script, force=force)
    mode = voice.get("mode", "existing")
    draft_name = (draft_override or str(voice.get("draft_name") or "")).strip()

    # 剪映分支的进入条件：
    #   mode=jianying，或「草稿名非空且没显式选别的模式」。
    # 后者是为了防止改了模式忘了清草稿名、S2 误走 existing 去估时长；
    # 但 mode=indextts 是用户明确选了本地克隆合成，必须优先于残留的草稿名，
    # 否则一个已删掉的旧草稿名就能把整条路卡死（报「草稿箱里没有叫 xx 的草稿」）。
    if mode == "jianying" or (draft_name and mode != "indextts"):
        return _jianying_run(project, cfg, draft_name, script, dry_run=dry_run)

    if dry_run:
        chars = len([c for c in script if "\u4e00" <= c <= "\u9fff"])
        # Phase A：去掉 chars_per_second 5.2 的旧兜底。IndexTTS 模式没有实测语速
        # 就直接报错，不要把 51 分钟估成 32 分钟——估算时长必须用实测语速。
        # 剪映 / 现成音频模式不走 TTS 合成，时长读真实音频，不用估算。
        _tts = voice.get("indextts") or {}
        _vi = voices.find_by_path(voices.list_voices(_tts),
                                  str(_tts.get("reference_audio") or ""))
        if mode == "indextts" and (not _vi or not _vi.get("speed")):
            raise ValueError(
                "该音色没有实测语速，无法估算配音时长：先跑语速实测，"
                "把实测值写进参考音频目录的 voices_speed.json，"
                "不要用 5.2 字/秒的旧兜底估算（实测只有 3.0~3.3 字/秒）。")
        est = round(chars / float(_vi["speed"]) / effective_speed(voice), 2) \
            if _vi and _vi.get("speed") else 0.0
        out = {"mode": mode, "dry_run": True, "estimated_s": est}
        if mode == "indextts":
            # 预演顺便体检：真跑之前就知道会切多少块、两个本地服务在不在
            cue_max = int(voice.get("cue_max_chars") or 14)
            cue_min = int(voice.get("cue_min_chars") or 6)
            spans = voice_cues.split_cues(script, cue_max, cue_min)
            split = str(voice.get("tts_split") or "chunk")
            tts = voice.get("indextts") or {}
            asr_cfg = voice.get("asr") or {}
            ref = str(tts.get("reference_audio") or "").strip()
            n_chars = len(voice_cues.kept_positions(script))
            vinfo = voices.find_by_path(voices.list_voices(tts), ref)
            # 音色条目的 speed 可能为空（新音色还没实测过），estimate_minutes 会回 None，
            # 不能直接 round。
            _est = voices.estimate_minutes(n_chars, vinfo["speed"]) if vinfo else None
            if _est is not None:
                # chars_per_second 是「样本 TTS 5.2 字/秒」的旧兜底，IndexTTS 实测只有
                # 3.0~3.3，用它预估会把 51 分钟说成 32 分钟（差 37%），S2 前后对不上。
                # 有实测语速就按「实测 ÷ 有效倍率」算，和 est_minutes_at_voice_speed 同源。
                out["estimated_s"] = round(
                    n_chars / float(vinfo["speed"]) / effective_speed(voice), 2)
            out.update({
                "cue_count": len(spans),
                "zh_chars": n_chars,
                "tts_split": split,
                "tts_parts": len(plan_parts(script, voice)),
                "voice_name": (vinfo["name"] if vinfo else (Path(ref).stem if ref else "")),
                "voice_speed": vinfo["speed"] if vinfo else None,
                "est_minutes_at_voice_speed": (round(_est, 1) if _est is not None else None),
                "reference_audio": ref,
                "reference_ok": bool(ref) and Path(ref).is_file(),
                "indextts_up": _health(tts.get("host", "127.0.0.1"),
                                       tts.get("port", 8081), tts.get("health_path", "/health")),
                "funasr_up": _health(asr_cfg.get("host", "127.0.0.1"),
                                     asr_cfg.get("port", 7860), "/health"),
            })
        # 体检也带一条结论：界面标「需要 / 不需要 FunASR」用的是同一个函数。
        _need = funasr_need(mode, voice)
        out["funasr"] = {"needs": _need["needs"], "label": _need["label"],
                         "split": _need["split"],
                         "uses": [u["label"] for u in _need["uses"]],
                         "why": _need["why"]}
        return out

    # 剪映字幕：先严格校验与 script.txt 逐字同稿，再复制进工程（保持自包含）。
    # S3 的 shots._plan 只读工程内这份 voice.srt，不会去碰全局配置路径。
    # repair=False：这是「导入外部字幕」的关口，差一个字就说明拿错了文件，
    # 不能顺手改掉——改完这份字幕就和那条配音永久错开。
    srt_src = Path(srt_override or voice.get("srt_path") or "")
    srt_info = None
    if srt_override or voice.get("srt_path"):
        if not srt_src.is_file():
            raise FileNotFoundError(f"配了字幕路径但文件不存在：{srt_src}")
        from . import srt as srt_mod
        cues = srt_mod.parse_srt(srt_src)
        info = srt_mod.align_to_script(cues, script, repair=False)
        shutil.copy2(srt_src, project.voice_srt)
        srt_info = {"path": str(project.voice_srt), "cue_count": info["cue_count"],
                    "zh_chars": info["zh_total"], "start_s": info["start_s"],
                    "end_s": info["end_s"], "source": str(srt_src)}

    actual = mode
    synth: dict | None = None          # 只有 IndexTTS 真合成过才非空（决定有没有分段清单）
    duration: float | None = None
    warnings: list[str] = []
    if mode == "existing":
        src = Path(voice.get("existing_path") or "")
        if not src.is_file():
            actual = "estimate"
        else:
            if src.resolve() != project.voice.resolve():
                shutil.copy2(src, project.voice)
    elif mode == "indextts":
        try:
            cue_max = int(voice.get("cue_max_chars") or 14)
            cue_min = int(voice.get("cue_min_chars") or 6)
            spans = voice_cues.split_cues(script, cue_max, cue_min)
            log(f"[voice] IndexTTS 合成：{len(spans)} 句 / "
                f"{len(voice_cues.kept_positions(script))} 字，"
                f"切块方式 {voice.get('tts_split') or 'chunk'}")
            _tts = voice.get("indextts") or {}
            _v = voices.find_by_path(voices.list_voices(_tts),
                                     str(_tts.get("reference_audio") or ""))
            log(f"[voice] 配音人：{_v['name'] if _v else Path(str(_tts.get('reference_audio') or '')).stem}"
                + (f"（实测 {_v['speed']:.2f} 字/秒）" if _v and _v.get("speed") else "")
                + f" · {_tts.get('infer_mode', '普通推理')}")
            synth = _synthesize_audio(project, script, project.voice, cfg, spans,
                                      log=log, progress=progress, cancel=cancel)
            if synth.get("cancelled"):
                # 停在这里最干净：voice.wav 没动过、清单没写、state 没改，
                # 工程里仍是上一次那版配音，跟「没跑过 S2」等价。
                log(f"[voice] ⏹ S2 已停止（{synth.get('done', 0)}/{synth.get('total', 0)} 段）："
                    "配音未更新，工程里仍是上一次的 voice.wav")
                return {"cancelled": True, "mode": "indextts",
                        "synthesized": synth.get("done", 0),
                        "parts": synth.get("parts", 0)}
            warnings.extend(synth.get("leaks") or [])
            duration = probe_duration(project.voice, ffprobe)
            try:
                srt_info, warnings = _srt_for_audio(
                    project, script, cfg, spans, duration=duration,
                    synth=synth, log=log)
            except Exception as exc:
                # 音频已换了新的，旧 srt 的时间轴必然对不上——宁可没有，也不留错位字幕
                warnings.append(f"生成 voice.srt 失败（{type(exc).__name__}: {exc}）；"
                                "已删除旧 srt，S3 将退回按字符均匀切")
                srt_info = None
                try:
                    project.voice_srt.unlink()
                except OSError:
                    pass
        except Exception as exc:  # 服务没起就退回估算，不阻断整条流水线
            log(f"[voice] IndexTTS 不可用（{type(exc).__name__}: {exc}），退回时长估算")
            warnings.append(f"IndexTTS 合成失败（{type(exc).__name__}: {exc}）；"
                            "配音未更新，时长按字数估算")
            actual = "estimate"
    else:
        actual = "estimate"

    if duration is None:
        if project.voice.is_file():
            # 工程里只要有音频就读真实时长。本次没配 existing_path、或 IndexTTS 失败退回
            # estimate 时，旧音频仍在，若改用按字数估算会把 SRT 时间轴的比较基准带偏。
            duration = probe_duration(project.voice, ffprobe)
        else:
            chars = len([c for c in script if "\u4e00" <= c <= "\u9fff"])
            # Phase A：去掉 5.2 字/秒的旧兜底。没有实测语速就直接报错，不要把
            # 51 分钟估成 32 分钟、镜数跟着少三成——估算时长必须用实测语速。
            _tts = voice.get("indextts") or {}
            _vi = voices.find_by_path(voices.list_voices(_tts),
                                      str(_tts.get("reference_audio") or ""))
            if not _vi or not _vi.get("speed"):
                raise ValueError(
                    "该音色没有实测语速，无法估算配音时长：先跑语速实测，"
                    "把实测值写进参考音频目录的 voices_speed.json，"
                    "不要用 5.2 字/秒的旧兜底估算（实测只有 3.0~3.3 字/秒）。")
            cps = float(_vi["speed"]) / effective_speed(voice)
            duration = round(chars / cps, 2)

    project.mark("voice", mode=actual, duration_s=duration,
                 has_audio=project.voice.is_file(), srt=srt_info,
                 warnings=warnings,
                 # 分段清单落盘了才有（estimate / 剪映模式没有分段）
                 **({"parts": {"count": synth["parts"],
                               "track": str(track_path(project))}}
                    if synth else {}))
    return {"mode": actual, "duration_s": duration, "has_audio": project.voice.is_file(),
            "audio": str(project.voice) if project.voice.is_file() else "",
            "srt": srt_info, "warnings": warnings}


# ---------------------------------------------------------------- 单段重配

def _find_part_span(script: str, parts: list[dict], index: int) -> tuple[int, int]:
    """在 script.txt 里定位第 index 段的原文区间（按各段文本顺序查找）。

    不拿清单里的 a/b 反推：那是「计时字符」坐标（不含标点），映射回原文字符要
    过一张 pos 表，改过字以后很容易错一位。直接用段文本按顺序 find，简单，
    且天然处理了标点归前一段的规则。
    """
    cur = 0
    for pp in parts:
        t = str(pp.get("text") or "")
        k = script.find(t, cur) if t else -1
        if k < 0:
            raise ValueError(
                f"分段清单与 script.txt 对不上了（第 {pp.get('i')} 段原文找不到）；"
                "先完整跑一次 S2 重建清单")
        if int(pp.get("i") or 0) == index:
            return k, k + len(t)
        cur = k + len(t)
    raise ValueError(f"分段清单里没有第 {index} 段")


_FP_LABELS = (
    ("infer_mode", "推理模式"),
    ("split", "切块方式"),
    ("chunk_chars", "每块字数"),
    ("clause_chars", "句内字数"),
    ("trim", "裁头尾静音"),
    ("bucket", "批处理宽度"),
    ("beams", "beams"),
    ("tokens", "句内 token 上限"),
)


def _fp_value(key: str, val) -> str:
    if key == "ref":
        return Path(str(val or "")).name or "（未设置）"
    return str(val)


def fingerprint_gap(track: dict | None, voice: dict) -> str:
    """这份分段清单还能不能「只重配一段」；不能时返回一句人话说明原因。

    判据就是 `_synthesize_audio` 的复用条件：清单里的 fp 必须和当前配置逐项相等。
    不相等（换了音色 / 推理模式 / 切块方式），或者清单是老版本压根没记 fp，复用
    就整份作废 —— 那时「重配第 1 段」其实是清掉旧块、整篇按新配置跑一遍。这个
    事实以前只有跑了几分钟后才被人发现，所以要在点之前就拦住。
    """
    old = (track or {}).get("fp") or {}
    if not old:
        return "这份分段清单是旧版本，没记合成指纹，无法确认其余段还是同一个音色"
    cur = voice_fingerprint(voice)
    if old == cur:
        return ""
    bits: list[str] = []
    if old.get("ref") != cur.get("ref"):
        bits.append(f"参考音频 {_fp_value('ref', old.get('ref'))} → "
                    f"{_fp_value('ref', cur.get('ref'))}")
    elif (old.get("ref_size"), old.get("ref_mtime")) != (cur.get("ref_size"),
                                                         cur.get("ref_mtime")):
        bits.append("参考音频文件被换过（文件名没变，但内容或时间变了）")
    for key, label in _FP_LABELS:
        if old.get(key) != cur.get(key):
            bits.append(f"{label} {_fp_value(key, old.get(key))} → "
                        f"{_fp_value(key, cur.get(key))}")
    return "；".join(bits) or "合成参数有变化"


AUDITION_DIR = ("cache", "audition")


def _prune_auditions(d: Path, keep: int = 12) -> None:
    """试听文件是纯临时产物，只留最近几条，免得 cache/ 越躺越胖。"""
    try:
        files = sorted(d.glob("*.wav"), key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[keep:]:
            f.unlink()
    except OSError:
        pass


def preview_part(project: Project, index: int, *, text: str | None = None,
                 log=print) -> dict:
    """按**当前配置**只合成这一段，落到 `cache/audition/`，用来试听新音色。

    和 redo_part 的区别是「什么都不改」：不动 `voice.wav`、不写
    `voice_track.json`、不改 `script.txt`、不动字幕。所以换音色之后可以先挑一段
    听听像不像，再决定要不要花几十分钟整篇重配 —— 不必拿整篇当试验品。
    `text` 给了就念这段文字，同样只在试听里生效、不落盘。
    """
    cfg = load_raw()
    voice_cfg = cfg["voice"]
    tts = voice_cfg.get("indextts") or {}
    ffmpeg = cfg["ffmpeg"]["exe"]
    track = load_track(project)
    if not track:
        raise ValueError("这个工程还没有配音分段清单（voice_track.json）——"
                         "先完整跑一次 S2 配音")
    parts = track["parts"]
    index = int(index)
    if not 1 <= index <= len(parts):
        raise ValueError(f"段号超出范围：1–{len(parts)}")
    src = text if text is not None else parts[index - 1].get("text")
    body = " ".join(str(src or "").split()).strip()
    if not body:
        raise ValueError("这一段没有台词，没法试听")

    ref = Path(str(tts.get("reference_audio") or ""))
    who = ref.stem or "当前音色"
    outdir = project.root.joinpath(*AUDITION_DIR)
    outdir.mkdir(parents=True, exist_ok=True)
    stamp = f"第{index:03d}段_{who}_{datetime.now():%m%d-%H%M%S}"
    out = outdir / f"{stamp}.wav"
    n = 2
    while out.exists():                      # 连点两次试听：别把上一份盖掉
        out = outdir / f"{stamp}-{n}.wav"
        n += 1
    raw = out.with_name(out.stem + ".raw.wav")
    log(f"[voice] 试听第 {index} 段：{len(body)} 字、音色 {who}（只合成这一段，"
        "不动配音 / 字幕 / 分镜）…")
    try:
        _indextts_call(body, raw, tts)
        dur = _trim_part(raw, out, ffmpeg)
    finally:
        try:
            raw.unlink()
        except OSError:
            pass
    # 试听要跟成片同一个语速：否则 1.1 倍的工程先听一句是原速，判断就错了。
    _spd = effective_speed(voice_cfg)
    if abs(_spd - 1.0) > 0.001:
        tmp_sp = out.with_name(out.stem + ".speed.wav")
        _atempo(out, tmp_sp, _spd, ffmpeg)
        _swap_in(tmp_sp, out, log=log)
        dur = probe_duration(out, cfg["ffmpeg"]["probe"])
    _prune_auditions(outdir)
    log(f"[voice] 试听文件已生成：{out.name}（{dur:.1f}s"
        + (f"，语速 ×{_spd:g}" if abs(_spd - 1.0) > 0.001 else "") + "）")
    return {"index": index, "path": str(out), "dur": round(float(dur), 3),
            "chars": len(body), "voice": who, "edited": text is not None,
            "dir": str(outdir)}


def redo_part(project: Project, index: int, *, text: str | None = None,
              allow_full: bool = False, cancel=None, log=print) -> dict:
    """只重配第 index 段；给了 `text` 就先把这句台词改掉再重配。

    **改台词会真的改 script.txt**（备份在 `cache/script_before_partfix_*.txt`），
    因为下游 S3 分镜、字幕都从这份文稿读。改完段区间会重排，但其余没变的段按
    文本 hash 复用音频 —— 改一句只花一句的合成时间，不是整篇。

    音色 / 合成参数和这份清单不一致时**默认拒绝**（`fingerprint_gap`）：那时复用
    整份作废，函数会清掉旧块、把全篇重跑一遍，跟调用者的意图相反。真要整篇换音
    请回 S2；只想听新音色用 `preview_part`。`allow_full=True` 才允许在这里全量重来。

    返回里 `next` 说明下一步该干什么：
      retime — 只是重念同一句话（时长变了），S3 点「按新字幕重算时间轴」即可，
               不花钱、不用重新出图
      s3     — 台词改了，分镜的取段文字变了，必须重跑 S3
    """
    cfg = load_raw()
    voice = cfg["voice"]
    ffprobe = cfg["ffmpeg"]["probe"]
    track = load_track(project)
    if not track:
        raise ValueError(
            "这个工程还没有配音分段清单（voice_track.json）——"
            "先完整跑一次 S2 配音，之后才能单段重配")
    parts = track["parts"]
    index = int(index)
    if not 1 <= index <= len(parts):
        raise ValueError(f"段号超出范围：1–{len(parts)}")
    # 换过音色时「只重配这一段」是做不到的：其余段的音频是旧音色，拼成一条只会
    # 一半一个声，所以合成层会清掉旧块整篇重来。以前这里闷头跑，人点的是「重配
    # 第 1 段」，等来的是 51 段（2026-11-19 用户实测）。所以先拦，并给出两条正路。
    gap = fingerprint_gap(track, voice)
    if gap and not allow_full:
        raise ValueError(
            f"这一版配音不是用当前音色合成的（{gap}）。\n"
            f"单段重配没法只改这一段：其余 {len(parts) - 1} 段是旧音色，拼起来会一半"
            f"一个声，所以程序只能清掉旧分块、把 {len(parts)} 段按新音色全跑一遍。\n"
            "· 想先听听新音色：用「只试听这一段」——只合成这一段，不动配音、字幕、分镜。\n"
            "· 确认整篇换音：回 S2 点「执行 S2 配音」。")
    if gap:
        log(f"[voice] ⚠ 音色与这份配音不一致（{gap}），按你的确认整篇重配")
    old_dur = float((project.state().get("voice") or {}).get("duration_s") or 0.0)

    script = project.script.read_text(encoding="utf-8").strip()
    text_changed = False
    if text is not None:
        new = " ".join(str(text).split()).strip()
        old = str(parts[index - 1].get("text") or "")
        # 空格多少不影响合成，只改空白/换行不算改台词
        if new and new != " ".join(old.split()):
            a, b = _find_part_span(script, parts, index)
            bak_dir = project.root / "cache"
            bak_dir.mkdir(parents=True, exist_ok=True)
            bak = bak_dir / f"script_before_partfix_{datetime.now():%Y%m%d_%H%M%S}.txt"
            shutil.copy2(project.script, bak)
            script = (script[:a] + new + script[b:]).strip()
            project.script.write_text(script, encoding="utf-8")
            text_changed = True
            log(f"[voice] 第 {index} 段台词已改（备份 {bak.name}）："
                f"「{old[:24]}」→「{new[:24]}」")

    spans = voice_cues.split_cues(script,
                                  int(voice.get("cue_max_chars") or 14),
                                  int(voice.get("cue_min_chars") or 6))
    log(f"[voice] 重配第 {index} 段（共 {len(parts)} 段）…")
    # 台词变了段号就未必还指同一句，此时不强制任何段号：文本 hash 变了自然重配
    synth = _synthesize_audio(project, script, project.voice, cfg, spans, log=log,
                             force=None if text_changed else {index}, cancel=cancel)
    if synth.get("cancelled"):
        log(f"[voice] ⏹ 重配已停止（{synth.get('done', 0)}/{synth.get('total', 0)} 段）："
            "总配音 voice.wav 没动，工程里仍是上一次那版"
            + ("；但 script.txt 里的台词已经改了，音频没跟上" if text_changed else ""))
        return {"cancelled": True, "index": index, "text_changed": text_changed,
                "synthesized": synth.get("done", 0),
                "parts": synth.get("parts", 0)}
    duration = probe_duration(project.voice, ffprobe)

    srt_info, warnings = None, []
    try:
        srt_info, warnings = _srt_for_audio(
            project, script, cfg, spans, duration=duration, synth=synth, log=log)
    except Exception as exc:
        # 音频已经换了新的，旧 srt 的时间轴必然对不上 —— 宁可没有，也不留错位字幕
        warnings = [f"生成 voice.srt 失败（{type(exc).__name__}: {exc}）；"
                    "已删除旧 srt，S3 将退回按字符均匀切"]
        try:
            project.voice_srt.unlink()
        except OSError:
            pass

    project.mark("voice", mode="indextts", duration_s=duration,
                 has_audio=project.voice.is_file(), srt=srt_info,
                 warnings=warnings,
                 parts={"count": synth["parts"], "track": str(track_path(project))})

    # 下游过期标记：只写 state，不删任何产物。人重跑时自然覆盖。
    if text_changed:
        why = f"配音第 {index} 段台词改过，分镜取段文字已过期"
        targets = ("shots", "images", "draft")
    else:
        why = f"配音第 {index} 段重新合成，时长变了，时间轴要重算"
        targets = ("shots", "draft")
    stale = [s for s in targets if project.stage_status(s) == "done"]
    for s in stale:
        project.unmark(s, reason=why)

    log(f"[voice] 第 {index} 段已重配：共 {synth['parts']} 段"
        f"（复用 {synth.get('reused', 0)} 段）、总长 {duration:.1f}s"
        + (f"（{duration - old_dur:+.1f}s）" if old_dur else ""))
    return {"index": index, "text_changed": text_changed,
            "parts": synth["parts"], "reused": synth.get("reused", 0),
            "duration_s": round(duration, 3),
            "delta_s": round(duration - old_dur, 3) if old_dur else None,
            "stale": stale, "warnings": warnings,
            "next": "s3" if text_changed else "retime"}


# ---------------------------------------------------------------- 只重算字幕

def resync_srt(project: Project, *, log=None) -> dict:
    """只重算 voice.srt：读工程里已有的 voice.wav + script.txt，**不合成、不花钱**。

    用途：配音早就合成好了，后来发现字幕时间轴不准（典型症状是字幕比声音早
    一两秒，越到中段越明显——整段 ASR 的时间戳在长音频上漂了），这时不必重跑
    二十分钟的 IndexTTS，把「对轴」这一步重放一遍就行。

    cue 粒度与对轴方式都取**当前配置**，所以改了 `cue_max_chars` /
    `srt_asr_mode` 之后跑的也是这里，不用重新配音。
    """
    log = log or (lambda msg: print(msg, flush=True))
    cfg = load_raw()
    voice = cfg["voice"]
    project.require(project.script)
    if not project.voice.is_file():
        raise FileNotFoundError(f"工程里还没有配音：{project.voice}（先跑 S2 合成）")
    script = project.script.read_text(encoding="utf-8").strip()
    duration = probe_duration(project.voice, cfg["ffmpeg"]["probe"])
    spans = voice_cues.split_cues(script, int(voice.get("cue_max_chars") or 14),
                                  int(voice.get("cue_min_chars") or 6))
    log(f"[voice] 重算 voice.srt：{duration:.1f}s 配音 / {len(spans)} 条 cue 候选 / "
        f"对轴方式 {voice.get('srt_asr_mode') or 'slice'}")
    srt_info, warnings = _srt_for_audio(
        project, script, cfg, spans, duration=duration, synth={}, log=log)
    if srt_info is None:
        raise RuntimeError("没生成出 voice.srt：" + "；".join(warnings or ["原因未知"]))

    old = project.state().get("voice") or {}
    project.mark("voice", mode=old.get("mode") or "indextts", duration_s=duration,
                 has_audio=True, srt=srt_info,
                 warnings=[w for w in (list(old.get("warnings") or []) + list(warnings)) if w])
    return {"srt": srt_info, "warnings": warnings, "duration_s": duration}
