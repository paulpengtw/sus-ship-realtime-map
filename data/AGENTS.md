# data/

Map data that people edit: cables, exclusion zones and shipping lanes as GeoJSON, and `curated-incidents.json`, which today holds one placeholder.

- The Worker bundles the first three. The web app has its own copies in `web/public/data/`: `npm run sync-data` copies cables and exclusions, but not `lanes.json`, whose copy there is older and which the web app doesn't load.
- Coordinates are `[lon, lat]`. Edit here, never the copy.
- To check a change: `npx vitest run test/cables-data.test.ts test/lanes.test.ts test/context.test.ts`.
