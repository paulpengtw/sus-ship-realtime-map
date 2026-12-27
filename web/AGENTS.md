# web/

The page of the map: `index.html` and `style.css`, with the code in `src/`. Vite builds it into `dist/`, which the Worker serves.

- **Every file in `public/` goes to the live site as it is**, so no notes there and no `AGENTS.md`. `public/data/` is a copy: edit `data/` in the root.
- To check a change: `npm run build:web`, then `npm run dev` and look at the page. No check opens a browser.
