import asyncio
import json
import os
from contextlib import suppress

import pytest
import websockets


class _ProviderStub:
    def __init__(self, api_key):
        self.api_key = api_key

    def query_stock(self, product_name, show_batches=False):
        return {
            'success': True,
            'product': {
                'name': self.api_key,
                'current_stock': 1,
                'unit': 'item',
            },
            'batches': [],
        }


class _FakeSharedRuntime:
    def __init__(self):
        self.started = False
        self.stopped = False

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True

    def create_session_state(self, api_base_url, api_key, *, debug=False,
                             external_tenant_id=None, external_warehouse_id=None):
        # 签名要跟真实的 SharedMCPRuntime 对齐：外部 ERP 模式下管理器会把本连接
        # 绑定的对方租户/仓库一并传进来，缺参数会让启动直接失败。
        return {
            'api_base_url': api_base_url,
            'api_key': api_key,
            'debug': debug,
            'external_tenant_id': external_tenant_id,
            'external_warehouse_id': external_warehouse_id,
        }

    async def run_connection(self, endpoint, state, log_target, callback):
        callback('connecting', 'Connecting to WebSocket server...')
        callback('connected', 'Successfully connected to WebSocket server')
        callback(
            'protocol_ready',
            'RPC server->cloud response id=0 outcome=result bytes=100',
        )
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_manager_starts_and_stops_shared_session(monkeypatch):
    import mcp_manager

    monkeypatch.setenv('MCP_SHARED_RUNTIME', '1')
    manager = mcp_manager.MCPProcessManager()
    runtime = _FakeSharedRuntime()
    manager._shared_runtime = runtime

    started = await manager.start_connection(
        'conn-shared',
        'wss://example.invalid/agent',
        'tenant-key',
        log_context={'name': 'shared-test', 'tenant_id': 7},
    )
    assert started is True
    await asyncio.sleep(0)

    status = manager.get_connection_status('conn-shared')
    assert status['status'] == 'running'
    assert status['websocket_status'] == 'connected'
    assert status['pid'] == os.getpid()
    assert await manager.wait_for_protocol_ready('conn-shared', timeout=0.1)

    assert await manager.stop_connection('conn-shared') is True
    stopped = manager.get_connection_status('conn-shared')
    assert stopped['status'] == 'stopped'
    assert stopped['pid'] is None

    await manager.stop_all()
    assert runtime.stopped is True


@pytest.mark.asyncio
async def test_monitor_restarts_fatally_stopped_shared_task(monkeypatch):
    import mcp_manager

    manager = object.__new__(mcp_manager.MCPProcessManager)
    manager.connections = {}
    failed_task = asyncio.create_task(asyncio.sleep(0))
    await failed_task
    proc = mcp_manager.MCPProcess(
        'conn-fatal',
        'wss://example.invalid/agent',
        'tenant-key',
        status='error',
        websocket_status='error',
        _bridge_task=failed_task,
    )
    manager.connections[proc.conn_id] = proc
    restarted = []

    async def stop_after_restart(conn_id):
        restarted.append(conn_id)
        raise asyncio.CancelledError

    monkeypatch.setattr(mcp_manager, 'MONITOR_INTERVAL', 0)
    monkeypatch.setattr(manager, '_auto_restart', stop_after_restart)

    await manager._monitor_loop()

    assert restarted == ['conn-fatal']


@pytest.mark.asyncio
async def test_runtime_context_isolates_provider_cache_across_threads(monkeypatch):
    from mcp_shared_runtime import _load_warehouse_mcp

    warehouse_mcp = _load_warehouse_mcp()

    loaded_keys = []

    def load_provider(config):
        key = config['auth']['key']
        loaded_keys.append(key)
        return _ProviderStub(key)

    monkeypatch.setattr(
        warehouse_mcp,
        '_load_provider_from_db_or_default',
        load_provider,
    )
    state_a = warehouse_mcp.create_runtime_state(
        'http://127.0.0.1:2125/api', 'tenant-a'
    )
    state_b = warehouse_mcp.create_runtime_state(
        'http://127.0.0.1:2125/api', 'tenant-b'
    )
    barrier = asyncio.Event()

    async def resolve(state):
        with warehouse_mcp.runtime_context(state):
            await barrier.wait()
            first = await asyncio.to_thread(warehouse_mcp._get_provider)
            second = await asyncio.to_thread(warehouse_mcp._get_provider)
            assert first is second
            return first.api_key

    tasks = [asyncio.create_task(resolve(state_a)), asyncio.create_task(resolve(state_b))]
    barrier.set()
    assert set(await asyncio.gather(*tasks)) == {'tenant-a', 'tenant-b'}
    assert sorted(loaded_keys) == ['tenant-a', 'tenant-b']


@pytest.mark.asyncio
async def test_two_websocket_sessions_do_not_cross_tenant_provider(monkeypatch):
    from mcp_shared_runtime import SharedMCPRuntime

    runtime = SharedMCPRuntime()
    await runtime.start()
    monkeypatch.setattr(
        runtime._warehouse_mcp,
        '_load_provider_from_db_or_default',
        lambda config: _ProviderStub(config['auth']['key']),
    )
    # 本用例验证的是「两个会话不会串租户 provider」，与人脸鉴权无关。但自
    # dde66f5（查询类操作纳入人脸权限规则）起，query_stock 也要先过
    # _enforce_face("query")；而下面的 session state 指向不可达的
    # 127.0.0.1:9，人脸闸门 fail-closed 判 transport_error 直接 deny，工具
    # 在到达 provider stub 之前就返回拒绝文案，断言永远拿不到 tenant-a/b。
    # 这里把闸门桩成 skipped（等价于「未启用人脸 / 规则不要求」），让请求
    # 落到 provider 上。_enforce_face 的决策逻辑本身仍走真实代码。
    monkeypatch.setattr(
        runtime._warehouse_mcp,
        '_face_guard',
        lambda *args, **kwargs: {'status': 'skipped', 'failure_reason': 'feature_disabled'},
    )

    responses = []
    finished = asyncio.Event()

    async def watcher(websocket):
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 0,
            'method': 'initialize',
            'params': {
                'protocolVersion': '2025-06-18',
                'capabilities': {},
                'clientInfo': {'name': 'isolation-test', 'version': '1.0'},
            },
        }))
        initialize_response = json.loads(await websocket.recv())
        assert initialize_response['id'] == 0
        assert 'result' in initialize_response

        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'method': 'notifications/initialized',
            'params': {},
        }))
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'tools/list',
            'params': {},
        }))
        tools_response = json.loads(await websocket.recv())
        assert tools_response['id'] == 1

        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 2,
            'method': 'tools/call',
            'params': {
                'name': 'query_stock',
                'arguments': {'product_name': 'widget'},
            },
        }))
        tool_response = json.loads(await websocket.recv())
        assert tool_response['id'] == 2
        responses.append(json.dumps(tool_response, ensure_ascii=False))
        if len(responses) == 2:
            finished.set()
        await finished.wait()

    server = await websockets.serve(watcher, '127.0.0.1', 0, ping_interval=None)
    port = server.sockets[0].getsockname()[1]
    endpoint = f'ws://127.0.0.1:{port}'
    states = [
        runtime.create_session_state('http://127.0.0.1:9/api', 'tenant-a'),
        runtime.create_session_state('http://127.0.0.1:9/api', 'tenant-b'),
    ]
    tasks = [
        asyncio.create_task(
            runtime.run_connection(endpoint, state, f'conn-{index}')
        )
        for index, state in enumerate(states)
    ]

    try:
        await asyncio.wait_for(finished.wait(), timeout=10)
        payload = '\n'.join(responses)
        assert 'tenant-a' in payload
        assert 'tenant-b' in payload
        assert len(responses) == 2
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        server.close()
        await server.wait_closed()
        await runtime.stop()


@pytest.mark.asyncio
async def test_shared_runtime_sends_timeout_error(monkeypatch):
    import mcp_shared_runtime

    runtime = mcp_shared_runtime.SharedMCPRuntime()
    await runtime.start()
    monkeypatch.setattr(mcp_shared_runtime, 'TOOL_CALL_TIMEOUT', 0.2)

    class _NoResponseServer:
        async def run(self, *args, **kwargs):
            await asyncio.Event().wait()

    runtime._server = _NoResponseServer()
    timeout_payload = {}
    response_received = asyncio.Event()

    async def watcher(websocket):
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 99,
            'method': 'tools/call',
            'params': {
                'name': 'query_stock',
                'arguments': {'product_name': 'timeout'},
            },
        }))
        timeout_payload.update(json.loads(await websocket.recv()))
        response_received.set()

    server = await websockets.serve(watcher, '127.0.0.1', 0, ping_interval=None)
    port = server.sockets[0].getsockname()[1]
    state = runtime.create_session_state('http://127.0.0.1:9/api', 'tenant-timeout')

    try:
        with pytest.raises(mcp_shared_runtime.MCPToolTimeout):
            await asyncio.wait_for(
                runtime._run_session(
                    f'ws://127.0.0.1:{port}',
                    state,
                    'timeout-test',
                    None,
                ),
                timeout=3,
            )
        await asyncio.wait_for(response_received.wait(), timeout=1)
        assert timeout_payload['id'] == 99
        assert timeout_payload['error']['code'] == -32001
    finally:
        server.close()
        await server.wait_closed()
        await runtime.stop()


@pytest.mark.asyncio
async def test_shared_runtime_retries_failed_session(monkeypatch):
    import mcp_shared_runtime

    runtime = mcp_shared_runtime.SharedMCPRuntime()
    runtime._started = True
    attempts = 0
    third_attempt = asyncio.Event()
    events = []

    async def fake_start():
        return None

    async def fake_session(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError(f'failure-{attempts}')
        third_attempt.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, 'start', fake_start)
    monkeypatch.setattr(runtime, '_run_session', fake_session)
    monkeypatch.setattr(mcp_shared_runtime.random, 'uniform', lambda *args: 0.001)

    task = asyncio.create_task(runtime.run_connection(
        'wss://example.invalid',
        {},
        'retry-test',
        lambda event, message: events.append((event, message)),
    ))
    try:
        await asyncio.wait_for(third_attempt.wait(), timeout=1)
        assert attempts == 3
        assert [event for event, _ in events].count('disconnected') == 2
        assert [event for event, _ in events].count('reconnecting') == 2
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_domain_vocabulary_tool_and_resource_over_mcp_protocol(monkeypatch):
    from mcp_shared_runtime import SharedMCPRuntime

    class _VocabProviderStub:
        def __init__(self, key):
            self.key = key

        def get_domain_vocabulary(self, limit=80):
            terms = [f'{self.key}-螺母 M4', f'{self.key}-伺服电机 400W', f'{self.key}-拖链电缆 4x0.75']
            sliced = terms[:limit]
            return {
                'success': True,
                'terms': sliced,
                'count': len(sliced),
                'total': len(terms),
                'limit': limit,
                'truncated': len(sliced) < len(terms),
            }

    runtime = SharedMCPRuntime()
    await runtime.start()
    monkeypatch.setattr(
        runtime._warehouse_mcp,
        '_load_provider_from_db_or_default',
        lambda config: _VocabProviderStub(config['auth']['key']),
    )
    # 指向不可达地址 127.0.0.1:9，人脸门禁默认 fail-closed，因此协议连通性用例桩掉 _face_guard；
    # 人脸门禁拒绝态由下方 test_domain_vocabulary_face_denied_over_mcp_protocol 单独验证。
    monkeypatch.setattr(
        runtime._warehouse_mcp,
        '_face_guard',
        lambda *args, **kwargs: {'status': 'skipped', 'failure_reason': 'feature_disabled'},
    )

    observed = {}
    finished = asyncio.Event()

    async def watcher(websocket):
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 0,
            'method': 'initialize',
            'params': {
                'protocolVersion': '2025-06-18',
                'capabilities': {},
                'clientInfo': {'name': 'vocab-test', 'version': '1.0'},
            },
        }))
        init_resp = json.loads(await websocket.recv())
        assert init_resp['id'] == 0 and 'result' in init_resp

        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'method': 'notifications/initialized',
            'params': {},
        }))

        # 1. tools/call get_domain_vocabulary
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'tools/call',
            'params': {'name': 'get_domain_vocabulary', 'arguments': {'limit': 2}},
        }))
        observed['tool'] = json.loads(await websocket.recv())

        # 2. resources/list
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 2,
            'method': 'resources/list',
            'params': {},
        }))
        observed['resources_list'] = json.loads(await websocket.recv())

        # 3. resources/read warehouse://vocabulary
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 3,
            'method': 'resources/read',
            'params': {'uri': 'warehouse://vocabulary'},
        }))
        observed['resource_default'] = json.loads(await websocket.recv())

        # 4. resources/read warehouse://vocabulary/2
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 4,
            'method': 'resources/read',
            'params': {'uri': 'warehouse://vocabulary/2'},
        }))
        observed['resource_limited'] = json.loads(await websocket.recv())

        finished.set()
        await finished.wait()

    server = await websockets.serve(watcher, '127.0.0.1', 0, ping_interval=None)
    port = server.sockets[0].getsockname()[1]
    state = runtime.create_session_state('http://127.0.0.1:9/api', 'tenant-vocab')
    task = asyncio.create_task(runtime.run_connection(f'ws://127.0.0.1:{port}', state, 'vocab-conn'))

    try:
        await asyncio.wait_for(finished.wait(), timeout=10)
        tool_text = observed['tool']['result']['content'][0]['text']
        tool_payload = json.loads(tool_text)
        assert tool_payload['ok'] is True
        assert tool_payload['executed'] is False
        assert tool_payload['data']['terms'] == ['tenant-vocab-螺母 M4', 'tenant-vocab-伺服电机 400W']
        assert tool_payload['data']['truncated'] is True

        uris = [r['uri'] for r in observed['resources_list']['result']['resources']]
        assert 'warehouse://vocabulary' in uris

        res_default = json.loads(observed['resource_default']['result']['contents'][0]['text'])
        assert res_default['ok'] is True
        assert len(res_default['terms']) == 3
        assert res_default['truncated'] is False

        res_limited = json.loads(observed['resource_limited']['result']['contents'][0]['text'])
        assert res_limited['ok'] is True
        assert len(res_limited['terms']) == 2
        assert res_limited['truncated'] is True
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        server.close()
        await server.wait_closed()
        await runtime.stop()


@pytest.mark.asyncio
async def test_domain_vocabulary_face_denied_and_frame_budget_over_mcp_protocol(monkeypatch):
    """协议层验证：
    1) 人脸门禁拒绝时，tool 与两个 resource 全部 fail-closed，零词条泄漏；
    2) 超长字符串 JSON-RPC 请求 ID（4096 字符）叠加大量词条时，实际 WS 帧仍严格 <= MAX_WS_FRAME_BYTES。"""
    import mcp_shared_runtime
    from mcp_shared_runtime import SharedMCPRuntime

    class _LargeVocabProviderStub:
        def get_domain_vocabulary(self, limit=80):
            terms = [f'高精度工业伺服电机驱动器控制器模组型号{i:03d}' for i in range(min(limit, 160))]
            return {
                'success': True,
                'terms': terms,
                'count': len(terms),
                'total': 160,
                'limit': limit,
                'truncated': len(terms) < 160,
                'scope_id': 't1:w1',
            }

    runtime = SharedMCPRuntime()
    await runtime.start()
    monkeypatch.setattr(
        runtime._warehouse_mcp,
        '_load_provider_from_db_or_default',
        lambda config: _LargeVocabProviderStub(),
    )

    face_state = {'allow': False}
    monkeypatch.setattr(
        runtime._warehouse_mcp,
        '_face_guard',
        lambda *args, **kwargs: (
            {'status': 'skipped', 'failure_reason': 'feature_disabled'}
            if face_state['allow']
            else {'status': 'deny', 'failure_reason': 'no_match'}
        ),
    )

    observed = {}
    finished = asyncio.Event()

    async def watcher(websocket):
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'id': 0,
            'method': 'initialize',
            'params': {
                'protocolVersion': '2025-06-18',
                'capabilities': {},
                'clientInfo': {'name': 'vocab-sec-test', 'version': '1.0'},
            },
        }))
        assert json.loads(await websocket.recv())['id'] == 0
        await websocket.send(json.dumps({
            'jsonrpc': '2.0',
            'method': 'notifications/initialized',
            'params': {},
        }))

        # Phase 1: 人脸门禁拒绝态（不桩放行）
        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'get_domain_vocabulary', 'arguments': {'limit': 10}},
        }))
        observed['denied_tool'] = json.loads(await websocket.recv())

        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': 2, 'method': 'resources/read',
            'params': {'uri': 'warehouse://vocabulary'},
        }))
        observed['denied_res1'] = json.loads(await websocket.recv())

        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': 3, 'method': 'resources/read',
            'params': {'uri': 'warehouse://vocabulary/10'},
        }))
        observed['denied_res2'] = json.loads(await websocket.recv())

        # Phase 2: 放行人脸，验证：
        # (a) 合法上限内（250B）长字符串 id + 80 条词条 -> 裁剪后 <= MAX_WS_FRAME_BYTES 且保留 id；
        # (b) 超出 256B 上限的 12300 ASCII / 4096 中文请求 id -> 入口拦截，回包 <= MAX_WS_FRAME_BYTES。
        face_state['allow'] = True
        legal_long_id = 'req-' + ('x' * 246)
        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': legal_long_id, 'method': 'tools/call',
            'params': {'name': 'get_domain_vocabulary', 'arguments': {'limit': 160}},
        }))
        raw_frame = await websocket.recv()
        observed['legal_long_id_bytes'] = len(raw_frame.encode('utf-8'))
        observed['legal_long_id_parsed'] = json.loads(raw_frame)

        huge_ascii_id = 'a' * 12300
        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': huge_ascii_id, 'method': 'tools/call',
            'params': {'name': 'get_domain_vocabulary', 'arguments': {'limit': 80}},
        }))
        raw_huge_ascii = await websocket.recv()
        observed['huge_ascii_bytes'] = len(raw_huge_ascii.encode('utf-8'))
        observed['huge_ascii_parsed'] = json.loads(raw_huge_ascii)

        huge_cn_id = '中' * 4096
        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': huge_cn_id, 'method': 'tools/call',
            'params': {'name': 'get_domain_vocabulary', 'arguments': {'limit': 80}},
        }))
        raw_huge_cn = await websocket.recv()
        observed['huge_cn_bytes'] = len(raw_huge_cn.encode('utf-8'))
        observed['huge_cn_parsed'] = json.loads(raw_huge_cn)

        # M-R19-04: 含孤立代理项 \ud800 的 JSON-RPC id 必须返回有界 -32600 且 id=null，且不中断后续会话消息
        raw_surrogate_req = '{"jsonrpc":"2.0","id":"' + ('x' * 300) + '\\ud800","method":"tools/call","params":{"name":"get_domain_vocabulary","arguments":{"limit":10}}}'
        await websocket.send(raw_surrogate_req)
        raw_surrogate_resp = await websocket.recv()
        observed['surrogate_bytes'] = len(raw_surrogate_resp.encode('utf-8'))
        observed['surrogate_parsed'] = json.loads(raw_surrogate_resp)

        # M-R26-02: 显式 id=null 的请求不得记入 pending_requests，须直接回 -32600 且后续合法请求仍正常响应
        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': None, 'method': 'tools/list',
        }))
        raw_null_id_resp = await websocket.recv()
        observed['null_id_parsed'] = json.loads(raw_null_id_resp)

        # 会话仍存活：紧接着发一条合法请求必须正常响应
        await websocket.send(json.dumps({
            'jsonrpc': '2.0', 'id': 199, 'method': 'tools/call',
            'params': {'name': 'get_domain_vocabulary', 'arguments': {'limit': 5}},
        }))
        observed['post_surrogate_ok'] = json.loads(await websocket.recv())

        finished.set()
        await finished.wait()

    server = await websockets.serve(watcher, '127.0.0.1', 0, ping_interval=None)
    port = server.sockets[0].getsockname()[1]
    state = runtime.create_session_state('http://127.0.0.1:9/api', 'tenant-sec')
    task = asyncio.create_task(runtime.run_connection(f'ws://127.0.0.1:{port}', state, 'vocab-sec'))

    try:
        await asyncio.wait_for(finished.wait(), timeout=10)
        tool_denied = json.loads(observed['denied_tool']['result']['content'][0]['text'])
        assert tool_denied['ok'] is False
        assert '高精度工业伺服电机' not in json.dumps(observed['denied_tool'], ensure_ascii=False)

        r1 = json.loads(observed['denied_res1']['result']['contents'][0]['text'])
        assert r1['ok'] is False and r1['terms'] == []
        r2 = json.loads(observed['denied_res2']['result']['contents'][0]['text'])
        assert r2['ok'] is False and r2['terms'] == []

        assert observed['legal_long_id_bytes'] <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        assert observed['legal_long_id_parsed']['id'] == 'req-' + ('x' * 246)
        sc = observed['legal_long_id_parsed']['result']['structuredContent']
        assert sc['ok'] is True
        assert sc['data']['truncated'] is True

        assert observed['huge_ascii_bytes'] <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        assert observed['huge_ascii_parsed']['error']['code'] == -32600
        assert observed['huge_cn_bytes'] <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        assert observed['huge_cn_parsed']['error']['code'] == -32600
        assert observed['surrogate_bytes'] <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        assert observed['surrogate_parsed']['id'] is None
        assert observed['surrogate_parsed']['error']['code'] == -32600
        assert observed['null_id_parsed']['id'] is None
        assert observed['null_id_parsed']['error']['code'] == -32600
        assert observed['post_surrogate_ok']['id'] == 199
        assert json.loads(observed['post_surrogate_ok']['result']['content'][0]['text'])['ok'] is True

        # 直接验证非词表失败透传与超大 id 在 _enforce_ws_frame_budget 下均严格 <= MAX_WS_FRAME_BYTES
        for raw_fail in (
            json.dumps({'jsonrpc': '2.0', 'id': 'a' * 12300, 'result': {'content': [{'type': 'text', 'text': 'err'}]}}),
            json.dumps({'jsonrpc': '2.0', 'id': '中' * 4096, 'error': {'code': -32000, 'message': 'x' * 500}}),
        ):
            bounded = mcp_shared_runtime._enforce_ws_frame_budget(raw_fail)
            assert len(bounded.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES

        # M-R4-04: 超大已提交写操作回执（executed=True）在裁剪时必须保留 ok=True/executed=True，
        # 绝不能被降级成 -32002 错误诱发重复扣库。
        huge_write_ack = {
            'ok': True,
            'executed': True,
            'say': '已出库螺母共400个（' + '、'.join(f'批次B{i:04d}出1个' for i in range(400)) + '），当前库存0个。',
            'say_kind': 'tell',
            'data': {'name': '螺母', 'out_qty': 400, 'after': 0, 'unit': '个'},
            'awaiting_confirm': None,
        }
        raw_write_frame = json.dumps({
            'jsonrpc': '2.0',
            'id': 77,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(huge_write_ack, ensure_ascii=False)}],
                'structuredContent': huge_write_ack,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_write_frame.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_ack = mcp_shared_runtime._enforce_ws_frame_budget(raw_write_frame)
        assert len(bounded_ack.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        parsed_ack = json.loads(bounded_ack)
        assert 'error' not in parsed_ack
        assert parsed_ack['id'] == 77
        ack_body = json.loads(parsed_ack['result']['content'][0]['text'])
        assert ack_body['ok'] is True and ack_body['executed'] is True
        assert ack_body['data']['name'] == '螺母' and ack_body['data']['out_qty'] == 400

        # M-R5-04: name / unit / batch_no / to_location 各自超大时仍必须保底返回 ok=True/executed=True
        for field_name in ('name', 'unit', 'batch_no', 'to_location'):
            oversized_ack = {
                'ok': True,
                'executed': True,
                'say': '出' * 5000,
                'say_kind': 'tell',
                'data': {field_name: '料' * 5000, 'out_qty': 1, 'after': 9},
                'awaiting_confirm': None,
            }
            raw_ov = json.dumps({
                'jsonrpc': '2.0',
                'id': 88,
                'result': {
                    'content': [{'type': 'text', 'text': json.dumps(oversized_ack, ensure_ascii=False)}],
                    'structuredContent': oversized_ack,
                    'isError': False,
                },
            }, ensure_ascii=False)
            bounded_ov = mcp_shared_runtime._enforce_ws_frame_budget(raw_ov)
            assert len(bounded_ov.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
            parsed_ov = json.loads(bounded_ov)
            assert 'error' not in parsed_ov
            ov_body = json.loads(parsed_ov['result']['content'][0]['text'])
            assert ov_body['ok'] is True and ov_body['executed'] is True

        # M-R8-03: 3 个歧义物料各含 200 个规格（MOD-0000..MOD-0199）时：
        # 1) _wrap_response 须限制候选规格与播报长度，不爆 WS 帧限；
        # 2) 即使上游直接塞入超长未截断 ask 响应，_enforce_ws_frame_budget 也必须保留
        #    ok=False, executed=False, say_kind='ask' 与候选标识，绝不降级成 -32002。
        warehouse_mcp = mcp_shared_runtime._load_warehouse_mcp()
        many_variants = [f'MOD-{i:04d}' for i in range(200)]
        raw_ambig_resp = {
            'success': False,
            'error': 'ambiguous_name',
            'candidates': [
                {
                    'name': f'大型工业电机-{idx}',
                    'entity_id': idx + 1,
                    'score': 100.0,
                    'extra': {
                        'canonical_name': f'大型工业电机-{idx}',
                        'sku': f'MTR-{idx:03d}',
                        'variants': many_variants,
                    },
                }
                for idx in range(3)
            ],
        }
        wrapped_ambig = warehouse_mcp._wrap_response('stock_out', raw_ambig_resp)
        assert wrapped_ambig['ok'] is False and wrapped_ambig['executed'] is False
        assert wrapped_ambig['say_kind'] == 'ask'
        assert all(len(c.get('variants') or []) <= 5 for c in wrapped_ambig['data']['candidates'])
        wrapped_frame = json.dumps({
            'jsonrpc': '2.0',
            'id': 91,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(wrapped_ambig, ensure_ascii=False)}],
                'structuredContent': wrapped_ambig,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(wrapped_frame.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES

        # 直接构造超 12KB 的 ask 帧校验运行时保底压缩路径
        oversized_ask = {
            'ok': False,
            'executed': False,
            'say': '候选过多：' + '/'.join(many_variants) * 5,
            'say_kind': 'ask',
            'data': {
                'candidates': [
                    {
                        'name': f'大型工业电机-{idx}',
                        'sku': f'MTR-{idx:03d}',
                        'entity_id': idx + 1,
                        'spec': '/'.join(many_variants),
                        'variants': many_variants,
                    }
                    for idx in range(3)
                ],
            },
            'awaiting_confirm': None,
        }
        raw_ov_ask = json.dumps({
            'jsonrpc': '2.0',
            'id': 92,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(oversized_ask, ensure_ascii=False)}],
                'structuredContent': oversized_ask,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_ask.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_ask = mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_ask)
        assert len(bounded_ask.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        parsed_ask = json.loads(bounded_ask)
        assert 'error' not in parsed_ask and parsed_ask['id'] == 92
        ask_body = json.loads(parsed_ask['result']['content'][0]['text'])
        assert ask_body['ok'] is False and ask_body['executed'] is False
        assert ask_body['say_kind'] == 'ask'
        assert {c['sku'] for c in ask_body['data']['candidates']} == {'MTR-000', 'MTR-001', 'MTR-002'}

        # M-R9-02: confident resolve_name 含 400 个规格时，_wrap_response 须限制 spec/variants 尺寸
        # 并保留物料身份、SKU、ok=True 及截断元数据，整帧严格 <= MAX_WS_FRAME_BYTES。
        many_400 = [f'MOD-{i:04d}' for i in range(400)]
        raw_resolve_400 = {
            'confident': True,
            'best_match': {
                'name': '精密伺服电机',
                'entity_id': 99,
                'score': 100.0,
                'extra': {
                    'canonical_name': '精密伺服电机',
                    'sku': 'SRV-400',
                    'variants': many_400,
                },
            },
            'candidates': [],
        }
        wrapped_res = warehouse_mcp._wrap_response('resolve_name', raw_resolve_400)
        assert wrapped_res['ok'] is True and wrapped_res['say_kind'] == 'tell'
        assert wrapped_res['data']['name'] == '精密伺服电机'
        assert wrapped_res['data']['sku'] == 'SRV-400'
        assert wrapped_res['data']['entity_id'] == 99
        assert len(wrapped_res['data']['variants']) == 5
        assert wrapped_res['data']['variants_truncated'] is True
        assert wrapped_res['data']['variants_total'] == 400
        res_frame = json.dumps({
            'jsonrpc': '2.0',
            'id': 93,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(wrapped_res, ensure_ascii=False)}],
                'structuredContent': wrapped_res,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(res_frame.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES

        # M-R10-01: 5 条单条超长多字节中文规格（每条 850 汉字）经 _wrap_response 与 _enforce_ws_frame_budget
        # 均须严格 <= MAX_WS_FRAME_BYTES，且保留物料身份、SKU、ok=True 与截断标记，绝不降级成 -32002。
        long_cn_variants = [('规' * 850) + str(i) for i in range(5)]
        raw_resolve_long_cn = {
            'confident': True,
            'best_match': {
                'name': '精密伺服电机',
                'entity_id': 100,
                'score': 100.0,
                'extra': {
                    'canonical_name': '精密伺服电机',
                    'sku': 'SRV-CN5',
                    'variants': long_cn_variants,
                },
            },
            'candidates': [],
        }
        wrapped_cn = warehouse_mcp._wrap_response('resolve_name', raw_resolve_long_cn)
        assert wrapped_cn['ok'] is True and wrapped_cn['say_kind'] == 'tell'
        assert wrapped_cn['data']['name'] == '精密伺服电机'
        assert wrapped_cn['data']['sku'] == 'SRV-CN5'
        assert wrapped_cn['data']['variants_truncated'] is True
        assert wrapped_cn['data']['variants_total'] == 5
        cn_frame = json.dumps({
            'jsonrpc': '2.0',
            'id': 94,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(wrapped_cn, ensure_ascii=False)}],
                'structuredContent': wrapped_cn,
                'isError': False,
            },
        }, ensure_ascii=False)
        bounded_cn = mcp_shared_runtime._enforce_ws_frame_budget(cn_frame)
        assert len(bounded_cn.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        parsed_cn = json.loads(bounded_cn)
        assert 'error' not in parsed_cn and parsed_cn['id'] == 94
        cn_body = json.loads(parsed_cn['result']['content'][0]['text'])
        assert cn_body['ok'] is True and cn_body['data']['sku'] == 'SRV-CN5'

        # 直接塞入超长未裁剪 tell 帧验证运行时 Case 3c 兜底不降级成 -32002
        ov_tell = {
            'ok': True,
            'executed': False,
            'say': '我识别为精密伺服电机。',
            'say_kind': 'tell',
            'data': {'name': '精密伺服电机', 'sku': 'SRV-CN5', 'entity_id': 100, 'variants': long_cn_variants},
            'awaiting_confirm': None,
        }
        raw_ov_tell = json.dumps({
            'jsonrpc': '2.0',
            'id': 95,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(ov_tell, ensure_ascii=False)}],
                'structuredContent': ov_tell,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_tell.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_tell = mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_tell)
        assert len(bounded_tell.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        parsed_tell = json.loads(bounded_tell)
        assert 'error' not in parsed_tell and parsed_tell['id'] == 95
        tell_body = json.loads(parsed_tell['result']['content'][0]['text'])
        assert tell_body['ok'] is True and tell_body['data']['sku'] == 'SRV-CN5'
        assert tell_body['data']['variants_truncated'] is True

        # M-R11-03: 超大搜索结果（5 条各 450 汉字名称）在 _enforce_ws_frame_budget 下必须保留 total 与紧凑 items，
        # 绝不得丢弃全部条目仅返回 {"truncated": true}。
        ov_search = {
            'ok': True,
            'executed': False,
            'say': '找到5条匹配，已返回5条。',
            'say_kind': 'tell',
            'data': {
                'total': 5,
                'items': [
                    {'name': ('超长物料名' * 90) + str(i), 'sku': f'SK-{i}', 'stock': 10 + i, 'unit': '个'}
                    for i in range(5)
                ],
            },
            'awaiting_confirm': None,
        }
        raw_ov_search = json.dumps({
            'jsonrpc': '2.0',
            'id': 96,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(ov_search, ensure_ascii=False)}],
                'structuredContent': ov_search,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_search.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_search = mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_search)
        assert len(bounded_search.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        parsed_search = json.loads(bounded_search)
        assert 'error' not in parsed_search and parsed_search['id'] == 96
        search_body = json.loads(parsed_search['result']['content'][0]['text'])
        assert search_body['ok'] is True
        assert search_body['data']['total'] == 5
        assert search_body['data']['truncated'] is True
        assert len(search_body['data']['items']) >= 1
        assert search_body['data']['items'][0]['sku'] == 'SK-0'
        assert search_body['data']['items'][0]['stock'] == 10

        # m-R12-01: 搜索响应从 _wrap_response("search", ...) 端到端到 _enforce_ws_frame_budget 须保留 sku 与 location
        raw_search_prov = {
            'success': True,
            'total': 5,
            'items': [
                {
                    'name': ('长物料名称' * 90) + str(i),
                    'sku': f'SKU{i}',
                    'location': f'LOC-{i}',
                    'current_stock': i,
                    'unit': '个',
                }
                for i in range(5)
            ],
        }
        wrapped_srch = warehouse_mcp._wrap_response('search', raw_search_prov)
        raw_srch_frame = json.dumps({
            'jsonrpc': '2.0',
            'id': 97,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(wrapped_srch, ensure_ascii=False)}],
                'structuredContent': wrapped_srch,
                'isError': False,
            },
        }, ensure_ascii=False)
        bounded_srch = mcp_shared_runtime._enforce_ws_frame_budget(raw_srch_frame)
        assert len(bounded_srch.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        srch_body = json.loads(json.loads(bounded_srch)['result']['content'][0]['text'])
        assert srch_body['ok'] is True and srch_body['data']['total'] == 5
        assert srch_body['data']['items'][0]['sku'] == 'SKU0'
        assert srch_body['data']['items'][0]['location'] == 'LOC-0'

        # M-R12-04: 超大 executed="unknown" 写回执在 _enforce_ws_frame_budget 下必须保留
        # req_id、ok=False、executed="unknown" 与核对/勿重试提示，绝不降级成 -32002。
        ov_unk = warehouse_mcp._wrap_response('stock_out', {
            'success': False,
            'executed': 'unknown',
            'message': '执行结果未知：' + ('详' * 5000),
        })
        raw_ov_unk = json.dumps({
            'jsonrpc': '2.0',
            'id': 98,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(ov_unk, ensure_ascii=False)}],
                'structuredContent': ov_unk,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_unk.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_unk = mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_unk)
        assert len(bounded_unk.encode('utf-8')) <= mcp_shared_runtime.MAX_WS_FRAME_BYTES
        parsed_unk = json.loads(bounded_unk)
        assert 'error' not in parsed_unk and parsed_unk['id'] == 98
        unk_body = json.loads(parsed_unk['result']['content'][0]['text'])
        assert unk_body['ok'] is False and unk_body['executed'] == 'unknown'
        assert '执行结果未知' in unk_body['say']

        # m-R30-01: 超预算词表压缩（tools/call 与 resources/read）必须保留上游 truncated=True，
        # 即使 total==1 且返回 1 条也不得被改写成 False。
        ov_vocab_tool = {
            'ok': True,
            'executed': False,
            'say': '词表' + ('长' * 4500),
            'say_kind': 'tell',
            'data': {'terms': ['伺服电机'], 'count': 1, 'total': 1, 'limit': 80, 'truncated': True, 'scope_id': 't1:w1'},
            'awaiting_confirm': None,
        }
        raw_ov_vt = json.dumps({
            'jsonrpc': '2.0',
            'id': 99,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(ov_vocab_tool, ensure_ascii=False)}],
                'structuredContent': ov_vocab_tool,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_vt.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_vt = json.loads(mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_vt))
        assert bounded_vt['result']['structuredContent']['data']['truncated'] is True
        assert json.loads(bounded_vt['result']['content'][0]['text'])['data']['truncated'] is True

        ov_vocab_res = {
            'terms': ['伺服电机'],
            'count': 1,
            'total': 1,
            'limit': 80,
            'truncated': True,
            'pad': 'P' * 13000,
        }
        raw_ov_vr = json.dumps({
            'jsonrpc': '2.0',
            'id': 100,
            'result': {'contents': [{'uri': 'warehouse://vocabulary', 'text': json.dumps(ov_vocab_res, ensure_ascii=False)}]},
        }, ensure_ascii=False)
        bounded_vr = json.loads(mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_vr))
        # pad 字段过长会清词表至空，但即使缩为小 pad 保留 1 词也须维持 truncated=True
        assert 'result' in bounded_vr or 'error' in bounded_vr
        ov_vocab_res2 = {
            'terms': ['伺服电机', '步进电机' + ('X' * 13000)],
            'count': 2,
            'total': 1,
            'limit': 80,
            'truncated': True,
        }
        raw_ov_vr2 = json.dumps({
            'jsonrpc': '2.0',
            'id': 101,
            'result': {'contents': [{'uri': 'warehouse://vocabulary', 'text': json.dumps(ov_vocab_res2, ensure_ascii=False)}]},
        }, ensure_ascii=False)
        assert len(raw_ov_vr2.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_vr2 = json.loads(mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_vr2))
        vr2_body = json.loads(bounded_vr2['result']['contents'][0]['text'])
        assert vr2_body['terms'] == ['伺服电机']
        assert vr2_body['truncated'] is True

        # m-R30-02: 同名同 SKU 不同规格（M4 vs M40）的超大澄清响应压缩后，
        # 播报 say 必须携带可区分规格，不得重复播报相同名称与 SKU。
        ov_ask_spec = {
            'ok': False,
            'executed': False,
            'say': '候选过多：' + ('详' * 4500),
            'say_kind': 'ask',
            'data': {
                'candidates': [
                    {'name': '六角螺栓', 'sku': 'BOLT-1', 'spec': 'M4', 'entity_id': 1},
                    {'name': '六角螺栓', 'sku': 'BOLT-1', 'spec': 'M40', 'entity_id': 1},
                ],
            },
            'awaiting_confirm': None,
        }
        raw_ov_spec = json.dumps({
            'jsonrpc': '2.0',
            'id': 102,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(ov_ask_spec, ensure_ascii=False)}],
                'structuredContent': ov_ask_spec,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_spec.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_spec = json.loads(mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_spec))
        spec_body = json.loads(bounded_spec['result']['content'][0]['text'])
        assert spec_body['say_kind'] == 'ask'
        assert '规格:M4，SKU:BOLT-1' in spec_body['say']
        assert '规格:M40，SKU:BOLT-1' in spec_body['say']

        # m-R31-01: 共享超长前缀（>48 字符）的两个不同规格（'X'*48+'M4' vs 'X'*48+'M40'）
        # 压缩后在结构化 candidates 与播报 say 中均须保持可区分，绝不坍缩成同一串。
        ov_ask_long_spec = {
            'ok': False,
            'executed': False,
            'say': '候选过多：' + ('详' * 4500),
            'say_kind': 'ask',
            'data': {
                'candidates': [
                    {'name': '六角螺栓', 'sku': 'BOLT-1', 'spec': ('X' * 48) + 'M4', 'entity_id': 1},
                    {'name': '六角螺栓', 'sku': 'BOLT-1', 'spec': ('X' * 48) + 'M40', 'entity_id': 1},
                ],
            },
            'awaiting_confirm': None,
        }
        raw_ov_lspec = json.dumps({
            'jsonrpc': '2.0',
            'id': 103,
            'result': {
                'content': [{'type': 'text', 'text': json.dumps(ov_ask_long_spec, ensure_ascii=False)}],
                'structuredContent': ov_ask_long_spec,
                'isError': False,
            },
        }, ensure_ascii=False)
        assert len(raw_ov_lspec.encode('utf-8')) > mcp_shared_runtime.MAX_WS_FRAME_BYTES
        bounded_lspec = json.loads(mcp_shared_runtime._enforce_ws_frame_budget(raw_ov_lspec))
        lspec_body = json.loads(bounded_lspec['result']['content'][0]['text'])
        assert lspec_body['say_kind'] == 'ask'
        lspecs = [c['spec'] for c in lspec_body['data']['candidates']]
        assert len(lspecs) == 2 and lspecs[0] != lspecs[1]
        assert lspecs[0].endswith('M4') and lspecs[1].endswith('M40')
        assert f"规格:{lspecs[0]}，SKU:BOLT-1" in lspec_body['say']
        assert f"规格:{lspecs[1]}，SKU:BOLT-1" in lspec_body['say']
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        server.close()
        await server.wait_closed()
        await runtime.stop()
