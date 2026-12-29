"""Shared FastAPI dependencies extracted from ``app.py``.

Phase 1 of the ``app.py`` split (task #5). This module owns the cross-cutting
primitives that any router needs:

  * ``get_db``  — sqlite-compatible connection context manager
  * ``Role`` / ``Resource`` / ``Action`` — permission enums
  * ``CurrentUser`` — request-scoped user descriptor
  * ``get_current_user`` — auth dependency
  * ``require_permission`` — permission dependency factory
  * ``load_or_404`` — common 404/403 helper

These were defined in ``app.py`` before; the bodies below are copied
verbatim (no logic changes) so that the snapshot in
``tests/fixtures/route_inventory.json`` remains byte-for-byte identical.
"""
import logging
import os
from contextlib import contextmanager
from datetime import tzinfo
from enum import Enum, IntEnum
from typing import List, Optional

from fastapi import Depends, HTTPException, Query, Request
from sqlalchemy import and_, false, or_, select, update

from database import (
    get_db_connection,
    hash_api_key,
    get_deploy_mode,
)
from db import get_engine
from metadata import (
    api_keys as _t_api_keys,
    contacts as _t_contacts,
    sessions as _t_sessions,
    tenants as _t_tenants,
    user_warehouses as _t_user_warehouses,
    users as _t_users,
    warehouses as _t_warehouses,
)
from models import RoleName
from time_utils import format_utc_iso, parse_utc_naive, resolve_timezone, utc_now


def get_request_timezone(
    request: Request,
    tz: Optional[str] = Query(None, description="IANA 时区名（如 Asia/Shanghai）"),
) -> tzinfo:
    """Resolve business timezone for a request: query ``tz`` > ``X-Timezone`` > env > UTC."""
    return resolve_timezone(tz, request.headers.get("X-Timezone"))


# Module-level constants used by audit_log. Mirror the values previously
# defined in app.py so callsites see identical behavior.
ENABLE_AUDIT_LOG = os.environ.get('ENABLE_AUDIT_LOG', 'true').lower() == 'true'
logger = logging.getLogger('warehouse')


# ============ DB connection context manager ============

@contextmanager
def get_db():
    conn = get_db_connection()
    try:
        yield conn
    finally:
        conn.close()


# ============ Role level mapping ============

# 权限级别映射（数字越大权限越高）。RoleName members are str subclasses
# so dict lookups keyed by RoleName also accept their raw ``.value`` —
# RoleName.ADMIN look up the same level.
ROLE_LEVELS = {
    RoleName.VIEW: 1,
    RoleName.OPERATE: 2,
    RoleName.ADMIN: 3,
}


class Role(IntEnum):
    """Numeric role *level* ordering. Higher = more privileged.

    This is distinct from ``RoleName`` (the wire-format string enum). Use
    ``Role`` only for comparisons inside ``require_permission``.
    """
    VIEW = 1
    OPERATE = 2
    ADMIN = 3

    @classmethod
    def from_str(cls, s: str) -> "Role":
        # ``s`` may be a raw string or a ``RoleName`` member (which is also
        # a str). ``.lower()`` works for both.
        return {"view": cls.VIEW, "operate": cls.OPERATE, "admin": cls.ADMIN}[s.lower()]


class Resource(str, Enum):
    """Resource categories used by require_permission()."""
    CONTACTS = "contacts"
    USERS = "users"
    MATERIALS = "materials"
    INVENTORY = "inventory"
    WAREHOUSES = "warehouses"
    TENANTS = "tenants"
    API_KEYS = "api_keys"
    MCP = "mcp"
    ERP = "erp"
    FACE = "face"
    SYSTEM = "system"
    DASHBOARD = "dashboard"
    SEARCH = "search"
    AUTH = "auth"


class Action(str, Enum):
    """Actions that can be performed on a Resource."""
    READ = "read"        # → Role.VIEW
    WRITE = "write"      # → Role.OPERATE
    ADMIN = "admin"      # → Role.ADMIN


_ACTION_TO_ROLE: "dict[Action, Role]" = {
    Action.READ: Role.VIEW,
    Action.WRITE: Role.OPERATE,
    Action.ADMIN: Role.ADMIN,
}


class CurrentUser:
    """当前用户信息"""
    def __init__(self, user_id: int = None, username: str = None,
                 display_name: str = None, role: str = RoleName.VIEW.value,
                 is_guest: bool = True, source: str = 'guest',
                 warehouse_id: int = None,
                 tenant_id: int = 1,
                 api_key_id: int = None):
        self.id = user_id
        self.username = username
        self.display_name = display_name
        self.role = role
        self.is_guest = is_guest
        self.source = source  # 'session' | 'api_key' | 'guest'
        self.warehouse_id = warehouse_id  # 从API key自动绑定的仓库
        self.tenant_id = tenant_id  # 所属租户ID
        self.api_key_id = api_key_id  # 唯一 API key ID（用于 MCP 连接级隔离）

    def has_permission(self, min_role: str) -> bool:
        """检查是否有最低权限"""
        return ROLE_LEVELS.get(self.role, 0) >= ROLE_LEVELS.get(min_role, 0)

    def get_operator_name(self) -> str:
        """获取操作人名称"""
        if self.display_name:
            return self.display_name
        if self.username:
            return self.username
        return "访客"

    def get_authorized_warehouses(self, conn) -> List[int]:
        """获取用户授权的仓库ID列表。全局 admin 可访问所有仓库，租户 admin 仅本租户。

        Phase 2b: read via SQLAlchemy Core. ``conn`` retained for signature
        compatibility but unused.
        """
        # API key 携带仓库绑定即作为唯一授权仓库（与 can_access_warehouse 保持一致）
        if self.source == 'api_key' and self.warehouse_id is not None:
            return [self.warehouse_id]
        with get_engine().connect() as sa_conn:
            if self.role == RoleName.ADMIN:
                if self.tenant_id is None:
                    stmt = select(_t_warehouses.c.id).where(_t_warehouses.c.is_disabled == 0)
                else:
                    stmt = select(_t_warehouses.c.id).where(
                        and_(
                            _t_warehouses.c.tenant_id == self.tenant_id,
                            _t_warehouses.c.is_disabled == 0,
                        )
                    )
                return [r.id for r in sa_conn.execute(stmt).fetchall()]
            stmt = select(_t_user_warehouses.c.warehouse_id).where(
                _t_user_warehouses.c.user_id == self.id
            )
            return [r.warehouse_id for r in sa_conn.execute(stmt).fetchall()]

    def can_access_warehouse(self, conn, warehouse_id: int) -> bool:
        """检查用户是否有权访问指定仓库。全局 admin 可访问任意仓库，租户 admin 仅本租户。

        Phase 2b: read via SQLAlchemy Core. ``conn`` retained for signature
        compatibility but unused.
        """
        if self.role == RoleName.ADMIN:
            if self.tenant_id is None:
                return True
            stmt = select(_t_warehouses.c.id).where(
                and_(
                    _t_warehouses.c.id == warehouse_id,
                    _t_warehouses.c.tenant_id == self.tenant_id,
                )
            ).limit(1)
            with get_engine().connect() as sa_conn:
                return sa_conn.execute(stmt).first() is not None
        # API key 携带仓库绑定即作为授权依据（MCP/Agent 场景）
        if self.source == 'api_key' and self.warehouse_id is not None:
            return self.warehouse_id == warehouse_id
        stmt = select(_t_user_warehouses.c.id).where(
            and_(
                _t_user_warehouses.c.user_id == self.id,
                _t_user_warehouses.c.warehouse_id == warehouse_id,
            )
        ).limit(1)
        with get_engine().connect() as sa_conn:
            return sa_conn.execute(stmt).first() is not None


async def get_current_user(request: Request) -> CurrentUser:
    """
    获取当前用户（认证中间件）
    优先级：X-API-Key > session_token Cookie > 访客
    """
    # 1. 检查 X-API-Key Header — Phase 3e: SA Core single short txn
    api_key = request.headers.get('X-API-Key')
    if api_key:
        key_hash = hash_api_key(api_key)
        ak_select = select(
            _t_api_keys.c.id,
            _t_api_keys.c.name,
            _t_api_keys.c.role,
            _t_api_keys.c.user_id,
            _t_api_keys.c.warehouse_id,
            _t_api_keys.c.tenant_id,
            _t_users.c.username,
            _t_users.c.display_name,
        ).select_from(
            _t_api_keys.outerjoin(_t_users, _t_api_keys.c.user_id == _t_users.c.id)
                       .outerjoin(_t_tenants, _t_api_keys.c.tenant_id == _t_tenants.c.id)
        ).where(
            and_(
                _t_api_keys.c.key_hash == key_hash,
                _t_api_keys.c.is_disabled == 0,
                or_(_t_api_keys.c.tenant_id.is_(None), _t_tenants.c.is_active == 1),
            )
        )
        with get_engine().begin() as sa_conn:
            key_row = sa_conn.execute(ak_select).first()
            if key_row:
                sa_conn.execute(
                    update(_t_api_keys)
                    .where(_t_api_keys.c.id == key_row.id)
                    .values(last_used_at=utc_now())
                )

        if key_row:
            display_name = key_row.display_name or key_row.username or key_row.name
            return CurrentUser(
                user_id=key_row.user_id,
                username=key_row.username or key_row.name,
                display_name=display_name,
                role=key_row.role,
                is_guest=False,
                source='api_key',
                warehouse_id=key_row.warehouse_id,
                tenant_id=key_row.tenant_id,
                api_key_id=key_row.id,
            )

    # 2. 检查 session_token Cookie
    # Phase 2b: read via SQLAlchemy Core (pure SELECT).
    session_token = request.cookies.get('session_token')
    if session_token:
        stmt = select(
            _t_sessions.c.user_id,
            _t_sessions.c.expires_at,
            _t_users.c.username,
            _t_users.c.display_name,
            _t_users.c.role,
            _t_users.c.tenant_id,
        ).select_from(
            _t_sessions.join(_t_users, _t_sessions.c.user_id == _t_users.c.id)
                       .outerjoin(_t_tenants, _t_users.c.tenant_id == _t_tenants.c.id)
        ).where(
            and_(
                _t_sessions.c.token == session_token,
                _t_users.c.is_disabled == 0,
                _t_sessions.c.revoked_at.is_(None),
                or_(_t_users.c.tenant_id.is_(None), _t_tenants.c.is_active == 1),
            )
        )
        with get_engine().connect() as sa_conn:
            session_row = sa_conn.execute(stmt).first()

        if session_row:
            # 检查是否过期 — SA returns DateTime as datetime or string depending on dialect
            expires_at = parse_utc_naive(session_row.expires_at)
            if expires_at is not None and expires_at > utc_now():
                return CurrentUser(
                    user_id=session_row.user_id,
                    username=session_row.username,
                    display_name=session_row.display_name,
                    role=session_row.role,
                    is_guest=False,
                    source='session',
                    tenant_id=session_row.tenant_id if session_row.tenant_id is not None else None
                )

    # 3. 访客模式
    if get_deploy_mode() == 'multi_tenant':
        return CurrentUser(tenant_id=None)  # 多租户下访客无 tenant_id
    return CurrentUser(tenant_id=1)


def require_permission(resource: Resource, action: Action):
    """Dependency factory keyed by (resource, action).

    Produces byte-for-byte identical 401/403 responses to ``require_auth``
    (same Chinese error strings, same status codes), so existing tests
    continue to pass when an endpoint is migrated.

    The returned dependency is tagged with ``__perm_marker__`` so the
    boot-time route audit can recognise routes that use the new machinery.
    """
    if action not in _ACTION_TO_ROLE:
        raise ValueError(f"Unknown action: {action}")
    min_role = _ACTION_TO_ROLE[action]

    async def _dep(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        # Match require_auth() exactly: reject guests with 401 first.
        if current_user.is_guest:
            raise HTTPException(status_code=401, detail="请先登录")
        try:
            user_role = Role.from_str(current_user.role)
        except (KeyError, AttributeError):
            raise HTTPException(status_code=403, detail="权限不足")
        if user_role < min_role:
            raise HTTPException(status_code=403, detail="权限不足")
        return current_user

    _dep.__perm_marker__ = True
    _dep.__resource__ = resource
    _dep.__action__ = action
    return _dep


# ============ R1: load_or_404 helper ============

def load_or_404(
    sa_conn,
    table,
    id_value,
    *,
    not_found: str,
    id_column=None,
    columns=None,
    tenant_id=None,
    tenant_column=None,
    forbidden: Optional[str] = None,
):
    """Fetch a single row by id with consistent 404 / 403 semantics.

    Centralizes the repeated pattern across CRUD routes:

        row = sa_conn.execute(select(...).where(id == X)).first()
        if not row: raise HTTPException(404, "...不存在")
        if current_user.tenant_id is not None and row.tenant_id != current_user.tenant_id:
            raise HTTPException(403, "...")

    Parameters
    ----------
    sa_conn : sqlalchemy.engine.Connection
        An already-open connection (from ``get_engine().connect()`` or
        ``.begin()``). The helper does not manage connection lifecycle.
    table : sqlalchemy.Table
        The table to query.
    id_value :
        The id value to match.
    not_found : str
        Detail string for the 404 ``HTTPException``.
    id_column : sqlalchemy.Column, optional
        Column to match ``id_value`` against. Defaults to ``table.c.id``.
    columns : list[Column], optional
        Specific columns to select. When ``None`` the whole row is selected
        (``select(table)``), preserving the all-columns behaviour of the
        original sites.
    tenant_id :
        When not ``None``, the returned row's ``tenant_column`` value must
        equal this. Pass the caller's ``current_user.tenant_id`` (or a
        resolved ``tid``) — when the caller is a global admin with no
        tenant scope, pass ``None`` to skip the check.
    tenant_column : sqlalchemy.Column, optional
        Column used for the tenant comparison. Defaults to
        ``table.c.tenant_id`` when ``tenant_id`` is provided.
    forbidden : str, optional
        Detail string for the 403 ``HTTPException``. Required when
        ``tenant_id`` is provided.

    Returns
    -------
    sqlalchemy Row
        The fetched row (whatever was selected).

    Raises
    ------
    HTTPException
        404 if no row matches; 403 if the tenant check fails.
    """
    if id_column is None:
        id_column = table.c.id
    if columns is None:
        stmt = select(table).where(id_column == id_value)
    else:
        stmt = select(*columns).where(id_column == id_value)
    row = sa_conn.execute(stmt).first()
    if not row:
        raise HTTPException(status_code=404, detail=not_found)
    if tenant_id is not None:
        if forbidden is None:
            raise RuntimeError("load_or_404: 'forbidden' is required when tenant_id is provided")
        col = tenant_column if tenant_column is not None else table.c.tenant_id
        # Resolve the tenant value from the row by column name. Works for
        # both Row (attribute) and dict-mapping access.
        col_name = col.name if hasattr(col, 'name') else str(col)
        try:
            row_tenant = getattr(row, col_name)
        except AttributeError:
            row_tenant = row._mapping.get(col_name)
        if row_tenant != tenant_id:
            raise HTTPException(status_code=403, detail=forbidden)
    return row


# ============ Shared scope / audit / warehouse-access helpers ============
# Phase 2 prep (task #6): these were defined in app.py and are needed by
# routers/erp.py (and the future routers/* modules). Bodies are byte-for-byte
# copied — no behavior change.


def build_scope_predicates(table, tenant_id, warehouse_id=None) -> list:
    """Return a list of SA Core boolean predicates that scope a query
    by tenant_id and (optionally) warehouse_id. Mirrors the semantics
    of build_scope_filter but returns ColumnElements instead of a
    SQL fragment string.

    Behavior parity with build_scope_filter:
      - tenant_id is None -> no tenant filter (global admin)
      - tenant_id is int  -> add table.c.tenant_id == tenant_id
      - warehouse_id is None -> no warehouse filter
      - warehouse_id is int  -> add table.c.warehouse_id == warehouse_id
    """
    preds = []
    if tenant_id is not None:
        preds.append(table.c.tenant_id == tenant_id)
    if warehouse_id is not None:
        preds.append(table.c.warehouse_id == warehouse_id)
    return preds


def build_authorized_scope_predicates(table, current_user: CurrentUser, warehouse_id=None) -> list:
    """Tenant + warehouse predicates that respect per-user warehouse grants.

    ``build_scope_predicates`` intentionally models tenant/global-admin scope.
    For non-admin users, a missing ``warehouse_id`` must not mean "all tenant
    warehouses"; it means "all explicitly authorized warehouses", which may be
    empty for a newly-created user.
    """
    preds = build_scope_predicates(table, current_user.tenant_id, warehouse_id)
    if (
        warehouse_id is None
        and current_user.role != RoleName.ADMIN
        and hasattr(table.c, "warehouse_id")
    ):
        warehouse_ids = current_user.get_authorized_warehouses(None)
        preds.append(table.c.warehouse_id.in_(warehouse_ids) if warehouse_ids else false())
    return preds


def resolve_authorized_warehouse_ids(current_user: CurrentUser, warehouse_id=None):
    """``build_authorized_scope_predicates`` 的集合形式，给非 SQL 的过滤用。

    模糊匹配走的是进程内索引而不是 SQL，没法复用上面的谓词。以前它只按
    tenant 过滤，于是同一个调用者在 /api/fuzzy-match 能匹配出物料、拿着
    entity_id 回查 /api/materials/product-stats 却 404 —— 两个端点对同一个
    物料给出相反答案（现场表现为"编码查不到"，见 2026-08-14 排查）。
    附带地，无任何仓库授权的调用者仍可借模糊匹配枚举物料名与 SKU。

    返回 ``None`` 表示不限仓库（全局/租户 admin）；返回集合表示只允许这些
    仓库；返回空集表示一个都不允许（对应谓词里的 ``false()``）。
    """
    if warehouse_id is not None:
        return {warehouse_id}
    if current_user.role == RoleName.ADMIN:
        return None
    return set(current_user.get_authorized_warehouses(None))


def audit_log(action: str, user_id: int = None, username: str = None, details: dict = None):
    """记录审计日志"""
    if not ENABLE_AUDIT_LOG:
        return
    log_data = {
        "action": action,
        "user_id": user_id,
        "username": username,
        "timestamp": format_utc_iso(utc_now()),
        "details": details or {}
    }
    logger.info(f"AUDIT: {action} | user={username}({user_id}) | {details}")


def _warehouse_forbidden_detail(current_user: CurrentUser) -> str:
    """403 文案：把「Key 没绑仓库」和「Key 绑了别的仓库」区分开。

    未绑仓库的非 admin API Key 走 can_access_warehouse 的兜底分支（按
    key.user_id 查 user_warehouses），创建它的管理员在该表通常没有行，于是
    任何仓库都判 false。旧文案「无权访问该仓库」会把人引向查仓库 ID / 租户，
    而真正的原因是这枚 Key 从来没有仓库绑定。
    """
    if (
        current_user.source == 'api_key'
        and current_user.role != RoleName.ADMIN
        and current_user.warehouse_id is None
    ):
        return ('该 API Key 未绑定仓库，无法访问任何仓库数据；'
                '请在「系统设置 → 用户与密钥」为它指定仓库'
                '（PATCH /api/api-keys/{id} {"warehouse_id": N}）')
    return '无权访问该仓库'


def resolve_warehouse_id(current_user: CurrentUser, warehouse_id: Optional[int] = None) -> Optional[int]:
    """
    解析仓库ID：
    - 如果请求指定了 warehouse_id，使用它
    - 如果用户通过 API key 绑定了仓库，使用 API key 的仓库
    - 否则返回 None（全局视图）
    """
    if warehouse_id is not None:
        # 校验仓库存在、租户归属，以及非 admin 的显式仓库授权。
        if current_user.tenant_id is not None:
            stmt = select(_t_warehouses.c.tenant_id).where(_t_warehouses.c.id == warehouse_id)
            with get_engine().connect() as sa_conn:
                wh = sa_conn.execute(stmt).first()
            if not wh:
                raise HTTPException(status_code=404, detail='仓库不存在')
            if wh.tenant_id != current_user.tenant_id:
                raise HTTPException(status_code=403, detail='无权访问该仓库')
        if current_user.role != RoleName.ADMIN and not current_user.can_access_warehouse(None, warehouse_id):
            raise HTTPException(status_code=403, detail=_warehouse_forbidden_detail(current_user))
        return warehouse_id
    if current_user.warehouse_id is not None:
        return current_user.warehouse_id
    return None


def check_warehouse_access(conn, current_user: CurrentUser, warehouse_id: int):
    """检查用户是否有权访问指定仓库，无权限则抛出403"""
    if current_user.role == RoleName.ADMIN and current_user.tenant_id is None:
        return
    if not current_user.can_access_warehouse(conn, warehouse_id):
        raise HTTPException(status_code=403, detail=_warehouse_forbidden_detail(current_user))


def assert_row_in_scope(
    row,
    current_user: 'CurrentUser',
    *,
    forbidden: str = "无权访问该资源",
    tenant_key: str = "tenant_id",
):
    """Row-ownership assertion companion to ``build_scope_predicates``.

    For tenant-scoped users (current_user.tenant_id is not None) the row's
    ``tenant_key`` value must match. Global admins (tenant_id is None) pass
    through unconditionally — mirroring the list-predicate semantics.

    Accepts either a SQLAlchemy ``Row`` (attribute access) or a mapping
    (dict-style). Raises HTTPException(403) on mismatch.
    """
    if current_user.tenant_id is None:
        return
    # Resolve the row's tenant value via either attribute or mapping access.
    try:
        row_tenant = row[tenant_key]  # mapping / Row mapping access
    except (KeyError, TypeError):
        row_tenant = getattr(row, tenant_key, None)
    if row_tenant != current_user.tenant_id:
        raise HTTPException(status_code=403, detail=forbidden)


def infer_single_writable_warehouse_id(current_user: CurrentUser) -> Optional[int]:
    """写操作未指定仓库时，若当前用户只有一个可写仓库则自动使用它。

    Phase 2c: SA Core read.
    """
    if current_user.tenant_id is None:
        return None
    if current_user.role == RoleName.ADMIN:
        stmt = select(_t_warehouses.c.id).where(
            and_(
                _t_warehouses.c.tenant_id == current_user.tenant_id,
                _t_warehouses.c.is_disabled == 0,
            )
        )
    else:
        stmt = select(_t_warehouses.c.id).select_from(
            _t_user_warehouses.join(_t_warehouses, _t_user_warehouses.c.warehouse_id == _t_warehouses.c.id)
        ).where(
            and_(
                _t_user_warehouses.c.user_id == current_user.id,
                _t_warehouses.c.tenant_id == current_user.tenant_id,
                _t_warehouses.c.is_disabled == 0,
            )
        )
    with get_engine().connect() as sa_conn:
        rows = sa_conn.execute(stmt).fetchall()
    return rows[0].id if len(rows) == 1 else None


def ensure_contact_tenant(cursor, current_user: CurrentUser, contact_id: Optional[int],
                           target_tenant_id: Optional[int] = None):
    """确认 contact_id 属于当前租户（写操作场景）。

    contact_id 为 None 时直接通过。租户用户只能引用本租户联系方；
    全局 admin 必须显式提供 target_tenant_id（写入目标租户），并校验联系方属于该租户。
    不匹配抛 400，避免跨租户写入引用。
    """
    if contact_id is None:
        return
    # Phase 2c: SA Core read. ``cursor`` retained for signature compatibility but unused.
    stmt = select(_t_contacts.c.tenant_id).where(_t_contacts.c.id == contact_id)
    with get_engine().connect() as sa_conn:
        row = sa_conn.execute(stmt).first()
    if not row:
        raise HTTPException(status_code=400, detail=f"联系方 {contact_id} 不存在")
    expected_tenant = current_user.tenant_id if current_user.tenant_id is not None else target_tenant_id
    if expected_tenant is None:
        raise HTTPException(status_code=400, detail="无法确定联系方所属租户")
    if row.tenant_id != expected_tenant:
        raise HTTPException(status_code=403, detail=f"联系方 {contact_id} 不属于当前租户")


def require_warehouse_id(current_user: CurrentUser, warehouse_id: Optional[int] = None) -> int:
    """写操作：必须指定仓库ID（从请求或API key获取）"""
    wh_id = resolve_warehouse_id(current_user, warehouse_id)
    if wh_id is None:
        wh_id = infer_single_writable_warehouse_id(current_user)
    if wh_id is None:
        raise HTTPException(status_code=400, detail="写操作必须指定仓库 (warehouse_id)")
    return wh_id


def resolve_tenant_id_for_write(current_user: CurrentUser, warehouse_id: Optional[int] = None) -> int:
    """Resolve the tenant that should own a write record.

    Tenant users always write to their own tenant. Global admins must specify
    a warehouse — the record is owned by that warehouse's tenant. Falling back
    to a default tenant silently is unsafe (it lets a global admin's writes
    land in the default tenant by accident) so we now reject it with HTTP 400.
    """
    if current_user.tenant_id is not None:
        return current_user.tenant_id
    if warehouse_id is None:
        raise HTTPException(
            status_code=400,
            detail="全局管理员写操作必须指定 warehouse_id（无法推导目标租户）"
        )
    # Phase 2c: SA Core read.
    stmt = select(_t_warehouses.c.tenant_id).where(_t_warehouses.c.id == warehouse_id)
    with get_engine().connect() as sa_conn:
        row = sa_conn.execute(stmt).first()
    if not row or row.tenant_id is None:
        raise HTTPException(
            status_code=400,
            detail=f"warehouse_id={warehouse_id} 无效或未关联租户"
        )
    return row.tenant_id


# ============ MCP process manager dependency ============

def get_mcp_manager(request: Request):
    """Return the singleton ``MCPProcessManager`` attached to ``app.state``.

    Uses a lazy-init fallback so that FastAPI ``TestClient`` (which by default
    does not trigger ``@app.on_event("startup")``) still gets a usable manager.
    In production the startup hook in ``app.py`` instantiates the manager
    first, so this fallback is a no-op there.
    """
    state = request.app.state
    mgr = getattr(state, "mcp_manager", None)
    if mgr is None:
        # Local import keeps deps.py free of subprocess imports at module load.
        from mcp_manager import MCPProcessManager
        mgr = MCPProcessManager()
        state.mcp_manager = mgr
    return mgr
