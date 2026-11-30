"""协调器（v2 P0-3，方案 B 的轻量版）。

**它做什么**：按 S1→S7 的顺序把已有阶段串起来跑，支持断点续跑、`--from`、
`--stop-before`、`--dry-run`、`--limit`。省掉「十步各敲一遍命令」。

**它不做什么**（这条比做什么更重要）：

* **不自己调 LLM**。`polish` / `shots` / `packaging` 这三步的正文是模型写的，
  由 Agent（Workbuddy / Codex）读 `prompts/*.md` 去跑模型，再把结果 `check` 落盘。
  flow 跑到这三步只做一件事：把 Prompt 拼出来落盘，然后**停下来**打印下一步指令。
  这样「一条命令跑完」和「人还在环里」两件事不冲突。
* **不替用户做决定**。包装候选必须停下来等人挑（用户 2026-11-25 定的规矩），
  flow 跑到 packaging 只会把 Prompt 拼好就停，绝不自动 `--pick`。
* **不批量重做已完成的东西**。每一步先看 `state.json` 和产物文件，已经是 done
  就跳过。想重做某一步，用 `--from <阶段> --force`，或者直接敲那一步的命令。

**花钱的只有 S4（出图）**。默认单张 ¥0.01、一部 33 分钟的剧 ~57 张，一次约 ¥0.6。
所以 `--limit 3` 是用来「先出 3 张看风格对不对」的，`--stop-before images`
是「只想跑到分镜就停」。这两个参数在 flow 里是刚需，不是可选。

为什么不做成 `run.bat all`：v1 有 `all`，2026-11-22 被删掉了——它会把已完成的
阶段一起重做，代价不可控。flow 与 all 的区别就一条：**flow 默认跳过已完成的**，
`all` 默认全做。
"""
from __future__ import annotations

from .project import STAGES

#: 每一步要不要「模型写正文」。True 的步骤 flow 只拼 Prompt 就停。
_NEEDS_LLM = {"polish", "shots", "packaging"}


def _artifact_ok(project, stage: str) -> bool:
    """产物是否已经存在（state 丢了也不重做的兜底判断）。"""
    try:
        if stage == "polish":
            return project.script.is_file()
        if stage == "voice":
            return project.voice.is_file()
        if stage == "shots":
            return project.shots.is_file()
        if stage == "images":
            if not project.shots.is_file():
                return False
            import json
            board = json.loads(project.shots.read_text(encoding="utf-8"))
            want = len(board.get("shots") or [])
            have = len(list(project.images.glob("*.png"))) if project.images.is_dir() else 0
            return want > 0 and have >= want
        if stage == "annotate":
            # 新工程由 S3 自动内嵌，没有独立产物；只有 state 能说明做没做
            return False
        if stage == "draft":
            return bool(project.draft.is_dir() and any(project.draft.iterdir()))
        if stage == "packaging":
            return project.packaging.is_file()
        if stage == "publish":
            return (project.root / "publish").is_dir()
    except Exception:
        return False
    return False


def _run_one(project, stage: str, *, limit: int = 0, dry_run: bool = False):
    """执行一个阶段（只调已有模块，不改它们的行为）。"""
    if stage == "voice":
        from . import voice
        return voice.run(project, dry_run=dry_run)
    if stage == "shots":
        from . import shots
        return shots.run(project, dry_run=dry_run)
    if stage == "images":
        from . import images
        return images.run(project, dry_run=dry_run, limit=limit)
    if stage == "annotate":
        from . import annotate
        return annotate.run(project, dry_run=dry_run)
    if stage == "draft":
        from . import draft
        return draft.run(project, dry_run=dry_run, limit=limit)
    if stage == "packaging":
        from . import packaging
        return packaging.run(project, dry_run=dry_run)
    if stage == "publish":
        try:
            from . import publish
        except ImportError as exc:                # P1-1 还没做
            raise RuntimeError(
                "publish 阶段还没实现（P1-1）。现在先手动出发布包，"
                "或者用 --stop-before publish 跑到草稿就停") from exc
        return publish.run(project, dry_run=dry_run)
    raise ValueError(stage)


def _prep_prompt(project, stage: str):
    """需要 LLM 的步骤：只把 Prompt 拼好落盘，不跑模型。"""
    from . import llmstage
    llmstage.check_stage(stage)
    if stage == "polish":
        from . import polish
        text = polish.build_prompt(project)
    elif stage == "shots":
        from . import shots
        text = shots.build_prompt(project)
    else:
        from . import packaging
        text = packaging.build_prompt(project)
    return project.save_prompt(stage, text)


def _has_publish() -> bool:
    """`publish` 模块是否已实现（P1-1）。没实现就安静跳过，不算失败。"""
    try:
        from . import publish  # noqa: F401
        return True
    except ImportError:
        return False


def run(project, *, start: str = "", stop_before: str = "", dry_run: bool = False,
        limit: int = 0, force: bool = False, log=print) -> dict:
    """从 `start` 开始按顺序推进，到 `stop_before` 之前停。

    返回 `{done: [...], waiting: 阶段名或空, stopped: 原因, skipped: [...]}`。
    """
    order = list(STAGES)
    if start:
        if start not in order:
            raise ValueError(f"--from 只能是 {order}，收到 {start!r}")
        order = order[order.index(start):]
    if stop_before:
        if stop_before not in STAGES:
            raise ValueError(f"--stop-before 只能是 {STAGES}，收到 {stop_before!r}")
        order = order[:order.index(stop_before)] if stop_before in order else order

    done: list[str] = []
    skipped: list[str] = []
    waiting = ""

    for stage in order:
        if stage == "publish" and not _has_publish():
            log("[skip] publish（P1-1 还没实现，先到草稿为止）")
            skipped.append(stage)
            continue
        status = project.stage_status(stage)
        if status == "done" and not force:
            skipped.append(stage)
            log(f"[skip] {stage}（已完成）")
            # 已完成但当时带了警告（如配音服务不在线、退回估算）——回放出来，
            # 否则「配音没出声音」这件事会一路带到成片才被发现
            rec = project.state().get(stage)
            for w in (rec.get("warnings") or []) if isinstance(rec, dict) else []:
                log(f"       ⚠ {w}")
            continue
        if status != "done" and _artifact_ok(project, stage) and not force:
            if not dry_run:
                project.mark(stage, note="flow: 产物已存在，补记状态")
            skipped.append(stage)
            log(f"[skip] {stage}（产物已在{'，补记状态' if not dry_run else '，dry-run 不写状态'}）")
            continue

        if stage in _NEEDS_LLM:
            if dry_run:
                log(f"[wait] {stage}：这一步要模型写正文，dry-run 不拼 Prompt")
                waiting = stage
                break
            p = _prep_prompt(project, stage)
            project.set_status(stage, "waiting_user_pick" if stage == "packaging"
                               else "in_progress", hint="等 Agent 跑模型后 check 落盘")
            waiting = stage
            log(f"[wait] {stage}：Prompt 已落盘 → {p}")
            log(f"       下一步由 Agent 读 {p.name} 跑模型，"
                f"再 `check {project.name} {stage} <结果文件>`")
            if stage == "packaging":
                log("       ⚠ 包装必须停下来等人挑标题和缩略图字（用户定的规矩），"
                    "flow 不自动 --pick")
            break

        log(f"[run ] {stage}")
        if dry_run:
            done.append(stage)
            continue
        try:
            res = _run_one(project, stage, limit=limit, dry_run=False)
        except Exception as exc:
            project.set_status(stage, "failed", reason=str(exc)[:200])
            log(f"[FAIL] {stage}: {exc}")
            return {"done": done, "skipped": skipped, "waiting": "",
                    "stopped": f"{stage} 失败：{exc}"}
        if isinstance(res, dict) and res.get("skipped"):
            log(f"       跳过：{res.get('hint') or '已有产物'}")
        # 阶段自己报了警告要让用户看见（典型：配音服务不在线 → 退回时长估算，
        # state 仍记 done 但没有真音频；不提示的话下一阶段会用估算时长静默跑下去）
        warns = []
        if isinstance(res, dict):
            warns = list(res.get("warnings") or [])
        if not warns:
            rec = project.state().get(stage)
            if isinstance(rec, dict):
                warns = list(rec.get("warnings") or [])
        for w in warns:
            log(f"       ⚠ {w}")
        done.append(stage)

    return {"done": done, "skipped": skipped, "waiting": waiting, "stopped": ""}
