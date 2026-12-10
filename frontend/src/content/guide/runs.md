# Runs and run detail

A **run** is one execution of a suite: a CI job, a local `pytest`, a TestNG session. Every other page is built from runs, so this is where most investigations start. This page covers the run list, one run's page, a single test result, comparing two runs, and bisecting a regression.

## The run list

**Runs** in the sidebar opens `/runs`, titled **Test Runs**. Its tabs are **History** (this page), **Live** (runs streaming right now, see [Watching runs live](/docs/live)) and **Compare**.

**Filters.** The window picker (24h to 90d), a status filter (**All statuses**, **Failed**, **Passed**, **In progress**), a suite filter, a **search** box (a build number, branch or CI job, or the start of a commit hash), a **Branch** select (with one project selected) and a **Verdict** select (**Any verdict**, **Go**, **Conditional**, **No-Go**, **No verdict**). The status, search, branch and verdict are kept in the address (`/runs?status=failed&q=239&branch=main&verdict=NO_GO`), so a reload or a shared link restores them, and old `/intelligence?branch=main` links open the filtered list. When nothing matches, the table says **No runs match these filters.** with **Clear filters**.

**The status banner** sums up the window: **Pipeline broken**, **Mixed**, **Pipeline healthy** or **Pending** (**Pipeline broken** needs at least three finished builds in the window; one or two failed builds read **Mixed**, as in `1 build, with failures`), with the **Last green** run, the **Red streak** (how many runs in a row have failed) and the **Avg pass rate**. When the window holds a failing run, the banner offers **Bisect from last green** (**Bisect the latest failure** when the window has no green run; see [Bisect from last green](#bisect-from-last-green)).

**The table** shows 25 runs per page, newest first (by when TestLookup received each run):

| Column | Shows |
|---|---|
| **Build** | The build label your reporter sent (`main-1865`; a label that is only a number reads `Build 240`), linking to the run's page. Under it, in grey, `Run #<n>` and the suite: `Run #<n>` counts the runs of one suite, so every suite has a `Run #1`, and the number can change when an older build is uploaded later. Use the build label to tell runs apart. Runs that came from a file upload carry an **Uploaded** badge |
| **Signature** | For a failed build, a short chip naming the error most of its failing tests share (hover for the error's first line): builds with the same chip failed the same way. **—** for a passed or in-progress run, and for a failed build older than the newest 50 failed builds of the window |
| **Status** | Passed, failed or in progress |
| **Verdict** | **Go**, **Conditional** or **No-Go** from the run's analysis (the page reads them all in one request), or **—** when there is none (hover for why: the run has not been analysed, or it was analysed but its summary is not built yet, which opening the run's analysis does). Click it to open the run's **Analysis** tab |
| **Tests** / **Pass rate** | The run's counts. A run that is still in progress, reported no tests, or executed none (every result skipped) shows **—** instead of a pass rate (hover for why), and the banner's **Avg pass rate** leaves it out. Releases, Run compare and the live executions on the Agents page show **—** the same way |
| **Timing** | When it ran and how long it took: the **wall clock** ("9.0s wall") when the run reported one, otherwise the **summed** test time ("17.4s summed"); hover for both. Click the header to sort |
| **Actions** | Icon buttons: **Re-trigger standard pipeline**, **Trigger deep investigation**, and **Compare to the previous run** of the same suite |

The first two actions, and the bulk controls (tick rows, then **Bulk trigger** or **Bulk deep**), need the `QA_ENGINEER` role or above. The **⋯** menu offers **Trigger all failed (N)** and **Deep all failed (N)** for every failed run in the window, and **Re-trigger all matching (N)** for every run the current filters match. Each bulk action is one request, tracked as a [bulk job](#bulk-jobs) with its own progress panel.

**Failure signatures** (next to the page title, when the window has a failed build, or a row's signature chip) opens a section above the runs table that groups the window's failed builds by the error most of their failing tests share. Each group is titled by that error's first line (**No message recorded** when the failures carry none), lists its builds, and says when one test fails with that error in all of them. Two builds with the same pass and fail counts but different errors are different groups. With more than 50 failed builds in the window, the newest 50 are grouped and the section says so. Its **Close panel** button closes it.

Two disclosures at the bottom explain the banner:

- **How this verdict is computed** — the pipeline-health gauge and its four parts: build success (40%), signature diversity (15%: how many different errors the failed builds share; **—** while the signatures load, and the gauge then uses the other three), fix velocity (25%) and metadata coverage (20%).
- **Build history** — the last 14 builds, build velocity, and a **Last green build** callout with **Start bisect**.

**Upload report** is the primary button when uploading is enabled; see [Getting results in](/docs/ingestion#upload-a-report-from-the-app).

> **Note.** Counts on this page are **executions**: a suite run five times counts five times. Coverage and the summary report count unique tests across the window, so their totals are smaller. Both are right; they answer different questions. See [Dashboards and metrics](/docs/dashboards#reading-a-metric-honestly).

## Bulk jobs

Every bulk action on **Runs** — **Bulk trigger**, **Bulk deep**, **Trigger all failed**, **Deep all failed** and **Re-trigger all matching** — is one request: the server queues the pipelines as one **bulk job**, and a panel opens above the table. The job stays in the address (`?bulk_job=<id>`), so a reload keeps the panel.

- The first line is what was asked: `N requested · M queued · K already running · J not found`. A run whose pipeline is already queued or running is not queued a second time; it is counted as already running. For **Re-trigger all matching** the line says how many runs matched; at most the newest 2,000 are queued.
- The second line is the progress, counted from the pipelines themselves each time the panel refreshes (every few seconds while the job is active): completed, passed, failed, running and not started, with a bar of how many have started.
- **Cancel** (for the person who started the job, while it is active) asks you to confirm, then stops every pipeline of the job that has not started yet. Pipelines already running carry on; each keeps its own **Stop** on **Pipeline runs** (**Open Pipeline runs**).
- **Close** hides the panel.

When the job finishes, the runs list refreshes once. A queued pipeline that never started (after a cancel or a worker restart, for example) is counted as **not started**, never as failed. The job's request record is kept for 24 hours; after that the panel says `Counted from the pipelines: the job's request record has expired.` and shows only what the pipelines record. If the job cannot be tracked at all, the panel says so and the pipelines still run.

**Re-trigger all matching (N)** re-runs the standard pipeline for every run the current filters match — the project, the global release, the window, status, suite, search, branch and verdict — exactly the runs the table lists, newest first. N is the list's total, and a confirmation names the count before anything is queued.

**Bulk deep** and **Deep all failed** are refused as a whole, with the reason shown in the panel's place, while deep investigation is off under **Settings › AI**: nothing is queued.

Only the person who started a job, or an administrator, can open or cancel it. Starting and cancelling a job are recorded in the project's activity.

## One run's page

Click a build to open `/runs/<run id>`, titled with its build label (as in the **Build** column). Under the title: the run's status, suite and release, and its timing: **Wall clock** (or **not reported** when the report carried no timestamps), **Test time (summed)** and, when both are known, **Parallelism**. See [Concepts](/docs/concepts#definitions) for the three terms. A run that no release claims reads **Unattributed** where the release would be: the [attribution ladder](/docs/releases#getting-runs-into-a-release) did not link it (hover for why). Click **Unattributed** to give the run a release by name, creating the release if it does not exist yet; the pencil next to an existing release (**Change release**) moves the run to another. Both need the `QA_LEAD` role.

A run that does not exist, or that is in a project you are not a member of, opens as **Run not found**, with no tabs and no actions; the two cases look the same on purpose. While the run is still loading, the ⋯ menu's actions are disabled.

The **⋯** menu:

| Action | Does |
|---|---|
| **Trigger pipeline** | Queues the standard analysis pipeline again; its report appears under **Evidence**. `QA_ENGINEER` or above |
| **Deep investigation** | Queues a deep investigation and opens the **Analysis** tab. `QA_ENGINEER` or above |
| **Refresh analysis** | Recomputes the Analysis tab's report from the stored results, instead of showing the cached copy. It does not re-run the pipeline |
| **Export PDF** | The run report as a PDF |
| **Download evidence bundle** | The run's evidence as a file |
| **Export analysis history** | Every stored analysis of the run, the differences between consecutive versions and each test's versions, as `run-<build>-ai-history.json` (see [Analysis history](#analysis-history)) |
| **Compare to previous run** | Opens Compare against the previous run of the same suite **on the same branch**: the newest run that finished before this one, whatever its outcome. The server picks it, so the Runs list, this menu and the Analysis tab's **vs previous run** always open the same pair. A run without suite attribution has no previous run |
| **Release gate** | The release-gate view for this run (`/release-gate/<run id>`) |
| **Ask AI about this run** | Opens [Ask AI](/docs/ask-ai) with the question "What failed in this build, and why?" written for you. Shown only when Ask AI is available |

The page has five tabs. The tab is in the address (`?tab=`), so a link can open a specific one.

### Tests

Every test result in the run. Filter chips (**All**, **failed**, **broken**, **passed**, **skipped**, and **unrecognised** when the report had statuses TestLookup could not map) and a suite filter narrow the list. Columns: test name, suite, status, duration and failure category.

Click a row to open the test beside the list, with **Previous failure** / **Next failure** to step through the failures on the page and **Open full page** for the test result page. The address carries the open test (`?test=`), so a refresh or a shared link opens it again, and **Back** closes it. Ctrl- or ⌘-click opens the full page directly.

While a run is still streaming, the list shows the tests already stored, then the tests still in the live buffer, and its count covers both, so it matches what **Live** shows. If a live run shows no tests, **Recover from buffer** asks the server to rebuild them.

### Analysis

The run's analysis report. Old links to `/runs/<id>/intelligence` and `/deep-investigate/<id>` open here.

- **vs previous run**: this run's analysis against the previous run's (the same pair as **Compare to previous run**): **Compared with #58 (Auth, main, 3 hours earlier)**, the verdict change (**Verdict GO -> NO_GO**), the suggested root causes that are new, resolved or persisting, and the tests whose AI conclusion changed (click one to open it). When the two runs were analysed by different engines (rules on one, a language model on the other) a note says so first: a category change may then reflect the engine, not the product. The summary under it is labelled **AI narrative** when a language model wrote it, or **deterministic summary** when it was built without one (offline, or over the cost budget). **Change baseline** compares with another run of the suite instead (`?ai_baseline=`). When nothing changed the card is one line; it also says when there is no previous run on the branch, or when one of the two runs has no AI analysis.
- **Analysis history**: which analysis you are looking at, for example **v2 · LLM llama3.1 · about 2 hours ago**. See [Analysis history](#analysis-history) below.
- **The verdict banner**: **Go · release cleared**, **Conditional Go · proceed with mitigation**, **No-Go · release blocked** or **Pending · awaiting evidence**, with the risk score, the number of blocking issues and the confidence. **Decision trail** shows how the verdict was reached, step by step.
- **The review banner**, when the report is waiting for or has had a human review. See [Your inbox and approvals](/docs/inbox#approvals).
- **What failed**: each failure, with **Open test case**, **Decision trail** and **File defect** (`QA_ENGINEER` or above).
- **Proposed clusters**: the run's failures grouped by likely shared cause. **Analyze failures** starts a deep investigation of this run; it is disabled until the run itself has loaded, when the run has no failures, when one is already running, or for roles below `QA_ENGINEER`. See [Root cause](/docs/failure-analysis#root-cause-deep-investigation).
- Two collapsed sections: **How this score is computed**, and **Evidence behind the verdict** (the pipeline stages that ran, the test outcome, recommended actions by role with your own role's row first and marked **· your role** — QA for testers, QA engineers and QA leads, Release Manager for administrators — the AI confidence, failure categories, step flips and provenance).

The verdict is computed, not written by a model; see [Releases and gates](/docs/releases#how-it-is-produced). The stages behind it are described in [AI agents and the pipeline](/docs/ai-agents).

### Analysis history

Every time the pipeline analyses a run (**Trigger pipeline**, or the analysis that follows ingestion), TestLookup keeps that analysis as a new **version** instead of overwriting the last one: the verdict and risk, the failure categories and clusters, each analysed test's category, confidence and suggested root cause, and how it was produced (rules, ML or a language model, which model, whether it fell back). Single-test re-analyses, corrections and bulk reclassifications are kept per test (the test's **History** tab shows them).

- The first select picks the version to view. **Current** is the live analysis above; an older version replaces it with a read-only **stored snapshot** (its verdict, the run summary written with it, categories, clusters and per-test conclusions, and how it was produced), with **Back to current** and, when that version published a decision report, **Open decision report v<n>**.
- **Compare with…** opens what changed between two versions, or between a version and **Current data**: the engine change first, then the verdict, categories, failure clusters (added, removed, resized), the tests whose conclusion changed (category or confidence moves of 10 points or more first; a reworded root cause on its own is listed apart), and the recommended actions.
- The choice is in the address (`?ai_version=`, `?ai_compare=`), and it moves the **Evidence** tab's **Report version** with it: picking a version shows the decision report that version published, and picking a report version there selects the version that published it. Old `?report_version=` links open the version that published that report.

"First analysis of this run" means only one analysis exists so far. How many versions are kept, and for how long, is set on [Retention and purge](/docs/administration#retention-and-purge); **Export analysis history** in the ⋯ menu downloads them all.

### Changes

**What changed since the last good run**: the pass-rate change, **New failures** and **Resolved** tests against the baseline, a list of the new failures, and the commits that landed before this run. The baseline is the most recent earlier run on the same branch (by when it ran) that has no failed or broken test; a feature branch with no such run falls back to `main`. When no passing run exists, the tab compares with the nearest earlier run above 76.5 % pass rate and says so (**What changed since the nearest run above 76.5%**). Buttons open Compare against the baseline build for the whole run, against the previous run, or empty (**Open Compare**). If no run qualifies, the tab says so. When nothing is new, **Bisect from last green** opens the narrowing on the run's first failing test.

Each new failure has **Narrow**: it opens, under that test, the build it last passed in and the build it first failed in (see [Narrowing a failure](#narrowing-a-failure)). One is open at a time, and the address keeps it (`?bisect=<test fingerprint>`). A **Configuration drift** card under the main one lists what else changed against the same baseline: lockfiles, runtime versions, images, the environment, allowlisted environment variables, the branch (see [Configuration drift](#configuration-drift)).

**The commits** are the project's own: the range fetched through the project's GitHub or GitHub Enterprise integration (**Settings › GitHub**), the same commits the **Suspects** panel shows, or the commits your CI sent with the run (`Commits supplied with the run (no GitHub call).`). The heading names the build the range starts after, `Commits since build #238 (3)`, and each commit's short hash links to it on GitHub. That build is usually the last green run of the branch; when the branch has none, the range starts at the last completed run and a line says so: `Counted from the last completed run, not the last green one: some of these may predate the failure.` The range is fetched when the tab is first opened, at most once every 6 hours per run, and never while offline mode is on.

When no commits can be listed, one line says why:

| Line | What to do |
|---|---|
| `Commit list unavailable: offline mode (AI_OFFLINE_MODE=true).` | Nothing: offline mode blocks GitHub. CI can still send the commits with the run |
| `Commit list unavailable: GitHub checks are turned off for this project.` | An administrator turns on `github_checks` (**Feature flags**) |
| `Commit list unavailable: this project has no GitHub integration.` | **Connect GitHub in Settings › GitHub** |
| `Commit list unavailable: this project's GitHub integration is turned off.` | Turn it on in **Settings › GitHub** |
| `Commit list unavailable: this run's repository is not the project's GitHub repository.` | The run came from another repository; check the repository in **Settings › GitHub** |
| `Commit list unavailable: no GitHub token is stored for this project.` | Save a token in **Settings › GitHub** |
| `Commit list unavailable: this run carries no commit hash.` | Send the commit with the run (the SDKs and CLI read it from CI) |
| `Commit list unavailable: no earlier run of this branch carries a commit hash to compare with.` | Nothing yet: the next run has this one to compare with |
| `Commit list not resolved yet.` | Open the tab again shortly |
| `Commit list unavailable: GitHub did not answer the comparison. It is tried again after 6 hours.` | Check the project's row on **Integration health** |
| `No commits between build #238 and this run.` | Nothing: the same commit was tested twice |

Right under the main card, **Likely affected tests** ranks this run's tests against the changed files of those commits. It is advisory only and never selects or skips a test (see [Likely affected tests](#likely-affected-tests)).

### Evidence

The detail behind the analysis. Old links to `/agents/run/<id>` open here.

- **Decision intelligence** — the agentic decision report, with a **Report version** picker when the run has been analysed more than once. The picker and the Analysis tab's [Analysis history](#analysis-history) move together. Absent when no decision report exists for the run.
- **The pipeline's run report** — **View report** to read it, and **Agent stages** to see each stage the pipeline ran. When the run has several pipeline runs, a **Pipeline** picker chooses between them.

"No agent pipeline has analysed this run yet." means no pipeline has run; **Trigger pipeline** in the ⋯ menu starts one. The tab shows the run's own pipelines whichever of your projects is selected in the top bar. If the pipelines cannot be loaded, it says so instead.

### Timing

How long the run took and where the time went (`?tab=timing`).

- **Execution time** — **Wall clock**, **Test time (summed)**, **Parallelism** (summed ÷ wall clock) and the setup / teardown share, with where the figures come from (the report's own run span, or its tests' start and finish times).
- **Setup, test and teardown** — the time the run's tests spent in each phase, when the report recorded them.
- **Timeline** — one row per worker, one bar per test, coloured by status, so you can see what ran in parallel and where a worker sat idle. Click a bar (or a row of **Slowest tests**) to open that test beside the tab, as on **Tests**. A run with more than 2,000 timed tests shows the 2,000 longest and says so.
- **Workers**, **Suites** — per worker and per suite: tests, wall clock and summed time.
- **Slowest tests** — the 20 slowest tests, each with its duration baseline when it has one.
- **Duration regressions** — tests and suites slower than their usual time, the same findings as the **Changes** tab.
- **Observability evidence** — the last card: the Splunk, OpenShift and Prometheus evidence the analysis already fetched for this run, on one time axis.

When a report format does not record start times (a JUnit file without timestamps, for example), the tab says so and shows durations only: no timeline, no empty chart, and the wall clock is **not reported** rather than the summed time. Project-wide execution time is on [Trends › Execution time](/docs/charts#execution-time).

**Observability evidence** shows what is already stored: opening it asks Splunk, OpenShift and Prometheus nothing, and changes nothing. Its first lines name the analysis it comes from ("From the analysis of …", and how many earlier analyses are not shown) and two facts about **now** — whether AI offline mode is on, and which of Splunk, OpenShift and Prometheus the project has settings for — which may differ from when the analysis ran. Then one row per source, each saying who fetched it: **Prometheus metrics** and **Splunk trace (deep analysis)** from the run's newest deep analysis, **OpenShift pod events (at ingest)** from when the run was ingested, and **Splunk logs** / **OpenShift pod checks (per-test analysis)** from the per-test AI analyses. A metric is a small line (its sentence says whether it rose), a log event is a dot, and an OpenShift event is a bar from its first to its last time; point at or focus one to read it. The run itself is the shaded band. An item whose time was not stored or cannot be read (a redacted time, for example) is listed under **Without a time**, never placed on the axis. A source with nothing to show says why in words — none found, unavailable, not recorded, or not analysed yet — and when nothing has a time there is no axis at all.

## One test result

Open a test from the Tests tab (**Open full page**) to reach `/runs/<run id>/tests/<test id>`. It shows the suite, class, status, duration and tags, then:

- **Error and stack trace** as recorded.
- **Root cause**, for failed and broken tests only. **Analyse Root Cause** runs the analysis on demand; the result shows the suggested root cause, actions for your role and all recommended actions.
  - **Confirm** records that the analysis was right; **Correct** opens **Correct classification**, where you pick the right category (Flaky, Product Bug, Infrastructure, Test Data, Automation Defect) and **Record correction**. Corrections are kept alongside the original and are applied the next time the same test is analysed. See [Investigating failures](/docs/failure-analysis#correcting-a-classification).
  - When the result needs human review, a review control (**Pending Human Review**, **Reviewed**, **Defect filed**, **False positive**, **Reproducible**) records what a person concluded.
  - **Create Jira Defect** files a ticket when the project has a Jira project key configured and the result does not need review first. Once filed, it becomes **View Jira Ticket**.
- Tabs: **History** (this test's recent runs, oldest to newest, its flakiness, and **Cross-run step flakiness**: which step flips between pass and fail across runs, for step-based tests), **Steps**, **Details** (result id, run, time, severity, feature, owner, failure category) and **HTTP exchanges** (see [Capturing HTTP exchanges](/docs/ingestion#capturing-http-exchanges)). A failed or broken result also has **Similar failures** (see [Search and discovery](/docs/search#similar-failures)) and, for a QA engineer or higher, **Triage evidence** (see [Investigating failures](/docs/failure-analysis#review-triage-evidence)). The test opened beside the Tests list has **History**, **Steps** and **Details**, and **Triage evidence** on a failed or broken result.

## Comparing two runs

**Runs → Compare** (`/runs/compare`) diffs two runs. Two ways to pick them:

- **Latest suite comparison** — choose a suite and **Compare latest** to diff its two most recent runs. The section shows how many runs the suite has and its latest one (`12 runs in suite · latest main-1865 · Run #431 · main`). The run pickers name a run the same way: build label first, then `Run #<n>`; **Pick a different baseline** switches to a manual comparison of that suite and opens the left picker. Needs one project selected.
- **Manual historical comparison** — choose **Left run (baseline)** and **Right run (target)**, optionally limited to one suite, then **Compare**. Each picker searches every run you can see, in every release, by build number, branch, CI job or the start of a commit hash, newest first and 20 at a time (**Load older** for more); or **Paste run ID** and **Use**. A pasted ID that is not a run you can open reads **Run not found or not accessible.**

The result leads with what changed: **Pass rate**, **Failed tests**, **New failures** and **Duration** for each side, a **Comparison Report** (key differences, new risks, actions and, when the two runs' analyses differ, **Analysis changes**), an **Analysis** section, and **Status changes** — how many tests moved from one status to another.

The Comparison Report is shown when one is saved for the two runs. Opening a comparison never writes one and never starts a model call, whatever your role. When a run is ingested with analysis on, TestLookup writes one for each of its suites against the previous finished run of that suite on the same branch, so **Compare latest** usually has one. For any other pair the page says **No comparison report exists for these runs yet.** A QA engineer or above, a release manager or a developer then has **Generate comparison report**; everyone else reads "A user with analysis permission in this project can request one." A report that takes longer than 60 seconds is queued and appears on the page when it is ready. A configured language model writes it; when no model answers, its answer cannot be read, or the model budget is spent, TestLookup writes it from the run diff alone and its subtitle ends **deterministic fallback**.

**Analysis** puts the two runs' analyses side by side (**Baseline** on the left, **Target** on the right): the verdict and risk, the engine and model that produced each (**deterministic** when no language model did), the failure categories and the top suggested root causes. Under them, what changed between the two analyses, the same way as the Analysis tab's **vs previous run**, and the label of the narrative (**AI narrative** or **deterministic summary**). Under **Analysis**, the **Advisory test evidence** panel loads on request: see [Advisory test evidence](#advisory-test-evidence). Two runs of different projects are not compared. Click a flow to filter the table to those tests. Filter chips narrow the table to **New failures**, **Regressed**, **Still failing**, **Duration spikes**, **Fixed**, **New tests**, **Removed** or **Renamed**.

The comparison is in the address (`/runs/compare?mode=manual&left=<run id>&right=<run id>&suite=<suite>`), so you can share it.

## Configuration drift

The **Changes** tab's **Configuration drift** card answers "what else changed besides the code?" against the tab's baseline build, in a fixed order: **dependencies** (lockfile hashes: `poetry.lock changed`, `go.sum added`), **runtime** (`python 3.11.8 → 3.11.9`, `pytest 8.3.2 (added)`), **images** (container digests), the run's **environment** (`environment staging → prod`), allowlisted **environment variables** (`TZ UTC → Europe/Berlin`), and the **run** fields (`branch main → feature/pay`, the OpenShift namespace). The first line sums it up: `Configuration drift: poetry.lock changed · python 3.11.8 → 3.11.9`, then `· and 4 more` when there are more.

The dependencies, runtime, images and variables come from the **run context** the Python SDK (1.2.0) and the CLI (0.2.0) send with a run; what they collect, and how secrets are kept out, is in [Getting results in](/docs/ingestion). A run uploaded from the dashboard, or sent by an older SDK or the JavaScript, Java or Go SDKs, has no context:

- `Not recorded by this reporter: this run sent no runtime or dependency context.` (or the same for the baseline build, or for both) — the environment, branch and namespace are still compared and listed.
- `No configuration drift against build #238.` appears **only** when both runs recorded a context and nothing differs. A missing context never reads as "no drift".

At most 60 differences are listed, with the total.

## Likely affected tests

The **Changes** tab's **Likely affected tests** card ranks this run's tests by how likely the run's changes touched them. It is advisory only: it never selects or skips a test, and nothing in TestLookup reads it to decide what runs, what is quarantined or what the release gate says. Its footer says so in every state.

- **The score** (0 to 1, with a bar) measures how well the test's name and location (the file in its stack trace, its class and package, its name) match the run's changed files. Words that appear in most of the run's test names, such as your organisation's package name, don't count as a match. Once the project has enough commit history it adds how often the test failed in past runs that changed the same files: 60 % path overlap and 40 % past co-failures, with full co-failure credit at 5 such runs. A very large change is compared on its first 2,000 changed files; the count shown is the real one.
- **Each row** names up to 5 matched files and says `failed with these files in 2 of 7 past runs`: of this project's runs in the last 90 days that changed at least one of the same files, how many there were and in how many this test failed or broke. When no earlier run changed those files, it says `no earlier run changed these files`. A test tagged **flaky** keeps its path match, but its past co-failures add nothing to its score, because its flakiness alone explains them. At most 20 tests are listed.
- **Path overlap only**: while the project's commit history is thin (fewer than 30 runs whose commits list their changed files, less than 14 days of them, or fewer than 25 distinct changed files), the card ranks by path overlap alone, a banner names the gap (`only 6 of 9 runs carry a usable commit range (need 30)`), and each row reads `no history yet`.
- **Not available**: without a commit range, or with one whose commits list no changed files, the card says which, never an empty list. When the run has changed files but none of its tests match them, it says `No test in this run matched the 14 changed files.`

The card reads the commit range the run already has and fetches nothing itself. While the commit list is still being fetched for the first time, it can read **No commit range is known for this run**; open the tab again shortly.

## Narrowing a failure

For one failing test, the narrowing names **the build it last passed in** and **the build it first failed in**: `Last passed in build #102 (a1b2c3d), first failed in build #105 (e4f5a6b).` Both builds link to their runs. It opens in two places:

- **Failures** → a failing test's **Suspects**: **Narrowed to this test's last pass**, above the run's suspect commits.
- A run's **Changes** tab → **Narrow** beside a new failure (and **Bisect from last green** on **Runs**, which opens the run's first new failure there).

How it walks:

- Through the failing run's **branch** (case-insensitive; runs with no branch walk the project's runs with no branch), newest first, **in the order TestLookup received the runs**, at most **200 runs back**. A report uploaded late sorts by when it arrived, not by when it ran.
- Every earlier failure moves the first failure back; the first pass ends the walk. Runs of the branch that did not run this test (absent, skipped or unknown) are **untested**: `2 run(s) in between did not run this test.` expands to their builds.
- A branch that never passed in the runs read falls back to the newest pass on **main** or **master** before the first failure, and says so: `Never passed on feature/pay in the runs read; last passed on main in build #98 (…).` A run on main or master has no fallback.
- `This test never passed on feature/pay: every run of it there failed (14 runs read).` means the walk saw the whole branch; `No pass in the last 200 runs of feature/pay; older history was not searched.` means it stopped at the limit.
- When the last pass and the first failure ran the **same commit**, no code change explains the failure (a flaky test, data or the environment), and the block says so.

**The commits in between.** With the project's GitHub or GitLab integration (the same one the **Changes** tab's commit list uses) and offline mode off, the block lists the commits between the two builds, ranked for this test as suspects: `Narrowed to 3 commits (the run-level range since the last green run has 17)`. The list is the git host's comparison of the two commits, so with merges or a rebase in between it is not a straight line, and the block says so beside it. The comparison is fetched once and kept for an hour; `The commit list did not arrive within 8 seconds.` offers **Retry**. When the commits cannot be listed, one line says why: offline mode, the integration's reason (the same lines as the commit list above), `The commit list is not fetched right now (the cache is unavailable).`, or `The git host refused or failed the compare`. The two builds are exact either way. Nothing is written and nothing is re-run.

## Bisect from last green

When a suite goes red, the useful question is what changed since it was last green. **Bisect from last green** (in the Runs status banner, or **Start bisect** under **Build history**) opens the latest failed run's **Changes** tab with its first new failure narrowed to its last pass (see [Narrowing a failure](#narrowing-a-failure)); every other new failure there has **Narrow**, and **Compare with build #N (last good)** is one click away. The narrowing reads up to 200 runs of each test's own history, so it needs no green run in the window: when the window has none, the banner reads **Bisect the latest failure** and does the same. When nothing failed, it says "No failing run to bisect — everything is green."

The **Build history** callout names the last green run by its build number (`The last green run is #412 (6 hours ago).`); the commits come from the narrowing, which shows the real ones.

## Advisory test evidence

In **Runs → Compare**, once a comparison is on screen, the **Advisory test evidence** panel sits under **Analysis**. Nothing is read until you click **Load advisory evidence** (afterwards **Refresh advisory evidence**). Anyone who can open both runs can load it, a Viewer included. It reads stored results and recorded events: it changes nothing and makes no model call.

**When a pair is eligible.** The baseline finished before the target. Both runs are in the same project, on the same recorded branch and environment, with ingestion complete and the same recorded CI provider, repository and job (a value recorded on only one of the two runs counts as a difference). The results stored for each run must add up to the run's own totals, every result needs a suite and a unique test identity, and a run may hold at most 5,000 results. A whole-run comparison needs at least one suite found in both runs. A baseline suite with no results in the target is reported only when both runs name the same CI job and share another suite; otherwise the answer is insufficient evidence.

When a check fails the panel reads **Insufficient evidence.** and the reason, for example "Choose two runs from the same environment." or "The retained results do not reconcile with the run totals.", with no signals and no counts. "No advisory signals were observed in this scope." means the pair was eligible and none of the signals below was found.

For an eligible pair the panel shows the counts it compared (`42 baseline tests, 41 target tests, 41 matched.`; matched means the same test in the same suite in both runs) and at most 50 signals with the total (`Showing 50 of 63 recorded signals.`):

| Signal | Meaning |
|---|---|
| **New skip** | The same test in the same suite was not skipped in the baseline and is skipped in the target |
| **Missing test result** | A baseline test has no result in the target, while its suite has other results there. A rename, a suite move, or a change in sharding or test selection can explain it |
| **Missing suite results** | A baseline suite has no results at all in the target. One signal per suite, with the number of tests affected |
| **Passed after a retry** | The target result passed, and the reporter recorded at least one retry and marked the result as flaky in that run. It appears only when the reporter sends retry data |
| **Quarantine approved** | A quarantine of the test was approved after the baseline finished and no later than the target finished |
| **Quarantine released** | A person released a quarantine of the test in the same interval. A release made automatically by the quarantine policy is not listed |
| **Confirmed inventory retirement** | A baseline test missing from the target had its retirement confirmed in the test catalog in the same interval. The missing result or suite is still listed |

Quarantine and retirement signals are recorded actions, not proof of what the test runner did: check the linked results.

**Review one signal.** Click a signal to see its recorded results (`PASSED / SKIPPED`), the time of a recorded event, reported retries, the number of affected tests, a **Review check**, and **Open baseline result** / **Open target result** (**Open sample baseline result** for a missing suite). Choose a **Reviewer disposition**: **Needs investigation**, **Expected change** or **False positive**. The disposition is not saved in TestLookup. It is written into the brief you copy and is cleared when you pick another signal or refresh the evidence.

**Copy evidence brief** is available once a disposition is chosen and the preview is shown. It reads the evidence again first, which checks your access again. If the evidence changed, the panel says "Evidence changed. Review it again before copying." and copies nothing; if it can no longer be read, "Advisory evidence is unavailable. Check access or try again." The brief is plain text: the signal, your disposition, the project ID, whether the scope was the selected suite or the whole run, both run IDs, each run's full commit SHA when one was recorded, the three counts, the test result IDs, the recorded facts above, and fixed **Observed**, **Expected** and **Review check** sentences for that kind of signal. It never contains suite, test, branch or environment names, logs or stack traces.

## A red-build routine

1. **Runs** → the failed run → **Analysis**. Is it one cluster or many? One cluster usually means one cause.
2. **Bisect from last green** and read each new failure's last pass and first failure, the commits between them and the **Configuration drift** card.
3. Genuinely new failures: find the change between the two builds, then file a defect from the failure (see [Investigating failures](/docs/failure-analysis#promoting-to-a-defect)).
4. Failures that alternate with green runs: treat them as [flaky](/docs/flaky) instead.
5. A large, messy run: **Analyze failures** on the Analysis tab, or **Deep all failed**, and let the investigation group them.

## Related

- [Getting results in](/docs/ingestion)
- [Watching runs live](/docs/live)
- [Investigating failures](/docs/failure-analysis)
- [Dashboards and metrics](/docs/dashboards)
