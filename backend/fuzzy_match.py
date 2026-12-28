"""
模糊匹配核心模块 - 基于 rapidfuzz + pypinyin 实现两层模糊匹配

R5: 增量失效 + 线程安全
- _index 按 entity_type 分区（material / contact / operator）
- invalidate_cache 支持 entity_type / tenant_id / warehouse_id / entity_id 粒度
- 所有索引读写经 RLock 保护（FastAPI 同步路由跑在线程池上）
- lazy_pinyin 结果缓存，按文本键去重，LRU 容量上限避免无界增长
"""
import re
import threading
from collections import OrderedDict

from rapidfuzz import fuzz
from pypinyin import lazy_pinyin, Style
from sqlalchemy import select, and_

from db import get_engine
from metadata import materials, contacts, users, batches

from models import RoleName


# 已知 entity_type，按需构建。新增类型时在此扩展。
_ENTITY_TYPES = ("material", "contact", "operator")

# 拼音缓存上限。超过后用 LRU 顺序淘汰。
_PINYIN_CACHE_MAX = 10000

# 中文数字 → 阿拉伯数字。用于把 ASR 逐字念出的编号（"一零零二零一"）还原成
# 索引里的形式（"100201"）。
#
# 只转连续 >=3 个的纯数字单字，且前后不紧邻「十百千万亿」——避免打坏物料名里的
# "三通" "一字螺丝刀"（单字，不足 3 个）和计量表达 "三十五"（含位词）。
# _normalize / _tokenize 两侧共用，query 与索引走同一条规则，幂等且对称。
_CN_DIGIT_MAP = str.maketrans({
    '零': '0', '〇': '0', '一': '1', '幺': '1', '二': '2', '三': '3',
    '四': '4', '五': '5', '六': '6', '七': '7', '八': '8', '九': '9',
})
_CN_DIGIT_RUN = re.compile(
    r'(?<![十百千万亿])[零〇一幺二三四五六七八九]{3,}(?![十百千万亿])'
)

# 与 mcp/providers/normalize.py 保持完全对称（tests/test_query_normalization.py 锁定）。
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
    text = _ALPHA_CN_DIGITS_RE.sub(
        lambda m: m.group(1) + m.group(2).translate(_CN_DIGIT_MAP), text
    )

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

    return _normalize_en_spoken_specs(text)


# ── 英文口语数字与工业规格 ITN ──
# 与 mcp/providers/normalize.py 保持完全对称（tests/test_query_normalization.py 锁定）。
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


def _cn_digits_to_arabic(text: str) -> str:
    """把连续的中文数字单字串及口语规格转成阿拉伯数字，其余原样保留。"""
    if not text:
        return text
    text = _normalize_spoken_specs(text)
    return _CN_DIGIT_RUN.sub(lambda m: m.group().translate(_CN_DIGIT_MAP), text)


class FuzzyMatcher:
    """模糊匹配器，支持文本编辑距离和中文拼音相似度两层匹配"""

    def __init__(self, get_conn, *, confident_score: float = 80.0,
                 confident_gap: float = 10.0):
        self._get_conn = get_conn
        self._confident_score = confident_score
        self._confident_gap = confident_gap

        # 分区索引：{entity_type: list[entry_dict]}
        self._partitions: dict[str, list[dict]] = {}
        # 脏分区集合，下次 search 时按需重建
        self._dirty_partitions: set[str] = set(_ENTITY_TYPES)
        # 反向索引：(entity_type, entity_id) -> list[entry] 引用
        # 便于按 id 精准移除单行而不重建整个分区
        self._by_entity: dict[tuple[str, int], list[dict]] = {}

        # 拼音缓存：raw_text -> pinyin_str（LRU）
        self._pinyin_cache: OrderedDict[str, str] = OrderedDict()

        # 可重入锁：search 调用 _ensure_index → _build_partition → 仍持有锁
        self._lock = threading.RLock()

    # ---- helpers --------------------------------------------------------

    @staticmethod
    def _normalize(text: str) -> str:
        """去除空格、横杠、斜杠、括号、逗号等干扰字符，统一比较基准

        先去干扰字符再做中文数字还原，这样被标点打断的编号（"一零零-二零一"）
        也能合并成一段连续数字串再整体转换。
        """
        t = _normalize_en_spoken_specs(text)
        t = re.sub(r'[\s\-－/／\(\)（）\[\]【】,，、]+', '', t)
        return re.sub(r'\s+', '', _cn_digits_to_arabic(t)).lower()

    @staticmethod
    def _tokenize(text: str) -> str:
        """中英文边界补空格 + 折叠空格，供 token_set_ratio 切词使用。

        关键场景：ASR / 用户口语 "银色M3螺丝" 没有空格，RapidFuzz 无法切分，
        token_set_ratio 退化成单 token。补空格后变 "银色 m3 螺丝"，与索引项
        "M3 螺丝 银色 8mm" → "m3 螺丝 银色 8mm" 的 token_set_ratio = 100，
        匹配上 "name + variant" 组合索引项。
        """
        # 中文数字还原必须在边界补空格之前：转成阿拉伯数字后才有中↔ASCII 边界，
        # "型号一零零二零一" → "型号100201" → "型号 100201"。顺序反了则不切词。
        t = _cn_digits_to_arabic(text)
        # 中文↔ASCII 边界插空格（中→ASCII，ASCII→中）
        t = re.sub(r'([一-鿿])([A-Za-z0-9])', r'\1 \2', t)
        t = re.sub(r'([A-Za-z0-9])([一-鿿])', r'\1 \2', t)
        # 标点统一替换为空格（保留单词边界，与 _normalize 不同）
        t = re.sub(r'[\-－/／\(\)（）\[\]【】,，、]+', ' ', t)
        # 折叠多空格
        t = re.sub(r'\s+', ' ', t).strip().lower()
        return t

    def _get_pinyin(self, text: str) -> str:
        """将文本转为无声调拼音字符串（带 LRU 缓存）"""
        cache = self._pinyin_cache
        with self._lock:
            cached = cache.get(text)
            if cached is not None:
                cache.move_to_end(text)
                return cached
        # 计算放在锁外（避免阻塞读路径）
        result = ' '.join(lazy_pinyin(text, style=Style.NORMAL))
        with self._lock:
            cache[text] = result
            cache.move_to_end(text)
            while len(cache) > _PINYIN_CACHE_MAX:
                cache.popitem(last=False)
        return result

    # ---- index construction --------------------------------------------

    def _add_entry(self, entity_type: str, entity_id: int, entry: dict,
                   bucket: list[dict]):
        bucket.append(entry)
        self._by_entity.setdefault((entity_type, entity_id), []).append(entry)

    def _build_partition(self, entity_type: str) -> list[dict]:
        """重建单个分区。调用方负责加锁。"""
        bucket: list[dict] = []
        engine = get_engine()
        with engine.connect() as conn:
            if entity_type == "material":
                # 先查 variant：同一 material 的 distinct 非空 variant 列表，
                # 供普通条目（extra.variants）与 name+variant 组合条目共用。
                variant_stmt = select(
                    materials.c.id, materials.c.name, materials.c.sku,
                    materials.c.category, materials.c.tenant_id, materials.c.warehouse_id,
                    batches.c.variant,
                ).select_from(
                    batches.join(materials, batches.c.material_id == materials.c.id)
                ).where(
                    and_(
                        materials.c.is_disabled == 0,
                        batches.c.variant.isnot(None),
                        batches.c.variant != "",
                    )
                ).distinct()
                variant_rows = conn.execute(variant_stmt).fetchall()
                variants_by_mid: dict[int, list[str]] = {}
                for vrow in variant_rows:
                    variants_by_mid.setdefault(vrow.id, []).append(vrow.variant)
                for _vlist in variants_by_mid.values():
                    _vlist.sort()  # 排序保证稳定

                stmt = select(
                    materials.c.id, materials.c.name, materials.c.sku,
                    materials.c.category, materials.c.tenant_id, materials.c.warehouse_id,
                ).where(materials.c.is_disabled == 0)
                for row in conn.execute(stmt).fetchall():
                    mid, name, sku, category = row.id, row.name, row.sku, row.category
                    tid, whid = row.tenant_id, row.warehouse_id
                    extra = {"sku": sku, "category": category, "canonical_name": name,
                             "variants": variants_by_mid.get(mid, [])}
                    self._add_entry("material", mid, {
                        "name": name, "entity_type": "material", "entity_id": mid,
                        "tenant_id": tid, "warehouse_id": whid, "extra": extra,
                        "tokens": self._tokenize(name),
                        "pinyin": self._get_pinyin(self._normalize(name)),
                    }, bucket)
                    if sku and sku != name:
                        self._add_entry("material", mid, {
                            "name": sku, "entity_type": "material", "entity_id": mid,
                            "tenant_id": tid, "warehouse_id": whid, "extra": extra,
                            "tokens": self._tokenize(sku),
                            "pinyin": self._get_pinyin(self._normalize(sku)),
                        }, bucket)
                        combined = f"{sku} {name}"
                        self._add_entry("material", mid, {
                            "name": combined, "entity_type": "material", "entity_id": mid,
                            "tenant_id": tid, "warehouse_id": whid,
                            "extra": extra,
                            "tokens": self._tokenize(combined),
                            "pinyin": self._get_pinyin(self._normalize(combined)),
                        }, bucket)
                        combined_rev = f"{name} {sku}"
                        self._add_entry("material", mid, {
                            "name": combined_rev, "entity_type": "material", "entity_id": mid,
                            "tenant_id": tid, "warehouse_id": whid,
                            "extra": extra,
                            "tokens": self._tokenize(combined_rev),
                            "pinyin": self._get_pinyin(self._normalize(combined_rev)),
                        }, bucket)

                # 索引 "name + variant" 组合（复用上面查好的 variant_rows）
                for row in variant_rows:
                    mid, name, sku, category, tid, whid, variant = (
                        row.id, row.name, row.sku, row.category,
                        row.tenant_id, row.warehouse_id, row.variant,
                    )
                    combined = f"{name} {variant}"
                    self._add_entry("material", mid, {
                        "name": combined, "entity_type": "material", "entity_id": mid,
                        "tenant_id": tid, "warehouse_id": whid,
                        "extra": {
                            "sku": sku, "category": category,
                            "canonical_name": name, "variant": variant,
                            "variants": variants_by_mid.get(mid, []),
                        },
                        "tokens": self._tokenize(combined),
                        "pinyin": self._get_pinyin(self._normalize(combined)),
                    }, bucket)

            elif entity_type == "contact":
                stmt = select(
                    contacts.c.id, contacts.c.name, contacts.c.is_supplier,
                    contacts.c.is_customer, contacts.c.tenant_id, contacts.c.warehouse_id,
                ).where(contacts.c.is_disabled == 0)
                for row in conn.execute(stmt).fetchall():
                    cid, name = row.id, row.name
                    self._add_entry("contact", cid, {
                        "name": name, "entity_type": "contact", "entity_id": cid,
                        "tenant_id": row.tenant_id, "warehouse_id": row.warehouse_id,
                        "extra": {"is_supplier": bool(row.is_supplier),
                                  "is_customer": bool(row.is_customer)},
                        "tokens": self._tokenize(name),
                        "pinyin": self._get_pinyin(self._normalize(name)),
                    }, bucket)

            elif entity_type == "operator":
                stmt = select(
                    users.c.id, users.c.username, users.c.display_name, users.c.tenant_id,
                ).where(
                    and_(
                        users.c.is_disabled == 0,
                        users.c.role.in_((RoleName.OPERATE.value, RoleName.ADMIN.value)),
                    )
                )
                for row in conn.execute(stmt).fetchall():
                    uid, username, display_name = row.id, row.username, row.display_name
                    tid = row.tenant_id
                    if display_name:
                        self._add_entry("operator", uid, {
                            "name": display_name, "entity_type": "operator", "entity_id": uid,
                            "tenant_id": tid, "warehouse_id": None, "extra": {},
                            "tokens": self._tokenize(display_name),
                            "pinyin": self._get_pinyin(self._normalize(display_name)),
                        }, bucket)
                    if username != display_name:
                        self._add_entry("operator", uid, {
                            "name": username, "entity_type": "operator", "entity_id": uid,
                            "tenant_id": tid, "warehouse_id": None, "extra": {},
                            "tokens": self._tokenize(username),
                            "pinyin": self._get_pinyin(self._normalize(username)),
                        }, bucket)

        return bucket

    def _ensure_index(self):
        """按需重建脏分区。"""
        with self._lock:
            if not self._dirty_partitions:
                return
            dirty = list(self._dirty_partitions)
            for et in dirty:
                # 清掉该分区在反向索引里的引用
                old = self._partitions.get(et, [])
                if old:
                    seen_ids = {(e["entity_type"], e["entity_id"]) for e in old}
                    for key in seen_ids:
                        self._by_entity.pop(key, None)
                self._partitions[et] = self._build_partition(et)
                self._dirty_partitions.discard(et)

    # ---- public invalidation -------------------------------------------

    def invalidate_cache(self, entity_type: str | None = None,
                         tenant_id: int | None = None,
                         warehouse_id: int | None = None,
                         entity_id: int | None = None):
        """写操作后调用以使缓存失效。

        粒度（从粗到细）：
        - 全 None：完整失效（向后兼容）
        - entity_type only：只失效该类型分区
        - entity_type + tenant_id [+ warehouse_id]：只丢该 scope 下的条目，下次重建时整分区刷新
        - entity_type + entity_id：精准移除单实体的所有索引条目，分区不重建
        """
        with self._lock:
            if entity_type is None:
                # 全失效
                self._dirty_partitions = set(_ENTITY_TYPES)
                return

            if entity_type not in _ENTITY_TYPES:
                # 未知类型：保守做完整失效
                self._dirty_partitions = set(_ENTITY_TYPES)
                return

            if entity_id is not None:
                # 精准单行移除：从分区和反向索引里同时清理
                key = (entity_type, entity_id)
                entries = self._by_entity.pop(key, None)
                if entries:
                    bucket = self._partitions.get(entity_type)
                    if bucket is not None:
                        ent_set = {id(e) for e in entries}
                        self._partitions[entity_type] = [
                            e for e in bucket if id(e) not in ent_set
                        ]
                # 不标 dirty：单行已剔除，无需重建
                return

            # entity_type [+tenant_id +warehouse_id]：标分区为脏
            # tenant_id / warehouse_id 目前不做更细粒度的部分清理 —— 直接整分区重建。
            # 这仍比"重建所有分区"省 2/3 的功夫，且实现简单。
            self._dirty_partitions.add(entity_type)

    # ---- scoring -------------------------------------------------------

    def _judge_confident(self, candidates: list[dict]) -> bool:
        if not candidates:
            return False
        best = candidates[0]
        if len(candidates) >= 2 and best["score"] == candidates[1]["score"]:
            return False
        if len(candidates) == 1:
            return best["score"] >= 75.0
        # 只有精确匹配（score >= 100.0 且严格高于次优，上面已排除平分）才跳过 gap 检查；
        # 非精确的短串子串命中（如 "M4" 命中 "螺母 M4" 得 95.0）若同时存在相近的
        # 次优候选（如 93.3 / 92.9），必须经过 gap > 5.0 校验才能判 confident。
        if best["score"] >= 100.0:
            return True
        gap = best["score"] - candidates[1]["score"]
        if best["score"] >= 90.0:
            return gap > 5.0
        return best["score"] >= self._confident_score and gap > self._confident_gap

    def _calc_score(self, norm_query: str, query_pinyin: str,
                    norm_name: str, name_pinyin: str,
                    query_tokens: str | None = None,
                    name_tokens: str | None = None) -> float:
        if norm_query in norm_name:
            return 90.0 + 10.0 * (len(norm_query) / len(norm_name))
        if norm_name in norm_query:
            ratio = len(norm_name) / len(norm_query)
            return 50.0 + 30.0 * ratio

        text_ratio = fuzz.ratio(norm_query, norm_name)
        text_partial = fuzz.partial_ratio(norm_query, norm_name)
        text_score = text_ratio * 0.4 + text_partial * 0.6

        # token_set_ratio：顺序无关 + 子集容忍。
        # 处理 "银色 M3 螺丝" vs "M3 螺丝 银色 8mm" 这种口语顺序与索引顺序不一致的情况。
        # 乘 0.95 略加权降，避免压过精确子串匹配（90+）的稳定排序。
        if query_tokens and name_tokens:
            text_token_set = fuzz.token_set_ratio(query_tokens, name_tokens) * 0.95
            text_score = max(text_score, text_token_set)

        pinyin_ratio = fuzz.ratio(query_pinyin, name_pinyin) * 0.85
        pinyin_token = fuzz.token_sort_ratio(query_pinyin, name_pinyin) * 0.8
        pinyin_score = max(pinyin_ratio, pinyin_token)

        return max(text_score, pinyin_score)

    @staticmethod
    def _sku_tokens(norm_query: str) -> list[str]:
        """Extract code-like tokens from a normalized mixed-language query."""
        return re.findall(r'[a-z]+\d+|\d+', norm_query)

    def _sku_name_score(self, norm_query: str, entry: dict) -> float | None:
        """Boost material matches when SKU/code and name both appear in any order.

        This covers spoken forms such as "SKU为LV0045的电极帽" and "电极帽LB0045".
        The SKU token may be slightly off (e.g. V heard as B), but the material
        name must also be present to avoid broad code-only false positives.
        """
        extra = entry.get("extra") or {}
        sku = extra.get("sku")
        canonical_name = extra.get("canonical_name")
        if not sku or not canonical_name:
            return None

        norm_sku = self._normalize(sku)
        norm_canonical = self._normalize(canonical_name)
        if not norm_sku or not norm_canonical or norm_canonical not in norm_query:
            return None

        best_token_score = 0.0
        sku_digits = ''.join(re.findall(r'\d+', norm_sku))
        for token in self._sku_tokens(norm_query):
            token_score = fuzz.ratio(token, norm_sku)
            token_digits = ''.join(re.findall(r'\d+', token))
            if sku_digits and token_digits == sku_digits:
                token_score = max(token_score, 92.0)
            best_token_score = max(best_token_score, token_score)

        if best_token_score >= 90.0:
            return 96.0 + min((best_token_score - 90.0) / 10.0, 1.0)
        if best_token_score >= 80.0:
            return 90.0 + (best_token_score - 80.0) * 0.4
        return None

    # ---- public search -------------------------------------------------

    def search(self, query: str, entity_type: str = "all",
               top_k: int = 5, threshold: float = 50.0,
               tenant_id: int | None = None,
               warehouse_id: int | None = None,
               warehouse_ids: set[int] | None = None) -> list[dict]:
        """``warehouse_ids``：允许的仓库集合，对齐 SQL 侧的
        ``build_authorized_scope_predicates``。``None`` = 不限；空集 = 全部
        排除（等价于谓词里的 ``false()``）。语义跟随 SQL ``IN``：仓库为 NULL
        的条目也不在集合内，故一并排除。
        """
        self._ensure_index()

        norm_query = self._normalize(query)
        if not norm_query:
            return []
        query_pinyin = self._get_pinyin(norm_query)
        # 用原始 query（保留中英文边界信息）做 tokenize，给 token_set_ratio 用
        query_tokens = self._tokenize(query)
        results = []

        # 在锁内拍快照，避免并发写入时迭代损坏
        with self._lock:
            if entity_type == "all":
                buckets = list(self._partitions.values())
            else:
                buckets = [self._partitions.get(entity_type, [])]
            # snapshot：复制成单一 list 以便锁外迭代
            snapshot = [e for b in buckets for e in b]

        for entry in snapshot:
            if entity_type != "all" and entry["entity_type"] != entity_type:
                continue
            if tenant_id is not None:
                entry_tid = entry.get("tenant_id")
                if entry_tid is not None and entry_tid != tenant_id:
                    continue
            if warehouse_id is not None:
                entry_whid = entry.get("warehouse_id")
                if entry_whid is not None and entry_whid != warehouse_id:
                    continue
            # 只对 material 生效：contact/operator 是租户级，表上根本没有
            # warehouse_id 列（SQL 侧同样不加仓库过滤），一并过滤会全部误杀。
            if warehouse_ids is not None and entry["entity_type"] == "material":
                if entry.get("warehouse_id") not in warehouse_ids:
                    continue

            norm_name = self._normalize(entry["name"])
            name_pinyin = entry["pinyin"]
            name_tokens = entry.get("tokens")
            score = self._calc_score(norm_query, query_pinyin, norm_name, name_pinyin,
                                     query_tokens=query_tokens, name_tokens=name_tokens)
            sku_name_score = self._sku_name_score(norm_query, entry)
            if sku_name_score is not None:
                score = max(score, sku_name_score)

            if score >= threshold:
                results.append({
                    "name": entry["name"],
                    "score": round(score, 1),
                    "entity_type": entry["entity_type"],
                    "entity_id": entry["entity_id"],
                    "extra": entry["extra"],
                })

        results.sort(key=lambda x: x["score"], reverse=True)

        seen = set()
        deduped = []
        for r in results:
            key = (r["entity_type"], r["entity_id"])
            if key not in seen:
                seen.add(key)
                deduped.append(r)

        if deduped:
            top_score = deduped[0]["score"]
            deduped = [r for r in deduped if top_score - r["score"] <= 20]

        return deduped[:top_k]

    def resolve(self, query: str, entity_type: str = "all",
                tenant_id: int | None = None,
                warehouse_id: int | None = None,
                warehouse_ids: set[int] | None = None) -> dict:
        candidates = self.search(
            query, entity_type=entity_type, top_k=5, threshold=50.0,
            tenant_id=tenant_id, warehouse_id=warehouse_id,
            warehouse_ids=warehouse_ids,
        )

        if not candidates:
            return {"best_match": None, "confident": False, "candidates": candidates}

        best = candidates[0]
        confident = self._judge_confident(candidates)
        return {"best_match": best, "confident": confident, "candidates": candidates}

    def resolve_location_in_scope(self, material_id: int, warehouse_id: int,
                                   query: str) -> dict:
        """按产品+仓库作用域对 location 做模糊匹配（绕过全局索引）。"""
        if not query:
            return {"best_match": None, "confident": False, "candidates": []}

        engine = get_engine()
        stmt = select(batches.c.location).where(
            and_(
                batches.c.material_id == material_id,
                batches.c.warehouse_id == warehouse_id,
                batches.c.is_exhausted == 0,
                batches.c.quantity > 0,
                batches.c.location.isnot(None),
                batches.c.location != "",
            )
        ).distinct()
        with engine.connect() as conn:
            locations = [r.location for r in conn.execute(stmt).fetchall()]

        if not locations:
            return {"best_match": None, "confident": False, "candidates": []}

        norm_query = self._normalize(query)
        if not norm_query:
            return {"best_match": None, "confident": False, "candidates": []}
        query_pinyin = self._get_pinyin(norm_query)

        scored = []
        for loc in locations:
            norm_loc = self._normalize(loc)
            loc_pinyin = self._get_pinyin(norm_loc)
            score = self._calc_score(norm_query, query_pinyin, norm_loc, loc_pinyin)
            if score >= 50.0:
                scored.append({
                    "name": loc,
                    "score": round(score, 1),
                    "entity_type": "location",
                    "entity_id": None,
                    "extra": {},
                })

        scored.sort(key=lambda x: x["score"], reverse=True)
        if scored:
            top_score = scored[0]["score"]
            scored = [r for r in scored if top_score - r["score"] <= 20]

        if not scored:
            return {"best_match": None, "confident": False, "candidates": []}

        best = scored[0]
        confident = self._judge_confident(scored)
        return {"best_match": best, "confident": confident, "candidates": scored[:5]}

    def resolve_variant_in_scope(self, material_id: int, warehouse_id: int | None,
                                  query: str) -> dict:
        """按产品（+可选仓库）作用域对 variant 做模糊匹配（绕过全局索引）。

        用于把语音表述的规格（"黑色 10 毫米"）归一到库内实际值（"黑色 10mm"）。
        warehouse_id 为 None 时不过滤仓库。
        """
        if not query:
            return {"best_match": None, "confident": False, "candidates": []}

        engine = get_engine()
        preds = [
            batches.c.material_id == material_id,
            batches.c.is_exhausted == 0,
            batches.c.quantity > 0,
            batches.c.variant.isnot(None),
            batches.c.variant != "",
        ]
        if warehouse_id is not None:
            preds.append(batches.c.warehouse_id == warehouse_id)
        stmt = select(batches.c.variant).where(and_(*preds)).distinct()
        with engine.connect() as conn:
            variants = sorted({r.variant for r in conn.execute(stmt).fetchall()})

        if not variants:
            return {"best_match": None, "confident": False, "candidates": []}

        norm_query = self._normalize(query)
        if not norm_query:
            return {"best_match": None, "confident": False, "candidates": []}
        query_pinyin = self._get_pinyin(norm_query)

        scored = []
        for variant in variants:
            norm_variant = self._normalize(variant)
            variant_pinyin = self._get_pinyin(norm_variant)
            score = self._calc_score(norm_query, query_pinyin,
                                     norm_variant, variant_pinyin)
            if score >= 50.0:
                scored.append({
                    "name": variant,
                    "score": round(score, 1),
                    "entity_type": "variant",
                    "entity_id": None,
                    "extra": {},
                })

        scored.sort(key=lambda x: x["score"], reverse=True)
        if scored:
            top_score = scored[0]["score"]
            scored = [r for r in scored if top_score - r["score"] <= 20]

        if not scored:
            return {"best_match": None, "confident": False, "candidates": []}

        best = scored[0]
        confident = self._judge_confident(scored)
        return {"best_match": best, "confident": confident, "candidates": scored[:5]}
