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
// fetch mock — GET /connectors (manifests) only.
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
};

const jsonResponse = (status: number, body: unknown) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

(globalThis as Record<string, unknown>).fetch = jest.fn(async (input: unknown) =>
  jsonResponse(200, state.manifests)
);

// ---------------------------------------------------------------------------
// XMLHttpRequest mock — the POST upload (progress events are replayable).
// ---------------------------------------------------------------------------

type Tick = { loaded: number; total: number };

const xhrCtl: {
  ticks: Tick[];
  /** Delay between the last upload tick and the server response. */
  holdMs: number;
  status: number;
  detail: string;
  failNetwork: boolean;
  /** true = the test drives the events (fireTick/fireUploadDone/finish). */
  manual: boolean;
} = {
  ticks: [],
  holdMs: 20,
  status: 202,
  detail: "",
  failNetwork: false,
  manual: false,
};

const instances: MockXHR[] = [];

class MockXHR {
  status = 0;
  responseText = "";
  url = "";
  method = "";
  headers: Record<string, string> = {};
  sentBody: unknown = null;
  upload = {
    onprogress: null as null | ((e: Tick) => void),
    onload: null as null | (() => void),
  };
  onload: null | (() => void) = null;
  onerror: null | (() => void) = null;

  open(method: string, url: string) {
    this.method = method;
    this.url = url;
  }

  setRequestHeader(k: string, v: string) {
    this.headers[k] = v;
  }

  send(body: unknown) {
    this.sentBody = body;
    instances.push(this);
    if (xhrCtl.manual) return; // the test drives the events
    setTimeout(() => {
      if (xhrCtl.failNetwork) {
        this.onerror?.();
        return;
      }
      let i = 0;
      const next = () => {
        if (i < xhrCtl.ticks.length) {
          this.upload.onprogress?.(xhrCtl.ticks[i++]);
          setTimeout(next, 15);
        } else {
          this.upload.onload?.(); // upload finished: the server is processing
          setTimeout(() => this.finish(), xhrCtl.holdMs);
        }
      };
      next();
    }, 0);
  }

  // manual mode — one event per real browser event, so every React state
  // renders between two assertions.
  fireTick(t: Tick) {
    this.upload.onprogress?.(t);
  }

  fireUploadDone() {
    this.upload.onload?.();
  }

  finish() {
    this.status = xhrCtl.status;
    this.responseText = xhrCtl.detail
      ? JSON.stringify({ detail: xhrCtl.detail })
      : JSON.stringify({ job_id: "j1", connector: "alures" });
    this.onload?.();
  }
}

(globalThis as Record<string, unknown>).XMLHttpRequest = MockXHR;

beforeEach(() => {
  state.manifests = manifests;
  xhrCtl.ticks = [];
  xhrCtl.holdMs = 20;
  xhrCtl.status = 202;
  xhrCtl.detail = "";
  xhrCtl.failNetwork = false;
  xhrCtl.manual = false;
  instances.length = 0;
});

function file(name: string) {
  return new File(["nts_id,identifier\n1,NTS-FR-1\n"], name, { type: "text/csv" });
}

function uploadClick() {
  return screen.findByText(/^srcsRun|Import/i).then((button) => fireEvent.click(button));
}

describe("ConnectorUpload", () => {
  it("renders nothing when the server has no connector", async () => {
    state.manifests = [];
    const { container } = render(
      <ConnectorUpload projectId="p1" isLead onStarted={() => {}} />
    );
    await waitFor(() => {
      expect(instances.length).toBe(0);
    });
    expect(container).toBeEmptyDOMElement();
  });

  it("lead uploads a matching file and the import is triggered", async () => {
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    await uploadClick();
    await waitFor(() => {
      expect(onStarted).toHaveBeenCalled();
    });
    expect(instances).toHaveLength(1);
    const xhr = instances[0];
    expect(xhr.method).toBe("POST");
    expect(xhr.url).toBe("/api/v1/projects/p1/import-connector/alures");
    expect(xhr.headers["Content-Type"]).toBe("application/octet-stream");
    expect(xhr.sentBody).toBeInstanceOf(File);
  });

  it("refuses a file with the wrong extension before any request", async () => {
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.txt")] } });
    const error = await screen.findByText(/srcsWrongType/);
    expect(error).toBeInTheDocument();
    expect(instances).toHaveLength(0);
  });

  it("shows a determinate progress bar with the percentage while the file is sent", async () => {
    xhrCtl.manual = true;
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    await uploadClick();
    const xhr = instances[0];
    xhr.fireTick({ loaded: 25, total: 100 });
    const bar = await screen.findByRole("progressbar");
    await waitFor(() => {
      expect(bar).toHaveAttribute("aria-valuenow", "25");
    });
    xhr.fireTick({ loaded: 50, total: 100 });
    await waitFor(() => {
      expect(bar).toHaveAttribute("aria-valuenow", "50");
    });
    expect(screen.getByText(/srcsUploadingProgress:50/)).toBeInTheDocument();
    // the server confirms: the bar is gone
    xhr.fireUploadDone();
    xhr.finish();
    await waitFor(() => {
      expect(screen.queryByRole("progressbar")).toBeNull();
    });
  });

  it("switches to the indeterminate bar while waiting for the server answer", async () => {
    xhrCtl.manual = true;
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    await uploadClick();
    const xhr = instances[0];
    xhr.fireTick({ loaded: 50, total: 100 });
    const bar = await screen.findByRole("progressbar");
    await waitFor(() => {
      expect(bar).toHaveAttribute("aria-valuenow", "50");
    });
    // last tick sent + upload done: the file is fully uploaded, the 202 pending
    xhr.fireTick({ loaded: 100, total: 100 });
    xhr.fireUploadDone();
    await waitFor(() => {
      expect(bar).not.toHaveAttribute("aria-valuenow");
    });
    expect(screen.getByText("phasePending")).toBeInTheDocument();
    xhr.finish();
    await waitFor(() => {
      expect(onStarted).toHaveBeenCalled();
    });
  });

  it("shows the server refusal (422) and does not call onStarted", async () => {
    xhrCtl.status = 422;
    xhrCtl.detail = "missing_columns:identifier,title";
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    await uploadClick();
    await screen.findByText(/missing_columns/);
    expect(onStarted).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(screen.queryByRole("progressbar")).toBeNull();
    });
  });

  it("shows a network error when the connection fails", async () => {
    xhrCtl.failNetwork = true;
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick|Choose|Choisir/);
    fireEvent.change(input, { target: { files: [file("nts.csv")] } });
    await uploadClick();
    await screen.findByText(/Failed to fetch/);
    expect(onStarted).not.toHaveBeenCalled();
  });

  it("a non-lead sees the lead-only message and no file input", async () => {
    render(<ConnectorUpload projectId="p1" isLead={false} onStarted={() => {}} />);
    await screen.findByText("docsLeadOnly");
    expect(screen.queryByLabelText(/srcsPick|Choose|Choisir/)).toBeNull();
    expect(instances).toHaveLength(0);
  });
});
