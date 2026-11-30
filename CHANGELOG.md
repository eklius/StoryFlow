# CHANGELOG

## v2.2 — Phase A：留存与风格差异化（2026-11-30）

目标：让成片不再像「一张图挂几十秒的 PPT」，也不再每部剧同一个视觉。
只改下面 6 项（A1–A6），未做 Phase B（S7 发布包 / 图片相似度 / 数据回填）
与 Phase C（音效、缩略图组、preflight v2）。分支 `phase-a-20261130`。

### A1 单镜时长收紧（`realist-elder-family` 85 秒 → 45 秒）

- `app/prompts/profiles/realist-elder-family.md`：`max_shot_s: 85` → `45`，
  `min_shot_s` 保持 30。`realist-contemporary.md` 保持 85 秒不变。
- `app/silver_radio/shots.py`：`finalize()` 与 `verify_board()` 里，超长镜
  （`duration_s > max_shot_s`）直接 `raise ValueError`（写明哪一镜、多少秒、
  上限多少），不再只 warn；`_shot_limits()` 的说明同步更新。
- `app/config/def_config.json`：`project` 说明写明 `shots_per_minute=4.0`
  （约 15 秒一图）是兜底口径，`situation` 切分以题材 profile 的
  `min/max_shot_s` 为准。
- 想放长镜：先改题材 profile 的 `max_shot_s`，不能靠提示蒙混过去。

### A2 暖调 / 光 / 景别从只 warn 改成硬拦

- `WARM_SHARE_MAX`：0.60 → 0.40，`app/silver_radio/shots.py` 与
  `app/silver_radio/style.py` 两处一致（分镜实测与风格意图同口径）。
- `app/silver_radio/shots.py`：`style_audit()` 拆成两部分——
  `style_audit_blocking()`（前四条判据：暖调占比、光调种类 <3、
  时段与光调打架、同景别连排 ≥4）与 `style_audit()`（硬拦结果 + 第 5、6 条
  软提示：近似重复分句、色温走势）。`finalize()` 里硬拦项直接 raise；
  `verify_board()` 里硬拦项进 `problems`，软提示仍进 `warnings`。
  `style.json` 意图层校验（`style.ensure_ok`）不变。

### A3 风格多维比对（不只比最新一部）

- `app/silver_radio/style.py`：新增 `previous_styles()`（全部历史
  `style.json`，按 mtime 排序）；`previous_style()` 改为取其第一项，
  仅供确认页展示；`too_similar()` 对全部历史逐个比，取最大相似度。
- 新增多维检查 `multidim_changed()` / `multidim_too_similar()`：
  地方（农村/城市归类）、光（主光与光调集合）、人物（`character_lock`
  角色名）、道具（`key_props` 重叠 ≤1 个算换），4 项里至少换 3 项才通过；
  `ensure_ok()` 里与词袋 Jaccard 检查并列，任一不通过都报
  `STYLE_TOO_SIMILAR`。
- 阈值：`SIMILAR_MAX` 0.75 → 0.70，`SIMILAR_MAX_SERIES` 0.85 → 0.80；
  `series` 语义不变（系列续集人物不能换，但光、地方、道具仍然该变）。

### A4 人物锁定句程序强制注入

- `app/silver_radio/shots.py`：新增 `_inject_character_lock()`，
  从 `style.json` 的 `character_lock` 取第一个角色的英文锁定句，
  拼成 `Character: <锁定句>.`，放在风格后缀之前；`build_shots()` 里
  `final_prompt` = `dalle_prompt` + 锁定句，`dalle_prompt` 原始值不动。
- 没有 `style.json` / `character_lock` 为空时直接 `raise ValueError`
  （不要只 warn）。dry-run 预演（没有真实 prompt）跳过注入。

### A5 `polish --original` 硬门槛

- `app/silver_radio/polish.py`：`finalize_original()` 要求文稿注明来源——
  `script.txt` 开头、归一化后的文稿或 `source.txt` 里必须有
  「来源：原创 / 改编 / 新闻 / 公共领域」（英文 `Source: original / adapted /
  news / public domain` 也认），没有就 `raise ValueError`。
- `app/silver_radio/dedup.py`：`cross_scan()` 命中 ≥60 字连续重合时，
  级别从 `warn` 改成 `block`；`finalize_original()` 收到 block 直接拒绝落盘，
  写明重合段位置与对方剧名。确认是系列共用的开场白/人物自我介绍时，
  可加 `--force` 显式放行并留痕。
- `dedup.scan()` 的改写路径阈值不变。

### A6 语速兜底删除，字幕行与 cue 对齐

- 删掉 `chars_per_second` 5.2 字/秒的旧兜底（`app/silver_radio/voice.py`
  两处、`app/silver_radio/shots.py` 的 `_duration_s()` 一处，
  以及 `app/config/def_config.json` 里的配置项，改为说明行）。
  没有实测语速的音色，`effective_speed()` / `speed_source()`（选了参考音频
  但 `voice_speed` 表里没有映射时）、时长估算都直接 `raise ValueError`，
  提示先跑语速实测（`voices_speed.json`）。
- `subtitle_max_chars`：16 → 14，与 `cue_max_chars=14` 对齐
  （`app/config/def_config.json`，说明里写明两者已对齐）。

### 破坏性变化（升级前必读）

1. **旧剧 / 未测语速的音色会报错**：老剧用的小帅、月华等没有
   `voice_speed` 映射、或参考音频目录没有 `voices_speed.json` 实测值时，
   S2/S3 的时长估算现在直接报错，不再用 5.2 字/秒蒙过去。先跑语速实测，
   再跑流水线。
2. **旧稿可能过不了新硬拦**：暖调 >40%、同景别连排 ≥4、单镜 >45 秒、
   跨剧 ≥60 字重合、无来源声明的原创稿，现在都会在 `finalize` / `verify`
   被拦住。旧剧重跑前先改 style / 分镜 / 稿件，或加 `--force` 显式放行
   （仅 `polish --original` 的来源与重合两项支持 `--force`）。
3. **风格阈值收紧**：与历史任一部剧相似度 >70%（系列续集 >80%），
   或地方/光/人物/道具 4 项换了 <3 项，都会报 `STYLE_TOO_SIMILAR`。

### 文档

- `WORKFLOW.md`：暖调上限 60% → 40%，风格阈值 75%/85% → 70%/80%，
  相似度比对范围改成全部历史 + 多维检查。
- `README.md`：没有与本次改动直接相关的数字，未改。

### 验收方法

- 只做编译与一致性检查，不运行流水线、不调 LLM、不出图、不花钱：
  - `python3 -m py_compile` 全部 5 个改动过的 `.py` 文件（通过）；
  - `python3 -c "json.load(...)"` 校验 `def_config.json`（通过）；
  - grep 确认 `WARM_SHARE_MAX=0.40`（两处）、`SIMILAR_MAX=0.70` /
    `SIMILAR_MAX_SERIES=0.80`、`max_shot_s: 45`（仅银发主线）、
    `subtitle_max_chars: 14` 与 `cue_max_chars=14` 对齐、
    `chars_per_second` 5.2 兜底无残留（只剩注释/说明里提到的旧值）。
- 完整验收（在 Casey 的 Windows 机器上，跑 `run.bat flow` 前）：
  - `run.bat style <新剧> --check`：与任一旧剧相似度 >70% 或多维换了 <3 项
    应被拦；改风格后通过。
  - `run.bat shots <剧> finalize`：单镜 >45 秒、暖调 >40%、同景别连排 ≥4
    应报错；改分镜后通过。
  - `run.bat polish <剧> --original`：无来源声明、或与别剧 ≥60 字重合
    应被拦；补来源 / 改措辞后通过。
  - `run.bat voice <剧> --dry-run`：音色无实测语速时应报错；补实测后通过。

## v2.1（2026-11-30，之前）

三层配置 + 风格 + 状态机 + flow 协调器（P0-1..P0-10），见 Git 历史。
