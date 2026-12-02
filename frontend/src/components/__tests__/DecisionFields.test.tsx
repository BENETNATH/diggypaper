import { useState } from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { defaultValues, DecisionFields, type Values } from "@/components/DecisionFields";
import { SchemaField } from "@/lib/api";

// i18n keys returned as-is; the test does not depend on the message files.
jest.mock("next-intl", () => ({
  useLocale: () => "fr",
  useTranslations: () => (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${Object.values(params).join(":")}` : key,
}));

// A neutral question schema (not the retired hardcoded biology MODULE 5 one).
const FIELDS: SchemaField[] = [
  { key: "relevant", label: "Relevant", type: "boolean" },
  { key: "category", label: "Category", type: "choice", options: ["A", "B", "C"] },
  { key: "note", label: "Note", type: "text" },
];

// No model answer yet (initial undefined): the form must not pre-select an answer.
describe("defaultValues — no pre-filled answers without a model prediction", () => {
  it("leaves a choice field empty (was: 1st option pre-selected)", () => {
    const v = defaultValues(FIELDS);
    expect(v.category).toBe("");
  });

  it("leaves a boolean field unchecked and a text field empty", () => {
    const v = defaultValues(FIELDS);
    expect(v.relevant).toBe(false);
    expect(v.note).toBe("");
  });

  it("prefers the given (model / review) values over the defaults", () => {
    const v = defaultValues(FIELDS, { category: "B", relevant: true, note: "ok" });
    expect(v.category).toBe("B");
    expect(v.relevant).toBe(true);
    expect(v.note).toBe("ok");
  });

  it("does not invent fields that are not in the schema", () => {
    const v = defaultValues([]);
    expect(v).toEqual({});
  });
});

describe("DecisionFields — empty choice shows a neutral placeholder", () => {
  it("renders an unselected 'not answered' option for an empty choice", () => {
    render(<DecisionFields fields={FIELDS} values={defaultValues(FIELDS)} onChange={() => {}} />);
    // the empty default must show the placeholder, not a pre-selected answer
    const selects = screen.getAllByRole("combobox");
    const choice = selects.find(
      (s) => (s as HTMLSelectElement).value === ""
    ) as HTMLSelectElement | undefined;
    expect(choice).toBeTruthy();
    expect(choice!.querySelector("option[value='']")).toBeTruthy();
  });
});

// spec 2026-11-30-types-multichoice-integer R10 — the two new field types
const MC_FIELDS: SchemaField[] = [
  { key: "models", label: "Animal models", type: "multichoice", options: ["RODENT", "RABBIT"] },
  { key: "days", label: "Duration (days)", type: "integer" },
];

describe("defaultValues — multichoice / integer", () => {
  it("multichoice starts empty ([]), integer empty (\"\"), as choice", () => {
    const v = defaultValues(MC_FIELDS);
    expect(v.models).toEqual([]);
    expect(v.days).toBe("");
  });
});

describe("DecisionFields — multichoice / integer widgets", () => {
  /** Stateful harness: the toggle must survive a re-render. */
  function Harness({ fields, initial }: { fields: SchemaField[]; initial?: Values }) {
    const [values, setValues] = useState(() => defaultValues(fields, initial));
    return <DecisionFields fields={fields} values={values} onChange={setValues} certainty={{}} />;
  }

  const labelOf = (box: HTMLInputElement) => box.closest("label")?.textContent ?? "";
  const checked = () => (screen.getAllByRole("checkbox") as HTMLInputElement[]).map((b) => b.checked);

  it("multichoice renders one checkbox per option; toggle adds/removes in the list, empty allowed", () => {
    render(<Harness fields={MC_FIELDS} />);
    const boxes = screen.getAllByRole("checkbox") as HTMLInputElement[];
    expect(boxes.map(labelOf)).toEqual(["RODENT", "RABBIT"]);
    expect(checked()).toEqual([false, false]);
    fireEvent.click(boxes[0]);
    fireEvent.click(boxes[1]);
    expect(checked()).toEqual([true, true]);
    fireEvent.click((screen.getAllByRole("checkbox") as HTMLInputElement[])[0]);
    expect(checked()).toEqual([false, true]);
    // empty = valid state (submission « aucune option »)
    fireEvent.click((screen.getAllByRole("checkbox") as HTMLInputElement[])[1]);
    expect(checked()).toEqual([false, false]);
  });

  it("multichoice pre-selects the given (model / review) values", () => {
    render(<Harness fields={MC_FIELDS} initial={{ models: ["RODENT", "RABBIT"], days: 12 }} />);
    expect(checked()).toEqual([true, true]);
    const num = screen.getByRole("spinbutton") as HTMLInputElement;
    expect(num.value).toBe("12");
  });

  it("integer renders a number input: numeric state, \"\" when empty", () => {
    const { container } = render(<Harness fields={MC_FIELDS} />);
    const num = screen.getByRole("spinbutton") as HTMLInputElement;
    expect(num.type).toBe("number");
    expect(num.value).toBe("");
    fireEvent.change(num, { target: { value: "12" } });
    // the value submitted to the parent is a number, not a string
    const input = container.querySelector("input[type='number']") as HTMLInputElement;
    expect(input.value).toBe("12");
    fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "" } });
    expect((screen.getByRole("spinbutton") as HTMLInputElement).value).toBe("");
  });
});

describe("DecisionFields — extra under each field (spec 2026-11-23 P-5)", () => {
  it("extra is rendered under its field, and nothing when it returns null", () => {
    render(
      <DecisionFields
        fields={FIELDS}
        values={defaultValues(FIELDS)}
        onChange={() => {}}
        extra={(f) => (f.key === "relevant" ? <span>{f.key}-quote</span> : null)}
      />
    );
    expect(screen.getByText("relevant-quote")).toBeInTheDocument();
    expect(screen.queryByText("category-quote")).toBeNull();
  });
});

// spec 2026-12-01-questions-conditionnelles — review mask: only the active
// fields are shown; unchecking the source hides its dependents live.
describe("DecisionFields — skip logic mask", () => {
  const fields: SchemaField[] = [
    { key: "animal", label: "Animal", type: "boolean" },
    {
      key: "group_size",
      label: "Group size",
      type: "integer",
      condition: { field: "animal", op: "eq", value: true },
    },
  ];

  it("hides the dependent when the source is false, shows it when true", () => {
    const { rerender } = render(
      <DecisionFields fields={fields} values={{ animal: false }} onChange={() => {}} />
    );
    expect(screen.queryByLabelText("Group size")).not.toBeInTheDocument();
    rerender(<DecisionFields fields={fields} values={{ animal: true }} onChange={() => {}} />);
    expect(screen.getByLabelText("Group size")).toBeInTheDocument();
  });
});
