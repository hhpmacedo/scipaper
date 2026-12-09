# Technical Decisions Log

This document tracks key technical decisions and their rationale. Each decision includes context, options considered, and the chosen approach.

---

## Resolved Decisions

### DEC-000: Project Scope for Phase 1

**Status:** RESOLVED
**Date:** 2025-03-04

**Decision:**
Phase 1 is email-only newsletter with web archive. No social, no video, no API.

**Rationale:**

- Email is the core value proposition
- Web archive is trivial to add (static files)
- Other formats can be added once core pipeline is solid

---

### DEC-001: LLM Model Selection

**Status:** RESOLVED
**Date:** 2026-03-05

**Decision:** Claude Sonnet for all pipeline stages (scoring, generation, verification, style checking). Optimize per-stage model selection later once baseline quality is established.

**Rationale:** Quality is critical for launch. Using a single model reduces complexity and keeps behavior consistent across stages. Cost (~$10-20/week) is acceptable at current scale.

---

### DEC-002: PDF Parsing Strategy

**Status:** RESOLVED
**Date:** 2026-03-05

**Decision:** Fallback chain: PyMuPDF (primary) → GROBID (fallback) → LLM extraction (last resort).

**Rationale:** PyMuPDF handles most papers with no external dependencies. GROBID provides academic-specific structured output for complex papers. LLM extraction is the safety net for critical papers that both fail on.

---

### DEC-003: Email Provider Selection

**Status:** RESOLVED
**Date:** 2026-03-05

**Decision:** Buttondown as the email/newsletter provider.

**Rationale:** Newsletter-focused platform that includes subscriber management, landing page, and web archive out of the box. Reduces scope of publishing and launch phases. $9/mo is acceptable. Can migrate to a custom solution later if needed.

---

### DEC-004: Verification Failure Handling

**Status:** RESOLVED
**Date:** 2026-03-05

**Decision:**

1. Curate 8-10 papers (not 5) to provide a buffer for verification failures
2. If <3 papers pass verification, publish what passes as a "Quick Takes" edition
3. If 0 papers pass, alert human and delay 24 hours for manual review
4. Track failure rates weekly; if >20% fail, investigate pipeline issues

**Rationale:** Over-curating provides a natural buffer without requiring human intervention in the common case. The Quick Takes fallback ensures something ships every week. Human escalation is reserved for the rare total-failure scenario.

---

### DEC-005: Email Content Strategy

**Status:** RESOLVED
**Date:** 2026-03-05

**Decision:** Hybrid approach — lead piece in full, secondary pieces as preview (hook + first paragraph) with "Read more" link to web archive. Quick Takes remain as-is (already short).

**Rationale:** Full-content emails risk Gmail clipping (~102KB limit) and are 3,000-6,000 words. Hybrid gives immediate value (lead piece rewards the open), drives traffic to the web archive (SEO, analytics, future monetization), and keeps the email digestible. Matches patterns used by successful newsletters.

---

### DEC-006: Dual-Depth Article Architecture (Style Constitution v1.1)

**Status:** RESOLVED
**Date:** 2026-03-07

**Decision:** Upgrade the article format, writing prompt, scoring, and QA pipeline to serve both builders and executives without creating separate content versions.

**Changes implemented:**

1. **Article structure:** Added Signal Block (2-3 sentence executive off-ramp between hook and body). Added Issue Summary at top of each edition (one line per piece from signal_block). Updated hook rule: capability/finding only, never a method description.

2. **Writing prompt (GENERATION_SYSTEM_PROMPT):** Rewrote with hard rules: require specific performance number in Results; enforce audience ceiling (no transformer/attention internals without analogy-first explanation); ground every abstraction within two sentences; cap at 1000 words with section budgets; dual-frame every limitation (technical + production timeline). Added voice rules and anti-patterns from Issue #1.

3. **Paper scoring (NARRATIVE_POTENTIAL_PROMPT):** Replaced 5-criterion rubric with 4-criterion rubric weighted by impact: surprise factor (30%), concreteness (25%), practitioner relevance (25%), results reportability (20%). Papers with vague results sections now penalized.

4. **Style checker (verify/style.py):** Added `check_hook_form` (rejects method-description hooks), `check_numbers_in_results` (requires specific metric in Results), `check_signal_block` (requires signal block). Lowered word cap from 1200 to 1000.

5. **Quick Takes (edition.py):** Upgraded from abstract-first-sentence fallback to LLM-generated one-liners using Haiku. Prompt requires specific finding, not topic description.

6. **Style Constitution:** Bumped to v1.1.0. Added Signal Block spec, hook rule, numbers rule, dual-frame limitations rule, audience ceiling, voice rules + anti-patterns, updated section budgets, upgraded checklist to 12 items.

**Rationale:** Issue #1 evaluation revealed consistent quality gaps: hooks that describe methods rather than findings, Results sections without numbers, jargon above the audience ceiling, abstractions not grounded, Quick Takes that describe topics rather than findings. These are systemic — they trace back to implicit standards in the original prompt. Making them explicit and machine-checkable ensures they hold across issues without human review.

The dual-depth architecture (builder path + executive path through the same article) requires no separate content — just a Signal Block and a restructured hook. The cost is ~60 additional words per article.

---

### DEC-011: Style Constitution v1.2.0 — de-templatize editorial voice

**Status:** RESOLVED
**Priority:** HIGH
**Owner:** Hugo

**Context:**
Reader-lens review of #16–#18 found the prose had become formulaic: a
mandated production-timeline produced a reflexive "1–2 years out" clause on
nearly every limitation; a mandated maturity sentence made every "Why It
Matters" open with "lab proof-of-concept"; the hook was repeated verbatim as
the article's opening paragraph; headline numbers were restated 3–4 times; and
implications addressed only niche-infra builders rather than the actual reader.

**Decision:**
Amend the Style Constitution to v1.2.0: production-timeline and maturity-spectrum
sentences become optional (allowed only when grounded), add a "state each number
once" rule, forbid repeating the hook in the body, require dual-layer
(builder + decision-maker) "Why It Matters", and add a per-edition length budget.

**Rationale:**
These tics all trace to *mandatory* prompt instructions, not to any editorial
need. Making them optional and machine-checkable removes the sameness without a
human review step. Part of the Phase 1 editorial-quality work (see
docs/plans/2026-07-15-editorial-improvement-plan.md).

---

### DEC-012: Inbox copy, Quick Take headlines, hook vs key result, figure policy

**Status:** RESOLVED
**Date:** 2026-12-09
**Priority:** MEDIUM
**Owner:** Hugo

**Context:**
Review of W50 (Signal #25). The subject was the lead hook cut at 50 characters
("...tested exploited a..."), and no inbox preview line was set. Quick Takes are
one long sentence each. The hook and the structured-abstract "Key result" often
state the same number back to back. Only the lead piece has a figure, so pieces
look uneven.

**Options:**

| # | Change | Where | Cost |
|---|--------|-------|------|
| 1 | Machine-written subject + preview line, one call at assembly, length-checked, deterministic fallback | `generate/edition.py` (new `INBOX_COPY_PROMPT`) | 1 small Sonnet call per edition |
| 2 | Quick Take returns `headline` (5 to 8 words) + `one_liner`; renderers show the headline in bold | `QUICK_TAKE_PROMPT`, `QuickTake`, renderers | none |
| 3 | Hook leads with the surprise; Key result must add context the hook lacks (baseline, scope, or caveat) and may not repeat the hook's headline number | `GENERATION_SYSTEM_PROMPT`, Style Constitution | none |
| 4a | Figures for every piece (feature tier picks one too) | generation prompt, web renderer | more tokens, larger page |
| 4b | Figure for the lead only, and say so in the layout (current behaviour, made intentional) | none | none |

**Recommendation:**
Ship 1 now (done, it does not touch the Style Constitution or the generation prompt).
Approve 2 and 3. Choose 4b unless figures prove to help comprehension.

**Decision:**
Approved by Hugo on 2026-12-09: 1, 2, 3 and 4b.
- 1: shipped in pipeline v5.3.
- 2: Quick Takes return a 5 to 8 word `headline`, shown in bold above the sentence (pipeline v5.4).
- 3: Style Constitution v1.3.0 ("lead with the surprise", Key result rule); generation prompt updated; style check warns when the Key result repeats the hook's numbers (pipeline v5.4).
- 4b: figures stay lead-only, by design. No code change.

**Rationale:**
The subject and preview line decide whether the email gets opened, so they get a
dedicated, checked line of copy instead of a truncated field. Parts 2 and 3 change
the writing prompt and the Style Constitution, which this log requires to be decided
before implementation.

---

## Decision Template

```markdown
### DEC-XXX: [Title]

**Status:** OPEN | RESOLVED | DEPRECATED
**Priority:** HIGH | MEDIUM | LOW
**Owner:** [Name or TBD]

**Context:**
[Why this decision needs to be made]

**Options:**
[Table of options considered]

**Recommendation:**
[What we think we should do]

**Decision:**
[Final decision, once made]

**Rationale:**
[Why we chose this option]
```
