# src/geo/

Geometry without I/O: `geo.ts` (distances in metres), `regions.ts` (which region a point is in), `context.ts` (cables, exclusions and lanes from `data/`).

- Coordinates are `[lon, lat]`, in this order.
- `web/src/geo.ts` is a copy of the distance code, because the web app can't import from here. Change both.
- To check a change: `npx vitest run test/geo.test.ts test/regions.test.ts test/context.test.ts test/lanes.test.ts test/coverage.test.ts`.
