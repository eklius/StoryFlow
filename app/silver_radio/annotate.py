"""S5.5 叙事强度标注：让 LLM 只回答「这一镜有多重」，不回答「怎么剪」。

**2026-11-18 起标注内嵌进 `shots.json`，不再单独产出 `annotations.json`。**
新工程：导演字段（beat/emphasis/motion/sfx/transition_next）随 S3 落盘就在
`shots.json` 里，`from_shots` 只补一个 `emphasis_final`（削配额后的最终强度）+
顶层 `annotation` 元信息，S5 不再单独跑 LLM。
老工程：仍可走原三态协议（`prompts/03_annotate.md` → `raw/03_annotate.json`），
`finalize` 会把 LLM 那趟的结果并进 `shots.json`（连导演字段一起覆盖）。

## 为什么要有这一层

`edit.py` 原本挑高潮镜是**按位置等距**（第 n×10% 处），再用 `category` 微调，
优先 `prop` / `character_back`。但 `category` 说的是**画面类型**，不是**叙事强度**。
实测 `尸女` 54 镜的结果：被选中的 5 个高潮镜里，第 21 镜（「接朋友视频炫耀」）
拿到了跳切 1.5 倍 + 鼓声 0.65，而第 23 镜（「看清尸斑、皮肉腐烂、吓得魂不附体」）
只是普通横摇 —— 只因为第 23 镜的 category 是 `environment`，被 prefer 列表排除。

这说明一个事实：**用拍照构图去推叙事强度，必然错配**。
画面是「环境空镜」不代表这段文字不惊悚（恐怖感恰恰最常靠空镜承载）。

## 现在模型管到哪一层（2026-11-14，扩到「运镜/音效/转场」三件事）

用户要求「运镜、音效、浮尘、扫光、转场都按文稿来」。浮尘和扫光是纯规则
（测图片色温、按图片边界挂段），不需要模型；需要判断的是三个字段：

- `motion`          —— 这一镜**整段怎么动**，填意图词（`push_in` / `pull_out` /
  `pan_lr` / `pan_rl` / `tilt_down` / `tilt_up` / `drift_down` / `drift_up` /
  `dutch` / `still`），映射到具体 profile 由 `edit.py` 按 `motion.intent` 做。
- `sfx`             —— 这一镜**画面上**加哪条音效，取自 `edit.sfx.pool` 的 21 条
  文件名（含 `.MP3`），一镜最多一条。
- `transition_next` —— 这一镜**交给下一镜**时挂哪个转场，取自 `edit.transition.pool`
  的 30 个白名单，或写 `"硬切"`；留空表示听规则的。

`scene_audio`（给人声加混响的 85 个剪映音频特效）**已从标注里移除**：它挂在配音
片段上，而本项目出片走模板模式，`edit.py` 的 `audio_on` 在草稿模式恒为 False
（实测 `scene_audio_applied=False`、`voice_runs=0`），标了也不生效。字段仍保留在
`annotations.json` 里恒为空串，旧文件照样能读。

**为什么运镜只收意图词、不收 profile 名**：profile 库会换、幅度会调，模型训练时
见不到这些常量。让它只表达「想逼近 / 想抽离」，换库只改 `motion.intent` 这一张表，
不用重跑标注。2026-11-14 之前这里写的是「运镜方向不接受模型指定」，因为 90/10
是序列级约束；现在用户明确要按文稿，于是改为「意图优先、调度器兜底」——
意图缺失或词不认识时，仍走原来那套每 3 刀进动态组、相邻不重复的调度器。

但**参数仍然由程序定**，这是刻意的分工：

1. 转场时长不取模型的话，一律用清单里的默认值，并按「不超过两侧镜长 40%」夹紧——
   模型没有秒表，也看不到剪映对超长转场的渲染限制。
2. 重叠式的补偿由程序算：选了叠化就自动把前一段加长一个转场时长。
   模型只表达「想要柔一点」，不理解 `is_overlap` 这个坑，绝不让它决定时长。
3. 名字必须**一字不差**命中清单，**且在项目白名单里**，否则这条选择作废、
   回退到 beat 规则并计入 warning。模型会写「柔和叠化」这种自造名，
   也会挑到爱心/红包雨这类和题材冲突的效果。
4. 音效音量、时长截断、重复抑制、开场 opener 兜底，全由程序算（见 `_sfx_from_notes`）。

## 输出字段

- `beat`            —— 叙事功能：setup / tension / reveal / release
- `emphasis`        —— 视觉强度 0/1/2，**只用来给规则层排序**，不是定量
- `motion`          —— 运镜意图词，或空（退回调度器）
- `sfx`             —— 音效文件名，或空（不加）
- `transition_next` —— 转场真名或 `"硬切"`（进白名单 + 素材清单校验）
- `scene_audio`     —— **不再由模型回答**，恒为空串（保留字段是为兼容旧标注文件）

任何字段缺失或非法**都不硬失败**，只降级：beat→setup、emphasis→0、
motion/sfx/转场→空（回退规则）。这样模型判断错了最坏是「不好看」，
不会「生成失败」。手改 `shots.json` 里每镜的 `emphasis_final`（最终强度），
重跑 S6 即生效（不加 --force 不会被覆盖）。

## 喂给模型的「这一镜讲了什么」

`build_prompt` 每镜喂的是 `subtitle`（本地从配音时间轴强制回填的旁白原文，
每镜 86~178 字），缺失才退回 `script_context`（LLM 的 40 字摘要）。
**原文优先**：摘要会把「当众被泼脏水」压成「遭嫌弃」，判 emphasis 时看不到动作。
两者都空就**直接报错**：那种 shots.json 是 S3 预演写出来的空壳（`_dry_run: true`），
喂进去 54 行空行，模型只能瞎猜，跑出来的标注比没有更糟。

## 为什么一次问全片、不分批

分批的理由本来是「怕输出太长被截断」，但代价是**模型看不到全局节拍**，
容易在批次交界处把铺垫标成爆点、把爆点漏掉。
一次给全 54 镜，模型能横向比较「哪几镜才是全片最狠的」，
配额也可以在 prompt 里一次说准（全片只准标 5 个），比按批分摊更可控。
一镜两行、54 镜约 3.5k token 输入、输出约 2k token，远在上下文窗口内。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import catalog
from .config import PROMPTS_DIR, load_raw
from .project import Project, write_if_changed

BEATS = ("setup", "tension", "reveal", "release")
EMPHASIS_MAX = 2

#: emphasis=2 占全片的目标比例（与 edit.motion.climax_ratio 默认 0.1 对齐）
CLIMAX_RATIO = 0.10
#: emphasis=1 的配额比例。给宽一点，它只影响运镜倾向，不影响高潮名额
HEAVY_RATIO = 0.35

# ---- 单文件版（2026-11-18）：标注内嵌进 shots.json，不再写 annotations.json ----
#: 削配额之后的**最终**强度。下游（edit.pick_climax / 草稿）只认这个；
#: 手改就改它——`emphasis` 那一栏保留 LLM 原判，作为对照。
FIELD_EMPH_FINAL = "emphasis_final"
#: 被配额降级过就记一笔（只在真降级时写，没降级的镜不带这个键，文件小一点）
FIELD_CLIPPED = "annotation_clipped"
#: shots.json 顶层的标注元信息
KEY_META = "annotation"
#: 老工程兼容：2026-11-18 之前标注是独立文件
LEGACY_NAME = "annotations.json"


# ---------------------------------------------------------------- Prompt

def _tr_pool() -> list[str]:
    """项目配置里的转场白名单。空列表 = 不限制（退回全量 453 种，仅诊断用）。"""
    from .config import load_raw
    tr = (load_raw().get("edit") or {}).get("transition") or {}
    pool = tr.get("pool")
    return [str(x) for x in pool] if isinstance(pool, list) else []


def _motion_intent() -> dict:
    """运镜意图表：{意图词: {label, profile, when}}。"""
    from .config import load_raw
    m = (load_raw().get("edit") or {}).get("motion") or {}
    it = m.get("intent") or {}
    return {k: v for k, v in it.items() if not k.startswith("_") and isinstance(v, dict)}


def _motion_pool() -> str:
    """渲染给模型看的运镜意图清单。模型只填意图词，不填 profile 名。"""
    rows = _motion_intent()
    if not rows:
        return "（未配置运镜意图表）"
    return "\n".join(f"- `{k}` {v.get('label', '')}：{v.get('when', '')}"
                     for k, v in rows.items())


def sfx_enabled() -> bool:
    """音效总闸 `edit.sfx.enabled`。false = 本片不加任何音效（2026-11-25 用户口径）。

    关掉之后不只 draft 不出音效轨，连标注 prompt 都不再要模型填 `sfx`——
    否则模型还是会老老实实挑 16 个标签，落盘进 shots.json，最后全被丢弃，
    白白多花 token，也让人误以为「音效还在」。
    """
    from .config import load_raw
    s = (load_raw().get("edit") or {}).get("sfx") or {}
    return bool(s.get("enabled", True))


def _sfx_rules() -> list[dict]:
    """音效白名单：`edit.sfx.pick_rules.rules`。空列表 = 老配置，回退到整池自由选。"""
    from .config import load_raw
    s = (load_raw().get("edit") or {}).get("sfx") or {}
    rules = (s.get("pick_rules") or {}).get("rules") or []
    return [r for r in rules
            if isinstance(r, dict) and r.get("file") and r.get("tag")]


def sfx_quota(chars: int, shots: int = 0) -> int:
    """全片音效条数上限：按**字数**算，不按镜数。

    用户口径（2026-11-18）：每 400–500 字最多 1 条。取中值 450。
    旧口径是 `镜数 × 0.55`（山村 159 镜 → 87 条 ≈ 每 1.8 镜一条），
    那不是「克制」，是每句话都在响，模型也只能瞎选。

    同时不低于 5 条（短稿也得有起伏），不超过镜数的 1/3（一镜一条以上没意义）。
    """
    per = 450
    from .config import load_raw
    cp = ((load_raw().get("edit") or {}).get("sfx") or {}).get("pick_rules") or {}
    span = cp.get("chars_per") or []
    if isinstance(span, (list, tuple)) and len(span) == 2:
        try:
            per = max(1, int(round((float(span[0]) + float(span[1])) / 2)))
        except (TypeError, ValueError):
            per = 450
    n = max(5, int(round(max(0, chars) / per)))
    if shots > 0:
        n = min(n, max(5, shots // 3))
    return n


def _sfx_pool() -> str:
    """渲染给模型看的音效清单。

    配了 `pick_rules` 就只列那 5 个标签（2026-11-18 用户定：只准选这 5 条，
    别的 pool 素材一律不许选）；没配才退回整池分组清单。

    **不显示文件名**（2026-11-23 改）：原来每行写成「`重鼓转折` → `鼓.MP3`」，
    模型会照着文件名格式自由发挥，实测《十年账》59 镜里填出 11 个池内真文件名
    （情绪-疑问/情绪-下降/叮-情绪/敲鼓…），下游按 5 条白名单落地时全被挡掉，
    16 条标注只响了 6 条。只给标签，模型就没有文件名可抄。
    """
    from .config import load_raw
    s = (load_raw().get("edit") or {}).get("sfx") or {}
    rules = _sfx_rules()
    if rules:
        pool = {str(x.get("file")): x for x in (s.get("pool") or [])
                if isinstance(x, dict) and x.get("file")}
        out = []
        for r in rules:
            meta = pool.get(str(r["file"])) or {}
            dur = float(meta.get("dur_s") or 0)
            out.append(f"- `{r['tag']}`（{dur:.2f}s）：{r.get('when', '')}")
        return "\n".join(out)

    pool = s.get("pool") or []
    order = ["ambience", "tension", "impact", "transition", "emotion", "opener"]
    groups: dict[str, list] = {}
    for x in pool:
        if isinstance(x, dict) and x.get("file"):
            groups.setdefault(str(x.get("group") or "other"), []).append(x)
    keys = [g for g in order if g in groups] + [g for g in groups if g not in order]
    out = []
    for g in keys:
        out.append(f"### {g}（{len(groups[g])} 条）")
        for x in groups[g]:
            out.append(f"- `{x['file']}`（{float(x.get('dur_s') or 0):.2f}s）{x.get('use', '')}")
    return "\n".join(out) if out else "（未配置音效池）"


def build_prompt(project: Project) -> str:
    """拼全片一份 Prompt。模板在项目根的 `prompts/03_annotate.md`（可直接改判据与例子）。

    每次重拼，不用旧快照（同 shots.build_prompt 的口径）。
    """
    if not project.shots.is_file():
        raise FileNotFoundError(f"缺 {project.shots}：先完成 S3 分镜落盘")
    board = json.loads(project.shots.read_text(encoding="utf-8"))
    shots = board.get("shots") or []
    if not shots:
        raise ValueError("shots.json 里没有分镜")

    total = len(shots)
    dur_s = float(board.get("total_duration_s") or 0)
    n_climax = max(1, int(round(total * CLIMAX_RATIO)))
    n_heavy = max(1, int(round(total * HEAVY_RATIO)))

    lines = []
    empty: list[int] = []
    for s in shots:
        # 这一镜「讲了什么」有两个来源：subtitle 是本地从配音时间轴强制回填的原文
        # （每镜 86~178 字），script_context 是 LLM 给的 40 字摘要。
        # **原文优先、摘要兜底**：判 beat / emphasis 靠的是「这段文字在做什么」，
        # 摘要已经是二手的，容易把「当众被泼脏水」压成「遭嫌弃」这种看不到动作的句子。
        # 两者都空说明这张分镜是空壳（跑过 S3 预演会这样），喂进去就是 54 行空行，
        # 模型只能瞎猜，所以直接报错而不是照跑。
        ctx = (s.get("subtitle") or "").strip() \
            or (s.get("script_context") or "").strip()
        ctx = re.sub(r"\s+", " ", ctx)
        if not ctx:
            empty.append(int(s.get("id") or 0))
        cat = (s.get("category") or "").strip()
        d = float(s.get("duration_s") or s.get("duration_seconds") or 0)
        head = f"[{s['id']:02d}] ({cat}, {d:.1f}s)" if cat else f"[{s['id']:02d}] ({d:.1f}s)"
        lines.append(f"{head} {ctx}")
    if empty:
        raise ValueError(
            f"{len(empty)} 镜没有任何文字（{empty[:8]}{'…' if len(empty) > 8 else ''}）："
            f"script_context 与 subtitle 都是空的。这份 shots.json 可能是 S3 预演"
            f"写出来的空壳，先重跑 S3 定稿，否则标注只能靠猜。")

    # 音效配额按**字数**算（每 400–500 字 1 条），不按镜数——旧口径 0.55×镜数
    # 在山村是 87 条，等于每句都响。没有 script.txt 时用实测语速 3.2 字/秒兜底。
    chars = 0
    if project.script.is_file():
        chars = len(re.findall(r"[\u4e00-\u9fff]",
                              project.script.read_text(encoding="utf-8-sig")))
    if chars <= 0:
        chars = int(dur_s * 3.2)
    n_sfx = sfx_quota(chars, total) if sfx_enabled() else 0

    template = (PROMPTS_DIR / "03_annotate.md").read_text(encoding="utf-8")
    text = (template
            .replace("{duration_minutes}", f"{dur_s / 60:.1f}")
            .replace("{total}", str(total))
            .replace("{n_climax}", str(n_climax))
            .replace("{n_heavy}", str(n_heavy))
            .replace("{transition_pool}", catalog.transition_pool(_tr_pool() or None))
            .replace("{motion_pool}", _motion_pool())
            .replace("{sfx_pool}",
                     _sfx_pool() if sfx_enabled() else
                     "（**本片不加音效**：`sfx` 每一条都写空字符串 `\"\"`，"
                     "上面第三节的音效规则本片不适用，配额按 0 条算）")
            .replace("{n_sfx}", str(n_sfx))
            .replace("{segments}", "\n".join(lines)))
    left = sorted(set(re.findall(r"\{[a-z_]+\}", text)))
    if left:
        raise ValueError(f"标注模板还有未替换的占位符：{left}")
    return text


# ---------------------------------------------------------------- 解析

def spread_candidates(ids: list[int], want: int) -> list[int]:
    """从有序候选里均匀抽 want 个。

    为什么不能直接取前 want 个：模型的 emphasis=2 常常连标几镜相邻的爆点
    （「摸到腐尸、看清尸斑、被箍住」本来就是连着发生的），全取会让高潮挤成一坨。
    等距抽样保证这些尖峰在全片铺开。
    """
    if want <= 0 or not ids:
        return []
    if len(ids) <= want:
        return sorted(ids)
    step = len(ids) / want
    out: list[int] = []
    for i in range(want):
        j = int(round((i + 0.5) * step - 0.5))
        j = min(max(j, 0), len(ids) - 1)
        if ids[j] not in out:
            out.append(ids[j])
    for x in ids:                      # 去重后不足则顺次补
        if len(out) >= want:
            break
        if x not in out:
            out.append(x)
    return sorted(out[:want])


def parse(raw: str, ids: list[int]) -> tuple[list[dict], list[str]]:
    """解析标注。**不抛异常**——坏数据回退默认值，只在 warnings 里记。

    与 shots.parse_llm_shots 的硬失败策略不同：那里错了整个分镜要重跑（花钱重来），
    这里错了最坏只是这一镜的运镜退回常规，不值得让流程失败。
    """
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.M).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return [], [f"标注不是合法 JSON（第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}）"]

    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], ["标注里没有 items 数组"]

    got: dict[int, dict] = {}
    bad_beat = bad_emph = 0
    bad_tr: list[str] = []
    bad_motion: list[str] = []
    bad_sfx: list[str] = []
    off_rule: list[str] = []
    from .config import load_raw
    _edit = load_raw().get("edit") or {}
    allowed_motion = {k for k in ((_edit.get("motion") or {}).get("intent") or {})
                      if not k.startswith("_")}
    allowed_sfx = {str(x.get("file")) for x in ((_edit.get("sfx") or {}).get("pool") or [])
                   if isinstance(x, dict)}
    # pick_rules：标签 → 文件名的映射，同时就是白名单。
    # 空 = 老配置，退回整池自由选（不至于因为没配就一条音效都没有）。
    _rules = _sfx_rules()
    tag2file = {str(r["tag"]): str(r["file"]) for r in _rules}
    pick_allowed = set(tag2file.values())
    _trp = (_edit.get("transition") or {}).get("pool")
    allowed_tr = {str(x) for x in _trp} if isinstance(_trp, list) and _trp else set()

    # 字段**存在性**统计（不看值空不空）：模型拿旧版 Prompt 答的时候，
    # 整个 items 里根本不会出现 `motion` / `sfx` 这两个键。若只按值判空，
    # 表现就是「运镜全回落调度器、音效只剩开场兜底一条」，看起来像程序没接上。
    n_dict = sum(1 for it in items if isinstance(it, dict))
    has_mo_field = any(isinstance(it, dict) and "motion" in it for it in items)
    has_sfx_field = any(isinstance(it, dict) and "sfx" in it for it in items)

    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            sid = int(it.get("shot_id"))
        except (TypeError, ValueError):
            continue
        if sid not in ids:
            continue
        beat = str(it.get("beat") or "").strip().lower()
        if beat not in BEATS:
            beat = "setup"
            bad_beat += 1
        try:
            emph = int(it.get("emphasis"))
        except (TypeError, ValueError):
            emph = 0
        if emph not in (0, 1, 2):
            emph = 0
            bad_emph += 1

        # 转场：必须与素材清单里的名字**一字不差**，且在项目白名单里。
        # 模型偶尔会写「柔和叠化」这种自造名，或挑到白名单外的花哨效果，
        # 这里就地作废并计数，让 edit.py 回退到 beat 规则，而不是导出阶段才炸。
        tr = str(it.get("transition_next") or "").strip()
        if tr in ("none", "None", "无"):
            tr = ""
        if tr and tr != "硬切":
            if catalog.transition(tr) is None:
                bad_tr.append(tr)
                tr = ""
            elif allowed_tr and tr not in allowed_tr:
                bad_tr.append(tr)
                tr = ""

        # 场景音（人声空间效果）已从标注里去掉：2026-11-14 实测，
        # edit.py 的 `audio_on = enabled and not draft_mode` 让它在草稿模式下恒为
        # False（stats.scene_audio_applied=False、voice_runs=0），
        # 也就是 25 镜选的「空谷回声/洞穴回声」一个都没进草稿，纯属空转。
        # 字段保留恒空，让旧 annotations.json 仍能读、下游不用改判断。
        sc = ""

        # 运镜意图：模型只填意图词（push_in / pull_out …），映射到 profile 由
        # edit.py 按 config 的 motion.intent 做。写别的词就当没标注，退回调度器。
        mo = str(it.get("motion") or "").strip().lower()
        if mo in ("none", "None", "无", "auto", ""):
            mo = ""
        elif mo not in allowed_motion:
            bad_motion.append(mo)
            mo = ""

        # 音效：模型填的是**标签**（重鼓转折/悬疑紧张/…），先换成文件名；
        # 也接受直接写文件名（老回答、手改 shots.json 都走这条）。
        # 配了 pick_rules 就只认那 5 个文件，其余 pool 素材一律作废——
        # 2026-11-18 用户口径：不给白名单，模型会把 21 条当调色盘乱配。
        sfx = str(it.get("sfx") or "").strip()
        if sfx in ("none", "None", "无", "不加", ""):
            sfx = ""
        else:
            sfx = tag2file.get(sfx, sfx)
            if sfx in pick_allowed:
                pass
            elif sfx in allowed_sfx and pick_allowed:
                off_rule.append(sfx)
                sfx = ""
            elif sfx not in allowed_sfx:
                bad_sfx.append(sfx)
                sfx = ""

        got[sid] = {"shot_id": sid, "beat": beat, "emphasis": emph,
                    "why": str(it.get("why") or "").strip()[:40],
                    "transition_next": tr, "scene_audio": sc,
                    "motion": mo, "sfx": sfx}

    warnings: list[str] = []
    # 整份答卷都没有这两个字段 → 拿的是旧版 Prompt 的回复，重新问一次才有货。
    # 放在最前面，别让它被后面一堆「已作废」盖过去。
    if n_dict >= 3 and not has_sfx_field and not has_mo_field:
        warnings.append(
            f"整份答卷（{n_dict} 条）都没有 motion / sfx 字段：这是**旧版 Prompt 的回复**。"
            f"运镜将全部回落随机调度、音效只剩开场兜底一条。"
            f"请点「重新拼 Prompt」→ 拿新 Prompt 让模型重答 → 再粘贴落盘")
    elif not has_sfx_field:
        warnings.append(f"整份答卷（{n_dict} 条）没有 sfx 字段：音效只会剩开场兜底一条")
    elif not has_mo_field:
        warnings.append(f"整份答卷（{n_dict} 条）没有 motion 字段：运镜将全部回落随机调度")
    if bad_tr:
        uniq = sorted(set(bad_tr))
        warnings.append(f"{len(bad_tr)} 条转场不在清单或白名单里（{uniq[:4]}），已作废、改走 beat 规则")
    if bad_motion:
        uniq = sorted(set(bad_motion))
        warnings.append(f"{len(bad_motion)} 条运镜意图不认识（{uniq[:4]}），已退回调度器")
    if bad_sfx:
        uniq = sorted(set(bad_sfx))
        warnings.append(f"{len(bad_sfx)} 条音效既不是标签也不在 pool 里（{uniq[:4]}），已作废")
    if off_rule:
        uniq = sorted(set(off_rule))
        warnings.append(
            f"{len(off_rule)} 条音效不在 pick_rules 的 5 个标签里（{uniq[:4]}），已作废——"
            f"这是模型还在按旧口径从整池里挑，用新版 Prompt 重跑才会只给这 5 个")
    missing = [i for i in ids if i not in got]
    if missing:
        warnings.append(f"标注缺 {len(missing)} 镜（{missing[:8]}{'…' if len(missing) > 8 else ''}），"
                        f"这些镜回退等距算法")
        for i in missing:
            got[i] = {"shot_id": i, "beat": "setup", "emphasis": 0,
                      "why": "", "transition_next": "", "scene_audio": "",
                      "motion": "", "sfx": "", "missing": True}
    if bad_beat:
        warnings.append(f"{bad_beat} 条 beat 值非法，已置 setup")
    if bad_emph:
        warnings.append(f"{bad_emph} 条 emphasis 非法，已置 0")
    return [got[i] for i in ids], warnings


def enforce_quota(items: list[dict], n_climax: int, n_heavy: int) -> tuple[list[dict], list[str]]:
    """超配额时降级。优先保留**写了 why** 的——有理由的标注更可能是真判断。

    不能简单按顺序截断：模型常把真爆点标在片末，按顺序砍会砍掉真爆点。
    """
    warnings: list[str] = []
    twos = [x for x in items if x.get("emphasis") == 2 and not x.get("missing")]
    if len(twos) > n_climax:
        # 先按 id 铺开抽稀，再把抽掉的降级。
        # 不能顺序截断：模型标爆点常是「3,4,5,6 连着的四个」，顺序砍会留下
        # 四个挨着的，却把后面散落的真爆点砍掉。
        all_ids = [x["shot_id"] for x in twos]
        preferred = [x["shot_id"] for x in twos if x.get("why")]
        # 抽稀在「全部候选」上做，保证空间铺开；why 只用于同分时的微调
        keep = set(spread_candidates(all_ids, n_climax))
        if len(keep) < n_climax:
            for sid in preferred:
                if len(keep) >= n_climax:
                    break
                keep.add(sid)
        for x in twos:
            if x["shot_id"] not in keep:
                x["emphasis"] = 1
                x["quota_clipped"] = True
        warnings.append(f"{len(twos)} 条标了 emphasis=2，超配额 {n_climax}，"
                        f"已抽稀保留 {len(keep)} 条、{len(twos) - len(keep)} 条降为 1")

    ones = [x for x in items if x.get("emphasis") == 1]
    if len(ones) > n_heavy:
        # 砍的时候先砍「叙事上最不需要的」：release/setup 先走，tension/reveal 后走。
        # 按顺序砍会把片尾的真紧张段落砍掉，留下片头一堆铺垫，那是错的。
        rank = {"setup": 0, "release": 0, "tension": 2, "reveal": 1}
        ordered = sorted(ones, key=lambda x: (rank.get(x.get("beat") or "", 0),
                                              x.get("shot_id", 0)))
        drop = len(ones) - n_heavy
        for x in ordered[:drop]:
            x["emphasis"] = 0
            x["quota_clipped"] = True
        warnings.append(f"emphasis=1 超配额 {n_heavy}，已降级 {drop} 条"
                        f"（优先保留 tension/reveal）")
    return items, warnings


# ---------------------------------------------------------------- 落盘
#
# 2026-11-18 起「彻底一份」：标注内嵌进 shots.json，不再单独写 annotations.json。
# 原因：实测三份工程里 annotations.json 与 shots.json 的导演字段 100% 逐镜相同
# （尸女 128/128、山村 159/159、不小心 290/290，零降级、零手改），两份文件没有
# 任何独有信息，却要维护同步。现在 shots.json 就是唯一真相：
#     emphasis          ← 豆包原判（S3 落盘时给的）
#     emphasis_final    ← 削过配额的最终值，下游只认它；手改也改它
#     annotation_clipped← 被配额降级过才出现（没降级的镜不带这个键）
#     annotation{...}   ← 顶层元信息：来源 / 配额 / 警告
# 老工程的 annotations.json 仍然能读（_load_legacy），写标注时顺手迁移并删掉。


def _read_board(project: Project) -> dict:
    """读 shots.json（不存在 / 坏了都当空）。"""
    try:
        return json.loads(project.shots.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _items_from_board(board: dict) -> tuple[dict[int, dict], str]:
    """把 shots.json 每镜的字段还原成下游要的 {shot_id: item}。

    一个 `emphasis_final` 都没有就返回空——说明这版 shots 还没标注过
    （老工程 / S3 预演壳子），交给 `_load_legacy` 回落老文件。
    """
    shots = board.get("shots") or []
    if not shots or not any(FIELD_EMPH_FINAL in s for s in shots):
        return {}, ""
    out: dict[int, dict] = {}
    for s in shots:
        try:
            sid = int(s["id"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            emph = int(s.get(FIELD_EMPH_FINAL, s.get("emphasis") or 0) or 0)
        except (TypeError, ValueError):
            emph = 0
        out[sid] = {
            "shot_id": sid,
            "beat": str(s.get("beat") or "setup"),
            "emphasis": emph,
            "why": "",
            "transition_next": str(s.get("transition_next") or ""),
            # scene_audio 已停用（草稿模式 audio_on 恒 False），恒为空串
            "scene_audio": "",
            "motion": str(s.get("motion") or ""),
            "sfx": str(s.get("sfx") or ""),
            # 扫光开关（Prompt §4.5 三类才为 true）；老工程没这个键就是 False
            "sweep": bool(s.get("sweep")),
            # 区分「老工程根本没这个字段」和「LLM 判了 false」——前者要在 S6 摘要里
            # 提示去跑 sweep 回填，后者是真判断，别误报。
            "sweep_known": "sweep" in s,
        }
    meta = board.get(KEY_META) or {}
    return out, str(meta.get("source") or "shots")


def _load_legacy(project: Project) -> tuple[dict[int, dict], str]:
    """读老格式 annotations.json（2026-11-18 之前的工程）。"""
    p = project.annotations
    if not p.is_file():
        return {}, ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, ""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}, ""
    out: dict[int, dict] = {}
    for it in items:
        if isinstance(it, dict) and isinstance(it.get("shot_id"), int):
            # 旧标注文件里还留着 scene_audio（25 个「空谷回声/洞穴回声」之类）。
            # 这一层已停用（草稿模式的 audio_on 恒 False），读进来就地清空，
            # 免得下游统计里出现一批永不生效的场景音，误导人以为它起作用了。
            if it.get("scene_audio"):
                it = {**it, "scene_audio": ""}
            out[it["shot_id"]] = it
    return out, str(data.get("source") or "")


def load(project: Project) -> tuple[dict[int, dict], str]:
    """读标注。返回 ({shot_id: item}, source)。

    先读 shots.json 内嵌（唯一真相），没有才回落老 annotations.json。
    两者都没有 / 都坏了 → 空 dict，`edit.pick_climax` 据此回退等距算法。
    """
    items, src = _items_from_board(_read_board(project))
    if items:
        return items, src
    return _load_legacy(project)


def has_annotation(project: Project) -> bool:
    """这一版 shots.json 是否已经带标注（有 emphasis_final 即算）。"""
    return bool(_items_from_board(_read_board(project))[0])


def _drop_legacy(project: Project) -> None:
    """把老 annotations.json 删掉：内容已并入 shots.json，留着两份必然对不上。

    只由写标注的路径调用（值已经迁移完了才删），不会在纯读路径上动手。
    """
    p = project.annotations
    if not p.is_file():
        return
    try:
        p.unlink()
    except (OSError, SystemExit):
        # SystemExit：某些宿主注入了删除保护 shim（拦截所有 unlink）。删不掉不影响
        # 正确性——load() 已经不读它了，只是文件多留一份。
        pass


def write_into_shots(project: Project, items: list[dict], *, source: str,
                     warnings: list[str] | None = None,
                     target_climax: int = 0, target_heavy: int = 0,
                     apply_director: bool = False) -> Path:
    """把标注写进 shots.json，prompt / 字幕 / 时长一字不动。

    apply_director=True 时连 beat/motion/sfx/transition_next 一起覆盖 —— 那是
    老工程走「LLM LLM 标注」的路径（它们的 shots.json 本来没有导演字段）。
    """
    board = _read_board(project)
    shots = board.get("shots") or []
    if not shots:
        raise ValueError("shots.json 里没有分镜，无法写标注")
    by_id = {int(x["shot_id"]): x for x in items if "shot_id" in x}
    for s in shots:
        it = by_id.get(int(s.get("id")))
        if not it:
            continue
        s[FIELD_EMPH_FINAL] = int(it.get("emphasis") or 0)
        if it.get("quota_clipped"):
            s[FIELD_CLIPPED] = True
        else:
            s.pop(FIELD_CLIPPED, None)
        if apply_director:
            s["beat"] = str(it.get("beat") or "setup")
            s["motion"] = str(it.get("motion") or "")
            s["sfx"] = str(it.get("sfx") or "")
            s["transition_next"] = str(it.get("transition_next") or "")
    board[KEY_META] = {
        "_说明": f"标注内嵌：{FIELD_EMPH_FINAL} 是削过配额的最终强度（手改这一栏，重跑 S6 即生效），"
                 f"emphasis 保留 LLM 原判；beat / motion / sfx / transition_next 来自 S3 导演字段。",
        "version": "silver-radio-4",
        "source": source or "director",
        "total_shots": len(shots),
        "target_climax": target_climax,
        "target_heavy": target_heavy,
        "warnings": list(warnings or []),
    }
    write_if_changed(project.shots, json.dumps(board, ensure_ascii=False, indent=2))
    _drop_legacy(project)
    return project.shots


def clear(project: Project) -> dict:
    """清除标注：抹掉 shots.json 里的标注字段（老 annotations.json 一并删）。

    清完之后 `edit.pick_climax` 回到「按位置等距」的老算法。
    """
    board = _read_board(project)
    shots = board.get("shots") or []
    removed = 0
    for s in shots:
        for k in (FIELD_EMPH_FINAL, FIELD_CLIPPED):
            if k in s:
                s.pop(k)
                removed += 1
    had_meta = KEY_META in board
    board.pop(KEY_META, None)
    if removed or had_meta:
        write_if_changed(project.shots,
                         json.dumps(board, ensure_ascii=False, indent=2))
    _drop_legacy(project)
    project.unmark("annotate")
    return {"removed": removed, "shots": project.shots}


# ---------------------------------------------------------------- 主流程

def finalize(project: Project, raw: str, *, force: bool = False,
             source_tag: str = "") -> dict:
    """校验 LLM 原文 → 写进 shots.json → 标记状态。与 shots.finalize 同构。

    这是**老工程**专用的LLM 路径：它们的 shots.json 没有导演字段，只能把 LLM
    单独跑一趟的结果并进来（`apply_director=True`，连 beat/motion/sfx/转场一起覆盖）。
    新工程由 S3 的导演字段直接算，见 `from_shots`。
    """
    board = json.loads(project.shots.read_text(encoding="utf-8"))
    ids = [s["id"] for s in (board.get("shots") or [])]
    if not ids:
        raise ValueError("shots.json 里没有分镜，无法标注")
    total = len(ids)
    n_climax = max(1, int(round(total * CLIMAX_RATIO)))
    n_heavy = max(1, int(round(total * HEAVY_RATIO)))

    items, warnings = parse(raw, ids)
    if not items:
        # 一份都解析不出来就硬失败——这时候落盘一个全 setup 的标注只会误导下游
        raise ValueError("；".join(warnings) or "标注内容无法解析")
    items, w2 = enforce_quota(items, n_climax, n_heavy)
    warnings += w2

    cfg = load_raw()
    model = source_tag or str(
        ((cfg.get("llm") or {}).get("annotate") or {}).get("model") or "agent")
    path = write_into_shots(project, items, source=model, warnings=warnings,
                            target_climax=n_climax, target_heavy=n_heavy,
                            apply_director=True)
    project.mark("annotate", count=len(items), source=model,
                 climax_ids=[x["shot_id"] for x in items if x.get("emphasis") == 2],
                 force=force)

    # `note` 与 `warning` 必须分开：中标 5 个（配额 5）是**正常结果**，不是问题。
    # 早先把两者塞进同一个 warning 字段，调用方见非空就告警，
    # 于是「刚好用满配额」这种最理想的情况反而看着像报错。
    got2 = [x["shot_id"] for x in items if x.get("emphasis") == 2]
    note = f"emphasis=2 中标 {len(got2)} 个（配额 {n_climax}）：{got2}"
    return {"count": len(items), "path": str(path), "climax_ids": got2,
            "target_climax": n_climax, "note": note,
            "warning": "\n".join(warnings)}


def from_shots(project: Project, *, force: bool = False) -> dict:
    """v1.2：用 shots.json 的六个导演字段就地算出标注，**写回同一个 shots.json**。

    两条硬边界（对应施工单 §9 C3）：
      · 已有标注（那版 shots 带 `emphasis_final`）→ **不覆盖**，保护手改过的数字；
        `force=True` 例外——这是「按导演字段重建」明确要求、并在日志里
        确认过的动作，语义就是「扔掉手改、照导演字段重来」。
      · `shots.json` 缺导演字段（老工程 / S3 预演空壳）→ 跳过，走原三态协议。

    配额仍由 `enforce_quota` 按全片算一遍：LLM 可能超配，本地削到 10% / 35%。
    老 `annotations.json` 若还在：里面的 emphasis 与本地算的不一致时**优先信老文件**
    （那是人手改过的），迁移进 shots.json 后把老文件删掉。
    """
    if not project.shots.is_file():
        return {"status": "skipped", "reason": "缺 shots.json"}
    board = _read_board(project)
    shots = board.get("shots") or []
    if not shots:
        return {"status": "skipped", "reason": "shots.json 里没有分镜"}
    if not all("beat" in s for s in shots):
        return {"status": "skipped",
                "reason": "shots.json 没有导演字段（老工程或 S3 预演），沿用原三态协议"}
    if has_annotation(project) and not force:
        return {"status": "skipped", "source": "existing",
                "reason": "已有标注，未覆盖（保护手改）"}

    items: list[dict] = []
    for s in shots:
        items.append({
            "shot_id": int(s["id"]),
            "beat": str(s.get("beat") or "setup"),
            "emphasis": int(s.get("emphasis") or 0),
            "why": "总导演一次判定（来自 shots.json 导演字段）",
            "transition_next": str(s.get("transition_next") or ""),
            "scene_audio": "",              # 已停用，恒空串
            "motion": str(s.get("motion") or ""),
            "sfx": str(s.get("sfx") or ""),
        })
    total = len(items)
    n_climax = max(1, int(round(total * CLIMAX_RATIO)))
    n_heavy = max(1, int(round(total * HEAVY_RATIO)))
    items, warnings = enforce_quota(items, n_climax, n_heavy)

    # 老文件迁移：手改过的那几条以老文件为准（重算会把手改冲掉）
    legacy, _ = _load_legacy(project)
    kept: list[int] = []
    if legacy and not force:
        for it in items:
            old = legacy.get(it["shot_id"]) or {}
            try:
                old_e = int(old.get("emphasis"))
            except (TypeError, ValueError):
                continue
            if old_e != it["emphasis"] and not old.get("missing"):
                it["emphasis"] = old_e
                it["hand_edited"] = True
                kept.append(it["shot_id"])
        if kept:
            warnings.append(f"迁移保留 {len(kept)} 条手改强度：{sorted(kept)}")
    path = write_into_shots(project, items, source="director", warnings=warnings,
                            target_climax=n_climax, target_heavy=n_heavy)
    got2 = [x["shot_id"] for x in items if x.get("emphasis") == 2]
    project.mark("annotate", count=len(items), source="director",
                 climax_ids=got2, force=force)
    return {"stage": "annotate", "mode": "agent", "status": "done",
            "source": "director", "count": len(items), "path": str(path),
            "climax_ids": got2, "target_climax": n_climax,
            "note": "已把导演字段算成标注写回 shots.json，不用再单独跑 S5",
            "warning": "\n".join(warnings)}


def run(project: Project, *, dry_run: bool = False, force: bool = False) -> dict:
    """走三态落盘协议（与 polish / shots 完全一致）。

    v1.1：若 shots.json 已带导演字段且还没有标注，先走 from_shots 自动生成；
    其余情况（老工程、已手改、dry-run、--force）行为完全不变。
    """
    from . import llmstage

    if not project.shots.is_file():
        return {"stage": "annotate", "mode": "agent", "status": "skipped",
                "reason": f"缺 {project.shots}：先完成 S3 分镜落盘"}
    if not ((load_raw().get("llm") or {}).get("annotate") or {}).get("enabled", True):
        return {"stage": "annotate", "mode": "agent", "status": "skipped",
                "reason": "config.llm.annotate.enabled = false，edit.py 用等距算法挑高潮镜"}

    # v1.2：导演字段已随 shots.json 落盘 → 标注也算进同一个文件，不再要第二次 LLM。
    # from_shots 内部「已有标注不覆盖」，所以每次安全地试一次即可；dry-run 不写文件。
    if not dry_run and not force and not has_annotation(project):
        auto = from_shots(project)
        if auto.get("status") == "done":
            auto["hint"] = ("已把导演字段算成标注写回 shots.json；要重标用 --force，"
                            f"改数字直接编辑 shots.json 里的 {FIELD_EMPH_FINAL}")
            return auto

    # 已标注且不是 --force：**直接跳过，连 raw 都不读**。
    # 因为 raw 里的旧原文一旦被重新 finalize，会把手改过的强度冲掉。
    # 这是本模块和 shots 阶段的关键差异：shots 的定稿完全由 raw 决定，
    # 而标注是「人可能直接在成果文件上改数字」的产物。
    if not dry_run and not force and has_annotation(project):
        items, src = load(project)
        if items:
            return {"stage": "annotate", "mode": "agent", "status": "done",
                    "skipped": True, "count": len(items),
                    "path": str(project.shots),
                    "climax_hint": summarize(project),
                    "hint": "已有标注，未覆盖。要重标用 --force；要改个数字直接编辑 "
                            f"shots.json 的 {FIELD_EMPH_FINAL} 后重跑 S6。"}

    res = llmstage.drive(
        project, "annotate",
        build_prompt=lambda: build_prompt(project),
        has_final=has_annotation(project),
        dry_run=dry_run, force=force,
    )
    if not dry_run and res.get("status") == "done":
        res["climax_hint"] = summarize(project)
    return res


def summarize(project: Project) -> str:
    items, src = load(project)
    if not items:
        return "未标注（edit.py 用等距算法挑高潮镜）"
    from collections import Counter
    beats = Counter(x.get("beat") for x in items.values())
    emps = Counter(x.get("emphasis") for x in items.values())
    twos = sorted(k for k, v in items.items() if v.get("emphasis") == 2)
    trs = Counter(x.get("transition_next") for x in items.values()
                  if x.get("transition_next"))
    mos = Counter(x.get("motion") for x in items.values() if x.get("motion"))
    sfxs = Counter(x.get("sfx") for x in items.values() if x.get("sfx"))
    hard = sum(1 for x in items.values() if x.get("transition_next") == "硬切")
    return (f"已标注 {len(items)} 镜（source={src or '?'}）："
            f"beat {dict(beats)}；emphasis 2 有 {emps.get(2, 0)} 个 / "
            f"1 有 {emps.get(1, 0)} 个 / 0 有 {emps.get(0, 0)} 个；高潮镜 {twos}；"
            f"转场点名 {sum(trs.values())} 处（{len(trs)} 种）＋硬切 {hard} 处；"
            f"运镜 {sum(mos.values())} 镜（{len(mos)} 种）／音效 {sum(sfxs.values())} 条")
