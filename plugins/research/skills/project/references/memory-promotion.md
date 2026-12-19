# Promote, compact and retire lessons

Read this when closing a project that promotes, compacts or retires topics. Reviewing and
staging are in [memory-operations.md](memory-operations.md).

Prefer existing topics:

```sh
research-project promote-memory <slug> --workspace-root <root> --body-file <lesson.md> \
  --source <project-id> [--keywords "term, term"]
```

A new topic needs `--create`, `--description`, `--kind preference|environment|method`, `--scope`.
Without `--create`, unknown slugs return nearest topics. Promotion appends an incident, merges
sources and rebuilds indexes under locks; heed the 85% headroom warning. A description over 120
bytes is refused; `--description` replaces the stored pointer.

Promotion never updates the rule. When evidence corrects it or compaction is due, read the topic
with `--full` and run `compact-memory <slug> --rule-file <rule.md> --expected-sha256 <token>
--keywords "<incident vocabulary>"`. Keep rules under 2 KB with distinctive keywords.

`retire-memory <slug> [--superseded-by <slug>]` preserves history; `--reactivate` reverses.
`--dry-run` prints the plan and the TTL (`ttl_projects`, `ttl_due` at five) and writes nothing.
Load [memory-architecture.md](memory-architecture.md) only for format/migration/validation repairs.
