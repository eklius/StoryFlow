"""洗稿的事实体检：拿 `source.txt` 对照 `script.txt`，查"改字改了事实"的硬伤。

**为什么有这个模块**（2026-11-18 实例）：原文全篇没有出现一个"姓"字，洗稿却写出
「他媳妇**娘家姓小红**」——把名字（小红）当成了姓氏，句子本身也不通（姓不会叫"小红"
这种双字名）。`prompts/01_polish.md` 原来只约束排版、词汇、自称、标点、多音字，
**一条事实规则都没有**；`polish.check_script()` 只查段落数与禁用格式，`finalize()`
只查字数。于是这类错误 100% 漏网，并且一落盘就顺着 S2 字幕 → S3 分镜 → 成片一路带下去。

**只做"能确证"的三项检查，宁可少报**：

1. **姓氏**（block）——两类真错：① 写成"姓某"而某是两个字的完整名字（把名字当姓，
   如"娘家姓小红"）；② 单字姓在原文里压根没出现过（凭空造姓）。**不能**拿"原文有没有
   '姓'字"当判据：原文的人名本身就带着姓（《不小心》原文全篇无"姓"字，却有"陈远"
   "王仙姑"，成稿写"姓陈""本姓孙"完全正确）。
2. **数目**（warn）——原文带量词的事实数字（两块、七十三岁、二十年）在成稿里找不到，
   说明被改写或含混化了（"七十多岁"）。反向不查：洗稿本来就会加"一步""两下"。
3. **编名**（warn）——成稿"名叫 X / 叫做 X / 唤他 X"里的 X 在原文里没出现过。

本项目以往的教训：警告一多就没人看了。所以拿不准的一律不报，`scan()` 也限制条数。
"""
from __future__ import annotations

import re

_CJK = r"[\u4e00-\u9fff]"

#: "姓王" / "娘家姓李"。抓 1–2 字：抓 3 字会把"娘家姓小红他"这种串进来。
_XING = re.compile(r"(?:娘家)?姓([\u4e00-\u9fff]{1,2})")

#: "名叫小红" / "叫做大民" / "唤他二狗"。只认会明确点名的动词。
_CALL = re.compile(r"(?:名叫|叫做|唤作|唤他|唤她)([\u4e00-\u9fff]{2,3})")

#: 带量词的事实数字，分两组：数字本体 + 量词。比对时先看数字本体在不在，
#: 再看「数字 + 六字内 + 同量词」——「四十九岁」缩成「四十九」不算改事实，
#: 「七十三岁」缩成「七十多岁」才算。
_FACT_UNIT = "岁|年|天|块|碗|炷|支|斤|里"
_NUM_PHRASE = re.compile(rf"([一二三四五六七八九十百千万两0-9]+)({_FACT_UNIT})")

#: 「姓氏」「姓名」这类词不是姓氏声明，直接跳过。
_NOT_A_SURNAME = {"氏", "名", "甚", "什", "么", "字"}

#: 复姓表：两字且在这里面的才算姓，其余两字一律按「把名字当姓」处理。
_COMPOUND_SURNAME = {
    "欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "尉迟", "公孙", "慕容",
    "长孙", "宇文", "司徒", "令狐", "夏侯", "端木", "独孤", "南宫", "西门",
    "轩辕", "百里", "呼延", "澹台", "公冶", "宗政", "濮阳", "淳于", "单于",
}

#: 每类最多报几条，避免把提示刷成噪音。
_MAX_PER_KIND = 4


def _xings(text: str) -> list[tuple[str, str]]:
    """[(匹配全文, 捕获的姓/名)]，按出现顺序去重。

    要躲开两类"不是姓氏声明"的命中：

    - **"姓陈名远"**（姓 + 名，标准介绍句式）：正则会把"陈名"当成两字姓，
      这里发现第二字是 名/氏/字 就只取第一个字。
    - **"百姓人家""同姓"**：前一个字是 百/同/异/外 时不是姓氏声明，跳过。
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in _XING.finditer(text):
        whole = m.group(0)
        if whole in seen:
            continue
        prev = text[m.start() - 1] if m.start() > 0 else ""
        if prev in "百同异外贵豪":
            continue
        cap = m.group(1)
        if cap == "姓氏" or cap in _NOT_A_SURNAME:
            continue
        if len(cap) == 2 and cap[1] in "名氏字":
            cap = cap[0]          # 姓陈名远 → 姓陈
        seen.add(whole)
        out.append((whole, cap))
    return out


def _nums(text: str) -> list[tuple[str, str, str]]:
    """[(数字本体, 量词, 原短语)]，按原短语去重。

    要修一个粘连：人名末尾正好是数字字时会串进来——"李四四十岁" 会抓成 "四四十"。
    中文数字不会以两个同字开头，所以首两字相同就去掉第一个。
    """
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for m in _NUM_PHRASE.finditer(text):
        num, unit = m.group(1), m.group(2)
        while len(num) > 1 and num[0] == num[1]:
            num = num[1:]
        phrase = num + unit
        if phrase in seen:
            continue
        seen.add(phrase)
        out.append((num, unit, phrase))
    return out


def _num_lost(num: str, unit: str, script: str) -> bool:
    """这条事实数字在成稿里算不算丢了。

    单字数字（一/两/三）满篇都是，必须"数字 + 六字内 + 同量词"才算保留；
    两字以上的（四十九、七十三）只要数字本体还在就算保留——
    「四十九岁」缩成「四十九」是正常换气，不是改事实。
    """
    if len(num) >= 2 and num in script:
        return False
    return re.search(rf"{re.escape(num)}[^。，；？！]{{0,6}}{unit}", script) is None


def _calls(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in _CALL.finditer(text):
        key = m.group(1)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def scan(source: str, script: str) -> list[tuple[str, str]]:
    """返回 [(级别, 说明)]，级别是 "block"（硬伤，默认拒绝落盘）或 "warn"。

    `source` 为空（老工程没有 source.txt）时直接返回空列表：无从对照，不误伤。
    """
    if not source.strip() or not script.strip():
        return []

    out: list[tuple[str, str]] = []

    # ---- 1. 姓氏 ----
    # 注意：不能拿「原文有没有'姓'字」当判据——原文的人名本身就带着姓
    # （实测《不小心》原文全篇无"姓"字，却有"陈远""王仙姑""孙某"，
    # 成稿写"姓陈""本姓孙"完全正确）。所以只判两件真错的事：
    #   ① 两字以上、又不是复姓的"姓"（= 把名字当姓：娘家姓小红）
    #   ② 单字姓在原文里压根没出现过（= 凭空造姓）
    for whole, cap in _xings(script):
        if cap in _NOT_A_SURNAME:
            continue
        if len(cap) >= 2:
            if cap in _COMPOUND_SURNAME:
                if cap not in source:
                    out.append(("block",
                                f"成稿写了「{whole}」，但原文里没有这个复姓「{cap}」"))
                continue
            out.append(("block",
                        f"成稿写了「{whole}」：「{cap}」是两个字的完整名字，"
                        "不能当姓用（姓氏是一到两个字，名字不是姓）。"
                        "直接说名字，或改用称呼，不要写“姓某”"))
            continue
        if cap not in source:
            out.append(("block",
                        f"成稿写了「{whole}」，但原文里没有「{cap}」这个字/这个姓"
                        "——姓氏是事实，不许凭空添"))
        if len(out) >= _MAX_PER_KIND:
            break

    # ---- 2. 数目 ----
    lost = [phrase for num, unit, phrase in _nums(source)
            if _num_lost(num, unit, script)]
    if lost:
        out.append(("warn",
                    "原文的数目在成稿里没找到（可能被改写或含混化）："
                    + "、".join(lost[:_MAX_PER_KIND])
                    + "。数目是事实，改成「七十多岁」「几块」就不算原文了"))

    # ---- 3. 编名 ----
    new_names = [n for n in _calls(script) if n not in source]
    if new_names:
        out.append(("warn",
                    "成稿给人物点了原文没有的名字："
                    + "、".join(new_names[:_MAX_PER_KIND])
                    + "。原文没名字就用称呼（表哥、那妇人、当家的年轻人），不许另起名"))

    return out
