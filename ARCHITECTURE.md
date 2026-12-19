# HQ coordination

HQ has one user-facing conversation per project and temporary workers. The
worker daemon owns dispatch. Terminal and SSH clients read the same SQLite
state. Closing a client does not end a request.

## Execution

1. Chat records a request. Each assignment stores the originating turn ID.
   A manual assignment gets a private root record. Existing pre-upgrade tasks
   have no root and continue under the original scheduling rules.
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
snapshot. Task retries send changed instructions. Each request's automatic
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
For isolated edits, review and integrate the checkout manually before accepting
the task. The independent reviewer runs after acceptance, so retain the worktree
until verification ends. Worktrees share Git metadata, credentials and machine
resources. They separate file edits but do not confine a process.

## Validation

Run the suite in Linux or WSL. Use temporary databases and fake CLIs for
repeatable checks. Use the opt-in live comparison for testing a specific model.
For real product work, compare elapsed time, usage, corrections, missed
decisions and operator minutes against the same goal with a single agent.

## Inbox and Agents

The interface has two working lists. **Agents** lists every task's agent (`Agent #N`) with
its status and model, and holds every action on it: Session, Watch, Stop, Retry, Decide
and Accept. The **Inbox** (`inbox.memos`) holds only memos, newest first. A memo is a
non-routine finding, an unanswered decision question, or a blocked or review task that no
report covers, shown with its note. Each memo names its sender, so it can be traced back
to that agent. Routine findings and archived memos go to the Archive. Inbox membership
never changes task state or answers a decision. Agents are asked to write memos with a
headline of 80 characters or less and a body of about 3-6 sentences (`memos.STYLE`).
Learn (a per-item chat thread) was removed: you talk to an agent through its Session.

