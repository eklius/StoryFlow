"""把「一段配音 + 逐字时间」变成下游 S3 要的 voice.srt。

S3（`shots.plan_from_srt`）对 voice.srt 有三条硬要求：
  1. 每条 cue 的**文本**必须与 script.txt 中文字符逐字一致（`align_to_script` 硬校验）；
  2. cue 的**边界**必须是语义边界（一句话一条，不能劈在半句中间）；
  3. cue 带**真实起止秒**（S3 用它算每镜时长、S6 用它贴字幕）。

所以这里的口径和 `srt.py` 完全一致：**文字回 script.txt 切，时间从音频来**。
IndexTTS 合成的是整段 wav，没有句级时间；FunASR 补这一层（见 asr.py）。
逐句合成（voice.tts_split=sentence）时时间直接来自每个片段，不走 ASR。

公开函数：
    split_cues(script, max_chars, min_chars)   → [(a, b)]  字幕 cue 的计时字符区间
    sentence_spans(script)                     → [(a, b)]  只按句末切（大块合成用）
    clause_spans(script, cap)                  → ([(a, b)], kinds)  呼吸单元（clause 合成用）
    cues_from_parts(script, parts, durs, ...)  → cues  细粒度合成后组字幕（时间来自片段）
    align_to_audio(asr_chars, script, ...)     → 每字符 (start, end) + 匹配率
    cues_from_times(script, spans, times, ...) → cues
    cues_from_layout(...)                      → 逐句合成 / 比例兜底
    write_srt(cues, path)                      → 落盘
"""
from __future__ import annotations

import bisect
import re
from difflib import SequenceMatcher
from pathlib import Path

# 只有这些字符参与对齐：中文、字母、数字。
# 标点/空格/引号不占时间也不参与 difflib，避免 ASR 的标点差异干扰匹配。
KEEP = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

SENT_END = "。！？…；!?;"
SOFT_BREAK = "，、：,:"
CLOSERS = "”’」』）)》】\"'"


def _kept_positions(script: str) -> list[int]:
    """每个「计时字符」在原文里的下标。"""
    return [i for i, ch in enumerate(script) if KEEP.match(ch)]


def kept_positions(script: str) -> list[int]:
    """公开版：S2 切合成块时也要用同一套字符口径。"""
    return _kept_positions(script)


def slice_text(script: str, a: int, b: int, pos: list[int] | None = None) -> str:
    """公开版：按计时字符区间切回带标点的原文。"""
    return _slice(script, pos if pos is not None else _kept_positions(script), a, b)


def proportional_durations(spans: list[list[int]], total_s: float) -> list[float]:
    """ASR 不可用时的兜底：按字数比例分总时长。语义边界仍是对的，时间不准。"""
    weights = [max(1, b - a) for a, b in spans]
    w = sum(weights)
    return [total_s * x / w for x in weights]


def _kept_chars(script: str) -> list[str]:
    return [ch for ch in script if KEEP.match(ch)]


def _slice(script: str, pos: list[int], a: int, b: int) -> str:
    """按计时字符区间 [a, b) 切回**带标点**的原文。

    与 `srt._slice_script` 同口径：首段从 0 开始（保住开头标点），末段到
    len(script)（保住结尾标点），中间段切到下一个计时字符之前（标点归前一段）。
    因此各段拼起来严格等于原文。
    """
    start = 0 if a == 0 else pos[a]
    end = len(script) if b == len(pos) else pos[b]
    return script[start:end]


# ---------------------------------------------------------------- 切句
def _raw_sentence_spans(script: str, pos: list[int]) -> list[list[int]]:
    """先按句末标点/换行切粗句，返回计时字符区间（可能含空段）。"""
    spans: list[list[int]] = []
    cur_start = 0        # 当前句的计时字符起点
    kept = 0             # 已扫过的计时字符数
    in_closers = False   # 正在吞连续标点（“？！”这类）
    for ch in script:
        if KEEP.match(ch):
            kept += 1
            in_closers = False
            continue
        if ch in SENT_END:
            if not in_closers:
                if kept > cur_start:
                    spans.append([cur_start, kept])
                cur_start = kept
            in_closers = True
            continue
        if ch in CLOSERS and in_closers:
            continue      # 句末标点后面的右引号/右括号，属于同一句
        if ch == "\n":
            if kept > cur_start:
                spans.append([cur_start, kept])
            cur_start = kept
        in_closers = False
    if kept > cur_start:
        spans.append([cur_start, kept])
    return spans


def _split_long(script: str, pos: list[int], a: int, b: int, max_chars: int) -> list[list[int]]:
    """把超长句在逗号/顿号处再切；实在找不到就在字数中点硬切。"""
    if b - a <= max_chars:
        return [[a, b]]
    # 在 [a, b) 内找软断点：只扫这一句覆盖的原文，记录每个软断点对应的计时字符序号。
    # 曾经是 `for ch in script` 从头扫全文 —— 每句都扫一遍，成本 O(句数 × 全文)，
    # 《尸女》243 句 × 6211 字 = 1300 万次正则匹配，光切一遍 cue 要 1.4 秒，
    # 每切一遍都按整篇扫，长稿会明显变慢。用 pos 换算成字符区间即可。
    lo = pos[a]
    hi = pos[b - 1] + 1
    cut_candidates: list[int] = []
    kept = a
    for ch in script[lo:hi]:
        if KEEP.match(ch):
            kept += 1
        elif ch in SOFT_BREAK and a < kept < b:
            cut_candidates.append(kept)
    out: list[list[int]] = []
    start = a
    while b - start > max_chars:
        limit = start + max_chars
        # 取「不超过 limit 的最后一个软断点」，且至少推进 1/3 个上限，避免碎成一片
        choices = [c for c in cut_candidates if start + max(4, max_chars // 3) <= c <= limit]
        cut = choices[-1] if choices else limit
        out.append([start, cut])
        start = cut
    out.append([start, b])
    return out


def sentence_spans(script: str) -> list[list[int]]:
    """只按句末标点/换行切，不做逗号再切、不做短句合并。

    配音分块要用这个粒度：块边界必须落在句号上。用 cue 粒度切会在逗号处
    插进 0.35 秒停顿，听感是「一句话说一半被人按了暂停」，很不自然。
    """
    return [list(s) for s in _raw_sentence_spans(script, _kept_positions(script))]


def split_long(script: str, a: int, b: int, max_chars: int) -> list[list[int]]:
    """公开版：把 [a, b) 这段超长句在逗号处（或中点）再切。"""
    return _split_long(script, _kept_positions(script), a, b, max_chars)


def split_cues(script: str, max_chars: int = 24, min_chars: int = 6) -> list[list[int]]:
    """按语义切成 cue（计时字符区间）。

    规则：句末标点断句 → 超长句在逗号处再切 → 过短句与下一句合并（不超上限）。
    `max_chars` 是单条字幕的中文字数上限，与 video.subtitle_max_chars 分开配：
    一个是「字幕怎么断行」，一个是「配音按哪句停」，不必相同。
    """
    pos = _kept_positions(script)
    spans: list[list[int]] = []
    for a, b in _raw_sentence_spans(script, pos):
        spans.extend(_split_long(script, pos, a, b, max_chars))

    # 过短句向后合并（最后一句并入前一句，避免 2 个字的尾巴单独成 cue）
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and (b - a < min_chars or merged[-1][1] - merged[-1][0] < min_chars):
            if b - merged[-1][0] <= max_chars:
                merged[-1][1] = b
                continue
        merged.append([a, b])
    if len(merged) >= 2 and merged[-1][1] - merged[-1][0] < min_chars:
        if merged[-1][1] - merged[-2][0] <= max_chars:
            merged[-2][1] = merged.pop()[1]
    return merged


# ---------------------------------------------------------------- 呼吸单元
def _raw_units(script: str, pos: list[int]) -> list[list]:
    """按「能换气的地方」切粗：句末标点 / 逗号顿号冒号 / 换行。

    返回 [[a, b, kind]]，kind 是这一段**结尾**的标点类型：
      sent = 句末（。！？…；）   soft = 句内（，、：）   para = 换行
    """
    units: list[list] = []
    start = 0
    kept = 0
    in_closers = False
    for ch in script:
        if KEEP.match(ch):
            kept += 1
            in_closers = False
            continue
        if ch in SENT_END:
            if not in_closers:
                if kept > start:
                    units.append([start, kept, "sent"])
                start = kept
            in_closers = True
            continue
        if ch in CLOSERS and in_closers:
            continue
        if ch in SOFT_BREAK and kept > start:
            units.append([start, kept, "soft"])
            start = kept
        elif ch == "\n" and kept > start:
            units.append([start, kept, "para"])
            start = kept
        in_closers = False
    if kept > start:
        units.append([start, kept, "sent"])
    return units


def clause_spans(script: str, cap: int = 18) -> tuple[list[list[int]], list[str]]:
    """切成「一口气说得完」的小段，供细粒度合成（`tts_split=clause`）。

    为什么需要它：IndexTTS 内部分段只认 `。！？`（见服务端 front.py 的
    punctuation_marks_tokens），**中文逗号不触发分段**，一句 28 字会作为一个
    生成单元，逗号停不停、停哪儿全由模型当场发挥——实测同一个音色同一句
    跑两遍，气口位置都不一样（有时干脆在「就」「的」上换气）。

    所以细粒度合成把逗号也当边界，气口位置改由我们按标点插入，模型只负责
    把 cap 字以内的一小段读顺。cap 越小越稳、请求越多（《尸女》6211 字：
    cap=12 → 728 段，18 → 481 段，24 → 376 段）。

    合并规则：相邻小段加起来不超过 cap 才合并，且**绝不跨句末合并**——
    跨句合并会把句号停顿也吃掉。
    """
    pos = _kept_positions(script)
    cap = max(4, int(cap))
    units: list[list] = []
    for a, b, kind in _raw_units(script, pos):
        if b - a > cap:                        # 单段就超上限：在逗号/中点再切
            sub = _split_long(script, pos, a, b, cap)
            for i, (sa, sb) in enumerate(sub):
                units.append([sa, sb, kind if i == len(sub) - 1 else "soft"])
        else:
            units.append([a, b, kind])

    merged: list[list] = []
    for a, b, kind in units:
        # 只有「上一段是句内标点」才允许把下一段并进来：句末必须留停顿
        if merged and merged[-1][2] == "soft" and b - merged[-1][0] <= cap:
            merged[-1][1] = b
            merged[-1][2] = kind
        else:
            merged.append([a, b, kind])
    return [[m[0], m[1]] for m in merged], [m[2] for m in merged]


def cues_from_parts(script: str, parts: list[list[int]], durs: list[float],
                    kinds: list[str] | None = None, gaps: list[float] | None = None,
                    *, cue_max_chars: int = 24, cue_min_chars: int = 6,
                    total_s: float = 0.0) -> list[dict]:
    """细粒度合成后组字幕：cue 边界**只能落在合成段边界**上。

    这样每条 cue 的起止秒直接来自片段（不需要 FunASR），而且不会出现
    「音频一切两半、字幕却横跨切口」的错位。组条规则与 `split_cues` 同口径：
    够 cue_min_chars 才断条，断在句末或超过 cue_max_chars 时断开。
    """
    pos = _kept_positions(script)
    kinds = list(kinds or ["sent"] * len(parts))
    gaps = list(gaps or [0.0] * len(parts))
    starts: list[float] = []
    ends: list[float] = []
    cursor = 0.0
    for i, dur in enumerate(durs):
        starts.append(round(cursor, 3))
        cursor += max(0.05, float(dur))
        ends.append(round(cursor, 3))
        cursor += max(0.0, float(gaps[i]) if i < len(gaps) else 0.0)

    groups: list[list[int]] = []
    cur: list[int] = []
    for i in range(len(parts)):
        n = parts[i][1] - parts[i][0]
        if cur:
            have = parts[cur[-1]][1] - parts[cur[0]][0]
            if have >= cue_min_chars and (have + n > cue_max_chars
                                          or kinds[cur[-1]] == "sent"):
                groups.append(cur)
                cur = []
        cur.append(i)
    if cur:
        groups.append(cur)

    cues = []
    for g in groups:
        a, b = parts[g[0]][0], parts[g[-1]][1]
        cues.append({"start_s": starts[g[0]], "end_s": ends[g[-1]],
                     "text": _slice(script, pos, a, b)})
    return _fix_cues(cues, total_s or cursor)


# ---------------------------------------------------------------- 对齐
def align_to_audio(asr_chars: list[dict], script: str, *,
                   min_match: float = 0.85, total_s: float = 0.0) -> dict:
    """把 ASR 的逐字时间映射到 script.txt 的每个计时字符上。

    只借时间：difflib 对齐两串字符，equal 段直接搬时间；replace / delete 段
    （ASR 错字、漏字）用左右锚点线性插值。返回每个原文计时字符的 (start, end)。

    `min_match` 是保险丝：匹配率低于它说明音频与文稿不是同一份（或 TTS 漏读
    一大段），由调用方决定是否放弃这份 srt、退回比例兜底。
    """
    pos = _kept_positions(script)
    S = [script[i] for i in pos]
    A = [(c["ch"], float(c["start_s"]), float(c["end_s"]))
         for c in asr_chars if KEEP.match(str(c.get("ch") or ""))]

    if not S:
        raise ValueError("script.txt 里没有可对齐的中文字符")
    if not A:
        raise RuntimeError("ASR 结果里没有可用字符时间")

    times: list[tuple[float, float] | None] = [None] * len(S)
    sm = SequenceMatcher(None, S, [a[0] for a in A], autojunk=False)
    matched = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                times[i1 + k] = (A[j1 + k][1], A[j1 + k][2])
            matched += i2 - i1

    # 未匹配段：difflib 只告诉我们「这几个原文位置 ASR 没对上」，没给时间。
    # 关键：句间停顿（0.3~0.6s）夹在两句之间，如果漏的正好是新句首字，那个字
    # 该贴着后一句（靠右），否则该贴着前一句（靠左）。判断依据是原文里这两个
    # 计时字符之间有没有句末标点。搞错方向会让字幕整体早/晚半秒。
    new_sent = [False] * len(S)
    for k in range(1, len(S)):
        gap = script[pos[k - 1] + 1: pos[k]]
        new_sent[k] = any(c in SENT_END for c in gap)
    if S:
        new_sent[0] = True

    avg_char = (A[-1][2] - A[0][1]) / max(1, len(A))
    i = 0
    while i < len(S):
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < len(S) and times[j] is None:
            j += 1
        left = times[i - 1][1] if i > 0 else A[0][1]
        if j < len(S):
            right = times[j][0]
        else:
            right = max(total_s or 0.0, A[-1][2])
        need = (j - i) * max(0.08, avg_char)
        quiet = right - left > need * 1.5      # 这段间隙里明显含静音
        if quiet and new_sent[i]:
            lo, hi = max(left, right - need), right          # 靠右：贴后一句
        elif quiet:
            lo, hi = left, min(right, left + need)           # 靠左：贴前一句
        else:
            lo, hi = left, right
        if hi <= lo:
            lo, hi = left, left + max(0.05 * (j - i), 0.05)
        step = (hi - lo) / max(1, j - i)
        for k in range(i, j):
            times[k] = (round(lo + step * (k - i), 3), round(lo + step * (k - i + 1), 3))
        i = j

    rate = matched / len(S)
    return {"times": times, "match_rate": round(rate, 4),
            "chars": len(S), "asr_chars": len(A),
            "ok": rate >= min_match}


# ---------------------------------------------------------------- 成 cue
def _fix_cues(cues: list[dict], total_s: float = 0.0, *, tail_pad: float = 0.12,
              min_span: float = 0.35) -> list[dict]:
    """时间轴收尾：单调、不重叠、不短于 min_span、末条不出音频。"""
    for i, c in enumerate(cues):
        if c["end_s"] <= c["start_s"]:
            c["end_s"] = round(c["start_s"] + min_span, 3)
        nxt = cues[i + 1]["start_s"] if i + 1 < len(cues) else None
        if c["end_s"] - c["start_s"] < min_span:
            want = round(c["start_s"] + min_span, 3)
            c["end_s"] = round(min(want, nxt), 3) if nxt is not None else want
            if c["end_s"] <= c["start_s"]:
                c["end_s"] = round(c["start_s"] + 0.08, 3)
    # 第二遍：起点不得早于前一条结束（ASR 抖动可能造成重叠）
    for i in range(1, len(cues)):
        if cues[i]["start_s"] < cues[i - 1]["end_s"]:
            cues[i]["start_s"] = cues[i - 1]["end_s"]
            if cues[i]["end_s"] <= cues[i]["start_s"]:
                cues[i]["end_s"] = round(cues[i]["start_s"] + 0.08, 3)
    if total_s > 0:
        for c in cues:
            if c["end_s"] > total_s:
                c["end_s"] = round(total_s, 3)
        for c in cues:
            if c["end_s"] <= c["start_s"]:
                c["end_s"] = round(c["start_s"] + 0.08, 3)
    if cues:
        cues[-1]["end_s"] = round(min(total_s, cues[-1]["end_s"] + tail_pad), 3) \
            if total_s > 0 else round(cues[-1]["end_s"] + tail_pad, 3)
    for i, c in enumerate(cues, 1):
        c["index"] = i
    return cues


def cues_from_times(script: str, spans: list[list[int]],
                    times: list[tuple[float, float]], total_s: float = 0.0) -> list[dict]:
    """真实时间 → cues（文本从 script.txt 切，天然与文稿逐字一致）。"""
    pos = _kept_positions(script)
    cues = []
    for a, b in spans:
        if b <= a or b > len(times):
            continue
        cues.append({"start_s": round(times[a][0], 3),
                     "end_s": round(times[b - 1][1], 3),
                     "text": _slice(script, pos, a, b)})
    return _fix_cues(cues, total_s)


def cues_from_layout(script: str, spans: list[list[int]],
                     durations: list[float], total_s: float = 0.0,
                     *, lead_in: float = 0.0, gap_s: float = 0.0,
                     apply_gap: bool = True) -> list[dict]:
    """逐句合成 / 比例兜底：按每句自己的时长依次排下去。

    durations 与 spans 一一对应（秒）。`gap_s` 只在 apply_gap=True 时插到每句之后
    （逐句合成本身已经把静音拼进音频里时，传 False，否则会多算一遍）。
    """
    cues = []
    pos = _kept_positions(script)
    cursor = float(lead_in)
    for (a, b), dur in zip(spans, durations):
        dur = max(0.12, float(dur))
        cue = {"start_s": round(cursor, 3), "end_s": round(cursor + dur, 3)}
        cue["text"] = _slice(script, pos, a, b)
        cues.append(cue)
        cursor += dur + (float(gap_s) if apply_gap else 0.0)
    return _fix_cues(cues, total_s or cursor)


def cues_from_block_map(script: str, spans: list[list[int]],
                        blocks: list[list[int]], block_durs: list[float],
                        gaps: list[float] | None = None,
                        total_s: float = 0.0) -> list[dict]:
    """分块合成（chunk / whole）的时间映射：**块边界是硬锚点，块内按字数线性插值**。

    为什么不用整篇按比例：整篇比例会让语速的微小偏差一路累积，越到后面越漂；
    而分块合成时每块的起止时刻是我们自己拼的时候算出来的，精确到毫秒。
    以块为锚点后，误差只可能在一个块内部（块长 = 一次请求的音频长度），
    不会跨块传递——比 ASR 对轴也稳，因为不依赖识别率。

    blocks/block_durs 来自 voice.py 的 _synthesize_audio 返回值（part_spans/part_durs），
    gaps 是块之间插入的静音时长。
    """
    if not blocks or len(blocks) != len(block_durs):
        raise ValueError(f"blocks({len(blocks)}) 与 block_durs({len(block_durs)}) 数量不一致")
    pos = _kept_positions(script)
    n = len(pos)

    # 字符位置 → 起始时刻的锚点。同一位置出现两次（块尾 / 下一块首）取**较早**的那个，
    # 这样恰好收在块尾的 cue 不会把块间静音算进自己的显示时长。
    amap: dict[float, float] = {0.0: 0.0}
    cursor = 0.0
    for i, ((a, b), d) in enumerate(zip(blocks, block_durs)):
        d = max(0.05, float(d))
        for k, t in ((float(a), cursor), (float(b), cursor + d)):
            if k not in amap or t < amap[k]:
                amap[k] = t
        cursor += d
        if gaps and i < len(gaps):
            cursor += max(0.0, float(gaps[i]))
    keys = sorted(amap)
    ts = [amap[k] for k in keys]
    for j in range(1, len(ts)):          # 锚点万一下降，抹平（字幕不能倒着走）
        if ts[j] < ts[j - 1]:
            ts[j] = ts[j - 1]

    def t_at(k: float) -> float:
        if k <= keys[0]:
            return ts[0]
        if k >= keys[-1]:
            # 末尾超出（不该发生）：按最后一段的速率外推
            k0, k1 = keys[-2], keys[-1]
            rate = (ts[-1] - ts[-2]) / (k1 - k0) if k1 > k0 else 0.0
            return ts[-1] + (k - k1) * rate
        j = bisect.bisect_right(keys, k) - 1
        k0, k1 = keys[j], keys[j + 1]
        if k1 <= k0:
            return ts[j]
        return ts[j] + (ts[j + 1] - ts[j]) * (k - k0) / (k1 - k0)

    cues = []
    for a, b in spans:
        if b <= a or b > n:
            continue
        cues.append({"start_s": round(t_at(a), 3), "end_s": round(t_at(b), 3),
                     "text": _slice(script, pos, a, b)})
    return _fix_cues(cues, total_s or cursor)


# ---------------------------------------------------------------- 落盘
def _ts(sec: float) -> str:
    ms = int(round(max(0.0, sec) * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues: list[dict], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks = [f"{i}\n{_ts(c['start_s'])} --> {_ts(c['end_s'])}\n{c['text']}\n"
              for i, c in enumerate(cues, 1)]
    path.write_text("\n".join(blocks), encoding="utf-8", newline="\n")
    return path


def verify(cues: list[dict], script: str) -> dict:
    """与 S3 同一条硬校验：字幕中文序列必须等于 script.txt。

    `repair=False`：这是质检函数，探的是「刚对出来的轴靠不靠得住」。允许它
    顺手改文本，等于把漏读/错读的结论抹掉——那正是这里要抓的东西。
    """
    from . import srt as srt_mod

    info = srt_mod.align_to_script(cues, script, repair=False)
    return {"cue_count": info["cue_count"], "zh_chars": info["zh_total"],
            "start_s": info["start_s"], "end_s": info["end_s"]}
