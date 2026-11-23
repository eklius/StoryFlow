"""「配音人」= IndexTTS 的参考音频。

IndexTTS 是零样本克隆：音色完全由参考音频决定，模型本身没有内置发言人。
所以「选配音人」就是「选一个参考音频文件」——本模块负责把那个目录列出来、
读出各音色实测语速，供选音色与体检使用。

目录解析顺序（谁的配置在就用谁的，都没有才猜常见安装位置）：
    voice.indextts.reference_dir
    → 当前 voice.indextts.reference_audio 的上级目录
    → 常见安装位置（FALLBACK_DIRS，存在才用）
"""
from __future__ import annotations

import json
from pathlib import Path

AUDIO_EXT = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg"}
SPEED_FILE = "voices_speed.json"

# 换机器/换目录时后端仍然是这台机上的 IndexTTS，猜一次而已；
# 猜不到就让用户在设置里填 reference_dir，绝不在这里造一个不存在的路径。
FALLBACK_DIRS = (
    Path("D:/mywork/Tools/indextts/reference_audio"),
)


def resolve_dir(tts: dict) -> Path | None:
    """参考音频目录。找不到返回 None（调用方提示去配置里填）。"""
    raw = str((tts or {}).get("reference_dir") or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_dir() else None
    cur = str((tts or {}).get("reference_audio") or "").strip()
    if cur:
        p = Path(cur).parent
        if p.is_dir():
            return p
    for cand in FALLBACK_DIRS:
        if cand.is_dir():
            return cand
    return None


def speed_table(folder: Path | None) -> dict[str, float]:
    """读目录里的 voices_speed.json（各音色实测语速，单位 字/秒）。

    文件里既有「106 字标准文本」的旧值，也有小帅按真实解说稿聚合的 base_wpm；
    这里一律取「语速」字段原值，不换算、不猜——换音色时它只是个参考量级。
    """
    if folder is None:
        return {}
    f = Path(folder) / SPEED_FILE
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, float] = {}
    for name, meta in (data.get("角色") or {}).items():
        try:
            out[str(name).lower()] = float(meta["语速"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def allowed_names(tts: dict) -> list[str] | None:
    """赛道音色白名单（``voice.indextts.allowed_voices``）。

    返回 None = 不限制（键不存在 / 空数组 / 类型不对），调用方按老行为列出全部音频。
    白名单里存的是**文件名**（可带扩展名），不存路径 —— 换机器时目录不同，
    但文件名还是那个名字。比较一律小写、同时比「带扩展名」和「去扩展名的 stem」，
    这样写 ``老年女1号.WAV`` 和 ``老年女1号.wav``、甚至只写 ``老年国保`` 都命中。
    """
    raw = (tts or {}).get("allowed_voices")
    if not isinstance(raw, (list, tuple)):
        return None
    names = [str(x).strip().lower() for x in raw if str(x).strip()]
    return names or None


def is_allowed(v: dict, allowed: list[str] | None) -> bool:
    """某个音色是否在白名单里。allowed 为 None 时一律放行。"""
    if not allowed:
        return True
    want = set(allowed)
    stem = str(v.get("name") or "").lower()
    return stem in want or str(v.get("file") or "").lower() in want


def list_voices(tts: dict, *, all_voices: bool = False) -> list[dict]:
    """目录里可用的参考音频，按文件名排序。

    ``all_voices=True`` 绕过白名单拿全量（用来判断「当前音色是被白名单挡住的，
    还是目录里根本没有」，两者提示不一样）。

    返回 [{"name","file","path","speed","size"}]；speed 为 None 表示该音色没测过语速。
    """
    folder = resolve_dir(tts)
    if folder is None:
        return []
    speeds = speed_table(folder)
    allowed = None if all_voices else allowed_names(tts)
    out: list[dict] = []
    for f in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
        if not f.is_file() or f.suffix.lower() not in AUDIO_EXT:
            continue
        key = f.name.lower()
        speed = speeds.get(key, speeds.get(f.stem.lower()))
        item = {"name": f.stem, "file": f.name, "path": str(f),
                "speed": speed, "size": f.stat().st_size}
        if not is_allowed(item, allowed):
            continue
        out.append(item)
    return out


def label(v: dict) -> str:
    """下拉框显示文本：文件名 + 实测语速（有就标，没有不编）。"""
    if v.get("speed"):
        return f"{v['name']}　{v['speed']:.2f} 字/秒"
    return f"{v['name']}　（未测语速）"


def find_by_path(voices: list[dict], path: str) -> dict | None:
    target = str(path or "").strip()
    if not target:
        return None
    for v in voices:
        if v["path"] == target:
            return v
    # 配置里可能存的是相对/正斜杠混写，比一次 resolve 结果
    try:
        want = Path(target).resolve()
    except OSError:
        return None
    for v in voices:
        try:
            if Path(v["path"]).resolve() == want:
                return v
        except OSError:
            continue
    return None


def estimate_minutes(chars: int, speed: float | None) -> float | None:
    """按实测语速估配音时长（分钟）。没测过语速就不估，返回 None。"""
    if not speed or chars <= 0:
        return None
    return chars / float(speed) / 60.0
