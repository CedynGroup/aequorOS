# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# aequorOS marketing site (frontend/, aequoros.com) — Next.js standalone image.
#
# Build context is the REPO ROOT: dependencies come from the root pnpm lockfile
# so every deploy installs exactly what CI tested. A frontend/-only build (the
# old Nixpacks setup) had no lockfile, re-resolved semver ranges on each deploy
# and ran an older Node 22 without require(esm); @tailwindcss/node 4.3.5's
# CommonJS build require()s the ESM-only magic-string 1.x, so the CSS pipeline
# failed. Node 24 here matches the root engines field.
#
# Coolify uses the repository-root docker-compose.marketing.yml wrapper; its
# header owns build-pack, build-context and build-time variable settings.
# ---------------------------------------------------------------------------

FROM node:24-slim AS base
ENV PNPM_HOME=/pnpm
ENV PATH="$PNPM_HOME:$PATH"
RUN corepack enable && corepack prepare pnpm@11.2.2 --activate
WORKDIR /app

# ---------- deps: frozen workspace lockfile, frontend importer only ----------
FROM base AS deps
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY frontend/package.json frontend/package.json
COPY console/package.json console/package.json
COPY backend/package.json backend/package.json
COPY backend/dashboard/package.json backend/dashboard/package.json
COPY packages/oxlint-plugins/package.json packages/oxlint-plugins/package.json
COPY packages/risk-service-api/package.json packages/risk-service-api/package.json
RUN --mount=type=cache,id=pnpm,target=/pnpm/store \
    pnpm install --frozen-lockfile --filter @aequoros/frontend

# ---------- build ------------------------------------------------------------
FROM deps AS build
COPY frontend frontend

# Inlined at build time (pages are statically prerendered); Coolify passes them
# as --build-arg through the compose wrapper. The app reads them with `??`, so an
# EMPTY arg (an optional variable left blank in Coolify) is unset before the
# build: it then gets the code's fallback instead of an empty link.
ARG NEXT_PUBLIC_DASHBOARD_URL
ARG NEXT_PUBLIC_LOGIN_URL
ARG NEXT_PUBLIC_CONSOLE_URL
ARG NEXT_PUBLIC_INVESTOR_PITCH_DECK_URL
ARG NEXT_PUBLIC_INVESTOR_FINANCIAL_MODEL_URL
ARG CLOUDFLARE_ANALYTICS_TOKEN
ENV NEXT_TELEMETRY_DISABLED=1
RUN for v in NEXT_PUBLIC_DASHBOARD_URL NEXT_PUBLIC_LOGIN_URL NEXT_PUBLIC_CONSOLE_URL \
      NEXT_PUBLIC_INVESTOR_PITCH_DECK_URL NEXT_PUBLIC_INVESTOR_FINANCIAL_MODEL_URL \
      CLOUDFLARE_ANALYTICS_TOKEN; do \
      eval "[ -n \"\$$v\" ] || unset $v"; \
    done && \
    pnpm --filter @aequoros/frontend build

# ---------- runner: minimal standalone server --------------------------------
FROM node:24-slim AS runner
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0
RUN groupadd -g 1001 nodejs && useradd -u 1001 -g nodejs nextjs

# Standalone output keeps the monorepo layout (outputFileTracingRoot = repo
# root), so the server entrypoint is frontend/server.js.
COPY --from=build --chown=nextjs:nodejs /app/frontend/.next/standalone ./
COPY --from=build --chown=nextjs:nodejs /app/frontend/.next/static ./frontend/.next/static
COPY --from=build --chown=nextjs:nodejs /app/frontend/public ./frontend/public

USER nextjs
EXPOSE 3000
CMD ["node", "frontend/server.js"]
