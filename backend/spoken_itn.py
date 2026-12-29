"""中/英文口语数字与工业规格逆文本归一化（ITN）—— 唯一共享实现。

由 ``backend/fuzzy_match.py`` 与 ``mcp/providers/normalize.py`` 共同导入，
彻底消除双份复制漂移。纯标准库实现，无任何第三方依赖或业务 SKU 硬编码。

安全原则：
1. 中文单字单位（瓦/伏/安/路/米）后紧跟汉字时视为汉语词素（如 ``三安光电``、
   ``九安医疗``、``五瓦楞纸箱``、``一安装支架``、``一米白色胶带``、``三伏贴``），
   **绝不转换**；仅允许后面是末尾、空白、标点、ASCII 字符或紧邻的另一段规格。
2. 中文位词顺序必须严格递减（千 → 百 → 十），拒绝 ``十千`` 等非法叠加算成 ``1010``；
   ``千瓦`` 等多字单位优先于单字单位懒惰匹配（``十千瓦`` → ``10kW``）。
3. 英文复合数词走严格有限状态语法，拒绝 ``twenty thirty`` 这类非法连续十位词。
4. 英文前缀+数词拼接仅允许单字母（排除小写 ``a``/``i``）、非普通词短大写代码
   及少量通用工程代号白名单，绝不把 ``nut four`` / ``bolt ten`` / ``size six`` 改写。
5. 英文 ``by`` 乘号仅在有合法型号前缀或至少一侧含阿拉伯数字/小数点时触发，
   绝不把 ``one by one`` 等习语改成 ``1x1``。
"""

import re

_MAX_ITN_INPUT_LEN = 256

__all__ = [
    "CN_DIGIT_MAP",
    "CN_DIGIT_RUN",
    "cn_serial_digits_to_arabic",
    "cn_digits_in_code_context",
    "dash_words_to_hyphen",
    "strip_query_prefix",
    "fullwidth_to_halfwidth",
    "normalize_cn_spoken_specs",
    "normalize_en_spoken_specs",
    "apply_spoken_itn",
    "normalize_spoken_query",
    "normalize_for_match",
]

# ── 中文逐字数字（非破坏性，仅 >=3 个纯数字单字且不邻位词）──

CN_DIGIT_MAP = str.maketrans({
    "零": "0", "〇": "0", "一": "1", "幺": "1", "二": "2", "三": "3",
    "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9",
})
CN_DIGIT_RUN = re.compile(
    r"(?<![十百千万亿])[零〇一幺二三四五六七八九]{3,}(?![十百千万亿])"
)


def _is_cjk(ch: str) -> bool:
    return bool(ch) and "\u4e00" <= ch <= "\u9fff"


def cn_serial_digits_to_arabic(text: str) -> str:
    """只把连续 >=3 个的纯中文数字单字串转为阿拉伯数字（不触碰单位/英文前缀）。"""
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text
    return CN_DIGIT_RUN.sub(lambda m: m.group().translate(CN_DIGIT_MAP), text)


# ── 中文口语规格 ITN ──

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
    has_digit_before_cur = False
    zero_seen = False
    for c in s:
        if c in _SPOKEN_DIGIT_MAP:
            d = _SPOKEN_DIGIT_MAP[c]
            if d == 0:
                if zero_seen:
                    return None
                zero_seen = True
                cur = 0
                has_digit_before_cur = False
            else:
                if has_digit_before_cur:
                    return None
                cur = d
                has_digit_before_cur = True
        elif c in _SPOKEN_UNIT_VALS:
            u = _SPOKEN_UNIT_VALS[c]
            # 严格递减位词校验：拒绝 "十千"、"百千"、"十百"、"十十" 等非法叠加
            if last_unit and u >= last_unit:
                return None
            total += (cur if cur else 1) * u
            cur = 0
            has_digit_before_cur = False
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
        if not ip_raw or not fp_raw or "点" in fp_raw:
            return None
        ip = _cn_num_to_int(ip_raw)
        if ip is None:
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


_CN_NUM_CHAR = r"[零〇一幺二两三四五六七八九十百千]"
_CN_DIM_LEFT = (
    r"零点[零〇一幺二三四五六七八九]{1,4}"
    r"|[零〇一幺二两三四五六七八九十百千]{1,10}点[零〇一幺二三四五六七八九]{1,4}"
    r"|[零〇一幺二两三四五六七八九十百千]{1,10}"
)
_CN_DIM_RIGHT = (
    r"零点?[零〇一幺二三四五六七八九十]{1,4}"
    r"|[零〇一幺二两三四五六七八九十百千]{1,10}点[零〇一幺二三四五六七八九]{1,4}"
    r"|[零〇一幺二两三四五六七八九十百千]{1,10}"
)
# 左右边界保护（禁止匹配大数中间片段，如 "一百二十乘三十" → "120x30"、"一万乘二" 原样保留）。
_CN_X_CN_RE = re.compile(
    rf"(?<![零〇一幺二两三四五六七八九十百千万亿点.])({_CN_DIM_LEFT})"
    rf"\s*[xX乘×]\s*"
    rf"({_CN_DIM_RIGHT})(?![零〇一幺二两三四五六七八九十百千万亿点])"
)
_ALPHA_CN_DIGITS_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]{1,4})([零〇一幺二三四五六七八九]{1,4})(?![十百千万亿])"
)
_MULTI_UNITS = ("千瓦", "瓦特", "伏特", "安培", "毫安", "毫伏", "毫米", "厘米", "千米")
_SINGLE_UNITS = ("瓦", "伏", "安", "路", "米")
_CN_UNIT_ALT = "|".join(_MULTI_UNITS + _SINGLE_UNITS)
_CN_UNIT_MAP = {
    "千瓦": "kW",
    "瓦特": "W", "瓦": "W",
    "伏特": "V", "伏": "V",
    "毫伏": "mV",
    "安培": "A", "安": "A",
    "毫安": "mA",
    "路": "路",
    "千米": "km",
    "厘米": "cm",
    "毫米": "mm",
    "米": "m",
}
# 非贪婪 {1,10}? 确保 "十千瓦" 拆成 ("十", "千瓦") 而非 ("十千", "瓦")，
# 同时完整覆盖 "一千二百三十四瓦" 等长中文数字串；
# 负向前瞻/后顾禁在非法数字串内部重启匹配（m-R11-01：如 "十百瓦"/"十十瓦"/"百百瓦"/"十百千瓦" 须整串保留）。
_CN_UNIT_RE = re.compile(
    r"(?<![点.零〇一幺二两三四五六七八九十百千万])"
    r"([零〇一幺二两三四五六七八九十百千]{1,10}?(?:点[零〇一幺二三四五六七八九]{1,3})?)"
    r"\s*(" + _CN_UNIT_ALT + r")"
)
# 单字单位尾部边界：允许末尾、空白、标点、ASCII 字符；不允许紧跟普通汉字。
_SINGLE_UNIT_BOUNDARY_RE = re.compile(
    r"^(?:$|[\s.,;:!?/\\\-－()（）\[\]【】,，。、！？xX×A-Za-z0-9])"
)
# 紧邻规格链前瞻：如 "二十四伏五安" 中 "伏" 后紧跟另一段可合法落边界的规格。
_CHAINED_SPEC_RE = re.compile(
    rf"^(?:[零〇一幺二两三四五六七八九十百千]{{1,10}}(?:点[零〇一幺二三四五六七八九]{{1,3}})?)"
    rf"\s*(?:{_CN_UNIT_ALT})"
)


def _has_valid_cn_unit_boundary(
    text: str, unit: str, pos: int, memo: dict[int, bool] | None = None
) -> bool:
    """迭代校验中文单字单位尾部边界（无递归、支持链式记忆化防 O(n^2)）。"""
    cur_unit = unit
    cur_pos = pos
    visited: list[int] = []
    result = False
    while True:
        if cur_unit in _MULTI_UNITS:
            result = True
            break
        if memo is not None and cur_pos in memo:
            result = memo[cur_pos]
            break
        tail = text[cur_pos:]
        if _SINGLE_UNIT_BOUNDARY_RE.match(tail):
            result = True
            break
        # 仅允许紧跟另一段本身也满足边界条件的规格（如 "二十四伏五安" → "24V 5A"），
        # 拒绝 "一米白色胶带"、"三安光电"、"五瓦楞纸箱"、"一安装支架"、"三伏贴"。
        cm = _CHAINED_SPEC_RE.match(tail)
        if not cm:
            result = False
            break
        matched_str = cm.group(0)
        next_unit = None
        for u in _MULTI_UNITS + _SINGLE_UNITS:
            if matched_str.endswith(u):
                next_unit = u
                break
        if next_unit is None:
            result = False
            break
        num_part = matched_str[: -len(next_unit)].strip()
        if _cn_num_to_str(num_part) is None:
            result = False
            break
        visited.append(cur_pos)
        cur_unit = next_unit
        cur_pos += cm.end()
    if memo is not None:
        for p in visited:
            memo[p] = result
        if unit not in _MULTI_UNITS:
            memo[pos] = result
    return result


def normalize_cn_spoken_specs(text: str) -> str:
    """规范化中文口语规格（NxM 乘积、字母+数字、数值+物理单位），严格防误伤汉语词素。"""
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text

    # 1) 四x零七十五 -> 4x0.75, 二点五乘三 -> 2.5x3, 四x零点七五 -> 4x0.75, 四x十二 -> 4x12
    def _x_sub(m):
        a_str = _cn_num_to_str(m.group(1))
        b_raw = m.group(2)
        if a_str is None:
            return m.group(0)
        if "点" in b_raw:
            b_str = _cn_num_to_str(b_raw)
            if b_str is not None:
                return f"{a_str}x{b_str}"
        elif b_raw.startswith("零") and len(b_raw) >= 2:
            dec_raw = b_raw[1:]
            if all(c in _SPOKEN_DIGIT_MAP for c in dec_raw):
                dec_str = "".join(str(_SPOKEN_DIGIT_MAP[c]) for c in dec_raw)
                return f"{a_str}x0.{dec_str}"
            dec = _cn_num_to_int(dec_raw)
            if dec is not None:
                return f"{a_str}x0.{dec}"
        b = _cn_num_to_int(b_raw)
        if b is not None:
            return f"{a_str}x{b}"
        return m.group(0)

    text = _CN_X_CN_RE.sub(_x_sub, text)

    # 2) M四 -> M4, CM四 -> CM4, E三Z -> E3Z
    #    保护汉语词素尾部：如 "A一字螺丝刀" 中 "一" 后紧跟汉字 "字"，绝不改写成 "A1字螺丝刀"。
    def _alpha_cn_sub(m):
        prefix, run = m.group(1), m.group(2)
        if not _is_valid_en_prefix(prefix):
            return m.group(0)
        nxt = text[m.end()] if m.end() < len(text) else ""
        if _is_cjk(nxt):
            head, tail = run[:-1], run[-1]
            if not head:
                return m.group(0)
            return prefix + head.translate(CN_DIGIT_MAP) + tail
        return prefix + run.translate(CN_DIGIT_MAP)

    text = _ALPHA_CN_DIGITS_RE.sub(_alpha_cn_sub, text)

    # 3) 十千瓦 -> 10kW, 四百瓦 -> 400W, 一千二百三十四瓦 -> 1234W, 二十四伏五安 -> 24V 5A
    #    使用迭代边界校验 + 记忆化，防递归栈溢出与平方复杂度。
    out = []
    last_end = 0
    prev_unit_end = None
    boundary_memo: dict[int, bool] = {}
    pos = 0
    while pos < len(text):
        m = _CN_UNIT_RE.search(text, pos)
        if not m:
            break
        num_raw, unit = m.group(1), m.group(2)
        start, end = m.span()
        val = _cn_num_to_str(num_raw)
        if val is None or not _has_valid_cn_unit_boundary(text, unit, end, boundary_memo):
            pos = start + 1
            continue
        out.append(text[last_end:start])
        if prev_unit_end is not None and start == prev_unit_end:
            out.append(" ")
        out.append(f"{val}{_CN_UNIT_MAP[unit]}")
        last_end = end
        prev_unit_end = end
        pos = end
    if last_end:
        out.append(text[last_end:])
        text = "".join(out)

    return text


# ── 英文口语数字与工业规格 ITN ──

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
    sorted(_EN_STRICT_NUM_WORDS | set(_EN_SCALES), key=len, reverse=True)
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
    rf"|(?:{_EN_TAIL_NUM_WORD_ALT})|point))|{_EN_ZERO_ALIAS_STEP}){{0,10}}"
)
_EN_NUM_OR_ARABIC_PAT = rf"(?:\d+(?:\.\d+)?|{_EN_NUM_PHRASE_PAT})"

# 严格白名单：通用工程标准/系列前缀（零业务 SKU 硬编码）。
# 小写/混合大小写普通名词（nut / bolt / size / pack / piece / box / type / grade / one）
# 绝不放行。
_EN_ALLOWED_LOWER_PREFIXES = frozenset({
    "cm", "cat", "sht", "dn", "usb", "hgr", "sfu", "plc", "awg", "nema",
    "din", "iso", "gpio", "esp", "stm", "rp", "rs", "bt", "ip", "ssr",
    "rj", "xt", "jst", "bnc", "sma", "pwm", "adc", "dac", "pcb", "led",
    "lcd", "oled", "rev", "ch", "ver",
})
# 即使全大写也不视为型号前缀的常见英文单词，防 "NUT FOUR" / "SIZE SIX" / "ONE BY ONE" 误改。
_EN_NON_PREFIX_UPPER_WORDS = frozenset({
    "AN", "AS", "AT", "BE", "BY", "DO", "GO", "HE", "IF", "IN", "IS", "IT",
    "ME", "MY", "NO", "OF", "ON", "OR", "SO", "TO", "UP", "US", "WE",
    "ALL", "AND", "ANY", "ARE", "ASK", "BAG", "BIG", "BIT", "BOX", "BUT",
    "BUY", "CAN", "COL", "DAY", "DID", "END", "FOR", "GET", "GOT", "HAD",
    "HAS", "HER", "HIM", "HIS", "HOW", "ITS", "KIT", "LET", "LOT", "LOW",
    "MAX", "MAY", "NEW", "NOT", "NOW", "NUT", "OFF", "OLD", "ONE", "OUR",
    "OUT", "OWN", "PER", "PIN", "PRO", "PUT", "RED", "ROW", "RUN", "SAY",
    "SEE", "SET", "SHE", "TEN", "THE", "TOO", "TOP", "TRY", "TWO", "USE",
    "WAS", "WAY", "WHO", "WHY", "YES", "YET", "YOU",
    "ALSO", "BLUE", "BOLT", "BOTH", "EACH", "FIND", "FIVE", "FOUR", "FROM",
    "GIVE", "GOOD", "HAVE", "HIGH", "INTO", "ITEM", "JUST", "KEEP", "LAST",
    "LEFT", "LESS", "LINE", "LIST", "MAKE", "MINI", "MORE", "MOVE", "NEED",
    "NEXT", "NINE", "ONLY", "PACK", "PAIR", "PART", "PICK", "PIPE", "PLUS",
    "PULL", "RING", "ROLL", "SAME", "SAVE", "SEND", "SHOW", "SIDE", "SIZE",
    "SLOT", "SOME", "STEP", "SUCH", "TAKE", "TEST", "THAN", "THAT", "THEN",
    "THIS", "TUBE", "TURN", "TYPE", "UNIT", "VERY", "WANT", "WHAT", "WHEN",
    "WILL", "WIRE", "WITH", "WORK", "ZERO",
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
_EN_FULL_UNIT_PAT = (
    r"watts?|kilowatts?|volts?|millivolts?|amps?|amperes?|milliamps?|"
    r"milliamperes?|meters?|metres?|millimeters?|millimetres?|centimeters?|"
    r"centimetres?|gigabytes?|megabytes?|terabytes?|kilobytes?|"
    r"kw|mv|ma|mm|cm|gb|mb|tb|kb"
)

_EN_DASH_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z0-9]+)\s+(?:dash|hyphen)\s+([A-Za-z0-9]+)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EN_X_RE = re.compile(
    rf"(?<![A-Za-z0-9])"
    rf"(?:(?P<prefix_ar>[A-Za-z]{{1,4}})(?P<psep_ar>[\s\-]*)(?=(?P<a_ar_la>\d))|"
    rf"(?P<prefix>[A-Za-z]{{1,4}})(?P<psep>[\s\-]+))?"
    rf"(?P<a>{_EN_NUM_OR_ARABIC_PAT})\s*(?P<op>by|[xX×])\s*(?P<b>{_EN_NUM_OR_ARABIC_PAT})"
    rf"(?:(?P<unit_sep>\s*)(?P<unit>{_EN_FULL_UNIT_PAT}))?"
    rf"(?![A-Za-z0-9])",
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
    if not prefix or not prefix.isalpha():
        return False
    if len(prefix) == 1:
        # 单字母前缀允许（如 M/E/F/A/m），排除小写英文冠词/代词 "a"/"i"。
        return prefix not in ("a", "i")
    low = prefix.lower()
    if low in _EN_ALLOWED_LOWER_PREFIXES:
        return True
    if prefix.isupper() and 2 <= len(prefix) <= 4 and prefix not in _EN_NON_PREFIX_UPPER_WORDS:
        return True
    return False


def _is_en_code_tok(tok: str) -> bool:
    low = tok.lower()
    if low in _EN_STRICT_NUM_WORDS or tok.isdigit():
        return True
    return tok.isupper() and tok.isalpha() and 1 <= len(tok) <= 4 and tok not in _EN_NON_PREFIX_UPPER_WORDS


def _en_int_tokens_to_str(tokens: list[str]):
    """严格解析英文基数词序列；拒绝 ``twenty thirty``、``one and two`` 等非法语法。"""
    if not tokens:
        return None
    # "and" 只允许紧跟在 hundred/thousand 之后（如 "three hundred and five"），
    # 拒绝 "one and two" 被误拼成 "12"。
    for i, t in enumerate(tokens):
        if t == "and":
            if i == 0 or i == len(tokens) - 1:
                return None
            if tokens[i - 1] not in ("hundred", "thousand"):
                return None
            if tokens[i + 1] == "and":
                return None
    toks = [t for t in tokens if t != "and"]
    if not toks:
        return None
    if len(toks) == 1 and toks[0] in ("oh", "o"):
        return None

    # 1) 纯数字位连读（保留前导零）："zero two" -> "02", "three oh five" -> "305"
    if all(t in _EN_ONES for t in toks):
        return "".join(str(_EN_ONES[t]) for t in toks)

    # 2) 口语百位简读：[1-9] + [20..90] (+ [1-9]) / [1-9] + [10..19]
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

    # 3) 严格标准英文基数词状态机
    # state: "start" | "after_tens" | "sub_done"
    total = 0
    group = 0
    sub = 0
    state = "start"
    hundred_seen = False
    thousand_seen = False
    for t in toks:
        if t in _EN_ONES:
            v = _EN_ONES[t]
            if state == "start":
                if v == 0 and (hundred_seen or thousand_seen or len(toks) > 1):
                    return None
                sub = v
                state = "sub_done"
            elif state == "after_tens":
                if v == 0:
                    return None
                sub += v
                state = "sub_done"
            else:
                return None
        elif t in _EN_TEENS:
            if state != "start":
                return None
            sub = _EN_TEENS[t]
            state = "sub_done"
        elif t in _EN_TENS:
            if state != "start":
                return None
            sub = _EN_TENS[t]
            state = "after_tens"
        elif t == "hundred":
            if hundred_seen or state == "start" or sub == 0 or sub >= 100:
                return None
            group += sub * 100
            sub = 0
            state = "start"
            hundred_seen = True
        elif t == "thousand":
            if thousand_seen or (group == 0 and sub == 0):
                return None
            val = group + sub
            if val >= 1000:
                return None
            total += val * 1000
            group = 0
            sub = 0
            state = "start"
            hundred_seen = False
            thousand_seen = True
        else:
            return None
    return str(total + group + sub)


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


def normalize_en_spoken_specs(text: str) -> str:
    """规范化英文口语数字与工业规格，严格词边界与合法语法校验。"""
    if not text or len(text) > _MAX_ITN_INPUT_LEN or not re.search(r"[A-Za-z]", text):
        return text

    # 1) "F One dash Zero Two" -> "F One-Zero Two"
    def _dash_sub(m):
        left, right = m.group(1), m.group(2)
        if _is_en_code_tok(left) and _is_en_code_tok(right):
            return f"{left}-{right}"
        return m.group(0)

    text = _EN_DASH_RE.sub(_dash_sub, text)

    # 2) "M Four by Twelve" / "M Four x Twelve" / "4 by 0.75" -> "M4x12" / "4x0.75"
    #    "one by one" 等无型号前缀且无数字/小数的英文短语绝不转换。
    def _x_sub(m):
        a_raw = m.group("a")
        b_raw = m.group("b")
        op = m.group("op")
        unit_raw = m.group("unit")
        unit_sep = m.group("unit_sep") or ""
        prefix = m.group("prefix_ar") or m.group("prefix")
        valid_prefix = prefix is not None and _is_valid_en_prefix(prefix)

        # 英文词数字后紧贴单位无空格（如 "onemm"）不视作合法维度+单位
        if unit_raw and not unit_sep and not re.fullmatch(r"\d+(?:\.\d+)?", b_raw.strip()):
            return m.group(0)

        a = _en_num_phrase_to_str(a_raw)
        b = _en_num_phrase_to_str(b_raw)
        if a is None or b is None:
            return m.group(0)

        if op.lower() == "by":
            has_numeric_ctx = (
                bool(re.search(r"\d", a_raw))
                or bool(re.search(r"\d", b_raw))
                or "." in a
                or "." in b
            )
            if not (valid_prefix or has_numeric_ctx):
                return m.group(0)

        unit_out = _EN_UNIT_MAP[unit_raw.lower()] if unit_raw else ""
        if prefix is not None:
            psep = (
                m.group("psep_ar")
                if m.group("prefix_ar") is not None
                else (m.group("psep") or "")
            )
            if not valid_prefix:
                return f"{prefix}{psep}{a}x{b}{unit_out}"
            return f"{prefix}{a}x{b}{unit_out}"
        return f"{a}x{b}{unit_out}"

    text = _EN_X_RE.sub(_x_sub, text)

    # 3) "four hundred watts" -> "400W", "twenty four volts five amps" -> "24V 5A",
    #    "three hundred five meters" -> "305m", "twelve millimeters" -> "12mm",
    #    "Sixteen G" / "Sixteen GB" -> "16G" / "16GB"
    def _unit_sub(m):
        num_raw = m.group("num")
        unit_raw = m.group("unit")
        unit_low = unit_raw.lower()
        is_arabic = bool(re.fullmatch(r"\d+(?:\.\d+)?", num_raw.strip()))
        # 单字母单位防误伤："5 a day" / "five a box" / "16 g" / "five g" (grams) / "10 M four" / "E Three A"
        if unit_low == "a" and unit_raw != "A":
            return m.group(0)
        if unit_low == "g" and unit_raw != "G":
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

    # 5) "F1-Zero Two" -> "F1-02"（仅当连字符左侧为数字或合法全大写代码片段时触发）
    def _hyphen_num_sub(m):
        start = m.start()
        left_m = re.search(r"([A-Za-z0-9]+)$", text[:start])
        if not left_m:
            return m.group(0)
        left_tok = left_m.group(1)
        is_code_left = bool(re.search(r"\d$", left_tok)) or (
            left_tok.isupper()
            and left_tok.isalpha()
            and 1 <= len(left_tok) <= 4
            and left_tok not in _EN_NON_PREFIX_UPPER_WORDS
        )
        if not is_code_left:
            return m.group(0)
        num_str = _en_num_phrase_to_str(m.group("num"))
        if num_str is None:
            return m.group(0)
        return f"-{num_str}"

    text = _EN_HYPHEN_NUM_RE.sub(_hyphen_num_sub, text)
    return text


# ── 共享基础规整原语（全角、口播连字符、编号上下文短中文数字、引导前缀）──

_CN_DIGIT_RUN_ANY = re.compile(r"[零〇一幺二三四五六七八九]+")
_POSITION_WORDS = "十百千万亿"
_DASH_WORDS = ("横杠", "斜杠", "破折号", "减号", "杠")
_DASH_WORD_RE = re.compile("|".join(sorted(_DASH_WORDS, key=len, reverse=True)))
_CODE_CHAR_RE = re.compile(r"[A-Za-z0-9零〇一幺二两三四五六七八九]")
_QUERY_PREFIX_RE = re.compile(
    r"^(?:"
    r"物料编码|产品编码|备件编号|物料编号|产品编号|零件编号|备件号|物料号|零件号|"
    r"型号|规格|编码|编号|货号|料号|"
    r"part\s*no\.?|part\s*number|sku|item\s*no\.?"
    r")"
    r"[\s:：,，、是为的]*",
    re.IGNORECASE,
)
_FULLWIDTH_MAP: dict[int, int] = {}
for _lo, _hi in ((0xFF10, 0xFF19), (0xFF21, 0xFF3A), (0xFF41, 0xFF5A)):
    _FULLWIDTH_MAP.update({c: c - 0xFEE0 for c in range(_lo, _hi + 1)})
_FULLWIDTH_MAP.update({
    0xFF0D: 0x2D,  # － → -
    0xFF0E: 0x2E,  # ． → .
    0xFF0F: 0x2F,  # ／ → /
    0xFF3F: 0x5F,  # ＿ → _
    0x3000: 0x20,  # 全角空格 → 半角空格
})


def fullwidth_to_halfwidth(text: str) -> str:
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text
    return text.translate(_FULLWIDTH_MAP)


def dash_words_to_hyphen(text: str) -> str:
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text

    def _sub(m):
        prev = text[m.start() - 1] if m.start() > 0 else ""
        nxt = text[m.end()] if m.end() < len(text) else ""
        if not (_CODE_CHAR_RE.match(prev or "") and _CODE_CHAR_RE.match(nxt or "")):
            return m.group()
        return "-"

    return _DASH_WORD_RE.sub(_sub, text)


def cn_digits_in_code_context(text: str) -> str:
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text

    def _sub(m):
        run = m.group()
        prev = text[m.start() - 1] if m.start() > 0 else ""
        nxt = text[m.end()] if m.end() < len(text) else ""
        if (prev and prev in _POSITION_WORDS) or (nxt and nxt in _POSITION_WORDS):
            return run
        seeded = bool(re.match(r"[A-Za-z\-]", prev)) or bool(
            re.match(r"[A-Za-z0-9\-]", nxt)
        )
        if not seeded:
            return run
        if _is_cjk(nxt):
            head, tail = run[:-1], run[-1]
            if not head:
                return run
            return head.translate(CN_DIGIT_MAP) + tail
        return run.translate(CN_DIGIT_MAP)

    return _CN_DIGIT_RUN_ANY.sub(_sub, text)


def strip_query_prefix(text: str) -> str:
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text
    stripped = _QUERY_PREFIX_RE.sub("", text).strip()
    return stripped or text


def apply_spoken_itn(text: str) -> str:
    """统一入口：中文规格 ITN → 英文规格 ITN → 中文连续逐字数字还原。"""
    if not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text
    out = normalize_cn_spoken_specs(text)
    out = normalize_en_spoken_specs(out)
    return cn_serial_digits_to_arabic(out)


def normalize_spoken_query(text: str) -> str:
    """完整口语查询归一化（非破坏性候选/冲突召回用，不含外部同音表）。"""
    if not isinstance(text, str) or not text or len(text) > _MAX_ITN_INPUT_LEN:
        return text
    out = fullwidth_to_halfwidth(text)
    out = dash_words_to_hyphen(out)
    out = apply_spoken_itn(out)
    out = cn_digits_in_code_context(out)
    out = strip_query_prefix(out)
    return out.strip() or text


def normalize_for_match(text) -> str:
    """跨后端（FuzzyMatcher & ERP LocalMatchMixin）唯一匹配用归一化。

    在去空格/标点之前先执行中/英文规格 ITN、全角与连字符归整，避免
    "M Four" 退化成 "mfour" 或 "四百瓦 风扇" 漏掉单字单位边界；
    去标点后再执行连续中文数字还原，保留 "一零零-二零一" → "100201"。
    """
    if not text:
        return ""
    s = str(text)
    if len(s) <= _MAX_ITN_INPUT_LEN:
        t = fullwidth_to_halfwidth(s)
        t = dash_words_to_hyphen(t)
        t = normalize_cn_spoken_specs(t)
        t = normalize_en_spoken_specs(t)
        t = cn_digits_in_code_context(t)
        t = re.sub(r"[\s\-－/／\(\)（）\[\]【】,，、]+", "", t)
        return re.sub(r"\s+", "", cn_serial_digits_to_arabic(t)).lower()
    return re.sub(r"[\s\-－/／\(\)（）\[\]【】,，、]+", "", s).lower()
