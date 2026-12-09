# local-visibility-prospecting

A portable agent skill (Agent Skills format: works in Claude Code, Codex, pi and similar) that finds well-reviewed local businesses that **don't** show up when people nearby search Google Maps, finds the owner's contact on the business's own website, verifies it, and writes a 4-step cold email sequence whose opening line is built from that business's own measured searches. Each lead also gets a checkable rank map.

```
source (Maps, per metro) -> rank (6 neighbourhood searches) -> contacts (own website) -> verify -> emails + maps -> STOP: a human reviews and sends
```

## Design rules

- **Every fact in an email is measured, never invented.** A name only counts if it is literally on the business's page.
- **Nothing is sent.** The pipeline stops at drafts and a review step.
- **Vertical-agnostic.** Med spas first; dentists, clinics and trades via a JSON config in `verticals/`.
- **Python standard library only.** Nothing to install.

## Layout

| Path | What |
|---|---|
| `SKILL.md` | The skill: when to use it, what to ask the human, how to run it |
| `scripts/lvp.py` | The pipeline (init, source, rank, contacts, verify, write) |
| `scripts/test_lvp.py` | Unit tests (`python3 -m unittest discover -s scripts`) |
| `verticals/` | Per-vertical search words and thresholds, with a template |
| `references/decisions.md`, `lessons.md` | Decided defaults and what was learned on live runs |

## Install

```bash
git clone https://github.com/Andexdguy08/local-visibility-agent-skill ~/.agents/skills/local-visibility-prospecting
```

Then follow `SKILL.md`.

## License

MIT. See [LICENSE](LICENSE). Built by Anderson Ntuk.
