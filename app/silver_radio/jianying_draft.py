"""剪映专业版草稿的只读解析（不依赖 pyJianYingDraft）。

**为什么不用 SDK 读**：`ScriptFile.load_template()` 能把轨道读回来，但返回的
`ImportedSegment` 只暴露 `raw_data`，**拿不到字幕文字** —— 文字在
`draft_content.json` 的 `materials.texts[].content` 里（一个嵌套 JSON 字符串），
SDK 没有读 materials 的接口（2026-11-12 实测）。所以字幕只能自己解析。

**格式**：`draft_content.json` 是**明文 JSON**（同目录虽有一份 crypto_key_store.dat，
但没用在正文上）。180 段配音的草稿 1.35 MB，`json.load` 约 40 ms。

实测「11月12日」草稿（2026-11-12）：

  - 音频轨 180 段、文本轨 180 段，`target_timerange` **逐段完全一致（180/180）**
  - 段间间隙全 0，总覆盖 1632.267 s；180 个 mp3 全在 `<草稿>/generate_resources/`
  - 字幕素材 `type=subtitle`，白色 #FFFFFF、字号 5.85、黑描边 0.06、居中
  - `render_index`：音频 0 / 文本 14000（数字越大越靠上）
  - 文本素材带 `tts_auto_update: true` —— 改字剪映会自动重配（时长会变，需重跑 S2）

下游怎么用（S2 走 mode=jianying）：

    voice.run()  →  read_draft()  →  srt.align_to_script() 逐字校验
                 →  write_srt()   →  workspace/<名>/voice.srt      （S3 读它）
                 →  to_voice_json() → workspace/<名>/voice.json     （S6 读它）

工程内**不放 mp3 副本**：草稿要是被删/重建，副本就过期了；voice.json 里存的是
草稿内的绝对路径，出草稿时按草稿根目录去取。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

# 剪映专业版的草稿箱目录名（User Data/Projects 下）
DRAFT_SUBDIR = "com.lveditor.draft"
US = 1_000_000

# 草稿里的素材路径不写绝对路径，而是写成
#   ##_draftpath_placeholder_<UUID>_##/generate_resources/xxx.mp3
# 必须把占位符换成草稿目录本身，否则 ffmpeg / 剪映都找不到文件（2026-11-12 实测）。
_DRAFT_PATH_RE = re.compile(r"##_draftpath_placeholder_[0-9A-Fa-f-]+_##")


def resolve_material_path(raw: str, draft_dir: Path | str) -> str:
    """把草稿里的占位符路径还原成真实绝对路径。"""
    if not raw:
        return ""
    draft_dir = Path(draft_dir)
    if _DRAFT_PATH_RE.search(raw):
        return _DRAFT_PATH_RE.sub(str(draft_dir).replace("\\", "/"), raw, count=1)
    return raw


# ---------------------------------------------------------------- 定位草稿箱

def candidate_roots() -> list[Path]:
    """常见的剪映草稿箱候选路径，按可信度排序。

    剪映专业版默认把草稿放在 `%LOCALAPPDATA%\\JianyingPro\\User Data\\Projects\\
    com.lveditor.draft`；用户可以在剪映设置里改到别的盘，那种情况靠手选兜底。
    """
    out: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out.append(Path(local) / "JianyingPro" / "User Data" / "Projects" / DRAFT_SUBDIR)
    home = Path.home()
    out.append(home / "AppData" / "Local" / "JianyingPro" / "User Data" / "Projects" / DRAFT_SUBDIR)
    # 极少数装在别的账户/盘上的情况：扫一下 LOCALAPPDATA 下面
    if local:
        base = Path(local)
        for p in sorted(base.glob(f"*/User Data/Projects/{DRAFT_SUBDIR}")):
            out.append(p)
    seen: set[Path] = set()
    uniq: list[Path] = []
    for p in out:
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def detect_draft_root() -> Path | None:
    """自动识别草稿箱：返回第一个「存在且里面有草稿」的候选路径。"""
    for p in candidate_roots():
        if p.is_dir() and any(list_drafts(p)):
            return p
    for p in candidate_roots():       # 目录在但空着，也算识别到（让用户自己建）
        if p.is_dir():
            return p
    return None


def _content_file(draft_dir: Path) -> Path:
    return draft_dir / "draft_content.json"


def resolve_draft(root: Path | str, name: str) -> Path:
    """按草稿名在草稿箱里找目录，找不到就带候选列表报错。"""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"剪映草稿箱目录不存在：{root}")
    target = root / name
    if _content_file(target).is_file():
        return target
    # 用户填的是完整路径
    p = Path(name)
    if _content_file(p).is_file():
        return p
    names = [d["name"] for d in list_drafts(root)]
    raise FileNotFoundError(
        f"草稿箱里没有叫「{name}」的草稿：{root}\n"
        f"现有草稿（{len(names)} 个）：{'、'.join(names[:12])}"
        + ("…" if len(names) > 12 else ""))


# ---------------------------------------------------------------- 读草稿

def _sec(us: int | float) -> float:
    return round(float(us) / US, 3)


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"草稿 JSON 解析失败（可能正在被剪映写入）：{path} — {exc}") from exc


def _text_of(material: dict) -> str:
    """字幕素材 → 纯文字。content 是一个嵌套 JSON 字符串。"""
    raw = material.get("content")
    if not raw:
        return str(material.get("base_content") or "").strip()
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return str(raw).strip()
    return str(data.get("text") or "").strip()


def _track_score(track: dict, materials: dict, want_type: str) -> int:
    """这条轨里有多少段引用的素材是想要的那种（text_to_audio / subtitle）。"""
    n = 0
    for seg in track.get("segments") or []:
        mat = materials.get(seg.get("material_id") or "")
        if mat and mat.get("type") == want_type:
            n += 1
    return n


def _pick_track(draft: dict, kind: str, want_type: str) -> dict | None:
    """挑出「配音轨 / 字幕轨」。

    草稿里可能有多条同类轨（BGM、音效、普通文本…），按「引用素材类型命中数」
    排序，命中数一样时取段数多的那条。
    """
    mats = {}
    for bucket in ("audios", "texts", "videos"):
        for m in draft.get("materials", {}).get(bucket) or []:
            if m.get("id"):
                mats[m["id"]] = m
    cands = [t for t in draft.get("tracks") or [] if t.get("type") == kind]
    if not cands:
        return None
    cands.sort(key=lambda t: (_track_score(t, mats, want_type),
                             len(t.get("segments") or [])), reverse=True)
    return cands[0]


def _seg_time(seg: dict) -> tuple[float, float]:
    tr = seg.get("target_timerange") or {}
    start = _sec(tr.get("start") or 0)
    dur = _sec(tr.get("duration") or 0)
    return start, round(start + dur, 3)


def _pair(audio: list[dict], texts: list[dict]) -> tuple[list[dict], list[str]]:
    """音频段与字幕段配对。先按起止时间精确配对，配不上再按时间就近补。

    实测剪映「文本朗读」生成的草稿，两条轨的 target_timerange 逐段完全一致；
    但用户手工挪过字幕时会对不上，所以这里不能盲 zip。
    """
    warnings: list[str] = []
    by_span = {(t["start_s"], t["end_s"]): t for t in texts}
    used: set[int] = set()
    pairs: list[dict] = []

    for i, a in enumerate(audio, 1):
        t = by_span.get((a["start_s"], a["end_s"]))
        if t is not None and id(t) not in used:
            used.add(id(t))
            pairs.append({**a, "text": t["text"], "text_index": t["i"], "exact": True})
            continue
        # 就近：取中点距离最近、还没被用的那条
        mid = (a["start_s"] + a["end_s"]) / 2
        cand = [t for t in texts if id(t) not in used]
        if cand:
            t = min(cand, key=lambda x: abs((x["start_s"] + x["end_s"]) / 2 - mid))
            used.add(id(t))
            pairs.append({**a, "text": t["text"], "text_index": t["i"], "exact": False})
            warnings.append(
                f"第 {i} 段配音（{a['start_s']}–{a['end_s']}s）与字幕时间不完全对齐，"
                f"已按时间就近配到字幕第 {t['i']} 条")
        else:
            pairs.append({**a, "text": "", "text_index": None, "exact": False})
            warnings.append(f"第 {i} 段配音没有对应字幕（{a['start_s']}–{a['end_s']}s）")
    return pairs, warnings


def read_draft(draft_dir: Path | str) -> dict:
    """解析一份草稿 → 配音段 + 字幕段 + 画布信息。

    返回（时间为秒，保留 3 位小数）：
        name / path / canvas / fps / duration_s
        segments: [{i, start_s, end_s, dur_s, text, audio_path, audio_name,
                    audio_exists, exact}]
        stats:    {segment_count, missing_audio, exact_pairs, gap_count, ...}
        warnings: [中文提示]
    """
    draft_dir = Path(draft_dir)
    content = _content_file(draft_dir)
    if not content.is_file():
        raise FileNotFoundError(f"不是一份剪映草稿（缺 draft_content.json）：{draft_dir}")

    data = _load_json(content)
    mats_audio = {m["id"]: m for m in data.get("materials", {}).get("audios") or []
                  if m.get("id")}
    mats_text = {m["id"]: m for m in data.get("materials", {}).get("texts") or []
                 if m.get("id")}

    a_track = _pick_track(data, "audio", "text_to_audio")
    t_track = _pick_track(data, "text", "subtitle")
    if a_track is None:
        raise ValueError(f"草稿里没有音频轨，读不到配音：{draft_dir}")

    audio: list[dict] = []
    for seg in sorted(a_track.get("segments") or [],
                      key=lambda s: (s.get("target_timerange") or {}).get("start") or 0):
        start, end = _seg_time(seg)
        mat = mats_audio.get(seg.get("material_id") or "") or {}
        path = resolve_material_path(str(mat.get("path") or ""), draft_dir)
        label = str(mat.get("name") or "").replace("\n", " ").strip()
        audio.append({"i": len(audio) + 1, "start_s": start, "end_s": end,
                      "dur_s": round(end - start, 3), "audio_path": path,
                      "audio_name": label,
                      "audio_exists": bool(path) and Path(path).is_file()})

    texts: list[dict] = []
    for seg in sorted((t_track or {}).get("segments") or [],
                      key=lambda s: (s.get("target_timerange") or {}).get("start") or 0):
        start, end = _seg_time(seg)
        mat = mats_text.get(seg.get("material_id") or "") or {}
        texts.append({"i": len(texts) + 1, "start_s": start, "end_s": end,
                      "text": _text_of(mat)})

    segments, warnings = _pair(audio, texts)

    # 段间空隙：剪映「文本朗读」生成的配音是无缝的；有空隙说明手工挪过
    gaps = 0
    for prev, cur in zip(segments, segments[1:]):
        if cur["start_s"] - prev["end_s"] > 0.01:
            gaps += 1
    if gaps:
        warnings.append(f"配音段之间有 {gaps} 处空隙（画面按音频边界铺，空隙处无配音）")

    canvas = data.get("canvas_config") or {}
    total = _sec(data.get("duration") or 0) or (segments[-1]["end_s"] if segments else 0.0)

    missing = [s for s in segments if not s["audio_exists"]]
    stats = {
        "segment_count": len(segments),
        "text_count": len(texts),
        "duration_s": total,
        "exact_pairs": sum(1 for s in segments if s.get("exact")),
        "missing_audio": len(missing),
        "gap_count": gaps,
        "audio_track_name": a_track.get("name") or "",
        "text_track_name": (t_track or {}).get("name") or "",
    }
    if missing:
        warnings.append(
            f"{len(missing)} 段配音的 mp3 在本机找不到（草稿被搬过盘？）"
            f"，第一处：{missing[0]['audio_path'] or '路径为空'}")

    return {
        "name": draft_dir.name,
        "path": str(draft_dir),
        "canvas": {"width": canvas.get("width") or 1920,
                   "height": canvas.get("height") or 1080},
        "fps": data.get("fps") or 30,
        "duration_s": total,
        "segments": segments,
        "stats": stats,
        "warnings": warnings,
    }


def list_drafts(root: Path | str) -> list[dict]:
    """草稿箱里所有草稿，按修改时间倒序。

    只读 draft_content.json 里的顶两层字段（duration / tracks），
    单份 1.35 MB 约 40 ms；草稿多时列表会慢一点，换来的是「多少段、多长」直接可见。
    """
    root = Path(root)
    if not root.is_dir():
        return []
    out: list[dict] = []
    for d in root.iterdir():
        if not d.is_dir() or not _content_file(d).is_file():
            continue
        item = {"name": d.name, "path": str(d), "mtime": _content_file(d).stat().st_mtime,
                "segments": 0, "duration_s": 0.0, "ok": False, "error": ""}
        try:
            data = _load_json(_content_file(d))
            tr = _pick_track(data, "audio", "text_to_audio")
            item["segments"] = len((tr or {}).get("segments") or [])
            item["duration_s"] = _sec(data.get("duration") or 0)
            item["ok"] = True
        except Exception as exc:                     # 一坏不能拖垮整个列表
            item["error"] = f"{type(exc).__name__}: {exc}"
        out.append(item)
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


# ---------------------------------------------------------------- 导出

def _srt_time(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(draft: dict, out_path: Path | str) -> Path:
    """草稿 → .srt（格式与剪映自己导出的那份一致，S3 的 parse_srt 直接能读）。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for seg in draft["segments"]:
        body = (seg.get("text") or "").strip()
        if not body:
            continue                       # 没字幕的段不写 cue（S3 会按时间跳过）
        blocks.append(f"{len(blocks) + 1}\n"
                      f"{_srt_time(seg['start_s'])} --> {_srt_time(seg['end_s'])}\n"
                      f"{body}\n")
    out_path.write_text("\n".join(blocks), encoding="utf-8")
    return out_path


def to_voice_json(draft: dict) -> dict:
    """给 S6 出草稿用：每段配音的起止 + mp3 绝对路径。

    这条时间轴比 voice.srt 更细（含 mp3 路径与素材名），
    S6 走「模板模式」时就按它铺画面、按它对齐音效落点。
    """
    return {
        "source": "jianying",
        "draft_name": draft["name"],
        "draft_path": draft["path"],
        "canvas": draft["canvas"],
        "fps": draft["fps"],
        "duration_s": draft["duration_s"],
        "stats": draft["stats"],
        "warnings": draft["warnings"],
        "segments": [
            {"i": s["i"], "start_s": s["start_s"], "end_s": s["end_s"],
             "dur_s": s["dur_s"], "text": s.get("text") or "",
             "audio_path": s.get("audio_path") or "",
             "audio_name": s.get("audio_name") or ""}
            for s in draft["segments"]
        ],
    }


def find_drafts_with_video(root: Path | str) -> list[str]:
    """已经铺过画布的草稿名（V 轨非空）—— 列表里标一下，避免重复叠画面。"""
    out: list[str] = []
    root = Path(root)
    if not root.is_dir():
        return out
    for d in root.iterdir():
        if not d.is_dir() or not _content_file(d).is_file():
            continue
        try:
            data = _load_json(_content_file(d))
        except Exception:
            continue
        for t in data.get("tracks") or []:
            if t.get("type") == "video" and (t.get("segments") or []):
                out.append(d.name)
                break
    return out
