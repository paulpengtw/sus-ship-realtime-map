# docs/superpowers/specs/

Designs, named `YYYY-MM-DD-topic-design.md`. Comments in the code point here by section, such as "spec §3".

- Keep the section numbers of a design, or those comments point to the wrong place.
- A new decision gets a new design that names the one it builds on.
- To check a change: `grep -rn "spec" src migrations scripts web/src` shows who refers to a section.
