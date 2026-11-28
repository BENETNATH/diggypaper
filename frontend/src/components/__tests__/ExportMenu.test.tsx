import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ExportMenu } from "@/components/ExportMenu";
import { ApiError, checkExportPdfs } from "@/lib/api";

jest.mock("next-intl", () => ({ useTranslations: () => (k: string) => k }));
jest.mock("@/lib/auth", () => ({ useAuth: () => ({ user: null }) }));
jest.mock("@/lib/useSearch", () => ({ useSearchId: () => "s1" }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  checkExportPdfs: jest.fn(),
  getProject: jest.fn(() => Promise.reject(new Error("x"))),
  getCrateExport: jest.fn(() => Promise.resolve(null)),
}));

const check = checkExportPdfs as jest.Mock;

async function clickPdfs() {
  render(<ExportMenu projectId="p1" />);
  fireEvent.click(screen.getByRole("button", { name: /exportMenu/ }));
  fireEvent.click(screen.getByRole("menuitem", { name: /exportPdfs/ }));
}

describe("ExportMenu PDF download", () => {
  let clicked: string[];
  beforeEach(() => {
    clicked = [];
    jest
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push(this.href);
      });
  });
  afterEach(() => jest.restoreAllMocks());

  it("shows the API error instead of starting a failing download", async () => {
    check.mockRejectedValueOnce(new ApiError(413, "zip_too_large"));
    await clickPdfs();
    expect(await screen.findByText("errors.zipTooLarge")).toBeInTheDocument();
    expect(clicked).toEqual([]);
  });

  it("starts the download once the check passes", async () => {
    check.mockResolvedValueOnce(undefined);
    await clickPdfs();
    await waitFor(() => expect(clicked).toHaveLength(1));
    expect(clicked[0]).toContain("/projects/p1/export/pdfs?search=s1");
    expect(check).toHaveBeenCalledWith("p1", "s1");
  });
});
