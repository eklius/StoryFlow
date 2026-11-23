"""两层 JSON 配置（2026-11-16 用户定案，取代此前的「三层」写法）。

系统级 —— ``config/def_config.json``（唯一一份系统配置）：

* 全频道标准：台标、字幕样式、出图量、刀长、配音参数…全在这里。
* 也是**新建剧的模板**：建工程时整份复制一份给剧级（密钥与本机路径除外）。
* 本机的 API 密钥、剪映草稿箱、导出器路径也写在这里（只有这一处能放）。
  这套东西是本机私有的，分享工程目录前把这几项清空。

剧级 —— ``workspace/<剧名>/user_config.json``（每剧一份，可以是完整快照）：

* 新建时从 ``def_config.json`` **整份复制**，之后这部剧自己演化；
  每部剧的这份文件可以各不相同。
* 剧级改动（除标为「机器级」的密钥 / 路径）全部写这里。
* 复制时剔除 ``SENSITIVE_PATHS``（密钥、剪映路径、音效素材目录），
  运行时由系统级兜底——剧级目录单独分享出去也不泄密。

优先级：**剧级 > 系统级**。同键剧级覆盖系统级，剧级没写的键继承系统级。

**设计后果（不是 bug，别当故障排查）**：改 ``def_config.json`` 只影响
**以后新建**的剧；已有的剧保持自己那份快照，不会跟着变。要让老剧也换标准，
只能逐剧改，或者把剧级文件删掉让它下次重新复制一份。

两条纪律（跨剧泄漏审计得出来的）：

1. 系统 base 每次从磁盘重读，**绝不缓存合并后的整树**——否则 A 剧保存的值
   留在内存里，切到 B 剧时会被静默继承。这里连会话缓存都不做，配置文件很小，
   读一次的成本远低于一次跨剧事故的代价。
2. 保存剧级参数只写 ``workspace/<剧名>/user_config.json``，绝不回写系统级。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

#: 程序根 = `<仓>/app`（silver_radio/、config/、prompts/、assets/、tools/ 都在这）
ROOT = Path(__file__).resolve().parent.parent
#: 数据根 = 仓库根。workspace/（剧工程）与 input/（成稿）在这里，与 app/ 平级；
#: 这样 app/ 可以整体拷走，数据留在原地，剪映草稿里的素材绝对路径也不会变。
PROJECT_ROOT = ROOT.parent
CONFIG_DIR = ROOT / "config"
DEF_CONFIG = CONFIG_DIR / "def_config.json"   # 唯一系统级配置，也是新建剧的模板
PROMPTS_DIR = ROOT / "prompts"
WORKSPACE = PROJECT_ROOT / "workspace"
INPUT_DIR = PROJECT_ROOT / "input"
TOOLS_DIR = ROOT / "tools"

PROJECT_CONFIG_NAME = "user_config.json"

# 绝不写进 workspace/<剧名>/ 的键：密钥与本机绝对路径，一律留在系统级 def_config。
# workspace/ 会随工程目录分享/打包；工具库路径也是机器级，不该跟剧走。
SENSITIVE_PATHS: set[tuple[str, ...]] = {
    ("image", "api_key"),
    ("llm", "polish", "api_key"),
    ("llm", "shots", "api_key"),
    ("llm", "annotate", "api_key"),
    ("jianying", "draft_root"),
    ("jianying", "exporter_py"),
    ("edit", "sfx", "dir"),
    ("edit", "sfx", "index"),
    ("edit", "atmosphere", "index"),
    ("edit", "atmosphere", "root"),
    ("edit", "light_sweep", "index"),
    ("edit", "light_sweep", "root"),
}

_CURRENT_PROJECT: str | None = None


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_json(path: Path, *, required: bool = False) -> dict:
    """读 JSON。系统默认缺失要报错；覆盖层缺失/损坏返回空 dict（不该拖垮全流水线）。"""
    if not path.is_file():
        if required:
            raise FileNotFoundError(f"缺少系统默认配置 {path}（应随代码一起存在）")
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if required:
            raise RuntimeError(f"配置文件读不出来：{path} — {exc}") from exc
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def _strip_sensitive(node: dict, trail: tuple[str, ...] = ()) -> None:
    for k in list(node):
        path = trail + (k,)
        if path in SENSITIVE_PATHS:
            del node[k]
        elif isinstance(node[k], dict):
            _strip_sensitive(node[k], path)


# ------------------------------------------------------------------ 剧名上下文

def set_current_project(name: str | None) -> None:
    """设置本进程「当前剧」。CLI 在选定工程时调一次即可。

    之后所有裸调 ``load_raw()`` 的旧代码会自动带上剧级配置，
    不需要给几十个调用点逐个改签名。显式传 ``load_raw(project)`` 优先。
    """
    global _CURRENT_PROJECT
    _CURRENT_PROJECT = name or None


def get_current_project() -> str | None:
    return _CURRENT_PROJECT


# ------------------------------------------------------------------ 两层路径

def project_config_path(project: str) -> Path:
    """剧级配置：workspace/<剧名>/user_config.json。"""
    return WORKSPACE / project / PROJECT_CONFIG_NAME


def load_system() -> dict:
    """系统级生效配置：``config/def_config.json``。每次都从磁盘重读。"""
    merged = copy.deepcopy(_read_json(DEF_CONFIG, required=True))
    # 环境变量优先，方便临时切换密钥而不落盘
    env_key = os.environ.get("SILVER_IMAGE_API_KEY")
    if env_key:
        merged.setdefault("image", {})["api_key"] = env_key
    env_llm_key = os.environ.get("SILVER_LLM_API_KEY")
    if env_llm_key:
        for stage in ("polish", "shots"):
            merged.setdefault("llm", {}).setdefault(stage, {})["api_key"] = (
                merged["llm"][stage].get("api_key") or env_llm_key
            )
    return merged


_PROJECT_NOTE = (
    "本剧配置（剧级）：新建工程时从 config/def_config.json 整份复制一份，之后这部剧"
    "自己演化，改这里只影响本剧。密钥与本机路径没有复制进来（由系统级兜底）。"
)


def ensure_project_config(project: str) -> Path:
    """确保剧级文件存在：**从系统级 def_config 整份复制一份**（剔除密钥与本机路径）。

    2026-11-16 用户定案的两层模型：``def_config.json`` 是系统级标准，也是新建剧的模板；
    剧级文件是这部剧的完整快照，之后独立演化——所以这里必须拷全量，不是写空骨架。
    改 def 只影响以后新建的剧，老剧保持自己那份。

    ``SENSITIVE_PATHS``（密钥 / 剪映草稿根 / 导出器 / 音效素材目录）一律不拷：
    它们在系统级有一份就够，``load_raw`` 合并时会兜底；不落进剧级，``workspace/``
    随工程目录分享、打包时也不会带走密钥和本机绝对路径。
    """
    p = project_config_path(project)
    if p.is_file():
        return p
    base = copy.deepcopy(_read_json(DEF_CONFIG, required=True))
    base.pop("_说明", None)          # def 的 _说明 讲的是「别改这个文件」，拷过去会误导
    _strip_sensitive(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_json(p, {"_说明": _PROJECT_NOTE, **base})
    return p


def load_raw(project: str | None = None) -> dict:
    """两层合并后的原始 dict：系统级 ← 剧级（同名键剧级覆盖）。

    ``project`` 显式传入优先；不传则用 ``set_current_project`` 设的当前剧；
    两者都没有时只返回系统级（``config`` 子命令、无工程上下文的工具走这条路）。
    """
    name = project or get_current_project()
    merged = load_system()
    if name:
        merged = _deep_merge(merged, _read_json(project_config_path(name)))
    return merged


def save_system_config(partial: dict) -> None:
    """把「机器级」设置（密钥 / 本机路径 / 模型规格）深度合并写进系统级 def_config。"""
    _write_json(DEF_CONFIG, _deep_merge(_read_json(DEF_CONFIG), partial))


def save_project_config(project: str, partial: dict) -> None:
    """把本剧设置深度合并写入 workspace/<剧名>/user_config.json（剧级）。

    绝不写全局文件，也不缓存整树——下次 load_raw 直接读磁盘即刻生效。
    """
    if not project:
        return
    p = ensure_project_config(project)
    _write_json(p, _deep_merge(_read_json(p), partial))


def get(section: str, key: str, default=None):
    return load_raw().get(section, {}).get(key, default)
