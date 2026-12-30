import { expect, test, type Page } from "@playwright/test";

import { seedDemo } from "./seed";

/** 侧栏任务中心按钮；页面上还有「在任务中心查看」之类的文字按钮，必须精确匹配。 */
function taskCenterButton(page: Page) {
  return page.getByRole("button", { name: /^任务中心$|^Task center$/ }).first();
}

/**
 * 四条关键路径的 E2E。
 *
 * 数据来自 seed_demo.py：一条「需重登」的号 + 一条今日失败的活动流水。
 * 断言只用「用户能看见的东西」（按钮、回执文案），不直接查数据库。
 */
test.beforeAll(() => {
  seedDemo();
});

test("只看异常 → 批量续期 → 任务中心留下回执", async ({ page }) => {
  await page.goto("/accounts");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible({ timeout: 45_000 });

  const chip = page.getByRole("button", { name: /需重登|Re-login needed/ }).first();
  await expect(chip).toBeVisible();
  await chip.click();

  const renew = page.getByRole("button", { name: /批量续期|Refresh all/ }).first();
  await expect(renew).toBeVisible();
  await renew.click();

  // 回执在任务中心：轻提示会自己消失，抽屉里的行才是可复查的凭据。
  await taskCenterButton(page).click();
  await expect(page.getByText(/凭据续期|Credential refresh/).first()).toBeVisible({
    timeout: 30_000,
  });
});

test("活动失败清单可勾选补跑", async ({ page }) => {
  await page.goto("/activity");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible({ timeout: 45_000 });

  await page.getByRole("tab", { name: /账号任务|Account tasks/ }).click();
  await expect(page.getByText(/今日失败 \d+ 项|\d+ failure\(s\) today/).first()).toBeVisible({
    timeout: 45_000,
  });

  const rerunAll = page.getByRole("button", { name: /全部补跑|Rerun all/ }).first();
  if (await rerunAll.isDisabled()) {
    const boxes = page.getByRole("checkbox");
    for (let index = 0; index < (await boxes.count()); index += 1) {
      await boxes.nth(index).check();
    }
  }
  await rerunAll.click();

  // 补跑结果就地给出（本用例的号需重登，会显示「跳过」）；点进去还能在任务中心复查。
  await expect(page.getByText(/活动执行结果|Activity run result/).first()).toBeVisible({
    timeout: 45_000,
  });
});

test("健康中心可批量处置并看到逐条明细", async ({ page }) => {
  await page.goto("/health");
  await expect(
    page.getByRole("heading", { name: /健康中心|Health center/ }).first(),
  ).toBeVisible({ timeout: 45_000 });

  const firstCheckbox = page.getByRole("checkbox").first();
  await expect(firstCheckbox).toBeVisible({ timeout: 30_000 });
  await firstCheckbox.check();

  const bulk = page.getByRole("button", { name: /批量|Bulk/ }).first();
  await expect(bulk).toBeEnabled();
  await bulk.click();

  // 逐条明细：成功 / 跳过 / 失败三种都不允许「点了没反应」。
  await expect(
    page.getByText(/已处理|跳过|成功|Skipped|Done|failed/i).first(),
  ).toBeVisible({ timeout: 30_000 });
});

test("巡检深链 ?checkup=1 会自动跑一轮只读巡检", async ({ page }) => {
  // 2.18.0 起侧栏不再挂「上次巡检」摘要（入口收到号池页），深链本身保留：
  // 直接带 ?checkup=1 进来，落地后应当自动跑一轮只读巡检并弹出诊断结果。
  await page.goto("/accounts?checkup=1");

  await expect(page.getByText(/号池诊断结果|Pool diagnosis/).first()).toBeVisible({
    timeout: 60_000,
  });
  // 深链只跑只读巡检，不留在地址栏里，避免刷新一次又跑一轮。
  await expect(page).not.toHaveURL(/checkup=1/);
});
