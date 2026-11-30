"""S1 洗稿：原始故事 → 沉稳电台文稿（纯口播流）。

**两个模式（2026-11-22）**：

- **改写**（默认，`polish <名>`）：有原始故事 `source.txt`，让 LLM 重写。下面的字数
  规则、事实规则、口语规则全部适用。
- **原创**（`polish <名> --original`）：稿件已经由上游（选题→写书）写好，这里只做
  归一化 + 体检 + 写定稿，**不调 LLM、不比对原文**。字数下限与事实锁定不适用，
  换成「口语绝对值项 + 跨剧自查重 + 年代穿帮反扫」。见 `finalize_original()`。

**字数规则（改写模式，用户口径）**：不设目标字数、不设上限，成稿比原文多多少都行；
唯一硬约束是成稿中文字符数 >= 原始故事中文字符数（「比原文多就行，不能少」）。
字数不足时拒绝写定稿，但 LLM 原文已先落进 raw/，补几句重跑即可。

**事实规则（2026-11-18 新增）**：改字可以，改事实不行。`factcheck.scan()` 拿原文对照
成稿，查姓氏自造（原文没姓氏却写"娘家姓某"）、事实数目丢失、给人物另起名——
姓氏类是硬伤，直接拒绝落盘。起因是山村那篇洗出「他媳妇娘家姓小红」（把名字当姓）。

**口语规则（同日新增）**：`oralcheck.scan()` 量听感——对白占比、碎句连串、逗号密度、
生僻典故词、说教称呼、同义重复。全部只进 `issues` 不拦落盘（文风是主观判断）。
起因是山村成稿配音"听着累"：对白 0%（原文 30.2%）、碎句连串 70.3%（原文 44.5%）、
每句逗号 3.91 个（原文 2.08）。

**默认「三态落盘」**：本模块只负责 ① 拼完整 Prompt 落 `prompts/01_polish.md`
② 校验人工/API 返回的原文并定稿成 `script.txt`。LLM 那一趟由人或 `cli` 模式跑。

三份文件各司其职：
    prompts/01_polish.md   发给 LLM 的完整 Prompt
    raw/01_polish.txt      LLM 返回原文（先落盘，未加工）
    script.txt             校验归一化后的定稿（下游只读它）

为什么不把洗稿塞给 kunrouai 那个 key：实测该 key 的 35 个模型里没有
GPT-4o/Claude/DeepSeek/豆包；只有 grok-4.6/4.7 等对话模型（chat 通道实测可用），
以及一堆图像/视频/音频模型。要严格照流程用 GPT-4o/Claude，就走三态落盘或填各家原生 API。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import dedup, factcheck, llmstage, oralcheck, rename
from .config import PROMPTS_DIR, load_raw
from .net import chat_completion
from .project import Project

# 洗稿结果里不该出现的「非旁白」痕迹
BANNED_PATTERNS = [
    (r"^#{1,6}\s", "markdown 标题"),
    (r"^\*{1,2}[^*\n]+\*{1,2}\s*$", "加粗独占行"),
    (r"^\s*(第一幕|第二幕|引言|背景|尾声|小结|以下是|重写稿|字数|【)", "小标题/标签"),
    (r"（[^）]*(提示|旁白|注|停顿)[^）]*）", "括号提示"),
    (r"\*\*[^*\n]+\*\*|__[^_\n]+__", "markdown 加粗（正文里会原样进字幕）"),
    (r"——|……", "破折号/长省略号"),
]


def char_count(text: str) -> int:
    """正文中文字符数（不含空白与标点）。原文与成稿用同一口径比较。"""
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def source_chars(project: Project, *, source_override=None) -> int:
    """原始故事的中文字符数，作为成稿的字数下限。

    source_override 与 build_prompt 保持一致：用 --source 指定了别的原文，
    下限就按那份原文算，不按工程里的 source.txt 算。
    原文缺失时返回 0 = 不做比对（不误伤只有 script.txt 的老工程）。
    """
    path = Path(source_override) if source_override else project.source
    if not path.is_file():
        return 0
    return char_count(path.read_text(encoding="utf-8-sig"))


def source_text(project: Project, *, source_override=None) -> str:
    """原始故事全文，给事实体检（factcheck）对照用。缺文件返回空串 = 不检查。"""
    path = Path(source_override) if source_override else project.source
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8-sig")


def shortfall(text: str, min_chars: int) -> int:
    """成稿比原文少多少中文字符；0 = 达标。min_chars<=0 表示不比对。"""
    if min_chars <= 0:
        return 0
    return max(0, min_chars - char_count(text))


def section_marks(text: str, *, strict: bool = False) -> list[tuple[str, str]]:
    """正文里残留的小节标记 → ``[(标记, 上下文)]``，空列表 = 干净。

    ``strict=False``（体检告警用）：出现「第N拍/章/回…」就算，宁多勿漏。
    ``strict=True``（S2 配音硬闸用）：只认「在句首、且后面紧跟分隔符」的，
    这样「他第一回合就输了」这种正常正文不会把 50 分钟的配音拦在门外。

    两种情况都先挖掉引语（`「」` `“”`）再扫：对白里说「第一回问，这房子是谁买的」
    是正常写法，不该被当成标题。
    """
    probe = re.sub(r"「[^」]*」|“[^”]*”", "　", text)
    rx = _MD_SECTION_BLOCK if strict else _MD_SECTION_LEAK
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in rx.finditer(probe):
        mark = m.group(1)
        if mark in seen:
            continue
        seen.add(mark)
        ctx = probe[max(0, m.start() - 10):m.end() + 10].replace("\n", "")
        out.append((mark, ctx))
    return out


def check_script(text: str) -> list[str]:
    """返回排版类问题列表，空列表 = 通过。这一层只警告不拦截，避免卡住人工流程。

    **字数不在这里校验**：不设固定字数目标、不设上限、也不判「偏多」；
    唯一硬约束（成稿 >= 原文）由 finalize 用 shortfall() 单独拦下。
    **事实也不在这里**：原文 ↔ 成稿的姓氏/数目/点名对照在 `factcheck.scan()`，
    其中姓氏自造是 block 级、会在 finalize 里直接拦。
    其余排版问题只列出来交给调用方判断，定稿照常落盘。
    """
    issues: list[str] = []
    lines = [x for x in text.splitlines() if x.strip()]
    if len(lines) > 1:
        issues.append(f"有 {len(lines)} 个自然段（要求全文一段、段内不换行）")
    # 引语里的「……」和「——」是"结巴、话被打断"的表现（第三条铁律允许），
    # 所以先挖掉引语内容再扫禁令，否则每份带对白的稿子都会挨一条假警告。
    probe = re.sub(r"「[^」]*」|“[^”]*”", "　", text)
    for pat, label in BANNED_PATTERNS:
        if re.search(pat, probe, flags=re.M):
            issues.append(f"疑似含{label}")
    # 成对的标记已由 strip_markdown 自动清掉；走到这里还有星号 = 落单的，
    # 不知道哪一个才是标记（可能是正文里真的写了星号），交给人判。
    if "**" in text:
        issues.append("残留落单的 `**`：成对标记已自动清掉，这一处删哪个字面星号需要人来定")
    # 小节标记兜底（2026-11-24）：strip_markdown 按「整行」清标题，但如果作者把标记
    # 和正文写在同一行（`第一拍 婚礼那天，我穿的是一件藏青色的外套`），就清不掉，
    # 结果被 TTS 念出来、还进了字幕。所以这里再扫一遍，并且挖掉引语再扫——
    # 对白里「第一回问……」是正常说法。
    leaks = section_marks(text)
    if leaks:
        shown = "、".join(dict.fromkeys(m for m, _ in leaks))
        issues.append(f"正文里像是还有小节标记（{shown}）：不是整行出现时清不掉，"
                      "确认这几个字该不该念出来")
    return issues


#: 正文里的**内联** markdown 标记 → 只留文字。
#: 顺序有讲究：先三连星、再双星，否则 `***粗斜***` 会被双星规则啃掉一半。
_MD_INLINE = (
    (re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", re.S), "粗斜体"),
    (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.S), "加粗"),
    (re.compile(r"(?<![0-9A-Za-z_])__(?=\S)(.+?)(?<=\S)__(?![0-9A-Za-z_])", re.S), "加粗"),
    (re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S), "删除线"),
    (re.compile(r"`([^`\n]+)`"), "行内代码"),
    (re.compile(r"!?\[([^\]\n]*)\]\([^)\n]*\)"), "链接"),
)
#: ATX 标题行（`# 书名` / `## 第一拍`）。整行是标题而不是正文，默认整行丢掉。
_MD_ATX = re.compile(r"^\s{0,3}(#{1,6})\s*(.*?)\s*#*\s*$")
#: 行首非标题标记（`>` 引用 / `- ` 列表）：只去掉标记本身，内容留下。
_MD_LINE_HEAD = re.compile(r"^\s{0,3}(?:>\s?|[-*+]\s+)")
#: 整行分隔线 `---` / `***` / `___`。
_MD_RULE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
#: 小节标记的「骨架」：`第N拍/章/回/幕/场/集/节/部/篇/卷/讲/课`。
#: 单独提出来，是因为整行判定、行首判定、残留扫描三处要用同一个口径，
#: 曾经三处各写一份，结果扩了一处漏了另两处。
_SEC_MARK = (r"第[0-9０-９零〇一二三四五六七八九十百千万两]+"
             r"(?:章|节|回|拍|幕|场|集|部|篇|卷|讲|课|单元|部分)")

#: 整行纯小节标记：`1.` `一、` `（一）` `三` `第N拍/章/回…`、楔子/尾声之类。
#: 2026-11-24 扩项：原来只认 `第N章`，《房本上的名字》的 `## 第一拍` 剥掉 `##`
#: 之后没被认出来，于是「第一拍」被接进正文、被 TTS 念出来、还被切进字幕。
#: 只认「整行就是它」，所以裸数字限制在 1~4 字，免得把「十年」这种整行正文吃掉。
_MD_SECTION = re.compile(
    r"^(?:"
    r"[0-9０-９]+[.、．]?"
    r"|[（(][0-9０-９一二三四五六七八九十百千]+[)）]"
    r"|[一二三四五六七八九十百千]{1,4}[、.．]"
    r"|[一二三四五六七八九十百千]{1,4}"
    r"|" + _SEC_MARK +
    r"|序章|序言|楔子|引子|尾声|后记|终章|前言"
    r")\s*$")

#: 整行被括号包住（`【第一拍】` / `（三个月后）` / `[楔子]`）。
#: 故意不含 「」『』《》：那是引语和书名，整行存在时多半是正文/物件，见 `_MD_TITLE_WRAP`。
_MD_WRAP = re.compile(r"^(【|〔|\[|（|\()\s*(.*?)\s*(】|〕|\]|）|\))\s*$")
#: 整行被书名号包住（`《房本上的名字》`）：书名或物名，不是旁白。
_MD_TITLE_WRAP = re.compile(r"^《\s*(.*?)\s*》\s*$")

#: 行首小节标记后直接接正文（`第一拍：婚礼那天…` / `第一拍 婚礼那天…`）。
#: 只剥标记、正文留下；标记后面必须真有个分隔符，否则
#: 「第一回合他就输了」这种正文会被误切掉开头。
_MD_SECTION_HEAD = re.compile(r"^(" + _SEC_MARK + r")\s*(?:[：:、，,．.\-—｜|]|\s)\s*(.*)$")

#: 英文小节行：`Chapter 1` / `Part II: ...` / `EPISODE 3`。
_MD_EN_SECTION = re.compile(
    r"^(?:chapter|part|section|act|scene|episode|volume|book)\b\.?\s*"
    r"(?:[0-9]+|[IVXLCDM]+)\b\s*(?:[：:.\-—]|\s)?\s*(.*)$", re.I)
#: 整行只有一个罗马数字（`III` / `IV.`）。只认大写，小写 `i` 太容易是正文。
_MD_ROMAN = re.compile(r"^[IVXLCDM]{1,7}\.?\s*$")

#: 夹在正文中间的小节标记（整行时由 `_MD_SECTION` 清掉，混在行内只会被念出来）。
#: 宽松版：出现就算，给体检告警用。
_MD_SECTION_LEAK = re.compile("(" + _SEC_MARK + ")")
#: 严格版：只认「在句首、后面紧跟分隔符」，给 S2 硬闸用。
#: 宽松版会把「他第一回合就输了」也算进去，拿它拦配音会误伤正常正文。
_MD_SECTION_BLOCK = re.compile(
    r"(?:^|[。！？…」”\n])\s*(?:【|〔|\[|（|\()?\s*(" + _SEC_MARK + r")"
    r"\s*(?:】|〕|\]|）|\))?\s*(?:[：:、，,．.\-—｜|]|\s|$)")


def _looks_like_body(s: str) -> bool:
    """一行以 `#` 开头的文字，是「正文被误加了标记」还是「真的标题」？

    只判两件事：够长（>= 24 字）、且以句末标点收尾。标题几乎不会这样写，
    正文几乎一定这样写。判错的代价是「漏删一个标题」或「多留一句话」，
    都比「整段正文被当标题删掉」轻，所以宁可偏向保留。
    """
    return len(s) >= 24 and s[-1] in "。！？…」”\"'"


def _looks_like_label(s: str) -> bool:
    """括号/书名号里包着的那一小段，是「标签」还是「正文」？

    短（<= 20 字）且不以句末标点收尾的，按标签处理（`（三个月后）`、`《房本上的名字》`）；
    其余按正文处理，只脱壳、字全留。判据和 `_looks_like_body` 反着来，同样是宁可留。
    """
    return len(s) <= 20 and (not s or s[-1] not in "。！？…")


def strip_markdown(text: str, findings: list[str] | None = None) -> str:
    """去掉正文里的 markdown 标记，只留文字。**在 `normalize_script` 里自动跑。**

    起因（2026-11-22）：《楼下的车》`script.txt` 里混进 2 对 `**`（`**限期腾房通知**`、
    `**出让人周长顺（签字）**`）。这类标记在正文里只有一个下场——原样进字幕，
    然后被剪映当普通字符渲染出来。上游（写稿工具 / LLM）已经禁过一次，
    但提示词约束一定会漏，所以这里做程序兜底：**不靠上游记得，靠落盘时必过**。

    2026-11-24 补一次事故：《房本上的名字》的稿件是作者按「拍」分节的 markdown
    （`# 书名` + `## 第一拍` + 正文）。旧逻辑只认 `第N章`，`## 第一拍` 剥掉 `##`
    之后「第一拍」没被认成小节，于是被接进正文——书名和十个「第N拍」全都被
    TTS 念了出来、还切成了字幕。所以现在：

    - **任何 ATX 标题行（`#` 开头）整行丢弃**，不管它叫「第一拍」还是「婚礼那天」；
      唯一例外是「长 + 带句末标点」的，按正文误加标记处理，只脱 `#` 不丢字；
    - 没有 `#` 的裸小节行（作者直接写「第一拍」一行）按 `_MD_SECTION` 整行丢弃；
    - 整行被括号/书名号包住的短标签（`【第一拍】`、`（三个月后）`、`《房本上的名字》`）整行丢弃；
    - 小节标记后直接接正文的（`第一拍：婚礼那天…`），只剥标记、正文留下；
    - 英文小节行（`Chapter 1` / `Part II`）与整行罗马数字，同上。

    其余只剥「明确的标记」，不猜内容：

    - 成对的内联标记（`**粗**` `__粗__` `***粗斜***` `~~删~~` `` `码` `` `[文](链)`）→ 留文字；
    - 行首 `>` / `- ` → 去掉标记本身，内容留下；
    - 整行 `---`、以及整行只有 `1.` / `第N章` 的小节行 → 整行丢弃（本流程要求全文一段）。

    以下情况**故意不处理**，交由 `check_script` 报警而不是猜：
    落单的 `**`（无法判断该删哪个）、单星号斜体（中文里多半是字面符号）、
    正文中间的字面 `_`（可能是文件名）。

    findings 传入列表时，被清掉的东西按类型计数追加进去，标题行还会列出原文，
    让用户看得见"到底删了什么"。
    """
    kept: list[str] = []
    hits: dict[str, int] = {}
    dropped: list[str] = []

    def bump(label: str, n: int = 1) -> None:
        hits[label] = hits.get(label, 0) + n

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if _MD_RULE.match(s):
            bump("分隔线", 1)
            continue
        atx = _MD_ATX.match(s)
        if atx:
            head = atx.group(2).strip()
            if head and _looks_like_body(head) and not _MD_SECTION.match(head):
                # 正文被误加了 `#`：只脱标记，字全部留下
                s = head
                bump("行首标记", 1)
            else:
                if head:
                    bump("标题行", 1)
                    dropped.append(head)
                else:
                    bump("分隔线", 1)
                continue
        elif _MD_LINE_HEAD.match(s):
            s = _MD_LINE_HEAD.sub("", s, count=1).strip()
            if not s:
                continue
            bump("行首标记", 1)

        # ---- 2026-11-24 补的三种写法：既不带 `#`、也不是整行裸标记 ----
        # 起因是同一部剧的稿子里，作者这一版把「第一拍」写成了 `【第一拍】` /
        # `第一拍：婚礼那天…`，旧逻辑认不出，标题照样被念进了成片。
        # 1) 整行被括号包住：【第一拍】/（三个月后）/ [楔子]
        wrap = _MD_WRAP.match(s)
        if wrap:
            inner = wrap.group(2).strip()
            if _MD_SECTION.match(inner) or _looks_like_label(inner):
                bump("括号标题", 1)
                dropped.append(inner or s)
                continue
            s = inner                      # 长句被包住 → 只脱壳，字留全
            bump("括号包裹", 1)
        # 2) 整行只有书名：《房本上的名字》——书名/物名，不是旁白
        title = _MD_TITLE_WRAP.match(s)
        if title and _looks_like_label(title.group(1).strip()):
            bump("书名号标题", 1)
            dropped.append(title.group(1).strip())
            continue
        # 3) 小节标记后面直接接正文：剥标记，正文留下
        lead = _MD_SECTION_HEAD.match(s)
        if lead:
            bump("小节前缀", 1)
            dropped.append(lead.group(1))
            s = lead.group(2).strip()
            if not s:
                continue
        # 4) 英文 / 罗马数字小节行
        en = _MD_EN_SECTION.match(s)
        if en:
            rest = en.group(1).strip()
            if _looks_like_label(rest):
                bump("英文小节", 1)
                dropped.append(s)
                continue
            bump("小节前缀", 1)
            dropped.append(s)
            s = rest
        if _MD_ROMAN.match(s):
            bump("罗马数字小节", 1)
            dropped.append(s)
            continue

        if _MD_SECTION.match(s):
            bump("小节标记", 1)
            continue
        for rx, label in _MD_INLINE:
            s, n = rx.subn(lambda m: m.group(1), s)
            if n:
                bump(label, n)
        kept.append(s)

    if findings is not None and hits:
        unit = {"行首标记": "行", "小节标记": "行", "标题行": "行", "分隔线": "行",
                "括号标题": "行", "括号包裹": "行", "书名号标题": "行",
                "小节前缀": "处", "英文小节": "行", "罗马数字小节": "行"}
        detail = "、".join(f"{k} {v} {unit.get(k, '处')}" for k, v in hits.items())
        msg = (f"已自动清掉 markdown 标记（{detail}）；"
               "正文只留纯文字，标记不进字幕。")
        if dropped:
            shown = "、".join(f"「{x}」" for x in dropped[:6])
            more = f" 等共 {len(dropped)} 行" if len(dropped) > 6 else ""
            msg += f"\n  丢掉的行：{shown}{more}"
        findings.append(msg)
    return "\n".join(kept)


def normalize_script(text: str, findings: list[str] | None = None) -> str:
    """剥掉代码块围栏、markdown 标记、首尾空行，把段内换行接回一句。

    markdown 剥离放在接换行**之前**：小节标记是整行，先按行判掉，
    否则 `###1.` 会被接成 `###1.我们家……` 那种既不是标题也不是正文的东西。
    """
    text = text.strip()
    text = re.sub(r"^```(?:text|markdown|txt)?\s*|\s*```$", "", text, flags=re.I | re.M)
    if "```" in text:
        # 夹在中间的围栏（模型常把整篇分几块贴）也一并去掉，免得它进字幕
        text = re.sub(r"^\s*```[A-Za-z]*\s*$", "", text, flags=re.M)
    text = strip_markdown(text, findings)
    # 段内硬换行接成一句；空行分段也一并接掉（本流程要求全文一段）
    text = re.sub(r"\s*\n\s*", "", text)
    return text.strip()


def build_prompt(project: Project, *, source_override=None) -> str:
    """拼完整 Prompt。每次都重拼，不复用旧快照（抄 pages.py:1170）。

    **有 rename.json 时用别名原文**：人名地名已经换过，直接让 LLM 按新名写，
    下游 factcheck / dedup 也对着别名版比对，整条链路一个口径。
    """
    src_path = Path(source_override) if source_override else project.source
    project.require(src_path)
    source = src_path.read_text(encoding="utf-8-sig").strip()
    source = rename.alias_text(project, source)
    template = (PROMPTS_DIR / "01_polish.md").read_text(encoding="utf-8")
    return template + "\n" + source


def finalize(project: Project, raw: str, *, force: bool = False,
             source_override=None) -> dict:
    """校验 LLM 原文 → 归一化 → 写定稿 script.txt → 标记状态。

    调用方（llmstage.check / llmstage.drive / API 模式）保证原文已经落进 raw/，
    所以字数不足时抛错也不会丢人工粘回来的那一份。

    字数规则：不设目标、不设上限，成稿中文字符数必须 >= 原始故事；
    少于原文且未勾 --force 时拒绝写定稿（硬拦截），--force 可人工绕过并留警告。

    事实体检（`factcheck.scan`，2026-11-18 新增）：原文 ↔ 成稿对照姓氏、数目、点名。
    "block" 级（原文没姓氏却写出"娘家姓某"这类自造事实）**直接拒绝落盘**，
    `--force` 可绕过并留 ⚠；"warn" 级只进 issues，不拦。
    """
    md_notes: list[str] = []
    text = normalize_script(raw, findings=md_notes)
    if not text:
        raise ValueError("洗稿结果归一化后是空的，检查 LLM 返回内容")

    # 上线冻结：定稿写的是 script.txt，而下游配音/分镜/成片全部基于它。
    # 已上线的稿件再洗一次，等于把发布中的正文换掉，网上那一版收不回来。
    # 要重做必须先显式解冻，不能靠"记得别点"。
    pub = project.published()
    if pub and not force:
        raise ValueError(
            f"这本 {pub['at'][:10]} 已经上线，稿件已冻结，不能再写定稿。\n"
            "  确实要重做（会与已发布版本不一致），先解冻：\n"
            f"  py -m silver_radio publish {project.root.name} --undo\n"
            "  只是想在别处试一版，请新建工程，不要动这一本。")
    if pub:
        text_issues_prefix = f"⚠ 已上线仍强制改写定稿（上线于 {pub['at'][:10]}）"
    else:
        text_issues_prefix = ""

    n = char_count(text)
    # 基准一律用**别名原文**：改名之后，原始 source.txt 里那些名字在成稿里已经不存在，
    # 再拿它当基准，factcheck 会全量误报"凭空造姓"，字数下限也会算错。
    source = source_text(project, source_override=source_override)
    if source:
        source = rename.alias_text(project, source)
    src = char_count(source) if source else 0
    gap = shortfall(text, src)
    issues = md_notes + check_script(text)
    if text_issues_prefix:
        issues.insert(0, text_issues_prefix)

    # 事实体检：先跑，block 级优先于字数报警（事实错了，字数够也没用）
    facts = factcheck.scan(source, text)
    blocks = [msg for level, msg in facts if level == "block"]
    warns = [msg for level, msg in facts if level == "warn"]
    if blocks and not force:
        raise ValueError(
            "洗稿改动了原文的事实（这是硬伤，不是文风问题）：\n  - "
            + "\n  - ".join(blocks)
            + "\n原文已完整留在 raw/，把这几处改回原文口径后重新落盘即可；"
              "确认要收这份稿，可加 --force。")
    if blocks:
        issues.extend("⚠ 已强制落盘：" + b for b in blocks)
    issues.extend(warns)

    # 去同质化体检（2026-11-19 新增）：和原稿的连续字重合太高，说明这一版是"改写"
    # 而不是"重写"——句子骨架还在，平台判重会直接命中。block 级拒绝落盘。
    # 返工不是再改一遍：走 rework，抽骨架后从零重写那一段（重写时看不到原文）。
    dedup_found = dedup.scan(source, text)
    dblocks = [msg for level, msg in dedup_found if level == "block"]
    if dblocks and not force:
        raise ValueError(
            "这一版和原稿重合过高（是改写，不是重写）：\n  - "
            + "\n  - ".join(dblocks)
            + "\n原文已完整留在 raw/。先体检定位要返工的段：\n"
            f"  py -m silver_radio dedup {project.root.name}\n"
            f"  py -m silver_radio rework {project.root.name} --seg N\n"
            "确认要收这一版，可加 --force。")
    if dblocks:
        issues.extend("⚠ 已强制落盘（重合过高）：" + b for b in dblocks)
    issues.extend(msg for level, msg in dedup_found if level == "warn")

    # 口语体检（2026-11-18 新增）：量"像不像说书人在说话"——对白有没有丢、
    # 是不是比原文更碎、逗号密不密、有没有生僻典故词与说教称呼。
    # 全部只进 issues，从不拦落盘：文风是主观的，拦了只会把人卡死。
    issues.extend(msg for _level, msg in oralcheck.scan(text, source))

    if src <= 0:
        issues.insert(0, "未找到原始故事 source.txt，字数下限未比对（不设目标字数）")
    if gap:
        if not force:
            raise ValueError(
                f"洗稿字数少于原始故事：成稿 {n} 字，原文 {src} 字，还差 {gap} 字。"
                "字数不设上限、也不要求某个目标值，但不能比原文少。"
                "原文已完整留在 raw/，补写几句后重新落盘即可；"
                "确实要收这份短稿，可加 --force 绕过。")
        issues.insert(0, f"⚠ 已强制落盘：成稿 {n} 字比原文 {src} 字少 {gap} 字")

    project.script.write_text(text, encoding="utf-8")
    project.mark("polish", chars=n, source_chars=src, min_chars=src,
                 issues=issues, mode="agent", force=force)
    return {"chars": n, "source_chars": src, "min_chars": src,
            "issues": issues, "script": str(project.script),
            "warning": ("校验有问题，建议按提示修正 raw/ 后重跑：\n  - " + "\n  - ".join(issues))
                       if issues else ""}


def original_input(project: Project, from_path=None) -> tuple[Path, str]:
    """原创模式的输入从哪来。

    优先级：`--from <文件>` > 工程里的 `script.txt` > `input/<剧名>.txt`。

    为什么 `script.txt` 优先于 `input/`：`--original` 的语义是「这份稿子已经写好了，
    就地归一+体检」。工程里已有定稿时，默认动作绝不能用 input/ 里那份原始稿把它盖掉
    （那是「重洗」而不是「体检」）。要换稿就显式 `--from`。
    """
    if from_path:
        path = Path(from_path)
        if not path.is_file():
            raise FileNotFoundError(f"--from 指定的文件不存在：{path}")
        return path, path.read_text(encoding="utf-8-sig")
    if project.script.is_file():
        return project.script, project.script.read_text(encoding="utf-8-sig")
    from .project import story_for

    seed = story_for(project.name)
    if seed is not None and seed.is_file():
        return seed, seed.read_text(encoding="utf-8-sig")
    raise FileNotFoundError(
        f"原创模式没有输入：{project.script} 与 input/ 下都没找到这个故事的稿子。"
        "用 --from <文件> 指定要体检并落盘的那份正文。")


#: 原创稿必须注明的来源（Phase A，2026-11-30）：没有来源，GPT 写的稿 / 网上抄的稿
#: 和原创稿在程序眼里一模一样，平台判「无原创附加值」时无从辩护。
#: 写法：在文稿开头或 source.txt 里写一行「来源：原创 / 改编 / 新闻 / 公共领域」
#: （英文 Source: original / adapted / news / public domain 也认）。
_SOURCE_RE = re.compile(
    r"来源\s*[：:]\s*(原创|改编|新闻|公共领域)"
    r"|Source\s*:\s*(original|adapted|news|public domain)",
    re.I)


def _find_source_declaration(*texts: str) -> str:
    """在若干份文本里找来源声明，返回命中的来源词，没找到返回空串。"""
    for t in texts:
        if not t:
            continue
        m = _SOURCE_RE.search(t)
        if m:
            return next(g for g in m.groups() if g)
    return ""


def finalize_original(project: Project, *, from_path=None, force: bool = False,
                      dry_run: bool = False) -> dict:
    """原创模式定稿：归一 → 体检 → 写 script.txt。**不调 LLM、不比对原文。**

    与 `finalize()` 的区别只有一件事：这里没有「原文」这个概念，所以

    - 字数下限不查（不设目标字数，也没得比）；
    - `factcheck`（姓氏/数目对照原文）不跑；
    - `dedup.scan`（与原文重合）换成 `dedup.cross_scan`（与其他剧的成稿重合）；
    - 新增 `era_forbidden` 反扫：profile 声明的年代穿帮词命中就 warn。

    Phase A（2026-11-30）新增两道硬拦（`--force` 可显式绕过并留痕，
    其余体检结果仍全部进 `issues` 不当硬拦）：

    - **来源声明**：文稿开头或 source.txt 里必须写「来源：原创 / 改编 / 新闻 /
      公共领域」，没有就拒绝落盘——没有来源，GPT 稿 / 抄稿和原创稿无法区分。
    - **跨剧长段重合**：`cross_scan` 命中 ≥60 字连续重合即 block，拒绝落盘。

    体检结果全部进 `issues`，**不当硬拦**：`check_script` 在这一层历来只警告
    （见它的 docstring），原创稿因为一个破折号被卡死是最糟的体验。已上线冻结照旧拦。
    """
    path, raw = original_input(project, from_path)
    md_notes: list[str] = []
    text = normalize_script(raw, findings=md_notes)
    if not text:
        raise ValueError(f"{path} 归一化后是空的，检查这份文稿")

    # Phase A 硬拦 1：来源声明。查输入原文、归一化后的文稿、工程 source.txt
    # 三处（归一化会把换行接掉，来源行可能不在开头，简单字符串匹配即可）。
    _source_text = ""
    try:
        if project.source.is_file():
            _source_text = project.source.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        _source_text = ""
    _declared = _find_source_declaration(raw, text, _source_text)
    if not _declared and not force:
        raise ValueError(
            "原创稿缺来源声明，拒绝落盘：文稿开头或 source.txt 里必须写一行\n"
            "  「来源：原创 / 改编 / 新闻 / 公共领域」"
            "（英文 Source: original / adapted / news / public domain 也认）。\n"
            "  没有来源，GPT 写的稿 / 网上抄的稿和原创稿无法区分，"
            "平台判「无原创附加值」时无从辩护。确认要收这份稿，可加 --force。")

    pub = project.published()
    if pub and not force:
        raise ValueError(
            f"这本 {pub['at'][:10]} 已经上线，稿件已冻结，不能再写定稿。\n"
            "  确实要重做（会与已发布版本不一致），先解冻：\n"
            f"  py -m silver_radio publish {project.root.name} --undo")

    issues: list[str] = []
    if pub:
        issues.append(f"⚠ 已上线仍强制重写定稿（上线于 {pub['at'][:10]}）")
    issues.extend(md_notes)
    issues.extend(check_script(text))

    # 口语体检的绝对值项（对白处数 / 逗号密度 / 碎句连串）。传空源 = 不与原文比，
    # 只判「听感底线」——这正是原创稿能用的那一半。
    issues.extend(msg for _level, msg in oralcheck.scan(text, ""))

    # 跨剧自查重：原创没有原稿可比，但「同一个故事换个名字又写一遍」仍会发生。
    # Phase A 硬拦 2：cross_scan 命中 ≥60 字连续重合即 block，拒绝落盘；
    # --force 可显式放行（系列共用开场白时用），并留痕。
    _cross = dedup.cross_scan(text, project.root.name)
    _cross_blocks = [msg for level, msg in _cross if level == "block"]
    if _cross_blocks and not force:
        raise ValueError(
            "原创稿与别的剧有长段连续重合（≥60 字），拒绝落盘：\n  - "
            + "\n  - ".join(_cross_blocks)
            + "\n同一个故事换名重写，平台判重会直接命中。改措辞重写那一段，"
            "或确认是系列共用的开场白/人物自我介绍后加 --force 显式放行。")
    if _cross_blocks:
        issues.extend("⚠ 已强制落盘（跨剧长段重合）：" + b for b in _cross_blocks)
    issues.extend(msg for level, msg in _cross if level != "block")

    # 时代穿帮反扫：profile 里声明的年代不可能出现的物件。
    from . import shot_profile

    prof = shot_profile.from_config()
    era: list[tuple[str, str]] = []
    if prof:
        era = shot_profile.scan_era(prof, [("稿件", text)])
        for where, words in era:
            issues.append(
                f"{where}里出现《{prof.label}》不该有的物件：{words}"
                "（可能是在写「以今人视角回望」的引子；确认无误可忽略）")

    n = char_count(text)
    same = project.script.is_file() and project.script.read_text(
        encoding="utf-8-sig").strip() == text
    res = {
        "mode": "original",
        "input": str(path),
        "chars": n,
        "issues": issues,
        "dry_run": dry_run,
        "unchanged": bool(same),
        "profile": prof.name if prof else "",
        "warning": ("体检有问题，建议按提示修正后重跑：\n  - " + "\n  - ".join(issues))
                   if issues else "",
    }
    if dry_run:
        return res

    project.script.write_text(text, encoding="utf-8")
    project.mark("polish", chars=n, source_chars=0, mode="original",
                 issues=issues, force=force,
                 input=str(path), profile=res["profile"])
    res["script"] = str(project.script)
    return res


def run(project: Project, *, dry_run: bool = False, source_override=None,
        force: bool = False, original: bool = False, rewrite: bool = False,
        from_path=None) -> dict:
    """S1 入口。

    `original=True`（CLI `polish --original`）走**原创模式**：稿件已经在外面写好了
    （选题→写书那一步），这里只做「归一 + 体检 + 写定稿」，不调任何 LLM、不花钱。
    为什么单独一条路：原创稿没有「原文」可对照，`build_prompt` 的 `require(source)`
    会让流程根本起不来；而字数下限、事实锁定、与原文重合度这三道关卡本来也都只对
    「改写」有意义。

    `rewrite=True`（CLI `polish --rewrite`）是**覆盖 script.txt 的显式许可**。
    v2 起，`script.txt` 已存在时：
    - `api` / `cli` 模式**直接拒绝**（不拒绝就是花一次 API 钱、把已定稿覆盖掉，
      下游配音/分镜/成片全部对不上，而且没有任何提示）；
    - `agent` 模式只拼 Prompt、不落盘（`llmstage.drive` 的 skipped 分支），
      要真落盘同样得 `--force` 或 `--rewrite`。

    为什么要在这一步设闸：2026-11 有过一次「想看看 Prompt 长什么样，敲了
    `polish <剧>`，script.txt 被悄悄换掉」——Prompt 和定稿是两件事，不能因为
    敲了一条不花钱的命令就把稿子改掉。
    """
    if original:
        if source_override:
            raise ValueError(
                "--original 与 --source 互斥：原创模式没有「原文」可对照。"
                "要用某份现成文稿当输入，请用 --from <文件>")
        return finalize_original(project, from_path=from_path, force=force,
                                 dry_run=dry_run)

    cfg = load_raw()
    mode = cfg["llm"].get("mode", "agent")

    if mode not in ("api", "cli"):
        return llmstage.drive(
            project, "polish",
            build_prompt=lambda: build_prompt(project, source_override=source_override),
            has_final=project.script.is_file(),
            dry_run=dry_run, force=force or rewrite,
            source_override=source_override,
        )

    # api / cli：直接调 OpenAI 兼容通道。原文同样落盘存档，走同一套校验与定稿。
    # 闸门放在调 API **之前**：这里一旦跑起来就是花钱 + 覆盖定稿，事后再拦没意义。
    if project.script.is_file() and not (force or rewrite) and not dry_run:
        raise ValueError(
            f"{project.script} 已存在，重跑 S1 会覆盖它，"
            "下游配音 / 分镜 / 成片会全部对不上。\n"
            "  确实要重写：加 --rewrite（或 --force）。\n"
            "  稿件已经写好、只想归一化落盘：用 --original。\n"
            "  只想看看 Prompt：加 --dry-run。")
    prompt = build_prompt(project, source_override=source_override)
    project.save_prompt("polish", prompt)
    if dry_run:
        return {"mode": mode, "model": cfg["llm"]["polish"]["model"], "dry_run": True,
                "prompt": str(project.prompt_path("polish"))}
    p = cfg["llm"]["polish"]
    raw = chat_completion(
        base_url=p["base_url"], api_key=p["api_key"], model=p["model"],
        messages=[{"role": "user", "content": prompt}],
        temperature=p.get("temperature", 0.7),
        max_tokens=p.get("max_tokens", 16000),
        timeout_s=p.get("timeout_s", 600),
    )
    project.save_raw("polish", raw)
    return {"mode": mode,
            **finalize(project, raw, force=force,
                       source_override=source_override),
            "raw": str(project.raw_path("polish"))}
