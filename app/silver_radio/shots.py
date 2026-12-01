"""S3 分镜：文稿 → 按配音时长算出的 N 组英文分镜 JSON。

**默认「三态落盘」**：本模块只负责 ① 取段并拼完整 Prompt 落
`prompts/02_shots.md`（由 base 契约层 + 题材 profile 合成） ② 校验 LLM 返回的
JSON 原文并定稿成 `shots.json`。

【2026-11-12 口径变更】
- 镜数不再固定 80：`shot_count_for()` = round(配音实测秒 / 60 * shots_per_minute)，
  以 state.json 的 voice.duration_s 为准；没跑 S2 才用配置里的 shot_count 兜底。
- 原规划「每镜 8~12 秒」作废（与「Σ镜时长 == 配音时长」数学冲突），
  每镜时长改由 SRT 真实时间轴给定。
- 分镜 Prompt 换回用户规划原版：3-5-2 分层 / 禁正脸 / 末尾一字不差的强制后缀 /
  指定 JSON Schema。本地**不再**拼 style_prefix/style_suffix，final_prompt == dalle_prompt。
- 字幕与每镜时长仍由本地 segments / plan 强制回填；LLM 的 script_context 只是摘要参考。

取段两条路（`_plan()` 统一决定，build_prompt / finalize / dry-run 三处都调它，
保证「发给 LLM 的段」和「最终落盘的段」严格一致）：

  srt   —— 工程里有 workspace/<名>/voice.srt 时启用，以 cue 为原子按时间聚成 N 组，
           边界严格落在语义断点上；每镜时长与字幕行时间用真实时间轴（方案 B）。
  chars —— 没有 srt 时退回按累计字符数均匀切 N 段。

两种都带断言 `"".join(段) == 文稿`，一字不重不漏（抄
实测踩出来的硬约束）。输出 shots.json 是
images / draft 两个阶段的唯一输入。
"""
from __future__ import annotations

import json
import re

from . import casting, dedup, llmstage, shot_profile, srt as srt_mod, zhconv
from .config import PROMPTS_DIR, load_raw
from .net import chat_completion
from .project import Project, write_if_changed

#: 由程序追加的防乱码收尾句（写在这里 = 只有一个来源，profile 与 base 模板都不自带）。
NO_TEXT_TAIL = (" CRITICAL: Absolutely NO text, NO letters, NO words, "
                "NO Chinese characters, NO signage, NO numbers anywhere in the image.")

#: `situation` 模式下允许的镜时长下限（秒）。低于它只 warn：说明切过头了。
MIN_SHOT_S = 15.0

#: 单镜时长上限（秒）。超过它在 finalize / verify_board 直接报错（Phase A，2026-11-30）：
#: 一张图挂太久，观众会读成「播放 PPT」，直接杀留存。边界仍由字幕 cue 决定，
#: 程序不改边界，只拦超长镜落盘——想放长镜就先改题材 profile 的 max_shot_s。
#: profile 可以用 `max_shot_s` / `min_shot_s` 覆盖（见 `shot_profile.ShotProfile`）。
#: 银发主线 realist-elder-family 的上限是 45 秒（见该 profile 文件）。
MAX_SHOT_S = 90.0

SENT_END = re.compile(r"(?<=[。！？；])")
SPLIT_LINE = re.compile(r"(?<=[，。！？；、,.!?;])|(?<=：)")
MAX_LINE_CHARS = 16

#: 句读处 TTS 真的会停，按字数平分会把这几百毫秒摊到每个字上。
#: 一条 19 秒的 cue 里如果带 8 个逗号，纯字数比例会让后面几句提前 1 秒以上，
#: 看上去就是「字幕比声音快半拍」。这里按标点给停顿时长，剩余时间才按字数分。
PAUSE_S = {"，": 0.10, "、": 0.06, "；": 0.16, "：": 0.10, ",": 0.10,
           "。": 0.22, "！": 0.22, "？": 0.22, ".": 0.22, "!": 0.22, "?": 0.22,
           "…": 0.30}
#: 停顿总和最多占一条 cue 的这个比例。标点密集的句子（「他、她、它、……」）
#: 不夹一下会把说话时间吃光，字幕就会一条比一条短、最后挤成一团。
PAUSE_MAX_RATIO = 0.35

#: 字幕**显示**时去掉的标点。切分仍靠标点（断句位置由它决定），只是上屏不留：
#: 一行 16 字里塞两个逗号一个句号，真正能看的字只剩 13 个，读起来还卡。
#: 中英文标点都收，另外把空白（含换行）一并去掉。
PUNCT_STRIP = re.compile(r"[，。！？；：、,.!?;:…—～~·\"'“”‘’（）()《》〈〉「」『』【】\[\]{}]")

# 用户规划里的 3-5-2 语义分层（30% 道具 / 50% 环境 / 20% 人物背影）
CATEGORIES = ("prop", "environment", "character_back")
CATEGORY_RATIO = {"prop": 0.30, "environment": 0.50, "character_back": 0.20}

# ---- shots.json v1.1 导演字段（2026-11-14 合并 02/03）--------------------
# 全部可选：老工程 / S3 预演没有这些键时，parse 会补默认值，下游行为不变。
DIRECTOR_FIELDS = ("beat", "emphasis", "motion", "sfx", "transition_next",
                   "crop", "sweep", "shot_size", "time_of_day", "light_key")
BEATS = ("setup", "tension", "reveal", "release")          # 与 annotate.py:93 一致
CROPS = ("none", "macro_bl", "macro_br", "macro_center")

# ---- 画面尺度与光（2026-11-27 新增，v1.2）--------------------------------
# 为什么加这三个字段：《十八号的短信》《老伴走后》48 镜实测，「风格尾巴」48/48 逐字
# 相同，光线词 warm 93 / cool 7——全片只有一种暖黄柔光，观众看到第 20 分钟就觉得呆板。
# 问题不在画风，是**光没有跟着剧情的时间走**、**景别没有轮转**。把这三样做成字段，
# 才能像 category 一样被数出来、被校验，而不是靠写的人自觉。
#
# 与 category 的分工：category 说「拍什么」（物证 / 环境 / 人物背影），
# shot_size 说「拍多大」（全景 / 中景 / 近景 / 微距）。两者**解耦**——
# environment 也可以是微距（一块霉斑），prop 也可以是全景（整张饭桌）。
SHOT_SIZES = ("wide", "medium", "close", "macro")

#: 时段。`timeless` = 室内无窗 / 闪回 / 说不清昼夜，只在不写会撒谎时才用。
TIMES_OF_DAY = ("dawn", "morning", "noon", "afternoon", "dusk", "night", "timeless")

#: 光调 → 色温。值本身带色温，校验才有依据（不用去猜提示词里恰好写了哪个词）。
#: night_blue 是「冷蓝底 + 单点暖灯」，夜里只有一盏灯的那种；写它才算夜景成立。
LIGHT_KEYS = {
    "cool_daylight": "cool",        # 清晨 / 阴天 / 冬日冷白日光
    "neutral_daylight": "neutral",  # 正午 / 没有明显方向感的日常自然光
    "warm_afternoon": "warm",       # 下午斜射进来的暖光
    "dusk_amber": "warm",           # 黄昏 / 日落前的橙红
    "warm_lamp": "warm",            # 室内顶灯 / 台灯 / 灶火 / 电视光
    "night_blue": "cool",           # 夜与凌晨：冷蓝底 + 一盏暖灯
    "flat_grey": "neutral",         # 无方向灰光：雨天 / 楼道 / 地下室
}

#: 全片暖调占比上限。超过它 = 又是「满屏暖黄」，2026-11-27 的呆板就是这么来的。
#: Phase A（2026-11-30）从 0.60 收紧到 0.40，与 style.WARM_SHARE_MAX 保持一致。
WARM_SHARE_MAX = 0.40

#: 全片至少要有几种光调。少于它说明光没跟着剧情走（一个场景一种光，全片一种也常见）。
MIN_LIGHT_KINDS = 3

#: 同一景别连排几镜算「卡住」。与 category 那条（4 镜）对齐。
MAX_SAME_SIZE_RUN = 4

#: `sweep=true` 时画面提示词里该有的「光能进来 / 视野开阔」迹象。
#: 只用来提醒复核，不硬失败——判定权在 LLM（Prompt §4.5 的三类），
#: 本地不该因为一个词不匹配就把一整批分镜打回。
SWEEP_HINT = re.compile(
    r"\b(window|windowsill|skylight|doorway|door crack|gap in|"
    r"shaft of light|sunbeam|sunlight|light beam|dawn light|dusk light|"
    r"wide shot|establishing shot|panorama|valley|ridges?|"
    r"distant (village|mountains?|hills?)|rooftops|open field|"
    r"fields?|woods|forest path|river|snowfield|sky)\b", re.I)

_SWEEP_TRUE = {"true", "1", "yes", "y", "是", "要", "加", "on"}


def _as_bool(v) -> bool:
    """宽松解析 LLM 给的布尔值：true / "true" / 1 / "是" 都算真。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v or "").strip().lower() in _SWEEP_TRUE

#: crop 与 dalle_prompt 方位词的交叉校验。每项是一组「必须同时出现」的词，
#: 组内全命中即通过（大小写不敏感）。只记 warning、不硬失败：agent 模式下
#: 一批 109 镜白跑的代价太大，留给人复核比整批打回更划算。
CROP_ANCHOR = {
    "macro_bl": (("lower-left foreground",), ("bottom-left", "foreground")),
    "macro_br": (("lower-right foreground",), ("bottom-right", "foreground")),
    "macro_center": (("center foreground",),),
}
CROP_POOL_TEXT = "\n".join([
    "- `none`：不做景别跃迁，下游按 5 秒均分走普通运镜链",
    "- `macro_bl`：锚点在画面左下前景（`lower-left foreground`）",
    "- `macro_br`：锚点在画面右下前景（`lower-right foreground`）",
    "- `macro_center`：锚点在画面正中前景（`center foreground`）",
])


def _crop_anchor_ok(crop: str, prompt: str) -> bool:
    low = prompt.lower()
    return any(all(word in low for word in alt)
               for alt in CROP_ANCHOR.get(crop, ()))


#: 分句长度下限：短于它的重复（"warm light" / "the room"）可能是真的需要，
#: 也可能是修饰两个不同主体，删错了会改变画面，所以只在够长时才动它。
_DEDUP_MIN_CHARS = 12


def _prompt_segments(prompt: str) -> list[str]:
    """把一条提示词按逗号切成**独立分句**（保留原样文本，不做改写）。

    为什么按逗号：生图提示词是「逗号分隔的属性串」，重复几乎都发生在分句这一层
    （`warm yellow ceiling light` 写了两遍、一整段场景描写嵌进另一段里）。
    按词切会把 `the back of her head` 这种必要重复也切碎。
    """
    return [seg.strip() for seg in re.split(r",\s*", prompt) if seg.strip()]


def _seg_key(seg: str) -> str:
    return " ".join(seg.split()).strip(" .").lower()


def _dedup_prompt(prompt: str) -> tuple[str, list[str]]:
    """删掉**逐字重复**的分句，返回 (新提示词, 被删的分句)。

    2026-11-27 实测：《老伴走后》48 镜里 17 镜有重复短语——`warm yellow ceiling light`
    在同一句写了两遍，`a south-facing window with yellowed afternoon light` 整段嵌套。
    后果不是报错，是模型把注意力摊平：画面里每样东西都被描述一次，谁也不突出，
    看上去就是「要素罗列」。这种重复没有任何正面作用，删掉只赚不赔。

    保守到极致：只删**key 完全相同**（空格/句点/大小写归一后一致）且 ≥12 字符的分句，
    保留第一次出现的那一处。近似重复（一处是另一处的子串）不删——那可能是前后景关系，
    交给 `style_audit` 报出来让人判断，程序不做主张。
    """
    segs = _prompt_segments(prompt)
    seen: set[str] = set()
    kept: list[str] = []
    dropped: list[str] = []
    for seg in segs:
        key = _seg_key(seg)
        if len(key) >= _DEDUP_MIN_CHARS:
            if key in seen:
                dropped.append(seg)
                continue
            seen.add(key)
        kept.append(seg)
    if not dropped:
        return prompt, []
    return ", ".join(kept), dropped


def _repeat_phrases(prompt: str) -> list[str]:
    """查**近似**重复：一个 ≥18 字符的分句整段出现在另一个分句里。

    逐字重复已在 `_dedup_prompt` 里删掉了，这里剩下的都是「意思重了一遍、措辞略不同」
    （`a south-facing window with yellowed afternoon light` 与
    `yellowed afternoon light falling through a south-facing window`）。
    这种删不得（删哪个都会丢信息），只能报出来让人重写那一镜。
    """
    segs = _prompt_segments(prompt)
    hits: list[str] = []
    for i, a in enumerate(segs):
        ka = _seg_key(a)
        if len(ka) < 18:
            continue
        for b in segs[i + 1:]:
            kb = _seg_key(b)
            if ka in kb or (len(kb) >= 18 and kb in ka):
                hits.append(a)
                break
    return hits


def _director_pools(cfg: dict) -> dict:
    """三张白名单，口径与 annotate.py:256-263 完全一致（值不对会被下游作废）。

    sfx 一项 2026-11-23 修：原来这里放的是**整池 21 个文件名**，而 Prompt 只让模型
    填 5 个标签、下游 `edit._sfx_from_notes` 也只认 5 条 `pick_rules`。两层不一致的
    后果是模型填池内别的文件名（情绪-疑问/敲鼓…）在 S3 全部放行、到 S6 才被静默挡掉
    （《十年账》16 条标注只响了 6 条，且 warning 里一句提示都没有）。
    现在配了 pick_rules 就只认「5 个标签 + 对应 5 个文件名」两种写法，其余算非法。
    """
    edit = cfg.get("edit") or {}
    motion = {str(k) for k in ((edit.get("motion") or {}).get("intent") or {})
              if not str(k).startswith("_")}
    sfx_cfg = edit.get("sfx") or {}
    rules = (sfx_cfg.get("pick_rules") or {}).get("rules") or []
    if rules:
        sfx = {str(r["tag"]) for r in rules if isinstance(r, dict) and r.get("tag")}
        sfx |= {str(r["file"]) for r in rules if isinstance(r, dict) and r.get("file")}
    else:
        sfx = {str(x.get("file")) for x in (sfx_cfg.get("pool") or [])
               if isinstance(x, dict) and x.get("file")}
    tr = (edit.get("transition") or {}).get("pool") or []
    transition = {str(x) for x in tr} if isinstance(tr, list) else set()
    return {"motion": motion, "sfx": sfx, "transition": transition}


MJ_PARAM = re.compile(r"--[A-Za-z]")
HAS_ZH = re.compile(r"[\u4e00-\u9fff]")
FRONT_FACE = re.compile(
    r"\b(face|facial|portrait|front view|headshot|looking at (the )?camera)\b", re.I)

#: 出图接口内容审核的实测触发点（2026-11-18《山村诡事》8 镜失败复盘）。
#: 被拒的提示词里没有「血腥」这种字眼，全是**组合**：未成年人在恐惧/受暴场景、
#: 尸体与坟墓的实体、身体被掐被拖、恐怖情绪的高强度词。命中不拦、只记 warning——
#: 改不改是人的判断（S4 详情页能直接改词重出），但必须先告诉他是哪几镜、因为什么。
POLICY_RISK = (
    ("未成年人",
     r"\b(child|children|kid|kids|girl|girls|boy|boys|baby|babies|infant|newborn"
     r"|toddler|teen|teens|teenager|schoolgirl|schoolboy)\b"),
    ("尸体/坟墓",
     r"\b(corpse|corpses|cadaver|dead\s+bod(?:y|ies)|coffin|caskets?|grave|graves"
     r"|graveyard|burial|buried|tomb|tombs|cemetery|morgue)\b"),
    ("血/伤/残迹",
     r"\b(blood|bloody|bloodstain|gore|gory|wound|wounds|wounded|gash|stabbed"
     r"|dismember\w*|intestines|organs|skull|maggots?|decaying|rotting|putrid)\b"),
    ("受暴动作",
     r"\b(choking|choked|strangling|strangled|throat|kicks?|kicked|kicking"
     r"|drags?|dragged|dragging|grabs?|grabbed|grabbing|beaten|beating"
     r"|tortured?|torturing|abused|abusing|by\s+the\s+(?:sleeve|arm|wrist|hair|collar))\b"
     r"|\b(?:pulls?|yanks?|drags?|grabs?|leads?)\b[^.]{0,24}\b(?:her|him|girl|woman|child|boy)\b"),
    ("恐怖高强度",
     r"\b(terrified|terror|horror|horrifying|horrific|screaming|screams?|panicked"
     r"|panicking|nightmare|demons?|ghosts?|zombie|possessed|haunted)\b"),
    ("裸露",
     r"\b(nude|naked|topless|undressed|bare\s+chest|bare\s+skin|lingerie)\b"),
    ("武器持握",
     r"\b(guns?|rifles?|pistols?|revolver|axes?|hatchet|cleaver"
     r"|holding\s+a\s+knife|knife\s+at|blade\s+at|raised\s+knife)\b"),
)
POLICY_RISK_RE = tuple((label, re.compile(pat, re.I)) for label, pat in POLICY_RISK)

#: 分级：单独命中这些类别就已经是被拒的常见原因
_RISK_HIGH = {"受暴动作", "血/伤/残迹", "裸露", "武器持握"}
#: 单独出现多数能过（山村 151/159 张里满篇 young girl 也过了），但和死亡/恐惧叠加就炸
_RISK_DEATH = {"尸体/坟墓"}
_RISK_TERROR = {"恐怖高强度"}


def policy_level(kinds: list[str]) -> str:
    """把命中类别折成 ``high`` / ``mid``。

    依据 2026-11-18 的实测：真正被拒的 5 镜全是「未成年人 × 恐惧/死亡/受暴」叠加或
    直接的施暴动作；单独一个 `young girl` 大量存在于成功出图的镜里。所以分两级报，
    免得 77/159 全刷成红字、反而没人看。
    """
    s = set(kinds)
    if s & _RISK_HIGH:
        return "high"
    if "未成年人" in s and (s & (_RISK_DEATH | _RISK_TERROR)):
        return "high"
    if (s & _RISK_DEATH) and (s & _RISK_TERROR):
        return "high"
    return "mid"


#: ---- 扫光回填用的启发式（只给 `py -m silver_radio sweep` 用）----
#: 运行时不隐式猜：新工程的 sweep 由 LLM 在 S3 逐镜给；老工程用这个命令一次性补齐，
#: 先打印清单让人过一眼，加 --write 才落盘。
#: 这三组词是照 2.山村诡事 的 159 条真实提示词定的（2026-11-18）：一开始写宽了，
#: `fields?` 会命中强制后缀里的 "depth of field"、`window` 单独出现也不代表画面里真有光，
#: 结果 41% 的镜都被判要扫光。收紧成「窗口 + 光」「空镜 + 无人物」之后落到一成多。
SWEEP_WINDOW = re.compile(
    r"\b(window|windowsill|lattice window|skylight|doorway|door crack|"
    r"gap in the (wall|roof)|open shutter)\b", re.I)
SWEEP_INDOOR = re.compile(
    r"\b(interior|hall|temple|shrine|corridor|attic|barn|main room|"
    r"large room|great room|long room)\b", re.I)
SWEEP_LIGHT = re.compile(
    r"\b(sunlight|sunbeam|shaft of light|light beam|dawn|dusk|morning light|"
    r"golden light|pale light|light filtering|light rays?|first light|"
    r"daybreak|rim light|glow through)\b", re.I)
SWEEP_OPEN = re.compile(
    r"\b(wide empty|wide establishing|establishing (shot|view)|wide landscape|"
    r"panoramic|panorama|distant (village|mountains?|hills?|rooftops)|"
    r"rooftops|terraced fields|open fields?|valley|ridges?|horizon|"
    r"forest path|snowfield|river bend)\b", re.I)
SWEEP_PERSON = re.compile(
    r"\b(figure|woman|man|girl|boy|person|child|hands?|face|shoulders?|"
    r"back to the camera)\b", re.I)
#: 中文里的时间/天气转折（只看字幕，不猜画外信息）
SWEEP_TURN_ZH = re.compile(
    r"隔天|次日|第二天|翌日|天亮|清早|清晨|破晓|黎明|黄昏|傍晚|入夜|"
    r"雨停|雪停|天光|日头|天色|转晴|放晴")


def guess_sweep(shot: dict) -> tuple[bool, str]:
    """按 Prompt §4.5 的三类给一镜「该不该扫光」的本地判断 → ``(要不要, 理由)``。

    只用于老工程回填（它们的 shots.json 里没有 LLM 给的 sweep 字段）。判据保守：
    宁可漏一两镜，也不要在人物近景上扫一条光带。
    """
    p = str(shot.get("dalle_prompt") or shot.get("final_prompt") or "")
    sub = str(shot.get("subtitle") or "")
    cat = str(shot.get("category") or "")
    why: list[str] = []
    # ① 有窗/缝隙的室内大场景：窗口 + 厅堂级空间。**不要求提示词里写了光**——
    #    扫光本身就是「补窗外那道光」，所以有窗有空间就够了（灵堂/破庙/大殿）。
    if SWEEP_WINDOW.search(p) and SWEEP_INDOOR.search(p):
        why.append("窗/缝隙进光")
    # ③ 户外开阔空镜：环境类 + 大视野词 + 画面里没有人
    if cat == "environment" and SWEEP_OPEN.search(p) and not SWEEP_PERSON.search(p):
        why.append("户外空镜")
    # ② 时间/天气转折：字幕说了「隔天清早 / 雨停」，且画面本身带光/窗/空镜
    if SWEEP_TURN_ZH.search(sub) and (SWEEP_LIGHT.search(p) or SWEEP_WINDOW.search(p)
                                      or (cat == "environment" and SWEEP_OPEN.search(p))):
        why.append("时间天气转折")
    return bool(why), "、".join(why)


def policy_scan(shots: list[dict]) -> list[tuple[int, list[str], str]]:
    """扫描每条 `dalle_prompt` 命中的内容审核风险类别 → ``[(镜号, [类别…], high/mid), …]``。

    只说「这类词历史上真被拒过」，不判断「一定过不了」——审核是黑盒。落盘时进
    warnings，`py -m silver_radio risk <剧>` 可单独扫已定稿的工程。
    """
    out: list[tuple[int, list[str], str]] = []
    for s in shots:
        text = str(s.get("dalle_prompt") or s.get("final_prompt") or "")
        if not text:
            continue
        hits = [label for label, rx in POLICY_RISK_RE if rx.search(text)]
        if hits:
            try:
                idx = int(s.get("id") or s.get("shot_id") or 0)
            except (TypeError, ValueError):
                idx = 0
            out.append((idx, hits, policy_level(hits)))
    return out


def _fmt_risk(risk: list[tuple[int, list[str], str]], limit: int = 12) -> str:
    """把 policy_scan 的结果压成一行：镜号列表 + 命中类别。"""
    ids = [i for i, _, _ in risk]
    shown = "、".join(f"{i:03d}" for i in ids[:limit])
    tail = "…" if len(ids) > limit else ""
    kinds = sorted({k for _, ks, _ in risk for k in ks})
    return f"镜号 {shown}{tail}（{'、'.join(kinds)}）"


def _shot_count(project: Project | None) -> tuple[int, str]:
    """**唯一镜数入口**：round(配音实测秒 / 60 * 每分钟镜数)。

    返回 (镜数, 来源)：voice = 有实测配音；fallback = 没跑 S2，用配置兜底。
    倍率由 project.shots_per_minute 给定（2026-11-16 起出厂 4.0，即 1 图约 15 秒，
    与 edit.motion.max_seg_s = 5.0 配套；旧出厂值 2 已作废）。
    固定 80 只作为没跑 S2 时的兜底值保留。
    """
    cfg = load_raw()
    proj = cfg["project"]
    try:
        state = project.state() if project is not None else {}
    except Exception:
        state = {}
    voice = state.get("voice", {}) or {}
    dur = float(voice.get("duration_s") or 0) if voice.get("has_audio") else 0.0
    if dur > 0:
        rate = float(proj.get("shots_per_minute", 4.0))
        return max(1, int(round(dur / 60.0 * rate))), "voice"
    return max(1, int(proj.get("shot_count", 80))), "fallback"


def shot_count_for(project: Project | None) -> int:
    """其他模块只要镜数时用这个（统计、进度）。"""
    return _shot_count(project)[0]


def _category_targets(n: int, mix: dict | None = None) -> dict[str, int]:
    """分层配额折算到 N 镜；尾差补给 character_back，保证三者相加 == n。

    `mix` 来自 profile 的 `category_mix`（如当代现实题材 20/40/40）；
    不传 = 老口径 30/50/20（`CATEGORY_RATIO`），老工程行为一字不变。
    """
    m = mix or CATEGORY_RATIO
    p = round(n * float(m.get("prop", CATEGORY_RATIO["prop"])))
    e = round(n * float(m.get("environment", CATEGORY_RATIO["environment"])))
    return {"prop": p, "environment": e, "character_back": n - p - e}


def active_profile(project=None):
    """某部剧（不传 = 当前剧）的题材 profile；没配返回 None。**只查询，不报错**。

    需要真跑 S3 的地方用 `require_profile()`——那里没配就该停下，不该悄悄按
    默认口径出图。`verify_board` 这类只读复核允许拿 None。
    """
    return shot_profile.from_config(getattr(project, "name", project))


def require_profile(project=None):
    """要跑 S3 的地方用这个：没配题材 profile 直接抛错。

    为什么必须配：题材 profile 决定镜数区间、分层配额、取段方式（cue / situation）
    与人物词表。不配就没有可依据的契约，出图只能靠模型自由发挥。
    """
    prof = active_profile(project)
    if prof is None:
        name = getattr(project, "name", "") or ""
        raise ValueError(
            f"《{name}》没有配 shots.profile —— 题材 profile 是 S3 的硬前提，"
            "没有它就没有镜数区间与分层配额。\n"
            "  做法：在 user_config.json 里写 "
            '{"shots": {"profile": "<题材档名>"}}，可选清单见 '
            f"{PROMPTS_DIR / 'profiles'}。")
    return prof


def _shot_suffix(project) -> str:
    """出图提示词末尾要补的串（v2.1：唯一来源就是剧级 style.json）。

    2026-11-30 定案（用户原话「我要求就是按照文稿的背景给风格，就是每个剧都有
    不同的风格」）。此前 v1 只有 profile 一级，一份 profile 被多部剧共用 → 三部剧的
    提示词末尾逐字相同，图看起来自然一样。

    现在没有第二级：`style.require()` 取不到风格档就直接抛错。要改风格就改
    `workspace/<剧>/style.json`，没有别的开关能让它变。
    """
    from . import style as style_mod
    return style_mod.suffix_of(style_mod.require(project)) + NO_TEXT_TAIL


def split_into_segments(text: str, n: int) -> list[str]:
    """把全文按句末标点切成恰好 n 段连续原文。

    切点只能落在句子边界，按累计字符数均匀取，保证严格递增且不留空段。
    """
    sentences = [s for s in SENT_END.split(text) if s]
    if len(sentences) < n:
        # 句子不够就按字符硬切兜底（极少见：长文稿通常有 300+ 句）
        step = len(text) / n
        return [text[int(i * step):int((i + 1) * step)] for i in range(n)]

    cumulative: list[int] = []
    total = 0
    for s in sentences:
        total += len(s)
        cumulative.append(total)

    cuts: list[int] = []
    for k in range(1, n):
        target = total * k / n
        # 找离目标最近的、且严格大于上一个切点的句子边界
        best = None
        for i, c in enumerate(cumulative):
            if cuts and i <= cuts[-1]:
                continue
            if i >= len(sentences) - (n - k):  # 给后面的段留够句子
                break
            d = abs(c - target)
            if best is None or d < best[0]:
                best = (d, i)
        if best is None:
            best = (0, min(cuts[-1] + 1 if cuts else 0, len(sentences) - 2))
        cuts.append(best[1])

    bounds = [0] + [c + 1 for c in cuts] + [len(sentences)]
    segments = ["".join(sentences[bounds[i]:bounds[i + 1]]) for i in range(n)]
    assert len(segments) == n, f"切段数不对：{len(segments)} != {n}"
    assert "".join(segments) == text, "切段后拼不回原文，这是 bug"
    return segments


def _pause_of(chunk: str) -> float:
    """这条字幕以什么标点收尾 → 说完之后停多久。没有标点就是 0。"""
    tail = chunk.rstrip()
    return PAUSE_S.get(tail[-1], 0.0) if tail else 0.0


def _display_of(chunk: str, strip_punct: bool) -> str:
    """一块原文本 → 上屏文本。`strip_punct` 时去掉全部标点。

    空白不删干净不行：按逗号切开后英文会留个前导空格（`" world."` → `" world"`），
    但也不能全删（英文单词会粘成一坨）。折中是「去标点 → 连续空白压成一个 → 掐头尾」。
    """
    if not strip_punct:
        return chunk
    return re.sub(r"\s+", " ", PUNCT_STRIP.sub("", chunk)).strip()


def split_subtitle(text: str, duration_s: float, max_chars: int = MAX_LINE_CHARS,
                   strip_punct: bool = True) -> list[list]:
    """把一段字幕按标点切成多行，时间 = 字数 + 句读停顿。

    切分永远靠标点（断点落在换气处），`strip_punct` 只决定**上屏文本**留不留标点：

    · 去标点（默认）：先按标点切，再把标点从文本里摘掉，标点只用来算停顿。
      纯标点的块直接并进前一块的停顿，不会出现「屏幕上只有一个逗号」那一帧。
    · 留标点：旧行为，纯标点块并回前一块的文本。

    停顿仍然是按标点算、不摊到字上：TTS 在句号处会真停 200ms 上下，按字数平分
    等于假装它没停，长 cue 里累积偏差能到一秒。

    Returns: [[start_s, end_s, line], ...]，时长之和 == duration_s
    """
    parts = [p for p in SPLIT_LINE.split(text) if p]

    # chunks: [[上屏文本, 停顿], ...]
    chunks: list[list] = []
    for p in parts:
        disp = _display_of(p, strip_punct)
        pause = _pause_of(p)
        if not disp:
            # 纯标点块：去标点时只剩一个停顿，加到前一块尾巴上；
            # 留标点时按旧行为拼回前一块文本（停顿已在上一块算过，不重复加）
            if chunks:
                if strip_punct:
                    chunks[-1][1] += pause
                else:
                    chunks[-1][0] += p
            continue
        # 过长的块按字数**均分**切，不是「前面塞满 16、尾巴剩几个字」。
        # 实测 18 字的句子硬切会剩「因果」「啼哭」这种 2 字尾，屏幕上闪 0.6 秒
        # 就一句两字，很突兀；均分成 9+9 两条读起来是一个整句。
        # 去标点后文本里没有标点，切点落在哪都干净；停顿跟着最后一块走
        # （停顿本来就是「说完这句之后」）。
        n_piece = -(-len(disp) // max_chars)          # ceil(len / max_chars)
        if n_piece > 1:
            size = -(-len(disp) // n_piece)           # ceil(len / n_piece)
            for k in range(n_piece - 1):
                piece = disp[k * size:(k + 1) * size]
                if piece:
                    chunks.append([piece, 0.0])
            disp = disp[(n_piece - 1) * size:]
            if not disp:                              # 理论上到不了，防一手
                continue
        chunks.append([disp, pause])
    if not chunks:
        return []

    # 停顿总时长先夹住，剩下的才是「真的在说话」的时间
    total_pause = sum(c[1] for c in chunks)
    cap = max(duration_s, 0.0) * PAUSE_MAX_RATIO
    if total_pause > cap > 0:
        k = cap / total_pause
        for c in chunks:
            c[1] *= k
        total_pause = cap
    speak = max(duration_s - total_pause, 0.0)
    total_chars = sum(len(c[0]) for c in chunks) or 1

    lines: list[list] = []
    cursor = 0.0
    for disp, pause in chunks:
        span = speak * len(disp) / total_chars + pause
        end = round(cursor + span, 3)
        lines.append([round(cursor, 3), end, disp])
        cursor = end
    # 浮点累加收尾对齐：Σspan 理论上等于 duration_s，差的是 1ms 级舍入
    lines[-1][1] = round(duration_s, 3)
    return lines


def build_all_subtitle_lines(project: Project, max_chars: int | None = None) -> dict:
    """全片字幕行，走**全局时间轴**，不按镜分。

    为什么不复用 `shots.json` 里的 `subtitle_lines`：那份是按镜切的，镜是语义
    聚出来的 20~40 秒大块，一镜塞 3~5 个 cue；而字幕真正该对齐的锚点是配音 cue
    （5~19 秒一条），不是镜。按 cue 切，每个断点天然落在换气处，也就不会出现
    「一句话横跨两个镜头、字幕跟着镜边界被劈开」。

    文本取 script.txt 的原文（带标点），时间取 voice.srt 的 cue 真实起止。
    若 `video.subtitle_variant` 配了台湾正体，文本在这一步转成繁体上屏；
    script.txt 本身不动（配音 TTS 读它，S2 还要拿它逐字校验 srt）。

    Returns: {"enabled": bool, "variant": str, "lines": [[start_s, end_s, text], ...], "stats": {...}}
    """
    cfg = load_raw()
    mc = int(max_chars or cfg["video"]["subtitle_max_chars"])
    strip = bool(cfg["video"].get("subtitle_strip_punct", True))
    # 字形转换必须放在 split_subtitle **之前**：切行按 len() 算 16 字上限、每条
    # 时长按字数分，导出时 styles[].range 也按文本长度算。切完行再转，字数一变
    # 就得整套重排。缺 opencc 时 resolve() 退回简体并给一句可执行的补装提示。
    variant, variant_note = zhconv.resolve(cfg["video"].get("subtitle_variant"))
    to_tw = variant == zhconv.VARIANT_TW
    if not project.voice_srt.is_file():
        return {"enabled": False, "lines": [],
                "reason": f"没有 {project.voice_srt.name}：拿不到 cue 的真实时间"}
    if not project.script.is_file():
        return {"enabled": False, "lines": [], "reason": "缺 script.txt"}

    script = project.script.read_text(encoding="utf-8")
    cues = srt_mod.parse_srt(project.voice_srt)
    try:
        # align_to_script 会在「只差几个字」时自动把 cue 文本修成现稿
        # （洗稿事后改字不必重跑配音），返回值里的 repaired / stale 要往上带。
        al = srt_mod.align_to_script(cues, script)
    except ValueError as exc:
        return {"enabled": False, "lines": [], "reason": str(exc)}

    lines: list[list] = []
    cues_out: list[dict] = []
    for cue, frag in zip(cues, srt_mod.cue_texts(script, cues)):
        start_s = float(cue["start_s"])
        span = round(float(cue["end_s"]) - start_s, 3)
        if span <= 0:
            continue
        if to_tw:
            frag = zhconv.convert(frag, variant)
        rows = split_subtitle(frag, span, mc, strip)
        rows = [[a, b, t] for a, b, t in rows if b > a and t.strip()]
        if not rows:
            continue
        # 末条终点钉在 cue 的真实结束时间上。`start + round(end-start,3)` 会因为
        # 微秒级浮点回来是 85.934 而 cue 真正的结束是 85.933，两条字幕叠 1ms。
        rows[-1][1] = span
        for a, b, text in rows:
            lines.append([round(start_s + a, 3), round(start_s + b, 3), text])
        # 分组留着给 S6 用：模板草稿里的配音段是**按帧对齐**的（12.733 → 12.767），
        # 与 srt 的毫秒时间逐段差不到一帧，但 180 段累到片尾就是 2.4 秒。
        # 字幕要贴在声音上，就得按真实音频段的起点重算，不能照 srt 直接铺。
        cues_out.append({"start_s": start_s, "span_s": span, "lines": rows})

    chars = [len(x[2].strip()) for x in lines]
    durs = [x[1] - x[0] for x in lines]
    return {
        "enabled": bool(lines),
        "variant": variant,
        "variant_note": variant_note,
        "lines": lines,
        "cues": cues_out,
        "stats": {
            "count": len(lines), "cues": len(cues), "max_chars": mc,
            "variant": variant,
            "chars_max": max(chars) if chars else 0,
            "chars_median": sorted(chars)[len(chars) // 2] if chars else 0,
            "dur_max_s": round(max(durs), 2) if durs else 0,
            "dur_median_s": round(sorted(durs)[len(durs) // 2], 2) if durs else 0,
            "span_s": round(float(cues[-1]["end_s"]) - float(cues[0]["start_s"]), 3),
            # 文本自动修正的留痕：repaired=True 说明 SRT 与 script.txt 差过几个字、
            # 已按 diff 修好；stale 是「字幕改了但那段配音没重录」的 cue 序号。
            "repaired": bool(al.get("repaired")),
            "repair_edits": int(al.get("edits") or 0),
            "repair_stale": list(al.get("stale") or []),
            "repair_diff": list(al.get("diff") or []),
        },
    }


def _strip_fences(raw: str) -> str:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.M)
    return raw.strip()


def parse_llm_shots(raw: str, n: int | None, *, durations=None,
                   suffix: str = "", pools: dict | None = None,
                   mix: dict | None = None, shot_range=None,
                   data: dict | None = None) -> tuple[list[dict], list[str]]:
    """按用户规划的 JSON Schema 硬校验，返回 (规范化 shots, warnings)。

    严格拦截：total_shots / 条数 / shot_id 连续 / category 枚举与分层比例 /
    script_context 非空 / dalle_prompt 英文、无中文、无 MJ 参数、非空、
    duration_seconds 是正数。
    容错不静默：缺强制后缀本地补齐、时长与配音不一致强制回填、疑似正脸描写提醒，
    三者都写进 warnings 交给人复核。

    v1.1：六个导演字段做**白名单校验**，非法值降级为默认并记 warning，
    不让一条写歪的 sfx / 转场名把整批分镜打回重跑。
    `pools` 由 finalize 从生效配置传来；不传才回退到 load_raw()（主流程已设好剧名上下文）。

    **两种镜数口径**（2026-11-22）：

    - `timeline`（老行为，`shot_range=None`）：`n` 是精确值，`total_shots`、条数、
      `shot_id` 必须严格等于 1..n，`duration_seconds` 必填且与配音时间轴对齐。
    - `situation`（长片，`shot_range=(lo, hi)`）：镜数由模型按情境定，只要求落在区间内；
      `n` 传 None；`duration_seconds` 可缺（最后按时间码本地回填）；
      额外接受 `timecode_in` / `timecode_out` / `locator` 三个字段。
    """
    if data is None:
        try:
            data = json.loads(_strip_fences(raw))
        except json.JSONDecodeError as exc:
            raise ValueError(f"不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列 — {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ValueError("顶层必须是 JSON 对象")
    shots = data.get("shots")
    if not isinstance(shots, list):
        raise ValueError("LLM 输出里没有 shots 数组")

    if shot_range:
        lo, hi = int(shot_range[0]), int(shot_range[1])
        if not (lo <= len(shots) <= hi):
            raise ValueError(
                f"分镜数 {len(shots)} 不在 profile 声明的区间 {lo}–{hi} 内。\n"
                "情境切分的合格切点有四类：空间转移 / 物证聚焦 / 心理停顿 / **新主体登场**"
                "（新人、新场所、新物件第一次成为画面焦点，切点落在首次点名它的那一句）。"
                "别为凑数硬切，也别把两个情境并成一镜。\n"
                f"如果镜数**超出上限**且本剧篇幅明显长于 100 分钟（这份 profile 的区间是按"
                f" 0.84 镜/分的实测密度、60–110 分钟篇幅定标的），那不是切错了，"
                f"而是 profile 的 shot_range 需要按篇幅上调——改 `prompts/profiles/<题材>.md`"
                " 里那一行即可，不要为了凑进区间把两个情境并成一镜。")
        total = data.get("total_shots")
        if isinstance(total, int) and total != len(shots):
            raise ValueError(f"total_shots {total} 与实际条数 {len(shots)} 不一致")
        n = len(shots)
    else:
        total = data.get("total_shots")
        if total != n:
            raise ValueError(f"total_shots {total!r} != 要求的 {n}")
        if len(shots) != n:
            raise ValueError(f"分镜数 {len(shots)} != 要求的 {n}")

    ids = [s.get("shot_id") for s in shots]
    if ids != list(range(1, n + 1)):
        raise ValueError("shot_id 不是 1..N 连续递增")

    if pools is None:
        pools = _director_pools(load_raw())
    # 有没有任何一镜"尝试"写过这三个字段：用来区分「老批次压根没有」和
    # 「写了但全写错」（后者不能当成老批次静默放行，得说清是值不对）。
    style_attempted = any(
        str(s.get(k) or "").strip()
        for s in shots for k in ("shot_size", "time_of_day", "light_key"))
    out: list[dict] = []
    counts = {c: 0 for c in CATEGORIES}
    fixed_suffix = bad_duration = faces = 0
    bad_beat = bad_emph = bad_motion = bad_sfx = bad_tr = bad_crop = 0
    bad_anchor = no_anchor = stop_anchor = 0
    bad_size = bad_tod = bad_light = 0
    deduped = 0
    dedup_samples: list[str] = []
    crop_mismatch: list[int] = []
    sweep_no_hint: list[int] = []
    for i, s in enumerate(shots, start=1):
        cat = (s.get("category") or "").strip()
        if cat not in CATEGORIES:
            raise ValueError(f"第 {i} 镜 category={cat!r}，只能是 {CATEGORIES}")
        counts[cat] += 1
        ctx = (s.get("script_context") or "").strip()
        if not ctx:
            raise ValueError(f"第 {i} 镜缺 script_context")
        p = (s.get("dalle_prompt") or "").strip()
        if not p:
            raise ValueError(f"第 {i} 镜缺 dalle_prompt")
        if not re.search(r"[A-Za-z]", p):
            raise ValueError(f"第 {i} 镜 dalle_prompt 不是英文")
        if HAS_ZH.search(p):
            raise ValueError(f"第 {i} 镜 dalle_prompt 含中文字符")
        if MJ_PARAM.search(p):
            raise ValueError(f"第 {i} 镜 dalle_prompt 含 Midjourney 参数符号（--ar 之类）")
        p, drops = _dedup_prompt(p)
        if drops:
            deduped += 1
            dedup_samples.extend(drops[:2])
        if suffix and not p.endswith(suffix):
            p = p.rstrip() + suffix
            fixed_suffix += 1
        if FRONT_FACE.search(p):
            faces += 1
        d = s.get("duration_seconds")
        if shot_range:
            # 情境模式：时长由时间码本地回填，模型给不给都行（给了也不采信）
            try:
                d = float(d) if d is not None else 0.0
            except (TypeError, ValueError):
                d = 0.0
            if d <= 0:
                d = 0.0
        else:
            if isinstance(d, bool) or not isinstance(d, (int, float)) or d <= 0:
                raise ValueError(f"第 {i} 镜 duration_seconds 必须是正数")
            if durations is not None and abs(float(d) - float(durations[i - 1])) > 0.002:
                bad_duration += 1

        # ---- v1.1 导演字段：白名单校验，非法值降级 + warning，不整批打回 ----
        beat = str(s.get("beat") or "").strip().lower()
        if beat not in BEATS:
            if beat:
                bad_beat += 1
            beat = "setup"
        try:
            emphasis = int(s.get("emphasis") or 0)
        except (TypeError, ValueError):
            emphasis = 0
        if emphasis not in (0, 1, 2):
            bad_emph += 1
            emphasis = 0
        motion = str(s.get("motion") or "").strip().lower()
        if motion and motion not in pools["motion"]:
            bad_motion += 1
            motion = ""
        sfx = str(s.get("sfx") or "").strip()
        if sfx and sfx not in pools["sfx"]:
            bad_sfx += 1
            sfx = ""
        tr = str(s.get("transition_next") or "").strip()
        if tr and tr != "硬切" and tr not in pools["transition"]:
            bad_tr += 1
            tr = ""
        crop = str(s.get("crop") or "none").strip().lower()
        if crop not in CROPS:
            bad_crop += 1
            crop = "none"
        if crop != "none" and not _crop_anchor_ok(crop, p):
            crop_mismatch.append(i)
        # 扫光：只有 Prompt §4.5 那三类才该为 true（窗光 / 时间天气转折 / 户外空镜）。
        # 判错最坏是「多扫了一下」或「少扫了一下」，都不影响成片可看，
        # 所以这里只挑「说 true 但提示词里连个窗或开阔地的迹象都没有」的，提醒复核。
        sweep = _as_bool(s.get("sweep"))
        if sweep and not SWEEP_HINT.search(p):
            sweep_no_hint.append(i)
        # ---- v1.2 画面尺度与光：同样是白名单，非法值降级并计数 ----
        size = str(s.get("shot_size") or "").strip().lower()
        if size not in SHOT_SIZES:
            if size:
                bad_size += 1
            size = ""
        tod = str(s.get("time_of_day") or "").strip().lower()
        if tod not in TIMES_OF_DAY:
            if tod:
                bad_tod += 1
            tod = ""
        light = str(s.get("light_key") or "").strip().lower()
        if light not in LIGHT_KEYS:
            if light:
                bad_light += 1
            light = ""

        item = {"shot_id": i, "duration_seconds": float(d),
                "category": cat, "script_context": ctx, "dalle_prompt": p,
                "beat": beat, "emphasis": emphasis, "motion": motion,
                "sfx": sfx, "transition_next": tr, "crop": crop,
                "sweep": sweep,
                "shot_size": size, "time_of_day": tod, "light_key": light}
        # 画面主体锚点（2026-11-22）：出图要对准这一镜的第一句，不能中段换人。
        # 这里只搬运，不做判据——首句得等边界落成后才有（见 _situation_plan / verify_board）。
        anchor = str(s.get("anchor") or "").strip()
        if anchor:
            item["anchor"] = anchor
            # 代词/泛称单独计：它们字数合格、必然出现在第一句里，校验会全票通过，
            # 但出图无法指认任何东西——比缺字段更隐蔽，所以要单独报。
            if dedup.norm(anchor) in ANCHOR_STOP:
                stop_anchor += 1
            elif not (2 <= len(dedup.norm(anchor)) <= 8):
                bad_anchor += 1
        elif shot_range:
            no_anchor += 1
        # 情境模式：边界信息原样带着，交给 _situation_plan 落成时间轴。
        for key in ("timecode_in", "timecode_out", "locator"):
            if s.get(key) not in (None, ""):
                item[key] = s[key]
        out.append(item)

    targets = _category_targets(n, mix)
    # 老口径容差 ±1 条；情境模式按区间自定镜数，容差放大到 ±max(1, 5%)——
    # 否则 20/40/40 在 55 镜上会算出 11/22/22 这种小数目标，±1 就没人性了。
    tol = max(1, int(round(n * 0.05))) if shot_range else 1
    for c in CATEGORIES:
        if abs(counts[c] - targets[c]) > tol:
            raise ValueError(
                f"分层比例不符：{c} 实际 {counts[c]} 条、要求 {targets[c]}±{tol} 条"
                f"（实得 prop/env/char = {counts['prop']}/"
                f"{counts['environment']}/{counts['character_back']}；"
                f"配比 {', '.join(f'{k} {v:.0%}' for k, v in (mix or CATEGORY_RATIO).items())}）")

    # ---- 每镜必给的三个字段（shot_size / time_of_day / light_key）----
    # 缺一镜就打回。这三项是「全片不呆板」的落地依据，缺了 style_audit 无从核，
    # 出图只能退回全片一种光。不再有「整批都缺 = 老批次，放行 + 告警」这条口子：
    # 要么整批合规，要么重出这一批。
    lacking = [int(x["shot_id"]) for x in out
               if not (x.get("shot_size") and x.get("time_of_day") and x.get("light_key"))]
    if lacking:
        shown = "、".join(str(k) for k in lacking[:12]) + ("…" if len(lacking) > 12 else "")
        bad = bad_size + bad_tod + bad_light
        if bad:
            why = (f"另有 {bad} 处值不在白名单里（已置空），这三项只能从下面的枚举里选，"
                   "不能自造 `evening` / `sunset` / `extreme-wide`。")
        elif style_attempted:
            why = "模型只写了一部分镜，其余漏了。"
        else:
            why = "模型整批没写这三项。"
        raise ValueError(
            f"{len(lacking)}/{len(out)} 镜缺 shot_size / time_of_day / light_key 之一"
            f"（镜号 {shown}）。{why}\n"
            "枚举值：shot_size = wide / medium / close / macro；"
            "time_of_day = dawn / morning / noon / afternoon / dusk / night / timeless；"
            "light_key = cool_daylight / neutral_daylight / warm_afternoon / "
            "dusk_amber / warm_lamp / night_blue / flat_grey。\n"
            "补齐后再落盘。")

    warnings: list[str] = []
    if fixed_suffix:
        warnings.append(f"{fixed_suffix} 条 dalle_prompt 缺强制后缀，本地已一字不差补齐")
    if deduped:
        sample = "；".join(f"「{x}」" for x in dedup_samples[:3])
        warnings.append(
            f"{deduped} 条 dalle_prompt 里有逐字重复的分句，本地已删掉重复的那一遍"
            f"（例：{sample}）。重复会把模型的注意力摊平，画面变成要素罗列——"
            "写的时候一句只写一遍，场景块不要复述")
    if bad_duration:
        warnings.append(f"{bad_duration} 条 duration_seconds 与配音时间轴不一致，已强制回填真实时长")
    if faces:
        warnings.append(f"{faces} 条提示词疑似写了正面脸部（face/portrait 之类），建议人工复核")
    for cnt, label in ((bad_beat, "beat 值非法，已置 setup"),
                       (bad_emph, "emphasis 值非法，已置 0"),
                       (bad_motion, "motion 不在意图白名单，已置空走默认调度"),
                       (bad_sfx, "sfx 不是真实素材文件名，已置空"),
                       (bad_tr, "transition_next 不在转场白名单，已置空"),
                       (bad_crop, "crop 值非法，已置 none"),
                       (bad_size, f"shot_size 不在 {SHOT_SIZES} 里，已置空"),
                       (bad_tod, f"time_of_day 不在 {TIMES_OF_DAY} 里，已置空"),
                       (bad_light, "light_key 不在光调白名单里，已置空")):
        if cnt:
            warnings.append(f"{cnt} 条{label}")
    if bad_anchor:
        warnings.append(f"{bad_anchor} 条 anchor 字数和 2–8 个汉字对不上，出图锚定会偏")
    if stop_anchor:
        warnings.append(
            f"{stop_anchor} 条 anchor 是代词/泛称（他们 / 那个 / 事情 / 东西）："
            "这类词必然出现在第一句里，校验一定通过，但出图时画师不知道要画谁。"
            "换成第一句里那个具体的人 / 物 / 地点；讲声音气味心情就取它在画面上的痕迹")
    if no_anchor:
        warnings.append(
            f"{no_anchor} 镜没给 anchor：本地无法核对「开头有没有对准主体」，"
            "出图只能靠 dalle_prompt 自己自觉；要查就补 anchor 再复核")
    if crop_mismatch:
        shown = crop_mismatch[:10]
        tail = "…" if len(crop_mismatch) > 10 else ""
        warnings.append(
            f"{len(crop_mismatch)} 镜的 crop 与 dalle_prompt 方位词不一致"
            f"（镜号 {shown}{tail}）：特写会裁到空地，建议重写这几镜的提示词")
    if sweep_no_hint:
        shown = sweep_no_hint[:10]
        tail = "…" if len(sweep_no_hint) > 10 else ""
        warnings.append(
            f"{len(sweep_no_hint)} 镜标了 sweep=true，但提示词里没有窗/缝隙/开阔地的迹象"
            f"（镜号 {shown}{tail}）：光带扫在人物近景上会横穿主体，建议复核")
    n_sweep = sum(1 for s in out if s.get("sweep"))
    if n_sweep > n * 0.3:
        warnings.append(
            f"{n_sweep}/{n} 镜标了 sweep=true（{n_sweep / n:.0%}）：扫光是画龙点睛，"
            "Prompt §4.5 说通常只占一两成；超过三成多半是判宽了，逐镜看一眼再出图")
    risk = policy_scan(out)
    high = [x for x in risk if x[2] == "high"]
    if high:
        warnings.append(
            f"{len(high)} 镜提示词**高风险**、出图很可能被「内容政策」直接拒："
            f"{_fmt_risk(high)}；按 Prompt §2.5 换成痕迹/静态描写再落盘，"
            "或到 S4 详情页逐镜改词重出（改词不花钱，重出才花钱）")
        if len(risk) > len(high):
            warnings.append(
                f"另有 {len(risk) - len(high)} 镜含一般风险词（未成年人/坟墓/恐怖），"
                "单独出现多数能过，和暴力词叠加才会被拒")
    elif risk:
        warnings.append(
            f"{len(risk)} 镜含一般风险词（未成年人/坟墓/恐怖），单独出现多数能过；"
            "若出图被拒，按 Prompt §2.5 把这些词换成痕迹描写")
    return out, warnings


def _split_json_objects(text: str) -> list[str]:
    """把「多个 JSON 对象连在一起」的文本切成若干段（按花括号深度，认字符串与转义）。

    为什么要自己扫：长片一次输出装不下，`02_shots.md` 里是让模型分批交
    （1–22 / 23–44 / 45–65）。人复制回来时要么贴三个 ```json 块，要么三块连在一起，
    `json.loads` 一律报 "Extra data"。这里按深度切，不猜、不丢。
    """
    out: list[str] = []
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                out.append(text[start:i + 1])
                start = -1
            elif depth < 0:
                raise ValueError("JSON 花括号不配对（多了一个 `}`），检查是不是粘漏了一段")
    return out


def merge_batches(raw: str) -> tuple[dict, list[str]]:
    """把「一次粘回来的多批 JSON」合并成一个 `{total_shots, shots}`。

    规则：

    - 单一 JSON 对象直接返回；
    - 多段按 `shot_id` 排序合并；
    - **重复 `shot_id` 报错**，不静默覆盖（覆盖会让人以为合并成功，实际少了一镜）；
    - 缺号报错并列出缺哪些；
    - 各批的 `total_shots` 不再采信，以合并后的实际条数为准。

    返回 `(合并后的 data, warnings)`。
    """
    text = _strip_fences(raw)
    first_err: json.JSONDecodeError | None = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        first_err = exc
    else:
        if not isinstance(data, dict) or not isinstance(data.get("shots"), list):
            raise ValueError("顶层必须是 JSON 对象，且含 shots 数组")
        return data, []

    objs = []
    for chunk in _split_json_objects(text):
        try:
            obj = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("shots"), list):
            objs.append(obj)
    if not objs:
        where = (f"第 {first_err.lineno} 行第 {first_err.colno} 列 — {first_err.msg}"
                 if first_err else "找不到任何带 shots 数组的 JSON 对象")
        raise ValueError(f"不是合法 JSON：{where}")
    if len(objs) == 1:
        return objs[0], []

    merged: list[dict] = []
    seen: dict[int, int] = {}
    warns: list[str] = []
    for bi, obj in enumerate(objs, start=1):
        for s in obj["shots"]:
            sid = s.get("shot_id")
            if not isinstance(sid, int):
                raise ValueError(f"第 {bi} 批里有一镜的 shot_id 不是整数：{sid!r}")
            if sid in seen:
                raise ValueError(
                    f"shot_id {sid} 重复出现（第 {seen[sid]} 批与第 {bi} 批）："
                    "合并时不会覆盖，请删掉重复的那一镜再粘")
            seen[sid] = bi
            merged.append(s)
    merged.sort(key=lambda s: s["shot_id"])
    have = sorted(seen)
    missing = [i for i in range(1, have[-1] + 1) if i not in seen]
    if missing:
        show = "、".join(str(i) for i in missing[:12]) + ("…" if len(missing) > 12 else "")
        raise ValueError(f"合并后 shot_id 缺号：{show}（共 {len(missing)} 个），这批输出不完整")
    warns.append(f"已把 {len(objs)} 批输出合并成 {len(merged)} 镜（按 shot_id 排序）")
    return {"total_shots": len(merged), "shots": merged}, warns


# ---------------------------------------------------------------- 情境切分

_TIME_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?\s*$")


def parse_timecode(value) -> float | None:
    """`HH:MM:SS,mmm` / `MM:SS` / 纯秒数 → 秒。认不出返回 None（不猜）。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    m = _TIME_RE.match(s)
    if not m:
        return None
    h, mi, sec, ms = m.groups()
    return (int(h or 0) * 3600 + int(mi) * 60 + int(sec)
            + (int(ms.ljust(3, "0")) / 1000 if ms else 0.0))


def _zh_index_of(script: str, pos: int) -> int:
    """字符下标 → 中文字符序号（`align_to_script` 的 zh_start 口径）。"""
    return sum(1 for ch in script[:pos] if "\u4e00" <= ch <= "\u9fff")


def _locate_span(script: str, loc: str) -> int | None:
    """在 script.txt 里找 `locator` 的起始字符下标；找不到返回 None，多处命中直接报错。

    先按原文直查；查不到再按「只留汉字」重查一次。为什么要第二步：文稿里可能夹着
    markdown 星号（`**限期腾房通知**`）、全半角括号、书名号之类——模型抄 locator 时
    通常会把这些符号漏掉，直查就永远命中不了，而它要定位的那句话明明是唯一的。
    《楼下的车》第 8 镜就是这么卡住的（`最后一页有一行小字：出让…` vs 原文 `…：**出让人…`）。
    """
    at = script.find(loc)
    if at >= 0:
        if script.find(loc, at + 1) >= 0:
            raise ValueError(f"「{loc[:20]}」在全文里出现了不止一次")
        return at
    loc_n = dedup.norm(loc)
    if not loc_n:
        return None
    pos = srt_mod._zh_positions(script)
    script_n = "".join(script[i] for i in pos)
    k = script_n.find(loc_n)
    if k < 0:
        return None
    if script_n.find(loc_n, k + 1) >= 0:
        raise ValueError(f"「{loc[:20]}」（忽略标点后）在全文里出现了不止一次")
    return pos[k]


def _locate_boundary(script: str, cues: list[dict], item: dict, i: int) -> int:
    """把一镜的 `locator` / `timecode_in` 解析成 cue 下标（该镜第一条 cue）。

    优先 `locator`：它在全文里唯一命中时，边界**精确到 cue**，不受模型时间感知误差影响。
    `locator` 缺失或重复命中时退回 `timecode_in`，吸附到 ±5 秒内最近的 cue。
    两者都不可用 → 报错，绝不猜一个边界（猜错会整片图文错位，且无任何报错）。
    """
    loc = str(item.get("locator") or "").strip()
    if loc:
        try:
            first = _locate_span(script, loc)
        except ValueError as exc:
            raise ValueError(f"第 {i} 镜的 locator 定位不唯一：{exc}；"
                             "请把它写长一点（10–16 字）再试") from exc
        if first is None:
            raise ValueError(f"第 {i} 镜的 locator「{loc[:20]}」在 script.txt 里找不到")
        zh = _zh_index_of(script, first)
        for k, c in enumerate(cues):
            if c["zh_start"] == zh:
                return k
        # 模型给的锚点落在句中：退到包含它的那条 cue 的开头
        for k, c in enumerate(cues):
            if c["zh_start"] <= zh < c["zh_end"]:
                return k
        raise ValueError(f"第 {i} 镜的 locator 定位到第 {zh} 个汉字，但落不进任何一条字幕")

    tc = parse_timecode(item.get("timecode_in"))
    if tc is None:
        raise ValueError(
            f"第 {i} 镜既没有 locator 也没有可解析的 timecode_in，"
            "无法定位它的起点。情境切分必须给边界（locator 优先）")
    if i == 1 and tc <= 0.5:
        return 0
    best = min(range(len(cues)), key=lambda k: abs(cues[k]["start_s"] - tc))
    delta = abs(cues[best]["start_s"] - tc)
    if delta > 5.0:
        raise ValueError(
            f"第 {i} 镜的 timecode_in {item.get('timecode_in')!r} 距离最近的字幕起点还有 "
            f"{delta:.1f} 秒（超过 5 秒容差）。请改用 locator（该镜第一句原文），"
            "或核对时间码是否抄错")
    return best


def _shot_limits(prof=None) -> tuple[float, float]:
    """单镜时长的 (下限, 上限)，秒。

    `MIN_SHOT_S` / `MAX_SHOT_S` 是程序默认（15 / 90）；profile 可以按题材收紧或放宽
    （`min_shot_s` / `max_shot_s`）。只用来出提示，**不裁时间轴** —— 边界由字幕 cue 决定；
    但超过上限在 finalize / verify_board 直接报错（Phase A，2026-11-30），不是只提示。
    """
    lo = getattr(prof, "min_shot_s", None)
    hi = getattr(prof, "max_shot_s", None)
    return (float(lo) if lo else MIN_SHOT_S, float(hi) if hi else MAX_SHOT_S)


_SENT_END = re.compile(r"[。！？!?；;…]+")


def first_sentence(text: str, min_chars: int = 8) -> str:
    """取一段文案的第一句（中文句末标点切）。

    第一句短到 8 个汉字以下（「他说，」「我没说话。」这种过渡句）时并上第二句：
    锚点判定看的是「观众第一眼听到的内容」，不该被一个语气词判死。
    """
    t = (text or "").strip()
    if not t:
        return ""
    acc = ""
    for m in _SENT_END.finditer(t):
        acc = t[:m.end()]
        if len(dedup.norm(acc)) >= min_chars:
            return acc
    return acc if len(dedup.norm(acc)) >= min_chars else t


def anchor_miss(shots) -> list[tuple[int, str, str]]:
    """「开头对准主体」的机器检查：`anchor` 在不在这一镜的**第一句**里。

    用户口径（2026-11-22）：「一张图结尾可以不准确，但开头一定要准确」——
    图要停几十秒，观众第一眼看到的画面必须正好是旁白此刻在讲的东西。
    所以这里只查一件事，不查结尾、不查中段。

    返回 `[(镜号, anchor, 第一句前 18 字)]`；没有一镜带 `anchor` 时返回空表
    （老板没有这个字段，不该被报成违规）。
    """
    out: list[tuple[int, str, str]] = []
    for s in shots:
        a = dedup.norm(str(s.get("anchor") or ""))
        if not a:
            continue
        first = first_sentence(str(s.get("subtitle") or s.get("text") or ""))
        if a not in dedup.norm(first):
            out.append((int(s.get("id") or s.get("shot_id") or 0),
                        str(s.get("anchor")), first[:18]))
    return out


#: 不能当 `anchor` 的词：代词 / 泛称 / 时间虚指。
#:
#: 这些词**必然**出现在第一句里，`anchor_miss` 会判它「合规」，但出图时模型
#: 无法指认要画谁 —— 校验通过、画面照样错，等于这条约束根本没写。
#: 例：「他们走进院子」→ anchor=他们 → 校验过 → 图里是谁全靠猜。
ANCHOR_STOP = frozenset("""
他们 她们 它们 咱们 我们 你们 人家 大家 自己 别人 某人 有人 旁人
这个 那个 这些 那些 这样 那样 这种 那种 这里 那里 这边 那边
这时 那时 此时 此刻 现在 刚才 后来 当时 当天 当天晚上
什么 怎么 为什么 哪儿 哪里 多少 几个 一下 一会儿
事情 东西 时候 地方 问题 办法 样子 感觉 声音 味道 意思 劲儿 毛病
""".split())


def anchor_audit(shots) -> tuple[list[str], list[str]]:
    """`anchor` 的质量体检：三种本地能判、却会**静默架空**「开头对准主体」的情况。

    用户口径（2026-11-22）：一张图开头必须对得上旁白此刻讲的东西。
    `anchor_miss` 只查「anchor 在不在第一句」，下面三种写法能让它全票通过而画面依旧错：

    1. **代词 / 泛称当主体** —— 「他们」「那个」「事情」必然在第一句里，校验永远过，
       可出图时模型不知道要画谁。这是硬伤，按 problem 报。
    2. **全片只有一两个主体** —— 模型懒得逐镜判，一路填主角名，每镜都「合规」，
       但没有一镜真的对准当下的焦点。
    3. **相邻两镜同一个主体** —— 同一个人连着两镜都在画面里，这一刀就不是
       「新主体登场」，切点多半是为了凑镜数。

    返回 `(problems, warnings)`；一镜都没有 anchor（老板没有这个字段）时返回空。
    """
    ids: list[int] = []
    anchors: list[str] = []
    for s in shots:
        a = str(s.get("anchor") or "").strip()
        if not a:
            continue
        ids.append(int(s.get("id") or s.get("shot_id") or 0))
        anchors.append(a)
    if not anchors:
        return [], []

    problems: list[str] = []
    warns: list[str] = []
    total = len(shots)

    stop = [i for i, a in zip(ids, anchors) if dedup.norm(a) in ANCHOR_STOP]
    if stop:
        show = "、".join(f"{x:03d}" for x in stop[:8]) + ("…" if len(stop) > 8 else "")
        problems.append(
            f"{len(stop)} 镜的 anchor 是代词/泛称（镜号 {show}）：这类词在字幕里必然出现，"
            "校验会永远通过，但出图时无法指认要画谁。换成第一句里那个具体的人 / 物 / 地点")

    kinds = len({dedup.norm(a) for a in anchors})
    if kinds == 1 and len(anchors) >= 8:
        warns.append(
            f"全片 {len(anchors)} 镜的 anchor 全是同一个词「{anchors[0]}」："
            "多半没有逐镜判主体、一路填了主角名。抽查几镜，看开头画面是否真的对得上旁白")
    elif kinds <= 2 and len(anchors) >= 20:
        warns.append(f"全片 {len(anchors)} 镜只有 {kinds} 种 anchor：主体判得太笼统，"
                     "「新主体登场」基本没落地")
    elif kinds > len(anchors) * 0.75 and len(anchors) >= 12:
        warns.append(f"{len(anchors)} 镜里有 {kinds} 种不同 anchor：几乎每镜一个新主体，"
                     "留意是不是把次要物件也当成了「新主体登场」在切")

    same = [i2 for i1, i2, a1, a2 in
            zip(ids, ids[1:], anchors, anchors[1:])
            if i2 == i1 + 1 and dedup.norm(a1) == dedup.norm(a2)]
    # kinds <= 2 时「相邻同主体」是上面那条的并发症，报出来只是同一件事说两遍。
    if same and kinds > 2:
        show = "、".join(f"{x:03d}" for x in same[:8]) + ("…" if len(same) > 8 else "")
        warns.append(f"{len(same)} 处相邻两镜 anchor 相同（后一镜镜号 {show}）："
                     "同一个人连着两镜都在画面里，这一刀多半不是「新主体登场」，"
                     "看看是不是为了凑镜数切的")

    if total and len(anchors) < total * 0.5:
        warns.append(f"只有 {len(anchors)}/{total} 镜给了 anchor：过半镜无法核对开头，"
                     "抽查时优先看这些镜")

    return problems, warns


#: 提示词里形似「有人」的词。**必须按词边界匹配**，不能用子串：
#: `chair` 含 hair、`overhead` 含 head、`many` 含 man、`cold` 含 old，
#: 用 `in` 判会让这条规则永远通过，等于没写。词表放宽是有意的：
#: 漏报一次是白花钱出一张空镜，误报一次只是多看一眼。
_HUMAN_RE = re.compile(
    r"\b(?:man|men|woman|women|person|people|figure|figures|silhouette|silhouettes"
    r"|elderly|worker|workers|guard|policeman|policemen|officer|officers"
    r"|child|children|girl|girls|boy|boys|hand|hands|shoulder|shoulders"
    r"|head|heads|hair|posture|seated|coat|jacket|sleeve|sleeves)\b"
    r"|\bback of\b|\bfrom behind\b|\bover the shoulder\b|\bold man\b|\bold woman\b"
    r"|\bstanding (?:man|woman|figure|person)\b",
    re.IGNORECASE,
)


def prompt_audit(shots) -> list[str]:
    """出图提示词的本地体检（2026-11-22 补充，与 anchor 正交）。

    只查两件"一定会毁掉这一镜、但谁都不会报错"的事：

    1. **`character_back` 镜的提示词里一个形似人的词都没有** —— 出图会给一张纯空镜，
       跟这一镜的主体毫无关系，钱照付；
    2. **连续 4 镜同一 `category`** —— 四个手部特写连排、或四张空镜连排，
       总量配额是对的（`category_mix` 只管总数），但观感上是"卡住了"。

    返回 warnings（不阻断：都可能是正当手法，只是值得看一眼）。
    """
    warns: list[str] = []
    shots = list(shots)

    cold = []
    for s in shots:
        if s.get("category") != "character_back":
            continue
        p = str(s.get("dalle_prompt") or "")
        if p and not _HUMAN_RE.search(p):
            cold.append(int(s.get("id") or s.get("shot_id") or 0))
    if cold:
        show = "、".join(f"{x:03d}" for x in cold[:8]) + ("…" if len(cold) > 8 else "")
        warns.append(
            f"{len(cold)} 个背影镜的提示词里没有任何人形词（镜号 {show}）："
            "出图可能给你一张纯空镜。检查 dalle_prompt 是否写清了背影/过肩/手部，"
            "或者这一镜其实该改成 environment")

    run_start = 0
    for k in range(1, len(shots) + 1):
        same = (k < len(shots)
                and shots[k].get("category")
                and shots[k].get("category") == shots[run_start].get("category"))
        if same:
            continue
        span = k - run_start
        if span >= 4:
            cat = shots[run_start].get("category")
            id1 = int(shots[run_start].get("id") or shots[run_start].get("shot_id") or 0)
            id2 = int(shots[k - 1].get("id") or shots[k - 1].get("shot_id") or 0)
            warns.append(
                f"连续 {span} 镜都是 {cat}（{id1:03d}–{id2:03d}）："
                "同一类画面连排会让节奏卡住，考虑把其中一两镜换成别的景别")
        run_start = k

    return warns


def style_audit_blocking(shots) -> list[str]:
    """光与景别的分布硬检查（Phase A，2026-11-30：四条判据从只 warn 改成直接拦）。

    `prompt_audit` 查的是「这一镜自己会不会毁」，这里查的是「整片看上去会不会一个样」。
    起因是《老伴走后》48 镜的实测：风格尾巴 48/48 逐字相同、光线词 warm 93 对 cool 7、
    19 个环境镜几乎全是全景——每一镜单看都没毛病，连起来看就呆板。

    四条判据，命中任何一条都返回问题，由调用方（finalize / verify_board）直接
    raise ValueError，不再只进 warnings：

    1. **暖调占比**超过 `WARM_SHARE_MAX`（0.40）：又是一部「满屏暖黄」；
    2. **光调种类**少于 `MIN_LIGHT_KINDS`：光没跟着剧情的时间走；
    3. **时段与光调打架**：夜里写了下午的斜阳、清晨写了正午的顶光；
    4. **景别连排** `MAX_SAME_SIZE_RUN` 镜以上：四个特写连排，节奏就卡住了。

    一个都没有 shot_size / time_of_day / light_key 的板子在 `parse_llm_shots` 就被打回了，
    这里返回空只是防御手改过的 shots.json。返回空表示「无从核」。"""
    shots = list(shots)
    styled = [s for s in shots if s.get("light_key") in LIGHT_KEYS]
    if not styled:
        return []

    warns: list[str] = []
    n = len(styled)

    # ---- 1. 暖调占比 ----
    warm = [s for s in styled if LIGHT_KEYS.get(str(s.get("light_key"))) == "warm"]
    share = len(warm) / n
    if share > WARM_SHARE_MAX:
        warns.append(
            f"{len(warm)}/{n} 镜是暖调（{share:.0%}，上限 {WARM_SHARE_MAX:.0%}）："
            "全片偏黄会让观众觉得「一直是同一个下午」，越往后越闷。"
            "把交代时间推移、夜戏、阴雨、楼道这几类镜改成 cool_daylight / night_blue / flat_grey；"
            "暖调留给真正需要暖的地方（灶火前、除夕、和解那一场）")

    # ---- 2. 光调种类 ----
    kinds = sorted({str(s.get("light_key")) for s in styled})
    if len(kinds) < MIN_LIGHT_KINDS:
        warns.append(
            f"全片只用了 {len(kinds)} 种光调（{'、'.join(kinds)}）：至少要有 "
            f"{MIN_LIGHT_KINDS} 种。故事从凌晨走到深夜、从厨房走到天台，光却一直没变——"
            "这就是「每张图长得一样」最直接的原因")

    # ---- 3. 时段与光调打架 ----
    # night 只该配 night_blue（冷蓝底 + 一盏暖灯）；写下午光/自然光是把白天搬进夜里。
    # dawn 配 dusk_amber 同理：清晨没有落日的橙。
    bad = []
    for s in styled:
        tod, lk = str(s.get("time_of_day")), str(s.get("light_key"))
        if tod == "night" and lk != "night_blue":
            bad.append((int(s.get("shot_id") or s.get("id") or 0), "夜", lk))
        elif tod == "dawn" and lk in ("dusk_amber", "warm_afternoon"):
            bad.append((int(s.get("shot_id") or s.get("id") or 0), "清晨", lk))
    if bad:
        show = "、".join(f"{i:03d}({t}→{k})" for i, t, k in bad[:8])
        warns.append(
            f"{len(bad)} 镜的时段与光调对不上（镜号 {show}{'…' if len(bad) > 8 else ''}）："
            "夜戏一律 night_blue（冷蓝底 + 单点暖灯），清晨用 cool_daylight；"
            "dusk_amber 只属于黄昏。写错不会报错，但观众会觉得「天怎么又亮了」")

    # ---- 4. 景别连排 ----
    run_start = 0
    for k in range(1, len(shots) + 1):
        size0 = str(shots[run_start].get("shot_size") or "")
        same = (k < len(shots) and size0
                and str(shots[k].get("shot_size") or "") == size0)
        if same:
            continue
        span = k - run_start
        if size0 and span >= MAX_SAME_SIZE_RUN:
            id1 = int(shots[run_start].get("shot_id") or shots[run_start].get("id") or 0)
            id2 = int(shots[k - 1].get("shot_id") or shots[k - 1].get("id") or 0)
            warns.append(
                f"连续 {span} 镜都是 {size0} 景别（{id1:03d}–{id2:03d}）："
                "同一景别连排四镜以上，观众会觉得镜头卡住了；"
                "插一个别的尺度（全景里放一个小动作、或退一步给整间屋子）就活了")
        run_start = k

    return warns


def style_audit(shots) -> list[str]:
    """光与景别的分布体检（警告版，兼容老调用方）。

    前四条判据见 `style_audit_blocking`（Phase A 起为硬拦）；这里在硬拦结果之外
    再补第 5、6 两条软提示（近似重复分句、色温走势），只报不拦。
    调用方：`_situation_plan` 在落盘前提示；`finalize` / `verify_board`
    另外调 `style_audit_blocking` 并直接 raise。"""
    shots = list(shots)
    styled = [s for s in shots if s.get("light_key") in LIGHT_KEYS]
    if not styled:
        return []
    warns: list[str] = list(style_audit_blocking(shots))
    n = len(styled)

    # ---- 5. 近似重复分句 ----
    # 逐字重复在 parse 阶段已经删掉了，能留到这里的都是「意思写了两遍、措辞略不同」，
    # 程序不敢替人决定删哪句，只报出来。
    rep = []
    for s in shots:
        hits = _repeat_phrases(str(s.get("dalle_prompt") or ""))
        if hits:
            rep.append((int(s.get("shot_id") or s.get("id") or 0), hits[0]))
    if rep:
        show = "、".join(f"{i:03d}" for i, _ in rep[:8]) + ("…" if len(rep) > 8 else "")
        warns.append(
            f"{len(rep)} 镜的提示词里有一段和另一段说的是同一件事（镜号 {show}）："
            f"例如「{rep[0][1][:60]}」。同一句只写一遍，否则模型会把注意力摊平，"
            "画面变成要素罗列；改词重拼不花钱，重出才花钱")

    # ---- 6. 色温走势（P2「按章做色温渐变」的最小可校验形态）----
    # 不按章节算（S3 早于包装，那时还没有 chapters），按镜序分三段：
    # 剧情片的光大体是「前冷后暖」或「一路冷到底」。前 1/3 明显比后 1/3 暖，
    # 多半是写的时候从「家常暖光」起手、越写越沉却没换光——观众感觉「越来越闷」。
    # 只提示，因为收在悲处的故事本来就该越走越冷。
    if n >= 12:
        third = n // 3

        def _warm_share(part: list[dict]) -> float:
            return sum(1 for x in part
                       if LIGHT_KEYS.get(str(x.get("light_key"))) == "warm") / len(part)

        head, tail = _warm_share(styled[:third]), _warm_share(styled[-third:])
        if head - tail > 0.25:
            warns.append(
                f"光在变冷：前 1/3 暖调 {head:.0%}、后 1/3 {tail:.0%}。"
                "若结尾是往悲处走（离别、失去、独自过年），这正是对的，不用改；"
                "若结尾是回暖（团圆、和解、有人回来了），说明中后段的光写反了——"
                "把最后几场改成 dusk_amber / warm_lamp，前面那些交代镜才该用冷调")

    return warns


def _situation_plan(project: Project, script: str, parsed: list[dict],
                    prof=None) -> dict:
    """按模型给的情境边界生成 plan（与 `_plan` 同构，供 `build_shots` 直接吃）。

    为什么不能用 `_plan`：它按镜数 n **等分**时间轴（`group_cues(cues, n)`）。
    情境切分的边界是模型按内容定的、长短不一（实测 63–78 秒），等分一遍会把
    每条边界抹平——图不换、提示词不换，但图和字错位，而且没有任何报错。

    产出与 `srt` 模式的 plan 完全同构（`segments` / `durations` / `cue_lines`），
    因此字幕切行、下游拼装全都不用改。
    """
    if not project.voice_srt.is_file():
        raise FileNotFoundError(
            f"情境切分需要 {project.voice_srt}：边界要落在字幕 cue 上。先跑 S2 导入配音字幕")
    cues = srt_mod.parse_srt(project.voice_srt)
    if not cues:
        raise ValueError(f"{project.voice_srt} 里没有字幕 cue")
    info = srt_mod.align_to_script(cues, script)

    voice = project.state().get("voice", {}) or {}
    real_voice = float(voice.get("duration_s") or 0) if voice.get("has_audio") else 0.0
    srt_end = float(info["end_s"])
    total = round(max(real_voice, srt_end), 3)

    n = len(parsed)
    # 一次收集**全部**定位问题再抛，不在第一个错就中断。
    # 80+ 镜的板分 4 批产出，locator 抄错两三处是常态；逐个报会让人来回改好几轮，
    # 每轮都要把整段 JSON 重新走一遍 finalize，而真正要改的只是那几行 locator。
    starts: list[int] = []
    errs: list[str] = []
    for i, item in enumerate(parsed, start=1):
        try:
            k = _locate_boundary(script, cues, item, i)
        except ValueError as exc:
            errs.append(str(exc))
            starts.append(-1)
            continue
        # -1 是「这一镜没定位成功」的占位。与它相邻的镜不做递增比对：
        # 前一个边界根本未知，比出来的是假结论。
        if starts and starts[-1] >= 0 and k <= starts[-1]:
            errs.append(
                f"第 {i} 镜的起点不晚于上一镜（第 {i - 1} 镜）：情境切分的边界必须严格递增。"
                "常见原因是某镜的 locator 抄成了上一镜的句子")
            starts.append(-1)
            continue
        starts.append(k)
    if errs:
        raise ValueError(
            f"{len(errs)} 镜的边界定位失败（只改这几处 locator 就好，其余镜不用动，"
            "也不用重跑 LLM）：\n  - " + "\n  - ".join(errs))
    starts[0] = 0

    # 组边界：第 i 镜 = cues[starts[i] : starts[i+1]]，最后一镜收尾到末条 cue
    groups: list[list[dict]] = []
    for i in range(n):
        end = starts[i + 1] if i + 1 < n else len(cues)
        groups.append(cues[starts[i]:end])
    if any(not g for g in groups):
        raise ValueError("情境切分后有空镜（某镜的起止之间一条字幕都没有），检查边界是否重复")

    # cue 时长口径与 srt 模式一致：本镜第一条 cue 起 → 下一镜第一条 cue 起
    bounds = [0.0] + [cues[k]["start_s"] for k in starts[1:]] + [total]
    durations = [round(bounds[i + 1] - bounds[i], 3) for i in range(n)]
    if any(d <= 0 for d in durations):
        raise ValueError("情境切分后出现非正时长，检查字幕时间轴是否重叠或倒序")

    pos = srt_mod._zh_positions(script)
    segments: list[str] = []
    cue_lines: list[list[dict]] = []
    for i, g in enumerate(groups):
        segments.append(srt_mod._slice_script(script, pos, g[0]["zh_start"], g[-1]["zh_end"]))
        lines = []
        for c in g:
            frag = srt_mod._slice_script(script, pos, c["zh_start"], c["zh_end"])
            lines.append({"start": round(c["start_s"] - bounds[i], 3),
                          "end": round(c["end_s"] - bounds[i], 3),
                          "text": frag})
        cue_lines.append(lines)

    joined = "".join(segments)
    if joined != script:
        k = next((i for i, (a, b) in enumerate(zip(joined, script)) if a != b),
                 min(len(joined), len(script)))
        raise ValueError(
            f"按情境边界切出来的文案拼不回 script.txt（第 {k} 字起不同："
            f"切出「{joined[k:k + 12]}」/ 文稿「{script[k:k + 12]}」）。"
            "说明某些字幕 cue 没被任何一镜覆盖，或有两镜抢了同一条 cue")

    lo_s, hi_s = _shot_limits(prof)
    warns = []
    short = [i + 1 for i, d in enumerate(durations) if d < lo_s]
    if short:
        show = "、".join(str(x) for x in short[:10]) + ("…" if len(short) > 10 else "")
        warns.append(f"{len(short)} 镜短于 {lo_s:g} 秒（镜号 {show}）：情境切得偏碎，看图时留意")
    # 长镜：一张图挂太久，观众读到的是「PPT 翻页」而不是「镜头」。这一条之前没有，
    # 而 situation 板恰恰最容易出这个问题（边界落在 cue 上，模型爱把两段并成一镜）。
    long_ = [i + 1 for i, d in enumerate(durations) if d > hi_s]
    if long_:
        show = "、".join(f"{x}({durations[x - 1]:.0f}s)" for x in long_[:8]) \
            + ("…" if len(long_) > 8 else "")
        warns.append(f"{len(long_)} 镜长于 {hi_s:g} 秒（{show}）：一图挂太久会像 PPT，"
                     "把这一镜拆成两个情境")
    if real_voice and abs(real_voice - srt_end) > 1.0:
        warns.append(f"配音实测 {real_voice}s 与字幕末时间 {srt_end}s 相差 "
                     f"{abs(real_voice - srt_end):.1f}s，成片总长按较长者取，请核对片尾")

    # 开头对准主体（2026-11-22 用户硬口径）：anchor 必须出现在这一镜的第一句里。
    # 边界落成之后才有「第一句」这个概念，所以这条只能在 plan 里查，不能在校验器里查。
    light = [{"id": i + 1, "anchor": it.get("anchor"), "subtitle": segments[i],
              "category": it.get("category"), "dalle_prompt": it.get("dalle_prompt")}
             for i, it in enumerate(parsed)]
    miss = anchor_miss(light)
    if miss:
        show = "、".join(f"{sid}({a})" for sid, a, _ in miss[:8])
        warns.append(
            f"{len(miss)} 镜的 anchor 不在第一句里（{show}）：开头那张图对不上旁白，"
            "出图前把边界往前挪到「首次点名该主体」的那一句，或把 anchor 换成第一句里真有的主体")
    # 同一套质量体检：代词当主体、全片一个词、相邻同主体。
    # 这里只提示不阻断——落盘前还能改 JSON；真正卡人的是 shots --verify。
    a_problems, a_warns = anchor_audit(light)
    warns.extend(a_problems + a_warns)
    # 提示词体检（背影画成空镜 / 同类画面连排）：同一套判据，落盘时就提示，
    # 别等出完一遍图再看 --verify。
    warns.extend(prompt_audit(light))
    # 光与景别的分布体检（2026-11-27）：暖调占比、光调种类、时段与光调打架、景别连排。
    warns.extend(style_audit(light))

    return {
        "mode": "situation",
        "segments": segments,
        "durations": durations,
        "cue_lines": cue_lines,
        "total_duration_s": total,
        "srt": {
            "cue_count": len(cues),
            "group_sizes": [len(g) for g in groups],
            "srt_span_s": srt_end,
            "voice_duration_s": real_voice,
            "boundary_on_cue": True,
        },
        "boundaries": [round(b, 3) for b in bounds],
        "warning": "；".join(warns),
    }


# ---------------------------------------------------------------- 取段方案

def _duration_s(project: Project, script: str) -> float:
    cfg = load_raw()
    voice_state = project.state().get("voice", {})
    d = float(voice_state.get("duration_s") or 0)
    if d <= 0:
        # Phase A：去掉 5.2 字/秒旧兜底。没有实测配音时长时，用参考音频的实测语速
        # （voices_speed.json）估算；没有实测语速直接报错，先跑 S2，不要估算。
        from . import voices as voices_mod
        tts = (cfg.get("voice") or {}).get("indextts") or {}
        vinfo = voices_mod.find_by_path(
            voices_mod.list_voices(tts), str(tts.get("reference_audio") or ""))
        if not vinfo or not vinfo.get("speed"):
            raise ValueError(
                "没有实测配音时长，也没有该音色的实测语速，无法估算总时长："
                "先跑 S2 配音（或先跑语速实测，把实测值写进 voices_speed.json），"
                "不要用 5.2 字/秒的旧兜底估算。")
        chars = len([c for c in script if "\u4e00" <= c <= "\u9fff"])
        d = round(chars / float(vinfo["speed"]), 2)
    return d


def _plan(project: Project, script: str, n: int) -> dict:
    """唯一的取段入口。三处调用（build_prompt / finalize / 预演）必须都走它。"""
    voice_state = project.state().get("voice", {})
    estimated = _duration_s(project, script)
    # 只有真正导入了音频文件的时长才配和 SRT 末时间比较，估算值不参与
    real_voice = float(voice_state.get("duration_s") or 0) \
        if voice_state.get("has_audio") else 0.0

    if project.voice_srt.is_file():
        cues = srt_mod.parse_srt(project.voice_srt)
        info = srt_mod.align_to_script(cues, script)
        return srt_mod.build_plan(script, cues, n, real_voice, info["end_s"])

    segments = split_into_segments(script, n)
    total_chars = sum(len(s) for s in segments)
    durations = [round(estimated * len(s) / total_chars, 3) for s in segments]
    delta = round(estimated - sum(durations), 3)
    durations[-1] = round(durations[-1] + delta, 3)
    return {
        "mode": "chars",
        "segments": segments,
        "durations": durations,
        "cue_lines": None,
        "total_duration_s": estimated,
        "srt": None,
        "warning": "",
    }


def _write_segments(project: Project, plan: dict) -> list[str]:
    data = {"count": len(plan["segments"]), "mode": plan["mode"],
            "segments": plan["segments"]}
    if plan["srt"]:
        data["srt"] = plan["srt"]
    # build_prompt 每次 refresh 都会走到这里；内容没变就别刷 mtime
    write_if_changed(project.segments,
                     json.dumps(data, ensure_ascii=False, indent=2))
    return plan["segments"]


def _subtitle_lines(plan: dict, idx: int, dur: float, max_chars: int,
                    strip_punct: bool = True) -> list[list]:
    """srt / situation 模式把每条 cue 的真实时间锚点展开成多行字幕；chars 模式沿用旧算法。

    `situation` 的 plan 与 `srt` 同构（`cue_lines` 里的时间是**相对本镜起点**的），
    所以这里只需把两种模式归到同一分支。
    """
    if plan["mode"] not in ("srt", "situation"):
        return split_subtitle(plan["segments"][idx], dur, max_chars, strip_punct)

    lines: list[list] = []
    for cue in plan["cue_lines"][idx]:
        span = cue["end"] - cue["start"]
        if span <= 0:
            continue
        for a, b, text in split_subtitle(cue["text"], span, max_chars, strip_punct):
            start = round(cue["start"] + a, 3)
            end = min(round(cue["start"] + b, 3), round(dur, 3))
            if end > start:
                lines.append([start, end, text])
    return lines


def _inject_character_lock(project: Project, prompt: str) -> str:
    """在 final_prompt 里强制追加主角人物锁定句（Phase A，2026-11-30）。

    锁定句只写在 prompt 文本里、靠 LLM 自觉抄，漏写时程序不补不拦，
    同一部剧人物会每镜换一张脸。这里程序自己从 `style.json` 的
    `character_lock` 里取第一个角色的英文锁定句，拼成
    `Character: <锁定句>.`，放在风格后缀之前。

    没有 style.json / character_lock 为空时直接 raise：没有人物锁定就出图，
    画面一致性无从保证。dry-run 预演（parsed=None，prompt 为空）不走这里，
    由调用方跳过——预演没有真实 prompt，注入无从谈起。
    """
    from . import style as style_mod
    data = style_mod.load(project)
    if not data:
        raise ValueError(
            f"《{getattr(project, 'name', project)}》没有 style.json，"
            "无法注入人物锁定句：先跑 `run.bat style <剧> --template` 填好再跑 S3。")
    locks = data.get("character_lock") or {}
    if not isinstance(locks, dict) or not locks:
        raise ValueError(
            f"《{getattr(project, 'name', project)}》的 style.json 里没有 character_lock："
            "人物锁定句是每张图的必要成分，空着就出图会每镜换一张脸。先填好再跑 S3。")
    first = next(iter(locks.values()))
    lock = str(first or "").strip().rstrip(".")
    if not lock:
        raise ValueError(
            f"《{getattr(project, 'name', project)}》的 character_lock 第一条是空的："
            "先填好人物锁定句再跑 S3。")
    sentence = f"Character: {lock}."
    if sentence in prompt:
        return prompt
    suffix = _shot_suffix(project)
    stripped = prompt.rstrip()
    if suffix and stripped.endswith(suffix.strip()):
        return stripped[: -len(suffix.strip())].rstrip() + " " + sentence + " " + suffix.strip()
    return stripped + " " + sentence


def build_shots(project: Project, plan: dict, parsed: list[dict] | None) -> dict:
    """写定稿结构。LLM 只给 dalle_prompt / category / script_context；
    字幕、每镜时长、字幕时间轴一律用本地 plan 强制回填，保证音画对齐。

    final_prompt = dalle_prompt + 人物锁定句（程序强制注入，见 `_inject_character_lock`）
    + 风格后缀：LLM 已按规划在末尾拼了一字不差的强制后缀，本地再拼
    style_prefix/style_suffix 会盖掉那个「末尾」，所以不再拼；人物锁定句插在
    风格后缀之前。`dalle_prompt` 原始值不动，只改 `final_prompt`。
    """
    cfg = load_raw()
    img = cfg["image"]
    proj = cfg["project"]
    max_chars = cfg["video"]["subtitle_max_chars"]
    shots = []
    counts = {c: 0 for c in CATEGORIES}
    for i, seg in enumerate(plan["segments"], start=1):
        dur = plan["durations"][i - 1]
        item = parsed[i - 1] if parsed else None
        prompt = item["dalle_prompt"] if item else ""
        cat = item["category"] if item else ""
        # Phase A：有真实 prompt 的镜，final_prompt 强制注入人物锁定句；
        # dry-run 预演（parsed=None，prompt 为空）跳过注入。
        final_prompt = _inject_character_lock(project, prompt) if prompt.strip() else prompt
        if cat:
            counts[cat] += 1
        shots.append({
            "id": i,                       # 下游 images/draft 读这个
            "shot_id": i,                  # 规划 Schema 字段名
            "subtitle": seg,               # 本地原文强制回填
            "script_context": item["script_context"] if item else "",
            "category": cat,
            "dalle_prompt": prompt,        # 规划 Schema 字段名（原始值不动）
            "image_prompt": prompt,        # 旧名兼容
            "final_prompt": final_prompt,  # 出图实际用这个：dalle_prompt + 人物锁定句
            "duration_s": dur,             # 下游读这个
            "duration_seconds": dur,       # 规划 Schema 字段名（本地真值）
            "subtitle_lines": _subtitle_lines(plan, i - 1, dur, max_chars,
                                              bool(cfg["video"].get("subtitle_strip_punct", True))),
            # v1.1 导演字段（可选，老工程 / S3 预演 parsed=None 时全走默认值）
            "beat": (item or {}).get("beat") or "setup",
            "emphasis": int((item or {}).get("emphasis") or 0),
            "motion": (item or {}).get("motion") or "",
            "sfx": (item or {}).get("sfx") or "",
            "transition_next": (item or {}).get("transition_next") or "",
            "crop": (item or {}).get("crop") or "none",
            # 开头对准主体（2026-11-22）：本镜画面主体的 2–8 个汉字。
            # 必须在第一句原文里出现，`verify_board` / `_situation_plan` 靠它核对
            # 「听到主体时画面里有没有」。老工程没这个字段 → ""，复核时按没 anchor 处理。
            "anchor": (item or {}).get("anchor") or "",
            # 扫光：LLM 按 Prompt §4.5 的三类逐镜判定（窗光 / 时间天气转折 / 户外空镜）。
            # 老工程没这个字段 → False；下游 atmosphere 会按启发式回退，见 build_sweep。
            "sweep": _as_bool((item or {}).get("sweep")),
            # v1.2 画面尺度与光（2026-11-27）：category 说拍什么，shot_size 说拍多大，
            # 两者解耦；time_of_day / light_key 让「光跟着剧情的时间走」变成可校验的字段。
            # 老工程没有这三个键 → ""，下游不读，行为与 v1.1 完全一致。
            "shot_size": (item or {}).get("shot_size") or "",
            "time_of_day": (item or {}).get("time_of_day") or "",
            "light_key": (item or {}).get("light_key") or "",
        })
    board = {
        "version": "silver-radio-1",
        "project": project.name,
        "canvas": {"width": proj["canvas_width"], "height": proj["canvas_height"],
                   "fps": proj["fps"]},
        "total_duration_s": round(sum(plan["durations"]), 3),
        "total_shots": len(shots),
        "shot_count": len(shots),
        "category_counts": counts,
        "timing": {"mode": plan["mode"], "srt": plan["srt"],
                   **({"boundaries": plan["boundaries"]} if plan.get("boundaries") else {})},
        "image": {"model": img["model"], "size": img["size"], "quality": img["quality"]},
        "shots": shots,
    }
    assert abs(board["total_duration_s"] - plan["total_duration_s"]) < 0.002, \
        "镜时长加总与总时长不一致，这是 bug"
    return board


def build_prompt(project: Project) -> str:
    """取段 + 写 segments.json + 拼完整 Prompt。每次重拼，不用旧快照。

    两个硬前提，缺一个就停（不猜、不回落）：

    * 剧级 `style.json` —— 风格串的**唯一**来源，还要过 `ensure_ok` 的必填校验
      与「别跟上一部剧太像」的相似度闸；
    * `shots.profile` —— 题材档，给出镜数区间、分层配额与取段方式。
    """
    if not project.script.is_file():
        raise FileNotFoundError(
            f"缺 {project.script}：先完成 polish（三态落盘或 cp 原创模式）"
        )
    cfg = load_raw(project.name)
    prof = require_profile(project)
    from . import style as style_mod
    style_mod.ensure_ok(project, stage="shots")
    script = project.script.read_text(encoding="utf-8").strip()
    return _build_profile_prompt(project, script, prof, cfg)


def _mmss(sec: float) -> str:
    sec = max(0.0, float(sec or 0))
    return f"{int(sec // 60):02d}:{int(sec % 60):02d}"


def _script_with_timecodes(project: Project, script: str, step: float = 60.0) -> str:
    """给情境模式准备输入：全文，每 `step` 秒插一个〔分:秒〕标记。

    模型没有时钟，不给锚点就只能瞎猜"这段大概在第 40 分钟"。标在**原文位置**上，
    它才能说出"这一镜从 12:30 那句开始"。边界仍然靠 `locator` 精确落位。
    """
    if not project.voice_srt.is_file():
        return script
    try:
        cues = srt_mod.parse_srt(project.voice_srt)
        info = srt_mod.align_to_script(cues, script)
    except (FileNotFoundError, ValueError):
        return script
    if not cues:
        return script
    pos = srt_mod._zh_positions(script)
    marks: list[tuple[int, float]] = []
    t = step
    while t < float(info["end_s"]):
        cue = min(cues, key=lambda c: abs(c["start_s"] - t))
        zh = int(cue["zh_start"])
        if zh < len(pos):
            marks.append((pos[zh], cue["start_s"]))
        t += step
    out: list[str] = []
    last = 0
    for at, sec in marks:
        if at <= last:
            continue
        out.append(script[last:at])
        out.append(f"\n〔{_mmss(sec)}〕\n")
        last = at
    out.append(script[last:])
    return "".join(out)


def _category_mix_block(prof, n_ref: int, targets: dict) -> str:
    mix = prof.category_mix
    sem = prof.category_semantics or ""
    lines = [
        f"本片按 **{n_ref} 镜**折算，三类配比与条数如下（`category` 只能填这三个英文值之一）：",
        "",
        f"- `prop` {mix.get('prop', 0):.0%} → **{targets['prop']} 条**"
        "（手部与物证微距：让观众盯着一个东西看）",
        f"- `environment` {mix.get('environment', 0):.0%} → **{targets['environment']} 条**"
        "（环境/主观视角空镜：让观众成为他）",
        f"- `character_back` {mix.get('character_back', 0):.0%} → **{targets['character_back']} 条**"
        "（背影/过肩/侧影：绝对禁止正面脸部特写）",
        "",
    ]
    if sem:
        lines += ["本题材的三类具体拍什么（照这个感觉选，不要照抄句子）：", "", sem]
    return "\n".join(lines)


def _era_block(prof) -> str:
    if not prof.era_forbidden:
        return ""
    words = "、".join(prof.era_forbidden)
    return (
        "**时代考据**：本片的时间设定是固定的，下面这些物件/说法在那个年代**不可能出现**，"
        "画面里一律不许有：\n\n"
        f"{words}\n\n"
        "同一个意思请换成那个年代的说法与器物。本地会拿这份清单反扫提示词，"
        "命中会提醒你复核——不是拦住你，但那是穿帮，观众一眼看得出来。")


def _style_fields_block() -> str:
    """三个「画面尺度与光」字段的取值说明（2026-11-27）。

    枚举与配额都从本模块的常量生成，不写死在 `02_shots.base.md` 里：
    词表改了这里自动跟着改，不会出现「提示词说 60%、代码判 70%」那种漂移。
    """
    light_lines = []
    for key, temp in LIGHT_KEYS.items():
        meaning = {
            "cool_daylight": "清晨 / 阴天 / 冬日冷白日光",
            "neutral_daylight": "正午 / 没有方向感的日常自然光",
            "warm_afternoon": "下午斜射进来的暖光",
            "dusk_amber": "黄昏 / 日落前的橙红",
            "warm_lamp": "室内顶灯 / 台灯 / 灶火 / 电视光",
            "night_blue": "夜与凌晨：冷蓝底 + 单点暖灯（夜戏一律用它）",
            "flat_grey": "无方向灰光：雨天 / 楼道 / 地下室 / 医院走廊",
        }[key]
        light_lines.append(f"  - `{key}`（{temp}）：{meaning}")
    return "\n".join([
        "**为什么要这三个字段**：全片每一镜都用同一种暖黄柔光，观众看到第二十分钟就觉得"
        "「每张图都一个样」。这不是画风问题——画风必须统一，不然人物会换脸；"
        "该变的是**光**和**尺度**。三样各管一件事，逐镜都要给：",
        "",
        f"- `shot_size`（拍多大）：{' / '.join(f'`{x}`' for x in SHOT_SIZES)}。"
        "它和 `category`（拍什么）**互相独立**——`environment` 也可以是微距（一块霉斑、"
        "水槽里的一个碗），`prop` 也可以是全景（整张饭桌、整间厨房）。"
        "先定「观众该看多大一块」，再定拍什么；反过来就永远只有三种构图。",
        f"- `time_of_day`（什么时候）：{' / '.join(f'`{x}`' for x in TIMES_OF_DAY)}。"
        "按剧情推断，不是按画面亮度。`timeless` 只给闪回、室内无窗又不交代昼夜的镜，"
        "拿它偷懒会让光曲线整条断掉。",
        "- `light_key`（什么光）：**值本身带色温**，本地按它统计，所以只能从下面这七个里选：",
        *light_lines,
        "",
        "**光要跟着剧情走**（本地会查：其中 1–4 条超了会要你改，第 5 条只提示）：",
        f"1. 暖调（warm_afternoon / dusk_amber / warm_lamp）全片**不超过 "
        f"{WARM_SHARE_MAX:.0%}**。暖是重音：灶火前、除夕、和解那一场用；"
        "交代、赶路、僵持、夜谈用冷调或中性。",
        f"2. 全片至少 **{MIN_LIGHT_KINDS} 种**光调。一个故事从凌晨走到深夜、"
        "从屋里走到天台，光一直不变，就是「看着呆板」最直接的原因。",
        "3. 时段与光调不许打架：`night` 只配 `night_blue`（冷蓝底 + 一盏暖灯），"
        "清晨用 `cool_daylight`，`dusk_amber` 只属于黄昏。",
        f"4. 同一个 `shot_size` 不许连排 **{MAX_SAME_SIZE_RUN} 镜以上**："
        "四个特写连排、四张全景连排，观众会觉得镜头卡住了。"
        "换尺度最省事的办法是「退一步」——把一个手部特写拉成整间屋子，或反过来。",
        "",
        "**整片要有一条光曲线**，不是每镜各自选一个光就完事。把剧情当三段看：",
        "前段交代（冷调、中性偏多，日常的光）→ 中段推进（明暗交替，冲突进来时压暗）→ "
        "收段落点（走向团圆 / 和解 / 团聚的，暖调集中压在这里；走向失去 / 离别的，反而冷到底）。"
        "本地会对比前 1/3 与后 1/3 的暖调占比：**后段比前段冷 25 个百分点以上**会提示一句"
        "（收在悲处的故事可以不管，那正是它该有的样子）。",
        "",
        "**人物只有五种合法出场方式**（都不给正脸）：背影、侧面剪影、手部、局部"
        "（领口 / 鞋 / 袖口）、以及「人不在场但痕迹在」（空椅、晾着的衣服、还温着的碗）。"
        "全片只用一种，人物线就平了；按这一镜的情绪选一种，别每镜都写背影。",
        "",
        "**一条提示词里同一句话只写一遍**：不要把场景块复制两遍、也不要把「暖黄顶灯」"
        "在前半句和后半句各说一次。重复会让模型把注意力摊平，画面变成要素罗列。"
        "本地会自动删掉逐字重复的分句，但删完仍是「意思写了两遍」的那种只能靠你写对。",
    ])


def _anchor_block(project: Project, prof) -> str:
    """一致性锚点表。

    `hard` 的题材（跨场景反复出现同一批人和物）必须给锚点，否则 65 镜会"每镜一张脸"。
    剧自己的锚点表放在 `workspace/<剧>/prompts/anchors.md`（这属于**单剧内容**，
    不是题材参数，所以不进 profile）；没有就让模型自己先定下来再用。
    """
    own = project.prompts / "anchors.md"
    if own.is_file():
        return ("**本片的人物 / 场景 / 物证锚点表（逐字照用，不要改写）**：\n\n"
                + own.read_text(encoding="utf-8-sig").strip())
    if prof.anchor_table == "hard":
        return (
            "**先在心里定死三类锚点，再动笔**（不必输出，但每条提示词都要与它逐字一致）：\n\n"
            "- 人物：**第一行先写清这个人是城市老人还是农村老人**"
            "（依据文稿里的生活线索：小区／电梯／退休金／外卖＝城市，村／地／炕／赶集＝农村），"
            "再写衣着、发型、身形，用**同一串英文词**描述，不要每镜换说法；\n"
            "- 场景：主场景的门窗、墙面、光源方向固定下来；\n"
            "- 物证：贯穿全片的几件关键物件，名称与材质写法统一。\n\n"
            "本片镜数多、跨场景反复出现同一批人，锚点不一致会让观众觉得「换了个人」。")
    if prof.anchor_table == "soft":
        return ("**一致性**：同一人物/场景在不同镜里的英文描述要一致（同一件衣服、"
                "同一扇门、同一个光源方向），不要让模型每镜重新想象一遍。")
    return ""


def _batch_rule(prof, n_ref: int) -> str:
    """分批输出协议。镜数少、或配置明确不分批时不写这段，免得模型自作聪明分三次。"""
    bs = int(prof.batch_size or 0)
    if bs <= 0 or n_ref <= bs:
        return ("**一次输出完整 JSON**：所有分镜放在同一个 `shots` 数组里，"
                "不要中途停、不要分多次交付。")
    return (
        f"本片约 {n_ref} 条，一条 JSON 装不下。**按批输出，每批 {bs} 条**：\n\n"
        f"- 每批都是完整结构 `{{\"total_shots\": {n_ref}, \"batch\": \"1/3\", \"shots\": [...]}}`，"
        "字段一个都不能省；\n"
        "- 批与批之间不要复述已经出过的镜，也不要另起一个 `shots` 键；\n"
        "- `shot_id` **全局连续**，不要每批从 1 重数；\n"
        "- 分批只影响交付形式，不影响配额：`emphasis=2` 与音效的配额是**全片**的，"
        "不要每批都重算一遍。")


def _json_example(prof, n_ref: int, sample_duration: str) -> str:
    """输出格式示例。两种口径的字段**不一样**，示例必须跟着变。

    情境模式给 `duration_seconds` 示例会自相矛盾：一边说「本地按时间码算」，
    一边示例里让模型填一个数——模型就会照着填，然后那些数字全被丢弃。
    """
    common = {
        "category": "environment",
        "script_context": "这一段中文文案的简短摘要",
        "anchor": "本镜画面主体（2–8 个汉字，须原样出现在第一句原文里）",
        "dalle_prompt": "a complete English prompt describing only what the camera sees",
        "beat": "setup",
        "emphasis": 0,
        "motion": "pan_lr",
        "sfx": "",
        "transition_next": "叠化",
        "crop": "none",
        "sweep": False,
        "shot_size": "medium",
        "time_of_day": "afternoon",
        "light_key": "neutral_daylight",
    }
    if prof is not None and prof.is_situation:
        shot = {"shot_id": 1,
                "locator": "该镜第一句原文的前 10–16 个字（必须全文唯一）",
                "timecode_in": "12:30", **common}
    else:
        secs = float(sample_duration) if re.fullmatch(r"\d+(\.\d+)?", str(sample_duration)) else 15.2
        shot = {"shot_id": 1, "duration_seconds": secs, **common}
    body = json.dumps({"total_shots": n_ref, "shots": [shot]}, ensure_ascii=False, indent=2)
    note = ("\n\n情境切分**不要写 `duration_seconds`**（本地按时间码算），"
            "`locator` 必填、`timecode_in` 可给可不给。`anchor` 是这一镜的主体名，"
            "必须原样出现在 `locator` 那句里。"
            "`shot_size` / `time_of_day` / `light_key` **每一镜都要给**，"
            "只能填 §2.6 列出的英文值。"
            if prof is not None and prof.is_situation else
            "\n\n`anchor` 是这一镜的主体名（2–8 个汉字），必须出现在该段文案里。"
            "`shot_size` / `time_of_day` / `light_key` **每一镜都要给**，"
            "只能填 §2.6 列出的英文值。")
    return "```json\n" + body + "\n```" + note


def _style_block_for(project) -> str:
    """`{style_block}` 的实际内容：就是剧级风格串那一句（唯一来源）。

    与 `_shot_suffix` 必须同源——Prompt 里给模型看的风格描述，和出图时追加的
    尾巴是同一句，否则模型按 A 画、程序又追加 B，画面自相矛盾。
    """
    from . import style as style_mod
    return style_mod.suffix_of(style_mod.require(project))


def _build_profile_prompt(project: Project, script: str, prof, cfg: dict) -> str:
    """base（契约）+ profile（题材）→ 一份完整 Prompt。"""
    from . import annotate as ann_mod, catalog

    base_path = PROMPTS_DIR / shot_profile.BASE_NAME
    if not base_path.is_file():
        raise FileNotFoundError(
            f"缺契约层模板 {base_path}：没有它拼不出分镜 Prompt，先把文件补回来")
    template = base_path.read_text(encoding="utf-8")

    if prof.is_situation:
        lo, hi = prof.shot_range
        n_ref = int(round((lo + hi) / 2))
        n_actual, source = n_ref, "situation"
        plan = None
        # 不写 segments.json：情境切分的段要等模型给出边界才存在。
        # 这里若写一份空的，会把上一次的真段覆盖掉（2026-11-22 实际发生过：
        # 楼下的车 65 段被清成 count=0）。
    else:
        n_actual, source = _shot_count(project)
        plan = _plan(project, script, n_actual)
        _write_segments(project, plan)
        n_ref = n_actual

    targets = _category_targets(n_ref, prof.category_mix)
    minutes = (round(plan["total_duration_s"] / 60, 3) if plan
               else round(_duration_s(project, script) / 60, 3))
    n_climax = max(1, int(round(n_ref * ann_mod.CLIMAX_RATIO)))
    n_heavy = max(1, int(round(n_ref * ann_mod.HEAVY_RATIO)))
    n_sfx = ann_mod.sfx_quota(len(re.findall(r"[\u4e00-\u9fff]", script)), n_ref)

    if prof.is_situation:
        lo, hi = prof.shot_range
        count_rule = (
            f"本片配音实测 **{minutes:g} 分钟**。镜数由你**按内容**定，落在 **{lo}–{hi}** 镜之间，"
            f"（下面所有配额按 {n_ref} 镜折算）。不要按分钟数推算，也不要按固定秒数平均切。")
        cut_rule = (
            f"文稿**没有**预先切段：全文附在文末，每 60 秒处标了一个〔分:秒〕供你定位。\n"
            "你要按「时空情境 + 情感物证」自己切。合格切点只有四种：\n\n"
            "1. **空间转移**——人物从一处到另一处，或镜头换到另一个空间；\n"
            "2. **物证聚焦**——叙事从「发生了什么」转到「某件东西上」（一双手、一张纸、一道门框）；\n"
            "3. **心理停顿**——一段情绪讲完，下一段要起新的势。\n"
            "4. **新主体登场**——一个新的人／新场所／新物件第一次成为画面焦点。\n\n"
            "**第 4 类是硬要求，不是选择题**：判据是「这个主体在镜头里换没换」。\n"
            "- 旁白「我报了警。警察查完车牌说……」，从车的图切到警察，切点落在「警察查完车牌」这一句；\n"
            "- 旁白「我在楼下碰上老马……他在院门口支了个修车摊」，切点落在「我在楼下碰上老马」，"
            "这一镜的图就是院门口的修车摊，不是继续挂着那辆车。\n"
            "- 只在一句话里被提到、不是画面焦点的次要人物（如「小刘走的时候把我拉到一边」），"
            "可以画进同一张图的背景，不必单开一镜；**但凡它连续动作、成了这一段的主角，就必须切**。\n\n"
            "**切点必须落在「首次点名该主体的那一句」上**——`locator` 就是这一句。\n"
            "**结尾不要求精确**：主体退场、话题收束、讲到别的事都可以拖到镜末，不必再切；"
            "只有新主体登场才必须切。\n\n"
            "**不要按秒数平均切**，也不要为了凑数把两个情境并成一镜。\n"
            f"每镜必须给 `locator`：该镜**第一句原文的前 10–16 个字**，必须在全文里唯一。\n"
            "（本地拿它定位边界；找不到或找到多处，整批退回。`timecode_in` 可给可不给，"
            "只作辅助。）\n"
            "每镜还必须给 `anchor`：本镜画面主体的 2–8 个汉字，**必须原样出现在 `locator` 那句里**。\n"
            "本地拿它核对「开头有没有对准主体」——第一句里没有它，这一镜就算开头不准。\n"
            "**`anchor` 不许写代词或泛称**（他们 / 那个 / 事情 / 东西）：这类词必然出现在句子里，"
            "校验永远通过，但出图时画师不知道要画谁。第一句讲的是声音、气味、心情、时间跳转时，"
            "取它在画面上的痕迹（楼上咚的一声 → `二楼窗户`，一股霉味 → `墙角霉斑`）。\n"
            "**同一个人全片只用一个写法**，别这镜叫「老周」那镜叫「周长顺」——换了词就换了张脸。")
        timing_note = ("各镜时长由时间码本地算出来，**不要写 `duration_seconds`**；"
                       "写了我也不会采信。")
        sample_duration = "由情境定（通常 60–80 秒）"
        duration_hint = ("本片按情境切分，单镜通常 60–80 秒。复合构图的触发条件是"
                         "「这一镜超过 15 秒且 beat 属于 tension/reveal」——本片几乎每镜都满足，"
                         "所以**只有真正需要景别跃迁的镜**才写 crop，不要全片都写。")
        input_block = ("【全文如下。每 60 秒处标了〔分:秒〕，只用来帮你定位，"
                       "不要写进输出。请按上面规则切分并输出纯净 JSON】\n\n"
                       + _script_with_timecodes(project, script))
    else:
        count_rule = (
            f"本片配音实测 **{minutes:g} 分钟**，镜头数必须严格等于 **{n_actual}** 个"
            "（由程序按「配音实测秒 / 60 × shots_per_minute」算好，"
            "**不要按分钟数自行推算**，也不要按任何固定倍数反推）。")
        cut_rule = (
            f"文稿已由程序按配音真实时间轴切好 **{n_actual} 段**，逐段附在文末。\n"
            "**不要自行重新切段、不要合并或增删段落**；输出必须恰好 "
            f"{n_actual} 条，与输入段一一对应。")
        timing_note = _timing_note(plan, source)
        sample_duration = str(round(plan["durations"][0], 3))
        duration_hint = (f"本片 {n_actual} 镜，单镜时长长短不一（首镜约 {sample_duration} 秒）。"
                         "复合构图只对 `duration_seconds > 15` 且 `beat ∈ {tension, reveal}` "
                         "的镜生效，不是全片硬规。")
        entries = []
        cursor = 0.0
        for i, seg in enumerate(plan["segments"], start=1):
            dur = plan["durations"][i - 1]
            entry = {"shot_id": i, "script_context": seg, "duration_seconds": dur}
            if plan["mode"] == "srt":
                entry.update({"start_s": round(cursor, 3), "end_s": round(cursor + dur, 3)})
            entries.append(json.dumps(entry, ensure_ascii=False))
            cursor += dur
        input_block = (f"【程序已按配音时间轴切好的 {n_actual} 段文稿如下，"
                       "请直接输出上述纯净 JSON，不要有任何多余文字】：\n\n"
                       + "\n".join(entries))

    visual_ref = (f"你是一位擅长「{prof.visual_ref}」的电影分镜师。" if prof.visual_ref
                  else "你是一位电影分镜师。")

    text = (template
            .replace("{visual_ref}", visual_ref)
            .replace("{profile_label}", prof.label)
            .replace("{profile_name}", prof.name)
            .replace("{cut_name}", prof.cut_granularity)
            .replace("{shot_count}", str(n_actual))
            .replace("{n_ref}", str(n_ref))
            .replace("{shot_range}", f"{prof.shot_range[0]}–{prof.shot_range[1]}"
                     if prof.shot_range else str(n_actual))
            .replace("{duration_minutes}", f"{minutes:g}")
            .replace("{n_prop}", str(targets["prop"]))
            .replace("{n_env}", str(targets["environment"]))
            .replace("{n_char}", str(targets["character_back"]))
            .replace("{sample_duration}", sample_duration)
            .replace("{count_rule}", count_rule)
            .replace("{cut_rule}", cut_rule)
            .replace("{timing_note}", timing_note)
            .replace("{category_mix_block}", _category_mix_block(prof, n_ref, targets))
            .replace("{category_semantics}", prof.category_semantics)
            .replace("{era_block}", _era_block(prof))
            .replace("{casting_block}", casting.CASTING_BLOCK)
            .replace("{style_fields_block}", _style_fields_block())
            .replace("{anchor_block}", _anchor_block(project, prof))
            .replace("{style_block}", _style_block_for(project))
            .replace("{duration_hint}", duration_hint)
            .replace("{batch_rule}", _batch_rule(prof, n_ref))
            .replace("{json_example}", _json_example(prof, n_ref, sample_duration))
            .replace("{input_block}", input_block)
            .replace("{n_climax}", str(n_climax))
            .replace("{n_heavy}", str(n_heavy))
            .replace("{n_sfx}", str(n_sfx))
            .replace("{motion_pool}", ann_mod._motion_pool())
            .replace("{sfx_pool}", ann_mod._sfx_pool())
            .replace("{transition_pool}",
                     catalog.transition_pool(ann_mod._tr_pool() or None))
            .replace("{crop_pool}", CROP_POOL_TEXT))
    left = sorted(set(re.findall(r"\{[a-z_]+\}", text)))
    if left:
        raise ValueError(f"契约层模板还有未替换的占位符：{left}"
                         f"（{prof.name} profile 可能少给了一个字段）")
    return text


def _timing_note(plan: dict, source: str = "voice") -> str:
    lines: list[str] = []
    if plan["mode"] != "srt":
        lines.append("本片没有导入剪映字幕，每段只给 `shot_id` / `script_context` / "
                     "`duration_seconds`；按文字内容选一个最有代表性的静态瞬间即可。")
    else:
        lines.append("本片已导入剪映字幕，每段**额外**带 `start_s` / `end_s`（全片绝对秒）。"
                     "这两个字段只供你判断节奏、**不要写进输出 JSON**；"
                     "`duration_seconds` 必须按输入原样写进输出。")
        lines.append("- 停留时间长的镜（例如 20 秒以上）选有纵深、耐看的静态构图"
                     "（环境全貌、人物与空间关系、可长时间端详的光线），避免一晃而过的动作；")
        lines.append("- 停留时间短的镜取更聚焦的瞬间（一个神态、一个手部特写）；")
        lines.append("- 每段边界都落在配音的一句完整话结束处，画面要能接住这一句的落点。")
    if source == "fallback":
        lines.append("⚠️ 本片还没有实测配音时长，镜数暂用配置兜底值；"
                     "建议先跑 S2 配音再重新拼 Prompt。")
    if plan["warning"]:
        lines.append("⚠️ " + plan["warning"])
    return "\n".join(lines)


def finalize(project: Project, raw: str, *, force: bool = False) -> dict:
    """校验 LLM 原文 → 本地强制回填字幕/时长 → 写定稿 shots.json → 标记状态。

    **时间轴口径**（由 profile 的 `cut_granularity` 决定）：

    - `timeline`：镜数由配音时长算好，`_plan` 按 n 段切，LLM 的
      `duration_seconds` 只做一致性对照（本地强制回填）。
    - `situation`：镜数由模型定，边界由模型给的 `locator` / 时间码决定，
      `_situation_plan` 把边界落成 cue 组，再走同一套 `build_shots`。
    """
    cfg = load_raw(project.name)
    prof = require_profile(project)
    script = project.script.read_text(encoding="utf-8").strip()
    suffix = _shot_suffix(project)
    print(f"风格串：{suffix[:70]}…")
    pools = _director_pools(cfg)
    mix = prof.category_mix
    extra: list[str] = []

    if prof.is_situation:
        data, merged_warn = merge_batches(raw)
        parsed, warnings = parse_llm_shots(
            raw, None, durations=None, suffix=suffix, pools=pools,
            mix=mix, shot_range=prof.shot_range, data=data)
        plan = _situation_plan(project, script, parsed, prof)
        _write_segments(project, plan)
        extra.extend(merged_warn)
        n, source = len(parsed), "situation"
    else:
        n, source = _shot_count(project)
        plan = _plan(project, script, n)
        _write_segments(project, plan)
        parsed, warnings = parse_llm_shots(
            raw, n, durations=plan["durations"], suffix=suffix, pools=pools, mix=mix)

    board = build_shots(project, plan, parsed)
    # Phase A 硬拦（2026-11-30）：超长镜与光/景别分布不再只 warn。
    # 1) 单镜超过 profile 上限（银发主线 45 秒）：时长来自字幕 cue，程序不改边界，
    #    但拒绝落盘——想放长镜先改题材 profile 的 max_shot_s。
    _lo_s, _hi_s = _shot_limits(prof)
    _long = [(int(s.get("id") or s.get("shot_id") or 0),
              float(s.get("duration_s") or 0)) for s in board["shots"]
             if float(s.get("duration_s") or 0) > _hi_s]
    if _long:
        _show = "、".join(f"{i:03d}({d:.0f}s)" for i, d in _long[:8]) \
            + ("…" if len(_long) > 8 else "")
        raise ValueError(
            f"{len(_long)} 镜长于 { _hi_s:g} 秒（{_show}），上限 {_hi_s:g} 秒："
            "一张图挂太久会像 PPT，直接杀留存。把该镜拆成两个情境，"
            "或先改题材 profile 的 max_shot_s 再重跑。")
    # 2) 光与景别分布：暖调占比 / 光调种类 / 时段与光调打架 / 景别连排。
    _blocking = style_audit_blocking(board["shots"])
    if _blocking:
        raise ValueError(
            "分镜光与景别分布没过硬检查：\n  - " + "\n  - ".join(_blocking))
    # 标注内嵌在 shots.json 里，build_shots 只写固定键集会把它冲掉。
    # 先读旧版把 emphasis_final / annotation 元信息搬回来（否则重跑一次 S3 落盘，
    # 手改过的强度与削峰结果全丢；2026-11-18 实际发生过：山村 11:56 重落后标注退回 legacy）。
    old_board: dict = {}
    if project.shots.is_file():
        try:
            old_board = json.loads(project.shots.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old_board = {}
    _carry_annotation(old_board, board)
    project.shots.write_text(
        json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    project.mark("shots", count=n, shot_source=source,
                 duration_s=board["total_duration_s"],
                 has_prompts=True, mode="agent", force=force,
                 timing_mode=plan["mode"], category_counts=board["category_counts"],
                 profile=prof.name)

    # v1.1：导演字段已经随 shots.json 落盘，S5 不再需要第二次LLM 标注。
    # from_shots 遵守「annotations.json 已存在则不覆盖」，保护人手改过的数字。
    from . import annotate as ann_mod
    director = ann_mod.from_shots(project)
    # note / warning 分开：前者是「程序干了什么」的说明，每次都有，不是问题；
    # 后者才需要人看一眼。合在一个字段里会让每次落盘都挂 ⚠（同 annotate.finalize）。
    note = ("字幕与每镜时长均由本地原文 / 配音时间轴强制回填，"
            "LLM 的 script_context 只作摘要参考；"
            "导演字段已随本次落盘自动生成标注，S5 不必再三态落盘一次")
    warn: list[str] = list(extra)
    if source == "fallback":
        warn.append("未检测到实测配音时长，镜数用了配置兜底值；建议先跑 S2")
    warn.extend(warnings)
    if prof is not None:
        hits = shot_profile.scan_era(
            prof, [(f"镜 {int(s['id']):03d}", s.get("dalle_prompt") or "")
                   for s in board["shots"]])
        if hits:
            detail = "；".join(f"{w} 含 {words}" for w, words in hits[:8])
            warn.append(
                f"{len(hits)} 镜提示词里出现了《{prof.label}》不该有的物件：{detail}"
                + ("…" if len(hits) > 8 else "")
                + "。可能是在写「以今人视角回望」的引子，确认无误可忽略；"
                  "若确是穿帮，改词重出那几镜（改词不花钱）")
    if plan["warning"] and plan["warning"] not in warn:
        warn.append(plan["warning"])
    return {"count": n, "shot_source": source,
            "duration_s": board["total_duration_s"],
            "has_prompts": True, "timing_mode": plan["mode"],
            "profile": (prof.name if prof is not None else ""),
            "srt": plan["srt"], "shots": str(project.shots),
            "category_counts": board["category_counts"],
            "director_annotations": director,
            "note": note, "warning": "\n".join(warn)}


def _carry_annotation(old_board: dict, new_board: dict) -> None:
    """把上一版 shots.json 里的标注搬回重建出来的 board。

    标注内嵌在 shots.json 之后（2026-11-18），`build_shots` 只写固定键集，会把
    `emphasis_final` / `annotation_clipped` / 顶层 `annotation` 元信息全丢掉。
    retime 只重算字幕与时长、导演字段一字未动，所以标注必须原样搬回来——
    否则点一次「按新字幕重算时间轴」，削过配额的强度（和手改过的值）就没了。
    """
    from .annotate import FIELD_CLIPPED, FIELD_EMPH_FINAL, KEY_META

    old = {int(s.get("id")): s for s in (old_board.get("shots") or [])
           if s.get("id") is not None}
    for s in new_board.get("shots") or []:
        o = old.get(int(s.get("id")))
        if not o:
            continue
        if FIELD_EMPH_FINAL in o:
            s[FIELD_EMPH_FINAL] = o[FIELD_EMPH_FINAL]
        if o.get(FIELD_CLIPPED):
            s[FIELD_CLIPPED] = True
    if KEY_META in old_board:
        new_board[KEY_META] = old_board[KEY_META]


def verify_board(project: Project, board: dict | None = None, prof=None) -> dict:
    """复核一份**已定稿**的分镜板是否满足契约（只读，不改任何文件）。

    用途有两个：① 换计时口径后确认老板没被放坏（把《楼下的车》65 镜重新过一遍）；
    ② 给人一个「不重跑 S3 也能查出问题」的入口（`shots <名> --verify`）。

    查的是与 `_situation_plan` / `parse_llm_shots` 同一套硬约束：
    镜数区间、时长加总、文案覆盖不重不漏、单镜过碎、分层比例。返回
    `{ok, problems[], warnings[], ...}`；`ok=False` 表示这份板按现行契约不成立。
    """
    prof = prof or active_profile()
    if board is None:
        if not project.shots.is_file():
            raise FileNotFoundError(f"还没有 {project.shots}")
        board = json.loads(project.shots.read_text(encoding="utf-8"))
    shots = board.get("shots") or []
    script = project.script.read_text(encoding="utf-8").strip()
    problems: list[str] = []
    warns: list[str] = []

    n = len(shots)
    if prof is not None and prof.shot_range:
        lo, hi = prof.shot_range
        if not (lo <= n <= hi):
            problems.append(f"镜数 {n} 不在 profile 声明的 {lo}–{hi} 内")
    timing = (board.get("timing") or {}).get("mode", "srt")
    if timing == "situation" and prof is None:
        warns.append("这份板是 situation 时间轴，但当前配置没指定 profile："
                     "镜数/边界口径无从核对")

    joined = "".join(str(s.get("subtitle") or "") for s in shots)
    # 只比汉字：标点、换行、markdown 星号这些差异不该算「漏字」。
    # 这与 `srt.align_to_script` 的口径一致（它也只比中文字符），不另立一把尺子。
    joined_n, script_n = dedup.norm(joined), dedup.norm(script)
    if joined_n != script_n:
        k = next((i for i, (a, b) in enumerate(zip(joined_n, script_n)) if a != b),
                 min(len(joined_n), len(script_n)))
        problems.append(
            f"各镜 subtitle 拼不回 script.txt（汉字第 {k} 位起不同："
            f"分镜「{joined_n[k:k + 12]}」/ 文稿「{script_n[k:k + 12]}」；"
            f"共 {len(joined_n)} vs {len(script_n)} 字）")

    total = sum(float(s.get("duration_s") or 0) for s in shots)
    board_total = float(board.get("total_duration_s") or 0)
    if board_total and abs(total - board_total) > 0.01:
        problems.append(f"各镜时长加总 {total:.3f}s 与 total_duration_s {board_total:.3f}s 不一致")

    voice = project.state().get("voice", {}) or {}
    real = float(voice.get("duration_s") or 0) if voice.get("has_audio") else 0.0
    if real and abs(total - real) > max(1.0, real * 0.005):
        problems.append(f"各镜时长加总 {total:.1f}s 与配音实测 {real:.1f}s 相差 "
                        f"{abs(total - real):.1f}s，成片会有长段静默或多截")

    lo_s, hi_s = _shot_limits(prof)
    short = [int(s.get("id") or s.get("shot_id") or 0)
             for s in shots if float(s.get("duration_s") or 0) < lo_s]
    # 只对 situation 板提这条：timeline 口径本来就是 15 秒一图（shots_per_minute=4.0），
    # 大批镜落在 14.x 秒是设计如此，不是"切碎了"。
    if short and timing == "situation":
        warns.append(f"{len(short)} 镜短于 {lo_s:g} 秒（镜号 "
                     + "、".join(f"{x:03d}" for x in short[:10])
                     + ("…" if len(short) > 10 else "") + "）")

    # 长镜上限。Phase A（2026-11-30）改成硬拦：时长来自字幕 cue，程序不改边界，
    # 但超长镜直接判这份板不成立——想放长镜先改题材 profile 的 max_shot_s。
    long_ = [(int(s.get("id") or s.get("shot_id") or 0),
              float(s.get("duration_s") or 0)) for s in shots
             if float(s.get("duration_s") or 0) > hi_s]
    if long_:
        show = "、".join(f"{x:03d}({d:.0f}s)" for x, d in long_[:8]) \
            + ("…" if len(long_) > 8 else "")
        problems.append(f"{len(long_)} 镜长于 {hi_s:g} 秒（{show}）：一图挂太久会像 PPT，"
                        "把该镜拆成两个情境，或先改题材 profile 的 max_shot_s")

    # 开头对准主体（2026-11-22 用户口径）：「一张图结尾可以不准确，但开头一定要准确」。
    # 只查 anchor 在不在第一句，不查中段也不查结尾——这是能机器判的那一半；
    # 另一半（中段是否跨主体登场）要靠 Prompt §1.1 第 4 类切点 + 人工抽查。
    anchored = sum(1 for s in shots if str(s.get("anchor") or "").strip())
    if anchored:
        miss = anchor_miss(shots)
        if miss:
            show = "、".join(f"{sid:03d}({a})" for sid, a, _ in miss[:8]) \
                + ("…" if len(miss) > 8 else "")
            problems.append(
                f"{len(miss)} 镜的 anchor 不在第一句里（{show}）：开头那张图对不上旁白。"
                "把该镜边界挪到「首次点名这个主体」的那一句，或把 anchor 换成第一句里真有的主体")
        # 「在不在第一句」只是及格线：代词当主体、全片填同一个词、相邻两镜同主体，
        # 都能让上一条全票通过而画面照样错。三条由 anchor_audit 单独查。
        a_problems, a_warns = anchor_audit(shots)
        problems.extend(a_problems)
        warns.extend(a_warns)
        rest = len(shots) - anchored
        if rest:
            warns.append(f"{rest} 镜没有 anchor（老板没这个字段）：这些镜无法核对开头，"
                         "只能人工看图")

    # 提示词体检：背影镜画成空镜、同类画面连排。与 anchor 无关，单列。
    warns.extend(prompt_audit(shots))
    # 光与景别的分布体检（2026-11-27）。老批次没有这三个字段时它返回空，不拿新规矩骂旧稿。
    # Phase A：前四条判据是硬拦，进 problems；第 5、6 条软提示仍进 warnings。
    _blocking = style_audit_blocking(shots)
    problems.extend(_blocking)
    warns.extend(w for w in style_audit(shots) if w not in _blocking)

    counts = {c: 0 for c in CATEGORIES}
    for s in shots:
        c = s.get("category")
        if c in counts:
            counts[c] += 1
        else:
            problems.append(f"镜 {s.get('id')} 的 category={c!r} 不在 {CATEGORIES}")
    mix = prof.category_mix if prof is not None else None
    targets = _category_targets(n, mix)
    tol = max(1, int(round(n * 0.05))) if (prof is not None and prof.shot_range) else 1
    for c in CATEGORIES:
        if abs(counts[c] - targets[c]) > tol:
            problems.append(f"{c} 实际 {counts[c]} 条、目标 {targets[c]}±{tol}")

    missing = [int(s.get("id") or 0) for s in shots if not (s.get("dalle_prompt") or "").strip()]
    if missing:
        problems.append(f"{len(missing)} 镜没有 dalle_prompt（镜号 "
                        + "、".join(f"{x:03d}" for x in missing[:8]) + "）")

    return {
        "ok": not problems,
        "shots": n,
        "timing_mode": timing,
        "profile": (prof.name if prof is not None else ""),
        "duration_s": round(total, 3),
        "voice_duration_s": real,
        "category_counts": counts,
        "category_targets": targets,
        "problems": problems,
        "warnings": warns,
    }


def retime(project: Project, *, dry_run: bool = False) -> dict:
    """按当前 voice.srt 重算每镜时长 / 字幕行，提示词与分类一个不动。

    为什么这件事不需要 LLM：S3 里「哪些内容归哪一镜」是文稿切的（`_plan` 按
    cue 组取段），「每镜多长、字幕什么时候上」全是本地算的，LLM 只负责
    dalle_prompt / category / script_context 三样。所以换了配音或重算了对轴
    之后，把已有 shots.json 的文本字段原样喂回 `build_shots()`、套上新 plan，
    就等价于「不花 LLM 再跑一次 finalize」—— 不必把几百条分镜重新粘一遍，
    已出的图也一张不废（图按 id 命名，id 不变）。

    拒绝条件：shots.json 的各镜 subtitle 与 script.txt 差得太多（超过
    `srt.text_edits` 的容差 `max(6, 总字数 × 0.4%)`）。那说明文稿被重写了，
    提示词对着一份已经不存在的中文，图和字幕必然错位 —— 必须真走一次 S3。
    只差几个字（事后修正一句病句）不再拒绝：subtitle 本来就要被 plan 全量
    覆盖，按新稿重填就行，返回值里的 `text_repaired` / `text_diff` 会留痕。

    会顺手把 draft 标成未完成：它的时长是按旧时间轴渲染的。
    """
    if not project.shots.is_file():
        raise FileNotFoundError("还没有 shots.json：S3 得先真跑一次，之后再重算才有意义")
    old = json.loads(project.shots.read_text(encoding="utf-8"))
    shots = old.get("shots") or []
    if not shots:
        raise ValueError("shots.json 里没有分镜")

    # 情境切分板**禁止**等分重算：`_plan` → `group_cues(cues, n)` 会把模型按内容定的
    # 边界全部抹平（实测 63–78 秒不等 → 全变 71.2 秒），字幕跟着整体平移。
    # 图不换、提示词不换，但图和字错位，全程没有任何报错——这是最坏的一类错。
    timing = (old.get("timing") or {}).get("mode") \
        or (project.state().get("shots") or {}).get("timing_mode")
    if timing == "situation":
        raise ValueError(
            "这份 shots.json 是**情境切分**板：边界是按内容定的，不能等分重算。\n"
            "  · 换了配音/字幕 → 重跑 S3（把 raw/02_shots.json 再 check 一遍即可，不花钱）；\n"
            "  · 只是文稿改了几个字 → 先 `py -m silver_radio srt <剧名> --fix-text`，"
            "再重跑 S3。\n"
            "  （如果你确实想改成按镜数等分，那是换了一套时间轴口径，应该重新出分镜。）")

    n = len(shots)
    script = project.script.read_text(encoding="utf-8").strip()

    joined = "".join(str(s.get("subtitle") or "") for s in shots)
    repair: dict = {}
    if joined != script:
        # 文稿事后只改了几个字（典型是修正「娘家姓小红」这类病句）时不该逼人
        # 重走一次 S3——各镜 subtitle 反正会被下面的 plan 全量覆盖，差异只要
        # 在容差内（`srt.text_edits`，与修 voice.srt 同一套判据）就放过。
        ti = srt_mod.text_edits(joined, script)
        if not ti["ok"]:
            k = next((i for i, (a, b) in enumerate(zip(joined, script)) if a != b),
                     min(len(joined), len(script)))
            raise ValueError(
                f"shots.json 的文字拼不回 script.txt（第 {k} 字起不同："
                f"分镜作「{joined[k:k + 12]}」/ 文稿作「{script[k:k + 12]}」；"
                f"差 {ti['edits']} 字，上限 {ti['limit']} 字）——"
                " 文稿改得太多，分镜已过期，只能重新走一次 S3，重算时间轴没用")
        repair = ti

    plan = _plan(project, script, n)
    parsed: list[dict] = []
    blank: list[int] = []
    for s in shots:
        prompt = str(s.get("dalle_prompt") or s.get("final_prompt")
                     or s.get("image_prompt") or "")
        if not prompt.strip():
            blank.append(int(s.get("id") or s.get("shot_id") or 0))
        parsed.append({
            "dalle_prompt": prompt,
            "category": str(s.get("category") or ""),
            "script_context": str(s.get("script_context") or ""),
            "beat": s.get("beat") or "setup",
            "emphasis": s.get("emphasis") or 0,
            "motion": s.get("motion") or "",
            "sfx": s.get("sfx") or "",
            "transition_next": s.get("transition_next") or "",
            "crop": s.get("crop") or "none",
            # 扫光是 S3 判定的，retime 只换时间轴，判定结果必须原样带着，
            # 否则点一次「按新字幕重算时间轴」全片扫光就没了（2026-11-18）。
            "sweep": bool(s.get("sweep")),
        })
    board = build_shots(project, plan, parsed)
    _carry_annotation(old, board)

    old_dur = [float(s.get("duration_s") or 0) for s in shots]
    new_dur = [float(s["duration_s"]) for s in board["shots"]]
    deltas = [round(b - a, 3) for a, b in zip(old_dur, new_dur)]
    moved = [i + 1 for i, d in enumerate(deltas) if abs(d) > 0.05]
    text_changed = [i + 1 for i, (a, b) in enumerate(
        zip((str(s.get("subtitle") or "") for s in shots),
            (s["subtitle"] for s in board["shots"]))) if a != b]
    res = {
        "shots": n,
        "timing_mode": plan["mode"],
        "duration_s": board["total_duration_s"],
        "old_duration_s": round(sum(old_dur), 3),
        "max_shift_s": round(max((abs(d) for d in deltas), default=0.0), 3),
        "moved": len(moved),
        "text_changed": len(text_changed),
        "srt": plan["srt"],
        "dry_run": dry_run,
        "warning": plan["warning"],
        # 文稿事后改过、差异在容差内 → 各镜 subtitle 已按新稿重填，留痕给界面用
        "text_repaired": bool(repair and not repair.get("same")),
        "text_edits": int(repair.get("edits") or 0),
        "text_diff": list(repair.get("diff") or []),
    }
    if blank:
        # 只有预演过的 shots.json（分镜 Prompt 跑过 dry-run、还没粘 LLM 返回）
        # 才会空提示词；在这种壳子上重算时间轴等于把壳子继续当真定稿用。
        res["warning"] = (res["warning"] + "；" if res["warning"] else "") + (
            f"{len(blank)} 镜没有 dalle_prompt（镜号 {blank[:8]}{'…' if len(blank) > 8 else ''}）"
            "：这份 shots.json 可能是预演壳子，先回 S3 粘一次 LLM 返回再重算")
    if dry_run:
        return res

    _write_segments(project, plan)
    write_if_changed(project.shots,
                     json.dumps(board, ensure_ascii=False, indent=2))

    info = dict(project.state().get("shots") or {})
    info.update({"count": n,
                 "duration_s": board["total_duration_s"],
                 "has_prompts": True, "timing_mode": plan["mode"],
                 "category_counts": board["category_counts"],
                 "retimed": True})
    project.set_status("shots", "done", **info)
    stale = [k for k in ("draft",) if project.stage_status(k) == "done"]
    for k in stale:
        project.unmark(k, reason="时间轴重算过，旧产物的时长是上一版字幕的时刻")
    res["stale"] = stale
    return res


def _write_preview_board(project: Project) -> None:
    """dry-run 也要写结构产物，让下游 images/draft 能把全链路预演完。

    只做本地确定性计算（取段 + 时长），不含任何 LLM 内容、不花钱。

    **但绝不覆盖已定稿**：`build_shots(project, plan, None)` 会把 script_context /
    category / dalle_prompt 全写成空串。之前无条件覆盖，导致跑一次 S3 预演就把
    LLM 定稿冲成空壳 —— S5 标注拿到 54 行空清单、只能瞎猜（2026-11-14 查到的现场：
    `script_context` 54/54 为空、`_dry_run: true`）。有真定稿时直接返回，
    下游拿真定稿预演本来就更准。
    """
    if project.shots.is_file():
        try:
            old = json.loads(project.shots.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            old = {}
        if not old.get("_dry_run") and old.get("_has_prompts") is not False:
            return
    n, _ = _shot_count(project)
    script = project.script.read_text(encoding="utf-8").strip()
    plan = _plan(project, script, n)
    _write_segments(project, plan)
    board = build_shots(project, plan, None)
    board["_dry_run"] = True
    board["_has_prompts"] = False
    project.shots.write_text(
        json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def run(project: Project, *, dry_run: bool = False, force: bool = False) -> dict:
    cfg = load_raw()
    mode = cfg["llm"].get("mode", "agent")

    if mode not in ("api", "cli"):
        res = llmstage.drive(
            project, "shots",
            build_prompt=lambda: build_prompt(project),
            has_final=project.shots.is_file(),
            dry_run=dry_run, force=force,
        )
        if dry_run:
            _write_preview_board(project)
            res["shots"] = str(project.shots)
        return res

    # api / cli：直接调 OpenAI 兼容通道，原文同样落盘存档，走同一套校验与定稿。
    prompt = build_prompt(project)
    project.save_prompt("shots", prompt)
    if dry_run:
        _write_preview_board(project)
        return {"mode": mode, "model": cfg["llm"]["shots"]["model"], "dry_run": True,
                "prompt": str(project.prompt_path("shots")),
                "shots": str(project.shots)}
    p = cfg["llm"]["shots"]
    raw = chat_completion(
        base_url=p["base_url"], api_key=p["api_key"], model=p["model"],
        messages=[{"role": "user", "content": prompt}],
        temperature=p.get("temperature", 0.4),
        max_tokens=p.get("max_tokens", 16000),
        timeout_s=p.get("timeout_s", 600),
    )
    project.save_raw("shots", raw)
    return {"mode": mode, **finalize(project, raw, force=force),
            "raw": str(project.raw_path("shots"))}
