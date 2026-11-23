"""洗稿的口语体检：量一量成稿"像不像说书人在说话"。全部只提醒，从不拦落盘。

**为什么有这个模块**（2026-11-18 实例）：《山村诡事》成稿配音听完"累"。逐项量下来：

| 指标 | 成稿 | 原文 | 判读 |
|---|---|---|---|
| 直接引语占汉字比 | **0%** | 35.7% | 人物一句原话没留，全转述 |
| 连续 ≥3 个 ≤10 字分句覆盖比 | **70.3%** | 43.9% | 最长一口气连了 17 个短分句 |
| 每句平均逗号数 | **4.9** | 3.2 | 单句最多 11 个逗号 |
| 生僻典故词 | 13 处 | — | 自缢/起死人肉白骨/怀璧其罪… |
| 说教称呼 | 结尾 110 字 | — | 「收音机前的老哥哥老姐姐」 |

`prompts/01_polish.md` 为此加了第三、第四条铁律（让人物开口 / 说人话）和「一句最多
3 个逗号」。这个模块负责**在落盘时把这几条量出来**，免得又出现"规则写了但没人验"。

**与 factcheck 的分工**：`factcheck` 管事实（错改会 `block` 拒绝落盘），这里管听感
（只给 `warn`）。文风是主观的，拦落盘只会把人卡死；所以这里报数、给参照值，
改不改由人判断。`source` 缺失时不做对照，按绝对阈值判断。
"""
from __future__ import annotations

import re

_CJK = re.compile(r"[\u4e00-\u9fff]")
#: 直接引语。先认「」，再认中文弯引号；英文直引号不算（洗稿本来就不该用）。
_QUOTE = re.compile(r"「([^」]{1,120})」|“([^”]{1,120})”")
#: 分句 = 任意标点/换行之间的连续片段。切法要与 shots.py 的字幕切分口径一致。
_CLAUSE = re.compile(r"[^，。！？、；：\n]+")
#: 句子 = 句末标点之间的片段（含标点在尾部，方便数句内逗号）。
_SENT = re.compile(r"[^。！？\n]+[。！？]?")
_COMMA = re.compile(r"[，、；：]")

#: 生僻典故 / 书面实词：听众得在脑子里"翻译一下"才懂的。左边这词出现就该换右边。
_HEAVY = {
    "自缢": "上了吊",
    "自尽": "寻了短见",
    "苦主": "受害的人家",
    "万籁俱寂": "静得连根针掉在地上都听得见",
    "起死人肉白骨": "让死人重新活过来",
    "怀璧其罪": "好东西露在外头，招祸",
    "勃然大怒": "火冒三丈",
    "鸡犬不宁": "闹得全村不得安生",
    "殒命": "丢了命",
    "作古": "过世",
    "就里": "内情",
    "端的": "到底",
    "委实": "实在",
    "旋即": "紧跟着",
    "须臾": "转眼",
    "俄而": "没过多久",
    "倏忽": "一眨眼",
    "恁地": "这么",
    "身不由己": "由不得自己",
}

#: 直接称呼听众的说法。银发听众要听故事，不想被训话。
_PREACH = ("老哥哥", "老姐姐", "各位长辈", "老年朋友", "家人们",
           "各位听众", "亲爱的观众", "收音机前")

#: 同义重复组：同组里出现两个以上，听众会以为你在讲两件事。
_SYNONYMS = (
    ("半信半疑", "将信将疑"),
    ("霎时", "登时", "顷刻", "转眼间"),
    ("忽然", "蓦地", "陡然", "骤然"),
    ("不由得", "情不自禁"),
)

#: 阈值。**优先与原文对照**（洗稿不该比原文更碎、更绕、更不能听），
#: 原文缺失时才退回绝对线。括号里是 2026-11-18 实测值。
TARGET = {
    # 引语：成稿引语占比低于原文的一半、且原文确实有对话（≥2%）→ 报"对白丢了"。
    # 山村原文 30.2% → 成稿 0%；生糯米 12.8% → 0%；尸女原文本身 0% → 不报。
    "quote_drop": 0.5,
    "quote_src_min": 0.02,
    # 碎句：成稿比原文高 12 个百分点以上才报（成稿不该比原文更碎）。
    # 山村 44.5% → 70.3%（报）；生糯米 72.8% → 79.0%（差 6.2，不报）。
    "clause_margin": 0.12,
    "clause_abs": 0.60,       # 无原文时的绝对上限
    # 逗号：成稿 > 原文 × 1.35 + 0.3 才报（留出扩写带来的正常增加）。
    # 山村 2.08 → 3.91（报）；尸女 3.13 → 3.29（不报，没变糟）。
    # 下限 2.5 是保护：原文逗号极少时（桂花 0.83）比例判据会把"一句两个逗号"
    # 也算成过密，那是误报——两个逗号是正常中文。
    "comma_ratio": 1.35,
    "comma_pad": 0.3,
    "comma_floor": 2.5,
    "comma_abs": 3.2,
    "comma_max": 8,           # 单句逗号硬上限；有原文时取 max(原文最长, 8)
    # 无原文时，引语至少这么多处才算"人物开过口"。
    "quote_abs": 8,
}

#: 每类最多报几条，避免把提示刷成噪音。
_MAX_PER_KIND = 4


def _n(text: str) -> int:
    return len(_CJK.findall(text))


def _quotes(text: str) -> list[str]:
    return [(m.group(1) or m.group(2) or "") for m in _QUOTE.finditer(text)]


def _clauses(text: str) -> list[str]:
    return [c for c in _CLAUSE.findall(text) if _n(c)]


def _sentences(text: str) -> list[str]:
    return [s for s in _SENT.findall(text) if _n(s)]


def _short_run_ratio(clauses: list[str], short: int = 10) -> tuple[float, int]:
    """连续 ≥3 个短分句的覆盖比，以及最长连串长度。

    这就是"一直小口喘气却不肯停"的量化：单个短分句没问题，连成一片才累。
    """
    if not clauses:
        return 0.0, 0
    lens = [_n(c) for c in clauses]
    covered = 0
    run = 0
    longest = 0
    for ln in lens:
        if ln <= short:
            run += 1
            longest = max(longest, run)
            continue
        if run >= 3:
            covered += run
        run = 0
    if run >= 3:
        covered += run
    return round(covered / len(lens), 3), longest


def metrics(script: str) -> dict:
    """把所有指标算成一份字典，CLI 与 finalize 共用。"""
    chars = _n(script)
    quotes = _quotes(script)
    q_chars = sum(_n(q) for q in quotes)
    clauses = _clauses(script)
    sents = _sentences(script)
    commas = [_COMMA.findall(s).__len__() for s in sents]

    ratio, longest = _short_run_ratio(clauses)
    heavy = {w: script.count(w) for w in _HEAVY if w in script}
    preach = [w for w in _PREACH if w in script]
    dup = ["／".join(g) for g in _SYNONYMS if sum(1 for w in g if w in script) >= 2]

    return {
        "chars": chars,
        "quote_count": len(quotes),
        "quote_chars": q_chars,
        "quote_ratio": round(q_chars / chars, 4) if chars else 0.0,
        "clause_count": len(clauses),
        "clause_mean": round(chars / len(clauses), 2) if clauses else 0.0,
        "short_run_ratio": ratio,
        "short_run_longest": longest,
        "sentence_count": len(sents),
        "comma_mean": round(sum(commas) / len(commas), 2) if commas else 0.0,
        "comma_max": max(commas) if commas else 0,
        "heavy": heavy,
        "heavy_n": len(heavy),
        "preach": preach,
        "preach_n": len(preach),
        "synonym_dup": dup,
        "syn_n": len(dup),
    }


def scan(script: str, source: str = "") -> list[tuple[str, str]]:
    """返回 [(级别, 说明)]，级别恒为 "warn"——文风问题不拦落盘。

    `source` 给了就与原文对照（更准：洗稿的毛病是"比原文更碎、更绕"，
    而不是"碎到某个绝对值"）；没给就退回绝对阈值。干净文稿返回空列表。
    """
    if not script.strip():
        return []
    m = metrics(script)
    src = metrics(source) if source.strip() else None
    out: list[tuple[str, str]] = []

    # ---- 1. 对白有没有丢 ----
    # 只在原文确实有对话时判：尸女原文本身 0%，逼它补引语等于逼它编台词。
    if src and src["quote_ratio"] >= TARGET["quote_src_min"]:
        if m["quote_ratio"] < src["quote_ratio"] * TARGET["quote_drop"]:
            out.append(("warn",
                        f"对白丢了：原文直接引语 {src['quote_count']} 处、占 "
                        f"{src['quote_ratio']:.1%}，成稿只剩 {m['quote_count']} 处、"
                        f"{m['quote_ratio']:.1%}。原文是让人开口，成稿改成了转述"
                        "——骂人、喊人、求饶、被当众揭穿那几句，还给人物自己说"))
    elif not src and m["quote_count"] < TARGET["quote_abs"]:
        out.append(("warn",
                    f"直接引语只有 {m['quote_count']} 处（建议 ≥{TARGET['quote_abs']}）。"
                    "全篇转述会变成一个人从头说明到底"))

    # ---- 2. 是不是比原文更碎 ----
    if src:
        if m["short_run_ratio"] > src["short_run_ratio"] + TARGET["clause_margin"]:
            out.append(("warn",
                        f"比原文更碎：{m['short_run_ratio']:.1%} 的分句挤在"
                        f"「连续 3 个以上 ≤10 字」的串里，原文是 "
                        f"{src['short_run_ratio']:.1%}，最长一串 {m['short_run_longest']} 个"
                        f"（原文 {src['short_run_longest']} 个）。"
                        "这就是「一直小口换气却不肯停」的来源"))
    elif m["short_run_ratio"] > TARGET["clause_abs"]:
        out.append(("warn",
                    f"碎句连串 {m['short_run_ratio']:.1%}"
                    f"（上限 {TARGET['clause_abs']:.0%}），最长 {m['short_run_longest']} 个"))

    # ---- 3. 逗号是不是比原文密 ----
    cap = (max(src["comma_mean"] * TARGET["comma_ratio"] + TARGET["comma_pad"],
               TARGET["comma_floor"]) if src else TARGET["comma_abs"])
    max_cap = max(src["comma_max"], TARGET["comma_max"]) if src else TARGET["comma_max"]
    why: list[str] = []
    if m["comma_mean"] > cap:
        extra = f"（原文 {src['comma_mean']}）" if src else ""
        why.append(f"每句平均 {m['comma_mean']} 个{extra}，上限 {cap:.1f}")
    if m["comma_max"] > max_cap:
        why.append(f"最长一句 {m['comma_max']} 个，上限 {max_cap}")
    if why:
        out.append(("warn", "逗号过密：" + "；".join(why)
                    + "。一句话最多 3 个逗号，说完就句号"))

    if m["heavy"]:
        items = "、".join(f"{w}（→{_HEAVY[w]}）×{n}" for w, n in
                         list(m["heavy"].items())[:_MAX_PER_KIND])
        out.append(("warn", f"生僻典故词 {len(m['heavy'])} 类：{items}。"
                            "听众要停下来翻译一遍才懂，换成人话"))

    if m["preach"]:
        out.append(("warn",
                    "直接称呼听众：" + "、".join(m["preach"][:_MAX_PER_KIND])
                    + "。银发听众想听故事，不想被训话；感慨一句收住即可"))

    # 同义重复只在"比原文更多"时才算洗稿的错：尸女原文自己就有 1 组。
    if m["synonym_dup"] and (not src or len(m["synonym_dup"]) > len(src["synonym_dup"])):
        out.append(("warn",
                    "同义重复：" + "、".join(m["synonym_dup"][:_MAX_PER_KIND])
                    + "。同一个意思换着词说两遍，听众会以为在讲两件事"))

    return out
