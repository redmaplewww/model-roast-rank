"""Bilingual (Chinese + English) local sentiment rules for model roast/praise scoring.

Runs 100% locally with zero network calls and zero token cost.
Designed for high precision on real coding-agent conversations:
- Strips code blocks, inline code, URLs, and pasted stack traces before matching
- Ignores system-injected prompts and long pasted specifications/logs
- Flags sarcasm/mixed/borderline utterances as `ambiguous` for optional local review
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Patterns that strip pasted code / logs / noise before sentiment matching
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.M)
_INLINE_CODE_RE = re.compile(r"`[^`\n]{1,200}`")
_URL_RE = re.compile(r"https?://\S+", re.I)
_XML_TAG_BLOCK_RE = re.compile(
    r"<(?:SYSTEM_MESSAGE|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|environment_context|"
    r"INSTRUCTIONS|permissions instructions|system-reminder)[^>]*>[\s\S]*?</[^>]+>",
    re.I,
)
_USER_REQ_OPEN_RE = re.compile(r"</?USER_REQUEST>", re.I)
_STACK_LINE_RE = re.compile(
    r"^\s*(?:Traceback|File \"|at [A-Za-z0-9_.$]+\(|Exception:|Error:|Caused by:|"
    r"Command exited with code|INFO |WARN |ERROR |DEBUG |\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2})",
    re.M,
)

# Meta-discussion guard: user is talking ABOUT building a roast/praise classifier, not scolding the model
_META_SPEC_RE = re.compile(
    r"(?:开喷和表扬|统计对不同模型|模型排名|脱敏|情感分类|sentiment|roast_count|praise_count)",
    re.I,
)

# --- Strong Roast (开喷) patterns ---
ROAST_STRONG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("zh_profanity", re.compile(
        r"(?:傻逼|沙雕|弱智|智障|人工智障|脑残|脑瘫|白痴|蠢死了|太蠢|真蠢|笨死了|废物|垃圾模型|真垃圾|太垃圾|"
        r"一坨|答辩|狗屎|草泥马|操你|妈的|他妈的|特么|尼玛|我操|卧槽.*?(?:错|烂|傻|笨|改坏|炸|丢|删|丑)|"
        r"什么玩意|什么鬼东西|搞什么鬼|搞什么飞机|干鸡毛|有病吧|降智|退化了|变傻了|变蠢了|拉胯|拉跨|稀烂|烂透了|"
        r"哪个脑子|没长脑子|动动脑子|脑子(?:进水|有坑|瓦特)|滚蛋|真服了你)"
    )),
    # Lowercase pinyin profanity (avoids false positives on uppercase scientific acronyms like TMD / SB)
    ("zh_pinyin_profanity", re.compile(
        r"(?<![A-Za-z0-9_])(?:sb|cnm|nmsl|tmd|nmd|wcnm|rnm|ctmd|mmp|mlgb)(?![A-Za-z0-9_])"
    )),
    ("zh_reproach", re.compile(
        r"(?:胡说八道|一本正经.*?胡说|又在瞎编|瞎编|瞎写|瞎改|乱改|瞎搞|胡搞|乱搞|瞎整|瞎弄|改坏了|越改越差|越改越烂|"
        r"完全不对|根本不对|全错了|又错了|怎么又错|还是错的|答非所问|牛头不对马嘴|"
        r"(?:完全|根本|都|太|还是|真)?不合格|无法接受|不能接受|难以接受|"
        r"(?:全部|推倒)重做|推倒重来|重做一遍|吹偏了|写偏了|跑偏了|理解偏了|"
        r"太丑了|丑死了|丑爆了|看不下去|一团糟|别废话|废话太多|效率(?:太|极)?低|糊弄|敷衍|别偷懒|造假|忽悠|"
        r"你到底在干(?:嘛|什么)|你在写什么|看都没看|不看代码|没看清|说了多少遍|跟你说过|"
        r"听不懂(?:人话)?|看不懂(?:人话|需求|中文)?|你能不能不要|到底是什么东西让你|"
        r"别自作主张|谁让你改|别乱动|彻底崩了|把.*?搞砸了|越帮越忙|一点用没有|毫无用处|AI味(?:过|太)重)"
    )),
    ("en_profanity_roast", re.compile(
        r"\b(?:stupid|idiot|idiotic|moron|useless|garbage|trash|bullshit|wtf|what the hell|"
        r"what the fuck|fucking (?:wrong|broken|useless|stupid)|braindead|dumb(?:ass)?|"
        r"horrible|terrible|pathetic|abysmal|completely useless|unacceptable)\b",
        re.I,
    )),
    ("en_reproach", re.compile(
        r"\b(?:you broke|broke everything|still broken|completely wrong|totally wrong|"
        r"stop hallucinating|you(?:'re| are) hallucinating|made it worse|"
        r"ignored my instructions|didn't read|did not read|why did you delete|"
        r"stop making things up|nonsense|not what i asked|redo (?:this|it|everything))\b",
        re.I,
    )),
]

# --- Strong Praise (表扬) patterns ---
PRAISE_STRONG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("zh_praise_strong", re.compile(
        r"(?:牛逼|牛批|牛蛙|真牛|太牛|(?<![a-z0-9])nb(?![a-z0-9])|"
        r"(?<![感味性度])(?:太强了|真强|好强|强啊)|神了|真神|"
        r"绝了|太绝了|惊艳|(?:很|太|真|好|挺|非常|超)丝滑|"
        r"(?<!不那么)(?<!不够)(?<!并不)(?<!不)完美|一次过|一把过|一遍过|一次成功|太爽了|真爽|"
        r"真好用|太好用|给力|太给力|厉害了|真厉害|太厉害|干得漂亮|做得好|写得真好|写得太好|"
        r"很稳|非常稳|太靠谱|真靠谱|真香|满分|赞爆|点赞|表扬|夸一下|漂亮！|帅呆|起飞)"
    )),
    ("zh_praise_warm", re.compile(
        r"(?:(?<!不)(?<!没)(?<!并不)(?<!收益还)(?<!还)不错(?:啊|呀|哦|！|!|，|,|$)|"
        r"很好用|非常好|特别好|相当好|很棒|太棒了|真棒|非常棒|挺棒的|"
        r"很聪明|真聪明|太聪明|很清晰|非常清晰|省心|太省心|帮大忙了|救大命了|谢谢.*?搞定了)"
    )),
    ("en_praise", re.compile(
        r"\b(?:awesome|amazing|brilliant|excellent|fantastic|superb|impressive|flawless|"
        r"nailed it|worked (?:on the )?first try|works like a charm|spot on|"
        r"great job|good job|well done|nicely done|love this|chef'?s kiss|"
        r"so clean|super clean|perfect(?:!|\.|,|$)|thank you,? that worked)\b",
        re.I,
    )),
]

# --- Negation of praise (e.g. "不太好用", "根本不完美") -> turns praise into roast or ambiguous ---
NEGATED_PRAISE_RE = re.compile(
    r"(?:(?:不|不太|并不|根本不|完全不|一点也不|算不上|不够)(?:好用|靠谱|聪明|强|行|稳(?!定)|完美|理想|对|满意|行啊)|"
    r"\b(?:not|never|hardly|barely)\s+(?:good|great|helpful|working|right|perfect|useful|smart)\b)",
    re.I,
)

# --- Borderline / Ambiguous cues (candidates for local hybrid review) ---
AMBIGUOUS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("zh_borderline", re.compile(
        r"(?:无语|服了|我服|真服了|(?<![运执进通就])行吧|好吧算了|凑合|勉强|一言难尽|emmm+|呃+|额\.{2,}|"
        r"你认真的吗|认真吗|确定没问题|这也行|绝绝子|好家伙|离谱|太离谱)"
    )),
    ("en_borderline", re.compile(
        r"\b(?:seriously\?|are you kidding|meh|bruh|sigh|facepalm|yikes|ouch|really\?|whatever)\b",
        re.I,
    )),
]

# Sarcasm markers that often invert apparent praise ("真棒，又报错了", "great, another crash")
SARCASM_NEG_CONTEXT_RE = re.compile(
    r"(?:又报错|又炸|又挂|又错|又崩|没用|报错|失败|白干|重来|还是不行|没修好|"
    r"\b(?:another error|broke again|crashed|failed again|still fails|doesn't work|didn't work)\b)",
    re.I,
)


@dataclass
class ScoreResult:
    label: str  # "roast" | "praise" | "neutral" | "ambiguous"
    reason: str
    cleaned_len: int


def clean_user_text(raw: str) -> str:
    """Extract only the user's natural-language reaction, stripping pasted code/logs."""
    if not raw:
        return ""
    s = _XML_TAG_BLOCK_RE.sub(" ", raw)
    s = _USER_REQ_OPEN_RE.sub("", s)
    s = _FENCED_CODE_RE.sub(" ", s)
    s = _INLINE_CODE_RE.sub(" ", s)
    s = _URL_RE.sub(" ", s)

    # Drop lines that look like pasted stack traces or terminal logs
    kept_lines: list[str] = []
    for line in s.splitlines():
        st = line.strip()
        if not st:
            continue
        if _STACK_LINE_RE.match(st):
            continue
        kept_lines.append(st)
    cleaned = " ".join(kept_lines)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def is_system_or_boilerplate(raw: str) -> bool:
    """Return True if a user-role entry is actually injected boilerplate or system text."""
    s = raw.strip()
    if not s:
        return True
    prefixes = (
        "<SYSTEM_MESSAGE>",
        "[Message] timestamp=",
        "[Gemini → ZCode",
        "[Gemini -> ZCode",
        "[aispot-",
        "# AGENTS.md instructions",
        "<environment_context>",
        "<INSTRUCTIONS>",
        "<permissions instructions>",
        "<command-name>",
        "<local-command-stdout>",
    )
    if s.startswith(prefixes):
        return True
    return False


def classify_turn(raw_text: str) -> ScoreResult:
    """Classify a single user turn reacting to the previous model output."""
    if is_system_or_boilerplate(raw_text):
        return ScoreResult("neutral", "boilerplate", 0)

    cleaned = clean_user_text(raw_text)
    if not cleaned:
        return ScoreResult("neutral", "empty_after_strip", 0)

    # Skip meta prompts that literally discuss building this scoring tool
    if _META_SPEC_RE.search(cleaned):
        return ScoreResult("neutral", "meta_spec", len(cleaned))

    # Very long prompts (>600 chars after code stripping) are usually requirement specs
    # or pasted documents rather than quick emotional reactions; only inspect the first 240 chars.
    probe = cleaned[:240] if len(cleaned) > 600 else cleaned

    neg_praise = bool(NEGATED_PRAISE_RE.search(probe))
    # Mask negated-praise spans so e.g. "不太好用" does not also trigger "好用" praise
    praise_probe = NEGATED_PRAISE_RE.sub(" ", probe) if neg_praise else probe

    roast_hits = [name for name, pat in ROAST_STRONG_PATTERNS if pat.search(probe)]
    praise_hits = [name for name, pat in PRAISE_STRONG_PATTERNS if pat.search(praise_probe)]
    ambig_hits = [name for name, pat in AMBIGUOUS_PATTERNS if pat.search(probe)]

    if neg_praise and not roast_hits:
        # "不太好用" / "not helpful" -> gentle roast (or ambiguous if also has strong praise)
        if praise_hits:
            return ScoreResult("ambiguous", "negated_praise_mixed", len(cleaned))
        return ScoreResult("roast", "negated_praise", len(cleaned))

    if roast_hits and praise_hits:
        # Mixed sentiment or sarcasm -> defer to ambiguous for optional local review
        return ScoreResult("ambiguous", f"mixed:{roast_hits[0]}+{praise_hits[0]}", len(cleaned))

    if praise_hits:
        if SARCASM_NEG_CONTEXT_RE.search(probe):
            return ScoreResult("ambiguous", f"possible_sarcasm:{praise_hits[0]}", len(cleaned))
        return ScoreResult("praise", praise_hits[0], len(cleaned))

    if roast_hits:
        return ScoreResult("roast", roast_hits[0], len(cleaned))

    if ambig_hits:
        return ScoreResult("ambiguous", ambig_hits[0], len(cleaned))

    return ScoreResult("neutral", "none", len(cleaned))
