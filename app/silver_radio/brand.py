"""品牌档（v2，2026-11-30 新建）。

**为什么要有这一层**：v1 把「频道叫什么、给谁听、默认哪个音色、缩略图什么基调」
写死在 skill 正文和几十个 Prompt 里，换一个频道就得全文搜。品牌档把它变成一份
JSON：换频道 = 换一份文件 + `init --brand <名>`，代码一行不动。

**只管身份与默认值，不管系统数值。** 这一条是刻意的：并发、语速倍率、字号、
单张成本这些的唯一口径始终是 `config/def_config.json`（那里每条都带 `_xxx说明`）。
品牌档再抄一份，改了一处忘另一处，就会出现「配置说 1.0、实际音频 1.1」这种
账实不符——2026-11-28 已经在语速上踩过一次，不再犯。

**加载顺序**（见 `config.load_raw`）：`def_config` ← 品牌档 ← 剧级 `user_config`。
剧级永远能盖掉品牌档；品牌档永远能盖掉系统默认。老剧的 `user_config.json` 里
没有 `brand` 键，因此**不加载品牌层**，行为与 2026-11-30 之前完全一致。

目录：`app/config/brands/<brand_id>.json`
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import CONFIG_DIR

BRANDS_DIR = CONFIG_DIR / "brands"

#: 没指定品牌时用这个。它是唯一允许被硬编码的品牌名。
DEFAULT_BRAND = "silver_radio"

#: 品牌档里**不许**出现的键：这些是系统数值，唯一口径在 def_config.json。
#: 写进品牌档不会报错生效（本模块不做数值校验），但会在 `load()` 时记一条 note，
#: 由 `run.bat brand` 打出来提醒——不 raise，避免把已有的档卡死。
_NUMERIC_OWNERS = {
    ("voice", "indextts", "voice_speed"),
    ("cost",),
    ("voice", "tts_speed"),
    ("edit", "sfx", "dir"),
    ("jianying",),
    ("ffmpeg",),
    ("llm",),
}


def available() -> list[str]:
    """可选的品牌档名（文件名去 .json，`_` 开头的不算）。"""
    if not BRANDS_DIR.is_dir():
        return []
    return sorted(p.stem for p in BRANDS_DIR.glob("*.json")
                  if not p.stem.startswith("_"))


def load(name: str = "") -> dict:
    """读一份品牌档。找不到时把可选清单一起报出来。

    返回的 dict 已剔掉所有 `_` 开头的说明键（它们只给人看，不该进配置树）。
    """
    name = (name or DEFAULT_BRAND).strip()
    path = BRANDS_DIR / f"{name}.json"
    if not path.is_file():
        have = "、".join(available()) or "（目录里还没有任何品牌档）"
        raise FileNotFoundError(
            f"没有这个品牌档：{name}（{path}）。现有：{have}。"
            f"新建一份就在 {BRANDS_DIR} 下加 <名字>.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"品牌档读不出来：{path} — {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"品牌档顶层必须是对象：{path}")

    data = _strip_notes(data)
    data["_brand_file"] = str(path)
    data["brand_id"] = str(data.get("brand_id") or name)
    return data


def _strip_notes(node: dict) -> dict:
    """递归删掉 `_` 开头的键（说明文字不进配置树，否则会一路带到 Prompt 里）。"""
    out = {}
    for k, v in node.items():
        if isinstance(k, str) and k.startswith("_"):
            continue
        out[k] = _strip_notes(v) if isinstance(v, dict) else v
    return out


def brand_of_config(cfg: dict) -> str:
    """从合并后的配置里取品牌名。没写就返回空串（= 不加载品牌层，老剧走这条）。"""
    if not isinstance(cfg, dict):
        return ""
    name = cfg.get("brand")
    if isinstance(name, str):
        return name.strip()
    if isinstance(name, dict):                      # 允许 brand: {id: xxx}
        return str(name.get("id") or "").strip()
    return ""


def numeric_warnings(data: dict, trail: tuple[str, ...] = ()) -> list[str]:
    """品牌档里写了系统数值时给一条 note（不拦，只提醒）。"""
    hits: list[str] = []
    for k, v in data.items():
        if isinstance(k, str) and k.startswith("_"):
            continue
        path = trail + (k,)
        if path in _NUMERIC_OWNERS:
            hits.append(".".join(path))
        elif isinstance(v, dict):
            hits.extend(numeric_warnings(v, path))
    return hits


def defaults(name: str = "") -> dict:
    """新建剧要用的默认值（`init` 读这个）。"""
    return load(name).get("defaults") or {}


def cover_defaults(name: str = "") -> dict:
    """缩略图相关默认值（packaging 读这个）。"""
    return load(name).get("cover") or {}


def channel(name: str = "") -> dict:
    return load(name).get("channel") or {}
