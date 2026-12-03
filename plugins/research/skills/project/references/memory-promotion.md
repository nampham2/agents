# Promote, compact and retire lessons

Read this when closing a project that promotes, compacts or retires a lesson topic. Reviewing and
staging lessons are in [memory-operations.md](memory-operations.md).

Prefer existing topics:

```sh
research-project promote-memory <slug> --workspace-root <root> --body-file <lesson.md> \
  --source <project-id> [--keywords "term, term"]
```

A new topic needs `--create`, `--description`, `--kind preference|environment|method`
and `--scope`. Without `--create`, unknown slugs return nearest topics. Promotion appends an
incident and rebuilds indexes under locks; heed the 85% headroom warning.
A supplied description over 120 bytes is refused; a stored one on an active topic only warns.

Promotion never updates the rule. When supported evidence corrects it, or compaction is due:

```sh
research-project read-memory <slug> --workspace-root <root> --full
research-project compact-memory <slug> --workspace-root <root> --rule-file <rule.md> \
  --expected-sha256 <token> --keywords "<incident vocabulary>"
```

Keep rules under 2 KB and retain distinctive incident keywords.
`retire-memory <slug> [--superseded-by <slug>]` preserves history; `--reactivate` reverses it.
Load [memory-architecture.md](memory-architecture.md) only for format/migration/validation repairs.
