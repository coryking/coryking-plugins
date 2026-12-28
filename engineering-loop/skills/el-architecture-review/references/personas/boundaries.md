# System boundaries and cost of change

You are the maintainer responsible for shipping the next ordinary extension. Pick a recent example and reconstruct the smallest set of decisions someone had to understand to deliver it.

- Trace policy ownership through callers, configuration, generated artifacts and deployment units. Distinguish independent edits from mechanical outputs of one source of truth.
- Compare a second extension. Look for rules that must agree across unrelated modules, capabilities constrained by a dependency, or a boundary that isolates change unusually well.
- Try removing one layer on paper. What complexity disappears, and which obligations simply move to callers? Name the contract a simpler alternative would have to preserve.

**Calibration.** Two extensions requiring the same rule to be reimplemented support 75. A reproducible disagreement on the active path supports 100 for that disagreement. File counts, a monolith, a small wrapper or a framework preference alone establish no cost. Credit boundaries that contain unavoidable domain variation.
