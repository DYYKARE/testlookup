# Advisory run evidence pilot

AI-S24 compares stored execution evidence through `GET /api/v1/runs/compare/advisory`. The `right` parameter identifies the target, `left` identifies the baseline, and optional `suite_name` narrows the comparison. The endpoint checks normal project access to each run before reading test rows. Responses are scoped, private, and marked `no-store`. An omitted baseline produces `insufficient` after authorizing the target. A deleted run returns a generic missing-run response.

Ready and stable responses include the baseline, target, and matched counts. An eligible comparison requires compatible scope, explicitly complete ingestion, and agreement between the retained rows and the recorded run totals. The code accepts finalized, fully skipped reports as evidence even though the run summary shows `STOPPED`. The response reports `ready`, `no_signals`, or an `insufficient` reason. Each run is limited to 5,000 stored results, including comparisons narrowed to a suite. Each lifecycle read is also bounded at 5,000 records. A comparison returns at most 50 signals in deterministic order and reports the total.

Ready and stable responses include validated full commit SHAs when the runs record them. A whole-run comparison needs a shared named CI job and at least one shared suite to report missing suite results.

| Signal | Source | Reviewer check |
| --- | --- | --- |
| New skip | Exact test fingerprint in the same effective suite, with a target skip after a non-skip baseline | A pipeline can intentionally skip a test. |
| Missing test result | Baseline fingerprint without a target result in its effective suite | A test rename, suite move, shard change, or test selector can explain an absence. |
| Missing suite results | Baseline suite missing from the target | The signal counts the omitted cases and links to a representative baseline execution. Verify intended suite coverage. |
| Passed after a retry | Target pass, a positive producer retry count, and the producer's per-run flaky flag | Some parsers retain varying outcomes without retaining their exact sequence. This signal is available only when the producer retained retry metadata. |
| Quarantine approved | Project-scoped approval timestamp and quarantine request ID | The timestamp records the approval action. CI enforcement depends on the consumer. |
| Quarantine released | Explicit release audit record joined to a project-scoped quarantine request | Automatic transitions and audit gaps may be absent. |
| Confirmed inventory retirement | Project-scoped catalog retirement audit record for an omitted fingerprint | This shows an explicit retirement confirmation in the interval. A later canonical restore leaves the historical event intact. The comparison still reports the observed missing result or suite. |

Quarantine and retirement events use the interval after the baseline finished through the target finish time. Run or audit data removed under retention may reduce the evidence available. Project data stays within its own scope even when another project has the same fingerprints.

AI-S25 uses a human review and copy flow. The panel shows recorded statuses, event time, retry count and affected cases when available, links to contributing run results, and offers a source-specific review check. The reviewer assigns a disposition for a single signal, previews a brief, and explicitly copies it. The app refreshes permission and checks that the brief still matches the reviewed evidence before copying. The brief carries the disposition, application identifiers, available full commit SHAs, and fixed text based on typed observations. Suite names, environment labels, branch names, user notes, logs, and stack traces stay outside the clipboard brief.

The labelled unit fixtures exercise all seven signal distinctions and incompatible data. Browser coverage exercises opening signals, previewing and copying evidence, and insufficient comparisons. Production precision and false-positive rates still require a labelled set of representative run pairs and actual reviewer responses. Record a reviewed disposition per signal, count reviewed and unreviewed signals separately, and calculate confirmed actionable signals divided by all adjudicated signals in each category. Inspect false positives by source before selecting any rollout threshold.
