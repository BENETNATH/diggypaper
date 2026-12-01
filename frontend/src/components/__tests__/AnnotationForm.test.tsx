import { render, screen } from "@testing-library/react";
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
