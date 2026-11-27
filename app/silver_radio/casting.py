"""人物考据：城里的老人和农村的老人，是两套完全不同的视觉形象。

**为什么单独一个模块**：包装提示词（`04_packaging.md`）和分镜提示词
（`02_shots.base.md`）都要这段，两个模板各抄一份必然漂移——改了一处忘了另一处，
下次出图又变回老样子。词表只在这里改一处，两处 Prompt 同步变。

**起因**（用户 2026-11-27）：「城里的老头老太太 和农村的老头老太太，不一样」。
实测：不给明确特征时，模型对「Chinese elderly」的默认先验是**农村苦相**——
黝黑深皱的脸、大花棉袄、黑布鞋、驼背。城市主角照这个画出来就是「农民进城」，
放进北京老楼的厨房里怎么看都不对（《老伴走后》实拍就是这个问题）。
"""

from __future__ import annotations

CASTING_BLOCK = """### 先定人：城里的老人和农村的老人，不是一种长相

不给特征时，模型对「中国老人」的默认先验是**农村苦相**：黝黑深皱的脸、大花棉袄、黑布鞋、驼背。
城市主角照这个画，就成了「农民进城」。所以**先判类型，再逐项写死，两类不许混搭**。

**A. 城市老人**（小区、老楼、有退休金、跳广场舞、带孙子）

- 脸：肤色偏白、皮薄，有老年斑但**不黝黑**；皱纹细，眼神清醒，气色不差，不是苦相。
- 手：手背薄、指节干净、指甲修过；不是指缝带泥的粗手。
- 发型：烫过的小卷短发或低盘发，鬓角露出染过的黑发长出的白根；男人是两侧推短的寸头。
- 衣着：**纯色**拉链羽绒服／棉服（藏青、深枣红、墨绿），里面带领衬衫或针织开衫；
  脖子上一条印花小丝巾；深色长裤有裤线；软底皮鞋或运动鞋；
  可能戴细金框老花镜、玉镯、金耳环。
- 体态：腰板直，坐沙发只坐前半，动作轻。
- 英文锚点：`paler thin skin with fine wrinkles and a few age spots, short permed grey-brown hair with white roots, a solid navy zip-up padded jacket over a collared shirt, a small printed silk scarf at the neck, dark trousers with a crease, soft leather shoes, thin gold-rimmed glasses`

**B. 农村老人**（村、院子、炕、种地、赶集）

- 脸：日晒成深褐，颧骨和鼻梁有晒斑，皱纹深长，脸颊有风吹的红血丝。
- 手：手掌厚、指节粗大、皮肤开裂，指甲缝里有洗不掉的泥。
- 发型：齐耳短发别在耳后夹一根黑发夹；或扎印花方巾在下巴打结；男人是花白平头。
- 衣着：**印花**棉袄（碎花、大花），手织毛衣起球，外面罩一件围裙；黑布鞋白底；
  裤脚常卷起来；肩上搭条毛巾。
- 体态：背微驼，起身要扶膝盖。
- 英文锚点：`sun-darkened leathery skin with deep-set wrinkles and weathered cheeks, a blunt short crop tucked behind the ears with a black bobby pin, a floral-print cotton padded jacket over a hand-knitted sweater, an apron, black cloth shoes with white soles`

**三条硬规矩**

1. **按文稿判类型**：小区／电梯／退休金／广场舞／老年大学／保姆／外卖＝城市；
   村／地／炕／赶集／种地／柴火＝农村。**判不出来按城市写**（频道主体是当代家庭故事）。
2. **两类不许混搭**：不许给农村老太穿拉链羽绒服配丝巾，也不许给城市老太画成大花袄加满脸风霜。
   混搭比画错更假——观众一眼看出「这不像我们楼里的人」。
3. **同一个人全片一套**：定了就写进锚点表逐字照抄，不许这一镜白净、下一镜黝黑。
"""
