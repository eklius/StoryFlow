"""去同质化体检：原文 ↔ 成稿的汉字重合度。

**为什么要单独一层**：`factcheck` 管"事实有没有丢"，`oralcheck` 管"像不像人在说话"，
两层都不管"和原稿有多像"。而平台判重看的就是连续字符重合——13 字连续相同最敏感
（各平台算法不公开，这个长度是业内经验值，不是官方标准）。

**口径**：先剥掉一切非汉字字符再比。标点、空格、换行的差异不影响判重，不该被算成
"改过"。反过来，只换标点、只调语序不改字，也不该被算成"没改"——所以主指标是
13 字连续窗口，它既容忍断句差异，又抓得住整句搬运。

**三个指标**（都按去标点后的汉字串算）：

- `rate13` 13 字连续重合率：成稿每个 13 字窗口有多少在原文里出现过。主指标。
- `lcs` 最长连续重合：最长的一段完全相同的字串。超过 20 字基本就是整句照搬，
  人一眼能看出来，机器更不用说。
- `rate4` 4 字重合率：粗粒度相似度。句子被打散了、但用词整体没换时，`rate13`
  可能降下来而 `rate4` 仍然很高——它抓的是"换汤不换药"。

**分级**：`block` = 这段必须重写；`warn` = 建议重写。阈值是经验值，按实测四本稿子
定：洗干净的落在 0.3% / 17~18 字，没洗的落在 30%~82% / 113~312 字，中间没有样本，
所以分界线取在 2%~5% 这一档。

**逐段定位**：整篇一次生成时，模型会"开头认真改、后面滑回原文"（实测尸女四段
67.6%→85.4%→83.4%→89.6%）。所以必须能指出是哪几百字超标，只返工那一段，
不能整篇重来——整篇重来既贵，又会把已经改好的段落改坏。
"""
from __future__ import annotations

import re

#: 主指标窗口长度。平台判重最敏感的长度，改这个值等于换了一把尺子。
DEFAULT_N = 13

#: 分级阈值（比例，0~1）。block 必须重写，warn 建议重写。
BLOCK_RATE13 = 0.05
WARN_RATE13 = 0.02
BLOCK_LCS = 60
WARN_LCS = 25
WARN_RATE4 = 0.35

#: 逐段定位的默认段长（汉字数）。按段落切，不硬切字数。
SEG_CHARS = 2500

_HAN = re.compile(r"[^\u4e00-\u9fff]")
_SENT = re.compile(r"[^。！？!?…]+[。！？!?…]*")


def norm(text: str) -> str:
    """只留汉字。标点、空白、英文、数字全部剥掉——它们不参与判重比对。"""
    return _HAN.sub("", text or "")


def ngram_rate(source: str, script: str, n: int = DEFAULT_N) -> float:
    """成稿里有多少个 n 字窗口在原文出现过。

    `source`/`script` 必须是 `norm()` 过的汉字串。原文比 n 短时返回 0（无从比对）。
    """
    if len(source) < n or len(script) < n:
        return 0.0
    pool = {source[i:i + n] for i in range(len(source) - n + 1)}
    total = len(script) - n + 1
    hit = sum(1 for i in range(total) if script[i:i + n] in pool)
    return hit / total


def longest_common(source: str, script: str) -> str:
    """最长连续重合的子串本体（二分长度 + 集合判存在，O(n log n)）。

    返回空串表示没有 1 字以上的重合（几乎不可能，原文成稿同语言）。
    调用方要长度就 `len()`，要展示就截断。
    """
    if not source or not script:
        return ""
    lo, hi = 0, min(len(source), len(script))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        pool = {source[i:i + mid] for i in range(len(source) - mid + 1)}
        if any(script[i:i + mid] in pool for i in range(len(script) - mid + 1)):
            lo = mid
        else:
            hi = mid - 1
    if lo == 0:
        return ""
    pool = {source[i:i + lo] for i in range(len(source) - lo + 1)}
    for i in range(len(script) - lo + 1):
        if script[i:i + lo] in pool:
            return script[i:i + lo]
    return ""


def scan(source_text: str, script_text: str, *, n: int = DEFAULT_N,
         block_rate: float = BLOCK_RATE13, warn_rate: float = WARN_RATE13,
         block_lcs: int = BLOCK_LCS, warn_lcs: int = WARN_LCS,
         warn_rate4: float = WARN_RATE4) -> list[tuple[str, str]]:
    """返回 [(级别, 说明)]，级别 "block" 或 "warn"；空列表 = 通过。

    只在两边都有内容时比对。原文缺失（老工程没有 source.txt）直接返回空——
    无从对照，不误伤。
    """
    src, out = norm(source_text), norm(script_text)
    if not src or not out:
        return []

    out_msgs: list[tuple[str, str]] = []
    r13 = ngram_rate(src, out, n)
    r4 = ngram_rate(src, out, 4)
    lc = longest_common(src, out)

    if r13 >= block_rate or len(lc) >= block_lcs:
        out_msgs.append((
            "block",
            f"与原稿重合过高：{n} 字连续重合 {r13:.1%}、最长连续相同 {len(lc)} 字"
            + (f"（「{lc[:20]}…」）" if len(lc) >= 20 else "")
            + f"。这一版是改写而不是重写，需要返工。"))
    elif r13 >= warn_rate or len(lc) >= warn_lcs:
        out_msgs.append((
            "warn",
            f"与原稿偏像：{n} 字连续重合 {r13:.1%}、最长连续相同 {len(lc)} 字，建议返工。"))

    if r4 >= warn_rate4:
        out_msgs.append((
            "warn",
            f"用词整体照搬（4 字重合 {r4:.1%}）：句子可能被打散了，但词没换。"))

    return out_msgs


def cross_scan(text: str, current: str, *, min_run: int = 60,
               others: "list[tuple[str, str]] | None" = None) -> list[tuple[str, str]]:
    """跨剧自查重：本稿与 workspace/ 里其他剧的 script.txt 比对长段重合。

    **为什么需要它**：洗稿阶段有 `scan()` 拿原稿对照，原创（`polish --original`）
    没有原稿可对——但「同一个故事换个名字又写一遍」这件事仍然会发生，而且
    平台判重看的是跨视频的重合。这里只查**长连续重合**（默认 60 字），
    短句/常用句式不会命中。

    返回 `block`（Phase A，2026-11-30 起）：60 字以上的连续重合不是「同题材共用
    句子」，是同一个故事换名重写——平台判重会直接命中。调用方（`polish.finalize_original`）
    收到 block 直接拒绝落盘；确认是系列共用的开场白/人物自我介绍，可加 `--force`
    显式放行。命中时把对方剧名与重合片段报出来。

    `others` 传 `[(剧名, 正文)]` 可绕开文件系统（测试用）；不传就自己扫 workspace。
    """
    if others is None:
        from .config import WORKSPACE

        others = []
        if WORKSPACE.is_dir():
            for d in sorted(WORKSPACE.iterdir()):
                if not d.is_dir() or d.name == current or d.name.startswith(("_", ".")):
                    continue
                f = d / "script.txt"
                if f.is_file():
                    try:
                        others.append((d.name, f.read_text(encoding="utf-8-sig")))
                    except (OSError, UnicodeDecodeError):
                        continue

    out: list[tuple[str, str]] = []
    mine = norm(text)
    if not mine:
        return out
    for name, other in others:
        theirs = norm(other)
        if len(theirs) < min_run:
            continue
        run = longest_common(theirs, mine)
        if len(run) < min_run:
            continue
        head = run[:24]
        out.append((
            "block",
            f"与《{name}》有 {len(run)} 字连续重合（「{head}…」）。两种可能："
            "(a) 同一个故事换名重写——平台判重会直接命中；"
            "(b) 系列共用的开场白/人物自我介绍——同样会推高两集的相似度。"
            "共用段落建议改措辞，别逐字复用；确认是共用开场白可加 --force 显式放行。"))
    return out


def segments_of(text: str, size: int = SEG_CHARS) -> list[str]:
    """按句子聚合切段，段长落在 `size` 附近。

    不硬切字数，切点永远落在句末标点之后——切在一句话中间会让返工时的上下文断裂，
    重写出来的段落接不上。最后一段太短（不足 40%）就并进上一段，避免产出几百字的碎段。
    """
    sents = _SENT.findall(text or "")
    if not sents:
        return []
    segs: list[str] = []
    buf: list[str] = []
    n = 0
    for s in sents:
        buf.append(s)
        n += len(s)
        if n >= size:
            segs.append("".join(buf))
            buf, n = [], 0
    if buf:
        segs.append("".join(buf))
    if len(segs) >= 2 and len(segs[-1]) < size * 0.4:
        segs[-2] += segs[-1]
        segs.pop()
    return segs


def locate(source_text: str, script_text: str, *, size: int = SEG_CHARS,
           n: int = DEFAULT_N) -> list[dict]:
    """逐段定位：返回每段的重合情况，按严重程度降序。

    每项：`index`（在成稿里的第几段，从 0 起）、`start`/`end`（在成稿里的字符区间，
    用于原位替换）、`chars`、`rate13`、`rate4`、`lcs`、`level`、`head`（段首 24 字）。

    `start`/`end` 是**标点齐全的原稿区间**，不是去标点后的下标——返工要按它切原文。
    """
    src = norm(source_text)
    spans: list[dict] = []
    pos = 0
    for i, seg in enumerate(segments_of(script_text, size)):
        at = script_text.find(seg, pos)
        if at < 0:
            at = pos
        spans.append({"index": i, "start": at, "end": at + len(seg), "text": seg})
        pos = at + len(seg)

    for item in spans:
        seg_norm = norm(item["text"])
        item["chars"] = len(seg_norm)
        item["rate13"] = ngram_rate(src, seg_norm, n)
        item["rate4"] = ngram_rate(src, seg_norm, 4)
        item["lcs"] = len(longest_common(src, seg_norm))
        item["head"] = item["text"].strip()[:24]
        if item["rate13"] >= BLOCK_RATE13 or item["lcs"] >= BLOCK_LCS:
            item["level"] = "block"
        elif item["rate13"] >= WARN_RATE13 or item["lcs"] >= WARN_LCS:
            item["level"] = "warn"
        else:
            item["level"] = "ok"

    spans.sort(key=lambda x: (x["level"] != "block", -x["rate13"], -x["lcs"]))
    return spans


def report(source_text: str, script_text: str, *, size: int = SEG_CHARS,
           n: int = DEFAULT_N) -> dict:
    """给人看的一页体检单：全文指标 + 需要返工的段。

    `need` 是 block/warn 段的 `index` 列表，直接喂给 `rework` 用。
    """
    src, out = norm(source_text), norm(script_text)
    segs = locate(source_text, script_text, size=size, n=n)
    need = [s["index"] for s in segs if s["level"] != "ok"]
    return {
        "chars": len(out),
        "source_chars": len(src),
        "rate13": ngram_rate(src, out, n),
        "rate4": ngram_rate(src, out, 4),
        "lcs": len(longest_common(src, out)),
        "lcs_text": longest_common(src, out)[:40],
        "segments": len(segs),
        "need": need,
        "detail": segs,
        "messages": scan(source_text, script_text, n=n),
    }


def summary(rep: dict) -> str:
    """把 `report()` 压成几行终端文字。"""
    lines = [
        f"{rep['chars']} 字 / {rep['segments']} 段"
        f"｜{DEFAULT_N} 字重合 {rep['rate13']:.1%}"
        f"｜最长连续 {rep['lcs']} 字"
        f"｜4 字重合 {rep['rate4']:.1%}",
    ]
    if rep["lcs"] >= WARN_LCS:
        lines.append(f"  最长重合片段：{rep['lcs_text']}")
    if rep["need"]:
        lines.append(f"  需返工段落：{', '.join('#' + str(i) for i in rep['need'])}"
                     f"（共 {len(rep['need'])}/{rep['segments']} 段）")
        for seg in rep["detail"]:
            if seg["level"] == "ok":
                continue
            lines.append(f"    #{seg['index']} {seg['level']:<5}"
                         f"{seg['rate13']:>6.1%} / {seg['lcs']:>3}字"
                         f"  {seg['head']}…")
    else:
        lines.append("  全部段落在阈值内，通过。")
    return "\n".join(lines)
