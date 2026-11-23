"""剪映素材目录：把 453 个转场、85 个场景音读进来，供决策层和 Prompt 使用。

只收**场景音**一类音频效果：变声（`ToneEffectType` 57）与声音成曲
（`SpeechToSongType` 6）会把旁白改成别人的嗓音或唱腔，与本项目的
评书腔叙事冲突，2026-11-12 明确不要——清单里没有，模型就选不到。

数据来自 `assets/catalog/*.json`（由 `tools/make_catalog.py` 从 SDK 枚举导出）。
**为什么要落成 JSON 而不是直接 import SDK**：
  · 决策层 `silver_radio/` 不依赖 pyJianYingDraft（它只装在 jianying 的独立 venv 里），
    否则主程序一装不上库就整条流水线瘫；
  · 清单是静态的，SDK 升级后重跑一次 make_catalog.py 即可，diff 也看得见。

`assets/catalog/` 不存在时**不报错**：`available()` 返回 False，
决策层退回配置里写死的少数几个转场（老行为），流程照常能跑。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG_DIR = ROOT / "assets" / "catalog"

_LOCK = threading.Lock()
_CACHE: dict | None = None


def _read(name: str) -> dict:
    p = CATALOG_DIR / name
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def load() -> dict:
    """{transitions: {name: meta}, scene: {name: meta}, ok: bool}"""
    global _CACHE
    with _LOCK:
        if _CACHE is not None:
            return _CACHE
        tr_raw = _read("transitions.json")
        au_raw = _read("audio_effects.json")
        transitions = {
            it["name"]: {"dur_s": float(it.get("dur_s") or 0.5),
                         "overlap": bool(it.get("overlap")),
                         "vip": bool(it.get("vip"))}
            for it in (tr_raw.get("items") or []) if it.get("name")
        }
        scene = {it["name"]: {"vip": bool(it.get("vip"))}
                 for it in ((au_raw.get("scene") or {}).get("items") or []) if it.get("name")}
        _CACHE = {"transitions": transitions, "scene": scene, "ok": bool(transitions)}
        return _CACHE


def reload() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = None


def available() -> bool:
    return bool(load()["transitions"])


def transition(name: str) -> dict | None:
    return load()["transitions"].get(name)


def scene(name: str) -> dict | None:
    return load()["scene"].get(name)


def transition_names() -> list[str]:
    return list(load()["transitions"])


def scene_names() -> list[str]:
    return list(load()["scene"])


# ---------------------------------------------------------------- Prompt 用文本

def transition_pool(pool: list[str] | None = None) -> str:
    """列出可用转场。

    给了 `pool`（项目配置里的白名单）就只列这些，并标出时长与是否重叠：
      · 非重叠式不占前后片段的时长，音画零风险；
      · 重叠式会在接缝处借用前后片段的画面，程序要相应加长前一段来补偿，
        补偿量 = 转场时长。
    没给 pool 时退回「453 种四格全列」，只在诊断时用。
    """
    trs = load()["transitions"]
    if not trs:
        return "（未生成素材清单，请先跑 tools/make_catalog.py）"

    if pool:
        hard = [(n, trs[n]) for n in pool if n in trs and not trs[n]["overlap"]]
        soft = [(n, trs[n]) for n in pool if n in trs and trs[n]["overlap"]]
        miss = [n for n in pool if n not in trs]
        out = []
        if hard:
            out.append(f"### 直切式（{len(hard)} 种，不占时长、前后画面不重叠）\n" +
                       " / ".join(f"{n}({m['dur_s']:g}s)" for n, m in hard))
        if soft:
            out.append(f"### 叠化式（{len(soft)} 种，与下一镜重叠、吃时长）\n" +
                       " / ".join(f"{n}({m['dur_s']:g}s)" for n, m in soft))
        if miss:
            out.append(f"### 白名单里这些名字在素材清单中不存在（已忽略）\n" + " / ".join(miss))
        return "\n\n".join(out)

    buckets = [
        ("非重叠式 · 免费", False, False, "不占时长，首选池"),
        ("非重叠式 · VIP", False, True, "不占时长，需会员"),
        ("重叠式 · 免费", True, False, "借用前后片段画面，程序会自动加长前一段来补偿"),
        ("重叠式 · VIP", True, True, "借用前后画面 + 需会员"),
    ]
    out = []
    for title, overlap, vip, tip in buckets:
        names = [n for n, m in trs.items()
                 if m["overlap"] == overlap and m["vip"] == vip]
        out.append(f"### {title}（{len(names)} 种）\n_（{tip}）_\n" + " / ".join(names))
    return "\n\n".join(out)


def scene_pool() -> str:
    """85 个场景音，标注 VIP。只列会改变「空间感」的这一类。"""
    scene = load()["scene"]
    if not scene:
        return "（未生成素材清单）"
    free = [n for n, m in scene.items() if not m["vip"]]
    vip = [n for n, m in scene.items() if m["vip"]]
    return (f"### 免费（{len(free)} 种）\n" + " / ".join(free) +
            f"\n\n### VIP（{len(vip)} 种）\n" + " / ".join(vip))
