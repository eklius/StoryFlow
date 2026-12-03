"""S7 发布包（Phase B，2026-12-03 新增）。

**它做什么**：`flow` 跑到 publish 这一站时（或 `run.bat publish <剧> --package`），
在 `workspace/<剧>/publish/` 里生成一份「拿去上传就能用」的发布包，并做一次
发布前检查：

* `发布文案.txt` —— `content/发布文案.txt` 的原样复制 + 末尾统一追加的三句声明
  （AI 生成说明、虚构说明、财产/健康免责）。声明由这里统一追加，清单校验的是
  发布包里的最终文本，不靠每次人工手写、也不靠模型自觉。
* `缩略图.png` —— `cover.png` 的复制（上传时就用这一张）。
* `checklist.json` / `checklist.md` —— 发布前检查清单（机器可读 + 人可读）。
* `feedback.csv` —— 第 7 天数据回填表（`publish --feedback` 往里记数；
  下一期的包装 Prompt 会读它，见 `packaging._past_feedback`）。

**它不做什么**：不上传 YouTube（没有上传自动化，也不替用户点发布）。
`publish <剧>`（不带 `--package`）仍然只是原来的上线冻结标记，与这里无关；
`--package` 是「先生成发布包、再冻结」，两步都在 CLI 里。

**检查清单（硬拦项，缺一项就报错、这一站算失败）**：

1. AI 生成声明、虚构声明在发布包文本里（由本模块追加，清单只验最终文本）。
2. 财产/健康免责：文稿里出现房子/过户/遗嘱/保健品/体检这类词时才要求，
   要求的是「不是法律或醫療建議，簽署/購買前先諮詢律師、地政士或醫師」那一句。
3. 章节 ≥3 条且都有时间码（`voice.srt` 已对轴）。
4. `voice.srt` 存在且非空。
5. 缩略图 `cover.png` 存在、2560×1440（有 Pillow 时验像素，没有只验文件存在并记 warn）、
   底行大标题 6–9 字（Phase B 新规）、封面模式是 `composite`（`poster` 旧模式只记 warn，
   不拦——老剧重发时不用因此重出图）。

标题本身（`picked` 合法、18–28 字）只记 warn 不拦：标题长度在 `finalize()` 时
已经是 warn 口径，这里不升级。
"""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

from .project import Project, write_if_changed

#: 回填表表头。`day` 是第几天的数据（默认 7）；`avg_view_duration_s` 用秒存，
#: 显示时再换算成 M:SS，避免 "6:47" 这种字符串进表后没法比大小。
FEEDBACK_HEADER = ["drama", "video_id", "publish_date", "day", "views",
                   "impressions", "ctr_pct", "avg_view_duration_s",
                   "avg_view_pct", "watch_hours", "new_subs", "note",
                   "recorded_at"]

#: 发布包末尾统一追加的三句声明（正体，上传描述框直接用）。
AI_DISCLOSURE = "本影片由 AI 生成，畫面與配音均為人工智慧製作。"
FICTION_DISCLAIMER = "本故事純屬虛構，如有雷同，純屬巧合；人名、地名皆為虛構。"
LEGAL_HEALTH_DISCLAIMER = ("本片內容僅為一般性分享，不是法律或醫療建議；"
                           "簽署任何文件或購買保健食品前，請先諮詢律師、地政士或醫師。")

#: 文稿里出现这些词，就判定本剧涉及财产/健康，免责句是硬性要求。
PROPERTY_HEALTH_KEYWORDS = ("房子", "過戶", "过户", "遺囑", "遗嘱", "房產", "房产",
                            "養老金", "养老金", "保健", "體檢", "体检", "藥", "药",
                            "醫生", "医生", "房貸", "房贷", "拆遷", "拆迁")


def publish_dir(project: Project) -> Path:
    """发布包目录：`workspace/<剧>/publish/`。"""
    return project.publish


def feedback_csv_path(project: Project) -> Path:
    return publish_dir(project) / "feedback.csv"


def _read_packaging(project: Project) -> dict:
    if not project.packaging.is_file():
        raise FileNotFoundError(
            f"缺 {project.packaging}：先跑通包装落盘，再生成发布包")
    try:
        data = json.loads(project.packaging.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"{project.packaging} 读不出来：{exc}") from exc
    return data if isinstance(data, dict) else {}


def _disclosure_block(script_text: str) -> str:
    """三句声明：前两句每次都有；第三句只在涉及财产/健康时追加。"""
    lines = [AI_DISCLOSURE, FICTION_DISCLAIMER]
    if any(k in (script_text or "") for k in PROPERTY_HEALTH_KEYWORDS):
        lines.append(LEGAL_HEALTH_DISCLAIMER)
    return "\n".join(lines)


def _real_cover_size(path: Path) -> tuple[int, int] | None:
    """读缩略图真实像素。没有 Pillow 就返回 None（调用方记 warn，不拦）。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as im:
            return im.size
    except Exception:
        return None


def _checklist(project: Project, data: dict) -> list[dict]:
    """跑全部检查项，返回 [{id, name, status, detail}]。

    status：pass / fail / warn。fail 的项由调用方汇总后 raise。
    """
    checks: list[dict] = []
    script_text = (project.script.read_text(encoding="utf-8-sig")
                   if project.script.is_file() else "")

    # -- 1. 声明在发布包文本里（run() 生成时已追加，这里验最终文本） --
    desc = str(data.get("description") or "")
    text = desc + "\n" + _disclosure_block(script_text)
    checks.append({
        "id": "ai_disclosure",
        "name": "AI 生成声明",
        "status": "pass" if ("AI" in text and "生成" in text) else "fail",
        "detail": "发布包文本含「本影片由 AI 生成」" if "AI" in text else "发布包文本里没有 AI 生成声明",
    })
    checks.append({
        "id": "fiction_disclaimer",
        "name": "虚构声明",
        "status": "pass" if ("虛構" in text or "虚构" in text) else "fail",
        "detail": "发布包文本含「純屬虛構」" if "虛構" in text else "发布包文本里没有虚构声明",
    })
    needs_legal = any(k in script_text for k in PROPERTY_HEALTH_KEYWORDS)
    if needs_legal:
        ok = ("法律" in text or "醫療" in text or "医疗" in text
              or "律師" in text or "醫師" in text)
        checks.append({
            "id": "legal_health_disclaimer",
            "name": "财产/健康免责（本剧涉及，硬性）",
            "status": "pass" if ok else "fail",
            "detail": ("文稿涉及财产/健康，发布包文本含免责句"
                       if ok else "文稿涉及财产/健康，但发布包文本里没有免责句"),
        })
    else:
        checks.append({
            "id": "legal_health_disclaimer",
            "name": "财产/健康免责（本剧不涉及，非必需）",
            "status": "pass",
            "detail": "文稿里没有财产/健康关键词，免责句已按不涉及处理",
        })

    # -- 2. 章节 --
    chapters = [c for c in (data.get("chapters") or []) if isinstance(c, dict)]
    timed = sum(1 for c in chapters if c.get("timecode"))
    if len(chapters) >= 3 and timed == len(chapters) and timed > 0:
        checks.append({"id": "chapters", "name": "章节表",
                       "status": "pass",
                       "detail": f"{len(chapters)} 条章节，全部已有时间码"})
    elif len(chapters) >= 3:
        checks.append({"id": "chapters", "name": "章节表",
                       "status": "fail",
                       "detail": f"{len(chapters)} 条章节，但只有 {timed} 条有时间码："
                                 "先跑 `content`（它会按 voice.srt 重算），再生成发布包"})
    else:
        checks.append({"id": "chapters", "name": "章节表",
                       "status": "fail",
                       "detail": f"只有 {len(chapters)} 条章节，YouTube 至少要 3 条"})

    # -- 3. 字幕 --
    if project.voice_srt.is_file() and project.voice_srt.stat().st_size > 0:
        checks.append({"id": "subtitles", "name": "字幕文件",
                       "status": "pass",
                       "detail": f"voice.srt 存在（{project.voice_srt.stat().st_size} 字节）"})
    else:
        checks.append({"id": "subtitles", "name": "字幕文件",
                       "status": "fail",
                       "detail": "缺 voice.srt：先跑 S2 配音，再生成发布包"})

    # -- 4. 缩略图 --
    cover = project.cover
    picked_set = (data.get("cover") or {})
    main = str(picked_set.get("main") or "")
    if not cover.is_file():
        checks.append({"id": "thumbnail", "name": "缩略图",
                       "status": "fail",
                       "detail": "缺 cover.png：先出缩略图（默认 composite 模式），再生成发布包"})
    else:
        size = _real_cover_size(cover)
        mode = str(picked_set.get("image_mode") or "")
        if size is None:
            checks.append({"id": "thumbnail", "name": "缩略图",
                           "status": "warn",
                           "detail": "cover.png 存在，但没装 Pillow、没验出真实像素；"
                                     "底行 6–9 字已验，尺寸请人工确认是 2560×1440"})
        elif size != (2560, 1440):
            checks.append({"id": "thumbnail", "name": "缩略图",
                           "status": "fail",
                           "detail": f"cover.png 真实像素是 {size[0]}×{size[1]}，"
                                     "要求 2560×1440：重出缩略图"})
        elif mode == "poster":
            checks.append({"id": "thumbnail", "name": "缩略图",
                           "status": "warn",
                           "detail": "cover.png 是 2560×1440，但用的是 poster 旧模式"
                                     "（模型连字一起画）；下次重出时默认走 composite 程序合成"})
        else:
            checks.append({"id": "thumbnail", "name": "缩略图",
                           "status": "pass",
                           "detail": "cover.png 2560×1440，composite 程序合成"})
    if main:
        if 6 <= len(main) <= 9:
            checks.append({"id": "cover_main_length", "name": "缩略图底行字数",
                           "status": "pass",
                           "detail": f"底行 {len(main)} 字（6–9 字）：{main}"})
        else:
            checks.append({"id": "cover_main_length", "name": "缩略图底行字数",
                           "status": "fail",
                           "detail": f"底行 {len(main)} 字（要求 6–9 字）：{main}。"
                                     "底行太长手机上会缩成小字，重跑包装改短"})
    else:
        checks.append({"id": "cover_main_length", "name": "缩略图底行字数",
                       "status": "fail",
                       "detail": "packaging.json 里没有 cover.main，先落盘包装"})

    # -- 5. 标题（只 warn 不拦：长度在 finalize() 时已是 warn 口径） --
    titles = [t for t in (data.get("titles") or []) if isinstance(t, dict)]
    picked = data.get("picked", 0)
    if not titles or not isinstance(picked, int) or not (0 <= picked < len(titles)):
        checks.append({"id": "title", "name": "已选标题",
                       "status": "fail",
                       "detail": "没有选中的标题：先跑包装落盘并 --pick 一条"})
    else:
        text_title = str((titles[picked] or {}).get("text") or "")
        if 18 <= len(text_title) <= 28:
            checks.append({"id": "title", "name": "已选标题",
                           "status": "pass",
                           "detail": f"已选第 {picked} 条，{len(text_title)} 字：{text_title}"})
        else:
            checks.append({"id": "title", "name": "已选标题",
                           "status": "warn",
                           "detail": f"已选第 {picked} 条，{len(text_title)} 字"
                                     "（配置要求 18–28 字，长度只影响点击，不拦发布）"})
    return checks


def _render_checklist_md(checks: list[dict], project: Project) -> str:
    """人可读的清单：每一项打勾/打叉 + 失败原因。"""
    lines = [f"# 发布前检查清单：{project.name}",
             "",
             f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
             "",
             "上传时用本目录里的文件：`发布文案.txt`（已含三句声明）+ `缩略图.png`。",
             "声明是程序统一追加的，清单校验的是发布包里的最终文本。",
             ""]
    for c in checks:
        mark = {"pass": "✓", "fail": "✗", "warn": "⚠"}[c["status"]]
        lines.append(f"- [{mark}] {c['name']}：{c['detail']}")
    failed = [c for c in checks if c["status"] == "fail"]
    lines.append("")
    if failed:
        lines.append(f"**未通过 {len(failed)} 项，发布包不完整。修好上面标 ✗ 的项再跑一次。**")
    else:
        lines.append("**全部通过（或只有提醒项）。可以上传。**")
    return "\n".join(lines) + "\n"


def _ensure_feedback_csv(path: Path) -> None:
    """回填表不存在就只建表头，不写假数据。"""
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow(FEEDBACK_HEADER)


def run(project: Project, *, dry_run: bool = False) -> dict:
    """生成 S7 发布包并跑检查清单。

    dry_run 只算不写：不建目录、不写文件、不记 state。
    任一硬拦项失败时：先把清单文件写出来（让人看得见哪项挂了），再 raise。
    """
    data = _read_packaging(project)
    checks = _checklist(project, data)
    failed = [c for c in checks if c["status"] == "fail"]
    warned = [c for c in checks if c["status"] == "warn"]
    out_dir = publish_dir(project)

    # 发布文案：content 文案 + 三句声明（声明只追加在发布包这一份里）。
    script_text = (project.script.read_text(encoding="utf-8-sig")
                   if project.script.is_file() else "")
    base_text = ""
    if project.content_text.is_file():
        base_text = project.content_text.read_text(encoding="utf-8").rstrip()
    else:
        base_text = str(data.get("description") or "").strip()
    final_text = (base_text + "\n\n" + _disclosure_block(script_text)).strip() + "\n"

    if dry_run:
        return {"dry_run": True, "publish_dir": str(out_dir),
                "checks": checks, "failed": len(failed), "warned": len(warned),
                "text_chars": len(final_text)}

    out_dir.mkdir(parents=True, exist_ok=True)
    write_if_changed(out_dir / "发布文案.txt", final_text)
    if project.cover.is_file():
        import shutil
        target = out_dir / "缩略图.png"
        if (not target.is_file()
                or target.read_bytes() != project.cover.read_bytes()):
            shutil.copyfile(project.cover, target)
    write_if_changed(out_dir / "checklist.json",
                     json.dumps({"drama": project.name,
                                 "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                 "checks": checks},
                                ensure_ascii=False, indent=2) + "\n")
    write_if_changed(out_dir / "checklist.md", _render_checklist_md(checks, project))
    _ensure_feedback_csv(feedback_csv_path(project))

    project.mark("publish",
                 checks_passed=sum(1 for c in checks if c["status"] == "pass"),
                 checks_failed=len(failed), checks_warned=len(warned),
                 package=str(out_dir))
    if failed:
        raise ValueError(
            "发布前检查未通过（清单已写进 publish/checklist.md）：\n  - "
            + "\n  - ".join(f"{c['name']}：{c['detail']}" for c in failed))
    return {"ok": True, "publish_dir": str(out_dir),
            "checks_passed": sum(1 for c in checks if c["status"] == "pass"),
            "checks_failed": 0, "checks_warned": len(warned),
            "text": str(out_dir / "发布文案.txt"),
            "image": str(out_dir / "缩略图.png"),
            "feedback_csv": str(feedback_csv_path(project)),
            "warnings": [f"{c['name']}：{c['detail']}" for c in warned]}


def record_feedback(project: Project, *, views: int, impressions: int = 0,
                    ctr_pct: float | None = None,
                    avg_view_duration_s: int | None = None,
                    avg_view_pct: float | None = None,
                    watch_hours: float | None = None,
                    new_subs: int | None = None,
                    video_id: str = "", publish_date: str = "",
                    day: int = 7, note: str = "") -> dict:
    """往回填表追加一行第 N 天数据（默认第 7 天）。

    只追加、不改旧行：同一天重复记会多一行，以 `recorded_at` 最新那行为准。
    `views` 是必填（没有观看数就不算一条有效回填）。
    """
    if views is None or int(views) < 0:
        raise ValueError("views 必须是非负整数")
    path = feedback_csv_path(project)
    _ensure_feedback_csv(path)
    row = {"drama": project.name, "video_id": video_id,
           "publish_date": publish_date, "day": day, "views": int(views),
           "impressions": int(impressions or 0),
           "ctr_pct": "" if ctr_pct is None else round(float(ctr_pct), 2),
           "avg_view_duration_s": "" if avg_view_duration_s is None else int(avg_view_duration_s),
           "avg_view_pct": "" if avg_view_pct is None else round(float(avg_view_pct), 1),
           "watch_hours": "" if watch_hours is None else round(float(watch_hours), 2),
           "new_subs": "" if new_subs is None else int(new_subs),
           "note": note,
           "recorded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    with path.open("a", encoding="utf-8", newline="") as f:
        csv.DictWriter(f, fieldnames=FEEDBACK_HEADER).writerow(row)
    return row


def read_feedback(project: Project, *, day: int = 7) -> dict | None:
    """读本剧最新一行第 N 天回填（默认第 7 天）。没有返回 None。"""
    path = feedback_csv_path(project)
    if not path.is_file():
        return None
    rows: list[dict] = []
    with path.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            try:
                if int(r.get("day") or 0) == day:
                    rows.append(r)
            except (TypeError, ValueError):
                continue
    return rows[-1] if rows else None


def past_feedback(project: Project, limit: int = 10) -> list[dict]:
    """扫同工作区其它剧的回填表，各取最新一行第 7 天数据。

    只取 `day == 7` 的行——第 1/3 天的数还没稳，拿来指导标题会把模型带偏。
    返回按剧名排序（不要按数据好坏排，Prompt 里只陈列事实）。
    """
    out: list[dict] = []
    root = project.root.parent
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name == project.name or d.name.startswith(("_", ".")):
            continue
        csv_path = d / "publish" / "feedback.csv"
        if not csv_path.is_file():
            continue
        rows: list[dict] = []
        try:
            with csv_path.open(encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        if int(r.get("day") or 0) == 7:
                            rows.append(r)
                    except (TypeError, ValueError):
                        continue
        except OSError:
            continue
        if rows:
            out.append(rows[-1])
    return out[:limit]
