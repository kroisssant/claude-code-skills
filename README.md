# Claude Code skills

Skills for [Claude Code](https://claude.com/claude-code).

| Skill | What it does |
|---|---|
| [literature-search](literature-search/SKILL.md) | Finds research papers by starting from existing reviews and following citations both ways, has agents read the free ones, and saves a graph you can open in a browser |

## Install

Copy a skill's folder into `~/.claude/skills/`, or link to it so updates arrive with `git pull`:

```bash
git clone https://github.com/kroisssant/claude-code-skills
mkdir -p ~/.claude/skills
ln -s "$PWD/claude-code-skills/literature-search" ~/.claude/skills/literature-search
```

Start a new Claude Code session, then ask for papers on a topic or type `/literature-search`.

**Codex, Antigravity and other agents:** copy the folder into your project and add this line to its `AGENTS.md`: "To find research papers, read `<folder>/SKILL.md` and follow it." The skill says which models to use in place of the Claude ones.

## literature-search

- **Needs** Python 3.9 or newer. `pdftotext` is optional and helps with some PDFs. No accounts or keys.
- **Uses** Semantic Scholar, Europe PMC, Crossref, OpenCitations, PubMed Central and arXiv. Your search words are sent to them. Your research question isn't.
- **Saves** `report.md`, `graph.html`, `papers.csv`, `graph.graphml` (for Gephi) and the free PDFs.
- **Runs several agents**, so a search uses noticeably more of your plan than a normal question.
- It is a broad search, not a formal systematic review. Read the papers before you cite them.

## Licence

[GPL-3.0](LICENSE)
