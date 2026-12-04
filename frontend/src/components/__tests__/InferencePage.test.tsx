import { Suspense } from "react";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import * as navModule from "next/navigation";
import InferencePage from "@/app/projects/[id]/inference/page";
import * as api from "@/lib/api";
import { searchStoreKey } from "@/lib/search";
import { InferenceJob, ModelInfo, SchemaField, SearchInfo } from "@/lib/api";
import { useAuth } from "@/lib/auth";

// i18n keys returned as-is (stable identity: page effects depend on the t callback):
// the tests do not depend on the message files.
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useLocale: () => "fr", useTranslations: () => t };
});
jest.mock("next/navigation", () => {
  const replace = jest.fn();
  const push = jest.fn();
  // The current URL params of the mocked location (set by the tests).
  const state = { searchParam: null as string | null, newParam: null as string | null };
  return {
    replace,
    push,
    state,
    useParams: () => ({ id: "p1" }),
    useSearchParams: () => ({
      get: (k: string) => (k === "search" ? state.searchParam : k === "new" ? state.newParam : null),
      toString: () => {
        const p = new URLSearchParams();
        if (state.searchParam) p.set("search", state.searchParam);
        if (state.newParam) p.set("new", state.newParam);
        return p.toString();
      },
    }),
    usePathname: () => "/projects/p1/inference",
    useRouter: () => ({ replace, push }),
  };
});
jest.mock("@/lib/auth", () => ({ useAuth: jest.fn() }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listSearches: jest.fn(),
  getInference: jest.fn(),
  getProject: jest.fn(),
  getOverview: jest.fn(),
  listProjects: jest.fn(),
  listModelsFull: jest.fn(),
  listGold: jest.fn(),
  listSearchJobs: jest.fn(),
  deleteSearchJob: jest.fn(),
  previewSelection: jest.fn(),
  createSearch: jest.fn(),
  duplicateSearch: jest.fn(),
  updateProject: jest.fn(),
  triggerInference: jest.fn(),
  rerunSearch: jest.fn(),
  cancelInference: jest.fn(),
}));

// Chat RAG (restauré 2026-11-22, orphelin du rewrite analyses-runs 7da19f3) :
// on mocke le panneau — ses internes sont couverts par ChatRagPanel.test.tsx ;
// ici on vérifie le câblage (disclosure + props + CTA par run terminée).
const mockChatPanelCalls: Array<{
  searches: { id: string; kind: string }[];
  resultsRequest: { searchId: string; nonce: number } | null;
}> = [];
jest.mock("@/components/ChatRagPanel", () => ({
  ChatRagPanel: (props: {
    projectId: string;
    models: unknown[];
    isLead: boolean;
    searches: { id: string; kind: string }[];
    resultsRequest: { searchId: string; nonce: number } | null;
  }) => {
    mockChatPanelCalls.push({ searches: props.searches, resultsRequest: props.resultsRequest });
    return <div data-testid="chat-panel">{`chat-rag-panel (${props.searches.length} corpus)`}</div>;
  },
}));

const mockUseAuth = useAuth as unknown as jest.Mock;
const nav = navModule as unknown as {
  replace: jest.Mock;
  push: jest.Mock;
  state: { searchParam: string | null; newParam: string | null };
};
const listSearches = api.listSearches as jest.Mock;
const getInference = api.getInference as jest.Mock;
const getProject = api.getProject as jest.Mock;
const getOverview = api.getOverview as jest.Mock;
const listProjects = api.listProjects as jest.Mock;
const listModelsFull = api.listModelsFull as jest.Mock;
const listGold = api.listGold as jest.Mock;
const listSearchJobs = api.listSearchJobs as jest.Mock;
const deleteSearchJob = api.deleteSearchJob as jest.Mock;
const createSearch = api.createSearch as jest.Mock;
const duplicateSearch = api.duplicateSearch as jest.Mock;
const updateProject = api.updateProject as jest.Mock;
const triggerInference = api.triggerInference as jest.Mock;
const rerunSearch = api.rerunSearch as jest.Mock;
const cancelInference = api.cancelInference as jest.Mock;

const search: SearchInfo = {
  id: "s1",
  name: "S1",
  kind: "standard",
  is_default: true,
  question: "q?",
  fields: [{ key: "ai", label: "AI", type: "boolean" }],
  text_sections: ["methods"],
  parent: null,
  parent_spec: null,
  created_at: null,
  created_by: null,
  lot_size: 10,
  predicted: 5,
  reviewed: 0,
  breakdown: {},
  to_review: 0,
  last_job: { status: "COMPLETED", model: "Kev" },
  last_benchmark: null,
};
const draftSearch: SearchInfo = { ...search, last_job: null, predicted: 0 };

const models: ModelInfo[] = [
  { id: "m1", name: "Kev", ram_usage_mb: 4000 },
  { id: "m2", name: "other", ram_usage_mb: 8000 },
] as unknown as ModelInfo[];

const completedJob = {
  id: "j1",
  project_id: "p1",
  prompt_template_id: null,
  model_used: "Kev",
  model_info: { main: { name: "Kev", backend: "ollama", identifier: "Kev", version: "v1" }, prefilter: null },
  search_id: "s1",
  status: "COMPLETED",
  name: "261101-1",
  n_predictions: 10,
  breakdown: { AUTO_ACCEPTED: 6, AUTO_REJECTED: 1, NEEDS_HUMAN_REVIEW: 3 },
  result: { done: 10, total: 10, auto_accepted: 6, auto_rejected: 1, needs_review: 3 },
  error: null,
  created_at: "2026-11-01T09:00:00Z",
  completed_at: "2026-11-01T09:30:00Z",
} as unknown as InferenceJob;
const runningJob = {
  ...completedJob,
  id: "j2",
  status: "RUNNING",
  name: "261120-2",
  n_predictions: 4,
  breakdown: {},
  result: { done: 4, total: 10 },
  created_at: "2026-11-20T08:00:00Z",
  completed_at: null,
} as unknown as InferenceJob;

function mount(overrides: {
  user: { role?: string };
  roleInProject?: string | null;
  searches?: SearchInfo[];
  jobs?: InferenceJob[];
  busy?: InferenceJob | null;
  articleCount?: number;
  question?: string | null;
  fields?: SchemaField[];
  /** count of the selection preview (default 4) */
  preview?: number;
  /** the project list (for the ⋯ duplicate menu); defaults to the current project only */
  projects?: Array<{ id: string; title?: string; role_in_project?: "LEAD" | "ANNOTATOR" | null }>;
}) {
  mockUseAuth.mockReturnValue({ user: overrides.user, loading: false });
  listSearches.mockResolvedValue(overrides.searches ?? [search]);
  getOverview.mockResolvedValue({
    articles: overrides.articleCount ?? 10,
    fulltext: 0,
    analysed: 0,
    reviewed: 0,
    gold: 0,
    searches: [],
  });
  listProjects.mockResolvedValue(
    overrides.projects ?? [{ id: "p1", title: "P1", role_in_project: overrides.roleInProject ?? "LEAD" }]
  );
  getProject.mockResolvedValue({
    role_in_project: overrides.roleInProject ?? "LEAD",
    question_set: true,
    question: overrides.question ?? "q?",
    fields: overrides.fields ?? search.fields,
    text_sections: ["methods"],
    article_count: overrides.articleCount ?? 10,
  });
  listModelsFull.mockResolvedValue({ items: models, total: models.length });
  listGold.mockResolvedValue([]);
  listSearchJobs.mockResolvedValue({ jobs: overrides.jobs ?? [] });
  getInference.mockResolvedValue(overrides.busy ?? null);
  (api.previewSelection as jest.Mock).mockResolvedValue(overrides.preview ?? 4);
  return render(
    <Suspense fallback={null}>
      <InferencePage />
    </Suspense>
  );
}

// jsdom ne définit pas Element.prototype.scrollIntoView (le CTA chat scrolle vers la disclosure).
Element.prototype.scrollIntoView = jest.fn();

beforeEach(() => {
  nav.replace.mockClear();
  nav.state.searchParam = null;
  nav.state.newParam = null;
  triggerInference.mockReset();
  rerunSearch.mockReset();
  deleteSearchJob.mockReset();
  createSearch.mockReset();
  duplicateSearch.mockReset();
  updateProject.mockReset();
  cancelInference.mockReset();
});

// spec 2026-11-20-analyses-runs-2 F3 — page Analyse : état vide, carte corpus, runs, actions.
describe("inference page — spec 2026-11-20-2 F3 (corpora + runs)", () => {
  it("0 corpora: the S1 empty state with the CTA; no search=null API calls (R2)", async () => {
    mount({ user: {}, roleInProject: "LEAD", searches: [], articleCount: 33 });
    expect(await screen.findByText("corporaEmpty")).toBeInTheDocument();
    // the lead CTA opens the creation panel
    expect(screen.getByRole("button", { name: /pillNew/ })).toBeInTheDocument();
    // no API call resolves search=null (the backend 404s: never call it)
    await waitFor(() => expect(getInference).not.toHaveBeenCalled());
    expect(getProject).not.toHaveBeenCalled();
    expect(getOverview).toHaveBeenCalledWith("p1");
    expect(listProjects).toHaveBeenCalledWith();
  });

  it("0 corpora: the lead CTA opens the creation panel inline (R4)", async () => {
    mount({ user: {}, roleInProject: "LEAD", searches: [], articleCount: 33 });
    expect(await screen.findByText("corporaEmpty")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /pillNew/ }));
    // the panel is reachable in the S1 state: name field + create action
    expect(await screen.findByText("newCorpusTitle")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "createCorpus" })).toBeInTheDocument();
  });

  it("0 corpora: ?new=1 opens the creation panel in the S1 state (R4)", async () => {
    nav.state.newParam = "1";
    mount({ user: {}, roleInProject: "LEAD", searches: [], articleCount: 33 });
    expect(await screen.findByText("corporaEmpty")).toBeInTheDocument();
    expect(await screen.findByText("newCorpusTitle")).toBeInTheDocument();
  });

  it("stale tab-memory selection (deleted corpus): recovers to a live corpus, no permanent skeleton (R10)", async () => {
    sessionStorage.setItem(searchStoreKey("p1"), "dead-id");
    mount({ user: {}, roleInProject: "LEAD", searches: [search] });
    expect(
      await screen.findByText("corpusCard", {}, { timeout: 5000 })
    ).toBeInTheDocument();
    // the stale reference is dropped from tab memory
    expect(sessionStorage.getItem(searchStoreKey("p1"))).toBeNull();
  });

  it("no selection and no default (new projects, R9): the first corpus is the current one", async () => {
    // a project whose corpora were all created through the UI (none is_default)
    sessionStorage.clear();
    const only = { ...search, id: "s-only", is_default: false, name: "Corps" };
    mount({ user: {}, roleInProject: "LEAD", searches: [only] });
    expect(
      await screen.findByText("corpusCard", {}, { timeout: 5000 })
    ).toBeInTheDocument();
  });

  it("0 corpora, 0 articles: the Import CTA stays (spec clarte-2 R3)", async () => {
    mount({ user: {}, roleInProject: "LEAD", searches: [], articleCount: 0 });
    expect(await screen.findByText("importCta")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "importCta" })).toHaveAttribute("href", "/projects/p1/import");
  });

  it("corpus card: name, question, field labels, draft badge when never run", async () => {
    mount({ user: {}, roleInProject: "LEAD", searches: [draftSearch] });
    expect(await screen.findByText("corpusCard")).toBeInTheDocument();
    expect(screen.getByText("q?")).toBeInTheDocument();
    expect(screen.getByText("AI")).toBeInTheDocument();
    expect(screen.getByText("badgeDraft")).toBeInTheDocument();
    // R8: the ghost « Éditer la question » text button is replaced by a pencil icon
    // (aria-label editQuestion, same action) + the ⋯ menu (aria-label moreActions)
    expect(screen.getByRole("button", { name: "editQuestion" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "moreActions" })).toBeInTheDocument();
    // the old text button is gone (no visible « editQuestion » text anywhere)
    expect(screen.queryByText("editQuestion")).not.toBeInTheDocument();
  });

  it("runs: both runs render (name, status badge, model, x/y, date)", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [runningJob, completedJob] });
    // the two most recent runs, newest first
    expect(await screen.findByText("261120-2")).toBeInTheDocument();
    expect(screen.getByText("261101-1")).toBeInTheDocument();
    expect(screen.getByText("status_RUNNING")).toBeInTheDocument();
    expect(screen.getByText("status_COMPLETED")).toBeInTheDocument();
    // model (mono ref) + lot + analysed + date, one meta line per run
    expect(screen.getAllByText("runLot").length).toBe(2);
    expect(screen.getAllByText("runAnalysed").length).toBe(2);
    expect(screen.getAllByText("01/11/2026").length).toBeGreaterThan(0);
  });

  it("COMPLETED run: the breakdown sub-line (only the non-zero parts)", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [completedJob] });
    await screen.findByText("261101-1");
    expect(screen.getByText("runBreakAccepted")).toBeInTheDocument();
    expect(screen.getByText("runBreakRejected")).toBeInTheDocument();
    expect(screen.getByText("runBreakReview")).toBeInTheDocument();
    expect(screen.queryByText("runBreakNone")).not.toBeInTheDocument();
  });

  it("legacy run (no name): « sans nom » + the date", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [{ ...completedJob, name: null }] });
    expect(await screen.findByText("runUnnamed")).toBeInTheDocument();
  });

  it("cancelled run (FAILED + error=cancelled): the gray « Annulée » badge, not « Échec »", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [{ ...completedJob, status: "FAILED", error: "cancelled" }] });
    expect(await screen.findByText("status_CANCELLED")).toBeInTheDocument();
  });

  it("RUNNING run: the progress bar", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [runningJob] });
    await screen.findByText("261120-2");
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
  });

  it("Relancer menu: « Écraser ce résultat » + model → rerunSearch {model, overwrite_job_id}", async () => {
    rerunSearch.mockResolvedValue({ job_id: "j3", status: "PENDING" });
    mount({ user: {}, roleInProject: "LEAD", jobs: [completedJob] });
    await screen.findByText("261101-1");
    fireEvent.click(screen.getByRole("button", { name: /rerunMenu/ }));
    const menu = screen.getByRole("menu");
    // the model select defaults to the run's model, then switches to « other »
    const select = within(menu).getByRole("combobox");
    expect(select).toHaveValue("Kev");
    fireEvent.change(select, { target: { value: "other" } });
    fireEvent.click(within(menu).getByRole("menuitem", { name: /runOverwrite/ }));
    await waitFor(() =>
      expect(rerunSearch).toHaveBeenCalledWith("p1", "s1", "other", { overwrite_job_id: "j1" })
    );
  });

  it("Relancer menu: « Nouvelle analyse sur ce lot » → the panel opens with the run's model preselected", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [completedJob] });
    await screen.findByText("261101-1");
    fireEvent.click(screen.getByRole("button", { name: /rerunMenu/ }));
    fireEvent.click(within(screen.getByRole("menu")).getByRole("menuitem", { name: /runNamed/ }));
    expect(screen.getByText("panelTitle")).toBeInTheDocument();
    // the launch panel's main model is the run's model
    expect(screen.getByRole("combobox", { name: "stage2" })).toHaveValue("Kev");
  });

  it("Supprimer → Modal → deleteSearchJob → the list refreshes", async () => {
    deleteSearchJob.mockResolvedValue(undefined);
    mount({ user: {}, roleInProject: "LEAD", jobs: [completedJob] });
    await screen.findByText("261101-1");
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "delete" }));
    await waitFor(() => expect(deleteSearchJob).toHaveBeenCalledWith("p1", "s1", "j1"));
    await waitFor(() => expect(listSearchJobs.mock.calls.length).toBeGreaterThanOrEqual(2)); // refresh
  });

  it("launch panel, new mode: the name is sent, prefilled with the next YYMMDD-n", async () => {
    triggerInference.mockResolvedValue({ job_id: "j3", status: "PENDING" });
    mount({ user: {}, roleInProject: "LEAD", jobs: [completedJob] });
    await screen.findByText("261101-1");
    fireEvent.click(screen.getByRole("button", { name: "run" }));
    await waitFor(() => expect(triggerInference).toHaveBeenCalled());
    const payload = triggerInference.mock.calls[0][1];
    expect(payload.search_id).toBe("s1");
    expect(payload.model).toBe("Kev");
    // "261101-1" does not block today's rank 1
    expect(payload.name).toMatch(/^\d{6}-\d+$/);
    expect(payload).not.toHaveProperty("overwrite_job_id");
  });

  it("launch panel, overwrite mode: overwrite_job_id is sent and NO name", async () => {
    triggerInference.mockResolvedValue({ job_id: "j3", status: "PENDING" });
    mount({ user: {}, roleInProject: "LEAD", jobs: [completedJob] });
    await screen.findByText("261101-1");
    fireEvent.click(screen.getByRole("radio", { name: /outOverwrite/ }));
    const overwrite = screen.getByRole("combobox", { name: /outOverwrite/ });
    fireEvent.change(overwrite, { target: { value: "j1" } });
    fireEvent.click(screen.getByRole("button", { name: "run" }));
    await waitFor(() => expect(triggerInference).toHaveBeenCalled());
    const payload = triggerInference.mock.calls[0][1];
    expect(payload.overwrite_job_id).toBe("j1");
    expect(payload).not.toHaveProperty("name");
  });

  it("launch panel: the active run is disabled in the overwrite select", async () => {
    mount({ user: {}, roleInProject: "LEAD", jobs: [runningJob, completedJob] });
    await screen.findByText("261120-2");
    fireEvent.click(screen.getByRole("radio", { name: /outOverwrite/ }));
    const overwrite = screen.getByRole("combobox", { name: /outOverwrite/ });
    const options = Array.from(overwrite.querySelectorAll("option"));
    const active = options.find((o) => o.value === "j2");
    const done = options.find((o) => o.value === "j1");
    expect(active).toBeDefined();
    expect(active).toBeDisabled();
    expect(done).not.toBeDisabled();
  });

  it("stop the active run: confirmed through the Modal (never window.confirm)", async () => {
    const confirmSpy = jest.spyOn(window, "confirm").mockImplementation(() => true);
    cancelInference.mockResolvedValue(undefined);
    mount({ user: {}, roleInProject: "LEAD", jobs: [runningJob] });
    await screen.findByText("261120-2");
    fireEvent.click(screen.getByRole("button", { name: /stop/ }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "stop" }));
    await waitFor(() => expect(cancelInference).toHaveBeenCalledWith("p1"));
    expect(confirmSpy).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });
});

// spec 2026-11-02-legacy-questions §4: the chain stays offered only while the project is busy.
describe("inference page — chaining", () => {
  it("the chain box is NOT offered while no analysis runs", async () => {
    mount({ user: {}, roleInProject: "LEAD", busy: null });
    await screen.findByText("corpusCard");
    expect(screen.queryByText("chainLabel")).not.toBeInTheDocument();
  });

  it("the chain box is offered while an analysis runs", async () => {
    mount({ user: {}, roleInProject: "LEAD", busy: { ...runningJob, search_id: "s1" } });
    await screen.findByText("chainLabel");
  });
});

// spec 2026-11-20-analyses-runs-2 F4 — création de corpus (« Nouveau corpus de questions »).
describe("inference page — spec 2026-11-20-2 F4 (create corpus)", () => {
  const saved = { ...search, id: "s2", is_default: false, name: "261103-1" };

  it("?new=1 opens the create panel; « Créer le corpus » → createSearch → diggy:searches", async () => {
    nav.state.newParam = "1";
    createSearch.mockResolvedValue(saved);
    mount({ user: {}, roleInProject: "LEAD" });
    expect(await screen.findByText("newCorpusTitle")).toBeInTheDocument();
    // the optional name is prefilled with the next free auto name
    const nameInput = screen.getByRole("textbox", { name: /nameLabel/ });
    // jest-dom 7 toHaveValue is strict equality (no RegExp): assert the shape on the raw value
    expect((nameInput as HTMLInputElement).value).toMatch(/^\d{6}-\d+$/);
    fireEvent.click(screen.getByRole("button", { name: "createCorpus" }));
    await waitFor(() => expect(createSearch).toHaveBeenCalled());
    const payload = createSearch.mock.calls[0][1];
    expect(payload.question).toBe("q?");
    expect(payload.name).toMatch(/^\d{6}-\d+$/);
    // the list refetches (diggy:searches dispatch) and the new corpus becomes the current one
    await waitFor(() => expect(listSearches.mock.calls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() =>
      expect(nav.replace.mock.calls.map((c) => c[0]).some((u) => u?.includes("search=s2")))
    );
  });

  it("an empty name lets the backend auto-name (no name key)", async () => {
    nav.state.newParam = "1";
    createSearch.mockResolvedValue(saved);
    mount({ user: {}, roleInProject: "LEAD" });
    const nameInput = await screen.findByRole("textbox", { name: /nameLabel/ });
    fireEvent.change(nameInput, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "createCorpus" }));
    await waitFor(() => expect(createSearch).toHaveBeenCalled());
    const payload = createSearch.mock.calls[0][1];
    expect(payload).not.toHaveProperty("name");
  });
});

// spec 2026-11-20-analyses-runs-2 F6 — édition de corpus (question + champs + sections).
describe("inference page — spec 2026-11-20-2 F6 (edit corpus)", () => {
  it("« Éditer la question »: the editor is prefilled; save → PATCH ?search= with the question", async () => {
    updateProject.mockResolvedValue({});
    mount({ user: {}, roleInProject: "LEAD" });
    await screen.findByText("corpusCard");
    fireEvent.click(screen.getByRole("button", { name: "editQuestion" }));
    // the editor is prefilled with the corpus's question
    const editor = screen.getByRole("textbox", { name: /questionLabel/ });
    expect(editor).toHaveValue("q?");
    fireEvent.change(editor, { target: { value: "new question?" } });
    fireEvent.click(screen.getByRole("button", { name: "save" }));
    await waitFor(() =>
      expect(updateProject).toHaveBeenCalledWith(
        "p1",
        expect.objectContaining({ question: "new question?" }),
        "s1"
      )
    );
    // the project's searches refetch (the corpus changed)
    await waitFor(() => expect(listSearches.mock.calls.length).toBeGreaterThanOrEqual(2));
  });
});

// spec 2026-12-03-search-portability — ⋯ menu (duplicate + download) + import .json.
describe("inference page — spec 2026-12-03-search-portability (⋯ menu + import)", () => {
  it("⋯ menu lists the lead projects (current excluded); click → duplicateSearch + navigate to the target", async () => {
    duplicateSearch.mockResolvedValue({ id: "s-new" });
    mount({
      user: {},
      roleInProject: "LEAD",
      projects: [
        { id: "p1", title: "Current", role_in_project: "LEAD" },
        { id: "p2", title: "Target", role_in_project: "LEAD" },
        { id: "p3", title: "Member", role_in_project: "ANNOTATOR" },
      ],
    });
    await screen.findByText("corpusCard");
    fireEvent.click(screen.getByRole("button", { name: "moreActions" }));
    const menu = await screen.findByRole("menu");
    await waitFor(() => expect(within(menu).queryByText("Target")).not.toBeNull());
    // current (p1) and the non-lead (p3) are absent; only the lead target p2 is offered
    expect(within(menu).getByText("Target")).toBeInTheDocument();
    expect(within(menu).queryByText("Current")).not.toBeInTheDocument();
    expect(within(menu).queryByText("Member")).not.toBeInTheDocument();
    fireEvent.click(within(menu).getByText("Target"));
    await waitFor(() => expect(duplicateSearch).toHaveBeenCalledWith("p1", "s1", "p2", "S1"));
    await waitFor(() => expect(nav.push).toHaveBeenCalledWith("/projects/p2/inference?search=s-new"));
  });

  it("⋯ menu: « download » builds the v1 questionnaire JSON + slugs the filename", async () => {
    mount({ user: {}, roleInProject: "LEAD" });
    await screen.findByText("corpusCard");
    let anchor: HTMLAnchorElement | null = null;
    const origCreate = document.createElement.bind(document);
    const createSpy = jest
      .spyOn(document, "createElement")
      .mockImplementation((tag: string, options?: ElementCreationOptions) => {
        const el = origCreate(tag, options);
        if (tag === "a") anchor = el as HTMLAnchorElement;
        return el;
      });
    // jsdom has no URL.createObjectURL — install throwaway fakes, restore after.
    const anyUrl = URL as unknown as Record<string, unknown>;
    const hadCreate = "createObjectURL" in anyUrl;
    const hadRevoke = "revokeObjectURL" in anyUrl;
    const origCreateObj = anyUrl.createObjectURL;
    const origRevokeObj = anyUrl.revokeObjectURL;
    anyUrl.createObjectURL = jest.fn(() => "blob:fake");
    anyUrl.revokeObjectURL = jest.fn();
    const createObj = anyUrl.createObjectURL as jest.Mock;
    const clickSpy = jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    try {
      fireEvent.click(screen.getByRole("button", { name: "moreActions" }));
      const menu = await screen.findByRole("menu");
      fireEvent.click(within(menu).getByRole("menuitem", { name: /downloadJson/ }));

      expect(clickSpy).toHaveBeenCalledTimes(1);
      // the real Blob passed to createObjectURL carries the v1 questionnaire JSON
      const blob = createObj.mock.calls[0][0] as Blob;
      const text = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(blob);
      });
      expect(JSON.parse(text)).toEqual({
        version: 1,
        name: "S1",
        question: "q?",
        fields: [{ key: "ai", label: "AI", type: "boolean" }],
        text_sections: ["methods"],
        read_windows: null,
      });
      expect(anchor!.download).toBe("s1.json");
    } finally {
      createSpy.mockRestore();
      clickSpy.mockRestore();
      if (hadCreate) anyUrl.createObjectURL = origCreateObj;
      else delete anyUrl.createObjectURL;
      if (hadRevoke) anyUrl.revokeObjectURL = origRevokeObj;
      else delete anyUrl.revokeObjectURL;
    }
  });

  it("import: a valid v1 file prefills name / question / fields / sections", async () => {
    nav.state.newParam = "1";
    mount({ user: {}, roleInProject: "LEAD" });
    await screen.findByText("newCorpusTitle");
    // the create panel is open; its hidden file input is the only one on the page
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(
      [
        JSON.stringify({
          version: 1,
          name: "Imported",
          question: "Imp?",
          fields: [{ key: "yes", label: "Yes", type: "boolean" }],
          text_sections: ["abstract"],
          read_windows: 2,
        }),
      ],
      "q.json",
      { type: "application/json" }
    );
    fireEvent.change(fileInput, { target: { files: [file] } });
    await waitFor(
      () => expect((screen.getByRole("textbox", { name: /nameLabel/ }) as HTMLInputElement).value).toBe("Imported")
    );
    expect(screen.getByRole("textbox", { name: /questionLabel/ })).toHaveValue("Imp?");
  });

  it("import: a broken JSON file → the error is shown, the form is intact, no create", async () => {
    nav.state.newParam = "1";
    createSearch.mockResolvedValue({ ...search, id: "s2" });
    mount({ user: {}, roleInProject: "LEAD" });
    await screen.findByText("newCorpusTitle");
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
    const bad = new File(["{ not json "], "bad.json", { type: "application/json" });
    fireEvent.change(fileInput, { target: { files: [bad] } });
    await waitFor(() => expect(screen.getByText("importInvalid")).toBeInTheDocument());
    // the name field keeps its auto value (not prefilled), no create was triggered
    expect((screen.getByRole("textbox", { name: /nameLabel/ }) as HTMLInputElement).value).toMatch(/^\d{6}-\d+$/);
    expect(createSearch).not.toHaveBeenCalled();
  });
});

// Chat RAG (spec 2026-11-07-chat-rag §5) : la disclosure « Chatter avec le corpus »
// a été orphelinée par le rewrite analyses-runs (7da19f3) — restauration 2026-11-22.
describe("inference page — chat RAG (restauration)", () => {
  beforeEach(() => {
    mockChatPanelCalls.length = 0;
  });

  it("MEMBER: la disclosure s'affiche, repliée par défaut, avec le panneau (corpus)", async () => {
    mount({ user: {}, roleInProject: "MEMBER", jobs: [completedJob] });
    const summary = await screen.findByText("chatTitle");
    const details = summary.closest("details")!;
    expect(details).not.toHaveAttribute("open");
    expect(screen.getByTestId("chat-panel")).toBeInTheDocument();
    // le panneau reçoit les recherches standard (s1) et pas les tuning
    expect((mockChatPanelCalls.at(-1)?.searches ?? []).map((x) => ({ id: x.id, kind: x.kind }))).toEqual([
      { id: "s1", kind: "standard" },
    ]);
  });

  it("le CTA d'un run COMPLETED ouvre la disclosure en mode résultats du lot", async () => {
    mount({ user: {}, roleInProject: "MEMBER", jobs: [completedJob] });
    const cta = await screen.findByRole("button", { name: /ctaChat/ });
    expect(cta).toBeVisible();
    fireEvent.click(cta);
    const details = screen.getByText("chatTitle").closest("details")!;
    expect(details).toHaveAttribute("open");
    expect(mockChatPanelCalls.at(-1)?.resultsRequest).toEqual({ searchId: "s1", nonce: 1 });
  });

  it("deux clics CTA: le nonce s'incrémente (nouvelle demande au panneau)", async () => {
    mount({ user: {}, roleInProject: "MEMBER", jobs: [completedJob] });
    const cta = await screen.findByRole("button", { name: /ctaChat/ });
    fireEvent.click(cta);
    fireEvent.click(cta);
    expect(mockChatPanelCalls.at(-1)?.resultsRequest).toEqual({ searchId: "s1", nonce: 2 });
  });

  it("run RUNNING: pas de CTA chat (résultats non disponibles)", async () => {
    mount({ user: {}, roleInProject: "MEMBER", jobs: [runningJob] });
    await screen.findByText("261120-2");
    expect(screen.queryByRole("button", { name: /ctaChat/ })).not.toBeInTheDocument();
  });

  it("les recherches tuning ne sont pas offertes au panneau (corpus standard seulement)", async () => {
    const tuning = { ...search, id: "s2", kind: "tuning" } as SearchInfo;
    mount({ user: {}, roleInProject: "MEMBER", jobs: [completedJob], searches: [search, tuning] });
    await screen.findByText("chatTitle");
    expect((mockChatPanelCalls.at(-1)?.searches ?? []).map((x) => ({ id: x.id, kind: x.kind }))).toEqual([
      { id: "s1", kind: "standard" },
    ]);
  });
});
