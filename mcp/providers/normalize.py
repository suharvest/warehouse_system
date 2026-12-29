"""查询词归一化 —— 共享原语与非破坏性入口契约。

语音链路送进来的查询词常见两类噪声（ASR 中文数字/口语规格、LLM 引导前缀与同音词）。
为避免在精确 SQL/ERP 查询前误改真实物料名（如 ``B一二三`` vs ``B123``、
``M四`` vs ``M4``、``三安光电``）或绕过字面-vs-ITN 冲突检测，系统实行两层职责分离：

1. **MCP 工具入口（``normalize_query_literal``）**：仅做非破坏性首尾去空，
   原样透传原始字面值；``batch_no`` / ``new_location`` 不经通用查询装饰器。
2. **Provider / 后端匹配层（``normalize_query`` / ``normalize_for_match``）**：
   先做字面精确匹配，再将 ITN、引导前缀剥离与同音词作为**非破坏性候选/冲突召回**
   参与匹配与歧义检测（自有后端 ``DefaultProvider`` + ``FuzzyMatcher`` 与继承
   ``LocalMatchMixin`` 的外部 ERP Provider 均已内置；自定义未继承 ``LocalMatchMixin``
   的外部 Provider 若需口语归一化，应在其非精确匹配分支显式调用 ``normalize_query``）。

所有纯函数均委托唯一共享实现 ``backend/spoken_itn.py`` 并满足幂等性：``f(f(x)) == f(x)``。
"""

import importlib.util
from pathlib import Path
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
    "normalize_query_literal",
    "normalize_query",
]


def _load_spoken_itn():
    """加载唯一共享模块 backend/spoken_itn.py（零复制、零 sys.path 污染）。

    打包前提：独立分发 ``mcp/`` 时须同时提供 ``spoken_itn.py``（放在
    ``PYTHONPATH`` 或同级 ``backend/spoken_itn.py``）；仓库内两个 Dockerfile
    均已同时复制 ``backend/`` 与 ``mcp/``。
    """
    try:
        import spoken_itn as _mod  # type: ignore
        return _mod
    except ImportError:
        pass
    try:
        from backend import spoken_itn as _mod  # type: ignore
        return _mod
    except ImportError:
        pass
    target = Path(__file__).resolve().parents[2] / "backend" / "spoken_itn.py"
    spec = importlib.util.spec_from_file_location("_warehouse_spoken_itn", target)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载共享 ITN 模块: {target}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_spoken_itn = _load_spoken_itn()
_CN_DIGIT_MAP = _spoken_itn.CN_DIGIT_MAP
_CN_DIGIT_RUN = _spoken_itn.CN_DIGIT_RUN
_normalize_spoken_specs = _spoken_itn.apply_spoken_itn
cn_serial_digits_to_arabic = _spoken_itn.cn_serial_digits_to_arabic
cn_digits_in_code_context = _spoken_itn.cn_digits_in_code_context
dash_words_to_hyphen = _spoken_itn.dash_words_to_hyphen
strip_query_prefix = _spoken_itn.strip_query_prefix
fullwidth_to_halfwidth = _spoken_itn.fullwidth_to_halfwidth
normalize_for_match = _spoken_itn.normalize_for_match


def cn_digits_to_arabic(text: str) -> str:
    """把连续的中文数字单字串及中/英文口语规格转成阿拉伯数字，其余原样保留。

    直接委派给唯一共享模块 ``backend/spoken_itn.py``。

    >>> cn_digits_to_arabic('查询型号一零零二零一的库存')
    '查询型号100201的库存'
    >>> cn_digits_to_arabic('三通')
    '三通'
    >>> cn_digits_to_arabic('三十五')
    '三十五'
    """
    return _spoken_itn.apply_spoken_itn(text)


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


# ── 组合入口 ──

def normalize_query_literal(text, synonyms: dict = None):
    """非破坏性字面透传（供 MCP 精确 SQL 查询优先路径使用）。

    仅去除首尾空白（若去空后为空则保留原值），**绝不**在精确 SQL 前改写
    中文数字（如 ``B一二三`` → ``B123``）、全角字符、口播连字符、引导前缀
    或同音词，保证字面精确匹配优先与字面-vs-ITN 冲突检测不被绕过。
    """
    if not isinstance(text, str) or not text:
        return text
    return text.strip() or text


def normalize_query(text, synonyms: dict = None):
    """Provider/匹配层非破坏性候选生成用查询词归一化（MCP 工具入口使用 ``normalize_query_literal``，仅去首尾空白）。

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
