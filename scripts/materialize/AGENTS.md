# scripts/materialize/

One file per source of labeling candidates; `../materialize-candidates.ts` calls them. Each reads from the Worker or from `data/` and returns `CandidateIncident[]`.

- The rules that pick a candidate are in `src/materialize-server.ts`, where `test/materialize-server.test.ts` covers them. These files only fetch, call them and pass the limits, such as `MIN_EVENTS`.
- A new source also needs its name in `LABEL_SOURCES` of `src/labeling.ts`.
