"""简体 → 台湾正体（只转字形，不换用语），只服务**字幕显示层**。

为什么不改 script.txt：配音 TTS 读的是它，S2 的 `align_to_script` 还要拿它跟
剪映导出的 srt 逐字校验。源头一动，读音和校验一起坏。所以转换只发生在
`shots.build_all_subtitle_lines` 切行之前，script.txt 一个字都不碰——台湾观众
听到的仍是原来那条配音，只是屏幕上的字换成了台湾正体。

为什么用 s2tw 而不是 s2t / s2twp（2026-11-14 拿本片 7048 字实测）：

  · s2t   输出「裏」81 处、「着」68 处，外加「爲」「纔」「羣」「衆」「牀」
          「峯」25 处 —— 那是古籍/香港字形，台湾读者一眼看出不对；
          与 s2tw 差 197 处。
  · s2twp 会顺手把大陆用语换成台湾用语，**长度会变**。实测「挂断」被换成
          「結束通話」（2→4 字），而字幕的 16 字上限、每条时长、剪映
          `styles[].range` 全是按字数算的，一变长就得整套重排。用户要的是
          「字形正确、用语跟配音对得上」，所以只取 s2tw。
  · s2tw  一简多繁判断实测是准的：发麻→發麻（不是髮）、只身→隻身、
          干净→乾淨、干尸→乾屍、反复→反覆、余下→餘下、几盏→幾盞。
          转换幂等（结果再转一遍不再变）。

s2tw 仍有几处过度复古的写法，用 `_fix_overrides` 改回现代通行写法。这张表
刻意只收「确实算错」的；拿不准的（「鬨笑」「一臺」这类教育部标准写法）保留
原样，交给人工校对清单判断。

依赖 `opencc-python-reimplemented`（pyproject 的 `zh` 附加依赖）。没装不报错：
`resolve()` 返回 `zh-Hans` + 一条提示，上游把提示挂进字幕 stats，绝不静默
假装转过。
"""
from __future__ import annotations

from functools import lru_cache

VARIANT_HANS = "zh-Hans"
VARIANT_TW = "zh-Hant-TW"

#: 配置里写什么都认，统一归一化成上面两个值。空值 = 不转（向后兼容老配置）。
_ALIASES = {
    "": VARIANT_HANS,
    "zh-hans": VARIANT_HANS, "hans": VARIANT_HANS, "s": VARIANT_HANS,
    "simplified": VARIANT_HANS, "简体": VARIANT_HANS, "简": VARIANT_HANS,
    "zh-hant": VARIANT_TW, "zh-hant-tw": VARIANT_TW, "hant": VARIANT_TW,
    "tw": VARIANT_TW, "traditional": VARIANT_TW, "繁体": VARIANT_TW, "繁": VARIANT_TW,
}

#: 「慾」在台湾正体里是名词（慾望/情慾），s2tw 会把作动词/副词的「欲」也一并
#: 转成「慾」（实测「欲施暴」→「慾施暴」）。这些固定搭配要保下来，其余改回「欲」。
_YU_NOUNS = ("慾望", "慾念", "情慾", "性慾", "食慾", "私慾", "色慾", "物慾", "禁慾")

#: 私用区占位符，OpenCC 不碰这个区段。
_PH = "\ue000"


class ZhConvUnavailable(RuntimeError):
    """没装 opencc。上游捕到后退回简体，并把理由写进字幕 stats。"""


def normalize_variant(raw) -> str:
    """配置值 → `zh-Hans` / `zh-Hant-TW`。认不出就抛 ValueError。"""
    key = str(raw or "").strip().lower().replace("_", "-")
    if key in _ALIASES:
        return _ALIASES[key]
    raise ValueError(f"subtitle_variant 认不出来：{raw!r}（只支持 zh-Hans / zh-Hant-TW）")


def available() -> bool:
    """opencc 装了没。状态行可以用它提示补装。"""
    try:
        import opencc  # noqa: F401
    except ImportError:
        return False
    return True


@lru_cache(maxsize=1)
def _converter():
    try:
        import opencc
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise ZhConvUnavailable(
            "缺 opencc：py -m pip install opencc-python-reimplemented") from exc
    return opencc.OpenCC("s2tw")


def _fix_overrides(text: str) -> str:
    """s2tw 的过度复古写法改回现代通行写法。

    · 孃→娘：台湾现代一律写「娘」，「孃」是旧规范的异体（实测「娘儿两个」→
      「孃兒兩個」、「亲娘」→「親孃」）。
    · 衚衕→胡同：台湾《国语辞典》两收，现代写作「胡同」。
    · 慾→欲：只保留名词搭配（见 `_YU_NOUNS`），作动词的「欲」改回来。
    """
    for i, word in enumerate(_YU_NOUNS):
        text = text.replace(word, f"{_PH}{i}{_PH}")
    text = text.replace("孃", "娘").replace("衚衕", "胡同").replace("慾", "欲")
    for i, word in enumerate(_YU_NOUNS):
        text = text.replace(f"{_PH}{i}{_PH}", word)
    return text


def convert(text: str, variant: str = VARIANT_TW) -> str:
    """转一段文本。`zh-Hans` 原样返回；缺 opencc 抛 ZhConvUnavailable。"""
    if not text:
        return text
    if normalize_variant(variant) == VARIANT_HANS:
        return text
    return _fix_overrides(_converter().convert(text))


def resolve(raw) -> tuple[str, str]:
    """配置值 → (实际使用的 variant, 提示语)。提示语为空表示一切正常。

    这条路径是给上游「不因为没装包就崩」用的：配置写了繁体但环境里没有
    opencc 时，退回简体并带一句能直接抄去执行的补装命令。
    """
    try:
        variant = normalize_variant(raw)
    except ValueError as exc:
        return VARIANT_HANS, str(exc)
    if variant == VARIANT_TW and not available():
        return VARIANT_HANS, (
            "字幕要繁体但缺 opencc，本次仍出简体："
            "py -m pip install opencc-python-reimplemented")
    return variant, ""
