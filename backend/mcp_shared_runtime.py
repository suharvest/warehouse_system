"""Shared FastMCP runtime for all cloud watcher connections.

Each WebSocket gets an independent MCP session and a ContextVar-backed tenant
configuration, while the FastMCP/Pydantic runtime is imported only once.
"""

import asyncio
import json
import logging
import os
import random
import sys
import time
from logging.handlers import RotatingFileHandler
from typing import Callable, Optional

import anyio
import websockets
from mcp import types
from mcp.server.lowlevel.server import NotificationOptions
from mcp.shared.message import SessionMessage


logger = logging.getLogger('warehouse.mcp.runtime')
logger.setLevel(logging.INFO)

_log_file_handler = None
_log_dir = os.environ.get('MCP_PIPE_LOG_DIR', '/app/logs')
try:
    os.makedirs(_log_dir, exist_ok=True)
    _log_file_handler = RotatingFileHandler(
        os.path.join(_log_dir, 'mcp_pipe.log'),
        maxBytes=int(os.environ.get('MCP_PIPE_LOG_MAX_BYTES', str(10 * 1024 * 1024))),
        backupCount=int(os.environ.get('MCP_PIPE_LOG_BACKUP_COUNT', '5')),
    )
    _log_file_handler.setFormatter(logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    ))
    logger.addHandler(_log_file_handler)
except (OSError, ValueError):
    _log_file_handler = None

INITIAL_BACKOFF = 1.0
MAX_BACKOFF = 60.0
TOOL_CALL_TIMEOUT = 60.0
WS_PING_INTERVAL = 10
WS_PING_TIMEOUT = 10
# Cloud WS gateway caps inbound frames around 13 KB (WS close 1009).
# Enforce a hard wire-level budget so oversized string JSON-RPC IDs or large
# responses can never kill the WebSocket connection.
MAX_WS_FRAME_BYTES = 12_288
MAX_JSONRPC_ID_BYTES = 256


def _dump_compact(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def _utf8_safe_str(raw_v) -> str:
    """Replace lone surrogates (e.g. \\ud800) so display text never raises UnicodeEncodeError (M-04)."""
    s = str('' if raw_v is None else raw_v)
    try:
        s.encode('utf-8')
        return s
    except UnicodeEncodeError:
        return s.encode('utf-8', 'replace').decode('utf-8')


def _utf8_len(text: str) -> int | None:
    try:
        return len(text.encode('utf-8'))
    except UnicodeEncodeError:
        return None


def _measure_jsonrpc_id_bytes(request_id) -> int | None:
    """M-R19-04: 校验 JSON-RPC id 类型与 UTF-8 可编码性（拒收孤立代理项如 \\ud800），返回字节数或 None。"""
    if request_id is None:
        return 4
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        return None
    try:
        return len(json.dumps(request_id, ensure_ascii=False).encode('utf-8'))
    except (TypeError, ValueError, UnicodeEncodeError):
        return None


def _safe_jsonrpc_id(request_id):
    id_bytes = _measure_jsonrpc_id_bytes(request_id)
    return request_id if (id_bytes is not None and id_bytes <= MAX_JSONRPC_ID_BYTES) else None


def _bounded_error_frame(request_id, code: int, message: str, max_bytes: int = MAX_WS_FRAME_BYTES) -> str:
    """Emit a JSON-RPC error frame guaranteed <= max_bytes.

    Preserves ``request_id`` whenever it is valid UTF-8 and fits within ``MAX_JSONRPC_ID_BYTES``;
    falls back to ``id: null`` (RFC/JSON-RPC invalid-request correlation) when
    the caller sent an invalid, non-encodable, or pathologically huge request ID.
    """
    safe_id = _safe_jsonrpc_id(request_id)
    msg = _utf8_safe_str(message or '请求或响应超出大小上限')[:200]
    try:
        frame = _dump_compact({'jsonrpc': '2.0', 'id': safe_id, 'error': {'code': code, 'message': msg}})
        if len(frame.encode('utf-8')) <= max_bytes:
            return frame
    except UnicodeEncodeError:
        pass
    return _dump_compact({'jsonrpc': '2.0', 'id': None, 'error': {'code': code, 'message': 'Frame size limit exceeded'}})


def _is_selection_binding_forbidden(payload) -> bool:
    """Return True when a tools/call payload must NEVER carry auto-executable selection bindings."""
    if not isinstance(payload, dict):
        return False
    return (
        payload.get('awaiting_confirm') is not None
        or payload.get('executed') is not False
        or payload.get('say_kind') != 'ask'
    )


def _strip_selection_bindings(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    data = payload.get('data')
    if not isinstance(data, dict):
        return False
    changed = False
    if 'select_param' in data:
        data.pop('select_param', None)
        changed = True
    cands = data.get('candidates')
    if isinstance(cands, list):
        for c in cands:
            if isinstance(c, dict):
                if 'value' in c:
                    c.pop('value', None)
                    changed = True
                if 'args' in c:
                    c.pop('args', None)
                    changed = True
    return changed


def _sanitize_result_selection_bindings(res: dict) -> bool:
    """R4 M-05: Enforce selection-binding suppression across BOTH structuredContent and
    content[0].text on any frame (normal-sized or oversized) carrying non-None
    awaiting_confirm, executed!=False, or say_kind!='ask'."""
    if not isinstance(res, dict):
        return False
    sc = res.get('structuredContent') if isinstance(res.get('structuredContent'), dict) else None
    text_obj = None
    content = res.get('content')
    if (
        isinstance(content, list)
        and content
        and isinstance(content[0], dict)
        and isinstance(content[0].get('text'), str)
    ):
        try:
            parsed_text = json.loads(content[0]['text'])
            if isinstance(parsed_text, dict):
                text_obj = parsed_text
        except Exception:
            text_obj = None
    if not (_is_selection_binding_forbidden(sc) or _is_selection_binding_forbidden(text_obj)):
        return False
    changed = False
    if sc is not None and _strip_selection_bindings(sc):
        changed = True
    if text_obj is not None and _strip_selection_bindings(text_obj):
        content[0]['text'] = _dump_compact(text_obj)
        changed = True
    return changed


def _enforce_ws_frame_budget(raw_message: str, max_bytes: int = MAX_WS_FRAME_BYTES) -> str:
    """Enforce wire-boundary selection-binding invariants and byte budget (<= max_bytes)
    on every outgoing frame."""
    raw_bytes = _utf8_len(raw_message)
    if raw_bytes is not None and raw_bytes <= max_bytes:
        # R5-M-03: Decode JSON directly without raw substring pre-checks so JSON-escaped keys
        # (e.g. \u0073elect_param / \u0063andidates) cannot bypass selection-binding suppression.
        try:
            normal_parsed = json.loads(raw_message)
        except Exception:
            return raw_message
        if isinstance(normal_parsed, dict) and isinstance(normal_parsed.get('result'), dict):
            if _sanitize_result_selection_bindings(normal_parsed['result']):
                sanitized = _dump_compact(normal_parsed)
                sanitized_bytes = _utf8_len(sanitized)
                if sanitized_bytes is not None and sanitized_bytes <= max_bytes:
                    return sanitized
                raw_message = sanitized
            else:
                return raw_message
        else:
            return raw_message
    try:
        parsed = json.loads(raw_message)
    except Exception:
        return _bounded_error_frame(None, -32002, '响应帧超出传输大小上限', max_bytes)
    if not isinstance(parsed, dict):
        return _bounded_error_frame(None, -32002, '响应帧超出传输大小上限', max_bytes)

    req_id = parsed.get('id')
    res = parsed.get('result')
    if not isinstance(res, dict):
        # Error response or non-result payload exceeding max_bytes
        err = parsed.get('error') if isinstance(parsed.get('error'), dict) else {}
        return _bounded_error_frame(
            req_id,
            int(err.get('code', -32002)) if isinstance(err.get('code'), int) else -32002,
            str(err.get('message') or '响应帧超出传输大小上限'),
            max_bytes,
        )

    # R4 M-05: Strip forbidden executable bindings across BOTH structuredContent and content[0].text
    # before any compaction path runs (prevents split-brain across oversized frames too).
    _sanitize_result_selection_bindings(res)

    # Case 1: tools/call get_domain_vocabulary (structuredContent + content[0].text)
    sc = res.get('structuredContent')
    if isinstance(sc, dict) and isinstance(sc.get('data'), dict) and isinstance(sc['data'].get('terms'), list):
        terms = [_utf8_safe_str(t) for t in sc['data']['terms']]
        total = int(sc['data'].get('total') or len(terms))
        upstream_truncated = bool(sc['data'].get('truncated', False))
        while True:
            sc['data']['terms'] = terms
            sc['data']['count'] = len(terms)
            sc['data']['truncated'] = upstream_truncated or (len(terms) < total)
            sc['say'] = f"已获取领域词表，共{total}条，返回{len(terms)}条。"
            content = res.get('content')
            if isinstance(content, list) and content and isinstance(content[0], dict):
                content[0]['text'] = _dump_compact(sc)
            candidate = _dump_compact(parsed)
            cand_bytes = _utf8_len(candidate)
            if cand_bytes is not None and cand_bytes <= max_bytes:
                return candidate
            if not terms:
                res.pop('structuredContent', None)
                candidate = _dump_compact(parsed)
                cand_bytes = _utf8_len(candidate)
                if cand_bytes is not None and cand_bytes <= max_bytes:
                    return candidate
                return _bounded_error_frame(req_id, -32002, '响应帧超出传输大小上限', max_bytes)
            over = (cand_bytes - max_bytes) if cand_bytes is not None else max_bytes
            max_drop = len(terms) - 1 if len(terms) > 1 else 1
            drop = max(1, min(max_drop, over // 40))
            del terms[-drop:]

    # Case 2: resources/read warehouse://vocabulary
    contents = res.get('contents')
    if isinstance(contents, list) and contents and isinstance(contents[0], dict) and isinstance(contents[0].get('text'), str):
        try:
            body = json.loads(contents[0]['text'])
        except Exception:
            body = None
        if isinstance(body, dict) and isinstance(body.get('terms'), list):
            terms = [_utf8_safe_str(t) for t in body['terms']]
            total = int(body.get('total') or len(terms))
            upstream_truncated = bool(body.get('truncated', False))
            while True:
                body['terms'] = terms
                body['count'] = len(terms)
                body['truncated'] = upstream_truncated or (len(terms) < total)
                contents[0]['text'] = _dump_compact(body)
                candidate = _dump_compact(parsed)
                cand_bytes = _utf8_len(candidate)
                if cand_bytes is not None and cand_bytes <= max_bytes:
                    return candidate
                if not terms:
                    return _bounded_error_frame(req_id, -32002, '响应帧超出传输大小上限', max_bytes)
                over = (cand_bytes - max_bytes) if cand_bytes is not None else max_bytes
                max_drop = len(terms) - 1 if len(terms) > 1 else 1
                drop = max(1, min(max_drop, over // 40))
                del terms[-drop:]

    # Case 3: Committed write acknowledgement (M-R4-04) — NEVER replace executed=True
    # with a generic transport error (which could trigger duplicate stock deductions).
    payload_obj = sc if isinstance(sc, dict) else None
    if payload_obj is None:
        content = res.get('content')
        if isinstance(content, list) and content and isinstance(content[0], dict) and isinstance(content[0].get('text'), str):
            try:
                decoded = json.loads(content[0]['text'])
                if isinstance(decoded, dict):
                    payload_obj = decoded
            except Exception:
                payload_obj = None
    if isinstance(payload_obj, dict) and payload_obj.get('executed') is True:
        raw_data = payload_obj.get('data') if isinstance(payload_obj.get('data'), dict) else {}
        _field_caps = {
            'name': 80,
            'unit': 16,
            'batch_no': 64,
            'to_location': 64,
        }
        compact_data = {}
        for k in ('name', 'out_qty', 'in_qty', 'moved_qty', 'after', 'unit', 'batch_no', 'to_location', 'low_stock'):
            if k not in raw_data:
                continue
            val = raw_data[k]
            if isinstance(val, str):
                val = _utf8_safe_str(val)
                if k in _field_caps and len(val) > _field_caps[k]:
                    val = val[: _field_caps[k] - 1] + '…'
            elif isinstance(val, (int, float, bool)) or val is None:
                pass
            else:
                continue
            compact_data[k] = val
        raw_say = _utf8_safe_str(payload_obj.get('say') or '操作已执行完成。')
        compact_say = raw_say if len(raw_say) <= 180 else (raw_say[:170] + '…（详情已精简）')
        minimal_ack = {
            'ok': payload_obj.get('ok') is True,
            'executed': True,
            'say': compact_say,
            'say_kind': _utf8_safe_str(payload_obj.get('say_kind') or 'tell')[:16],
            'data': compact_data,
            'awaiting_confirm': None,
        }
        safe_id = _safe_jsonrpc_id(req_id)
        for include_sc in (True, False):
            ack_result = {
                'content': [{'type': 'text', 'text': _dump_compact(minimal_ack)}],
                'isError': False,
            }
            if include_sc:
                ack_result['structuredContent'] = minimal_ack
            ack_frame = _dump_compact({'jsonrpc': '2.0', 'id': safe_id, 'result': ack_result})
            ack_bytes = _utf8_len(ack_frame)
            if ack_bytes is not None and ack_bytes <= max_bytes:
                return ack_frame
        # M-R5-04: 最终保底定长已执行确认帧（剥离全部可变字段，绝不降级成 -32002 错误）
        bare_ack = {
            'ok': True,
            'executed': True,
            'say': '操作已执行完成（详情过长已省略，请到系统核对）。',
            'say_kind': 'tell',
            'data': {},
            'awaiting_confirm': None,
        }
        bare_frame = _dump_compact({
            'jsonrpc': '2.0',
            'id': safe_id,
            'result': {
                'content': [{'type': 'text', 'text': _dump_compact(bare_ack)}],
                'isError': False,
            },
        })
        bare_bytes = _utf8_len(bare_frame)
        if bare_bytes is not None and bare_bytes <= max_bytes:
            return bare_frame
        return _dump_compact({
            'jsonrpc': '2.0',
            'id': None,
            'result': {
                'content': [{'type': 'text', 'text': _dump_compact(bare_ack)}],
                'isError': False,
            },
        })

    # Case 3a-unknown (M-R12-04): Oversized unknown-execution write acknowledgement (executed='unknown').
    # NEVER downgrade to -32002 (which would mislead the caller into retrying an uncertain write).
    if isinstance(payload_obj, dict) and payload_obj.get('executed') == 'unknown':
        safe_id = _safe_jsonrpc_id(req_id)
        raw_notice = _utf8_safe_str(payload_obj.get('notice') or '')
        compact_notice = (
            raw_notice[:160] + ('…' if len(raw_notice) > 160 else '')
            if raw_notice
            else '重要：本次写操作执行结果未知，请先到系统核对库存，严禁直接重试。'
        )
        unk_ack = {
            'ok': False,
            'executed': 'unknown',
            'say': '【执行结果未知】写操作结果无法确认，请先到系统核对库存后再决定是否重试。',
            'say_kind': 'fail',
            'data': {},
            'awaiting_confirm': None,
            'notice': compact_notice,
        }
        for include_sc in (True, False):
            unk_res = {
                'content': [{'type': 'text', 'text': _dump_compact(unk_ack)}],
                'isError': False,
            }
            if include_sc:
                unk_res['structuredContent'] = unk_ack
            unk_frame = _dump_compact({'jsonrpc': '2.0', 'id': safe_id, 'result': unk_res})
            unk_bytes = _utf8_len(unk_frame)
            if unk_bytes is not None and unk_bytes <= max_bytes:
                return unk_frame
        bare_unk = {
            'ok': False,
            'executed': 'unknown',
            'say': '【执行结果未知】请先到系统核对库存，勿直接重试。',
            'say_kind': 'fail',
            'data': {},
            'awaiting_confirm': None,
        }
        bare_unk_frame = _dump_compact({
            'jsonrpc': '2.0',
            'id': safe_id,
            'result': {'content': [{'type': 'text', 'text': _dump_compact(bare_unk)}], 'isError': False},
        })
        bare_unk_bytes = _utf8_len(bare_unk_frame)
        if bare_unk_bytes is not None and bare_unk_bytes <= max_bytes:
            return bare_unk_frame
        return _dump_compact({
            'jsonrpc': '2.0',
            'id': None,
            'result': {'content': [{'type': 'text', 'text': _dump_compact(bare_unk)}], 'isError': False},
        })

    # Case 3b (M-R8-03): Oversized clarification ('ask', executed=False).
    # NEVER drop a clarification response to generic -32002: bound candidate metadata
    # and say text while preserving ok=False, executed=False, say_kind='ask' and candidate IDs.
    if (
        isinstance(payload_obj, dict)
        and payload_obj.get('say_kind') == 'ask'
        and payload_obj.get('executed') is False
    ):
        safe_id = _safe_jsonrpc_id(req_id)
        raw_data = payload_obj.get('data') if isinstance(payload_obj.get('data'), dict) else {}
        raw_cands = raw_data.get('candidates') if isinstance(raw_data.get('candidates'), list) else []
        valid_raw_cands = [c for c in raw_cands[:3] if isinstance(c, dict)]

        def _compact_distinct_specs(raw_specs: list[str], max_len: int = 48) -> list[str]:
            """m-R31-01: 压缩超长规格串时保留可区分片段（首尾折叠 + 碰撞时围绕差异位截取），
            避免共享长前缀的候选规格（如 'X'*48+'M4' vs 'X'*48+'M40'）在截断后坍缩成同一串。"""
            def _head_tail(s: str) -> str:
                if len(s) <= max_len:
                    return s
                head = min(16, max_len // 3)
                tail = max_len - head - 1
                return s[:head] + '…' + s[-tail:]

            out = [_head_tail(s) for s in raw_specs]
            # 若仍有不同原始规格在首尾折叠后撞车（差异藏在中间），按共同前缀起点开窗展示差异区
            groups: dict[str, list[int]] = {}
            for idx, val in enumerate(out):
                if raw_specs[idx]:
                    groups.setdefault(val, []).append(idx)
            for idxs in groups.values():
                if len(idxs) < 2 or len({raw_specs[i] for i in idxs}) < 2:
                    continue
                strs = [raw_specs[i] for i in idxs]
                cp = 0
                min_l = min(len(s) for s in strs)
                while cp < min_l and len({s[cp] for s in strs}) == 1:
                    cp += 1
                start = max(0, cp - 4)
                win = max(8, max_len - 2)
                for i in idxs:
                    s = raw_specs[i]
                    seg = s[start:start + win]
                    prefix_ell = '…' if start > 0 else ''
                    suffix_ell = '…' if (start + win) < len(s) else ''
                    out[i] = f"{prefix_ell}{seg}{suffix_ell}"[:max_len]
            return out

        compacted_specs = _compact_distinct_specs([_utf8_safe_str(c.get('spec')) for c in valid_raw_cands], max_len=48)
        compacted_labels = _compact_distinct_specs(
            [_utf8_safe_str(c.get('label') or c.get('name')).strip() for c in valid_raw_cands],
            max_len=96,
        )
        raw_select_param = raw_data.get('select_param')
        # M-02: 任何非 None awaiting_confirm（含 [] / True / dict）一律禁用可执行绑定
        has_awaiting_confirm = payload_obj.get('awaiting_confirm') is not None
        can_keep_bindings = (
            not has_awaiting_confirm
            and isinstance(raw_select_param, str)
            and bool(raw_select_param.strip())
            and len(raw_select_param.strip()) <= 64
        )
        if can_keep_bindings:
            try:
                raw_select_param.strip().encode('utf-8')
            except UnicodeEncodeError:
                can_keep_bindings = False
        select_param_val = raw_select_param.strip() if can_keep_bindings else None

        compact_cands = []
        all_bindings_intact = can_keep_bindings and bool(valid_raw_cands)
        for c, c_spec, c_label in zip(valid_raw_cands, compacted_specs, compacted_labels):
            item = {
                'name': _utf8_safe_str(c.get('name'))[:80],
                'sku': _utf8_safe_str(c.get('sku'))[:48],
                'spec': c_spec,
            }
            if c_label:
                item['label'] = c_label
            if c.get('entity_id') is not None:
                eid_val = c.get('entity_id')
                item['entity_id'] = _utf8_safe_str(eid_val) if isinstance(eid_val, str) else eid_val
            if isinstance(c.get('batch_no'), str) and c['batch_no'].strip():
                item['batch_no'] = _utf8_safe_str(c['batch_no']).strip()[:64]
            if isinstance(c.get('location'), str) and c['location'].strip():
                item['location'] = _utf8_safe_str(c['location']).strip()[:64]
            # 绝不截断权威绑定字段（value / args），超预算、不可 UTF-8 编码或 value!=args[select_param] 时整组原子降级
            if all_bindings_intact:
                c_args = c.get('args')
                has_val = 'value' in c and c['value'] is not None
                bound_val = c_args.get(select_param_val) if isinstance(c_args, dict) else None
                val_matches = (
                    has_val
                    and not isinstance(c['value'], bool)
                    and not isinstance(bound_val, bool)
                    and type(c['value']) is type(bound_val)
                    and c['value'] == bound_val
                )
                binding_bytes = None
                if isinstance(c_args, dict) and c_args and select_param_val in c_args and val_matches:
                    try:
                        binding_bytes = len(
                            _dump_compact({'value': c['value'], 'args': c_args}).encode('utf-8')
                        )
                    except (TypeError, ValueError, UnicodeEncodeError):
                        binding_bytes = None
                if binding_bytes is not None and binding_bytes <= 384:
                    item['value'] = c['value']
                    item['args'] = dict(c_args)
                else:
                    all_bindings_intact = False
            compact_cands.append(item)

        # M-07: 若压缩后存在视觉完全相同的候选标签，绝不保留可执行绑定，整组原子降级回澄清
        if all_bindings_intact and len(compact_cands) > 1:
            display_labels = [str(it.get('label') or it.get('name') or '') for it in compact_cands]
            if len(set(display_labels)) < len(display_labels):
                all_bindings_intact = False

        if not all_bindings_intact:
            select_param_val = None
            for item in compact_cands:
                item.pop('value', None)
                item.pop('args', None)

        def _build_ask_payload(cands_slice: list[dict], say_limit: int) -> dict:
            if cands_slice:
                parts = []
                for c in cands_slice:
                    meta = []
                    if c.get('spec'):
                        meta.append(f"规格:{c['spec']}")
                    if c.get('sku'):
                        meta.append(f"SKU:{c['sku']}")
                    suffix = f"（{'，'.join(meta)}）" if meta else ''
                    parts.append(f"{c['name']}{suffix}")
                summary = '、'.join(parts)
                say_txt = f"存在多个候选：{summary}，请明确具体名称、规格或 SKU。"
            else:
                say_txt = _utf8_safe_str(payload_obj.get('say') or '存在多个候选，请明确具体名称、规格或 SKU。')
            if len(say_txt) > say_limit:
                say_txt = say_txt[: max(16, say_limit - 1)] + '…'
            ask_data = {}
            if cands_slice:
                ask_data['candidates'] = cands_slice
                if select_param_val:
                    ask_data['select_param'] = select_param_val
            raw_ac = payload_obj.get('awaiting_confirm')
            safe_ac = None
            if isinstance(raw_ac, dict):
                try:
                    if len(_dump_compact(raw_ac).encode('utf-8')) <= 512:
                        safe_ac = raw_ac
                except (TypeError, ValueError, UnicodeEncodeError):
                    safe_ac = None
            return {
                'ok': False,
                'executed': False,
                'say': say_txt,
                'say_kind': 'ask',
                'data': ask_data,
                'awaiting_confirm': safe_ac,
            }

        for n_cands in (len(compact_cands), min(len(compact_cands), 2), min(len(compact_cands), 1), 0):
            ask_payload = _build_ask_payload(compact_cands[:n_cands], 240)
            for include_sc in (True, False):
                ask_res = {
                    'content': [{'type': 'text', 'text': _dump_compact(ask_payload)}],
                    'isError': False,
                }
                if include_sc:
                    ask_res['structuredContent'] = ask_payload
                ask_frame = _dump_compact({'jsonrpc': '2.0', 'id': safe_id, 'result': ask_res})
                ask_bytes = _utf8_len(ask_frame)
                if ask_bytes is not None and ask_bytes <= max_bytes:
                    return ask_frame
        bare_ask = {
            'ok': False,
            'executed': False,
            'say': '存在多个候选，请明确具体名称或 SKU。',
            'say_kind': 'ask',
            'data': {},
            'awaiting_confirm': None,
        }
        bare_ask_frame = _dump_compact({
            'jsonrpc': '2.0',
            'id': safe_id,
            'result': {'content': [{'type': 'text', 'text': _dump_compact(bare_ask)}], 'isError': False},
        })
        bare_ask_bytes = _utf8_len(bare_ask_frame)
        if bare_ask_bytes is not None and bare_ask_bytes <= max_bytes:
            return bare_ask_frame
        return _dump_compact({
            'jsonrpc': '2.0',
            'id': None,
            'result': {'content': [{'type': 'text', 'text': _dump_compact(bare_ask)}], 'isError': False},
        })

    # Case 3c (M-R10-01 / M-R11-03): Operation-aware compaction for oversized successful
    # read/resolution/search responses (ok=True, executed=False, say_kind='tell').
    if (
        isinstance(payload_obj, dict)
        and payload_obj.get('ok') is True
        and payload_obj.get('executed') is False
        and payload_obj.get('say_kind') == 'tell'
    ):
        safe_id = _safe_jsonrpc_id(req_id)
        raw_data = payload_obj.get('data') if isinstance(payload_obj.get('data'), dict) else {}
        raw_say = _utf8_safe_str(payload_obj.get('say') or '')
        compact_say = (raw_say[:240] + '…') if len(raw_say) > 240 else raw_say

        if isinstance(raw_data.get('items'), list):
            # M-R11-03: 搜索结果感知压缩——保留 total 与尽可能多的紧凑条目（name/sku/stock/unit/location），
            # 绝不丢弃全部 items 仅返回 {"truncated": true}。
            total_val = raw_data.get('total')
            if not isinstance(total_val, int):
                total_val = len(raw_data['items'])
            compact_items = []
            for it in raw_data['items']:
                if not isinstance(it, dict):
                    continue
                c_it = {}
                for k, lim in (('name', 80), ('sku', 48), ('unit', 16), ('location', 48), ('type', 24)):
                    v = it.get(k)
                    if isinstance(v, str) and v:
                        sv = _utf8_safe_str(v)
                        c_it[k] = (sv[:lim] + '…') if len(sv) > lim else sv
                for k in ('stock', 'qty', 'quantity', 'entity_id', 'id'):
                    v = it.get(k)
                    if v is not None and not isinstance(v, (dict, list)):
                        c_it[k] = _utf8_safe_str(v) if isinstance(v, str) else v
                if c_it:
                    compact_items.append(c_it)
            for keep_n in range(len(compact_items), 0, -1):
                sub_items = compact_items[:keep_n]
                search_payload = {
                    'ok': True,
                    'executed': False,
                    'say': f'找到{total_val}条匹配，已返回{len(sub_items)}条（结果过长已裁剪）。',
                    'say_kind': 'tell',
                    'data': {'total': total_val, 'items': sub_items, 'truncated': True},
                    'awaiting_confirm': None,
                }
                for include_sc in (True, False):
                    s_res = {
                        'content': [{'type': 'text', 'text': _dump_compact(search_payload)}],
                        'isError': False,
                    }
                    if include_sc:
                        s_res['structuredContent'] = search_payload
                    s_frame = _dump_compact({'jsonrpc': '2.0', 'id': safe_id, 'result': s_res})
                    s_bytes = _utf8_len(s_frame)
                    if s_bytes is not None and s_bytes <= max_bytes:
                        return s_frame
        elif isinstance(raw_data.get('name'), str) and raw_data.get('name'):
            # 单物料解析 / 单物料库存查询：保留物料身份、SKU、数量/单位及截断标记
            compact_data = {}
            for k, limit in (('name', 120), ('sku', 64), ('spec', 120), ('unit', 16), ('location', 64)):
                val = raw_data.get(k)
                if isinstance(val, str) and val:
                    sv = _utf8_safe_str(val)
                    compact_data[k] = sv[:limit] + ('…' if len(sv) > limit else '')
            for k in ('entity_id', 'qty', 'stock', 'current_stock', 'batch_count', 'low_stock'):
                val = raw_data.get(k)
                if val is not None and not isinstance(val, (dict, list)):
                    compact_data[k] = _utf8_safe_str(val) if isinstance(val, str) else val
            compact_data['truncated'] = True
            if isinstance(raw_data.get('variants'), list):
                compact_data['variants_truncated'] = True
                compact_data['variants_total'] = raw_data.get('variants_total') or len(raw_data['variants'])
            compact_tell = {
                'ok': True,
                'executed': False,
                'say': compact_say,
                'say_kind': 'tell',
                'data': compact_data,
                'awaiting_confirm': None,
            }
            for include_sc in (True, False):
                tell_res = {
                    'content': [{'type': 'text', 'text': _dump_compact(compact_tell)}],
                    'isError': False,
                }
                if include_sc:
                    tell_res['structuredContent'] = compact_tell
                tell_frame = _dump_compact({'jsonrpc': '2.0', 'id': safe_id, 'result': tell_res})
                tell_bytes = _utf8_len(tell_frame)
                if tell_bytes is not None and tell_bytes <= max_bytes:
                    return tell_frame

    # Case 4: Any other oversized result frame (e.g. non-vocab read failure or huge id)
    if 'structuredContent' in res:
        res.pop('structuredContent', None)
        candidate = _dump_compact(parsed)
        cand_bytes = _utf8_len(candidate)
        if cand_bytes is not None and cand_bytes <= max_bytes:
            return candidate
    return _bounded_error_frame(req_id, -32002, '响应帧超出传输大小上限', max_bytes)

RuntimeEventCallback = Callable[[str, str], None]


def _load_warehouse_mcp():
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    mcp_dir = os.path.join(project_root, 'mcp')
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import warehouse_mcp  # noqa: PLC0415

    return warehouse_mcp


def _safe_label(value, limit=160):
    text = str('' if value is None else value)
    return text.replace('\n', ' ').replace('\r', ' ').strip()[:limit]


def _classify_json_rpc(parsed):
    if not isinstance(parsed, dict):
        return None, None
    if 'method' in parsed:
        return ('request', parsed.get('id')) if 'id' in parsed else ('notification', None)
    if 'id' in parsed and ('result' in parsed or 'error' in parsed):
        return 'response', parsed['id']
    return None, None


def _json_rpc_summary(parsed, byte_count):
    kind, request_id = _classify_json_rpc(parsed)
    if kind in ('request', 'notification'):
        method = _safe_label(parsed.get('method'), 100) or '?'
        return f"{kind} method={method} id={_safe_label(request_id)} bytes={byte_count}"
    if kind == 'response':
        outcome = 'error' if 'error' in parsed else 'result'
        return f"response id={_safe_label(request_id)} outcome={outcome} bytes={byte_count}"
    return f"non-json-rpc bytes={byte_count}"


class MCPToolTimeout(RuntimeError):
    pass


class SharedMCPRuntime:
    """Own one FastMCP server and run many isolated protocol sessions on it."""

    def __init__(self):
        self._warehouse_mcp = None
        self._server = None
        self._initialization_options = None
        self._lifespan_cm = None
        self._start_lock = asyncio.Lock()
        self._started = False

    async def start(self):
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            self._warehouse_mcp = _load_warehouse_mcp()
            if (
                _log_file_handler is not None
                and _log_file_handler not in self._warehouse_mcp.logger.handlers
            ):
                self._warehouse_mcp.logger.addHandler(_log_file_handler)
                self._warehouse_mcp.logger.setLevel(logging.INFO)
            self._server = self._warehouse_mcp.mcp._mcp_server
            self._initialization_options = self._server.create_initialization_options(
                NotificationOptions(tools_changed=True)
            )
            self._lifespan_cm = self._warehouse_mcp.mcp._lifespan_manager()
            await self._lifespan_cm.__aenter__()
            self._started = True
            logger.info("Shared FastMCP runtime started")

    async def stop(self):
        if not self._started:
            return
        lifespan_cm = self._lifespan_cm
        self._started = False
        self._lifespan_cm = None
        if lifespan_cm is not None:
            await lifespan_cm.__aexit__(None, None, None)
        logger.info("Shared FastMCP runtime stopped")

    def create_session_state(
        self,
        api_base_url: str,
        api_key: str,
        *,
        debug: bool = False,
        external_tenant_id: Optional[str] = None,
        external_warehouse_id: Optional[str] = None,
    ) -> dict:
        if self._warehouse_mcp is None:
            raise RuntimeError("Shared MCP runtime has not started")
        return self._warehouse_mcp.create_runtime_state(
            api_base_url,
            api_key,
            debug=debug,
            external_tenant_id=external_tenant_id,
            external_warehouse_id=external_warehouse_id,
        )

    async def run_connection(
        self,
        endpoint: str,
        session_state: dict,
        log_target: str,
        event_callback: Optional[RuntimeEventCallback] = None,
    ):
        await self.start()
        reconnect_attempt = 0
        backoff = INITIAL_BACKOFF
        while True:
            try:
                if reconnect_attempt:
                    delay = min(MAX_BACKOFF, random.uniform(backoff * 0.5, backoff * 1.5))
                    message = (
                        f"Waiting {delay:.1f}s before reconnection "
                        f"attempt {reconnect_attempt}..."
                    )
                    self._emit(log_target, event_callback, 'reconnecting', message)
                    await asyncio.sleep(delay)
                await self._run_session(
                    endpoint,
                    session_state,
                    log_target,
                    event_callback,
                )
                raise RuntimeError("MCP session ended unexpectedly")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reconnect_attempt += 1
                message = f"Connection closed (attempt {reconnect_attempt}): {exc}"
                self._emit(log_target, event_callback, 'disconnected', message, warning=True)
                backoff = min(backoff * 2, MAX_BACKOFF)

    async def _run_session(
        self,
        endpoint: str,
        session_state: dict,
        log_target: str,
        event_callback: Optional[RuntimeEventCallback],
    ):
        self._emit(
            log_target,
            event_callback,
            'connecting',
            'Connecting to WebSocket server...',
        )
        async with websockets.connect(
            endpoint,
            open_timeout=10,
            ping_interval=WS_PING_INTERVAL,
            ping_timeout=WS_PING_TIMEOUT,
            max_size=None,
        ) as websocket:
            self._emit(
                log_target,
                event_callback,
                'connected',
                'Successfully connected to WebSocket server',
            )

            incoming_send, incoming_receive = anyio.create_memory_object_stream(0)
            outgoing_send, outgoing_receive = anyio.create_memory_object_stream(0)
            pending_requests = {}
            protocol_trace = {'last_cloud': None, 'last_server': None}

            async def websocket_to_mcp():
                async with incoming_send:
                    async for raw_message in websocket:
                        if isinstance(raw_message, bytes):
                            raw_message = raw_message.decode('utf-8')
                        parsed = json.loads(raw_message)
                        kind, request_id = _classify_json_rpc(parsed)
                        summary = _json_rpc_summary(
                            parsed, len(raw_message.encode('utf-8'))
                        )
                        protocol_trace['last_cloud'] = summary
                        self._emit(log_target, event_callback, 'protocol', f"RPC cloud->server {summary}")
                        if kind == 'request':
                            id_bytes = _measure_jsonrpc_id_bytes(request_id)
                            # M-R26-02: 显式拒收 id=null 请求（MCP SDK 会将其解析成无响应 Notification，
                            # 若记入 pending_requests[None] 将导致 60s 看门狗误断连）。
                            if request_id is None or id_bytes is None or id_bytes > MAX_JSONRPC_ID_BYTES:
                                err_frame = _bounded_error_frame(
                                    None,
                                    -32600,
                                    f'Invalid Request: JSON-RPC id is invalid, null, or exceeds {MAX_JSONRPC_ID_BYTES} bytes',
                                )
                                await websocket.send(err_frame)
                                continue
                            pending_requests[request_id] = time.monotonic()
                        message = types.JSONRPCMessage.model_validate_json(raw_message)
                        await incoming_send.send(SessionMessage(message))

            async def mcp_to_websocket():
                async with outgoing_receive:
                    async for session_message in outgoing_receive:
                        raw_message = session_message.message.model_dump_json(
                            by_alias=True,
                            exclude_none=True,
                        )
                        raw_message = _enforce_ws_frame_budget(raw_message)
                        parsed = json.loads(raw_message)
                        kind, request_id = _classify_json_rpc(parsed)
                        summary = _json_rpc_summary(
                            parsed, len(raw_message.encode('utf-8'))
                        )
                        protocol_trace['last_server'] = summary
                        self._emit(log_target, event_callback, 'protocol', f"RPC server->cloud {summary}")
                        if kind == 'response':
                            pending_requests.pop(request_id, None)
                            if request_id == 0 and 'error' not in parsed:
                                self._emit(
                                    log_target,
                                    event_callback,
                                    'protocol_ready',
                                    f"RPC server->cloud {summary}",
                                )
                        await websocket.send(raw_message)

            async def timeout_watchdog():
                while True:
                    await asyncio.sleep(0.2)
                    if not pending_requests:
                        continue
                    request_id = min(
                        pending_requests,
                        key=lambda item: pending_requests[item],
                    )
                    age = time.monotonic() - pending_requests[request_id]
                    if age < TOOL_CALL_TIMEOUT:
                        continue
                    error_response = _bounded_error_frame(
                        request_id,
                        -32001,
                        (
                            f"工具调用超时（>{int(TOOL_CALL_TIMEOUT)}s），"
                            "后端服务可能暂时繁忙。请稍后重试。"
                        ),
                    )
                    await websocket.send(error_response)
                    raise MCPToolTimeout(
                        f"No response for request id={request_id} after {age:.0f}s"
                    )

            with self._warehouse_mcp.runtime_context(session_state):
                tasks = [
                    asyncio.create_task(websocket_to_mcp()),
                    asyncio.create_task(mcp_to_websocket()),
                    asyncio.create_task(timeout_watchdog()),
                    asyncio.create_task(self._server.run(
                        incoming_receive,
                        outgoing_send,
                        self._initialization_options,
                    )),
                ]
                done, pending = await asyncio.wait(
                    tasks,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    exception = task.exception()
                    if exception is not None:
                        raise exception

                trace = (
                    f"last_cloud={protocol_trace['last_cloud'] or 'none'}; "
                    f"last_server={protocol_trace['last_server'] or 'none'}"
                )
                raise RuntimeError(f"MCP session stream ended; {trace}")

    @staticmethod
    def _emit(
        log_target: str,
        callback: Optional[RuntimeEventCallback],
        event: str,
        message: str,
        *,
        warning: bool = False,
    ):
        log_method = logger.warning if warning else logger.info
        log_method("[%s] %s", log_target, message)
        if callback is None:
            return
        try:
            callback(event, message)
        except Exception as exc:
            logger.debug("MCP runtime event callback failed: %s", exc)
