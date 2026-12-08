# @scf/web

The Swarm Code Factory web frontend: a Next.js 15 (app-router) + TypeScript + Tailwind CSS +
shadcn/ui application. Phase-0 establishes the shared substrate every later
frontend task (Board UI, run-trace viewer, etc.) builds on:

- App-router scaffold under `src/app` with a root layout + providers.
- Tailwind CSS + shadcn/ui primitives (`src/components/ui`).
- TanStack Query provider (`src/components/query-provider.tsx`).
- A typed API client stub mirroring the `scf_contracts` DTOs
  (`src/lib/api`) and a small set of TanStack Query hooks.
- The board shell (`src/app/(board)/layout.tsx` + `src/components/app-shell.tsx`).
- A Cmd+K command-palette shell (`src/components/command-palette.tsx`).

## Develop

```bash
pnpm install            # from the repo root (pnpm workspace)
pnpm --filter @scf/web dev
```

Set `NEXT_PUBLIC_API_URL` to point the typed client at the SCF API
(defaults to `http://localhost:8000`).

## Quality gate

```bash
pnpm --filter @scf/web lint     # next lint (eslint-config-next)
pnpm --filter @scf/web build    # next build (also type-checks)
pnpm --filter @scf/web test     # vitest + React Testing Library
```

## Browser end-to-end tests

`e2e/` drives a real Chromium through signing in and starting a run from an
issue, against the production build. The API is stubbed at the network layer
(`e2e/stub-api.ts`), so it needs no API, worker, identity provider or
credentials. One test fails if the content security policy stops the page's
scripts from running, which jsdom cannot see.

```bash
pnpm --filter @scf/web exec playwright install chromium   # once: downloads the browser
pnpm --filter @scf/web test:e2e                           # next build, then playwright test
```

The suite serves the build on port 3100. Leave `NEXT_PUBLIC_API_URL` unset when
building for it: the stubs answer the same-origin `/api` base. `pnpm test`
does not run it; vitest only includes `src/`.
