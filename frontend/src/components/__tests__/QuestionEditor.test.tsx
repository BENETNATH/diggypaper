import { useState } from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { QuestionEditor } from "@/components/QuestionEditor";
import { SchemaField } from "@/lib/api";

// i18n keys returned as-is: the test does not depend on the message files.
jest.mock("next-intl", () => ({
  useLocale: () => "fr",
  useTranslations: () => (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${Object.values(params).join(":")}` : key,
}));

const FIELDS = [{ key: "design", label: "Design", type: "choice" as const, options: ["A", "B"] }];

describe("QuestionEditor — orientation (spec 2026-11-06-ux-refonte-v4 R1)", () => {
  it("the question is labelled « orientation » (optional) with the helper text", () => {
    render(
      <QuestionEditor
        question=""
        fields={FIELDS}
        sections={["methods"]}
        onChange={() => {}}
      />
    );
    expect(screen.getByText("questionLabel")).toBeInTheDocument();
    expect(screen.getByText("questionHint")).toBeInTheDocument();
  });

  // R4 — the item list can be reordered and duplicated
  it("each item has move (up/down) and duplicate actions", () => {
    const two = [
      { key: "a", label: "A", type: "boolean" as const },
      { key: "b", label: "B", type: "text" as const },
    ];
    render(
      <QuestionEditor
        question="q?"
        fields={two}
        sections={["methods"]}
        onChange={() => {}}
      />
    );
    const ups = screen.getAllByRole("button", { name: "moveUp" });
    expect(ups).toHaveLength(2);
    expect(ups[0]).toBeDisabled(); // first item
    expect(ups[1]).toBeEnabled();
    const downs = screen.getAllByRole("button", { name: "moveDown" });
    expect(downs[0]).toBeEnabled();
    expect(downs[1]).toBeDisabled(); // last item
    expect(screen.getAllByRole("button", { name: "duplicate" })).toHaveLength(2);
  });

  it("move down swaps the order", () => {
    const onChange = jest.fn();
    const two = [
      { key: "a", label: "A", type: "boolean" as const },
      { key: "b", label: "B", type: "text" as const },
    ];
    render(<QuestionEditor question="q?" fields={two} sections={["methods"]} onChange={onChange} />);
    screen.getAllByRole("button", { name: "moveDown" })[0].click();
    const next = onChange.mock.calls.at(-1)?.[0] as { fields: { key: string }[] };
    expect(next.fields.map((f) => f.key)).toEqual(["b", "a"]);
  });

  // spec 2026-11-09-triage-seuils R3 — colored cell opt-in per question (default off)
  it("each question has a « badge » toggle, off by default, persisted in the field", () => {
    const onChange = jest.fn();
    render(<QuestionEditor question="q?" fields={FIELDS} sections={["methods"]} onChange={onChange} />);
    const box = screen.getByRole("checkbox", { name: "badgeLabel" });
    expect(box).not.toBeChecked();
    box.click();
    const next = onChange.mock.calls.at(-1)?.[0] as { fields: { badge?: boolean }[] };
    expect(next.fields[0].badge).toBe(true);
  });

  it("duplicate copies the item after itself (new key)", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={FIELDS}
        sections={["methods"]}
        onChange={onChange}
      />
    );
    screen.getByRole("button", { name: "duplicate" }).click();
    const last = onChange.mock.calls.at(-1)?.[0];
    expect(last.fields).toHaveLength(2);
    expect(last.fields[1].label).toBe("Design");
    expect(last.fields[1].key).toBe("design_2");
    expect(last.fields[0].key).toBe("design");
  });
});

// spec 2026-11-20-question-key-autodup — the key is not rendered; assertions
// ride on the onChange payload (next.fields[i].key)
describe("QuestionEditor — clés : auto-incrément anti-doublon", () => {
  const keysOf = (calls: unknown[][]) =>
    (calls.at(-1)?.[0] as { fields: { key: string }[] }).fields.map((f) => f.key);

  const labelAt = (i: number) => screen.getAllByLabelText("fieldLabel")[i];

  it("slug collision gets an incremented key", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={[
          { key: "w", label: "W", type: "boolean" as const },
          { key: "new_2", label: "", type: "boolean" as const },
        ]}
        sections={["methods"]}
        onChange={onChange}
      />
    );
    fireEvent.change(labelAt(1), { target: { value: "W" } });
    expect(keysOf(onChange.mock.calls)).toEqual(["w", "w_2"]);
  });

  it("triple collision increments to _3", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={[
          { key: "w", label: "W", type: "boolean" as const },
          { key: "w_2", label: "W", type: "boolean" as const },
          { key: "new_3", label: "", type: "boolean" as const },
        ]}
        sections={["methods"]}
        onChange={onChange}
      />
    );
    fireEvent.change(labelAt(2), { target: { value: "W" } });
    expect(keysOf(onChange.mock.calls)).toEqual(["w", "w_2", "w_3"]);
  });

  it("empty slug keeps the current key", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={[{ key: "new_4", label: "", type: "boolean" as const }]}
        sections={["methods"]}
        onChange={onChange}
      />
    );
    fireEvent.change(labelAt(0), { target: { value: "???" } });
    expect(keysOf(onChange.mock.calls)).toEqual(["new_4"]);
  });

  it("saved keys are never re-sluged", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={[{ key: "w", label: "W", type: "boolean" as const }]}
        sections={["methods"]}
        onChange={onChange}
      />
    );
    fireEvent.change(labelAt(0), { target: { value: "X" } });
    expect(keysOf(onChange.mock.calls)).toEqual(["w"]);
  });

  it("add field avoids a taken new_N", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={[
          { key: "new_1", label: "", type: "boolean" as const },
          { key: "new_3", label: "", type: "boolean" as const },
        ]}
        sections={["methods"]}
        onChange={onChange}
      />
    );
    screen.getByRole("button", { name: "+ addField" }).click();
    expect(keysOf(onChange.mock.calls)).toEqual(["new_1", "new_3", "new_2"]);
  });
});

describe("QuestionEditor — options clean à la saisie (bug 2026-12-01)", () => {
  const MC = {
    question: "q?",
    fields: [{ key: "r", label: "R", type: "multichoice" as const, options: ["A"] }],
    sections: [] as string[],
  };

  it("les options collées/brutes sont nettoyées au blur (espaces, vides, doublons)", () => {
    const onChange = jest.fn();
    render(<Harness initial={MC} onChange={onChange} />);
    const input = screen.getAllByLabelText(/options/)[0];
    fireEvent.change(input, {
      target: { value: "no  interaction of organs, , lack of immune system, lack of immune system" },
    });
    fireEvent.blur(input);
    const next = onChange.mock.calls.at(-1)?.[0] as { fields: SchemaField[] };
    expect(next.fields[0].options).toEqual(["no interaction of organs", "lack of immune system"]);
  });

  it("la saisie n'est pas tronquée avant le blur (on peut taper « a, a »)", () => {
    render(<Harness initial={MC} onChange={() => {}} />);
    const input = screen.getAllByLabelText(/options/)[0] as HTMLInputElement;
    fireEvent.change(input, { target: { value: "a, a" } });
    expect(input.value).toBe("a, a");
  });
});

// spec 2026-11-30-types-multichoice-integer R9 — the two new field types

/** Stateful harness: applies each onChange payload (a mocked onChange that
 * never re-renders would hide the widgets that only appear after the switch). */
function Harness({
  initial,
  onChange,
}: {
  initial: { question: string; fields: SchemaField[]; sections: string[] };
  onChange: (n: { question: string; fields: SchemaField[]; sections: string[] }) => void;
}) {
  const [state, setState] = useState(initial);
  return (
    <QuestionEditor
      question={state.question}
      fields={state.fields}
      sections={state.sections}
      onChange={(n) => {
        onChange(n);
        setState(n);
      }}
    />
  );
}

describe("QuestionEditor — types multichoice / integer", () => {
  it("the type select lists all five types", () => {
    render(
      <QuestionEditor
        question="q?"
        fields={[{ key: "a", label: "A", type: "boolean" as const }]}
        sections={[]}
        onChange={() => {}}
      />
    );
    const select = screen.getByRole("combobox");
    const values = [...(select as HTMLSelectElement).options].map((o) => o.value);
    expect(values).toEqual(["boolean", "choice", "multichoice", "integer", "text"]);
  });

  it("multichoice shows the options input with the YES, NO default", () => {
    const onChange = jest.fn();
    render(
      <Harness
        initial={{ question: "q?", fields: [{ key: "a", label: "A", type: "boolean" }], sections: [] }}
        onChange={onChange}
      />
    );
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "multichoice" } });
    const next = onChange.mock.calls.at(-1)?.[0] as { fields: SchemaField[] };
    expect(next.fields[0].type).toBe("multichoice");
    expect(next.fields[0].options).toEqual(["YES", "NO"]); // default, comme le choice
    expect(screen.getAllByLabelText(/options/)[0]).toBeInTheDocument();
  });

  it("integer shows neither options nor the primary radio", () => {
    render(
      <Harness
        initial={{ question: "q?", fields: [{ key: "a", label: "A", type: "boolean" }], sections: [] }}
        onChange={() => {}}
      />
    );
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "integer" } });
    expect(screen.queryByLabelText("options")).toBeNull();
    expect(screen.queryByLabelText("primaryLabel")).toBeNull();
  });

  it("primary on a multichoice forces the accuracy metric", () => {
    const onChange = jest.fn();
    render(
      <Harness
        initial={{
          question: "q?",
          fields: [{ key: "a", label: "A", type: "multichoice", options: ["X", "Y"] }],
          sections: [],
        }}
        onChange={onChange}
      />
    );
    fireEvent.click(screen.getByRole("radio", { name: "primaryLabel" }));
    const next = onChange.mock.calls.at(-1)?.[0] as { fields: SchemaField[] };
    expect(next.fields[0].primary).toBe(true);
    expect(next.fields[0].metric).toBe("accuracy");
    // seul « accuracy » dans le select de métrique
    const metricSelect = screen.getByRole("combobox", { name: "metricLabel" });
    expect([...(metricSelect as HTMLSelectElement).options].map((o) => o.value)).toEqual(["accuracy"]);
  });

  it("changing a primary field to integer drops the criterion", () => {
    const onChange = jest.fn();
    render(
      <QuestionEditor
        question="q?"
        fields={[
          { key: "a", label: "A", type: "boolean" as const, primary: true, metric: "recall" },
        ]}
        sections={[]}
        onChange={onChange}
      />
    );
    fireEvent.change(screen.getByLabelText("fieldType"), { target: { value: "integer" } });
    const next = onChange.mock.calls.at(-1)?.[0] as { fields: { primary?: boolean; metric?: string }[] };
    expect(next.fields[0].primary).toBeUndefined();
    expect(next.fields[0].metric).toBeUndefined();
  });
});

describe("QuestionEditor — skip logic + PRISMA triage (spec 2026-12-01)", () => {
  const BASE = [{ key: "animal", label: "Animal", type: "boolean" as const }];

  it("conditionAdd appears on an item with an earlier source; setting it calls onChange", () => {
    const onChange = jest.fn();
    const two = [...BASE, { key: "group_size", label: "N", type: "integer" as const }];
    render(<QuestionEditor question="" fields={two} sections={["methods"]} onChange={onChange} />);
    fireEvent.click(screen.getByText(/conditionAdd/));
    const next = onChange.mock.calls[0][0].fields;
    expect(next[1].condition).toEqual({ field: "animal", op: "eq", value: true });
  });

  it("no earlier source: no condition affordance on the first item", () => {
    render(<QuestionEditor question="" fields={BASE} sections={["methods"]} onChange={() => {}} />);
    expect(screen.queryByText("conditionAdd")).not.toBeInTheDocument();
  });

  it("an active condition renders the source/op/value controls and a clear action", () => {
    const fields = [
      { key: "n_groups", label: "N", type: "integer" as const },
      {
        key: "detail",
        label: "Detail",
        type: "text" as const,
        condition: { field: "n_groups", op: "gt", value: 3 },
      },
    ];
    render(<QuestionEditor question="" fields={fields} sections={["methods"]} onChange={() => {}} />);
    expect(screen.getByText("conditionTitle")).toBeInTheDocument();
    expect(screen.getByText("conditionClear")).toBeInTheDocument();
    expect((screen.getByLabelText("conditionValue") as HTMLInputElement).value).toBe("3");
  });

  it("moving the source AFTER its dependent strips the condition (never a 400)", () => {
    const onChange = jest.fn();
    const fields = [
      ...BASE,
      {
        key: "group_size",
        label: "N",
        type: "integer" as const,
        condition: { field: "animal", op: "eq", value: true },
      },
    ];
    render(<QuestionEditor question="" fields={fields} sections={["methods"]} onChange={onChange} />);
    fireEvent.click(screen.getAllByRole("button", { name: "moveUp" })[1]);
    const next = onChange.mock.calls[0][0].fields;
    expect(next[0].key).toBe("group_size");
    expect(next[1].condition).toBeUndefined();
  });

  it("exclusion group: recap row with in-place value + remove, fulltext info line per sections", () => {
    const onChange = jest.fn();
    const fields = [
      {
        key: "study_type",
        label: "Study",
        type: "choice" as const,
        options: ["in vivo", "in vitro"],
        triage: true,
        triage_when: "in vitro",
      },
      { key: "n", label: "N", type: "integer" as const },
    ];
    render(<QuestionEditor question="" fields={fields} sections={["methods"]} onChange={onChange} />);
    expect(screen.getByText("triageGroupTitle")).toBeInTheDocument();
    // sections without abstract: abstract-only documents are excluded from the diagram
    expect(screen.getByText("triageFulltextExcluded")).toBeInTheDocument();
    fireEvent.click(screen.getByText("triageRemove"));
    const next = onChange.mock.calls[0][0].fields;
    expect(next[0].triage).toBeFalsy();
    expect(next[0].triage_when).toBeUndefined();
  });

  it("fulltext info line flips when the abstract is among the read sections", () => {
    render(
      <QuestionEditor
        question=""
        fields={[{ key: "b", label: "B", type: "boolean" as const }]}
        sections={["abstract"]}
        onChange={() => {}}
      />
    );
    expect(screen.getByText("triageFulltextIncluded")).toBeInTheDocument();
    expect(screen.queryByText("triageFulltextExcluded")).not.toBeInTheDocument();
  });

  it("no condition affordance on a primary item (conflict: never a save 400)", () => {
    render(
      <QuestionEditor
        question=""
        fields={[
          { key: "animal", label: "Animal", type: "boolean" as const },
          { key: "rank", label: "Rank", type: "boolean" as const, primary: true },
        ]}
        sections={["methods"]}
        onChange={() => {}}
      />
    );
    expect(screen.queryByText(/conditionAdd/)).not.toBeInTheDocument();
  });

  it("no triage control on a conditional item (conflict: never a save 400)", () => {
    render(
      <QuestionEditor
        question=""
        fields={[
          { key: "n_groups", label: "N", type: "integer" as const },
          {
            key: "kind",
            label: "Kind",
            type: "choice" as const,
            options: ["a", "b"],
            condition: { field: "n_groups", op: "gt", value: 3 },
          },
          { key: "b2", label: "B2", type: "boolean" as const },
        ]}
        sections={["methods"]}
        onChange={() => {}}
      />
    );
    expect(screen.getAllByText("triageLabel")).toHaveLength(1); // only b2
  });

  it("triage control only on boolean/choice items; toggling it shows the value select", () => {
    const Harness = () => {
      const [fields, setFields] = useState<SchemaField[]>([
        ...BASE,
        { key: "n", label: "N", type: "integer" as const },
      ]);
      return (
        <QuestionEditor
          question=""
          fields={fields}
          sections={["methods"]}
          onChange={(next) => setFields(next.fields)}
        />
      );
    };
    render(<Harness />);
    expect(screen.getAllByText("triageLabel")).toHaveLength(1); // boolean only, never integer
    fireEvent.click(screen.getAllByText("triageLabel")[0].closest("label")!);
    expect(screen.getAllByLabelText("triageWhen")).toHaveLength(1); // its value select appeared
  });
});
