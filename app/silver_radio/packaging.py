"""包装（YouTube 标题 + 缩略图）：文稿 → 5 条标题 + 封面文案 + 出图 Prompt，再把图出出来。

**为什么不编进 S1–S6**：S1→S6 是一条严格的串行数据链（每步的输入就是上一步的产物），
而包装只旁挂在 `script.txt` 上——跟配音、分镜、出图、出片全都零耦合。改配音、重分镜、
重出图都不需要重做包装；反过来改了文稿就必须重做。所以它不占 S 编号，也不进主链顺序。
塞进 S3 分镜更不行：`02_shots.base.md` 已经是「总导演」模板，一次要出 N 镜 × 6 个字段，
再塞宣发内容会把模型注意力摊薄，也会让「导演」和「包装」两种角色打架。

**两处程序保证（本模块存在的理由）**：

1. **缩略图由程序合成，不由模型画字**（2026-12-03 Phase B 改，之前是程序拼
   提示词、模型画整张海报）。LLM 只给 2–3 组三行正体字
   （`cover_sets[].top/mid/main`）和一句英文场景（`cover_sets[].scene`），
   `compose_cover()` 用 Pillow 合成：左 853px 人物、右 1707px 文字区，
   大字加粗加黑描边，底行最大、红底白字。`poster` 旧模式（模型连字一起画）
   只在显式 `--mode poster` 时走。三行字或 scene 缺一项直接拒绝落盘——
   图上少一行，整个版式就塌了。
2. 所有标题与封面文案一律过 `zhconv.convert()` 转台湾正体。繁体是**程序保证**的，
   不靠提示词里写「请用繁体」然后指望模型听话。

**默认走「三态落盘」**：本模块只拼 Prompt、校验、落盘；模型那一趟由 agent 跑。
出图才花钱，所以单独一步（`generate_cover`），不在落盘时自动触发。
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from . import casting, llmstage, zhconv
from .config import PROMPTS_DIR, load_raw
from .net import ensure_png, image_generation
from .project import Project, write_if_changed

_CJK = re.compile(r"[\u4e00-\u9fff]")
_FENCE = re.compile(r"^```(?:json|JSON|markdown)?\s*|\s*```$", re.M)
#: 提示词里的「不要文字」否定词。poster 模式必须拆掉它，否则刚写的标题会被一起去掉。
_NO_TEXT = re.compile(
    r"(?i)\bno\s+(?:text|letters?|words?|chinese\s+characters?|characters?|"
    r"signage|numbers?|typography|caption)\b")
_NO_TEXT_GUARD = (", absolutely no text, no letters, no words, no Chinese characters, "
                  "no signage, no numbers anywhere in the image")

#: composite 与 poster 共用 cover.png（都是最终缩略图）；scene 只出场景图。
_COVER_FILE = {"poster": "cover.png", "scene": "cover_scene.png",
               "composite": "cover.png"}

#: 缩略图版式：**固定骨架，只有 4 个洞**（一句英文场景 + 三行正体中文）。
#:
#: 为什么不让 LLM 直接写整段英文提示词：实测它会自由发挥——有时忘掉右半留给字、
#: 有时把三行排成一段、有时把繁体字又写成简体，图上的字就糊了/错了。版式（默认左右
#: 50/50、可配 33/67，顶两行白字 + 底行金字、黑描边）是设计要求，不该每次交给模型重新决定。
#: 所以分工是：**LLM 只出「三行字 + 一句英文场景」，编排由这里拼。**
#: 要改版式（换配色、换行数、换位置）只改这一段；`set_cover_text` 改字后也走它重拼。
#: 海报基调（首句）。2026-11-23 改成可配：原来是硬编码的 horror（恐怖片）。
#: 2026-11-27 再把**默认值**从「1980s Chinese horror」换成中性写实：频道主体是
#: 家庭伦理故事，留 horror 会让每一本新书都被画成年代鬼片（用户原话「别老是拿
#: 农村的场景」）。灵异题材在自己的 `packaging.cover_prefix` 里显式写回 horror。
DEFAULT_POSTER_PREFIX = ("A restrained, award-winning cinematic Chinese realist drama "
                         "film poster, 16:9 widescreen composition.")

#: `compose_poster` 没收到风格串时的兜底句子（只在不给 style 参数的调用里用到）。
#: 正常路径一定传剧级 `style.json` 那一句——封面和正片必须是同一种光。
_DEFAULT_POSTER_STYLE = ("Clean contemporary digital cinematography, natural true-to-life "
                         "colour, soft directional daylight, fine film grain.")

#: 缩略图左右比例与字号。默认 50/50；剧级 `packaging.cover_layout`
#: 设成 "33/67" 时画面收进左三分之一、文字区占右三分之二，三行字同步放大。
#: 比例是用自然语言写进提示词的（图像模型对 "one-third / two-thirds" 比纯百分比稳），
#: 不是像素级裁切——所以这里只描述"哪边占多少、字要多大、主体怎么站"。
_COVER_LAYOUTS = {
    "50/50": {
        "left": "LEFT 50%",
        "right": "RIGHT 50%",
        "right_desc": "right half of the poster",
        "scene_hint": "",
        "size_hint": "",
        "line_size": "large, bold",
        "main_size": "massive, extra-large",
    },
    "33/67": {
        "left": "LEFT ONE-THIRD (33%)",
        "right": "RIGHT TWO-THIRDS (67%)",
        "right_desc": "right two-thirds of the poster",
        "scene_hint": (" The subject and key props must fill this narrow left panel, "
                       "standing in the left one-third close to the camera, cropped tight, "
                       "no wide empty space."),
        "size_hint": (" The black typography panel starts exactly one-third of the way across and "
                      "covers the whole right two-thirds; it must never overlap or cut into the "
                      "figures on the left. The three lines must span the entire right two-thirds "
                      "edge to edge, with oversized characters and maximum contrast; the lettering "
                      "is the dominant element of the whole poster and stays readable at thumbnail size."),
        "line_size": "very large, extra-bold",
        "main_size": "colossal, oversized, extra-bold",
    },
}

_POSTER_TEMPLATE = """{prefix}
COMPOSITION & VISUAL ({left}):
{scene}{scene_hint} {style} Cinematic depth of field, photorealistic 2K resolution, styling exactly as described above — nothing dated beyond what the style sentence allows.
TYPOGRAPHY & TEXT LAYOUT ({right}):
The {right_desc} is a dedicated, clean, deep black shadow background featuring a high-impact, professional graphic design typography layout. The traditional Chinese text is rendered in three distinct, sharp, perfectly legible horizontal lines, each line kept entirely inside the panel with a clear even margin on every side — no character may touch, be cropped by, or cross the panel edge:{size_hint}
- Top Line: "{top}" (in {line_size}, stark white traditional Chinese characters with a sharp black outline)
- Middle Line: "{mid}" (in {line_size}, stark white traditional Chinese characters with a sharp black outline)
- Bottom Main Title: "{main}" (in {main_size}, prominent golden-yellow traditional Chinese calligraphy with heavy black outlines and high readability).
All Chinese characters must be rendered clearly, with correct traditional strokes, sharp edges, and zero distortion, looking like an authentic theatrical release poster."""

#: 三行字的长度区间：顶行/中间行是软区间（4–16，只提醒不拦）；
#: 底行大标题是硬区间（6–9，finalize() 里超出直接拒绝落盘，Phase B）。
_LINE_MIN, _LINE_MAX = 4, 16
_MAIN_MIN, _MAIN_MAX = 6, 9


#: 程序合成封面的版式（像素级，Phase B）：画布 2560×1440，左 853px 人物、
#: 右 1707px 文字区，4px 白色分隔线。AI 画整张封面控不住比例、还会写错字，
#: 所以默认走这里合成，不让模型画字。
COVER_CANVAS_W, COVER_CANVAS_H = 2560, 1440
COVER_PERSON_W = 853
COVER_TEXT_W = COVER_CANVAS_W - COVER_PERSON_W  # 1707
COVER_DIVIDER_W = 4
COVER_MARGIN = 90

#: 字体解析顺序（显式配置优先；Windows 与 Linux 各一套，不写死任何一条）。
COVER_FONT_CANDIDATES_WIN = (
    r"%WINDIR%\Fonts\msjh.ttc",  # 微软正黑体（繁体，Windows 首选）
    r"%WINDIR%\Fonts\msyh.ttc",  # 微软雅黑（简体字形，缺正黑时兜底）
)
COVER_FONT_CANDIDATES_LINUX = (
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
)


def _resolve_cover_font(cfg: dict) -> str:
    """找一支能画繁体中文的粗体字体。找不到就报错，不静默回落默认字体
    （Pillow 默认字体画不出中文，出一张全是方框的图更糟）。"""
    import os
    explicit = str(cfg.get("cover_font_path") or "").strip()
    if explicit:
        p = os.path.expandvars(os.path.expanduser(explicit))
        if os.path.isfile(p):
            return p
        raise ValueError(
            f"packaging.cover_font_path 配的字体不存在：{explicit}。"
            "改成机器上真实存在的 .ttc/.ttf 路径，或留空走自动解析。")
    for cand in COVER_FONT_CANDIDATES_WIN:
        p = os.path.expandvars(cand)
        if os.path.isfile(p):
            return p
    for cand in COVER_FONT_CANDIDATES_LINUX:
        if os.path.isfile(cand):
            return cand
    raise RuntimeError(
        "找不到能画繁体中文的粗体字体：Windows 请装微软正黑体（msjh.ttc），"
        "Linux 请装 Noto Serif CJK Bold，或在 packaging.cover_font_path 里"
        "填一支 .ttc/.ttf 的完整路径。")


def _fit_font(font_path: str, text: str, start_size: int, max_width: int):
    """从大往小试字号，直到整行放得进 max_width。返回 ImageFont。
    用 font.getbbox 的偏移量算宽度（textbbox 的高度会裁掉底行，2026-12-01 教训）。"""
    from PIL import ImageFont
    size = start_size
    while size > 40:
        font = ImageFont.truetype(font_path, size)
        bbox = font.getbbox(text)
        if bbox[2] - bbox[0] <= max_width:
            return font
        size -= 10
    return ImageFont.truetype(font_path, 40)


def _draw_text_line(draw, xy, text, font, fill, stroke_width, stroke_fill) -> int:
    """按 getbbox 偏移量落笔（不按 textbbox 的原点，底行不会被裁）。返回行高。"""
    bbox = font.getbbox(text)
    draw.text((xy[0] - bbox[0], xy[1] - bbox[1]), text, font=font,
              fill=fill, stroke_width=stroke_width, stroke_fill=stroke_fill)
    return bbox[3] - bbox[1]

#: 一键生成的成品：`workspace/<剧>/content/` 里**只放这两个文件**，发布时就用它俩。
#: 中文文件名是故意的——这两个是给人看的、要拖到资源管理器里复制的，不是给代码读的。
CONTENT_TEXT = "发布文案.txt"
CONTENT_IMAGE = "缩略图.png"


# ---------------------------------------------------------------- 小工具

def _pkg_cfg(project: Project) -> dict:
    return (load_raw(project.name).get("packaging") or {})


def _int(cfg: dict, key: str, default: int) -> int:
    try:
        return int(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


def _to_trad(text: str, variant: str) -> str:
    """转正体；没装 opencc 时原样返回（不因为缺包就崩掉整条流水线）。"""
    if not text:
        return text
    try:
        return zhconv.convert(text, variant)
    except (zhconv.ZhConvUnavailable, ValueError):
        return text


#: 封面场景「画错地方」的自检词表（2026-11-27）。
#:
#: 起因：包装提示词曾把「年代：1980 年代中国农村」写成硬规则，结果不管故事写的是
#: 北京六层老楼还是县城家属院，缩略图一律土砖房 + 院子 + 柴火灶。规则现已改成
#: 「按文稿判定」，这里再兜一道：文稿里一个农村词都没有、场景里却画了院子/炕，
#: 就当场提醒——这种错人眼一瞥能看出，但模型每次都会犯。
_RURAL_EN = ("village", "rural", "countryside", "courtyard house", "mud-brick",
             "mud brick", "kang stove", "threshing", "cornfield", "corn field",
             "farmhouse", "pigsty", "dirt road", "well in the yard", "haystack")
_RURAL_ZH = ("村", "大队", "生产队", "公社", "院子", "炕", "玉米", "晒谷", "柴火",
             "土墙", "土坯", "猪圈", "赶集", "麦地", "地头")
_MODERN_ZH = ("手机", "微信", "视频", "直播", "外卖", "网购", "扫码", "业主群",
              "电梯", "地铁", "小区", "写字楼", "燃气灶")

#: 农村老人的**形貌**词（区别于场景词）。城市故事里出现这些，说明人物被画成了
#: 「农民进城」——皮肤黝黑、皱纹刀刻、大花棉袄、方巾、黑布鞋。
_RURAL_LOOK = ("sun-darkened", "leathery", "weathered cheeks", "deep wrinkles",
               "floral padded", "floral-print", "headscarf", "cloth shoes",
               "hand-knitted sweater", "sunburnt")


def _scene_setting_audit(script: str, scene: str) -> list[str]:
    """封面场景与文稿的城乡、年代是否对得上。只提醒，不拦落盘。"""
    low = (scene or "").lower()
    rural_painted = [w for w in _RURAL_EN if w in low]
    rural_look = [w for w in _RURAL_LOOK if w in low]
    rural_in_script = [w for w in _RURAL_ZH if w in (script or "")]
    modern_in_script = [w for w in _MODERN_ZH if w in (script or "")]
    out: list[str] = []
    if rural_painted and not rural_in_script:
        out.append(
            "封面场景画了农村环境（" + "、".join(rural_painted[:3]) + "），"
            "但文稿里一个农村词都没有（村／院子／炕／玉米…）——这篇是城市故事，"
            "换成文稿里真有的东西（防盗门、楼道、燃气灶、冰箱、业主群）。"
            "规则见 prompts/04_packaging.md「先判定地点与年代」")
    if rural_look and not rural_in_script:
        out.append(
            "封面人物用了农村老人的形貌词（" + "、".join(rural_look[:3]) + "），"
            "但文稿里没有农村生活线索——城市老人是白净、皱纹细、气色好，"
            "穿纯色拉链外套或针织衫，不是满脸风霜的大花袄。"
            "规则见 prompts/04_packaging.md 的人物考据一节")
    m = re.search(r"\b(19[5-8]\d)s?\b", low)
    if m and modern_in_script:
        out.append(
            f"封面场景写的是 {m.group(1)} 年代，但文稿里出现了"
            f"「{'、'.join(modern_in_script[:3])}」这类当代物件——年代写反了，"
            "按文稿里真有的物件走（手机、燃气灶、防盗门就是当代）")
    return out


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark(project: Project, **info) -> None:
    """合并式写 state：`Project.mark` 会整段替换，这里先取旧的再并。"""
    old = (project.state().get("packaging") or {}).copy()
    old.update(info)
    project.mark("packaging", **old)


def _past_titles(project: Project, limit: int = 40) -> list[str]:
    """扫同工作区其它剧「已选中」的标题，喂给 LLM 做批量去重。

    只取 `picked` 那条——那是真的传上 YouTube 的标题。五条全喂会把候选也当成
    「用过的」，反而限制模型发挥。
    """
    out: list[str] = []
    root = project.root.parent
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name == project.name or d.name.startswith(("_", ".")):
            continue
        data = _read_json(d / "packaging.json")
        titles = data.get("titles") or []
        if not isinstance(titles, list) or not titles:
            continue
        idx = data.get("picked", 0)
        if not isinstance(idx, int) or not (0 <= idx < len(titles)):
            idx = 0
        item = titles[idx]
        text = str((item or {}).get("text") if isinstance(item, dict) else item or "").strip()
        if text:
            out.append(f"《{d.name}》{text}")
    return out[:limit]


def _past_feedback(project: Project, limit: int = 10) -> str:
    """往期真实数据（第 7 天），喂给下一期的包装 Prompt。

    只陈列事实：剧名 + 第 7 天观看 / CTR / 平均观看。
    没有回填过的剧不编数，写明「还没有数据」——让模型知道这条参考不存在。
    """
    from . import publish as publish_mod
    rows = publish_mod.past_feedback(project, limit=limit)
    if not rows:
        return ("-（本频道还没有任何一集回填过第 7 天数据："
                "先跑 `publish --feedback` 把已发布那几集的数记回来，"
                "这一段才有参考价值）")
    lines = []
    for r in rows:
        try:
            avd_s = int(r.get("avg_view_duration_s") or 0)
            avd_text = f"{avd_s // 60}:{avd_s % 60:02d}"
        except (TypeError, ValueError):
            avd_text = "—"
        lines.append(
            f"- 《{r.get('drama', '')}》：第 7 天观看 {r.get('views', '—')}，"
            f"CTR {r.get('ctr_pct', '—')}%，平均观看 {avd_text}"
            f"（过线标准：观看 >200、CTR >4%、平均观看 >8:00）")
    return "\n".join(lines)


# ---------------------------------------------------------------- 章节时间轴
#
# 秒数**一律从 voice.srt 的 cue 上取**，绝不让模型写时间码——它写出来的 00:15
# 是编的，算不准，YouTube 章节会跳到半句话中间。模型只负责两件事：这一章叫什么、
# 从文稿的哪句话开始（anchor 逐字抄原文）。锚点 → 中文字符位置 → 那条 cue 的
# start_s，是一条纯程序的换算链，可复现。

_DESC_HEADER = "🕰️ 本期章節時間軸（Chapters）："
_DESC_PENDING = "[此處填秒數]"


def _timecode(sec: float) -> str:
    """秒 → YouTube 章節時間戳。不足 1 小时用 MM:SS（YouTube 两种都收）。"""
    total = max(0, int(sec))
    h, m, s = total // 3600, total % 3600 // 60, total % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _cue_table(project: Project) -> tuple[list[dict], str]:
    """读 voice.srt 并与 script.txt 对齐 → (cues, 说明)。

    返回空列表 = 现在算不出秒数，说明里写清为什么（原样显示给调用方）。
    包装比 S2 早跑是正常用法，所以这不算错，只是「还没到能算的时候」。
    """
    from . import srt as srt_mod

    if not project.voice_srt.is_file():
        return [], ("还没有 voice.srt（S2 配音尚未跑）：章节秒数先留空，"
                    "S2 之后重新「一键生成」就会自动补上")
    try:
        cues = srt_mod.parse_srt(project.voice_srt)
        srt_mod.align_to_script(cues, project.script.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return [], f"voice.srt 用不了（{exc}）：章节秒数先留空，修好字幕再「一键生成」一次"
    return cues, ""


def _find_anchor(anchor: str, script: str, cues: list[dict]) -> tuple[float, int] | None:
    """把「文稿里某句话的开头」定位成 (起始秒, 中文字符下标)。

    `align_to_script` 已经给每条 cue 标了 zh_start/zh_end，所以只要数出锚点在
    文稿中文字符串里的下标，就能落到那条 cue 上、取它真实的 start_s。
    锚点被模型改动过（少字、换词）时按前缀由长到短退让匹配，最短 4 字——
    再短就容易撞到别处的同名句子了。
    """
    want = "".join(_CJK.findall(anchor or ""))
    if len(want) < 4:
        return None
    whole = "".join(_CJK.findall(script))
    pos = -1
    for n in (len(want), 12, 10, 8, 6, 4):
        if n > len(want):
            continue
        pos = whole.find(want[:n])
        if pos >= 0:
            break
    if pos < 0:
        return None
    for c in cues:
        if c["zh_start"] <= pos < c["zh_end"]:
            return c["start_s"], pos
    return None


def _clean_chapters(raw_chapters, cfg: dict, issues: list[str]) -> list[dict]:
    """把模型给的 chapters 洗成 {title, anchor, start_s, timecode}，不查时间。"""
    variant = str(cfg.get("text_variant") or zhconv.VARIANT_TW)
    if not isinstance(raw_chapters, list):
        return []
    out: list[dict] = []
    for i, item in enumerate(raw_chapters or [], start=1):
        if isinstance(item, str):
            item = {"title": item}
        if not isinstance(item, dict):
            continue
        raw_title = str(item.get("title") or "").strip()
        title = _to_trad(raw_title, variant)
        anchor = str(item.get("anchor") or "").strip()
        if not title:
            continue
        if len(title) > 14:
            issues.append(f"章节 {i} 名 {len(title)} 字偏长（建议 2–10 字）：{title}")
        out.append({"title": title, "anchor": anchor,
                    "start_s": None, "timecode": ""})
    return out


def _resolve_times(project: Project, chapters: list[dict], cfg: dict,
                   issues: list[str]) -> str:
    """就地把每个章节换成真实秒数，返回一句说明（空串=算好了）。"""
    if not chapters:
        return ""
    cues, why = _cue_table(project)
    if not cues:
        return why
    script = project.script.read_text(encoding="utf-8-sig")

    hits: list[tuple[int, dict]] = []
    for i, ch in enumerate(chapters, start=1):
        hit = _find_anchor(ch["anchor"], script, cues)
        if hit is None:
            issues.append(f"章节 {i}「{ch['title']}」的 anchor 在文稿里找不到"
                          f"（anchor={ch['anchor']!r}）：秒数留空，改 anchor 为原文一句话开头再对齐")
            continue
        ch["start_s"] = round(hit[0], 3)
        hits.append((hit[1], ch))

    # 模型给的顺序不一定是文稿顺序：按中文字符位置重排，别让时间轴倒着走
    if hits:
        ranked = iter(ch for _, ch in sorted(hits, key=lambda x: x[0]))
        # 直接比位置序列，别拿 id() 比对象（hits 里装的是元组，比出来永远不等）
        if [p for p, _ in hits] != sorted(p for p, _ in hits):
            issues.append("ℹ 章节顺序与文稿顺序不一致，已按文稿顺序重排")
        # 定位到的按文稿顺序回填，没定位到的留在原位——不能让它们全被挤到末尾，
        # 那样时间轴看着像「最后一章在最前面」。
        chapters[:] = [next(ranked) if ch["start_s"] is not None else ch
                       for ch in chapters]

    # YouTube 硬规则：第一个章节必须在 00:00。首章按定义就是「定场引言」，
    # 所以这里无条件钉死，不因为锚点没匹配上就留个空秒数。
    if chapters:
        head = chapters[0]
        if head["start_s"] is None:
            head["start_s"] = 0.0
            issues.append(f"ℹ 首章「{head['title']}」的 anchor 没定位到，"
                          "按 YouTube 规则直接记 00:00（它就是文稿开头）")
        elif head["start_s"] > 0.5:
            issues.append(f"ℹ 首章「{head['title']}」原锚点 {head['start_s']:.1f}s，"
                          "已按 YouTube 规则强制到 00:00")
            head["start_s"] = 0.0

    gap_min = _int(cfg, "chapter_gap_min_s", 10)
    prev = None
    for i, ch in enumerate(chapters, start=1):
        if ch["start_s"] is None:
            ch["timecode"] = ""
            continue
        ch["timecode"] = _timecode(ch["start_s"])
        if prev is not None and ch["start_s"] - prev["start_s"] < gap_min:
            issues.append(
                f"章节 {i}「{ch['title']}」距上一章只有 "
                f"{ch['start_s'] - prev['start_s']:.1f}s（YouTube 要求 ≥{gap_min}s）："
                "合成一章或调换 anchor")
        prev = ch
    return ""


def _chapters_text(chapters: list[dict], cfg: dict) -> str:
    """章节表：表头 + 每行 `时间码 章节名`。没章节返回空串。"""
    header = str(cfg.get("chapters_header") or _DESC_HEADER).strip()
    pending = str(cfg.get("chapters_pending") or _DESC_PENDING).strip()
    if not chapters:
        return ""
    lines = [header]
    for ch in chapters:
        lines.append(f"{ch['timecode'] or pending} {ch['title']}")
    return "\n".join(lines)


def _build_description(hook: str, chapters: list[dict], cfg: dict) -> str:
    """拼发布文案：导语 + 空行 + 章节表。LLM 不写这一段，格式只由这里定。"""
    return "\n\n".join(x for x in (hook.strip(), _chapters_text(chapters, cfg)) if x)


# ---------------------------------------------------------------- 拼 Prompt

def build_prompt(project: Project) -> str:
    """拼完整 Prompt。每次都重拼，不复用旧快照（抄 pages.py:1170）。"""
    project.require(project.script)
    cfg = _pkg_cfg(project)
    script = project.script.read_text(encoding="utf-8-sig").strip()
    template = (PROMPTS_DIR / "04_packaging.md").read_text(encoding="utf-8")
    past = _past_titles(project)
    text = (template
            .replace("{audience}", str(cfg.get("audience") or "中文有声书听众"))
            .replace("{n_titles}", str(_int(cfg, "n_titles", 5)))
            .replace("{title_min}", str(_int(cfg, "title_min", 18)))
            .replace("{title_max}", str(_int(cfg, "title_max", 28)))
            .replace("{cover_main_min}", str(_int(cfg, "cover_main_min", 6)))
            .replace("{cover_main_max}", str(_int(cfg, "cover_main_max", 8)))
            .replace("{cover_line_min}", str(_LINE_MIN))
            .replace("{cover_line_max}", str(_LINE_MAX))
            .replace("{hook_min}", str(_int(cfg, "hook_min", 40)))
            .replace("{hook_max}", str(_int(cfg, "hook_max", 160)))
            .replace("{chapters_min}", str(_int(cfg, "chapters_min", 3)))
            .replace("{chapters_max}", str(_int(cfg, "chapters_max", 8)))
            .replace("{style_suffix}", _cover_style_suffix(project))
            .replace("{casting_block}", casting.CASTING_BLOCK)
            .replace("{past_titles}",
                     "\n".join(f"- {x}" for x in past)
                     or "-（本频道还没有往期标题，这一条不用管）")
            .replace("{past_feedback}", _past_feedback(project))
            .replace("{script_chars}", str(len(_CJK.findall(script)))))
    left = sorted(set(re.findall(r"\{[a-z_]+\}", text)))
    if left:

        raise ValueError(f"包装模板还有未替换的占位符：{left}")
    return text + "\n" + script


# ---------------------------------------------------------------- 校验落盘

def _parse(raw: str) -> dict:
    text = _FENCE.sub("", raw.strip()).strip()
    if not text:
        raise ValueError("LLM 返回是空的，没有东西可落盘")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("没找到 JSON 对象：要求模型只输出一个 {...}，不要解释和围栏")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 解析失败：{exc}。原文已落盘在 raw/，改好重跑即可") from exc
    if not isinstance(data, dict):
        raise ValueError("JSON 顶层必须是对象")
    return data


def compose_poster(scene: str, top: str, mid: str, main: str,
                   prefix: str = "", cfg: dict | None = None,
                   style: str = "") -> str:
    """按固定版式拼缩略图提示词：左半场景 + 右半三行字。

    三个中文行由 LLM 给（`cover.top/mid/main`），画面描写也由 LLM 给（`cover.scene`），
    但「哪里放字、用什么字体、什么颜色、左右各占多少」一律由 `_POSTER_TEMPLATE`
    和 `_COVER_LAYOUTS` 说话——这是图中文字能画对的前提。

    `prefix` 是海报基调首句，来自 `packaging.cover_prefix`；空串走中性写实默认。
    `style` 是剧级 `style.json` 那一句——**必须传**，否则封面和正片是两个颜色。
    `cfg` 是剧级 packaging 配置：`cover_layout="33/67"` 走「左三分之一画面 +
    右三分之二大字」，不传或传别的值都是 50/50。
    """
    layout = str((cfg or {}).get("cover_layout") or "50/50").strip()
    words = _COVER_LAYOUTS.get(layout, _COVER_LAYOUTS["50/50"])
    return _POSTER_TEMPLATE.format(prefix=(prefix or "").strip() or DEFAULT_POSTER_PREFIX,
                                   scene=scene.strip(), top=top.strip(),
                                   mid=mid.strip(), main=main.strip(),
                                   style=(style or "").strip() or _DEFAULT_POSTER_STYLE,
                                   **words)


_DANGLING = {"elsewhere", "anywhere", "at all", "whatsoever", "in the image",
             "on the image", "anywhere in the image", "anywhere on the image"}


def _strip_no_text(prompt: str) -> str:
    """拆掉「不要文字」一类的否定短语（含它带出来的残句），保住刚写进去的标题。"""
    kept: list[str] = []
    for seg in re.split(r"[,;]", prompt):
        s = seg.strip(" .;")
        if not s or _NO_TEXT.search(s) or s.lower() in _DANGLING:
            continue
        kept.append(s)
    return ", ".join(kept)


def _fix_prompt(prompt: str, style: str, *, poster: bool) -> str:
    """按出图模式整理英文提示词：拆掉/补上「无文字」约束，再确保风格词在。"""
    p = prompt.strip()
    if poster:
        p = _strip_no_text(p)
    elif not _NO_TEXT.search(p):
        p = p.rstrip(" ,;.") + _NO_TEXT_GUARD
    if style and style.lower() not in p.lower():
        p = p.rstrip(" ,;.") + ". " + style
    return p


def _cover_style_suffix(project) -> str:
    """封面海报用的画面风格串——就是剧级 `style.json` 那一句，没有第二条路。

    为什么要跟正片同源：正片按剧级风格串出（比如冷灰），封面若另用一句老口径
    （暖黄胶片），同一部剧两张脸，是观众第一眼就能看出的不一致。

    没有 `style.json` 时 `style.require` 直接抛错：封面和正片都得先有风格档。
    """
    from . import style as style_mod
    return style_mod.suffix_of(style_mod.require(project))


def _finalize_cover_set(project: Project, raw_cover: dict, idx: int,
                        variant: str, style: str, script_text: str,
                        issues: list[str], cfg: dict) -> dict:
    """校验一组封面文案（顶/中/底三行 + 一句英文场景），返回落盘用的组字典。

    底行大标题 6–9 字是硬校验（Phase B）：超出直接 raise，不再只记 issue。
    顶行/中间行仍是 4–16 字软区间，只记 issue。
    """
    raw_main = str(raw_cover.get("main") or "").strip()
    raw_top = str(raw_cover.get("top") or "").strip()
    raw_mid = str(raw_cover.get("mid") or "").strip()
    raw_sub = str(raw_cover.get("sub") or "").strip()
    main = _to_trad(raw_main, variant)
    top = _to_trad(raw_top, variant)
    mid = _to_trad(raw_mid, variant)
    sub = _to_trad(raw_sub, variant)
    if not main:
        raise ValueError(f"covers 第 {idx} 组 cover.main 是空的："
                         "缩略图底行大标题必须有")
    scene_raw = str(raw_cover.get("scene") or "").strip()
    missing = [k for k, v in ((f"covers 第 {idx} 组 cover.top", top),
                              (f"covers 第 {idx} 组 cover.mid", mid),
                              (f"covers 第 {idx} 组 cover.scene", scene_raw)) if not v]
    if missing:
        raise ValueError(
            "缩略图版式要「三行字 + 一句英文场景」，现在缺 "
            + "、".join(missing)
            + "。用 prompts/04_packaging.md 重跑 LLM；或手填 packaging.json 后重落盘。")
    main_min = _int(cfg, "cover_main_min", _MAIN_MIN)
    main_max = _int(cfg, "cover_main_max", _MAIN_MAX)
    if not (main_min <= len(main) <= main_max):
        raise ValueError(
            f"covers 第 {idx} 组底行大标题 {len(main)} 字，要求 "
            f"{main_min}–{main_max} 字（手机上会缩成小字）：{main}。"
            "改短重跑，顶行/中间行可以长，底行不行。")
    for name, val in ((f"covers 第 {idx} 组 cover.top", top),
                      (f"covers 第 {idx} 组 cover.mid", mid)):
        if not (_LINE_MIN <= len(val) <= _LINE_MAX):
            issues.append(f"{name} {len(val)} 字，建议 {_LINE_MIN}–{_LINE_MAX} 字"
                          f"（图上要放得下）：{val}")
    scene_clean = _strip_no_text(scene_raw) or scene_raw
    issues.extend(_scene_setting_audit(script_text, scene_clean))
    poster = compose_poster(scene_clean, top, mid, main,
                            str(cfg.get("cover_prefix") or ""), cfg=cfg,
                            style=style)
    scene = _fix_prompt(scene_clean, style, poster=False)
    if sub and not (sub.startswith("【") and sub.endswith("】")):
        issues.append(f"covers 第 {idx} 组 cover.sub 没加方括号，已按原样保留：{sub}")
    return {"main": main, "top": top, "mid": mid, "sub": sub,
            "scene": scene_raw, "poster_prompt": poster, "scene_prompt": scene,
            "image_mode": str((cfg.get("image") or {}).get("mode") or "composite")}


def _picked_cover_set(data: dict) -> tuple[dict, int]:
    """选中的那组封面文案 + 序号。兼容旧的单 cover 对象。"""
    sets = data.get("cover_sets")
    if isinstance(sets, list) and sets:
        idx = data.get("cover_set", 0)
        if not isinstance(idx, int) or not (0 <= idx < len(sets)):
            idx = 0
        return sets[idx], idx
    return data.get("cover") or {}, 0


def finalize(project: Project, raw: str, *, force: bool = False) -> dict:
    """校验 LLM 原文 → 转正体 → 补风格词 → 写 packaging.json → 标记状态。

    调用方（llmstage.check / llmstage.drive）保证原文已先落进 raw/，
    所以这里抛错也不会丢人工粘回来的那一份。
    """
    cfg = _pkg_cfg(project)
    variant = str(cfg.get("text_variant") or zhconv.VARIANT_TW)
    data = _parse(raw)
    issues: list[str] = []
    converted = 0

    # ---- 标题 ----
    n_want = _int(cfg, "n_titles", 5)
    t_min, t_max = _int(cfg, "title_min", 18), _int(cfg, "title_max", 28)
    titles: list[dict] = []
    for i, item in enumerate(data.get("titles") or [], start=1):
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        trad = _to_trad(text, variant)
        converted += int(trad != text)
        n = len(trad)
        if not (t_min <= n <= t_max):
            issues.append(f"标题 {i} 长度 {n} 字，超出 {t_min}–{t_max}：{trad}")
        titles.append({"angle": _to_trad(str(item.get("angle") or "").strip(), variant),
                       "text": trad,
                       # 理由也转正体：它会被拼进 content/发布文案.txt，混着简体会很扎眼
                       "why": _to_trad(str(item.get("why") or "").strip(), variant)})
    if not titles:
        raise ValueError("titles 是空的：至少要给 1 条标题")
    if len(titles) < n_want:
        issues.append(f"只给了 {len(titles)} 条标题，配置要求 {n_want} 条")

    # ---- 封面文案：2–3 组，每组三行字（顶/中/底大标题）+ 一句英文场景 ----
    # Phase B：LLM 返回 covers 数组（2–3 组）；旧的单 cover 对象仍接受，
    # 只包成 1 组并记一条 issue（老剧重跑包装不受影响）。
    raw_sets = data.get("covers")
    if raw_sets is None:
        legacy = data.get("cover") or {}
        if not isinstance(legacy, dict):
            raise ValueError("cover 必须是对象")
        raw_sets = [legacy]
        legacy_single = True
    else:
        legacy_single = False
    if not isinstance(raw_sets, list) or not raw_sets:
        raise ValueError("covers 必须是 2–3 组的数组")
    if not legacy_single and len(raw_sets) < 2:
        raise ValueError(
            f"covers 只给了 {len(raw_sets)} 组，要求 2–3 组：组与组之间换角度、"
            "换狠点，不要只换一两个字")
    if len(raw_sets) > 3:
        issues.append(f"covers 给了 {len(raw_sets)} 组，只取前 3 组")
        raw_sets = raw_sets[:3]
    if legacy_single:
        issues.append("只有 1 组封面文案（旧格式）：建议重跑包装拿 2–3 组，"
                      "这一组仍可正常出图")

    style = _cover_style_suffix(project)
    script_text = (project.script.read_text(encoding="utf-8-sig")
                   if project.script.is_file() else "")
    cover_sets: list[dict] = []
    for si, raw_cover in enumerate(raw_sets, start=1):
        if not isinstance(raw_cover, dict):
            raise ValueError(f"covers 第 {si} 组必须是对象")
        cover_sets.append(_finalize_cover_set(
            project, raw_cover, si, variant, style, script_text, issues, cfg))
    old = _read_json(project.packaging)
    cover_set = old.get("cover_set", 0)
    if not isinstance(cover_set, int) or not (0 <= cover_set < len(cover_sets)):
        cover_set = 0
    cover = cover_sets[cover_set]
    main, top, mid, sub = (cover["main"], cover["top"], cover["mid"], cover["sub"])

    # ---- 悬念导语 + 章节时间轴 ----
    raw_hook = str(data.get("hook") or "").strip()
    hook = _to_trad(raw_hook, variant)
    converted += int(hook != raw_hook)
    h_min, h_max = _int(cfg, "hook_min", 40), _int(cfg, "hook_max", 160)
    if not hook:
        issues.append("没有 hook（悬念导语）：发布文案只剩章节表，重跑一次把导语带上")
    elif not (h_min <= len(hook) <= h_max):
        issues.append(f"悬念导语 {len(hook)} 字，配置要求 {h_min}–{h_max} 字：{hook[:24]}…")

    chapters = _clean_chapters(data.get("chapters"), cfg, issues)
    c_min, c_max = _int(cfg, "chapters_min", 3), _int(cfg, "chapters_max", 8)
    if not chapters:
        issues.append(f"没有 chapters：YouTube 章节至少要 {c_min} 条，"
                      "重跑一次让模型给出章节名与 anchor（锚点句）")
    elif len(chapters) < c_min:
        issues.append(f"只给了 {len(chapters)} 个章节，YouTube 至少要 {c_min} 个")
    elif len(chapters) > c_max:
        issues.append(f"章节 {len(chapters)} 个，比配置上限 {c_max} 多（能发，只是时间轴偏碎）")
    time_note = _resolve_times(project, chapters, cfg, issues)
    if time_note:
        issues.append("ℹ " + time_note)

    # ---- 保留已选中的那条 ----
    picked = old.get("picked", 0)
    if not isinstance(picked, int) or not (0 <= picked < len(titles)):
        picked = 0

    description = _build_description(hook, chapters, cfg)
    out = {
        "_说明": ("本文件由 silver_radio/packaging.py::finalize() 生成。titles 是候选标题，"
                  "picked 是选中的那条（上传 YouTube 用）。"
                  "cover_sets 是 2–3 组封面文案（每组 top/mid/main 三行字 + 一句英文场景），"
                  "cover_set 是选中的组序号（默认 0）；cover 仍保留为选中的那一组"
                  "（向后兼容，老代码读它不受影响）。缩略图默认程序合成（composite）："
                  "左 853px 人物 + 右 1707px 文字，底行大标题 6–9 字是硬校验；"
                  "poster 旧模式（模型连字一起画）只在 --mode poster 时走。"
                  "手改了三行字要重拼，用 packaging.set_cover_text() 或直接改完再跑一次出图。"
                  "scene_prompt 只画场景留字位（composite 模式的人物区就裁它）。"
                  "hook 是发布文案的悬念导语，"
                  "chapters 的 timecode 由 voice.srt 的真实配音时间算出（别手改秒数，"
                  "改了文稿或重配后重新「一键生成」重算），description 是把导语与章节"
                  "拼好、可直接整段贴进 YouTube 描述框的那一份。"),
        "_meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "converted_to_traditional": converted,
            "issues": issues,
            "script_chars": (len(_CJK.findall(project.script.read_text(encoding="utf-8-sig")))
                             if project.script.is_file() else 0),
            "chapter_time_source": str(project.voice_srt)
                                   if any(c["timecode"] for c in chapters) else "",
        },
        "titles": titles,
        "cover": cover,
        "cover_sets": cover_sets,
        "cover_set": cover_set,
        "hook": hook,
        "chapters": chapters,
        "description": description,
        "picked": picked,
    }
    write_if_changed(project.packaging,
                     json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    _mark(project, count=len(titles), main=main, picked=picked,
          issues=issues, mode="agent",
          chapters=len(chapters),
          chapters_timed=sum(1 for c in chapters if c["timecode"]))

    return {"titles": len(titles), "main": main, "top": top, "mid": mid, "sub": sub,
            "picked": titles[picked]["text"], "converted_to_traditional": converted,
            "cover_sets": len(cover_sets), "cover_set": cover_set,
            "hook_chars": len(hook), "chapters": len(chapters),
            "chapters_timed": sum(1 for c in chapters if c["timecode"]),
            "description_chars": len(description),
            "issues": issues, "packaging": str(project.packaging),
            # ℹ 开头的是「程序已经替你改好了」，不算问题，不进告警
            "warning": ("校验有问题，建议修 raw/ 后重跑：\n  - "
                        + "\n  - ".join(x for x in issues if not x.startswith("ℹ")))
                       if any(not x.startswith("ℹ") for x in issues) else ""}


# ---------------------------------------------------------------- 出缩略图

def compose_cover(project: Project, *, cover_set: int = -1, force: bool = False,
                  dry_run: bool = False) -> dict:
    """程序合成缩略图：左 853px 人物 + 右 1707px 文字（Phase B 默认）。

    人物区取 cover_scene.png（场景图）中央裁切到 853×1440——所以场景图的
    主角必须在左三分之一内（04_packaging.md 已要求 LLM 这样写）。
    文字区实色背景 + 白色分隔线，三行字大字加粗加黑描边，底行最大、红底白字。
    cover_set < 0 时用 packaging.json 里选中的组。
    """
    from PIL import Image, ImageDraw

    cfg = _pkg_cfg(project)
    data = load(project)
    chosen, idx = _picked_cover_set(data) if cover_set < 0 else (None, cover_set)
    if chosen is None:
        sets = data.get("cover_sets") or ([data["cover"]] if data.get("cover") else [])
        if not (0 <= idx < len(sets)):
            raise ValueError(f"封面组序号 {idx} 越界（0–{len(sets) - 1}）")
        chosen = sets[idx]
    top, mid, main = (str(chosen.get("top") or ""), str(chosen.get("mid") or ""),
                      str(chosen.get("main") or ""))
    sub = str(chosen.get("sub") or "")
    if not (top and mid and main):
        raise ValueError(f"第 {idx} 组封面文案缺 top / mid / main，合成不了")

    out = project.cover
    if out.is_file() and not force:
        return {"ok": True, "skipped": True, "mode": "composite",
                "image": str(out), "cover_set": idx,
                "hint": "已有缩略图；要重出加 --force"}
    if dry_run:
        return {"dry_run": True, "mode": "composite", "cover_set": idx,
                "image": str(out)}

    scene_path = project.cover_scene
    if not scene_path.is_file():
        raise FileNotFoundError(
            f"缺 {scene_path}：程序合成要先有一张场景图，"
            "先跑一次 `cover --mode scene`，或走 generate_cover（composite 会自动补一张）")

    font_path = _resolve_cover_font(cfg)
    bg = str(cfg.get("cover_bg") or "#54687A")
    main_bg = str(cfg.get("cover_main_bg") or "#B03A2E")
    text_w = COVER_TEXT_W - 2 * COVER_MARGIN

    # -- 左：人物区（场景图中央裁切到 853×1440） --
    with Image.open(scene_path) as im:
        person = im.convert("RGB")
        w, h = person.size
        target_ratio = COVER_PERSON_W / COVER_CANVAS_H
        ratio = w / h
        if ratio > target_ratio:  # 太宽：裁左右
            nw = int(h * target_ratio)
            x0 = (w - nw) // 2
            person = person.crop((x0, 0, x0 + nw, h))
        else:  # 太窄：裁上下
            nh = int(w / target_ratio)
            y0 = (h - nh) // 2
            person = person.crop((0, y0, w, y0 + nh))
        person = person.resize((COVER_PERSON_W, COVER_CANVAS_H), Image.LANCZOS)

    canvas = Image.new("RGB", (COVER_CANVAS_W, COVER_CANVAS_H), bg)
    canvas.paste(person, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([COVER_PERSON_W, 0, COVER_PERSON_W + COVER_DIVIDER_W - 1,
                    COVER_CANVAS_H], fill="white")

    # -- 右：三行字 --
    tx = COVER_PERSON_W + COVER_DIVIDER_W + COVER_MARGIN
    top_font = _fit_font(font_path, top, 220, text_w)
    mid_font = _fit_font(font_path, mid, 240, text_w)
    main_font = _fit_font(font_path, main, 360, text_w)

    def _stroke(font) -> int:
        return max(3, font.size // 22)

    y = 170
    y += _draw_text_line(draw, (tx, y), top, top_font, "white",
                         _stroke(top_font), "#1A1A1A")
    y += 70
    y += _draw_text_line(draw, (tx, y), mid, mid_font, "white",
                         _stroke(mid_font), "#1A1A1A")
    y += 90
    main_h = main_font.getbbox(main)[3] - main_font.getbbox(main)[1]
    block_top = y - 40
    block_bottom = min(COVER_CANVAS_H - 60, y + main_h + 60)
    draw.rectangle([COVER_PERSON_W + COVER_DIVIDER_W, block_top,
                    COVER_CANVAS_W, block_bottom], fill=main_bg)
    _draw_text_line(draw, (tx, y), main, main_font, "white",
                    _stroke(main_font), "#1A1A1A")
    y = block_bottom + 60
    if sub:
        sub_font = _fit_font(font_path, sub, 120, text_w)
        _draw_text_line(draw, (tx, y), sub, sub_font, "white",
                        _stroke(sub_font), "#1A1A1A")

    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, "PNG")
    _mark(project, cover=str(out), cover_mode="composite", cover_set=idx,
          cover_bytes=out.stat().st_size)
    return {"ok": True, "mode": "composite", "cover_set": idx,
            "image": str(out), "bytes": out.stat().st_size,
            "font": font_path}

def generate_cover(project: Project, *, mode: str = "", pick: int = -1,
                   cover_set: int = -1, force: bool = False,
                   dry_run: bool = False) -> dict:
    """按 packaging.json 出一张缩略图。**一次只出一张**，重出要显式 --force。

    模式（默认 composite，程序合成；显式 --mode 可改）：
    - composite：场景图 + 程序叠字（左 853px 人物、右 1707px 文字）。
      没有场景图时先按选中组的 scene_prompt 出一张（要花一张图的钱）。
    - poster（旧）：整张海报连字一起让模型画。
    - scene：只出场景图（cover_scene.png），不带字。
    走工程已有的 `image.image_generation()`（模型名在 `image.model`，本机是
    gpt-image-2.6-sunburst-4k），尺寸取 `packaging.image.size`，与 S4 正片图分开，
    因为缩略图要的是 16:9 排版而不是正片的构图。
    """
    cfg = _pkg_cfg(project)
    img = load_raw(project.name).get("image") or {}
    data = _read_json(project.packaging)
    if not data.get("titles"):
        raise FileNotFoundError(
            f"缺 {project.packaging}：先把「包装」这一站的 LLM 结果落盘，再出图")

    if pick >= 0 and not (0 <= pick < len(data["titles"])):
        raise ValueError(f"--pick {pick} 越界（0–{len(data['titles']) - 1}）")

    if cover_set >= 0:
        sets = data.get("cover_sets") or ([data["cover"]] if data.get("cover") else [])
        if not (0 <= cover_set < len(sets)):
            raise ValueError(f"--cover-set {cover_set} 越界（0–{len(sets) - 1}）")
        data["cover_set"] = cover_set
        if not dry_run:
            save(project, data)
            _mark(project, cover_set=cover_set)

    m = cover_mode(project, explicit=mode)
    if m not in _COVER_FILE:
        raise ValueError(f"出图模式只能是 poster / scene / composite，收到 {m!r}")
    if m == "composite":
        if not project.cover_scene.is_file() or force:
            generate_cover(project, mode="scene", pick=pick, force=force,
                           dry_run=dry_run)
        return compose_cover(project, cover_set=cover_set, force=force,
                             dry_run=dry_run)

    cover, _ = _picked_cover_set(data)
    prompt = str(cover.get(f"{m}_prompt") or "").strip()
    if not prompt:
        raise ValueError(f"cover.{m}_prompt 是空的，出不了图")

    out = project.root / _COVER_FILE[m]
    if out.is_file() and not force:
        return {"ok": True, "skipped": True, "mode": m, "image": str(out),
                "hint": "已有缩略图；要重出加 --force（会覆盖并再花一次钱）"}

    size = str((cfg.get("image") or {}).get("size") or img.get("size") or "2560x1440")
    model = img.get("model")
    if dry_run:
        # 预演只读：连 --pick 都不落盘，免得「看一眼」把配置改了
        return {"dry_run": True, "mode": m, "model": model, "size": size,
                "prompt_chars": len(prompt), "image": str(out)}
    if pick >= 0:
        data["picked"] = pick
        write_if_changed(project.packaging,
                         json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        _mark(project, picked=pick)
    if not img.get("api_key"):
        raise RuntimeError(
            "没配 image.api_key，出不了缩略图。填系统级 config/def_config.json 的 "
            "image.api_key，或设环境变量 SILVER_IMAGE_API_KEY（本机由 config/set_keys.bat 注入）。")

    png, usage = image_generation(
        base_url=img["base_url"], api_key=img["api_key"], model=model,
        prompt=prompt, size=size,
        quality=str((cfg.get("image") or {}).get("quality") or "high"),
        timeout_s=img.get("timeout_s", 300), retries=img.get("max_retries", 3))
    if png is None:
        raise RuntimeError("没拿到图片字节")
    png, note = ensure_png(png)     # 上游偶发回 WebP：转成 PNG 照样收（2026-11-19）
    out.write_bytes(png)
    _mark(project, cover=str(out), cover_mode=m, cover_bytes=out.stat().st_size,
          cover_prompt=prompt[:200])

    picked = data.get("picked", 0)
    title = ""
    if isinstance(picked, int) and 0 <= picked < len(data["titles"]):
        title = str((data["titles"][picked] or {}).get("text") or "")
    return {"ok": True, "mode": m, "model": model, "size": size,
            "image": str(out), "bytes": out.stat().st_size,
            "title": title, "usage": usage, "converted": note}


def cover_mode(project: Project, *, explicit: str = "") -> str:
    """当前该用哪种方式出图：显式参数 > packaging.json 里落的 > 配置默认 > composite。

    Phase B 起默认是 composite（程序合成）；poster 是旧模式（模型连字一起画），
    只有显式 --mode poster 或老包装结果里落了它时才走。
    """
    if explicit:
        return explicit.strip().lower()
    data = _read_json(project.packaging)
    saved = str((data.get("cover") or {}).get("image_mode") or "").strip().lower()
    if saved in _COVER_FILE:
        return saved
    default = str((_pkg_cfg(project).get("image") or {}).get("mode")
                  or "composite").strip().lower()
    return default if default in _COVER_FILE else "composite"


# ---------------------------------------------------------------- 读改（CLI 内部共用）

def load(project: Project) -> dict:
    """读 packaging.json。没有就当空字典，让调用方自己判断空不空。"""
    return _read_json(project.packaging)


def save(project: Project, data: dict) -> Path:
    """按项目格式写回（改标题、改 picked 都走这里，格式只有一处）。"""
    write_if_changed(project.packaging,
                     json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return project.packaging


def set_picked(project: Project, idx: int) -> dict:
    """选定第 idx 条标题（上传 YouTube 用）。越界抛错，不静默夹紧。"""
    data = load(project)
    titles = data.get("titles") or []
    if not isinstance(titles, list) or not titles:
        raise FileNotFoundError(f"{project.packaging} 里还没有标题，先落盘 LLM 结果")
    if not (0 <= idx < len(titles)):
        raise ValueError(f"标题序号 {idx} 越界（0–{len(titles) - 1}）")
    data["picked"] = idx
    save(project, data)
    _mark(project, picked=idx)
    return data


def set_cover_text(project: Project, *, main: str = "",
                   top: str = "", mid: str = "") -> dict:
    """手改缩略图那三行字（模型写错字、或想换个说法时用）。

    改完必须**重拼提示词**：图上的字是模型照抄提示词里的，提示词不改，改了文案也没用。
    重拼走 `compose_poster`，风格串沿用剧级 `style.json`，一次到位。
    """
    data = load(project)
    cover = data.get("cover") or {}
    if not cover:
        raise FileNotFoundError(f"{project.packaging} 里还没有 cover，先落盘 LLM 结果")
    cfg = _pkg_cfg(project)
    variant = str(cfg.get("text_variant") or zhconv.VARIANT_TW)
    old_main = str(cover.get("main") or "")
    old_top = str(cover.get("top") or "")
    old_mid = str(cover.get("mid") or "")
    new_main = _to_trad(main.strip() or old_main, variant)
    new_top = _to_trad(top.strip() or old_top, variant)
    new_mid = _to_trad(mid.strip() or old_mid, variant)

    scene = str(cover.get("scene") or "").strip()
    if not (scene and new_top and new_mid and new_main):
        raise ValueError(
            "这份 packaging.json 的 cover 缺 scene / top / mid / main 之一，"
            "没法按版式重拼。用新模板重跑一次包装 Prompt，或直接改 packaging.json 的"
            " cover 四个字段后再调这个函数。")
    cover["poster_prompt"] = compose_poster(
        scene, new_top, new_mid, new_main, str(cfg.get("cover_prefix") or ""),
        cfg=cfg, style=_cover_style_suffix(project))

    cover["main"], cover["top"], cover["mid"] = new_main, new_top, new_mid
    data["cover"] = cover
    sets = data.get("cover_sets")
    if isinstance(sets, list) and sets:
        idx = data.get("cover_set", 0)
        if isinstance(idx, int) and 0 <= idx < len(sets):
            sets[idx] = cover
            data["cover_sets"] = sets
    save(project, data)
    _mark(project, main=new_main)
    return data


def set_cover_set(project: Project, idx: int) -> dict:
    """选定第 idx 组封面文案（出图用）。越界抛错，不静默夹紧（与 set_picked 同一模式）。"""
    data = load(project)
    sets = data.get("cover_sets") or ([data["cover"]] if data.get("cover") else [])
    if not sets:
        raise FileNotFoundError(f"{project.packaging} 里还没有封面文案，先落盘包装")
    if not (0 <= idx < len(sets)):
        raise ValueError(f"封面组序号 {idx} 越界（0–{len(sets) - 1}）")
    data["cover_set"] = idx
    data["cover"] = sets[idx]
    save(project, data)
    _mark(project, cover_set=idx)
    return data


def set_hook(project: Project, text: str) -> dict:
    """手改悬念导语后重建发布文案。程序照样转正体——这条规矩不给编辑框开例外。"""
    data = load(project)
    if not data:
        raise FileNotFoundError(f"{project.packaging} 还不存在，先落盘 LLM 结果")
    cfg = _pkg_cfg(project)
    variant = str(cfg.get("text_variant") or zhconv.VARIANT_TW)
    hook = _to_trad(text.strip(), variant)
    data["hook"] = hook
    chapters = [c for c in (data.get("chapters") or []) if isinstance(c, dict)]
    data["description"] = _build_description(hook, chapters, cfg)
    save(project, data)
    return data


def sync_chapters(project: Project) -> dict:
    """只重算章节秒数 + 重建发布文案（不动标题、不动出图提示词）。

    什么时候用：① 包装比 S2 早做完，配音之后来补秒数；② 手改过某条 anchor；
    ③ 重配过一次音（cue 时间变了）。
    **改过 script.txt 就不是补时间能解决的**：anchor 靠文稿定位，文稿一变这套
    章节整体作废，必须重跑 finalize。
    """
    data = load(project)
    chapters = [c for c in (data.get("chapters") or []) if isinstance(c, dict)]
    if not chapters:
        raise FileNotFoundError(
            f"{project.packaging.name} 里还没有 chapters：先落盘一次带章节的包装结果")
    cfg = _pkg_cfg(project)
    issues: list[str] = []
    for ch in chapters:
        ch["start_s"] = None
        ch["timecode"] = ""
    note = _resolve_times(project, chapters, cfg, issues)
    if note:
        issues.append("ℹ " + note)

    hook = str(data.get("hook") or "")
    data["chapters"] = chapters
    data["description"] = _build_description(hook, chapters, cfg)
    meta = data.get("_meta") or {}
    timed = sum(1 for ch in chapters if ch["timecode"])
    meta["chapter_time_source"] = str(project.voice_srt) if timed else ""
    meta["chapters_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data["_meta"] = meta
    save(project, data)
    _mark(project, chapters=len(chapters), chapters_timed=timed)

    return {"chapters": len(chapters), "timed": timed,
            "untimed": [ch["title"] for ch in chapters if not ch["timecode"]],
            "description": data["description"], "issues": issues,
            "note": note or "章节秒数已按 voice.srt 重算",
            "source": str(project.voice_srt) if timed else ""}


# ---------------------------------------------------------------- 一键生成 content/
#
# 从这里开始是「拿去发布」的那一步。前面那些（packaging.json / cover.png）都是过程
# 文件，字段多、要读懂才知道哪个是哪个；发布时人要做的事只有两件：把文字粘进
# YouTube 描述框、把图片拖到缩略图位置。所以合成两个文件、放到一个固定目录里，
# 不再让人在 JSON 和一堆 png 之间找。


#: 缺件时写在文本里的提示。**不是错误**——多半是 `packaging.json` 还没重跑新版包装
#: （老结果里没有 hook / chapters），所以每句都说明「怎么才会有」，而不是干巴巴写「无」。
_NO_TITLE = "（还没有标题：先把 LLM 的返回粘进包装页，点「校验并落盘」）"
_NO_DESC = "（还没有发布文案：导语与章节都还没有，重跑一次包装就有了）"


def build_content_text(project: Project, data: dict | None = None) -> str:
    """拼「一个文本装完全部文字」：标题 → 发布文案 → 候选标题。

    顺序按「要粘出去的东西在前」排，复制时从段首拖到段尾即可，不用在一堆标注里挑。
    **导语和章节只在发布文案里出现一次，不再单列**：发布文案就是整段贴进 YouTube
    描述框的成品（导语 → 空行 → 章节表），同一段文字在文件里出现两遍，人改完导语
    还得记得改另一处，容易改漏。要改导语 / 核对章节秒数，直接改 packaging.json
    里的 hook / chapters 再重新落盘，这份文本跟着重建。

    这段文本是**纯派生**的（packaging.json 变了它就跟着变），不做二次编辑：
    要改就改 hook / 选别的标题 / 重落盘，然后重新一键生成。
    """
    data = load(project) if data is None else data
    cfg = _pkg_cfg(project)
    titles = [t for t in (data.get("titles") or []) if isinstance(t, dict)]
    picked = data.get("picked", 0)
    if not isinstance(picked, int) or not (0 <= picked < len(titles)):
        picked = 0
    head = str((titles[picked].get("text") if titles else "") or "").strip()
    hook = str(data.get("hook") or "").strip()
    chapters = [c for c in (data.get("chapters") or []) if isinstance(c, dict)]
    desc = (str(data.get("description") or "").strip()
            or _build_description(hook, chapters, cfg))

    blocks = [
        "【标题 · 上传 YouTube 用这一条】\n" + (head or _NO_TITLE),
        "【发布文案 · 整段复制进 YouTube 描述框】\n" + (desc or _NO_DESC),
    ]
    if titles:
        lines = [f"【标题候选 · {len(titles)} 条，★ 就是上面那条】"]
        for i, t in enumerate(titles):
            mark = "★" if i == picked else " "
            lines.append(f"{mark}{i + 1}. {str(t.get('text') or '').strip()}")
            angle = str(t.get("angle") or "").strip()
            why = str(t.get("why") or "").strip()
            if angle or why:
                lines.append(f"      〔{angle or '—'}〕{why}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks).rstrip() + "\n"


def export_content(project: Project, *, regenerate: bool = False,
                   sync: bool = True, dry_run: bool = False) -> dict:
    """一键生成：缩略图 + 发布文案 + 标题候选，整份落到 `workspace/<剧>/content/`。

    做的事，按顺序：

    1. 还没有 `packaging.json` 但有 `raw/04_packaging.json` → 先校验落盘一次
       （人已经把 LLM 结果粘进来了，就别让他再点一次「校验并落盘」）；
    2. `sync=True` 先拿 `voice.srt` 重算章节秒数——每次一键都重算，成本几乎为零，
       省得「改了文稿 / 重配了音」之后拿旧秒数发出去；
    3. 没有缩略图就出一张；`regenerate=True` 时不管有没有都重出（花钱，需显式打开）；
    4. 文字落 `content/发布文案.txt`，图拷贝成 `content/缩略图.png`。

    **文案先写、图后退**：出图失败（没 key、站点抽风）时文字已经在 content/ 里了，
    报错信息会说明这一点，不至于白跑一趟。
    """
    data = load(project)
    if not data.get("titles"):
        raw = project.load_raw("packaging")
        if not raw:
            raise FileNotFoundError(
                f"{project.packaging.name} 里还没有标题：先把上面 LLM 的返回粘进来点"
                "「校验并落盘」，再一键生成")
        finalize(project, raw)
        data = load(project)

    notes: list[str] = []
    if sync and [c for c in (data.get("chapters") or []) if isinstance(c, dict)]:
        try:
            r = sync_chapters(project)
        except (OSError, ValueError) as exc:      # 字幕坏了不该挡发布文案
            notes.append(f"章节秒数没重算（{exc}）")
        else:
            if r["timed"]:
                notes.append(f"章节秒数已按 voice.srt 重算：{r['timed']}/{r['chapters']} 条")
                if r["untimed"]:
                    notes.append("没定位到的章节：" + "、".join(r["untimed"]))
            else:
                notes.append(r.get("note") or "章节秒数还没算（缺 voice.srt）")
            data = load(project)

    # 章节对象要在 sync 之后重新取：sync 是重写 packaging.json 再落盘，
    # 手里这份 data（以及它的 chapters）还是重算之前的
    chapters = [c for c in (data.get("chapters") or []) if isinstance(c, dict)]
    text = build_content_text(project, data)
    cover_src = project.cover
    will_gen = regenerate or not cover_src.is_file()

    if dry_run:
        return {"dry_run": True, "content_dir": str(project.content),
                "text": str(project.content_text), "image": str(project.content_image),
                "will_generate_cover": will_gen, "chars": len(text),
                "notes": notes}

    write_if_changed(project.content_text, text)

    if will_gen:
        try:
            generate_cover(project, mode="", force=regenerate)
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            raise RuntimeError(
                f"发布文案已经写到 {project.content_text.name}，但缩略图没出成：{exc}") from exc

    target = project.content_image
    if not target.is_file() or target.stat().st_size != cover_src.stat().st_size \
            or target.read_bytes() != cover_src.read_bytes():
        shutil.copyfile(cover_src, target)

    picked = data.get("picked", 0)
    titles = [t for t in (data.get("titles") or []) if isinstance(t, dict)]
    if not isinstance(picked, int) or not (0 <= picked < len(titles)):
        picked = 0
    head = str((titles[picked].get("text") if titles else "") or "").strip()
    _mark(project, content=str(project.content),
          content_text=str(project.content_text),
          content_image=str(target), title=head,
          generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    return {"ok": True, "content_dir": str(project.content),
            "text": str(project.content_text), "image": str(target),
            "title": head, "chars": len(text), "titles": len(titles),
            "chapters": len(chapters),
            "chapters_timed": sum(1 for c in chapters if c.get("timecode")),
            "generated_cover": will_gen,
            "image_mb": round(target.stat().st_size / 1024 / 1024, 2),
            "notes": [n for n in notes if n]}


def refresh_content_text(project: Project) -> bool:
    """只重写 `content/发布文案.txt`，不碰图、不调 API。返回是否真的改动了。

    什么时候用：换了一条标题（`picked`）、改了导语——文本变了但图不用重出。
    还没一键生成过（content/ 里没这个文件）就直接返回 False：不凭空造一个半成品目录。
    """
    if not project.content_text.is_file():
        return False
    return write_if_changed(project.content_text, build_content_text(project))


# ---------------------------------------------------------------- 入口

def run(project: Project, *, dry_run: bool = False, force: bool = False,
        image: bool = False, mode: str = "", pick: int = -1,
        cover_set: int = -1) -> dict:
    """三态落盘驱动：拼 Prompt → 有 raw 就校验落盘 → 无 raw 就停下来等人。

    只用 llmstage，不调任何 LLM API：包装的提示词质量占了结果的一大半，
    值得人肉挑模型、来回试（`llm.mode` 只作用于 polish / shots）。
    """
    res = llmstage.drive(project, "packaging",
                        build_prompt=lambda: build_prompt(project),
                        has_final=project.packaging.is_file(),
                        dry_run=dry_run, force=force)
    if image and res.get("status") == "done" and not dry_run:
        res["cover"] = generate_cover(project, mode=mode, pick=pick,
                                      cover_set=cover_set, force=force)
    return res
