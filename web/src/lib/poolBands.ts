import { t, type MessageKey } from "./i18n";

/**
 * 可调度分档的展示口径（卡片徽标 / 洞察面板 / 策略筛选共用一份）。
 *
 * 判定本身在后端 `pool_insight.score_account`：前端只负责把 `band` 与
 * `reasons[].code` 翻译成人话，不在这里重算分数 —— 两套算法必然漂移。
 */

export const BAND_ORDER = ["primary", "backup", "watch", "cooling"] as const;
export type Band = (typeof BAND_ORDER)[number];

export const BAND_LABEL: Record<Band, MessageKey> = {
  primary: "accounts.band.primary",
  backup: "accounts.band.backup",
  watch: "accounts.band.watch",
  cooling: "accounts.band.cooling",
};

/** 徽标配色：主力用品牌色，冷却用危险色，中间两档降饱和。 */
export const BAND_TONE: Record<Band, string> = {
  primary: "border border-brand/25 bg-brand-soft text-brand-dark",
  backup: "border border-line bg-line-soft text-ink-soft",
  watch: "border border-warn/30 bg-warn-soft text-warn",
  cooling: "border border-danger/25 bg-danger-soft text-danger",
};

/** 扣分原因：后端只给 code，文案在这里；未知 code 原样显示，不编一句安慰话。 */
const REASON_LABEL: Record<string, MessageKey> = {
  unavailable: "accounts.band.reason.unavailable",
  excluded: "accounts.band.reason.excluded",
  isolated: "accounts.band.reason.isolated",
  exhausted: "accounts.band.reason.exhausted",
  cooling: "accounts.band.reason.cooling",
  authPaused: "accounts.band.reason.authPaused",
  expiring24h: "accounts.band.reason.expiring24h",
  expired: "accounts.band.reason.expired",
  expiring7d: "accounts.band.reason.expiring7d",
  lowCredits: "accounts.band.reason.lowCredits",
  creditsLowDays: "accounts.band.reason.creditsLowDays",
  lowSuccessRate: "accounts.band.reason.lowSuccessRate",
};

export function reasonLabel(code: string): string {
  const key = REASON_LABEL[code];
  return key ? t(key) : code;
}
