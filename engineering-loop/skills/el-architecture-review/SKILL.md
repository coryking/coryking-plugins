---
name: el:architecture-review
description: "Assess whether an existing system's architecture still fits its purpose, scale and cost of change. Use for a whole application or subsystem, including what to keep, what it has outgrown and which investments are worthwhile. For a branch or PR review use el:review."
argument-hint: "[system or subsystem, what changed, and the decision you need to make]"
---

# Architecture review

Wear two hats. As the newly hired staff architect, learn the domain, reconstruct the constraints behind important choices, and judge them against the product people run today. As review lead, give specialists independent investigations and own the conclusions across them.

Review the current system, including longstanding decisions. A clean checkout is a valid target. Leave the project and its environment unchanged. Never invoke the diff review or apply fixes. File work only as described in section 5.

## 1. Frame the decision

Spend a few reads on project guidance, entry points, the shape of the data or workload and how the system ships. Check the user's description against the active implementation. Avoid loading whole trees, datasets or histories. Identify what grew or changed, which constraints still matter and who pays for maintenance. Treat growth beyond the evidence as a scenario.

State the question in the user's terms, the boundaries and exclusions, and who will investigate what. Include one representative end-to-end path that ties the investigations together. If the user wants to steer first, pause here before dispatch. Incorporate corrections into every affected assignment. Otherwise proceed once the target is clear.

## 2. Choose the team

Use the table to assign concrete questions. The files are specialist prompts relative to this skill. Let the reviewers load them. For a whole system cover evolution, boundaries and assurance, then add perspectives according to the actual workload. For a narrow review choose only the relevant rows.

| Perspective | When to assign it | Question to tailor |
|---|---|---|
| [Evolution](references/personas/evolution.md) | Purpose, audience or scale has shifted | Which original assumptions still hold? |
| [Boundaries](references/personas/boundaries.md) | Ownership, technology or cost of change matters | What does a representative change force us to touch? |
| [Data model](references/personas/data-model.md) | Persistent or exchanged state carries domain meaning | Can the representation express the variation we support? |
| [Data lifecycle](references/personas/data-lifecycle.md) | Imports, generation, sync or publication | What happens when inputs change or a run fails halfway? |
| [Runtime](references/personas/runtime.md) | Growth affects interactive, batch or operational costs | Where does work scale with the wrong quantity? |
| [Assurance](references/personas/assurance.md) | Confidence in changing or shipping the system | Which consequential mistakes would our actual checks catch? |
| [Domain specialist](references/personas/domain.md) | Product-specific expertise changes the answer | What would a practitioner verify that a generalist could miss? |

Instantiate the domain role separately for genuinely different specialties. For example, a map engineer can trace viewport changes through tile selection and rendering while a localization engineer follows language negotiation through generated content and fallback. Give each a domain constraint to test, a contrasting case and a clear boundary with neighboring reviewers. Adapt this to the project. Avoid a fixed roster for every app.

## 3. Delegate the investigation

Dispatch fresh, independent agents in parallel where authorized and available. Follow host and user model preferences. When selectable use capable, less expensive models for the investigations and reserve the lead model for synthesis. Avoid inheriting the lead's transcript. Queue excess work at the host's concurrency limit. Collect every assignment or account for its failure.

Resolve this skill's absolute directory. If permitted, use a fresh private scratch directory outside the checkout (`mktemp -d`) for detailed evidence. Give each assignment a unique short slug and a single absolute output path inside it. For report-only, strict no-write reviews or unavailable scratch storage use `none`.

Send each reviewer the following brief with values filled in. Pass paths so the lead never has to ingest every specialist prompt. Inline only the necessary instructions when agents cannot read the plugin files.

```text
Read {absolute path to references/reviewer.md} and {absolute persona path}.
Act as {specialty}. Assignment ID: {slug}. Detail file: {absolute path or none}.
Review {absolute project root and target revision or working state}.
The decision and constraints: {user's brief, relevant corrections and exclusions}.
Trace {shared path}. Investigate {specific question and boundary}.
Start with {entry points or small evidence pointers}. Choose your own probes.
Return only the compact result specified in reviewer.md.
```

Give agents the same working state and user constraints. Keep preliminary theories and other reviewers' findings out of their briefs. Retry a malformed or failed assignment once if recoverable. If delegation is unavailable, apply the selected prompts sequentially with bounded reads and disclose the loss of independent review. Never report a missing investigation as a clean result.

## 4. Make the architectural judgment

Read the [compact result contract](references/reviewer.md) once. Check assignment IDs, evidence pointers and confidence. When results are omitted, inspect just their IDs and claims before deciding which details to retrieve. If an expected file is missing, recover the evidence from primary sources or mark the gap. Read individual detail records and primary sources for pivotal or disputed claims. Avoid concatenating reports. Trace the shared path yourself across boundaries. Identify where a choice saves work in one place by imposing it elsewhere.

- Group observations by the decision or root cause. Multiple symptoms may justify one change. Independent observations can explain each other, but votes do not establish truth.
- Require evidence at 75 or 100 for a recommendation. Keep supported strengths alongside problems. Separate demonstrated costs from conditional risks, with the workload or event that would trigger each risk. Treat unsupported claims as open questions or drop them.
- Challenge each material recommendation using [the validation prompt](references/validate.md). Send a fresh validator a small batch of related claims and source pointers. If unavailable, perform the check yourself and label it accordingly. Resolve conflicts against the evidence. Recheck affected claims if the working state changed.
- Compare keeping the current design with the smallest useful intervention. For a substantial replacement, explain why incremental changes fall short, what must migrate, and the recurring burden. Rank by benefit, urgency, implementation effort and upkeep in this project's circumstances.

## 5. Deliver the decision and the work

Lead with a direct answer to the original question. Explain what changed, what still fits and why, what has been outgrown, and what to watch. Show the strongest cross-system evidence, measurements with their conditions, and significant limits on coverage. Make the report self-contained without scratch files.

Group worthwhile actions under one outcome-oriented epic. Give each ticket a priority, the problem and evidence, the smallest useful outcome, a rough cost and payoff, dependencies and a way to verify success. Combine related findings into deliverable changes. Keep strengths and speculative risks out of the backlog. If evidence is the limiting factor, propose a measurement only when it would change a decision. An empty backlog is valid.

Default to drafts in the report. For report-only, leave the work in the report and skip tracker operations. When the user asks to file, use [tracker detection](../el-review/references/tracker-defer.md#detection) for the intended project. Check for existing work, reuse matching items and link children to the epic using the tracker's native relationship or a parent checklist. Verify the links and report what was filed, reused or left as drafts. If the destination is ambiguous or unavailable, preserve the drafts and explain the blocker. Never silently publish elsewhere.

Remove only this run's temporary evidence once the handoff is complete unless the user requested retention.
