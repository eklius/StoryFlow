"""银发电台 edit_plan.json → 剪映专业版草稿（在装了 pyJianYingDraft 的解释器里运行）。

本脚本**不做任何剪辑决策**：运镜关键帧、转场、音效落点全部由
silver_radio/edit.py 算好写进 edit_plan.json，这里只负责「照抄」。

七条轨（自上而下）：
  V1  画面     —— PNG 直吃（photo 素材，库给 3 小时时长占位，可铺任意长度）
  T1  字幕     —— 特大号明黄 + 黑描边 + 下沉
  A1  配音     —— 按「场景音变化处」切片（同效果相邻镜合并），逐段挂 AudioSceneEffect
  A2  BGM      —— −26dB 循环铺满
  A3  鼓声     —— 开场 / 段落 / 高潮落点
  A4  风声底   —— 60s 素材循环铺满，音量极低
  A5  风声加强 —— 高潮前 3s 起风、过切点再收住

为什么不需要先转 mp4：
  剪映的 photo 素材可以铺任意长度（`local_materials.py:154` 把它写成 10800s 占位），
  关键帧和转场照样挂得上（已实测）。直接吃 PNG 的好处是少一轮 54 次重新编码，
  画质和运镜都不经过中间 H.264。

用法（由 silver_radio/draft.py 调起，也可手动跑）：
  <jianying-venv>/Scripts/python.exe tools/draft_exporter.py \
      --render-plan workspace/<剧>/edit_plan.json \
      --draft-root "C:/.../com.lveditor.draft" --name 我的草稿
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import struct
import sys
import uuid
from pathlib import Path

try:
    import pyJianYingDraft as draft  # noqa: F401  （仅为尽早暴露缺库）
    from pyJianYingDraft import (
        DraftFolder, Timerange, TrackSpec, TrackType,
        VideoSegment, VideoMaterial, AudioSegment, AudioMaterial,
        TextSegment, TextStyle, TextBorder,
        ClipSettings, KeyframeProperty, TransitionType, AudioSceneEffectType,
    )
    from pyJianYingDraft.metadata.mix_mode_meta import MixModeType
    from pyJianYingDraft.video_segment import MixMode
    _HAS_MIX = True
except ImportError as exc:  # pragma: no cover
    print(f"[draft] 需要 pyJianYingDraft：{exc}", file=sys.stderr)
    print("[draft] 把 jianying.exporter_py 指向 D:/mywork/Tools/jianying/venv/Scripts/python.exe",
          file=sys.stderr)
    raise SystemExit(2)

US = 1_000_000


def db_to_linear(db: float) -> float:
    """dB → 线性幅度。剪映 AudioSegment.volume 是 1.0 为原始音量的倍数。"""
    return round(10 ** (db / 20.0), 6)


def _audio_duration(path: str) -> float | None:
    try:
        from pymediainfo import MediaInfo
        for tr in MediaInfo.parse(path).tracks:
            if tr.track_type == "Audio" and tr.duration:
                return float(tr.duration) / 1000.0
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 画面

def _write_keys(seg: VideoSegment, prop, pairs: list, dur: int,
                neutral: float) -> bool:
    """把 [[ratio, value], ...] 写成关键帧；全等于中立值就不写（省掉无效关键帧）。"""
    if not pairs:
        return False
    if all(abs(float(v) - neutral) < 1e-9 for _, v in pairs):
        return False
    end = max(1, int(dur) - 1)
    pts: list[tuple[int, float]] = []
    for ratio, val in pairs:
        off = max(0, min(end, int(round(float(ratio) * end))))
        pts.append((off, float(val)))
    out: list[tuple[int, float]] = []
    for off, val in sorted(pts, key=lambda x: x[0]):
        if out and off <= out[-1][0]:
            if out[-1][0] >= end:            # 末尾挤满：用新值覆盖最后一点
                out[-1] = (end, val)
                continue
            off = out[-1][0] + 1
        out.append((min(off, end), val))
    for off, val in out:
        seg.add_keyframe(prop, off, val)
    return True


def _apply_motion(seg: VideoSegment, spec: dict) -> bool:
    """按计划里的关键帧表打帧。四组属性相互独立，全为中立值就不打。

    计划里每组都是 `[[ratio, value], ...]`（ratio 0~1 的段内比例），
    这样缓动采样出来的 5 个点可以直接照抄，导出器不必懂缓动。
    """
    dur = int(spec["dur_us"])
    touched = False
    groups = (
        ("scale", (KeyframeProperty.scale_x, KeyframeProperty.scale_y), 1.0),
        ("pos_x", (KeyframeProperty.position_x,), 0.0),
        ("pos_y", (KeyframeProperty.position_y,), 0.0),
        ("rot", (KeyframeProperty.rotation,), 0.0),
    )
    for key, props, neutral in groups:
        pairs = spec.get(key) or []
        for prop in props:
            if _write_keys(seg, prop, pairs, dur, neutral):
                touched = True

    end = max(1, dur - 1)
    last_off = -1
    for ratio, val in (spec.get("alpha") or []):
        off = max(0, min(end, int(round(float(ratio) * end))))
        if off <= last_off:
            off = min(end, last_off + 1)
        if off <= last_off:
            continue
        seg.add_keyframe(KeyframeProperty.alpha, off, float(val))
        last_off = off
        touched = True
    return touched


def _png_size(p: Path) -> tuple[int, int]:
    """读 PNG 头拿像素尺寸。

    不用 Pillow：本文件跑在 pyJianYingDraft 那个 venv 里，不保证装了 Pillow，
    而 PNG 的 IHDR 宽高就在前 24 字节，标准库 unpack 一下就行。
    """
    try:
        with open(p, "rb") as f:
            head = f.read(24)
    except OSError:
        return (0, 0)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    return struct.unpack(">II", head[16:24])


def _add_logo_track(script, logo: dict, total_us: int, at_index: int,
                    canvas: dict) -> int:
    """全片台标：静态图铺满时间轴，锚点由 logo.transform_x/y 决定（2026-11-14 起为左上角）。

    **按镜头亮度切换素材（2026-11-14 起停用，代码保留可切回）**：`logo.segments` 有值时逐段建（一般由
    edit.py 按每镜 luma 生成：暗场用柔影白版、亮场换硬边白版）；没有就整段一张。
    原因是白色台标对亮背景天然没有对比度，柔影只能在字外围加灰圈、救不了字本身，
    只有硬描边能给出边界；而硬边在暗场又像贴纸，所以两种形态按镜头切换。

    素材必须抠成透明 PNG（2026-11-14 用实图实测，结论针对**旧素材**）：
      · 早期的 `瓦舍台标.png` 所谓黑底其实是 **6~17 的深灰**，不是纯黑。「黑底图 +
        滤色」时这块深灰照样往上叠，在夜景/黑墙上会显出方形灰框 —— 这是当年
        否掉滤色的原因，**只适用于带实底的旧图**，不能套到现在的透明 PNG 上。
      · 2026-11-14 起按用户要求把 `blend` 设为 `screen`，V4 段挂
        `MixModeType.滤色`。代价是浅金被推白、亮场勾边变淡，配置 `_blend` 有记录。
      · **透明区 RGB 必须保持纯黑 (0,0,0)**：滤色下纯黑是恒等元，不改变底图；
        若残留深棕 (52,38,28) 被忽略 alpha 的缩略图当作实底，就会显成「黑底方块」。
        由导出器在读入素材时统一归零（`_clear_transparent_rgb()`）。

    位置用**像素边距**算，不用剪映 UI 的 X/Y%。那个百分比是相对素材中心的，
    素材一换尺寸、画布一换分辨率就跑偏；像素边距是跟画布绑定的绝对量。
    """
    if not logo.get("enabled", True):
        return 0

    cw = int(canvas.get("width") or 2560)
    ch = int(canvas.get("height") or 1440)
    scale = float(logo.get("scale") or 0.22)
    alpha = float(logo.get("opacity") or 1.0)
    blend = str(logo.get("blend") or "normal").lower()

    def _resolve(q):
        q = Path(str(q or ""))
        return q if q.is_absolute() else Path(__file__).resolve().parents[1] / q

    # ---- 按镜头亮度分段（2026-11-14 起停用；bright_path 为空 → segments 恒空，走单素材分支）----
    # 白色台标对亮背景天然没有对比度（白对白），柔影在外围加灰圈也救不了字本身；
    # 只有硬描边能给出边界。但硬边在暗场会显得像贴纸，所以按每镜 luma 切换素材：
    # luma >= threshold 用 bright_path，否则用 path。切换点落在镜头边界（画面本来就在换）。
    segs = [s for s in (logo.get("segments") or []) if int(s.get("dur_us") or 0) > 0]
    if segs:
        plan_list = [(int(s["start_us"]), int(s["dur_us"]), _resolve(s["path"]))
                     for s in segs]
        total = sum(d for _, d, _ in plan_list)
        if abs(total - total_us) > US:
            print(f"[draft] 台标分段总长 {total / US:.3f}s 与片长 {total_us / US:.3f}s 不符，跳过")
            return 0
    else:
        plan_list = [(0, total_us, _resolve(logo.get("path")))]

    missing = [p for _, _, p in plan_list if not p.is_file()]
    if missing:
        print(f"[draft] 台标素材不存在，跳过：{missing[0]}")
        return 0

    # 每张素材单独读尺寸，缩放后按各自宽度算
    sizes = {}
    for _, _, p in plan_list:
        if p not in sizes:
            mw, mh = _png_size(p)
            if not mw or not mh:
                print(f"[draft] 台标读不出 PNG 尺寸，跳过：{p.name}")
                return 0
            sizes[p] = (mw, mh)
    dw, dh = sizes[plan_list[0][2]][0] * scale, sizes[plan_list[0][2]][1] * scale
    if dw >= cw or dh >= ch:
        print(f"[draft] 台标缩放后 {dw:.0f}×{dh:.0f} 超过画布 {cw}×{ch}，跳过")
        return 0

    mx = float(logo.get("margin_x_px", 60))
    my = float(logo.get("margin_top_px", 60))
    # ⚠ 坐标方向（2026-11-14 用截图定案）：**x 正数向右、y 正数向上**，与 SDK 注释一致。
    # 中间一度改成「x 取负才在右」，依据是反读用户手拖后的草稿值 (-0.818, +0.814)；
    # 后来用户截图证明那份草稿的台标其实**在左上角**——即 -0.818 是左、反过来才对。
    # 教训：反读手拖值前必须确认用户到底拖了没有。
    # 2026-11-14 用户要求台标在**左上角**：现行 transform_x=-0.81426（棕标），
    # 下面的 margin 兜底公式也必须同步成「左」版本，删掉 transform_* 时两条路径才一致。
    _tx, _ty = logo.get("transform_x"), logo.get("transform_y")
    tx = float(_tx) if _tx is not None else (-1.0 + (2 * mx + dw) / cw)
    ty = float(_ty) if _ty is not None else (1.0 - (2 * my + dh) / ch)

    mat_cache: dict[Path, VideoMaterial] = {}
    tr = script.insert_track(TrackSpec(TrackType.video, TRACK_LOGO), at_index=at_index)
    for start_us, dur_us, pth in plan_list:
        if pth not in mat_cache:
            mat_cache[pth] = VideoMaterial(str(pth))
        v = VideoSegment(
            mat_cache[pth], Timerange(start_us, dur_us),
            source_timerange=Timerange(0, dur_us), volume=0.0,
            clip_settings=ClipSettings(alpha=alpha, scale_x=scale, scale_y=scale,
                                       transform_x=tx, transform_y=ty),
        )
        if blend == "screen":
            try:
                v.set_mix_mode(MixModeType.滤色)
            except Exception as exc:
                print(f"[draft] 台标混合模式设置失败（退回普通混合）：{exc}")
                blend = "normal"
        script.add_segment(v, tr)
    # 反算成像素中心一起打出来，草稿打开后可以直接比对位置对不对（x 正向 = 向右）
    cx = cw / 2 + tx * cw / 2
    cy = ch / 2 - ty * ch / 2
    corner = (("左" if cx < cw / 2 else "右") + ("上" if cy < ch / 2 else "下") + "角")
    names = {q.name for _, _, q in plan_list}
    seg_note = (f"{len(plan_list)} 段（按镜头亮度切换 {len(names)} 版素材）"
                if len(plan_list) > 1 else "1 段")
    print(f"[draft] 台标：{'/'.join(sorted(names))} → {TRACK_LOGO}"
          f"（{seg_note}，{dw:.0f}×{dh:.0f}px，中心 ({cx:.0f},{cy:.0f}) / 画布 {cw}×{ch}，"
          f"{corner}留 {mx:.0f}/{my:.0f}px，alpha {alpha:.2f}，{blend}，"
          f"全片 {total_us / US:.1f}s）")
    return 1


def _add_overlay_track(script, segs, track_name: str, at_index: int, label: str) -> int:
    """铺一条叠加轨（浮尘 / 扫光）：滤色混合 + 指定不透明度，压在画面轨之上。

    素材库：D:/mywork/Tools/jianying/模板（索引是同目录 模板索引.json）。
    两条硬约束：
      ① 每段按 loop_s 循环切块，绝不把素材拉长 —— 四个素材后半段全是纯黑，
         按 dur_s(61~82s) 循环进去就是全片变黑；
      ② 素材只有 1280x720，画布是 2560x1440，必须 scale=2.0，
         否则素材缩在画面正中四分之一。
    """
    segs = [s for s in (segs or []) if int(s.get("dur_us") or 0) > 0]
    if not segs:
        return 0
    tr = script.insert_track(TrackSpec(TrackType.video, track_name), at_index=at_index)
    mats: dict[str, VideoMaterial] = {}
    # 整条轨共用一个「滤色」材质对象。逐个 set_mix_mode 会每段新建一个 MixMode
    # （库按 global_id 去重，新 uuid 永远不重复），91 段就变成 91 份重复材质。
    try:
        shared_mix = MixMode(MixModeType.滤色.value)
    except Exception as exc:
        print(f"[draft] {label}混合模式不可用：{exc}")
        shared_mix = None
    n = 0
    used_ops: list[float] = []
    for s in segs:
        p = Path(str(s.get("path") or ""))
        if not p.is_absolute():
            p = Path(__file__).resolve().parents[1] / p
        if not p.is_file():
            print(f"[draft] {label}素材不存在，跳过：{p}")
            continue
        mat = mats.get(str(p))
        if mat is None:
            mat = VideoMaterial(str(p))
            mats[str(p)] = mat
        s_start = int(s.get("start_us") or 0)
        s_end = s_start + int(s.get("dur_us") or 0)
        loop = max(US, int(s.get("loop_us") or US))
        op = float(s.get("opacity") or 0.1)
        sc = float(s.get("scale") or 2.0)
        t = s_start
        while t < s_end and n < 600:
            d = min(loop, s_end - t)
            v = VideoSegment(
                mat, Timerange(t, d),
                source_timerange=Timerange(0, d), volume=0.0,
                clip_settings=ClipSettings(alpha=op, scale_x=sc, scale_y=sc),
            )
            try:
                if shared_mix is not None:
                    v.mix_mode = shared_mix
                    v.extra_material_refs.append(shared_mix.global_id)
                else:
                    v.set_mix_mode(MixModeType.滤色)
            except Exception as exc:
                print(f"[draft] {label}混合模式设置失败：{exc}")
            script.add_segment(v, tr)
            t += d
            n += 1
            used_ops.append(op)
    if n:
        # 不透明度是逐图按亮度算的，别只打第一段那个值——验收时要看整条轨的范围
        lo, hi = min(used_ops), max(used_ops)
        rng = f"{lo:.2f}" if abs(hi - lo) < 0.005 else f"{lo:.2f}~{hi:.2f}"
        print(f"[draft] {label}：{n} 段（{track_name}，滤色/alpha {rng}/scale={sc:g}）")
    return n


def _check_transition(name: str, declared_overlap: bool) -> TransitionType:
    """拿 SDK 里的真值复核「是否重叠式」——判错会让全片音画错位，宁可硬失败。"""
    try:
        tt = TransitionType[name]
    except KeyError:
        raise SystemExit(f"[draft] SDK 里没有转场 {name!r}（共 {len(list(TransitionType))} 种）")
    real = bool(tt.value.is_overlap)
    if real != bool(declared_overlap):
        raise SystemExit(
            f"[draft] 转场 {name!r} 的补偿口径不一致：计划里 overlap={declared_overlap}，"
            f"SDK 里 is_overlap={real}。请改 silver_radio/edit.py 的 OVERLAP_TRANSITIONS 后重跑"
        )
    return tt


# ---------------------------------------------------------------- 主流程

def build(plan: dict, draft_root: str, draft_name: str, allow_replace: bool) -> dict:
    canvas = plan["canvas"]
    subtitle = plan["subtitle"]
    shots = plan["shots"]

    folder = DraftFolder(draft_root)
    script = folder.create_draft(
        draft_name, canvas["width"], canvas["height"], fps=canvas["fps"],
        allow_replace=allow_replace,
    )
    script.append_track(TrackSpec(TrackType.video, "V1"))
    script.append_track(TrackSpec(TrackType.text, "T1"))
    # 音轨（A1 配音 / A2 BGM / 标注音效）不预建：没有内容就不该在剪映里留空壳轨，
    # 统一走 _add_audio_segment 按需建。

    # ---- 画面：PNG 直吃 + 关键帧 + 转场 ----
    # 2026-11-23 起所有时间戳**先自己量化到帧**。原因：剪映加载草稿时会把每段
    # start/duration 重新贴到帧格上，而它的贴法带系统性正偏 —— 实测《十年账》
    # 557 段画面累积 +9.43s、1869 条字幕累积 +9.39s，越到片尾越严重（末端字幕
    # 比配音晚 9.4 秒）。先按帧号排好且让相邻段严格首尾相接，剪映就没有可改的余地。
    FPS = float(canvas["fps"])

    def _snap_us(frame: int) -> int:
        """帧号 → 微秒。剪映内部按帧格走，这里用同一个换算口径。"""
        return int(round(frame * 1_000_000 / FPS))

    cursor_f = 0
    materials: dict[str, VideoMaterial] = {}
    n_seg = n_kf = n_tr = 0
    for shot in shots:
        img = shot["image"]
        if img not in materials:                     # 同一张图的所有刀共用一份素材
            materials[img] = VideoMaterial(img)
        mat = materials[img]
        segs = shot["segments"]
        for i, spec in enumerate(segs):
            n_f = max(1, int(round(int(spec["dur_us"]) * FPS / 1e6)))
            start_us = _snap_us(cursor_f)
            end_us = _snap_us(cursor_f + n_f)
            cursor_f += n_f
            d = end_us - start_us
            v = VideoSegment(mat, Timerange(start_us, d),
                             source_timerange=Timerange(0, d), volume=0.0)
            if _apply_motion(v, spec):
                n_kf += 1
            n_seg += 1
            # 段级转场优先（一图多刀：刀与刀之间也能叠化）。老计划只有镜级
            # transition_out、且本就只挂最后一刀，取不到时行为与以前完全一致。
            tr = spec.get("transition_out") or (
                shot.get("transition_out") if i == len(segs) - 1 else None)
            if tr:
                tt = _check_transition(tr["name"], bool(tr["overlap"]))
                v.add_transition(tt, duration=f"{float(tr['dur_s'])}s")
                n_tr += 1
            script.add_segment(v, "V1")

    # ---- 字幕：绝对时间轴（草稿 JSON 口径，与画面同坐标系） ----
    # 样式口径与模板分支（_rebuild_subtitles）统一：优先 `plan["subtitles"]["style"]`。
    # 2026-11-16 前这里只读老的单数 `plan["subtitle"]`，于是 `subtitle_font_size`
    # 在新建草稿模式下完全失效（字号一路是 subtitle_size=16.0，用户调 8.0 没反应），
    # 颜色/位置虽然碰巧同源、但两套字段各改各的容易再次错位。老计划没有 style 段时回退。
    _sub_style = (plan.get("subtitles") or {}).get("style") or {}
    _size = (float(_sub_style["font_size"]) if _sub_style.get("font_size")
             else float(subtitle["size"]))
    _fill = _sub_style.get("fill_color") or subtitle["color"]
    _ty = (float(_sub_style["transform_y"])
           if _sub_style.get("transform_y") is not None
           else float(subtitle["transform_y"]))
    style = TextStyle(
        size=_size,
        bold=bool(subtitle["bold"]),
        color=tuple(float(x) for x in _fill),
        align=int(subtitle["align"]),
        alpha=1.0,
    )
    border = TextBorder(color=(0.0, 0.0, 0.0), width=float(subtitle["border_width"]))
    clip_settings = ClipSettings(transform_y=_ty)
    n_sub = 0
    text_segs = []
    prev_end_f = 0
    # 优先用 plan 里那份按配音 cue 切的全局字幕（时间已经是绝对秒）；
    # 老计划没有 subtitles 字段，退回按镜存的 subtitle_lines。
    sub_plan = plan.get("subtitles") or {}
    if sub_plan.get("enabled") and sub_plan.get("lines"):
        flat = [(float(a), float(b), str(t)) for a, b, t in sub_plan["lines"]]
    else:
        flat = []
        for shot in shots:
            base = float(shot.get("start_s") or 0)
            for line in shot.get("subtitle_lines") or []:
                flat.append((base + float(line[0]), base + float(line[1]), str(line[2])))

    for a, b, text in flat:
        if not text.strip() or b <= a:
            continue
        # 同画面：按帧号排，不用「毫秒 + 事后钳制」。相邻两句常差 1ms 的舍入重叠
        # （SRT 毫秒边界的常态：…21.801 / 21.800），量化到同一帧就是同一格，
        # 既不会碰出 SegmentOverlap，也不会像以前那样被库拆到第二条字幕轨。
        s_f = int(round(float(a) * FPS))
        if s_f < prev_end_f:                 # 真正的倒序才贴住上一条
            s_f = prev_end_f
        e_f = int(round(float(b) * FPS))
        if e_f <= s_f:
            e_f = s_f + 1
        start, end = _snap_us(s_f), _snap_us(e_f)
        ts = TextSegment(text, Timerange(start, end - start),
                         style=style, border=border, clip_settings=clip_settings)
        script.add_segment(ts, "T1")
        text_segs.append(ts)
        prev_end_f = e_f
        n_sub += 1

    # 补登记文本片段的 speed 素材。库的 add_segment 对 TextSegment 只登记 texts，
    # 不登记它 extra_material_refs 里带的 speed id —— 这就是实测报告「坑 1」。
    # 剪映多半容忍悬空引用，但库自己的 import_track 不容忍，顺手补干净。
    known = {sp.global_id for sp in script.materials.speeds}
    n_speed_fix = 0
    for ts in text_segs:
        if ts.speed.global_id not in known:
            script.materials.speeds.append(ts.speed)
            known.add(ts.speed.global_id)
            n_speed_fix += 1

    # ---- A1 配音（按场景音切段；同效果相邻镜已合并）----
    total_us = sum(int(s["dur_us"]) for sh in shots for s in sh["segments"])
    total_s = total_us / US
    voice = plan.get("voice") or ""
    n_voice = n_effect = 0
    if voice and Path(voice).is_file():
        vmat = AudioMaterial(voice)                 # 一份素材、多段引用，不重复登记
        voice_dur = vmat.duration / US
        runs = plan.get("voice_runs") or []
        if not runs:                                # 老计划（没有切片）：整条铺满
            runs = [{"start_us": 0, "dur_us": int(min(total_s, voice_dur) * US),
                     "scene_audio": ""}]
        for r in runs:
            start, d = int(r["start_us"]), int(r["dur_us"])
            if d <= 0:
                continue
            if (start + d) / US > voice_dur + 0.05:
                print(f"[draft] ⚠ 配音片段 {start / US:.2f}s+{d / US:.2f}s 超出素材时长 "
                      f"{voice_dur:.2f}s，已截断")
                d = max(1, int(voice_dur * US) - start)
            a = AudioSegment(vmat, Timerange(start, d),
                             source_timerange=Timerange(start, d), volume=1.0)
            sc = str(r.get("scene_audio") or "").strip()
            if sc:
                try:
                    a.add_effect(AudioSceneEffectType[sc])
                    n_effect += 1
                except (KeyError, ValueError) as exc:
                    print(f"[draft] ⚠ 场景音 {sc!r} 加不上（镜 {r.get('from_shot')}-"
                          f"{r.get('to_shot')}）：{exc}")
            _add_audio_segment(script, a, "A1")
            n_voice += 1
        print(f"[draft] A1 配音 {n_voice} 段（{n_effect} 段带场景音），"
              f"素材 {voice_dur:.2f}s")
    else:
        print("[draft] 无配音文件，A1 轨留空（可在剪映里手动拖入）")

    # ---- A2 BGM（循环铺满） ----
    bgm = plan.get("bgm") or {}
    bgm_path = bgm.get("path") or ""
    n_bgm = 0
    if bgm_path and Path(bgm_path).is_file():
        vol = db_to_linear(float(bgm["db"]))
        src = _audio_duration(bgm_path)
        if src and src > 0 and bool(bgm.get("loop", True)):
            pos = 0
            while pos < total_s and n_bgm < 400:
                piece = min(src, total_s - pos)
                _add_audio_segment(
                    script,
                    AudioSegment(bgm_path, Timerange(int(pos * US), int(piece * US)),
                                 source_timerange=Timerange(0, int(piece * US)), volume=vol),
                    "A2")
                pos += piece
                n_bgm += 1
        else:
            _add_audio_segment(
                script, AudioSegment(bgm_path, Timerange(0, total_us), volume=vol), "A2")
            n_bgm = 1
        print(f"[draft] BGM {bgm['db']}dB → volume={vol}，{n_bgm} 段铺满 {total_s:.1f}s")

    # ---- 音效（与 build() 同一套：kind=note 走「标注音效」轨，按需建轨） ----
    counts = {"boom": 0, "wind": 0, "wind_swell": 0, "note": 0}
    for cue in plan.get("sfx") or []:
        kind = str(cue.get("kind") or "")
        path = cue.get("path") or ""
        if not kind or not (path and Path(path).is_file()):
            continue
        d = int(cue["dur_us"])
        a = AudioSegment(path, Timerange(int(cue["start_us"]), d),
                         source_timerange=Timerange(0, d),
                         volume=float(cue["volume"]))
        fi, fo = float(cue.get("fade_in_s") or 0), float(cue.get("fade_out_s") or 0)
        if fi > 0 or fo > 0:
            a.add_fade(f"{max(fi, 0.02)}s", f"{max(fo, 0.02)}s")
        _add_audio_segment(script, a, TRACK_SFX.get(kind) or TRACK_NOTE)
        counts[kind] = counts.get(kind, 0) + 1

    # ---- V2 浮尘 / V3 扫光（叠加层，压在 V1 之上，不碰配音/字幕） ----
    air = plan.get("atmosphere") or {}
    n_air = _add_overlay_track(script, air.get("segments"), TRACK_AIR, 1, "浮尘") \
        if air.get("enabled") else 0
    swe = plan.get("light_sweep") or {}
    n_sweep = _add_overlay_track(script, swe.get("cues"), TRACK_SWEEP, 2, "扫光") \
        if swe.get("enabled") else 0

    # ---- V4 台标（新建分支 2026-11-16 补上）----
    # 之前只有模板分支（build_from_template）调 _add_logo_track，于是「新建草稿」
    # 模式下 logo.enabled=true 也只是配置里写着、画面上永远没有台标。
    # 插在所有视频轨之后、字幕轨之前，与模板分支 V1/V2/V3/V4/字幕 的顺序一致。
    n_logo = _add_logo_track(
        script, plan.get("logo") or {}, total_us,
        1 + int(bool(n_air)) + int(bool(n_sweep)), canvas)

    script.save()
    return {
        "path": str(Path(draft_root) / draft_name),
        "segments": n_seg, "keyframed": n_kf, "transitions": n_tr,
        "subtitles": n_sub, "bgm_pieces": n_bgm, **counts,
        "air_segments": n_air, "sweep_cues": n_sweep,
        "voice_runs": n_voice, "scene_effects": n_effect,
        "speed_fixed": n_speed_fix, "logo": n_logo,
        "timeline_s": round(total_s, 3),
        "net_s": float(plan.get("voice_duration_s") or 0),
        "materials": len(materials),
    }


# ---------------------------------------------------------------- 模板模式
#
# 配音在剪映草稿里时（S2 走 mode=jianying），不能「新建空草稿 + 再导入」：
# 那会丢掉字幕素材（文字/样式）、丢掉 `tts_auto_update`（改字自动重配），
# 还会多出一条没配音的 A1。正确做法是**复制原草稿，只往上加画面轨与音效轨**，
# 配音轨与字幕轨一个字段都不碰。
#
# 实测（2026-11-13，11月12日 那份 180 段草稿）：
#   · 库里 `load_template()` + `save()` 能把 materials.texts 的 content 原样带回；
#   · 但它会把所有段的 render_index 重排成轨道序号、把 canvas ratio 写成 original，
#     所以保存后按原 id 还原这两处（见 `_restore_imported`）；
#   · 素材路径是 `##_draftpath_placeholder_<UUID>_##`（相对草稿目录），
#     复制到新目录后必须改指向新目录，否则 180 段音频全都找不到。

_PH_RE = re.compile(r"##_draftpath_placeholder_[0-9A-Fa-f-]+_##")

#: 复制草稿时丢掉的东西：剪映自己的历史备份、网页缩略缓存、本地 UI 状态。
#: `draft.extra` 存的是逐段本地编辑态（波形、折叠…），带过去反而与新段 id 对不上。
_SKIP_DIRS = {".backup", "Resources", "loudness", "matting", "smart_crop"}
_SKIP_FILES = {"draft.extra", "template.tmp", "template-2.tmp",
               "draft_content.json.bak", "crypto_key_store.dat.bak"}

#: 新加的轨叫什么（剪映轨道面板里显示的名字，方便用户认）
TRACK_VIDEO = "V1 画面"
TRACK_SFX = {"boom": "鼓声", "wind": "风声底", "wind_swell": "风声加强"}
TRACK_NOTE = "标注音效"
TRACK_BGM = "BGM"
TRACK_PARTICLE = "V2 粒子"
TRACK_AIR = "V2 浮尘"
TRACK_SWEEP = "V3 扫光"
TRACK_LOGO = "V4 台标"


def _add_audio_segment(script, seg, name: str) -> None:
    """把音频片段加到名为 `name` 的轨上；没有这条轨就现建一条。

    为什么不预先 `append_track` 三条空轨：boom/wind 停用后，预设轨会在剪映轨道
    面板里留下「鼓声 / 风声底 / 风声加强」三个空壳；模板模式下更麻烦——原草稿
    不一定有 A3~A5，`add_segment` 找不到轨会抛 `NameError` 把整份导出打断。
    """
    try:
        script.add_segment(seg, name)
    except NameError:
        script.append_track(TrackSpec(TrackType.audio, name))
        script.add_segment(seg, name)


def _copy_template(src: Path, dst: Path) -> None:
    def ignore(_dirpath: str, names: list[str]) -> list[str]:
        return [n for n in names if n in _SKIP_DIRS or n in _SKIP_FILES]

    dst.mkdir(parents=True)
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _fix_meta(dst: Path, name: str, draft_root: str) -> None:
    """草稿元信息：换新 draft_id / 名字 / 路径，否则剪映里会出现两份同名同 id 的草稿。"""
    p = dst / "draft_meta_info.json"
    if not p.is_file():
        return
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    import time
    now = int(time.time() * 1_000_000)
    meta["draft_id"] = str(uuid.uuid4()).upper()
    meta["draft_name"] = name
    meta["draft_fold_path"] = str(dst).replace("\\", "/")
    meta["draft_root_path"] = str(draft_root)
    meta["tm_draft_create"] = now
    meta["tm_draft_modified"] = now
    if (dst / "draft_cover.jpg").is_file():
        meta["draft_cover"] = "draft_cover.jpg"
    p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


def _ratio_of(w: int, h: int) -> str:
    """2560×1440 → "16:9"；约不出常见比例就退回 "original"。"""
    from math import gcd
    g = gcd(int(w), int(h)) or 1
    a, b = int(w) // g, int(h) // g
    return f"{a}:{b}" if a <= 64 and b <= 64 else "original"


def _restore_imported(doc: dict, orig: dict, name: str,
                      canvas: dict | None = None) -> int:
    """把「原样搬过来的段」的 render_index 还原成原值，只让新段用新序号。

    SDK 的 `dumps()` 会把所有段重排成轨道序号，字幕轨原本是 14000（剪映的文本层序号），
    被改成 3 之后虽说不影响渲染，但没有理由去动用户已经配好的那份草稿。

    画布同理：`dumps()` 写成 `ratio="original"`，这里重写回计划里的 2560×1440。
    **不能沿用模板的 `canvas_config`**——母版草稿是 1920×1080，沿用会让台标边距、
    画面素材的 scale 全部按错的基准解释（2026-11-14 实测：台标 transform 是拿
    2560 算的，草稿却报 1920，两边只是碰巧同为 16:9 才没跑偏）。
    """
    orig_segs = {}
    for t in orig.get("tracks") or []:
        for s in t.get("segments") or []:
            if s.get("id"):
                orig_segs[s["id"]] = s
    n = 0
    for t in doc.get("tracks") or []:
        for s in t.get("segments") or []:
            o = orig_segs.get(s.get("id"))
            if not o:
                continue
            for k in ("render_index", "track_render_index"):
                if k in o:
                    s[k] = o[k]
                else:
                    s.pop(k, None)
            n += 1
    cw = int((canvas or {}).get("width") or 0)
    ch = int((canvas or {}).get("height") or 0)
    if cw and ch:
        doc["canvas_config"] = {"width": cw, "height": ch, "ratio": _ratio_of(cw, ch)}
    elif "canvas_config" in orig:    # 没给画布才退回模板值（SDK 会写成 ratio=original）
        doc["canvas_config"] = orig["canvas_config"]
    doc["name"] = name
    return n


def _new_id() -> str:
    return str(uuid.uuid4()).upper()


def _rebuild_subtitles(doc: dict, plan: dict) -> dict:
    """用 `plan["subtitles"]`（按配音 cue 切的短句）重建字幕轨。

    模板草稿的字幕是「一个配音段一条」——中位 35 字、9 秒，最长 18.8 秒，
    一屏能堆三行；plan 里那份中位 8 字、1.8 秒。复制草稿的路线原本不碰字幕轨，
    代价就是字幕永远停在模板那个颗粒度上。

    为什么不走 SDK：模板字幕的样式（fill / strokes / range / size / font_size）
    全内嵌在 `materials.texts[].content` 这个 **JSON 字符串**里，pyJianYingDraft
    的 TextStyle 造不出同一套值——重建完字号和描边都会变。这里直接改 JSON：
    深拷贝母版 content，只换 `text` 和 `styles[].range`。

    两个必须断开的开关：
    · `text_to_audio_ids` —— 模板里绑着对应配音段，留着剪映会认为这是 TTS 字幕
    · `tts_auto_update=true` —— 上面那个一留着，剪映保存时会把文本刷回 TTS 原文
    """
    subs = plan.get("subtitles") or {}
    cues = subs.get("cues") or []
    # 样式覆盖：模板母版是 5.85 号、贴底 (y=-0.7719)。不覆盖的话字幕永远按母版走，
    # 改配置也不生效——因为下面每一处都是 `deepcopy(proto_*)`。
    _sc = subs.get("style") or {}
    _fsz = float(_sc["font_size"]) if _sc.get("font_size") else None
    _sy = float(_sc["transform_y"]) if _sc.get("transform_y") is not None else None
    _sx = float(_sc.get("transform_x") or 0.0)
    _fill = _sc.get("fill_color")                       # [r,g,b] 0~1，母版是纯白
    _sw = _sc.get("stroke_width")                       # 归一化描边宽度，母版 0.06
    if not subs.get("enabled") or not cues:
        return {"enabled": False, "lines": 0,
                "reason": str(subs.get("reason") or "plan 里没有字幕行")}

    tracks = [t for t in doc.get("tracks") or [] if t.get("type") == "text"]
    if not tracks:
        return {"enabled": False, "lines": 0, "reason": "模板草稿里没有字幕轨"}
    track = tracks[0]
    old = track.get("segments") or []
    if not old:
        return {"enabled": False, "lines": 0, "reason": "字幕轨是空的，没有样式母版"}

    mats_box = doc.setdefault("materials", {})
    mats = mats_box.get("texts") or []
    mat_by_id = {m.get("id"): m for m in mats if isinstance(m, dict)}
    proto_seg = old[0]
    proto_mat = mat_by_id.get(proto_seg.get("material_id"))
    if not proto_mat or not proto_mat.get("content"):
        return {"enabled": False, "lines": 0,
                "reason": "母版字幕缺 content，继承不到样式"}
    proto_content = json.loads(proto_mat["content"])

    anims = mats_box.get("material_animations")
    if anims is None:
        anims = mats_box["material_animations"] = []

    # 时间锚点用**草稿里配音段的真实起止**，不是 srt 的毫秒时间。
    # 剪映的音频段是按帧对齐的：srt 里 12.733 的那一段，草稿里是 12.767（30fps 一帧）。
    # 每段差不到一帧，但 180 段累到片尾差 2.4 秒 —— 照 srt 铺字幕，最后十分钟
    # 字幕会一路比声音快半拍，到片尾快两秒多，观众一眼就看出来。
    audio = []
    for t in doc.get("tracks") or []:
        if t.get("type") != "audio":
            continue
        segs = t.get("segments") or []
        if len(segs) > len(audio):
            audio = sorted((int(s["target_timerange"]["start"]),
                            int(s["target_timerange"]["duration"])) for s in segs)
    use_real = len(audio) == len(cues)
    max_drift = 0.0

    new_mats: list[dict] = []
    new_segs: list[dict] = []
    for k, cue in enumerate(cues):
        if use_real:
            base_us, span_us = audio[k]
        else:
            base_us = int(round(float(cue["start_s"]) * US))
            span_us = int(round(float(cue["span_s"]) * US))
        span_s = float(cue["span_s"]) or 1e-6
        scale = (span_us / US) / span_s if span_us > 0 else 1.0
        max_drift = max(max_drift, abs(base_us / US - float(cue["start_s"])))
        rows = cue.get("lines") or []
        # 先把所有起点算出来，时长用「下一句起点 - 本句起点」。
        # 各句独立 round(start) + round(dur) 会差 1µs，八百多条能攒出几十处
        # 相邻重叠；剪映读草稿时不报错，但时间轴上看着是两个段压在一起。
        starts = [base_us + int(round(float(r[0]) * scale * US)) for r in rows]

        for j, (a, b, text) in enumerate(rows):
            text = str(text).replace("\n", "").strip()
            if not text:
                continue
            start = starts[j]
            end = starts[j + 1] if j + 1 < len(starts) else base_us + span_us
            dur = end - start
            if dur <= 0:
                continue

            content = copy.deepcopy(proto_content)
            content["text"] = text
            for st in content.get("styles") or []:
                st["range"] = [0, len(text)]
                if _fsz:
                    st["size"] = _fsz          # 实际渲染读这处
                if _fill:                      # 填充色：母版是纯白，用户要明黄
                    try:
                        st["fill"]["content"]["solid"]["color"] = list(_fill)
                    except (KeyError, TypeError):
                        pass
                if _sw is not None:            # 描边宽度（描边色沿用母版的黑色）
                    for sk in st.get("strokes") or []:
                        sk["width"] = float(_sw)

            mat = copy.deepcopy(proto_mat)
            mat["id"] = _new_id()
            if _fsz:
                mat["font_size"] = _fsz        # 素材上的同名冗余字段，一起改免得剪映回读时打架
            mat["content"] = json.dumps(content, ensure_ascii=False)
            mat["text_to_audio_ids"] = []
            mat["tts_auto_update"] = False
            mat["words"] = {"end_time": [], "start_time": [], "text": []}

            # 每条配一个空动画素材：原稿是 180 条各配一个，照这个结构来，
            # 不共享，免得剪映按段改动画时互相串。
            anim = {"animations": [], "id": _new_id(),
                    "multi_language_current": "none", "type": "sticker_animation"}
            anims.append(anim)

            seg = copy.deepcopy(proto_seg)
            seg["id"] = _new_id()
            seg["material_id"] = mat["id"]
            seg["target_timerange"] = {"start": start, "duration": dur}
            seg["extra_material_refs"] = [anim["id"]]
            if _sy is not None:                # 字幕位置只存在段的 clip 里，content 里没有
                tr = seg.setdefault("clip", {}).setdefault(
                    "transform", {"x": 0.0, "y": 0.0})
                tr["x"], tr["y"] = _sx, _sy

            new_mats.append(mat)
            new_segs.append(seg)

    if not new_segs:
        return {"enabled": False, "lines": 0, "reason": "切出来的字幕行全是空文本"}

    track["segments"] = new_segs
    mats.extend(new_mats)

    # 清掉没人再引用的旧字幕素材（180 条整段文本），素材库不留垃圾。
    # 只删「原来在这条轨上、现在没有任何段引用」的，别的素材一概不碰。
    old_ids = {s.get("material_id") for s in old}
    old_anim = {r for s in old for r in (s.get("extra_material_refs") or [])}
    alive = {s.get("material_id")
             for t in (doc.get("tracks") or []) for s in (t.get("segments") or [])}
    alive_anim = {r for t in (doc.get("tracks") or []) for s in (t.get("segments") or [])
                  for r in (s.get("extra_material_refs") or [])}
    mats_box["texts"] = [m for m in mats
                         if not (m.get("id") in old_ids and m.get("id") not in alive)]
    if old_anim:
        mats_box["material_animations"] = [
            a for a in anims
            if not (a.get("id") in old_anim and a.get("id") not in alive_anim)]

    chars = [len(json.loads(m["content"])["text"]) for m in new_mats]
    return {
        "enabled": True,
        "lines": len(new_segs),
        "old_lines": len(old),
        "span_s": round((new_segs[-1]["target_timerange"]["start"]
                         + new_segs[-1]["target_timerange"]["duration"]) / US, 3),
        "chars_max": max(chars) if chars else 0,
        "timing": "audio" if use_real else "srt",
        "variant": subs.get("variant") or "zh-Hans",
        "max_drift_s": round(max_drift, 3),
        "style": {"font_size": _fsz or proto_mat.get("font_size"),
                  "text_size": proto_mat.get("text_size"),
                  "transform_y": (_sy if _sy is not None
                                  else (proto_seg.get("clip") or {}).get("transform", {}).get("y")),
                  "fill": _fill,
                  "stroke_width": _sw,
                  "overridden": bool(_fsz or _sy is not None or _fill or _sw is not None)},
    }


def _verify_tracks(doc: dict, orig: dict, *,
                   subtitle_rebuilt: bool = False) -> tuple[list[str], int, int]:
    """原草稿的每条轨是否还在、段 id 顺序是否一字未动。

    新加的音效轨会让「音频段总数」从 180 变成 234，所以不能只数总段数 ——
    必须按轨道 id 逐条比对，才看得出配音轨到底有没有被碰过。

    字幕轨是**有意重建**的（`subtitle_rebuilt`）：段 id 必然全变、条数从 180 变成
    八百多，这不是问题。但仍要确认它还在、不是空的，否则字幕会整条消失。
    """
    after = {t.get("id"): t for t in doc.get("tracks") or []}
    issues: list[str] = []
    n_audio = n_text = 0
    for t in orig.get("tracks") or []:
        a = after.get(t.get("id"))
        if a is None:
            issues.append(f"原轨道（{t.get('type')}，{len(t.get('segments') or [])} 段）不见了")
            continue
        s0 = [s.get("id") for s in t.get("segments") or []]
        s1 = [s.get("id") for s in a.get("segments") or []]
        if s0 != s1 and not (subtitle_rebuilt and t.get("type") == "text"):
            issues.append(f"原轨道（{t.get('type')}）的段变了：{len(s0)} → {len(s1)}")
        elif subtitle_rebuilt and t.get("type") == "text" and not s1:
            issues.append("字幕轨重建后是空的")
        if t.get("type") == "audio":
            n_audio += len(s1)
        elif t.get("type") == "text":
            n_text += len(s1)
    return issues, n_audio, n_text


def build_from_template(plan: dict, draft_root: str, draft_name: str,
                        template_dir: str, allow_replace: bool) -> dict:
    template = Path(template_dir)
    if not (template / "draft_content.json").is_file():
        raise SystemExit(f"[draft] 模板草稿里没有 draft_content.json：{template}")

    dst = Path(draft_root) / draft_name
    if dst.exists():
        if not allow_replace:
            raise SystemExit(f"[draft] 草稿已存在：{dst}（要覆盖请开 jianying.allow_replace）")
        print(f"[draft] 覆盖已存在的草稿：{dst}")
        shutil.rmtree(dst)
    _copy_template(template, dst)

    content_path = dst / "draft_content.json"
    raw = content_path.read_text(encoding="utf-8")
    n_ph = len(_PH_RE.findall(raw))
    if n_ph:
        raw = _PH_RE.sub(str(dst).replace("\\", "/"), raw)
        content_path.write_text(raw, encoding="utf-8")
    orig = json.loads(raw)
    _fix_meta(dst, draft_name, str(draft_root))

    mats0 = orig.get("materials") or {}
    n_src_audio = len(mats0.get("audios") or [])
    n_src_text = len(mats0.get("texts") or [])
    name_txt = {t.get("name") for t in mats0.get("texts") or []}

    script = DraftFolder(str(draft_root)).load_template(draft_name)
    # 画布以计划为准（2560×1440）。模板草稿自带 1920×1080，`load_template` 会照抄，
    # 而 SDK 的 `dumps()` 又按 `script.width/height` 重写 canvas_config —— 两处都得改，
    # 否则台标像素边距、画面素材 scale 的基准就和实际画布对不上。
    _canvas = plan.get("canvas") or {}
    if _canvas.get("width") and _canvas.get("height"):
        script.width = int(_canvas["width"])
        script.height = int(_canvas["height"])
    allow_overlap = bool(plan.get("draft_allow_overlap", True))

    # ---- V1 画面：插到最底层（字幕轨本来就在它上面） ----
    shots = plan["shots"]
    v_ref = script.insert_track(TrackSpec(TrackType.video, TRACK_VIDEO), at_index=0)
    materials: dict[str, VideoMaterial] = {}
    n_seg = n_kf = n_tr = 0
    end_us = 0
    for shot in shots:
        img = shot["image"]
        if img not in materials:                     # 同一张图的所有刀共用一份素材
            materials[img] = VideoMaterial(img)
        mat = materials[img]
        segs = shot["segments"]
        for i, spec in enumerate(segs):
            d = int(spec["dur_us"])
            v = VideoSegment(mat, Timerange(int(spec["start_us"]), d),
                             source_timerange=Timerange(0, d), volume=0.0)
            if _apply_motion(v, spec):
                n_kf += 1
            n_seg += 1
            end_us = max(end_us, int(spec["start_us"]) + d)
            # 段级转场优先（一图多刀：刀与刀之间也能叠化）。老计划只有镜级
            # transition_out、且本就只挂最后一刀，取不到时行为与以前完全一致。
            tr = spec.get("transition_out") or (
                shot.get("transition_out") if i == len(segs) - 1 else None)
            if tr:
                if tr.get("overlap") and not allow_overlap:
                    raise SystemExit(
                        f"[draft] 草稿模式下不能挂重叠式转场（镜 {shot['id']} → {tr['name']}）："
                        "配音轨在草稿里是固定的，重叠转场要补偿时长会整片漂移。"
                        "要么把 jianying.draft_allow_overlap 打开，要么重跑 S6-a 让 edit.py 降级")
                tt = _check_transition(tr["name"], bool(tr.get("overlap")))
                v.add_transition(tt, duration=f"{float(tr['dur_s'])}s")
                n_tr += 1
            script.add_segment(v, v_ref)

    total_us = end_us
    total_s = total_us / US

    # ---- V2 浮尘 / V3 扫光：叠加素材，滤色混合，不动画面本身 ----
    air = plan.get("atmosphere") or {}
    n_air = _add_overlay_track(script, air.get("segments"), TRACK_AIR, 1, "浮尘") \
        if air.get("enabled") else 0
    swe = plan.get("light_sweep") or {}
    n_sweep = _add_overlay_track(script, swe.get("cues"), TRACK_SWEEP, 2, "扫光") \
        if swe.get("enabled") else 0

    # ---- V4 台标：最顶层，全片一张静态图（位置见 logo.transform_x/y）----
    # 插在扫光之后（at_index=3）：台标是水印，必须压在所有画面层之上。字幕轨的
    # render_index 是 14000+，仍在它上面，但一个在底部一个在左上角，不会互相遮挡。
    n_logo = _add_logo_track(script, plan.get("logo") or {}, total_us, 3, plan["canvas"])

    # ---- 音效轨：按 kind 现建，不留空轨 ----
    # `note` = S5 标注按文稿从工具层 21 条素材里挑的那条（主路径）；
    # boom / wind / wind_swell 是旧的自造规则，`sfx.auto=false` 后恒为空，代码留着。
    counts = {"boom": 0, "wind": 0, "wind_swell": 0, "note": 0}
    for cue in plan.get("sfx") or []:
        kind = str(cue.get("kind") or "")
        path = cue.get("path") or ""
        if not kind or not (path and Path(path).is_file()):
            continue
        d = int(cue["dur_us"])
        a = AudioSegment(path, Timerange(int(cue["start_us"]), d),
                         source_timerange=Timerange(0, d),
                         volume=float(cue["volume"]))
        fi, fo = float(cue.get("fade_in_s") or 0), float(cue.get("fade_out_s") or 0)
        if fi > 0 or fo > 0:
            a.add_fade(f"{max(fi, 0.02)}s", f"{max(fo, 0.02)}s")
        _add_audio_segment(script, a, TRACK_SFX.get(kind) or TRACK_NOTE)
        counts[kind] = counts.get(kind, 0) + 1

    n_bgm = 0
    bgm = plan.get("bgm") or {}
    bgm_path = bgm.get("path") or ""
    if bgm_path and Path(bgm_path).is_file():
        ref = script.append_track(TrackSpec(TrackType.audio, TRACK_BGM))
        vol = db_to_linear(float(bgm["db"]))
        src = _audio_duration(bgm_path)
        if src and src > 0 and bool(bgm.get("loop", True)):
            pos = 0.0
            while pos < total_s and n_bgm < 400:
                piece = min(src, total_s - pos)
                script.add_segment(
                    AudioSegment(bgm_path, Timerange(int(pos * US), int(piece * US)),
                                 source_timerange=Timerange(0, int(piece * US)),
                                 volume=vol), ref)
                pos += piece
                n_bgm += 1
        else:
            script.add_segment(AudioSegment(bgm_path, Timerange(0, total_us),
                                            volume=vol), ref)
            n_bgm = 1

    script.save()

    # ---- 保存后：还原被 SDK 改写的两处，再自查一遍配音/字幕轨 ----
    doc = json.loads(content_path.read_text(encoding="utf-8"))
    n_restored = _restore_imported(doc, orig, draft_name, plan.get("canvas"))
    # 字幕必须放在 `_restore_imported` **之后**：那一步会把原段的 render_index
    # 还原成 14000，母版要带着这个值才能让新字幕也落在文本层。
    sub = _rebuild_subtitles(doc, plan)
    content_path.write_text(json.dumps(doc, ensure_ascii=False, indent=4),
                            encoding="utf-8")

    issues, n_audio_after, n_text_after = _verify_tracks(
        doc, orig, subtitle_rebuilt=bool(sub.get("enabled")))
    audios = (doc.get("materials") or {}).get("audios") or []
    missing = [a for a in audios if not Path(str(a.get("path") or "")).is_file()]
    texts_after = {t.get("name") for t in (doc.get("materials") or {}).get("texts") or []}

    return {
        "path": str(dst), "template": str(template),
        "segments": n_seg, "keyframed": n_kf, "transitions": n_tr,
        "materials": len(materials), **counts, "bgm_pieces": n_bgm,
        "timeline_s": round(total_s, 3),
        "net_s": float(plan.get("voice_duration_s") or 0),
        "placeholder_fixed": n_ph, "restored_segments": n_restored,
        "src_audio_segments": n_audio_after, "src_audio_expect": n_src_audio,
        "src_text_segments": n_text_after, "src_text_expect": n_src_text,
        "texts_changed": len(name_txt ^ texts_after),
        "air_segments": n_air, "sweep_cues": n_sweep, "logo": n_logo,
        "subtitle": sub,
        "track_issues": issues,
        "missing_audio": len(missing),
        "missing_audio_sample": str(missing[0].get("path")) if missing else "",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="银发电台 edit_plan → 剪映草稿")
    ap.add_argument("--render-plan", required=True, type=Path)
    ap.add_argument("--draft-root", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--allow-replace", action="store_true")
    ap.add_argument("--template", default="",
                    help="原草稿目录：给了就走「复制草稿 + 只加画面/音效轨」的模板模式")
    args = ap.parse_args(argv)

    plan = json.loads(args.render_plan.read_text(encoding="utf-8"))
    if args.template:
        info = build_from_template(plan, args.draft_root, args.name,
                                   args.template, args.allow_replace)
        print(f"[draft] 草稿已写入：{info['path']}")
        print(f"[draft] 模板：{info['template']}（占位符改写 {info['placeholder_fixed']} 处，"
              f"还原原有段 {info['restored_segments']} 条）")
        print(f"[draft] 新增画面轨 {info['segments']} 段（{info['materials']} 张素材）"
              f" / 关键帧段 {info['keyframed']} / 转场 {info['transitions']}")
        print(f"[draft] 新增音效：标注 {info['note']} 条"
              + (f" / 鼓声 {info['boom']}" if info.get('boom') else "")
              + (f" / 风声 {info['wind']}+{info['wind_swell']}" if info.get('wind') else "")
              + f" / BGM {info['bgm_pieces']} 段")
        sub = info.get("subtitle") or {}
        if sub.get("enabled"):
            vz = "，台湾正体" if sub.get("variant") == "zh-Hant-TW" else ""
            st = sub.get("style") or {}
            src_note = "按配置覆盖" if st.get("overridden") else "继承模板"
            rgb = st.get("fill")
            color_note = ("#" + "".join(f"{round(c * 255):02X}" for c in rgb)) if rgb else "母版色"
            print(f"[draft] 字幕重建：{sub['old_lines']} 条整段 → {sub['lines']} 条短句"
                  f"（最长 {sub['chars_max']} 字，铺到 {sub['span_s']}s，"
                  f"字号 {st.get('font_size')}、y={st.get('transform_y')}、"
                  f"色 {color_note}、描边 {st.get('stroke_width')}"
                  f"（{src_note}）{vz}）")
        else:
            print(f"[draft] 字幕未重建：{sub.get('reason') or '未知'}（沿用模板原字幕轨）")
        print(f"[draft] 原轨自查：配音段 {info['src_audio_segments']}/"
              f"{info['src_audio_expect']}，字幕段 {info['src_text_segments']}/"
              f"{info['src_text_expect']}，字幕文字变动 {info['texts_changed']} 条")
        if info["track_issues"]:
            for msg in info["track_issues"]:
                print(f"[draft] ⚠ 原轨被动了：{msg}")
        if info["missing_audio"]:
            print(f"[draft] ⚠ {info['missing_audio']} 段配音 mp3 找不到，"
                  f"第一处：{info['missing_audio_sample']}")
        diff = info["timeline_s"] - info["net_s"]
        print(f"[draft] 画面轨到 {info['timeline_s']}s，配音净长 {info['net_s']}s"
              f"（差 {diff:+.3f}s，草稿模式应为 0）")
        return 0

    info = build(plan, args.draft_root, args.name, args.allow_replace)
    print(f"[draft] 草稿已写入：{info['path']}")
    print(f"[draft] 画面 {info['segments']} 段（{info['materials']} 张素材）"
          f" / 关键帧段 {info['keyframed']} / 转场 {info['transitions']}")
    print(f"[draft] 字幕 {info['subtitles']} 条 / BGM {info['bgm_pieces']} 段 / "
          f"标注音效 {info['note']} 条"
          + (f" / 鼓声 {info['boom']}" if info.get('boom') else "")
          + (f" / 风声 {info['wind']}+{info['wind_swell']}" if info.get('wind') else ""))
    print(f"[draft] 配音 {info['voice_runs']} 段（{info['scene_effects']} 段带场景音）")
    print(f"[draft] 台标："
          + ("已加 V4 轨（全片常驻）" if info.get("logo")
             else "未加（logo.enabled=false 或素材缺失，见上方告警）"))
    _st = (plan.get("subtitles") or {}).get("style") or {}
    if _st:
        print(f"[draft] 字幕样式：字号 {_st.get('font_size')}、y={_st.get('transform_y')}、"
              f"色 {_st.get('fill_color')}、描边 {_st.get('stroke_width')}")
    diff = info["timeline_s"] - info["net_s"]
    print(f"[draft] 草稿轨长 {info['timeline_s']}s / 配音净长 {info['net_s']}s"
          f"（差 {diff:.3f}s = 重叠式转场的补偿量；出片总长应回到 {info['net_s']}s）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
