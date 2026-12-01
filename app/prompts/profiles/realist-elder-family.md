# profile: realist-elder-family

> 状态：可用（2026-11-23 落地）。第一个用户是 `workspace/11_十年账`（银发赛道第 2 篇）。
> 用于「银发养老 / 家庭与子女 / 带孙与房产 / 城乡之间」这一类：第一人称、62–72 岁主角、
> 一个能恨的至亲反派、落点一句话。
> 与 `realist-contemporary` 的差别**只在视觉取向**：切分口径、三类比例、镜长门限都沿用它。

```yaml
name: realist-elder-family
label: 银发养老家庭（通透柔和 · 情境切分 · 人物视角为主）
style_suffix: ", a restrained Chinese realist documentary photograph, soft natural daylight, muted low-saturation palette with warm skin tones, unhurried domestic atmosphere, shallow depth of field, quiet and unsentimental mood."
category_mix: {prop: 0.20, environment: 0.40, character_back: 0.40}
cut_granularity: situation
shot_range: [33, 62]
min_shot_s: 30
max_shot_s: 45
visual_ref: "是枝裕和《步履不停》的室内自然光、李沧东《诗》对老年面孔与手部的凝视；克制、不煽情，把情绪压在日常物件上"
anchor_table: hard
director_mode: llm
era_forbidden: 民国 大集体 公社 生产队 粮票 布票 大哥大 BP机 录像厅
```

## category_semantics

- `prop` 手部与物证微距：老年斑的手翻账本、铅笔在横线上写一笔、钥匙压进门框下的砖头、洗碗池里泡着的碗。情绪全压在这些东西上。
- `environment` POV 主观视角的家与院：六楼阳台望下去的空车位、厨房白瓷砖上的水汽、老家院子的水泥地和晒着的玉米、土炕的席子。让观众站在她的位置上看。
- `character_back` 背影 / 过肩：花白短发、微驼的背、坐在沙发边缘只占一角、独自在阳台站着。表现「在这个家里是外人」。

## 为什么和 realist-contemporary 分开（2026-11-23）

原来的 `realist-contemporary` 是从《楼下的车》提炼的，风格串里带 `overcast northern industrial city` 与 `35mm film grain`。那是拆迁 / 老工人家属院题材的正确取向，但用在养老家庭题材上有两个具体问题：

1. **地点词会真的画进画面**。该剧实测第 2 镜背景就是红砖厂房墙 + 冒烟的烟囱。《十年账》一篇里农村空间词频 49 次（地 15 / 院子 4 / 村 8 / 灶 5 / 炕 6 / 六亩 2 / 老家 9），城市 71 次——每张图都挂「工业城市」，老家的院子、灶台、玉米地会被厂房污染。
2. **颗粒在竖屏小屏上是负资产**。720p 压缩后 35mm 颗粒容易变噪点，老年皮肤更糙，而银发受众基本都在手机上看。

所以本 profile 的 `style_suffix` **只描述光与色，不描述地点**：地点由每一镜的 `dalle_prompt` 自己写清楚（这一镜在楼里还是在地里）。这是有意为之，不是漏写——风格串是逐条追加到全片每一条末尾的，它出现的地点词会被无差别套到城乡两种场景上。

## anchor_table: hard（本 profile 必须给）

养老题材跨「城里儿子家 / 老家院子 / 地里」三个空间反复出现同一批人，且时间跨度常有几年（带孙十年，孙子从襁褓到十岁）。不给定锚点表必然「每镜一张脸」「院子每镜换一种墙」。

剧级锚点表放 `workspace/<剧>/prompts/anchors.md`（**单剧内容，不进本文件**）。有它，程序直接注入并逐字要求照用；没有它，`_anchor_block()` 只能退化成「让模型自己在心里定死」，一致性靠自觉。

> 实测教训（《十年账》）：S3 第一次预演时该剧没有 `anchors.md`，`02_shots.md` 里只有「**给了人物锚点表的，一律按表里的写法**」这一句指向不存在的表。

## 备注

- `shot_range: [33, 62]`：下限按旧口径 0.84 镜/分 × 38 分钟 ≈ 32；上限按**加了第 4 类切点后的实测密度 1.10 镜/分** × 56 分钟 ≈ 62。银发剧矩阵的篇幅硬约束是 34–56 分钟，所以本区间对应约 **30–67 分钟**（旧口径）或 **30–63 分钟**（新口径），两头都留了余量。剧可以按实际时长在 `user_config.json` 的 `shots.shot_range` 覆盖，**不要为了凑区间把两个情境并成一镜**。
  > 为什么上限是 62 而不是 56：`realist-contemporary` 的经验是，加了「新主体登场」切点后，《楼下的车》65 镜会长到 76–85 镜（密度 0.98–1.10）。按 56 分钟算就是 55–62 镜，定 56 会把合规的板判废。
- `min_shot_s: 30` / `max_shot_s: 45`（2026-11-30 Phase A 收紧，原上限 85）：低于 30 秒是把一句话切碎，高于 45 秒一张图挂太久会明显「PPT 感」，直接杀留存。单镜超过 45 秒在 `finalize` / `verify_board` 直接报错，不只提示；想放长镜必须先改本行的 `max_shot_s`，不能靠提示蒙混过去。
- `era_forbidden` 里保留「公社」：本片有正当的回忆引子，命中只 warning 不拦。
- 强记忆点清单（每篇那 8–10 张情绪骨架）属于单部剧内容，留在该剧 `prompts/` 里，不进本文件。
