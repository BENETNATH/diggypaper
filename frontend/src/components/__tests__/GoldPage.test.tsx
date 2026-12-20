import { Suspense } from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import GoldPage from "@/app/projects/[id]/gold/page";
import * as api from "@/lib/api";
import { SearchInfo } from "@/lib/api";
import { useAuth } from "@/lib/auth";

type Catalog = Record<string, Record<string, string>>;

// The real fr messages: the spec pins the hint « 1 à {n} articles (analyse courante) ».
/* eslint-disable @typescript-eslint/no-require-imports */
jest.mock("next-intl", () => {
  const fr = require("../../messages/fr.json") as Catalog;
  return {
    useLocale: () => "fr",
    useTranslations: (ns: string) => (key: string, params?: Record<string, unknown>) => {
      const t = (fr[ns] ?? {})[key];
      if (t == null) return key;
      return String(t).replace(/\{(\w+)\}/g, (m: string, k: string) =>
        String((params ?? {})[k] ?? m)
      );
    },
  };
});
/* eslint-enable @typescript-eslint/no-require-imports */
jest.mock("next/navigation", () => ({
  useParams: () => ({ id: "p1" }),
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
  useSearchParams: () => ({ get: () => null, toString: () => "" }),
  usePathname: () => "/projects/p1/gold",
}));
jest.mock("@/lib/auth", () => ({ useAuth: jest.fn() }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listGold: jest.fn(),
  getProject: jest.fn(),
  listSearches: jest.fn(),
  createSearch: jest.fn(),
  deleteGold: jest.fn(),
  restoreGold: jest.fn(),
}));

const mockUseAuth = useAuth as unknown as jest.Mock;
const listGold = api.listGold as jest.Mock;
const getProject = api.getProject as jest.Mock;
const listSearches = api.listSearches as jest.Mock;
const deleteGold = api.deleteGold as jest.Mock;
const restoreGold = api.restoreGold as jest.Mock;

const search: SearchInfo = {
  id: "s1",
  name: "S1",
  kind: "standard",
  is_default: true,
  question: "q?",
  fields: [],
  text_sections: null,
  parent: null,
  parent_spec: null,
  created_at: null,
  created_by: null,
  lot_size: 10,
  predicted: 0,
  reviewed: 0,
  breakdown: {},
  to_review: 0,
  last_job: null,
  last_benchmark: null,
};

function mountGold(gold: Array<Record<string, unknown>> = []) {
  mockUseAuth.mockReturnValue({ user: { role: "RESEARCHER" }, loading: false });
  listGold.mockResolvedValue(gold);
  getProject.mockResolvedValue({
    role_in_project: "LEAD",
    question_set: true,
    question: "q?",
    fields: [],
    text_sections: ["methods"],
  });
  listSearches.mockResolvedValue([search]);
  return render(
    <Suspense fallback={null}>
      <GoldPage />
    </Suspense>
  );
}

// spec 2026-11-02-frontend-vocabulary-a11y-polish §6
describe("gold page — blind sample: hierarchy + bounds", () => {
  it("« Créer et commencer la relecture » is secondary (primary stays « Ajouter toutes les relectures au gold »)", async () => {
    mountGold();
    const blind = await screen.findByRole("button", { name: "Créer et commencer la relecture" });
    expect(blind).not.toHaveClass("bg-primary");
    expect(blind).toHaveClass("border-border");
    const addAll = screen.getByRole("button", { name: "Ajouter toutes les relectures au gold" });
    expect(addAll).toHaveClass("bg-primary");
  });

  it("« Nombre d'articles »: min=1, max = the current analysis's lot", async () => {
    mountGold();
    const input = await screen.findByLabelText(/Nombre d'articles/);
    expect(input).toHaveAttribute("min", "1");
    expect(input).toHaveAttribute("max", "10");
  });

  it("the blindNHint bound is shown", async () => {
    mountGold();
    expect(await screen.findByText("1 à 10 articles (analyse courante)")).toBeInTheDocument();
  });
});

describe("gold page — spec v4 R5 : revues des autres membres", () => {
  const row = {
    id: "g1",
    article_id: "a1",
    article_title: "Titre A",
    ground_truth_json: { ai: true, confidence_score: 0.9 },
    search_id: "s1",
    source: {
      annotation_id: "ann1",
      by: "Alain",
      at: "2026-11-01T00:00:00",
      status: "VALIDATED" as const,
      blind: false,
    },
    added_by: "Alain",
    stale: false,
    human_reviews: [
      {
        user_id: "u-other",
        by: "Alice",
        at: "2026-11-02T00:00:00",
        status: "VALIDATED",
        blind: false,
        answers: { ai: false, confidence_score: 0.8 },
        confidence: 0.8,
      },
      {
        user_id: "u-me",
        by: "Moi",
        at: "2026-11-03T00:00:00",
        status: "VALIDATED",
        blind: false,
        answers: { ai: true, confidence_score: 0.5 },
        confidence: 0.5,
      },
    ],
  };

  it("shows the others' latest human review (name + answer), never the caller's own", async () => {
    mockUseAuth.mockReturnValue({ user: { id: "u-me", role: "RESEARCHER" }, loading: false });
    listGold.mockResolvedValue([row]);
    getProject.mockResolvedValue({
      role_in_project: "ANOTATOR",
      question_set: true,
      question: "q?",
      fields: [{ key: "ai", label: "IA", type: "boolean" }],
      text_sections: ["methods"],
    });
    listSearches.mockResolvedValue([search]);
    render(
      <Suspense fallback={null}>
        <GoldPage />
      </Suspense>
    );
    expect(await screen.findByText(/Revue humaine \(les autres\)/)).toBeInTheDocument();
    // Alice answered « Non » on the IA question, 80 % confidence
    expect(screen.getByText("Alice : non · 80 %")).toBeInTheDocument();
    // the caller's own review stays out of the « les autres » block
    expect(screen.queryByText("Moi")).not.toBeInTheDocument();
  });
});

describe("gold page — deleted current search (dead stored id)", () => {
  it("no « search not found »: the 404 falls back to the default search and stays usable", async () => {
    sessionStorage.setItem("diggy:search:p1", "dead-id");
    mockUseAuth.mockReturnValue({ user: { role: "RESEARCHER" }, loading: false });
    // the deleted search 404s; the default (no id) succeeds
    listGold.mockImplementation((_p, sid) =>
      sid === "dead-id" ? Promise.reject(new api.ApiError(404, "search not found")) : Promise.resolve([])
    );
    getProject.mockImplementation((_p, sid) =>
      sid === "dead-id"
        ? Promise.reject(new api.ApiError(404, "search not found"))
        : Promise.resolve({
            role_in_project: "LEAD",
            question_set: true,
            question: "q?",
            fields: [],
            text_sections: ["methods"],
          })
    );
    listSearches.mockResolvedValue([search]); // dead-id is not in the list
    render(
      <Suspense fallback={null}>
        <GoldPage />
      </Suspense>
    );
    // the 404 on the dead search falls back to the default search (no id)
    await waitFor(() => expect(listGold).toHaveBeenCalledWith("p1", undefined));
    // the raw « search not found » error is not shown
    expect(screen.queryByText(/search not found/i)).not.toBeInTheDocument();
    // the gold flow is still offered (a way to build the gold / create a lot)
    expect(
      await screen.findByRole("button", { name: "Créer et commencer la relecture" })
    ).toBeInTheDocument();
    sessionStorage.removeItem("diggy:search:p1");
  });
});

// spec 2026-11-09-clarte-2 — R3: no corpus → the page-level empty state
describe("gold page — spec clarte-2 R3: no corpus", () => {
  function mountNoCorpus(role_in_project: "LEAD" | "ANNOTATOR") {
    mockUseAuth.mockReturnValue({ user: { role: "RESEARCHER" }, loading: false });
    listGold.mockResolvedValue([]);
    getProject.mockResolvedValue({
      role_in_project,
      question_set: true,
      question: "q?",
      fields: [],
      text_sections: ["methods"],
      article_count: 0,
    });
    listSearches.mockResolvedValue([search]);
    return render(
      <Suspense fallback={null}>
        <GoldPage />
      </Suspense>
    );
  }

  it("no articles → the « no analysis without articles » state with the « Importer » CTA for a lead", async () => {
    mountNoCorpus("LEAD");
    expect(await screen.findByText("Aucune analyse possible sans articles")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Importer" })).toHaveAttribute("href", "/projects/p1/import");
  });

  it("no articles → the same message without any CTA for a member", async () => {
    mountNoCorpus("ANNOTATOR");
    expect(await screen.findByText("Aucune analyse possible sans articles")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Importer" })).not.toBeInTheDocument();
  });
});

// audit 2026-11-10 P2-12 — the gold list is paginated (50/page, client-side)
describe("gold page — pagination (audit 2026-11-10 P2-12)", () => {
  const makeGold = (n: number) =>
    Array.from({ length: n }, (_, i) => ({
      id: `g${i + 1}`,
      article_id: `a${i + 1}`,
      article_title: `Article ${i + 1}`,
      ground_truth_json: {},
      search_id: "s1",
    }));

  it("shows the first page only; « Suivant » reaches the rest", async () => {
    mountGold(makeGold(52));
    expect(await screen.findByText("Article 1")).toBeInTheDocument();
    expect(screen.queryByText("Article 51")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Suivant" }));
    expect(await screen.findByText("Article 51")).toBeInTheDocument();
    expect(screen.queryByText("Article 1")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Suivant" })).toBeDisabled();
  });
});

// caveman-review 2026-11-10: after a delete the current page must not exceed the new
// total — otherwise the list is blank ("3 / 2", nothing to read).
describe("gold page — page clamp after delete (caveman-review 2026-11-10)", () => {
  it("clamps to the last page when the delete empties the current one", async () => {
    mockUseAuth.mockReturnValue({ user: { id: "u1", role: "RESEARCHER" }, loading: false });
    const items = Array.from({ length: 101 }, (_, i) => ({
      id: `g${i + 1}`,
      article_id: `a${i + 1}`,
      article_title: `Article ${i + 1}`,
      ground_truth_json: {},
      search_id: "s1",
      added_by: "u1", // removable by the caller
    }));
    let world = items; // the dataset as seen by the page
    let removed: (typeof items)[number] | undefined;
    listGold.mockImplementation(async () => world);
    deleteGold.mockImplementation(async () => {
      removed = world[world.length - 1];
      world = world.slice(0, 100); // "Article 101" is gone
    });
    restoreGold.mockImplementation(async () => {
      if (removed) world = [...world, removed];
      return removed;
    });
    getProject.mockResolvedValue({
      role_in_project: "LEAD",
      question_set: true,
      question: "q?",
      fields: [],
      text_sections: ["methods"],
    });
    listSearches.mockResolvedValue([search]);
    render(
      <Suspense fallback={null}>
        <GoldPage />
      </Suspense>
    );
    expect(await screen.findByText("Article 1")).toBeInTheDocument();

    // go to the last page (page 3, only "Article 101")
    fireEvent.click(screen.getByRole("button", { name: "Suivant" }));
    fireEvent.click(screen.getByRole("button", { name: "Suivant" }));
    expect(await screen.findByText("Article 101")).toBeInTheDocument();

    // spec 2026-12-20-corbeille R1 : suppression directe (plus de Modal) —
    // la ligne d'undo prend la place de la référence retirée.
    fireEvent.click(screen.getByRole("button", { name: "Retirer" }));
    expect(await screen.findByText("2 / 2")).toBeInTheDocument();
    expect(screen.getByText("Article 100")).toBeInTheDocument();
    expect(deleteGold).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Suivant" })).toBeDisabled();
    // la ligne d'undo inline (R10) : titre + détail, hors de la tranche paginée
    const undoRow = await screen.findByRole("status");
    expect(undoRow).toHaveTextContent("Référence gold supprimée");
    expect(undoRow).toHaveTextContent("Article 101");
    // « Annuler » restaure (R3) : la pagination redevient 3 pages (page courante 3),
    // « Article 101 » revient dans la liste, la ligne d'undo disparaît.
    fireEvent.click(within(undoRow).getByRole("button", { name: "Annuler" }));
    expect(restoreGold).toHaveBeenCalledWith("p1", "g101");
    // le mock restaure le dataset ; la page le recharge (load) puis re-rend.
    await waitFor(() => expect(world.length).toBe(101));
    expect(await screen.findByText("Article 101")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Suivant" })).toBeDisabled();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});
