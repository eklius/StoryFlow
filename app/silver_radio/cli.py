"""银发电台 · 说书视频流水线 CLI。

**一步一条命令，没有「全跑」入口**（2026-11-22 移除 `all`）。
每阶段都只做自己那一步；要往下走就显式敲下一条，跳过/重做也由调用方逐条决定。
默认「三态落盘」（洗稿/分镜两步）：`prompt` 落盘 Prompt、agent 跑模型、`check` 校验定稿。

    py -m silver_radio init   我的故事                  # 建工程
    py -m silver_radio prompt 我的故事 polish           # 拼洗稿 Prompt → prompts/01_polish.md
    py -m silver_radio check  我的故事 polish 结果.txt   # 校验并落盘（'-' 从 stdin 读）
    py -m silver_radio prompt 我的故事 shots            # 拼分镜 Prompt → prompts/02_shots.md
    py -m silver_radio check  我的故事 shots 分镜.json   # 校验并落盘
    py -m silver_radio status 我的故事                  # 看三态（Prompt / Raw / 定稿）
    py -m silver_radio voice  我的故事 --draft 11月12日   # S2 直接读剪映草稿（配音+字幕+时间轴）
    py -m silver_radio voice  我的故事 --srt 字幕.srt    # S2 导入剪映配音+字幕
    py -m silver_radio voice  我的故事                   # S2 按 voice.mode 跑（indextts=本地克隆合成）
    py -m silver_radio voice  我的故事 --dry-run         # S2 开工体检（切块数 / 本地服务是否在跑）
    py -m silver_radio images 我的故事 --limit 6        # S4 出 2K 图（先出 6 张验收）
    py -m silver_radio annotate 我的故事                # S5 标注（新工程自动内嵌，不调 LLM）
    py -m silver_radio draft  我的故事 --dry-run        # 只出剪辑计划并打印统计
    py -m silver_radio draft  我的故事                  # S6 出剪映草稿

通用选项写在工程名前后都可以：--dry-run / --limit N / --source / --output /
--name-override / --force / --srt。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

from . import (annotate, dedup, draft, llmstage, images, oralcheck, packaging,
               polish, rename, rework, shots, voice, voices)
from .config import load_raw, load_system, save_project_config, set_current_project
from .project import Project, find_source

def _show(result) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


def _parse_avd(text: str) -> int | None:
    """平均观看时长：接受 "6:47" 或 "407"（秒），空串返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        if len(parts) == 2 and all(x.isdigit() for x in parts):
            return int(parts[0]) * 60 + int(parts[1])
        raise ValueError(f"--avd 格式不对：{text!r}，用 M:SS（如 6:47）或秒数（如 407）")
    if text.isdigit():
        return int(text)
    raise ValueError(f"--avd 格式不对：{text!r}，用 M:SS（如 6:47）或秒数（如 407）")


def _mmss(sec: float) -> str:
    sec = max(0.0, float(sec or 0))
    return f"{int(sec // 60):02d}:{int(sec % 60):02d}"


def _resolve_voice_arg(arg: str, pool: list[dict]) -> dict | None:
    """把 ``init --voice`` 的写法对到白名单里的一个音色。

    支持三种写法（都大小写不敏感）：
    * 序号，``1`` 起（按下拉顺序，即文件名排序）；
    * 名字或文件名的一部分，``女1号`` / ``国保`` / ``老年女1号.WAV``；
    * 完整名字。

    对不上或有歧义一律返回 None —— **不猜**。猜错一个音色，S2 是不可逆的，
    整片 50 分钟都要重配，宁可在 init 这一步多打一行字。
    """
    a = (arg or "").strip().lower()
    if not a:
        return None
    for v in pool:                                   # 完整名 / 文件名
        if a in (v["name"].lower(), v["file"].lower()):
            return v
    if a.isdigit():                                  # 序号
        i = int(a) - 1
        return pool[i] if 0 <= i < len(pool) else None
    # 性别简写 男/女：老年国保的文件名里没有「男」字，直接搜名字搜不到。
    # 只在「白名单恰好一男一女」时按「含女字 / 不含女字」互补推断；
    # 白名单不是两个就退回纯字面匹配，匹配不到返回 None，绝不在多音色里猜。
    if a in ("男", "女", "m", "f", "male", "female"):
        want_f = a in ("女", "f", "female")
        if len(pool) == 2:
            cand = [v for v in pool if ("女" in v["name"]) == want_f]
            if len(cand) == 1:
                return cand[0]
        hits = [v for v in pool if a in v["name"].lower()]
        return hits[0] if len(hits) == 1 else None
    hits = [v for v in pool if a in v["name"].lower() or a in v["file"].lower()]
    return hits[0] if len(hits) == 1 else None       # 命中多个不猜


def _print_voice_pool(pool: list[dict]) -> None:
    for i, v in enumerate(pool, 1):
        sp = f" · {v['speed']:.2f} 字/秒" if v.get("speed") else ""
        print(f"  {i}. {v['name']}（{v['file']}）{sp}")


def _run_stage(stage: str, p: Project, args) -> dict:
    if stage == "polish":
        return polish.run(p, dry_run=args.dry_run,
                          source_override=args.source or None, force=args.force,
                          original=getattr(args, "original", False),
                          rewrite=getattr(args, "rewrite", False),
                          from_path=getattr(args, "from_file", "") or None)
    if stage == "voice":
        # 第一行就把音色和语速打出来：S2 不可逆，跑 50 分钟才发现配错音色
        # 代价太大。语速以 voice_speed 映射为准，所以这里显示的就是实际生效值。
        vcfg = load_raw(p.name).get("voice") or {}
        tts = vcfg.get("indextts") or {}
        ref = str(tts.get("reference_audio") or "")
        if ref:
            spd, src = voice.speed_source(vcfg)
            print(f"配音人：{Path(ref).stem} · 语速 ×{spd:g}"
                  + ("（音色决定）" if src == "indextts.voice_speed" else ""))
        return voice.run(p, dry_run=args.dry_run,
                         srt_override=getattr(args, "srt", "") or "",
                         draft_override=getattr(args, "draft", "") or "",
                         force=args.force)
    if stage == "shots":
        return shots.run(p, dry_run=args.dry_run, force=args.force)
    if stage == "images":
        return images.run(p, dry_run=args.dry_run, limit=args.limit,
                          review=not getattr(args, "no_review", False))
    if stage == "annotate":
        return annotate.run(p, dry_run=args.dry_run, force=args.force)
    if stage == "packaging":
        return packaging.run(p, dry_run=args.dry_run, force=args.force,
                             image=getattr(args, "image", False),
                             mode=getattr(args, "mode", "") or "",
                             pick=getattr(args, "pick", -1),
                             cover_set=getattr(args, "cover_set", -1))
    if stage == "cover":
        return packaging.generate_cover(
            p, dry_run=args.dry_run, force=args.force,
            mode=getattr(args, "mode", "") or "", pick=getattr(args, "pick", -1),
            cover_set=getattr(args, "cover_set", -1))
    if stage == "draft":
        return draft.run(p, dry_run=args.dry_run, limit=args.limit,
                         name_override=args.name_override or "")
    raise ValueError(stage)


def _common(parser: argparse.ArgumentParser, *, with_name: bool = True) -> None:
    if with_name:
        parser.add_argument("name", help="工程名（workspace/<name>/）")
    parser.add_argument("--dry-run", action="store_true", help="只预演，不调 API / 不写 mp4")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 镜（小样验收）")
    parser.add_argument("--source", default="", help="init/prompt/check 指定原始故事 txt（洗稿字数下限按这份算）")
    parser.add_argument("--srt", default="", help="voice 指定现成字幕 srt（覆盖 voice.srt_path；indextts 模式会自动生成，不用给）")
    parser.add_argument("--draft", default="", help="voice 指定剪映草稿名（覆盖 voice.draft_name；走「读剪映草稿」模式）")
    parser.add_argument("--name-override", default="", help="draft 指定草稿名")
    parser.add_argument("--force", action="store_true", help="已定稿也重做")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="silver_radio",
        description="StoryFlow：成稿 → 电台文稿 → 配音 → 分镜 → N 张 2K 胶片图 → 剪映草稿",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    parsers: dict[str, argparse.ArgumentParser] = {}
    for name, help_ in [
        ("init", "建工程目录"),
        ("polish", "S1 洗稿（agent 模式下拼 Prompt / 校验落盘）"),
        ("voice", "S2 配音与时长"),
        ("shots", "S3 分镜（agent 模式下拼 Prompt / 校验落盘）"),
        ("images", "S4 批量出 2K 胶片图"),
        ("annotate", "S5 标注（新工程自动内嵌进 shots.json；老工程才单独跑）"),
        ("draft", "S6 剪映草稿（运镜/转场/标注音效/浮尘扫光/字幕/BGM）"),
        ("packaging", "包装：YouTube 标题 + 缩略图（三态落盘；--image 顺带出图）"),
        ("cover", "只出缩略图（读 packaging.json，一张，要钱）"),
        ("status", "查看工程状态 + LLM 三态"),
        ("risk", "扫描提示词里的出图审核高风险词（不出图、不花钱）"),
        ("oral", "洗稿口语体检：对白/碎句/逗号/典故词（只读，不改任何文件）"),
        ("sample", "取 3 段样本合成试听（本地 TTS，不花钱、不写 state；约 4 分钟）"),
    ]:
        parsers[name] = sub.add_parser(name, help=help_)
        _common(parsers[name])

    # 只重算字幕时间轴：配音不动，重新对轴（改 cue 粒度 / 对轴方式后也用它）
    rs = sub.add_parser("srt", help="只重算字幕时间轴（读现有 voice.wav，不重跑配音）")
    rs.add_argument("name", help="工程名（workspace/<name>/）")
    rs.add_argument("--fix-text", action="store_true",
                    help="只把 voice.srt 的文本对齐到 script.txt，时间轴一个数不动"
                         "（洗稿事后改了几个字，不必重跑配音；原文件备份成 .srt.bak）")

    # 响度归一化：只处理现有 voice.wav，不重跑 TTS（时长不变，字幕/分镜都不用重算）
    ln = sub.add_parser(
        "loudnorm",
        help="把现有 voice.wav 归一化到目标响度（不重跑配音；--redraft 顺带重出草稿）")
    ln.add_argument("name", help="工程名（workspace/<name>/）")
    ln.add_argument("--target", type=float, default=None,
                    help="目标 LUFS（默认读 voice.loudness_target，通常是 -16；"
                         "想对齐 YouTube 基准给 -14）")
    ln.add_argument("--force", action="store_true",
                    help="已经很接近目标也照样处理（默认跳过，不给已经达标的再叠一层限幅）")
    ln.add_argument("--dry-run", action="store_true", help="只量当前响度，不写任何文件")
    ln.add_argument("--redraft", action="store_true",
                    help="归一化后重跑 S6，出一份新草稿（旧草稿不动）")

    # 时间轴重算：S3 已定稿后，voice.srt 变了只要重算时长/字幕行，不必重粘分镜
    rt = sub.add_parser("retime",
                        help="按新 voice.srt 重算每镜时长与字幕行（不调 LLM、不重出图）")
    rt.add_argument("name", help="工程名（workspace/<name>/）")
    rt.add_argument("--dry-run", action="store_true", help="只报差异，不写文件")

    # 配音分段清单：看清每段对应哪个编号，改一句台词只重配那一段
    pts = sub.add_parser("parts",
                         help="配音分段清单：列段号 / 单段重配（改台词也只重配那一段）")
    pts.add_argument("name", help="工程名（workspace/<name>/）")
    pts.add_argument("--redo", type=int, default=0, metavar="N",
                     help="只重配第 N 段（从 1 起）。不带就是列清单")
    pts.add_argument("--text", default="",
                     help="配合 --redo：先把这句台词改成它再重配（会改 script.txt，"
                          "原稿备份到 cache/）")

    # 停顿降噪：只改现有 voice.wav 的电平，不重合成、时长一个样本不变
    cln = sub.add_parser(
        "clean", help="停顿降噪：抹掉句间停顿里的克隆底噪（不重合成、时长不变）")
    cln.add_argument("name", help="工程名（workspace/<name>/）")
    cln.add_argument("--keep", action="store_true",
                     help="先把原文件备份成 voice.preclean.wav")

    parsers["polish"].add_argument(
        "--original", action="store_true",
        help="原创模式：稿件已由上游写好，只做归一化 + 体检 + 写 script.txt（不调 LLM、不比对原文）")
    parsers["polish"].add_argument(
        "--rewrite", action="store_true",
        help="明确允许重写 script.txt。script.txt 已存在时，不加这个参数 S1 会拒绝执行"
             "（api/cli 模式）或只拼 Prompt 不落盘（agent 模式）")
    parsers["polish"].add_argument(
        "--from", dest="from_file", default="", metavar="FILE",
        help="配合 --original：指定要体检并落盘的那份正文（默认用现有 script.txt，"
             "没有才回落到 input/<剧名>.txt）")
    parsers["shots"].add_argument(
        "--verify", action="store_true",
        help="只复核已定稿的 shots.json 是否满足契约（镜数/时长/文案覆盖/分层比例），不重跑、不花钱")

    # 题材 profile：看有哪些、某个长什么样、某部剧生效的是哪一个
    pf = sub.add_parser("profile", help="分镜题材 profile：列表 / 详情 / 某部剧生效的那个")
    pf.add_argument("profile_name", nargs="?", default="", metavar="PROFILE",
                    help="profile 名（如 realist-contemporary）；不给就列出全部")
    pf.add_argument("--project", default="", help="看这部工程生效的 profile")

    # 包装与出图的额外开关（只加在这两个子命令上，不影响别的）
    for name in ("packaging", "cover"):
        parsers[name].add_argument(
            "--mode", choices=("poster", "scene", "composite"), default="",
            help="poster=整张海报（模型连字一起画，旧模式）/ scene=纯画面留白 "
                 "/ composite=程序合成（默认：左 853px 人物 + 右 1707px 文字）")
        parsers[name].add_argument(
            "--pick", type=int, default=-1,
            help="选定第 N 条标题（0 起），并写回 packaging.json")
        parsers[name].add_argument(
            "--cover-set", type=int, default=-1,
            help="选定第 N 组封面文案（0 起），并写回 packaging.json")
    parsers["packaging"].add_argument(
        "--image", action="store_true", help="落盘成功后顺带出缩略图（要钱）")
    parsers["images"].add_argument(
        "--no-review", action="store_true",
        help="出图后不跑画面复核（默认会复核：重复构图/跨剧重复/正脸）")

    # 上线冻结：标记后 S1 定稿与返工在入口直接拒绝（不靠"记得别碰"）
    pb = sub.add_parser(
        "publish", help="标记已上线/解冻：冻结后不可洗稿与返工")
    pb.add_argument("name", help="工程名（workspace/<name>/）")
    pb.add_argument("--note", default="", help="备注（发在哪个平台、日期）")
    pb.add_argument("--package", action="store_true",
                    help="先生成 S7 发布包（publish/），再标记上线")
    pb.add_argument("--undo", action="store_true", help="解冻（解除上线标记）")

    # 第 7 天数据回填：记进 publish/feedback.csv，下一期包装 Prompt 会读它
    fb = sub.add_parser(
        "feedback", help="回填第 N 天数据（观看/CTR/平均观看 → publish/feedback.csv）")
    fb.add_argument("name", help="工程名（workspace/<name>/）")
    fb.add_argument("--views", type=int, required=True, help="观看次数")
    fb.add_argument("--impressions", type=int, default=0, help="展示次数")
    fb.add_argument("--ctr", type=float, default=None, help="点击率 %（如 5.2）")
    fb.add_argument("--avd", default="", help="平均观看时长，M:SS 或秒数（如 6:47 或 407）")
    fb.add_argument("--avg-view-pct", type=float, default=None, help="平均观看百分比（如 22）")
    fb.add_argument("--watch-hours", type=float, default=None, help="观看时长（小时）")
    fb.add_argument("--new-subs", type=int, default=None, help="新增订阅者")
    fb.add_argument("--video-id", default="", help="YouTube 视频 ID")
    fb.add_argument("--publish-date", default="", help="发布日期 YYYY-MM-DD")
    fb.add_argument("--day", type=int, default=7, help="第几天的数据（默认 7）")
    fb.add_argument("--note", default="", help="备注")

    # 出图后画面复核：只读，不改任何文件、不重出图
    rv = sub.add_parser("review", help="出图后画面复核：重复构图/跨剧重复/正脸（只读）")
    rv.add_argument("name", help="工程名（workspace/<name>/）")
    rv.add_argument("--no-face", action="store_true", help="跳过正脸检测")

    # 去同质化：体检原文↔成稿的连续重合度，列出要返工的段（只读，不改稿）
    dd = sub.add_parser(
        "dedup", help="去同质化体检：原文↔成稿连续重合度，列出要返工的段")
    dd.add_argument("name", help="工程名（workspace/<name>/）")
    dd.add_argument("--size", type=int, default=0,
                    help=f"每段汉字数（默认 {dedup.SEG_CHARS}）")

    # 专名脱敏：人名地名换虚构名（程序做全文替换，不让 LLM 边写边改）
    rn = sub.add_parser(
        "rename", help="专名脱敏：人名地名换虚构名（先出 Prompt，再回收 JSON）")
    rn.add_argument("name", help="工程名（workspace/<name>/）")
    rn.add_argument("--check", default="", metavar="FILE",
                    help="收 LLM 返回的映射 JSON，落 rename.json（'-' 从 stdin 读）")

    # 返工超标段：抽骨架 → 从零重写 → 原位替换（不给原文，从根上避免重合）
    rw = sub.add_parser(
        "rework", help="返工超标段：抽骨架 → 从零重写 → 原位替换")
    rw.add_argument("name", help="工程名（workspace/<name>/）")
    rw.add_argument("--seg", type=int, default=-1, metavar="N",
                    help="第 N 段（从 0 起）。不给就打印进度")
    rw.add_argument("--skeleton", default="", metavar="FILE",
                    help="收骨架 JSON 并接着生成重写 Prompt（'-' 从 stdin 读）")
    rw.add_argument("--apply", default="", metavar="FILE",
                    help="收重写正文，替换回成稿后立刻复验（'-' 从 stdin 读）")
    rw.add_argument("--force", action="store_true",
                    help="跳过回滚保护（重合变差/字数骤降也收下）")

    # 三态落盘的成对命令
    pp = sub.add_parser("prompt", help="拼完整 Prompt 落盘到 prompts/（不调 LLM）")
    _common(pp)
    pp.add_argument("stage", choices=llmstage.STAGES, help="polish=归一化/改写 / shots=分镜")

    cp = sub.add_parser("check", help="校验并落盘 LLM 返回原文（'-' 从标准输入读）")
    _common(cp)
    cp.add_argument("stage", choices=llmstage.STAGES)
    cp.add_argument("file", help="结果文件路径；传 - 从标准输入读")

    ctp = sub.add_parser(
        "content",
        help="一键生成发布成品：缩略图 + 发布文案 + 标题候选 → workspace/<剧>/content/"
             "（标题与缩略图字要先让用户选定）")
    ctp.add_argument("name", help="工程名（workspace/<name>/）")
    ctp.add_argument("--dry-run", action="store_true", help="只预演，不写文件不出图")
    ctp.add_argument("--force", action="store_true",
                     help="已有缩略图也重出一张（要钱，约 ¥0.01）")

    chap = sub.add_parser(
        "chapters",
        help="用 voice.srt 的真实秒数重算章节时间轴，并重建发布文案（导语+章节）")
    _common(chap)

    # 扫光回填：老工程的 shots.json 没有 LLM 的 sweep 字段时用它一次性补齐
    swp = sub.add_parser(
        "sweep", help="按三类启发式判断哪些镜该加扫光（老工程回填，不调 LLM）")
    swp.add_argument("name", help="工程名（workspace/<name>/）")
    swp.add_argument("--write", action="store_true",
                     help="把判断写进 shots.json 的 sweep 字段（不加只打印清单）")
    swp.add_argument("--force", action="store_true",
                     help="连已有 sweep 值的镜一起重算")

    cfgp = sub.add_parser("config", help="打印合并后的生效配置（密钥脱敏）")
    cfgp.add_argument("name", nargs="?", default="",
                      help="工程名（可选）：给了就打印该剧的剧级生效配置")

    # 建工程时定配音人：白名单校验，对不上直接报错，不吃出厂默认：
    # 不指定就默默吃出厂音色（男声），10 篇里 9 篇女性主角会全部配错。
    parsers["init"].add_argument(
        "--voice", default="",
        help="配音人：白名单里的序号或名字（如 2 / 女1号 / 老年国保）。"
             "新建工程必须给；老工程重跑可省，给了就改这一部")
    parsers["init"].add_argument(
        "--brand", default="",
        help="品牌档（config/brands/<名>.json）。不指定就吃默认 silver_radio；"
             "给了不存在的名字会报错并列出可选清单")
    parsers["init"].add_argument(
        "--profile", default="",
        help="分镜题材档（prompts/profiles/<名>.md）。不指定就用品牌档 "
             "defaults.shots_profile；两者都没有会报错并列出可选清单")

    # 剧级风格串（v2 P0-2）：看确认页 / 校验 / 写字模板
    st = sub.add_parser(
        "style",
        help="剧级风格串：打印「风格确认」页 / 只校验 / 写空模板（S3 之前必跑）")
    st.add_argument("name", help="工程名（workspace/<name>/）")
    st.add_argument("--check", action="store_true",
                    help="只校验，不过就退出码 1（不打印确认页）")
    st.add_argument("--template", action="store_true",
                    help="写一份空模板到 workspace/<剧>/style.json（已存在不覆盖，除非 --force）")
    st.add_argument("--force", action="store_true", help="配 --template：覆盖已有文件")
    st.add_argument("--quiet", action="store_true", help="只打结论一行")
    # 协调器（v2 P0-3）：按顺序推进，遇到要模型写正文的步骤就停
    fl = sub.add_parser(
        "flow",
        help="协调器：按 S1→S7 顺序推进，跳过已完成的；遇到要模型写正文的步骤只拼 Prompt 就停")
    fl.add_argument("name", help="工程名（workspace/<name>/）")
    fl.add_argument("--from", dest="from_stage", default="", metavar="STAGE",
                    help="从这个阶段开始（polish/voice/shots/images/annotate/draft/packaging）")
    fl.add_argument("--stop-before", dest="stop_before", default="", metavar="STAGE",
                    help="跑到这个阶段之前停（例：--stop-before images 只跑到分镜）")
    fl.add_argument("--limit", type=int, default=0,
                    help="images/draft 只处理前 N 个（先 --limit 3 看风格）")
    fl.add_argument("--dry-run", action="store_true", help="只打印会做什么，不执行")
    fl.add_argument("--force", action="store_true", help="已完成的阶段也重做")

    return ap


def _read_file_arg(path: str) -> str:
    """读 check/apply 的结果文件；传 `-` 从标准输入读（长文本不用先存盘）。"""
    if path == "-":
        return sys.stdin.read()
    fp = Path(path)
    if not fp.is_file():
        raise FileNotFoundError(f"结果文件不存在：{fp}")
    return fp.read_text(encoding="utf-8-sig")


def _cmd_profile(args) -> int:
    """`profile` 子命令：列清单 / 看一份的生效参数 / 看某部剧在用哪一份。"""
    from . import shot_profile as sp

    want = (args.profile_name or "").strip()
    proj = (getattr(args, "project", "") or "").strip()
    active = ""
    if proj:
        set_current_project(proj)
        try:
            prof = sp.from_config()
        except (FileNotFoundError, ValueError) as exc:
            print(f"✗ {exc}")
            return 1
        active = prof.name if prof else ""
        print(f"工程 {proj} 生效的 profile：{active or '（未配置 → S3 无法开始）'}")
        if prof:
            print(f"  切分口径 {prof.cut_granularity}"
                  + (f"，镜数区间 {prof.shot_range[0]}–{prof.shot_range[1]}"
                     if prof.shot_range else "，镜数由配音时长算"))

    if not want:
        names = sp.available()
        if not names:
            print(f"{sp.PROFILES_DIR} 下还没有任何 profile")
            return 0
        print("可用 profile：")
        for n in names:
            p = sp.load(n)
            mark = " ←" if n == active else ""
            print(f"  {n:<24} {p.label}｜{p.cut_granularity}"
                  f"{'｜' + str(p.shot_range[0]) + '–' + str(p.shot_range[1]) if p.shot_range else ''}"
                  f"{mark}")
        print(f"\n详情：py -m silver_radio profile <名>")
        return 0

    try:
        p = sp.load(want)
    except (FileNotFoundError, ValueError) as exc:
        print(f"✗ {exc}")
        return 1
    _show({
        "name": p.name, "label": p.label, "source": str(p.source),
        "cut_granularity": p.cut_granularity,
        "shot_range": list(p.shot_range) if p.shot_range else None,
        "min_shot_s": p.min_shot_s, "max_shot_s": p.max_shot_s,
        "category_mix": p.category_mix,
        "style_suffix": p.style_suffix,
        "anchor_table": p.anchor_table,
        "director_mode": p.director_mode,
        "era_forbidden": list(p.era_forbidden),
        "visual_ref": p.visual_ref,
        "batch_size": p.batch_size,
    })
    return 0


def _cmd_loudnorm(p: Project, args) -> int:
    """只给现有 voice.wav 做响度归一化：不重跑 TTS，时长一个样本都不变。

    为什么需要这条命令：S2 的归一化只在「重新拼整段」时跑。已经出过片的工程
    想补做，重跑 S2 要 50 分钟（重合成 + 重对轴）；而响度只是幅度问题，拿现成
    的 wav 处理一遍就够 —— 字幕 / 分镜 / 草稿时间轴全都不用重算。

    覆盖 voice.wav 之前先把原件备份到 `_backup/`，文件名带上原来的响度值。
    """
    src = p.voice
    if not src.exists():
        print(f"✗ 找不到 {src}，先跑 S2")
        return 1

    cfg = load_raw(p.root.name)
    vcfg = cfg.get("voice") or {}
    raw = vcfg.get("loudness_target", None)
    default = -16.0 if raw is None else float(raw)
    target = default if args.target is None else float(args.target)
    if not target:
        print("✗ voice.loudness_target = 0（关闭），要处理就显式给 --target")
        return 1

    ffmpeg = (cfg.get("ffmpeg") or {}).get("exe") or "ffmpeg"
    tmp = src.with_name("voice.loudnorm.wav")

    def _drop_tmp() -> None:
        try:
            if tmp.exists():
                tmp.unlink()
        except BaseException:
            pass

    try:
        got = voice._normalize_loudness(
            src, tmp, ffmpeg, target,
            force=bool(getattr(args, "force", False)))
    except Exception as exc:
        print(f"✗ 归一化失败（{type(exc).__name__}: {exc}）")
        _drop_tmp()
        return 1

    cur = got["in_I"]
    print(f"当前：{cur:.1f} LUFS · 真峰值 {got['in_TP']:.1f} dBTP · 目标 {target:.0f} LUFS")
    if got.get("skipped"):
        _drop_tmp()
        print("✓ 已经贴在目标上，不用处理（确实要重做加 --force）")
        return 0
    if getattr(args, "dry_run", False):
        _drop_tmp()
        print(f"（--dry-run 没写文件）预计增益 {got['gain_db']:+.1f} dB")
        return 0

    bak = p.root / "_backup"
    bak.mkdir(parents=True, exist_ok=True)
    bak_file = bak / f"voice_原响度{cur:.1f}LUFS.wav"
    if not bak_file.exists():
        shutil.copyfile(src, bak_file)
    # 用复制覆盖而不是 move：剪映正开着旧草稿时会占住 voice.wav，move 会报 busy
    shutil.copyfile(tmp, src)
    _drop_tmp()

    print(f"✓ 归一化完成：{cur:.1f} → {target:.0f} LUFS（{got['gain_db']:+.1f} dB）")
    print("  时长没变，字幕 / 分镜时间轴一个数都不用重算")
    print(f"  原件备份：{bak_file}")
    print("  剪映里配音轨音量保持 100%，不要再手工拉"
          "（线性增益没有限幅保护，会把爆破音削裂）")

    if getattr(args, "redraft", False):
        print("重出草稿…")
        rep = draft.run(p, dry_run=False, limit=0, name_override="")
        name = (rep or {}).get("draft_name") if isinstance(rep, dict) else ""
        print(f"✓ 新草稿：{name}" if name else "✓ 草稿已重出")
        return 0
    print("下一步：想让草稿用上新音量，跑 `draft <剧名>`（约 9 秒），"
          "或者这次就加 --redraft 一步到位")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # `all` 已于 2026-11-22 移除（全链路直跑会把已完成阶段一起重做，代价不可控）。
    # 不再注册成子命令，但按老习惯敲了要能看懂：在解析前拦一句。
    if argv and argv[0] == "all":
        print("✗ all 已移除：一步一条命令，由你自己决定跑哪一步、什么时候重做。")
        print("  顺序：polish → voice → shots → images → annotate → draft"
              "（packaging / content 是旁路，洗完稿随时可做）")
        print("  先看现状：py -m silver_radio status <工程名>")
        return 2
    args = build_parser().parse_args(argv)

    if args.cmd == "config":
        cfg = load_raw(args.name or None)
        cfg.get("image", {})["api_key"] = "***"
        for k in ("polish", "shots"):
            cfg.get("llm", {}).get(k, {})["api_key"] = "***"
        _show(cfg)
        return 0

    if args.cmd == "profile":
        return _cmd_profile(args)

    name = args.name
    # 选定工程即设定「当前剧」：全链路几十处裸调 load_raw() 会自动带上剧级覆盖，
    # 无需逐个改调用点。
    set_current_project(name)
    if args.cmd == "init":
        src = Path(args.source) if args.source else find_source(name)
        fresh = not Project(name).root.is_dir()

        # ---- v2：品牌档 + 题材档（P0-1 / P0-10） ----
        # 这两件事必须在**建工程之前**校验完，否则会留下一个半成品工程目录。
        from . import brand as brand_mod, shot_profile
        from .config import _deep_merge, project_config_path

        bname = (getattr(args, "brand", "") or "").strip() or brand_mod.DEFAULT_BRAND
        try:
            bcfg = brand_mod.load(bname)
        except FileNotFoundError as exc:
            print(f"✗ {exc}")
            return 2
        for stray in brand_mod.numeric_warnings(bcfg):
            print(f"⚠ 品牌档里写了系统数值 {stray}：唯一口径在 config/def_config.json，"
                  "这份会被系统级/剧级盖掉，建议删掉")

        # 重跑 init 不许把已有的题材档冲掉（默认值只在剧级没写过时才用）
        cur_prof = ""
        if not fresh:
            try:
                cur = json.loads(project_config_path(name).read_text(encoding="utf-8"))
                cur_prof = str(((cur.get("shots") or {}).get("profile")) or "").strip()
            except (OSError, json.JSONDecodeError):
                cur_prof = ""
        want_prof = ((getattr(args, "profile", "") or "").strip()
                     or cur_prof
                     or str((bcfg.get("defaults") or {}).get("shots_profile") or "").strip())
        if not want_prof:
            have = "、".join(shot_profile.available()) or "（目录里还没有任何 profile）"
            print("✗ 缺分镜题材档 shots.profile：新剧必须指定，不能留空。")
            print(f"  可选：{have}")
            print(f"  用法：py -m silver_radio init {name} --voice 女 --profile realist-elder-family")
            print("  为什么必填：题材档给镜数区间、分层配额与取段方式，"
                  "没有它 S3 无从开始（旧版会走一条固定 1980s 尾巴的老路，已删除）。")
            return 2
        if want_prof not in shot_profile.available():
            have = "、".join(shot_profile.available()) or "（目录里还没有任何 profile）"
            print(f"✗ 没有这个分镜题材档：{want_prof}。可选：{have}")
            return 2

        # 音色白名单：品牌档的 allowed_voices（在 voice 顶层）优先，
        # 底下 list_voices 读的是 voice.indextts，所以在这里注进去。
        # 此刻剧级还没建（Project.init 在后面），必须只读系统级——用 load_raw() 会
        # 按「当前剧」去找 user_config，撞上「必须有 brand」那道闸。
        sys_cfg = load_system()
        merged = _deep_merge(sys_cfg, bcfg)
        brand_voices = list((bcfg.get("voice") or {}).get("allowed_voices") or [])
        if brand_voices:
            merged.setdefault("voice", {}).setdefault("indextts", {})[
                "allowed_voices"] = brand_voices
        vcfg = merged.get("voice") or {}
        tts = vcfg.get("indextts") or {}
        pool = voices.list_voices(tts)
        pick = None
        if getattr(args, "voice", ""):
            pick = _resolve_voice_arg(args.voice, pool)
            if pick is None:
                print(f"✗ --voice「{args.voice}」对不上白名单里的音色，可选：")
                _print_voice_pool(pool)
                return 2
        elif fresh and pool:
            # 关键的一道闸：新建 + 有白名单 + 没给音色 = 必然吃出厂男声。
            print("✗ 新建工程必须用 --voice 指定配音人（不指定会默默用出厂音色）。可选：")
            _print_voice_pool(pool)
            print(f"\n用法：py -m silver_radio init {name}"
                  + (f" --source {src}" if args.source else "")
                  + f" --voice 女 --profile {want_prof}")
            print("口径：主角是女性 → 老年女1号；男性 → 老年国保。不确定就先定主角性别。")
            return 2
        p = Project(name).init(src, brand=bname)

        # 品牌与题材档都是必填项，无条件写（值没变就是一次幂等写）
        save_project_config(name, {"brand": bname})
        save_project_config(name, {"shots": {"profile": want_prof}})
        print(f"品牌：{bcfg.get('label') or bname}（{bname}）· 题材档：{want_prof}")

        if pick:
            spd = voice.effective_speed(
                {"indextts": {"reference_audio": pick["path"],
                              "voice_speed": tts.get("voice_speed") or {}}})
            save_project_config(name, {"voice": {
                "mode": "indextts",
                "indextts": {"reference_audio": pick["path"]}}})
            print(f"配音人：{pick['name']} · 语速 ×{spd:g}（由 def_config 的 voice_speed 决定）")
        print(p.summary())
        print("\n下一步（顺序别反，改名必须在洗稿前）：")
        print(f"  1. py -m silver_radio rename {name}          "
              "出专名脱敏 Prompt，收 JSON 落 rename.json")
        print(f"  2. py -m silver_radio prompt {name} polish   "
              "拼洗稿 Prompt（已用新名字）")
        print(f"  3. py -m silver_radio check {name} polish 返回.txt   "
              "校验+落盘，重合超标会被拦")
        print(f"  4. py -m silver_radio dedup {name}           "
              "体检，没过的段再 rework")
        return 0

    p = Project(name)
    if not p.root.is_dir():
        print(f"工程不存在，先跑：py -m silver_radio init {name}")
        return 2

    if args.cmd == "flow":
        from . import flow as flow_mod
        try:
            res = flow_mod.run(
                p,
                start=getattr(args, "from_stage", "") or "",
                stop_before=getattr(args, "stop_before", "") or "",
                dry_run=getattr(args, "dry_run", False),
                limit=getattr(args, "limit", 0),
                force=getattr(args, "force", False),
                log=print)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ {exc}")
            return 1
        print()
        if res["done"]:
            print("已跑：" + " → ".join(res["done"]))
        if res["skipped"]:
            print("跳过（已完成）：" + "、".join(res["skipped"]))
        if res["waiting"]:
            print(f"停在第 {res['waiting']} 步：这一步要模型写正文，"
                  "Agent 跑完 `check` 之后再 `flow` 一次就接着往下走")
        elif res["stopped"]:
            print(f"停在：{res['stopped']}")
        else:
            print("✓ 到指定边界为止没有阻塞")
        return 0 if not res["stopped"] else 1

    if args.cmd == "style":
        from . import style as style_mod
        if getattr(args, "template", False):
            wrote = style_mod.write_template(
                name, force=getattr(args, "force", False))
            print(f"风格模板：{wrote}")
            print("下一步：读文稿填 5 个空 + 1 句 style_suffix，"
                  f"再跑 py -m silver_radio style {name} 校验")
            return 0
        data = style_mod.load(name)
        if data is None:
            print(f"✗ {name} 还没有 style.json（S3 之前必须建）。")
            print(f"  写字模板：py -m silver_radio style {name} --template")
            return 2 if getattr(args, "check", False) else 0
        problems = style_mod.validate(data, where=f"{name}/style.json")
        hit = style_mod.too_similar(name, data)
        if hit:
            sim, prev_name, _ = hit
            limit = (style_mod.SIMILAR_MAX_SERIES if data.get("series")
                     else style_mod.SIMILAR_MAX)
            problems.append(
                f"STYLE_TOO_SIMILAR：与《{prev_name}》相似度 {sim:.0%}，上限 {limit:.0%}")
        if getattr(args, "quiet", False):
            print("✅ 风格档通过" if not problems
                  else f"❌ {len(problems)} 项：" + "；".join(problems))
            return 0 if not problems else 1
        print(style_mod.page(name))
        return 0 if not problems else 1

    if args.cmd == "loudnorm":
        return _cmd_loudnorm(p, args)

    if args.cmd == "srt":
        if getattr(args, "fix_text", False):
            # 只修文本、不动时间轴：洗稿事后改了几个字（典型是修正病句），
            # 配音不用重跑，把 voice.srt 的字对齐到现稿即可。
            from . import srt as srt_mod
            try:
                rep = srt_mod.sync_project_text(p)
            except (FileNotFoundError, ValueError) as exc:
                print(f"✗ {exc}")
                return 1
            if not rep.get("repaired"):
                if rep.get("reason"):
                    print(f"✗ 不能自动修：{rep['reason']}")
                    return 1
                print("✓ 字幕与文稿本来就一致，不用修")
                return 0
            # state 里的字数口径同步一下（只影响 status 显示，下游读的是文件）
            vst = p.state().get("voice") or {}
            if vst.get("srt"):
                new_cues = srt_mod.parse_srt(p.voice_srt)
                p.mark("voice", **{k: v for k, v in vst.items()
                                   if k not in ("done", "srt")},
                       srt={**vst["srt"],
                            "zh_chars": sum(len(srt_mod.zh_chars(c["text"]))
                                            for c in new_cues)})
            print(f"\n✓ voice.srt 文本已对齐现稿：改 {rep['edits']} 字，"
                  f"时间轴一个数没动（备份 {Path(rep['backup']).name}）")
            for d in rep["diff"][:8]:
                print(f"  「{d['srt']}」→「{d['script']}」")
            if rep["stale"]:
                print(f"  ⚠ 第 {'/'.join(map(str, rep['stale'][:8]))} 条 cue 的字幕改了，"
                      "但那句配音没重录（声音里还是旧字）——要完全一致就重跑 S2")
            print("  下一步：重跑 S6 出片，字幕就用新文本了")
            return 0
        try:
            res = voice.resync_srt(p, log=print)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ 重算字幕失败：{exc}")
            return 1
        info = res["srt"]
        print(f"\n✓ voice.srt 已重算：{info['cue_count']} 条 cue，"
              f"{info['start_s']:.2f}s → {info['end_s']:.2f}s")
        print(f"  来源：{info['source']}")
        for w in res["warnings"]:
            print(f"  ⚠ {w}")
        print("  下一步：retime <名> 把新时间轴套到已定稿的分镜上"
              "（不调 LLM、不重出图），然后重跑 S6 才能在新草稿里听到")
        return 0

    if args.cmd == "clean":
        if not p.voice.is_file():
            print(f"✗ 工程里还没有配音：{p.voice}（先跑 S2）")
            return 1
        before = p.voice.stat().st_size
        try:
            res = voice.mute_pauses(p.voice, log=print,
                                    keep_original=args.keep)
        except RuntimeError as exc:
            print(f"✗ {exc}")
            return 1
        if res.get("skipped"):
            print("✓ 没有可处理的停顿，文件未改动")
            return 0
        # 草稿/成片里嵌的是 voice.wav 的副本，音频换了必须重导才听得到新声音
        stale = [s for s in ("draft",) if p.stage_status(s) == "done"]
        for s in stale:
            p.unmark(s, reason="配音停顿降噪后音频内容变了，需重新导出")
        print(f"\n✓ 停顿降噪完成：{res['runs']} 段共 {res['muted_s']}s 被静音，"
              f"时长仍是 {res['duration_s']}s（字幕时间轴不用重算）")
        print(f"  {p.voice.name}：{before/1048576:.1f} MB → "
              f"{p.voice.stat().st_size/1048576:.1f} MB")
        if stale:
            print("  已标记过期：" + "、".join(stale) + "（文件都还在）")
            print("  下一步：重跑 S6 出草稿，剪映里听到的才是处理过的版本")
        else:
            print("  下一步：需要出片时照常跑 S6")
        return 0

    if args.cmd == "parts":
        if getattr(args, "redo", 0):
            try:
                res = voice.redo_part(p, args.redo,
                                      text=(args.text or None), log=print)
            except (FileNotFoundError, ValueError, RuntimeError) as exc:
                print(f"✗ 重配失败：{exc}")
                return 1
            print(f"\n✓ 第 {res['index']} 段已重配：共 {res['parts']} 段"
                  f"（复用 {res['reused']} 段的音频）")
            delta = res.get("delta_s")
            print(f"  总长 {res['duration_s']:.1f}s"
                  + (f"（{delta:+.1f}s）" if delta is not None else ""))
            for w in res.get("warnings") or []:
                print(f"  ⚠ {w}")
            if res["next"] == "s3":
                print("  台词改过 → 下一步：重跑 S3 分镜（取段文字变了，图也要重出）")
            else:
                print("  台词没改 → 下一步：retime <名> 把新时间轴套到已定稿的分镜上，"
                      "不用重跑 S3、不用重新出图")
            if res.get("stale"):
                print("  已标记过期：" + "、".join(res["stale"]) + "（产物文件都还在）")
            return 0

        track = voice.load_track(p)
        if not track:
            print("✗ 这个工程没有分段清单（voice_track.json）："
                  "先完整跑一次 S2 配音，每段音频与清单才会留在工程里")
            return 1
        rows = track["parts"]
        print(f"\n配音分段：{len(rows)} 段 · {track.get('chars')} 字 · "
              f"总长 {track.get('duration')}s · "
              f"音色 {(track.get('voice') or {}).get('name') or '—'}")
        print(f"{'段号':>4} {'字数':>4} {'时长':>7} {'起止':>13}  文本")
        for r in rows:
            print(f"{int(r.get('i') or 0):>4} {int(r.get('chars') or 0):>4} "
                  f"{float(r.get('dur') or 0):>7.2f} "
                  f"{_mmss(r.get('start_s'))}–{_mmss(r.get('end_s'))}  "
                  f"{str(r.get('text') or '')[:38]}")
        print("\n只重配某段：parts <名> --redo 12"
              "　　改台词重配：parts <名> --redo 12 --text \"新台词\"")
        return 0

    if args.cmd == "retime":
        try:
            res = shots.retime(p, dry_run=args.dry_run)
        except (FileNotFoundError, ValueError) as exc:
            print(f"✗ 重算时间轴失败：{exc}")
            return 1
        print(f"\n{'（预演，未写盘）' if args.dry_run else '✓ 已重算'}  "
              f"{res['shots']} 镜 · {res['duration_s']}s · 时间轴取自 "
              f"{res['timing_mode']}")
        if res["srt"]:
            print(f"  cue {res['srt']['cue_count']} 条，"
                  f"{res['srt']['srt_span_s']}s 处收尾")
        print(f"  每镜时长有变化 {res['moved']} 镜，最大偏移 {res['max_shift_s']}s；"
              f"取段文字变了 {res['text_changed']} 镜")
        if res.get("text_repaired"):
            print(f"  ℹ 文稿与分镜差 {res['text_edits']} 字，已按新稿重填字幕文本"
                  "（时间轴照旧，不用重走 S3）")
        if res["warning"]:
            print(f"  ⚠ {res['warning']}")
        if not args.dry_run:
            if res.get("stale"):
                print(f"  已把 {'/'.join(res['stale'])} 标为未完成（旧产物按旧时长渲染的）")
            print("  下一步：重跑 S6 出片 → 重建剪映草稿")
        return 0

    if args.cmd == "sample":
        if not p.script.is_file():
            print("缺 script.txt：先跑 S1 洗稿落盘")
            return 2
        text = p.script.read_text(encoding="utf-8-sig").replace("\n", "")
        sents = [x for x in re.split(r"(?<=[。！？])", text) if x.strip()]
        if not sents:
            print("script.txt 里没有可用句子")
            return 2
        cfg = load_raw(p.root.name)
        vcfg = cfg["voice"]
        outdir = p.root / "cache" / "试听样本"
        outdir.mkdir(parents=True, exist_ok=True)
        _spd, _src = voice.speed_source(vcfg)
        print(f"参考音色：{Path(vcfg['indextts']['reference_audio']).stem} · "
              f"语速 ×{_spd:g}" + ("（音色决定）" if _src == "indextts.voice_speed" else ""))
        # 开头 / 中段 / 后段各一段：三段都在，才能听出"是不是一直一个调"。
        picks = (("01_开头", 0), ("02_中段", len(sents) // 2),
                 ("03_后段", len(sents) * 3 // 4))
        for tag, i in picks:
            seg = ""
            for s in sents[i:]:
                seg += s
                if polish.char_count(seg) >= 300:
                    break
            out = outdir / f"{tag}.wav"
            r = voice.probe_voice(seg, out, vcfg)
            print(f"  {tag}: {polish.char_count(seg)} 字 → {r['duration_s']:.1f}s  {out}")
        print(f"\n共 {len(picks)} 段，都在 {outdir}")
        print("听完不满意就改 prompts/01_polish.md 再洗一版；满意再跑 S2。")
        return 0

    if args.cmd == "oral":
        if not p.script.is_file():
            print("缺 script.txt：先跑 S1 洗稿落盘")
            return 2
        text = p.script.read_text(encoding="utf-8-sig")
        src = p.source.read_text(encoding="utf-8-sig") if p.source.is_file() else ""
        m = oralcheck.metrics(text)
        s = oralcheck.metrics(src) if src.strip() else None

        def _pair(fmt: str) -> tuple[str, str]:
            return (fmt.format(**m), fmt.format(**s) if s else "—")

        rows = [
            ("直接引语",) + _pair("{quote_count} 处 / {quote_ratio:.1%}"),
            ("碎句连串",) + _pair("{short_run_ratio:.1%}（最长 {short_run_longest}）"),
            ("每句逗号",) + _pair("{comma_mean}（最多 {comma_max}）"),
            ("分句均长",) + _pair("{clause_mean} 字"),
            ("同义重复",) + _pair("{syn_n} 组"),
        ]
        print(f"{p.root.name}：成稿 {m['chars']} 字"
              + (f"，原文 {s['chars']} 字" if s else "（无 source.txt，只按绝对阈值判）"))
        print(f"  {'指标':<8}{'成稿':<24}{'原文'}")
        for a, b, c in rows:
            print(f"  {a:<8}{b:<24}{c}")
        if m["heavy"]:
            print("  生僻词  " + "、".join(f"{w}×{n}" for w, n in m["heavy"].items()))
        if m["preach"]:
            print("  说教称呼 " + "、".join(m["preach"]))
        hits = [msg for _lv, msg in oralcheck.scan(text, src)]
        print()
        if not hits:
            print("✓ 没有超出阈值：对白、句长、逗号、用词都正常")
            return 0
        print(f"⚠ {len(hits)} 条提示（只提醒，不改任何文件）：")
        for h in hits:
            print(f"  - {h}")
        return 0

    if args.cmd == "risk":
        if not p.shots.is_file():
            print("缺 shots.json：先跑 S3 分镜落盘")
            return 2
        board = json.loads(p.shots.read_text(encoding="utf-8"))
        board_shots = board.get("shots") or []
        risk = shots.policy_scan(board_shots)
        high = [x for x in risk if x[2] == "high"]
        mid = [x for x in risk if x[2] == "mid"]
        print(f"扫描 {len(board_shots)} 镜：高风险 {len(high)} 镜，一般风险 {len(mid)} 镜")
        if not risk:
            print("✓ 没有命中已知的审核风险词")
            return 0

        def _sub(i: int) -> str:
            s = next((x for x in board_shots
                      if int(x.get("id") or x.get("shot_id") or 0) == i), {})
            return (s.get("subtitle") or "").strip()[:34]

        if high:
            print()
            print("高风险（未成年人×恐惧/死亡、受暴动作、血、武器、裸露——这几类历史上真被拒过）：")
            for idx, kinds, _lv in high:
                print(f"  {idx:03d}  [{'、'.join(kinds)}]  {_sub(idx)}")
            by_kind: dict[str, list[int]] = {}
            for idx, kinds, _lv in high:
                for k in kinds:
                    by_kind.setdefault(k, []).append(idx)
            print()
            print("按类别：")
            for kind, ids in sorted(by_kind.items(), key=lambda kv: -len(kv[1])):
                shown = "、".join(f"{i:03d}" for i in ids[:14])
                tail = f"…（共 {len(ids)} 镜）" if len(ids) > 14 else ""
                print(f"  {kind:8s} {len(ids):3d} 镜  {shown}{tail}")
        if mid:
            print()
            print(f"一般风险 {len(mid)} 镜（单独出现多数能过、与暴力词叠加才被拒，可暂不改）：")
            shown = "、".join(f"{i:03d}" for i, _, _ in mid[:20])
            tail = f"…（共 {len(mid)} 镜）" if len(mid) > 20 else ""
            print(f"  {shown}{tail}")

        def _has_img(shot) -> bool:
            try:
                fp = p.image_path(int(shot.get("id") or shot.get("shot_id") or 0))
                return fp.is_file() and fp.stat().st_size > 1024
            except (OSError, TypeError, ValueError):
                return False

        by_shot = {i: kinds for i, kinds, _ in risk}
        noimg = [s for s in board_shots if not _has_img(s)]
        print()
        if noimg:
            print(f"还没出图的 {len(noimg)} 镜（优先改这些，改完直接重出）：")
            for s in noimg:
                i = int(s.get("id") or s.get("shot_id") or 0)
                kinds = by_shot.get(i)
                tag = f"[{'、'.join(kinds)}]" if kinds else "[已无风险词]"
                print(f"  {i:03d}  {tag}  {(s.get('subtitle') or '')[:34]}")
        else:
            print("都已出图；命中风险词的镜如果被拒过或想重出，按上面的清单逐镜检查。")
        print()
        print("怎么改：S4 页点这一格 → 详情页改「出图提示词」→「保存并重出这一张」；")
        print("        规则见 prompts/02_shots.base.md 的 2.5 节（痕迹代替实体、静代替惊恐、不写年龄）。")
        return 0

    if args.cmd == "sweep":
        if not p.shots.is_file():
            print("缺 shots.json：先跑 S3 分镜落盘")
            return 2
        # 扫光标记属于标注层：老工程的标注可能还躺在 annotations.json 里（没内嵌），
        # 那样即使写了 sweep，下游 annotate.load 回落老文件也读不到。
        # 先本地并一轮（不调 LLM、不花钱）。
        if not annotate.has_annotation(p):
            try:
                mig = annotate.from_shots(p)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"⚠ 标注并轨失败（继续）：{exc}")
            else:
                if mig.get("status") == "done":
                    print(f"[先并标注] {mig['count']} 镜写进 shots.json（本地算，不花钱）")
        board = json.loads(p.shots.read_text(encoding="utf-8"))
        board_shots = board.get("shots") or []
        if not board_shots:
            print("shots.json 里没有分镜")
            return 2

        have = sum(1 for s in board_shots if "sweep" in s)
        hits: list[tuple[int, str, dict]] = []
        for s in board_shots:
            if "sweep" in s and not args.force:
                # 已经有值（LLM 给的或上次回填的）：默认不动，--force 才重算
                if s.get("sweep"):
                    sid = int(s.get("id") or s.get("shot_id") or 0)
                    hits.append((sid, "已有 sweep=true", s))
                continue
            ok, why = shots.guess_sweep(s)
            if ok:
                hits.append((int(s.get("id") or s.get("shot_id") or 0), why, s))
        hits.sort(key=lambda x: x[0])

        n = len(board_shots)
        print(f"扫描 {n} 镜：判断要扫光 {len(hits)} 镜（{len(hits) / n:.0%}）"
              f"；{have} 镜已有 sweep 字段"
              + ("（--force 全部重算）" if args.force else "（已有的不覆盖）"))
        print("判据 = prompts/02_shots.base.md §4.5 的三类：窗/缝隙进光、时间天气转折、户外开阔空镜")
        print()
        for idx, why, s in hits:
            sub = (s.get("subtitle") or "").strip().replace("\n", " ")[:36]
            print(f"  {idx:03d}  [{why}]  {sub}")
        if not hits:
            print("（一镜都没命中；这批镜头大概全是人物近景/室内小空间，扫光本来就不该加）")
        if len(hits) > n * 0.3:
            print()
            print(f"⚠ 命中 {len(hits) / n:.0%}，超过三成：Prompt 说扫光通常只占一两成，"
                  "逐镜看一眼，别让光带变成频闪。")

        if not args.write:
            print()
            print("以上只是本地按关键词猜的，**没有写盘**。")
            print(f"确认后执行：py -m silver_radio sweep {args.name} --write")
            return 0

        # 逐镜写：命中的写 true，其余写 false —— 每镜都要有这个键，
        # 否则下游 atmosphere 会当成「老工程没有 sweep 字段」而整体跳过。
        # 「已有 sweep=true」那批不是这次算出来的，不参与重写（除非 --force）。
        hit_ids = {i for i, why, _ in hits if why != "已有 sweep=true"}
        for s in board_shots:
            sid = int(s.get("id") or s.get("shot_id") or 0)
            if "sweep" in s and not args.force:
                continue
            s["sweep"] = sid in hit_ids
        shots.write_if_changed(p.shots, json.dumps(board, ensure_ascii=False, indent=2))
        print()
        print(f"✓ 已写进 shots.json（{len(board_shots)} 镜，其中 sweep=true {len(hit_ids)} 镜）。"
              "下次跑 S6 就按这个挂扫光；想改某一镜，直接编辑该镜的 sweep。")
        return 0

    if args.cmd == "dedup":
        size = args.size or dedup.SEG_CHARS
        pub = p.published()
        try:
            if pub:
                # 已上线：只读体检，不落 rework.json（那是返工施工单，会覆盖历史进度），
                # 也不生成返工 Prompt —— 这一本不再返工。
                rep = dedup.report(rename.alias_text(p),
                                   p.script.read_text(encoding="utf-8-sig"),
                                   size=size)
            else:
                rep = rework.plan(p, size=size)
        except (FileNotFoundError, ValueError) as exc:
            print(f"✗ 体检失败：{exc}")
            return 1
        print(dedup.summary(rep))
        if pub:
            print(f"\n  这本已于 {pub['at'][:10]} 上线，返工已冻结，上面只作历史记录。"
                  "\n  要改请先：py -m silver_radio publish "
                  f"{args.name} --undo")
            return 0
        print()
        print(rework.summary(p))
        if rep["need"]:
            print(f"\n  下一步：py -m silver_radio rework {args.name} --seg "
                  f"{rep['need'][0]}    # 先返工最严重的那一段")
        return 0

    if args.cmd == "rename":
        try:
            if args.check:
                res = rename.save_map(p, _read_file_arg(args.check))
                print(f"✓ 专名映射 {len(res['mapping'])} 条 → {rename.map_path(p)}")
                for e in res["entries"][:20]:
                    print(f"  {e['old']} → {e['new']}"
                          + (f"   {e['note']}" if e["note"] else ""))
                src = p.source.read_text(encoding="utf-8-sig")
                _, hits = rename.apply(src, res["mapping"])
                print(f"  全文可替换 {hits} 处；S1 洗稿与下游比对自动用别名原文。")
                print("  名字取得不顺手，直接改 rename.json 的 mapping 再验一遍即可。")
            else:
                src = p.source.read_text(encoding="utf-8-sig")
                fp = rename.prompt_path(p)
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(rename.build_prompt(src), encoding="utf-8")
                print(f"✓ Prompt 已落盘：{fp}")
                print("  跑完把返回的 JSON 存文件，再：")
                print(f"  py -m silver_radio rename {args.name} --check 返回.json")
        except (FileNotFoundError, ValueError) as exc:
            print(f"✗ 专名脱敏失败：{exc}")
            return 1
        return 0

    if args.cmd == "rework":
        pub = p.published()
        if pub:
            print(f"✗ {args.name} 已于 {pub['at'][:10]} 上线，返工已冻结。")
            print("  返工改的是 script.txt，而这一版已经发出去了。"
                  "确需重做请先解冻：")
            print(f"  py -m silver_radio publish {args.name} --undo")
            return 1
        try:
            if args.seg >= 0 and args.skeleton:
                sk = rework.check_skeleton(p, args.seg,
                                           _read_file_arg(args.skeleton))
                print(f"✓ 第 {args.seg} 段骨架已收："
                      f"{len(sk.get('beats') or [])} 个情节节点 / "
                      f"{len(sk.get('facts') or [])} 条事实")
                rp = rework.build_rewrite_prompt(p, args.seg)
                print(f"✓ 重写 Prompt 已落盘：{rp}")
                print("  这一段重写**不给原文**，模型照骨架从零讲，所以不会撞句子。")
                print(f"  py -m silver_radio rework {args.name} --seg {args.seg} "
                      "--apply 返回.txt")
                return 0
            if args.seg >= 0 and args.apply:
                res = rework.apply_rewrite(p, args.seg, _read_file_arg(args.apply),
                                           force=args.force)
                print(f"✓ 第 {args.seg} 段已替换：{res['level_before']} → "
                      f"{res['level_after']}"
                      f"（{res['rate13_before']:.1%} → {res['rate13_after']:.1%}，"
                      f"最长 {res['lcs_before']} → {res['lcs_after']} 字）")
                for w in res["warnings"]:
                    print(f"  ⚠ 已强行收下：{w}")
                whole = res["whole"]
                print(f"  全文：{whole['rate13']:.1%} / 最长 {whole['lcs']} 字"
                      f"｜还需返工 {len(whole['need'])} 段"
                      + (f"：{', '.join('#' + str(i) for i in whole['need'])}"
                         if whole["need"] else "，全部通过"))
                print()
                print(rework.summary(p))
                return 0
            if args.seg >= 0:
                fp = rework.build_skeleton_prompt(p, args.seg)
                seg = next(s for s in rework.status(p) if s["index"] == args.seg)
                print(f"✓ 第 {args.seg} 段骨架 Prompt：{fp}")
                print(f"  这一段成稿 {seg['chars']} 字 / 原文 {seg['src_chars']} 字，"
                      f"当前重合 {seg['rate13']:.1%}、最长 {seg['lcs']} 字")
                print(f"  py -m silver_radio rework {args.name} --seg {args.seg} "
                      "--skeleton 返回.json")
                return 0
            print(rework.summary(p))
            print(f"\n  先返工最严重的一段：py -m silver_radio rework {args.name} "
                  f"--seg {(rework.status(p) or [{'index': 0}])[0]['index']}")
            return 0
        except (FileNotFoundError, ValueError, KeyError) as exc:
            print(f"✗ 返工失败：{exc}")
            return 1

    if args.cmd == "publish":
        if getattr(args, "package", False):
            try:
                from . import publish as publish_mod
                res = publish_mod.run(p)
            except (FileNotFoundError, ValueError, RuntimeError) as exc:
                print(f"✗ 发布包失败：{exc}")
                return 1
            _show(res)
        if args.undo:
            if p.unpublish():
                print(f"✓ {args.name} 已解冻，可以重跑 S1 或返工了。")
                print("  注意：已发布的那一版不会自动更新，重做后要重新发布。")
            else:
                print(f"{args.name} 本来就没有上线标记，无需解冻。")
            return 0
        info = p.mark_published(args.note)
        print(f"✓ {args.name} 已标记上线（{info['at'][:10]}），稿件已冻结。")
        print("  S1 定稿与 rework 返工都会在入口拒绝，要改必须先 publish --undo。")
        print("  下游 S2~S6 不受影响，仍可照常重跑。")
        return 0

    if args.cmd == "feedback":
        try:
            from . import publish as publish_mod
            avd_s = _parse_avd(args.avd)
            res = publish_mod.record_feedback(
                p, views=args.views, impressions=args.impressions,
                ctr_pct=args.ctr, avg_view_duration_s=avd_s,
                avg_view_pct=args.avg_view_pct, watch_hours=args.watch_hours,
                new_subs=args.new_subs, video_id=args.video_id,
                publish_date=args.publish_date, day=args.day, note=args.note)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ 回填失败：{exc}")
            return 1
        _show(res)
        print(f"\n✓ 已记进 {p.name}/publish/feedback.csv（第 {args.day} 天）")
        return 0

    if args.cmd == "review":
        try:
            from . import review as review_mod
            res = review_mod.review_images(p, face_check=not args.no_face)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ 复核失败：{exc}")
            return 1
        _show(res)
        for f_ in res["failures"]:
            print(f"  ✗ {f_['file']}：{f_['detail']}")
        for w in res["warnings"]:
            print(f"  ⚠ {w}")
        return 0 if not res["failures"] else 1

    if args.cmd == "status":
        print(p.summary())
        print()
        print(llmstage.format_status(p))
        return 0

    if args.cmd == "prompt":
        try:
            _show(llmstage.prepare(p, args.stage, source_override=args.source or None))
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ prompt 失败：{exc}")
            return 1
        return 0

    if args.cmd == "check":
        try:
            if args.file == "-":
                raw = sys.stdin.read()
            else:
                fp = Path(args.file)
                if not fp.is_file():
                    raise FileNotFoundError(f"结果文件不存在：{fp}")
                raw = fp.read_text(encoding="utf-8-sig")
            _show(llmstage.check(p, args.stage, raw, force=args.force,
                                source_override=args.source or None))
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ 校验失败：{exc}")
            print("  原文已落盘在 raw/，逐条修正后重跑 check 即可，不用再问 LLM 要一次。")
            return 1
        return 0

    if args.cmd == "chapters":
        try:
            res = packaging.sync_chapters(p)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ 对齐失败：{exc}")
            return 1
        _show(res)
        if res["untimed"]:
            print(f"\n⚠ 这几个章节没定位到 anchor，秒数还空着：{'、'.join(res['untimed'])}")
            print("  改 packaging.json 里对应的 anchor 为文稿原句开头，再跑一次本命令。")
        return 0

    if args.cmd == "content":
        try:
            res = packaging.export_content(p, regenerate=args.force, dry_run=args.dry_run)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            print(f"✗ 一键生成失败：{exc}")
            return 1
        _show(res)
        if not res.get("dry_run"):
            print(f"\n✓ 去这个目录拿：{res['content_dir']}")
            print("  发布文案.txt  标题／发布文案（导语+章节时间轴）／候选标题，按需整段复制")
            print("  缩略图.png    直接拖到 YouTube 缩略图位置")
        return 0

    if args.cmd == "shots" and getattr(args, "verify", False):
        try:
            res = shots.verify_board(p)
        except (FileNotFoundError, ValueError) as exc:
            print(f"✗ 复核失败：{exc}")
            return 1
        _show(res)
        print(f"\n{'✓' if res['ok'] else '✗'} {res['shots']} 镜 · "
              f"{res['duration_s']}s（配音实测 {res['voice_duration_s']}s）· "
              f"时间轴 {res['timing_mode']} · profile {res['profile'] or '（未配）'}")
        for problem in res["problems"]:
            print(f"  ✗ {problem}")
        for w in res["warnings"]:
            print(f"  ⚠ {w}")
        return 0 if res["ok"] else 1

    try:
        res = _run_stage(args.cmd, p, args)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"✗ {args.cmd} 失败：{exc}")
        return 1
    _show(res)
    if res.get("needs_llm"):
        print(f"\n⏸ 等人工：{res.get('hint', '')}")
        print(f"   下一步：{res.get('next')}")
    if res.get("ok") is False:
        return 1
    return 0
