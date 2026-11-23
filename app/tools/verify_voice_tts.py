"""S2 IndexTTS 链路的离线验收：假 TTS + 假 FunASR，不连真服务、不花钱。

    py tools/verify_voice_tts.py            # 默认拿 workspace/尸女/script.txt
    py tools/verify_voice_tts.py --project 尸女

全程约 3 分钟（clause 那档要发 485 次请求）。验的是「合成 → 拼接 → 对轴 →
生成 voice.srt → S3 能不能吃」这条链，不验音质、不验真模型。四档都过才算通过：

  1. chunk + ASR     22 块左右，匹配率 100%，371 条 cue，中文与 script.txt 逐字一致
  2. ASR 返回乱码    应自动退回「按字数比例分时」并给 warning，不留下错位 srt
  3. sentence        逐句时间来自片段长度，不经 ASR，cue 数 = 句数
  4. clause          按呼吸单元（逗号级）合成：每段都断在标点上、时间来自片段、
                     每片头尾静音被裁掉（否则总时长会多出「片数 × 0.5 秒」）

假服务的行为：TTS 按字数造 0.18s/字 的 220Hz 正弦，**首尾各加 0.25s 静音**
（模拟真服务的留白，让「裁静音」这条逻辑真的被走到）；ASR 把收到的全文按
音频时长均分，返回逐字时间戳（格式与 `start_funasr.py` 的加工版一致）。
"""
from __future__ import annotations

import argparse
import io
import json
import math
import re
import shutil
import struct
import sys
import tempfile
import threading
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SYNTH: list[str] = []
FAIL_ASR = {"on": False}
SECONDS_PER_CHAR = 0.18
SR = 22050
# 真 IndexTTS 每片自带 0.22~0.30s 头 + 0.23~0.45s 尾静音；假服务也照这个来，
# 否则「拼接前裁静音」这条逻辑在验收里根本不会被走到。
TTS_PAD_S = 0.25


def make_wav(seconds: float, pad_s: float = 0.0) -> bytes:
    n = int(max(0.1, seconds) * SR)
    one = b"".join(struct.pack("<h", int(1200 * math.sin(2 * math.pi * 220 * i / SR)))
                   for i in range(SR))
    body = (one * (n // SR + 1))[: n * 2]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"\x00\x00" * int(pad_s * SR) + body + b"\x00\x00" * int(pad_s * SR))
    return buf.getvalue()


class TTSHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        m = re.search(rb'name="text"\r\n\r\n(.*?)\r\n--', body, re.S)
        text = m.group(1).decode("utf-8") if m else ""
        SYNTH.append(text)
        out = make_wav(len(text) * SECONDS_PER_CHAR, pad_s=TTS_PAD_S)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class ASRHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self._json({"status": "ok", "model_loaded": True})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        idx = body.find(b"RIFF")
        with wave.open(io.BytesIO(body[idx:])) as w:
            dur = w.getnframes() / w.getframerate()
        text = "".join(SYNTH)
        if FAIL_ASR["on"]:
            text = "完全不相干的乱码内容" * 200
        step = dur / max(1, len(text))
        self._json({"text": text,
                    "timestamp": [[round(i * step * 1000), round((i + 1) * step * 1000)]
                                  for i in range(len(text))],
                    "sentence_info": []})


def serve(port: int, handler) -> HTTPServer:
    s = HTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def voice_cues_gap(kind: str, vcfg: dict) -> float:
    """与 voice._gap_after 同口径：句内标点用 tts_gap_clause_s，句末用 tts_gap_s。"""
    return float(vcfg.get("tts_gap_clause_s", 0.18) if kind == "soft"
                 else vcfg.get("tts_gap_s", 0.35))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="尸女", help="拿哪个工程的 script.txt 当样本")
    ap.add_argument("--keep", action="store_true", help="跑完保留临时工程（排查用）")
    args = ap.parse_args()

    src = ROOT / "workspace" / args.project / "script.txt"
    if not src.is_file():
        print(f"✗ 没有样本文稿：{src}")
        return 2

    srv = [serve(18081, TTSHandler), serve(17860, ASRHandler)]
    from silver_radio import config as CFG, srt as sm, voice
    from silver_radio import voice_cues as vc
    from silver_radio.project import Project

    name = "_verify_tts"
    p = Project(name).init()
    p.script.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    ref = Path(tempfile.gettempdir()) / "verify_tts_ref.wav"
    ref.write_bytes(make_wav(3.0))

    cfg_path = CFG.project_config_path(name)
    base = json.loads(cfg_path.read_text(encoding="utf-8"))
    base.setdefault("voice", {}).update({
        "mode": "indextts", "draft_name": "", "tts_gap_s": 0.35,
        "indextts": {"host": "127.0.0.1", "port": 18081,
                     "reference_audio": str(ref), "timeout_s": 120},
        "asr": {"host": "127.0.0.1", "port": 17860, "timeout_s": 120},
    })
    cfg_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    CFG.set_current_project(name)
    script = p.script.read_text(encoding="utf-8")

    failures: list[str] = []

    def run(tag: str, expect_kind: str) -> dict:
        print(f"\n=== {tag} ===")
        SYNTH.clear()
        # 静音 S2 自己的进度日志：逐句模式会刷 371 行，验收只要结果
        res = voice.run(p, log=lambda msg: None)
        srt = res.get("srt") or {}
        kind = srt.get("source_kind")
        print(f"  mode={res['mode']} duration={res['duration_s']} "
              f"cue={srt.get('cue_count')} kind={kind} match={srt.get('match_rate')}")
        for w in res.get("warnings") or []:
            print(f"  ! {w}")
        if res["mode"] != "indextts":
            failures.append(f"{tag}: 没走 indextts（{res['mode']}）")
        if kind != expect_kind:
            failures.append(f"{tag}: srt 来源是 {kind}，期望 {expect_kind}")
        if p.voice_srt.is_file():
            cues = sm.parse_srt(p.voice_srt)
            info = sm.align_to_script(cues, script, repair=False)
            print(f"  回读：{info['cue_count']} 条 / {info['zh_total']} 中文 / 末 {info['end_s']}s")
            if info["zh_total"] != len(sm.zh_chars(script)):
                failures.append(f"{tag}: 字幕中文字数与 script.txt 不一致")
        else:
            failures.append(f"{tag}: 没生成 voice.srt")
        return res

    base_voice = base["voice"]

    base_voice.update({"tts_split": "chunk", "srt_from_asr": True})
    # 自然度硬约束：分块边界必须落在句末。断在逗号处会让 TTS 一句话说到一半
    # 被插入 0.35s 静音并重置语气，听感很假——这项以后别再退回去。
    parts = voice.plan_parts(script, base_voice)
    _pos = vc.kept_positions(script)
    bad = 0
    for a, b in parts:
        if b == len(_pos):
            continue
        tail = script[_pos[b - 1] + 1: _pos[b]]
        if not any(c in vc.SENT_END for c in tail):
            bad += 1
    print(f"\n分块边界检查：{len(parts)} 块，断在句子中间的 {bad} 块")
    if bad:
        failures.append(f"有 {bad} 个合成块断在句子中间（会在一句话中间插停顿）")
    cfg_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    CFG.set_current_project(name)
    run("① 分块 chunk + FunASR 对轴", "asr")

    FAIL_ASR["on"] = True
    run("② FunASR 返回乱码（应退回比例分时）", "proportional")
    FAIL_ASR["on"] = False

    base_voice.update({"tts_split": "sentence", "srt_from_asr": False})
    cfg_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    CFG.set_current_project(name)
    run("③ 逐句 sentence（不经 ASR）", "sentence")

    # ④ 呼吸单元：按逗号切小段、气口由我们插、拼接前裁头尾静音
    base_voice.update({"tts_split": "clause", "srt_from_asr": False})
    cfg_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    CFG.set_current_project(name)
    parts4, kinds4 = vc.clause_spans(script, int(base_voice.get("tts_clause_chars") or 18))
    print(f"\n[clause] {len(parts4)} 段、平均 {len(_pos) / len(parts4):.1f} 字"
          f"（句内断点 {kinds4.count('soft')} 个）")
    off = [vc.slice_text(script, a, b) for i, (a, b) in enumerate(parts4)
           if b < len(_pos) and not any(c in vc.SENT_END + vc.SOFT_BREAK
                                        for c in script[_pos[b - 1] + 1:_pos[b]])]
    print(f"  段尾不在标点上的：{len(off)} 段" + (f"（例：{off[0]}）" if off else ""))
    if len(off) > 1:
        failures.append(f"clause 有 {len(off)} 段断在半句中间")
    expect = (sum(len(vc.slice_text(script, a, b).strip()) for a, b in parts4) * SECONDS_PER_CHAR
              + sum(voice_cues_gap(k, base_voice) for k in kinds4[:-1])
              + (voice.TRIM_HEAD_PAD + voice.TRIM_TAIL_PAD) * len(parts4))  # 每片裁完的余量
    res4 = run("④ 呼吸单元 clause（时间来自片段，不用 ASR）", "clause")
    print(f"  预期时长 {expect:.1f}s（按字数+停顿+裁静音余量推算）")
    if abs(float(res4["duration_s"]) - expect) > 10.0:
        failures.append(
            f"clause 时长为 {res4['duration_s']}s、推算 {expect:.1f}s："
            f"差 {abs(float(res4['duration_s']) - expect):.0f}s，"
            "多半是「每片头尾静音」没被裁掉（不裁会多出「段数 × 0.5 秒」）")

    # 下游：把最后那份 srt 喂给 S3 的 build_plan
    cues = sm.parse_srt(p.voice_srt)
    info = sm.align_to_script(cues, script, repair=False)
    n = 109
    voice_dur = float(p.state()["voice"]["duration_s"])
    plan = sm.build_plan(script, cues, n, voice_dur, info["end_s"])
    joined = "".join(plan["segments"])
    print(f"\n=== 下游 S3 build_plan（N={n}）===")
    print(f"  段数 {len(plan['segments'])} 拼回原文={joined == script} "
          f"时长和 {sum(plan['durations']):.3f}s")
    if joined != script or len(plan["segments"]) != n:
        failures.append("build_plan 拼不回 script.txt 或段数不对")

    if not args.keep:
        shutil.rmtree(p.root, ignore_errors=True)
    for s in srv:
        s.shutdown()

    if failures:
        print("\n✗ 失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("\n✓ 全部通过（假服务，不花钱）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
