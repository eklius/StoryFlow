"""剧级风格串（v2 P0-2，2026-11-30 新建）。

**为什么单独一个文件**：v1 的画面风格串写死在 `prompts/profiles/*.md` 的 yaml 里，
一份 profile 被多部剧共用 —— 11、14、15 号都选 `realist-elder-family`，于是三部剧
的出图提示词末尾**逐字相同**。这就是用户说的「我的出图风格现在都是一样的，看着很呆板」
的代码级根因（不是模型随机，是提示词本来就一样）。

用户的定案（2026-11-30 10:52 确认「可以」）：
**风格按文稿背景走，每部剧都不一样；由 Agent 读完文稿先推出来，人在「风格确认」
关卡点头之后才允许跑 S3。**

三级取值，**只取一个、不叠加**（见 `shots._shot_suffix`）：

    ① 剧级 workspace/<剧>/style.json 的 style_suffix   ← v2 新剧走这条
    ② prompts/profiles/<profile>.md 的 style_suffix     ← 兜底（profile 是题材档，不是单剧档）
    ③ image.required_suffix                             ← 只服务 v1 老工程（写死 1980s）

**为什么不删 ③**：12/13 号等老工程重跑还要靠它，而且它必须和 `prompts/02_shots.md`
里的展示文本一字不差（差一个字符 `shots.py` 就 raise）。新剧通过「init 必填
shots.profile」从入口就堵死了走它的路。

`style.json` 长这样（5 个空 + 1 句风格串 + 差异记录）：

    {
      "style_fingerprint_id": "style-20261130-001",
      "place_era": "台南城市、现代：老公寓、菜市场、公园",
      "place_era_negative": "不能画土砖房、炕、农村院子",
      "lights": [{"light_key": "neutral_daylight", "share": 0.6}, ...],
      "warm_share": 0.15,
      "color_mood": "中性偏冷、克制、冷静",
      "character_lock": {"主角": "...", "配角": "..."},
      "key_props": ["房產證", "紅棗茶"],
      "cover_scene": "...",
      "style_suffix": ", a restrained present-day urban Chinese realist photograph, ...",
      "diff_vs_previous": {"changed": ["place_era", "color_mood", "key_props"],
                           "note": "上一部是农村暖黄，本剧冷调"}
    }
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .config import WORKSPACE

STYLE_NAME = "style.json"

#: 必须有的文本字段（空着 = 风格没定，不许跑 S3）
REQUIRED_TEXT = ("place_era", "color_mood", "style_suffix")

#: 必须有的非空列表 / 映射
REQUIRED_COLL = ("lights", "key_props", "character_lock")

#: 两部剧的风格串词袋相似度上限。超过 = 风格没换，报 STYLE_TOO_SIMILAR。
SIMILAR_MAX = 0.75

#: 写了 `series`（系列续集，人物不能换）时放宽到这个值。
SIMILAR_MAX_SERIES = 0.85

#: 暖调占比上限，与 shots.WARM_SHARE_MAX 同口径（那边是分镜实测，这边是风格意图）。
WARM_SHARE_MAX = 0.60

#: 词袋去停用词：只留形容画面/光线/材质的实词，介词与冠词会把相似度虚抬。
_STOP = {
    "a", "an", "the", "and", "or", "of", "in", "on", "at", "to", "for", "with",
    "from", "by", "as", "is", "are", "was", "were", "be", "been", "being",
    "this", "that", "these", "those", "it", "its", "their", "his", "her",
    "no", "not", "very", "more", "most", "less", "than", "then", "when",
    "which", "who", "what", "while", "into", "over", "under", "through",
    "around", "between", "against", "about", "after", "before", "during",
}
_WORD = re.compile(r"[a-z][a-z'\-]{2,}")


def path(project) -> Path:
    """`workspace/<剧>/style.json`。`project` 可以是名字或 Project。"""
    name = project if isinstance(project, str) else getattr(project, "name", "")
    return WORKSPACE / name / STYLE_NAME


def load(project) -> dict | None:
    """读剧级风格档。没有这个文件返回 None（老剧 = 没写过）。"""
    p = path(project)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{p} 读不出来：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{p} 顶层必须是对象")
    return data


def suffix_of(data: dict | None) -> str:
    """从风格档里取那一句英文串（没有就是空串）。"""
    if not isinstance(data, dict):
        return ""
    return str(data.get("style_suffix") or "").strip()


def words(text: str) -> set[str]:
    """英文风格串 → 实词集合（小写、去停用词、长度 ≥3）。"""
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


def similarity(a: str, b: str) -> float:
    """两个风格串的词袋 Jaccard。空串对任何东西都算 0（没有可比性）。"""
    sa, sb = words(a), words(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _warm_keys() -> set[str]:
    """暖调 light_key 集合，从 shots.LIGHT_KEYS 推（唯一词表在那边，这里不另立一套）。"""
    from .shots import LIGHT_KEYS
    return {k for k, temp in LIGHT_KEYS.items() if temp == "warm"}


def validate(data: dict | None, *, where: str = "style.json") -> list[str]:
    """校验风格档，返回问题清单（空 = 通过）。**只报不抛**，由调用方决定拦不拦。"""
    problems: list[str] = []
    if not isinstance(data, dict) or not data:
        return [f"{where} 是空的：5 个空 + 1 句风格串都必须填"]

    for k in REQUIRED_TEXT:
        if not str(data.get(k) or "").strip():
            problems.append(f"缺 {k}（必填，空着就是风格没定）")
    for k in REQUIRED_COLL:
        v = data.get(k)
        if not v:
            problems.append(f"缺 {k}（必填）")

    # ---- 风格串本身的格式（与 shot_profile._check 同口径） ----
    suf = suffix_of(data)
    if suf:
        if not suf.endswith((".", "。", ",")):
            problems.append(f"style_suffix 必须以英文句号收尾（现在结尾 {suf[-12:]!r}）")
        if "{" in suf or "}" in suf:
            problems.append("style_suffix 里有 { } 占位符，会被原样画进图（v1 踩过）")
        low = suf.lower()
        if "no text" in low or "no letters" in low:
            problems.append("style_suffix 里不要写防文字句（程序有 NO_TEXT_TAIL 统一追加，写重了会两句）")
        if not re.search(r"\b(present-day|1990s|1980s|1970s|2000s|2010s)\b", suf, re.I):
            problems.append("style_suffix 缺年代锚（present-day / 1990s / 1980s 三选一，"
                            "别写 timeless / vintage —— 那是「看起来像旧照片」的根源）")

    # ---- 光 ----
    from .shots import LIGHT_KEYS, MIN_LIGHT_KINDS
    lights = data.get("lights")
    if isinstance(lights, list) and lights:
        warm = _warm_keys()
        total = 0.0
        seen: list[str] = []
        warm_share = 0.0
        for i, item in enumerate(lights):
            if not isinstance(item, dict):
                problems.append(f"lights[{i}] 必须是 {{light_key, share}}")
                continue
            key = str(item.get("light_key") or "").strip()
            if key not in LIGHT_KEYS:
                problems.append(f"lights[{i}] 的 light_key={key!r} 不认识，可选："
                                + "、".join(LIGHT_KEYS))
                continue
            try:
                share = float(item.get("share"))
            except (TypeError, ValueError):
                problems.append(f"lights[{i}] 的 share 不是数字")
                continue
            if not (0 < share <= 1):
                problems.append(f"lights[{i}] 的 share={share:g} 应在 (0, 1]")
            total += share
            if key in warm:
                warm_share += share
            if key not in seen:
                seen.append(key)
        if abs(total - 1.0) > 0.05:
            problems.append(f"lights 的 share 合计 {total:.2f}，应约等于 1")
        if len(seen) < MIN_LIGHT_KINDS:
            problems.append(f"lights 只有 {len(seen)} 种光，至少要 {MIN_LIGHT_KINDS} 种"
                            "（全片一种光就是「看着呆板」的成因）")
        declared = data.get("warm_share")
        if declared is not None:
            try:
                if abs(float(declared) - warm_share) > 0.05:
                    problems.append(f"warm_share 写的是 {float(declared):.2f}，"
                                    f"按 lights 推算是 {warm_share:.2f}，对不上")
            except (TypeError, ValueError):
                problems.append("warm_share 不是数字")
        if warm_share > WARM_SHARE_MAX + 1e-6:
            problems.append(f"暖调占比 {warm_share:.0%} 超过上限 {WARM_SHARE_MAX:.0%}"
                            "（2026-11-27 的「满屏暖黄」就是这么来的）")
        if isinstance(declared, (int, float)) and float(declared) > WARM_SHARE_MAX + 1e-6:
            problems.append(f"warm_share={float(declared):.0%} 超过上限 {WARM_SHARE_MAX:.0%}")

    if not isinstance(data.get("key_props"), list):
        problems.append("key_props 必须是列表（本剧独有的 3–5 个道具）")
    elif len(data["key_props"]) < 3:
        problems.append(f"key_props 只有 {len(data['key_props'])} 个，至少要 3 个")
    if not isinstance(data.get("character_lock"), dict):
        problems.append("character_lock 必须是 {角色: 英文锁定句} 的对象")
    return problems


def previous_style(project, *, skip: str = "") -> tuple[str, str, dict] | None:
    """找「上一部剧」的风格档，用来比相似度。

    口径：workspace 下**其他**剧里 `style.json` mtime 最新的那一个。
    不看剧号、不看是否上传——只问「这个人的上一部剧长什么样」。
    返回 `(剧名, 风格串, 整份 data)`；一部都没有返回 None。
    """
    cur = skip or (project if isinstance(project, str) else getattr(project, "name", ""))
    if not WORKSPACE.is_dir():
        return None
    best: tuple[float, str, dict] | None = None
    for d in WORKSPACE.iterdir():
        if not d.is_dir() or d.name == cur or d.name.startswith(("_", ".")):
            continue
        p = d / STYLE_NAME
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        mtime = p.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, d.name, data)
    if best is None:
        return None
    _, name, data = best
    return name, suffix_of(data), data


def too_similar(project, data: dict) -> tuple[float, str, str] | None:
    """本剧风格 vs 上一部剧。太像就返回 `(相似度, 上一部剧名, 上一部的串)`。

    阈值：默认 0.75；写了 `series`（系列续集）放宽到 0.85 —— 续集人物不能换，
    但光、地方、道具仍然该变，所以不是免检。
    """
    suf = suffix_of(data)
    if not suf:
        return None
    prev = previous_style(project)
    if prev is None:
        return None
    prev_name, prev_suf, _ = prev
    sim = similarity(suf, prev_suf)
    limit = SIMILAR_MAX_SERIES if data.get("series") else SIMILAR_MAX
    if sim > limit:
        return sim, prev_name, prev_suf
    return None


def ensure_ok(project, *, stage: str = "shots") -> dict:
    """S3 之前调用：读风格档 → 校验 → 查相似度。不通过直接 raise。

    返回风格档本身（`shots` 用它取 style_suffix）。
    老剧（没有 style.json）**放行并只告警**：v2 上线前建的工程不该被强制补档，
    它们的风格串走 profile 那一级，与今天完全一致。
    """
    from .config import get_current_project
    name = project if isinstance(project, str) else getattr(project, "name", "")
    data = load(name)
    if data is None:
        import sys
        print(f"⚠ {name} 没有 style.json，风格走 profile 那一级"
              "（多部剧共用同一份 profile 时，画面会逐字相同）", file=sys.stderr)
        return {}

    problems = validate(data, where=f"{name}/{STYLE_NAME}")
    if problems:
        raise ValueError(
            f"{name} 的风格档没过校验，先补全再跑 {stage}：\n  - "
            + "\n  - ".join(problems))

    hit = too_similar(name, data)
    if hit:
        sim, prev_name, prev_suf = hit
        limit = SIMILAR_MAX_SERIES if data.get("series") else SIMILAR_MAX
        raise ValueError(
            f"STYLE_TOO_SIMILAR：本剧风格串与《{prev_name}》的相似度 {sim:.0%}，"
            f"上限 {limit:.0%} —— 等于没换风格，出图会和上一部剧看起来一样。\n"
            f"  本剧：{suffix_of(data)}\n"
            f"  上剧：{prev_suf}\n"
            "  改法：换地方/年代/季节/主光方向/色温/材质/构图密度里的任意三项，"
            "并把差异写进 diff_vs_previous。系列续集（人物不能换）请在 style.json "
            "里写 \"series\": \"<前作剧名>\"，阈值放宽到 85%。")
    return data


def write_template(project, *, force: bool = False) -> Path:
    """写一份空模板，等人填。已存在且没 force 就原样返回。"""
    p = path(project)
    if p.is_file() and not force:
        return p
    tpl = {
        "_说明": "剧级风格串（v2）。5 个空 + 1 句 style_suffix 必填，填完跑 "
                 "`run.bat style <剧>` 校验，再在「风格确认」关卡给人看过才允许跑 S3。",
        "style_fingerprint_id": "",
        "place_era": "",
        "place_era_negative": "",
        "lights": [],
        "warm_share": 0,
        "color_mood": "",
        "character_lock": {},
        "key_props": [],
        "cover_scene": "",
        "style_suffix": "",
        "diff_vs_previous": {"changed": [], "note": ""},
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(tpl, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def page(project) -> str:
    """「风格确认」关卡要给人看的一页（Markdown 文本）。

    内容：5 个空 + 风格串英文原文 + 与上一部剧的差异对比。
    """
    name = project if isinstance(project, str) else getattr(project, "name", "")
    data = load(name)
    if data is None:
        return (f"《{name}》还没有 style.json。\n"
                "S3 之前必须建：读文稿推出 5 个空 + 1 句风格串，写进 "
                f"workspace/{name}/style.json，再跑 `run.bat style {name}` 校验。")
    lines = [f"# 风格确认 · {name}", ""]
    lines.append(f"- **地方 / 年代**：{data.get('place_era') or '（空）'}")
    neg = str(data.get("place_era_negative") or "").strip()
    if neg:
        lines.append(f"- **不能出现**：{neg}")
    lights = data.get("lights") or []
    if lights:
        parts = [f"{x.get('light_key')} {float(x.get('share') or 0):.0%}"
                 for x in lights if isinstance(x, dict)]
        lines.append("- **主光**：" + "，".join(parts))
    lines.append(f"- **颜色 / 情绪**：{data.get('color_mood') or '（空）'}")
    locks = data.get("character_lock") or {}
    if locks:
        lines.append("- **人物锁定**：")
        for k, v in locks.items():
            lines.append(f"  - {k}：{v}")
    props = data.get("key_props") or []
    if props:
        lines.append("- **关键道具**：" + "、".join(str(x) for x in props))
    lines.append(f"- **封面场景**：{data.get('cover_scene') or '（空）'}")
    lines += ["", "**本剧风格串（英文原文，会逐条追加到每张图）**：", "",
              "```", suffix_of(data) or "（空）", "```"]

    prev = previous_style(name)
    if prev:
        prev_name, prev_suf, _ = prev
        sim = similarity(suffix_of(data), prev_suf)
        limit = SIMILAR_MAX_SERIES if data.get("series") else SIMILAR_MAX
        flag = "✅ 通过" if sim <= limit else "❌ 太像（STYLE_TOO_SIMILAR）"
        lines += ["", f"**与上一部《{prev_name}》的差异**：词袋相似度 {sim:.0%}"
                      f"（上限 {limit:.0%}）→ {flag}"]
        lines.append(f"上一部：`{prev_suf}`")
        diff = data.get("diff_vs_previous") or {}
        changed = diff.get("changed") or []
        if changed:
            lines.append("换了：" + "、".join(str(x) for x in changed))
        if diff.get("note"):
            lines.append("说明：" + str(diff["note"]))
    else:
        lines += ["", "**与上一部剧的差异**：workspace 里还没有别的 style.json，本次是第一部。"]

    problems = validate(data, where=f"{name}/{STYLE_NAME}")
    lines += ["", "**校验**：" + ("✅ 全部通过" if not problems else "❌ " + str(len(problems)) + " 项")]
    for p_ in problems:
        lines.append(f"- {p_}")
    return "\n".join(lines)
