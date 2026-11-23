"""LLM 阶段的三态协议：**Prompt 落盘 → 模型返回 → 校验定稿**。

三个阶段的模型那一趟都由 agent 执行：程序把完整 Prompt 写进 `prompts/0X.md`，
agent 读它、按里面的结构产出结果写进 `raw/0X.*`，再由 `check` 做硬校验、归一化、
落成定稿（`script.txt` / `shots.json` / `packaging.json`）。

这样拆的好处：

- **可复查**：Prompt 与模型原文都留在工程里，事后能回答「这版是谁写的、照着什么写的」；
- **可重放**：换模型、换版本，只要重跑同一份 Prompt；
- **失败不丢**：`check` 第一步先把原文存进 `raw/` 再校验，校验不过原文也还在；
- **不绑死模型**：agent 用当前会话的模型，也可以拿这份 Prompt 去任何别的地方跑。

`llm.mode=api` 时才由程序自己调 OpenAI 兼容接口（需要各家原生 key），走的仍是同一套
落盘与校验。
"""
from __future__ import annotations

from pathlib import Path

# 阶段 → 文件名。路径固定，不弹文件框
PROMPT_NAME = {"polish": "01_polish.md", "shots": "02_shots.md",
               "annotate": "03_annotate.md", "packaging": "04_packaging.md"}
RAW_NAME = {"polish": "01_polish.txt", "shots": "02_shots.json",
            "annotate": "03_annotate.json", "packaging": "04_packaging.json"}
FINAL_NAME = {"polish": "script.txt", "shots": "shots.json",
              "annotate": "annotations.json", "packaging": "packaging.json"}
#: 旁路阶段：`packaging` 只依赖 script.txt，不占 S 编号，也不进主链顺序。
STAGES = ("polish", "shots", "annotate", "packaging")

#: 各阶段建议的模型（只是提示，不参与调用）：分镜输出体量大，建议用长上下文模型
_ROLE_HINT = {
    "polish": "长文改写，任选长上下文模型",
    "shots": "输出体量大（46–458KB），建议分批 + 长上下文模型",
    "annotate": "S5 已从分镜导演字段自动生成；旧工程才需要单独跑这一趟",
    "packaging": "短输出，任选",
}


def check_stage(stage: str) -> None:
    if stage not in STAGES:
        raise ValueError(f"LLM 阶段只能是 {STAGES}，收到 {stage!r}")


# ---- CLI 子命令：prompt ----

def prepare(project, stage: str, *, source_override=None) -> dict:
    """拼好完整 Prompt → 落盘 prompts/ → 告诉调用方结果该写到哪。

    每次都**重新拼**，不复用旧快照，避免拿到过期 Prompt。
    """
    check_stage(stage)
    # 延迟导入，避免 polish/shots 在模块级 import 本模块形成环
    from . import annotate, packaging, polish, shots

    if stage == "polish":
        text = polish.build_prompt(project, source_override=source_override)
    elif stage == "shots":
        text = shots.build_prompt(project)
    elif stage == "packaging":
        text = packaging.build_prompt(project)
    else:
        text = annotate.build_prompt(project)

    pp = project.save_prompt(stage, text)
    rp = project.raw_path(stage)
    return {
        "stage": stage,
        "mode": "agent",
        "status": "waiting",
        "prompt": str(pp),
        "prompt_chars": len(text),
        "save_raw_to": str(rp),
        "final_to": str(project.root / FINAL_NAME[stage]),
        "hint": (
            f"读 {pp.name} 跑模型（{_ROLE_HINT.get(stage, '任意强模型')}），"
            f"把返回的【原文】存成 {rp.name}，再交给 check："
        ),
        "next": f'py -m silver_radio check {project.name} {stage} "<结果文件>"',
        "next_stdin": f'py -m silver_radio check {project.name} {stage} -',
    }


# ---- CLI 子命令：check ----

def check(project, stage: str, raw_text: str, *, force: bool = False,
          source_override=None) -> dict:
    """**先落盘原文**，再校验并写定稿。

    顺序不能反：就算 JSON 少一组、字数少于原文，人工粘回来的那一份也完整留在
    raw/ 里，改几个字重跑即可，不用再问 LLM 要一次。
    """
    check_stage(stage)
    from . import annotate, packaging, polish, shots

    if not raw_text or not raw_text.strip():
        raise ValueError("LLM 返回内容是空的，没有东西可落盘")

    rp = project.save_raw(stage, raw_text)
    if stage == "polish":
        # 洗稿字数下限按「发给 LLM 的那份原文」算，--source 时保持一致
        res = polish.finalize(project, raw_text, force=force,
                              source_override=source_override)
    elif stage == "shots":
        res = shots.finalize(project, raw_text, force=force)
    elif stage == "packaging":
        res = packaging.finalize(project, raw_text, force=force)
    else:
        res = annotate.finalize(project, raw_text, force=force)
    return {"stage": stage, "mode": "agent", "status": "done",
            "raw": str(rp), "raw_chars": len(raw_text), **res}


# ---- run() 用的状态机 ----

def drive(project, stage: str, *, build_prompt, has_final: bool,
          dry_run: bool = False, force: bool = False,
          source_override=None) -> dict:
    """agent 模式下的单阶段驱动。

    dry_run —— 只落 Prompt，不拦流程、不校验（试跑单阶段时先看 Prompt 长什么样）
    有 raw  —— 幂等地重新校验并覆盖定稿（改了 raw 重跑即刻生效，不花钱）
    无 raw  —— 返回 needs_llm，流水线停在这一步
    """
    check_stage(stage)
    from . import annotate, packaging, polish, shots

    text = build_prompt()
    pp = project.save_prompt(stage, text)
    rp = project.raw_path(stage)

    if dry_run:
        return {"stage": stage, "mode": "agent", "status": "dry-run",
                "prompt": str(pp), "prompt_chars": len(text),
                "save_raw_to": str(rp), "dry_run": True}

    raw = project.load_raw(stage)
    if raw is not None and raw.strip():
        if stage == "polish":
            res = polish.finalize(project, raw, force=force,
                                  source_override=source_override)
        elif stage == "shots":
            res = shots.finalize(project, raw, force=force)
        elif stage == "packaging":
            res = packaging.finalize(project, raw, force=force)
        else:
            res = annotate.finalize(project, raw, force=force)
        return {"stage": stage, "mode": "agent", "status": "done",
                "prompt": str(pp), "raw": str(rp), **res}

    if has_final and not force:
        # 老工程已有定稿但没有 raw 存档：不重新要一次 LLM，直接跳过
        return {"stage": stage, "mode": "agent", "status": "done",
                "skipped": True, "final": str(project.root / FINAL_NAME[stage]),
                "hint": "已有定稿；要重出请用 --force 并重新 prepare"}

    return {"stage": stage, "mode": "agent", "status": "waiting",
            "needs_llm": True, "prompt": str(pp), "prompt_chars": len(text),
            "save_raw_to": str(rp),
            "final_to": str(project.root / FINAL_NAME[stage]),
            "hint": f"读 {pp.name} 跑模型（{_ROLE_HINT.get(stage, '任意强模型')}），"
                    f"返回原文存成 {rp.name} 后重跑",
            "next": f'py -m silver_radio check {project.name} {stage} "<结果文件>"'}


# ---- status 命令 ----

def format_status(project) -> str:
    """列出各LLM 阶段的三态，路径固定、不用挑文件。"""
    lines = ["LLM 阶段落盘状态："]
    for stage in STAGES:
        pp = project.prompt_path(stage)
        rp = project.raw_path(stage)
        legacy = False
        if stage == "annotate":
            # 2026-11-18 起标注内嵌在 shots.json 里，没有独立定稿文件
            from . import annotate as ann_mod
            fp = project.shots
            f_ok = ann_mod.has_annotation(project)
            f_label = "标注内嵌"
            legacy = project.annotations.is_file()
        else:
            fp = project.root / FINAL_NAME[stage]
            f_ok = fp.is_file()
            f_label = "定稿"
        p_ok = pp.is_file()
        r_ok = rp.is_file() and bool(rp.read_text(encoding="utf-8-sig").strip()) if rp.is_file() else False
        if f_ok:
            state = "done    已定稿" if stage != "annotate" else "done    已内嵌进 shots.json"
        elif legacy:
            state = "legacy  老 annotations.json 还在（跑一次 S5 并入 shots.json）"
        elif r_ok:
            state = "ready   原文已落盘，重跑即可校验定稿"
        elif p_ok:
            state = "waiting 等人工把 LLM 结果存回来"
        else:
            state = "empty   还没拼 Prompt"
        lines.append(
            f"  {stage:8s} [{state}]\n"
            f"          Prompt : {pp}  {'✓' if p_ok else '—'}\n"
            f"          Raw    : {rp}  {'✓' if r_ok else '—'}\n"
            f"          {f_label:<4s} : {fp}  {'✓' if f_ok else '—'}"
        )
    return "\n".join(lines)
