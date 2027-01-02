# docs-review

An Agent Skill that audits a repository's user-facing documentation across websites, packaged skills or SDK READMEs, public GitHub entry points, and repo-internal guides, then turns recurring failure classes into deterministic CI guard proposals.

## How it works

The skill runs a 4-stage pipeline designed for any software repository:

1. **Surface and guard discovery**: maps published site pages, build-time transforms, packaged/bundled docs, public repo entry points, and existing CI doc guards before spawning scouts.
2. **Disjoint parallel exploration**: fans out 5 to 7 read-only scouts on a fast, capable light model (such as Gemini Helium / Flash, Claude Haiku, GPT mini, or the equivalent capable light model in your harness), including a mandatory Code Ground-Truth Extractor scout alongside reader-journey doc slices.
3. **Adversarial verification and thematic ranking**: the lead (a capable daily-driver reasoning model) verifies every candidate finding directly against source files, code ground truth, and build-time transforms, drops false positives, clusters by failure class, and ranks P0/P1/P2 by user and trust impact.
4. **Deterministic guard graduation loop**: classifies every failure class into a deterministic CI guard candidate (preferring code-derived assertions over brittle string lists) or a periodic LLM review item.

## Install

```sh
npx skills add dsfaccini/davids-ai-toolset --skill docs-review
```

Or copy the `skills/docs-review` folder into the harness's skills directory:

| Harness | Skills directory |
| --- | --- |
| Claude Code | `~/.claude/skills/` |
| Codex | `~/.agents/skills/` |
| Antigravity | `~/.agents/skills/` |
| pi | `~/.agents/skills/` |
| opencode | `~/.agents/skills/` |

## Develop

```sh
bash skills/docs-review/SKILL.test.sh
```

The test checks the skill's YAML frontmatter, description length (< 1,024 chars) with load and skip triggers, body length (< 500 lines), 4-stage structure, capability-tier model phrasing without single-model lock-in, and absence of home paths, secrets, or security material. CI runs every `*.test.sh` in the repo.
