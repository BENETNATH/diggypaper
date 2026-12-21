import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import * as api from "@/lib/api";
import { TRASH_EVENT_NAME, TrashChange, notifyTrashChanged } from "@/lib/trashEvents";
import WatchesPage from "../page";

// i18n keys returned as-is: the tests do not depend on the message files.
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useLocale: () => "fr", useTranslations: () => t };
});
jest.mock("next/navigation", () => ({
  useParams: () => ({ id: "p1" }),
  usePathname: () => "/projects/p1/watches",
  useSearchParams: () => ({ get: () => null, toString: () => "" }),
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
}));
jest.mock("@/lib/auth", () => ({
  useAuth: () => ({ user: { id: "u1", email: "lead@lab.fr", role: "RESEARCHER" }, loading: false }),
}));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listWatches: jest.fn(),
  createWatch: jest.fn(),
  updateWatch: jest.fn(),
  deleteWatch: jest.fn(),
  restoreWatch: jest.fn(),
  runWatch: jest.fn(),
  listSearches: jest.fn(),
}));

const SEARCH: api.SearchInfo = {
  id: "s1",
  name: "Recherche principale",
  kind: "standard",
  is_default: true,
  question: "Q ?",
  fields: [{ key: "ai", label: "Uses AI", type: "boolean" }],
  text_sections: null,
  parent: null,
  parent_spec: null,
  created_at: null,
  created_by: "u1",
  lot_size: 10,
  predicted: 10,
  reviewed: 0,
  breakdown: {},
  to_review: 0,
  last_job: null,
  last_benchmark: null,
};

const WATCH: api.Watch = {
  id: "w1",
  source: "pubmed",
  source_name: "PubMed",
  query: "rat phenotyping",
  date_from: null,
  search: { id: "s1", name: "Recherche principale" },
  match_threshold: null,
  notify_all: false,
  criteria: null,
  combine: null,
  last_run_at: "2026-11-06T08:00:00Z",
  last_matched: {
    run_at: "2026-11-06T08:00:00Z",
    found: 3,
    imported: 2,
    matched: 1,
    matched_ids: ["a1"],
    matched_details: [{ id: "a1", title: "Nouvel article", pmid: "P1", confidence: 0.9 }],
    new: ["1"],
    job_id: "j1",
  },
  status: "ACTIVE",
  created_by: "Lead",
  created_at: "2026-11-01T00:00:00Z",
};

beforeEach(() => {
  (api.listSearches as jest.Mock).mockReset().mockResolvedValue([SEARCH]);
  (api.listWatches as jest.Mock).mockReset();
  (api.createWatch as jest.Mock).mockReset().mockResolvedValue(WATCH);
  (api.updateWatch as jest.Mock).mockReset().mockResolvedValue(WATCH);
  (api.deleteWatch as jest.Mock).mockReset().mockResolvedValue(undefined);
  (api.restoreWatch as jest.Mock).mockReset().mockResolvedValue(WATCH);
  (api.runWatch as jest.Mock).mockReset().mockResolvedValue(WATCH);
});

async function renderWith(watches: api.Watch[]) {
  (api.listWatches as jest.Mock).mockResolvedValue(watches);
  render(<WatchesPage />);
  await screen.findByRole("heading", { name: "title" });
}

describe("watches page", () => {
  it("empty state offers to create a watch", async () => {
    await renderWith([]);
    expect(screen.getByText("empty")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "new" })).toBeInTheDocument();
  });

  it("lists a watch with source, query, status and the last matching article", async () => {
    await renderWith([WATCH]);
    expect(screen.getByText("PubMed")).toBeInTheDocument();
    expect(screen.getByText("status_ACTIVE")).toBeInTheDocument();
    expect(screen.getByText("rat phenotyping")).toBeInTheDocument();
    // last pass: the matching article (title + pmid) is visible
    expect(screen.getByText("Nouvel article")).toBeInTheDocument();
    expect(screen.getByText("P1")).toBeInTheDocument();
  });

  it("shows the criteria summary on a criteria-based watch", async () => {
    await renderWith([
      {
        ...WATCH,
        criteria: [
          { kind: "field", field_key: "ai", expected: true, conf_min: 0.7 },
          { kind: "free", question: "In vivo ?", expected: true },
        ],
        combine: "OR",
      },
    ]);
    expect(screen.getByText("2 criteria · OR")).toBeInTheDocument();
  });

  it("runs a pass on demand", async () => {
    await renderWith([WATCH]);
    fireEvent.click(screen.getByRole("button", { name: "runNow" }));
    await waitFor(() => expect(api.runWatch).toHaveBeenCalledWith("p1", "w1"));
  });

  it("pauses an active watch", async () => {
    await renderWith([WATCH]);
    fireEvent.click(screen.getByRole("button", { name: "pause" }));
    await waitFor(() =>
      expect(api.updateWatch).toHaveBeenCalledWith("p1", "w1", { status: "PAUSED" })
    );
  });

  it("resumes a paused watch", async () => {
    await renderWith([{ ...WATCH, status: "PAUSED" }]);
    expect(screen.getByText("status_PAUSED")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "resume" }));
    await waitFor(() =>
      expect(api.updateWatch).toHaveBeenCalledWith("p1", "w1", { status: "ACTIVE" })
    );
  });

  // spec 2026-12-20-veille-suppression-annulable: le Modal de confirmation est retiré —
  // la suppression s'exécute immédiatement ; spec 2026-12-21-corbeille : plus
  // d'UndoRow inline, le feedback visuel vit dans la corbeille de la navbar.
  it("deletes a watch immediately — no confirmation dialog", async () => {
    await renderWith([WATCH]);
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() => expect(api.deleteWatch).toHaveBeenCalledWith("p1", "w1"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  // spec 2026-12-21-corbeille R1/R5 : plus d'UndoRow inline ni de message de
  // succès — la suppression n'affiche rien sur la page (la corbeille fait foi).
  it("shows no undo row and no success message after a delete", async () => {
    await renderWith([WATCH]);
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() => expect(api.deleteWatch).toHaveBeenCalledWith("p1", "w1"));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText("deleteSuccess")).not.toBeInTheDocument();
  });

  // MD-1 : l'annulation inline disparaît — elle se fait uniquement depuis le
  // panneau Corbeille ; la page ne restaure plus elle-même.
  it("offers no inline undo — the page never restores (the trash panel does)", async () => {
    await renderWith([WATCH]);
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() => expect(api.deleteWatch).toHaveBeenCalledWith("p1", "w1"));
    expect(screen.queryByRole("button", { name: "undo" })).not.toBeInTheDocument();
    expect(api.restoreWatch).not.toHaveBeenCalled();
  });

  // R2 : chaque suppression annonce son propre nom dans l'événement corbeille
  // (pop + annonce sr-only dans le menu navbar).
  it("announces each deletion with its own label", async () => {
    const other: api.Watch = { ...WATCH, id: "w2", query: "second query" };
    (api.listWatches as jest.Mock)
      .mockResolvedValueOnce([WATCH, other])
      .mockResolvedValueOnce([other])
      .mockResolvedValueOnce([]);
    const seen: TrashChange[] = [];
    const on = (e: Event) => seen.push((e as CustomEvent<TrashChange>).detail);
    window.addEventListener(TRASH_EVENT_NAME, on);
    render(<WatchesPage />);
    await screen.findByRole("heading", { name: "title" });
    fireEvent.click(screen.getAllByRole("button", { name: "delete" })[0]);
    await waitFor(() =>
      expect(seen).toEqual([{ type: "watches", source: "page", label: "PubMed – rat phenotyping" }])
    );
    // attendre que la liste se réduise à la carte restante avant le deuxième delete
    await waitFor(() =>
      expect(screen.getAllByRole("button", { name: "delete" })).toHaveLength(1)
    );
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() =>
      expect(seen).toEqual([
        { type: "watches", source: "page", label: "PubMed – rat phenotyping" },
        { type: "watches", source: "page", label: "PubMed – second query" },
      ])
    );
    window.removeEventListener(TRASH_EVENT_NAME, on);
  });

  // spec 2026-12-20-corbeille §9 (run 4) : le panneau Corbeille quitte la tête de
  // page — il vit dans le TopBar (déroulé ancré sous l'icône). Les trois tests
  // d'alors (panneau replié en page, « Supprimé par X · date », message vide)
  // encodaient l'emplacement supprimé : leur couverture vit dans
  // TrashPanel.test.tsx ; le contrat de la page est celui de l'événement window.
  it("no longer hosts the trash panel (moved to the navbar, §9)", async () => {
    await renderWith([WATCH]);
    expect(screen.queryByText("hint")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "title" })).not.toBeInTheDocument();
  });

  it("reloads the list when a watch is restored from the navbar trash menu", async () => {
    await renderWith([WATCH]);
    await waitFor(() => expect(api.listWatches).toHaveBeenCalledTimes(1));
    notifyTrashChanged({ type: "watches", source: "navbar" });
    await waitFor(() => expect(api.listWatches).toHaveBeenCalledTimes(2));
  });

  it("ignores navbar restores of other entity types", async () => {
    await renderWith([WATCH]);
    await waitFor(() => expect(api.listWatches).toHaveBeenCalledTimes(1));
    notifyTrashChanged({ type: "models", source: "navbar" });
    await new Promise((r) => setTimeout(r, 0)); // laisser passer une éventuelle relecture
    expect(api.listWatches).toHaveBeenCalledTimes(1);
  });

  // la suppression de la page annonce le changement : le badge du menu navbar
  // se resynchronise (remplace l'ancien reloadToken hôte).
  it("announces a deletion to the navbar trash menu (badge resync)", async () => {
    await renderWith([WATCH]);
    const seen: TrashChange[] = [];
    const on = (e: Event) => seen.push((e as CustomEvent<TrashChange>).detail);
    window.addEventListener(TRASH_EVENT_NAME, on);
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() =>
      expect(seen).toEqual([{ type: "watches", source: "page", label: "PubMed – rat phenotyping" }])
    );
    window.removeEventListener(TRASH_EVENT_NAME, on);
  });

  it("active card offers run, pause and delete as icon buttons (accessible names)", async () => {
    await renderWith([WATCH]);
    expect(screen.getByRole("button", { name: "runNow" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "pause" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "delete" })).toBeInTheDocument();
  });

  it("paused card offers resume + delete only (mockup v3.1: no runNow on PAUSED)", async () => {
    await renderWith([{ ...WATCH, status: "PAUSED" }]);
    expect(screen.queryByRole("button", { name: "runNow" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "resume" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "delete" })).toBeInTheDocument();
  });
});

describe("watches create form", () => {
  it("creates a watch with the chosen search, source and query", async () => {
    await renderWith([]);
    fireEvent.click(screen.getByRole("button", { name: "new" }));
    const query = await screen.findByRole("textbox", { name: /query/ });
    fireEvent.change(query, { target: { value: "rat phenotype" } });
    fireEvent.click(screen.getByRole("button", { name: "create" }));
    await waitFor(() =>
      expect(api.createWatch).toHaveBeenCalledWith("p1", {
        search_id: "s1",
        source: "pubmed",
        query: "rat phenotype",
        date_from: null,
        notify_all: false,
        criteria: null,
        combine: null,
      })
    );
  });

  it("sends the alert criteria and the combine mode when built", async () => {
    await renderWith([]);
    fireEvent.click(screen.getByRole("button", { name: "new" }));
    const query = await screen.findByRole("textbox", { name: /query/ });
    fireEvent.change(query, { target: { value: "q" } });
    fireEvent.click(screen.getByRole("button", { name: "criteriaAdd" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: /critConfMin/ }), {
      target: { value: "0.7" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "notifyAll" }));
    fireEvent.click(screen.getByRole("button", { name: "create" }));
    await waitFor(() =>
      expect(api.createWatch).toHaveBeenCalledWith("p1", {
        search_id: "s1",
        source: "pubmed",
        query: "q",
        date_from: null,
        notify_all: true,
        criteria: [{ kind: "field", field_key: "ai", expected: true, conf_min: 0.7 }],
        combine: "AND",
      })
    );
  });

  it("refuses to create without a query", async () => {
    await renderWith([]);
    fireEvent.click(screen.getByRole("button", { name: "new" }));
    await screen.findByRole("textbox", { name: /query/ });
    fireEvent.submit(screen.getByRole("button", { name: "create" }).closest("form")!);
    expect(screen.getByRole("alert")).toHaveTextContent("requiredFields");
    expect(api.createWatch).not.toHaveBeenCalled();
  });
});
