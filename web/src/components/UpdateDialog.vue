<script setup lang="ts">
import { computed, ref } from "vue";
import { t } from "../lib/i18n";
import { useOverlayDismiss } from "../lib/overlay";
import { renderReleaseNotes } from "../lib/releaseNotes";
import { formatBytes } from "../api";
import {
  checkForUpdates,
  closeUpdateDialog,
  downloadUpdate,
  errorMessageKey,
  estimateEtaSeconds,
  formatEta,
  formatRate,
  installUpdate,
  isSkipped,
  skipCurrentVersion,
  unskipVersion,
  updateBusy,
  updateDialog,
  updatePrefs,
  updateState,
} from "../stores/update";

/**
 * 自绘的更新弹窗。
 *
 * 以前主进程用 `dialog.showMessageBox` 弹原生框：按钮最多两个、release notes 塞不进、
 * 下载进度只在设置页可见。这里接管成自绘：品牌图标 + 版本号 + 可滚动说明 + 进度条 +
 * 速率/剩余时间 + 错误归类 + 跳过版本。整体以 `ConfirmDialog` 的遮罩风格为基座，
 * 但宽度放宽、结构自定。
 */

const state = computed(() => updateState.value);

// 下载中按 Esc 只收起弹窗（后台继续下），与点「稍后」同一个动作。
const panel = ref<HTMLElement | null>(null);
useOverlayDismiss({
  isOpen: () => Boolean(updateDialog.value),
  onClose: closeUpdateDialog,
  panel,
});

/**
 * 更新说明的 HTML。
 *
 * 主进程给的是原始文本：GitHub 来源是 HTML、yml 来源是 markdown，两者都可能在
 * `{{ }}` 里被当成纯文本吐出来（就是以前那块「代码」）。这里统一渲染成 HTML，
 * 清洗在 `lib/releaseNotes.ts` 里做，所以 `v-html` 是安全的。
 */
const notesHtml = computed(() => renderReleaseNotes(state.value?.releaseNotes));

/** 当前这个版本是否被跳过。 */
const skipped = computed(() => isSkipped(state.value?.version));

/** 弹窗标题，按当前状态挑。 */
const title = computed(() => {
  switch (updateDialog.value) {
    case "downloading":
      return t("update.dialog.titleDownloading");
    case "downloaded":
      return t("update.dialog.titleDownloaded");
    case "error":
      return t("update.dialog.titleError");
    default:
      return t("update.dialog.titleAvailable");
  }
});

const status = computed(() => state.value?.status ?? "idle");

/** 主按钮文案与动作。 */
const primaryLabel = computed(() => {
  if (updateDialog.value === "error") return t("update.dialog.retry");
  if (updateDialog.value === "downloaded") return t("update.dialog.install");
  if (skipped.value) return t("update.dialog.downloadAnyway");
  return t("update.dialog.download");
});

async function onPrimary(): Promise<void> {
  if (updateDialog.value === "error") {
    await checkForUpdates();
    return;
  }
  if (updateDialog.value === "downloaded") {
    await installUpdate();
    return;
  }
  await downloadUpdate();
}

/** 错误态的分类文案。 */
const errorText = computed(() => {
  const kind = state.value?.errorKind ?? "unknown";
  return t(errorMessageKey(kind));
});

const eta = computed(() => {
  if (!state.value) return null;
  return formatEta(estimateEtaSeconds(state.value));
});

function viewRelease(): void {
  // release notes 里看不够，跳到 GitHub 这次发布。desktop.ts 里 desktop 有 platform 但无 repo 信息，
  // 这里直接拼固定仓库地址，窗口打开由主进程 setWindowOpenHandler 交给系统浏览器。
  const version = state.value?.version;
  if (version) {
    window.open(
      `https://github.com/Chaierss/workbuddy-trae-assist/releases/tag/v${version}`,
      "_blank",
    );
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="updateDialog"
      class="fixed inset-0 z-[var(--z-modal)] grid place-items-center p-4 sm:p-6"
      @click.self="closeUpdateDialog"
    >
      <!-- 与其它弹窗共用 --z-modal 层级：低于侧栏（z-200）会让遮罩和面板被侧栏盖住。
           小窗口下把高度收到视口内，内容自己滚动，避免底部的操作按钮出屏。 -->
      <div
        ref="panel"
        role="dialog"
        aria-modal="true"
        tabindex="-1"
        class="max-h-[calc(100vh-2rem)] w-full max-w-[min(520px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float sm:p-6"
      >
        <div class="flex items-start gap-3">
          <img
            src="/android-chrome-192x192.png"
            alt=""
            class="size-11 shrink-0 rounded-card border border-line-soft bg-white object-contain p-1"
          />
          <div class="min-w-0 flex-1">
            <h3 class="text-title font-semibold text-ink">{{ title }}</h3>
            <p v-if="state?.version" class="mt-0.5 text-body-sm text-muted">
              {{
                t("update.dialog.versionFromTo", {
                  current: state.currentVersion,
                  next: state.version,
                })
              }}
            </p>
          </div>
        </div>

        <!-- 跳过提示 -->
        <div
          v-if="skipped"
          class="mt-3 rounded-control border border-warn/30 bg-warn-soft/60 px-3 py-2 text-body-sm text-warn"
        >
          {{ t("update.dialog.skippedNote", { version: state?.version ?? "" }) }}
        </div>

        <!-- 更新说明：HTML 渲染（内容已白名单清洗），空则退回占位文案 -->
        <div v-if="updateDialog === 'available' || updateDialog === 'downloaded'" class="mt-4">
          <div class="text-body-sm font-medium text-ink-soft">{{ t("update.dialog.notes") }}</div>
          <div
            v-if="notesHtml"
            class="release-notes mt-1.5 max-h-[220px] overflow-y-auto"
            v-html="notesHtml"
          />
          <div v-else class="mt-1.5 text-body-sm leading-relaxed text-ink-soft">
            {{ t("update.dialog.noNotes") }}
          </div>
          <button
            type="button"
            class="mt-1.5 text-body-sm text-brand underline-offset-2 hover:underline"
            @click="viewRelease"
          >
            {{ t("update.dialog.viewRelease") }}
          </button>
        </div>

        <!-- 下载进度 -->
        <div v-if="updateDialog === 'downloading'" class="mt-4">
          <div class="flex items-baseline justify-between">
            <span class="text-display font-semibold tabular-nums text-ink">
              {{ state?.percent ?? 0 }}%
            </span>
            <span class="text-body-sm tabular-nums text-muted">
              {{ formatBytes(state?.transferred ?? 0) }} / {{ formatBytes(state?.total ?? 0) }}
            </span>
          </div>
          <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-line">
            <div
              class="h-full rounded-full bg-brand transition-[width] duration-300"
              :style="{ width: `${state?.percent ?? 0}%` }"
            />
          </div>
          <div class="mt-2 flex items-center justify-between text-caption text-muted">
            <span>{{ formatRate(state?.bytesPerSecond ?? 0) }}</span>
            <span>{{ eta }}</span>
          </div>
        </div>

        <!-- 错误 -->
        <div v-if="updateDialog === 'error'" class="mt-4">
          <p class="text-body leading-relaxed text-ink-soft">{{ errorText }}</p>
          <details v-if="state?.message" class="mt-2">
            <summary class="cursor-pointer text-body-sm text-muted">
              {{ t("update.dialog.details") }}
            </summary>
            <p class="mt-1.5 break-all font-mono text-caption leading-relaxed text-muted">
              {{ state.message }}
            </p>
          </details>
        </div>

        <!-- 已下载：安装说明 -->
        <p v-if="updateDialog === 'downloaded'" class="mt-3 text-body-sm text-muted">
          {{ t("update.dialog.installNote") }}
        </p>

        <div class="mt-5 flex flex-wrap items-center justify-between gap-2">
          <!-- 左侧：次要动作（跳过 / 取消跳过 / 后台） -->
          <div class="flex items-center gap-1">
            <button
              v-if="updateDialog === 'available' && !skipped"
              type="button"
              class="rounded-control px-3 py-2 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
              :disabled="updateBusy"
              @click="skipCurrentVersion"
            >
              {{ t("update.dialog.skip") }}
            </button>
            <button
              v-if="updateDialog === 'available' && skipped"
              type="button"
              class="rounded-control px-3 py-2 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
              :disabled="updateBusy"
              @click="unskipVersion"
            >
              {{ t("update.dialog.unskip") }}
            </button>
            <button
              v-if="updateDialog === 'downloading'"
              type="button"
              class="rounded-control px-3 py-2 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
              @click="closeUpdateDialog"
            >
              {{ t("update.dialog.background") }}
            </button>
          </div>

          <!-- 右侧：主按钮 + 关闭。
               下载中只留左侧「后台下载」—— 下载已经在跑，再给「稍后 / 立即下载」只会让人以为还能选。 -->
          <div class="flex items-center gap-2">
            <button
              v-if="updateDialog !== 'downloaded' && updateDialog !== 'downloading'"
              type="button"
              class="rounded-control border border-line px-3.5 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
              :disabled="updateBusy"
              @click="closeUpdateDialog"
            >
              {{ updateDialog === "error" ? t("update.dialog.close") : t("update.dialog.later") }}
            </button>
            <button
              v-if="updateDialog !== 'downloading'"
              type="button"
              class="rounded-control bg-brand px-3.5 py-2 text-body-sm font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-60"
              :disabled="updateBusy"
              @click="onPrimary"
            >
              {{ primaryLabel }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
