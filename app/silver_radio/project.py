"""一个视频 = workspace/<name>/ 下的一个工程目录。

目录布局：
    workspace/<name>/
        source.txt          原始故事（用户投递）
        script.txt          洗稿定稿（下游唯一读它）
        voice.wav           配音（已有文件复制过来，或 IndexTTS 合成）
        voice.srt           剪映导出的字幕（S2 复制进来；S3 用它做语义边界与真实时间轴）
        voice.json          剪映草稿模式下的逐段配音清单（180 段起止 + mp3 路径；S6 读它）
        segments.json       取段结果（含 mode / srt 分组信息）
        shots.json          N 组分镜定稿（N 由配音时长算出；下游唯一读它）
                           2026-11-18 起**标注也内嵌在这里**（每镜 emphasis_final +
                           顶层 annotation 元信息），不再单独写 annotations.json
        prompts/            发给模型的完整 Prompt（.md，agent 直接读）
            01_polish.md
            02_shots.md
            03_annotate.md  （仅老工程LLM 标注用；新工程由 S3 导演字段自动算）
        raw/                LLM 返回的原文存档（先落盘、未加工、校验失败也不丢）
            01_polish.txt
            02_shots.json
            03_annotate.json
        annotations.json    老格式标注（2026-11-18 前）；仍可读，写标注时会迁移并删除
        images/001.png ...  2K 胶片图
        edit_plan.json      剪辑计划（运镜/转场/音效），草稿生成器的唯一输入
        draft/              草稿生成日志
        packaging.json      YouTube 包装：标题候选 + 缩略图三行字 + 场景描述 + 发布文案
        cover.png           缩略图（模型连字一起画的那张）
        content/            一键生成的发布成品：发布文案.txt + 缩略图.png（只放这两个）
        state.json          每步完成状态（断点续跑靠它）
        user_config.json    本剧配置（剧级，v2 起只存覆盖项 + 品牌名）
        style.json          剧级风格串（v2：5 个空 + 1 句英文风格 + 差异记录）

**发给模型的 Prompt**、**模型返回原文**、**校验后的定稿**是三份不同的文件
（`prompts/<kind>.md` / `raw/<kind>.*` / 定稿），下游只读定稿，不会长出第二套文本。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from .config import WORKSPACE, INPUT_DIR, ensure_project_config


def write_if_changed(path: Path, text: str) -> bool:
    """内容没变就不落盘，写回 True/False 表示是否真的写了一次。

    为什么需要：「三态落盘」流程每次 refresh 都会重拼 Prompt（`llmstage.prepare`），
    而 `Path.write_text` 不比较内容、直接截断重写。于是每次重拼 Prompt，
    `prompts/0X_*.md` 与 `segments.json` 的 mtime 全被刷成启动时刻，看上去
    像程序在偷偷改文件，也让同步盘/备份工具把它们当新文件重传。

    这里先读旧文件比对，相同就跳过——「永远重拼、不用旧快照」的语义不变，
    只是让 mtime 重新等于「内容最后一次真变化的时刻」。

    读时用 utf-8-sig + universal newlines：写出去的是 CRLF，读回来 `\\r\\n`
    会被折叠成 `\\n`，可直接与传入的 text 比较；顺带容忍手改留下的 BOM。
    """
    try:
        if path.is_file() and path.read_text(encoding="utf-8-sig") == text:
            return False
    except (OSError, UnicodeDecodeError):
        pass        # 读不动就当没命中，老实重写一份
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True

STAGES = ("polish", "voice", "shots", "images", "annotate", "draft",
          "packaging", "publish")

#: 阶段状态只允许这 5 种（v2 定案）。`done` 与老的 `done: true` 布尔字段并存写，
#: 这样 v1 的读取方（GUI、旧脚本、人肉看 json）不会因为多了个 status 就失灵。
STATUSES = ("pending", "in_progress", "done", "failed", "waiting_user_pick")

_STATUS_MARK = {
    "done": "[OK]",
    "in_progress": "[..]",
    "failed": "[!!]",
    "waiting_user_pick": "[??]",
    "pending": "[  ]",
}


class Project:
    def __init__(self, name: str):
        self.name = name
        self.root = WORKSPACE / name
        self.images = self.root / "images"
        self.prompts = self.root / "prompts"
        self.raw = self.root / "raw"
        self.draft = self.root / "draft"
        self.content = self.root / "content"

    # ---- 路径 ----
    @property
    def source(self) -> Path: return self.root / "source.txt"

    @property
    def script(self) -> Path: return self.root / "script.txt"

    @property
    def voice(self) -> Path: return self.root / "voice.wav"

    @property
    def voice_srt(self) -> Path: return self.root / "voice.srt"

    @property
    def voice_json(self) -> Path:
        """剪映草稿读出来的逐段配音清单（S2 写，S6 读；非剪映模式不存在）。"""
        return self.root / "voice.json"

    @property
    def segments(self) -> Path: return self.root / "segments.json"

    @property
    def shots(self) -> Path: return self.root / "shots.json"

    @property
    def edit_plan(self) -> Path: return self.root / "edit_plan.json"

    @property
    def annotations(self) -> Path:
        """叙事强度标注（beat / emphasis）。由 LLM 生成、可手改，edit.py 只读它。"""
        return self.root / "annotations.json"

    @property
    def packaging(self) -> Path:
        """YouTube 包装：标题候选 + 缩略图文案 + 两条出图提示词（旁挂在 script.txt 上）。"""
        return self.root / "packaging.json"

    @property
    def cover(self) -> Path:
        """缩略图（模型连字一起画的那张）。改名走 packaging._COVER_FILE。"""
        return self.root / "cover.png"

    @property
    def cover_scene(self) -> Path:
        """纯画面版缩略图（右侧留白，留给程序叠字）。"""
        return self.root / "cover_scene.png"

    @property
    def content_text(self) -> Path:
        """一键生成的发布文案：选中那条标题 + 整段发布文案 + 五条候选。"""
        from .packaging import CONTENT_TEXT
        return self.content / CONTENT_TEXT

    @property
    def content_image(self) -> Path:
        """一键生成的缩略图（content/ 里那份，直接拖到 YouTube 用）。"""
        from .packaging import CONTENT_IMAGE
        return self.content / CONTENT_IMAGE

    @property
    def state_file(self) -> Path: return self.root / "state.json"

    def image_path(self, idx: int) -> Path:
        return self.images / f"{idx:03d}.png"

    # ---- 三态落盘的三个文件 ----
    def prompt_path(self, stage: str) -> Path:
        """发给 LLM 的完整 Prompt。命名对齐 prompts/ 目录里的编号。"""
        from .llmstage import PROMPT_NAME
        return self.prompts / PROMPT_NAME[stage]

    def raw_path(self, stage: str) -> Path:
        """LLM 返回原文，未加工。"""
        from .llmstage import RAW_NAME
        return self.raw / RAW_NAME[stage]

    def save_prompt(self, stage: str, text: str) -> Path:
        """落盘 Prompt（.md：agent 直接读这个文件）。

        改写走 `write_if_changed`：上游没动时内容一字不差，mtime 保持原样，
        不会因为又重拼了一次而看起来像被改过。
        """
        self.prompts.mkdir(parents=True, exist_ok=True)
        p = self.prompt_path(stage)
        write_if_changed(p, text)
        return p

    def save_raw(self, stage: str, text: str) -> Path:
        """落盘 LLM 返回原文。**校验之前先写**，失败也不丢人工结果。

        顺序是刻意的 —— `check` 里第一件事
        就是 `p.save_raw(...)`，之后才做校验与结构化落盘。
        """
        self.raw.mkdir(parents=True, exist_ok=True)
        p = self.raw_path(stage)
        p.write_text(text, encoding="utf-8")
        return p

    def load_raw(self, stage: str) -> str | None:
        p = self.raw_path(stage)
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8-sig")

    # ---- 生命周期 ----
    def init(self, source: Path | None = None, *, brand: str = "") -> "Project":
        for d in (self.root, self.images, self.prompts, self.raw, self.draft):
            d.mkdir(parents=True, exist_ok=True)
        # 建工程即建剧级配置。v2（2026-11-30）起只写覆盖骨架 + 品牌名，
        # 不再整份复制 def_config——见 config.ensure_project_config 的说明。
        ensure_project_config(self.name, brand=brand)
        if source is not None:
            if not source.is_file():
                raise FileNotFoundError(f"原始故事不存在：{source}")
            self.source.write_text(source.read_text(encoding="utf-8-sig"), encoding="utf-8")
        if not self.state_file.is_file():
            self._write_state({})
        return self

    def require(self, *paths: Path) -> None:
        missing = [str(p) for p in paths if not p.is_file()]
        if missing:
            raise FileNotFoundError("缺前置产物：" + "；".join(missing))

    # ---- 状态 ----
    # v2（2026-11-30）起，state.json 的阶段记录是三字段并存：
    #   {"done": true, "status": "done", "at": "...", ...原有附加字段}
    # 为什么保留 `done`：GUI、旧脚本、以及人肉看 json 都按 `done` 判断，多一个
    # status 就失灵是不值得的；`status` 只是把「没跑 / 在跑 / 完成 / 失败 / 等用户挑」
    # 这五种区分开——v1 只有 done 布尔，做不到「等用户挑标题」这种中间态。
    #
    # **新旧两种结构都能读**：v2 一度设想过 `{"stages": {polish: {...}}, "skill_version": x}`
    # 的嵌套结构。读到嵌套就展平（stages 内的键提到顶层，其他元数据原样保留），
    # 写回时统一按扁平写。15 号这类老工程本来就是扁平七段，走的也是同一条路，
    # 因此 **禁止**在读取处加任何格式校验——读到不认识的键就原样带着，不要报错。
    def _read_state(self) -> dict:
        if not self.state_file.is_file():
            return {}
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        stages = raw.get("stages")
        if isinstance(stages, dict):
            flat = {k: v for k, v in raw.items() if k != "stages"}
            flat.update(stages)          # stages 里的阶段记录优先
            return flat
        return raw

    def _write_state(self, data: dict) -> None:
        self.state_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def mark(self, stage: str, **info) -> None:
        state = self._read_state()
        state[stage] = {"done": True, "status": "done", **info}
        self._write_state(state)

    def unmark(self, stage: str, *, reason: str = "") -> None:
        """把某阶段退回未完成（清除产物后用，例如 S5 清除标注）。"""
        state = self._read_state()
        state[stage] = ({"done": False, "status": "pending", "reason": reason}
                        if reason else {"done": False, "status": "pending"})
        self._write_state(state)

    def set_status(self, stage: str, status: str, **info) -> None:
        """直接写一个阶段状态（五种之一）。`done` 布尔跟着 status 同步。"""
        if status not in STATUSES:
            raise ValueError(f"阶段状态只能是 {STATUSES}，收到 {status!r}")
        state = self._read_state()
        cur = state.get(stage) if isinstance(state.get(stage), dict) else {}
        merged = {**cur, **info, "status": status, "done": status == "done"}
        state[stage] = merged
        self._write_state(state)

    def stage_status(self, stage: str) -> str:
        """某阶段的状态。老记录没有 status 时按 `done` 推（done→done，否则 pending）。"""
        rec = self._read_state().get(stage)
        if not isinstance(rec, dict):
            return "pending"
        s = str(rec.get("status") or "").strip()
        if s in STATUSES:
            return s
        return "done" if rec.get("done") else "pending"

    def next_pending(self) -> str:
        """按 STAGES 顺序找第一个没 done 的阶段（断点续跑用）。全做完返回空串。"""
        for stage in STAGES:
            if self.stage_status(stage) != "done":
                return stage
        return ""

    def state(self) -> dict:
        return self._read_state()

    # ---- 上线冻结 ----
    # 已上线的稿件是**发布资产**，不是待加工的半成品。上线之后再跑 S1 或返工，
    # 改的是已经发出去的正文，下游配音/分镜/成片会全部对不上，而且网上那一版
    # 已经收不回来。所以这里给工程打一个标记，让洗稿与返工在入口直接拒绝，
    # 要动必须先 `publish --undo`（显式解冻），绝不靠"记得别碰"。
    #
    # 存在 state.json 的 `_published` 键（下划线开头，不进 STAGES，不影响状态栏）。
    def published(self) -> dict | None:
        """已上线则返回 {at, note}，否则 None。"""
        info = self._read_state().get("_published")
        return info if isinstance(info, dict) and info.get("at") else None

    def mark_published(self, note: str = "") -> dict:
        state = self._read_state()
        info = {"at": datetime.now().isoformat(timespec="seconds"), "note": note}
        state["_published"] = info
        self._write_state(state)
        return info

    def unpublish(self) -> bool:
        """解冻：删掉上线标记。本来没标记返回 False。"""
        state = self._read_state()
        if "_published" not in state:
            return False
        state.pop("_published", None)
        self._write_state(state)
        return True

    def summary(self) -> str:
        if not self.root.is_dir():
            return f"工程不存在：{self.root}"
        state = self._read_state()
        lines = [f"工程 {self.name}  ({self.root})"]
        pub = self.published()
        if pub:
            lines.append(f"  [上线] 已发布 {pub['at'][:10]}"
                         + (f"（{pub['note']}）" if pub.get("note") else "")
                         + " — 稿件已冻结，洗稿与返工需先解冻")
        for stage in STAGES:
            status = self.stage_status(stage)
            mark = _STATUS_MARK.get(status, "[  ]")
            extra = ""
            rec = state.get(stage)
            if status == "failed" and isinstance(rec, dict) and rec.get("reason"):
                extra = f"  ← {rec['reason']}"
            elif status == "waiting_user_pick" and isinstance(rec, dict) and rec.get("hint"):
                extra = f"  ← {rec['hint']}"
            lines.append(f"  {mark} {stage}{extra}")
        if self.shots.is_file():
            shots = json.loads(self.shots.read_text(encoding="utf-8"))["shots"]
            lines.append(f"  分镜 {len(shots)} 组")
        if self.images.is_dir():
            lines.append(f"  图片 {len(list(self.images.glob('*.png')))} 张")
        return "\n".join(lines)


_STORY_NUM = re.compile(r"^\s*(\d+)\s*[.、．]\s*")


def _bare_story_name(stem: str) -> str:
    """纯粹的故事标题：去掉开头序号、砍掉 `_` 后面的副标题。"""
    s = (stem or "").strip()
    m = _STORY_NUM.match(s)
    body = s[m.end():] if m else s
    body = body.split("_", 1)[0].strip()
    return body or s


def story_name(stem: str) -> str:
    """input/ 里的故事文件名 → 工程名。

    **序号留着，只把分隔的点换成下划线**：`2.山村诡事` → `2_山村诡事`。
    这样工作区里的目录仍按故事编号排，跟 input/ 的顺序一致；用下划线是因为
    目录名里带点容易看成「名字.后缀」。
    副标题照样砍掉：`1.尸女_电台评书版` → `1_尸女`。
    没有序号的稿子原样用标题：`桂花落时岁岁平安` → `桂花落时岁岁平安`。
    """
    s = (stem or "").strip()
    m = _STORY_NUM.match(s)
    if not m:
        return _bare_story_name(s)
    bare = _bare_story_name(s)
    # bare 已经把序号切走；拼回「序号_标题」
    return f"{m.group(1)}_{bare}" if bare else s


def story_files() -> list[dict]:
    """input/ 下的故事文件清单，每个文件带一组**候选工程名**。

    候选名的用途：这个文件可能早就建过工程了，而工程目录名不一定等于清洗后的
    名字——老工程就叫「2.山村诡事」而不是「山村诡事」。只要任一候选名命中
    workspace/ 里的目录，就认为这份稿子已经建成工程，下拉里不再重复出现。

    返回 `[{"name": 建议工程名, "path": Path, "names": [候选名...]}]`，按文件名排序。
    """
    if not INPUT_DIR.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(INPUT_DIR.glob("*.txt")):
        if not f.is_file() or f.name.startswith(("_", ".")):
            continue
        clean = story_name(f.stem)
        names = [f.stem, clean, _bare_story_name(f.stem)]
        # 去重且保序：原名（老工程可能就叫「2.山村诡事」）/ 新名（2_山村诡事）/
        # 纯标题（山村诡事）——任一命中现有工程目录，就算这份稿子已经建过。
        uniq = list(dict.fromkeys(n for n in names if n))
        out.append({"name": clean, "path": f, "names": uniq})
    return out


def story_for(name: str) -> Path | None:
    """给定工程名，找它对应的 input/ 故事文件；找不到返回 None。

    先按 `input/<名字>.txt` 直查（快、且支持手工放的同名文件），再按候选名匹配
    ——这样「尸女」也能对上 `1.尸女_电台评书版.txt`。
    """
    name = (name or "").strip()
    if not name:
        return None
    direct = INPUT_DIR / f"{name}.txt"
    if direct.is_file():
        return direct
    for item in story_files():
        if name in item["names"]:
            return item["path"]
    return None


def find_source(name: str) -> Path:
    """input/<name>.txt 或 input/<name>/ 下的第一个 txt。"""
    direct = INPUT_DIR / f"{name}.txt"
    if direct.is_file():
        return direct
    folder = INPUT_DIR / name
    if folder.is_dir():
        candidates = sorted(folder.glob("*.txt"))
        if candidates:
            return candidates[0]
    raise FileNotFoundError(
        f"没找到原始故事。把文稿放到 {direct}（或 {folder}/ 下任意 .txt）"
    )
