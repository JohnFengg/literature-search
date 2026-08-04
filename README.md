# literature-search

Academic literature pipeline: search open databases (OpenAlex, Crossref,
Semantic Scholar, Europe PMC), filter/verify, classify open-access vs
paywalled, then download PDFs in stepped tiers T1–T6.

- **SKILL.md** — quick-start, tier table, hard rules, example triggers.
- **REFERENCE.md** — publisher quirks, WebBridge patterns, rate-limit policy,
  queue recipes, failure taxonomy, production evidence.
- **scripts/** — the tools referenced by SKILL.md.

## Quick start

```bash
S=./scripts
python3 $S/literature_search.py \
  --query "proton conducting BaZrO3 electrolyte" --years 2015-2025 \
  --limit 50 --mailto you@example.com \
  --out-dir ./literature --pdf-dir ./pdfs
```

See `SKILL.md` for the full workflow.
