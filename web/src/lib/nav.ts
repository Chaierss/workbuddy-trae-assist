import type { Component } from "vue";
import {
  Activity,
  HeartPulse,
  Network,
  Settings,
  Sparkles,
  Users,
} from "lucide-vue-next";
import type { MessageKey } from "./i18n";
import { modulePathOf } from "./routePath";

/**
 * 主导航目的地的唯一登记处：侧栏、命令面板、快捷键都读这一份，
 * 避免「页面清单 + 文案」在三处各写一遍、改一处漏两处。
 *
 * 这里存的是**词条 key**而不是译文：模块级常量只求值一次，放 `t()` 会导致切语言不更新。
 */
export interface NavDestination {
  key: string;
  labelKey: MessageKey;
  /** 不带作用域前缀的短路径；实际跳转地址由 `scopedPath()` 补前缀。 */
  path: string;
  icon: Component;
  /** 侧栏分组：账号 / 运营 / 运维。命令面板不需要，故为可选。 */
  section?: NavSection;
  /**
   * 命令面板的补充检索词：英文名、拼音全拼、拼音首字母。
   * 中文用户习惯敲 `hc` 找号池、敲 `sz` 找设置，只靠 label 的子串匹配找不到。
   */
  keywords?: string[];
}

export type NavSection = "workbench" | "ops" | "infra";

export const NAV_DESTINATIONS: NavDestination[] = [
  {
    key: "accounts",
    labelKey: "nav.accounts",
    path: "/accounts",
    icon: Users,
    section: "workbench",
    // 号池是首页：工作台下线后，旧用户敲「工作台 / overview / home」也应落到这里。
    keywords: [
      "accounts",
      "account",
      "pool",
      "haochi",
      "hc",
      "overview",
      "workbench",
      "home",
      "gongzuotai",
      "gzt",
    ],
  },
  {
    key: "activity",
    labelKey: "nav.activity",
    path: "/activity",
    icon: Sparkles,
    section: "ops",
    keywords: ["activity", "activities", "campaign", "huodong", "hd"],
  },
  {
    key: "usage",
    labelKey: "nav.usage",
    path: "/usage",
    icon: Activity,
    section: "ops",
    keywords: ["usage", "stats", "yongliang", "yl"],
  },
  // 健康中心跨平台（号池供给与上游结构都是全局信号），因此不带作用域前缀。
  {
    key: "health",
    labelKey: "nav.health",
    path: "/health",
    icon: HeartPulse,
    section: "infra",
    keywords: ["health", "doctor", "jiankang", "jk"],
  },
  {
    key: "gateway",
    labelKey: "nav.gateway",
    path: "/gateway",
    icon: Network,
    section: "infra",
    keywords: ["gateway", "api", "wangguan", "wg"],
  },
];

/** 侧栏头像下拉里的那一项，命令面板一并收录。 */
export const SETTINGS_DESTINATION: NavDestination = {
  key: "settings",
  labelKey: "nav.settings",
  path: "/settings",
  icon: Settings,
  keywords: ["settings", "preferences", "config", "shezhi", "sz"],
};

/**
 * 由地址反查导航目的地。作用域前缀与 query 都忽略，所以
 * `/s/workbuddy-cn/usage?range=7` 与 `/usage` 得到同一项。
 * 用途：「返回 XXX」这类需要直接说出目标页面名的文案。
 */
export function destinationOf(location: string): NavDestination | null {
  const path = modulePathOf(location);
  return NAV_DESTINATIONS.find((item) => item.path === path) ?? null;
}
