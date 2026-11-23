# profile: realist-contemporary

> 状态：可用。按一次跑完 65 镜的实测稿整理。
> 该剧的 `user_config.json` 已配 `"shots": {"profile": "realist-contemporary", "batch_size": 25}`。
> 用于「当代现实题材 / 家庭与养老 / 小城拆迁 / 底层生计」这一类。
> 与 `era-1980s` 的差别不只是风格串：**切分口径、分层比例、一致性锚点都不同**。

```yaml
name: realist-contemporary
label: 当代现实主义（冷灰低饱和 · 情境切分 · 人物视角为主）
style_suffix: ", a restrained Chinese realist documentary photograph, cold desaturated palette, overcast northern industrial city, 35mm film grain, natural available light, shallow depth of field, quiet and unsentimental mood."
category_mix: {prop: 0.20, environment: 0.40, character_back: 0.40}
cut_granularity: situation
shot_range: [62, 92]
min_shot_s: 30
max_shot_s: 85
visual_ref: "贾樟柯《山河故人》、余华《活着》的影像质感：克制、冷、不煽情、把情绪压在物上"
anchor_table: hard
director_mode: llm
```

## category_semantics

- `prop` 手部与物证微距：老年斑的手递草纸、短铅笔在门框写字、钥匙插进铁皮门。承载情绪，最揪心。
- `environment` POV 主观视角的空镜：落灰的车、歪的红手印、冰冷的办事窗口、水泥墓台。让观众“成为”他。
- `character_back` 背影 / 过肩：后脑勺、花白稀发、旧棉袄、微驼的背、独自坐着的侧后影。表现“被时代抛下”。

> 映射依据：POV / Back_View / Macro 三类，按
> POV→`environment`、Back_View→`character_back`、Macro→`prop` 落到流水线的三个枚举值上
> （`_to_pipeline.py` 里就是这么映的，实得 prop12 / env28 / char25 = 18/43/38）。

## cut_granularity: situation（本 profile 的关键差异）

按「时空情境 + 情感物证」切，不按秒。合格切点有**四类**：空间转移、物证聚焦、心理停顿、
**新主体登场**（新人 / 新场所 / 新物件第一次成为画面焦点，切点落在首次点名它的那一句）。
每镜必须给 `locator`（该镜第一句原文的前 10–16 字，必须在全文里唯一）；`timecode_in`
可给可不给，只在 locator 不可用时当退路（±5 秒吸附）。

实测结果：65 镜 / 63–78 秒 / 平均 71.2 秒 / 文案覆盖 14,757 字不重不漏。
**这个镜数（65）是按情境定的，与 `shots_per_minute = 4.0`（77 分钟→309 镜）不是一套口径**，
所以本 profile 必须声明 `shot_range`，`finalize` 对它不能再用 `total_shots == n`。

区间按**实测分布**收紧到 `[62, 78]`（原来是 `[55, 75]`）：65 镜是实测值，55 意味着允许
切到比实测更碎 15%，而那 15% 全落在「一镜不到 60 秒」的碎段上。上限抬到 78 是给
真实边界一点余量——`_situation_plan` 的边界必须落在字幕 cue 上，模型给的情境点未必
正好 75 秒，硬拦会把本来合格的板判废。

**2026-11-22 上限放到 92**：`prompts/02_shots.base.md` §1.1 加了第 4 类切点「新主体登场」
（用户口径：一张图开头必须对准主体，警察来了就得有警察的图）。本剧 18 个关键主体里
**11 个第一次出场都落在某镜的 25–84% 处**（警察 34%、老马 44%、物业 44%、吴哥 84%），
按新规则这些都要各切一刀 → 65 镜会长到约 76–85 镜。上限 78 会把合规的板判废，所以
放到 92（仍是 50 秒上下/镜，不回到「一镜两分钟」）。下限保持 62：老板（65 镜）仍要能通过复核。

> **`shot_range` 是绝对镜数，等于把适用范围固定在这部剧的篇幅上。** 按本剧实测密度
> **0.84 镜/分**换算：62–92 镜 ≈ **74–110 分钟**。以后做更长的剧（比如 130 分钟），
> 镜数会到 ~110，`finalize` 会报「不在区间内」——那不是切错了，是这一行要按篇幅上调。
> 报错信息里会直接说这件事，别为了凑进区间把两个情境并成一镜（那正好破坏「开头对准主体」）。
> 下限同理：做 40 分钟的短剧要按比例下调到 ~34 镜。

`min_shot_s: 30` / `max_shot_s: 85` 是本题材的「不能更碎 / 不能更拖」门限：低于 30 秒
说明把一句话切成了一个镜头；高于 85 秒一张图要挂近一分半，观众会明显感到「这是 PPT」。
（45 秒那条下限已放开：主体登场切点会自然产生 30–45 秒的短镜，那不是切错了。）
两条都只出提示，不裁时间轴（时长由 cue 决定）。

## era_forbidden（当代题材的穿帮词，程序反向扫）

```
民国 大集体 公社 生产队 粮票 布票 大哥大 BP机 录像厅 搪瓷缸当日常器皿
```

> 当代题材的穿帮方向与年代戏相反：**混进旧时代物件**。同样只 warning 不拦。

## anchor_table: hard（本 profile 必须给）

77 分钟、65 镜，跨场景反复出现同一批人和物，不给锚点表必然“每镜一张脸”。
照搬实测稿的做法：人物 / 场景 / 关键物证各一段，每条一行，
`dalle_prompt` 里的相关描述必须与锚点表**逐字一致**。

## 备注

- 该 profile 的 `style_suffix` 明确不要 Kodak 暖调（“不要金色暖调，不要 Kodak Gold 的甜腻感”）。
- “不要写 NO text”这类否定句已按 base §5.2 统一处理：模型只写正向描述，收尾句由程序加。
- 本 profile 的强记忆点清单（那 10 张情绪骨架）属于**单部剧的内容**，不是 profile 参数，
  应该留在该剧自己的 `prompts/` 里，不进本文件。
