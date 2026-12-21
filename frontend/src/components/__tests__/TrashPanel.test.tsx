import { render, screen, fireEvent, waitFor, within, act } from "@testing-library/react";
import * as api from "@/lib/api";
import { TrashPanel } from "@/components/TrashPanel";
import { TRASH_EVENT_NAME, TrashChange, notifyTrashChanged } from "@/lib/trashEvents";

// i18n keys returned as-is: the tests do not depend on the message files.
// Le label dynamique de l'icône vaut donc "iconEmpty" (0) / "iconCount" (> 0).
// Exception movedToTrash (spec 2026-12-21-corbeille R4) : le label interpolé est
// vérifiable → le mock rend « movedToTrash:<label> » pour cette clé uniquement.
jest.mock("next-intl", () => {
  const t = (key: string, params?: Record<string, unknown>) =>
    key === "movedToTrash" ? `movedToTrash:${String(params?.label ?? "")}` : key;
  return { useLocale: () => "fr", useTranslations: () => t };
});

jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listTrash: jest.fn(),
  restoreModel: jest.fn(),
  restoreWatch: jest.fn(),
  restoreGold: jest.fn(),
  restoreBenchmark: jest.fn(),
}));

const WATCH: api.TrashItem = {
  type: "watches",
  id: "w1",
  label: "PubMed — rat phenotyping",
  deletedAt: "2026-12-20T10:00:00Z",
  deletedBy: "alice",
  projectId: "p1",
};
const MODEL: api.TrashItem = {
  type: "models",
  id: "m1",
  label: "qwen2.5:3b",
  deletedAt: "2026-12-19T09:00:00Z",
  deletedBy: "bob",
  projectId: null, // modèle — son restore n'est pas projeté
};
const GOLD: api.TrashItem = {
  type: "gold",
  id: "g1",
  label: "PMID 1234",
  deletedAt: "2026-12-18T08:00:00Z",
  deletedBy: null, // legacy row (R12) — date only
  projectId: "p1",
};

function mockTrash(items: api.TrashItem[]) {
  (api.listTrash as jest.Mock).mockReset().mockResolvedValue(items);
  (api.restoreModel as jest.Mock).mockReset().mockResolvedValue({});
  (api.restoreWatch as jest.Mock).mockReset().mockResolvedValue({});
  (api.restoreGold as jest.Mock).mockReset().mockResolvedValue({});
  (api.restoreBenchmark as jest.Mock).mockReset().mockResolvedValue({});
}

/** Le bouton-icône de la navbar (nom accessible = label dynamique iconEmpty /
 *  iconCount — le mock next-intl renvoie la clé ; unique : les boutons Restaurer
 *  portent le nom « restore »). Fonctionne fermé ET ouvert. */
function iconButton() {
  return screen.getByRole("button", { name: /icon/ });
}

/** Ouvre le déroulé ancré (clic sur l'icône) et attend le corps du panneau. */
async function renderOpen(items: api.TrashItem[]) {
  mockTrash(items);
  render(<TrashPanel />);
  // badge = nombre d'éléments accessibles (asynchrone) ; label → iconCount
  await waitFor(() => expect(iconButton()).toHaveAttribute("aria-label", "iconCount"));
  fireEvent.click(iconButton());
  await screen.findByText("hint");
}

describe("TrashPanel — déroulé navbar (spec 2026-12-20-corbeille §9)", () => {
  it("is collapsed by default with the accessible count as badge", async () => {
    mockTrash([WATCH, MODEL, GOLD]);
    render(<TrashPanel />);
    const toggle = iconButton();
    expect(toggle).toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-expanded", "false"); // R11 : replié
    expect(screen.queryByText("hint")).not.toBeInTheDocument();
    await waitFor(() => expect(toggle).toHaveTextContent("3"));
  });

  // §9 : badge caché si 0 — le label bascule sur la clé « vide ».
  it("hides the badge when the trash is empty", async () => {
    mockTrash([]);
    render(<TrashPanel />);
    const toggle = iconButton();
    await waitFor(() => expect(toggle).toHaveAttribute("aria-label", "iconEmpty"));
    expect(toggle).toHaveTextContent("");
  });

  it("shows the empty message when the trash has nothing", async () => {
    mockTrash([]);
    render(<TrashPanel />);
    fireEvent.click(iconButton());
    // « empty » n'existe que dans le déroulé ici (plus de panneau page hôte)
    const menu = screen.getByRole("region", { name: "title" });
    expect(await within(menu).findByText("empty")).toBeInTheDocument();
  });

  it("shows a section per non-empty type only, with its own counter", async () => {
    await renderOpen([WATCH, MODEL]);
    expect(screen.getByText("sectionWatches")).toBeInTheDocument();
    expect(screen.getByText("sectionModels")).toBeInTheDocument();
    // benchmarks/gold vides : sections masquées
    expect(screen.queryByText("sectionGold")).not.toBeInTheDocument();
    expect(screen.queryByText("sectionBenchmarks")).not.toBeInTheDocument();
    expect(screen.getByText("PubMed — rat phenotyping")).toBeInTheDocument();
    expect(screen.getByText("qwen2.5:3b")).toBeInTheDocument();
  });

  it("renders « Supprimé par X · date » and the date-only fallback for a null author", async () => {
    await renderOpen([WATCH, GOLD]);
    // seul l'item avec auteur porte « Supprimé par » (R12 : legacy → date seule)
    const metas = screen.getAllByText(/deletedBy/);
    expect(metas).toHaveLength(1);
    expect(metas[0]).toHaveTextContent("alice");
    expect(metas[0]).toHaveTextContent(
      new Date(WATCH.deletedAt as string).toLocaleString()
    );
    expect(
      screen.getByText(new Date(GOLD.deletedAt as string).toLocaleString())
    ).toBeInTheDocument();
  });

  // R6 : filtre client-side — libellé + auteur, sections vides masquées,
  // compteurs resynchronisés (section + badge global = visible).
  it("filters on label and deletedBy, case-insensitive, and resyncs the counters", async () => {
    const other: api.TrashItem = { ...WATCH, id: "w2", label: "Europe PMC — bats", deletedBy: "zoe" };
    await renderOpen([WATCH, MODEL, other]);
    const toggle = iconButton();
    expect(toggle).toHaveTextContent("3");
    const input = screen.getByRole("searchbox", { name: "searchLabel" });
    fireEvent.change(input, { target: { value: "ALICE" } });
    // seul l'item d'alice reste : badge global + section resynchronisés
    await waitFor(() => expect(toggle).toHaveTextContent("1"));
    expect(screen.getByText("PubMed — rat phenotyping")).toBeInTheDocument();
    expect(screen.queryByText("qwen2.5:3b")).not.toBeInTheDocument();
    expect(screen.queryByText("Europe PMC — bats")).not.toBeInTheDocument();
    // la section Models (vide) est masquée
    expect(screen.queryByText("sectionModels")).not.toBeInTheDocument();
    expect(screen.getByText("sectionWatches")).toBeInTheDocument();
    // le filtre porte aussi sur l'auteur
    fireEvent.change(input, { target: { value: "zoe" } });
    await waitFor(() => expect(toggle).toHaveTextContent("1"));
    expect(screen.getByText("Europe PMC — bats")).toBeInTheDocument();
  });

  it("shows the « no result » message when the filter matches nothing", async () => {
    await renderOpen([WATCH]);
    fireEvent.change(screen.getByRole("searchbox", { name: "searchLabel" }), {
      target: { value: "zzz" },
    });
    expect(await screen.findByText("noResult")).toBeInTheDocument();
    expect(screen.queryByText("PubMed — rat phenotyping")).not.toBeInTheDocument();
    // la recherche reste saisissable pour effacer le filtre (maquette §9)
    expect(screen.getByRole("searchbox", { name: "searchLabel" })).toBeInTheDocument();
  });

  // R3 : chaque type de la corbeille appelle son endpoint de restauration.
  it.each([
    ["models", MODEL, api.restoreModel, ["m1"]],
    ["watches", WATCH, api.restoreWatch, ["p1", "w1"]],
    ["gold", GOLD, api.restoreGold, ["p1", "g1"]],
  ] as const)("restores a %s item through its endpoint", async (_, item, restore, args) => {
    await renderOpen([item]);
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    await waitFor(() =>
      expect(restore as jest.Mock).toHaveBeenCalledWith(...(args as [string]))
    );
  });

  // §9 : le restore projet suit le projet d'ORIGINE de l'item (cross-projet) ;
  // le repli page hôte a disparu — plus de prop projectId au composant.
  it("restores a watch through its source project", async () => {
    const foreign: api.TrashItem = { ...WATCH, id: "w9", projectId: "p2" };
    await renderOpen([foreign]);
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    await waitFor(() => expect(api.restoreWatch).toHaveBeenCalledWith("p2", "w9"));
  });

  // §9 : projectId null sur un item projeté (cas théorique legacy) → l'erreur
  // existante restoreFailed, sans appel (remplace l'ancien repli hôte).
  it("refuses a project-scoped restore without projectId — restoreFailed, no call", async () => {
    const legacy: api.TrashItem = { ...WATCH, id: "w8", projectId: null };
    await renderOpen([legacy]);
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("restoreFailed");
    expect(api.restoreWatch).not.toHaveBeenCalled();
  });

  // §9 : plus de reloadToken hôte — un changement de corbeille annoncé par une
  // page (suppression / annulation) fait relire le menu (badge + items).
  it("re-reads the trash when a page announces a trash change", async () => {
    mockTrash([WATCH]);
    render(<TrashPanel />);
    await waitFor(() => expect(api.listTrash).toHaveBeenCalledTimes(1));
    notifyTrashChanged({ type: "watches", source: "page" });
    await waitFor(() => expect(api.listTrash).toHaveBeenCalledTimes(2));
  });

  // §9 : après un restore depuis le menu, l'événement window remplace l'ancien
  // onRestored — la page courante se resynchronise, et le menu se relit aussi.
  it("announces a navbar restore (source navbar) and re-reads the trash", async () => {
    mockTrash([MODEL]);
    const seen: TrashChange[] = [];
    const on = (e: Event) => seen.push((e as CustomEvent<TrashChange>).detail);
    window.addEventListener(TRASH_EVENT_NAME, on);
    render(<TrashPanel />);
    fireEvent.click(iconButton());
    await screen.findByText("hint");
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    await waitFor(() => expect(api.restoreModel).toHaveBeenCalledWith("m1"));
    await waitFor(() =>
      expect(seen).toEqual([{ type: "models", source: "navbar" }])
    );
    // le menu se resynchronise via son propre écouteur de l'événement
    await waitFor(() => expect(api.listTrash).toHaveBeenCalledTimes(2));
    window.removeEventListener(TRASH_EVENT_NAME, on);
  });

  // §9 : ouverture → focus recherche ; Échap / clic extérieur → fermeture +
  // focus rendu au bouton.
  it("focuses the search on open, closes on Escape and returns focus to the icon", async () => {
    await renderOpen([WATCH]);
    expect(document.activeElement).toBe(screen.getByRole("searchbox"));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(iconButton()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("hint")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(iconButton());
  });

  it("closes on an outside click (mousedown — house pattern Menu.tsx)", async () => {
    await renderOpen([WATCH]);
    fireEvent.mouseDown(document.body);
    expect(iconButton()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("hint")).not.toBeInTheDocument();
  });

  // un clic dans le déroulé (filtre, restauration) ne ferme pas
  it("stays open when clicking inside the dropdown", async () => {
    await renderOpen([WATCH]);
    fireEvent.mouseDown(screen.getByRole("searchbox"));
    expect(iconButton()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("hint")).toBeInTheDocument();
  });
});

// spec 2026-12-21-corbeille R3/R4 : à chaque suppression annoncée par une page
// (source "page"), l'icône corbeille poppe one-shot (~350 ms — classe CSS retirée
// à ~400 ms, le badge enfant suit la transformation) et le nom est annoncé dans
// une région sr-only aria-live (effacée ~1 s pour la ré-annonce). Le restore du
// panneau (source "navbar") ne poppe pas ; prefers-reduced-motion → aucune classe
// (le badge se met à jour via le reload existant).
describe("TrashPanel — pop + annonce à la suppression (spec 2026-12-21-corbeille)", () => {
  beforeEach(() => {
    jest.useFakeTimers();
  });

  afterEach(() => {
    jest.useRealTimers();
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    delete (window as any).matchMedia;
  });

  /** Render + flush the initial listTrash promise (microtasks resolve under fake timers). */
  async function renderFlushed(items: api.TrashItem[]) {
    mockTrash(items);
    render(<TrashPanel />);
    await act(async () => {});
  }

  /** Contenu de la région sr-only aria-live (null quand aucune annonce). */
  function announceText() {
    return screen.queryByText(/movedToTrash/)?.textContent ?? null;
  }

  it("pops the icon on a page deletion and removes the class after ~400 ms", async () => {
    await renderFlushed([]);
    // async act: also flushes the reload() promise triggered by the handler
    await act(async () => {
      notifyTrashChanged({ type: "watches", source: "page", label: "PubMed — rat phenotyping" });
    });
    expect(iconButton()).toHaveClass("trash-pop");
    act(() => {
      jest.advanceTimersByTime(400);
    });
    expect(iconButton()).not.toHaveClass("trash-pop");
  });

  it("does not pop on a navbar restore (the badge decrements soberly)", async () => {
    await renderFlushed([]);
    await act(async () => {
      notifyTrashChanged({ type: "watches", source: "navbar" });
    });
    expect(iconButton()).not.toHaveClass("trash-pop");
  });

  it("adds no animation class under prefers-reduced-motion (announcement still made)", async () => {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      configurable: true,
      value: jest.fn().mockReturnValue({ matches: true, addEventListener: jest.fn(), removeEventListener: jest.fn() }),
    });
    await renderFlushed([]);
    await act(async () => {
      notifyTrashChanged({ type: "models", source: "page", label: "qwen2.5:3b" });
    });
    expect(iconButton()).not.toHaveClass("trash-pop");
    expect(announceText()).toBe("movedToTrash:qwen2.5:3b");
  });

  it("announces the deleted label in the sr-only live region, cleared ~1 s later", async () => {
    await renderFlushed([]);
    expect(announceText()).toBeNull();
    await act(async () => {
      notifyTrashChanged({ type: "watches", source: "page", label: "PubMed — rat phenotyping" });
    });
    expect(announceText()).toBe("movedToTrash:PubMed — rat phenotyping");
    act(() => {
      jest.advanceTimersByTime(1000);
    });
    expect(announceText()).toBeNull();
  });

  it("re-announces the same label deleted twice in a row (clear + reset)", async () => {
    await renderFlushed([]);
    await act(async () => {
      notifyTrashChanged({ type: "models", source: "page", label: "qwen2.5:3b" });
    });
    expect(announceText()).toBe("movedToTrash:qwen2.5:3b");
    // le clear ~1 s rend la région vide → la ré-annonce du même nom est possible
    act(() => {
      jest.advanceTimersByTime(1000);
    });
    expect(announceText()).toBeNull();
    await act(async () => {
      notifyTrashChanged({ type: "models", source: "page", label: "qwen2.5:3b" });
    });
    expect(announceText()).toBe("movedToTrash:qwen2.5:3b");
  });
});