# StoryFlow

把一篇中文成稿做成剪映草稿的流水线：**配音 → 分镜 → 2K 胶片图 → 运镜/转场/音效决策 → 草稿 → 标题与缩略图**。

流水线从「手上已有成稿」开始。选题和写稿在外部完成（对标参考 / 拆书 / oh story 等），不属于本项目。

```
StoryFlow\
├── app\          程序：silver_radio\ config\ prompts\ assets\ tools\ run.bat pyproject.toml
├── workspace\    数据：每部剧一个工程目录（不入库）
└── input\        成稿（<剧>.txt；也可 init 时 --source 指别处）
```

下文 `config/`、`prompts/`、`tools/`、`assets/`、`silver_radio/` 都指 `app/` 下那份；`workspace/`、`input/` 在仓库根；`run.bat` 指 `app\run.bat`。

## 流程

```
[成稿 .txt]
  ↓ polish --original      只归一化 + 体检 + 落定稿，不调 LLM
[script.txt]  ──────────────  同时是配音文本
  ↓ voice                  IndexTTS 克隆合成 → voice.wav + voice.srt（时长是时间轴基准）
  ↓ style                  读文稿推画面风格 → style.json → ★人工确认后才许切镜
  ↓ prompt/check shots     分镜 → shots.json
  ↓ images                 每镜一张 2560×1440 胶片图
  ↓ annotate               运镜 / 转场 / 音效落点（S3 导演字段自动算）
  ↓ draft                  剪映草稿：画面 / 字幕 / 浮尘 / 扫光 / 音效 / BGM / 台标
  ↓ content                标题 + 缩略图 + 发布文案
[人工在剪映里点导出]        成片 2560×1440
```

## 装一台新机器

```bash
git clone https://github.com/eklius/StoryFlow.git
cd StoryFlow/app
py -m pip install -e ".[image,draft,zh]"      # 只要 CLI 就装 `-e .`
```

1. **密钥**：新建 `app/config/set_keys.bat`（不入库），一行 `set SILVER_IMAGE_API_KEY=sk-...`。
   `run.bat` 会自动 `call` 它；直接用 `py -m silver_radio` 不会，出图会报没 key。
2. **剪映路径**：填 `app/config/def_config.json` 的 `jianying.draft_root`；不确定就跑
   `py -c "from silver_radio.jianying_draft import detect_draft_root; print(detect_draft_root())"`。
   `jianying.exporter_py` 指到装了 `pyJianYingDraft` 的 python。
3. **本地服务**（按需）：IndexTTS `127.0.0.1:8081`（S2 克隆配音）、FunASR `127.0.0.1:7860`（对轴 + 漏读质检）。
4. **自检**：`py "%USERPROFILE%/.workbuddy/skills/StoryFlow/scripts/preflight.py"`，一次列出缺什么、怎么补。

## 跑一部剧

```bash
run.bat init 11_十年账 --source input/十年账.txt --voice 老年女1号 --profile realist-elder-family
run.bat polish 11_十年账 --original
run.bat voice 11_十年账
run.bat style 11_十年账 --template            # 出 style.json 空模板（6 个必填位）
                                              # ← agent 读完 script.txt 填，人在确认页点头
run.bat style 11_十年账                       # 打确认页；--check 只返回退出码
run.bat prompt 11_十年账 shots                # 落 prompts/02_shots.md
run.bat check  11_十年账 shots 分镜.json       # 校验 + 落盘
run.bat images 11_十年账 --limit 3            # 先小样
run.bat images 11_十年账
run.bat annotate 11_十年账
run.bat draft  11_十年账 --dry-run            # 只看统计
run.bat draft  11_十年账
run.bat prompt 11_十年账 packaging
run.bat check  11_十年账 packaging 包装.json
run.bat content 11_十年账                     # 缩略图 + 文案 + 标题候选
```

不想一条条敲就用协调器，按序推进、跳过已完成、遇到要模型写正文的那三步只拼 Prompt 就停：

```bash
run.bat flow 11_十年账 --dry-run              # 先看它会做什么，不写任何文件
run.bat flow 11_十年账 --stop-before images   # 跑到分镜为止
```

`run.bat` 自己 `cd /d "%~dp0"`，在哪个目录调用都行。`run.bat --help` 是全部子命令。

## 阶段与产物

| 阶段 | 命令 | 产物 | 说明 |
|---|---|---|---|
| S0 建工程 | `init` | `workspace/<剧>/` | `--voice` 与 `--profile` 必填；不指定音色会吃出厂男声 |
| S1 归一化 | `polish --original` | `script.txt` | 主线：只体检不改写。LLM 改写是备用线 `prompt/check polish` |
| S2 配音 | `voice` | `voice.wav` + `voice.srt` | 时长是全片时间轴基准；末尾自动拉响度 |
| S3 前置 | `style` | `style.json` | **人工关卡**：风格由 agent 读文稿推，人点头后才许切镜 |
| S3 分镜 | `prompt/check shots` | `shots.json` | `shots.batch_size>0` 时按批输出 |
| S4 出图 | `images` | `images/001.png…` | 2560×1440，断点续跑，已存在跳过 |
| S5 标注 | `annotate` | 内嵌进 `shots.json` | 由 S3 导演字段自动算，不调 LLM |
| S6 草稿 | `draft` | `edit_plan.json` + 剪映草稿 | 约 10 秒，不花钱 |
| 包装 | `prompt/check packaging` → `content` | `content/发布文案.txt`、`缩略图.png` | 标题 + 三行字 + 章节时间轴 |

辅助命令：`flow`（按序推进）、`style`（风格档）、`status`、`config`、`risk`、`oral`、`dedup`、`rename`、`rework`、`publish`（S7 发布包（publish/）+ 上线冻结标记）、`retime`、`srt`、`parts`、`clean`、`sample`、`loudnorm`、`sweep`、`chapters`、`cover`。逐条见 skill 的 `references/stages.md`。

## 几条不能碰的约束

1. **字幕绝不交给 LLM**：字幕文本就是 `script.txt` 按 cue 切出来的，LLM 只决定「哪里切」，不改字。
2. **字幕时间按帧号对齐**：剪映把时间戳重贴到 30fps 帧格且向上取整，毫秒时间戳会累积正偏（实测 54 分钟偏 9.4 秒）。导出前由 `_snap_us()` 按帧量化。
3. **响度 −16 LUFS**：S2 末尾自动归一化（`voice.loudness_target`，缺键或 `null` 都按 −16，显式 `0` 才关）。YouTube 没有官方响度硬指标，−14 是业界实测基准，这里取 −16 留余量；相差 <0.5dB 不动。
4. **字幕字号 10.0**（`video.subtitle_font_size`）。
5. **出图并发 10**（`image.concurrency`），代码硬夹在 16。改剧级那份才生效。
6. **音效只有 5 个标签可选**：`edit.sfx.pick_rules` 是白名单，池里其余 16 条不许选；开场 `opener` 由程序兜底。
7. **定稿只能由 `check` 写**：手抄模型原文进 `shots.json` 会绕过全部硬校验（镜数、时长零差、文案覆盖率）。
8. **不许有静止画面**：运镜接力链保证同图接缝连续，逐刀变速。改 `edit.motion.*` 后要重出草稿看 `--dry-run` 摘要。
9. **画面风格串只有一个来源**：`workspace/<剧>/style.json` 的 `style_suffix`，正片（`shots`）与封面海报（`packaging`）取的是同一句。每部剧不同、按文稿背景推，由 agent 提、人点头。没有这个文件，S3 和封面都拼不出 Prompt——这是硬闸，不是告警。

## 配置

三层，**下层盖上层**：

| 层 | 文件 | 放什么 |
|---|---|---|
| 系统级 | `app/config/def_config.json` | 并发、倍率、字号、成本这类系统数值；改它所有剧立刻生效 |
| 品牌级 | `app/config/brands/<品牌>.json` | 这台频道是谁：受众、默认音色、默认题材档、缩略图基调 |
| 剧级 | `workspace/<剧>/user_config.json` | **只写覆盖项**：`brand`、`shots.profile`、以及本剧跟默认不一样的键 |

- 剧级 `brand` 与 `shots.profile` 是**必填**，缺了直接报错并列可选清单，不会静默退回默认。
- 密钥与本机路径（`image.api_key`、`jianying.*`、`ffmpeg.*`）只写系统级，不写进剧级目录——单独分享 `workspace/<剧>/` 不会泄密。
- 改完用 `run.bat config <剧>` 核实合并结果，别只看某一份文件。

键的含义以 `def_config.json` 里的 `_xxx说明` 为准（90+ 条内联说明）。`image.required_suffix` 与 `packaging.style_suffix` 已废弃（看着还在，改它没有效果），风格串只认剧级 `style.json`。

## LLM 阶段

三个 LLM 阶段（改写 / 分镜 / 包装）都是**三态落盘**，模型那一趟由 agent 跑：

```bash
run.bat prompt <剧> shots    # 1. 程序拼 Prompt → workspace/<剧>/prompts/02_shots.md
                             # 2. agent 读它、按里面的结构产出 → 写 raw/02_shots.json
run.bat check  <剧> shots raw/02_shots.json
                             # 3. 硬校验 → 定稿 shots.json
```

`check` 第一步先把原文存进 `raw/`，校验不过也不丢。`llm.mode=api` 时才由程序自己调接口（需填各家原生 key），落盘与校验完全相同。

## 文档

- `README.md`（本文）：是什么、怎么跑。
- `WORKFLOW.md`：数据契约——工程目录、state、`edit_plan` 的字段与口径。
- `git/gitpush.md`：推送命令与坑（token 走 `git/token.txt`，不入库）。
- skill `~/.workbuddy/skills/StoryFlow/`（**不在本仓库**，是 agent 侧的操作手册）：`SKILL.md` 总纲、`references/stages.md` 逐阶段命令、`references/pitfalls.md` 排障、`references/config.md` 与 `references/schemas/`（由 `app/tools/export_v2_docs.py` 从代码导出，不手抄）、`scripts/preflight.py` 装机器自检。
