"""把剪映 SDK 里的「转场」「音频效果」全量枚举导出成清单，供人和 LLM 使用。

为什么单独出一份清单：
  · 枚举是**代码里的中文名**，LLM 不认识它们，凭印象写「柔和叠化」这种名字必然对不上；
  · 453 个转场里有 399 个是重叠式（会吃时长，见 edit.py 顶部注释），
    清单里把 `重叠/非重叠`、`VIP/免费`、`默认时长` 一并标出，
    LLM 才能在被约束的前提下选，而不是把风险选回来。

产出（默认 assets/catalog/）：
  transitions.json     453 条，带 overlap / vip / dur_s
  audio_effects.json   场景音 85 条（`AudioSceneEffectType`）
  转场清单.md          四个分区（非重叠免费 / 非重叠VIP / 重叠免费 / 重叠VIP）
  音效清单.md          只列场景音

**只导场景音，不导变声 / 声音成曲**：那两类（`ToneEffectType` 57、`SpeechToSongType` 6）
是把说话人的嗓音改掉或把台词变成唱歌，跟本项目「评书腔旁白 + 恐怖悬疑氛围」冲突，
2026-11-12 明确不要。清单里不出现，模型就不会点到；`catalog.py` 也不再解析。

必须用装了 pyJianYingDraft 的解释器跑：
  D:/mywork/Tools/jianying/venv/Scripts/python.exe tools/make_catalog.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "catalog"


def _dump_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    try:
        from pyJianYingDraft import AudioSceneEffectType, TransitionType
    except ImportError as e:                      # 用错解释器时给出明确指引
        print(f"✗ 当前解释器没有 pyJianYingDraft：{e}")
        print("  请用：D:/mywork/Tools/jianying/venv/Scripts/python.exe tools/make_catalog.py")
        return 2

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    # ---------------------------------------------------------------- 转场
    trs = []
    for m in TransitionType:
        v = m.value
        trs.append({
            "name": m.name,
            "dur_s": round(v.default_duration / 1_000_000, 3),
            "overlap": bool(v.is_overlap),
            "vip": bool(v.is_vip),
        })
    trs.sort(key=lambda x: (x["overlap"], x["vip"], x["dur_s"], x["name"]))
    _dump_json(OUT / "transitions.json", {
        "generated": stamp,
        "count": len(trs),
        "overlap_count": sum(x["overlap"] for x in trs),
        "nonoverlap_count": sum(not x["overlap"] for x in trs),
        "vip_count": sum(x["vip"] for x in trs),
        "note": ("overlap=true 表示渲染时会占用前后片段的重叠时长；"
                 "本项目的口径见 config.edit.transition.compensate_overlap"),
        "items": trs,
    })

    # ---------------------------------------------------------------- 音频效果
    def pack(cls) -> list[dict]:
        return [{"name": m.name, "vip": bool(m.value.is_vip)} for m in cls]

    scene = pack(AudioSceneEffectType)
    _dump_json(OUT / "audio_effects.json", {
        "generated": stamp,
        "note": ("**加在已有音频片段上的空间处理**，不是音效素材。"
                 "SDK 拿不到剪映音效库的样本（鼓声/风声/关门声那种），"
                 "那类只能用本地 wav（见 assets/sfx/）。"),
        "_excluded": ("变声（ToneEffectType 57）/ 声音成曲（SpeechToSongType 6）按需求排除，"
                      "不进清单、模型无从选到"),
        "scene": {"label": "场景音", "count": len(scene),
                  "vip_count": sum(x["vip"] for x in scene), "items": scene},
    })

    # ---------------------------------------------------------------- 人读版
    buckets = [
        ("非重叠式 · 免费", False, False, "★ 推荐池：不吃时长，音画零风险"),
        ("非重叠式 · VIP", False, True, "不吃时长，但需要剪映会员"),
        ("重叠式 · 免费", True, False, "会吃时长：必须配合补偿开关使用"),
        ("重叠式 · VIP", True, True, "会吃时长 + 需要会员"),
    ]
    lines = [f"# 剪映转场全量清单（{len(trs)} 种）", "",
             f"由 `tools/make_catalog.py` 于 {stamp} 从 `pyJianYingDraft` 枚举导出。"
             "名称必须一字不差地写进配置或标注结果，改一个字就找不到。", ""]
    for title, ov, vip, tip in buckets:
        group = [x for x in trs if x["overlap"] == ov and x["vip"] == vip]
        lines += [f"## {title}（{len(group)} 种）", "", f"> {tip}", ""]
        lines += [f"- {x['name']}（{x['dur_s']:.2f}s）" for x in group]
        lines.append("")
    (OUT / "转场清单.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    a = [f"# 剪映场景音清单（{len(scene)} 种）", "",
         "> 这些是**加在音频片段上的空间处理**（混响、电话音、广播…），不是音效素材。"
         "鼓声/风声这类**样本** SDK 里没有，只能本地 wav。",
         "> 变声（57 种）、声音成曲（6 种）按需求排除，不在本清单内。", ""]
    vip_n = sum(x["vip"] for x in scene)
    a += [f"## 场景音（{len(scene)} 种，VIP {vip_n}）", "",
          "> 改变「这段声音在什么空间里说出来」：楼道、山洞、教堂、复古收音机、恐怖音效…", ""]
    a += [f"- {x['name']}{'（VIP）' if x['vip'] else ''}" for x in scene]
    a.append("")
    (OUT / "音效清单.md").write_text("\n".join(a) + "\n", encoding="utf-8")

    print(f"✓ 转场 {len(trs)} 种：非重叠 {sum(not x['overlap'] for x in trs)} / "
          f"重叠 {sum(x['overlap'] for x in trs)}，VIP {sum(x['vip'] for x in trs)}")
    print(f"✓ 场景音 {len(scene)} 种（VIP {vip_n}）；变声/成曲已排除")
    for p in ("transitions.json", "audio_effects.json", "转场清单.md", "音效清单.md"):
        print(f"  → {OUT / p}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
