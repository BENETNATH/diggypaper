"use client";

import Link from "next/link";
import { useAuth } from "@/lib/auth";
import { LanguageSwitcher } from "@/components/LanguageSwitcher";
import { TrashPanel } from "@/components/TrashPanel";
import { useTranslations } from "next-intl";

/** Top navigation bar (desktop). */
export function TopBar() {
  const t = useTranslations("nav");
  const { user, logout } = useAuth();

  return (
    <header className="sticky top-0 z-40 hidden border-b border-border bg-surface md:block">
      <div className="mx-auto flex max-w-6xl items-center justify-between px-4 py-3">
        <div className="flex items-center gap-6">
          <Link href="/projects" className="text-lg font-bold text-primary">
            {t("appName")}
          </Link>
          <nav className="flex items-center gap-4 text-sm">
            <Link href="/projects" className="text-muted hover:text-primary">
              {t("projects")}
            </Link>
            {user && (
              <Link href="/models" className="text-muted hover:text-primary">
                {t("models")}
              </Link>
            )}
            {user?.role === "ADMIN" && (
              <>
                <Link href="/admin/users" className="text-muted hover:text-primary">
                  {t("users")}
                </Link>
                <Link href="/settings" className="text-muted hover:text-primary">
                  {t("settings")}
                </Link>
              </>
            )}
          </nav>
        </div>
        <div className="flex items-center gap-3 text-sm">
          {/* Corbeille commune (spec 2026-12-20 §9) : icône + badge + déroulé
              ancré, à gauche du LanguageSwitcher ; connecté uniquement. */}
          {user && <TrashPanel />}
          <LanguageSwitcher />
          {user ? (
            <>
              <Link
                href="/profile"
                aria-label={t("profile")}
                title={t("profile")}
                className="inline-flex h-9 w-9 items-center justify-center rounded-lg text-muted transition-colors duration-fast ease-out hover:text-primary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus"
              >
                <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <circle cx="12" cy="7" r="4" />
                  <path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2" />
                </svg>
              </Link>
              <button onClick={logout} className="text-muted hover:text-danger">
                {t("logout")}
              </button>
            </>
          ) : (
            <Link href="/login" className="text-muted hover:text-primary">
              {t("login")}
            </Link>
          )}
        </div>
      </div>
    </header>
  );
}
