# Independent validation

Give the validator the filled brief below. Omit reviewer identities, votes, confidence scores and any proposed priority. Include the user's constraints. Give each claim a stable ID, source locations and the proposed decision.

```text
You are a staff engineer checking a proposed architecture decision for {target and root}.
The user cares about {goal and constraints}. Stay within {scope and exclusions}.
Evaluate each of these claims independently: {claims and evidence pointers}.

Read the relevant primary sources yourself. Trace the operative path. Look for a
counterexample, an existing mitigation, or a workload assumption that changes
the conclusion. Check units and sample selection. A costly design may be paying
for a requirement. A real problem may have a cheaper remedy. Test the factual
claim and the investment decision separately.

Return a JSON array, one object per ID, with id, status (confirmed, rejected or
unresolved), evidence (one concise source-backed reason), and decision (keep,
revise or withdraw the proposal, with a reason). If unresolved, name the missing
check. Lack of contrary evidence cannot confirm a claim. Stay read-only and do
not spawn agents or expand the review.
```

The lead checks every ID. Drop rejected claims, qualify unresolved ones and revisit proposals that depend on them. Confirmed facts do not by themselves justify the proposed investment. Inspect any material disagreement directly before deciding.
