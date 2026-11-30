"""分镜题材 profile：把「契约」以外的题材口径拆出来，供 S3 拼 Prompt 与校验共读。

**为什么要这一层**：旧的单一模板把三种东西混在一起——
① 流水线契约（JSON schema / 字段枚举 / 配额 / 审核规避 / 禁正脸 / crop 方位），
② 题材风格（“80 年代红砖大院”“authentic 1980s … Kodak Gold 200”），
③ 一部剧的临时参数（“本片 109 镜中位约 15 秒”）。
换题材时只能整份复制 250 行，②③ 淹没在 ① 里，改一处规则要改 N 份。

拆开之后：`prompts/02_shots.base.md` 管 ①，`prompts/profiles/*.md` 管 ②③。

**必填，没有默认口径**：`shots.profile` 是 S3 的硬前提（`shots.require_profile`）。
不写就用 `shots.build_prompt` 里的 `require_profile()` 报错，不会退回任何「老模板」——
旧版那条固定 1980s 尾巴的 `prompts/02_shots.md` 已随老剧一起废弃删除。

配置文件长这样（`config/def_config.json` / `workspace/<剧>/user_config.json`）：

    "shots": {
      "profile": "realist-contemporary",   // 必填
      "shot_range": [55, 75],              // 可选：覆盖 profile 的默认区间
      "batch_size": 25                     // 分批输出，每批镜数；0 = 不分批
    }

**不引 YAML 依赖**：profile 文件里的 ```yaml 块是受限子集（`key: value`，
值是 str / int / `[a, b]` / `{k: v}` / null），40 行手写足够，为它装 PyYAML 不值。
解析失败一律报出「哪个文件、哪一行」，不静默取默认值。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import PROMPTS_DIR, load_raw

PROFILES_DIR = PROMPTS_DIR / "profiles"

#: 契约层模板与 profile 的目录约定（`prompts/02_shots.base.md` 由程序读）。
BASE_NAME = "02_shots.base.md"

#: 不给 profile 时的老口径（与 `shots.CATEGORY_RATIO` 一致，那边是唯一来源的反向引用）。
LEGACY_MIX = {"prop": 0.30, "environment": 0.50, "character_back": 0.20}

CUT_MODES = ("timeline", "situation")
ANCHOR_MODES = ("hard", "soft", "none")
DIRECTOR_MODES = ("llm", "local")

#: profile 的 yaml 里**不许**出现的键：这些是契约层（字段枚举/配额）的东西，
#: 写进 profile 就会和 base 漂成两份口径。只查 yaml 的键，不查正文——
#: 正文里为了解释「不用 total_shots == n」而提到字段名是正常的。
_FORBIDDEN_KEYS = {
    "total_shots", "shot_count", "shots", "beat", "emphasis",
    "sfx", "transition_next", "crop", "sweep", "json_schema", "schema",
    # 2026-11-27 起的契约字段（枚举值由 `shots.py` 定义）：题材可以写「什么光符合本片」，
    # 但不能自己另立一套词表，否则 base 的校验和 profile 的描述会各说各话。
    "shot_size", "time_of_day", "light_key",
}


@dataclass(frozen=True)
class ShotProfile:
    """一个题材口径。字段含义见 `prompts/profiles/_schema.md`。"""

    name: str
    label: str = ""
    style_suffix: str = ""
    category_mix: dict = field(default_factory=lambda: dict(LEGACY_MIX))
    category_semantics: str = ""
    cut_granularity: str = "timeline"
    shot_range: tuple[int, int] | None = None
    #: 单镜时长门限（秒）。None = 用程序默认（下限 `shots.MIN_SHOT_S`、上限 `shots.MAX_SHOT_S`）。
    #: 只影响**校验与提示**，不改时间轴 —— 边界仍由模型给的字幕 cue / 程序等分决定。
    min_shot_s: float | None = None
    max_shot_s: float | None = None
    era_forbidden: tuple[str, ...] = ()
    visual_ref: str = ""
    anchor_table: str = "soft"
    director_mode: str = "llm"
    motion_mix: dict | None = None
    batch_size: int = 0
    source: Path | None = None
    #: 解析时的非致命提示（如「profile 里写了契约字段」），由调用方决定要不要打出来。
    notes: tuple[str, ...] = ()

    @property
    def is_situation(self) -> bool:
        return self.cut_granularity == "situation"

    def with_overrides(self, *, shot_range=None, batch_size=None) -> "ShotProfile":
        """剧级 `user_config.json` 覆盖 profile 默认值（改一个值不必复制整个 profile）。"""
        kw = {}
        if shot_range:
            kw["shot_range"] = tuple(int(x) for x in shot_range)
        if batch_size is not None:
            kw["batch_size"] = int(batch_size)
        return replace(self, **kw) if kw else self


# ---------------------------------------------------------------- 解析

_INLINE_LIST = re.compile(r"^\[(.*)\]$")
_INLINE_MAP = re.compile(r"^\{(.*)\}$")


def _scalar(text: str):
    """受限标量：null / 数字 / 引号串 / 裸串。"""
    s = text.strip()
    if not s or s.lower() in ("null", "~", "none"):
        return None
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    m = _INLINE_LIST.match(s)
    if m:
        out = []
        for part in m.group(1).split(","):
            p = part.strip()
            if not p:
                continue
            try:
                out.append(int(p) if re.fullmatch(r"-?\d+", p) else float(p))
            except ValueError:
                out.append(p.strip("\"'"))
        return out
    m = _INLINE_MAP.match(s)
    if m:
        out: dict = {}
        for part in m.group(1).split(","):
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            k = k.strip().strip("\"'")
            v = v.strip()
            try:
                out[k] = int(v) if re.fullmatch(r"-?\d+", v) else float(v)
            except ValueError:
                out[k] = v.strip("\"'")
        return out
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _parse_fenced_block(text: str, path: Path) -> dict:
    """取第一个 ```yaml / ``` 围栏里的 `key: value`。"""
    m = re.search(r"^```ya?ml\s*$(.*?)^```\s*$", text, flags=re.S | re.M | re.I)
    if not m:
        raise ValueError(
            f"{path} 里没有 ```yaml 代码块。profile 的机器可读参数必须放在围栏里，"
            "正文只写给人看的说明。")
    data: dict = {}
    for lineno, line in enumerate(m.group(1).splitlines(), start=1):
        raw = line.rstrip()
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw[:1] in (" ", "\t"):
            raise ValueError(f"{path} 的 yaml 块第 {lineno} 行有缩进，本格式不支持嵌套：{raw!r}")
        if ":" not in raw:
            raise ValueError(f"{path} 的 yaml 块第 {lineno} 行不是 key: value：{raw!r}")
        k, v = raw.split(":", 1)
        data[k.strip().lower()] = _scalar(v)
    return data


def _opt_seconds(value, path: Path, key: str) -> float | None:
    """可选的秒数参数。`null` / 缺失 → None（用程序默认），写了就必须是正数。"""
    if value is None:
        return None
    try:
        sec = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{path} 的 {key}={value!r} 不是数字")
    if not (2.0 <= sec <= 300.0):
        raise ValueError(f"{path} 的 {key}={sec:g} 超出合理区间 [2, 300] 秒")
    return sec


def _section_bullets(text: str, heading: str) -> str:
    """取 `## heading` 下的 `- ` 条目（profile 里写给人/模型看的语义段落）。"""
    m = re.search(rf"^##\s*{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s|\Z)",
                  text, flags=re.S | re.M)
    if not m:
        return ""
    lines = [ln.rstrip() for ln in m.group(1).splitlines()]
    kept = [ln for ln in lines if ln.strip().startswith(("-", "*", "1.", "2.", "3."))]
    return "\n".join(kept).strip()


def _section_words(text: str, heading: str) -> tuple[str, ...]:
    """取 `## heading` 下第一个围栏里的词表（空白/换行分隔）。"""
    m = re.search(rf"^##\s*{re.escape(heading)}[^\n]*\n(.*?)(?=^##\s|\Z)",
                  text, flags=re.S | re.M)
    if not m:
        return ()
    body = m.group(1)
    fence = re.search(r"^```[^\n]*\n(.*?)^```", body, flags=re.S | re.M)
    words = (fence.group(1) if fence else body).split()
    # 单字词条会误报（"手"会命中"手机"以外的所有词），schema 里明确禁用
    return tuple(w for w in words if len(w) >= 2)


def available() -> list[str]:
    """可选的 profile 名（文件名去掉 .md，`_` 开头的模板文件不算）。"""
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(p.stem for p in PROFILES_DIR.glob("*.md")
                  if not p.stem.startswith("_"))


def load(name: str) -> ShotProfile:
    """按名读一个 profile 并校验。找不到时把可选清单一起报出来。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("profile 名为空")
    path = PROFILES_DIR / f"{name}.md"
    if not path.is_file():
        have = "、".join(available()) or "（目录里还没有任何 profile）"
        raise FileNotFoundError(f"没有这个分镜 profile：{name}（{path}）。现有：{have}")
    text = path.read_text(encoding="utf-8-sig")
    data = _parse_fenced_block(text, path)

    notes: list[str] = []
    if data.get("name") and str(data["name"]).strip() != name:
        raise ValueError(f"{path} 的 name={data['name']!r} 与文件名 {name!r} 不一致")

    mix = data.get("category_mix") or dict(LEGACY_MIX)
    if not isinstance(mix, dict):
        raise ValueError(f"{path} 的 category_mix 必须写成 {{prop: 0.3, ...}}")
    mix = {str(k): float(v) for k, v in mix.items()}

    rng = data.get("shot_range")
    if rng is not None:
        if not (isinstance(rng, list) and len(rng) == 2):
            raise ValueError(f"{path} 的 shot_range 必须写成 [下限, 上限]")
        rng = (int(rng[0]), int(rng[1]))

    cut = str(data.get("cut_granularity") or "timeline").strip().lower()
    if cut not in CUT_MODES:
        raise ValueError(f"{path} 的 cut_granularity={cut!r}，只能是 {CUT_MODES}")

    anchor = str(data.get("anchor_table") or "soft").strip().lower()
    if anchor not in ANCHOR_MODES:
        raise ValueError(f"{path} 的 anchor_table={anchor!r}，只能是 {ANCHOR_MODES}")

    dmode = str(data.get("director_mode") or "llm").strip().lower()
    if dmode not in DIRECTOR_MODES:
        raise ValueError(f"{path} 的 director_mode={dmode!r}，只能是 {DIRECTOR_MODES}")

    motion_mix = data.get("motion_mix")
    if motion_mix is not None and not isinstance(motion_mix, dict):
        raise ValueError(f"{path} 的 motion_mix 必须是 {{意图: 比例}}")

    lo_s = _opt_seconds(data.get("min_shot_s"), path, "min_shot_s")
    hi_s = _opt_seconds(data.get("max_shot_s"), path, "max_shot_s")
    if lo_s is not None and hi_s is not None and hi_s <= lo_s:
        raise ValueError(f"{path} 的 max_shot_s={hi_s:g} 必须大于 min_shot_s={lo_s:g}")

    prof = ShotProfile(
        name=name,
        label=str(data.get("label") or name),
        style_suffix=str(data.get("style_suffix") or "").strip(),
        category_mix=mix,
        category_semantics=_section_bullets(text, "category_semantics"),
        cut_granularity=cut,
        shot_range=rng,
        min_shot_s=lo_s,
        max_shot_s=hi_s,
        era_forbidden=_section_words(text, "era_forbidden"),
        visual_ref=str(data.get("visual_ref") or "").strip(),
        anchor_table=anchor,
        director_mode=dmode,
        motion_mix=motion_mix,
        source=path,
        notes=tuple(notes),
    )
    _check(prof, data)
    return prof


def _check(prof: ShotProfile, data: dict) -> None:
    """schema 里那 5 条硬约束。宁可报错，也不要让一份写歪的 profile 静默生效。"""
    where = prof.source

    # `style_suffix` 已不再参与出图（风格串只认剧级 `style.json`，见 style.py）。
    # 文件里留着这一句时仍然校验格式，免得它以后被误当成有效口径；不写也放行。
    suf = prof.style_suffix
    if suf:
        if not suf.endswith((".", "。", ",")):
            raise ValueError(f"{where} 的 style_suffix 必须以英文句号收尾（现在结尾是 "
                             f"{suf[-12:]!r}）")
        if "{" in suf or "}" in suf:
            raise ValueError(f"{where} 的 style_suffix 里不要写占位符")
        low = suf.lower()
        if "no text" in low or "no letters" in low:
            raise ValueError(
                f"{where} 的 style_suffix 里不要写防文字/防乱码收尾句"
                "（由程序统一追加，写在 profile 里会和它重复）")

    mix = prof.category_mix
    unknown = set(mix) - set(LEGACY_MIX)
    if unknown:
        raise ValueError(f"{where} 的 category_mix 有不认识的分层：{sorted(unknown)}")
    total = sum(mix.values())
    if not (0.98 <= total <= 1.02):
        raise ValueError(f"{where} 的 category_mix 三项相加 = {total:.3f}，应约等于 1")
    if any(v < 0.05 for v in mix.values()):
        raise ValueError(f"{where} 的 category_mix 有一项 < 0.05：{mix}")
    if mix.get("prop", 0) <= 0 and mix.get("character_back", 0) <= 0:
        raise ValueError(f"{where} 的 category_mix 里 prop 与 character_back 不能同时为 0"
                         "（否则全片只剩空镜）")

    if prof.is_situation:
        if not prof.shot_range:
            raise ValueError(f"{where} 声明了 situation 切分，必须给 shot_range")
        lo, hi = prof.shot_range
        if lo < 1 or hi < lo:
            raise ValueError(f"{where} 的 shot_range {list(prof.shot_range)} 不合法")
        if hi > 2 * lo:
            raise ValueError(
                f"{where} 的 shot_range {list(prof.shot_range)} 上限超过下限的 2 倍，"
                "等于没限——请给一个人工验过的窄区间")
    elif prof.shot_range:
        raise ValueError(f"{where} 是 timeline 切分，不该声明 shot_range（镜数由程序按配音算）")

    hits = sorted(_FORBIDDEN_KEYS & set(data))
    if hits:
        raise ValueError(
            f"{where} 的 yaml 里出现了契约层键 {hits}：字段枚举与配额只写在 "
            f"prompts/{BASE_NAME} 一处，写进 profile 会和 base 漂成两份口径")


# ---------------------------------------------------------------- 选哪个 profile

def from_config(project: str | None = None) -> ShotProfile | None:
    """读某部剧的配置（不传 = 当前剧）。没配 `shots.profile` 返回 None——
    要跑 S3 的地方应改用 `shots.require_profile()`，那里会报错而不是返回 None。"""
    sec = load_raw(project).get("shots") or {}
    if not isinstance(sec, dict):
        return None
    name = str(sec.get("profile") or "").strip()
    if not name:
        return None
    prof = load(name)
    return prof.with_overrides(shot_range=sec.get("shot_range"),
                               batch_size=sec.get("batch_size"))


def active_name() -> str:
    """只要名字（给 `status` / `config` 这类只展示的地方用）。"""
    prof = from_config()
    return prof.name if prof else ""


def scan_era(prof: ShotProfile, items) -> list[tuple[str, str]]:
    """时代穿帮反扫：在给定文本里找 `era_forbidden` 的词。

    `items` 传 `[(位置标签, 文本)]`，例如 `[("镜 007", dalle_prompt), ...]` 或
    `[("稿件", script)]`。返回 `[(位置标签, 命中词)]`，同一位置同一词只报一次。

    **只 warning 不拦**：命中可能是在写「以今人视角回望」的合法引子。但 AI 写年代戏
    最常见的错就是把当代物件写进 1980 年代，而这个错在成片里是硬伤——出图之后
    才发现要重出二十张。所以宁可多提示一句。
    """
    if not prof.era_forbidden:
        return []
    hits: list[tuple[str, str]] = []
    for where, text in items:
        if not text:
            continue
        seen = []
        for w in prof.era_forbidden:
            if w in text and w not in seen:
                seen.append(w)
        if seen:
            hits.append((where, "、".join(seen)))
    return hits
