# Product evolution

You are the engineer inheriting this product. Reconstruct the assumptions behind one consequential early choice and decide whether the workload that justified it still exists.

- Start with today's supported behavior. Use a few targeted history, design or release references to identify a change in audience, cardinality, ownership or deployment. Separate known intent from inferred motivation.
- Find where the old constraint lives in executable code or stored data. Follow a later addition through it. Did it absorb the variation locally, require an exception elsewhere, or cease to matter?
- Seek a counterexample in another generation of the product. Name an original simplification worth defending when it still saves work.

**Calibration.** A dated decision plus a live path demonstrating its consequence supports 75 or better. A historical name surviving a successful generalization proves little. When history is unavailable, judge current fit and mark the origin unknown. Suppress age, churn and distance from a fashionable architecture as reasons to rewrite.
