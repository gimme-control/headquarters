# hq-cli engineering review

Reviewed the working tree based on `a98b4d5`, including uncommitted changes. The Release binary reported version 0.2.0 and source revision `45b1a27b8ca728acb359fb3fb8af14d20d1a6b9a2f9111e6b988945275b06d3e`. That fingerprint covers C++ sources only. Registration files appeared during the review and were included in the test run.

**Release priority.** Fix concurrent database creation before relying on unattended provisioning. Fix bounded reads before histories grow further. Keep local headless execution restricted to mutually trusted jobs. The evidence supports targeted changes to the existing design. A database replacement or full rewrite would leave the principal defects unresolved.

## Findings

### 1. High | Concurrent startup can leave a database unusable | Reproduced

[store.cpp lines 57 to 133](hq-cli/src/store.cpp#L57)

On eight fresh homes, each with eight simultaneous local `serve` processes sending one project initialization request, **seven homes ended at schema version 2 with version 3 columns present**. Some clients reported success. Others returned `duplicate column name: policy`. Two trials also produced lock errors.

The version check occurs before acquiring the initialization lock. Two processes can both see zero. Once the first finishes migration, the second can run the bootstrap script, whose unconditional version reset commits before the duplicate column error. Subsequent fresh connections then attempt the same migration again. This concerns first initialization. No loss of existing task data was demonstrated.

**Fix** Acquire the write lock before reading the version, create the current schema directly for new databases, and perform version changes within the same transaction. Handle WAL negotiation separately with bounded contention handling. Provide a repair check for the mixed state using verified backups and checks of columns, indexes, tables and triggers. Blindly changing the version risks hiding incomplete migrations.

**Regression test** Synchronize eight first connections, repeat across fresh directories, then reopen from a separate process. Verify the version, a new assignment, its event and database integrity. Retain a fixture for the mixed state.

### 2. High | A one-record MCP request can fail because of old records | Reproduced

[MCP output cap](hq-cli/mcp/server.py#L292), [MCP selection](hq-cli/mcp/server.py#L371), [CLI page loop](hq-cli/src/main.cpp#L204), [SQL pagination](hq-cli/src/store.cpp#L406)

The coordinator returns 12 rows per page. The CLI requests every page, and Python collects the entire JSON response before selecting the requested records. With 5,000 completed tasks and the oldest 300 prompts set to 60,000 ASCII bytes each, MCP `list(limit=1)` returned **hq-cli returned too much data**. The newest prompt was one byte. The 16 MiB guard limits memory but makes normal reads unavailable. Inbox and thread use the same collection pattern.

| Completed tasks with one-byte prompts | CLI JSON bytes | Median local list time |
|---:|---:|---:|
| 100 | 26,094 | 6.8 ms |
| 1,000 | 261,895 | 71.4 ms |
| 5,000 | 1,313,895 | 1,636.9 ms |

Three runs per size, synthetic SQLite rows, one project, WSL Linux filesystem. The 5,000-row case takes 417 serial page requests. Repeated OFFSET scans revisit earlier rows. Separate snapshots can also duplicate or skip rows when the queue changes between requests. Remote latency was not measured.

**Fix** Carry a bounded limit through MCP, CLI and protocol into SQL. Read newest messages in descending ID order and reverse only the selected page. Use a cursor matching each view's sort order, including inbox priority. Add an index on tasks(project,id) and check query plans. Keep full CLI exports available. Test that adding large old records leaves the latest page readable and bounded.

### 3. High for mixed-trust jobs | Local headless jobs have write access to coordinator state | Source review

[Headless launcher](hq-cli/scripts/headless-workers.sh#L35), [job environment](hq-cli/src/worker.cpp#L181), [launcher execution](hq-cli/src/store.cpp#L184), [documented trust model](hq-cli/README.md#L336)

The local Codex launcher explicitly adds the entire HQ home to writable directories. This includes the database, sibling worktrees, checkout registry, routes and any project launchers kept there. A job can damage other work or change future routing. The mailbox permission checks and `--private` discovery filter govern API access only. Environment filtering helps prevent accidental inheritance of credentials but leaves filesystem permissions unchanged.

The README acknowledges this tradeoff. It is acceptable only when jobs share the operator's trust level. A private assignment should carry a visible warning about the scope of privacy in MCP as well.

**Fix** Put the coordinator under a separate identity, use a task-scoped mailbox service for memos, and expose only the job checkout and required scratch directory to the job. Verify the job can save a memo while writes to coordinator state and sibling directories fail.

### 4. Medium | Machine targeting accepts a job that the matching worker cannot claim | Reproduced

[Worker offers](hq-cli/src/store.cpp#L236), [submission validation](hq-cli/src/store.cpp#L329)

In a disposable initialized repo, register a worker with `worker --once --name desk-claude --agent claude,codex -- true`. Submit with `assign --machine desk --agent claude example` and run the worker again. The task stayed queued while the worker reported online with one free slot. An untargeted Claude control task completed.

Assignment checks the suffix against one agent. Claim checks it against the whole comma-separated list. **Fix** Share one machine matching rule across registration, submission and claim. Prefer an explicit machine field, or compare the suffix against each advertised agent while preserving agent-specific eligibility. Test both full worker names and aliases with multiple agents.

### 5. Medium | Idle polling scales with historical tasks and occupies the writer | Source and query plan

[Queue index](hq-cli/src/store.cpp#L69), [claim](hq-cli/src/store.cpp#L213), [transaction](hq-cli/src/store.cpp#L640), [polling loop](hq-cli/src/worker.cpp#L533)

Each available slot independently attempts a claim, opening a write transaction, expiring leases and replacing the worker row even when no work is queued. The queue index puts agent before status. Agent matching uses a string membership expression. A simplified query with the same project, agent, status and ordering predicates used only the project prefix and a temporary sort in SQLite. The full claim query also checks tags and cooldowns. No production lock rate was measured.

**Fix** Benchmark a partial index on tasks(project,id) WHERE status='queued'. Coalesce idle probes and worker liveness updates per process. Keep selection and claim atomic. Measure claim latency, SQLite busy errors and heartbeat latency with a large completed history and multiple idle workers.

### 6. Medium | Oracle workers share writable state across jobs | Source review

[Oracle unit configuration](hq-cli/scripts/oracle-job.sh#L36), [account setup](hq-cli/scripts/setup-oracle.sh#L30)

The separate agent account, restricted systemd units and masked sibling job directories reduce access to coordinator files. All projects still run agents under one account with its home writable. Persistent agent configuration and authentication state there are shared. The copy and cleanup steps also use a different mount policy from run and patch. This matters when projects have different trust requirements. No live Oracle permissions were tested.

**Fix** Separate identities by trust domain, give each run a disposable writable home and provide only the required provider credentials. Verify isolation with two concurrent projects on a staging host, including what persists after cleanup.

### 7. Medium | Log retention leaves substantial disk usage outside cleanup | Source review

[Worker output](hq-cli/src/worker.cpp#L109), [Oracle copy](hq-cli/scripts/oracle-job.sh#L57), [maintenance](hq-cli/scripts/maintenance.py#L132)

Log batching limits individual requests. There is no general per-run total output budget in the worker. Output remains on the worker in addition to the coordinator copy. Scheduled garbage collection selects completed runs on completed tasks, so failed, lost, stopped and review attempts can accumulate. Even successful worktree cleanup leaves adjacent output files. Oracle also bundles reachable Git history and clones it per attempt, with cost dependent on repository size.

**Fix** Track bytes by project, run and storage location. Set a configurable output budget with an explicit truncation marker. Add dry-run reporting for stale artifacts and a separate, opt-in retention policy for unresolved work. Preserve uncommitted changes. Measure bundle size and checkout time before optimizing repository copies.

### 8. Medium | Laptop prompts can be interpreted as program options | Source review

[Laptop service](hq-cli/scripts/laptop-service.sh#L38), [tmux fallback](hq-cli/scripts/connect-oracle.sh#L99), [argument substitution](hq-cli/src/worker.cpp#L297)

The worker correctly passes a prompt as one argument without shell interpolation. The generated Claude and Codex commands put it directly in an option-parsing position. A prompt beginning with a dash can be handled as a flag by the receiving program. A help or version action could end successfully without performing the task. Behavior depends on the installed agent version.

**Fix** Use the receiving program's supported end-of-options marker or stdin interface. Test leading dashes, multiline text and Unicode with each supported adapter. Keep argument vectors.

## Architecture and verification

The C++20 client routes commands to one dispatcher locally or through a persistent per-thread SSH channel. SQLite owns task state, leases, attempts, events and logs. Workers supervise child processes and Git worktrees. A Python stdio MCP adapter invokes the CLI. Bash and systemd provide deployment and machine-specific behavior.

**Keep** the single state transition path for local and remote requests, parameterized SQL, separate mailbox and lease credentials, explicit retry after ambiguous outcomes, and independent heartbeat monitoring. These fit a small coordinator. SQLite's single writer makes short, indexed transactions important.

**Refactor first** the duplicated routing rules and untyped string maps. Introduce typed requests for assignment, claim and completion at the protocol boundary. Separate schema management, authorization, scheduling and persistence inside the coordinator. Split Git publication and process supervision out of the worker attempt lifecycle. Keep the black-box tests around these changes. The build fingerprint excludes the MCP adapter and deployment scripts, so a matching binary revision alone cannot verify a rollout.

**Verification** Ubuntu WSL, GCC 13.3, CMake Release, existing SQLite 3.45.1 headers and system SQLite library. All three CTest targets passed in 100.95 seconds. Acceptance ran 57 cases with 55 passing and two SSH cases skipped because sshd was unavailable. All nine MCP tests passed. Registration used test doubles. The repository smoke benchmark measured medians of 2.11 ms for help, 7.23 ms for an empty list and 30.03 ms for assignment. Twelve trivial jobs per configuration yielded 10.07 jobs/s with one slot and 14.54 with four. These figures include process and Git overhead and concurrent machine activity. They do not predict model throughput.

The review used disposable local repositories and HQ homes. No production jobs, credentials, cloud configuration or remote repositories were exercised. Live SSH transport, systemd confinement, GitHub publication and real agent behavior remain unverified.
