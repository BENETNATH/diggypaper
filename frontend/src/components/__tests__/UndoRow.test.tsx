import { render, screen } from "@testing-library/react";
import { UndoRow } from "@/components/UndoRow";

// spec 2026-12-20-corbeille R10 : la ligne d'undo est animée (entrée + glow),
// SAUF sous prefers-reduced-motion — la classe d'animation n'est alors pas
// ajoutée (le bloc global de globals.css neutralise toute animation en plus).

function mockReducedMotion(matches: boolean) {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    configurable: true,
    value: jest.fn().mockReturnValue({ matches, addEventListener: jest.fn(), removeEventListener: jest.fn() }),
  });
}

afterEach(() => {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  delete (window as any).matchMedia;
});

function renderRow() {
  render(
    <UndoRow
      title="Modèle supprimé"
      detail="qwen2.5:3b"
      busy={false}
      onUndo={jest.fn()}
      undoLabel="Annuler"
    />
  );
  return screen.getByRole("status");
}

describe("UndoRow", () => {
  it("animates the entry when motion is allowed", () => {
    mockReducedMotion(false);
    const row = renderRow();
    expect(row.className).toContain("undo-row-in");
    expect(row.className).toContain("undo-tint");
  });

  it("adds no animation class under prefers-reduced-motion", () => {
    mockReducedMotion(true);
    const row = renderRow();
    expect(row.className).not.toContain("undo-row-in");
    // le fond teinté primary reste (static) — jamais mélangé à var(--surface)
    expect(row.className).toContain("undo-tint");
  });

  it("announces politely and shows title, detail and the undo button", () => {
    mockReducedMotion(false);
    const row = renderRow();
    expect(row).toHaveTextContent("Modèle supprimé");
    expect(row).toHaveTextContent("qwen2.5:3b");
    expect(row.querySelector("button")).toHaveTextContent("Annuler");
  });
});