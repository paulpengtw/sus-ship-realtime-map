# migrations/

The D1 schema, one numbered SQL file per step. The tests apply all of them to an empty local database.

- Never edit or renumber a file that is on `main`: production may have applied it already. Add the next number.
- A merge applies nothing. A person does that at a deploy, and `0007` empties `positions`: see `README.md`.
- Index rows and deletes count as writes in the free tier, so read `MEMORY.md` before you add an index.
- To check a change: `npx vitest run test/db*.test.ts`.
