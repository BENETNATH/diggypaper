import React from "react";
import { render, screen } from "@testing-library/react";
import InferencePage from "../page";

// spec 2026-12-01-rag-access-sans-analyse R2: the corpus chat (disclosure, collapsed by
// default) appears in the no-corpus state of the Analyse page, beside CorporaEmpty.
// The page is rendered with the no-search branch in force: searches=[] from the hook.

jest.mock("next/navigation", () => ({
  useParams: () => ({ id: "p1" }),
  usePathname: () => "/projects/p1/inference",
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  t.rich = (key: string, params?: Record<string, unknown>) => {
    if (!params) return key;
    const values = Object.values(params).map((v) =>
      typeof v === "function" ? (v as (c: unknown) => unknown)(null) : v
    );
    return [key, ...values];
  };
  return { useLocale: () => "fr", useTranslations: () => t };
});
jest.mock("@/lib/auth", () => ({
  useAuth: () => ({ user: { id: "u1", role: "ADMIN" } }),
}));
jest.mock("@/components/RequireAuth", () => ({
  RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
jest.mock("@/lib/useSearch", () => ({
  notifySearchesChanged: jest.fn(),
  storeSearchId: jest.fn(),
  useSearchId: () => null,
  useSearches: () => ({ searches: [], current: null }),
}));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  getOverview: jest.fn().mockResolvedValue({ articles: 5000 }),
  listModelsFull: jest.fn().mockResolvedValue({ items: [], total: 0 }),
}));
jest.mock("@/lib/role", () => ({
  roleFromList: jest.fn().mockResolvedValue("LEAD"),
}));
jest.mock("@/components/ChatRagPanel", () => ({
  ChatRagPanel: ({
    projectId,
    isLead,
    searches,
  }: {
    projectId: string;
    isLead: boolean;
    searches: unknown[];
  }) => (
    <div
      data-testid="chat-rag-panel"
      data-project={projectId}
      data-lead={String(isLead)}
      data-searches={JSON.stringify(searches)}
    />
  ),
}));

describe("InferencePage — corpus chat in the no-corpus state (spec 2026-12-01-rag-access R2)", () => {
  it("keeps the existing empty state and renders the « chat with the corpus » disclosure", async () => {
    render(<InferencePage />);
    // the existing empty state is untouched
    expect(await screen.findByText("corporaEmpty")).toBeInTheDocument();
    expect(screen.getByText("corporaEmptyHint")).toBeInTheDocument();
    // the disclosure (summary carries the inference.chatTitle key)
    expect(await screen.findByText("chatTitle")).toBeInTheDocument();
  });

  it("mounts the panel with an empty searches list (corpus mode only)", async () => {
    render(<InferencePage />);
    const panel = await screen.findByTestId("chat-rag-panel");
    expect(panel).toHaveAttribute("data-project", "p1");
    expect(panel).toHaveAttribute("data-lead", "true");
    expect(panel).toHaveAttribute("data-searches", "[]");
  });
});
