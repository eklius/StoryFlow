"""S6-a 生成 edit_plan.json，并调用 pyJianYingDraft 写出剪映草稿。

edit_plan.json 是「纯数据中转」：剪辑决策（运镜/转场/音效落点）由
silver_radio/edit.py 算完写进去，草稿 JSON 的构造交给 tools/draft_exporter.py
在装了 pyJianYingDraft 的解释器里跑（subprocess）。
这样主程序不强依赖剪映库，库缺失时仍能生成计划、仍能走 ffmpeg 直出路线。

PNG 作为 photo 素材可以直接铺任意长度，不需要先转 mp4：
关键帧与转场照样挂得上（实测见 pyJianYingDraft_能力实测报告 §三、§六）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from . import edit
from .config import ROOT, load_raw
from .project import Project


def build_plan(project: Project, *, limit: int = 0) -> dict:
    """剪辑计划。保持旧函数名，内部已换成 edit.build_plan（运镜/转场/音效）。"""
    return edit.build_plan(project, limit=limit)


def run(project: Project, *, dry_run: bool = False, name_override: str = "",
        limit: int = 0, cancel=None, on_log=None) -> dict:
    """S6-a 剪映草稿。cancel / on_log 为可选钩子，默认 None。"""
    cfg = load_raw()
    jy = cfg["jianying"]
    project.require(project.shots)

    board = json.loads(project.shots.read_text(encoding="utf-8"))
    shots = board["shots"][:limit] if limit else board["shots"]
    missing = [s["id"] for s in shots if not project.image_path(s["id"]).is_file()]
    if missing and not dry_run:
        raise FileNotFoundError(
            f"缺 {len(missing)} 张图，先跑 images 阶段：{missing[:5]}"
        )

    plan = build_plan(project, limit=limit)
    if on_log:
        on_log(edit.summarize(plan))

    draft_root = jy.get("draft_root") or ""
    exporter_py = jy.get("exporter_py") or sys.executable
    exporter = ROOT / jy.get("exporter_script", "tools/draft_exporter.py")
    suffix = f"_前{len(shots)}镜" if limit else ""
    draft_name = name_override or f"{project.name}_银发电台{suffix}_{datetime.now():%m%d-%H%M%S}"
    # 剪映 11.2 只纳管「从未出现过的草稿目录名」，故默认带时间戳

    # 计划随时落盘（纯本地 JSON，不花钱不调外部服务），方便先看再出草稿
    project.edit_plan.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if dry_run:
        return {"plan": str(project.edit_plan), "draft_name": draft_name,
                "segments": plan["stats"]["segments"], "draft_root": draft_root,
                "exporter_py": exporter_py, "summary": edit.summarize(plan),
                "draft_mode": bool(plan["stats"].get("draft_mode")),
                "dry_run": True}

    if not draft_root:
        return {"skipped": True,
                "hint": "没配 jianying.draft_root。计划已生成；填好草稿目录后重跑",
                "plan": str(project.edit_plan), "summary": edit.summarize(plan)}

    # ---- 草稿模式：配音在剪映草稿里 → 复制原草稿，只加画面与音效轨 ----
    # 不新建空草稿再导入：那会丢字幕素材、丢 tts_auto_update，还多一条空 A1。
    draft_mode = bool(plan["stats"].get("draft_mode"))
    template_dir = ""
    if draft_mode:
        from . import jianying_draft as jd
        src_name = (str((cfg.get("voice") or {}).get("draft_name") or "").strip()
                    or str((project.state().get("voice") or {})
                           .get("draft", {}).get("name") or "").strip())
        if not src_name:
            raise ValueError(
                "草稿模式下找不到源草稿名：配置 voice.draft_name 为空，"
                "工程 state 里也没有 S2 读过的草稿。到「设置 → 配音」重新选一次草稿")
        template_dir = str(jd.resolve_draft(draft_root, src_name))

    if not Path(exporter).is_file():
        raise FileNotFoundError(f"草稿生成器不存在：{exporter}")

    child_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    cmd = [
        exporter_py, str(exporter),
        "--render-plan", str(project.edit_plan),
        "--draft-root", draft_root,
        "--name", draft_name,
    ]
    if template_dir:
        cmd += ["--template", template_dir]
    if jy.get("allow_replace"):
        cmd.append("--allow-replace")
    cancelled = False
    with tempfile.TemporaryFile(mode="w+b") as outf, \
            tempfile.TemporaryFile(mode="w+b") as errf:
        proc = subprocess.Popen(cmd, stdout=outf, stderr=errf, env=child_env)
        while proc.poll() is None:
            if cancel is not None and cancel():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                cancelled = True
                break
            time.sleep(0.2)
        outf.seek(0)
        errf.seek(0)
        out = outf.read().decode("utf-8", errors="replace")
        err = errf.read().decode("utf-8", errors="replace")
    log = project.draft / "export.log"
    project.draft.mkdir(parents=True, exist_ok=True)
    log.write_text(out + "\n--- stderr ---\n" + err, encoding="utf-8")
    if cancelled:
        return {"ok": False, "cancelled": True, "log": str(log)}
    if proc.returncode != 0:
        return {"ok": False, "returncode": proc.returncode,
                "stderr": err[-1200:], "log": str(log)}
    project.mark("draft", draft_name=draft_name,
                 mode="template" if template_dir else "new",
                 template=template_dir,
                 segments=plan["stats"]["segments"],
                 timeline_s=plan["stats"]["timeline_s"],
                 net_s=plan["voice_duration_s"])
    return {"ok": True, "draft_name": draft_name, "draft_root": draft_root,
            "mode": "template" if template_dir else "new",
            "template": template_dir,
            "summary": edit.summarize(plan),
            "stdout": out[-800:], "log": str(log)}
