"""WMS Provider 抽象基类

定义了 MCP 工具层与 WMS 后端之间的接口。
所有 Provider 必须实现 6 个抽象方法，返回统一的 dict 格式。

内建 Auth 支持：api_key / bearer / basic，
自定义签名类 auth 通过 override get_auth_headers() 或 http_get/http_post 实现。

内建「后端不可达熔断」：http_get / http_post 遇到传输层错误（连接被拒、
超时、DNS 解析失败）时记一个冷却截止时间，冷却期内的调用不再发请求，直接
返回同一个可播报的失败结构。不熔断时后端整个挂掉，每次工具调用都要先卡满
connect_timeout 才失败，语音侧表现为长时间无响应。
"""

import base64
import hashlib
import json
import logging
import re
import threading
import time
from abc import ABC, abstractmethod
from urllib.parse import quote as _url_quote

import requests

logger = logging.getLogger("WarehouseMCP")


class BaseProvider(ABC):
    """WMS 后端适配器基类。

    子类只需实现 6 个业务方法，即可对接不同的 WMS 系统。
    通用的 HTTP 和 Auth 逻辑已在基类中实现，子类可按需 override。
    """

    # 子类设置此属性，用于 config.yml 的 provider 字段匹配
    PROVIDER_NAME: str = ""

    def __init__(self, config: dict):
        self.config = config
        self.base_url = config.get("api_base_url", "").rstrip("/")
        self.auth_config = config.get("auth", {})
        # (connect_timeout, read_timeout) — connect is fast (localhost/LAN),
        # read allows for slow DB queries without blocking the pipe indefinitely.
        connect_timeout = config.get("connect_timeout", 5)
        read_timeout = config.get("timeout", 10)
        self.timeout = (connect_timeout, read_timeout)
        # 后端不可达熔断：冷却秒数可配，0 或负数表示关闭熔断。
        try:
            self.backend_down_cooldown_sec = float(
                config.get("backend_down_cooldown_sec", 20)
            )
        except (TypeError, ValueError):
            self.backend_down_cooldown_sec = 20.0
        # monotonic 时钟的截止时刻；0 表示当前没在熔断中。
        # 用 monotonic 而不是 time.time()：系统时钟被 NTP 回拨时不会把冷却
        # 期拉成几个小时。
        #
        # Provider 实例被多个工具调用线程共享（FastMCP 用 to_thread 跑同步
        # 工具），读-改-写必须加锁：无锁时「过期清零」可能覆盖另一线程刚
        # 写进去的新熔断截止时刻，冷却期直接失效。
        self._backend_down_until = 0.0
        self._backend_lock = threading.Lock()

    # ── 通用 Auth ──

    def get_auth_headers(self) -> dict:
        """根据 config.auth 生成请求头。

        支持的 type：
        - api_key: 自定义 header（默认 X-API-Key）
        - bearer: Authorization: Bearer <token>
        - basic: Authorization: Basic <base64>
        - custom / 其他: 返回空 dict，由子类 override
        """
        auth = self.auth_config
        auth_type = auth.get("type", "")

        if auth_type == "api_key":
            header_name = auth.get("header", "X-API-Key")
            key = auth.get("key", "")
            if key:
                return {header_name: key}
            return {}

        if auth_type == "bearer":
            return {"Authorization": f"Bearer {auth.get('token', '')}"}

        if auth_type == "basic":
            cred = base64.b64encode(
                f"{auth['username']}:{auth['password']}".encode()
            ).decode()
            return {"Authorization": f"Basic {cred}"}

        return {}

    # ── 后端不可达熔断 ──
    #
    # 只有**传输层**错误才熔断：连接被拒、超时、DNS 解析失败 —— 这些说明
    # 对方整个不在，重试没有意义。HTTP 4xx/5xx 和业务失败（返回体里
    # success=false / code!=0）不熔断：对方是活的，只是这一次请求不成立，
    # 换个参数下一次可能就成功。

    # 两类传输层失败对用户的含义完全不同，不能混成一句话：
    #   - 连不上（ConnectionError / ConnectTimeout）：请求**没发出去**，
    #     后端一定没动过，可以放心重试。
    #   - 读超时（ReadTimeout）：请求已经送达，只是没等到响应。写操作可能
    #     已经在后端执行完了，此时说"未执行"是在撒谎，必须让用户去核对。
    BACKEND_UNREACHABLE_ERROR = "backend_unreachable"
    BACKEND_UNREACHABLE_SAY = "外部系统暂时连不上，请稍后再试或联系管理员"
    BACKEND_TIMEOUT_ERROR = "backend_timeout"
    BACKEND_TIMEOUT_SAY = (
        "外部系统响应超时，执行结果未知，请到系统里核对后再决定是否重试"
    )

    def _backend_unreachable_response(self) -> dict:
        """统一的不可达失败结构。``message`` 会被播报层当作 say 念出去。"""
        return {
            "success": False,
            "error": self.BACKEND_UNREACHABLE_ERROR,
            "message": self.BACKEND_UNREACHABLE_SAY,
        }

    def _backend_timeout_response(self) -> dict:
        """读超时失败结构。``executed="unknown"`` 让播报层别说"未执行"。"""
        return {
            "success": False,
            "error": self.BACKEND_TIMEOUT_ERROR,
            "message": self.BACKEND_TIMEOUT_SAY,
            "executed": "unknown",
        }

    def _backend_down_remaining(self) -> float:
        """还剩多少秒冷却；不在熔断中返回 0。"""
        with self._backend_lock:
            return self._backend_down_remaining_locked()

    def _backend_down_remaining_locked(self) -> float:
        """``_backend_lock`` 已持有时的实现。"""
        until = self._backend_down_until
        if not until:
            return 0.0
        remaining = until - time.monotonic()
        if remaining <= 0:
            # 只在值没被别的线程改过时清零，否则会抹掉刚写进去的新熔断。
            if self._backend_down_until == until:
                self._backend_down_until = 0.0
            return 0.0
        return remaining

    def _short_circuit(self, endpoint: str) -> dict | None:
        """冷却期内返回失败结构（调用方据此跳过请求），否则返回 None。"""
        remaining = self._backend_down_remaining()
        if remaining <= 0:
            return None
        logger.warning(
            f"后端不可达熔断中，跳过请求 {self.base_url}{endpoint}"
            f"（剩余 {remaining:.1f}s）"
        )
        # 短路时请求确实没发出去，沿用 unreachable 语义（明确未执行）。
        return self._backend_unreachable_response()

    def _trip_backend_down(self, endpoint: str, exc: Exception) -> dict:
        """记录熔断截止时刻并返回对应语义的失败结构。"""
        cooldown = self.backend_down_cooldown_sec
        if cooldown > 0:
            with self._backend_lock:
                until = time.monotonic() + cooldown
                # 取较晚的截止时刻：并发失败时不让先写的短冷却被覆盖掉。
                if until > self._backend_down_until:
                    self._backend_down_until = until
        read_timeout = isinstance(exc, requests.exceptions.ReadTimeout)
        logger.warning(
            f"后端{'响应超时' if read_timeout else '不可达'}："
            f"{self.base_url}{endpoint} ({exc})，熔断 {cooldown:.0f}s"
        )
        if read_timeout:
            return self._backend_timeout_response()
        return self._backend_unreachable_response()

    # ── 通用 HTTP ──

    def http_get(self, endpoint: str, params: dict = None) -> dict:
        """GET 请求，自动拼接 base_url、注入 auth headers、处理错误。

        后端处于不可达冷却期时直接返回失败结构，不发请求。
        """
        short = self._short_circuit(endpoint)
        if short is not None:
            return short
        try:
            headers = self.get_auth_headers()
            response = requests.get(
                f"{self.base_url}{endpoint}",
                params=params,
                headers=headers,
                timeout=self.timeout,
            )
            status_code = response.status_code
            try:
                data = response.json()
            except ValueError as e:
                return {
                    "success": False,
                    "status_code": status_code,
                    "error": f"invalid_json_response:{e}",
                    "message": f"API 返回非 JSON 响应 ({status_code})",
                }
            if status_code >= 400:
                detail = data.get("detail", str(data)) if isinstance(data, dict) else str(data)
                return {
                    "success": False,
                    "status_code": status_code,
                    "error": detail,
                    "message": f"API 返回错误 ({status_code})",
                }
            return data
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            return self._trip_backend_down(endpoint, e)
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "message": f"API 请求失败: {e}",
            }

    @staticmethod
    def _is_definitive_rejection_status(status_code) -> bool:
        """B-R28-01 / M-R19-02: 仅 4xx（不含 408 Request Timeout）可确认为服务端拒收（未执行）；
        1xx（如 102/103）、2xx 畸形体、3xx 重定向、408 与 5xx 均无法证实未执行。"""
        return isinstance(status_code, int) and 400 <= status_code < 500 and status_code != 408

    @staticmethod
    def _is_confirmed_tls_handshake_error(exc: BaseException) -> bool:
        """M-R19-01: 仅当异常明确表明 TLS 握手/证书校验失败（发包前）时返回 True；
        发包后响应头/响应体阶段的 TLS 记录异常（如 DECRYPTION_FAILED_OR_BAD_RECORD_MAC /
        SSLEOFError）返回 False，保守按 executed="unknown" 处理。"""
        import ssl
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        reason = str(getattr(exc, "reason", "") or "").upper()
        msg = str(exc or "").upper()
        handshake_tokens = (
            "CERTIFICATE_VERIFY_FAILED",
            "HANDSHAKE_FAILURE",
            "WRONG_VERSION_NUMBER",
            "UNKNOWN_PROTOCOL",
            "UNSUPPORTED_PROTOCOL",
            "NO_SHARED_CIPHER",
            "ALERT_PROTOCOL_VERSION",
            "ALERT_UNRECOGNIZED_NAME",
            "ALERT_HANDSHAKE_FAILURE",
            "ALERT_BAD_CERTIFICATE",
            "ALERT_UNKNOWN_CA",
            "HOSTNAME_MISMATCH",
            "TLS HANDSHAKE FAILED",
            "SSL HANDSHAKE",
        )
        return any(tok in reason or tok in msg for tok in handshake_tokens)

    @classmethod
    def _is_post_send_response_error(cls, exc: BaseException) -> bool:
        """M-R14-01 / M-R15-01 / M-R16-01 / M-R17-01 / M-R19-01 / m-R16-01:
        区分确认发包前失败与发包后响应/解析失败。

        - 先判定确认建连/发包前错误（ConnectTimeout / NewConnectionError / NameResolutionError /
          ConnectionRefusedError / 客户端 URL 错误 / 确认 TLS 握手失败）：请求未发出，返回 False；
        - 再判定发包后的响应读取、响应头解析及非握手 TLS 异常（ReadTimeoutError / ProtocolError /
          DecodeError / ResponseError / urllib3 InvalidHeader / HeaderParsingError /
          http.client.HTTPException / ChunkedEncodingError / ContentDecodingError /
          非握手 ssl.SSLError）：返回 True。
        """
        import http.client
        import ssl
        from urllib3.exceptions import (
            ConnectTimeoutError as _U3ConnectTimeout,
            DecodeError as _U3DecodeError,
            HeaderParsingError as _U3HeaderParsingError,
            InvalidHeader as _U3InvalidHeader,
            NameResolutionError as _U3NameResolutionError,
            NewConnectionError as _U3NewConnectionError,
            ProtocolError as _U3ProtocolError,
            ReadTimeoutError as _U3ReadTimeoutError,
            ResponseError as _U3ResponseError,
            SSLError as _U3SSLError,
        )

        nodes: list[BaseException] = []
        seen: set[int] = set()
        stack: list[BaseException] = [exc]
        while stack:
            cur = stack.pop()
            if cur is None or id(cur) in seen:
                continue
            seen.add(id(cur))
            nodes.append(cur)
            for nxt in (
                getattr(cur, "__cause__", None),
                getattr(cur, "__context__", None),
                getattr(cur, "reason", None),
            ):
                if isinstance(nxt, BaseException):
                    stack.append(nxt)
            for arg in getattr(cur, "args", ()):
                if isinstance(arg, BaseException):
                    stack.append(arg)

        pre_send_types = (
            requests.exceptions.ConnectTimeout,
            requests.exceptions.InvalidURL,
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            _U3ConnectTimeout,
            _U3NewConnectionError,
            _U3NameResolutionError,
            ConnectionRefusedError,
        )
        if any(isinstance(n, pre_send_types) for n in nodes):
            return False

        # M-R19-01: SSL 异常细分为「确认握手/证书校验失败 -> False」vs「其他/响应阶段 TLS 失败 -> True」
        ssl_nodes = [
            n for n in nodes
            if isinstance(n, (requests.exceptions.SSLError, _U3SSLError, ssl.SSLError))
        ]
        if ssl_nodes:
            if any(cls._is_confirmed_tls_handshake_error(n) for n in ssl_nodes):
                return False
            return True

        # 注意：requests.exceptions.InvalidHeader 既可由客户端出站非法头触发（不包裹 urllib3 异常，
        # 不命中 post_send_types → 返回 False），也可由 requests.HTTPAdapter 包装服务端畸形响应头
        # urllib3.exceptions.InvalidHeader 触发（命中 post_send_types → 返回 True，M-R17-01）。
        post_send_types = (
            requests.exceptions.ReadTimeout,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
            _U3ProtocolError,
            _U3ReadTimeoutError,
            _U3DecodeError,
            _U3ResponseError,
            _U3InvalidHeader,
            _U3HeaderParsingError,
            http.client.HTTPException,
            UnicodeDecodeError,
        )
        return any(isinstance(n, post_send_types) for n in nodes)

    def http_post(self, endpoint: str, data: dict = None) -> dict:
        """POST 请求，自动拼接 base_url、注入 auth headers、处理错误。

        后端处于不可达冷却期时直接返回失败结构，不发请求。
        """
        short = self._short_circuit(endpoint)
        if short is not None:
            return short
        got_response = False
        status_code = None
        response = None

        def _on_response(resp_obj, *_a, **_kw):
            # B-R27-01: requests 在 resolve_redirects / Response._next 构造成形前即派发 response hook；
            # 提前记录已收到服务端响应对象与状态码，确保任何重定向头解析异常（如 Invalid IPv6 URL）
            # 都能准确识别为发包后异常（executed="unknown"）并在 finally 中可靠关闭连接。
            nonlocal got_response, status_code, response
            got_response = True
            status_code = getattr(resp_obj, "status_code", None)
            response = resp_obj

        try:
            headers = self.get_auth_headers()
            # M-R18-01 / B-R26-01 / B-R27-01: 使用 stream=True + allow_redirects=False + response hook，
            # 在任何响应体消费与重定向 URL 解析之前记录响应到达，彻底隔离发包前/发包后异常。
            response = requests.post(
                f"{self.base_url}{endpoint}",
                json=data,
                headers=headers,
                timeout=self.timeout,
                stream=True,
                allow_redirects=False,
                hooks={"response": _on_response},
            )
            status_code = response.status_code
            got_response = True
            # B-R26-01 / B-R28-01 / M-R30-02: 写请求收到 1xx（如 102/103）、
            # 非同步终态 2xx（如 202 Accepted / 204 No Content）或 3xx 重定向时，
            # 均无法证实后端已同步完成写操作，保守标记 executed="unknown"。
            # 仅 200 OK / 201 Created 允许继续解析同步写确认载荷。
            if status_code < 400 and status_code not in (200, 201):
                err_code = (
                    f"nonterminal_status:{status_code}"
                    if 200 <= status_code < 300
                    else f"unexpected_status:{status_code}"
                )
                return {
                    "success": False,
                    "status_code": status_code,
                    "executed": "unknown",
                    "error": err_code,
                    "message": f"服务端或网关返回非终态响应 ({status_code})，写操作执行结果未知，请先到系统核对库存后再决定是否重试",
                }
            try:
                resp_data = response.json()
            except ValueError as e:
                err_resp = {
                    "success": False,
                    "status_code": status_code,
                    "error": f"invalid_json_response:{e}",
                    "message": f"API 返回非 JSON 响应 ({status_code})",
                }
                # M-R11-02 / M-R13-01 / M-R19-02 / B-R28-01: 除明确 4xx（非 408）拒收外，
                # 一律无法证实未执行，必须标记 executed="unknown"。
                if not self._is_definitive_rejection_status(status_code):
                    err_resp["executed"] = "unknown"
                    err_resp["message"] = (
                        f"API 返回 {status_code} 且无法确认执行结果，请先到系统核对库存后再决定是否重试"
                    )
                return err_resp
            if status_code >= 400:
                detail = resp_data.get("detail", str(resp_data)) if isinstance(resp_data, dict) else str(resp_data)
                err_resp = {
                    "success": False,
                    "status_code": status_code,
                    "error": detail,
                    "detail": resp_data.get("detail") if isinstance(resp_data, dict) else None,
                    "message": f"API 返回错误 ({status_code})",
                }
                if not self._is_definitive_rejection_status(status_code):
                    err_resp["executed"] = "unknown"
                    err_resp["message"] = (
                        f"服务端或网关返回 {status_code}，写操作执行结果未知，请先到系统核对库存后再决定是否重试"
                    )
                return err_resp
            # M-R12-02: 2xx 响应体若非 JSON 对象（如 null/list/str），无法确认写操作是否执行
            if not isinstance(resp_data, dict):
                return {
                    "success": False,
                    "status_code": status_code,
                    "executed": "unknown",
                    "error": "invalid_write_ack",
                    "message": f"API 返回 {status_code} 但响应体格式异常，执行结果未知，请到系统核对后再决定是否重试",
                }
            return resp_data
        except (requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError) as e:
            # M-R14-01: 响应流读取阶段断连/解码中断，写请求已送达后端，执行结果未知
            return {
                "success": False,
                "status_code": status_code,
                "executed": "unknown",
                "error": f"response_stream_interrupted:{e}",
                "message": "响应流读取中断，写操作执行结果未知，请先到系统核对库存后再决定是否重试",
            }
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            err_resp = self._trip_backend_down(endpoint, e)
            # M-R14-01 / M-R15-01 / M-R18-01 / m-R16-01:
            # 响应头已到达后在读体期发生的任意断连/TLS/超时（got_response=True）或确认属发包后异常，
            # 一律标记 executed="unknown"；建连超时与 TLS 握手失败保持 backend_unreachable。
            if (
                got_response and not self._is_definitive_rejection_status(status_code)
            ) or self._is_post_send_response_error(e):
                err_resp = dict(err_resp)
                err_resp["executed"] = "unknown"
                err_resp["message"] = "响应体读取中断或超时，写操作执行结果未知，请先到系统核对库存后再决定是否重试"
            return err_resp
        except Exception as e:
            err_resp = {
                "success": False,
                "error": str(e),
                "message": f"API 请求失败: {e}",
            }
            # M-R16-01 / M-R18-01 / M-R19-01 / B-R27-01 / B-R28-01: 发包后除明确 4xx（非 408）外均须标 executed="unknown"
            if (
                got_response and not self._is_definitive_rejection_status(status_code)
            ) or self._is_post_send_response_error(e):
                err_resp["executed"] = "unknown"
                err_resp["message"] = f"响应解析或读取异常 ({e})，写操作执行结果未知，请先到系统核对库存后再决定是否重试"
            return err_resp
        finally:
            if response is not None:
                close_fn = getattr(response, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    # ── 6 个业务方法（子类必须实现） ──

    @abstractmethod
    def resolve_name(self, text: str, entity_type: str = "all") -> dict:
        """模糊名称解析。

        返回: {best_match, confident, candidates}
        """
        ...

    @abstractmethod
    def query_stock(self, product_name: str, show_batches: bool = False) -> dict:
        """查询产品库存。

        返回: {success, product, message}
        show_batches=True 时额外返回 batches 列表

        ``product`` 各字段的含义由 MCP 播报层（``_wrap_response``）决定，
        自写 Provider 必须照此填，填反了不会报错、只会播错：

        ============== ================================================
        字段            用途（手表/语音端如何呈现）
        ============== ================================================
        name           物料名称。播报主语
        sku            物料编码。用户报编码查询时会被回读
        current_stock  当前库存数量
        unit           单位，缺省"个"
        location       **物理库位**，播报成「位于 XXX」
        variant        **规格/型号**，播报成「名称（XXX）」
        safe_stock     安全库存。低于它时追加告警语
        variant_scoped 可选。仅当 current_stock 是「按规格过滤后的子集」时
                       置 True —— 此时 safe_stock 若是整料阈值，两者不可比，
                       播报层会跳过低库存告警。外接系统若 variant 只是该件
                       的型号、current_stock 就是它自己的库存，**不要设**
        ============== ================================================

        没有 ``spec`` 字段 —— 播报层从不读它，填进去会被静默丢弃。
        规格一律用 ``variant``。

        歧义候选走 ``candidates[].extra``，其中 ``extra.variant`` 同样是
        规格/型号，``extra.location`` 是物理库位。
        """
        ...

    @abstractmethod
    def stock_in(
        self,
        product_name: str,
        quantity: int,
        reason_category: str,
        reason_note: str,
        operator: str,
        fuzzy: bool,
        location: str | None = None,
        contact_id: int | None = None,
        variant: str | None = None,
        allow_new_variant: bool = False,
        actual_operator: str | None = None,
    ) -> dict:
        """产品入库。

        返回: {success, ...}
        """
        ...

    @abstractmethod
    def stock_out(
        self,
        product_name: str,
        quantity: int,
        reason_category: str,
        reason_note: str,
        operator: str,
        fuzzy: bool,
        variant: str | None = None,
        location: str | None = None,
        batch_no: str | None = None,
        location_fuzzy: bool = False,
        allow_partial_fallback: bool = False,
        actual_operator: str | None = None,
    ) -> dict:
        """产品出库。

        batch_no 非空时只从该批次扣减（不足报错，不 fallback）。
        location_fuzzy=True 时对 location 做作用域模糊（仅 MCP 使用）。
        allow_partial_fallback=True 时允许指定批次/库位不足时从其余库存补足；
        默认 False —— 工具层先返回 awaiting_confirm 让用户确认，同意后才带上
        该参数重发。**必须声明**：warehouse_mcp.py 的 stock_out 无条件按关键字
        传入本参数，第三方 Provider 漏掉它会在每次出库时 TypeError。
        返回: {success, ...}
        """
        ...

    @abstractmethod
    def search(
        self,
        query: str | None,
        entity_type: str,
        category: str | None,
        status: str | None,
        contact_type: str | None,
        fuzzy: bool,
        include_batches: bool = False,
        max_results: int = 0,
    ) -> dict:
        """统一搜索。

        返回: {success, count, total, items, message}
        include_batches=True 时物料结果附带 batches 字段
        max_results=0 表示使用配置默认值
        """
        ...

    @abstractmethod
    def get_today_statistics(self) -> dict:
        """当天统计。

        返回: {success, date, statistics, message}
        """
        ...

    # ↓↓↓ 以下两个方法是后续扩展（query_batch / move_batch_location），
    # 提供"未实现"默认值而**不**用 @abstractmethod，以兼容 mcp/providers/custom/
    # 下已存在的第三方 provider（否则它们因 ABC 强制无法实例化）。
    # 新 provider 应当 override 这两个方法；不 override 时 MCP 工具会拿到
    # success=False 的结构化失败响应，由 LLM 走 speak_failed 告知用户。

    def query_batch(self, batch_no: str) -> dict:
        """按批次号查询批次详情（只读）。

        返回: {success, batch, message} 或 {success: false, error, message}
        error="batch_not_found" 表示作用域内确实没有该批次。
        默认实现返回 not_implemented；子类应当 override。
        """
        return {
            "success": False,
            "error": "not_implemented",
            "message": f"当前 Provider 未实现按批次号查询（query_batch）",
        }

    def move_batch_location(
        self,
        batch_no: str,
        new_location: str,
        quantity: int | None = None,
        from_location: str | None = None,
        product_name: str | None = None,
        operator: str = "MCP系统",
    ) -> dict:
        """批次库位移动（支持部分数量拆分移位）。

        quantity 为 None 或等于批次余量 → 整批移位
        quantity 小于批次余量 → 拆分：源批次扣减，目标库位创建同物料新批次
        返回: {success, operation, moved_quantity, source_batch, target_batch, ...}
        默认实现返回 not_implemented；子类应当 override。
        """
        return {
            "success": False,
            "error": "not_implemented",
            "message": f"当前 Provider 未实现批次库位移动（move_batch_location）",
        }

    # ↓↓↓ 外部 ERP 模式下的「作用域探测」（同样是可选扩展，非 @abstractmethod）。
    #
    # 背景：接了外部 WMS 之后，库存数据全在对方，我们这边的租户/仓库跟对方的
    # 租户/仓库**没有任何对应关系**。硬要在本地镜像一套对方的组织结构，只会带来
    # 双重维护和必然的数据漂移。所以改成反过来——让 Provider 把"对方有什么"报上来，
    # 用户在配置智能体时直接选，我们只存选中的原始编码并原样透传，不做任何翻译。
    #
    # 不实现也完全没问题：返回 not_implemented 时，前端会退化成手工填写编码。

    def list_tenants(self) -> dict:
        """列出当前凭据可访问的外部租户/组织（只读探测）。

        返回: {success, items: [{"id": str, "name": str}], message}
        对方系统若没有租户概念，可以不实现，或返回单条占位。
        默认实现返回 not_implemented；需要多租户绑定时子类应当 override。
        """
        return {
            "success": False,
            "error": "not_implemented",
            "message": "当前 Provider 未实现外部租户探测（list_tenants）",
        }

    def list_warehouses(self, tenant_id: str | None = None) -> dict:
        """列出外部仓库（只读探测）。

        Args:
            tenant_id: 已选定的外部租户 ID；对方无租户概念时为 None。

        返回: {success, items: [{"id": str, "name": str}], message}
        默认实现返回 not_implemented；子类应当 override。
        """
        return {
            "success": False,
            "error": "not_implemented",
            "message": "当前 Provider 未实现外部仓库探测（list_warehouses）",
        }

    def list_users(self, tenant_id: str | None = None) -> dict:
        """列出外部系统的用户/账号（只读探测）。

        用途与租户/仓库探测不同：**授权是我方的责任，推不出去**。
        谁能登录、谁能配哪个智能体、谁能改人脸规则，都由我方的
        users(role, tenant_id) + user_warehouses 判定。外部 ERP 模式下库存
        数据虽然全在对方，这份「用户 → 租户/角色」的归属数据仍然必须落在我方，
        否则整个权限体系是空的。本方法用于把对方的账号**导入**为我方用户，
        避免管理员手工照抄一遍。

        注意：导入进来的用户**只承载权限**，与出入库的 `operator`、人脸库都没有
        关联。`operator` 是自由填写的文本，人脸是单独录入的；用户的作用是决定
        谁有权修改这些配置。不要在三者之间建隐式关联。

        Args:
            tenant_id: 已选定的外部租户 ID；对方无租户概念时为 None。

        返回: {success, items: [{"id": str, "name": str, "display_name"?: str}], message}
        默认实现返回 not_implemented；子类应当 override。
        """
        return {
            "success": False,
            "error": "not_implemented",
            "message": "当前 Provider 未实现外部用户探测（list_users）",
        }

    # ↓↓↓ 只读领域词表暴露（供客户端如 xiaozhi-server 拉取后透传给 ASR 做热词偏置）。
    # 架构红线：warehouse_system 仅提供只读词表能力，绝不感知或直连任何 OVS / ASR 服务。
    DEFAULT_VOCABULARY_LIMIT = 80
    MAX_VOCABULARY_LIMIT = 500
    MAX_VOCABULARY_TERM_BYTES = 120
    MAX_VOCABULARY_SCOPE_ID_BYTES = 64
    # 外部 ERP 子类若已在 search() 内部完成严格租户/仓库隔离但响应项不含 tenant_id/warehouse_id 字段，
    # 可显式置 True；默认 False（fail-closed：有预期作用域时要求每条记录携带匹配作用域字段）。
    TRUST_PROVIDER_SEARCH_SCOPE = False
    # FastMCP 同时把返回值序列化进 content[0].text（JSON 字符串再转义一次）和
    # structuredContent 两份字段，云端 WS 帧上限约 13KB；严格按双份完整 JSON-RPC 帧 <= 10240 B 截断。
    VOCABULARY_FRAME_BUDGET_BYTES = 10_240
    # 兼容旧引用：单份 payload 预算约为总帧减去信封开销后的不到一半。
    VOCABULARY_BUDGET_BYTES = 4_400

    @classmethod
    def _normalize_vocab_limit(cls, limit: int | None) -> int:
        if limit is None or isinstance(limit, bool) or isinstance(limit, float):
            return cls.DEFAULT_VOCABULARY_LIMIT
        if isinstance(limit, str):
            s = limit.strip()
            if not s or not re.fullmatch(r"[+-]?\d+", s):
                return cls.DEFAULT_VOCABULARY_LIMIT
            val = int(s)
        elif isinstance(limit, int):
            val = limit
        else:
            return cls.DEFAULT_VOCABULARY_LIMIT
        if val <= 0:
            return cls.DEFAULT_VOCABULARY_LIMIT
        return min(val, cls.MAX_VOCABULARY_LIMIT)

    @classmethod
    def _format_scope_id(cls, tenant_id=None, warehouse_id=None, prefix: str = "") -> str:
        t_part = str(tenant_id).strip() if tenant_id is not None and str(tenant_id).strip() != "" else ""
        w_part = str(warehouse_id).strip() if warehouse_id is not None and str(warehouse_id).strip() != "" else ""
        if not t_part and not w_part:
            return "default"
        parts = []
        if prefix:
            parts.append(_url_quote(str(prefix).strip(), safe=""))
        if t_part:
            parts.append(f"t{_url_quote(t_part, safe='')}")
        if w_part:
            parts.append(f"w{_url_quote(w_part, safe='')}")
        scope_id = ":".join(parts)
        if len(scope_id.encode("utf-8")) > cls.MAX_VOCABULARY_SCOPE_ID_BYTES:
            digest = hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:24]
            head = _url_quote(str(prefix).strip(), safe="")[:12] if prefix else "s"
            return f"{head}:h{digest}"
        return scope_id

    @classmethod
    def _estimate_mcp_frame_bytes(cls, payload: dict) -> int:
        """估算 FastMCP 双份序列化（content[0].text + structuredContent）后的保守 JSON-RPC 帧字节数。

        按协议契约上限（256 B 字符串 request id）预留信封余量。
        """
        obj_json = json.dumps(payload, ensure_ascii=False)
        text_json = json.dumps(obj_json, ensure_ascii=False)
        id_placeholder = "x" * 256
        frame = (
            f'{{"jsonrpc":"2.0","id":"{id_placeholder}","result":{{'
            f'"content":[{{"type":"text","text":{text_json}}}],'
            f'"structuredContent":{obj_json},"isError":false}}}}'
        )
        return len(frame.encode("utf-8"))

    @staticmethod
    def _is_inactive_vocab_item(item: dict) -> bool:
        disabled = item.get("is_disabled")
        if isinstance(disabled, bool):
            if disabled:
                return True
        elif isinstance(disabled, (int, float)):
            if disabled != 0:
                return True
        elif isinstance(disabled, str) and disabled.strip().lower() in ("1", "true", "yes"):
            return True

        if "is_active" in item and item.get("is_active") is not None:
            active = item.get("is_active")
            if isinstance(active, bool):
                if not active:
                    return True
            elif isinstance(active, (int, float)):
                if active == 0:
                    return True
            elif isinstance(active, str) and active.strip().lower() in (
                "0", "false", "no", "inactive", "disabled"
            ):
                return True

        status = str(item.get("status") or "").strip().lower()
        return status in ("inactive", "disabled", "archived")

    @classmethod
    def _build_vocabulary_result(
        cls,
        items: list,
        limit: int,
        *,
        scope_id: str = "default",
        expected_tenant_id=None,
        expected_warehouse_id=None,
        strict_scope_fields: bool = False,
    ) -> dict:
        """从物料记录提取去重词表，按活跃库存优先 + 数量/名称确定性排序，
        并受单条 UTF-8 字节上限、limit 与 FastMCP 双份 JSON-RPC 帧 10240 B 预算约束。"""
        if not isinstance(items, (list, tuple)):
            return {
                "success": False,
                "error": "invalid_vocabulary_items",
                "message": "物料列表格式异常，无法构建领域词表",
            }
        stats: dict[str, list[int]] = {}  # term -> [occurrences, total_qty]
        malformed_count = 0
        for item in items:
            if not isinstance(item, dict):
                malformed_count += 1
                continue
            if cls._is_inactive_vocab_item(item):
                continue
            if expected_tenant_id is not None:
                item_tid = item.get("tenant_id")
                if item_tid is None:
                    if strict_scope_fields:
                        continue
                elif str(item_tid) != str(expected_tenant_id):
                    continue
            if expected_warehouse_id is not None:
                item_wh = item.get("warehouse_id")
                if item_wh is None:
                    if strict_scope_fields:
                        continue
                elif str(item_wh) != str(expected_warehouse_id):
                    continue
            raw_name = item.get("name") or item.get("material_name")
            if not isinstance(raw_name, str):
                # M-R14-03 / M-R15-02: 处于作用域内且活跃的记录缺失有效字符串名称字段，记录为 schema 漂移/畸形
                malformed_count += 1
                continue
            term = raw_name.strip()
            if not term:
                continue
            try:
                term_bytes = len(term.encode("utf-8"))
            except UnicodeEncodeError:
                # m-R25-01: 含孤立代理项（如 \ud800）的记录记作畸形跳过，绝不中断整批有效词条构建
                malformed_count += 1
                continue
            if term_bytes > cls.MAX_VOCABULARY_TERM_BYTES:
                continue
            raw_qty = item.get("quantity")
            if raw_qty is None:
                raw_qty = item.get("current_stock")
            try:
                qty = max(0, int(raw_qty or 0))
            except (TypeError, ValueError, OverflowError):
                qty = 0
            entry = stats.get(term)
            if entry is None:
                stats[term] = [1, qty]
            else:
                entry[0] += 1
                entry[1] += qty

        # M-R14-03 / M-R15-02: 若未产出任何有效词条且存在畸形活跃域内记录，
        # 绝不得因同批混入空白/超长记录而掩盖 schema 漂移；合法空列表、全停用或全异仓过滤仍正常返回空词表。
        if not stats and malformed_count > 0:
            return {
                "success": False,
                "error": "invalid_vocabulary_items",
                "message": "物料记录缺少有效的名称字段（name/material_name），无法构建领域词表",
            }

        ranked = sorted(
            stats.items(),
            key=lambda kv: (-(1 if kv[1][1] > 0 else 0), -kv[1][0], -kv[1][1], kv[0]),
        )
        total_unique = len(ranked)
        eff_scope = scope_id or "default"

        selected: list[str] = []
        # 按 FastMCP _wrap_response 对外包络（ok/executed/say/say_kind/data/awaiting_confirm）
        # 逐条验证双份序列化总帧字节，不对第 1 条开特例。
        for term, _ in ranked[:limit]:
            candidate = selected + [term]
            wrapped_estimate = {
                "ok": True,
                "executed": False,
                "say": f"已获取领域词表，共{total_unique}条，返回{len(candidate)}条。",
                "say_kind": "tell",
                "data": {
                    "terms": candidate,
                    "count": len(candidate),
                    "total": total_unique,
                    "limit": limit,
                    "truncated": len(candidate) < total_unique,
                    "scope_id": eff_scope,
                },
                "awaiting_confirm": None,
            }
            if cls._estimate_mcp_frame_bytes(wrapped_estimate) > cls.VOCABULARY_FRAME_BUDGET_BYTES:
                break
            selected.append(term)

        truncated = len(selected) < total_unique
        return {
            "success": True,
            "terms": selected,
            "count": len(selected),
            "total": total_unique,
            "limit": limit,
            "truncated": truncated,
            "scope_id": eff_scope,
            "message": f"获取领域词表成功，共 {total_unique} 条，返回 {len(selected)} 条",
        }

    def resolve_vocabulary_scope(self) -> dict:
        """解析领域词表的作用域（默认实现面向外部 ERP Provider）。"""
        ext_tid = self.config.get("external_tenant_id")
        ext_wh = (
            self.config.get("external_warehouse_id")
            or getattr(self, "warehouse_id", None)
            or self.config.get("warehouse_id")
        )
        if ext_tid is None and ext_wh is None and not self.TRUST_PROVIDER_SEARCH_SCOPE:
            return {
                "success": False,
                "error": "vocabulary_scope_required",
                "message": "外部 ERP 未绑定租户或仓库作用域，拒绝导出领域词表",
            }
        return {
            "success": True,
            "tenant_id": ext_tid,
            "warehouse_id": ext_wh,
            "scope_id": self._format_scope_id(ext_tid, ext_wh, prefix="ext"),
            "is_local_warehouse": False,
        }

    def get_domain_vocabulary(self, limit: int = DEFAULT_VOCABULARY_LIMIT) -> dict:
        """只读提取当前租户/仓库的去重物料词表（供客户端 ASR 热词偏置）。

        默认回退到 search(entity_type="material")，兼容所有既有外部 ERP Provider；
        DefaultProvider 会覆盖本方法，直接调 /materials/all 获取受限物料再排序截断。
        """
        eff_limit = self._normalize_vocab_limit(limit)
        scope = self.resolve_vocabulary_scope()
        if not scope.get("success"):
            return {
                "success": False,
                "error": scope.get("error", "vocabulary_scope_required"),
                "message": str(scope.get("message") or "未绑定有效作用域，拒绝导出领域词表")[:200],
            }
        ext_tid = scope.get("tenant_id")
        ext_wh = scope.get("warehouse_id")
        scope_id = scope.get("scope_id") or "default"
        # 多拉取一定余量再过滤停用项并按活跃度排序，避免先截断后排序丢失高库存热词。
        fetch_limit = min(self.MAX_VOCABULARY_LIMIT, max(eff_limit * 3, self.DEFAULT_VOCABULARY_LIMIT))
        resp = self.search(
            query=None,
            entity_type="material",
            category=None,
            status=None,
            contact_type=None,
            fuzzy=False,
            include_batches=False,
            max_results=fetch_limit,
        )
        # M-R14-02: 严格要求 success 为布尔 True，防止 "false" 等真值字符串被误判成成功
        if not isinstance(resp, dict) or resp.get("success") is not True:
            err = (resp.get("error") if isinstance(resp, dict) else None) or "vocabulary_fetch_failed"
            msg = (resp.get("message") if isinstance(resp, dict) else None) or "获取领域词表失败"
            return {"success": False, "error": str(err)[:120], "message": str(msg)[:200]}
        # M-R13-02: 校验 items 必须为 list，防止外部 ERP schema 漂移（如 dict {"records": [...]}）
        # 被静默当成空词表并误报 success=True；合法空列表 [] 照常返回空词表。
        raw_items = resp.get("items")
        if not isinstance(raw_items, list):
            return {
                "success": False,
                "error": "invalid_vocabulary_items",
                "message": "外部 ERP 返回的物料列表格式异常，无法构建领域词表",
            }
        result = self._build_vocabulary_result(
            raw_items,
            eff_limit,
            scope_id=scope_id,
            expected_tenant_id=ext_tid,
            expected_warehouse_id=ext_wh,
            strict_scope_fields=not self.TRUST_PROVIDER_SEARCH_SCOPE,
        )
        if not result.get("success"):
            return result
        try:
            reported_total = int(resp.get("total") or 0)
        except (TypeError, ValueError, OverflowError):
            reported_total = 0
        if (
            bool(resp.get("truncated"))
            or reported_total > len(raw_items)
            or len(raw_items) >= fetch_limit
        ):
            # m-R4-01: 继承上游 truncated 标记，并在报告总数超页或触及拉取上限时保守标记 truncated=True。
            result["truncated"] = True
        return result
