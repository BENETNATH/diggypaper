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
// XMLHttpRequest mock — the ONE multipart POST to /batch (progress replayable).
// ---------------------------------------------------------------------------

type Tick = { loaded: number; total: number };

const xhrCtl: {
  ticks: Tick[];
  /** Delay between the last upload tick and the server response. */
  holdMs: number;
  status: number;
  responseText: string;
  failNetwork: boolean;
  /** true = the test drives the events (fireTick/fireUploadDone/finish). */
  manual: boolean;
} = {
  ticks: [],
  holdMs: 20,
  status: 202,
  responseText: JSON.stringify({ job_id: "j1", connector: "alures", files: [] }),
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
    this.responseText = xhrCtl.responseText;
    this.onload?.();
  }
}

(globalThis as Record<string, unknown>).XMLHttpRequest = MockXHR;

beforeEach(() => {
  state.manifests = manifests;
  xhrCtl.ticks = [];
  xhrCtl.holdMs = 20;
  xhrCtl.status = 202;
  xhrCtl.responseText = JSON.stringify({ job_id: "j1", connector: "alures", files: [] });
  xhrCtl.failNetwork = false;
  xhrCtl.manual = false;
  instances.length = 0;
});

function file(name: string, content = "nts_id,identifier\n1,NTS-FR-1\n") {
  return new File([content], name, { type: "text/csv" });
}

function uploadClick() {
  return screen.findByText(/srcsRun/).then((button) => fireEvent.click(button));
}

describe("ConnectorUpload (batch upload, spec 2026-12-03)", () => {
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

  it("appends the valid files of a multiple selection and refuses the invalid one by name", async () => {
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv"), file("b.csv")] } });
    expect(screen.getByText("a.csv")).toBeInTheDocument();
    expect(screen.getByText("b.csv")).toBeInTheDocument();
    // a second selection: the valid file is ADDED (not a replacement),
    // the invalid one is refused by name, the valid ones stay.
    fireEvent.change(input, { target: { files: [file("c.csv"), file("rapport.txt")] } });
    expect(screen.getByText("c.csv")).toBeInTheDocument();
    expect(screen.getByText(/srcsWrongTypes.*rapport\.txt/)).toBeInTheDocument();
    expect(screen.getByText("a.csv")).toBeInTheDocument();
    expect(instances).toHaveLength(0);
  });

  it("removes a file with its × button and disables the button at 0 files", async () => {
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv"), file("b.csv")] } });
    fireEvent.click(screen.getByLabelText("srcsRemove:a.csv"));
    expect(screen.queryByText("a.csv")).toBeNull();
    expect(screen.getByText("b.csv")).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("srcsRemove:b.csv"));
    expect(screen.queryByText("b.csv")).toBeNull();
    expect(await screen.findByText(/srcsRun/)).toBeDisabled();
  });

  it("shows the selection footer: count + combined size", async () => {
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick/);
    const f1 = file("a.csv", "x".repeat(5 * 1024 * 1024));
    const f2 = file("b.csv", "x".repeat(3 * 1024 * 1024));
    fireEvent.change(input, { target: { files: [f1, f2] } });
    expect(await screen.findByText(/srcsCount:2 · 8\.0 Mo/)).toBeInTheDocument();
  });

  it("uploads the selection as ONE multipart FormData to /batch (202 → onStarted, list cleared)", async () => {
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv"), file("b.csv")] } });
    await uploadClick();
    await waitFor(() => {
      expect(onStarted).toHaveBeenCalled();
    });
    expect(instances).toHaveLength(1); // one transfer, not one per file
    const xhr = instances[0];
    expect(xhr.method).toBe("POST");
    expect(xhr.url).toBe("/api/v1/projects/p1/import-connector/alures/batch");
    // no octet-stream: the browser sets the multipart boundary itself
    expect(xhr.headers["Content-Type"]).toBeUndefined();
    expect(xhr.sentBody).toBeInstanceOf(FormData);
    const parts = (xhr.sentBody as FormData).getAll("files");
    expect(parts).toHaveLength(2);
    expect((parts[0] as File).name).toBe("a.csv");
    expect((parts[1] as File).name).toBe("b.csv");
    expect(screen.queryByText("a.csv")).toBeNull(); // the list is cleared
  });

  it("shows a determinate progress bar over the combined size while the lot is sent", async () => {
    xhrCtl.manual = true;
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv"), file("b.csv")] } });
    await uploadClick();
    const xhr = instances[0];
    xhr.fireTick({ loaded: 25, total: 100 });
    const bar = await screen.findByRole("progressbar");
    await waitFor(() => {
      expect(bar).toHaveAttribute("aria-valuenow", "25");
    });
    expect(screen.getByText("srcsUploadingProgress:25")).toBeInTheDocument();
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
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv")] } });
    await uploadClick();
    const xhr = instances[0];
    xhr.fireTick({ loaded: 50, total: 100 });
    const bar = await screen.findByRole("progressbar");
    await waitFor(() => {
      expect(bar).toHaveAttribute("aria-valuenow", "50");
    });
    // last tick sent + upload done: the lot is fully uploaded, the 202 pending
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

  it("lists every refused file on a server 422 (errors[]) and keeps the selection", async () => {
    xhrCtl.status = 422;
    xhrCtl.responseText = JSON.stringify({
      errors: [
        { name: "NTS-07_part7.csv", detail: "missing_columns: title" },
        { name: "rapport.txt", detail: "extension non prise en charge" },
      ],
    });
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv")] } });
    await uploadClick();
    // every refused file is named in the banner (R2), with its reason
    expect(await screen.findByText(/srcsRefused:2/)).toBeInTheDocument();
    expect(screen.getByText(/NTS-07_part7\.csv — missing_columns: title/)).toBeInTheDocument();
    expect(screen.getByText(/rapport\.txt — extension non prise en charge/)).toBeInTheDocument();
    expect(onStarted).not.toHaveBeenCalled();
    expect(screen.getByText("a.csv")).toBeInTheDocument(); // still selected
    await waitFor(() => {
      expect(screen.queryByRole("progressbar")).toBeNull();
    });
  });

  it("shows the generic error on a 429 rate limit and does not call onStarted", async () => {
    xhrCtl.status = 429;
    xhrCtl.responseText = JSON.stringify({ detail: "rate_limited" });
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={onStarted} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv")] } });
    await uploadClick();
    await screen.findByText(/rate_limited/);
    expect(onStarted).not.toHaveBeenCalled();
  });

  it("shows a network error when the connection fails", async () => {
    xhrCtl.failNetwork = true;
    const onStarted = jest.fn();
    render(<ConnectorUpload projectId="p1" isLead onStarted={() => {}} />);
    const input = await screen.findByLabelText(/srcsPick/);
    fireEvent.change(input, { target: { files: [file("a.csv")] } });
    await uploadClick();
    await screen.findByText(/Failed to fetch/);
    expect(onStarted).not.toHaveBeenCalled();
  });

  it("a non-lead sees the lead-only message and no file input", async () => {
    render(<ConnectorUpload projectId="p1" isLead={false} onStarted={() => {}} />);
    await screen.findByText("docsLeadOnly");
    expect(screen.queryByLabelText(/srcsPick/)).toBeNull();
    expect(instances).toHaveLength(0);
  });
});
