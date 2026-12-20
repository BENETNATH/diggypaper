import { Suspense } from "react";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import * as api from "@/lib/api";
import { useAuth } from "@/lib/auth";
import BenchmarksPage from "@/app/projects/[id]/benchmarks/page";

// i18n keys returned as-is: the tests do not depend on the message files.
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useLocale: () => "fr", useTranslations: () => t };
});
jest.mock("next/navigation", () => ({
  useParams: () => ({ id: "p1" }),
  useSearchParams: () => ({ get: () => null, toString: () => "" }),
  useRouter: () => ({ replace: jest.fn() }),
}));
jest.mock("@/lib/auth", () => ({ useAuth: jest.fn() }));
jest.mock("@/lib/useSearch", () => ({
  useSearchId: () => "s1",
  useSearches: () => mockUseSearches(),
}));
const mockUseSearches = jest.fn();
// The panels stay in their loading state (never-resolving fetches) — the page
// test only checks the layout, not their content.
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listBenchmarks: jest.fn().mockResolvedValue([]),
  listModelsFull: jest.fn().mockResolvedValue({ items: [], total: 0 }),
  getProject: jest.fn().mockResolvedValue({ article_count: 10, role_in_project: "LEAD" }),
  cancelBenchmark: jest.fn(),
  deleteBenchmark: jest.fn(),
  restoreBenchmark: jest.fn(),
  rerunBenchmark: jest.fn(),
  retryBenchmarkErrors: jest.fn(),
  getComparison: jest.fn().mockImplementation(() => new Promise(() => {})),
  listSearchJobs: jest.fn().mockImplementation(() => new Promise(() => {})),
  getAgreement: jest.fn().mockImplementation(() => new Promise(() => {})),
}));
// The panels expose the searchId they were mounted for: the page test checks
// the scope, not their content.
jest.mock("@/components/ComparisonPanel", () => ({
  ComparisonPanel: ({ searchId }: { searchId: string }) => (
    <div data-testid="cmp-searchid">{searchId}</div>
  ),
}));
jest.mock("@/components/AgreementPanel", () => ({
  AgreementPanel: ({ searchId }: { searchId: string }) => (
    <div data-testid="agr-searchid">{searchId}</div>
  ),
}));

const mockUseAuth = useAuth as unknown as jest.Mock;

beforeEach(() => {
  (api.getProject as jest.Mock)
    .mockReset()
    .mockResolvedValue({ article_count: 10, role_in_project: "LEAD" });
});

const DEFAULT_SEARCHES = {
  searches: [
    { id: "s1", name: "S1", kind: "standard", is_default: true },
    { id: "s2", name: "S2", kind: "standard", is_default: false },
  ],
  current: { id: "s1", name: "S1", kind: "standard", is_default: true },
};

function renderPage() {
  mockUseAuth.mockReturnValue({ user: { id: "u1" }, loading: false });
  mockUseSearches.mockReturnValue(DEFAULT_SEARCHES);
  return render(
    <Suspense fallback={null}>
      <BenchmarksPage />
    </Suspense>
  );
}

// spec 2026-11-08-ui-concordance-chat-recherche — Benchmarks = lieu unique des
// concordances (3 parties).
test("the concordance part carries a search selector and both panels", async () => {
  renderPage();
  const section = await screen.findByTestId("bm-concordance");
  expect(section).toBeInTheDocument();
  const select = screen.getByTestId("bm-concordance-search");
  // One option per standard search, the current one selected by default.
  const options = Array.from(select.querySelectorAll("option")).map((o) => o.value);
  expect(options).toEqual(["s1", "s2"]);
  expect(select).toHaveValue("s1");
  expect(screen.getByTestId("bm-comparison")).toBeInTheDocument();
  expect(screen.getByTestId("bm-agreement")).toBeInTheDocument();
});

test("switching the concordance search changes the scope", async () => {
  renderPage();
  const select = await screen.findByTestId("bm-concordance-search");
  fireEvent.change(select, { target: { value: "s2" } });
  expect(select).toHaveValue("s2");
  // Both panels stay rendered (remounted for the new search).
  expect(screen.getByTestId("bm-comparison")).toBeInTheDocument();
  expect(screen.getByTestId("bm-agreement")).toBeInTheDocument();
});

// spec 2026-11-09-clarte-2 — R3: no corpus → the page-level empty state
test("no corpus → the « no analysis without articles » empty state with an Import CTA for a lead", async () => {
  (api.getProject as jest.Mock).mockResolvedValue({ article_count: 0, role_in_project: "LEAD" });
  renderPage();
  expect(await screen.findByText("noCorpus")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "importCta" })).toHaveAttribute("href", "/projects/p1/import");
});

test("a deleted concordance search falls back to a live option", async () => {
  const { rerender } = renderPage();
  const select = await screen.findByTestId("bm-concordance-search");
  fireEvent.change(select, { target: { value: "s2" } });
  expect(screen.getByTestId("cmp-searchid")).toHaveTextContent("s2");
  // The list refreshes without s2 (deleted in the meantime): the stored
  // choice is stale and must not leave the panels pointed at a dead id.
  mockUseSearches.mockReturnValue({
    searches: [{ id: "s1", name: "S1", kind: "standard", is_default: true }],
    current: { id: "s1", name: "S1", kind: "standard", is_default: true },
  });
  rerender(
    <Suspense fallback={null}>
      <BenchmarksPage />
    </Suspense>
  );
  expect(screen.getByTestId("cmp-searchid")).toHaveTextContent("s1");
  expect(screen.getByTestId("agr-searchid")).toHaveTextContent("s1");
});

// spec 2026-12-20-corbeille §5 : la suppression d'un run terminé est directe
// (soft delete) + ligne d'undo inline — le Modal de confirmation est retiré.
// L'ARRÊT d'un run en cours garde sa Modal (travail en cours).
test("deleting a finished run is direct with an inline undo (spec 2026-12-20)", async () => {
  const run: api.BenchmarkRun = {
    id: "r1",
    project_id: "p1",
    search_id: "s1",
    prompt_template_id: null,
    models_tested: ["m1"],
    variants: [],
    options: null,
    progress: null,
    status: "COMPLETED",
    created_at: "2026-12-20T10:00:00Z",
  };
  (api.listBenchmarks as jest.Mock)
    .mockReset()
    .mockResolvedValueOnce([run])
    .mockResolvedValue([]);
  (api.deleteBenchmark as jest.Mock).mockReset().mockResolvedValue(undefined);
  (api.restoreBenchmark as jest.Mock).mockReset().mockResolvedValue(run);
  renderPage();
  expect(await screen.findByText("status_COMPLETED")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "delete" }));
  await waitFor(() => expect(api.deleteBenchmark).toHaveBeenCalledWith("p1", "r1"));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  // la ligne d'undo prend la place du run supprimé
  const row = await screen.findByRole("status");
  expect(row).toHaveTextContent("deleted");
  // « undo » restaure le run
  fireEvent.click(within(row).getByRole("button", { name: "undo" }));
  await waitFor(() => expect(api.restoreBenchmark).toHaveBeenCalledWith("p1", "r1"));
  await waitFor(() => expect(screen.queryByRole("status")).not.toBeInTheDocument());
});
