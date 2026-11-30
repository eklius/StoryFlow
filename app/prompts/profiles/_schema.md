# 分镜 profile 参数表（`prompts/profiles/`）

> 状态：2026-11-22 落地。**程序已读取本目录**（`silver_radio/shot_profile.py`）。
> 启用方式：`workspace/<剧>/user_config.json` 里写 `"shots": {"profile": "<名>"}`；
> 不写这个键 = 走老路径 `prompts/02_shots.md`，行为与改造前完全一致（opt-in）。
> 一个 profile = 一部剧的“视觉与切分口径”，20–40 行，不含任何契约规则（那些在 `02_shots.base.md`）。
> 新增题材的判断顺序：**先看能不能改现成 profile 的 1–2 个值 → 不能才新建文件**。

## 参数一览

| 键 | 类型 | 取值 / 范围 | 谁读 | 缺失时 |
|---|---|---|---|---|
| `name` | str | 文件名同名，如 `realist-contemporary` | 程序（状态记录 `shots.profile`） | 报错 |
| `label` | str | 人看的中文名 | 文档/日志 | 用 `name` |
| `style_suffix` | str | 一段英文，逐条追加到 `dalle_prompt` 末尾 | `shots.finalize`（替代 `image.required_suffix`） | 用 `image.required_suffix`（老行为） |
| `category_mix` | dict | `{prop: .30, environment: .50, character_back: .20}`，三者相加 ≈ 1（±0.02） | `_category_targets()`（替代 `shots.py:56` 常量） | 30/50/20 |
| `category_semantics` | str | 三类各一句“这类拍什么”，注入 base §3 | 拼 Prompt | 用现役举例（信件/大院/背影） |
| `cut_granularity` | enum | `timeline` / `situation` | 拼 Prompt（§2 分叉）+ `finalize`（校验分支） | `timeline` |
| `shot_range` | [int,int] | 仅 `situation` 用，如 `[62,78]` | `finalize`（替代 `total_shots == n`） | `timeline` 时忽略 |
| `min_shot_s` | float? | 单镜下限（秒），如 `45` | `_situation_plan` / `verify_board` 的短镜提示 | 用 `shots.MIN_SHOT_S`（15） |
| `max_shot_s` | float? | 单镜上限（秒），如 `90` | `_situation_plan` / `verify_board` 的长镜提示 | 用 `shots.MAX_SHOT_S`（90） |
| `era_forbidden` | list[str] | 该年代不可能出现的物件/用语，程序做**反向扫描**（§3.3） | `shots.finalize` 警告 + 拼 Prompt 正向替代说法 | 空 = 不查 |
| `visual_ref` | str | 影像参照，如“贾樟柯《山河故人》式的克制与冷” | 拼 Prompt（§0 角色句） | 空 = 不写 |
| `anchor_table` | enum | `hard` / `soft` / `none` | 拼 Prompt（§0 `{anchor_block}`） | `soft` |
| `director_mode` | enum | `llm` / `local` | `finalize`（缺字段时是否自动补） | `llm` |
| `motion_mix` | dict? | 可选覆盖 base §7 的运镜比例 | 拼 Prompt | 用 base 现值 |
| `batch_size` | int | 不写在 profile 里，写配置 `shots.batch_size`：每批镜数，0 = 不分批 | `build_prompt`（分批协议） | 0 |

## 校验规则（写进代码时的硬约束）

1. `style_suffix` 必须是**一条完整英文从句**（以 `.` 结尾），不许含 `{` `}`；不许写防乱码/防文字那类收尾句
   （由 base 统一追加）。胶片品牌只允许已经实测过的（目前仅 Kodak Gold 200），新品牌要先小批试出图再写进来。
2. `category_mix` 三项相加在 `[0.98, 1.02]`，每项 `>= 0.05`；`prop + character_back` 不得同时为 0（否则没人/没物，只剩空镜）。
3. `cut_granularity = situation` 时 `shot_range` 必填，且 `shot_range[1] <= 2 * shot_range[0]`（防“60–300”这种等于没限）。
   ⚠️ `shot_range` 是**绝对镜数**，等于把这份 profile 的适用范围钉在某个篇幅上。写之前先算：
   `镜数 ≈ 分钟数 × 实测密度`（当代现实题材实测 **0.84 镜/分**，所以 `[62, 92]` ≈ 74–110 分钟）。
   以后做更长/更短的剧，改的是这一行，不是让模型把两个情境并成一镜去凑区间。
   合格切点共**四类**：空间转移 / 物证聚焦 / 心理停顿 / **新主体登场**（切点落在首次点名该主体那一句）。
3.1 `min_shot_s` / `max_shot_s` 只在写的时候生效，取值 `[2, 300]` 秒且 `max > min`。它们**不改时间轴**，
   只决定「多短算碎、多长算 PPT」这两条提示的门槛——`situation` 板的时长由字幕 cue 决定，程序不裁。
4. profile 里**不许**出现 JSON schema、字段枚举、审核表、crop 方位表——这些属于契约层，重复写在 profile 里就会漂。
5. 同一个 profile 被哪几部剧用过，记在 `state.json` 的 `shots.profile`（只记名字，便于回溯“这版用的是哪套口径”）。

## 现有三个 profile 的来历

| profile | 从哪来 | 说明 |
|---|---|---|
| `era-1980s` | 现役 `prompts/02_shots.md` 的隐含设定 | 80 年代年代戏 / 民间奇案向，30/50/20，`timeline` 切分 |
| `realist-contemporary` | 65 镜实测稿 | 当代北方工业城市、冷灰低饱和，POV40/背影40/微距20，`situation` 切分 |
| `realist-elder-family` | 2026-11-23 为银发赛道新建（首个用户 `11_十年账`） | 养老家庭，**风格串只写光与色不写地点**（避免「工业城市」污染农村场景），切分与比例沿用上一个；`shot_range [33, 62]` 按含第 4 类切点的新密度定标 |

---

## 剧级风格串 `style.json`（v2 新增，2026-11-30）

上面讲的 `style_suffix` 是**题材档**的口径，一份 profile 被多部剧共用 → 那些剧的出图
提示词末尾逐字相同。用户 2026-11-30 定案「风格按文稿背景走，每部剧都不一样」，
落地办法是在剧级加一份 `workspace/<剧>/style.json`。

**取值优先级（只取一个，不叠加）**：

    ① 剧级 workspace/<剧>/style.json 的 style_suffix   ← v2 新剧走这条
    ② 本文件（profile）的 style_suffix                  ← 兜底
    ③ image.required_suffix                             ← 只服务 v1 老工程（写死 1980s）

代码在 `silver_radio/style.py`，日志会打印 `style.source = project|profile|legacy`。

**`style.json` 六个必填位**（`run.bat style <剧> --check` 会逐条校验）：

| 键 | 类型 | 要求 |
|---|---|---|
| `place_era` | str | 地方 + 年代，写实物不写抽象词。按**文稿**判，判不出按当代城市 |
| `place_era_negative` | str | 不能出现什么（反查用），如「不能画土砖房、炕、农村院子」 |
| `lights` | list | 3–4 种 `{light_key, share}`，`light_key` 只能取 `shots.LIGHT_KEYS` 那七个；share 合计 ≈1；暖调合计 ≤60% |
| `color_mood` | str | 颜色 + 情绪，一句话 |
| `character_lock` | dict | `{角色: 英文锁定句}`，年龄 + 国别/地区 + 城乡 + 肤色皱纹 + 发型 + 衣着 + 配饰 + three-quarter profile |
| `key_props` | list | 本剧独有的 3–5 个道具 |
| `style_suffix` | str | **一条完整英文从句，`.` 结尾，无 `{}`，无防文字句，必须带年代锚**（present-day / 1990s / 1980s） |

可选：`cover_scene`（封面场景一句话）、`series`（系列续集写前作剧名，相似度上限从
75% 放宽到 85%）、`diff_vs_previous.changed`（换了哪几项，给确认页用）。

**硬闸**：本剧 `style_suffix` 与 workspace 里上一部剧的词袋 Jaccard **> 75%** 直接报
`STYLE_TOO_SIMILAR`，S3 拒绝开跑。改法只有一条——真的换地方/年代/季节/光位/色温/
材质/构图密度里的三项以上。

**注意 `prompts/00_style.md` 不是这个**：那份是**文风样例**（洗稿语感），与画面风格串无关，
不要往里写画面描述。
