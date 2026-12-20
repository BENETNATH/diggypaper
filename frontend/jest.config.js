/** Jest config — 100 % offline (jsdom). */
module.exports = {
  testEnvironment: "jsdom",
  transform: {
    // .js inclus : next-intl/use-intl et leurs deps sont ESM-only — ts-jest les
    // transpile en CJS pour jest (cf. i18nTrashIconCount.test.ts, spec 2026-12-20 §9bis).
    "^.+\\.[jt]sx?$": ["ts-jest", { tsconfig: "tsconfig.jest.json" }],
  },
  transformIgnorePatterns: [
    "node_modules/(?!(next-intl|use-intl|intl-messageformat|@formatjs|@eloqnt)/)",
  ],
  testMatch: ["**/__tests__/**/*.test.ts", "**/__tests__/**/*.test.tsx"],
  setupFilesAfterEnv: ["<rootDir>/jest.setup.ts"],
  moduleNameMapper: {
    "^@/(.*)$": "<rootDir>/src/$1",
  },
};
