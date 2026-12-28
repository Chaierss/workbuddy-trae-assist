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

  "health.ops.title": "系统状态",
  "health.ops.unknown": "暂不可查",
  "health.ops.generatedAt": "更新于 {at}",
  "health.ops.schedule": "计划任务",
  "health.ops.scheduleEnabled": "已启用 {enabled}/{total}",
  "health.ops.scheduleNext": "下次 {at}",
  "health.ops.scheduleNone": "暂无待执行",
  "health.ops.credentials": "凭据到期",
  "health.ops.credentialBuckets": "24h {in24h} · 72h {in72h} · 7d {in7d}",
  "health.ops.credentialExpired": "已过期 {expired}",
  "health.ops.pool": "供给与隔离",
  "health.ops.poolHealthy": "健康 {healthy}/{accounts}",
  "health.ops.poolIsolated": "网关隔离 {isolated}",
  "health.ops.activities": "今日活动",
  "health.ops.activitiesDone": "完成 {ok} · 失败 {failed}",
  "health.ops.activitiesSkipped": "跳过 {skipped}",
  "health.ops.gateway": "网关",
  "health.ops.gatewayRate": "成功率 {rate}",
  "health.ops.gatewayRequests": "请求 {requests} · 错误 {errors}",
  "health.ops.storage": "存储",
  "health.ops.storageLogs": "日志错误 {errors}",
  "health.ops.unavailable": "这些子项暂时取不到：{items}",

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
  "health.action.bulkActAll": "处置全部可自动项 {count} 条",
  "health.action.bulkActAllHint":
    "不依赖勾选，对所有带自动处置动作的事件逐条执行（续期凭据 / 补跑失败活动），不切号、不删资料",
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
  "health.bulkActShow": "查看明细 {count} 条",
  "health.bulkActHide": "收起明细",
  "health.bulkActNoMessage": "（服务端未返回说明）",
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
  "health.evidence.failureReason": "失败类型",
  "health.evidence.nextStep": "下一步",

  "health.audit.empty": "还没有处置记录",
  "health.audit.auto": "自动",

  "health.timeline.open": "看这个号的时间线",
  "health.timeline.hint": "巡检、切号、活动与历史健康事件按时间合并，只读",

  "health.retry.waiting": "已自动补跑 {count} 次，{time} 后可再次自动补跑；手动点「重跑这一项」不受这个间隔限制。",
  "health.retry.due": "已自动补跑 {count} 次，下一轮自动处置会再试一次；也可以现在手动重跑。",
  "health.retry.manual": "需人工处理：自动补跑已停止（凭据 / 前置类重跑无效，或已试满 3 次）。已试 {count} 次。",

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

  "health.ops.title": "System status",
  "health.ops.unknown": "Not available",
  "health.ops.generatedAt": "Updated {at}",
  "health.ops.schedule": "Schedules",
  "health.ops.scheduleEnabled": "{enabled}/{total} enabled",
  "health.ops.scheduleNext": "Next {at}",
  "health.ops.scheduleNone": "Nothing queued",
  "health.ops.credentials": "Credential expiry",
  "health.ops.credentialBuckets": "24h {in24h} · 72h {in72h} · 7d {in7d}",
  "health.ops.credentialExpired": "{expired} expired",
  "health.ops.pool": "Supply & isolation",
  "health.ops.poolHealthy": "{healthy}/{accounts} healthy",
  "health.ops.poolIsolated": "{isolated} isolated",
  "health.ops.activities": "Today's activities",
  "health.ops.activitiesDone": "{ok} done · {failed} failed",
  "health.ops.activitiesSkipped": "{skipped} skipped",
  "health.ops.gateway": "Gateway",
  "health.ops.gatewayRate": "{rate} success",
  "health.ops.gatewayRequests": "{requests} requests · {errors} errors",
  "health.ops.storage": "Storage",
  "health.ops.storageLogs": "{errors} log errors",
  "health.ops.unavailable": "Not available right now: {items}",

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
  "health.action.bulkActAll": "Handle all {count} auto-runnable",
  "health.action.bulkActAllHint":
    "Ignores the selection and handles every event with an auto action (refresh credentials / re-run failed activities); never switches or deletes accounts",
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
  "health.bulkActShow": "Show {count} result(s)",
  "health.bulkActHide": "Hide results",
  "health.bulkActNoMessage": "(server returned no message)",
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
  "health.evidence.failureReason": "Failure kind",
  "health.evidence.nextStep": "Next step",

  "health.audit.empty": "No actions yet",
  "health.audit.auto": "Automatic",

  "health.timeline.open": "Timeline for this account",
  "health.timeline.hint": "Checks, switches, activity runs and past health events merged by time; read-only",

  "health.retry.waiting":
    "Auto-retried {count}× · next automatic retry after {time}. Clicking “Retry this item” is not limited by that interval.",
  "health.retry.due":
    "Auto-retried {count}× · the next automatic pass will try again. You can also retry it manually now.",
  "health.retry.manual":
    "Needs you: automatic retry stopped (credential / prerequisite failures won't recover, or 3 attempts used). Tried {count}×.",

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
