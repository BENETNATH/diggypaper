import { render, screen, fireEvent } from "@testing-library/react";
import { JobPauseResume } from "@/components/JobPauseResume";

// i18n keys returned as-is: the tests do not depend on the message files
// (same pattern as BenchmarkRunCard.test.tsx).
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useLocale: () => "fr", useTranslations: () => t };
});

describe("JobPauseResume (spec 2026-12-08-pause-reprise-jobs)", () => {
  it("shows Pause for a RUNNING job of the lead, and calls onPause", () => {
    const onPause = jest.fn();
    render(<JobPauseResume status="RUNNING" isLead onPause={onPause} onResume={jest.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "pause" }));
    expect(onPause).toHaveBeenCalledTimes(1);
  });

  it("shows Pause for a PENDING job", () => {
    render(<JobPauseResume status="PENDING" isLead onPause={jest.fn()} onResume={jest.fn()} />);
    expect(screen.getByRole("button", { name: "pause" })).toBeTruthy();
  });

  it("shows Resume for a PAUSED job, and calls onResume", () => {
    const onResume = jest.fn();
    render(<JobPauseResume status="PAUSED" isLead onPause={jest.fn()} onResume={onResume} />);
    fireEvent.click(screen.getByRole("button", { name: "resume" }));
    expect(onResume).toHaveBeenCalledTimes(1);
  });

  it("renders nothing for a non-lead member", () => {
    const { container } = render(
      <JobPauseResume status="RUNNING" isLead={false} onPause={jest.fn()} onResume={jest.fn()} />
    );
    expect(container.innerHTML).toBe("");
  });

  it("renders nothing for a finished job (COMPLETED/FAILED)", () => {
    for (const status of ["COMPLETED", "FAILED"]) {
      const { container, unmount } = render(
        <JobPauseResume status={status} isLead onPause={jest.fn()} onResume={jest.fn()} />
      );
      expect(container.innerHTML).toBe("");
      unmount();
    }
  });
});