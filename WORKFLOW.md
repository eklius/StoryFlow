# StoryFlow 数据契约

这份文件只讲**产物长什么样**：工程目录里每个文件是什么、`state.json` 与 `edit_plan.json` 的字段、草稿轨道的口径。怎么跑见 `README.md`，排障见 skill。

## 工程目录

一个视频 = `workspace/<剧名>/`：

```
source.txt        原始故事（init 时投递）
script.txt        S1 定稿，下游唯一读的稿子
voice.wav         配音；时长是全片时间轴的唯一基准
voice.srt         字幕 cue（剪映模式是导出的，IndexTTS 模式是对轴算的）
voice.json        剪映草稿模式下的逐段配音清单（起止 + mp3 路径，S6 读它）
voice_track.json  IndexTTS 分段合成清单（段号 / 字符区间 / 时长 / 起止）
voice_parts/      每段配音 wav（0001.wav…），单段重配靠它
segments.json     S3 取段结果（mode / srt 分组）
shots.json        S3 定稿：每镜的时长、画面描述、字幕行、运镜/转场/音效字段；
                  S5 标注直接内嵌在这里
prompts/          发给模型的完整 Prompt（01_polish.md / 02_shots.md / 03_annotate.md / 04_packaging.md）
raw/              模型返回原文（先落盘再校验，校验失败也不丢）
images/001.png…   S4 出图，2560×1440
edit_plan.json    S6 的剪辑计划，草稿生成器的唯一输入
draft/            草稿生成日志（export.log）
packaging.json    包装定稿：标题候选 + picked + 缩略图三行字 + 发布文案
cover.png         缩略图
content/          发布成品：发布文案.txt + 缩略图.png（只放这两个）
state.json        各阶段完成状态，断点续跑靠它
user_config.json  剧级配置（新建时整份复制 config/def_config.json）
```

## 三态文件

每个 LLM 阶段都是三份文件，**下游只读定稿**：

| 阶段 | Prompt | 模型原文 | 定稿 |
|---|---|---|---|
| S1 改写 | `prompts/01_polish.md` | `raw/01_polish.txt` | `script.txt` |
| S3 分镜 | `prompts/02_shots.md` | `raw/02_shots.json` | `shots.json` |
| S5 标注（仅老工程） | `prompts/03_annotate.md` | `raw/03_annotate.json` | 内嵌进 `shots.json` |
| 包装 | `prompts/04_packaging.md` | `raw/04_packaging.json` | `packaging.json` |

`check` 的第一步就是把原文写进 `raw/`，然后才校验；所以「校验不过」不会丢掉模型输出。

`status` 显示四种状态：`done`（定稿在）/ `ready`（raw 在、没定稿）/ `waiting`（只有 Prompt）/ `empty`。

## state.json

```json
{
  "polish":    {"done": true, "chars": 14700, "mode": "original", "issues": []},
  "voice":     {"done": true, "mode": "indextts", "duration_s": 3274.5, "srt": {}},
  "shots":     {"done": true, "count": 59, "timing_mode": "situation", "duration_s": 3274.5},
  "annotate":  {"done": true, "count": 59, "source": "director", "climax_ids": []},
  "images":    {"done": true, "ok": 59, "failed": 0, "spent_cny": 0.59},
  "draft":     {"done": true, "draft_name": "...", "segments": 557, "net_s": 3274.5},
  "packaging": {"done": true, "main": "...", "picked": 2}
}
```

`done=false` 不是「没跑过」，而是「跑过但下游失效了」——例如配音时长变了，`shots` / `draft` 会被标记为未完成，`reason` 里写着原因。

## edit_plan.json

顶层字段（`version` 是**数据格式标签**，固定 `silver-radio-4`，与项目名无关，别改）：

| 字段 | 内容 |
|---|---|
| `canvas` | `width` / `height` / `fps`（2560×1440 / 30） |
| `voice` / `voice_duration_s` | 配音路径与净时长 |
| `bgm` | `path` / `db` / `loop` |
| `subtitle` | 老格式字号与排版（兜底用） |
| `subtitles` | 切好的字幕行 + `style`（草稿字幕实际吃的字号/颜色/描边/位置） |
| `shots` | 每镜一份：`id` / `start_us` / `dur_us` / 画面 / `motion` / `transition` / `sfx` / `sweep` / `crop` |
| `logo` | 台标轨：路径、位置、缩放、分段亮度（深色画面换亮版） |
| `voice_runs` | 配音分段（模板模式下要逐段搬回原轨） |
| `sfx` | 音效落点与音量 |
| `particle` / `atmosphere` | 浮尘素材与逐图空气层 |
| `light_sweep` | 扫光落点与幅度 |
| `draft_allow_overlap` | 是否允许重叠式转场 |
| `stats` | 镜数/段数、运镜与转场直方图、高潮镜、接缝统计，验收看这里 |

**时间单位一律微秒**（`start_us` / `dur_us` / `target_timerange`）。草稿最终按 30fps 帧格落点，导出前用 `_snap_us()` 把时间量化到帧，避免剪映重贴帧格造成累积漂移。

## 剪映草稿

- 产物是**草稿目录**，不是 mp4。剪映没有稳定的命令行导出接口，最后一步导出是人工动作。
- 两种模式：S2 读了剪映配音草稿（`voice.mode=jianying`）时，S6 复制那份草稿当母版，保留原配音轨与字幕轨，只加画面、浮尘、扫光、台标、音效；IndexTTS 模式则新建草稿。
- 轨道 `render_index`：视频轨 0/1/2/3（V1 画面、V2 浮尘、V3 扫光、V4 台标），文本轨 14000+（数字越大越靠上）。
- 轨长 = 配音净长 + 重叠式转场补偿。日志会写 `草稿轨长 X / 配音净长 Y（差 Z）`。
- 想核对草稿里真实写了什么，直接读 `draft_content.json`：按 `tracks[].type` 看段数与起止，`materials.texts[].content` 是字幕样式与文本。

## 配置

两层，剧级盖系统级（`config/def_config.json` → `workspace/<剧>/user_config.json`）。系统级同时是新建剧的模板，改它只影响以后新建的剧。

机器级键（只写系统级）：`image.api_key` / `image.base_url` / `image.model` / `image.size` / `image.concurrency`、`jianying.*`、`ffmpeg.exe` / `ffmpeg.probe`。其余键都写剧级。

`run.bat config <剧>` 打印合并后的生效配置（密钥脱敏）。
