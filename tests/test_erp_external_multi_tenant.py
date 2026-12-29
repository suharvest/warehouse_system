"""外部 ERP 新增能力在**多租户**下的隔离与可用性。

此前这批功能只在 single_tenant 下验证过。多租户是风险最高的地方：探测会拿着某个
租户保存的凭据去访问对方系统，导入会创建登录账号——任何一处串租户都是事故。

覆盖三件事：
1. 探测/导入严格按调用者的租户隔离，A 租户看不到也改不了 B 租户的东西
2. 全局管理员（tenant_id 为 NULL）必须显式指定 tenant_id，且指定后能正确落到该租户
3. Provider 文件按 custom/<tenant_id>/ 存放时能被正确解析（这条早期是 bug）
"""
import json
import os
import uuid

import pytest


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _as_global_admin():
    from database import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET tenant_id = NULL WHERE username = 'admin'")
    conn.commit()
    conn.close()


def _restore_admin_tenant():
    from database import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET tenant_id = 1 WHERE username = 'admin'")
    conn.commit()
    conn.close()


def _set_system_mode(mode: str):
    from sqlalchemy import insert, update
    from db import get_engine
    from metadata import system_settings

    with get_engine().begin() as conn:
        upd = conn.execute(
            update(system_settings)
            .where(system_settings.c.key == "system_mode")
            .values(value=mode)
        )
        if upd.rowcount == 0:
            conn.execute(
                insert(system_settings).values(key="system_mode", value=mode)
            )


def _make_tenant(admin_client, suffix=None):
    suffix = suffix or uuid.uuid4().hex[:8]
    t = admin_client.post("/api/tenants", json={
        "slug": f"t-{suffix}", "name": f"Tenant {suffix}"})
    assert t.status_code == 200, t.text
    return t.json()["id"], suffix


def _make_tenant_admin(admin_client, tenant_id, suffix):
    username = f"adm-{suffix}"
    password = "Pass123!"
    u = admin_client.post("/api/users", json={
        "username": username, "password": password,
        "display_name": f"Admin {suffix}", "role": "admin",
        "tenant_id": tenant_id})
    assert u.status_code == 200, u.text
    return username, password


def _login(app_instance, username, password):
    from fastapi.testclient import TestClient
    c = TestClient(app_instance)
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200 and r.json()["success"] is True, r.text
    return c


def _write_provider_file(tenant_id, warehouses=None, users=None):
    """把一个可探测的 Provider 放到 custom/<tenant_id>/ 下，返回文件名。

    早期 bug：上传按租户建子目录，加载器却只找扁平路径，多租户下必然回退到默认
    Provider。这里刻意只放子目录，用来守住那个修复。
    """
    from routers import erp as erp_router
    custom_dir = os.path.join(erp_router._mcp_dir, "providers", "custom", str(tenant_id))
    os.makedirs(custom_dir, exist_ok=True)
    fname = f"mt_{uuid.uuid4().hex[:8]}.py"
    body = f'''
try:
    from providers.base import BaseProvider
except ImportError:
    from ..base import BaseProvider


class MtProvider(BaseProvider):
    PROVIDER_NAME = "mt_probe"

    def resolve_name(self, text, entity_type="all"): return {{}}
    def query_stock(self, p, show_batches=False): return {{}}
    def stock_in(self, *a, **k): return {{}}
    def stock_out(self, *a, **k): return {{}}
    def search(self, *a, **k): return {{}}
    def get_today_statistics(self): return {{}}

    def list_warehouses(self, tenant_id=None):
        return {{"success": True, "items": {json.dumps(warehouses or [])}}}

    def list_users(self, tenant_id=None):
        return {{"success": True, "items": {json.dumps(users or [])}}}
'''
    with open(os.path.join(custom_dir, fname), "w", encoding="utf-8") as f:
        f.write(body)
    return fname, os.path.join(custom_dir, fname)


def _activate_provider(tenant_id, filename):
    from database import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    pname = f"mt_{uuid.uuid4().hex[:8]}"
    cur.execute(
        """INSERT INTO erp_providers
              (name, provider_name, class_name, filename, config, is_active, tenant_id)
           VALUES (?, ?, ?, ?, ?, 1, ?)""",
        (pname, pname, "MtProvider", filename,
         json.dumps({"api_base_url": "http://127.0.0.1:9", "timeout": 2}), tenant_id))
    conn.commit()
    conn.close()


@pytest.fixture()
def mt_env(admin_client, monkeypatch):
    """多租户环境：切 DEPLOY_MODE、切 external_erp，退出时彻底复原。

    测试库是 session 级共享的，清理必须**精确**：早先这里用全表
    DELETE FROM erp_providers，会连带抹掉别的用例建的数据；建出来的
    tenant / 该 tenant 下的用户与会话也没回收，后续用例看到的租户数就不对了。
    这里按本文件自己造的标记（slug 前缀 t- + external_* 非空）逐项收走。
    """
    monkeypatch.setenv("DEPLOY_MODE", "multi_tenant")
    _set_system_mode("external_erp")
    created_files = []
    from database import get_db_connection
    conn = get_db_connection()
    _c = conn.cursor()
    before = {r[0] for r in _c.execute("SELECT id FROM tenants")}
    # 用户/仓库也要快照：teardown 早先按 external_* IS NOT NULL 全局删，
    # 会连带抹掉其它用例的数据。只删本次新增的行。
    before_users = {r[0] for r in _c.execute("SELECT id FROM users")}
    before_whs = {r[0] for r in _c.execute("SELECT id FROM warehouses")}
    conn.close()
    try:
        yield admin_client, created_files
    finally:
        for p in created_files:
            os.path.exists(p) and os.unlink(p)
        _set_system_mode("self_owned")
        _restore_admin_tenant()
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT id FROM tenants")
            new_tenants = [r[0] for r in cur.fetchall() if r[0] not in before]
            # 文件删了但 custom/<tenant_id>/ 目录会留下（里面还有动态导入生成的
            # __pycache__，按"空目录"判定删不掉）。这些目录会被 _discover() 扫描，
            # 残留 .pyc 可能让后续进程加载到已删除的 Provider。
            # 只删**本次 fixture 建出来的**那几个，按"所有数字目录"删会误伤别人。
            import shutil
            from routers import erp as erp_router
            _base = os.path.join(erp_router._mcp_dir, "providers", "custom")
            for _tid in new_tenants:
                _full = os.path.join(_base, str(_tid))
                if os.path.isdir(_full):
                    shutil.rmtree(_full, ignore_errors=True)
            cur.execute("DELETE FROM erp_providers WHERE provider_name LIKE 'mt_%'")
            # 只删本次新增的用户/仓库，且**先删子表再删父行**——反过来在开启外键约束的
            # 环境下会因悬挂引用直接 teardown 失败。
            cur.execute("SELECT id FROM users")
            new_uids = sorted(
                (r[0] for r in cur.fetchall() if r[0] not in before_users),
                reverse=True,
            )
            for _uid in new_uids:
                cur.execute(
                    "UPDATE users SET created_by = NULL WHERE id = ? AND created_by IS NOT NULL",
                    (_uid,),
                )
            for _uid in new_uids:
                cur.execute("DELETE FROM sessions WHERE user_id = ?", (_uid,))
                cur.execute("DELETE FROM api_keys WHERE user_id = ?", (_uid,))
                cur.execute("DELETE FROM user_warehouses WHERE user_id = ?", (_uid,))
                cur.execute("DELETE FROM users WHERE id = ?", (_uid,))
            cur.execute("SELECT id FROM warehouses")
            for _wid in [r[0] for r in cur.fetchall() if r[0] not in before_whs]:
                cur.execute("DELETE FROM user_warehouses WHERE warehouse_id = ?", (_wid,))
                cur.execute("DELETE FROM mcp_connections WHERE warehouse_id = ?", (_wid,))
                cur.execute("DELETE FROM api_keys WHERE warehouse_id = ?", (_wid,))
                cur.execute("DELETE FROM warehouses WHERE id = ?", (_wid,))
            for tid in new_tenants:
                # 顺序：会话 → api_key → 关联 → 用户 → 仓库 → 租户，避免外键悬挂
                cur.execute("DELETE FROM sessions WHERE user_id IN "
                            "(SELECT id FROM users WHERE tenant_id = ?)", (tid,))
                cur.execute("DELETE FROM api_keys WHERE tenant_id = ?", (tid,))
                cur.execute("DELETE FROM user_warehouses WHERE user_id IN "
                            "(SELECT id FROM users WHERE tenant_id = ?)", (tid,))
                cur.execute("DELETE FROM mcp_connections WHERE tenant_id = ?", (tid,))
                cur.execute("UPDATE users SET created_by = NULL WHERE tenant_id = ?", (tid,))
                cur.execute("DELETE FROM users WHERE tenant_id = ?", (tid,))
                cur.execute("DELETE FROM warehouses WHERE tenant_id = ?", (tid,))
                cur.execute("DELETE FROM erp_providers WHERE tenant_id = ?", (tid,))
                cur.execute("DELETE FROM tenants WHERE id = ?", (tid,))
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 探测：按租户隔离
# ---------------------------------------------------------------------------

class TestProbeTenantIsolation:

    def test_each_tenant_probes_only_its_own_provider(self, mt_env, app_instance):
        """A 租户探测拿到 A 的 Provider 结果，B 租户拿到 B 的——绝不串。"""
        admin_client, files = mt_env
        _as_global_admin()

        ta, sa = _make_tenant(admin_client)
        tb, sb = _make_tenant(admin_client)

        fa, pa = _write_provider_file(ta, warehouses=[{"id": "A-WH", "name": "A仓"}])
        fb, pb = _write_provider_file(tb, warehouses=[{"id": "B-WH", "name": "B仓"}])
        files.extend([pa, pb])
        _activate_provider(ta, fa)
        _activate_provider(tb, fb)

        ua, pwa = _make_tenant_admin(admin_client, ta, sa)
        ub, pwb = _make_tenant_admin(admin_client, tb, sb)

        ca = _login(app_instance, ua, pwa)
        cb = _login(app_instance, ub, pwb)

        ra = ca.get("/api/erp/external/warehouses").json()
        rb = cb.get("/api/erp/external/warehouses").json()

        assert [i["id"] for i in ra["items"]] == ["A-WH"]
        assert [i["id"] for i in rb["items"]] == ["B-WH"], "B 租户拿到了别人的 Provider 结果"

    def test_tenant_cannot_probe_another_tenant_by_passing_tenant_id(
            self, mt_env, app_instance):
        """带上别人的 tenant_id 也不能越权——租户用户的租户由登录态决定。"""
        admin_client, files = mt_env
        _as_global_admin()

        ta, sa = _make_tenant(admin_client)
        tb, sb = _make_tenant(admin_client)
        fa, pa = _write_provider_file(ta, warehouses=[{"id": "A-WH", "name": "A仓"}])
        fb, pb = _write_provider_file(tb, warehouses=[{"id": "B-WH", "name": "B仓"}])
        files.extend([pa, pb])
        # 故意先激活 B 的：加载器按 id 升序取第一条，若租户过滤失效就会返回 B 的
        # Provider。否则这个断言会因为排序恰好命中 A 而"碰巧绿"。
        _activate_provider(tb, fb)
        _activate_provider(ta, fa)

        ua, pwa = _make_tenant_admin(admin_client, ta, sa)
        ca = _login(app_instance, ua, pwa)

        resp = ca.get(f"/api/erp/external/warehouses?tenant_id={tb}").json()
        assert [i["id"] for i in resp["items"]] == ["A-WH"], (
            "显式传别人的 tenant_id 竟然生效了——存在跨租户探测")


class TestGlobalAdminProbe:

    def test_global_admin_must_specify_tenant(self, mt_env):
        admin_client, files = mt_env
        _as_global_admin()
        t, _s = _make_tenant(admin_client)
        f, p = _write_provider_file(t, warehouses=[{"id": "X", "name": "X"}])
        files.append(p)
        _activate_provider(t, f)

        # 不带 tenant_id → 400
        assert admin_client.get("/api/erp/external/warehouses").status_code == 400
        # 带上 → 正常
        ok = admin_client.get(f"/api/erp/external/warehouses?tenant_id={t}")
        assert ok.status_code == 200, ok.text
        assert [i["id"] for i in ok.json()["items"]] == ["X"]


# ---------------------------------------------------------------------------
# 导入：按租户落地，互不影响
# ---------------------------------------------------------------------------

class TestImportTenantIsolation:

    def _users_of(self, tenant_id):
        from database import get_db_connection
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT username, external_user_id FROM users "
                    "WHERE tenant_id = ? AND external_user_id IS NOT NULL", (tenant_id,))
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows

    def test_import_lands_in_callers_tenant_only(self, mt_env, app_instance):
        admin_client, _files = mt_env
        _as_global_admin()
        ta, sa = _make_tenant(admin_client)
        tb, sb = _make_tenant(admin_client)
        ua, pwa = _make_tenant_admin(admin_client, ta, sa)
        ca = _login(app_instance, ua, pwa)

        ext = f"ext-{uuid.uuid4().hex[:6]}"
        r = ca.post("/api/erp/external/import/users", json={
            "default_password": "Init@12345",
            "users": [{"external_user_id": ext, "username": f"imp-{sa}", "role": "view"}],
        })
        assert r.status_code == 200, r.text
        assert r.json()["created"] == 1

        assert any(u["external_user_id"] == ext for u in self._users_of(ta))
        assert self._users_of(tb) == [], "导入落到了别的租户"

    def test_same_external_id_allowed_in_different_tenants(self, mt_env, app_instance):
        """唯一约束是 (tenant_id, external_user_id) 复合的，不同租户可以有同一个外部账号。"""
        admin_client, _files = mt_env
        _as_global_admin()
        ta, sa = _make_tenant(admin_client)
        tb, sb = _make_tenant(admin_client)

        shared_ext = f"ext-shared-{uuid.uuid4().hex[:6]}"
        for tid, sfx in ((ta, sa), (tb, sb)):
            r = admin_client.post("/api/erp/external/import/users", json={
                "default_password": "Init@12345",
                "tenant_id": tid,
                "users": [{"external_user_id": shared_ext,
                           "username": f"imp-{sfx}", "role": "view"}],
            })
            assert r.status_code == 200, r.text
            assert r.json()["created"] == 1, r.text

        assert any(u["external_user_id"] == shared_ext for u in self._users_of(ta))
        assert any(u["external_user_id"] == shared_ext for u in self._users_of(tb))

    def test_global_admin_import_requires_tenant(self, mt_env):
        admin_client, _files = mt_env
        _as_global_admin()
        r = admin_client.post("/api/erp/external/import/users", json={
            "default_password": "Init@12345",
            "users": [{"external_user_id": "e1", "username": "u1"}],
        })
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# Provider 文件按租户子目录存放（早期 bug 的回归守卫）
# ---------------------------------------------------------------------------

class TestTenantSubdirResolution:

    def test_provider_in_tenant_subdir_is_found(self, mt_env, app_instance):
        """文件只放 custom/<tenant_id>/，不放扁平路径——必须能解析到。"""
        admin_client, files = mt_env
        _as_global_admin()
        t, s = _make_tenant(admin_client)
        f, p = _write_provider_file(t, users=[{"id": "u1", "name": "zhangsan"}])
        files.append(p)
        _activate_provider(t, f)

        u, pw = _make_tenant_admin(admin_client, t, s)
        c = _login(app_instance, u, pw)

        resp = c.get("/api/erp/external/users")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True, "租户子目录下的 Provider 没被找到（早期 bug 回归）"
        assert [i["id"] for i in body["items"]] == ["u1"]


# ---------------------------------------------------------------------------
# 一次调用导入多个租户（全局管理员）
# ---------------------------------------------------------------------------

class TestMultiTenantImportInOneCall:
    """全局管理员可在单次调用里把对方不同组织的账号分别导进我方不同租户。

    此前顶层只有一个 tenant_id，跨租户必须分多次调用；租户管理员则一律按登录态，
    显式指定别的租户要 403（与人脸接口同语义：显式拒绝比静默忽略更早暴露问题）。
    """

    @staticmethod
    def _users_of(tid):
        from database import get_db_connection
        c = get_db_connection(); cur = c.cursor()
        cur.execute("SELECT username FROM users WHERE tenant_id=? "
                    "AND external_user_id IS NOT NULL", (tid,))
        r = sorted(x[0] for x in cur.fetchall()); c.close()
        return r

    def test_global_admin_imports_into_multiple_tenants(self, mt_env, app_instance):
        admin_client, _files = mt_env
        _as_global_admin()
        ta, sa = _make_tenant(admin_client)
        tb, sb = _make_tenant(admin_client)
        r = admin_client.post("/api/erp/external/import/users", json={
            "default_password": "Init@12345",
            "users": [
                {"external_user_id": f"e-{sa}", "username": f"ua-{sa}", "tenant_id": ta},
                {"external_user_id": f"e-{sb}", "username": f"ub-{sb}", "tenant_id": tb},
            ],
        })
        assert r.status_code == 200, r.text
        assert r.json()["created"] == 2
        assert self._users_of(ta) == [f"ua-{sa}"]
        assert self._users_of(tb) == [f"ub-{sb}"]

    def test_tenant_admin_cannot_target_another_tenant(self, mt_env, app_instance):
        admin_client, _files = mt_env
        _as_global_admin()
        other, _ = _make_tenant(admin_client)
        _restore_admin_tenant()          # 变回租户 1 的管理员
        r = admin_client.post("/api/erp/external/import/users", json={
            "default_password": "Init@12345",
            "users": [{"external_user_id": "e-x", "username": "ux", "tenant_id": other}],
        })
        assert r.status_code == 403, r.text

    def test_global_admin_must_specify_tenant_somewhere(self, mt_env, app_instance):
        admin_client, _files = mt_env
        _as_global_admin()
        r = admin_client.post("/api/erp/external/import/users", json={
            "default_password": "Init@12345",
            "users": [{"external_user_id": "e-y", "username": "uy"}],
        })
        assert r.status_code == 400, r.text

    def test_batch_tenant_id_rejected_even_when_every_item_overrides(
            self, mt_env, app_instance):
        """批级 tenant_id 非法时必须 403，哪怕每一条都自带合法的 tenant_id。

        _tenant_of 里 `want = item.tenant_id or request.tenant_id`——只要每条都写了
        自己的 tenant_id，批级那个越权值就永远参与不到比较，请求里明明指着别人的
        租户却返回 200。落点确实还在自己租户（没有越权写入），但接口默默接受了一个
        本该拒绝的字段，调用方会以为自己真导进了那个租户。
        """
        admin_client, _files = mt_env
        _as_global_admin()
        other, _ = _make_tenant(admin_client)
        _restore_admin_tenant()          # 变回租户 1 的管理员
        r = admin_client.post("/api/erp/external/import/users", json={
            "default_password": "Init@12345",
            "tenant_id": other,                     # ← 越权：别人的租户
            "users": [{"external_user_id": "e-z", "username": "uz",
                       "tenant_id": 1}],            # ← 每条都自带合法值，掩盖了上面那个
        })
        assert r.status_code == 403, r.text
