"""专名脱敏：把人名、地名、招牌换成虚构名。

**为什么单独一步，而不塞进洗稿 prompt**

1. 替换必须**字面且穷尽**。同一个人的全名、小名、带姓称呼散在几千字里（陈瑶/小瑶/
   陈姐），让 LLM 边写边改名，它一定漏。程序做全文替换才可靠。
2. 改完要能回溯。映射表落 `rename.json`，谁被改成了谁一眼可见，改坏了能改回来。
3. `factcheck.scan()` 拿"这个姓在原文里出现过"当判据，改名后必然全量误报。所以派生
   一份**别名原文**（原文按映射替换后的版本）作为下游所有比对的基准——factcheck、
   dedup、骨架抽取全部对着它比对，不再对着原始 source.txt。

**替换方式**：一次正则扫描，按键长降序排（"陈瑶"先于"瑶"）。逐个 `str.replace` 会
连锁——A→B 之后 B 又被当成另一个词条再换一遍。单次扫描不会。

**不做的事**：不改亲属称谓、职务、器物、数目。那些不是指纹，改了伤事实。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .config import PROMPTS_DIR
from .project import Project

TEMPLATE = "01a_rename.md"

#: 落盘文件名。和 prompts/ 的编号同一套顺序，但不走 llmstage 的固定字典——
#: 分片阶段一个 stage 对应多个文件，固定字典装不下。
MAP_NAME = "rename.json"


# ---- 路径 ----

def map_path(project: Project) -> Path:
    return project.root / MAP_NAME


def prompt_path(project: Project) -> Path:
    """工程目录下的 prompt 文件，命名与仓库模板同号，便于对照。"""
    return project.root / "prompts" / TEMPLATE


def raw_path(project: Project) -> Path:
    return project.root / "raw" / "01a_rename.json"


# ---- Prompt ----

def build_prompt(source_text: str) -> str:
    """模板 + 原文。每次重拼，不复用旧快照。"""
    tpl = (PROMPTS_DIR / TEMPLATE).read_text(encoding="utf-8")
    return tpl + "\n" + source_text.strip() + "\n"


# ---- 解析 ----

def _strip_fence(raw: str) -> str:
    """剥 ```json 围栏。模型很爱加，加了就解析失败。"""
    t = raw.strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)\n```", t, flags=re.S)
    return m.group(1).strip() if m else t


def parse(raw: str) -> tuple[dict[str, str], list[dict]]:
    """LLM 返回 → (映射表, 明细)。解析不了直接报错，不静默吞掉。

    只收 old/new 都非空、且 old != new 的条目——模型偶尔会把"不需要改"的也列进来。
    """
    data = json.loads(_strip_fence(raw))
    mapping: dict[str, str] = {}
    entries: list[dict] = []
    for key in ("people", "places", "others"):
        for item in data.get(key) or []:
            old = str(item.get("old", "")).strip()
            new = str(item.get("new", "")).strip()
            if not old or not new or old == new:
                continue
            mapping[old] = new
            entries.append({"kind": key, "old": old, "new": new,
                            "note": str(item.get("note", ""))})
    return mapping, entries


def save_map(project: Project, raw: str) -> dict:
    """先落 LLM 原文（失败也不丢），再解析落映射表。"""
    project.raw.mkdir(parents=True, exist_ok=True)
    raw_path(project).write_text(raw, encoding="utf-8")
    mapping, entries = parse(raw)
    if not mapping:
        raise ValueError("专名映射是空的：模型没抽出任何需要改的名字。"
                         "确认原文里确实有人名地名，或检查返回的 JSON 结构。")
    map_path(project).write_text(
        json.dumps({"mapping": mapping, "entries": entries},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {"mapping": mapping, "entries": entries}


def load_map(project: Project) -> dict[str, str] | None:
    p = map_path(project)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8-sig")).get("mapping") or None


# ---- 替换 ----

def apply(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    """按映射做一次全文替换，返回 (新文本, 替换处数)。

    单次正则扫描 + 键长降序：长的先匹配，避免"陈瑶"被"瑶"先吃掉，也避免 A→B 之后
    B 又被换第二遍。
    """
    if not mapping:
        return text, 0
    keys = sorted(mapping, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(k) for k in keys))
    hits = 0

    def repl(m: re.Match) -> str:
        nonlocal hits
        hits += 1
        return mapping[m.group(0)]

    return pattern.sub(repl, text), hits


def alias_text(project: Project, source_text: str | None = None) -> str:
    """别名原文：原文按映射替换后的版本。没有映射时原样返回。

    下游（factcheck / dedup / 骨架）一律对着它比对——改名之后，原始 source.txt
    里的名字在成稿里已经不存在了，再拿原文当基准会全量误报。
    """
    text = source_text
    if text is None:
        text = project.source.read_text(encoding="utf-8-sig")
    mapping = load_map(project)
    if not mapping:
        return text
    return apply(text, mapping)[0]
