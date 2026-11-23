"""测某个参考音色的真实解说语速（字/秒），口径 = 掐掉头尾静音后的净语音。

为什么要有这个脚本：``voices_speed.json`` 里大部分音色的「语速」是 2026-08-09 用
94~106 字标准短文本测的，短文本没有段落起收的换气，读数比真稿快 10~15%
（老年国保标准文本 3.71，真稿 3.23）。片长估算吃的是这个数，
用错就会把 45 分钟的片子估成 38 分钟。所以要换音色前，先用真稿重测一遍。

用法：
    python tools/measure_voice_speed.py                    # 测当前剧配置里的音色
    python tools/measure_voice_speed.py --voice 老年女1号.WAV
    python tools/measure_voice_speed.py --both             # 白名单里的每个音色都测
    python tools/measure_voice_speed.py --text 别的稿.txt   # 换文本源

测完把数字手工回写 ``reference_audio/voices_speed.json``（本脚本只打印，不改文件 ——
那份表里还混着历史来源说明，自动改写容易把别人的实测记录冲掉）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from silver_radio import config, voice, voices  # noqa: E402

DEFAULT_TEXT = ROOT / "workspace" / "11_十年账" / "script.txt"
SEG_COUNT = 4          # 与老年国保那次测量一致：4 段
SEG_CHARS = 250        # 每段目标字数
CN = re.compile(r"[\u4e00-\u9fff]")


def han(s: str) -> int:
    return len(CN.findall(s))


def pick_segments(text: str) -> list[str]:
    """按句号切句，从头到尾均匀取 SEG_COUNT 段、每段约 SEG_CHARS 汉字。

    均匀而不是取开头：开头常是短句铺场，中后段才是正常叙述，只测开头会偏快。
    """
    sents = [s for s in re.split(r"(?<=[。！？])", text) if han(s) >= 4]
    if not sents:
        raise SystemExit("文本里找不到可用的句子")
    total = sum(han(s) for s in sents)
    out: list[str] = []
    for i in range(SEG_COUNT):
        target = total * i / SEG_COUNT          # 第 i 段的起始位置（按字数）
        acc, start = 0, 0
        for j, s in enumerate(sents):
            if acc >= target:
                start = j
                break
            acc += han(s)
        buf, n = [], 0
        for s in sents[start:]:
            buf.append(s)
            n += han(s)
            if n >= SEG_CHARS:
                break
        cand = "".join(buf)
        if cand and cand not in out:
            out.append(cand)
    return out


def speech_seconds(wav: Path) -> float:
    """掐掉头尾静音后的时长。用 silenceremove 正反各一次，保留 50ms 余量。"""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        trimmed = Path(tf.name)
    af = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
          "areverse,"
          "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
          "areverse")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(wav),
                    "-af", af, str(trimmed)], check=True)
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(trimmed)],
            check=True, capture_output=True, text=True)
        return float(out.stdout.strip())
    finally:
        trimmed.unlink(missing_ok=True)


def measure(ref: Path, tts: dict, text: str) -> list[dict]:
    tts = dict(tts)
    tts["reference_audio"] = str(ref)
    rows = []
    tmpdir = Path(tempfile.mkdtemp(prefix="voicespeed_"))
    for i, seg in enumerate(pick_segments(text), 1):
        wav = tmpdir / f"seg{i}.wav"
        chars = han(seg)
        print(f"  [{i}/{SEG_COUNT}] {chars} 字 → 合成中…", flush=True)
        voice._indextts_call(seg, wav, tts)
        raw = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(wav)],
            check=True, capture_output=True, text=True)
        net = speech_seconds(wav)
        rows.append({"段": i, "汉字": chars,
                     "含静音s": round(float(raw.stdout.strip()), 2),
                     "净语音s": round(net, 2),
                     "语速": round(chars / net, 2) if net else 0.0})
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description="实测参考音色的真稿语速")
    ap.add_argument("--voice", help="参考音频文件名（在 reference_dir 里找）")
    ap.add_argument("--both", action="store_true", help="白名单里每个音色都测")
    ap.add_argument("--text", default=str(DEFAULT_TEXT), help="解说稿路径")
    ap.add_argument("--project", help="用哪部剧的配音参数（默认从 --text 所在工程推断）")
    args = ap.parse_args()

    # 必须用**剧级**参数测：温度 0.5/0.6/10 收紧后单次时长抖动 11%→3.5%，
    # 拿系统级默认（温度 1.0）测出来的语速每次都不一样，没法写成基准值。
    text_path = Path(args.text)
    proj = args.project
    if not proj and text_path.parent.parent.name == "workspace":
        proj = text_path.parent.name
    if proj:
        config.set_current_project(proj)
        print(f"工程参数：{proj}")

    cfg = config.load_raw()
    tts = (cfg.get("voice") or {}).get("indextts") or {}
    folder = voices.resolve_dir(tts)
    if folder is None:
        raise SystemExit("找不到参考音频目录，先配 voice.indextts.reference_dir")

    pool = voices.list_voices(tts, all_voices=True)
    if args.both:
        targets = voices.list_voices(tts)              # 白名单内
    elif args.voice:
        targets = [v for v in pool
                   if v["file"].lower() == args.voice.lower()
                   or v["name"].lower() == Path(args.voice).stem.lower()]
    else:
        targets = [v for v in pool if v["path"] == tts.get("reference_audio")] or pool[:1]
    if not targets:
        raise SystemExit(f"没找到音色：{args.voice or '配置里的 reference_audio'}")

    text = Path(args.text).read_text(encoding="utf-8")
    print(f"文本：{args.text}（{han(text)} 汉字）")
    print(f"参数：infer_mode={tts.get('infer_mode')} "
          f"temperature={tts.get('temperature')} top_p={tts.get('top_p')} "
          f"top_k={tts.get('top_k')}\n")

    report = {}
    for v in targets:
        print(f"=== {v['name']}（{v['file']}）===")
        rows = measure(Path(v["path"]), tts, text)
        total_c = sum(r["汉字"] for r in rows)
        total_s = sum(r["净语音s"] for r in rows)
        sp = total_c / total_s if total_s else 0
        for r in rows:
            print(f"  段{r['段']}: {r['汉字']} 字 / 净 {r['净语音s']}s "
                  f"= {r['语速']} 字/秒")
        print(f"  合计: {total_c} 字 / 净 {total_s:.1f}s = {sp:.2f} 字/秒 "
              f"= {sp * 60:.0f} 字/分")
        vals = [r["语速"] for r in rows]
        print(f"  段间极差: {max(vals) - min(vals):.2f} 字/秒"
              f"（±{(max(vals) - min(vals)) / sp * 50:.1f}%）\n")
        report[v["name"]] = {"语速": round(sp, 2), "base_wpm": round(sp * 60),
                             "汉字": total_c, "净语音s": round(total_s, 1),
                             "分段明细": rows}

    print("---- 回写 voices_speed.json 用 ----")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
