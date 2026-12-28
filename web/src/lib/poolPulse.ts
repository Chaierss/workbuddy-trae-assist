import { ref } from "vue";

/**
 * 号池巡检的「上次结论」。
 *
 * 巡检结果本来就是页面级数据，但侧栏要长期显示一行摘要（刷新页面 / 切到其它
 * 页面都还在），所以只把计数与时间落一份到本地存储。
 *
 * 边界：只存计数与时间，账号名 / 凭据一律不落这里。
 */

export interface PoolCheckupSummary {
  /** 巡检完成时间（后端给的本地时区 ISO）。 */
  at: string;
  /** 这次巡检覆盖的账号数。 */
  accounts: number;
  /** 需要处理的问题条数。 */
  issues: number;
}

const STORAGE_KEY = "chaierww.last-checkup";

function readStored(): PoolCheckupSummary | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const data = JSON.parse(raw) as Partial<PoolCheckupSummary>;
    if (typeof data.at !== "string" || !data.at) return null;
    return {
      at: data.at,
      accounts: Number(data.accounts) || 0,
      issues: Number(data.issues) || 0,
    };
  } catch {
    return null;
  }
}

/** 最近一次号池巡检的结论：号池页写，侧栏读。 */
export const lastCheckup = ref<PoolCheckupSummary | null>(readStored());

/** 记一次巡检结果。只留摘要，不存明细。 */
export function rememberCheckup(summary: PoolCheckupSummary): void {
  lastCheckup.value = summary;
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(summary));
  } catch {
    // 存不下只影响下次启动时侧栏里的「上次巡检」，不影响巡检本身。
  }
}
