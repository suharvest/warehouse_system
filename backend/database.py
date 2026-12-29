import logging
import sqlite3
import os
import hashlib
import secrets
from datetime import datetime, timedelta, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo
import random

from time_utils import local_today_str, resolve_timezone, utc_now

from models import RecordType, RoleName

logger = logging.getLogger('warehouse')

# 尝试导入bcrypt（生产环境使用）
try:
    import bcrypt
    BCRYPT_AVAILABLE = True
except ImportError:
    BCRYPT_AVAILABLE = False

# ============================================
# 出入库原因分类常量
# ============================================
REASON_CATEGORIES = {
    'in': ['purchase', 'return', 'refund', 'produce', 'transfer_in', 'other_in'],
    'out': ['sell', 'lend', 'consume', 'loss', 'transfer_out', 'other_out'],
}

REASON_CATEGORY_LABELS = {
    'purchase': '采购入库', 'return': '借还', 'refund': '退货入库',
    'produce': '生产入库', 'transfer_in': '调拨入库', 'other_in': '其他',
    'sell': '出售', 'lend': '借出', 'consume': '领用/消耗',
    'loss': '损耗/损失', 'transfer_out': '调拨出库', 'other_out': '其他',
}

# 历史数据迁移映射：旧 reason 文本 → 新 reason_category
REASON_MIGRATION_MAP = {
    '采购入库': 'purchase', '退货入库': 'refund',
    '生产完工入库': 'produce', '生产入库': 'produce',
    '调拨入库': 'transfer_in', '借还': 'return',
    '销售出库': 'sell', '借出': 'lend',
    '领用': 'consume', '消耗': 'consume',
    '研发领用': 'consume', '生产领料': 'consume',
    '损耗': 'loss', '调拨出库': 'transfer_out',
    '返修出库': 'other_out',
}

# ============================================
# 环境变量配置
# ============================================
# 数据库路径
# 默认锚定到项目根（backend/ 的上一级），避免因启动时 cwd 不同而出现重复的 warehouse.db
_DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'warehouse.db')
DATABASE_PATH = os.environ.get('DATABASE_PATH', _DEFAULT_DB_PATH)
# 是否启用bcrypt密码哈希（默认true，需要bcrypt可用）
BCRYPT_ENABLED = os.environ.get('BCRYPT_ENABLED', 'true').lower() == 'true' and BCRYPT_AVAILABLE
# 是否启用SQLite生产优化（WAL模式、外键约束等）
SQLITE_PRODUCTION_MODE = os.environ.get('SQLITE_PRODUCTION_MODE', 'false').lower() == 'true'


def _is_sqlite() -> bool:
    """是否使用 SQLite 引擎（基于 DATABASE_URL）。"""
    url = os.environ.get('DATABASE_URL', '')
    if url:
        return url.startswith('sqlite')
    # 默认走 sqlite (DATABASE_PATH)
    return True


def _resolve_sqlite_connect_args():
    """Resolve sqlite3.connect(*args, **kwargs) using SQLAlchemy's exact SQLite dialect logic.

    Ensures raw sqlite3 connections target the exact same database and URI options as
    ``backend.db.get_engine()`` — including ``sqlite://`` (:memory:) and URI query params.
    """
    url = os.environ.get('DATABASE_URL', '')
    if url and url.startswith('sqlite'):
        from sqlalchemy.dialects import sqlite as sa_sqlite
        from sqlalchemy.engine.url import make_url
        cargs, ckwargs = sa_sqlite.dialect().create_connect_args(make_url(url))
        return cargs, ckwargs
    return (os.environ.get('DATABASE_PATH', DATABASE_PATH),), {}


def _resolve_sqlite_path() -> str:
    """Return the resolved SQLite path string (or ':memory:') matching ``backend.db``."""
    cargs, _ = _resolve_sqlite_connect_args()
    return str(cargs[0]) if cargs else ':memory:'


def get_db_connection():
    """获取数据库连接。

    SQLite 路径：返回 sqlite3.Connection（保持向后兼容，row_factory=Row）。
    其他方言（MySQL）：返回一个 sqlite3-API-shaped shim，包装 SQLAlchemy Connection，
    自动把 ``?`` 占位符翻译成 ``%s`` / ``:p0`` 等当前驱动支持的形式。

    这是从 raw sqlite3 -> SQLAlchemy Core 渐进迁移的"软桥"。新代码请直接走
    ``backend.db.get_engine()``。
    """
    if _is_sqlite():
        cargs, ckwargs = _resolve_sqlite_connect_args()
        conn = sqlite3.connect(*cargs, **ckwargs)
        conn.row_factory = sqlite3.Row

        # 生产模式下启用优化配置
        if SQLITE_PRODUCTION_MODE:
            cursor = conn.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')       # 更好的并发性能
            cursor.execute('PRAGMA foreign_keys=ON')        # 启用外键约束
            cursor.execute('PRAGMA synchronous=NORMAL')     # 平衡安全与性能
            cursor.execute('PRAGMA cache_size=-64000')      # 64MB缓存

        return conn

    # MySQL / 其他方言 → 走 shim
    from db import get_engine
    return _SAConnectionShim(get_engine())


class _RowShim(dict):
    """模拟 sqlite3.Row：既能 ``row['col']`` 也能 ``row[0]`` 访问。"""

    def __init__(self, mapping, columns):
        super().__init__(mapping)
        self._columns = columns

    def __getitem__(self, key):
        if isinstance(key, int):
            return self.get(self._columns[key])
        return super().__getitem__(key)

    @property
    def keys_list(self):
        return list(self._columns)


class _CursorShim:
    """模拟 sqlite3.Cursor，包一个 SQLAlchemy Connection。

    支持：
    - ``execute(sql, params=())``：把 ``?`` 翻译成 ``%s`` 然后通过 ``text()`` 执行；
      会自动开 / 沿用一个事务（commit 在父连接的 ``commit()`` 上）。
    - ``executemany(sql, seq_of_params)``：循环 execute。
    - ``fetchone() / fetchall()``：返回 ``_RowShim``。
    - ``lastrowid``：从 ``CursorResult.lastrowid`` 取（INSERT 后）。
    - ``rowcount``：从 ``CursorResult.rowcount`` 取。
    """

    def __init__(self, parent: '_SAConnectionShim'):
        self._parent = parent
        self._result = None
        self._columns: list[str] = []
        self._rows_consumed = False
        self.lastrowid = None
        self.rowcount = -1

    def _translate_sql(self, sql: str) -> str:
        # SQLAlchemy text() 用 ``:name`` 形式。把 ``?`` 替换成 ``:p0, :p1, ...``。
        if '?' not in sql:
            return sql
        out = []
        idx = 0
        in_str = False
        quote_char = ''
        for ch in sql:
            if in_str:
                out.append(ch)
                if ch == quote_char:
                    in_str = False
                continue
            if ch in ("'", '"'):
                in_str = True
                quote_char = ch
                out.append(ch)
                continue
            if ch == '?':
                out.append(f':p{idx}')
                idx += 1
            else:
                out.append(ch)
        return ''.join(out)

    def execute(self, sql: str, params=()):
        from sqlalchemy import text as _sa_text
        translated = self._translate_sql(sql)
        if isinstance(params, dict):
            bind = params
        else:
            bind = {f'p{i}': v for i, v in enumerate(params or ())}
        conn = self._parent._ensure_conn()
        result = conn.execute(_sa_text(translated), bind)
        self._result = result
        try:
            self._columns = list(result.keys()) if result.returns_rows else []
        except Exception:
            self._columns = []
        try:
            self.lastrowid = result.lastrowid
        except Exception:
            self.lastrowid = None
        try:
            self.rowcount = result.rowcount
        except Exception:
            self.rowcount = -1
        self._rows_consumed = False
        return self

    def executemany(self, sql, seq_of_params):
        last = None
        for p in seq_of_params:
            last = self.execute(sql, p)
        return last

    def fetchone(self):
        if self._result is None or self._rows_consumed:
            return None
        row = self._result.fetchone()
        if row is None:
            return None
        mapping = dict(row._mapping) if hasattr(row, '_mapping') else dict(zip(self._columns, row))
        return _RowShim(mapping, self._columns)

    def fetchall(self):
        if self._result is None or self._rows_consumed:
            return []
        rows = self._result.fetchall()
        self._rows_consumed = True
        out = []
        for r in rows:
            mapping = dict(r._mapping) if hasattr(r, '_mapping') else dict(zip(self._columns, r))
            out.append(_RowShim(mapping, self._columns))
        return out

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        self._result = None


class _SAConnectionShim:
    """模拟 sqlite3.Connection，包一个 SQLAlchemy Engine。

    每次 ``cursor()`` / ``execute()`` 操作都共用一个 lazily-opened SA Connection
    与 ``Transaction``。``commit()`` 提交、``close()`` 关闭。
    """

    def __init__(self, engine):
        self._engine = engine
        self._sa_conn = None
        self._sa_tx = None
        self.row_factory = None  # 兼容写入但忽略

    def _ensure_conn(self):
        if self._sa_conn is None:
            self._sa_conn = self._engine.connect()
        if self._sa_tx is None:
            self._sa_tx = self._sa_conn.begin()
        return self._sa_conn

    def cursor(self):
        return _CursorShim(self)

    def execute(self, sql, params=()):
        # sqlite3.Connection.execute 等价于 cursor.execute，返回 cursor
        cur = _CursorShim(self)
        return cur.execute(sql, params)

    def commit(self):
        if self._sa_tx is not None:
            try:
                self._sa_tx.commit()
            finally:
                self._sa_tx = None
        # Next execute() lazily opens a new transaction via _ensure_conn(),
        # avoiding idle-in-transaction connections after commit().

    def rollback(self):
        if self._sa_tx is not None:
            try:
                self._sa_tx.rollback()
            finally:
                self._sa_tx = None

    def release_connection(self):
        """End any open transaction and return the underlying SA connection to
        the pool so long external waits (e.g. HTTP inference) do not hold
        QueuePool slots or MySQL metadata locks. Next execute() lazily re-opens.
        """
        self.close()

    def close(self):
        try:
            if self._sa_tx is not None:
                # 没显式 commit 的事务回滚（与 sqlite3 行为一致）
                try:
                    self._sa_tx.rollback()
                except Exception:
                    pass
                self._sa_tx = None
        finally:
            if self._sa_conn is not None:
                try:
                    self._sa_conn.close()
                finally:
                    self._sa_conn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()

def init_database():
    """初始化数据库表结构（仅 SQLite）。

    非 sqlite 方言（MySQL）下，schema 由 alembic 管理，本函数是 no-op。
    保留 sqlite 路径主要服务于历史测试夹具与本地开发。
    """
    if not _is_sqlite():
        return
    conn = get_db_connection()
    cursor = conn.cursor()

    # 仅在全新空库（sqlite_master 中无任何已有表）上打 fresh UTC 标记；
    # 已有存量库（legacy DB）不打标，仍交由启动 fail-fast 门禁强制运维确认。
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1")
    _is_brand_new_db = (cursor.fetchone() is None)

    # 创建租户表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tenants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            device_id TEXT UNIQUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 创建仓库表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS warehouses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            address TEXT,
            is_default INTEGER DEFAULT 0,
            is_disabled INTEGER DEFAULT 0,
            external_warehouse_id TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 创建用户-仓库授权表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS user_warehouses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
            UNIQUE(user_id, warehouse_id)
        )
    ''')

    # 确保默认仓库存在
    cursor.execute('''
        INSERT OR IGNORE INTO warehouses (slug, name, is_default) VALUES ('default', '默认仓库', 1)
    ''')

    # 确保默认租户存在
    cursor.execute('''
        INSERT OR IGNORE INTO tenants (slug, name) VALUES ('default', '默认租户')
    ''')

    # 创建物料表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS materials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            sku TEXT NOT NULL,
            category TEXT NOT NULL,
            quantity INTEGER DEFAULT 0,
            unit TEXT DEFAULT '个',
            safe_stock INTEGER DEFAULT NULL,
            location TEXT,
            is_disabled INTEGER DEFAULT 0,
            warehouse_id INTEGER REFERENCES warehouses(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 检查并添加 is_disabled 字段（用于已存在的数据库）
    try:
        cursor.execute('SELECT is_disabled FROM materials LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE materials ADD COLUMN is_disabled INTEGER DEFAULT 0')

    # 检查并添加 warehouse_id 字段到 materials
    try:
        cursor.execute('SELECT warehouse_id FROM materials LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE materials ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)')

    # 创建出入库记录表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS inventory_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            material_id INTEGER NOT NULL,
            type TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            operator TEXT DEFAULT '系统',
            actual_operator TEXT,
            reason_category TEXT,
            reason_note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (material_id) REFERENCES materials (id)
        )
    ''')

    # 创建用户表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'view',
            display_name TEXT,
            is_disabled INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_by INTEGER REFERENCES users(id),
            tenant_id INTEGER DEFAULT 1,
            last_login_at TIMESTAMP,
            external_user_id TEXT
        )
    ''')

    # 创建会话表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT UNIQUE NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            revoked_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
    ''')

    # 检查并添加 revoked_at 字段（用于已存在的数据库）
    try:
        cursor.execute('SELECT revoked_at FROM sessions LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE sessions ADD COLUMN revoked_at TIMESTAMP')

    # 创建API密钥表（用于MCP终端身份识别）
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_hash TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'operate',
            user_id INTEGER REFERENCES users(id),
            is_disabled INTEGER DEFAULT 0,
            is_system INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_used_at TIMESTAMP
        )
    ''')

    # 创建联系方表（供应商/客户）
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT,
            phone TEXT,
            email TEXT,
            is_supplier INTEGER DEFAULT 0,
            is_customer INTEGER DEFAULT 0,
            notes TEXT,
            is_disabled INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 检查并添加 contact_id 字段到 inventory_records（用于已存在的数据库）
    try:
        cursor.execute('SELECT contact_id FROM inventory_records LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE inventory_records ADD COLUMN contact_id INTEGER REFERENCES contacts(id)')

    # 创建批次表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_no TEXT NOT NULL,
            material_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            initial_quantity INTEGER NOT NULL,
            contact_id INTEGER REFERENCES contacts(id),
            is_exhausted INTEGER DEFAULT 0,
            warehouse_id INTEGER REFERENCES warehouses(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (material_id) REFERENCES materials (id)
        )
    ''')

    # 创建批次消耗记录表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS batch_consumptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            tenant_id INTEGER DEFAULT 1 REFERENCES tenants(id),
            warehouse_id INTEGER REFERENCES warehouses(id),
            FOREIGN KEY (record_id) REFERENCES inventory_records (id),
            FOREIGN KEY (batch_id) REFERENCES batches (id)
        )
    ''')

    # 检查并添加 batch_id 字段到 inventory_records（用于入库记录关联批次）
    try:
        cursor.execute('SELECT batch_id FROM inventory_records LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE inventory_records ADD COLUMN batch_id INTEGER REFERENCES batches(id)')

    # 检查并添加 operator_user_id 字段到 inventory_records（操作员关联用户表）
    try:
        cursor.execute('SELECT operator_user_id FROM inventory_records LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE inventory_records ADD COLUMN operator_user_id INTEGER REFERENCES users(id)')

    # 检查并协调 actual_operator 字段到 inventory_records（实际操作人：人脸识别姓名快照或手工填写）
    # 若已有旧列 operator_face_name → 重命名保留数据；两列都无 → 新建；否则 no-op。
    # 避免在已重命名的库上又凭空补回一个空的 operator_face_name 列。
    _rec_cols = {row[1] for row in cursor.execute('PRAGMA table_info(inventory_records)')}
    if 'actual_operator' not in _rec_cols:
        if 'operator_face_name' in _rec_cols:
            cursor.execute('ALTER TABLE inventory_records RENAME COLUMN operator_face_name TO actual_operator')
        else:
            cursor.execute('ALTER TABLE inventory_records ADD COLUMN actual_operator TEXT')

    # 检查并添加 location 字段到 batches（批次级别存放位置）
    try:
        cursor.execute('SELECT location FROM batches LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE batches ADD COLUMN location TEXT')

    # 检查并添加 variant 字段到 batches（批次级别变体标识，如颜色/规格）
    try:
        cursor.execute('SELECT variant FROM batches LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE batches ADD COLUMN variant TEXT')

    # 注：历史上这里会从 materials.quantity 反向倒灌生成 LEGACY 批次。
    # 单一真相源后（batches.quantity 为权威，参见 get_material_quantity()），
    # 这种倒灌不再合理，已移除。历史数据修正走 Alembic 数据迁移。

    # 回填：将 materials.location 填入已有的无 location 批次
    cursor.execute('''
        UPDATE batches SET location = (
            SELECT m.location FROM materials m WHERE m.id = batches.material_id
        ) WHERE location IS NULL
    ''')

    # 创建系统设置KV表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 创建ERP Provider表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS erp_providers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            provider_name TEXT NOT NULL,
            class_name TEXT NOT NULL,
            filename TEXT NOT NULL,
            config TEXT,
            test_results TEXT,
            test_passed_at TIMESTAMP,
            is_active INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 插入默认系统模式设置
    cursor.execute('''
        INSERT OR IGNORE INTO system_settings (key, value)
        VALUES ('system_mode', 'self_owned')
    ''')
    if _is_brand_new_db:
        _fresh_now = utc_now()
        _fresh_iso = _fresh_now.strftime('%Y-%m-%dT%H:%M:%SZ')
        _fresh_db_ts = _fresh_now.strftime('%Y-%m-%d %H:%M:%S.%f')
        cursor.execute(
            "INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)",
            ('timestamps_utc_v1', f'fresh:{_fresh_iso}', _fresh_db_ts),
        )
        cursor.execute(
            "INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)",
            ('timestamps_utc_sessions_revoked_v1', _fresh_iso, _fresh_db_ts),
        )

    # 创建MCP连接表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS mcp_connections (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            mcp_endpoint TEXT NOT NULL,
            api_key TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'operate',
            auto_start INTEGER DEFAULT 1,
            status TEXT DEFAULT 'stopped',
            error_message TEXT,
            restart_count INTEGER DEFAULT 0,
            debug_mode INTEGER DEFAULT 0,
            device_id TEXT UNIQUE,
            external_tenant_id TEXT,
            external_warehouse_id TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    ''')

    # 智能体下挂的物理设备子表（一对多）：每行一个物理设备，配 LAN IP / NPU 模型标签，
    # 供后续"云端下发人脸库到设备"按 model_tag 过滤后推到 ip:port。
    # connection_id ON DELETE CASCADE：智能体删了设备记录跟着删。
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS mcp_agent_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            connection_id TEXT NOT NULL,
            device_id TEXT,
            name TEXT,
            ip TEXT,
            port INTEGER NOT NULL DEFAULT 80,
            model_tag TEXT,
            face_enabled INTEGER NOT NULL DEFAULT 0,
            last_seen TEXT,
            created_at TEXT,
            updated_at TEXT,
            FOREIGN KEY(connection_id) REFERENCES mcp_connections(id) ON DELETE CASCADE,
            UNIQUE(connection_id, device_id)
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_mcp_agent_devices_connection ON mcp_agent_devices(connection_id)')

    # 后端直拉设备身份（B 方案）鉴权 token，raw 路径兜底加列（幂等）。
    try:
        cursor.execute('SELECT pull_token FROM mcp_agent_devices LIMIT 1')
    except Exception:
        cursor.execute('ALTER TABLE mcp_agent_devices ADD COLUMN pull_token TEXT')

    # verify-mcp 每次都按明文 api_key 反查连接来定位设备 → 建索引避免全表扫。
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_mcp_connections_api_key ON mcp_connections(api_key)')

    # ============================================
    # 人脸识别 + 权限校验（Phase 1，仅对 MCP tool 生效）
    # ============================================
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tenant_face_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER UNIQUE NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            mode TEXT CHECK(mode IN('local','lan')),
            endpoint TEXT,
            auth_token TEXT,
            embedding_model_tag TEXT,
            min_confidence REAL NOT NULL DEFAULT 0.45,
            greeting_enabled INTEGER NOT NULL DEFAULT 0,
            verify_mode TEXT NOT NULL DEFAULT 'interface' CHECK(verify_mode IN('session','interface')),
            verify_frequency TEXT NOT NULL DEFAULT 'always' CHECK(verify_frequency IN('always','session')),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE CASCADE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS face_subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            employee_id TEXT,
            note TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE CASCADE
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_face_subjects_tenant ON face_subjects(tenant_id, is_active)')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tenant_face_operation_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER NOT NULL,
            warehouse_id INTEGER,
            operation TEXT NOT NULL,
            require_face INTEGER NOT NULL DEFAULT 0,
            allowed_subject_ids TEXT,
            min_confidence_override REAL,
            FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE CASCADE,
            FOREIGN KEY(warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_face_rules_lookup ON tenant_face_operation_rules(tenant_id, warehouse_id, operation)')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS face_enrollments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_id INTEGER NOT NULL,
            tenant_id INTEGER NOT NULL,
            model_tag TEXT NOT NULL,
            embedding BLOB NOT NULL,
            source_image_b64 TEXT,
            applies_to_warehouse_ids TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            enrolled_at TEXT DEFAULT CURRENT_TIMESTAMP,
            enrolled_by INTEGER,
            FOREIGN KEY(subject_id) REFERENCES face_subjects(id) ON DELETE CASCADE,
            FOREIGN KEY(tenant_id) REFERENCES tenants(id) ON DELETE CASCADE
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_face_enroll ON face_enrollments(tenant_id, model_tag, is_active)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_face_enroll_subject ON face_enrollments(subject_id)')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS face_auth_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT,
            user_id INTEGER NOT NULL,
            matched_subject_id INTEGER,
            tenant_id INTEGER NOT NULL,
            warehouse_id INTEGER,
            operation TEXT NOT NULL,
            confidence REAL,
            decision TEXT NOT NULL CHECK(decision IN('pass','deny','skipped')),
            failure_reason TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_face_logs_query ON face_auth_logs(tenant_id, created_at DESC)')

    # 为已有数据库添加新列
    try:
        cursor.execute('SELECT is_system FROM api_keys LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE api_keys ADD COLUMN is_system INTEGER DEFAULT 0')

    try:
        cursor.execute('SELECT role FROM mcp_connections LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE mcp_connections ADD COLUMN role TEXT DEFAULT \'operate\'')

    try:
        cursor.execute('SELECT debug_mode FROM mcp_connections LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE mcp_connections ADD COLUMN debug_mode INTEGER DEFAULT 0')

    try:
        cursor.execute('SELECT device_id FROM mcp_connections LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE mcp_connections ADD COLUMN device_id TEXT')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_mcp_connections_device_id ON mcp_connections(device_id)')

    # 外部 ERP 绑定的对方租户/仓库编码：旧库兜底补列（新库由上方 CREATE TABLE 带）。
    try:
        cursor.execute('SELECT external_tenant_id FROM mcp_connections LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE mcp_connections ADD COLUMN external_tenant_id TEXT')

    try:
        cursor.execute('SELECT external_warehouse_id FROM mcp_connections LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE mcp_connections ADD COLUMN external_warehouse_id TEXT')

    # 外部账号映射：users 关联对方账号；warehouses 在对方无租户概念时作权限锚点。
    try:
        cursor.execute('SELECT external_user_id FROM users LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE users ADD COLUMN external_user_id TEXT')

    try:
        cursor.execute('SELECT external_warehouse_id FROM warehouses LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE warehouses ADD COLUMN external_warehouse_id TEXT')


    # tenants.device_id：旧库兜底补列（新库由上方 CREATE TABLE 带 UNIQUE）。
    try:
        cursor.execute('SELECT device_id FROM tenants LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE tenants ADD COLUMN device_id TEXT')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_tenants_device_id ON tenants(device_id)')

    # verify_mode（鉴权强度，与 mode 正交）：旧库兜底补列。CHECK 省略以规避
    # SQLite ALTER ADD COLUMN 的约束限制；新库由上方 CREATE TABLE 带 CHECK。
    try:
        cursor.execute('SELECT verify_mode FROM tenant_face_config LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE tenant_face_config ADD COLUMN verify_mode TEXT NOT NULL DEFAULT 'interface'")

    # verify_frequency（人脸验证频率，取代 verify_mode 的「频率」语义）：旧库兜底
    # 补列并按旧 verify_mode 回填（session→session，interface→always），与
    # alembic 迁移 m2n3o4p5q6r7 同规则。CHECK 省略同上（SQLite ALTER 限制）。
    try:
        cursor.execute('SELECT verify_frequency FROM tenant_face_config LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE tenant_face_config ADD COLUMN verify_frequency TEXT NOT NULL DEFAULT 'always'")
        cursor.execute("UPDATE tenant_face_config SET verify_frequency = 'session' WHERE verify_mode = 'session'")

    # greeting_enabled（被动问候开关）：旧库兜底补列。此列在 metadata 与 alembic
    # 迁移(h7i8j9k0l1m2)中已有，但此前漏在 raw init_database 的 CREATE TABLE 里，
    # 导致纯 init_database 建的 sqlite 库上 GET/PUT /api/face/config 500。
    try:
        cursor.execute('SELECT greeting_enabled FROM tenant_face_config LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute("ALTER TABLE tenant_face_config ADD COLUMN greeting_enabled INTEGER NOT NULL DEFAULT 0")

    # 检查并添加 warehouse_id 字段到各表（多仓库支持）
    for table in ('batches', 'inventory_records', 'api_keys', 'mcp_connections'):
        try:
            cursor.execute(f'SELECT warehouse_id FROM {table} LIMIT 1')
        except sqlite3.OperationalError:
            cursor.execute(f'ALTER TABLE {table} ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)')


    # 检查并添加 tenant_id 字段到各表（多租户支持）
    for table in ('warehouses', 'users', 'api_keys', 'mcp_connections', 'contacts', 'erp_providers', 'materials', 'batches', 'inventory_records'):
        try:
            cursor.execute(f'SELECT tenant_id FROM {table} LIMIT 1')
        except sqlite3.OperationalError:
            cursor.execute(f'ALTER TABLE {table} ADD COLUMN tenant_id INTEGER REFERENCES tenants(id) DEFAULT 1')

    # 检查并添加 warehouse_id 字段到 contacts
    try:
        cursor.execute('SELECT warehouse_id FROM contacts LIMIT 1')
    except sqlite3.OperationalError:
        cursor.execute('ALTER TABLE contacts ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)')



    # ============================================
    # 多租户迁移：回填 tenant_id 到默认租户
    # ============================================
    cursor.execute('UPDATE warehouses SET tenant_id = 1 WHERE tenant_id IS NULL')

    if get_deploy_mode() == 'multi_tenant':
        cursor.execute('SELECT COUNT(*) as cnt FROM users WHERE role = "admin" AND tenant_id IS NULL')
        has_global_admin = cursor.fetchone()['cnt'] > 0
        if not has_global_admin:
            cursor.execute('''
                UPDATE users SET tenant_id = NULL
                WHERE id = (
                    SELECT id FROM users
                    WHERE role = 'admin'
                    ORDER BY
                        CASE
                            WHEN instr(rtrim(replace(created_at, 'T', ' '), 'Z'), '.') > 0
                            THEN substr(rtrim(replace(created_at, 'T', ' '), 'Z') || '000000', 1, 26)
                            ELSE rtrim(replace(created_at, 'T', ' '), 'Z') || '.000000'
                        END ASC,
                        id ASC
                    LIMIT 1
                )
            ''')
        cursor.execute('UPDATE users SET tenant_id = 1 WHERE tenant_id IS NULL AND role != "admin"')
    else:
        cursor.execute('UPDATE users SET tenant_id = 1 WHERE tenant_id IS NULL')

    # 外部映射唯一性：导入是先查后插，并发时应用层挡不住，靠 DB 锁死。
    # NULL 不参与唯一性，手工建的本地用户/仓库不受影响。
    #
    # 必须放在**所有** tenant_id 回填之后：索引键含 tenant_id。warehouses 与 users
    # 的回填分处两段，早先只挪到 warehouses 之后，users 的回填仍在索引之后执行——
    # 回填把多行的 tenant_id 从 NULL 改成 1 时可能撞上已建好的唯一索引并抛异常。
    # 存量若已有重复外部映射，建索引会失败——这里只告警不抛，避免旧库直接起不来；
    # 权威修复走 Alembic 迁移 s8t9u0v1w2x3，那里会明确报错要求人工处理
    # （两张表都被出入库记录等多表外键引用，绝不能自动删行）。
    for _idx, _tbl, _cols in (
        ('idx_users_ext_uid_tenant', 'users', 'tenant_id, external_user_id'),
        ('idx_warehouses_ext_wid_tenant', 'warehouses', 'tenant_id, external_warehouse_id'),
    ):
        try:
            cursor.execute(
                f'CREATE UNIQUE INDEX IF NOT EXISTS {_idx} ON {_tbl}({_cols})')
        except sqlite3.IntegrityError as _e:
            logger.warning(
                "跳过唯一索引 %s：%s 存在重复的外部映射，请人工处理后重跑迁移（%s）",
                _idx, _tbl, _e)
    cursor.execute('UPDATE api_keys SET tenant_id = 1 WHERE tenant_id IS NULL')
    cursor.execute('UPDATE mcp_connections SET tenant_id = 1 WHERE tenant_id IS NULL')
    cursor.execute('UPDATE contacts SET tenant_id = 1 WHERE tenant_id IS NULL')
    cursor.execute('UPDATE erp_providers SET tenant_id = 1 WHERE tenant_id IS NULL')
    cursor.execute('UPDATE materials SET tenant_id = 1 WHERE tenant_id IS NULL')
    cursor.execute('UPDATE batches SET tenant_id = 1 WHERE tenant_id IS NULL')
    cursor.execute('UPDATE inventory_records SET tenant_id = 1 WHERE tenant_id IS NULL')

    # 修复历史数据中 tenant_id 与 warehouse_id 所属租户不一致的问题。
    # 这类数据会导致“写入成功但当前租户列表/看板查不到”。
    for table in ('materials', 'batches', 'inventory_records', 'api_keys', 'mcp_connections'):
        cursor.execute(f'''
            UPDATE {table}
            SET tenant_id = (
                SELECT w.tenant_id FROM warehouses w
                WHERE w.id = {table}.warehouse_id
            )
            WHERE warehouse_id IS NOT NULL
              AND EXISTS (
                SELECT 1 FROM warehouses w
                WHERE w.id = {table}.warehouse_id
                  AND w.tenant_id IS NOT NULL
                  AND ({table}.tenant_id IS NULL OR {table}.tenant_id != w.tenant_id)
              )
        ''')

    # 联系方为租户级（不绑定仓库）：清空所有 contacts.warehouse_id
    cursor.execute('UPDATE contacts SET warehouse_id = NULL WHERE warehouse_id IS NOT NULL')

    # reason_category / reason_note 由 alembic initial schema 创建，旧的 reason 列已在
    # 迁移 c5d6e7f8a9b0 中删除。此处的 SQLite-only 兜底逻辑已无意义。

    # ============================================
    # 多仓库迁移：回填 warehouse_id 到默认仓库
    # ============================================
    cursor.execute('SELECT id FROM warehouses WHERE is_default = 1 LIMIT 1')
    default_wh = cursor.fetchone()
    if default_wh:
        default_wh_id = default_wh['id']
        cursor.execute('UPDATE materials SET warehouse_id = ? WHERE warehouse_id IS NULL', (default_wh_id,))
        cursor.execute('UPDATE batches SET warehouse_id = ? WHERE warehouse_id IS NULL', (default_wh_id,))
        cursor.execute('UPDATE inventory_records SET warehouse_id = ? WHERE warehouse_id IS NULL', (default_wh_id,))
        # api_keys 和 mcp_connections 的 warehouse_id 保持 NULL 表示全局

    # 多仓库索引
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_materials_warehouse ON materials(warehouse_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_batches_warehouse ON batches(warehouse_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_records_warehouse ON inventory_records(warehouse_id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_materials_sku_wh ON materials(sku, warehouse_id)')

    # 多租户索引
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_warehouses_tenant ON warehouses(tenant_id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_warehouses_slug_tenant ON warehouses(slug, tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_users_tenant ON users(tenant_id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_tenant ON users(username, tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_contacts_tenant ON contacts(tenant_id)')
    # 联系方已改为租户级，warehouse_id 始终为 NULL，不再建该索引
    cursor.execute('DROP INDEX IF EXISTS idx_contacts_warehouse')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_api_keys_tenant ON api_keys(tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_mcp_connections_tenant ON mcp_connections(tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_materials_tenant ON materials(tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_batches_tenant ON batches(tenant_id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_batches_no_wh ON batches(batch_no, warehouse_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_records_tenant ON inventory_records(tenant_id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_erp_providers_name_tenant ON erp_providers(provider_name, tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_bc_tenant ON batch_consumptions(tenant_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_bc_warehouse ON batch_consumptions(warehouse_id)')

    # ============================================
    # DEPLOY_MODE 校验
    # ============================================
    if get_deploy_mode() == 'single_tenant':
        cursor.execute('SELECT COUNT(*) as cnt FROM tenants WHERE is_active = 1 AND id != 1')
        if cursor.fetchone()['cnt'] > 0:
            raise RuntimeError(
                'Cannot start in single_tenant mode: multiple active tenants exist. '
                'Switch to multi_tenant or consolidate tenants.'
            )
        # single_tenant 模式不允许存在全局 admin（tenant_id IS NULL）。该状态下"全局"概念不成立，
        # 留它会让 UI 各处判断分裂（一会儿 [全局管理] 一会儿租户内 admin）。要么切到 multi_tenant，
        # 要么把这些 admin 显式绑到租户。
        cursor.execute("SELECT COUNT(*) as cnt FROM users WHERE role = 'admin' AND tenant_id IS NULL")
        if cursor.fetchone()['cnt'] > 0:
            raise RuntimeError(
                'Cannot start in single_tenant mode: global admin (users.tenant_id IS NULL) exists. '
                'Either set DEPLOY_MODE=multi_tenant, or bind the admin to a tenant '
                '(UPDATE users SET tenant_id=1 WHERE role="admin" AND tenant_id IS NULL).'
            )

    conn.commit()
    conn.close()


def get_material_quantity(material_id: int) -> int:
    """单一真相源：从 batches 聚合得到 material 的当前库存量。

    返回 SUM(quantity) WHERE material_id=:mid AND is_exhausted=0（active 批次）。
    不读 materials.quantity（该字段视为派生缓存，仅供历史兼容）。
    """
    from sqlalchemy import select, func as _sa_func, and_ as _and
    from db import get_engine
    from metadata import batches as _t_batches
    with get_engine().connect() as conn:
        stmt = select(
            _sa_func.coalesce(_sa_func.sum(_t_batches.c.quantity), 0)
        ).where(_and(
            _t_batches.c.material_id == material_id,
            _t_batches.c.is_exhausted == 0,
        ))
        return int(conn.execute(stmt).scalar() or 0)


def get_materials_quantity_map(material_ids):
    """批量版本：一次性返回 {material_id: sum_active_batch_qty}。

    传入 list/iterable，未出现的 material_id 不会在返回 dict 中（调用方负责
    回退为 0）。空列表返回空 dict。
    """
    ids = list(material_ids) if material_ids is not None else []
    if not ids:
        return {}
    from sqlalchemy import select, func as _sa_func, and_ as _and
    from db import get_engine
    from metadata import batches as _t_batches
    with get_engine().connect() as conn:
        stmt = (
            select(
                _t_batches.c.material_id,
                _sa_func.coalesce(_sa_func.sum(_t_batches.c.quantity), 0).label("qty"),
            )
            .where(_and(
                _t_batches.c.material_id.in_(ids),
                _t_batches.c.is_exhausted == 0,
            ))
            .group_by(_t_batches.c.material_id)
        )
        return {int(r.material_id): int(r.qty or 0) for r in conn.execute(stmt).fetchall()}


def generate_batch_no(
    material_id: int,
    warehouse_id: int,
    cursor=None,
    tz: Optional[tzinfo] = None,
    date_prefix: Optional[str] = None,
) -> str:
    """生成批次号: YYYYMMDD-XXX (warehouse-scoped unique)

    传入 cursor 可在同一事务内看到未提交的批次（避免批量创建时序号冲突）。
    无 cursor 时：dialect-portable 路径走 SA Core。

    序号取当天最大值 + 1，且**必须在 Python 侧按整数比较**：序号只补零到 3 位，
    单日超过 999 之后就出现 4 位号（-1000），此时 SQL 的字符串排序会把
    '20260807-999' 判为大于 '20260807-1000'，导致每次都重新生成已存在的
    -1000，撞 (batch_no, warehouse_id) 唯一约束。

    warehouse_id 是**必填**：批次号在迁移 a1b2c3d4e5f6 后改为
    (batch_no, warehouse_id) 复合唯一，而 NULL 不参与复合唯一约束。
    若调用者拿不到 warehouse_id（例如全局 admin 写入路径），上游应当先用
    require_warehouse_id() 解析或显式拒绝，避免跨租户碰撞静默通过。
    """
    if not isinstance(warehouse_id, int) or warehouse_id <= 0:
        raise ValueError(
            f"generate_batch_no 需要正整数的 warehouse_id（收到 {warehouse_id!r}）："
            "(batch_no, warehouse_id) 是复合唯一约束，NULL/0/非整型会绕过 DB 层保护，"
            "可能导致跨租户批次号碰撞。请在调用前通过 require_warehouse_id() 解析。"
        )
    if date_prefix:
        today = date_prefix
    else:
        effective_tz = tz if isinstance(tz, tzinfo) else resolve_timezone()
        today = local_today_str(effective_tz, '%Y%m%d')
    like_pat = f'{today}-%'

    if cursor is not None:
        cursor.execute(
            "SELECT batch_no FROM batches WHERE batch_no LIKE ? AND warehouse_id = ?",
            (like_pat, warehouse_id),
        )
        existing = [row['batch_no'] for row in cursor.fetchall()]
    else:
        from sqlalchemy import select, and_
        from db import get_engine
        from metadata import batches as _t_batches
        with get_engine().connect() as conn:
            existing = [
                row[0] for row in conn.execute(
                    select(_t_batches.c.batch_no)
                    .where(and_(
                        _t_batches.c.batch_no.like(like_pat),
                        _t_batches.c.warehouse_id == warehouse_id,
                    ))
                ).fetchall()
            ]

    last_seq = 0
    for batch_no in existing:
        try:
            last_seq = max(last_seq, int(batch_no.split('-')[-1]))
        except (ValueError, IndexError):
            continue
    return f'{today}-{last_seq + 1:03d}'


def has_admin_user():
    """检查是否存在管理员用户。SA Core 实现，dialect-portable。"""
    from sqlalchemy import select, func
    from db import get_engine
    from metadata import users as _t_users
    with get_engine().connect() as conn:
        n = conn.execute(
            select(func.count()).select_from(_t_users).where(
                (_t_users.c.role == RoleName.ADMIN.value) & (_t_users.c.is_disabled == 0)
            )
        ).scalar() or 0
    return n > 0


def hash_password(password: str) -> str:
    """
    哈希密码
    - 启用bcrypt时使用bcrypt（推荐生产环境）
    - 否则使用SHA256+salt（向后兼容）
    """
    if BCRYPT_ENABLED:
        return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
    else:
        # 旧版SHA256哈希（向后兼容）
        salt = "warehouse_system_salt_2024"
        return hashlib.sha256((password + salt).encode()).hexdigest()


def verify_password(password: str, password_hash: str) -> bool:
    """
    验证密码
    自动识别bcrypt和SHA256格式，实现向后兼容
    """
    # bcrypt哈希以 $2b$ 或 $2a$ 开头
    if password_hash.startswith('$2'):
        if not BCRYPT_AVAILABLE:
            return False
        try:
            return bcrypt.checkpw(password.encode('utf-8'), password_hash.encode('utf-8'))
        except Exception:
            return False
    else:
        # 旧版SHA256验证
        salt = "warehouse_system_salt_2024"
        return hashlib.sha256((password + salt).encode()).hexdigest() == password_hash


# 自助注册保留用户名（避免新租户撞上系统类账号、便于运维识别）
RESERVED_USERNAMES = frozenset({
    "admin", "administrator", "root", "superuser", "sysadmin",
    "system", "support", "guest", "test", "demo",
    "user", "null", "none", "anonymous", "watcher",
})

# 常见弱密码 top 列表（小写比对，含数字串、键盘序、常见词）
WEAK_PASSWORDS = frozenset({
    "12345678", "123456789", "1234567890", "11111111", "00000000",
    "password", "passw0rd", "password1", "qwerty12", "qwertyui",
    "abcdefgh", "abc12345", "iloveyou", "admin123", "administrator",
    "welcome1", "letmein1", "monkey12", "dragon12", "football",
    "baseball", "sunshine", "princess", "trustno1", "asdfghjk",
    "1qaz2wsx", "zaq12wsx", "qazwsxedc",
})


def validate_username(username: str) -> Optional[str]:
    """校验用户名。返回错误消息；None 表示通过。"""
    if not username:
        return "用户名不能为空"
    if len(username) < 3:
        return "用户名长度至少3位"
    if len(username) > 64:
        return "用户名过长（最多64字符）"
    if username.lower() in RESERVED_USERNAMES:
        return "该用户名为系统保留，请换一个"
    return None


def validate_password_strength(password: str) -> Optional[str]:
    """自助注册密码强度校验。返回错误消息；None 表示通过。"""
    if not password:
        return "密码不能为空"
    if len(password) < 8:
        return "密码长度至少8位"
    if len(password) > 128:
        return "密码过长"
    # 至少包含字母 + 数字两类
    has_letter = any(c.isalpha() for c in password)
    has_digit = any(c.isdigit() for c in password)
    if not (has_letter and has_digit):
        return "密码需同时包含字母和数字"
    if password.lower() in WEAK_PASSWORDS:
        return "密码过于常见，请换一个更复杂的密码"
    return None


def needs_password_rehash(password_hash: str) -> bool:
    """
    检查密码是否需要升级到bcrypt
    用于登录时透明迁移旧密码
    """
    if not BCRYPT_ENABLED:
        return False
    # 如果不是bcrypt格式，需要重新哈希
    return not password_hash.startswith('$2')


def generate_session_token() -> str:
    """生成会话令牌"""
    return secrets.token_hex(32)


def generate_api_key() -> str:
    """生成API密钥（返回明文，只显示一次）"""
    return "wh_" + secrets.token_hex(24)


def hash_api_key(api_key: str) -> str:
    """
    哈希API密钥
    添加盐值提高安全性
    """
    salt = "warehouse_api_salt_2024"
    return hashlib.sha256(f"{api_key}:{salt}".encode()).hexdigest()


def generate_mock_data():
    """生成模拟数据（仅 SQLite，开发/演示用）。

    非 sqlite 方言下不执行 — 生产 MySQL 不应该被开发期 mock data 污染。
    """
    if not _is_sqlite():
        return
    conn = get_db_connection()
    cursor = conn.cursor()

    # 仅允许在已确认完成 UTC 切换的数据库上生成 UTC 模拟数据，避免启动脚本在
    # 存量未切换库（有 users 但无 materials）上提前灌入 UTC 批次污染历史时间戳。
    from migrate_timestamps_to_utc import UTC_MARKER_KEY, is_utc_marker_completed

    cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_settings' LIMIT 1"
    )
    _utc_marker = None
    if cursor.fetchone():
        cursor.execute(
            'SELECT value FROM system_settings WHERE "key" = ?',
            (UTC_MARKER_KEY,),
        )
        _mrow = cursor.fetchone()
        _utc_marker = _mrow[0] if _mrow else None
    if not is_utc_marker_completed(_utc_marker):
        logger.warning("Skipping generate_mock_data: database has no completed UTC timestamp marker.")
        conn.close()
        return

    # 检查是否已有数据
    cursor.execute('SELECT COUNT(*) as count FROM materials')
    if cursor.fetchone()['count'] > 0:
        conn.close()
        return

    # 物料数据
    materials_data = [
        # 主板类
        ('watcher-xiaozhi主控板', 'MB-WZ-001', '主板类', 95, '个', 30, 'A区-01'),
        ('watcher-xiaozhi扩展板', 'MB-WZ-002', '主板类', 78, '个', 25, 'A区-02'),
        ('电源管理板', 'MB-PM-001', '主板类', 120, '个', 40, 'A区-03'),
        ('调试板', 'MB-DBG-001', '主板类', 45, '个', 15, 'A区-04'),

        # 传感器类
        ('高清摄像头模块', 'SN-CAM-001', '传感器类', 88, '个', 30, 'B区-01'),
        ('MEMS麦克风', 'SN-MIC-001', '传感器类', 150, '个', 50, 'B区-02'),
        ('PIR人体传感器', 'SN-PIR-001', '传感器类', 65, '个', 20, 'B区-03'),
        ('温湿度传感器', 'SN-TH-001', '传感器类', 92, '个', 30, 'B区-04'),
        ('光线传感器', 'SN-LUX-001', '传感器类', 55, '个', 20, 'B区-05'),
        ('陀螺仪模块', 'SN-GYRO-001', '传感器类', 38, '个', 15, 'B区-06'),

        # 外壳配件类
        ('watcher-xiaozhi外壳(上)', 'CS-WZ-001', '外壳配件类', 102, '个', 40, 'C区-01'),
        ('watcher-xiaozhi外壳(下)', 'CS-WZ-002', '外壳配件类', 98, '个', 40, 'C区-02'),
        ('万向支架', 'CS-BRK-001', '外壳配件类', 110, '个', 35, 'C区-03'),
        ('防水圈', 'CS-GSK-001', '外壳配件类', 145, '个', 50, 'C区-04'),
        ('散热片', 'CS-HS-001', '外壳配件类', 88, '个', 30, 'C区-05'),
        ('M3螺丝包(20pcs)', 'CS-SCR-M3', '外壳配件类', 156, '包', 60, 'C区-06'),
        ('M2螺丝包(20pcs)', 'CS-SCR-M2', '外壳配件类', 134, '包', 50, 'C区-07'),

        # 线材类
        ('USB-C数据线(1m)', 'CB-UC-1M', '线材类', 125, '条', 50, 'D区-01'),
        ('电源线(2m)', 'CB-PWR-2M', '线材类', 98, '条', 40, 'D区-02'),
        ('FPC排线(10cm)', 'CB-FPC-10', '线材类', 76, '条', 30, 'D区-03'),
        ('杜邦线(10p)', 'CB-DPN-10', '线材类', 89, '包', 30, 'D区-04'),

        # 包装类
        ('产品包装盒', 'PK-BOX-001', '包装类', 115, '个', 50, 'E区-01'),
        ('说明书', 'PK-MAN-001', '包装类', 128, '份', 60, 'E区-02'),
        ('保修卡', 'PK-WRT-001', '包装类', 135, '张', 60, 'E区-03'),
        ('合格证', 'PK-QC-001', '包装类', 142, '张', 60, 'E区-04'),
        ('防静电袋', 'PK-ESD-001', '包装类', 168, '个', 80, 'E区-05'),
        ('泡棉内衬', 'PK-FOM-001', '包装类', 95, '个', 40, 'E区-06'),

        # 电源类
        ('5V/3A电源适配器', 'PW-ADP-5V3A', '电源类', 82, '个', 30, 'F区-01'),
        ('12V/2A电源适配器', 'PW-ADP-12V2A', '电源类', 56, '个', 20, 'F区-02'),
        ('锂电池(3000mAh)', 'PW-BAT-3000', '电源类', 42, '个', 15, 'F区-03'),

        # 辅料类
        ('导热硅胶', 'AC-THP-001', '辅料类', 25, '支', 10, 'G区-01'),
        ('绝缘胶带', 'AC-TAPE-001', '辅料类', 38, '卷', 15, 'G区-02'),
        ('清洁布', 'AC-CLN-001', '辅料类', 92, '包', 30, 'G区-03'),

        # 成品
        ('watcher-xiaozhi整机', 'FG-WZ-001', '成品', 86, '台', 20, 'H区-01'),
        ('watcher-xiaozhi(标准版)', 'FG-WZ-STD', '成品', 52, '台', 15, 'H区-02'),
        ('watcher-xiaozhi(专业版)', 'FG-WZ-PRO', '成品', 34, '台', 10, 'H区-03'),
    ]

    # 获取默认仓库ID
    cursor.execute('SELECT id FROM warehouses WHERE is_default = 1 LIMIT 1')
    default_wh = cursor.fetchone()
    default_wh_id = default_wh['id'] if default_wh else 1

    # 插入物料数据 + 初始批次
    # 单一真相源：库存由 batches 聚合派生，materials.quantity 只是废弃的过渡
    # 缓存列（与 import-excel 路径一致写 0）。每个 mock 物料建一条初始批次
    # 承载库存，并配套一条带 batch_id 的入库记录——保证 mock 环境与真实
    # 业务入口（stock-in / import-excel）产出的数据形态一致，不存在无批次物料。
    seed_date = utc_now() - timedelta(days=30)
    seed_batch_prefix = seed_date.strftime('%Y%m%d')
    seed_time_str = seed_date.replace(hour=10, minute=0, second=0).strftime('%Y-%m-%d %H:%M:%S')
    for seq, material in enumerate(materials_data, start=1):
        name, sku, category, qty, unit, safe_stock, location = material
        cursor.execute('''
            INSERT INTO materials (name, sku, category, quantity, unit, safe_stock, location, warehouse_id)
            VALUES (?, ?, ?, 0, ?, ?, ?, ?)
        ''', (name, sku, category, unit, safe_stock, location, default_wh_id))
        material_id = cursor.lastrowid
        cursor.execute('''
            INSERT INTO batches (batch_no, material_id, quantity, initial_quantity,
                                 is_exhausted, warehouse_id, location, created_at)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?)
        ''', (f'{seed_batch_prefix}-{seq:03d}', material_id, qty, qty,
              default_wh_id, location, seed_time_str))
        batch_id = cursor.lastrowid
        cursor.execute('''
            INSERT INTO inventory_records (material_id, type, quantity, operator,
                                           reason_category, reason_note, created_at,
                                           batch_id, warehouse_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (material_id, RecordType.IN.value, qty, '系统',
              'purchase', '初始建账', seed_time_str, batch_id, default_wh_id))

    # 生成出入库记录（近7天）
    material_ids = [row[0] for row in cursor.execute('SELECT id FROM materials').fetchall()]

    # 带备注的分类演示数据：(category, [possible notes])
    reasons_in = [
        ('purchase', ['深圳供应商', '月度补货', '紧急采购', None]),
        ('return', ['张三归还', '李四归还', '研发部归还', None]),
        ('refund', ['质量问题退货', '客户退回', None]),
        ('produce', ['本周生产批次', None]),
        ('transfer_in', ['从B仓调入', None]),
        ('other_in', ['盘盈', None]),
    ]
    reasons_out = [
        ('sell', ['客户A订单', '线上订单#2024', '批发出货', None]),
        ('lend', ['借给张三，预计下周归还', '借给研发部测试', '借给李四', None]),
        ('consume', ['研发测试用', '产线领料', '日常消耗', None]),
        ('loss', ['运输破损', '仓库盘亏', None]),
        ('transfer_out', ['调拨至B仓', None]),
        ('other_out', ['报废处理', None]),
    ]
    operators = ['张三', '李四', '王五', '赵六', '系统']

    def _pick_reason(record_type):
        pool = reasons_in if record_type == RecordType.IN.value else reasons_out
        category, notes = random.choice(pool)
        note = random.choice(notes)
        return category, note

    # 生成过去7天的记录
    for day_offset in range(7, 0, -1):
        record_date = utc_now() - timedelta(days=day_offset)
        # 每天5-15条记录
        num_records = random.randint(5, 15)

        for _ in range(num_records):
            material_id = random.choice(material_ids)
            record_type = random.choice([RecordType.IN.value, RecordType.OUT.value])
            quantity = random.randint(5, 30)
            operator = random.choice(operators)
            reason_category, reason_note = _pick_reason(record_type)

            # 随机时间（当天的某个时间）
            hour = random.randint(8, 18)
            minute = random.randint(0, 59)
            record_time = record_date.replace(hour=hour, minute=minute)

            cursor.execute('''
                INSERT INTO inventory_records (material_id, type, quantity, operator, reason_category, reason_note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (material_id, record_type, quantity, operator, reason_category, reason_note, record_time.strftime('%Y-%m-%d %H:%M:%S')))

    # 生成今天的记录（更多一些）
    today = utc_now()
    num_today_records = random.randint(15, 25)

    for _ in range(num_today_records):
        material_id = random.choice(material_ids)
        record_type = random.choice([RecordType.IN.value, RecordType.OUT.value])
        quantity = random.randint(5, 30)
        operator = random.choice(operators)
        reason_category, reason_note = _pick_reason(record_type)

        # 今天的随机时间
        hour = random.randint(0, today.hour)
        minute = random.randint(0, 59)
        record_time = today.replace(hour=hour, minute=minute)

        cursor.execute('''
            INSERT INTO inventory_records (material_id, type, quantity, operator, reason_category, reason_note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (material_id, record_type, quantity, operator, reason_category, reason_note, record_time.strftime('%Y-%m-%d %H:%M:%S')))

    conn.commit()
    conn.close()



def get_deploy_mode() -> str:
    return os.environ.get('DEPLOY_MODE', 'single_tenant')


def get_face_enabled() -> bool:
    """部署级人脸识别开关。线上/云端版可设 FACE_ENABLED=false，完全隐藏人脸识别
    设置 tab、并让前端不加载该功能；默认 true，保持本地/私有部署现有行为。

    与租户级 tenant_face_config.enabled 正交：本 flag 决定"这套部署支不支持人脸"，
    后者决定"某租户此刻要不要对出入库刷脸"。线上版通常 FACE_ENABLED=false。

    未设置或留空都当默认 true（避免 .env 里 `FACE_ENABLED=` 空值意外关闭）；
    只有显式的 false/0/no/off 才关闭。"""
    raw = (os.environ.get('FACE_ENABLED') or 'true').strip().lower()
    return raw not in ('0', 'false', 'no', 'off')

if __name__ == '__main__':
    init_database()
    generate_mock_data()
    print("数据库初始化完成！")
