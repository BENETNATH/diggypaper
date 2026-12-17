import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ExportMenu } from "@/components/ExportMenu";
import { getProject, getXlsxExport, startXlsxExport } from "@/lib/api";
import type { CrateExport } from "@/lib/api";

jest.mock("next-intl", () => ({ useTranslations: () => (k: string) => k }));
jest.mock("@/lib/auth", () => ({ useAuth: () => ({ user: null }) }));
jest.mock("@/lib/useSearch", () => ({ useSearchId: () => "s1" }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  getProject: jest.fn(() => Promise.resolve({ id: "p1", role_in_project: "LEAD" })),
  getCrateExport: jest.fn(() => Promise.resolve(null)),
  getXlsxExport: jest.fn(() => Promise.resolve(null)),
  startXlsxExport: jest.fn(),
}));

const getX = getXlsxExport as jest.Mock;
const startX = startXlsxExport as jest.Mock;
const getProjectMock = getProject as jest.Mock;

const job = (over: Partial<CrateExport>): CrateExport => ({
  id: "j1",
  status: "PENDING",
  result: null,
  error: null,
  created_at: null,
  download: false,
  ...over,
});

async function openMenu() {
  render(<ExportMenu projectId="p1" />);
  fireEvent.click(screen.getByRole("button", { name: /exportMenu/ }));
  // l'item xlsx (niveau membre) est rendu dès le mount — on l'attend avant d'agir
  await screen.findByRole("menuitem", { name: /exportXlsxAsync/ });
}

describe("ExportMenu — async xlsx export", () => {
  beforeEach(() => {
    getX.mockReset();
    startX.mockReset();
    getX.mockResolvedValue(null);
    startX.mockResolvedValue(job({}));
  });

  it("click starts the background export (POST) and shows the running note", async () => {
    await openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /exportXlsxAsync/ }));
    await waitFor(() => expect(startX).toHaveBeenCalledWith("p1", "s1"));
    expect(screen.getByRole("status")).toHaveTextContent("exportXlsxRunning");
    expect(screen.getByRole("status")).toHaveTextContent("exportXlsxMail");
  });

  it("polls while RUNNING: progress note, then download link when COMPLETED", async () => {
    jest.useFakeTimers();
    try {
      getX
        .mockResolvedValueOnce(job({ status: "RUNNING", result: { done: 3, total: 62085 } }))
        .mockResolvedValue(
          job({
            status: "COMPLETED",
            result: { articles: 62085, size: 5242880 },
            download: true,
          })
        );
      await openMenu();
      await act(async () => {
        await jest.advanceTimersByTimeAsync(0); // fetch du statut au visit
      });
      expect(screen.getByRole("status")).toHaveTextContent("exportXlsxRunning");
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3000); // re-poll 3 s
      });
      const link = await screen.findByRole("menuitem", { name: /exportXlsxReady/ });
      expect(link).toHaveAttribute(
        "href",
        expect.stringContaining("/projects/p1/export/xlsx/j1/download")
      );
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
    } finally {
      jest.useRealTimers();
    }
  });

  it("polling survives a failed fetch: the loop re-arms and the state follows the last successful poll", async () => {
    jest.useFakeTimers();
    try {
      getX
        .mockResolvedValueOnce(job({ status: "RUNNING", result: { done: 1, total: 62085 } })) // visit
        .mockRejectedValueOnce(new Error("network down")) // re-poll 1 → échec
        .mockResolvedValue(
          job({
            id: "j3", // id différentiable : prouve que le state final vient du 3e fetch
            status: "COMPLETED",
            result: { articles: 62085, size: 5242880 },
            download: true,
          })
        );
      await openMenu();
      await act(async () => {
        await jest.advanceTimersByTimeAsync(0); // fetch du statut au visit
      });
      expect(getX).toHaveBeenCalledTimes(1);
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3000); // re-poll → REJET
      });
      expect(getX).toHaveBeenCalledTimes(2);
      // §1 : un fetch en échec ne tue plus la boucle — le 3e appel a bien lieu.
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3000); // re-poll après l'échec
      });
      expect(getX).toHaveBeenCalledTimes(3);
      const link = await screen.findByRole("menuitem", { name: /exportXlsxReady/ });
      expect(link).toHaveAttribute(
        "href",
        expect.stringContaining("/projects/p1/export/xlsx/j3/download")
      );
    } finally {
      jest.useRealTimers();
    }
  });

  it("FAILED shows the failure note", async () => {
    getX.mockResolvedValue(job({ status: "FAILED" }));
    await openMenu();
    await waitFor(() => expect(screen.getByText("exportXlsxFailed")).toBeInTheDocument());
  });

  it("is visible for members: no sync xlsx link anymore, the async action is not lead-gated", async () => {
    // R4 (décision 2026-12-17) : endpoint niveau membre — parité avec la route sync.
    getProjectMock.mockResolvedValueOnce({ id: "p1", role_in_project: "ANNOTATOR" });
    await openMenu();
    // R9 : le chemin synchrone n'est plus référencé par le menu.
    expect(screen.queryByRole("menuitem", { name: /exportXlsx\b(?!Async)/ })).not.toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /exportXlsxAsync/ })).toBeInTheDocument();
  });

  // --- options tabulaires (spec 2026-12-17-export-tabulaire §2 R10) ----------------

  it("defaults: controls present and no extra param sent (exact current contract)", async () => {
    await openMenu();
    expect(screen.getByLabelText("exportFormat")).toHaveValue("xlsx");
    expect(screen.getByLabelText("exportPreset")).toHaveValue("full");
    expect(screen.getByLabelText("exportOnlyPredicted")).not.toBeChecked();
    fireEvent.click(screen.getByRole("menuitem", { name: /exportXlsxAsync/ }));
    await waitFor(() => expect(startX).toHaveBeenCalledWith("p1", "s1"));
  });

  it("changed options are passed as-is (format + preset + predicted only)", async () => {
    await openMenu();
    fireEvent.change(screen.getByLabelText("exportFormat"), { target: { value: "csv.gz" } });
    fireEvent.change(screen.getByLabelText("exportPreset"), { target: { value: "lite" } });
    fireEvent.click(screen.getByLabelText("exportOnlyPredicted"));
    // format ≠ xlsx → l'action prend le libellé CSV (UI cohérente)
    fireEvent.click(screen.getByRole("menuitem", { name: /exportCsvAsync/ }));
    await waitFor(() =>
      expect(startX).toHaveBeenCalledWith("p1", "s1", {
        format: "csv.gz",
        preset: "lite",
        include_unpredicted: false,
      })
    );
  });

  it("only the changed options are sent (preset alone)", async () => {
    await openMenu();
    fireEvent.change(screen.getByLabelText("exportPreset"), { target: { value: "lite" } });
    fireEvent.click(screen.getByRole("menuitem", { name: /exportXlsxAsync/ }));
    await waitFor(() => expect(startX).toHaveBeenCalledWith("p1", "s1", { preset: "lite" }));
  });
});