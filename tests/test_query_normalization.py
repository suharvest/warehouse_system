"""查询词归一化：纯函数行为 + 工具入口装饰器 + 跨模块一致性。

背景（2026-08-19 现场故障）：设备念「按照型号幺零零二零一」，ASR 转写成
中文数字、LLM 又把「型号」当成名称的一部分传进来，最终 ``product_name`` 是
``"型号幺零零二零一"``，外部 ERP 侧 difflib 打分连候选下限（0.34）都到不了，
返回「未找到备品」。

修复放在 MCP 工具入口而不是某个 Provider 里 —— 这两类噪声与后端是谁无关，
放在入口处客户自己写的 Provider 一行不用改就能受益。
"""

import os
import sys

import pytest

_MCP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mcp")
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

from providers.normalize import (  # noqa: E402
    cn_digits_to_arabic,
    fullwidth_to_halfwidth,
    normalize_query,
    normalize_query_literal,
    strip_query_prefix,
)


class TestChineseNumerals:
    """ASR 把编号逐字念出来，WMS 里存的是阿拉伯数字。"""

    @pytest.mark.parametrize("src,want", [
        ("一零零二零一", "100201"),
        ("幺零零二零一", "100201"),          # 口语把 1 念成「幺」
        ("幺九五零", "1950"),
        ("一二三四五六七八九零", "1234567890"),
        ("查询型号一零零二零一的库存", "查询型号100201的库存"),
    ])
    def test_converts_digit_runs(self, src, want):
        assert cn_digits_to_arabic(src) == want

    @pytest.mark.parametrize("src", [
        "三通",              # 单个数字字，不足 3 个
        "一字螺丝刀",
        "四氟垫片",
        "六角螺栓",
        "第一批次",
        "二三",              # 只有 2 个
        "三十五",            # 含位词，是计量不是编号
        "一二三十五",        # 数字串后紧邻「十」，整段不转
        "两百三十五个",
        "100201",            # 已是阿拉伯数字
        "上钳口",
    ])
    def test_leaves_non_serial_text_intact(self, src):
        assert cn_digits_to_arabic(src) == src


class TestSpokenSpecNormalization:
    """中文口语规格 ITN：尺寸乘积、字母+数字型号、数值+单位。"""

    @pytest.mark.parametrize("src,want", [
        # 字母 + 中文数字型号
        ("M四", "M4"),
        ("CM四", "CM4"),
        ("E三Z", "E3Z"),
        ("螺母 M四", "螺母 M4"),
        ("罗姆M四", "罗姆M4"),
        # 数值 + 单位
        ("四百瓦", "400W"),
        ("四百瓦特", "400W"),
        ("伺服电机 四百瓦", "伺服电机 400W"),
        ("一百五瓦", "150W"),
        ("一百零五瓦", "105W"),
        ("二十四伏五安", "24V 5A"),
        ("二十四伏 五安", "24V 5A"),
        ("开关电源 二十四伏五安", "开关电源 24V 5A"),
        ("三点三伏", "3.3V"),
        ("五安培", "5A"),
        ("十千瓦", "10kW"),
        ("三千瓦", "3kW"),
        ("一点五千瓦", "1.5kW"),
        ("三千五百瓦", "3500W"),
        ("一千二百三十四瓦", "1234W"),
        ("八路", "8路"),
        ("八路 继电器", "8路 继电器"),
        ("五米", "5m"),
        ("五米 线缆", "5m 线缆"),
        # NxM 乘积（必须在字母+数字之前执行，防止 x零七 被提前切分）
        ("四x零七十五", "4x0.75"),
        ("四X零七十五", "4x0.75"),
        ("四乘零七十五", "4x0.75"),
        ("四×零七十五", "4x0.75"),
        ("四x零点七五", "4x0.75"),
        ("四x零零五", "4x0.05"),
        ("三x一点五", "3x1.5"),
        ("二点五乘三", "2.5x3"),
        ("零点五乘三", "0.5x3"),
        ("四x十二", "4x12"),
        # M-R3-07: 百/千位完整尺寸操作数正确转换，不截断半截数字
        ("一百二十乘三十毫米", "120x30毫米"),
        ("三乘一百二十", "3x120"),
        ("一千二百乘三百", "1200x300"),
        ("拖链电缆 四x零七十五", "拖链电缆 4x0.75"),
    ])
    def test_converts_spoken_specs(self, src, want):
        assert cn_digits_to_arabic(src) == want
        assert normalize_query(src) == want

    @pytest.mark.parametrize("src", [
        "三通",
        "一字螺丝刀",
        "四氟垫片",
        "六角螺栓",
        "三十五",
        "一二三十五",
        "两百三十五个",
        "10-8四通",
        "A-三十五个",
        "X二十个",
        # Blocker 1.1: 中文单字单位紧跟汉字是词素而非物理单位
        "三安光电",
        "九安医疗",
        "五瓦楞纸箱",
        "一安装支架",
        "一米白色胶带",
        "三伏贴",
        "八路继电器",
        "五米线缆",
        # M-R2-08: 字母前缀后紧跟汉语词素绝不误改
        "A一字螺丝刀",
    ])
    def test_does_not_corrupt_ordinary_names_or_counts(self, src):
        assert cn_digits_to_arabic(src) == src
        assert normalize_query(src) == src

    def test_long_pathological_inputs_do_not_recurse_or_hang(self):
        """M-R2-07: 超长重复中文/英文输入不得触发 RecursionError 或平方复杂度。"""
        import time
        for payload in ("一瓦" * 1100, "一瓦" * 120 + "楞", "one " * 500):
            t0 = time.perf_counter()
            out = cn_digits_to_arabic(payload)
            elapsed = time.perf_counter() - t0
            assert isinstance(out, str)
            assert elapsed < 0.2, f"ITN 处理过慢 ({elapsed:.3f}s)"

    @pytest.mark.parametrize("src", [
        "M四", "CM四", "四百瓦", "二十四伏五安", "四x零七十五",
        "拖链电缆 四x零七十五", "螺母 M四", "开关电源 二十四伏五安",
    ])
    def test_spoken_spec_idempotent(self, src):
        once = normalize_query(src)
        assert normalize_query(once) == once


class TestEnglishSpokenSpecNormalization:
    """英文口语数字/工业规格 ITN 与严格词边界防误伤。"""

    @pytest.mark.parametrize("src,want", [
        # 字母型号前缀 + 英文数词
        ("M Four", "M4"),
        ("M-four", "M4"),
        ("m four", "m4"),
        ("CM Four", "CM4"),
        ("M Four by Twelve", "M4x12"),
        ("M Four x Twelve", "M4x12"),
        ("M Four by Twelve millimeters", "M4x12mm"),
        ("M4 by 12 mm", "M4x12mm"),
        ("M4 by 12mm", "M4x12mm"),
        ("4 by 12 millimeters", "4x12mm"),
        ("bolt 4 by 12 mm", "bolt 4x12mm"),
        ("size 4 by 12 mm", "size 4x12mm"),
        ("bolt-4x12mm", "bolt-4x12mm"),
        ("bolt four x twelve millimeters", "bolt 4x12mm"),
        ("M4 by 12", "M4x12"),
        ("4 by 0.75", "4x0.75"),
        ("four by zero point seven five", "4x0.75"),
        ("four x twelve", "4x12"),
        ("E Three Z", "E3Z"),
        ("E Three A", "E3A"),
        ("SHT Thirty", "SHT30"),
        ("Cat Six", "Cat6"),
        ("Sixteen G", "16G"),
        ("Sixteen GB", "16GB"),
        ("16 GB", "16GB"),
        ("F One dash Zero Two", "F1-02"),
        ("F One Oh Two", "F102"),
        ("F1-Zero Two", "F1-02"),
        ("R three oh five", "R305"),
        ("R three zero five", "R305"),
        ("M twenty four", "M24"),
        ("M four hundred", "M400"),
        ("螺母 M Four", "螺母 M4"),
        ("螺母M Four", "螺母M4"),
        ("M four o ring", "M4 o ring"),
        # 英文数词/阿拉伯数字 + 工业单位
        ("four hundred watts", "400W"),
        ("400 watts", "400W"),
        ("four hundred watt", "400W"),
        ("twenty four volts", "24V"),
        ("twenty-four volts", "24V"),
        ("24 volts", "24V"),
        ("24 volt", "24V"),
        ("five amps", "5A"),
        ("5 amps", "5A"),
        ("5 amp", "5A"),
        ("twenty four volts five amps", "24V 5A"),
        ("three hundred five meters", "305m"),
        ("three hundred and five meters", "305m"),
        ("three oh five meters", "305m"),
        ("three zero five meters", "305m"),
        ("305 meters", "305m"),
        ("twelve millimeters", "12mm"),
        ("12 mm", "12mm"),
        ("servo motor four hundred watts", "servo motor 400W"),
        ("three point three volts", "3.3V"),
        ("two thousand four hundred watts", "2400W"),
        ("10 M four", "10 M4"),
        ("24 V 5 A", "24V 5A"),
        ("Check stock on M Four.", "Check stock on M4."),
    ])
    def test_converts_english_spoken_specs(self, src, want):
        assert cn_digits_to_arabic(src) == want
        assert normalize_query(src) == want

    @pytest.mark.parametrize("src", [
        "motor",
        "sensor",
        "format",
        "someone",
        "stone",
        "motion",
        "raspberry pi",
        "for",
        "to",
        "too",
        "for one",
        "to two",
        "too four",
        "this one",
        "no one",
        "need four",
        "a dash of salt",
        "5 a day",
        "give me five a day",
        "16 g",
        "five g",
        # Blocker 1.2 / M-R2-08: 非法英文复合数词语法绝不相加或拼接
        "twenty thirty watts",
        "twenty twelve volts",
        "ten ten amps",
        "one hundred hundred watts",
        "one and two watts",
        # Blocker 1.3: 普通英文名词前缀与习语绝不改写
        "nut four",
        "bolt ten",
        "size six",
        "one by one",
        "two by two",
        "four by twelve",
        "NUT FOUR",
        "SIZE SIX",
        "ONE BY ONE",
    ])
    def test_does_not_corrupt_ordinary_english(self, src):
        assert cn_digits_to_arabic(src) == src
        assert normalize_query(src) == src

    @pytest.mark.parametrize("src", [
        "三安光电", "M Four", "M-four", "四百瓦", "十千瓦",
        "twenty thirty watts", "nut four", "bolt ten", "size six", "one by one",
        # B-R2-01: 精确 SQL 前严禁改写连续中文数字、全角、口播连字符与引导前缀
        "B一二三", "ＡＢＣ", "一零杠八", "型号100201", "丝通阀",
    ])
    def test_literal_entry_is_non_destructive(self, src):
        """MCP 入口默认走非破坏性 normalize_query_literal，严禁在精确 SQL 前改写输入。"""
        assert normalize_query_literal(src) == src
        assert normalize_query_literal(f"  {src}  ") == src

    @pytest.mark.parametrize("src", [
        "M Four", "M-four", "CM Four", "M Four by Twelve", "M Four x Twelve",
        "E Three Z", "SHT Thirty", "Cat Six", "Sixteen G", "Sixteen GB",
        "F One dash Zero Two", "F One Oh Two", "four hundred watts",
        "twenty four volts five amps", "three hundred five meters",
        "twelve millimeters", "M four o ring",
    ])
    def test_english_spoken_spec_idempotent(self, src):
        once = normalize_query(src)
        assert normalize_query(once) == once


class TestQueryPrefix:
    """LLM 把用户话里的引导词一起塞进参数。"""

    @pytest.mark.parametrize("src,want", [
        ("型号100201", "100201"),
        ("规格4IO-2.0-3.2-12-A", "4IO-2.0-3.2-12-A"),
        ("物料编码：ABC-123", "ABC-123"),
        ("备件号 X9", "X9"),
        ("SKU 0001", "0001"),
        ("sku0001", "0001"),
        ("part no. 55", "55"),
    ])
    def test_strips_leading_prefix(self, src, want):
        assert strip_query_prefix(src) == want

    def test_longest_prefix_wins(self):
        """「物料编码」不该被「编码」抢先匹配掉一半。"""
        assert strip_query_prefix("物料编码ABC") == "ABC"

    def test_prefix_only_input_keeps_original(self):
        """剥完为空则保留原文，否则查询彻底失去意义。"""
        assert strip_query_prefix("型号") == "型号"
        assert normalize_query("型号") == "型号"

    @pytest.mark.parametrize("src", [
        "上钳口",
        "M3 螺丝",
        "1950110011073A",
        "查询型号100201的库存",   # 前缀不在开头，整句不动
    ])
    def test_leaves_other_text_intact(self, src):
        assert strip_query_prefix(src) == src


class TestFullwidth:
    @pytest.mark.parametrize("src,want", [
        ("ＡＢＣ－１２３", "ABC-123"),
        ("１００２０１", "100201"),
        ("　", " "),                    # 全角空格
    ])
    def test_converts_fullwidth_ascii(self, src, want):
        assert fullwidth_to_halfwidth(src) == want

    @pytest.mark.parametrize("src", [
        "，。、",          # 中文标点
        "（银色）",        # 全角括号：物料名里是内容的一部分
        "：；！？",
    ])
    def test_leaves_cjk_punctuation_alone(self, src):
        """不转全角标点。

        全角括号/逗号也落在 0xFF01-0xFF5E 区间，无脑整段转会把
        "电极帽（银色）" 改写成 "电极帽(银色)"，若 ERP 存的是全角，
        精确匹配就断了。
        """
        assert fullwidth_to_halfwidth(src) == src


class TestNormalizeQuery:
    """组合入口，顺序敏感。"""

    @pytest.mark.parametrize("src,want", [
        # 现场故障的真实输入
        ("型号幺零零二零一", "100201"),
        ("型号一零零二零一", "100201"),
        # 前缀要在 ITN 之后剥：前缀正则不认中文数字
        ("规格幺九五零", "1950"),
        # 全角要最先转：否则前缀正则的 [\s:：] 吃不到全角冒号
        ("型号：１００２０１", "100201"),
        ("ＳＫＵ　０００１", "0001"),
        # 不该动的
        ("上钳口", "上钳口"),
        ("三通阀", "三通阀"),
        ("M3 螺丝", "M3 螺丝"),
        ("1950110011073A", "1950110011073A"),
        ("100201", "100201"),
        # m-R11-01: 非法中文数词序列绝不得在内部重启局部转换
        ("十百瓦", "十百瓦"),
        ("十十瓦", "十十瓦"),
        ("百百瓦", "百百瓦"),
        ("十百千瓦", "十百千瓦"),
    ])
    def test_normalize(self, src, want):
        assert normalize_query(src) == want

    @pytest.mark.parametrize("src", [
        "型号幺零零二零一", "上钳口", "型号", "100201",
        "物料编码：ABC-123", "三十五", "",
    ])
    def test_idempotent(self, src):
        once = normalize_query(src)
        assert normalize_query(once) == once

    @pytest.mark.parametrize("value", [None, 123, 0, [], {}, True])
    def test_non_string_passes_through(self, value):
        """不做类型强转：静默转换会掩盖上游的错误。"""
        assert normalize_query(value) is value

    def test_preserves_literal_for_erp_exact_lookup(self):
        """不做去标点等激进归一化。

        parts_wms 在拉全量列表失败时会退化成拿这个词直接调 ERP 的精确查询
        接口，字面值被破坏就查不到了。去标点属于各 Provider 的匹配层。
        """
        assert normalize_query("4IO-2.0-3.2-12-A") == "4IO-2.0-3.2-12-A"
        assert normalize_query("A-01/B-02") == "A-01/B-02"
        assert normalize_query("电极帽（银色）") == "电极帽（银色）"


class TestConsistencyWithFuzzyMatch:
    """两处 ITN 实现必须行为一致，否则本地模式和外部 ERP 模式理解不同。

    backend/fuzzy_match.py 的那份在匹配层（去标点后再转），
    mcp/providers/normalize.py 的这份在工具入口。规则一旦漂移，同一句话
    在两种部署模式下会得到不同结果，且极难排查。
    """

    def test_matches_fuzzy_match_itn(self):
        backend_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"
        )
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from fuzzy_match import _cn_digits_to_arabic as backend_itn

        samples = [
            "一零零二零一", "幺零零二零一", "幺九五零", "一二三四五六七八九零",
            "三通", "一字螺丝刀", "四氟垫片", "六角螺栓", "第一批次",
            "二三", "三十五", "一二三十五", "两百三十五个",
            "100201", "上钳口", "M3 螺丝", "1950110011073A",
            "查询型号一零零二零一的库存", "",
            "M四", "CM四", "E三Z", "四百瓦", "一百五瓦", "一百零五瓦",
            "二十四伏五安", "二十四伏 五安", "三点三伏", "八路继电器", "五米线缆",
            "四x零七十五", "四x零点七五", "四x零零五", "三x一点五", "四x十二",
            "螺母 M四", "罗姆M四", "伺服电机 四百瓦", "拖链电缆 四x零七十五",
            "开关电源 二十四伏五安", "10-8四通", "X二十个",
            "三安光电", "九安医疗", "五瓦楞纸箱", "一安装支架", "一米白色胶带",
            "三伏贴", "十千瓦", "三千瓦", "一点五千瓦", "三千五百瓦",
            "twenty thirty watts", "nut four", "bolt ten", "size six", "one by one",
            "4 by 0.75", "four by zero point seven five",
            "M Four", "M-four", "CM Four", "M Four by Twelve", "M Four x Twelve",
            "M Four by Twelve millimeters", "M4 by 12 mm", "M4 by 12mm", "4 by 12 millimeters",
            "bolt 4 by 12 mm", "size 4 by 12 mm", "bolt-4x12mm", "bolt four x twelve millimeters",
            "E Three Z", "E Three A", "SHT Thirty", "Cat Six",
            "Sixteen G", "Sixteen GB", "F One dash Zero Two", "F One Oh Two",
            "R three oh five", "R three zero five", "M twenty four", "M four hundred",
            "four hundred watts", "400 watts", "four hundred watt",
            "twenty four volts", "twenty-four volts", "24 volts", "24 volt",
            "five amps", "5 amps", "5 amp", "twenty four volts five amps",
            "three hundred five meters", "305 meters", "twelve millimeters", "12 mm",
            "three oh five meters", "three zero five meters",
            "three point three volts", "two thousand four hundred watts",
            "motor", "sensor", "format", "someone", "stone", "motion",
            "raspberry pi", "for one", "to two", "too four", "this one",
            "no one", "need four", "M four o ring", "10 M four", "24 V 5 A",
            "Check stock on M Four.",
        ]
        mismatched = [
            (s, cn_digits_to_arabic(s), backend_itn(s))
            for s in samples
            if cn_digits_to_arabic(s) != backend_itn(s)
        ]
        assert not mismatched, f"ITN 规则已漂移: {mismatched}"


class TestToolDecorator:
    """装饰器在工具入口做非破坏性字面透传（仅去首尾空白），不抢在精确 SQL 前改写字面值。"""

    @staticmethod
    def _make(param_names, fn):
        import warehouse_mcp
        return warehouse_mcp._normalize_query_args(*param_names)(fn)

    def test_trims_keyword_argument_without_rewriting_literal(self):
        seen = {}

        def tool(product_name=None):
            seen["v"] = product_name
            return {"success": True}

        self._make(["product_name"], tool)(product_name="  B一二三  ")
        assert seen["v"] == "B一二三"

    def test_trims_positional_argument_without_rewriting_literal(self):
        """MCP 走 kwargs，但内部/测试可能用位置参数。"""
        seen = {}

        def tool(product_name):
            seen["v"] = product_name
            return {"success": True}

        self._make(["product_name"], tool)("  型号幺零零二零一  ")
        assert seen["v"] == "型号幺零零二零一"

    def test_leaves_untargeted_params_alone(self):
        seen = {}

        def tool(product_name=None, reason_note=None):
            seen.update(product_name=product_name, reason_note=reason_note)
            return {"success": True}

        self._make(["product_name"], tool)(
            product_name="  B一二三  ", reason_note="  一零零二零一  "
        )
        assert seen["product_name"] == "B一二三"
        assert seen["reason_note"] == "  一零零二零一  ", "未标注的参数不该被改写"

    def test_multiple_params(self):
        seen = {}

        def tool(a=None, b=None):
            seen.update(a=a, b=b)
            return {"success": True}

        self._make(["a", "b"], tool)(a="  编号幺二三 ", b=" 库位四五六 ")
        assert seen["a"] == "编号幺二三"
        assert seen["b"] == "库位四五六"

    def test_missing_optional_param_is_skipped(self):
        def tool(query=None, entity_type="material"):
            return {"success": True, "q": query}

        assert self._make(["query"], tool)(entity_type="material")["q"] is None

    def test_unknown_kwarg_passes_through_to_downstream(self):
        """LLM 编造 schema 外的参数时，由 _antihallucination 的 TypeError
        分支给出结构化提示，归一化层不抢先报错。"""
        def tool(product_name=None):
            return {"success": True}

        with pytest.raises(TypeError):
            self._make(["product_name"], tool)(product_name="x", bogus=1)

    def test_return_value_untouched(self):
        sentinel = {"success": True, "product": {"name": "上钳口"}}

        def tool(product_name=None):
            return sentinel

        assert self._make(["product_name"], tool)(product_name="型号100201") is sentinel

    def test_preserves_function_metadata(self):
        """FastMCP 从签名和 docstring 生成 tool schema，不能被装饰器吃掉。"""
        def tool(product_name: str) -> dict:
            """按产品名查库存。"""
            return {}

        wrapped = self._make(["product_name"], tool)
        assert wrapped.__name__ == "tool"
        assert wrapped.__doc__ == "按产品名查库存。"


class TestToolsAreDecorated:
    """防回归：物料查询工具挂非破坏性装饰器，精确批次/库位工具绝不挂通用查询规整装饰器。"""

    EXPECTED = {
        "resolve_name": ["text"],
        "query_stock": ["product_name"],
        "stock_in": ["product_name"],
        "stock_out": ["product_name"],
        "search": ["query"],
    }
    UNDECORATED_EXACT_TOOLS = ("query_batch", "move_batch_location")

    def test_all_text_taking_tools_declare_normalization(self):
        import re
        src = open(
            os.path.join(_MCP_DIR, "warehouse_mcp.py"), encoding="utf-8"
        ).read()
        missing = []
        for fname, params in self.EXPECTED.items():
            pat = (
                r'@_normalize_query_args\(([^)]*)\)\s*\n'
                r'@_antihallucination\("' + re.escape(fname) + r'"\)'
            )
            m = re.search(pat, src)
            if not m:
                missing.append(f"{fname}: 缺少 @_normalize_query_args")
                continue
            declared = re.findall(r'"([^"]+)"', m.group(1))
            if declared != params:
                missing.append(f"{fname}: 参数为 {declared}，期望 {params}")
        for fname in self.UNDECORATED_EXACT_TOOLS:
            pat = (
                r'@_normalize_query_args\([^)]*\)\s*\n'
                r'@_antihallucination\("' + re.escape(fname) + r'"\)'
            )
            if re.search(pat, src):
                missing.append(f"{fname}: 精确批次/库位工具不得挂 @_normalize_query_args")
        assert not missing, "\n".join(missing)

    def test_decorator_sits_below_log_mcp_call(self):
        """log_mcp_call 是 async wrapper，归一化必须在它下面的同步层。"""
        import re
        src = open(
            os.path.join(_MCP_DIR, "warehouse_mcp.py"), encoding="utf-8"
        ).read()
        for fname in self.EXPECTED:
            pat = (
                r'@log_mcp_call\s*\n@_normalize_query_args\([^)]*\)\s*\n'
                r'@_antihallucination\("' + re.escape(fname) + r'"\)'
            )
            assert re.search(pat, src), f"{fname} 的装饰器顺序不对"
