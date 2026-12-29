// ============ 前端时间与时区工具 ============

function pad2(n) {
  return String(n).padStart(2, '0');
}

function pad4(n) {
  return String(n).padStart(4, '0');
}

function isValidCalendarDate(y, m, d) {
  if (!Number.isInteger(y) || !Number.isInteger(m) || !Number.isInteger(d)) return false;
  if (m < 1 || m > 12 || d < 1 || d > 31) return false;
  const probe = new Date(0);
  probe.setUTCFullYear(y, m - 1, d);
  probe.setUTCHours(0, 0, 0, 0);
  return (
    probe.getUTCFullYear() === y &&
    probe.getUTCMonth() === m - 1 &&
    probe.getUTCDate() === d
  );
}

/**
 * 获取浏览器当前 IANA 时区名（如 'Asia/Shanghai'），失败时回退 'UTC'。
 */
export function getBrowserTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/**
 * 返回浏览器本地自然日 YYYY-MM-DD（避免 toISOString() 在东八区 00:00-08:00 退回昨天）。
 */
export function getLocalDateString(date = new Date()) {
  const d = date instanceof Date ? date : new Date(date);
  if (Number.isNaN(d.getTime())) return '';
  return `${pad4(d.getFullYear())}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

/**
 * 将后端返回的 UTC 时间戳解析为 Date：
 * - 标准 ISO 8601（带 Z 或 +/-HH:MM 偏移）直接解析
 * - 兼容历史无后缀字符串（YYYY-MM-DD HH:mm:ss[.ffffff] 或 YYYY-MM-DDTHH:mm:ss）按 UTC 解释
 */
export function parseUtcDate(value) {
  if (value === null || value === undefined || value === '') return null;
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value;
  }
  const raw = String(value).trim();
  if (!raw) return null;

  // 若仅为 YYYY-MM-DD，按纯日期原样处理（不做时区偏移，避免日期跳变，并校验日历溢出与两位数年份）
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    const [y, m, d] = raw.split('-').map(Number);
    if (!isValidCalendarDate(y, m, d)) return null;
    const dt = new Date(0);
    dt.setFullYear(y, m - 1, d);
    dt.setHours(0, 0, 0, 0);
    return dt;
  }

  // 完整时间戳同样先校验 YYYY-MM-DD 合法性，防止 2026-02-30T04:00:00Z 被 Date 静默进位到 03-02
  const datePrefix = /^(\d{4})-(\d{2})-(\d{2})(?:[T\s]|$)/.exec(raw);
  if (datePrefix) {
    const [, yStr, mStr, dStr] = datePrefix;
    if (!isValidCalendarDate(Number(yStr), Number(mStr), Number(dStr))) {
      return null;
    }
  }

  let normalized = raw.includes('T') ? raw : raw.replace(' ', 'T');
  // 去掉超过 3 位的小数秒（部分浏览器对 6 位微秒解析不稳定）
  normalized = normalized.replace(/(\.\d{3})\d+/, '$1');
  // 无显式时区后缀时按 UTC 解释
  if (!/(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(normalized)) {
    normalized += 'Z';
  }
  const parsed = new Date(normalized);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

/**
 * 格式化为浏览器本地 YYYY-MM-DD HH:mm:ss；空值返回 '-'。
 */
export function formatDateTime(value) {
  if (value === null || value === undefined || value === '') return '-';
  const d = parseUtcDate(value);
  if (!d) return String(value);
  return (
    `${pad4(d.getFullYear())}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ` +
    `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`
  );
}

/**
 * 格式化为浏览器本地 YYYY-MM-DD；空值返回 '-'。
 */
export function formatDate(value) {
  if (value === null || value === undefined || value === '') return '-';
  const d = parseUtcDate(value);
  if (!d) return String(value);
  return `${pad4(d.getFullYear())}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}
