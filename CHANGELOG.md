# CHANGELOG

## v2.3 — Phase B：发布包、数据回填、画面复核、程序合成封面（2026-12-03）

目标：Phase A 修的是「别被判低质」，这一期修的是「让流水线越做越聪明、
让发布有检查、让封面不再靠模型画字」。只做下面 4 项（B1–B4 对应关系见各节），
**声音/音效（审计 Phase C 的 C1）本次明确不做**——`edit.sfx`、`bgm`、
`atmosphere`、`srt.py` 音量相关代码与配置一行未动。

分支 `phase-b-20261203`。

### B1 开头结构进改写模板（`01_polish.md`，暂行）

- `app/prompts/01_polish.md`：在「钩子之后不许报幕」之后新增一节
  「前 60 秒必须就是冲突本身（2026-12-03，暂行）」：
  第一句话就得是冲突本身，不许用「今天這個故事，要從三年前說起」这类
  慢热铺垫开场；承诺可以有，但不超过 1 分钟、不能推迟冲突；背景只能放在
  第一场冲突之后，分段讲，每段只回答「这个人为什么非这样不可」；
  自查方法：把前 60 秒单独读一遍，不知道剧情的人能不能说出这条要吵什么。
- 数据依据（写在模板注释里）：再婚那条留存曲线前 1 分钟从 ~100% 跌到 ~35%，
  65% 的人在冲突出现之前就走了；熬过第 1 分钟的人后面是平的。
  注意：模板原来已经禁报幕（2026-11-19），再婚那条的开场白本身就是模板
  禁掉的写法——那条稿子是人工直接写的，没走 `polish --rewrite`，所以
  模板的规矩没拦住它。本节补的是「60 秒内必须见冲突」这条时间线。
- **暂行**：本节按第 4 条细纲修订版（`outline-04 v2`）先试，等第 4 条
  第 7 天平均观看出来再定：有改善就留，没有改善就改回「钩子三句内」旧口径。
  模板里和这里都写明了这一句。

### B2 S7 发布包 + 数据回填（新增 `app/silver_radio/publish.py`）

- 新增 `app/silver_radio/publish.py`：`run()` 在 `workspace/<剧>/publish/`
  生成发布包——`发布文案.txt`（`content/发布文案.txt` 原样 + 末尾统一追加
  的三句声明）、`缩略图.png`（`cover.png` 的复制）、`checklist.json` /
  `checklist.md`（发布前检查清单）、`feedback.csv`（第 7 天数据回填表，
  不存在时只建表头，不写假数据）。
- 声明由 publish 统一追加，清单校验的是发布包里的最终文本：
  AI 生成声明、虚构声明每次都有；财产/健康免责只在文稿出现房子/过户/
  遗嘱/保健品/体检等词时追加并硬性要求。
- 检查清单硬拦项：声明、章节 ≥3 条且都有时间码、`voice.srt` 存在且非空、
  缩略图 2560×1440、底行大标题 6–9 字。任一硬拦项失败：先把清单文件写出来，
  再报错、这一站算失败。标题长度只记 warn 不拦（与 `finalize()` 口径一致）。
- `record_feedback()` / `read_feedback()` / `past_feedback()`：
  `publish --feedback` 往回填表追加一行第 N 天数据（默认第 7 天）；
  只追加、不改旧行；同一天重复记以 `recorded_at` 最新那行为准。
- `app/silver_radio/flow.py`：`publish` 这一站现在真的跑了。`_run_one()` 里
  `from . import publish` 的 `ImportError` 分支（P1-1 没实现时抛
  `RuntimeError` 的那一段）已删掉；`_has_publish()` 仍在，只当安全兜底。
  `flow` 跑到 publish 不再安静跳过。
- `app/silver_radio/project.py`：`Project.__init__` 增加
  `self.publish = self.root / "publish"`（与 `self.content` 同一模式；
  目录由 `publish.run()` 按需创建，`init()` 不预建）。
- `app/silver_radio/cli.py`：`publish` 子命令新增 `--package`（生成发布包
  再冻结；不带它时行为不变，仍只是上线冻结标记）；新增 `feedback` 子命令
  （`feedback <剧> --views N [--ctr X] [--avd 6:47|407] [--day 7] …`，
  `--avd` 接受 `M:SS` 或秒数）。
- `WORKFLOW.md`：工程目录加 `publish/` 一行；三态表加 S7 一行；
  `state.json` 示例加 `publish` 一行；新增 `feedback.csv` 一节（表头与记数方法）。
- `README.md`：S1–S6 阶段表下 publish 那行「上线标记 + 冻结，不是发布包」
  已过期，改成「S7 发布包（publish/）+ 上线冻结标记」。

### B3 出图后画面级复核（新增 `app/silver_radio/review.py`）

- 新增 `app/silver_radio/review.py`：`review_images()` 跑三项检查——
  剧内重复构图（本剧图片两两比 aHash）、跨剧重复图片（vs 工作区其它剧
  `images/*.png` 的 aHash）、正脸检测。汉明距离 ≤
  `image.review.ahash_max_distance`（默认 5/64 位）算重复。
- **不静默加硬依赖**：哈希只用 Pillow（`image` 可选依赖，出图本来就需要；
  没有 Pillow 时哈希检查跳过并记 warn）；正脸检测只用 OpenCV（新增可选依赖
  `face = ["opencv-python>=4.8"]`，见 `pyproject.toml`；没装时这一项跳过
  并记 warn，不拦出图）。`cv2` / `imagehash` / `numpy` 之前全仓库零引用，
  这次也只引入了 `cv2` 这一处可选引用。
- `app/silver_radio/images.py`：`run()` 在出图全部落盘后、记 state 之前，
  自动跑一次复核（`review=True`，CLI `images --no-review` 可关；`dry-run`
  不跑）。违规的镜删图重出一次（走现成的 `regenerate_one()`）；重出后
  仍然违规的，进 `failed` 清单走正常失败流程，不无限循环。
  全部已有图时（`todo` 为空）不跑复核——想单独复核用新命令。
- `app/silver_radio/cli.py`：新增 `review` 子命令（`review <剧>`，只读复核，
  不改任何文件、不重出图）；`images` 子命令新增 `--no-review`。
- `app/config/def_config.json`：`image` 下新增 `review` 一节
  （`enabled` / `ahash_max_distance` / `face_check`，默认值 true / 5 / true）。

### B4 缩略图改成程序合成（默认），2–3 组封面文案

- `app/silver_radio/packaging.py`：
  - `cover_mode()` 默认模式 `poster` → `composite`（模型连字一起画
    变成旧模式，`--mode poster` 还能显式走它；`scene` 不变）。
    `_COVER_FILE` 增加 `"composite": "cover.png"`。
  - 新增 `compose_cover()`：Pillow 程序合成，画布 2560×1440，左 853px
    人物（取 `cover_scene.png` 中央裁切）、右 1707px 文字区（实色背景 +
    4px 白色分隔线），大字加粗加黑描边，底行最大、底行红底白字。
    字体解析顺序：`packaging.cover_font_path`（显式配置优先）→
    Windows `msjh.ttc` / `msyh.ttc` → Linux Noto Serif CJK Bold →
    找不到就报错并提示安装方法，**不把 Linux 字体路径写死成唯一选项**，
    也不静默回落到 Pillow 默认字体（默认字体画不出中文）。
    竖直度量用 `font.getbbox` 的偏移量（之前用 `textbbox` 高度裁掉底行
    的教训），字号从大往小试，直到整行放得进 1707px 减去边距。
  - `generate_cover()`：`composite` 模式先保证 `cover_scene.png` 存在
    （没有就按 picked 那组的 `scene_prompt` 出一张场景图），再合成；
    `poster` / `scene` 走原来的路。新增 `cover_set` 参数（选第几组封面文案）。
  - `finalize()`：接受 LLM 返回的 `covers` 数组（**2–3 组**，少于 2 组
    拒绝落盘）；旧的单 `cover` 对象仍接受，但只包成 1 组并记一条 issue
    （老剧重跑包装不受影响）。每组都按同一规则校验；`packaging.json`
    新增 `cover_sets`（全部组）+ `cover_set`（选中的组序号，默认 0），
    `cover` 仍保留为选中的那一组（向后兼容，老代码读它不受影响）。
  - **底行大标题 6–9 字改成硬校验**：`finalize()` 里超出就直接
    `raise ValueError`（以前只是记一条 issue）。顶行/中间行仍是
    4–16 字软区间（只记 issue）。`cover_main_max` 配置从 8 改成 9，
    与提示词里写的 6–9 对齐。
  - 新增 `_past_feedback()`：下一期的包装 Prompt 里除了往期标题去重，
    再加一段「往期真实数据」（各剧最新一行第 7 天观看 / CTR / 平均观看，
    读 `publish/feedback.csv`；没有回填过就写明「还没有数据」，不编数）。
    `build_prompt()` 增加 `{past_feedback}` 占位符替换。
  - 新增 `set_cover_set()`（与 `set_picked()` 同一模式）；`set_cover_text()`
    改字后同步回 `cover_sets` 里选中的那一组。
  - `export_content()`：缩略图生成从写死的 `mode="poster"` 改成走
    `cover_mode()` 默认（即 composite）。
- `app/prompts/04_packaging.md`：约束 3 改成「给 2–3 组封面文案
  （`covers` 数组），每组都是顶/中/底三行 + 一句英文场景」；底行 6–9 字
  写明是硬校验；输出格式的 `cover` 对象改成 `covers` 数组；场景一节
  加一句「主角必须站在画面左三分之一内（程序合成时左 853px 只裁这里）」；
  约束编号顺延，新增一条「往期真实数据 `{past_feedback}`」。
- `app/config/def_config.json`：`packaging.image.mode` 默认值
  `poster` → `composite`（说明同步改）；`cover_main_max` 8 → 9；
  新增 `packaging.cover_bg`（默认 `#54687A` 冷灰蓝）、
  `packaging.cover_main_bg`（默认 `#B03A2E`）、
  `packaging.cover_font_path`（默认空字串 = 自动解析，说明里写清解析顺序）。

### 破坏性 / 行为变化（升级前必读）

1. **publish 这一站现在真的跑了**：以前 `flow` 跑到 publish 安静跳过，
   现在会生成发布包并跑检查清单。清单硬拦项不过的剧，`flow` 会在这一站
   停下来（`failed`）。第一次跑大概率会挂在「章节没时间码 / 缺 voice.srt」上
   ——先把 S2–S6 跑完再跑 publish，或者 `--stop-before publish` 停在草稿。
2. **封面默认不再让模型画字**：`cover` / `packaging --image` /
   `content` 出图现在默认走 `composite` 程序合成，需要先有场景图
   （没有会自动出一张 `cover_scene.png`，要花一张图的钱）。
   老剧想沿用 poster 模式：显式 `--mode poster`。
3. **底行大标题 6–9 字是硬拦**：以前超过只记 issue，现在 `finalize()`
   直接拒绝落盘。旧包装结果不受影响（只在重跑落盘时生效）。
4. **封面文案要 2–3 组**：新跑包装时 LLM 只给 1 组会被拒绝落盘；
   旧的单 `cover` 对象仍能读、能出图，但会记一条 issue 提醒重跑。
5. **S4 出图后自动复核**：违规的镜会多花一张图的钱重出一次；
   重出后仍违规的进 `failed`，要人工改提示词或接受。不想跑复核：
   `images --no-review`。正脸检查只在装了 OpenCV 的机器上启用，
   没装不报错、只记 warn。
6. **回填表是手工记数**：`feedback.csv` 不会自动从 YouTube 拉数
   （没有 Analytics API 接入），第 7 天的数据要人跑一次
   `publish --feedback` 记进去；没记之前，下一期的包装 Prompt 里
   「往期真实数据」那一段会写明没有数据，不编数。

### 验收方法

- 只做编译与一致性检查，不运行流水线、不调 LLM、不出图、不花钱：
  - `python3 -m py_compile` 全部改动过的 `.py` 文件
    （新增 `publish.py`、`review.py`，改动 `flow.py`、`project.py`、
    `images.py`、`packaging.py`、`cli.py`）；
  - `python3 -c "json.load(...)"` 校验 `def_config.json`；
  - grep 确认：`cover_main_max` 为 9、`image.mode` 默认 `composite`、
    `853` / `1707` 分割、`publish` 阶段在 `flow.py` 里直调
    `publish.run`、`feedback.csv` 表头、`ahash_max_distance` 为 5、
    `cv2` 只在 `review.py` 里出现、`sfx` / `bgm` / `atmosphere` 无改动。
- 完整验收（在 Casey 的 Windows 机器上，跑 `run.bat flow` 前）：
  - `run.bat publish <剧> --package`：缺声明/章节/字幕/缩略图时应报错
    并写出 `publish/checklist.md`；补齐后通过，`publish/` 里有 5 个文件。
  - `run.bat publish <剧> --feedback --views 250 --ctr 5.2 --avd 6:47`：
    `publish/feedback.csv` 多一行；下一期 `run.bat packaging <剧>` 拼出的
    Prompt 里「往期真实数据」一段出现上一期的 250 / 5.2% / 6:47。
  - `run.bat images <剧>`：故意放一张与上一部剧相同的图进 `images/`，
    应被复核拦住、删图重出一张；`run.bat review <剧>` 只读复核不改文件。
  - `run.bat cover <剧> --mode composite`：出的 `cover.png` 是 2560×1440，
    左 853px 是人物、右 1707px 是文字，底行 6–9 字、红底白字；
    `--mode poster` 仍走老路。
  - `run.bat polish <剧>`：改写模板里新增的「前 60 秒冲突」一节在拼出的
    Prompt 里；第 4 条第 7 天平均观看出来后再定去留。

### 没做的事（明确留出）

- **声音/音效（C1）本次不做**：`edit.sfx`、`bgm`、`atmosphere` 相关
  代码与配置一行未动（Casey 2026-12-03 定）。
- **B4 收尾**（`annotate --clear` 接 CLI、`tts_speed` 废弃、
  `export_v2_docs` 产物落盘）不在本次范围，仍是待办。
- **YouTube 上传自动化、多剧并发**：不做（审计原结论不变）。
- **README.md 阶段表**：publish 那行已顺手改了一行（见 B2），其余不动。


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
