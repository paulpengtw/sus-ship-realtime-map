# test/helpers/

Code that several tests share. `tracker.ts` fills the memory of the Durable Object, so that a route can be tested without D1.

- `seedTracker` resets the one instance that all tests of a file use. Seed in each test, and rely on nothing from the one before.
- After a change run every test that imports it: `grep -l helpers/tracker test/*.test.ts | xargs npx vitest run`.
