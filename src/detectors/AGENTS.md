# src/detectors/

One file per kind of anomaly. `../pipeline.ts` calls them for each message or tick, and each returns `AnomalyEvent[]`.

- Keep them pure: no I/O and no clock of their own, so that `npm run replay` gives the same events for the same capture.
- Thresholds come from the `cfg` argument, and their values are in `../config.ts`.
- Each has a test of its name in `test/`, such as `test/gap.test.ts`. After a change, run also `test/pipeline*.test.ts` and `test/replay*.test.ts`.
