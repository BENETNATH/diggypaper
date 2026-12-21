import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import ModelsPage from "@/app/models/page";
import * as api from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { TRASH_EVENT_NAME, TrashChange } from "@/lib/trashEvents";

// i18n keys returned as-is: the tests do not depend on the message files.
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useLocale: () => "fr", useTranslations: () => t };
});
jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock("@/lib/auth", () => ({ useAuth: jest.fn() }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listModelsFull: jest.fn().mockResolvedValue({ items: [], total: 0 }),
  listOllama: jest.fn().mockResolvedValue({ items: [], pulls: {} }),
  getModelCapabilities: jest.fn(),
  pullOllama: jest.fn(),
  registerOllama: jest.fn(),
  deleteModel: jest.fn(),
  restoreModel: jest.fn(),
  testExternalModel: jest.fn(),
  testInstalledModel: jest.fn(),
  addExternalModel: jest.fn(),
}));

const caps = (mode: "docker" | "host" | "off"): api.ModelCapabilities => ({
  ollama: { mode, configured: mode !== "off", reachable: false },
  hardware: { cores: 3, ram_gb: 4, avx: true, avx2: true, avx512: false, gpu: false },
  recommendation: {
    profile: "small",
    slow_cpu: false,
    models: [{ tag: "qwen2.5:3b-instruct", ram_gb: 3, kind: "small", fits: true }],
  },
});

beforeEach(() => {
  (useAuth as jest.Mock).mockReturnValue({
    user: { role: "ADMIN", email: "a@b.c" },
    loading: false,
  });
});

// Ollama off (OLLAMA_MODE=off, e.g. a prod VM with API-only backends): the whole
// internal part (service state, hardware, recommendations, import) is noise —
// it must be hidden, leaving only the external API section.
describe("ModelsPage — internal section hidden when Ollama is off", () => {
  it("mode off: the internal section and its hardware block are not rendered", async () => {
    (api.getModelCapabilities as jest.Mock).mockResolvedValue(caps("off"));
    render(<ModelsPage />);
    expect(await screen.findByText("addExternal")).toBeInTheDocument();
    expect(screen.queryByText("addInternal")).not.toBeInTheDocument();
    // the hardware / recommendation block lives in the internal section
    expect(screen.queryByText(/hwTitle/)).not.toBeInTheDocument();
    expect(screen.queryByText("qwen2.5:3b-instruct")).not.toBeInTheDocument();
  });

  it("mode docker: the internal section is still rendered", async () => {
    (api.getModelCapabilities as jest.Mock).mockResolvedValue(caps("docker"));
    render(<ModelsPage />);
    expect(await screen.findByText("addInternal")).toBeInTheDocument();
    expect(screen.getByText("addExternal")).toBeInTheDocument();
  });

  it("mode off: the empty-state hint no longer mentions Ollama", async () => {
    (api.getModelCapabilities as jest.Mock).mockResolvedValue(caps("off"));
    render(<ModelsPage />);
    expect(await screen.findByText("empty")).toBeInTheDocument();
    expect(screen.getByText("emptyHintOff")).toBeInTheDocument();
    expect(screen.queryByText("emptyHint")).not.toBeInTheDocument();
  });
});

// spec 2026-12-21-corbeille R1/R2/R5 : la suppression d'un modèle est directe —
// plus d'UndoRow inline ni de message de succès ; le feedback visuel vit dans la
// corbeille de la navbar (pop + annonce), l'événement portant le nom du modèle.
describe("ModelsPage — delete is direct, no inline undo (spec 2026-12-21-corbeille)", () => {
  const MODEL: api.ModelInfo = {
    id: "m1",
    name: "qwen2.5:3b",
    backend_type: "OLLAMA",
    model_identifier: "qwen2.5:3b-instruct",
    ram_usage_mb: 2048,
    is_active: true,
    mine: true,
    internal: true,
  };

  beforeEach(() => {
    (api.getModelCapabilities as jest.Mock).mockReset().mockResolvedValue(caps("docker"));
    (api.listModelsFull as jest.Mock)
      .mockReset()
      .mockResolvedValue({ items: [MODEL], total: 1 });
    (api.listOllama as jest.Mock)
      .mockReset()
      .mockResolvedValue({ items: [], pulls: {} });
    (api.deleteModel as jest.Mock).mockReset().mockResolvedValue(undefined);
    (api.restoreModel as jest.Mock).mockReset().mockResolvedValue(MODEL);
  });

  it("deletes without a confirmation dialog, without an undo row and without a success message", async () => {
    render(<ModelsPage />);
    expect(await screen.findByText("qwen2.5:3b")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() => expect(api.deleteModel).toHaveBeenCalledWith("m1"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // plus d'UndoRow (R1) ni de message de succès (R5) — la corbeille fait foi
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText("deleted")).not.toBeInTheDocument();
  });

  it("announces the deletion to the trash menu with the model name as label", async () => {
    const seen: TrashChange[] = [];
    const on = (e: Event) => seen.push((e as CustomEvent<TrashChange>).detail);
    window.addEventListener(TRASH_EVENT_NAME, on);
    render(<ModelsPage />);
    expect(await screen.findByText("qwen2.5:3b")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() =>
      expect(seen).toEqual([{ type: "models", source: "page", label: "qwen2.5:3b" }])
    );
    // la page ne restaure plus elle-même (annulation = panneau Corbeille, MD-1)
    expect(api.restoreModel).not.toHaveBeenCalled();
    window.removeEventListener(TRASH_EVENT_NAME, on);
  });
});
