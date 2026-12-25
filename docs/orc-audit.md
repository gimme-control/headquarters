# ORC review for 0.5.0

December 24, 2026 · Base commit `d906667` · Local changes only

**Linux verification is still required before release.** The coordinator, Git review flow and adapters passed the selected checks in a diagnostic build. A local job can still wait indefinitely with an idle worker. Treat worker accounts as trusted and keep untrusted projects off machines that hold personal credentials.

## Scope

I reviewed the tracked C++ application, Python and shell adapters, MCP server, terminal inbox, operations documentation and tests. The patch keeps the CLI, JSON output shape, database schema, model choices and approval policy intact. I used disposable repositories and databases. No installation, live provider calls, service changes, deployment, push or editing of the older HQ directories was involved.

## Fixes and regression coverage

| Area | Failure observed or guarded against | Change |
| --- | --- | --- |
| Restore | Workers from the original database could reconnect to the restored queue and update it. | In `scripts/maintenance.py`, invalidate mailbox and worker credentials for live and lost attempts in the restored copy. The source queue stays usable. Retry or stop interrupted jobs in the restored queue. |
| Recovery | A damaged saved result could request a read larger than the 128 KiB buffer. A missing credential terminated the worker in the diagnostic build. | In `src/worker.cpp`, validate required fields and bound the pending read before delivery. Keep invalid records on disk for inspection. |
| Mail | A job could accidentally publish its own mailbox token in a shared message. | In `src/store.cpp`, mask exact occurrences of the sender's mailbox token before saving the thread and inbox preview. Raw local files, old records and unrelated secrets remain sensitive. |
| Git | An incoming file could overwrite ignored data. A failed merge could abort an existing user merge. A tag could shadow the intended branch. | In `src/review.cpp`, identify the commit through the full branch ref, check incoming additions and path collisions, refuse an existing merge, condition rollback on the matching merge head and check ancestry before closing the job. |
| Concurrent retries | An old merge acknowledgement could close a later attempt. | Include the attempt ID in merge acknowledgements and check it at the coordinator. Upgrade both ends for this protection. |
| Projects | Explicit project selection could associate an unrelated repository with a known project. Dot components could reach filesystem paths. | Validate project names and compare roots when a registered checkout is available. This check cannot establish identity if that checkout has disappeared. |
| Questions | Reconnection could select a different message from the same second. A timed-out job could still look blocked. | Keep the open question across disconnects. Show a failed or stopped outcome while preserving the discussion. |
| Cleanup | A lost job could lose its upload history or checkout. An invalid cache marker could authorize removal. Local cleanup missed the lock held by attach. | Retain reconnectable log prefixes and lost work, verify the cache tag signature and hold the run lock through checkout inspection and removal. Cleanup may retain more data until a job is retried or stopped. |
| Status and history | Worker availability depended on provider order. Show could miss the current run after 1,200 attempts. Log pagination stopped at signed 32-bit IDs. | Compare the offered providers individually, select the current attempt directly with legacy fallback, skip unnecessary status queries and accept 64-bit log cursors. |
| Adapter input | Invalid text could reach subprocess startup. Malformed events could replace a valid memo. Noisy stderr grew without bound. | Validate UTF-8, filter NULs from memo text, keep a bounded raw memo tail and drain stderr while retaining the first 64 KiB. |

## Verification

**91 distinct selected tests passed.** The breakdown was 55 acceptance tests, 11 MCP tests, 11 display tests, 7 daily tests, 5 orcmail tests and 2 cleanup policy tests. I added 26 regression tests. The selected set includes 25 of them. The remaining test needs Linux directory locking. One formerly expected failure about a failed job staying blocked now runs as a normal test.

I reproduced failures before applying the corresponding fixes and added controls for unaffected behavior. Examples include a merge conflict leaving the checkout clean, an unrelated ignored file surviving a successful merge, and the original queue continuing to accept a live worker after a restore elsewhere.

The temporary MSVC harness in the ignored build directory used real Git and SQLite with Windows substitutes for Linux process launch, path handling and snapshot publication. The test helpers used benign Python jobs. A separate smoke check for registered MCP projects used a copied fixture because Git clone could not start its shell. Additional checks covered ignored parent files, fast-forward automatic integration and simulated lock contention. These checks are excluded from the 91.

WSL and Docker returned access denied. The native Windows build lacked the Linux dependencies. The harness does not validate process groups, signals, tmux, PTYs, real SSH, systemd, atomic hard-link publication, Linux file locks or live agent CLIs. All 17 Python source files compiled and the Git whitespace check passed.

### Performance

With 5,000 jobs and about 64 MiB of logs, the unmodified daily budgets passed. Times are the best of three on this Windows harness. They include process launch and should not be used as Linux or network latency estimates.

| Command | Measured | Existing budget |
| --- | ---: | ---: |
| List 20 | 78 ms | 300 ms |
| Inbox 20 | 93 ms | 300 ms |
| Status | 94 ms | 300 ms |
| Assign | 234 ms | 300 ms |
| Show | 62 ms | 300 ms |
| Log tail | 78 ms | 300 ms |
| Full list | 390 ms | 1,000 ms |

An 8 MB stderr stream previously drove roughly 94 MB of peak traced Python allocations in the MCP test. The new test keeps the peak below 2 MB. This measures Python allocations in the adapter, excluding the child's memory.

### Release checks still needed

In a Linux checkout with the documented build dependencies and OpenSSH server, run the repository's release script. The second command exposes the 24 cases still marked as expected failures, including several proposed features. I separately ran three of these cases about unavailable workers, unregistered folders and wrong-project feedback. All three still failed as expected. None count toward the 91 passes.

```sh
bash scripts/check-release.sh build/audit-linux
ORC_STRICT=1 python3 -B tests/test_daily.py build/audit-linux/orc -v
```

## Remaining risks and decisions

| Priority | Evidence | Decision needed |
| --- | --- | --- |
| High | **Reproduced.** With only `laptop-claude` advertising `claude`, a local job submitted as `default` stayed queued. A job explicitly assigned to Claude ran. | Choose a project default or require a provider when several are available. Preserve custom workers advertising `default`. Until then, specify an installed provider with `--agent`. |
| High | **Reproduced.** In a shared local database, registering the same idle worker name in project B removed it from project A. While B was busy, A got `worker name already active`. | Scope registrations by project while retaining a separate machine-wide capacity limit. This affects schema migration, old workers and scheduling. |
| High | **Documented trust boundary.** Laptop workers run under the user's account. Oracle isolates job directories but permits provider state to persist in a shared account. | Define trusted and isolated execution profiles. Separate provider credentials, writable home directories and permissions by project before accepting untrusted repositories. |
| High | **Code review.** Diff and merge each pin their own tip. Attach can advance that branch between commands. A Git merge can also succeed before the coordinator acknowledges it. | Bind approval and test evidence to one commit. Define recovery when the local branch advances and acknowledgement fails. |
| Medium | **Code review.** Both attach paths in `src/remote.cpp` ignore the reopened provider's exit status. An empty patch can also skip another push after a prior failure. | Distinguish session exit, local preservation and remote delivery. Keep work even when a provider exits abnormally. |
| Medium | **Code review and known tests.** Service reinstallation can leave an older running worker in place. Power loss or an agent switching branches can leave work outside the expected job branch. | Define how to drain workers during upgrades and how to recover divergent work without silently choosing a branch. |
| Medium | **Code review.** The inbox requests full project histories every 15 seconds. Codex turn detection rereads rollout files. Oracle sends full Git bundles. Local raw logs can be unlimited and a single oversized input line can still consume memory. | Profile large real projects. Prioritize incremental reads with reset detection, explicit retention limits and a tested recovery path for interrupted transfers. |

## Product recommendations, separate from this patch

ORC's strongest use case is taking a change from any supported agent on a laptop or server through independent verification and into a human-reviewed branch. [Codex already supports parallel worktrees and diff review](https://openai.com/index/introducing-the-codex-app/). [Claude Code already groups sessions by state and puts requests for attention first](https://code.claude.com/docs/en/agent-view).

1. **Make the first job predictable.** During setup, detect available providers and confirm a default when needed. On submission show project, base commit, machine and provider. Explain a queued job's exact blocker and the next command. Never silently switch to a paid provider.
2. **Give each change one review page.** Include the exact commit, diff, test commands and results, unanswered questions, cost when available and what remains unverified. Allow a targeted retry with guidance and a choice to reuse prior work. Invalidate approval when the commit changes.
3. **Make parallel jobs safe to combine.** Verify the combined branch against current main, highlight overlapping changes and request human judgment on conflicts. Keep deployment and irreversible actions behind explicit approval. Offer cross-provider verification as an opt-in expense.

For a pilot, run the same small set of real maintenance tasks through ORC and each standalone tool. Compare time to the first tested diff, human review minutes per accepted change, jobs stuck without an explanation, provider spend and regressions after merge. Record unavailable cost data as unknown.
