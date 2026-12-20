import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import * as api from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { TopBar } from "@/components/TopBar";

// i18n keys returned as-is (convention des tests de composants) : le label
// dynamique de l'icône corbeille vaut "iconEmpty" (0) / "iconCount" (> 0).
jest.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useLocale: () => "fr", useTranslations: () => t };
});
jest.mock("next/link", () => ({
  __esModule: true,
  // transmet les props ARIA (aria-label/title) — le lien icône profil s'en sert
  default: ({ href, children, ...rest }: { href: string; children?: React.ReactNode }) =>
    React.createElement("a", { href, ...rest }, children),
}));
jest.mock("@/lib/auth", () => ({ useAuth: jest.fn() }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  listTrash: jest.fn(),
}));

const mockUseAuth = useAuth as unknown as jest.Mock;

const USER = { id: "u1", email: "lead@lab.fr", full_name: "Lead", role: "RESEARCHER" };

/** Le bouton corbeille du TopBar (le bouton Déconnexion n'a pas aria-expanded). */
function trashIcon() {
  return screen.getByRole("button", { expanded: false, name: /icon/ });
}

describe("TopBar — icône corbeille (spec 2026-12-20-corbeille §9)", () => {
  beforeEach(() => {
    (api.listTrash as jest.Mock).mockReset().mockResolvedValue([]);
    mockUseAuth.mockReset();
  });

  // §9 : « affiché uniquement si utilisateur connecté ».
  it("hides the trash icon when signed out", () => {
    mockUseAuth.mockReturnValue({ user: null, loading: false });
    render(<TopBar />);
    expect(screen.queryByRole("button", { expanded: false, name: /icon/ })).not.toBeInTheDocument();
    expect(api.listTrash).not.toHaveBeenCalled();
  });

  it("shows the icon with the accessible count as badge", async () => {
    mockUseAuth.mockReturnValue({ user: USER, loading: false });
    (api.listTrash as jest.Mock).mockResolvedValue([
      {
        type: "watches",
        id: "w1",
        label: "PubMed — rat phenotyping",
        deletedAt: "2026-12-20T10:00:00Z",
        deletedBy: "Lead",
        projectId: "p1",
      },
    ]);
    render(<TopBar />);
    // le label bascule sur iconCount une fois la corbeille lue ; badge = compteur
    const icon = await screen.findByRole("button", { name: "iconCount" });
    expect(icon).toHaveTextContent("1");
  });

  it("toggles aria-expanded on click and mounts / unmounts the dropdown", () => {
    mockUseAuth.mockReturnValue({ user: USER, loading: false });
    render(<TopBar />);
    const icon = trashIcon();
    fireEvent.click(icon);
    expect(icon).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("region", { name: "title" })).toBeInTheDocument();
    fireEvent.click(icon);
    expect(icon).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "title" })).not.toBeInTheDocument();
  });

  it("closes on Escape and returns focus to the icon", async () => {
    mockUseAuth.mockReturnValue({ user: USER, loading: false });
    render(<TopBar />);
    const icon = trashIcon();
    fireEvent.click(icon);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(icon).toHaveAttribute("aria-expanded", "false");
    await waitFor(() => expect(document.activeElement).toBe(icon));
  });

  it("closes on an outside click (mousedown — house pattern Menu.tsx)", () => {
    mockUseAuth.mockReturnValue({ user: USER, loading: false });
    render(<TopBar />);
    const icon = trashIcon();
    fireEvent.click(icon);
    expect(icon).toHaveAttribute("aria-expanded", "true");
    fireEvent.mouseDown(document.body);
    expect(icon).toHaveAttribute("aria-expanded", "false");
  });
});

describe("TopBar — lien icône profil (spec 2026-12-20-corbeille §9ter)", () => {
  beforeEach(() => {
    (api.listTrash as jest.Mock).mockReset().mockResolvedValue([]);
    mockUseAuth.mockReset();
    mockUseAuth.mockReturnValue({ user: USER, loading: false, logout: jest.fn() });
  });

  it("links to /profile with the nav.profile label and shows no user name", () => {
    render(<TopBar />);
    // mock useTranslations : la clé « profile » (namespace nav) rend telle quelle
    const link = screen.getByRole("link", { name: "profile" });
    expect(link).toHaveAttribute("href", "/profile");
    expect(link).toHaveAttribute("title", "profile");
    expect(screen.queryByText(USER.full_name)).not.toBeInTheDocument();
  });

  it("keeps the logout button calling logout", () => {
    const logout = jest.fn();
    mockUseAuth.mockReturnValue({ user: USER, loading: false, logout });
    render(<TopBar />);
    fireEvent.click(screen.getByRole("button", { name: "logout" }));
    expect(logout).toHaveBeenCalledTimes(1);
  });
});