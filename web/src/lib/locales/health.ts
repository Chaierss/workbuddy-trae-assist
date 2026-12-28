/**
 * 健康中心文案。
 *
 * 事件标题 / 明细由后端按本地事实生成（与概览待处理同一口径），这里只放
 * 页面骨架、状态名、筛选与按钮文案；不要在前端再写一份事件标题。
 */
export const healthZh = {
  "nav.health": "健康中心",

  "health.title": "健康中心",
  "health.subtitle":
    "上游结构、登录态、号池供给、活动与计划任务的异常都在这里收成一条事件流；能处置的直接处置，处理完信号消失会自动归档。",
  "health.refresh": "刷新事件",
  "health.loadError": "事件流读取失败：{error}",

  "health.summary.unhandled": "未处理",
  "health.summary.high": "高优先",
  "health.summary.warn": "需关注",
  "health.summary.resolved": "已解决",
  "health.summary.auto": "近 24 小时自动处置：成功 {ok} · 失败 {failed}（最近 {time}）",
  "health.auto.detail": "查看明细",
  "health.auto.hide": "收起明细",
  "health.auto.empty": "最近没有自动处置记录。",
  "health.auto.ok": "成功",
  "health.auto.failed": "失败",
  "health.auto.runNow": "立即处置",
  "health.auto.running": "处置中",
  "health.auto.runDone": "已执行一轮自动处置",

  "health.filter.active": "未解决",
  "health.filter.resolved": "已解决",
  "health.filter.all": "全部",
  "health.filter.kind": "类别",
  "health.filter.allKinds": "全部类别",
  "health.filter.auto": "可自动处理 {count}",
  "health.filter.retryFailed": "补跑未成功 {count}",
  "health.filter.account": "账号",
  "health.filter.allAccounts": "全部账号",
  "health.filter.clear": "清除筛选",
  "health.filter.group.credential": "凭据与登录",
  "health.filter.group.activity": "活动失败",
  "health.filter.group.supply": "号池供给",
  "health.filter.group.compat": "上游结构",
  "health.filter.group.schedule": "计划任务",

  "health.baseline.title": "系统基线",
  "health.baseline.supply": "号池供给",
  "health.baseline.compat": "上游兼容",

  "health.kind.compat_changed": "上游结构",
  "health.kind.login_invalid": "登录失效",
  "health.kind.login_blocked": "设备绑定",
  "health.kind.login_expiring": "登录待续期",
  "health.kind.credential_expired": "凭据已失效",
  "health.kind.credential_expiring": "凭据待续期",
  "health.kind.credential_stalled": "续期失败",
  "health.kind.credential_relogin": "需重登",
  "health.kind.pool_supply": "号池供给",
  "health.kind.activity_failed": "活动失败",
  "health.kind.schedule_failed": "计划任务",

  "health.severity.high": "高",
  "health.severity.warn": "中",
  "health.severity.info": "低",

  "health.state.open": "待处理",
  "health.state.acked": "已确认",
  "health.state.snoozed": "稍后提醒",
  "health.state.resolved": "已解决",

  "health.action.ack": "确认",
  "health.action.snooze": "稍后提醒",
  "health.action.detail": "处置记录",
  "health.action.bulkAck": "批量确认",
  "health.action.bulkSnooze": "批量稍后提醒",
  "health.action.bulkAct": "批量处置",
  "health.action.bulkActHint":
    "对选中的每条事件执行它登记的第一个处置动作；跳转类动作会跳过",
  "health.action.selectAll": "全选未解决",
  "health.action.selected": "已选 {count} 条",
  "health.action.clear": "清空选择",

  "health.snooze.1h": "1 小时",
  "health.snooze.24h": "24 小时",
  "health.snooze.72h": "3 天",

  "health.done": "处置完成：{message}",
  "health.bulkDone": "已处理 {done} 条，跳过 {skipped} 条",
  "health.bulkActNone": "选中的事件没有可自动执行的处置动作",
  "health.bulkActDone": "已处置 {done} 条，失败 {failed} 条，跳过 {skipped} 条",
  "health.actionError": "处置失败：{error}",

  "health.evidence.account": "账号",
  "health.evidence.expiresAt": "到期时间",
  "health.evidence.failures": "连续失败",
  "health.evidence.fingerprint": "结构指纹",
  "health.evidence.version": "客户端版本",
  "health.evidence.task": "计划任务",
  "health.evidence.activity": "活动",
  "health.evidence.healthy": "健康账号",
  "health.evidence.creditsDays": "库存天数",

  "health.audit.empty": "还没有处置记录",
  "health.audit.auto": "自动",

  "health.retry.waiting": "已自动补跑 {count} 次，{time} 后可再次自动补跑；手动点「重跑这一项」不受这个间隔限制。",
  "health.retry.due": "已自动补跑 {count} 次，下一轮自动处置会再试一次；也可以现在手动重跑。",

  "health.empty.active.title": "没有待处理的异常",
  "health.empty.active.desc": "上游结构、登录态、号池供给与活动都正常；有变化会自动出现在这里。",
  "health.empty.resolved.title": "还没有已解决事件",
  "health.empty.resolved.desc": "信号消失后事件会自动归档，保留最近 30 天。",

  "overview.health.title": "健康中心有 {count} 条待处理",

  "settings.health.title": "健康中心自动处置",
  "settings.health.desc": "默认开启：只续期到期凭据、补跑当天失败活动，不切号、不删资料；两项都会实际打上游，不想自动执行可以在这里关掉。",
  "settings.health.refreshTitle": "到期自动续期",
  "settings.health.refreshDesc": "对已过期或 24 小时内到期的号自动续期一次；每轮最多 3 个，避免集中触发风控。",
  "settings.health.rerunTitle": "失败活动自动补跑",
  "settings.health.rerunDesc":
    "失败项当日会自动补跑，同一项 24 小时最多一次；补跑成功即标记已解决，仍失败则保留并记下尝试次数。",

  "schedule.healthAutoTitle": "健康自动处置",
  "schedule.healthAutoDesc": "按常规设置里的两个开关，自动续期到期号与补跑失败活动。",
  "schedule.upstreamTitle": "上游结构探测",
  "schedule.upstreamDesc": "只读记录客户端版本与登录态结构指纹，结构变化时提示确认。",
  "schedule.poolTitle": "号池供给聚合",
  "schedule.poolDesc": "纯本地计算健康数与库存天数，低于阈值时在概览提示补给。",
  "schedule.sessionTitle": "会话镜像采集",
  "schedule.sessionDesc": "只读采集当前登录号的会话镜像，不写客户端。",
};

export const healthEn: Record<keyof typeof healthZh, string> = {
  "nav.health": "Health",

  "health.title": "Health center",
  "health.subtitle":
    "Upstream structure, login state, pool supply, activities and scheduled tasks all feed one event stream. Act on what you can; events archive automatically once the signal clears.",
  "health.refresh": "Refresh",
  "health.loadError": "Could not load events: {error}",

  "health.summary.unhandled": "Unhandled",
  "health.summary.high": "High priority",
  "health.summary.warn": "Needs attention",
  "health.summary.resolved": "Resolved",
  "health.summary.auto": "Auto-handled in 24h: {ok} ok · {failed} failed (last {time})",
  "health.auto.detail": "Show details",
  "health.auto.hide": "Hide details",
  "health.auto.empty": "No automatic handling recorded recently.",
  "health.auto.ok": "OK",
  "health.auto.failed": "Failed",
  "health.auto.runNow": "Run now",
  "health.auto.running": "Running",
  "health.auto.runDone": "Ran one round of automatic handling",

  "health.filter.active": "Unresolved",
  "health.filter.resolved": "Resolved",
  "health.filter.all": "All",
  "health.filter.kind": "Category",
  "health.filter.allKinds": "All categories",
  "health.filter.auto": "Auto-handled ({count})",
  "health.filter.retryFailed": "Retry unsuccessful ({count})",
  "health.filter.account": "Account",
  "health.filter.allAccounts": "All accounts",
  "health.filter.clear": "Clear filters",
  "health.filter.group.credential": "Credentials & sign-in",
  "health.filter.group.activity": "Activity failures",
  "health.filter.group.supply": "Pool supply",
  "health.filter.group.compat": "Upstream structure",
  "health.filter.group.schedule": "Scheduled tasks",

  "health.baseline.title": "System baseline",
  "health.baseline.supply": "Pool supply",
  "health.baseline.compat": "Upstream compatibility",

  "health.kind.compat_changed": "Upstream structure",
  "health.kind.login_invalid": "Login invalid",
  "health.kind.login_blocked": "Device binding",
  "health.kind.login_expiring": "Login due soon",
  "health.kind.credential_expired": "Credential invalid",
  "health.kind.credential_expiring": "Credential due soon",
  "health.kind.credential_stalled": "Refresh failing",
  "health.kind.credential_relogin": "Re-sign-in required",
  "health.kind.pool_supply": "Pool supply",
  "health.kind.activity_failed": "Activity failed",
  "health.kind.schedule_failed": "Scheduled task",

  "health.severity.high": "High",
  "health.severity.warn": "Medium",
  "health.severity.info": "Low",

  "health.state.open": "Open",
  "health.state.acked": "Acknowledged",
  "health.state.snoozed": "Snoozed",
  "health.state.resolved": "Resolved",

  "health.action.ack": "Acknowledge",
  "health.action.snooze": "Snooze",
  "health.action.detail": "Action log",
  "health.action.bulkAck": "Acknowledge selected",
  "health.action.bulkSnooze": "Snooze selected",
  "health.action.bulkAct": "Handle selected",
  "health.action.bulkActHint":
    "Runs the first registered action of each selected event; navigation-only actions are skipped",
  "health.action.selectAll": "Select all unresolved",
  "health.action.selected": "{count} selected",
  "health.action.clear": "Clear selection",

  "health.snooze.1h": "1 hour",
  "health.snooze.24h": "24 hours",
  "health.snooze.72h": "3 days",

  "health.done": "Done: {message}",
  "health.bulkDone": "Handled {done}, skipped {skipped}",
  "health.bulkActNone": "The selected events have no auto-runnable action",
  "health.bulkActDone": "Handled {done}, failed {failed}, skipped {skipped}",
  "health.actionError": "Action failed: {error}",

  "health.evidence.account": "Account",
  "health.evidence.expiresAt": "Expires at",
  "health.evidence.failures": "Consecutive failures",
  "health.evidence.fingerprint": "Structure fingerprint",
  "health.evidence.version": "Client version",
  "health.evidence.task": "Scheduled task",
  "health.evidence.activity": "Activity",
  "health.evidence.healthy": "Healthy accounts",
  "health.evidence.creditsDays": "Days of stock",

  "health.audit.empty": "No actions yet",
  "health.audit.auto": "Automatic",

  "health.retry.waiting":
    "Auto-retried {count}× · next automatic retry after {time}. Clicking “Retry this item” is not limited by that interval.",
  "health.retry.due":
    "Auto-retried {count}× · the next automatic pass will try again. You can also retry it manually now.",

  "health.empty.active.title": "Nothing needs attention",
  "health.empty.active.desc":
    "Upstream structure, login state, pool supply and activities look healthy. New changes will appear here.",
  "health.empty.resolved.title": "No resolved events yet",
  "health.empty.resolved.desc":
    "Events archive automatically once their signal clears; the last 30 days are kept.",

  "overview.health.title": "{count} health events need attention",
  "settings.health.title": "Automatic remediation",
  "settings.health.desc":
    "On by default: refreshes expiring credentials and retries today's failed activities only — no account switching, no data deletion. Both hit the upstream; turn them off here if you'd rather act manually.",
  "settings.health.refreshTitle": "Refresh expiring credentials",
  "settings.health.refreshDesc":
    "Refresh credentials that expired or expire within 24 hours, up to 3 accounts per run to avoid rate limits.",
  "settings.health.rerunTitle": "Re-run failed activities",
  "settings.health.rerunDesc":
    "Failed items are retried automatically the same day, at most once per 24 hours; a successful retry resolves the event, a failed one keeps it with the attempt count.",

  "schedule.healthAutoTitle": "Automatic remediation",
  "schedule.healthAutoDesc":
    "Refresh expiring credentials and retry failed activities according to the two switches in General settings.",
  "schedule.upstreamTitle": "Upstream structure probe",
  "schedule.upstreamDesc":
    "Read-only record of client version and login-state structure; reports changes for confirmation.",
  "schedule.poolTitle": "Pool supply aggregation",
  "schedule.poolDesc":
    "Local-only aggregation of healthy accounts and days of stock; warns when below thresholds.",
  "schedule.sessionTitle": "Session mirror capture",
  "schedule.sessionDesc":
    "Read-only capture of the currently signed-in account's session mirror; never writes the client.",
};
