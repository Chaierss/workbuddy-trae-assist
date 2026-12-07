// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import ConfirmDialog from "./ConfirmDialog.vue";

/**
 * 确认弹层是备份恢复、回收站永久删除、批量删除共用的最后一道闸。
 * 这里只锁行为：确认 / 取消的触发、Esc、处理中禁用、危险操作默认焦点。
 */

const mounted: Array<{ unmount: () => void }> = [];

function render(props: { open: boolean } & Record<string, unknown>) {
  const wrapper = mount(ConfirmDialog, {
    props: { title: "删除账号", message: "删除后可在回收站恢复。", ...props },
    attachTo: document.body,
  });
  mounted.push(wrapper);
  return wrapper;
}

function dialog(): HTMLElement | null {
  return document.querySelector<HTMLElement>('[role="dialog"]');
}

function buttons(): HTMLButtonElement[] {
  return Array.from(document.querySelectorAll<HTMLButtonElement>("[role='dialog'] button"));
}

afterEach(() => {
  for (const wrapper of mounted) wrapper.unmount();
  mounted.length = 0;
  document.body.replaceChildren();
});

describe("确认弹层", () => {
  it("关闭时什么都不渲染", () => {
    render({ open: false });
    expect(dialog()).toBeNull();
  });

  it("点确认与点取消分别派发事件", async () => {
    const wrapper = render({ open: true });
    const [cancel, confirm] = buttons();
    confirm.click();
    cancel.click();
    expect(wrapper.emitted("confirm")).toHaveLength(1);
    expect(wrapper.emitted("cancel")).toHaveLength(1);
  });

  it("Esc 等同取消", async () => {
    const wrapper = render({ open: true });
    const overlay = dialog()?.parentElement;
    expect(overlay).not.toBeNull();
    overlay?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    expect(wrapper.emitted("cancel")).toHaveLength(1);
  });

  it("处理中禁用按钮，Esc 也不再取消", () => {
    const wrapper = render({ open: true, busy: true });
    expect(buttons().every((button) => button.disabled)).toBe(true);
    const overlay = dialog()?.parentElement;
    overlay?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    expect(wrapper.emitted("cancel")).toBeUndefined();
  });

  it("危险操作默认焦点落在取消，普通操作落在确认", async () => {
    const wrapper = render({ open: false, tone: "danger" });
    await wrapper.setProps({ open: true });
    await flushPromises();
    await nextTick();
    expect(document.activeElement?.textContent?.trim()).toBe("取消");

    wrapper.unmount();
    mounted.length = 0;

    const brand = render({ open: false });
    await brand.setProps({ open: true });
    await flushPromises();
    await nextTick();
    expect(document.activeElement?.textContent?.trim()).toBe("确认");
  });
});
