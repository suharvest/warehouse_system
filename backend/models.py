"""
Pydantic models for API request/response validation
"""
from enum import Enum
from pydantic import BaseModel, Field, StrictInt
from typing import List, Optional, Generic, TypeVar

T = TypeVar('T')


# ============ R3: Wire-format string enums ============
#
# These enums subclass ``str`` so members compare equal to and serialize as
# their string values. ``RoleName.ADMIN == "admin"`` is True, and FastAPI /
# Pydantic emit ``"admin"`` (not ``"RoleName.ADMIN"``) on the wire. They
# replace raw string literals in backend code while keeping the API wire
# format byte-identical to pre-R3 ("admin"/"operate"/"view", "in"/"out").
#
# ``Role(IntEnum)`` in ``app.py`` is unrelated — it represents *level
# ordering* used by ``require_permission``.

class RoleName(str, Enum):
    """Role wire-format string. Use everywhere a role literal was used."""
    ADMIN = "admin"
    OPERATE = "operate"
    VIEW = "view"


class RecordType(str, Enum):
    """Inventory record direction wire-format string."""
    IN = "in"
    OUT = "out"


# ============ Tenant Models ============

class TenantItem(BaseModel):
    id: int
    slug: str
    name: str
    is_active: bool = True
    created_at: str

class CreateTenantRequest(BaseModel):
    slug: str
    name: str

class UpdateTenantRequest(BaseModel):
    name: Optional[str] = None
    is_active: Optional[bool] = None


# ============ Warehouse Models ============

class WarehouseItem(BaseModel):
    """仓库信息"""
    id: int
    slug: str
    name: str
    address: Optional[str] = None
    is_default: bool = False
    is_disabled: bool = False
    created_at: str
    tenant_id: Optional[int] = None
    tenant_name: Optional[str] = None
    # 外部 ERP 模式下由「导入外部仓库」建出的权限锚点，值为对方的仓库编码。
    # 前端据此把本地锚点与智能体绑定的外部仓库对应起来（人脸规则挂在本地
    # warehouse_id 上，两者对不上会导致规则静默不生效）。本地仓库为空。
    external_warehouse_id: Optional[str] = None


class CreateWarehouseRequest(BaseModel):
    """创建仓库请求"""
    slug: str
    name: str
    address: Optional[str] = None
    tenant_id: Optional[int] = None


class UpdateWarehouseRequest(BaseModel):
    """更新仓库请求"""
    name: Optional[str] = None
    address: Optional[str] = None
    is_disabled: Optional[bool] = None


class UserWarehouseAssignment(BaseModel):
    """用户仓库授权"""
    warehouse_ids: List[int]


# ============ Dashboard Models ============

class DashboardStats(BaseModel):
    """仪表盘统计数据"""
    total_stock: int
    today_in: int
    today_out: int
    low_stock_count: int
    material_types: int
    in_change: float
    out_change: float
    business_date: Optional[str] = None
    timezone: Optional[str] = None


class CategoryItem(BaseModel):
    """类别分布项"""
    name: str
    value: int


class WeeklyTrend(BaseModel):
    """周趋势数据"""
    dates: List[str]
    in_data: List[int]
    out_data: List[int]


class TopStock(BaseModel):
    """库存TOP10"""
    names: List[str]
    quantities: List[int]
    categories: List[str]


class LowStockItem(BaseModel):
    """库存预警项。``location`` 可空，理由同 MaterialItem。"""
    name: str
    sku: str
    category: str
    quantity: int
    safe_stock: Optional[int] = None
    location: Optional[str] = ""
    shortage: int


# ============ Material Models ============

class MaterialItem(BaseModel):
    """物料项

    ``location`` 可空：materials.location 在 metadata.py:174 没有
    nullable=False，一行库位为空就让 /api/materials/list 整页 500
    （响应序列化阶段的 ValidationError，不是业务错误）。
    """
    name: str
    sku: str
    category: str
    quantity: int
    unit: str
    safe_stock: Optional[int] = None
    location: Optional[str] = ""
    status: str
    status_text: str



class ProductStats(BaseModel):
    """产品统计数据

    ``location`` 在 materials 表里可为 NULL（metadata.py:174 未声明
    nullable=False），而这里曾声明为必填 ``str`` —— 库位为空的物料一查
    product-stats 就在响应序列化阶段 500（ValidationError，不是业务错误，
    日志里也不好认）。放宽为可空；构造侧仍 coalesce 成 ""，线上字段类型不变。
    ``sku`` 是 NOT NULL 列，保持必填。
    """
    name: str
    sku: str
    material_id: Optional[int] = None
    current_stock: int
    unit: str
    safe_stock: Optional[int] = None
    location: Optional[str] = ""
    today_in: int
    today_out: int
    in_change: float
    out_change: float
    total_in: int
    total_out: int


class ProductRecord(BaseModel):
    """产品出入库记录"""
    type: str
    quantity: int
    operator: str
    reason_category: Optional[str] = None
    reason_note: Optional[str] = None
    created_at: str
    variant: Optional[str] = None
    batch_no: Optional[str] = None


# ============ Stock Operation Models ============

class StockOperationRequest(BaseModel):
    """入库/出库请求"""
    product_name: str
    material_id: Optional[StrictInt] = Field(default=None, gt=0)  # 精确物料ID（提供时优先，严格正整数防 bool/浮点强转）
    quantity: int
    reason_category: str  # 原因分类，如 purchase/sell/lend 等
    reason_note: Optional[str] = None  # 备注详情，如借给谁
    operator: Optional[str] = "MCP系统"
    contact_id: Optional[int] = None  # 联系方ID（供应商/客户）
    location: Optional[str] = None  # 批次存放位置
    batch_no: Optional[str] = None  # 入库: 自定义批次号; 出库: 指定批次消耗
    variant: Optional[str] = None   # 变体标识（如颜色"红"），写入批次
    fuzzy: bool = True  # 是否启用模糊匹配
    warehouse_id: Optional[int] = None  # 仓库ID（写操作必填）
    location_fuzzy: bool = False  # 出库时对 location 做作用域模糊（仅 MCP 使用）
    # 反幻觉契约 第二阶段：指定 batch_no 但余量不足时，是否允许
    # "先扣完该批次 + FIFO 从其他批次补差额"。
    # 默认 False —— 必须由用户在前端/语音对话中明确确认后由 MCP 重发时置 True。
    allow_partial_fallback: bool = False
    # 入库 variant 归一不 confident 且库内有相近规格时，是否允许直接新建规格。
    # 默认 False —— 先追问用户（variant_ambiguous），确认新建后由 MCP 重发时置 True。
    allow_new_variant: bool = False
    # 实际操作人（实际执行操作的人）：人脸识别通过时由 MCP 层透传识别到的姓名
    # （face_subjects.name 快照），或由手工新增记录时填写。与 operator 独立，不参与鉴权。
    actual_operator: Optional[str] = None


class StockOperationProduct(BaseModel):
    """入库/出库操作中的产品信息"""
    name: str
    old_quantity: int
    in_quantity: Optional[int] = None
    out_quantity: Optional[int] = None
    new_quantity: int
    unit: str
    safe_stock: Optional[int] = None


class StockOperationResponse(BaseModel):
    """入库/出库响应"""
    success: bool
    operation: Optional[str] = None
    product: Optional[StockOperationProduct] = None
    message: str
    warning: Optional[str] = None
    error: Optional[str] = None


# ============ Excel Import/Export Models ============

class ImportPreviewItem(BaseModel):
    """导入预览项"""
    sku: str
    name: str
    category: Optional[str] = None
    unit: Optional[str] = None
    safe_stock: Optional[int] = None
    location: Optional[str] = None
    current_quantity: Optional[int] = None  # None表示新SKU（简化模式=物料总量，批次模式=该批次当前库存）
    import_quantity: int
    difference: int
    operation: str  # 'in' | 'out' | 'none' | 'new'
    is_new: bool = False
    # 批次相关字段
    batch_no: Optional[str] = None        # 批次号（有值=匹配已有批次，空=新批次）
    contact_name: Optional[str] = None     # 联系方名称
    contact_id: Optional[int] = None       # 解析后的联系方ID
    is_batch_new: bool = False             # 是否为新批次
    reason_category: Optional[str] = None  # 原因分类（导入确认时由前端逐行设置）
    variant: Optional[str] = None          # 变体标识（如颜色"红"、规格"大号"）


class MissingSkuItem(BaseModel):
    """缺失的SKU项"""
    sku: str
    name: str
    category: str
    current_quantity: int


class ExcelImportPreviewResponse(BaseModel):
    """Excel导入预览响应"""
    success: bool
    preview: List[ImportPreviewItem]
    new_skus: List[ImportPreviewItem]
    missing_skus: List[MissingSkuItem] = []  # 系统中有但导入文件中没有的SKU
    total_in: int
    total_out: int
    total_new: int
    total_missing: int = 0  # 缺失SKU数量
    message: str
    is_batch_mode: bool = False            # Excel 是否包含批次列
    new_contacts: List[str] = []           # 将自动创建的联系方名称
    # 公式未求值告警。openpyxl 取的是公式的**缓存结果**，文件若没被 Excel/WPS
    # 计算保存过，缓存为空 → 该格读成 None → 静默变空值。不提示的话，客户只会
    # 看到"库位莫名其妙全没了"，无从判断是自己文件的问题。
    formula_warnings: List[str] = []
    # 简化模式下同一 SKU 出现多行的告警。用户习惯用"一个 SKU 多行、每行一个库位"
    # 表达库存分布，但简化模式下每行的语义是"该 SKU 的总量应为 X"，第二行起会被
    # 当成新批次入库 —— 库存最终数字往往仍对，只有流水被污染，极难自查。
    duplicate_sku_warnings: List[str] = []


class ExcelImportConfirm(BaseModel):
    """Excel导入确认请求"""
    changes: List[ImportPreviewItem]
    operator: Optional[str] = None  # 可选，如不提供则使用当前登录用户
    reason_note: Optional[str] = None  # 全局备注（整批说明）
    confirm_new_skus: bool = False  # 是否确认创建新SKU
    confirm_disable_missing_skus: bool = False  # 是否确认禁用导入文件以外的SKU
    is_batch_mode: bool = False  # 是否为批次模式导入
    warehouse_id: Optional[int] = None  # 仓库ID（导入操作必填）


class ExcelImportResponse(BaseModel):
    """Excel导入响应"""
    success: bool
    in_count: int
    out_count: int
    new_count: int
    records_created: int
    message: str


class ManualRecordRequest(BaseModel):
    """手动新增出入库记录请求"""
    product_name: str
    type: str  # 'in' | 'out'
    quantity: int
    operator: Optional[str] = None  # 可选，如不提供则使用当前登录用户
    actual_operator: Optional[str] = None  # 实际操作人（选填，手工填写）
    reason_category: str  # 原因分类
    reason_note: Optional[str] = None  # 备注详情
    contact_id: Optional[int] = None  # 联系方ID（供应商/客户）
    location: Optional[str] = None  # 入库时可选更新库位
    batch_no: Optional[str] = None  # 入库时可选指定批次号（留空自动生成）
    variant: Optional[str] = None   # 变体标识（如颜色"红"），入库时写入批次
    warehouse_id: Optional[int] = None  # 仓库ID（写操作必填）


# ============ Pagination Models ============

class PaginatedMaterialsResponse(BaseModel):
    """物料分页响应"""
    items: List['MaterialItemWithDisabled']
    page: int
    page_size: int
    total: int
    total_pages: int


class PaginatedRecordsResponse(BaseModel):
    """进出库记录分页响应"""
    items: List['InventoryRecordItem']
    page: int
    page_size: int
    total: int
    total_pages: int


class MaterialItemWithDisabled(BaseModel):
    """物料项（含禁用状态，一行一批次）"""
    name: str
    sku: str
    category: str
    quantity: int  # 批次库存
    unit: str
    safe_stock: Optional[int] = None
    location: str  # 批次位置
    status: str  # 'normal' | 'warning' | 'danger' | 'disabled'
    status_text: str
    is_disabled: bool = False
    batch_no: Optional[str] = None
    contact_name: Optional[str] = None
    total_quantity: Optional[int] = None  # 物料总库存（所有批次之和）
    variant: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None
    # 聚合模式（group_by_sku=true）专用字段
    batch_count: Optional[int] = None  # 该物料活跃批次数
    location_mixed: Optional[bool] = None  # 批次位置是否存在多种不同值
    variant_mixed: Optional[bool] = None  # 批次变体是否存在多种不同值


class InventoryRecordItem(BaseModel):
    """进出库记录项"""
    id: int
    material_name: str
    material_sku: str
    category: str
    type: str  # 'in' | 'out'
    quantity: int
    operator: str  # 保留用于向后兼容（旧记录）
    operator_user_id: Optional[int] = None  # 关联用户ID
    operator_name: Optional[str] = None  # 从用户表获取的当前显示名称
    actual_operator: Optional[str] = None  # 实际操作人（人脸识别姓名快照或手工填写）
    reason_category: Optional[str] = None
    reason_note: Optional[str] = None
    created_at: str
    material_status: str  # 物料当前状态
    is_disabled: bool = False
    contact_id: Optional[int] = None
    contact_name: Optional[str] = None
    batch_id: Optional[int] = None
    batch_no: Optional[str] = None
    batch_details: Optional[str] = None  # 出库时的批次消耗详情
    variant: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None


class PaginatedProductRecordsResponse(BaseModel):
    """产品进出库记录分页响应"""
    items: List[ProductRecord]
    page: int
    page_size: int
    total: int
    total_pages: int


# ============ Auth Models ============

class AuthStatusResponse(BaseModel):
    """认证状态响应"""
    initialized: bool  # 系统是否已初始化（有管理员）
    logged_in: bool
    user: Optional['UserInfo'] = None
    system_mode: Optional[str] = None  # 'single_tenant' | 'multi_tenant'


class UserInfo(BaseModel):
    """用户信息"""
    id: int
    username: str
    display_name: Optional[str]
    role: str  # 'admin' | 'operate' | 'view'
    tenant_id: Optional[int] = None
    warehouse_id: Optional[int] = None


class SetupRequest(BaseModel):
    """首次设置请求"""
    username: str
    password: str
    display_name: Optional[str] = None


class LoginRequest(BaseModel):
    """登录请求"""
    username: str
    password: str


class LoginResponse(BaseModel):
    """登录响应"""
    success: bool
    message: str
    user: Optional[UserInfo] = None
    is_first_login: bool = False


# ============ Registration Models ============

class VerifyDeviceRequest(BaseModel):
    """设备验证请求"""
    device_id: str


class VerifyDeviceResponse(BaseModel):
    """设备验证响应"""
    authorized: bool
    registered: bool
    tenant_name: Optional[str] = None


class RegisterRequest(BaseModel):
    """注册请求"""
    device_id: str
    username: str
    password: str
    display_name: Optional[str] = None


class ResetPasswordRequest(BaseModel):
    """重置密码请求"""
    device_id: str
    username: str
    new_password: str


class CreateUserRequest(BaseModel):
    """创建用户请求"""
    username: str
    password: str
    display_name: Optional[str] = None
    role: str = 'view'  # 'admin' | 'operate' | 'view'
    tenant_id: Optional[int] = None


class UpdateUserRequest(BaseModel):
    """更新用户请求"""
    username: Optional[str] = None
    display_name: Optional[str] = None
    role: Optional[str] = None
    password: Optional[str] = None
    is_disabled: Optional[bool] = None


class UserListItem(BaseModel):
    """用户列表项"""
    id: int
    username: str
    display_name: Optional[str]
    role: str
    is_disabled: bool
    created_at: str
    tenant_id: Optional[int] = None
    warehouse_ids: Optional[List[int]] = None  # 授权仓库ID列表
    warehouse_names: Optional[List[str]] = None  # 授权仓库名称列表


# ============ API Key Models ============

class CreateApiKeyRequest(BaseModel):
    """创建API密钥请求"""
    name: str
    role: str = 'operate'  # 'admin' | 'operate' | 'view'
    warehouse_id: Optional[int] = None  # 仓库ID（NULL=全局）


class UpdateApiKeyRequest(BaseModel):
    """API密钥修改请求（PATCH）。

    只允许改仓库绑定与启停：name / role / key_hash 一律不可改（改角色等于
    权限提升，改 key_hash 等于换密钥，两者都应重新建 Key）。
    ``enabled`` 与 ``disabled`` 是同一个开关的两种写法，二选一。
    """
    warehouse_id: Optional[int] = None
    enabled: Optional[bool] = None
    disabled: Optional[bool] = None


class ApiKeyStatusRequest(BaseModel):
    """API密钥状态请求"""
    disabled: bool


class ApiKeyResponse(BaseModel):
    """API密钥响应（只在创建时返回完整密钥）"""
    id: int
    name: str
    role: str
    key: Optional[str] = None  # 只在创建时返回
    created_at: str
    last_used_at: Optional[str] = None


class ApiKeyListItem(BaseModel):
    """API密钥列表项"""
    id: int
    name: str
    role: str
    is_disabled: bool
    created_at: str
    last_used_at: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None


# ============ Contact Models ============

class ContactBase(BaseModel):
    """联系方基础信息"""
    name: str
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    is_supplier: bool = False
    is_customer: bool = False
    notes: Optional[str] = None


class CreateContactRequest(ContactBase):
    """创建联系方请求"""
    tenant_id: Optional[int] = None  # 仅全局 admin 跨租户建联系方时使用


class UpdateContactRequest(BaseModel):
    """更新联系方请求"""
    name: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    is_supplier: Optional[bool] = None
    is_customer: Optional[bool] = None
    notes: Optional[str] = None
    is_disabled: Optional[bool] = None


class ContactItem(BaseModel):
    """联系方项"""
    id: int
    name: str
    address: Optional[str]
    phone: Optional[str]
    email: Optional[str]
    is_supplier: bool
    is_customer: bool
    notes: Optional[str]
    is_disabled: bool
    created_at: str


class ContactListItem(BaseModel):
    """联系方列表项（简化版，用于下拉选择）"""
    id: int
    name: str
    is_supplier: bool
    is_customer: bool


class PaginatedContactsResponse(BaseModel):
    """联系方分页响应"""
    items: List[ContactItem]
    page: int
    page_size: int
    total: int
    total_pages: int


# ============ Batch Models ============

class BatchInfo(BaseModel):
    """批次信息（入库时返回）"""
    batch_no: str
    batch_id: int
    quantity: int
    variant: Optional[str] = None


class BatchConsumption(BaseModel):
    """批次消耗详情（出库时返回）"""
    batch_no: str
    batch_id: int
    quantity: int  # 从该批次消耗的数量
    remaining: int  # 该批次剩余数量
    variant: Optional[str] = None


class StockInResponse(BaseModel):
    """入库响应（含批次信息）"""
    success: bool
    operation: Optional[str] = None
    product: Optional[StockOperationProduct] = None
    batch: Optional[BatchInfo] = None
    message: str
    warning: Optional[str] = None
    error: Optional[str] = None
    resolved_from: Optional[str] = None  # 模糊匹配时原始查询文本
    candidates: Optional[list] = None  # 模糊匹配候选列表
    can_create_new_variant: Optional[bool] = None  # variant_ambiguous 时是否允许以 allow_new_variant=True 新建规格


class StockOutResponse(BaseModel):
    """出库响应（含批次消耗详情）"""
    success: bool
    operation: Optional[str] = None
    product: Optional[StockOperationProduct] = None
    batch_consumptions: Optional[List[BatchConsumption]] = None
    message: str
    warning: Optional[str] = None
    error: Optional[str] = None
    resolved_from: Optional[str] = None  # 模糊匹配时原始查询文本
    candidates: Optional[list] = None  # 模糊匹配候选列表
    # 反幻觉契约 第二阶段：batch_insufficient_stock 失败时填充，
    # 让 MCP 包装器据此生成 speak_ask 并设置 retry_hint。
    batch_no_requested: Optional[str] = None  # 用户原本指定的批次号
    batch_available: Optional[int] = None     # 该批次实际余量
    shortfall: Optional[int] = None           # 缺多少
    can_fallback: Optional[bool] = None       # 其他批次是否够补差额
    fallback_total_available: Optional[int] = None  # 其他批次合计可用


class BatchMoveRequest(BaseModel):
    """批次库位移动请求

    支持整批移位（quantity 留空或等于批次余量）和部分数量移位（拆分新批次）。
    """
    batch_no: str                                # 源批次号
    new_location: str                            # 目标库位
    quantity: Optional[int] = None               # 移位数量；None 表示整批
    from_location: Optional[str] = None          # 可选：源库位校验
    product_name: Optional[str] = None           # 可选：物料名校验
    operator: Optional[str] = "MCP系统"
    warehouse_id: Optional[int] = None


class BatchMoveResponse(BaseModel):
    """批次库位移动响应"""
    success: bool
    operation: Optional[str] = None
    moved_quantity: Optional[int] = None
    source_batch: Optional[BatchInfo] = None     # 源批次（移位后剩余）
    target_batch: Optional[BatchInfo] = None     # 目标批次（同批次或拆分出的新批次）
    from_location: Optional[str] = None
    to_location: Optional[str] = None
    full_move: Optional[bool] = None
    message: str
    error: Optional[str] = None


class BatchDetailItem(BaseModel):
    """按批次号查询的批次详情（含已耗尽批次）"""
    batch_no: str
    quantity: int
    initial_quantity: int
    location: Optional[str] = None
    variant: Optional[str] = None
    is_exhausted: bool
    material_name: str
    material_sku: Optional[str] = None
    unit: str
    warehouse_name: Optional[str] = None
    contact_name: Optional[str] = None
    created_at: str


class BatchDetailResponse(BaseModel):
    """按批次号查询响应"""
    success: bool
    batch: Optional[BatchDetailItem] = None
    message: str
    error: Optional[str] = None
    shortfall: Optional[int] = None           # 缺多少
    can_fallback: Optional[bool] = None       # 其他批次是否够补差额
    fallback_total_available: Optional[int] = None  # 其他批次合计可用


class BatchItem(BaseModel):
    """批次列表项"""
    id: int
    batch_no: str
    material_id: int
    material_name: str
    quantity: int
    initial_quantity: int
    contact_id: Optional[int] = None
    contact_name: Optional[str] = None
    is_exhausted: bool
    created_at: str
    variant: Optional[str] = None


class OperatorListItem(BaseModel):
    """操作员列表项（用于筛选下拉）"""
    user_id: int
    username: str
    display_name: Optional[str]


# ============ Database Management Models ============

class DatabaseClearRequest(BaseModel):
    """清空数据库请求"""
    confirm: bool
    target_tenant_id: Optional[int] = None  # 全局 admin 必须显式指定目标租户


class InventoryResetRequest(BaseModel):
    """清空库存数据请求。

    与 DatabaseClearRequest 的区别：只删业务数据（物料/批次/出入库记录/批次消耗），
    不动仓库、联系方、用户、API Key 与 MCP 连接的仓库绑定。
    """
    confirm: bool
    warehouse_id: Optional[int] = None      # 不传 = 目标租户下的所有仓库
    target_tenant_id: Optional[int] = None  # 全局 admin 必须显式指定目标租户


class DatabaseOperationResponse(BaseModel):
    """数据库操作响应"""
    success: bool
    message: str
    details: Optional[dict] = None


# ============ MCP Connection Models ============

class CreateMCPConnectionRequest(BaseModel):
    """创建MCP连接请求"""
    name: str
    mcp_endpoint: str
    role: str = 'operate'  # 'admin' | 'operate' | 'view'
    auto_start: bool = True
    warehouse_id: Optional[int] = None  # 仓库ID（关联的MCP代理归属仓库）
    device_id: Optional[str] = None  # Legacy: 旧版设备级绑定字段；新配置以 mcp_endpoint 代表云端智能体入口
    # 外部 ERP 模式：绑定的是**对方系统**的租户/仓库编码，原样存原样传，
    # 不在本地建对应行。自有模式下这两个为空、继续用 warehouse_id。
    external_tenant_id: Optional[str] = None
    external_warehouse_id: Optional[str] = None


class UpdateMCPConnectionRequest(BaseModel):
    """更新MCP连接请求"""
    name: Optional[str] = None
    mcp_endpoint: Optional[str] = None
    role: Optional[str] = None  # 'admin' | 'operate' | 'view'
    auto_start: Optional[bool] = None
    warehouse_id: Optional[int] = None
    device_id: Optional[str] = None  # Legacy: 旧版设备级绑定字段；新配置以 mcp_endpoint 代表云端智能体入口
    # 外部 ERP 模式：绑定的是**对方系统**的租户/仓库编码，原样存原样传，
    # 不在本地建对应行。自有模式下这两个为空、继续用 warehouse_id。
    external_tenant_id: Optional[str] = None
    external_warehouse_id: Optional[str] = None


class MCPConnectionItem(BaseModel):
    """MCP连接列表项"""
    id: str
    name: str
    mcp_endpoint: str
    role: str = 'operate'
    auto_start: bool
    status: str  # stopped | running | error
    websocket_status: str = 'not_started'  # not_started | connecting | connected | disconnected | error
    websocket_error: Optional[str] = None
    error_message: Optional[str] = None
    restart_count: int = 0
    debug_mode: bool = False
    pid: Optional[int] = None
    uptime_seconds: Optional[int] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None
    tenant_id: Optional[int] = None
    tenant_name: Optional[str] = None
    device_id: Optional[str] = None
    # 外部 ERP 模式：绑定的是**对方系统**的租户/仓库编码，原样存原样传，
    # 不在本地建对应行。自有模式下这两个为空、继续用 warehouse_id。
    external_tenant_id: Optional[str] = None
    external_warehouse_id: Optional[str] = None


class MCPConnectionResponse(BaseModel):
    """MCP连接操作响应"""
    success: bool
    message: str
    connection: Optional[MCPConnectionItem] = None


# ============ MCP Agent Device (一对多子表) Models ============

class MCPAgentDeviceCreateRequest(BaseModel):
    """新增智能体下挂的物理设备请求。

    一个智能体（mcp_connection）下可挂多个物理设备，每个设备配 LAN IP，
    供后续云端下发人脸库到设备使用。ip 必填，port 默认 80。
    """
    device_id: Optional[str] = None  # 物理设备标识（MAC/序列号），同一智能体下不可重复
    name: Optional[str] = None
    ip: str
    port: int = 80
    model_tag: Optional[str] = None  # 设备 NPU embedding 模型标签（下发时按它过滤人脸库）
    face_enabled: bool = False       # opt-in 人脸：是否向该设备下发人脸库
    last_seen: Optional[str] = None


class MCPAgentDeviceUpdateRequest(BaseModel):
    """更新智能体下挂物理设备请求（所有字段可选，仅更新提供的字段）。"""
    device_id: Optional[str] = None
    name: Optional[str] = None
    ip: Optional[str] = None
    port: Optional[int] = None
    model_tag: Optional[str] = None
    face_enabled: Optional[bool] = None
    last_seen: Optional[str] = None


# ============ Fuzzy Match Models ============

class FuzzyMatchCandidate(BaseModel):
    """模糊匹配候选项"""
    name: str
    score: float
    entity_type: str  # "material" | "contact" | "operator"
    entity_id: int
    extra: Optional[dict] = None



class FuzzyMatchResponse(BaseModel):
    """模糊匹配响应"""
    query: str
    candidates: List[FuzzyMatchCandidate]
    best_match: Optional[FuzzyMatchCandidate] = None
    confident: bool
    message: str
