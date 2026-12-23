import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { chooseLanguage, LANGUAGE_COOKIE, requestLanguage, t, type Message } from "@/lib/i18n";

import { relativeTime } from "./approvals/format";
import { LanguageProvider, LanguageSelect } from "./language";
import { TaskList } from "./board/task-list";
import { formatTimestamp } from "./world/world-format";

const request = vi.hoisted(() => ({ cookie: undefined as string | undefined, accept: "" }));
vi.mock("next/headers", () => ({
  headers: async () => new Headers({ "accept-language": request.accept }),
  cookies: async () => ({
    get: () => (request.cookie ? { value: request.cookie } : undefined),
  }),
}));

afterEach(async () => {
  await act(() => chooseLanguage("en"));
  document.cookie = `${LANGUAGE_COOKIE}=; Path=/; Max-Age=0`;
  document.documentElement.lang = "";
});

function Times() {
  return (
    <>
      <p>{formatTimestamp("2026-07-05T10:00:00")}</p>
      <p>{relativeTime("2026-07-05T10:00:00Z", Date.parse("2026-07-05T13:00:00Z"))}</p>
    </>
  );
}

describe("the language of the app", () => {
  it("is chosen in the header, and every text, date and number follows", async () => {
    render(
      <LanguageProvider language="en">
        <LanguageSelect />
        <TaskList tasks={[]} />
        <Times />
      </LanguageProvider>,
    );
    expect(screen.getByText("3h ago")).toBeInTheDocument();
    expect(screen.getByText("No tasks yet")).toBeInTheDocument();

    const select = screen.getByRole("combobox", { name: "Language" });
    await userEvent.selectOptions(select, "简体中文");

    expect(await screen.findByText("还没有任务")).toBeInTheDocument();
    expect(screen.getByText("3 小时前")).toBeInTheDocument();
    expect(screen.getByText("2026/7/5 10:00:00")).toBeInTheDocument();
    expect(document.documentElement).toHaveAttribute("lang", "zh-CN");
    expect(screen.getByRole("combobox", { name: "语言" })).toHaveValue("zh-CN");

    await userEvent.selectOptions(screen.getByRole("combobox"), "English");
    expect(await screen.findByText("No tasks yet")).toBeInTheDocument();
    expect(document.documentElement).toHaveAttribute("lang", "en");
  });

  it("is remembered for the next visit", async () => {
    await act(() => chooseLanguage("zh-CN"));
    expect(document.cookie).toContain(`${LANGUAGE_COOKIE}=zh-CN`);
    expect(requestLanguage("zh-CN", "en-GB")).toBe("zh-CN");
    expect(requestLanguage("en", "zh-CN")).toBe("en");
  });

  it.each([
    ["zh-CN,zh;q=0.9,en;q=0.8", "zh-CN"],
    ["zh-TW", "zh-CN"],
    ["en-GB,en;q=0.9,zh;q=0.8", "en"],
    ["en;q=0.5, zh;q=0.8", "zh-CN"],
    ["zh;q=0, en", "en"],
    ["nl, zh;q=0.8", "zh-CN"],
    ["nl", "en"],
    [null, "en"],
  ])("follows the browser at the first visit (%s)", (accept, language) => {
    expect(requestLanguage(undefined, accept)).toBe(language);
    expect(requestLanguage("made up", accept)).toBe(language);
  });

  it("is in the page that the server sends, for a screen reader", async () => {
    const { default: RootLayout } = await import("@/app/layout");
    const lang = async () => (await RootLayout({ children: null })).props.lang as string;
    request.accept = "zh-CN";
    expect(await lang()).toBe("zh-CN");
    request.cookie = "en";
    expect(await lang()).toBe("en");
  });

  it("shows nothing until the Chinese texts of a Chinese page are there", async () => {
    document.documentElement.lang = "zh-CN";
    vi.resetModules();
    const fresh = await import("./language");
    const { container } = render(
      <fresh.LanguageProvider language="zh-CN">
        <fresh.LanguageSelect />
      </fresh.LanguageProvider>,
    );
    expect(container).toBeEmptyDOMElement();
    expect(await screen.findByRole("combobox", { name: "语言" })).toBeInTheDocument();
  });

  it("shows the English text when a text has no translation, never a key", async () => {
    await act(() => chooseLanguage("zh-CN"));
    expect(t("{count} new||things" as Message, { count: 2 })).toBe("2 new");
  });
});
