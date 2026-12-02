import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AnnotationForm } from "@/components/AnnotationForm";
import { SchemaField } from "@/lib/api";

// i18n keys returned as-is (same convention as the other component tests).
jest.mock("next-intl", () => ({
  useLocale: () => "fr",
  useTranslations: () => (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${Object.values(params).join(":")}` : key,
}));

const FIELDS: SchemaField[] = [{ key: "relevant", label: "Relevant", type: "boolean" }];

// P-4 : une quote absente du texte est marquée « non trouvée » et ne scrolle pas.
describe("AnnotationForm — quote not found in the text (spec 2026-11-23 P-4)", () => {
  it("absent quote → indicator shown, the click does not scroll", () => {
    const onQuoteClick = jest.fn();
    render(
      <AnnotationForm
        fields={FIELDS}
        onSubmit={jest.fn()}
        text="hello world"
        initial={{ evidence_quotes: ["absent quote"] }}
        onQuoteClick={onQuoteClick}
      />
    );
    expect(screen.getByText("quoteNotFound")).toBeInTheDocument();
    screen.getByRole("button", { name: "absent quote" }).click();
    expect(onQuoteClick).not.toHaveBeenCalled();
  });

  it("found quote → no indicator, the click scrolls", () => {
    const onQuoteClick = jest.fn();
    render(
      <AnnotationForm
        fields={FIELDS}
        onSubmit={jest.fn()}
        text="hello world"
        initial={{ evidence_quotes: ["hello"] }}
        onQuoteClick={onQuoteClick}
      />
    );
    expect(screen.queryByText("quoteNotFound")).toBeNull();
    screen.getByRole("button", { name: "hello" }).click();
    expect(onQuoteClick).toHaveBeenCalledWith("hello");
  });

  it("no text prop → no indicator (nothing to check against)", () => {
    render(
      <AnnotationForm
        fields={FIELDS}
        onSubmit={jest.fn()}
        initial={{ evidence_quotes: ["any quote"] }}
        onQuoteClick={jest.fn()}
      />
    );
    expect(screen.queryByText("quoteNotFound")).toBeNull();
  });
});

// P-5 initiale (2026-11-23) : puces par champ — ABROGÉE le 2026-12-01 : les extraits
// étaient affichés deux fois (puces sous le champ + bloc « Evidence quotes »).
// Nouveau comportement : une seule fois, dans le bloc global (éditable, suppressible).
describe("AnnotationForm — extraits affichés une seule fois (bug 2026-12-01)", () => {
  it("dict evidence → les quotes n'apparaissent que dans le bloc global, pas de puces par champ", () => {
    render(
      <AnnotationForm
        fields={FIELDS}
        onSubmit={jest.fn()}
        initial={{
          evidence_quotes: { relevant: ["quote 1", "quote 2", "quote 3"] },
        }}
      />
    );
    for (const q of ["quote 1", "quote 2", "quote 3"]) {
      expect(screen.getAllByText(q)).toHaveLength(1);
    }
    // le bloc global reste éditable : une croix de suppression par quote
    expect(screen.getAllByRole("button", { name: "removeQuote" })).toHaveLength(3);
  });

  it("flat legacy list → la quote est dans le bloc global, une seule fois", () => {
    render(
      <AnnotationForm
        fields={FIELDS}
        onSubmit={jest.fn()}
        initial={{ evidence_quotes: ["flat quote"] }}
        onQuoteClick={jest.fn()}
      />
    );
    expect(screen.getAllByText("flat quote")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "flat quote" })).toBeInTheDocument();
  });
});

// spec 2026-12-01-questions-conditionnelles — the payload holds only the
// ACTIVE fields: a stale value on a masked field is never submitted.
describe("AnnotationForm — skip logic payload", () => {
  it("an inactive field's key is absent from the submitted annotation", async () => {
    const fields: SchemaField[] = [
      { key: "animal", label: "Animal", type: "boolean" },
      {
        key: "group_size",
        label: "Group size",
        type: "integer",
        condition: { field: "animal", op: "eq", value: true },
      },
    ];
    const onSubmit = jest.fn().mockResolvedValue(undefined);
    render(
      <AnnotationForm
        fields={fields}
        onSubmit={onSubmit}
        initial={{ animal: false, group_size: 9, confidence_score: 0.8 }}
      />
    );
    expect(screen.queryByLabelText("Group size")).not.toBeInTheDocument();
    fireEvent.submit(document.querySelector("form")!);
    await waitFor(() => expect(onSubmit).toHaveBeenCalled());
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.animal).toBe(false);
    expect("group_size" in payload).toBe(false);
  });
});
