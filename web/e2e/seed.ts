import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * 给关键路径用例铺演示数据。
 *
 * 直接调用仓库里的 Python 脚本写测试目录（CHAIERWW_HOME，默认 .tmp-e2e），
 * 不经过任何「仅测试可见」的后门接口 —— 线上没有这种接口，测试也不该假装有。
 */
export function seedDemo(): void {
  const here = path.dirname(fileURLToPath(import.meta.url));
  const root = path.resolve(here, "..", "..");
  execFileSync(process.env.E2E_PYTHON ?? "python", ["web/e2e/seed_demo.py"], {
    cwd: root,
    env: { ...process.env, CHAIERWW_HOME: process.env.CHAIERWW_HOME ?? ".tmp-e2e" },
    stdio: "ignore",
  });
}
