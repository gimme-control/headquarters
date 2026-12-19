# HQ coordination

HQ has one user-facing conversation per project and temporary workers. The
worker daemon owns dispatch. Terminal and SSH clients read the same SQLite
state. Closing a client does not end a request.

## Execution

1. Chat records a request. Each assignment stores the originating turn ID.
   New assignments start in the primary conversation. Automatic reviews and
   verifiers inherit that request. Legacy records remain readable.
2. SQLite claims runnable tasks under a write transaction. Parent results,
   open decisions, active workspace leases and task conversations affect
   eligibility. Separate Git worktrees let independent writers run together.
3. A worker ends with one plain-text report (status, subject, body), stored and
   shown verbatim. Task state and
   a bounded handoff commit together. Only a user-originated conversation or
   an automatic review can create another task.
4. The daemon batches handoffs by request. It assigns each packet to one
   review turn transactionally. HQ checks the evidence and may ask a question,
   propose bounded follow-up work, or finish with a short update.
5. A review's actions commit with the completed reply. A crashed review can
   retry once. Model calls can repeat after a crash. Interrupted editing
   sessions instead stay blocked for inspection.

## Context and cost

Chat sends state deltas to resumed sessions and periodically refreshes its
snapshot. Completed tasks are fetched only by explicit task references.
The local `/recall` search uses the project directory and never starts a model.
Assignments link selected shared entries through `task_context`. Retries send
only changes to those entries and the task's own instructions. Each request's automatic
reviews use a separate provider session, bounded reports and recent context.
The full underlying logs stay on the worker. They can contain sensitive data.
The dashboard does not send raw logs to every model. Provider-side caching,
compaction and billing remain the responsibility of each underlying CLI.

Usage rows are what the CLIs report: one per OpenCode step, one per Claude Code
run. A resumed Claude Code session reports totals that include its earlier runs,
so HQ stores only the run's own share. Stopping a Claude Code run sends SIGINT so
it still reports that run; if it never does, the calls already seen are kept as
`partial` (input and cache exact, output and cost missing). Rows written before
this (session totals) are converted on startup. Interactive Sessions opened
outside the worker are not recorded.

Each usage packet goes through a private disk queue. SQLite inserts its unique
event key and increments the owner totals in one transaction. Replaying a packet
after commit leaves both unchanged. Pending packets pause automatic reviews.

Usage limits cover new automatic reviews and follow-up assignments, checked
between calls. They cannot interrupt in-flight work or estimate unreported
usage. Do not use them as a monetary cap. Use provider spending controls for
a hard limit. See README for the defaults and the paired benchmark.

## Authority

Ordinary assignments can edit. Automatic checks use restricted tools. Only a
main-chat request starting with `/run ` permits automatic editing follow-ups,
which always use isolated checkouts. Workers must surface material tradeoffs.
The model detects those tradeoffs. Code enforces a hold once a required
decision has been recorded. A separate read-only session discusses held work.
Only an explicit recorded answer can release the hold.

Verification is optional. When requested at assignment time, HQ creates an
independent read-only reviewer and makes later dependent assignments wait for
both tasks. The reviewer inspects the original criteria, claim and log excerpt.
For isolated edits, Git review records the branch and base on dispatch. Git
computes divergent merges with `merge-tree --write-tree` before the local branch
moves. A detached worktree tests the candidate while the queue stays writable.
HQ then reacquires the write transaction, checks the preview, branch tips and
active jobs again, and advances the target to the tested commit only on success.
Acceptance requires clean checkouts, proof that the task tip is an ancestor of
the target HEAD and a passing result for those commits and test configuration.
Manual merges use the same test gate. The accepted target SHA is saved separately
from the worker report. The independent reviewer runs after acceptance, so retain the worktree
until verification ends. Worktrees share Git metadata, credentials and machine
resources. They separate file edits but do not confine a process.

## Validation

Run the suite in Linux or WSL. Use temporary databases and fake CLIs for
repeatable checks. Use the opt-in live comparison for testing a specific model.
For real product work, compare elapsed time, usage, corrections, missed
decisions and operator minutes against the same goal with a single agent.

