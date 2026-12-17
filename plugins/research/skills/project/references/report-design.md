# Requested reports

Reports are optional deliverables. Default to Markdown; add HTML only when requested.
Use `artifacts/report.md` and/or `artifacts/report.html` for the built-in checks. Plain deliverables
elsewhere can use the user's format and normal task verification. Read
[report-html.md](report-html.md) only for HTML.

Write for the reader's question: outcome, relevant findings, evidence, limitations, and next steps.
Cite existing evidence rather than repeating logs or introducing unmeasured claims. A cancelled
project states its cancellation and unfinished work. Multiple requested formats must agree.

The concise built-in profile uses five written sections (`##` in Markdown, `<h2>` in HTML):

```text
## Summary
## What was done
## Findings and evidence
## Limitations and what was not proven
## Open work
```

Reworded headings such as Abstract, Method, Results, Caveats, and Next steps are accepted.
A short paragraph per section can suffice. Detailed task tables, graphs and charts are optional.

Record the selected format's check:

```sh
research-project record-evidence <project-dir> --step report -- \
  research-validate <project-dir> --report-format markdown --report-profile concise
```

Use the resolved validator launcher and absolute paths. `--task` and `--step` are mutually
exclusive; `report` is the only closure-step name. Use `html` or `both` when requested. HTML also
checks tag balance, resource loading, colour tokens, themes and chart accessibility. Structural
checks cannot establish truth, visual quality, or whether the evidence supports the claims.

## Optional execution accounting

Use this only for a requested account of task execution or legacy strict report checks.
Add a written `### Task graph` subsection under `## What was done` (`<h3>` under `<h2>` in HTML).
The validator accepts equivalent graph headings and deeper subsection levels.

Use `research-project show-graph <project-dir>` as the source. Include one row per task with
ID/name, dependency level, dependencies, status, effect, authorization, recorded evidence pass/fail
counts, and measured span or `unmeasured`. Explain consequential dependencies and execution changes.
Label the revision or snapshot time; a report task may still be RUNNING at that snapshot.

Spans cover first-to-last recorded verification timestamps, not total task duration. Unmeasured
work is not zero-duration work. Multiple report formats must agree. Charts are optional; HTML
guidance is in [report-html.md](report-html.md).

Validate with `--report-format markdown|html|both --report-profile execution`. Omitting the profile
retains the legacy strict checks; bare `--report` still requires both formats and the task-graph
subsection. Normal closure warns about unreadable or incomplete report sections, but does not
require optional graphs or missing counterparts.
