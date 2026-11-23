"""S6-a 剪辑决策：把 shots.json 变成一份「怎么剪」的计划书（edit_plan.json）。

这一层只做**决策**，不碰剪映库、不写任何草稿：
  · 每张图分几段、每段什么运镜（关键帧起止值）
  · 相邻段之间挂什么转场、挂多久（以及叠化要补偿多少时长）
  · 标注音效（21 条里挑一条）在哪些时间点响、多大声；浮尘/扫光各挂在哪
下游 tools/draft_exporter.py 只负责把这份计划「照抄」进剪映草稿，不再做判断。
好处：计划是纯 JSON，可 diff、可手改、可脱库验收。

## 一、时间轴口径（最重要）

配音时长是唯一基准（state.voice.duration_s）。成片总长必须等于它，
否则画面/字幕/音效全部错位。

转场分两类（`assets/catalog/transitions.json` 有全部 453 条的 `overlap` 标记）：
  · **非重叠式** 54 种：在接缝处就地把画面吃掉，不借用前后片段时长 → 不需要补偿；
  · **重叠式** 399 种：渲染时吃掉「转场时长」，所以素材要**先加长**再让它吃。

2026-11-12 起按用户决定：转场交给 LLM 从全部 453 种里挑，重叠式一律**自动补偿**
（`compensate_overlap = true`）。补偿量不是固定值，逐接缝取该校转场的默认时长，
加在**前一镜最后一段**的末尾。全片补偿 = 所有重叠接缝的转场时长之和。

⚠️ 自动补偿押的是一个前提：**剪映加载草稿后会把重叠转场压掉**（这是「转场吃时长」
这个说法的由来）。若某天实测发现它其实不压，整条片会**多出**这段补偿时长，
表现为片尾一长段静画。核对方法：看 `stats.compensation_s`，再在剪映里量总长。

三个时间概念要分清：
  · display_start_s —— 净显示时间轴（**配音、音效、字幕都按它**）
  · start_s         —— 草稿 JSON 时间轴（含补偿，供画片段摆位置）
  · scene_audio     —— 这一镜配音挂哪个场景音（逐镜切配音轨的依据）

为什么音频一律按 display 而不是 JSON 时间轴：补偿是「给画面预留被吃掉的时长」，
观众听到的配音仍是 0→1632.313s 连贯的一条。剪映压掉重叠后画面回到这个长度，
音频落在 display 位置才对得上；反过来若按 JSON 摆，画面一压缩音频就整体晚几十秒。

## 二、运镜（Spec v1.0，2026-11-13 起）

运镜不再是写死的 A/B/C/D，而是配置里 10 个 **profile**，每刀派一个：

  巡航组 55%：SLOW_ZOOM_IN / SLOW_ZOOM_OUT / PAN_HORIZONTAL_L2R / PAN_HORIZONTAL_R2L
  动态组 35%：DIAGONAL_DRIFT_DOWN_RIGHT / DIAGONAL_DRIFT_UP_RIGHT /
              TILT_VERTICAL_T2B / SUBTLE_DUTCH_TILT
  特殊   10%：JUMP_CUT_INSPECT（高潮）/ DIP_TO_BLACK（章节尾）

调度：每 `dynamic_every`（3）刀取 1 刀进动态组，其余巡航组；相邻两刀不同 profile。
随机源是固定 seed 的 `random.Random`，同一份 shots.json 重跑结果完全一致（可 diff、可回滚）。

缓动：单刀自成链（高潮跳切、章节尾）用 `_keys`，`easing=sine` 时按
`f(u)=0.5-0.5cos(πu)` 采样 `ease_points`（7）个点。多刀接力**不用这种方式**，
缓动由 Hermite 切线表达 —— 见 §三。

坐标单位：profile 的 x/y 是**画幅比例**（0.05 = 5% 画宽），代码乘 2 换成
pyJianYingDraft 的单位（1.0 = 半个画布）。y 正方向按剪映约定（上移为正）。

## 三、长镜分切 + 接力链（Chain Motion，2026-11-14 起）

单镜标准时长取 `motion.max_seg_s`（出厂默认 10s；本剧 `workspace/尸女/user_config.json` 覆盖为 5s）。
每镜时长由 SRT 真实时间轴给定，一张图会被 `ceil(镜长 / max_seg_s)` 硬切分成 k 刀、
镜内均分，**每刀各自派一个 profile**：这样每隔 max_seg_s 就有一次「机位变化」。
（2026-11-14 起配 project.shots_per_minute=4.0，单镜约 15s，中位镜头约 3~4 刀。）

⚠️ 但这带来影视剪辑里最经典的**同景别跳帧（jump cut glitch）**：
profile 写的是**绝对端点**（SLOW_ZOOM_IN 就是 1.00→1.04）。一张图切 3 刀，第 1 刀
推到 1.04 结束，第 2 刀又从 1.00 起跑 —— 接缝处画面「啪」地弹回原点。人脑会把
这种回弹判定成「播放器卡了/掉帧了」，中老年观众尤其敏感。
2026-11-14 实测旧计划：130 个同图接缝里 **122 个（94%）** 存在回弹。

解法是 `_plan_chain` 的**接力链**：

  1. 每刀只贡献 profile 的**增量**（Δs = s1-s0），绝对端点作废；
  2. 切点成为同一条轨迹上的**路标**（waypoint），相邻两刀共用同一个路标；
  3. 整条链跑一条非均匀三次 Hermite 曲线，于是
       · 接缝处位置严格相等（C0）—— 没有回弹；
       · 接缝处速度也相等（C1）—— 不会「一顿一顿」；
       · 换向处切线只留 22%（贴边才归零）—— 带惯性回摆，不是急停；
  4. 各轴总行程超出安全区时**整条链等比压缩**，宁可慢也不撞边框急停；
  5. 时间轴保持**线性**。缓动由切线表达，不能作用在累积进度上 ——
     试过：sine 作用在 q 上会让整条链首尾速度都趋近 0，10 秒的刀前后
     各 2~3 秒几乎不动，用户看到的就是「没加速、还发飘」（2026-11-14 修）。

链的边界就是「换图」：中间隔了别的图，摄影机已经走了，链自然断开 —— 这正是
剪辑上的「三明治法则」（同图复用中间垫一个空镜，视觉记忆被重置），不需要额外代码。

## 三之二、有快有慢（2026-11-22）

用户口径：**「画面不能停止，要不停的运镜，有快有慢」**。

- `tempo.speeds` 逐刀取倍率（0.7~1.4 固定循环），只缩放该刀的运镜**增量**；
- `tempo.seg_jitter` 让刀长也不均等（5 秒基准 → 3.5~6.5 秒），全片不再每 5.0 秒换刀；
- `_axis_sig` 把「缩放方向」也算进方向签名 —— 否则一条 15 刀的链会「推-推-推」，
  推到 `chain.max_scale` 后剩下几刀全被压成静止（65 镜板实测 53 段）；
- 撞边不再 clamp 成 0，而是 `_bounce` 反向往回走（贴边时 `_total_fit` 返回 -1）。

三个量都在 `stats.chain` 里自检：`still`（整段静止）、`tempo.rate_min/max`
（段速率 p10/p90）、`seams.bare_count`（没挂转场的接缝）。三者恒为 0 / 有差距才算正常。

⚠️ **不许有静止画面**（用户口径 2026-11-14）。两个曾经整段不动的坑：
  · `SLOW_ZOOM_OUT` 的 Δs 是负的，链起点若停在 1.00 就无路可退 → 增量被
    压成 0。解法：链起点必须比「下限 need」再高出一个**最大回撤**（`s_head`），
    并且 `need` 只在有平移时才 >1。
  · `HOLD_STILL` 四轴增量全 0。已在配置里改成「极缓推近 + 微沉」，
    `_ensure_motion` 再按 `chain.min_move` 兜一层底。

`chain.jump`（默认关）是另一种选择：刀数够多时**主动**做一次 30%+ 的缩放跃迁，
让大脑判定「导播切了机位」而不是「卡了」。它是可见跳变，所以默认不开。

## 四、运镜意图（intent）的落点

LLM 在标注里只给意图词（push_in / pan_rl …），`motion.intent` 映射成 profile。
一条链里**只有第一刀吃意图**，后面几刀换向接力 —— 否则 40 秒的链连摇三次同方向，
接力后就是把画面推到边框停住。换向恰好也是「推近→横移」这种电影感复合运镜的来路。
例外是纯缩放类意图（push_in / pull_out）：它们方向标记为 (0,0)，不撞边，允许连用。
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path

from . import catalog
from . import atmosphere
from . import shots as shots_mod
from .annotate import spread_candidates
from .config import ROOT, load_raw
from .project import Project

US = 1_000_000


# ---------------------------------------------------------------- 小工具

def _us(seconds: float) -> int:
    return int(round(float(seconds) * US))


def _sec(us: int) -> float:
    return round(us / US, 6)


#: 没有 `assets/catalog/transitions.json` 时的兜底表（老工程/新机器未跑 make_catalog）。
#: 正常路径一律查 catalog —— 453 条手写不可能维护。
OVERLAP_TRANSITIONS = {
    "叠化": True, "叠化扭曲": True, "色彩溶解": True, "模糊": True,
    "震动": True, "胶片擦除": True, "泛光": True, "烟雾转场": True,
    "闪白": False, "闪白_II": False, "闪黑": False, "闪黑_II": False,
    "拉远": False, "白色烟雾": False, "黑色烟雾": False,
}


def transition_overlap(name: str) -> bool:
    meta = catalog.transition(name)
    if meta is not None:
        return bool(meta["overlap"])
    if name in OVERLAP_TRANSITIONS:
        return OVERLAP_TRANSITIONS[name]
    raise ValueError(
        f"转场 {name!r} 不在素材清单里。先跑 "
        f"tools/make_catalog.py 生成 assets/catalog/transitions.json"
    )


def transition_meta(name: str) -> dict | None:
    """{dur_s, overlap, vip}；清单没生成时返回 None。"""
    return catalog.transition(name)


# ---------------------------------------------------------------- 高潮镜挑选

def pick_climax(shots: list[dict], ratio: float,
                prefer: tuple[str, ...] = ("prop", "character_back"),
                annotations: dict[int, dict] | None = None) -> list[int]:
    """挑出 10% 的高潮镜（返回 shot id，已排序）。

    两条路：
    **有标注** —— 按 `emphasis` 取：先拿全部 emphasis=2，超过配额就等距抽稀；
                 不够配额就用 emphasis=1 补。这条路的判断来自「这段文字讲什么」，
                 和画面构图无关，因此环境空镜里的恐怖爆点也能被选中。
    **无标注** —— 老算法：按位置等距，再用 category 在 ±2 镜内微调。

    为什么保留了老算法：标注是可选步骤，缺 `annotations.json` 时整条流水线
    必须照常能跑出草稿。而且两边结果会明显不同——
    尸女实测：老算法选 9/21/32/43/53（第 21 镜是「接视频炫耀」），
    新算法才会选到 23（看清尸斑逃跑）/ 28（尸首变形成另一个人）。
    """
    n = len(shots)
    if n < 3 or ratio <= 0:
        return []
    want = max(1, int(round(n * ratio)))
    ok = [s for s in shots[1:-1]]      # 首尾镜不做高潮（开场/收尾不该硬切跳推）
    if not ok:
        return []

    if annotations:
        def emph(sid: int) -> int:
            it = annotations.get(sid) or {}
            if it.get("missing"):
                return -1
            try:
                return int(it.get("emphasis") or 0)
            except (TypeError, ValueError):
                return 0

        twos = [s["id"] for s in ok if emph(s["id"]) == 2]
        ones = [s["id"] for s in ok if emph(s["id"]) == 1]
        if twos:
            ids = spread_candidates(twos, want)
            if len(ids) < want:
                need = want - len(ids)
                extra = [i for i in spread_candidates(ones, need) if i not in ids]
                ids = sorted(ids + extra)
            return ids
        if ones:
            return spread_candidates(ones, want)
        # 标注全是 0：模型认为整片平，信它不如回退等距
        annotations = None

    step = n / want
    ids = []
    for i in range(1, want + 1):
        pos = int(round(i * step)) - 1                  # 0-based
        pos = min(max(pos, 1), n - 2)                   # 首尾镜不做高潮
        sid = shots[pos]["id"]
        if sid in ids:
            continue
        # 在 ±2 镜内找更合适的类别，找不到就用原位
        for delta in (0, -1, 1, -2, 2):
            j = pos + delta
            if 1 <= j <= n - 2 and shots[j]["category"] in prefer \
                    and shots[j]["id"] not in ids:
                sid = shots[j]["id"]
                break
        ids.append(sid)
    return sorted(set(ids))


# ---------------------------------------------------------------- 运镜（Spec v1.0）

DEFAULT_PROFILE = "SLOW_ZOOM_IN"
POS_UNIT = 2.0          # profile 的 x/y 是画幅比例；库的单位是半个画布，所以乘 2


def _ease(u: float, kind: str) -> float:
    """缓动。Spec 只允许 linear 与「极平缓正弦」，禁止带反弹或急加减速的贝塞尔。"""
    if kind == "sine":
        return 0.5 - 0.5 * math.cos(math.pi * u)
    return u


def _keys(v0: float, v1: float, points: int, easing: str) -> list[list[float]]:
    """把区间 [v0, v1] 按缓动采样成 [[ratio, value], ...]，ratio ∈ [0, 1]。

    库只支持线性插值，所以缓入缓出是用多个线性关键帧逼近的 ——
    采样点越多越接近正弦，5 个点肉眼已经看不出折线。
    """
    if abs(v1 - v0) < 1e-9:
        return [[0.0, round(v0, 5)], [1.0, round(v0, 5)]]
    n = max(2, int(points))
    return [[round(i / (n - 1), 4),
             round(v0 + (v1 - v0) * _ease(i / (n - 1), easing), 5)]
            for i in range(n)]


def _profile_span(name: str, cfg: dict, over: dict | None = None,
                  speed: float = 1.0, raw_s: bool = False) -> dict:
    """一个 profile → 四组**端点**（不是关键帧），坐标已换成库单位。

    分开出这一层是为了接力链（见下）：接力时只取 profile 的**增量**
    （v1 - v0），绝对端点在链里不再有意义 —— 链的起点由上一刀决定。

    `speed` 只缩放**增量**（v1 = v0 + (v1-v0)·speed），不动端点本身。
    这样「加速 20%」是「同样 10 秒走多 20% 的路」，而不是「把镜头推得更狠」；
    平移量变大后 `_plan_chain` 会自动抬高安全尺度 need，不会露黑边。

    `raw_s=True` 时不把 s 钳进 [1, lim]。接力链必须这样：`SLOW_ZOOM_OUT`
    是 1.04→1.00，加速后变 0.992，一旦钳回 1.00 增量就被吃光，提速无效
    （2026-11-14 实测的「zoom_out 加速倍率 ×1.000」就是这个）。真正的
    几何钳制在 `_plan_chain` 里做，那里知道整条链的起点。
    """
    profiles = cfg.get("profiles") or {}
    prof = dict(profiles.get(name) or profiles.get(DEFAULT_PROFILE) or {})
    if over:
        prof.update(over)
    # 高潮特写要推到 1.65，不能被普通段那道上限截断
    if name == "JUMP_CUT_INSPECT":
        lim = float((cfg.get("jump_cut") or {}).get("max_scale", 1.72))
    else:
        lim = float((cfg.get("chain") or {}).get("max_scale")
                    or cfg.get("max_scale", 1.24))

    def pair(key: str, dv: float, mult: float = 1.0,
             symmetric: bool = False) -> tuple[float, float]:
        p = prof.get(key) or [dv, dv]
        v0, v1 = float(p[0]) * mult, float(p[1]) * mult
        if speed != 1.0:
            if symmetric:
                # 平移必须**围绕中点对称**放大：位移幅度 ±0.05 → ±0.06 的同时
                # 安全余量 |x| ≤ s-1 也跟着变，链内可走距离才是精确的 ×1.2。
                # 只放大一端（v1 += delta·0.2）会让 |x| 变成 0.07，可走距离被
                # 安全区抬到 0.07，实测变成加速 40%。
                mid = (v0 + v1) / 2.0
                half = (v1 - v0) / 2.0 * speed
                v0, v1 = mid - half, mid + half
            else:
                v1 = v0 + (v1 - v0) * speed
        if key == "s" and not raw_s:
            v0, v1 = max(1.0, min(v0, lim)), max(1.0, min(v1, lim))
        return v0, v1

    s0, s1 = pair("s", 1.0)
    x0, x1 = pair("x", 0.0, POS_UNIT, symmetric=True)
    y0, y1 = pair("y", 0.0, POS_UNIT, symmetric=True)
    r0, r1 = pair("r", 0.0)
    return {"s": (s0, s1), "x": (x0, x1), "y": (y0, y1), "r": (r0, r1)}


MIN_MOVE_DEFAULT = {"scale": 0.020, "pos": 0.014, "rot": 0.6}


def _ensure_motion(span: dict, cfg: dict) -> dict:
    """保证一刀**不是静止画面**。

    用户口径（2026-11-14）：「不可以有静止的画面，必须全部都动起来」。
    实测旧计划的两种静止成因：

      · `SLOW_ZOOM_OUT` 的 Δs = -0.04，但链起点已经在 1.00，几何上没有
        下行空间 → `_total_fit` 把增量压成 0，整段 8~10 秒纹丝不动（17 段）。
      · `HOLD_STILL` 四轴增量全是 0，天生静止（4 段）。

    这里不负责「给空间」（那是 `_plan_chain` 的头部余量该做的），只做兜底：
    一段的位移折算后若还不到 `min_move`，就按同一方向等比放大到刚好够；
    四轴全零（纯静止 profile）则补一个「缓慢推近 + 极轻下沉」，这是最不
    挑镜头的运动 —— 不撞边框、不抢注意力，但观众能感到画面在呼吸。
    """
    mm = dict(MIN_MOVE_DEFAULT)
    mm.update((cfg.get("chain") or {}).get("min_move") or {})
    ms, mp, mr = float(mm["scale"]), float(mm["pos"]), float(mm["rot"])

    ds = span["s"][1] - span["s"][0]
    dx = span["x"][1] - span["x"][0]
    dy = span["y"][1] - span["y"][0]
    dr = span["r"][1] - span["r"][0]
    mag = max(abs(ds) / ms, max(abs(dx), abs(dy)) / mp, abs(dr) / mr)
    if mag >= 1.0:
        return span

    if mag < 1e-6:
        s0 = span["s"][0]
        yc = span["y"][1]
        return {"s": (s0, s0 + ms), "x": (span["x"][0], span["x"][0]),
                "y": (yc + mp * 0.5, yc - mp * 0.5),
                "r": (span["r"][0], span["r"][0])}

    k = 1.0 / mag
    return {"s": (span["s"][0], span["s"][0] + ds * k),
            "x": (span["x"][0], span["x"][0] + dx * k),
            "y": (span["y"][0], span["y"][0] + dy * k),
            "r": (span["r"][0], span["r"][0] + dr * k)}


def _tempo_step(state: dict, cfg: dict) -> float:
    """逐刀变速因子。`1.0` = 原速。

    用户口径（2026-11-22）：「画面不能停止，要不停的运镜，有快有慢」。
    `_ensure_motion` 只保证「每刀都在动」，这一层保证「动得有节奏」——
    全片一个速度看久了像匀速移轴，观众会觉得假、像 PPT 的推拉。

    序列是**固定循环**而不是随机：同一份 shots.json 重跑必须得到同一份
    edit_plan.json（可 diff、可回滚对照）。`tempo.enabled=false` 时恒返回 1.0，
    与改造前逐字节一致。
    """
    t = cfg.get("tempo") or {}
    if not t.get("enabled", True):
        return 1.0
    speeds = []
    for x in (t.get("speeds") or []):
        try:
            v = float(x)
        except (TypeError, ValueError):
            continue
        if v > 0:
            speeds.append(v)
    if not speeds:
        return 1.0
    i = int(state.get("tempo_i") or 0)
    state["tempo_i"] = i + 1
    return speeds[i % len(speeds)]


def _seg_bounds(dur_us: int, k: int, jitter: float) -> list[int]:
    """把一镜切成 k 刀，刀长**不等**（一长一短交替），总长严格等于 `dur_us`。

    均分会让全片每 5.0 秒准时换一次机位，节奏是节拍器；`seg_jitter` 让刀长
    浮动 ±jitter（默认 0.30 = 3.5~6.5 秒），配合 `_tempo_step` 才是「有快有慢」。

    只改**刀内边界**，不改镜边界：字幕、配音、转场全按镜对齐，一律不受影响。
    `jitter=0` 时逐字退回均分（老行为，可 diff 验证零回归）。
    """
    dur_us = int(dur_us)
    if k <= 1:
        return [dur_us]
    j = max(0.0, min(0.45, float(jitter or 0.0)))
    if j <= 0:
        per = dur_us // k
        return [per] * (k - 1) + [dur_us - per * (k - 1)]

    # 权重循环 1+j / 1-j / 1+j/2 / 1-j/2：相邻两刀必然一长一短，k=3 时是「长-短-中」。
    w = [1.0 + j * (1.0, -1.0, 0.5, -0.5)[i % 4] for i in range(k)]
    tot = sum(w)
    out: list[int] = []
    acc = 0
    for i in range(k - 1):
        d = max(int(round(600_000)), int(round(dur_us * w[i] / tot)))   # 每刀 ≥0.6s
        out.append(d)
        acc += d
    tail = dur_us - acc
    if tail <= 0:                      # 极端短镜 + 大刀长，退回均分（宁可机械，不许非法）
        per = dur_us // k
        return [per] * (k - 1) + [dur_us - per * (k - 1)]
    out.append(tail)
    return out


def _profile_keys(name: str, cfg: dict, over: dict | None = None) -> dict:
    """一个 profile → 四组关键帧（scale / pos_x / pos_y / rot）。

    单刀自成一镜时用它（高潮跳切、章节尾黑场）；同一张图连切多刀必须走
    `_chain_keys`，否则每一刀都从 profile 的绝对端点起跑 —— 那就是
    「同景别跳帧」的成因。
    """
    span = _profile_span(name, cfg, over)
    pts = int(cfg.get("ease_points", 5) or 5)
    easing = str(cfg.get("easing", "sine"))
    return {"scale": _keys(*span["s"], pts, easing),
            "pos_x": _keys(*span["x"], pts, easing),
            "pos_y": _keys(*span["y"], pts, easing),
            "rot": _keys(*span["r"], pts, easing)}


def _jump_keys(cfg: dict) -> tuple[dict, dict]:
    """高潮跳切：前半段全景缓推，后半段瞬时切到特写（Spec Profile 09）。"""
    jc = cfg.get("jump_cut") or {}
    head = _profile_keys("JUMP_CUT_INSPECT", cfg,
                         {"s": jc.get("head_s") or [1.0, 1.02]})
    tail = _profile_keys("JUMP_CUT_INSPECT", cfg, {
        "s": jc.get("tail_s") or [1.65, 1.70],
        "x": [float(jc.get("tail_x", 0.10))] * 2,
        "y": [float(jc.get("tail_y", 0.05))] * 2,
    })
    return head, tail


def _axis_sig(name: str, cfg: dict) -> tuple[int, int, int]:
    """profile 的主位移方向（-1/0/+1，库单位）：(x, y, 缩放)。用于禁止链内同向连做。

    第三个分量是**缩放**，2026-11-22 补的。原来只比 x/y，纯缩放类返回 (0,0)，
    `_chain_pick` 里那句「上一刀只是缩放，随便选」就允许了「推-推-推」——
    一条 6 刀的链推到 `chain.max_scale`(1.45) 之后，`_total_fit` 把剩下几刀的
    缩放增量压成 0，实测 53 段整段纹丝不动。加进签名后链内必然推-拉交替，
    既不会撞顶，也天然形成「有快有慢」。
    """
    sp = _profile_span(name, cfg)
    dx = sp["x"][1] - sp["x"][0]
    dy = sp["y"][1] - sp["y"][0]
    ds = sp["s"][1] - sp["s"][0]
    sx = 0 if abs(dx) < 0.005 else (1 if dx > 0 else -1)
    sy = 0 if abs(dy) < 0.005 else (1 if dy > 0 else -1)
    ss = 0 if abs(ds) < 0.005 else (1 if ds > 0 else -1)
    return sx, sy, ss


def _axis_conflict(a: tuple[int, int, int], b: tuple[int, int, int]) -> bool:
    """两个方向标记在**任一轴**上同号，就算撞方向。

    只比较完整二维标记是不够的：`DIAGONAL_UP_RIGHT`(+1,+1) →
    `DIAGONAL_DOWN_RIGHT`(+1,-1) → `PAN_L2R`(+1,0) 三步二维标记都不同，
    但 x 轴一路同向累积，第三刀就顶到右边框、被压成 0.9% 画幅的位移。
    缩放同理：连推三次会顶到 max_scale，第三刀增量归零。
    """
    return any(a[i] != 0 and a[i] == b[i] for i in (0, 1, 2))


def _chain_pick(state: dict, cfg: dict, intent: str, first: bool,
                prev: str) -> str:
    """链内选 profile。

    第一刀尊重 LLM 意图；后续刀不许和上一刀「同轴同号」——否则一条链里
    连摇三次同一方向，接力后就是把画面推到边框停住。换向才是摄影机的常态。

    纯缩放类（push_in / pull_out）也必须换向：连推三次会顶到 `chain.max_scale`，
    第三刀的缩放增量被压成 0（实测 53 段静止就是这么来的）。「整镜缓缓推近」
    依然成立——第一刀照意图推，第二刀起接力换向，观众看到的是「推近后缓缓回一点」，
    这比推到顶再卡住更像真摄影机。
    """
    prev_sig = _axis_sig(prev, cfg) if prev else (0, 0, 0)
    pick = ""
    for attempt in range(8):
        pick = _pick_profile(state, state["i"], cfg, intent if first else "")
        if not prev or attempt >= 7:
            break
        if prev_sig == (0, 0, 0):
            break            # 上一刀完全静止（HOLD_STILL 被兜底前），随便选
        if pick != prev and not _axis_conflict(_axis_sig(pick, cfg), prev_sig):
            break
    state["i"] += 1
    return pick


def _room(v0: float, v_lo: float, v_hi: float, d: float) -> float:
    """从 v0 出发、沿 d 方向还剩多少可走空间。"""
    if d > 1e-12:
        return max(0.0, v_hi - v0)
    if d < -1e-12:
        return max(0.0, v0 - v_lo)
    return 0.0


def _total_fit(d: float, room: float) -> float:
    """总行程的缩放系数。

    有空间：超出就等比压缩 —— 宁可慢，也不许撞到边框急停。
    **没空间**（起点已经贴在 `need` / `frame_cap` / 安全区边上）：返回 `-1`，
    意思是「这条链整段反向」。旧实现返回 0，把整条链压成静止 —— 实测 27 段
    `SLOW_ZOOM_OUT` 卡在 `need`（1.36）上纹丝不动，正是「画面不能停止」的主要残留。
    摄影机拉到头推不动了，往回走才是对的；`_bounce` 负责在另一端再兜一次。
    """
    if abs(d) < 1e-12:
        return 1.0
    if room <= 1e-12:
        return -1.0
    return 1.0 if abs(d) <= room else room / abs(d)


def _bounce(v: float, d: float, lo: float, hi: float) -> float:
    """撞到安全边界后**反弹**，而不是顶住不动。

    用户口径「画面不能停止」：连续几刀同向，最后几刀撞上 `chain.max_scale` /
    平移安全区，原来的 `min(max(...))` 把它们 clamp 成 0 位移——实测 53 段整段静止。
    摄影机推到头确实会停，可观众读到的是「卡了」。反弹成「推近 → 缓缓拉回」
    是呼吸，不是故障；`_tangents` 在这个换向点会留 22% 切线，不会急停。

    极端情况下反弹还会越界（d 比整段区间还长），外层再 clamp 一次兜住。
    还有一个退化：`|d| ≥ 2×可用空间` 时反射点正好落回原点，数学上「弹回原位」，
    视觉上就是静止（实测 48 次）。这种情况改成往区间中线退一半，至少动得起来。
    """
    nxt = v + d
    if nxt > hi:
        nxt = hi - (nxt - hi)
    elif nxt < lo:
        nxt = lo + (lo - nxt)
    nxt = min(max(nxt, lo), hi)
    if abs(nxt - v) < 1e-6 and abs(d) > 1e-6:
        mid = (lo + hi) / 2.0
        nxt = v + (mid - v) * 0.5
    return min(max(nxt, lo), hi)


def _tangents(vals: list[float], qs: list[float],
              lo: float | None = None, hi: float | None = None) -> list[float]:
    """非均匀 Hermite 的节点切线。

    `d0 * d1 <= 0` 是「这一刀要换方向」的位置。旧实现一律把切线置 0，
    视觉上就是「摇到头 → 停一下 → 反向」，那一下停顿被用户判定成静止画面。
    现在改成：只要路标离安全边界还有 4% 余量，就给一个很小的非零切线
    （22% 的相邻斜率，朝后一段方向）—— 画面变成「带惯性的回摆」，
    而不是急停。贴边时仍然归零：宁可停一下，也不能冲过安全区露黑边。
    """
    n = len(vals)
    if n < 2:
        return [0.0] * n
    m = [0.0] * n
    m[0] = (vals[1] - vals[0]) / (qs[1] - qs[0])
    m[-1] = (vals[-1] - vals[-2]) / (qs[-1] - qs[-2])
    for i in range(1, n - 1):
        d0, d1 = vals[i] - vals[i - 1], vals[i + 1] - vals[i]
        if d0 * d1 <= 0:
            soft = 0.0
            if lo is not None and hi is not None and abs(d1) > 1e-12:
                span_ = max(1e-9, hi - lo)
                edge = min(vals[i] - lo, hi - vals[i]) / span_
                if edge > 0.04:
                    h0 = max(1e-12, qs[i] - qs[i - 1])
                    h1 = max(1e-12, qs[i + 1] - qs[i])
                    soft = (0.22 * min(abs(d0 / h0), abs(d1 / h1))
                            * (1.0 if d1 > 0 else -1.0))
            m[i] = soft
        else:
            m[i] = (vals[i + 1] - vals[i - 1]) / (qs[i + 1] - qs[i - 1])
    return m


def _hermite(vals: list[float], qs: list[float], ms: list[float],
             i: int, q: float) -> float:
    """在 [qs[i], qs[i+1]] 上求值。三次 Hermite，C1 连续。"""
    h = qs[i + 1] - qs[i]
    if h <= 1e-12:
        return vals[i + 1]
    t = (q - qs[i]) / h
    t2, t3 = t * t, t * t * t
    return ((2 * t3 - 3 * t2 + 1) * vals[i]
            + (t3 - 2 * t2 + t) * h * ms[i]
            + (-2 * t3 + 3 * t2) * vals[i + 1]
            + (t3 - t2) * h * ms[i + 1])


def _plan_chain(layout: list[dict], cfg: dict, base: dict | None = None,
                lim_override: float | None = None, allow_jump: bool = True
                ) -> tuple[list[dict], dict]:
    """一条「摄影机永不回头」的连续轨迹，按刀切成关键帧。

    layout：[{"dur_us", "motion", "span"}]，span 来自 `_profile_span`。
    base：上一刀/上一镜同图的终点 {s,x,y,r}；None 表示从 1.0 / 0 / 0 / 0 起。

    为什么必须这么算 —— 同景别跳帧（jump cut glitch）：
    一张 2K 图被切成 3~4 刀，如果每刀都用 profile 的**绝对端点**，第 1 刀
    推到 1.04 结束，第 2 刀又从 1.00 起跑，接缝处画面会「啪」地弹回原点。
    人脑把这种回弹判定为「播放器卡了/掉帧了」，中老年人尤其敏感。

    解法：每刀只贡献**增量**，切点成为同一条轨迹上的路标（waypoint）；
    整条链跑一条非均匀三次 Hermite 曲线，于是
      · 接缝处位置严格相等（C0）—— 没有回弹；
      · 接缝处速度也相等（C1）—— 不会「一顿一顿」；
      · 换向处切线只留 22%（贴边才归零）—— 带惯性回摆，不是急停。
    观众看到的是「摄影机一直在动、中途换了方向」，而不是「视频抽了一下」。
    """
    chain = cfg.get("chain") or {}
    lim = float(lim_override or chain.get("max_scale")
                or cfg.get("max_scale", 1.24))
    pad = float(chain.get("edge_pad", 0.01))
    rot_lim = float(chain.get("max_rot", 1.5))
    pts = int(cfg.get("ease_points", 5) or 5)
    total = sum(int(it["dur_us"]) for it in layout) or 1

    if not layout:
        return [], dict(base or {"s": 1.0, "x": 0.0, "y": 0.0, "r": 0.0})

    # ---- 绝招二：焦段跃迁。刀数多到「一镜到底」已经拖沓时，主动换一次机位。
    # 30% 以上的缩放落差会让大脑判定「导播切了机位」，而不是「播放卡顿」；
    # 段与段之间仍是硬切（换机位本来就该硬切，叠化反而会削弱冲击）。
    jump = chain.get("jump") or {}
    if (allow_jump and jump.get("enabled")
            and len(layout) >= int(jump.get("min_segs", 4))):
        at = int(round(len(layout) * float(jump.get("at", 0.55))))
        at = max(1, min(len(layout) - 1, at))
        head, end_a = _plan_chain(layout[:at], cfg, base,
                                  lim_override=lim, allow_jump=False)
        ratio = float(jump.get("scale_ratio", 1.35))
        jlim = float(jump.get("max_scale", 1.5))
        s_new = min(max(end_a["s"] * ratio, end_a["s"] + 0.30), jlim)
        tail, end_b = _plan_chain(layout[at:], cfg,
                                  {"s": s_new, "x": 0.0, "y": 0.0, "r": 0.0},
                                  lim_override=jlim, allow_jump=False)
        return head + tail, end_b

    # ---- 缩放轴：先定**链起点**，再定它的上下空间。
    # 旧实现把 s 的下限写成 `need`，于是任何 Δs<0 的刀在起点 1.00 处都没有
    # 下行空间，`_total_fit` 把增量压成 0 —— 17 个 SLOW_ZOOM_OUT 整段静止
    # 就是这么来的。`need` 的正确含义只是「有平移时至少要放大多少」。
    ds_of = [it["span"]["s"][1] - it["span"]["s"][0] for it in layout]
    d_s = sum(ds_of)
    # 起点余量只要覆盖**最大回撤**，不必覆盖负向总和 —— 一条 4 刀的链若
    # 推-拉-推-拉，总和可能接近 0，但中途最低点仍可能掉到 1.0 以下。
    run = drawdown = 0.0
    for v in ds_of:
        run += v
        drawdown = min(drawdown, run)

    # ---- 平移安全区要按**累积轨迹**算，不是按单刀最大值。
    # 一条 3 刀同向摇镜，累积位移是单刀的 3 倍：按单刀算 need 会在第二刀
    # 就撞边，`_total_fit` 把剩下几刀压成几乎不动（实测 shot 4 第三刀
    # 只剩 0.023 库单位 = 0.9% 画幅）。先把整条链走一遍拿到 x/y 的包络，
    # 再定 need，链内每一刀都能走满。
    b = base or {}
    cx = float(b.get("x", 0.0))
    cy = float(b.get("y", 0.0))
    mn_x = mx_x = cx
    mn_y = mx_y = cy
    for it in layout:
        sp = it["span"]
        cx += sp["x"][1] - sp["x"][0]
        cy += sp["y"][1] - sp["y"][0]
        mn_x, mx_x = min(mn_x, cx), max(mx_x, cx)
        mn_y, mx_y = min(mn_y, cy), max(mx_y, cy)
    off = max(abs(mn_x), abs(mx_x), abs(mn_y), abs(mx_y))
    # 构图上限与缩放上限必须分开：平移要放大才不露边，但它不该把整条链
    # 顶到 `lim`（1.45）—— 到了 lim 之后 zoom_out 就没有下行空间，
    # `_total_fit` 会把增量压成 0，整段完全静止（实测 4 段）。
    # 超出构图上限的部分改用**压缩平移**消化，而不是继续抬高 need。
    frame_cap = float(chain.get("max_frame_scale") or lim)
    need = min(1.0 + off + pad if off > 1e-9 else 1.0, frame_cap, lim)

    # 起点要够高才「拉得远」：`need` 是**下限**（平移所需的最小放大），
    # 起点必须再往上抬出最大回撤的空间。若把两者都写成 need，回落空间
    # 正好为 0，zoom_out 又会被压成静止 —— 这一步踩过两次。
    s_head = min(need + abs(drawdown), lim)

    s0 = min(max(float(b.get("s", s_head)), s_head), lim)
    x0 = float(b.get("x", 0.0))
    y0 = float(b.get("y", 0.0))
    r0 = float(b.get("r", 0.0))

    # 安全区 |x| ≤ s-1 里的 s 必须取**全链最小缩放**，不是起点缩放 ——
    # 一条先推近后拉远的链，拉远那头的余量最小，按起点算会露黑边。
    # 下限是 `need` 而不是 1.0：链里有平移时，s 就不能退到刚好铺满，
    # 否则 room 归零、整条链的平移被压成 0（2026-11-14 实测 shot 2/52：
    # 拉远到 1.01 之后 room=0，DIAGONAL_DRIFT 三个轴的位移全没了）。
    k_s = _total_fit(d_s, _room(s0, need, lim, d_s))
    s_vals = [s0]
    cur_s = s0
    for d in ds_of:
        cur_s = _bounce(cur_s, d * k_s, need, lim)
        s_vals.append(cur_s)
    room = max(0.0, min(s_vals) - 1.0 - pad)

    # ---- 各轴总行程 = 各刀 profile 增量之和，超出安全区就等比压缩。
    # 宁可整条链慢下来，也不许撞到边框后急停。
    d_x = sum(it["span"]["x"][1] - it["span"]["x"][0] for it in layout)
    d_y = sum(it["span"]["y"][1] - it["span"]["y"][0] for it in layout)
    d_r = sum(it["span"]["r"][1] - it["span"]["r"][0] for it in layout)
    k_x = _total_fit(d_x, _room(x0, -room, room, d_x))
    k_y = _total_fit(d_y, _room(y0, -room, room, d_y))
    k_r = _total_fit(d_r, _room(r0, -rot_lim, rot_lim, d_r))

    # ---- 路标：切点处的精确值。相邻两刀共用同一个路标，所以必然相等。
    axis_cfg = {
        "s": (s0, need, lim, k_s, 0),
        "x": (x0, -room, room, k_x, 1),
        "y": (y0, -room, room, k_y, 2),
        "r": (r0, -rot_lim, rot_lim, k_r, 3),
    }
    # 时间轴**保持线性**。旧实现把 ease 施加在累积进度上，结果整条链的首尾
    # 速度都趋近 0（sine 在 0/1 处导数为 0）—— 10 秒的刀前后各 2~3 秒几乎
    # 不动，看起来就是「没加速、还发飘」。缓动本来就该由切线（加减速）表达，
    # 不该作用在时间上。
    qs: list[float] = [0.0]
    t = 0
    for it in layout:
        t += int(it["dur_us"])
        qs.append(t / total)

    curves: dict[str, tuple[list[float], list[float]]] = {}
    for key, (v_begin, lo, hi, k, _) in axis_cfg.items():
        vals = [v_begin]
        cur = v_begin
        for it in layout:
            d = (it["span"][key][1] - it["span"][key][0]) * k
            cur = _bounce(cur, d, lo, hi)
            vals.append(cur)
        curves[key] = (vals, _tangents(vals, qs, lo, hi))

    segs: list[dict] = []
    for i, it in enumerate(layout):
        dur_us = int(it["dur_us"])
        t0, t1 = qs[i], qs[i + 1]
        cols: dict[str, list[list[float]]] = {"s": [], "x": [], "y": [], "r": []}
        for j in range(max(2, pts)):
            r = j / (max(2, pts) - 1)
            # 段首 r=0 → 正好落在路标 qs[i]，与前一段的 r=1 **同一个值**
            q = min(t1, t0 + (t1 - t0) * r)
            for key in ("s", "x", "y", "r"):
                lo, hi = axis_cfg[key][1], axis_cfg[key][2]
                v = _hermite(curves[key][0], qs, curves[key][1], i, q)
                cols[key].append([round(r, 4), round(min(max(v, lo), hi), 5)])
        segs.append({"dur_us": dur_us, "motion": str(it["motion"]),
                     "tempo": round(float(it.get("tempo") or 1.0), 3),
                     "scale": cols["s"], "pos_x": cols["x"],
                     "pos_y": cols["y"], "rot": cols["r"], "alpha": None})
    return segs, {k: round(curves[k][0][-1], 5) for k in ("s", "x", "y", "r")}


def _pick_profile(state: dict, index: int, cfg: dict, intent: str = "") -> str:
    """选运镜 profile。

    优先用 LLM 在标注里给的意图（push_in / pan_rl …），按 cfg.intent 映射成
    profile 名。意图为空、词不认识、或映射到的 profile 不存在时，退回原来的
    调度器（每 dynamic_every 刀取 1 刀进动态组，相邻两刀不同）。

    为什么不把 profile 名直接交给模型：profile 库会换、幅度会调，模型训练时
    见不到这些常量。让它只表达「想逼近 / 想抽离」，换库只改 intent 表。
    """
    intent_map = cfg.get("intent") or {}
    profiles = cfg.get("profiles") or {}
    if intent:
        slot = intent_map.get(intent)
        if isinstance(slot, dict):
            name = str(slot.get("profile") or "")
            if name in profiles:
                state["last"] = name
                state["from_intent"] = state.get("from_intent", 0) + 1
                return name

    sched = cfg.get("scheduler") or {}
    every = int(sched.get("dynamic_every", 3) or 0)
    cruise = list(sched.get("cruise") or [DEFAULT_PROFILE])
    dynamic = list(sched.get("dynamic") or [])
    pool = dynamic if (every > 0 and index % every == 0 and dynamic) else cruise
    pick = state["rng"].choice(pool)
    last = state.get("last")
    if sched.get("no_repeat", True) and last and pick == last:
        alt = [x for x in pool if x != last]
        if alt:
            pick = state["rng"].choice(alt)
    state["last"] = pick
    return pick


def _shot_segments(shot: dict, *, climax: str, chapter_end: bool, cfg: dict,
                   state: dict, beat: str = "", intent: str = "",
                   image_key: str = "") -> list[dict]:
    """把一镜切成 1~k 段，返回段列表。每段带四组关键帧（比例坐标）。

    同一张图连切多刀时走「接力链」（`_plan_chain`）：前一刀的终点就是后一刀
    的起点，摄影机不回头；不同图之间才允许各自从头开始。
    """
    dur_us = _us(shot["duration_s"])
    max_seg_s = float(cfg.get("max_seg_s", 5.0))

    if climax == "jump":
        # Spec 的「前 5s 全景 + 后 5s 特写」是按 T=10s 定的；rate=4.0 起一镜约 15s
        # （旧的 rate=2 时代是 25~40s），直接把整镜对半分会让 1.65 倍特写挂 7~10 秒
        # （图会糊）。所以守住「特写 5 秒」，剩下的时间给全景 —— 冲击落在切走前那 5 秒。
        #
        # 2026-11-14 修正：**全景段必须自己走接力链**。旧实现把 20~26 秒压成
        # 一段 `head_s=[1.0,1.02]`，每秒 0.3px（2560 画面上），5 个高潮镜共
        # 118 秒 / 7% 片长看着像静止画面。现在按 max_seg_s 切刀、照常调度，
        # 只有最后那 5 秒特写是大跳（故意超出 30% 法则，不进链）。
        jc = cfg.get("jump_cut") or {}
        tail_us = min(_us(float(jc.get("tail_max_s", 5.0))), max(1, dur_us // 2))
        head_us = max(1, dur_us - tail_us)
        state["chain_image"] = ""
        state["chain_end"] = None

        spd = float(cfg.get("speed") or 1.0)
        jitter = float((cfg.get("tempo") or {}).get("seg_jitter", 0.0) or 0.0)
        k = 1 if max_seg_s <= 0 else max(
            1, math.ceil(head_us / US / max_seg_s))
        bounds = _seg_bounds(head_us, k, jitter)
        layout: list[dict] = []
        prev = ""
        for j in range(k):
            name = _chain_pick(state, cfg, intent, first=(j == 0), prev=prev)
            prev = name
            step = _tempo_step(state, cfg)
            layout.append({"dur_us": int(bounds[j]), "motion": name, "tempo": step,
                           "span": _ensure_motion(
                               _profile_span(name, cfg, speed=spd * step, raw_s=True),
                               cfg)})
        head_segs, end = _plan_chain(layout, cfg, None)

        # 特写段：从全景落点**硬跳**上去（跳切本来就是可见跳变）。起点按相对
        # 倍率算，避免全景已经推到 1.3 时再跳到 1.65 只放大 27%（<30% 法则，
        # 大脑会读成「卡了」而不是「换机位」）。
        cap = float(jc.get("max_scale", 1.85))
        rel = float(jc.get("tail_ratio", 1.45))
        push = float(jc.get("tail_push", 0.05))
        ts = jc.get("tail_s") or [1.65, 1.70]
        # 终点钉在上限、起点从下面追上来 —— 这样任何一个都不为 0：
        # 反过来写（先算起点再 `min(s+push, cap)`）在全景已经推到 1.7 时
        # 会得到 1.72→1.72，特写 5 秒完全不动。
        js1 = cap
        js0 = min(max(float(ts[0]), end["s"] * rel), cap - push)
        js0 = max(1.05, min(js0, js1 - push * 0.5))
        tx = float(jc.get("tail_x", 0.10))
        ty = float(jc.get("tail_y", 0.05))
        pts = int(cfg.get("ease_points", 5) or 5)
        eas = str(cfg.get("easing", "sine"))
        tail_seg = {
            "dur_us": int(tail_us), "motion": "JUMP_CUT_INSPECT", "tempo": 1.0,
            "scale": _keys(js0, js1, pts, eas),
            "pos_x": _keys(tx, tx, pts, eas),
            "pos_y": _keys(ty, ty, pts, eas),
            "rot": _keys(0.0, 0.0, pts, eas),
            "alpha": None,
        }
        return head_segs + [tail_seg]

    k = 1 if max_seg_s <= 0 else max(1, math.ceil(float(shot["duration_s"]) / max_seg_s))
    spd = float(cfg.get("speed") or 1.0)
    jitter = float((cfg.get("tempo") or {}).get("seg_jitter", 0.0) or 0.0)
    bounds = _seg_bounds(dur_us, k, jitter)
    layout: list[dict] = []
    prev = ""
    for j in range(k):
        dip_tail = chapter_end and j == k - 1
        if dip_tail:
            # 章节尾：只有最后一刀渐变黑，前面几刀照常走调度
            name = str(cfg.get("chapter_end_profile") or "DIP_TO_BLACK")
        else:
            # LLM 的意图是「整镜想怎么动」，第一刀照它；后面几刀换向接力，
            # 否则一条 40 秒的链里连摇三次同方向，接力后就是推到边框停住。
            name = _chain_pick(state, cfg, intent, first=(j == 0), prev=prev)
        prev = name
        # 渐黑那一刀不变速：它靠 alpha 收尾，缩放快慢对观感无益，反倒会让黑场前抖一下。
        step = 1.0 if dip_tail else _tempo_step(state, cfg)
        layout.append({"dur_us": int(bounds[j]), "motion": name, "tempo": step,
                       "span": _ensure_motion(
                           _profile_span(name, cfg, speed=spd * step, raw_s=True),
                           cfg)})

    # 同图接力：接住上一镜留下的摄影机位置。中间隔了别的图就等于「换了机位」，
    # 链自然断开 —— 这就是「三明治法则」不用额外代码的原因。
    base = None
    if image_key and state.get("chain_image") == image_key:
        base = state.get("chain_end")
    segs, end = _plan_chain(layout, cfg, base)
    if image_key:
        state["chain_image"] = image_key
        state["chain_end"] = end
    return segs


#: A1 crop 分支的倍率。1.80 越过 motion.max_scale(1.5) 与
#: chain.max_frame_scale(1.33)，是**故意**的：景别跃迁要的是可见跳变。
#: 只在这个分支里绕开 caps，全局两个值一个不改，其余镜不受影响。
CROP_MAX_SCALE = 1.80


def _crop_segments(shot: dict, *, crop: str, cfg: dict, state: dict) -> list[dict]:
    """A1：带 `crop` 的镜固定切 2 段（特写 → 全景），**故意不做 C0/C1 连续**。

    几何口径（施工单 §3.2，上一轮小样反读草稿实测）：transform 的 x/y 单位是
    半画布宽/高，x 正向右、y 正向上；安全区 `|x|,|y| <= scale-1`；
    屏幕中心对应源图 `u = 0.5 - x/(2s)`、`v = 0.5 + y/(2s)`（v 从上往下）。
    于是「源图左下前景」= u 小 / v 大 → x 正 / y 正，钳到安全区边界。

    两段 `dur_us` 之和恒等于镜长；不进 `_plan_chain`、不补时长、不产生漂移。
    """
    dur_us = _us(shot["duration_s"])
    close_us = max(int(dur_us * 0.40), _us(4.0))     # 约 40%，且不短于 4s
    if close_us >= dur_us:
        close_us = max(1, dur_us // 2)
    wide_us = dur_us - close_us

    s0, s1 = 1.75, CROP_MAX_SCALE
    # 全景**不能**写 1.04→1.00：`_ensure_motion` 的注释（本文件 :311-313）
    # 记过 SLOW_ZOOM_OUT 在链起点 1.00 会被压成 0、整段静止；且 scale≈1.0
    # 时安全区趋零、不能平移，与「所有画面必须动」冲突。
    w0, w1 = 1.10, 1.04
    lim = min(s0, s1) - 1.0
    anchors = {
        "macro_bl": (+lim, +lim),
        "macro_br": (-lim, +lim),
        "macro_center": (0.0, 0.0),
    }
    ax, ay = anchors.get(crop, (0.0, 0.0))
    pts = int(cfg.get("ease_points", 5) or 5)
    eas = str(cfg.get("easing", "sine"))

    def _seg(dur: int, sa: float, sb: float, x: float, y: float,
             motion: str) -> dict:
        return {
            "dur_us": int(dur), "motion": motion, "tempo": 1.0,
            "scale": _keys(sa, sb, pts, eas),
            "pos_x": _keys(x, x, pts, eas),
            "pos_y": _keys(y, y, pts, eas),
            "rot": _keys(0.0, 0.0, pts, eas),
            "alpha": None,
        }

    close = _seg(close_us, s0, s1, ax, ay, "CROP_CLOSE_UP")
    wide = _seg(wide_us, w0, w1, 0.0, 0.0, "CROP_WIDE")
    # 段级 transition_out：导出器 :381-382 / :938-939 优先取段级，
    # 上一轮小样验过「叠化 / 1500000us / is_overlap=True」能落地。
    close["transition_out"] = {"name": "叠化", "dur_s": 1.5, "overlap": True}

    # 不进接力链，就必须把链状态断掉，否则下一镜会咬住一个并不存在的
    # 「上一刀终点」，把第一条普通链拉歪。
    state["chain_image"] = ""
    state["chain_end"] = None
    return [close, wide]


def _dip_alpha(tail_us: int, head_us: int, cfg: dict) -> tuple[list, list]:
    """黑场呼吸的 alpha（Spec Profile 10）：前图尾部渐黑 → 停 0.8s → 后图渐亮。

    返回 (尾段 alpha, 首段 alpha)，都是 [[ratio, value], ...]。
    时长不够（段比 渐黑+停留+渐亮 还短）就原样不动，绝不写出非法关键帧。
    """
    dp = cfg.get("dip_to_black") or {}
    fade = float(dp.get("tail_fade_s", 1.0))
    hold = float(dp.get("hold_s", 0.8))
    fin = float(dp.get("head_fade_s", 1.0))
    if tail_us <= 2 or head_us <= 2:
        return [], []
    tf = min(fade, tail_us / US * 0.9)
    tf_ratio = round(1.0 - tf / (tail_us / US), 4)
    tail = [[0.0, 1.0], [tf_ratio, 1.0], [1.0, 0.0]]

    total = head_us / US
    if total <= hold + fin:
        hold = min(hold, total * 0.3)
        fin = min(fin, max(0.1, total - hold - 0.05))
    if fin <= 0.05:
        return [], []
    head = [[0.0, 0.0], [round(hold / total, 4), 0.0],
            [round((hold + fin) / total, 4), 1.0], [1.0, 1.0]]
    return tail, head


# ---------------------------------------------------------------- 音效

def _sfx_plan(marks: list[dict], total_us: int, cfg: dict,
              climax_ids: set[int]) -> list[dict]:
    """鼓声 + 风声 cue 列表。起点用**草稿 JSON 时间轴**（与画面段同一坐标系）。

    鼓声统一提前 `boom_lead_s`（默认 50ms）：素材本身有 20ms 起音，
    提前一点，鼓点最狠的那一下才落在镜头的切点上。

    `marks` 里若带 `beat` / `emphasis`，鼓点会跟着叙事走：
      · release 的段落重击直接跳过 —— 议论/收尾段敲鼓只会显得吵
      · tension / reveal 但没进高潮名单（emphasis=1）→ 补一个 0.45 的中鼓

    **2026-11-14 起默认停用**（`sfx.auto=false`）：boom 与 wind 都是程序合成的、
    按固定规则撒的，跟文稿无关。实测草稿里 wind_loop.wav 铺了 28 段 + 5 处渐强、
    boom 21 记，用户明确说「我没让加」。要恢复把 `sfx.auto` 改 true，这段代码仍有效。
    """
    if not cfg.get("enabled", True):
        return []
    if not cfg.get("auto", True):
        return []

    def resolve(rel: str) -> str:
        p = Path(rel)
        if not p.is_absolute():
            p = ROOT / rel
        return str(p.resolve()) if p.is_file() else ""

    boom = resolve(str(cfg.get("boom") or "assets/sfx/boom.wav"))
    wind = resolve(str(cfg.get("wind") or "assets/sfx/wind_loop.wav"))
    cues: list[dict] = []
    boom_len_us = _us(float(cfg.get("boom_len_s", 3.0)))
    wind_len_s = float(cfg.get("wind_len_s", 60.0))
    lead_us = _us(float(cfg.get("boom_lead_s", 0.05)))

    if boom:
        seen: set[int] = set()

        def add_boom(start_us: int, label: str, volume: float) -> None:
            start_us = max(0, int(start_us) - lead_us)
            if start_us in seen:
                return
            seen.add(start_us)
            cues.append({"kind": "boom", "label": label, "path": boom,
                         "start_us": start_us, "dur_us": boom_len_us,
                         "volume": float(volume),
                         "fade_in_s": 0.0, "fade_out_s": 0.0})

        # 开场：整条片的第一口气
        add_boom(0, "开场重击", float(cfg.get("boom_intro", 0.55)))
        # 高潮落点
        for m in marks:
            if m["id"] in climax_ids:
                add_boom(m["display_start_us"], f"高潮重击 镜{m['id']}",
                         float(cfg.get("boom_climax", 0.65)))
        # 段落落点（避开已经响过的位置）
        every = int(cfg.get("boom_every_shots", 6) or 0)
        if every > 0:
            for i, m in enumerate(marks):
                if i == 0 or i % every:
                    continue
                # 回落段不敲鼓：这段本来就是要让观众喘气的
                if m.get("beat") == "release" and not m.get("emphasis"):
                    continue
                add_boom(m["display_start_us"], f"段落重击 镜{m['id']}",
                         float(cfg.get("boom_section", 0.38)))
        # 有威胁感但没进高潮名单的镜：补一记中鼓，让紧张是「连续」的。
        # 只给 reveal 补——tension 只是「威胁在靠近」，画面里没有事件，
        # 每镜都敲鼓等于给观众打节拍器，反而把真正的爆点抹平了。
        for m in marks:
            if m["id"] in climax_ids:
                continue
            if m.get("beat") == "reveal" and m.get("emphasis") == 1:
                add_boom(m["display_start_us"], f"揭晓重击 镜{m['id']}",
                         float(cfg.get("boom_tension", 0.45)))

    if wind:
        # 底噪：整片循环铺满，音量很低，只做「空气感」
        bed_vol = float(cfg.get("wind_bed", 0.14))
        pos, pieces = 0, 0
        wind_us = _us(wind_len_s)
        while pos < total_us and pieces < 400:
            d = min(wind_us, total_us - pos)
            cues.append({"kind": "wind", "label": "风声底", "path": wind,
                         "start_us": pos, "dur_us": d, "volume": bed_vol,
                         "fade_in_s": 0.0, "fade_out_s": 0.0})
            pos += d
            pieces += 1
        # 加强：高潮前 lead_s 起风，压过转场那一下
        lead = float(cfg.get("wind_swell_lead_s", 3.0))
        hold = float(cfg.get("wind_swell_hold_s", 4.0))
        vol = float(cfg.get("wind_swell", 0.34))
        for m in marks:
            if m["id"] not in climax_ids:
                continue
            start = max(0, m["display_start_us"] - _us(lead))
            dur = _us(lead + hold)
            if start + dur > total_us:
                dur = max(_us(0.5), total_us - start)
            cues.append({"kind": "wind_swell", "label": f"风声渐强 镜{m['id']}",
                         "path": wind, "start_us": start, "dur_us": dur,
                         "volume": vol,
                         "fade_in_s": round(lead, 2),
                         "fade_out_s": round(min(hold, dur / US) * 0.8, 2)})
    cues.sort(key=lambda c: (c["start_us"], c["kind"]))
    return cues


def _breath_offset(mark: dict, dur_us: int) -> tuple[int, str]:
    """在镜内挑音效落点，优先塞进「句与句之间的换气空档」。

    为什么不在镜起点放：一个镜头十几秒，镜起点必然落在某句话中间；鼓、玻璃碎
    这类宽带瞬态会把人声掩蔽掉两三个字（人耳的 forward masking，同一频段上
    响的盖住轻的）。而字幕行之间有 0.45 秒以上的换气空档（`subtitle_lines`
    的 end → 下一行 start），音效塞进去就一点不压字——**这比压低音效音量有效**，
    压低只是让掩蔽轻一点，挪开是根本不掩蔽。

    返回 (相对镜头起点的偏移 us, 落点类型)，类型用于统计与音量微调：
      "gap"     整段音效落在空档里，人声零重叠
      "overlap" 音效比空档长，但**起音**仍在气口，只有尾巴压到下一句开头
      "shot"    镜内没有像样的空档，退回镜起点（老行为）
    """
    lines = mark.get("subtitle_lines") or []
    shot_us = int(mark.get("display_us") or 0)
    if len(lines) < 2 or shot_us <= 0:
        return _us(0.1), "shot"

    gaps: list[tuple[int, int]] = []
    for i in range(len(lines) - 1):
        try:
            end_us = int(round(float(lines[i][1]) * US))
            nxt_us = int(round(float(lines[i + 1][0]) * US))
        except (TypeError, ValueError, IndexError):
            continue
        if nxt_us - end_us >= _us(0.45):
            gaps.append((end_us, nxt_us))
    try:
        last_end = int(round(float(lines[-1][1]) * US))
        if shot_us - last_end >= _us(0.45):
            gaps.append((last_end, shot_us))
    except (TypeError, ValueError, IndexError):
        pass
    if not gaps:
        return _us(0.1), "shot"

    fits = [g for g in gaps if (g[1] - g[0]) - _us(0.12) >= dur_us]
    if fits:
        best = max(fits, key=lambda g: g[1] - g[0])
        return best[0] + _us(0.05), "gap"
    best = max(gaps, key=lambda g: g[1] - g[0])
    return best[0] + _us(0.05), "overlap"


def _sfx_from_notes(marks: list[dict], cfg: dict, total_us: int,
                    base_cues: list[dict]) -> tuple[list[dict], dict]:
    """把标注里 LLM 按文稿选的音效落成 cue（第二套音效，与鼓/风并行）。

    素材在工具层 `sfx.dir`（21 条），文件名与用途见同目录 音效索引.json。
    2026-11-18 起加了 `pick_rules` 白名单：模型只准从 5 个标签里挑，
    填标签（"重鼓转折"）由这里换成文件名；不在白名单的一律作废。

    落点不再固定镜起点，而是走 `_breath_offset()` 塞进换气空档。

    再做三件挡打架的事：

      · 同一条音效 `min_gap_shots` 个镜头内不重复 —— 否则听得出是循环素材；
      · 起点前后 0.8 秒内已经有一记鼓 → 跳过（两个强拍叠在一起会糊，
        而且老年观众会觉得「突然响一下」；0.8s 以内才算撞，1.5s 会误伤太多）;
      · 音效比镜头还长 → 截到镜头末尾，不许跨镜。
    """
    stats = {"picked": 0, "used": 0, "invalid": 0, "dup": 0, "clash": 0,
             "off_rule": 0, "fit_gap": 0, "fit_overlap": 0, "fit_shot": 0}
    if not cfg.get("enabled", True):
        return [], {**stats, "enabled": False}
    pool = {str(x.get("file")): x for x in (cfg.get("pool") or [])
            if isinstance(x, dict) and x.get("file")}
    if not pool:
        return [], {**stats, "enabled": False}

    # 标签 → 文件名（pick_rules 同时是白名单）。没配就退回整池自由选。
    rules = (cfg.get("pick_rules") or {}).get("rules") or []
    tag2file = {str(r["tag"]): str(r["file"]) for r in rules
                if isinstance(r, dict) and r.get("tag") and r.get("file")}
    pick_allowed = set(tag2file.values())

    root = Path(str(cfg.get("dir") or ""))
    vol_by = cfg.get("volume_by_group") or {}
    max_per = max(1, int(cfg.get("max_per_shot", 1) or 1))
    gap = max(0, int(cfg.get("min_gap_shots", 3) or 0))
    guard_us = _us(0.8)
    boom_t = [int(c["start_us"]) for c in base_cues if c.get("kind") == "boom"]

    # 开场兜底（force_opener）：第 1 镜必须是 opener 组（锣/鼓）。不靠模型记性——
    # 它漏了、或给了别的组，这里就换成 opener。判断放在循环**之前**：
    # 早先放在循环之后替换，第 1 镜原音效已进 last_seen，第 3 镜用同一个文件会被
    # 「3 镜内重复」误挡（实测 dup 从 0 变 1）。
    opener = ""
    if cfg.get("force_opener", True) and marks:
        opener = next((f for f, m0 in pool.items()
                       if str(m0.get("group")) == "opener"), "")

    cues: list[dict] = []
    last_seen: dict[str, int] = {}          # 文件 -> 上次出现的镜头序号
    for idx, m in enumerate(marks):
        name = str(m.get("sfx") or "").strip()
        forced = False
        name = tag2file.get(name, name)          # 模型填的是标签，换成文件名
        if idx == 0 and opener and \
                str((pool.get(name) or {}).get("group") or "") != "opener":
            name, forced = opener, True
        if not name:
            continue
        # 白名单（pick_rules 配了才生效）。开场兜底不受限：opener 是频道的固定特色。
        if not forced and pick_allowed and name not in pick_allowed:
            stats["off_rule"] += 1
            continue
        if not forced:                        # 兜底补的，不算模型选中
            stats["picked"] += 1
        meta = pool.get(name)
        if not meta:
            stats["invalid"] += 1
            continue
        p = root / name
        if not p.is_file():
            stats["invalid"] += 1
            continue
        prev = last_seen.get(name)
        if prev is not None and gap and idx - prev <= gap:
            stats["dup"] += 1
            continue
        shot_us = int(m.get("display_us") or 0)
        if shot_us <= 0:
            continue
        shot_start = int(m.get("display_start_us") or 0)
        want_us = _us(float(meta.get("dur_s") or 0.5))
        # 开场从 0 起（开场锣要压住第一帧）；其余塞进换气空档
        if forced:
            start, fit = 0, "opener"
        else:
            off, fit = _breath_offset(m, want_us)
            start = shot_start + off
        if not forced and any(abs(start - t) < guard_us for t in boom_t):
            stats["clash"] += 1
            continue
        dur = min(want_us, max(_us(0.3 if forced else 0.2),
                               shot_start + shot_us - start))
        group = str(meta.get("group") or "")
        # 落点在气口就不动音量；溢出到下一句开头的压一档（-1.4dB 左右）。
        # 这是「不改时间轴」的前提下，压字风险的第二种补偿。
        vol = float(vol_by.get(group, 0.4))
        if fit == "overlap":
            vol *= 0.85
        elif fit == "shot":
            vol *= 0.9
        cue = {
            "kind": "note", "label": name, "path": str(p),
            "start_us": start, "dur_us": dur,
            "volume": round(vol, 3),
            "fade_in_s": 0.01 if not forced else 0.0, "fade_out_s": 0.15,
            "shot_id": m.get("id"), "group": group, "fit": fit,
        }
        if forced:
            cue["forced"] = "opener"
            stats["forced_opener"] = 1
        else:
            stats[f"fit_{fit}"] = stats.get(f"fit_{fit}", 0) + 1
        cues.append(cue)
        last_seen[name] = idx
        stats["used"] += 1

    cues.sort(key=lambda c: c["start_us"])
    return cues, stats

def build_plan(project: Project, *, limit: int = 0) -> dict:
    cfg = load_raw()
    edit = cfg.get("edit") or {}
    motion_cfg = edit.get("motion") or {}
    tr_cfg = edit.get("transition") or {}
    sfx_cfg = edit.get("sfx") or {}
    canvas = cfg["project"]
    video = cfg["video"]
    # 台标（全片水印）不走 edit 的算法，配置原样带进 plan，由 exporter 落到最顶轨。
    # 带进 plan 而不是让 exporter 自己读配置：edit_plan.json 能一次看全「这条片会
    # 长什么样」，出问题不用两头对照。
    logo_cfg = cfg.get("logo") or {}

    board = json.loads(project.shots.read_text(encoding="utf-8"))
    all_shots = board["shots"]
    shots = all_shots[:limit] if limit else all_shots
    if not shots:
        raise ValueError("shots.json 里没有分镜")

    # 标注是可选输入：没有就整条回退等距算法，流程不中断
    from . import annotate as annotate_mod
    ann, ann_src = annotate_mod.load(project)

    climax_ids = set()
    if motion_cfg.get("enabled", True):
        climax_ids = set(pick_climax(
            shots, float(motion_cfg.get("climax_ratio", 0.1)),
            tuple(motion_cfg.get("climax_prefer") or ("prop", "character_back")),
            annotations=ann or None))
    climax_profile = str(motion_cfg.get("climax_profile") or "JUMP_CUT_INSPECT")
    # Spec 3.1：默认转场固定叠化 1.5s。force_default=false 才回到「标注点名 / 规则兜底」
    force_default = bool(tr_cfg.get("force_default", True))
    # 2026-11-22 用户口径：「每张图之间必须要用到转场」。硬切不再是可选风格——
    # 它现在只有两个合法出处：① 片尾（后面没有图）；② 章节尾的 alpha 淡黑（本身是过渡）。
    # 别的地方一律要挂真转场，包括高潮进门（改用极短闪白，顿挫照样在）。
    force_seam = bool(tr_cfg.get("force_every_seam", True))
    _ci = tr_cfg.get("climax_in") or {}
    climax_tr_name = str(_ci.get("name") or "闪白")
    climax_tr_s = float(_ci.get("dur_s") or 0.25)
    jy_cfg = cfg.get("jianying") or {}
    allow_overlap = bool(jy_cfg.get("draft_allow_overlap", True))

    # ---- 净显示时间轴（配音口径） ----
    audio_cfg = edit.get("audio") or {}
    allow_vip_audio = bool(audio_cfg.get("allow_vip", True))
    scene_drop = {"invalid": 0, "vip_blocked": 0}
    shots_meta: list[dict] = []
    acc = 0
    for s in shots:
        d_us = _us(s["duration_s"])
        it = ann.get(s["id"]) or {}
        sc = str(it.get("scene_audio") or "").strip()
        if sc and sc not in ("无", "none", "None"):
            meta = catalog.scene(sc)
            if meta is None:
                scene_drop["invalid"] += 1
                sc = ""
            elif meta["vip"] and not allow_vip_audio:
                scene_drop["vip_blocked"] += 1
                sc = ""
        else:
            sc = ""
        shots_meta.append({"id": s["id"], "category": s["category"],
                           "beat": it.get("beat") or "",
                           "emphasis": int(it.get("emphasis") or 0),
                           "transition_next": str(it.get("transition_next") or "").strip(),
                           "scene_audio": sc,
                           "motion_intent": str(it.get("motion") or "").strip().lower(),
                           "sfx": str(it.get("sfx") or "").strip(),
                           # 扫光：LLM 在 S3 逐镜判定的（窗光/转折/空镜三类）
                           "sweep": bool(it.get("sweep")),
                           # 老工程没有这个字段时下游要能区分（见 atmosphere.build_sweep）
                           "sweep_known": bool(it.get("sweep_known")),
                           "display_start_us": acc, "display_us": d_us})
        acc += d_us
    total_us = acc

    # ---- 时间轴口径：草稿模式（配音在剪映草稿里） ----
    # 草稿模式下 S6 是「复制原草稿 → 只加画面轨」，配音轨是草稿里 180 段死音频，
    # 位置动不了。重叠式转场靠「把前一段加长、让剪映吃掉」来补偿，一旦画面轨有补偿，
    # 画面就比配音长 → 全片漂移。所以草稿模式只允许 54 种非重叠转场，见下面降级逻辑。
    voice_state = project.state().get("voice") or {}
    draft_mode = voice_state.get("audio_source") == "jianying"

    # ---- 转场：逐条决定挂什么 ----
    chapter_every = int(tr_cfg.get("chapter_every", 9) or 0)
    compensate = bool(tr_cfg.get("compensate_overlap", False)) and not draft_mode
    by_beat = tr_cfg.get("by_beat") or {}
    allow_vip = bool(tr_cfg.get("allow_vip", True))
    n = len(shots_meta)
    # 章节尾（黑场呼吸）与高潮进门（跳切）这两处不挂转场，由 alpha / 硬切负责
    dip_seams = ({i for i in range(n - 1) if (i + 1) % chapter_every == 0}
                 if chapter_every else set())
    tr_src = {"llm": 0, "by_beat": 0, "chapter": 0, "normal": 0,
              "hard_cut": 0, "invalid": 0, "vip_blocked": 0}

    def _clamp_dur(meta: dict, cur_us: int, nxt_us: int) -> float:
        """转场时长不能超过两侧镜长的 40%：剪映对「转场比片段还长」会渲染异常。

        4 秒的「弹幕转场」放在 30 秒的镜头上没问题，放在 3 秒的镜头上必炸；
        统一在计划里就夹好，导出器只管照抄。
        """
        cap = min(cur_us, nxt_us) / US * 0.4
        return round(max(0.3, min(float(meta.get("dur_s") or 0.5), cap)), 2)

    for i, m in enumerate(shots_meta):
        if i == n - 1:
            m["transition_out"] = None
            continue
        nxt = shots_meta[i + 1]
        want = str(m.get("transition_next") or "").strip()

        # 1) 高潮进门：跳切要「顿」，但 0 帧硬切在 25fps 上只是画面抽了一下。
        #    force_every_seam 时换成极短的闪白/闪黑（非重叠式，不吃时长）——
        #    「闪」本身就是顿挫，同时满足「两张图之间必有转场」。
        entry_climax = nxt["id"] in climax_ids and climax_profile == "JUMP_CUT_INSPECT"
        if entry_climax:
            if force_seam and transition_meta(climax_tr_name) is not None:
                m["transition_out"] = {
                    "name": climax_tr_name,
                    "dur_s": _clamp_dur({"dur_s": climax_tr_s},
                                        m["display_us"], nxt["display_us"]),
                    "overlap": transition_overlap(climax_tr_name),
                    "source": "climax_in",
                }
                tr_src["climax_in"] = tr_src.get("climax_in", 0) + 1
            else:
                m["transition_out"] = None
                tr_src["hard_cut"] += 1
            continue

        # 2) 章节尾：alpha 淡黑（渐黑 → 停 0.8s → 渐亮）本身就是过渡，
        #    再叠一个转场会两个效果打架。这条不算「漏配」。
        if i in dip_seams:
            m["transition_out"] = None
            tr_src["chapter_dip"] = tr_src.get("chapter_dip", 0) + 1
            continue

        # 3) 标注点名「硬切」：force_every_seam 时一律否决，落到下面的点名/规则链，
        #    最终拿到的是一个真转场。要恢复旧行为：transition.force_every_seam = false。
        if want in ("硬切", "none", "None", "无"):
            if force_seam:
                tr_src["hard_cut_vetoed"] = tr_src.get("hard_cut_vetoed", 0) + 1
                want = ""
            else:
                m["transition_out"] = None
                tr_src["hard_cut"] += 1
                continue

        # 2.5) Spec 口径：一律用默认转场（叠化 1.5s），不再看标注挑的那 453 种
        if force_default:
            name = str(tr_cfg.get("normal", "叠化"))
            meta = {**(transition_meta(name) or {}),
                    "dur_s": float(tr_cfg.get("normal_s", 1.5))}   # Spec 固定 1500ms
            m["transition_out"] = {
                "name": name,
                "dur_s": _clamp_dur(meta, m["display_us"], nxt["display_us"]),
                "overlap": transition_overlap(name),
                "source": "spec_default",
            }
            tr_src.setdefault("spec_default", 0)
            tr_src["spec_default"] += 1
            continue

        # 3) 标注点名的转场（LLM 从 453 种里挑的）
        meta = transition_meta(want) if want else None
        if meta is not None and allow_vip is False and meta["vip"]:
            meta = None
            tr_src["vip_blocked"] += 1
        if meta is not None:
            m["transition_out"] = {
                "name": want, "dur_s": _clamp_dur(meta, m["display_us"], nxt["display_us"]),
                "overlap": bool(meta["overlap"]), "source": "llm",
                "vip": bool(meta["vip"]),
            }
            tr_src["llm"] += 1
            continue
        if want:
            # 名字对不上（模型编的 / 清单没生成）→ 退回规则，不让整条片失败
            tr_src["invalid"] += 1
            m["transition_invalid"] = want

        # 4) 规则兜底：下一镜的 beat 决定软硬
        beat_pick = (by_beat.get(nxt.get("beat") or "") or {}) if by_beat else {}
        if not isinstance(beat_pick, dict):
            beat_pick = {}
        if beat_pick.get("name"):
            name = str(beat_pick["name"])
            m["transition_out"] = {"name": name,
                                   "dur_s": float(beat_pick.get("dur_s", 0.5)),
                                   "overlap": transition_overlap(name),
                                   "source": "by_beat", "by_beat": nxt.get("beat")}
            tr_src["by_beat"] += 1
        elif chapter_every and (i + 1) % chapter_every == 0:
            name = str(tr_cfg.get("chapter", "拉远"))
            m["transition_out"] = {"name": name,
                                   "dur_s": float(tr_cfg.get("chapter_s", 1.0)),
                                   "overlap": transition_overlap(name),
                                   "source": "chapter"}
            tr_src["chapter"] += 1
        else:
            name = str(tr_cfg.get("normal", "闪黑"))
            m["transition_out"] = {"name": name,
                                   "dur_s": float(tr_cfg.get("normal_s", 0.5)),
                                   "overlap": transition_overlap(name),
                                   "source": "normal"}
            tr_src["normal"] += 1

    # ---- 草稿模式：把重叠式转场降级成非重叠的 ----
    # 补偿量是「给画面预留被吃掉的时长」，配音轨在草稿里是固定的，预留了就永远补不回来。
    # 所以这里把每一处重叠接缝换成本片的兜底转场（默认「闪黑」，本身非重叠）。
    n_downgraded = 0
    fb_name = ""
    # 2026-11-13 按 Spec 放开：草稿模式也允许重叠转场（默认放开，见 jianying.draft_allow_overlap）
    if draft_mode and not allow_overlap:
        fb_name = str(tr_cfg.get("normal", "闪黑"))
        if transition_overlap(fb_name):          # 兜底转场本身不许重叠
            fb_name = "闪黑"
        fb_meta = transition_meta(fb_name) or {"dur_s": float(tr_cfg.get("normal_s", 0.5)),
                                               "overlap": False, "vip": False}
        for i, m in enumerate(shots_meta[:-1]):
            tr = m.get("transition_out")
            if not (tr and tr.get("overlap")):
                continue
            nxt = shots_meta[i + 1]
            n_downgraded += 1
            m["transition_out"] = {
                "name": fb_name,
                "dur_s": _clamp_dur(fb_meta, m["display_us"], nxt["display_us"]),
                "overlap": False, "source": "draft_fallback",
                "replaced": tr["name"],
            }
        if n_downgraded:
            tr_src["draft_fallback"] = n_downgraded

    # ---- 硬指标：除片尾外，每个接缝都必须有转场 ----
    # 「挂没挂上转场」不能靠人数 453 种名字去核。这里按接缝逐个数：章节尾的 alpha
    # 淡黑算过渡（它自己就是渐黑→停→渐亮），其余任何 None 都是漏配，直接报出来。
    n_seams_all = max(0, n - 1)
    bare_seams = [i for i, m in enumerate(shots_meta[:-1])
                  if not m.get("transition_out") and i not in dip_seams]
    n_seam_tr = sum(1 for m in shots_meta[:-1] if m.get("transition_out"))

    # ---- 逐镜切段 + 运镜 ----
    seed = str((motion_cfg.get("scheduler") or {}).get("seed") or "silver-radio")
    cycle_state = {"i": 0, "last": "", "rng": random.Random(seed),
                   "chain_image": "", "chain_end": None}
    cursor_us = 0
    out_shots: list[dict] = []
    crop_shots = 0
    for i, (s, m) in enumerate(zip(shots, shots_meta)):
        climax = "jump" if (s["id"] in climax_ids
                            and climax_profile == "JUMP_CUT_INSPECT") else ""
        img_path = str(project.image_path(s["id"]).resolve())
        # A1：有 crop 的镜由 crop 驱动（固定 2 段），其余完全走原来的 5 秒均分
        # + 接力链，一个字节都不改。crop 镜也不再参与高潮跳切：两种可见跳变
        # 叠在同一镜里会互相打架。
        crop = str(s.get("crop") or "none").strip().lower()
        if crop in ("macro_bl", "macro_br", "macro_center"):
            crop_shots += 1
            segs = _crop_segments(s, crop=crop, cfg=motion_cfg,
                                  state=cycle_state)
        else:
            segs = _shot_segments(s, climax=climax, chapter_end=(i in dip_seams),
                                  cfg=motion_cfg, state=cycle_state,
                                  beat=m.get("beat") or "",
                                  intent=str(m.get("motion_intent") or ""),
                                  image_key=img_path)
        # 补偿：把重叠转场的时长加在**这一镜最后一段**上。
        # 只在显式打开 compensate_overlap 时做——见 config 里那段「想用叠化」的说明。
        tr = m["transition_out"]
        comp = _us(tr["dur_s"]) if (tr and tr["overlap"] and compensate) else 0
        segs[-1]["dur_us"] += comp

        for seg in segs:
            seg["start_us"] = cursor_us
            cursor_us += seg["dur_us"]

        out_shots.append({
            "id": s["id"],
            "category": s["category"],
            "beat": m.get("beat") or "",
            "emphasis": m.get("emphasis", 0),
            "image": img_path,
            "display_start_s": _sec(m["display_start_us"]),
            "display_s": _sec(m["display_us"]),
            "start_s": 0.0,          # 下面统一回填（此处的 start 要等分段排完才知道）
            "climax": climax,
            "dip": i in dip_seams,
            "scene_audio": m.get("scene_audio") or "",
            "motion_intent": m.get("motion_intent") or "",
            "sfx_note": m.get("sfx") or "",
            "sweep": bool(m.get("sweep")),      # 扫光判定（透传给 atmosphere.build_sweep）
            "sweep_known": bool(m.get("sweep_known")),
            "segments": segs,
            "transition_out": tr,
            "subtitle_lines": [[round(float(a), 3), round(float(b), 3), str(t)]
                               for a, b, t in (s.get("subtitle_lines") or [])],
        })

    # 重新写一遍 start_s（上面循环里 m 还没有 start_us）
    for sh in out_shots:
        sh["start_s"] = _sec(sh["segments"][0]["start_us"])

    # ---- 黑场呼吸：alpha 跨两刀（尾刀渐黑 → 首刀停 0.8s → 渐亮） ----
    n_dip = 0
    for i in sorted(dip_seams):
        cur, nxt = out_shots[i], out_shots[i + 1]
        if not cur["segments"] or not nxt["segments"]:
            continue
        tail_seg, head_seg = cur["segments"][-1], nxt["segments"][0]
        tail_a, head_a = _dip_alpha(tail_seg["dur_us"], head_seg["dur_us"], motion_cfg)
        if tail_a and head_a:
            tail_seg["alpha"] = tail_a
            head_seg["alpha"] = head_a
            n_dip += 1

    # ---- 配音切片：只在「场景音变了」的地方下刀 ----
    # 54 镜逐镜切会把配音轨剁成 54 段（剪映里难看，也白白多 53 个解码接缝）。
    # 相邻同效果的镜合并成一条，切点只出现在效果变化处，通常只有十几刀。
    # 草稿模式不切：配音轨是草稿里现成的 180 段，切开就断了 tts_auto_update，
    # 场景音也无从挂（它是挂在配音片段上的效果，不是独立素材）。
    audio_on = bool(audio_cfg.get("enabled", True)) and not draft_mode
    voice_runs: list[dict] = []
    if audio_on:
        for sh in out_shots:
            sc = sh.get("scene_audio") or ""
            start_us = int(round(sh["display_start_s"] * US))
            dur_us = int(round(sh["display_s"] * US))
            if (voice_runs and voice_runs[-1]["scene_audio"] == sc
                    and voice_runs[-1]["start_us"] + voice_runs[-1]["dur_us"] == start_us):
                voice_runs[-1]["dur_us"] += dur_us
                voice_runs[-1]["to_shot"] = sh["id"]
            else:
                voice_runs.append({"start_us": start_us, "dur_us": dur_us,
                                   "scene_audio": sc,
                                   "from_shot": sh["id"], "to_shot": sh["id"]})

    # 剪映草稿模式：工程里那份 voice.wav（若有）是导出时的合并音频，与草稿的 180 段
    # 并非同一时间轴。配音轨原样留着，画面/音效另铺，所以计划里不带 voice 路径。
    voice = None if draft_mode else (project.voice if project.voice.is_file() else None)
    # 音效落点用**净显示时间轴**：观众听到的配音是 0→1632s 连贯的一条，
    # 剪映把重叠转场压掉之后画面也回到这个长度，两者才对得上。见文件头「时间轴口径」。
    display_marks = [{"id": sh["id"],
                      "display_start_us": int(round(sh["display_start_s"] * US)),
                      "display_us": int(round(sh["display_s"] * US)),
                      "beat": sh.get("beat") or "",
                      "emphasis": sh.get("emphasis", 0),
                      # 镜内字幕行（相对本镜起点的秒数）——音效落点要据此挑「气口」，
                      # 见 _breath_offset()。没有它只能一律放在镜起点，必然压字。
                      "subtitle_lines": sh.get("subtitle_lines") or [],
                      "sfx": sh.get("sfx_note") or ""}
                     for sh in out_shots]
    sfx = _sfx_plan(display_marks, total_us, sfx_cfg, climax_ids)
    sfx_notes, sfx_note_stats = _sfx_from_notes(display_marks, sfx_cfg, total_us, sfx)
    if sfx_notes:
        sfx = sorted(sfx + sfx_notes, key=lambda c: (c["start_us"], c["kind"]))

    # ---- 空气层 / 扫光（素材库见 D:/mywork/Tools/jianying/模板/模板索引.json）----
    # 浮尘是「全片一层」，按镜头画面的冷暖决定用哪个素材、给多少不透明度；
    # 扫光只按叙事节点挂，不看画面。两者都是叠加素材，不替换画面。
    atmo = atmosphere.build(out_shots, edit.get("atmosphere") or {}, total_us)
    sweep = atmosphere.build_sweep(out_shots, edit.get("light_sweep") or {},
                                   total_us, chapter_every)

    seg_count = sum(len(sh["segments"]) for sh in out_shots)
    # 接力自检：同图接缝处四元组是否真的咬住了（C0）。
    # 这是「同景别跳帧」唯一的硬指标，每次出计划都量一遍，退化立刻看得见。
    # 高潮镜的 1.0→1.65 是**故意**跳的，不算在内。
    n_seam = n_seam_bad = 0
    for sh in out_shots:
        gs = sh["segments"]
        # 两类**故意**不连续，不计入退化：
        #   · 高潮跳切：全景 → 特写是可见跃迁，本来就要跳；
        #   · CROP 镜：特写 1.80 → 全景 1.10，景别跃迁同理（`_crop_segments` 明说不做 C0）。
        # 之前只排除了前者，12 个 crop 镜被算成「接力断裂」，摘要里一直挂着 9~12 个假警报。
        if (sh.get("climax") == "jump"
                or str((gs[0] if gs else {}).get("motion") or "").startswith("CROP_")):
            continue
        for a, b in zip(gs, gs[1:]):
            n_seam += 1
            if max(abs(b[k][0][1] - a[k][-1][1])
                   for k in ("scale", "pos_x", "pos_y", "rot")) > 1e-4:
                n_seam_bad += 1
    motion_hist: dict[str, int] = {}
    for sh in out_shots:
        for seg in sh["segments"]:
            motion_hist[seg["motion"]] = motion_hist.get(seg["motion"], 0) + 1
    # 静止自检：用户口径是「不可以有静止的画面」。这里量的是**整段位移**，
    # 不是瞬时速度 —— 换向处的短暂减速是运镜常态，但一段 8~10 秒纹丝不动
    # 就是事故（旧版 22 段这么来的）。摘要里出一行，退化一眼可见。
    n_still = 0
    for sh in out_shots:
        for seg in sh["segments"]:
            ds = abs(seg["scale"][-1][1] - seg["scale"][0][1])
            dp = (abs(seg["pos_x"][-1][1] - seg["pos_x"][0][1])
                  + abs(seg["pos_y"][-1][1] - seg["pos_y"][0][1])) / 2.0
            if ds + dp < 2e-4:
                n_still += 1
    # 「有快有慢」的实测：每段的位移速率（库单位/秒）。
    # 全片只有一个值 = 变速没生效；max/min ≥ 1.5 才算真的分档。
    seg_rates: list[float] = []
    for sh in out_shots:
        for seg in sh["segments"]:
            sec = seg["dur_us"] / US
            if sec <= 0.1:
                continue
            ds = abs(seg["scale"][-1][1] - seg["scale"][0][1])
            dp = (abs(seg["pos_x"][-1][1] - seg["pos_x"][0][1])
                  + abs(seg["pos_y"][-1][1] - seg["pos_y"][0][1])) / 2.0
            seg_rates.append((ds + dp) / sec)
    seg_rates.sort()
    def _pct(f: float) -> float:
        if not seg_rates:
            return 0.0
        return round(seg_rates[min(len(seg_rates) - 1, int(len(seg_rates) * f))], 4)
    # 用 p10/p90 而不是 min/max：crop 镜的 40 秒全景段（1.10→1.04）和黑场
    # 渐黑段的速率天然接近 0，拿它们算比值会得到「121×」这种没意义的数字。
    rate_lo = _pct(0.10)
    rate_hi = _pct(0.90)
    tr_hist: dict[str, int] = {}
    n_overlap = 0
    for sh in out_shots:
        tr = sh.get("transition_out")
        if tr:
            tr_hist[tr["name"]] = tr_hist.get(tr["name"], 0) + 1
            if tr.get("overlap") and compensate:
                n_overlap += 1
    scene_hist: dict[str, int] = {}
    for sh in out_shots:
        sc = sh.get("scene_audio") or ""
        if sc:
            scene_hist[sc] = scene_hist.get(sc, 0) + 1

    # 全片字幕行：锚**配音 cue**，不锚分镜。S6 模板模式拿它重建字幕轨——
    # 模板里的字幕是「一个配音段一条」（中位 35 字 / 9 秒），太太太长。
    subs = shots_mod.build_all_subtitle_lines(project)

    # 台标分档：白色台标在亮背景上没有对比度（白对白），柔影救不了，只有硬描边管用；
    # 但硬边在暗场像贴纸。所以按每镜 luma 切换素材，切换点落在镜头边界（画面本来在换）。
    logo_plan = dict(logo_cfg)
    _hi = logo_plan.get("bright_path")
    if _hi and logo_plan.get("enabled", True):
        _th = float(logo_plan.get("bright_luma_threshold") or 115)
        _segs = []
        for _s in (atmo.get("segments") or []):
            _segs.append({
                "start_us": int(_s["start_us"]), "dur_us": int(_s["dur_us"]),
                "path": _hi if float(_s.get("luma") or 0) >= _th else logo_plan.get("path"),
                "luma": round(float(_s.get("luma") or 0), 1),
            })
        if _segs:
            logo_plan["segments"] = _segs

    plan = {
        "version": "silver-radio-4",
        "project": project.name,        "canvas": {"width": canvas["canvas_width"],
                   "height": canvas["canvas_height"],
                   "fps": canvas["fps"]},
        "voice": str(voice.resolve()) if voice else "",
        "voice_duration_s": _sec(total_us),
        "bgm": {"path": video.get("bgm_path") or "",
                "db": float(video.get("bgm_db", -26.0)),
                "loop": bool(video.get("bgm_loop", True))},
        "subtitle": {
            "size": video["subtitle_size"],
            "color": video["subtitle_color"],
            "bold": video["subtitle_bold"],
            "align": video["subtitle_align"],
            "border_width": video["subtitle_border_width"],
            "transform_y": video["subtitle_transform_y"],
        },
        "shots": out_shots,
        # `subs` 是切好的短句（lines/cues）；`style` 是**草稿字幕**要吃的那几个
        # 覆盖值——模板母版自带 5.85 / y=-0.7719，重建时用这里的值盖掉。
        "subtitles": {**subs, "style": {
            "font_size": float(video.get("subtitle_font_size") or 6.0),
            "transform_x": 0.0,
            "transform_y": float(video["subtitle_transform_y"]),
            "fill_color": list(video.get("subtitle_color") or [1.0, 1.0, 1.0]),
            "stroke_width": (float(video["subtitle_stroke_width"])
                             if video.get("subtitle_stroke_width") is not None else None),
        }},
        "logo": logo_plan,
        "voice_runs": voice_runs,
        "sfx": sfx,
        "particle": dict(edit.get("particle") or {}),
        "atmosphere": atmo,
        "light_sweep": sweep,
        "draft_allow_overlap": allow_overlap,
        "stats": {
            "shots": len(out_shots),
            "segments": seg_count,
            "crop_shots": crop_shots,                 # A1 由 crop 驱动的镜数
            "crop_max_scale": CROP_MAX_SCALE,        # 供复核「越过 caps 是有意的」
            "climax_ids": sorted(climax_ids),
            "climax_source": "annotation" if ann else "equal-spacing",
            "annotation_source": ann_src,
            "beat_hist": {b: sum(1 for sh in out_shots if sh.get("beat") == b)
                          for b in ("setup", "tension", "reveal", "release")},
            "motion_hist": motion_hist,
            "transitions": tr_hist,
            "transition_source": tr_src,
            # 接缝全覆盖自检：「每张图之间必须有转场」的硬指标。
            # bare_count > 0 说明有接缝是 0 帧硬切，属漏配（章节尾 alpha 不算）。
            "seams": {"total": n_seams_all,
                      "with_transition": n_seam_tr,
                      # 走 dip 分支的**实际**数量（dip_seams 里有 1 处可能被
                      # jump 进门抢先挂了闪白，记 len(dip_seams) 会和 with_transition 重复计数）
                      "chapter_dip": int(tr_src.get("chapter_dip") or 0),
                      "bare_count": len(bare_seams),
                      "bare": bare_seams[:12]},
            "overlap_compensated": n_overlap,
            "draft_mode": draft_mode,
            "dip_black": n_dip,
            "motion_profiles": sorted((motion_cfg.get("profiles") or {}).keys()),
            "easing": str(motion_cfg.get("easing", "linear")),
            "transition_downgraded": n_downgraded,
            "transition_fallback": fb_name,
            "scene_audio_applied": not draft_mode,
            "scene_audio": scene_hist,
            "scene_dropped": scene_drop,
            "voice_runs": len(voice_runs),
            "audio_source": voice_state.get("audio_source") or "file",
            "booms": sum(1 for c in sfx if c["kind"] == "boom"),
            "wind_pieces": sum(1 for c in sfx if c["kind"] == "wind"),
            "wind_swells": sum(1 for c in sfx if c["kind"] == "wind_swell"),
            "sfx_auto": bool(sfx_cfg.get("auto", True)),
            "sfx_notes": sfx_note_stats,
            "motion_from_intent": int(cycle_state.get("from_intent") or 0),
            "chain": {
                "enabled": bool((motion_cfg.get("chain") or {}).get("enabled", True)),
                "jump": bool(((motion_cfg.get("chain") or {}).get("jump") or {})
                             .get("enabled")),
                "seams": n_seam,
                "jumps": n_seam_bad,
                "still": n_still,
                "speed": float(motion_cfg.get("speed") or 1.0),
                # 逐刀变速：序列本身（供复核）＋实测速率区间（证明真的跑开了）
                "tempo": {
                    "enabled": bool((motion_cfg.get("tempo") or {}).get("enabled", True)),
                    "speeds": [float(x) for x in
                               ((motion_cfg.get("tempo") or {}).get("speeds") or [])],
                    "seg_jitter": float((motion_cfg.get("tempo") or {})
                                        .get("seg_jitter", 0.0) or 0.0),
                    "rate_min": rate_lo, "rate_max": rate_hi,
                },
            },
            "compensation_s": round((cursor_us - total_us) / US, 3),
            "timeline_s": _sec(cursor_us),
            "atmosphere": atmo.get("stats") or {"enabled": False},
            "light_sweep": sweep.get("stats") or {"enabled": False},
        },
    }
    return plan


def _chain_line(c: dict) -> str:
    """摘要里的一行「接力自检」。跳变数 / 静止段不为 0 就是在退化，一眼看见。"""
    still = int(c.get("still") or 0)
    spd = float(c.get("speed") or 1.0)
    tag = f"；运镜 ×{spd:g}" if abs(spd - 1.0) > 1e-9 else ""
    still_s = "无静止画面" if still == 0 else f"{still} 段静止（检查 chain.min_move）"
    # 变速实测：全片速率只有一个值就是没生效。快慢比 < 1.5 说明变速被
    # `_total_fit` 的等比压缩吃掉了（链内总行程撞安全区），要调 tempo 幅度。
    tp = c.get("tempo") or {}
    tempo_s = ""
    if tp.get("enabled") and tp.get("speeds"):
        r0 = float(tp.get("rate_min") or 0)
        r1 = float(tp.get("rate_max") or 0)
        ratio = (r1 / r0) if r0 > 1e-6 else 0.0
        tempo_s = (f"；逐刀变速 {len(tp['speeds'])} 档（实测速率 {r0:g}~{r1:g}，"
                   f"快慢 {ratio:.2f}×" + ("" if ratio >= 1.5 else "，偏平") + "）")
    if not c.get("enabled"):
        return (f"运镜接力：已关闭（每刀各自从 profile 绝对端点起跑，"
                f"会出现同景别跳帧）；{still_s}{tempo_s}")
    seams, jumps = int(c.get("seams") or 0), int(c.get("jumps") or 0)
    if not seams:
        return f"运镜接力：无同图接缝（每镜一刀）；{still_s}{tempo_s}{tag}"
    ok = "全部连续" if jumps == 0 else f"{jumps} 个不连续（检查 chain 配置）"
    tail = "；焦段跃迁已开" if c.get("jump") else ""
    return f"运镜接力：{seams} 个同图接缝，{ok}；{still_s}{tempo_s}{tail}{tag}"


def summarize(plan: dict) -> str:
    st = plan["stats"]
    hist = " ".join(f"{k}:{v}" for k, v in sorted(st["motion_hist"].items()))
    beats = " ".join(f"{k}:{v}" for k, v in st.get("beat_hist", {}).items() if v)
    tsrc = st.get("transition_source") or {}
    trs = " ".join(f"{k}:{v}" for k, v in
                   sorted((st.get("transitions") or {}).items(), key=lambda x: -x[1])[:6])
    n_kind = len(st.get("transitions") or {})
    src = st.get("climax_source") or "?"
    src_txt = f"标注 source={st.get('annotation_source') or '?'}" \
        if src == "annotation" else "等距（无标注）"
    scenes = " ".join(f"{k}:{v}" for k, v in
                      sorted((st.get("scene_audio") or {}).items(), key=lambda x: -x[1])[:5])
    n_scene = sum((st.get("scene_audio") or {}).values())
    # 音效：2026-11-14 起只保留「标注音效」（LLM 从工具层 21 条里按文稿挑）；
    # 自造的鼓/风是一套不看文稿的定时器，`sfx.auto=false` 后恒为 0，摘要里明说停用。
    sn = st.get("sfx_notes") or {}
    if st.get("sfx_auto"):
        sfx_txt = (f"音效：鼓声 {st['booms']} 下 / 风声底 {st['wind_pieces']} 段 / "
                   f"渐强 {st['wind_swells']} 处")
    else:
        sfx_txt = "音效：自造鼓/风已停用"
    sfx_txt += f"；标注音效 {sn.get('used', 0)} 条"
    if sn.get("forced_opener"):
        sfx_txt += "（开场 opener 由程序兜底）"
    extra = [f"{k} {sn[k]}" for k in ("dup", "clash", "invalid") if sn.get(k)]
    if extra:
        sfx_txt += f"（跳过：{'、'.join(extra)}）"
    if not sn.get("enabled", True):
        sfx_txt += "（sfx.enabled=false，一条都没挂）"
    # 剪映草稿模式下配音是草稿里现成的 180 段，S6 只加画面与音效轨，配音不切不改
    voice_txt = ("配音轨：用草稿原音轨（180 段不切不改）"
                 if st.get("draft_mode") or st.get("audio_source") == "jianying"
                 else f"配音轨 {st.get('voice_runs', 1)} 段")
    scene_txt = (f"场景音 0 镜（草稿模式挂不上：它是配音片段上的效果，"
                 f"标注里点过的 {n_scene} 镜需在剪映里手动加）"
                 if st.get("draft_mode") else f"场景音 {n_scene} 镜：{scenes or '—'}")
    down = st.get("transition_downgraded") or 0
    rule_n = (tsrc.get("by_beat", 0) + tsrc.get("chapter", 0)
              + tsrc.get("normal", 0) + tsrc.get("spec_default", 0))
    seams = st.get("seams") or {}
    seam_txt = ""
    if seams:
        bare = int(seams.get("bare_count") or 0)
        seam_txt = (f"；接缝 {seams.get('with_transition', 0)}/{seams.get('total', 0)} 挂了转场"
                    + (f"＋{seams.get('chapter_dip')} 处黑场呼吸" if seams.get("chapter_dip") else "")
                    + ("" if bare == 0 else f"，⚠ {bare} 处仍是 0 帧硬切"))
    lines = [
        f"分镜 {st['shots']} 镜 → 画面 {st['segments']} 段（{hist}）"
        f"；接力链内 Hermite 切线缓动，单刀 {st.get('easing') or 'linear'}"
        f"；黑场呼吸 {st.get('dip_black', 0)} 处",
        _chain_line(st.get("chain") or {}),
        f"净时长 {plan['voice_duration_s']:.3f}s；转场补偿 +{st['compensation_s']:.3f}s "
        f"→ 草稿轨长 {st['timeline_s']:.3f}s（重叠接缝 {st.get('overlap_compensated', 0)} 处"
        + (f"；{down} 处重叠转场已降级为「{st.get('transition_fallback') or '闪黑'}」，"
           f"草稿模式下时间轴必须与配音严格一致" if down else "") + "）",
        f"高潮镜 {st['climax_ids']}（来源：{src_txt}）",
        f"叙事节拍 {beats or '—'}",
        f"转场 {n_kind} 种：{trs or '—'}"
        f"（Spec 默认 {tsrc.get('spec_default', 0)} / LLM 选 {tsrc.get('llm', 0)}"
        f" / 规则 {rule_n - tsrc.get('spec_default', 0)} / 硬切 {tsrc.get('hard_cut', 0)}"
        f" / 跳切进门 {tsrc.get('climax_in', 0)}"
        + (f" / 硬切被否 {tsrc['hard_cut_vetoed']}" if tsrc.get("hard_cut_vetoed") else "")
        + (f" / 名字无效 {tsrc['invalid']}" if tsrc.get("invalid") else "")
        + f"）{seam_txt}",
        f"{scene_txt}；{voice_txt}",
        sfx_txt,
        _atmo_line(st),
    ]
    return "\n".join(lines)


def _atmo_line(st: dict) -> str:
    """空气层 / 扫光的一行摘要。没开就明说，别让人以为忘了配。"""
    a = st.get("atmosphere") or {}
    s = st.get("light_sweep") or {}
    if not a.get("enabled"):
        air = "空气层：关"
    else:
        files = a.get("files") or ({a["file"]: a.get("segments", 0)} if a.get("file") else {})
        desc = " + ".join(f"{str(n).replace('.mp4', '')}×{c}" for n, c in files.items()) or "?"
        op = _op_range(a)
        air = (f"空气层：逐图 {a.get('segments')} 段 × {op}"
               f"（{desc}；L {a.get('luma_min')}~{a.get('luma_max')}，R/B 中位 {a.get('rb_median')}）")
    if not s.get("enabled"):
        sw = "扫光：关"
    elif s.get("no_sweep_field"):
        # 老工程的 shots.json 没有 sweep 字段 —— 0 处不是「没配」，是「没法判」
        sw = ("扫光：0 处（这批 shots 没有 sweep 字段，先跑 "
              "py -m silver_radio sweep <剧> --write 回填）")
    else:
        why = s.get("why") or {}
        if isinstance(why, dict) and why.get("every_image"):
            tag = "每图一次（旧口径）"
        elif isinstance(why, dict) and set(why) == {"sweep"}:
            tag = "按镜头判定"
        elif isinstance(why, dict):
            tag = "/".join(why.keys())
        else:
            tag = "/".join(str(x) for x in (why or []))
        sw = f"扫光：{s.get('cues')} 处 × {_op_range(s)}（{tag}）"
    return f"{air}；{sw}"


def _op_range(st: dict) -> str:
    """不透明度是逐图算的，摘要里给区间而不是一个数字（0.12~0.19）。"""
    lo, hi = st.get("opacity_min"), st.get("opacity_max")
    if lo is None or hi is None:
        return str(st.get("opacity"))
    return f"{lo}" if abs(float(hi) - float(lo)) < 0.005 else f"{lo}~{hi}"
