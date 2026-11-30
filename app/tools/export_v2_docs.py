"""导出 v2 的开发文档附件：config.md + schemas.md + schemas/*.json。

**为什么用脚本而不是手写**：手写字段表一定会漏、会漂。2026-11-30 校对 r1 文档时，
光 `shots.json` 就漏了 10 个字段（`shot_id` / `duration_seconds` / `emphasis` /
`category` / `beat` / `anchor` / `transition_next` / `subtitle` / `image_prompt` /
`final_prompt`）。机器导出的表不会漏，产物变了重跑一次就同步。

用法（在 app 目录）：

    py tools/export_v2_docs.py --out "C:/Users/<你>/.workbuddy/skills/StoryFlow/references"
    py tools/export_v2_docs.py --out ... --sample 15_她买走我那幅画   # 用哪部剧做样例

产出：
    config.md                 每个配置键 + 它在代码里的出处（真 grep 出来的行号）
    schemas.md                四份结构的字段表（人读）
    schemas/shots.schema.json
    schemas/state.schema.json
    schemas/style.schema.json
    schemas/user_config.schema.json

纪律：**只读**。不写 def_config、不改任何工程产物。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # app/
sys.path.insert(0, str(ROOT))

from silver_radio import brand as brand_mod            # noqa: E402
from silver_radio import shot_profile, style as style_mod  # noqa: E402
from silver_radio.config import DEF_CONFIG, WORKSPACE  # noqa: E402
from silver_radio.project import STATUSES, STAGES  # noqa: E402
from silver_radio.shots import LIGHT_KEYS, SHOT_SIZES, TIMES_OF_DAY  # noqa: E402

SKILL_SRC = ROOT / "silver_radio"


def _leaf_paths(node, trail=()) -> list[tuple[str, object]]:
    """配置树里的叶子键（跳过 `_` 开头的说明键）。"""
    out: list[tuple[str, object]] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and k.startswith("_"):
                continue
            out.extend(_leaf_paths(v, trail + (k,)))
    else:
        out.append((".".join(trail), node))
    return out


def _who_reads(key: str, limit: int = 2) -> str:
    """这个键在代码里被谁读：grep 出「模块:行」。grep 不到就老实写「（未直接读到）」。"""
    hits: list[str] = []
    pat = re.compile(r'["\']' + re.escape(key) + r'["\']')
    for py in sorted(SKILL_SRC.glob("*.py")):
        try:
            for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                if pat.search(line):
                    hits.append(f"`{py.name}:{i}`")
                    break
        except OSError:
            continue
        if len(hits) >= limit:
            break
    return "、".join(hits) if hits else "（未直接读到，可能只在 def_config 里声明）"


def _short(v, n: int = 46) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n - 1] + "…"


def build_config_md() -> str:
    cfg = json.loads(DEF_CONFIG.read_text(encoding="utf-8"))
    lines = [
        "# 配置清单（v2，自动导出）",
        "",
        f"> 由 `app/tools/export_v2_docs.py` 从 `{DEF_CONFIG.name}` 导出。"
        "改配置后重跑一次即同步，**不要手改本文**。",
        "",
        "## 三层加载顺序",
        "",
        "```",
        "config/def_config.json        （系统级，唯一口径：并发/语速/字号/成本）",
        "  ↓ 被覆盖",
        "config/brands/<品牌>.json     （品牌级：频道名/听众/默认音色/封面基调）",
        "  ↓ 被覆盖",
        "workspace/<剧>/user_config.json（剧级：v2 起只存覆盖项）",
        "```",
        "",
        "老剧（`user_config.json` 里没有 `brand` 键）**跳过品牌层**，行为与 v1 一致。",
        "",
        "## 全部可配键",
        "",
        "> 「读取处」是按**末尾键名** grep 出来的第一次命中，所以同名字段会互相命中"
        "（`image.base_url` 和 `llm.polish.base_url` 都会指到同一两个文件）。"
        "要精确确认某部剧实际生效的值，用 `run.bat config <剧>`，别只看这张表。",
        "",
        "| 键 | 当前值 | 读取处 |",
        "|---|---|---|",
    ]
    for path, val in _leaf_paths(cfg):
        if path.startswith("_") or "._" in path:
            continue
        lines.append(f"| `{path}` | `{_short(val)}` | {_who_reads(path.split('.')[-1])} |")

    lines += ["", "## 品牌档字段", "",
              "| 键 | 说明 |", "|---|---|"]
    b = brand_mod.load()
    for k, v in b.items():
        if isinstance(k, str) and k.startswith("_"):
            continue
        if isinstance(v, dict):
            for kk, vv in v.items():
                if str(kk).startswith("_"):
                    continue
                lines.append(f"| `{k}.{kk}` | `{_short(vv)}` |")
        else:
            lines.append(f"| `{k}` | `{_short(v)}` |")

    lines += ["", "## 不参与配置的常量（改它要改代码）", "",
              "| 常量 | 值 | 位置 |", "|---|---|---|",
              f"| `MAX_CONCURRENCY` | 16 | `silver_radio/images.py`（出图并发硬上限） |",
              f"| `SHOT_SIZES` | {', '.join(SHOT_SIZES)} | `silver_radio/shots.py` |",
              f"| `TIMES_OF_DAY` | {', '.join(TIMES_OF_DAY)} | `silver_radio/shots.py` |",
              f"| `LIGHT_KEYS` | {', '.join(LIGHT_KEYS)} | `silver_radio/shots.py` |",
              f"| `STATUSES` | {', '.join(STATUSES)} | `silver_radio/project.py` |",
              f"| `SIMILAR_MAX` | {style_mod.SIMILAR_MAX} | `silver_radio/style.py` |",
              f"| `SIMILAR_MAX_SERIES` | {style_mod.SIMILAR_MAX_SERIES} | `silver_radio/style.py` |",
              ""]
    return "\n".join(lines)


def _sample_shots(name: str) -> dict | None:
    p = WORKSPACE / name / "shots.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def build_schemas(sample: str) -> dict[str, dict]:
    """四份 JSON Schema（Draft-07 子集，够做校验和给人看）。"""
    shots = _sample_shots(sample) or {}
    one = (shots.get("shots") or [{}])[0]
    shot_props = {}
    for k, v in one.items():
        t = ("string" if isinstance(v, str) else
             "number" if isinstance(v, (int, float)) and not isinstance(v, bool) else
             "boolean" if isinstance(v, bool) else
             "object" if isinstance(v, dict) else
             "array" if isinstance(v, list) else "string")
        shot_props[k] = {"type": t, "sample": _short(v, 60)}
    for k in ("shot_size", "time_of_day", "light_key", "category", "beat"):
        if k == "shot_size":
            shot_props[k] = {"type": "string", "enum": list(SHOT_SIZES)}
        elif k == "time_of_day":
            shot_props[k] = {"type": "string", "enum": list(TIMES_OF_DAY)}
        elif k == "light_key":
            shot_props[k] = {"type": "string", "enum": list(LIGHT_KEYS)}
        elif k == "category":
            shot_props[k] = {"type": "string",
                             "enum": list(shot_profile.LEGACY_MIX)}
        elif k == "beat":
            shot_props[k] = {"type": "string",
                             "enum": ["setup", "tension", "reveal", "release"]}

    shots_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "shots.json（S3 分镜定稿）",
        "type": "object",
        "required": ["shots"],
        "properties": {
            "version": {"type": "string"},
            "project": {"type": "string"},
            "canvas": {"type": "object"},
            "total_duration_s": {"type": "number"},
            "total_shots": {"type": "integer"},
            "shot_count": {"type": "integer"},
            "category_counts": {"type": "object"},
            "timing": {"type": "object"},
            "image": {"type": "object"},
            "annotation": {"type": "object"},
            "shots": {"type": "array", "items": {
                "type": "object", "properties": shot_props}},
        },
        "_sample_from": sample,
    }

    state_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "state.json（阶段状态）",
        "type": "object",
        "description": "每个阶段一条记录；`_published` 是上线冻结标记。"
                       "v2 五态 + 老 done 布尔并存；读到嵌套 stages 会展平。",
        "properties": {
            st: {"type": "object", "properties": {
                "done": {"type": "boolean"},
                "status": {"type": "string", "enum": list(STATUSES)},
                "at": {"type": "string"},
                "warnings": {"type": "array", "items": {"type": "string"}},
            }} for st in STAGES
        },
        "additionalProperties": True,
        "_published_schema": {"at": "ISO 时间", "note": "字符串"},
    }

    style_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "style.json（剧级风格串）",
        "type": "object",
        "required": list(style_mod.REQUIRED_TEXT) + list(style_mod.REQUIRED_COLL),
        "properties": {
            "style_fingerprint_id": {"type": "string"},
            "place_era": {"type": "string"},
            "place_era_negative": {"type": "string"},
            "lights": {"type": "array", "items": {
                "type": "object",
                "required": ["light_key", "share"],
                "properties": {
                    "light_key": {"type": "string", "enum": list(LIGHT_KEYS)},
                    "share": {"type": "number", "minimum": 0, "maximum": 1}}}},
            "warm_share": {"type": "number", "minimum": 0, "maximum": 1},
            "color_mood": {"type": "string"},
            "character_lock": {"type": "object",
                               "additionalProperties": {"type": "string"}},
            "key_props": {"type": "array", "items": {"type": "string"},
                          "minItems": 3},
            "cover_scene": {"type": "string"},
            "style_suffix": {"type": "string"},
            "series": {"type": "string",
                       "description": "系列续集写前作剧名，相似度上限放宽到 85%"},
            "diff_vs_previous": {"type": "object", "properties": {
                "changed": {"type": "array", "items": {"type": "string"}},
                "note": {"type": "string"}}},
        },
    }

    user_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "user_config.json（剧级覆盖项）",
        "type": "object",
        "description": "v2 起只写与默认不同的键。**禁止**做格式校验：v1 的整份快照"
                       "也要能读（深合并天然兼容）。",
        "properties": {
            "_说明": {"type": "string"},
            "brand": {"type": "string", "description": "品牌档名；不写则跳过品牌层"},
            "shots": {"type": "object", "properties": {
                "profile": {"type": "string", "enum": shot_profile.available()},
                "shot_range": {"type": "array", "items": {"type": "integer"}},
                "batch_size": {"type": "integer"}}},
            "voice": {"type": "object"},
            "packaging": {"type": "object"},
            "edit": {"type": "object"},
        },
        "additionalProperties": True,
    }
    return {"shots": shots_schema, "state": state_schema,
            "style": style_schema, "user_config": user_schema}


def build_schemas_md(schemas: dict[str, dict], sample: str) -> str:
    lines = [
        "# 数据 Schema（v2，自动导出）",
        "",
        f"> 由 `app/tools/export_v2_docs.py` 生成；`shots.json` 的字段取自 "
        f"`{sample}` 的真实产物。机器可读版在同目录 `schemas/*.json`。",
        "",
        "## 1. shots.json（S3 分镜定稿）",
        "",
        f"顶层键：`{'`, `'.join(k for k in schemas['shots']['properties'])}`",
        "",
        "### 每一镜的字段",
        "",
        "| 字段 | 类型 | 枚举 / 样例 |",
        "|---|---|---|",
    ]
    for k, spec in schemas["shots"]["properties"]["shots"]["items"]["properties"].items():
        if "enum" in spec:
            cell = " / ".join(spec["enum"])
        else:
            cell = f"`{spec.get('sample', '')}`"
        lines.append(f"| `{k}` | {spec['type']} | {cell} |")

    lines += [
        "",
        "> 注意三组「同值并存」的别名，做 Schema 或对账时不要以为其中一个是空的：",
        "> `id` / `shot_id`、`duration_s` / `duration_seconds`、"
        "`emphasis` / `emphasis_final`。",
        "",
        "## 2. state.json（阶段状态）",
        "",
        f"阶段（`project.STAGES`）：`{'`, `'.join(STAGES)}`",
        "",
        f"状态（`project.STATUSES`）：`{'`, `'.join(STATUSES)}`",
        "",
        "每条记录：`{done: bool, status: str, at: str, ...阶段自己的字段}`。",
        "`_published` 是上线冻结标记（`{at, note}`），存在则洗稿/返工在入口被拒。",
        "",
        "**新旧两种结构都能读**：扁平（15 号现状）与 `{\"stages\": {...}}` 嵌套；",
        "读到嵌套会展平后写回。禁止在读取处加格式校验。",
        "",
        "## 3. style.json（剧级风格串）",
        "",
        "| 键 | 类型 | 要求 |",
        "|---|---|---|",
        "| `place_era` | str | 地方 + 年代，按**文稿**判 |",
        "| `place_era_negative` | str | 不能出现什么（反查用） |",
        "| `lights` | list | 3–4 种 `{light_key, share}`，share 合计 ≈1，暖调 ≤60% |",
        "| `warm_share` | num | 与 lights 推算值一致（误差 ≤0.05） |",
        "| `color_mood` | str | 颜色 + 情绪 |",
        "| `character_lock` | dict | `{角色: 英文锁定句}` |",
        "| `key_props` | list | 本剧独有 3–5 个 |",
        "| `cover_scene` | str | 封面场景（可选） |",
        "| `style_suffix` | str | 英文从句，`.` 结尾，无 `{}`，带年代锚 |",
        "| `series` | str | 系列续集写前作名（可选，放宽阈值） |",
        "| `diff_vs_previous` | dict | `{changed: [...], note: str}` |",
        "",
        f"相似度上限：普通剧 {style_mod.SIMILAR_MAX:.0%}，系列续集 "
        f"{style_mod.SIMILAR_MAX_SERIES:.0%}；超过报 `STYLE_TOO_SIMILAR`，S3 拒绝开跑。",
        "",
        "## 4. user_config.json（剧级覆盖项）",
        "",
        "v2 起只写与默认不同的键。最小形态：",
        "",
        "```json",
        json.dumps({"_说明": "...", "brand": "silver_radio",
                    "shots": {"profile": "realist-elder-family"},
                    "voice": {"mode": "indextts",
                              "indextts": {"reference_audio": "...老年国保.wav"}}},
                   ensure_ascii=False, indent=2),
        "```",
        "",
        "**禁止格式校验**：v1 的整份快照（15 号那类）必须照样能读，"
        "深合并天然等价于「每个键都覆盖一遍」。",
        "",
        "## 5. 其他工程文件",
        "",
        "| 文件 | 写入者 | 下游读它的谁 |",
        "|---|---|---|",
        "| `script.txt` | `polish` | `voice` / `shots` / `packaging` |",
        "| `voice.wav` / `voice.srt` | `voice` | `shots` / `draft` |",
        "| `voice_track.json` | `voice` | `draft`（音轨时长与分段） |",
        "| `shots.json` | `shots` | `images` / `annotate` / `draft` |",
        "| `edit_plan.json` | `draft` | 草稿生成器 |",
        "| `packaging.json` | `packaging` | `content` / `cover` |",
        "| `content/发布文案.txt` | `content`（派生） | 人（复制到 YouTube） |",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 v2 配置清单与 Schema")
    ap.add_argument("--out", required=True, help="输出目录（skill 的 references/）")
    ap.add_argument("--sample", default="15_她买走我那幅画",
                    help="用哪部剧的 shots.json 做字段样例")
    a = ap.parse_args()

    out = Path(a.out)
    (out / "schemas").mkdir(parents=True, exist_ok=True)

    (out / "config.md").write_text(build_config_md(), encoding="utf-8")
    schemas = build_schemas(a.sample)
    for name, data in schemas.items():
        (out / "schemas" / f"{name}.schema.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "schemas.md").write_text(build_schemas_md(schemas, a.sample),
                                    encoding="utf-8")

    print(f"写出到 {out}")
    for f in sorted(out.glob("*.md")):
        print(f"  {f.name}  {f.stat().st_size} B")
    for f in sorted((out / "schemas").glob("*.json")):
        print(f"  schemas/{f.name}  {f.stat().st_size} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
