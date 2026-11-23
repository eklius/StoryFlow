"""S2 → S3 的桥：把剪映导出的 .srt 变成分镜的**语义边界 + 真实时间轴**。

方案 B（2026-11-12 定案）：用户已经在剪映里完成了「文稿定稿 + 配音 + 打轴」，
SRT 的每条 cue 就是按口播句子断好的语义单元，还带精确起止秒。它比
`shots.split_into_segments()` 按累计字符数均匀切更贴近「一个画面」：

  - 边界：组边界严格落在 cue 边界，不会劈在半句话中间
  - 节奏：每镜拿到真实 start / end / duration，LLM 才知道画面要停多久
  - 时间轴：字幕行时间锚定到 cue，取代按字数比例猜

**文字内容的唯一真相仍是 script.txt**：SRT 去掉了标点、还有剪映自动折行空格，
所以字幕文本一律按「中文字符位置」从 script.txt 切回带标点的原文，
并断言 `"".join(全部段) == script`。SRT 文本只用来定位边界和算长度。

工程自包含：voice.run 把 srt 复制成 workspace/<名>/voice.srt，本模块只读工程内那份。
没导入 srt 的工程自动退回原来的按字符均匀切，行为完全不变。
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

ZH = re.compile(r"[\u4e00-\u9fff]")
# 兼容 HH:MM:SS,mmm / HH:MM:SS.mmm / MM:SS,mmm，毫秒 1~3 位
TS = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})")
BLOCK_SPLIT = re.compile(r"\n[ \t]*\n")


def zh_chars(text: str) -> list[str]:
    return ZH.findall(text)


def _timestamp(text: str) -> float:
    m = TS.search(text)
    if not m:
        raise ValueError(f"认不出的 SRT 时间码：{text.strip()!r}")
    hh, mm, ss, ms = m.groups()
    return (int(hh or 0) * 3600 + int(mm) * 60 + int(ss)
            + int(ms.ljust(3, "0")) / 1000)


def parse_srt(path: Path) -> list[dict]:
    """解析 SRT → [{index, start_s, end_s, text}]。

    编码按 utf-8-sig → utf-8 → gb18030 依次尝试（剪映导出实测是 UTF-8 无 BOM + CRLF）。
    序号行可有可无，文本行可多行；不认 HTML 标签，只保留可见文字。
    """
    if not path.is_file():
        raise FileNotFoundError(f"字幕文件不存在：{path}")
    raw = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError(f"字幕编码认不出来（不是 UTF-8 / GB18030）：{path}")
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    cues: list[dict] = []
    for block in BLOCK_SPLIT.split(text.strip()):
        lines = block.split("\n")
        ti = next((i for i, line in enumerate(lines) if "-->" in line), -1)
        if ti < 0:
            continue
        left, right = lines[ti].split("-->", 1)
        start, end = _timestamp(left), _timestamp(right)
        body = "".join(lines[ti + 1:]).strip()
        if not body:
            continue
        cues.append({"index": len(cues) + 1, "start_s": round(start, 3),
                     "end_s": round(end, 3), "text": body})

    if not cues:
        raise ValueError(f"SRT 里没解析出任何字幕块：{path}")
    for prev, cur in zip(cues, cues[1:]):
        if cur["start_s"] < prev["start_s"] - 0.001:
            raise ValueError(
                f"字幕时间轴不是递增的：第 {prev['index']} 条 {prev['start_s']}s "
                f"→ 第 {cur['index']} 条 {cur['start_s']}s")
    for c in cues:
        if c["end_s"] <= c["start_s"]:
            raise ValueError(f"第 {c['index']} 条字幕结束时间早于开始时间")
    return cues


def dump_srt(cues: list[dict], path: Path) -> Path:
    """把 cues 写回 SRT（CRLF、UTF-8 无 BOM，剪映导出实测就是这个样子）。

    只在「修文本后落盘」这一条路上用：时间码原样还原成 `HH:MM:SS,mmm`，
    文本压成单行（原文件被剪映硬折行的痕迹不再保留，`parse_srt` 本来就
    `"".join` 掉，压成单行不丢字）。
    """
    def ts(sec: float) -> str:
        ms = int(round(max(0.0, sec) * 1000))
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    blocks = []
    for i, c in enumerate(cues, 1):
        body = " ".join(str(c["text"]).split())
        blocks.append(f"{i}\r\n{ts(c['start_s'])} --> {ts(c['end_s'])}\r\n{body}\r\n")
    path.write_bytes("\r\n".join(blocks).encode("utf-8"))
    return path


def sync_project_text(project, *, backup: bool = True) -> dict:
    """把工程内 `voice.srt` 的**文本**对齐到 `script.txt`，时间轴一个数不动。

    洗稿事后改了几个字（典型是修正「娘家姓小红」这类病句）时的专用入口：
    配音不必重跑，字幕的字跟着现稿走。原文件备份成 `voice.srt.bak`。

    返回 `repair_to_script` 的 report，外加 `changed` / `backup` 两个字段。
    差异超过容差时 `repaired=False` 且带 `reason`（说明换了稿，得重跑 S2）。
    """
    script_path = project.script
    srt_path = project.voice_srt
    if not Path(script_path).is_file():
        raise FileNotFoundError(f"缺 script.txt：{script_path}")
    if not Path(srt_path).is_file():
        raise FileNotFoundError(f"工程里还没有片内字幕：{srt_path}（先跑 S2）")

    script = Path(script_path).read_text(encoding="utf-8")
    cues = parse_srt(Path(srt_path))
    new, rep = repair_to_script(cues, script)
    bak = None
    if rep.get("repaired"):
        if backup:
            bak = Path(str(srt_path) + ".bak")
            bak.write_bytes(Path(srt_path).read_bytes())
        dump_srt(new, Path(srt_path))
    return {**rep, "changed": new is not cues, "backup": str(bak or "")}


def _j2i_map(opcodes: list[tuple], n_c: int, n_s: int) -> list[int]:
    """把 SRT 中文字符序列的下标映射到 script 中文字符序列的下标。

    返回长度 `n_c + 1` 的数组 `m`：`m[j]` = SRT 第 j 个字「之前」那个位置，
    对应 script 的第几个字。三条性质保证下游不会错位：

      · 单调非降（cue 区间不会互相穿插）
      · `m[0] == 0`、`m[n_c] == n_s`（首尾不丢字）
      · 相邻 cue 共享边界下标，所以各段拼起来严格等于 script 的中文字符序列

    diff 块按比例映射（`replace`），`insert` 指 script 多出来的字（归前一条 cue），
    `delete` 指 SRT 多出来的字（压成零宽，落到 script 的同一位置）。
    """
    m = [0] * (n_c + 1)
    for tag, i1, i2, j1, j2 in opcodes:
        jl, il = j2 - j1, i2 - i1
        if tag == "equal":
            for k in range(jl + 1):
                m[j1 + k] = i1 + k
        elif tag == "replace":
            for k in range(jl + 1):
                m[j1 + k] = i1 + (0 if jl == 0 else round(k * il / jl))
        elif tag == "insert":          # script 有、SRT 没有：整块归前一条 cue
            m[j1] = i2
        else:                          # delete：SRT 有、script 没有，压成零宽
            for k in range(jl + 1):
                m[j1 + k] = i1
    return m


def text_edits(old: str, new: str, *, max_edits: int | None = None) -> dict:
    """比两段文稿差几个中文字：`old`（字幕/分镜）对 `new`（script.txt）。

    只管文字，不管时间轴。判据是**绝对编辑字数**（`max(6, 总字数 × 0.4%)`），
    不用相似度——相似度在短文本上惩罚过重，「娘家姓→名叫」这种 3 字修正
    会被判成换了稿（2026-11-18 实测）。

    返回 `{"same", "edits", "limit", "ok", "ratio", "diff", "at", "ops"}`：
    `ok` = 差异在容差内，可以按 diff 修文本；`at` = 第一处差异在 script 里的
    中文字序号（报错用）；`ops` 是 difflib 的 opcodes，(i→script, j→old)。
    """
    a = "".join(zh_chars(new))
    b = "".join(zh_chars(old))
    if a == b:
        return {"same": True, "edits": 0, "limit": 0, "ok": True,
                "ratio": 1.0, "diff": [], "at": -1, "ops": []}
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    ops = sm.get_opcodes()
    edited = [o for o in ops if o[0] != "equal"]
    edits = sum(max(i2 - i1, j2 - j1) for _, i1, i2, j1, j2 in edited)
    limit = (max_edits if max_edits is not None
             else max(6, int(len(a) * 0.004)))
    return {
        "same": False, "edits": edits, "limit": limit, "ok": edits <= limit,
        "ratio": round(sm.ratio(), 5), "ops": ops,
        "at": min((i1 for _, i1, *_ in edited), default=-1),
        "diff": [{"at": i1, "srt": b[j1:j2], "script": a[i1:i2]}
                 for _, i1, i2, j1, j2 in edited],
    }


def repair_to_script(cues: list[dict], script: str,
                     *, max_edits: int | None = None) -> tuple[list[dict], dict]:
    """SRT 与 script.txt 只差几个字时，按 diff 把 cue 的**文本**修成新稿。

    **时间轴一个数都不动**：音频还是那条，cue 的起止秒仍是真实念出来的位置，
    只把「文稿改过的那几个字」在字幕上兑现。所以这不需要重跑 S2 配音。

    门槛见 `text_edits`：编辑字数超过 `max(6, 总字数 × 0.4%)` 就认定「不是改
    几个字，是换了一稿」，直接拒绝——那种情况时间轴必然错位，必须重跑配音。

    返回 `(new_cues, report)`；`report["stale"]` 是文本真改过的 cue 序号——那几条
    声音里念的还是旧字，音字不一致，要让人知道。
    """
    ti = text_edits("".join(c["text"] for c in cues), script,
                    max_edits=max_edits)
    if ti["same"]:
        return cues, {"repaired": False, "edits": 0, "diff": [], "stale": []}
    if not ti["ok"]:
        return cues, {"repaired": False, "edits": ti["edits"],
                      "limit": ti["limit"], "ratio": ti["ratio"],
                      "diff": [], "stale": [],
                      "reason": (f"与文稿差 {ti['edits']} 字（上限 {ti['limit']} 字），"
                                 "不像「改了几个字」而是换了稿，"
                                 "时间轴不可信，得重跑 S2 配音")}

    c_zh = "".join(zh_chars("".join(c["text"] for c in cues)))
    s_zh = "".join(zh_chars(script))
    m = _j2i_map(ti["ops"], len(c_zh), len(s_zh))
    pos = _zh_positions(script)
    out: list[dict] = []
    stale: list[int] = []
    acc = 0
    for c in cues:
        n = len(zh_chars(c["text"]))
        a, b = m[acc], m[acc + n]
        acc += n
        text = _slice_script(script, pos, a, b)
        if zh_chars(text) != zh_chars(c["text"]):
            stale.append(c["index"])
        out.append({**c, "text": text, "zh_start": a, "zh_end": b})

    return out, {"repaired": True, "edits": ti["edits"], "limit": ti["limit"],
                 "ratio": ti["ratio"], "diff": ti["diff"], "stale": stale}


def align_to_script(cues: list[dict], script: str, *, repair: bool = True) -> dict:
    """校验 SRT 与 script.txt 是同一份文稿，并给每条 cue 标中文字符区间。

    只比中文字符，忽略标点、折行、剪映加的分词空格。

    **差几个字时自动修正**（2026-11-18 加）：洗稿事后只改了两三个字（典型是
    修正「娘家姓小红」这类病句），原先这里是硬报错——整条字幕链当场断掉，
    要么手动去改 voice.srt，要么重跑二十几分钟配音。现在先严格比一次，不等
    就交给 `repair_to_script` 按 diff 修文本；它自己的门槛（编辑距离 / 相似度）
    决定了哪些能修、哪些必须报错。修完 `cues` 被就地替换，下游无感。

    返回的 dict 里 `repaired` / `stale` / `diff` 是留痕用：哪几条 cue 的字幕
    改了但那段声音没重录（音字不一致），要让人看得见。
    """
    s_zh = "".join(zh_chars(script))
    c_zh = "".join(zh_chars("".join(c["text"] for c in cues)))
    rep: dict = {"repaired": False, "diff": [], "stale": []}

    if s_zh != c_zh:
        fixed, rep = repair_to_script(cues, script) if repair else (cues, rep)
        if not rep.get("repaired"):
            limit = min(len(s_zh), len(c_zh))
            pos = next((i for i in range(limit) if s_zh[i] != c_zh[i]), limit)
            raise ValueError(
                f"SRT 字幕与 script.txt 不是同一份文稿：中文字符第 {pos + 1} 位不一致"
                f"（文稿 {len(s_zh)} 字 / 字幕 {len(c_zh)} 字；"
                f"文稿 '{s_zh[max(0, pos - 8):pos + 8]}' vs "
                f"字幕 '{c_zh[max(0, pos - 8):pos + 8]}'）。"
                + (f"{rep['reason']}。" if rep.get("reason") else "")
                + "请重新导出剪映字幕，或用与配音一致的那份文稿重新洗稿。")
        cues[:] = fixed
        return {"zh_total": (cues[-1]["zh_end"] if cues else len(s_zh)),
                "cue_count": len(cues),
                "start_s": cues[0]["start_s"], "end_s": cues[-1]["end_s"], **rep}

    acc = 0
    for c in cues:
        n = len(zh_chars(c["text"]))
        c["zh_start"], c["zh_end"] = acc, acc + n
        acc += n
    return {"zh_total": acc, "cue_count": len(cues),
            "start_s": cues[0]["start_s"], "end_s": cues[-1]["end_s"], **rep}


def _zh_positions(script: str) -> list[int]:
    return [i for i, ch in enumerate(script) if "\u4e00" <= ch <= "\u9fff"]


def _slice_script(script: str, pos: list[int], a: int, b: int) -> str:
    """按中文字符区间 [a, b) 切回带标点的原文。

    首段从 0 开始（保住文稿开头的标点），末段到 len(script)（保住结尾标点），
    中间段用半开区间拼接，因此各段拼起来严格等于原文。
    """
    start = 0 if a == 0 else pos[a]
    end = len(script) if b == len(pos) else pos[b]
    return script[start:end]


def cue_texts(script: str, cues: list[dict]) -> list[str]:
    """按 `align_to_script` 标好的中文字符区间，从原文里切出每条 cue 的**带标点**文本。

    voice.srt 是剪映导出的，标点被抹掉、句子被硬换行；原文 script.txt 才有标点。
    字幕要按原文排版，就得用中文序号对回去。调用前必须先跑 align_to_script，
    否则 cue 上没有 zh_start / zh_end。
    """
    pos = _zh_positions(script)
    return [_slice_script(script, pos, c["zh_start"], c["zh_end"]) for c in cues]


def group_cues(cues: list[dict], n: int) -> list[list[dict]]:
    """按时间把 m 条 cue 贪心分成 n 组，每组非空、组边界严格落在 cue 边界。

    主策略：每累计到下一个等分时间点且剩余 cue 还够填满剩下的组，就切一刀。
    兜底：万一时间分布极端导致空组，按 cue 序号均匀分（m >= n 保证每组至少一条）。
    """
    m = len(cues)
    if m < n:
        raise ValueError(f"SRT 只有 {m} 条字幕，不够分 {n} 镜；"
                         f"请调小 project.shots_per_minute（把镜数降到 <= {m}），或检查配音时长是否填错")
    start, end = cues[0]["start_s"], cues[-1]["end_s"]
    targets = [start + (end - start) * k / n for k in range(1, n)]

    groups: list[list[dict]] = []
    cur: list[dict] = []
    for i, c in enumerate(cues):
        cur.append(c)
        done = len(groups)
        remaining = m - i - 1
        need = n - done - 1
        if done < n - 1 and remaining >= need and c["end_s"] >= targets[done]:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    if len(groups) != n or any(not g for g in groups):
        groups = [[] for _ in range(n)]
        for i, c in enumerate(cues):
            groups[min(n - 1, i * n // m)].append(c)
    assert len(groups) == n and all(groups), "分组结果有空组，这是 bug"
    return groups


def build_plan(
    script: str, cues: list[dict], n: int,
    voice_duration_s: float, total_srt_end_s: float,
) -> dict:
    """生成 S3 的完整取段方案：段文本 / 每镜时长 / 组内字幕行锚点。

    durations 的口径：第 i 组从「本组第一个 cue 的 start」到「下一组第一个 cue 的 start」
    （组间空白归前一组），第一组强制从 0 开始把片头留白算进去。
    因此 Σdurations == srt 末时间，build_ass 的 cursor 累加不会漂移。
    """
    pos = _zh_positions(script)
    groups = group_cues(cues, n)
    starts = [g[0]["start_s"] for g in groups]
    starts[0] = 0.0
    bounds = starts[1:] + [total_srt_end_s]
    durations = [round(bounds[i] - starts[i], 3) for i in range(n)]
    if any(d <= 0 for d in durations):
        raise ValueError("SRT 分组后出现非正时长，检查字幕时间轴是否重叠")
    srt_total = round(sum(durations), 3)

    # 配音比字幕略长时让画面多停一点点，避免配音被 atrim 裁掉
    total = round(max(voice_duration_s or 0, srt_total), 3)
    delta = round(total - srt_total, 3)
    durations[-1] = round(durations[-1] + delta, 3)

    segments: list[str] = []
    cue_lines: list[list[dict]] = []
    for i, g in enumerate(groups):
        a, b = g[0]["zh_start"], g[-1]["zh_end"]
        segments.append(_slice_script(script, pos, a, b))
        lines = []
        for c in g:
            frag = _slice_script(script, pos, c["zh_start"], c["zh_end"])
            lines.append({"start": round(c["start_s"] - starts[i], 3),
                          "end": round(c["end_s"] - starts[i], 3),
                          "text": frag})
        cue_lines.append(lines)

    joined = "".join(segments)
    assert joined == script, "SRT 分组后拼不回 script.txt（含标点），这是 bug"

    warning = ""
    if voice_duration_s and abs(voice_duration_s - srt_total) > 1.0:
        warning = (f"配音实测 {voice_duration_s}s 与字幕末时间 {srt_total}s 相差 "
                   f"{abs(voice_duration_s - srt_total):.1f}s，可能不是同一次导出；"
                   "成片总长按较长者取，请人工核对片尾。")

    return {
        "mode": "srt",
        "segments": segments,
        "durations": durations,
        "cue_lines": cue_lines,
        "total_duration_s": total,
        "srt": {
            "cue_count": len(cues),
            "group_sizes": [len(g) for g in groups],
            "srt_span_s": srt_total,
            "voice_duration_s": voice_duration_s,
            "boundary_on_cue": True,
        },
        "warning": warning,
    }
