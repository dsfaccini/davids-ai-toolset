---
name: docs-review
description: Audit a repository's user-facing documentation, site pages, packaged skills, CLI or SDK references, and repo guides through a 4-stage pipeline with parallel light-model exploration, adversarial lead verification, and CI guard graduation. Load when asked to review, audit, or quality-check project documentation, before a release or launch, or after major code or doc changes that can cause code-vs-docs drift. Skip when editing a single doc page on request, fixing one broken link, or drafting standalone marketing or social copy.
---

# Docs review

## Outcome

Produce a verified, impact-ranked documentation audit of a software repository and a concrete backlog of deterministic CI checks that keep the discovered failure classes from recurring.

Done means:
- The report exists at `docs/reviews/docs-review-<YYYY-MM-DD>.md`, or at the review path the repository instructions or caller specify when `docs/` is a published site tree.
- Every finding in the report is verified by the lead directly against the source file, code ground truth, and build-time transforms.
- Every failure class in the report is classified as either a deterministic CI guard candidate or a periodic LLM review item.

## Constraints

- Run the lead role (surface discovery, adversarial verification, ranking, and guard graduation) on a capable daily-driver reasoning model (the session's standard reasoning model).
- Run every parallel read-only exploration scout on a fast, capable light model (such as Gemini Helium / Flash, Claude Haiku, GPT mini, or the equivalent capable light model available in your harness).
- Never publish an unverified scout finding. Fast light models achieve high recall but routinely shift line numbers, miss build-time transforms, or misread one side of a code invariant.
- Keep exploration scouts read-only and disjoint so every documentation surface is read in full without overflowing context.
- Report only findings with concrete user, operator, or trust impact. Drop pure stylistic nits.
- Ask the user through your harness's structured question tool only when the repository checkout is missing or the report destination is ambiguous.

## Stage 1: Surface and guard discovery

Complete Stage 1 as the lead before spawning any scout.

1. Map every publication surface by inspecting site build configs (`astro.config.*`, `docusaurus.config.*`, `mkdocs.yml`, `next.config.*`, custom doc-sync scripts) and packaging scripts:
   - Published website pages and their build-time transforms (marker stripping, conditional blocks, template substitution, link rewriting, generated `llms.txt`, and redirect rules).
   - Packaged and bundled docs shipped outside the website: agent skill bundles, CLI or SDK READMEs, package registry descriptions, manpages, and shipped template docs. Treat packaged docs as a primary target because site-only link checkers miss them.
   - Public repository entry points: `README.md`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, and glossaries.
   - Repository-internal design, architecture, or status docs visible to evaluators browsing the repository.
2. Read existing CI documentation checks, link checkers, and doc linters first so scouts hunt for failure modes that bypass current automation.
3. Record intentional constraints (legal boundaries, deliberate preview or waitlist copy, frozen historical logs such as decision archives or changelogs) so scouts suppress known non-bugs.
4. Run one baseline grep for high-signal bleed markers: `TODO`, `TBD`, `unverified`, `Not checked`, bare issue or PR references, internal or pre-rename names, and absolute local paths. Pass `--hidden --no-ignore` to `rg` when auditing a snapshot inside a hidden directory.
5. Write the surface map, build-transform notes, existing CI guard summary, intentional constraints, and baseline grep hits into a scratch inventory file for the scouts.

## Stage 2: Disjoint parallel exploration

Spawn 5 to 7 read-only scouts in parallel through your harness's subagent tool on a fast, capable light model. Each scout starts with a fresh context and needs the repository path, its exact assigned file list, the scratch inventory, and the return contract below.

### Mandatory scout: Code Ground-Truth Extractor

Always run one dedicated Code Ground-Truth Extractor scout alongside the documentation scouts so doc claims are checked against code facts rather than prose alone. Give the extractor scout one job: extract verifiable facts directly from source code with no prose critique.

Require the extractor scout to return a cited inventory (exact file path and symbol or line) of:
- CLI commands, subcommands, required flags, optional flags, and default values.
- Environment variables, default ports, config file paths, and supported platforms.
- Request, config, or policy schema fields, enums, and validation limits.
- Publicly documented counts (supported providers, rules, checks, templates, or models).
- Error codes, exit codes, and current release metadata.

### Documentation scouts

Partition all mapped documentation surfaces into 4 to 6 disjoint slices grouped by reader journey rather than alphabetically:
- Entry points, onboarding, glossary, and changelog.
- Task guides, integration guides, and tutorials.
- Installation, deployment, and operations docs.
- Packaged skills, CLI references, and SDK or package READMEs.
- Marketing, pricing, examples, `llms.txt`, redirects, and legal pages.
- Security docs, threat models, published design docs, and repo-internal architecture or status docs.

Merge or split slices to match the repository's actual layout so every mapped file belongs to one slice and no slice overflows a single read pass.

### Scout brief contract

Give every documentation scout these instructions:
- Inspect every assigned file against the six audit lenses below.
- Return every defect in scope with: exact relative file path, heading or line reference, verbatim quote, concrete reader failure mode, confidence (`high`, `medium`, or `low`), and brief fix direction.
- Return an empty list when a slice has no real user-impacting defects.
- Skip pure stylistic preferences with zero user or trust impact.

### Six audit lenses

1. Copy-paste and code-vs-docs accuracy: broken commands, missing required flags, wrong schema keys, stale counts, invalid paths, or outdated defaults.
2. Security and behavior contradictions: conflicting guarantees between two pages or between docs and source code.
3. Internal engineering, agent-process, and epistemic bleed: QA diaries, `Not checked` or `TODO` markers, bare issue or PR references, internal decision IDs, internal phase or milestone labels, pre-rename names, personal paths, or internal harness notes on public surfaces.
4. Onboarding flow and dead ends: missing prerequisites, unclear branching between install paths, broken relative links, or redirects landing on the wrong page.
5. Cross-surface consistency: conflicting claims across the repository README, website, `llms.txt`, packaged skills or SDK READMEs, and legal pages.
6. Polish and readability: walls of caveats, broken tables or numbering, and jargon introduced before user value.

## Stage 3: Adversarial verification and thematic ranking

Run Stage 3 as the lead on a capable reasoning model once all scouts return.

1. Verify every candidate finding before admitting it to the report:
   - Re-read the exact quoted lines directly in the repository file.
   - Check factual claims against the Code Ground-Truth Extractor inventory or directly against source code.
   - Check whether build-time transforms change what renders on the published site versus the repository or packaged bundles. A marker stripped during site build is not a website leak, though the marker remains a finding when exposed on GitHub or in a shipped bundle.
   - Drop every false positive, duplicate, intentional-constraint hit, and zero-impact nit. Record notable dropped claims in a short verification log so future reviews do not re-investigate them.
2. Cluster verified findings by failure class or theme rather than file order.
3. Rank every finding by user and trust impact:
   - P0: broken commands, flags, or schemas; security or behavior contradictions; internal or epistemic leaks on live public surfaces; redirects to the wrong destination.
   - P1: cross-surface count or feature drift; onboarding dead ends; missing docs for major shipped features; stale public architecture docs.
   - P2: readability, table density, scannability, and minor formatting or accessibility polish.

## Stage 4: Deterministic guard graduation loop

Every documentation review must leave the repository harder to regress.

1. Classify every failure class discovered in Stage 3 into one of two buckets:
   - Deterministic CI guard: repeatable factual, structural, link, schema, bleed, redirect, or cross-surface regressions that code can check without judgment.
   - Periodic LLM review: narrative coherence, onboarding step ordering, subtle cross-document security semantics, tone, and table scannability.
2. For each CI guard candidate, specify:
   - The target script or CI job where the check belongs.
   - The exact file globs covered, explicitly including packaged bundles, skills, and site data modules alongside `docs/`.
   - The exact check mechanism. Prefer code-derived generation or assertions (parsing documented CLI commands through the real parser, validating example configs against the real schema, deriving counts from source files) over brittle hand-maintained string lists.
3. Order the guard backlog by leverage so the highest-impact checks can be implemented first.

## Report format

Write the final report to `docs/reviews/docs-review-<YYYY-MM-DD>.md` (or the repository-specified review path) with these sections in order:

1. Scope and surfaces: publication surfaces audited, build-time transforms accounted for, existing CI guards reviewed, and intentional constraints.
2. Executive summary: top themes, severity counts, and highest-leverage fixes.
3. Verified findings by failure class: grouped by theme, ordered P0 then P1 then P2. Include for each finding: severity, surface, exact file path and heading, verified evidence, reader failure mode, and fix direction.
4. Verification log: notable scout false positives dropped with the code or build-transform proof that disproved each one.
5. Guard graduation backlog:
   - Deterministic CI guard candidates table (id, failure class, target script, covered files, code-derived assertion or pattern).
   - Periodic LLM review checklist (failure classes that remain manual review targets).
