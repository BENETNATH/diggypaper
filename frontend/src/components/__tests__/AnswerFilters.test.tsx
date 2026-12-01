import { render, screen, fireEvent } from "@testing-library/react";
import { AnswerFilters } from "@/components/AnswerFilters";
import { SchemaField } from "@/lib/api";

// i18n keys returned as-is; the test does not depend on the message files.
jest.mock("next-intl", () => ({
  useLocale: () => "fr",
  useTranslations: () => (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${Object.values(params).join(":")}` : key,
}));

const FIELDS: SchemaField[] = [
  { key: "animals", label: "Animals", type: "multichoice", options: ["RAT", "RABBIT"] },
  { key: "days", label: "Days", type: "integer" },
  { key: "sex", label: "Sex", type: "choice", options: ["M", "F"] },
  { key: "ai", label: "AI", type: "boolean" },
];

// spec 2026-11-30-types-multichoice-integer R11
describe("AnswerFilters — multichoice / integer", () => {
  it("multichoice: a single select listing the options (same rendering as choice)", () => {
    render(<AnswerFilters fields={FIELDS} values={{}} onChange={() => {}} />);
    const selects = screen.getAllByRole("combobox");
    const mc = selects.find((s) =>
      [...(s as HTMLSelectElement).options].some((o) => o.value === "RAT")
    ) as HTMLSelectElement;
    expect([...mc.options].map((o) => o.value)).toEqual(["", "RAT", "RABBIT"]);
    fireEvent.change(mc, { target: { value: "RABBIT" } });
  });

  it("integer: an exact-equality number input", () => {
    const onChange = jest.fn();
    render(<AnswerFilters fields={FIELDS} values={{}} onChange={onChange} />);
    const input = screen.getByRole("spinbutton") as HTMLInputElement;
    expect(input.type).toBe("number");
    fireEvent.change(input, { target: { value: "7" } });
    expect(onChange).toHaveBeenCalledWith("days", "7");
  });

  it("boolean stays a true/false select (regression)", () => {
    render(<AnswerFilters fields={FIELDS} values={{}} onChange={() => {}} />);
    const sel = screen.getAllByRole("combobox").find((s) =>
      [...(s as HTMLSelectElement).options].some((o) => o.value === "true")
    ) as HTMLSelectElement;
    expect([...sel.options].map((o) => o.value)).toEqual(["", "true", "false"]);
  });
});
