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
                  02_shots.md 由 base 契约层 + 题材 profile 现场合成，不是静态模板
raw/              模型返回原文（先落盘再校验，校验失败也不丢）
images/001.png…   S4 出图，2560×1440
edit_plan.json    S6 的剪辑计划，草稿生成器的唯一输入
draft/            草稿生成日志（export.log）
packaging.json    包装定稿：标题候选 + picked + 缩略图三行字 × 2–3 组 + 发布文案
cover.png         缩略图（默认 composite 程序合成；poster 旧模式 / scene 纯画面见 packaging.json）
content/          发布成品：发布文案.txt + 缩略图.png（只放这两个）
publish/          S7 发布包：发布文案.txt（含三句声明）+ 缩略图.png + checklist.json/md + feedback.csv
state.json        各阶段状态（五态），断点续跑靠它
style.json        剧级画面风格档：风格串 + 地点年代 + 光比 + 人物锚点（S3 与封面共用）
user_config.json  剧级配置（只写覆盖项：brand / shots.profile / 本剧与默认不同的键）
```

## 三态文件

每个 LLM 阶段都是三份文件，**下游只读定稿**：

| 阶段 | Prompt | 模型原文 | 定稿 |
|---|---|---|---|
| S1 改写 | `prompts/01_polish.md` | `raw/01_polish.txt` | `script.txt` |
| S3 分镜 | `prompts/02_shots.md` | `raw/02_shots.json` | `shots.json` |
| S5 标注（新剧不用） | `prompts/03_annotate.md` | `raw/03_annotate.json` | 内嵌进 `shots.json` |
| 包装 | `prompts/04_packaging.md` | `raw/04_packaging.json` | `packaging.json` |
| S7 发布包 | （无 LLM Prompt，程序生成） | — | `publish/checklist.json`（+ `feedback.csv` 回填） |

`check` 的第一步就是把原文写进 `raw/`，然后才校验；所以「校验不过」不会丢掉模型输出。

S5 在新剧里不单独跑：运镜 / 转场 / 音效落点由 S3 的导演字段直接算出来，`annotate` 只为没有这些字段的旧板子保留。

## style.json（剧级风格档）

S3 之前必须有。由 agent 读完 `script.txt` 提出，人在确认页点头后定稿；正片与封面海报共用同一句 `style_suffix`。没有这个文件，S3 与封面的 Prompt 都拼不出来。

| 字段 | 必填 | 内容 |
|---|---|---|
| `style_suffix` | ✅ | 一句英文，追加到出图提示词末尾。必须带年代锚（`present-day` / `1990s` / `1980s`…），以句号收尾；不许有 `{ }` 占位符，不许写 `no text` 这类尾巴（程序统一追加） |
| `place_era` | ✅ | 地点与年代——要能据此判断城市还是农村 |
| `color_mood` | ✅ | 色彩与情绪主轴 |
| `lights` | ✅ | `[{light_key, share}]`：`share` 合计 ≈1，至少 3 种光，暖调 ≤40%（2026-11-30 Phase A 从 60% 收紧） |
| `key_props` | ✅ | 本剧独有的 3–5 个道具 |
| `character_lock` | ✅ | `{角色: 英文锁定句}`，同一人全片一套，城乡形貌不许混搭 |
| `place_era_negative` | | 明确不许画的东西（城市剧写「不能画土砖房、炕、农村院子」） |
| `warm_share` | | 暖调占比声明，与 `lights` 推算值差 >5pp 会报 |
| `cover_scene` | | 封面那句英文场景描述 |
| `diff_vs_previous` | | 跟上一部剧的差异记录 |
| `series` | | 系列续集写前作剧名，相似度上限从 70% 放宽到 80%（人物不能换；2026-11-30 Phase A 从 75%/85% 收紧） |

`light_key` 只有七种：`cool_daylight` / `neutral_daylight` / `warm_afternoon` / `dusk_amber` / `warm_lamp` / `night_blue` / `flat_grey`。

与全部历史剧（workspace 下所有 `style.json`，按 mtime 排序）词袋 Jaccard > 70% 报 `STYLE_TOO_SIMILAR`——这是「每部剧风格都一样」的硬闸；另有一道多维检查（地方/光/人物/道具 4 项至少换 3 项），任一不通过都拦。系列续集上限放宽到 80%。空模板 `run.bat style <剧> --template`，校验 `run.bat style <剧> --check`，确认页 `run.bat style <剧>`。

## state.json

```json
{
  "polish":    {"status": "done", "chars": 14700, "mode": "original", "issues": []},
  "voice":     {"status": "done", "mode": "indextts", "duration_s": 3274.5, "srt": {}},
  "shots":     {"status": "done", "count": 59, "timing_mode": "situation", "duration_s": 3274.5},
  "annotate":  {"status": "done", "count": 59, "source": "director", "climax_ids": []},
  "images":    {"status": "done", "ok": 59, "failed": 0, "spent_cny": 0.59},
  "draft":     {"status": "done", "draft_name": "...", "segments": 557, "net_s": 3274.5},
  "packaging": {"status": "done", "main": "...", "picked": 2},
  "publish": {"status": "done", "checks_passed": 7}
}
```

`status` 只有五种：`pending` / `in_progress` / `done` / `failed` / `waiting_user_pick`。**只写 `status`**，不并存 `done` 布尔——没有 GUI，读者只有 `silver_radio` 自己，双写迟早漂移。认不出的记录（旧格式）一律当 `pending`。

`pending` 不一定是「没跑过」，也可能是「跑过但下游失效了」——例如配音时长变了，`shots` / `draft` 会被退回 `pending`，`reason` 里写着原因。

## feedback.csv（第 7 天数据回填表）

`workspace/<剧>/publish/feedback.csv`，表头：
`drama, video_id, publish_date, day, views, impressions, ctr_pct,
avg_view_duration_s, avg_view_pct, watch_hours, new_subs, note, recorded_at`。

记数：`run.bat publish <剧> --feedback --views 250 --ctr 5.2 --avd 6:47`
（`--avd` 接受 `M:SS` 或秒数；默认记第 7 天，`--day` 可改）。
只追加、不改旧行；同一天重复记以 `recorded_at` 最新那行为准。
下一期包装 Prompt 的「往期真实数据」一段读各剧最新一行第 7 天数据；
没有回填过的剧写明没有数据，不编数。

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

三层，下层盖上层（`config/def_config.json` ← `config/brands/<品牌>.json` ← `workspace/<剧>/user_config.json`）。剧级只存覆盖项，所以改系统级对所有剧立刻生效。

机器级键（只写系统级，不写进剧级目录）：`image.api_key` / `image.base_url` / `image.model` / `image.size` / `image.concurrency`、`jianying.*`、`ffmpeg.exe` / `ffmpeg.probe`。其余键都写剧级。

剧级必填两项：`brand`（品牌档名）与 `shots.profile`（题材档名）。缺任何一个，`load_raw` / `require_profile` 直接报错并列可选清单。

`run.bat config <剧>` 打印合并后的生效配置（密钥脱敏）。
