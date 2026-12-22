# Contributing

Todo List Sync is intentionally conservative because synchronization errors can delete or resurrect user data.

## Branch policy

Do not develop directly on `main`.

1. Create a focused feature/fix branch.
2. Make the smallest coherent change.
3. Add or update tests for the affected behavior.
4. Open a pull request into `main`.
5. Merge only after validation checks pass.

## Required checks

Before merging:

```bash
python -m compileall custom_components/todo_list_sync tests
ruff check .
ruff format --check .
pytest --tb=short
```

GitHub also runs HACS and Hassfest validation.
The tests matrix covers Core 2026.8.3 (minimum), 2026.12.2 and 2026.12.3.
Automated provider simulations and actual owner-performed Alexa validation
are recorded separately in [TEST_PLAN.md](docs/TEST_PLAN.md).

## Synchronization safety rules

Changes must preserve these invariants:

- Never advance the persistent shadow until both sides confirm convergence.
- Initial synchronization must remain non-destructive for active items.
- Temporary provider failures must not become synchronization truth.
- Provider-specific optimizations must fail safely for generic `todo.*` entities.
- Diagnostics must not expose item summaries, raw provider payloads, credentials or tokens.
- Automatic retries must remain bounded.

## Versioning

When publishing a release, keep these values synchronized:

- `custom_components/todo_list_sync/manifest.json` → `version`
- `custom_components/todo_list_sync/const.py` → `VERSION`
- Release tag and notes, changelog, and `tests/test_version_consistency.py`.

CI contains a regression test that fails when the two values differ.

For 0.1.11, the approved functional SHA is
`172e6155852e4507475c069090a508aa1281be2f`. The approved promotion is
limited to versioning, documentation and release validation metadata.
Further provider or storage changes require their own confirmed issue.
