# web/src/

The web app in plain TypeScript with MapLibre. `main.ts` starts it, `api.ts` calls `/api/*`, `review.ts` is the labeling page.

- Import nothing from the root `src/`: Vite's root is `web/`. `geo.ts` is therefore a copy of the distance code in `src/geo/geo.ts`.
- Names and texts of ships come from outside. Escape them before they go into `innerHTML`.
- `npx tsc --noEmit` leaves this folder out. Check with `bash scripts/ci.sh --fast --checks "typecheck-web build unit"`; the tests are `test/web-*.test.ts`.
