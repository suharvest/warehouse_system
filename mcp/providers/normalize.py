"""查询词归一化 —— 与后端无关的公共前置处理。

语音链路送进来的查询词有两类固定噪声，跟 WMS 是本地库还是外部 ERP 无关：

1. **中文数字**：ASR 把编号逐字转写成 "一零零二零一" / "幺零零二零一"，
   而所有 WMS 里存的都是 "100201"。
2. **提示性前缀**：LLM 把用户话里的引导词一起塞进参数，
   "按型号100201查" → ``product_name="型号100201"``。

这两件事在每个 Provider 里各修一遍是重复劳动，且实现必然漂移 —— 本地
``FuzzyMatcher`` 有拼音容错和 SKU boost，``parts_wms`` 只有 difflib，同样的
输入在两边表现完全不同。所以统一在 MCP 工具入口做一次，所有 Provider
（包括客户自己写的）拿到的都是已经规整过的词，**客户 Provider 无需任何改动**。

**边界**：这里只做「还原用户本意」，不做匹配用的激进归一化。去括号、去横杠、
拆 token 那些会改变字面值，而归一化结果要原样传给 Provider —— ``parts_wms``
在拉全量列表失败时会退化成拿这个词直接调 ERP 的精确查询接口
(``parts_wms.py`` 的 ``_locate`` 退化分支)，字面值被破坏就查不到了。
去标点属于各 Provider 匹配层的事，由它们自己决定（本地模式的
``FuzzyMatcher._normalize`` 就在匹配时去标点，那是对的）。

所有函数都是纯函数且幂等：``f(f(x)) == f(x)``。
"""

import re

__all__ = [
    "cn_digits_to_arabic",
    "cn_digits_in_code_context",
    "dash_words_to_hyphen",
    "apply_synonyms",
    "configure_synonyms",
    "get_synonyms",
    "strip_query_prefix",
    "fullwidth_to_halfwidth",
    "normalize_query",
]


# ── 中文数字 → 阿拉伯数字 ──
#
# 规则必须与 backend/fuzzy_match.py 的 _cn_digits_to_arabic 保持一致，
# 否则本地模式和外部 ERP 模式对同一句话的理解会不同。
# tests/test_query_normalization.py::test_matches_fuzzy_match_itn 锁定这一点。

_CN_DIGIT_MAP = str.maketrans({
    '零': '0', '〇': '0', '一': '1', '幺': '1', '二': '2', '三': '3',
    '四': '4', '五': '5', '六': '6', '七': '7', '八': '8', '九': '9',
})

# 只转连续 >=3 个的纯数字单字，且前后不紧邻「十百千万亿」。
#
# >=3 的门槛避开物料名里的单字数字："三通" "一字螺丝刀" "四氟垫片" "六角螺栓"。
# 位词的前后瞻避开计量表达："三十五" 是数量不是编号；"一二三十五" 里的
# "一二三" 后面紧跟「十」，整段也不转。
#
# "幺" 收进来是因为口语报编号常把 1 念成「幺」，ASR 会如实转写。
# "两" 不收：口语里 "两百三十五个" 是计量，收进来弊大于利。
_CN_DIGIT_RUN = re.compile(
    r'(?<![十百千万亿])[零〇一幺二三四五六七八九]{3,}(?![十百千万亿])'
)

# ── 中文口语规格 ITN ──
#
# 与 backend/fuzzy_match.py 保持完全对称（tests/test_query_normalization.py 锁定）。
# 覆盖语音里高频出现的规格读法：
#   - 尺寸/芯数乘积：四x零七十五 → 4x0.75、四x零点七五 → 4x0.75、四x十二 → 4x12
#   - 字母+数字型号：M四 → M4、CM四 → CM4、E三Z → E3Z
#   - 数值+单位：四百瓦 → 400W、二十四伏五安 → 24V 5A、八路 → 8路、五米 → 5m
#
# 执行顺序：NxM 必须在字母+数字之前，避免 "四x零七十五" 的 "x零七" 被提前切开。
# 绝不触碰孤立中文数字（"三通"、"一字螺丝刀"、"三十五"、"两百三十五个"）。
_SPOKEN_DIGIT_MAP = {
    "零": 0, "〇": 0, "一": 1, "幺": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_SPOKEN_UNIT_VALS = {"十": 10, "百": 100, "千": 1000}


def _cn_num_to_int(s: str):
    if not s:
        return None
    if all(c in _SPOKEN_DIGIT_MAP for c in s):
        return int("".join(str(_SPOKEN_DIGIT_MAP[c]) for c in s))
    total, cur = 0, 0
    last_unit = 0
    zero_seen = False
    for c in s:
        if c in _SPOKEN_DIGIT_MAP:
            d = _SPOKEN_DIGIT_MAP[c]
            if d == 0:
                zero_seen = True
                cur = 0
            else:
                cur = d
        elif c in _SPOKEN_UNIT_VALS:
            u = _SPOKEN_UNIT_VALS[c]
            total += (cur if cur else 1) * u
            cur = 0
            last_unit = u
            zero_seen = False
        else:
            return None
    if cur and not zero_seen and last_unit >= 100:
        # 口语简读：一百五 → 150，两千五 → 2500；一百零五因 zero_seen=True 仍是 105
        total += cur * (last_unit // 10)
    else:
        total += cur
    return total


def _cn_num_to_str(s: str):
    if not s:
        return None
    if "点" in s:
        ip_raw, fp_raw = s.split("点", 1)
        ip = _cn_num_to_int(ip_raw)
        if ip is None or not fp_raw:
            return None
        if all(c in _SPOKEN_DIGIT_MAP for c in fp_raw):
            fp = "".join(str(_SPOKEN_DIGIT_MAP[c]) for c in fp_raw)
        else:
            fp_int = _cn_num_to_int(fp_raw)
            if fp_int is None:
                return None
            fp = str(fp_int)
        return f"{ip}.{fp}"
    val = _cn_num_to_int(s)
    return None if val is None else str(val)


_CN_X_CN_RE = re.compile(
    r"([零〇一幺二两三四五六七八九十]{1,3})\s*[xX乘×]\s*"
    r"(零点?[零〇一幺二三四五六七八九十]{1,4}"
    r"|[零〇一幺二两三四五六七八九十]{1,3}点[零〇一幺二三四五六七八九十]{1,4}"
    r"|[零〇一幺二两三四五六七八九十]{1,3})"
)
_ALPHA_CN_DIGITS_RE = re.compile(
    r"([A-Za-z]+)([零〇一幺二三四五六七八九]{1,4})(?![十百千万亿])"
)
_CN_UNIT_RE = re.compile(
    r"(?<![点.])([零〇一幺二两三四五六七八九十百千]{1,6}(?:点[零〇一幺二三四五六七八九]{1,3})?)"
    r"\s*(瓦特|瓦|伏特|伏|安培|安|路|米)"
)
_UNIT_MAP = {
    "瓦特": "W", "瓦": "W",
    "伏特": "V", "伏": "V",
    "安培": "A", "安": "A",
    "路": "路",
    "米": "m",
}


def _normalize_spoken_specs(text: str) -> str:
    if not text:
        return text

    # 1) 四x零七十五 -> 4x0.75, 四x零点七五 -> 4x0.75, 四x十二 -> 4x12
    #    必须在字母+数字规则之前执行，避免 x零七 被拆开。
    def _x_sub(m):
        a = _cn_num_to_int(m.group(1))
        b_raw = m.group(2)
        if a is None:
            return m.group(0)
        if "点" in b_raw:
            b_str = _cn_num_to_str(b_raw)
            if b_str is not None:
                return f"{a}x{b_str}"
        elif b_raw.startswith("零") and len(b_raw) >= 2:
            dec_raw = b_raw[1:]
            if all(c in _SPOKEN_DIGIT_MAP for c in dec_raw):
                dec_str = "".join(str(_SPOKEN_DIGIT_MAP[c]) for c in dec_raw)
                return f"{a}x0.{dec_str}"
            dec = _cn_num_to_int(dec_raw)
            if dec is not None:
                return f"{a}x0.{dec}"
        b = _cn_num_to_int(b_raw)
        if b is not None:
            return f"{a}x{b}"
        return m.group(0)

    text = _CN_X_CN_RE.sub(_x_sub, text)

    # 2) M四 -> M4, CM四 -> CM4, E三Z -> E3Z
    text = _ALPHA_CN_DIGITS_RE.sub(
        lambda m: m.group(1) + m.group(2).translate(_CN_DIGIT_MAP), text
    )

    # 3) 四百瓦 -> 400W, 二十四伏五安 -> 24V 5A, 八路 -> 8路, 五米 -> 5m
    #    连续紧邻的两段单位规格之间补空格，使 "二十四伏五安" 归一为 "24V 5A"。
    out = []
    last_end = 0
    prev_unit_end = None
    for m in _CN_UNIT_RE.finditer(text):
        val = _cn_num_to_str(m.group(1))
        if val is None:
            continue
        start, end = m.span()
        out.append(text[last_end:start])
        if prev_unit_end is not None and start == prev_unit_end:
            out.append(" ")
        out.append(f"{val}{_UNIT_MAP[m.group(2)]}")
        last_end = end
        prev_unit_end = end
    if last_end:
        out.append(text[last_end:])
        text = "".join(out)

    # 4) 英文口语数字与工业规格 ITN（与 backend/fuzzy_match.py 保持完全对称）
    return _normalize_en_spoken_specs(text)


# ── 英文口语数字与工业规格 ITN ──
# 与 backend/fuzzy_match.py 保持完全对称（tests/test_query_normalization.py 锁定）。
_EN_ONES = {
    "zero": 0, "oh": 0, "o": 0,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
}
_EN_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_EN_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_EN_SCALES = {"hundred": 100, "thousand": 1000}
_EN_STRICT_NUM_WORDS = (
    (set(_EN_ONES) - {"oh", "o"}) | set(_EN_TEENS) | set(_EN_TENS)
)
_EN_TAIL_NUM_WORD_ALT = "|".join(
    sorted(
        _EN_STRICT_NUM_WORDS | set(_EN_SCALES),
        key=len,
        reverse=True,
    )
)
_EN_STRICT_NUM_WORD_ALT = "|".join(
    sorted(_EN_STRICT_NUM_WORDS, key=len, reverse=True)
)
_EN_TENS_ALT = "|".join(sorted(_EN_TENS, key=len, reverse=True))
_EN_SINGLE_ONES_ALT = "|".join(
    sorted((set(_EN_ONES) - {"zero", "oh", "o"}), key=len, reverse=True)
)
# oh/o 仅在后面仍紧跟数词时才作为 0 吞入，避免 "M four o ring" 被误吞成 "M40 ring"。
_EN_ZERO_ALIAS_STEP = (
    rf"(?:\s+(?:oh|o)(?=\s+(?:{_EN_TAIL_NUM_WORD_ALT}|oh|o)(?![A-Za-z0-9])))"
)
# 连字符仅允许出现在 tens-ones 复合词内（如 "twenty-four"），
# 避免 "F One-Zero Two" 被误合并成 "F102"。
_EN_NUM_PHRASE_PAT = (
    rf"(?:(?:(?:{_EN_TENS_ALT})-(?:{_EN_SINGLE_ONES_ALT}))"
    rf"|(?:{_EN_STRICT_NUM_WORD_ALT}))"
    rf"(?:(?:\s+(?:and\s+)?(?:(?:(?:{_EN_TENS_ALT})-(?:{_EN_SINGLE_ONES_ALT}))"
    rf"|(?:{_EN_TAIL_NUM_WORD_ALT})|point))|{_EN_ZERO_ALIAS_STEP})*"
)
_EN_NUM_OR_ARABIC_PAT = rf"(?:\d+(?:\.\d+)?|{_EN_NUM_PHRASE_PAT})"

# 前缀为非全大写时排除常见英文虚词/动词，防误伤普通短语（"for one", "to two", "this one"）。
_EN_PREFIX_STOPWORDS = frozenset({
    "a", "i", "an", "as", "at", "be", "by", "do", "go", "he", "if", "in", "is",
    "it", "me", "my", "no", "of", "on", "or", "so", "to", "up", "us", "we",
    "all", "and", "any", "are", "ask", "big", "bit", "box", "but", "buy", "can",
    "day", "did", "end", "for", "get", "got", "had", "has", "her", "him", "his",
    "how", "its", "let", "lot", "may", "new", "not", "now", "off", "old", "one",
    "our", "out", "own", "per", "put", "run", "say", "see", "set", "she", "ten",
    "the", "too", "top", "try", "two", "use", "was", "way", "who", "why", "yes",
    "yet", "you",
    "also", "both", "each", "find", "from", "give", "good", "have", "into",
    "just", "keep", "last", "left", "less", "line", "list", "make", "more",
    "move", "need", "next", "only", "pack", "part", "pick", "pull", "same",
    "send", "show", "some", "such", "take", "than", "that", "then", "this",
    "turn", "type", "very", "want", "what", "when", "will", "with", "work",
    "four", "five", "nine", "zero",
})

_EN_UNIT_MAP = {
    "watts": "W", "watt": "W", "w": "W",
    "kilowatts": "kW", "kilowatt": "kW", "kw": "kW",
    "volts": "V", "volt": "V", "v": "V",
    "millivolts": "mV", "millivolt": "mV", "mv": "mV",
    "amps": "A", "amp": "A", "amperes": "A", "ampere": "A",
    "milliamps": "mA", "milliamp": "mA", "milliamperes": "mA", "milliampere": "mA", "ma": "mA",
    "meters": "m", "meter": "m", "metres": "m", "metre": "m", "m": "m",
    "millimeters": "mm", "millimeter": "mm", "millimetres": "mm", "millimetre": "mm", "mm": "mm",
    "centimeters": "cm", "centimeter": "cm", "centimetres": "cm", "centimetre": "cm", "cm": "cm",
    "gigabytes": "GB", "gigabyte": "GB", "gb": "GB",
    "megabytes": "MB", "megabyte": "MB", "mb": "MB",
    "terabytes": "TB", "terabyte": "TB", "tb": "TB",
    "kilobytes": "KB", "kilobyte": "KB", "kb": "KB",
    "g": "G", "a": "A",
}
_EN_UNIT_ALT = "|".join(sorted(_EN_UNIT_MAP, key=len, reverse=True))
_EN_FULL_UNIT_LOOKAHEAD = (
    r"(?!\s*(?:watts?|kilowatts?|volts?|millivolts?|amps?|amperes?|milliamps?|"
    r"milliamperes?|meters?|metres?|millimeters?|millimetres?|centimeters?|"
    r"centimetres?|gigabytes?|megabytes?|terabytes?|kilobytes?|"
    r"kw|mv|ma|mm|cm|gb|mb|tb|kb)(?![A-Za-z0-9]))"
)

_EN_DASH_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z0-9]+)\s+(?:dash|hyphen)\s+([A-Za-z0-9]+)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EN_X_RE = re.compile(
    rf"(?<![A-Za-z0-9])"
    rf"(?:(?P<prefix_ar>[A-Za-z]{{1,4}})[\s\-]*(?=(?P<a_ar_la>\d))|"
    rf"(?P<prefix>[A-Za-z]{{1,4}})(?P<psep>[\s\-]+))?"
    rf"(?P<a>{_EN_NUM_OR_ARABIC_PAT})\s*(?:by|[xX×])\s*(?P<b>{_EN_NUM_OR_ARABIC_PAT})"
    rf"(?![A-Za-z0-9]){_EN_FULL_UNIT_LOOKAHEAD}",
    re.IGNORECASE,
)
_EN_UNIT_RE = re.compile(
    rf"(?<![A-Za-z0-9.])(?P<num>{_EN_NUM_OR_ARABIC_PAT})\s*(?P<unit>{_EN_UNIT_ALT})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EN_PREFIX_NUM_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?P<prefix>[A-Za-z]{{1,4}})[\s\-]+(?P<num>{_EN_NUM_PHRASE_PAT})"
    rf"(?:[\s\-]+(?P<suffix>[A-Za-z])(?![A-Za-z0-9]))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EN_HYPHEN_NUM_RE = re.compile(
    rf"(?<=[A-Za-z0-9])-(?P<num>{_EN_NUM_PHRASE_PAT})(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _is_valid_en_prefix(prefix: str) -> bool:
    if prefix.isupper() and prefix.isalpha():
        return True
    return prefix.lower() not in _EN_PREFIX_STOPWORDS


def _is_en_code_tok(tok: str) -> bool:
    low = tok.lower()
    if low in _EN_STRICT_NUM_WORDS or tok.isdigit():
        return True
    return tok.isupper() and tok.isalpha() and 1 <= len(tok) <= 4


def _en_int_tokens_to_str(tokens: list[str]):
    if not tokens:
        return None
    toks = [t for t in tokens if t != "and"]
    if not toks:
        return None
    if all(t in _EN_ONES for t in toks):
        return "".join(str(_EN_ONES[t]) for t in toks)
    if (
        len(toks) in (2, 3)
        and toks[0] in _EN_ONES and _EN_ONES[toks[0]] >= 1
        and toks[1] in _EN_TENS
        and (len(toks) == 2 or (toks[2] in _EN_ONES and _EN_ONES[toks[2]] >= 1))
    ):
        val = _EN_ONES[toks[0]] * 100 + _EN_TENS[toks[1]]
        if len(toks) == 3:
            val += _EN_ONES[toks[2]]
        return str(val)
    if (
        len(toks) == 2
        and toks[0] in _EN_ONES and _EN_ONES[toks[0]] >= 1
        and toks[1] in _EN_TEENS
    ):
        return str(_EN_ONES[toks[0]] * 100 + _EN_TEENS[toks[1]])
    total, cur = 0, 0
    for t in toks:
        if t in _EN_ONES:
            cur += _EN_ONES[t]
        elif t in _EN_TEENS:
            cur += _EN_TEENS[t]
        elif t in _EN_TENS:
            cur += _EN_TENS[t]
        elif t == "hundred":
            cur = (cur if cur else 1) * 100
        elif t == "thousand":
            total += (cur if cur else 1) * 1000
            cur = 0
        else:
            return None
    return str(total + cur)


def _en_num_phrase_to_str(phrase: str):
    if not phrase:
        return None
    s = phrase.strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return s
    tokens = [t for t in re.split(r"[\s\-]+", s) if t]
    if not tokens:
        return None
    if "point" in tokens:
        if tokens.count("point") != 1:
            return None
        idx = tokens.index("point")
        ip = _en_int_tokens_to_str(tokens[:idx])
        fp_toks = tokens[idx + 1:]
        if ip is None or not fp_toks:
            return None
        if all(t in _EN_ONES for t in fp_toks):
            fp = "".join(str(_EN_ONES[t]) for t in fp_toks)
        else:
            fp = _en_int_tokens_to_str(fp_toks)
            if fp is None:
                return None
        return f"{ip}.{fp}"
    return _en_int_tokens_to_str(tokens)


def _normalize_en_spoken_specs(text: str) -> str:
    if not text or not re.search(r"[A-Za-z]", text):
        return text

    # 1) "F One dash Zero Two" -> "F One-Zero Two"
    def _dash_sub(m):
        left, right = m.group(1), m.group(2)
        if _is_en_code_tok(left) and _is_en_code_tok(right):
            return f"{left}-{right}"
        return m.group(0)

    text = _EN_DASH_RE.sub(_dash_sub, text)

    # 2) "M Four by Twelve" / "M Four x Twelve" -> "M4x12", "four by twelve" -> "4x12"
    def _x_sub(m):
        a = _en_num_phrase_to_str(m.group("a"))
        b = _en_num_phrase_to_str(m.group("b"))
        if a is None or b is None:
            return m.group(0)
        prefix = m.group("prefix_ar") or m.group("prefix")
        if prefix is not None:
            psep = m.group("psep") or ""
            if not _is_valid_en_prefix(prefix):
                return f"{prefix}{psep}{a}x{b}"
            return f"{prefix}{a}x{b}"
        return f"{a}x{b}"

    text = _EN_X_RE.sub(_x_sub, text)

    # 3) "four hundred watts" -> "400W", "twenty four volts five amps" -> "24V 5A",
    #    "three hundred five meters" -> "305m", "twelve millimeters" -> "12mm",
    #    "Sixteen G" / "Sixteen GB" -> "16G" / "16GB"
    def _unit_sub(m):
        num_raw = m.group("num")
        unit_raw = m.group("unit")
        unit_low = unit_raw.lower()
        is_arabic = bool(re.fullmatch(r"\d+(?:\.\d+)?", num_raw.strip()))
        # 单字母单位防误伤："5 a day" / "five a box" / "16 g (grams)" / "10 M four" / "E Three A"
        if unit_low == "a" and unit_raw != "A":
            return m.group(0)
        if unit_low == "g" and is_arabic and unit_raw != "G":
            return m.group(0)
        if not is_arabic and unit_low in ("a", "v", "w", "m"):
            before = text[:m.start()]
            if re.search(r"(?<![A-Za-z0-9])[A-Za-z][\s\-]+$", before):
                return m.group(0)
        if unit_raw == "M":
            after = text[m.end():]
            if re.match(rf"\s+(?:{_EN_STRICT_NUM_WORD_ALT}|\d)(?![A-Za-z0-9])", after, re.IGNORECASE):
                return m.group(0)
        # 避免 "400W" / "12mm" 被无空格的普通词或已转换单位干扰
        if is_arabic and unit_low in ("w", "v", "m", "g", "a") and m.start("unit") == m.end("num"):
            return m.group(0)
        val = _en_num_phrase_to_str(num_raw)
        if val is None:
            return m.group(0)
        return f"{val}{_EN_UNIT_MAP[unit_low]}"

    text = _EN_UNIT_RE.sub(_unit_sub, text)

    # 4) "M Four" / "M-four" -> "M4", "CM Four" -> "CM4", "E Three Z" -> "E3Z",
    #    "SHT Thirty" -> "SHT30", "Cat Six" -> "Cat6", "F One Oh Two" -> "F102"
    def _prefix_num_sub(m):
        prefix = m.group("prefix")
        if not _is_valid_en_prefix(prefix):
            return m.group(0)
        num_str = _en_num_phrase_to_str(m.group("num"))
        if num_str is None:
            return m.group(0)
        suffix = m.group("suffix")
        if suffix is not None:
            # 小写 "a"/"i"/"o" 常是冠词/代词/O-ring（"M four a box", "M four o ring"），不吞作型号尾字母
            if suffix in ("a", "i", "o"):
                return f"{prefix}{num_str}{m.group(0)[m.end('num') - m.start():]}"
            return f"{prefix}{num_str}{suffix}"
        return f"{prefix}{num_str}"

    text = _EN_PREFIX_NUM_RE.sub(_prefix_num_sub, text)

    # 5) "F1-Zero Two" -> "F1-02"（仅当连字符左侧为数字或全大写代码片段时触发）
    def _hyphen_num_sub(m):
        start = m.start()
        left_m = re.search(r"([A-Za-z0-9]+)$", text[:start])
        if not left_m:
            return m.group(0)
        left_tok = left_m.group(1)
        is_code_left = bool(re.search(r"\d$", left_tok)) or (
            left_tok.isupper() and left_tok.isalpha() and 1 <= len(left_tok) <= 4
        )
        if not is_code_left:
            return m.group(0)
        num_str = _en_num_phrase_to_str(m.group("num"))
        if num_str is None:
            return m.group(0)
        return f"-{num_str}"

    text = _EN_HYPHEN_NUM_RE.sub(_hyphen_num_sub, text)
    return text


def cn_digits_to_arabic(text: str) -> str:
    """把连续的中文数字单字串及口语规格转成阿拉伯数字，其余原样保留。

    >>> cn_digits_to_arabic('查询型号一零零二零一的库存')
    '查询型号100201的库存'
    >>> cn_digits_to_arabic('三通')
    '三通'
    >>> cn_digits_to_arabic('三十五')
    '三十五'
    """
    if not text:
        return text
    text = _normalize_spoken_specs(text)
    return _CN_DIGIT_RUN.sub(lambda m: m.group().translate(_CN_DIGIT_MAP), text)


# ── 编号上下文里的短中文数字串 ──
#
# ``cn_digits_to_arabic`` 的 >=3 门槛在编号被连字符切断时不够用：
# "一零杠八" 口播出来是 "10-8"，但两段各只有 2 个和 1 个数字字。
# 这里补一条「上下文触发」规则：短数字串只有紧挨编号上下文才转。
#
# 触发条件（任一）：
#   - 串前一个字符是 '-' 或 ASCII 字母（"BCL零二"、"-八"）；
#   - 串后一个字符是 '-' 或 ASCII 字母或 ASCII 数字（"一零-"）。
#
# 前一个字符是 ASCII **数字**不触发 —— "10-8四通" 的「四」前面是 "8"，
# 它属于后面的物料名（四通），转成 "84通" 就查不到了。
#
# 收尾保护：被转的串若紧跟一个汉字（且该汉字不是数字字），串的最后一个字
# 留着不转 —— "一零杠八四通" 里的「四」属于「四通」，只转到「八」为止。
_CN_DIGIT_RUN_ANY = re.compile(r'[零〇一幺二三四五六七八九]+')
_POSITION_WORDS = '十百千万亿'


def _is_cjk(ch: str) -> bool:
    return bool(ch) and '\u4e00' <= ch <= '\u9fff'


def cn_digits_in_code_context(text: str) -> str:
    """把紧挨编号上下文（连字符/ASCII 字母数字）的短中文数字串转成阿拉伯数字。

    >>> cn_digits_in_code_context('一零-八四通')
    '10-8四通'
    >>> cn_digits_in_code_context('BCL零二')
    'BCL02'
    >>> cn_digits_in_code_context('10-8四通')
    '10-8四通'
    >>> cn_digits_in_code_context('三通')
    '三通'
    """
    if not text:
        return text

    def _sub(m):
        run = m.group()
        prev = text[m.start() - 1] if m.start() > 0 else ''
        nxt = text[m.end()] if m.end() < len(text) else ''
        # 位词相邻的是计量表达（"A-三十五个"），不是编号
        if (prev and prev in _POSITION_WORDS) or (nxt and nxt in _POSITION_WORDS):
            return run
        seeded = bool(re.match(r'[A-Za-z\-]', prev)) or bool(
            re.match(r'[A-Za-z0-9\-]', nxt)
        )
        if not seeded:
            return run
        # 后面紧跟汉字词：最后一个数字字大概率属于那个词（"八四通" → "8四通"）
        if _is_cjk(nxt):
            head, tail = run[:-1], run[-1]
            if not head:
                return run
            return head.translate(_CN_DIGIT_MAP) + tail
        return run.translate(_CN_DIGIT_MAP)

    return _CN_DIGIT_RUN_ANY.sub(_sub, text)


# ── 口播符号词 → 连字符 ──
#
# 用户念编号里的 '-' 有好几种读法，ASR 如实转写成汉字。长词优先，
# 否则 "斜杠" 会被 "杠" 抢先吃掉半个词。
#
# 只在**两侧都是编号字符**（ASCII 字母数字或中文数字字）时才替换：
# "杠"、"减号" 在普通句子里都是常用词（"杠上开花"、"三减号通"、"减号键"），
# 只看一侧会把这些词里的字也换成 '-'，毁掉正常的物料名。
_DASH_WORDS = ('横杠', '斜杠', '破折号', '减号', '杠')
_DASH_WORD_RE = re.compile('|'.join(sorted(_DASH_WORDS, key=len, reverse=True)))
_CODE_CHAR_RE = re.compile(r'[A-Za-z0-9零〇一幺二两三四五六七八九]')


def dash_words_to_hyphen(text: str) -> str:
    """把口播的「横杠/斜杠/破折号/减号/杠」还原成 ``-``。

    >>> dash_words_to_hyphen('一零杠八')
    '一零-八'
    >>> dash_words_to_hyphen('BCL杠02')
    'BCL-02'
    >>> dash_words_to_hyphen('杠上开花')
    '杠上开花'
    >>> dash_words_to_hyphen('三减号通')
    '三减号通'
    """
    if not text:
        return text

    def _sub(m):
        prev = text[m.start() - 1] if m.start() > 0 else ''
        nxt = text[m.end()] if m.end() < len(text) else ''
        if not (_CODE_CHAR_RE.match(prev or '') and _CODE_CHAR_RE.match(nxt or '')):
            return m.group()
        return '-'

    # 只替换符号词本身，不做任何 '-' 的去重/合并 —— 字面值里本来就有的
    # "--"（如 "A--B"）必须原样留着，它是编号的一部分。
    return _DASH_WORD_RE.sub(_sub, text)


# ── 同音/误听词表 ──
#
# ASR 对同音字的选择与声学模型有关，同一台设备上是稳定的错法（"丝通"↔"四通"），
# 但换个行业/口音就是另一套。所以表本身不硬编码在代码里，走配置
# ``config.yml`` 的 ``asr_synonyms``，缺省空表 —— 没配置就完全不生效。
_SYNONYMS: dict = {}


def configure_synonyms(table) -> None:
    """设置进程级默认同音词表（由 MCP 启动时从配置注入）。

    非法项（空键、非字符串）静默丢弃：配置是人手写的，一个笔误不应该
    让整个 MCP 起不来。
    """
    global _SYNONYMS
    clean = {}
    if isinstance(table, dict):
        for k, v in table.items():
            if isinstance(k, str) and isinstance(v, str) and k:
                clean[k] = v
    _SYNONYMS = clean


def get_synonyms() -> dict:
    """返回当前生效的同音词表副本。"""
    return dict(_SYNONYMS)


def apply_synonyms(text: str, table: dict = None) -> str:
    """按同音/误听词表做整词替换（长键优先）。

    ``table`` 为 None 时用 ``configure_synonyms`` 注入的进程级表。

    >>> apply_synonyms('丝通阀', {'丝通': '四通'})
    '四通阀'
    >>> apply_synonyms('四通阀', {'丝通': '四通'})
    '四通阀'
    >>> apply_synonyms('甲乙', {'甲': '乙', '乙': '丙'})
    '乙丙'
    """
    if not text:
        return text
    tbl = _SYNONYMS if table is None else table
    if not tbl:
        return text
    keys = [k for k in tbl if k]
    if not keys:
        return text
    # 一次性扫描替换（长键优先），替换产物不再参与后续匹配：串行
    # ``str.replace`` 会级联（表 {"甲":"乙","乙":"丙"} 把 "甲" 变成 "丙"）。
    pattern = '|'.join(re.escape(k) for k in sorted(keys, key=len, reverse=True))
    return re.sub(pattern, lambda m: tbl[m.group(0)], text)


# ── 剥离提示性前缀 ──

# LLM 常把用户话里的引导词当成名称的一部分传进来。按长词优先排列，
# 避免 "物料编码" 被 "编码" 抢先匹配掉一半。
#
# 只剥开头：句中的 "查询型号100201的库存" 不动 —— 那种整句进来的情况
# 说明 LLM 没有正确提参，剥掉一个词也救不回来，而误剥会伤到真实物料名。
_QUERY_PREFIX_RE = re.compile(
    r'^(?:'
    r'物料编码|产品编码|备件编号|物料编号|产品编号|零件编号|备件号|物料号|零件号|'
    r'型号|规格|编码|编号|货号|料号|'
    r'part\s*no\.?|part\s*number|sku|item\s*no\.?'
    r')'
    r'[\s:：,，、是为的]*',
    re.IGNORECASE,
)


def strip_query_prefix(text: str) -> str:
    """剥离查询词开头的提示性前缀。

    剥完为空则返回原文 —— 万一真有个物料就叫「型号」，剥成空串会让整个
    查询失去意义，保留原文至少还能走模糊匹配。

    >>> strip_query_prefix('型号100201')
    '100201'
    >>> strip_query_prefix('物料编码：ABC-123')
    'ABC-123'
    >>> strip_query_prefix('型号')
    '型号'
    >>> strip_query_prefix('上钳口')
    '上钳口'
    """
    if not text:
        return text
    stripped = _QUERY_PREFIX_RE.sub('', text).strip()
    return stripped or text


# ── 全角 → 半角 ──

# 白名单：只转编号里真正会出现的字符类。
#
# 不能无脑转整个 0xFF01-0xFF5E 全角区 —— 全角括号（U+FF08/09）和全角逗号
# （U+FF0C）也在里面，而物料名里的 "电极帽（银色）" 括号是内容的一部分，
# 转成半角后若 ERP 存的是全角，精确匹配直接断掉。
#
# 连接符 －．／＿ 收进来是因为编号里常见（"ＡＢＣ－１２３"），且它们在
# 名称中作为内容出现的概率远低于括号逗号。
_FULLWIDTH_MAP = {}
for _lo, _hi in ((0xFF10, 0xFF19),   # ０-９
                 (0xFF21, 0xFF3A),   # Ａ-Ｚ
                 (0xFF41, 0xFF5A)):  # ａ-ｚ
    _FULLWIDTH_MAP.update({c: c - 0xFEE0 for c in range(_lo, _hi + 1)})
_FULLWIDTH_MAP.update({
    0xFF0D: 0x2D,  # － → -
    0xFF0E: 0x2E,  # ． → .
    0xFF0F: 0x2F,  # ／ → /
    0xFF3F: 0x5F,  # ＿ → _
    0x3000: 0x20,  # 全角空格 → 半角空格
})


def fullwidth_to_halfwidth(text: str) -> str:
    """全角 ASCII 字符转半角。

    ASR 输出的编号里混全角字符很常见，而 WMS 存的是半角。

    >>> fullwidth_to_halfwidth('ＡＢＣ－１２３')
    'ABC-123'
    """
    if not text:
        return text
    return text.translate(_FULLWIDTH_MAP)


# ── 组合入口 ──

def normalize_query(text, synonyms: dict = None):
    """MCP 工具入口的查询词归一化。

    顺序有讲究：

    1. ``fullwidth_to_halfwidth`` 先做 —— 后面几步的正则按半角写，全角数字和
       冒号得先转半角，前缀正则里的 ``[\\s:：]`` 才吃得到。中文不是全角
       ASCII，"型号" 这类词不受影响。
    2. ``dash_words_to_hyphen`` 次之 —— 先把 "杠" 还原成 ``-``，后面的中文
       数字规则才能把 "一零-八" 认成被连字符切开的编号。
    3. ``cn_digits_to_arabic`` → ``cn_digits_in_code_context`` —— 先转长数字串
       （与 backend/fuzzy_match.py 同规则），再补转被连字符切短的那些。
    4. ``strip_query_prefix`` —— 前缀正则不认中文数字，
       "型号一零零二零一" 得先转成 "型号100201"，剥前缀后才剩 "100201"。
    5. ``apply_synonyms`` 最后 —— 词表写的是最终字面值（"丝通"→"四通"），
       放在数字/符号都归位之后替换才匹配得上。

    非字符串（None、数字等）原样返回，不做类型强转：调用方传什么类型自有
    其道理，静默转换会掩盖上游的错误。

    >>> normalize_query('型号幺零零二零一')
    '100201'
    >>> normalize_query('一零杠八四通')
    '10-8四通'
    >>> normalize_query('上钳口')
    '上钳口'
    >>> normalize_query(None) is None
    True
    """
    if not isinstance(text, str) or not text:
        return text
    out = fullwidth_to_halfwidth(text)
    out = dash_words_to_hyphen(out)
    out = cn_digits_to_arabic(out)
    out = cn_digits_in_code_context(out)
    out = strip_query_prefix(out)
    out = apply_synonyms(out, synonyms)
    return out.strip() or text
