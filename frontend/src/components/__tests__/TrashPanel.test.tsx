import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import * as api from "@/lib/api";
import { TrashPanel } from "@/components/TrashPanel";

// i18n keys returned as-is: the tests do not depend on the message files.
jest.mock("next-intl", () => {
  const t = (key: string) => key;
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

async function renderOpen(items: api.TrashItem[]) {
  mockTrash(items);
  render(<TrashPanel projectId="p1" />);
  // R11 : replié par défaut — badge = nombre d'éléments accessibles (asynchrone)
  const toggle = screen.getByRole("button", { expanded: false, name: /title/ });
  await waitFor(() => expect(toggle).toHaveTextContent(String(items.length)));
  fireEvent.click(toggle);
  await screen.findByText("hint");
}

describe("TrashPanel", () => {
  it("is collapsed by default with the accessible count as badge", async () => {
    mockTrash([WATCH, MODEL, GOLD]);
    render(<TrashPanel projectId="p1" />);
    const toggle = screen.getByRole("button", { expanded: false, name: /title/ });
    expect(toggle).toBeInTheDocument();
    expect(screen.queryByText("hint")).not.toBeInTheDocument();
    await waitFor(() => expect(toggle).toHaveTextContent("3"));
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
    const toggle = screen.getByRole("button", { name: /title/ });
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

  // Le restore projet suit le projet d'ORIGINE de l'item (cross-projet), jamais
  // la page hôte ; projectId null (legacy) → repli sur l'hôte.
  it("restores a watch through its source project, not the host page", async () => {
    const foreign: api.TrashItem = { ...WATCH, id: "w9", projectId: "p2" };
    await renderOpen([foreign]); // hôte monté avec « p1 »
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    await waitFor(() => expect(api.restoreWatch).toHaveBeenCalledWith("p2", "w9"));
  });

  it("falls back to the host project when the item carries no projectId", async () => {
    const legacy: api.TrashItem = { ...WATCH, id: "w8", projectId: null };
    await renderOpen([legacy]);
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    await waitFor(() => expect(api.restoreWatch).toHaveBeenCalledWith("p1", "w8"));
  });

  it("re-reads the trash when reloadToken changes", async () => {
    mockTrash([WATCH]);
    const { rerender } = render(<TrashPanel projectId="p1" reloadToken={0} />);
    await waitFor(() => expect(api.listTrash).toHaveBeenCalledTimes(1));
    rerender(<TrashPanel projectId="p1" reloadToken={1} />);
    await waitFor(() => expect(api.listTrash).toHaveBeenCalledTimes(2));
  });

  it("calls onRestored after a successful restore (host page reloads)", async () => {
    mockTrash([MODEL]);
    const onRestored = jest.fn();
    render(<TrashPanel projectId="p1" onRestored={onRestored} />);
    fireEvent.click(screen.getByRole("button", { expanded: false, name: /title/ }));
    await screen.findByText("hint");
    fireEvent.click(screen.getByRole("button", { name: "restore" }));
    await waitFor(() => expect(api.restoreModel).toHaveBeenCalledWith("m1"));
    await waitFor(() => expect(onRestored).toHaveBeenCalled());
  });
});