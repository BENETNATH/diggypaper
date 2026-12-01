import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ConnectorUpload } from "@/components/ConnectorUpload";

// i18n keys returned as-is: the test does not depend on the message files.
jest.mock("next-intl", () => ({
  useLocale: () => "fr",
  useTranslations: () => (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${Object.values(params).join(":")}` : key,
}));

jest.mock("@/lib/errorMsg", () => ({
  useApiError:
    () =>
    (e: unknown): string =>
      String(e instanceof Error ? e.message : e),
}));

// ---------------------------------------------------------------------------
// fetch mock — GET /connectors (manifests) and POST import-connector/{code}.
// ---------------------------------------------------------------------------

const manifests = [
  {
    code: "alures",
    label: "ALURES (NTS)",
    description: "EU non-technical summaries",
    extensions: [".csv"],
    accept: ".csv,text/csv",
    help: "One row = one NTS.",
  },
];

const state = {
  manifests,
  importStatus: 202,
  importDetail: "",
  calls: [] as { url: string; body?: unknown }[],
};

const jsonResponse = (status: number, body: unknown) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

(globalThis as Record<string, unknown>).fetch = jest.fn(async (input, init) => {
  const url = String(input);
  if (url === "/api/v1/connectors") {
    return jsonResponse(200, state.manifests);
  }
  state.calls.push({ url, body: (init as RequestInit | undefined)?.body });
  if (state.importStatus === 202) {
    return jsonResponse(202, { job_id: "j1", connector: "alures" });
  }
  return jsonResponse(state.importStatus, { detail: state.importDetail });
});

beforeEach(() => {
  state.manifests = manifests;
  state.importStatus = 202;
  state.importDetail = "";
  state.calls = [];
});

function file(name: string) {
  return new File(["nts_id,identifier\n1,NTS-FR-1\n"], name, { type: "text/csv" });
}

describe("ConnectorUpload", () => {
  it("renders nothing when the server has no connector", async () => {
    state.manifests = [];
    const { container } = render(
      <ConnectorUpload projectId="p1" isLead onStarted={() => {}} />
    );
    await waitFor(() => {
      expect(state.calls.length).toBe(0);
    });
    expect(container).toBeEmptyDOMElement();
  });

  it("lead uploads a matching file and the import is triggered", async () => {
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    const button = await screen.findByText(/^srcsRun|Import/i);
    fireEvent.click(button);
    await waitFor(() => {
      expect(onStarted).toHaveBeenCalled();
    });
    expect(state.calls).toEqual([
      { url: "/api/v1/projects/p1/import-connector/alures", body: expect.any(File) },
    ]);
  });

  it("refuses a file with the wrong extension before any request", async () => {
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.txt")] } });
    const error = await screen.findByText(/srcsWrongType/);
    expect(error).toBeInTheDocument();
    expect(state.calls).toEqual([]);
  });

  it("shows the server refusal (422) and does not call onStarted", async () => {
    state.importStatus = 422;
    state.importDetail = "missing_columns:identifier,title";
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    fireEvent.click(await screen.findByText(/^srcsRun|Import/i));
    await screen.findByText(/missing_columns/);
    expect(onStarted).not.toHaveBeenCalled();
  });

  it("a non-lead sees the lead-only message and no file input", async () => {
    render(<ConnectorUpload projectId="p1" isLead={false} onStarted={() => {}} />);
    await screen.findByText("docsLeadOnly");
    expect(screen.queryByLabelText(/srcsPick|Choose|Choisir/)).toBeNull();
    expect(state.calls).toEqual([]);
  });
});
