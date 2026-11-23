"""空气层（浮尘）与扫光的排轨计划。

三层分工，改任何一层都不该牵动另一层：

  工具层  D:/mywork/Tools/jianying/模板/模板索引.json
          素材库的客观参数：容器尺寸、内容时长、亮度/色温/覆盖率、循环闭合度、物理约束。
          只存事实，不含任何「该用哪个 / 用多少」的判断。多个项目共用。

  项目层  config/atmosphere_rules.json
          本项目的决策：冷暖阈值、候选素材、不透明度区间与明暗调整幅度、
          是否按调性分裂、扫光挂点与次数上限、冲突表。

  本文件  只做搬运：读上面两份，算出一串「某段用什么素材、多少不透明度」，
          交给 tools/draft_exporter.py 写进草稿。这里不写死任何素材文件名或阈值。

三条来自工具层约束（constraints）的硬事实，本文件必须遵守：
  1. content_then_fill —— 四个文件内容只在前 2.8~29.3 秒，之后是纯黑填充，
     取源长度只能用 content_s，用总时长会取到黑段。
  2. resolution_1280x720 —— 素材 720p，缩放倍数由画布宽 / 1280 算出，不写死。
  3. base_is_colored_black —— 底色带色偏，混合模式固定滤色（rules.canvas.blend）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_INDEX = "D:/mywork/Tools/jianying/模板/模板索引.json"
DEFAULT_RULES = Path(__file__).resolve().parents[1] / "config" / "atmosphere_rules.json"


def _load_json(p: Path | str | None) -> dict | None:
    if not p:
        return None
    path = Path(str(p))
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_index(cfg: dict) -> dict | None:
    """工具层：素材客观参数表。"""
    return _load_json(cfg.get("index") or DEFAULT_INDEX)


def load_rules(cfg: dict) -> dict:
    """项目层：本项目的决策规则。cfg.rules 可指向别的文件（换项目时指向自己那份）。

    相对路径按项目根解析，这样配置里能写 config/atmosphere_rules.json 这种短路径，
    不依赖启动时的工作目录。
    """
    p = Path(str(cfg.get("rules") or DEFAULT_RULES))
    if not p.is_absolute():
        p = Path(__file__).resolve().parents[1] / p
    return _load_json(p) or {}


def _asset(index: dict, name: str) -> dict | None:
    for a in index.get("assets") or []:
        if a.get("file") == name:
            return a
    return None


def _content_s(asset: dict) -> float:
    """有效内容时长。工具层用 content_s；兼容旧字段名 loop_s。"""
    for k in ("content_s", "loop_s"):
        try:
            v = asset.get(k)
            if v:
                return float(v)
        except Exception:
            continue
    return 30.0


def _scale_for(rules: dict, asset: dict) -> float:
    """缩放倍数 = 画布宽 / 素材原生宽。工具层约束 resolution_1280x720。"""
    canvas_w = float((rules.get("canvas") or {}).get("w") or 2560)
    asset_w = float(((asset.get("container") or {}).get("w")) or 1280)
    return round(canvas_w / asset_w, 4) if asset_w else 1.0


#: 图片调子缓存：浮尘与扫光都要逐图测亮度，两次各读一遍 54 张 2.5K 图是白费。
#: key 带 mtime，图重出了会自动失效。
_TONE_CACHE: dict[tuple[str, float], tuple[float, float]] = {}


def shot_tone(path: str | Path) -> tuple[float, float] | None:
    """测一张分镜图的 (亮度 L, 色温比 R/B)。

    缩到 64px 长边，L = 0.299R+0.587G+0.114B 均值，R/B 用三通道均值相除。
    缩这么小是因为只关心整体调子；54 张 2.5K 图跑下来不到 1 秒。

    **只用 Pillow，不依赖 numpy**：2026-11-14 实测本机没装 numpy，早先这里
    `import numpy` 抛异常被 `except: return None` 吞掉，54 张图全判成「读不了」，
    于是浮尘整条轨静默不建（plan 里 atmosphere.enabled=False，
    错误文案还骗人地说「没有可分析的分镜图」）。ImageStat 算通道均值足够。
    """
    try:
        from PIL import Image, ImageStat
    except Exception:
        return None
    p = Path(str(path))
    if not p.is_file():
        return None
    try:
        key = (str(p.resolve()), p.stat().st_mtime)
    except OSError:
        key = (str(p), 0.0)
    hit = _TONE_CACHE.get(key)
    if hit:
        return hit
    try:
        im = Image.open(p).convert("RGB")
        im.thumbnail((64, 64))
        r, g, b = ImageStat.Stat(im).mean[:3]
    except Exception:
        return None
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    rb = (r / b) if b > 1e-6 else 9.0
    _TONE_CACHE[key] = (luma, rb)
    return luma, rb


def _opacity_by_luma(anchors: list, luma: float) -> float | None:
    """把 anchors（[{"luma":x,"value":y}, ...]）当作折线，按画面亮度取不透明度。

    为什么不写成「暗档 12~14 / 亮档 18~20」两段常量：两张相邻的图如果一张 L=59、
    一张 L=61，硬阈值会让浮尘从 12% 跳到 18%，切镜那一瞬间能看见画面「突然起雾」。
    折线插值在两端仍然严格等于用户给的值，中间过渡。
    """
    pts: list[tuple[float, float]] = []
    for a in anchors or []:
        try:
            pts.append((float(a.get("luma")), float(a.get("value"))))
        except Exception:
            continue
    if not pts:
        return None
    pts.sort()
    if luma <= pts[0][0]:
        return pts[0][1]
    if luma >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= luma <= x1:
            if x1 <= x0:
                return y1
            return y0 + (y1 - y0) * (luma - x0) / (x1 - x0)
    return pts[-1][1]


def _opacity_of(spec: Any, luma: float, fallback: float = 0.1) -> float:
    """统一的不透明度取值：三种写法都认。

    · 数字           → 老式标量，直接用（cfg 里临时试参数走这条）
    · {"fixed": 0.x} → 全片强制
    · {"anchors": …} → 按画面亮度插值
    """
    if isinstance(spec, (int, float)):
        return float(spec)
    if not isinstance(spec, dict):
        return fallback
    fixed = spec.get("fixed")
    if fixed is not None:
        return float(fixed)
    v = _opacity_by_luma(spec.get("anchors") or [], luma)
    return float(v) if v is not None else fallback


def _opacity_for(asset: dict, luma: float, rules: dict, cfg: dict) -> float:
    """按 rules 算浮尘的不透明度。

    优先级：cfg.opacity（调试用）> rules.dust.opacity.fixed > anchors 插值
    > 老的 per_file + luma_adjust（兼容旧规则文件）。
    """
    oc = ((rules.get("dust") or {}).get("opacity")) or {}
    if cfg.get("opacity") is not None:
        op = float(cfg["opacity"])
    elif oc.get("fixed") is not None:
        op = float(oc["fixed"])
    else:
        op = _opacity_by_luma(oc.get("anchors") or [], luma)
        if op is None:
            # 旧规则文件（没有 anchors）：取素材区间中值 + 明暗微调
            pair = (oc.get("per_file") or {}).get(asset.get("file") or "") or [0.1, 0.1]
            try:
                lo, hi = float(pair[0]), float(pair[1])
            except Exception:
                lo, hi = 0.1, 0.1
            if hi < lo:
                lo, hi = hi, lo
            op = (lo + hi) / 2.0
            for adj in oc.get("luma_adjust") or []:
                try:
                    kind = adj.get("when")
                    val, delta = float(adj.get("value")), float(adj.get("delta"))
                except Exception:
                    continue
                if kind == "luma_lt" and luma < val:
                    op += delta
                elif kind == "luma_gt" and luma > val:
                    op += delta
            op = max(lo, min(op, hi))

    cap = (oc.get("hard_max") if oc.get("hard_max") is not None
           else cfg.get("max_opacity"))
    if cap is not None:
        op = min(op, float(cap))
    return max(0.0, op)


def build(shots: list[dict], cfg: dict, total_us: int) -> dict:
    """生成 plan['atmosphere']。

    shot 需带 image（分镜图路径）与 display_start_s。返回:
      {enabled, scale, blend, segments: [{start_us, dur_us, file, path, opacity,
       loop_s, loop_us, scale}], stats: {...}}
    段首尾相接覆盖整条时间线；导出器只按段铺，不再做判断。
    """
    if not cfg.get("enabled"):
        return {"enabled": False}

    index = load_index(cfg)
    if not index:
        return {"enabled": False, "error": "素材索引不存在"}
    rules = load_rules(cfg)
    if not rules:
        return {"enabled": False, "error": "规则文件不存在"}

    canvas = rules.get("canvas") or {}
    blend = str(canvas.get("blend") or cfg.get("blend") or "滤色")

    sel = ((rules.get("dust") or {}).get("select") or {})
    warm_rb = float(sel.get("warm_rb") or 1.15)
    cool_rb = float(sel.get("cool_rb") or 0.95)
    by_tone = sel.get("by_tone") or {}

    def _pick(tone: str) -> str | None:
        slot = by_tone.get(tone) or {}
        return slot.get("首选") or slot.get("次选")

    def _tone_of(rb: float) -> str:
        return "warm" if rb > warm_rb else ("cool" if rb < cool_rb else "neutral")

    mode = str(cfg.get("mode") or "auto").strip()

    # ---- 1. 逐图测调子（一张图 = 一个连续时间段；一图被切成多段运镜，但这里只按图分） ----
    tones: dict[int, tuple[float, float]] = {}
    for idx, s in enumerate(shots):
        t = shot_tone(s.get("image") or "")
        if t:
            tones[idx] = t
    if not tones:
        # 别再把「读不了」笼统说成「没有图」——那样人会去翻 images/，
        # 而真正的原因可能是 Pillow 没装 / 图是占位假 PNG / 路径不对。
        imgs = [str(s.get("image") or "") for s in shots]
        n_has = sum(1 for p in imgs if p and Path(p).is_file())
        if n_has:
            return {"enabled": False,
                    "error": f"{n_has} 张分镜图存在但读不出来（Pillow 未装或图片损坏），"
                             f"浮尘无法按画面冷暖选素材"}
        return {"enabled": False,
                "error": "分镜里没有可用的图片路径（images/ 还没出图？），浮尘未建"}

    lumas = sorted(v[0] for v in tones.values())
    rbs = sorted(v[1] for v in tones.values())
    luma_med = lumas[len(lumas) // 2]
    rb_med = rbs[len(rbs) // 2]
    n_warm = sum(1 for _, rb in tones.values() if rb > warm_rb)
    n_cool = sum(1 for _, rb in tones.values() if rb < cool_rb)

    # ---- 2. 固定素材模式（cfg.mode 填文件名）：全片用它，但仍逐图分段 ----
    fixed_file = ""
    if mode not in ("auto", "", "on"):
        fixed_file = mode if _asset(index, mode) else mode + ".mp4"
        if not _asset(index, fixed_file):
            return {"enabled": False, "error": f"索引里没有 {mode}"}

    scale_ref = _asset(index, fixed_file) or {}
    scale = _scale_for(rules, scale_ref) if scale_ref else _scale_for(rules, {"container": {"w": 1280}})
    root = Path(str(cfg.get("root") or index.get("root") or ""))

    def _seg(a: int, b: int, name: str, opacity: float, luma: float | None = None) -> dict:
        a_asset = _asset(index, name) or {}
        c_s = _content_s(a_asset)
        seg = {
            "start_us": a,
            "dur_us": max(0, b - a),
            "file": name,
            "path": str(root / name),
            "opacity": round(opacity, 3),
            "loop_s": round(c_s, 2),
            "loop_us": int(c_s * 1_000_000),
            "scale": _scale_for(rules, a_asset),
            "blend": blend,
        }
        if luma is not None:
            # 留档：验收时能直接看出「这一段为什么给 12%」是这张图 L=20.6
            seg["luma"] = round(float(luma), 1)
        return seg

    # ---- 3. 逐图一段：边界对齐图片，素材短于图片则循环补、长则裁 ----
    segments: list[dict] = []
    file_hist: dict[str, int] = {}
    for idx, s in enumerate(shots):
        start = int(round(float(s.get("display_start_s") or 0) * 1_000_000))
        dur = int(round(float(s.get("display_s") or 0) * 1_000_000))
        if dur <= 0:
            continue
        t = tones.get(idx)
        if fixed_file:
            name = fixed_file
        else:
            tone = _tone_of(t[1] if t else rb_med)
            name = _pick(tone) or _pick("warm")
            if not name:
                return {"enabled": False, "error": "rules.dust.select.by_tone 没有配任何候选"}
        asset = _asset(index, name) or {}
        if not asset:
            continue
        op = _opacity_for(asset, t[0] if t else luma_med, rules, cfg)
        segments.append(_seg(start, start + dur, name, op, t[0] if t else luma_med))
        file_hist[name] = file_hist.get(name, 0) + 1

    # ---- 4. 兜底：段间有洞就补（某个镜头的 display_start_s 缺失时） ----
    segments = [x for x in segments if x["dur_us"] > 0]
    fixed: list[dict] = []
    cursor = 0
    for x in segments:
        if x["start_us"] > cursor:
            gap = dict(x)
            gap["start_us"], gap["dur_us"] = cursor, x["start_us"] - cursor
            fixed.append(gap)
        fixed.append(x)
        cursor = x["start_us"] + x["dur_us"]
    if cursor < total_us and fixed:
        tail = dict(fixed[-1])
        tail["start_us"], tail["dur_us"] = cursor, total_us - cursor
        fixed.append(tail)

    ops = [x["opacity"] for x in fixed] or [0.0]
    return {
        "enabled": True,
        "scale": scale,
        "blend": blend,
        "segments": fixed,
        "stats": {
            "enabled": True,
            "mode": "fixed" if fixed_file else "auto",
            "per_image": True,
            "segments": len(fixed),
            "opacity": round(float((fixed[0] or {}).get("opacity") or 0), 3) if fixed else 0.0,
            "opacity_min": round(min(ops), 3),
            "opacity_max": round(max(ops), 3),
            "files": file_hist,
            "luma_median": round(luma_med, 1),
            "luma_min": round(min(lumas), 1),
            "luma_max": round(max(lumas), 1),
            "rb_median": round(rb_med, 2),
            "warm_shots": n_warm,
            "cool_shots": n_cool,
            "total_shots": len(tones),
            "loop_s": round(_content_s(_asset(index, segments[0]["file"]) or {}), 1) if segments else 0.0,
        },
    }


def build_sweep(shots: list[dict], cfg: dict, total_us: int,
                chapter_every: int = 0) -> dict:
    """生成 plan['light_sweep']。

    挂点规则在 rules.sweep：每张图开头一次（triggers=every_image），
    间隔 >= min_gap_s、总数 <= max_count、不跨镜头。素材长度取 content_s（2.8s），
    不取总时长 81.85s —— 工具层约束 content_then_fill。

    **不透明度看画面亮度**（2026-11-14 用户定）：暗场 15~18%、亮场 22~25%，
    按 rules.sweep.opacity.anchors 逐图插值。图读不出来就按 100（中间值）给。
    """
    if not cfg.get("enabled"):
        return {"enabled": False}

    rules = load_rules(cfg)
    if not rules:
        return {"enabled": False, "error": "规则文件不存在"}
    index = load_index(cfg) or {}
    sw = rules.get("sweep") or {}

    def _get(key: str, fallback: Any) -> Any:
        """cfg 的显式值优先于 rules，方便临时试参数。"""
        return cfg[key] if cfg.get(key) is not None else sw.get(key, fallback)

    name = str(_get("file", "扫光-5.mp4"))
    asset = _asset(index, name) or {}
    sweep_us = int(_content_s(asset) * 1_000_000) if asset else int(2.8e6)
    # 扫光也按图片亮度分档（2026-11-14 用户定）：暗场 15~18%，亮场 22~25%。
    # cfg.opacity 仍是临时覆盖（数字即全片固定），没设就走 rules.sweep.opacity 的锚点。
    op_spec = _get("opacity", 0.10)
    op_fixed = _opacity_of(op_spec, 0.0, 0.10) if not isinstance(op_spec, dict) else None
    scale = _scale_for(rules, asset) if asset else float(_get("scale", 2.0) or 2.0)
    offset_us = int(float(_get("offset_s", 0.2)) * 1_000_000)
    max_count = int(_get("max_count", 6))
    min_gap_us = int(float(_get("min_gap_s", 90)) * 1_000_000)
    min_shot_us = int(float(_get("min_shot_s", 1.0)) * 1_000_000)
    triggers = set(_get("triggers", ["shot_flag"]) or [])

    if "shot_flag" in triggers:
        # 2026-11-18 用户定：扫光交给 LLM 逐镜判定（S3 Prompt §4.5 的三类才为 true）——
        # 窗光透进来的室内大场景 / 时间与天气转折 / 户外开阔空镜。其余一律不挂。
        # 「画龙点睛」的东西每镜都挂就等于没有。
        ordered: list[tuple[int, str]] = [(i, "sweep") for i, s in enumerate(shots)
                                          if s.get("sweep")]
    elif "every_image" in triggers:
        # 旧口径（2026-11-14 用户定，现已不用）：每张图开头一次，不看画面内容
        ordered = [(i, "every_image") for i in range(len(shots))]
    else:
        cands: list[tuple[int, str]] = []
        if chapter_every and "chapter_open" in triggers:
            for i in range(len(shots)):
                if i and i % chapter_every == 0:
                    cands.append((i, "chapter"))
        if "climax" in triggers:
            for i, s in enumerate(shots):
                if s.get("climax"):
                    cands.append((i, "climax"))
        seen: set[int] = set()
        ordered = []
        for i, why in cands:
            if i not in seen:
                seen.add(i)
                ordered.append((i, why))
        ordered.sort(key=lambda x: x[0])

    cues: list[dict] = []
    last_end = -10 ** 12
    for i, why in ordered:
        if max_count > 0 and len(cues) >= max_count:
            break
        s = shots[i]
        start = int(round(float(s.get("display_start_s") or 0) * 1_000_000)) + offset_us
        if min_gap_us > 0 and start - last_end < min_gap_us:
            continue
        d = min(sweep_us, int(round(float(s.get("display_s") or 0) * 1_000_000)) - offset_us)
        # min_shot_s 比的是「镜头留给扫光的可用长度」，不是扫光自身长度（2.8s）。
        # 拿 2.8s 去比 min_shot_s=3.0 会把 54 个镜头全筛掉 —— 踩过一次。
        left_us = int(round(float(s.get("display_s") or 0) * 1_000_000)) - offset_us
        if left_us < min_shot_us:
            continue
        # 这张图多亮 → 扫光给多浓。cfg 里给了数字就全片统一。
        luma = shot_tone(s.get("image") or "")
        luma_v = float(luma[0]) if luma else None
        op = op_fixed if op_fixed is not None else _opacity_of(op_spec, luma_v or 100.0, 0.10)
        cue = {
            "start_us": start,
            "dur_us": d,
            "file": name,
            "path": str(Path(str(cfg.get("root") or index.get("root") or "")) / name),
            "opacity": round(float(op), 3),
            "scale": scale,
            "blend": str((rules.get("canvas") or {}).get("blend") or "滤色"),
            # loop_us 必须给：导出器拿它当「一块最多播多长」。漏了会退化成 1 秒一块，
            # 2.8s 的扫光被切成 3 段、光带重复扫三遍。
            "loop_us": sweep_us,
            "loop_s": round(sweep_us / 1e6, 2),
            "why": why,
            "shot_id": s.get("id"),
        }
        if luma_v is not None:
            cue["luma"] = round(luma_v, 1)
        cues.append(cue)
        last_end = start + d

    why_hist: dict[str, int] = {}
    for c in cues:
        why_hist[c["why"]] = why_hist.get(c["why"], 0) + 1
    ops = [c["opacity"] for c in cues] or [0.0]
    res = {
        "enabled": True,
        "file": name,
        "scale": scale,
        "cues": cues,
        "stats": {"enabled": True, "cues": len(cues), "why": why_hist,
                  "opacity": round(cues[0]["opacity"], 3) if cues else 0.0,
                  "opacity_min": round(min(ops), 3),
                  "opacity_max": round(max(ops), 3),
                  "dur_s": round(sweep_us / 1e6, 2)},
    }
    # 老工程（2026-11-18 之前定稿）的 shots.json 里根本没有 sweep 字段，
    # 静默变成 0 段会让人以为扫光坏了 —— 说清楚怎么补。
    if "shot_flag" in triggers and shots and not any(s.get("sweep_known") for s in shots):
        res["stats"]["no_sweep_field"] = True
        res["warning"] = (
            "这批 shots.json 没有 sweep 字段（老工程定稿早于 2026-11-18），扫光全部跳过："
            "py -m silver_radio sweep <剧> 先看本地按三类的判断，加 --write 写进 shots；"
            "或重跑 S3 分镜，让 LLM 逐镜给。")
    return res
