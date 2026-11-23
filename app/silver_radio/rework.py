"""S1 返工：把超标的段落拆成骨架，从零重写，替换回成稿。

**为什么需要返工这一步**

整篇一次洗稿时，模型会"开头认真改、后面滑回原文"。实测尸女四段
67.6% → 85.4% → 83.4% → 89.6%，最长一段连续 312 字与原文完全相同。这不是模型不行，
是整篇生成必然的注意力衰减。

**为什么返工要"抽骨架再重写"，而不是"再改一遍"**

只要原文还在上下文里，模型就会抄——它做的是"最小改动"，这是最省力的路径。
所以要切成两跳：
    原文段 → 骨架（JSON，只留情节与硬事实，一个原句都不留）→ 重写（看不到原文）
物理隔离之后，重写出来的句子不可能和原文重合，因为生成时根本没有原文可抄。

**为什么只返工超标段，不整篇重来**

整篇重来既贵，又会把已经改好的段落改坏——那些段落的 13 字重合率已经 0.3% 了。
返工只动病灶，其余段落一个字不碰。

**段与段怎么对齐**：按成稿切段（段长 2500 汉字，切点落在句末），再按字数比例映射到
原文区间。前提是 S1 保持顺叙——现有 prompt 就是这么要求的，没有倒叙重排。

**自动回滚**：重写结果如果比原段更差（等级上升）或字数骤降（不足 90%），直接丢弃，
成稿保持原样。宁可这一版不达标，也不能让稿子变差。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from . import dedup, rename
from .config import PROMPTS_DIR
from .project import Project

STATE_NAME = "rework.json"
SKELETON_TPL = "01b_skeleton.md"
REWRITE_TPL = "01c_rewrite.md"
STYLE_TPL = "00_style.md"

_RANK = {"ok": 0, "warn": 1, "block": 2}
_FENCE = re.compile(r"^```(?:json|text|markdown)?\s*|\s*```$", re.I | re.M)


# ---- 路径 ----

def state_path(project: Project) -> Path:
    return project.root / STATE_NAME


def skeleton_prompt_path(project: Project, index: int) -> Path:
    return project.prompts / f"01b_skeleton_{index:02d}.md"


def skeleton_raw_path(project: Project, index: int) -> Path:
    return project.raw / f"01b_skeleton_{index:02d}.json"


def rewrite_prompt_path(project: Project, index: int) -> Path:
    return project.prompts / f"01c_rewrite_{index:02d}.md"


def rewrite_raw_path(project: Project, index: int) -> Path:
    return project.raw / f"01c_rewrite_{index:02d}.txt"


# ---- 工具 ----

def _han(text: str) -> str:
    return dedup.norm(text)


def _clean(raw: str) -> str:
    """剥围栏、把段内换行接回一句（本流程要求全文一段）。"""
    t = _FENCE.sub("", raw.strip()).strip()
    return re.sub(r"\s*\n\s*", "", t).strip()


def style_text(project: Project) -> str:
    """风格样例：工程内的覆盖仓库默认值，方便单本改语气。"""
    local = project.prompts / STYLE_TPL
    p = local if local.is_file() else PROMPTS_DIR / STYLE_TPL
    return p.read_text(encoding="utf-8-sig").strip()


def _source_span(source: str, start: int, end: int, script_len: int) -> tuple[int, int]:
    """成稿区间按字数比例映射到原文区间，再扩到句号边界。

    比例映射成立的前提是顺叙改写（现有 S1 prompt 就是顺叙）。扩到句界是为了不把
    一句话劈成两半——切在半句上，骨架会漏掉半句的事实。
    """
    if script_len <= 0 or not source:
        return 0, len(source)
    a = max(0, min(len(source), int(len(source) * start / script_len)))
    b = max(a, min(len(source), int(len(source) * end / script_len)))
    left = source.rfind("。", 0, a)
    left = left + 1 if left >= 0 else 0
    right = source.find("。", b)
    right = right + 1 if right >= 0 else len(source)
    return left, right


# ---- 1. 体检并落计划 ----

def plan(project: Project, *, size: int = dedup.SEG_CHARS,
         force: bool = False) -> dict:
    """跑一次体检，把每段的情况落 `rework.json`，返回体检结果。

    `force` 只影响要不要抛错：不 force 时，全部段落都通过就直接返回，不生成施工单。
    """
    if not project.script.is_file():
        raise FileNotFoundError(f"没有定稿 {project.script}，先跑 S1 洗稿")
    if not project.source.is_file():
        raise FileNotFoundError(f"没有原始故事 {project.source}，无从对照")

    script = project.script.read_text(encoding="utf-8-sig")
    source = rename.alias_text(project)
    rep = dedup.report(source, script, size=size)

    state = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "size": size,
        "script_len": len(script),
        "rate13": rep["rate13"],
        "rate4": rep["rate4"],
        "lcs": rep["lcs"],
        "segments": [],
    }
    for seg in rep["detail"]:
        a, b = _source_span(source, seg["start"], seg["end"], len(script))
        state["segments"].append({
            "index": seg["index"],
            "start": seg["start"],
            "end": seg["end"],
            "chars": seg["chars"],
            "level": seg["level"],
            "rate13": round(seg["rate13"], 4),
            "lcs": seg["lcs"],
            "head": seg["head"],
            "src_start": a,
            "src_end": b,
            "src_chars": len(_han(source[a:b])),
        })
    state_path(project).write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    return {**rep, "state": str(state_path(project)), "ok": not rep["need"]}


def load_state(project: Project) -> dict | None:
    p = state_path(project)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8-sig"))


def _segment(project: Project, index: int) -> dict:
    state = load_state(project)
    if not state:
        raise FileNotFoundError("还没有施工单，先跑 dedup / rework plan")
    for seg in state["segments"]:
        if seg["index"] == index:
            return seg
    raise KeyError(f"没有第 {index} 段（共 {len(state['segments'])} 段，从 0 起）")


def status(project: Project) -> list[dict]:
    """每段进度：待抽骨架 / 待重写 / 已完成 / 已通过。"""
    state = load_state(project)
    if not state:
        return []
    out = []
    for seg in state["segments"]:
        i = seg["index"]
        out.append({
            **seg,
            "has_skeleton": skeleton_raw_path(project, i).is_file(),
            "has_rewrite": rewrite_raw_path(project, i).is_file(),
        })
    return out


# ---- 2. 抽骨架 ----

def build_skeleton_prompt(project: Project, index: int) -> Path:
    """给第 index 段生成骨架 Prompt。原文用**别名版**，名字已经是最终名。"""
    seg = _segment(project, index)
    source = rename.alias_text(project)
    chunk = source[seg["src_start"]:seg["src_end"]].strip()
    if not chunk:
        raise ValueError(f"第 {index} 段映射到原文后是空的，检查 source.txt 是否为空")
    tpl = (PROMPTS_DIR / SKELETON_TPL).read_text(encoding="utf-8")
    text = tpl + "\n" + chunk + "\n"
    project.prompts.mkdir(parents=True, exist_ok=True)
    p = skeleton_prompt_path(project, index)
    p.write_text(text, encoding="utf-8")
    return p


def check_skeleton(project: Project, index: int, raw: str) -> dict:
    """解析骨架 JSON，落 `raw/01b_skeleton_NN.json`。

    必填字段缺一个就报错——骨架是下游唯一的依据，缺 `beats` 或 `facts` 等于没抽。
    """
    t = _FENCE.sub("", raw.strip()).strip()
    data = json.loads(t)
    for key in ("beats", "facts"):
        if not data.get(key):
            raise ValueError(f"骨架缺 `{key}`：这两项是重写的唯一依据，不能为空")
    if not data.get("scene"):
        raise ValueError("骨架缺 `scene`：一句话说明这段在讲什么，用来给重写定调")
    project.raw.mkdir(parents=True, exist_ok=True)
    skeleton_raw_path(project, index).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def load_skeleton(project: Project, index: int) -> dict | None:
    p = skeleton_raw_path(project, index)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8-sig"))


# ---- 3. 写重写 Prompt ----

def build_rewrite_prompt(project: Project, index: int) -> Path:
    """骨架 + 风格样例 → 重写 Prompt。**不含原文**，这是不重合的根本原因。"""
    seg = _segment(project, index)
    sk = load_skeleton(project, index)
    if not sk:
        raise FileNotFoundError(f"第 {index} 段还没抽骨架，先跑 skeleton")

    tpl = (PROMPTS_DIR / REWRITE_TPL).read_text(encoding="utf-8")
    text = (tpl
            .replace("<<CHARS>>", str(max(seg["src_chars"], seg["chars"])))
            .replace("<<STYLE>>", style_text(project))
            .replace("<<SKELETON>>", json.dumps(sk, ensure_ascii=False, indent=2)))
    project.prompts.mkdir(parents=True, exist_ok=True)
    p = rewrite_prompt_path(project, index)
    p.write_text(text, encoding="utf-8")
    return p


# ---- 4. 替换并复验 ----

def apply_rewrite(project: Project, index: int, raw: str, *,
                  force: bool = False) -> dict:
    """把重写结果替换回成稿对应区间，然后立刻复验这一段。

    回滚规则（宁可这一版不达标，也不让稿子变差）：
    - 等级上升（ok→warn→block）：丢弃
    - 字数不足原段 90%：丢弃（靠删内容降重是最常见的作弊方式）
    `force=True` 跳过这两条，但会把警告写进返回值。

    **已上线的工程一律拒绝**（不给 force 后门）：返工改的是 script.txt，
    而这一版已经在平台上了，改完下游全部对不上、发布版也收不回来。
    确实要重做，先 `py -m silver_radio publish <名> --undo` 显式解冻。
    """
    pub = project.published()
    if pub:
        raise ValueError(
            f"工程 {project.root.name} 于 {pub['at'][:10]} 已上线，返工已冻结。\n"
            "  确需返工请先解冻（解冻后已发布版本不会自动更新）：\n"
            f"  py -m silver_radio publish {project.root.name} --undo")
    seg = _segment(project, index)
    text = _clean(raw)
    if not text:
        raise ValueError("重写结果是空的")

    script = project.script.read_text(encoding="utf-8-sig")
    start, end = seg["start"], seg["end"]
    if script[start:end].strip() == "":
        raise ValueError(f"第 {index} 段的区间在成稿里定位不到，重新跑一次 plan")

    src = rename.alias_text(project)
    new_han = len(_han(text))
    min_chars = int(seg["chars"] * 0.9)
    new_rate = dedup.ngram_rate(_han(src), _han(text), dedup.DEFAULT_N)
    new_lcs = len(dedup.longest_common(_han(src), _han(text)))
    new_level = ("block" if new_rate >= dedup.BLOCK_RATE13 or new_lcs >= dedup.BLOCK_LCS
                 else "warn" if new_rate >= dedup.WARN_RATE13 or new_lcs >= dedup.WARN_LCS
                 else "ok")

    problems = []
    if _RANK[new_level] > _RANK[seg["level"]]:
        problems.append(f"重合度反而变差（{seg['level']} → {new_level}，"
                        f"{seg['rate13']:.1%} → {new_rate:.1%}）")
    if new_han < min_chars:
        problems.append(f"字数掉到 {new_han}，不足原段 {seg['chars']} 的 90%（删内容不能叫降重）")
    if problems and not force:
        raise ValueError(
            f"第 {index} 段重写结果不采用：\n  - " + "\n  - ".join(problems)
            + "\n成稿未改动。可以重写一次，或加 --force 强行收下。")

    project.script.write_text(script[:start] + text + script[end:], encoding="utf-8")
    project.raw.mkdir(parents=True, exist_ok=True)
    rewrite_raw_path(project, index).write_text(raw, encoding="utf-8")

    after = plan(project, size=int((load_state(project) or {}).get("size",
                                                                  dedup.SEG_CHARS)),
                 force=True)
    seg_after = next((s for s in after["detail"] if s["index"] == index), None)
    return {
        "index": index,
        "level_before": seg["level"],
        "level_after": new_level,
        "rate13_before": seg["rate13"],
        "rate13_after": round(new_rate, 4),
        "lcs_before": seg["lcs"],
        "lcs_after": new_lcs,
        "chars": new_han,
        "forced": bool(problems),
        "warnings": problems,
        "whole": {"rate13": after["rate13"], "lcs": after["lcs"],
                  "need": after["need"]},
        "segment_after": seg_after,
    }


def summary(project: Project) -> str:
    """施工进度一页纸。"""
    st = status(project)
    if not st:
        return "还没有施工单。先跑一次体检（dedup）。"
    total = len(st)
    todo = [s for s in st if s["level"] != "ok"]
    done = [s for s in todo if s["has_rewrite"]]
    lines = [f"{total} 段，需返工 {len(todo)} 段，已完成 {len(done)} 段"]
    for s in st:
        mark = {"ok": "通过", "warn": "建议", "block": "必改"}[s["level"]]
        step = "已完成" if s["has_rewrite"] else ("已抽骨架" if s["has_skeleton"] else "待处理")
        lines.append(f"  #{s['index']} {mark}  {s['rate13']:>6.1%} / {s['lcs']:>3}字"
                     f"  {step:<6}  {s['head']}…")
    return "\n".join(lines)
