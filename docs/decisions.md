# Design decisions

This is a log of the choices that shaped MiniHCI and the reasons behind them. Entries are numbered so code comments can point at them (for example "D-028"). Later entries sometimes replace earlier ones; where that happens the entry says so.

## Task engine

**D-001: SQLAlchemy ORM and Alembic.** The models live in `src/minihci/models.py` and every schema change gets its own Alembic revision. State values are enforced by CHECK constraints in the database. This gives one way to reach the data, at the cost of a migration for each new state.

**D-002: Claiming tasks.** A worker claims the oldest `pending` task with `FOR UPDATE SKIP LOCKED` and marks it `running` in the same transaction, so two workers can never take the same task. There are no priorities.

**D-003: One lock per target.** While a task runs, the worker holds a Postgres advisory lock on its target (a VM or a host) for the whole run, so two tasks on the same VM never interleave. VMs and hosts use separate lock namespaces. A crashed worker's lock disappears with its connection.

**D-004: One worker process, many threads.** On startup, recovery treats every `running` task as orphaned, which is only safe if no other worker is alive. The worker therefore takes a singleton advisory lock and exits if someone else holds it. Throughput is limited to one process, which is plenty for three hosts. Running several workers would need a worker ID and a lease on each task.

**D-005: Idempotency keys.** The optional `Idempotency-Key` header is stored with the task, together with a hash of the request body. The same key and body returns the original task. The same key with a different body is a 409. A key that is empty or longer than 255 characters is a 400. If two requests with one key race, the loser rolls back and returns the winner's task. Keys never expire.

**D-006: Step log on the task.** Each task keeps a JSON list of steps with status, timestamps and error. Every transition is its own committed transaction, written before and after the side effect. After a crash, a task skips finished steps and re-runs the interrupted one, so every step must check real state before acting.

**D-007 and D-013: Rollback.** Rollback walks the steps in reverse and undoes each one that ran, including the one that failed. D-007 stopped at the first undo that failed. D-013 replaced that: every undo is attempted, failures are recorded, and a task with a failed undo ends `failed` with all the errors, so it needs an operator. If a worker dies mid-rollback, recovery resumes it.

**D-008: Recovering orphaned tasks.** At startup, a `running` task goes back to `pending` so it resumes. It is rolled back instead if its type is unknown, it has used its three attempts, or any step already failed or was undone. A task that crashes the worker repeatedly therefore stops after three claims. The SIGKILL test covers six kill points plus the rollback and max-attempt cases.

**D-009: FakeDriver.** The fake host raises the same errors libvirt does (domain exists, domain not found, already running), so idempotency has to live in the task steps and not in the fake. Its state can be kept in a JSON file under a file lock, which lets worker subprocesses and tests share one world and survive a SIGKILL. Delays and failures can be injected per method.

**D-011: The API never touches the driver.** A test enforces that `minihci.api` does not import `minihci.driver`. Even registering a host happens in a task, and the host stays `registering` until it finishes. A VM's disk path is derived from its name.

## VMs and hosts

**D-010 and D-012: Rolled-back VMs.** A rolled-back VM row is kept for audit and marked `absent`. Names are unique only among live rows, through a partial unique index (revision 0002), so a failed create does not block the name forever. A VM whose rollback failed stays non-absent and keeps its name until someone cleans it up.

**D-014: Image paths.** A VM's base image must be an absolute path under `image_root` (default `/srv/minihci/base`) with no `..` and no symlink out of the root. The API checks it, and the worker checks it again before touching the driver.

**D-015 and D-016: Removing hosts.** Removed hosts are soft-deleted (status `removed`) so that old VM rows keep a valid foreign key and the same machine can be registered again. Removal makes no driver call, so an unreachable host can still be removed. If the host has live VMs, the API answers 409 up front. The removal task checks again as a backstop, and creates and removals on one host are serialised with row locks.

**D-017: Power operations.** The API sets the desired state in the same transaction as the task, and workers set the actual state. Starting a running VM, or stopping a stopped one, succeeds without calling the driver. A graceful stop waits up to 60 seconds and then fails; it never escalates to a forced stop on its own, because the client must ask for `force`. Power tasks have no undo. After a failure, the rolled-back task copies the real driver state into `actual_state`.

**D-018: Deleting a VM.** Delete runs forward only: destroy, undefine, delete the disk, mark `absent`. Only the last step marks the row absent, so the name and disk path stay reserved until the disk is really gone. A failed delete can be finished by sending DELETE again.

**D-019: Reconciler.** Every 30 seconds, the worker compares each VM on a `ready` host with the driver. It skips a VM that has an open task or whose lock is busy, and re-reads the driver state while holding the lock. A difference from the recorded actual state is copied in and logged. A difference from the desired state creates a corrective start or stop task. The reconciler never calls a mutating driver method itself.

**D-020: VMs deleted behind our back.** If a domain disappears outside MiniHCI, the VM becomes `missing`. Nothing is recreated automatically, because the operator may have removed it on purpose. They can delete the row or recreate the VM.

## Scheduling and migration

**D-021: Metrics.** `/metrics` is computed from the database when it is scraped, because tasks run in other processes and in-process counters would miss them. Histograms are recomputed each time, so they shrink if task rows are ever deleted.

**D-022: Placement.** Placement is a pure function. A host qualifies if it is `ready` and the VM fits in its memory and in 80% of its vCPUs, counting what is allocated, not measured load. Among qualifying hosts it picks the one with the least free memory left (best fit), with ties going to the lowest ID. If nothing fits, the API returns 409 with no rows created. A global advisory lock stops two creates from taking the last slot. Scheduler settings are one row in `scheduler_config` and are changed through a task like everything else.

**D-023: Host metrics.** Each host reports CPU percent and used memory. A collector thread samples every 10 seconds, stores the rows in `host_metrics`, and deletes anything older than 24 hours. It writes no tasks, since a sample is an observation and not a change to desired state. Samples stop when the worker is down, which is acceptable because the rebalancer runs in the same worker.

**D-024: Live migration.** A `vm.migrate` task records a row in `migrations` with duration and downtime. Its steps are: check the destination and capacity, migrate, switch the VM's host, finish. If a crash lands after libvirt finished, retrying still succeeds but that migration has no timing. Rollback looks at where the domain really is and fixes the database to match, so a task can end `rolled_back` while its migration row says `succeeded`. The API rejects (409) a VM that is not running, one with an open delete or migrate, a destination equal to the current host, an unplaceable destination, and no capacity. Capacity is checked but not reserved, so a create that lands on the destination in the meantime can overcommit it.

**D-025: Rebalancer.** It is off by default. Every 30 seconds it reads only the database. A host is hot if its average CPU over the last 5 minutes is above 80%, with at least two samples so one spike does not count. It picks the VM and destination whose move gives the lowest projected peak load, with ties going to the smaller VM, and enqueues one migration at a time. A VM cools down for 30 minutes after any migration and a host for 10 minutes, tracked by looking at recent `vm.migrate` tasks. Per-VM load is estimated from vCPU share, since only host-wide CPU is measured. Locks are always taken in the same order (VM row, then the placement lock, then host rows) to avoid deadlocks.

**D-030: Unknown migration destination.** A body `host_id` that does not exist, was removed, or is not `ready` returns 409, the same as any unusable destination. 404 is kept for the VM in the URL.

**D-031: Config lock.** Changing scheduler config does not serialise with placement. The change is a single atomic update, so a placement sees either the old or the new settings, never a mix. A placement in flight may use the old limit; existing VMs are never evicted when the limit drops anyway.

## Libvirt driver

**D-026: The real driver.**
- `libvirt-python` is an optional extra, imported lazily, so the default install and tests do not need it.
- Disk operations try `libvirt_storage_uris` in order, starting with `qemu:///system` on the NFS server machine, and fall back to the next URI after any storage error or a 30-second timeout. A failed precondition (disk already exists, base image missing) is not retried elsewhere. Pools that do not match `image_root` and `storage_root` are an error and are never redefined.
- `host_stats` takes two CPU samples 0.5 seconds apart on first use and never returns null.
- Domain states map as: running, blocked, shutting down and pmsuspended are `RUNNING`; shutoff and nostate are `SHUT_OFF`; paused is `PAUSED`; crashed is `CRASHED`. The paused or crashed reason is stored in `vms.state_reason`. A VM paused on an I/O error is flagged unhealthy and left for an operator.
- `vm.start` resumes a paused domain and restarts a crashed one, and the reconciler does this for crashed VMs and for ones paused by a user. HA treats paused and crashed VMs as restartable. A guest that keeps crashing is restarted on every pass, with no back-off.
- Migration downtime can be null when libvirt's job stats lack it.
- Connection handling closes cached connections carefully (unregistering the close callback first) to avoid deadlocks inside libvirt.

## High availability

**D-027: Heartbeats.** Every 5 seconds each host gets a 3-second ping. After 3 misses it is `suspect`, and after 30 seconds without a good heartbeat (and at least 3 misses) it is `dead`. Dead is measured from the last good heartbeat. The healthy status stays `ready`, so placement, the reconciler and the collector already ignore suspect and dead hosts. The 30 seconds leaves margin over the 15-second NFS lease. A host that answers again stays `dead` until its stale VM copies are cleaned up.

**D-028: HA restart.** A VM is restarted elsewhere only while its host is `dead`. The fence is checked at placement and again right before the start, which is the only step that could create a second running copy: if the old host answers that the domain is running, the task fails. After each heartbeat pass, `failover_once` finds running VMs on dead hosts, skips locked ones and ones with open tasks, places them, and enqueues `vm.ha_restart`. A VM that fits nowhere is shown as `pending_restart` and retried each pass. The restart defines the domain on the new host using the same disk, starts it (which may block until the dead host's NFS lease frees the image lock) and records the recovery time from the last good heartbeat. When a dead host returns, a `host.reclaim` task removes stale copies of VMs that now live elsewhere (only domains MiniHCI manages, see D-044) and then marks the host `ready`.

For a host without a power endpoint the main limit is that there is no power fencing (D-038 to D-040 add it for hosts that have one). "Dead" only means the control plane cannot reach the host. A partitioned but alive host keeps its VM and its NFS lease, so the disk is protected by NFS locking and QEMU image locking and not by MiniHCI. If those locks fail (for example NFS mounted `nolock`), two copies could write one disk. Real fixes would be power fencing, storage leases such as sanlock, or a host watchdog. Expected recovery is about 30 to 35 seconds, against a 60-second target.

**D-038: Power control.** A host can have a power endpoint, `power_uri` and `power_id`, and the driver has `power_off` and `power_status` for it. The libvirt driver destroys the domain named `power_id` on `power_uri`. In the lab that is the laptop's `qemu:///system`, standing in for a BMC. The fake driver models a power endpoint and a partitioned host that is still alive. Because the lab "BMC" runs on the same machine as the control plane, a cut between the two cannot be shown.

**D-039: Fencing.** One `host.fence` task per host per outage, where an outage is identified by the host's last heartbeat. The task powers the host off, waits until the endpoint says it is off, and records the result in `host_fences`. It only runs for hosts that still do not answer, and it checks that again under the host lock, because a dead host that starts answering keeps the status `dead` until it is reclaimed. For a host with a power endpoint, HA restarts and non-forced DR failovers need a fence for the current outage, and an unreachable host no longer counts as fenced. A failed fence is retried every `fence_retry_s`, and the VMs wait as `pending_restart`. `POST /hosts/{id}/fence/confirm` lets an operator record a fence by hand after checking that the host is off. Fencing adds about a second to recovery. A broken power endpoint blocks restarts until someone confirms, which is the price of never having two writers.

**D-040: Hosts without a power endpoint.** They behave as before and rely on D-028. `tests/test_split_brain.py` has a test that keeps the gap visible.

**D-044: Reclaim removes only managed domains.** `host.reclaim` used to treat any domain without a row in `vms` as stale. On the lab that undefined the KVM guests that act as hosts, because the laptop's libvirt holds those too. Now a domain is removed only if a `vms` row with that name exists and no row puts it on this host. A name without a row is skipped and logged as `unmanaged_domain_skipped`. A leftover whose row was hard deleted is no longer cleaned up, so the operator removes it. Amends D-028.

## Interfaces

**D-029: CLI.** A Typer app over httpx that only talks HTTP. The URL comes from `--api`, `MINIHCI_API` or `http://localhost:8000`. `--json` prints the raw response, and `--wait` blocks until a task finishes. Exit codes: 0 success, 1 request rejected, 2 task failed or rolled back, 3 API unreachable or 5xx, 4 wait timed out.

**D-032: Authentication.** An optional shared bearer token (`MINIHCI_API_TOKEN`). If unset, the API is open. If set, every router needs it, and `/healthz` stays open. There are no users, no rotation and no TLS, so keep it on a trusted network or behind a proxy.

## Disaster recovery

**D-033: The DR site.** DR hosts are ordinary hosts registered with `site='dr'`. Placement, migration, the rebalancer and HA never use them. Replicas and failover disks live in one directory, mounted at the same path on every machine. In the lab, both "sites" are one physical machine and one NFS server, so this simulates a site loss and would not survive a real one. The control plane is not replicated.

**D-034: Replication method.** Each replica is one libvirt push backup of the VM's disk into a qcow2 file that MiniHCI creates first: a blank file for a full copy, or an overlay on the previous replica for an incremental one, so every chain is bootable as it stands. A full copy is taken first, when the chain reaches `retention`, or when the previous checkpoint is missing (after a migration or HA restart, since checkpoints do not travel with the domain) or the last attempt was a failed incremental. Only running VMs on `ready` primary hosts are replicated.

Probing real libvirt showed a few surprises. Aborting a backup mid-way leaves its checkpoint behind, so the driver waits for the job to end and then deletes the checkpoint. Undefining an inactive domain that has checkpoints fails unless the checkpoint-metadata flag is passed, so the driver always passes it. Scanning the DR directory can fail transiently right after another host writes to it, and retrying clears it; the cause is unconfirmed.

**D-035: Retention.** The newest `retention` replicas and their backing ancestors are kept, and older ones are deleted children first. Their rows stay as `pruned` so RPO history remains. At most `2*retention - 1` files exist per VM. There is no qcow2 merge, because no libvirt API does that for files not attached to a domain. Deleting a VM leaves its replicas behind, and there is no purge command yet.

**D-036: Scheduling and RPO.** A replicator thread enqueues a replication when the last snapshot is older than `interval_s`, and backs off 60 seconds after a failure. Lag is the time since the last snapshot. Achieved RPO is the worst gap between a replica becoming usable and the previous snapshot over the last 24 hours. A VM is within target if both are at most the interval plus 30 seconds. That slack ignores backup duration, so a full backup longer than about 25 seconds can look out of target on a healthy system. At most `worker_threads - 1` replications run at once, so a worker stays free for HA and failover.

**D-037: Failover.** The VM's host must be `dead` unless `force` is given, and the task re-checks the fence under lock. The DR copy boots from a fresh overlay on top of the chosen replica, so the replica chain stays intact. Afterwards the VM row points at the DR host, protection is disabled, and HA leaves the VM alone. Data loss is reported as a lower bound, measured from the primary's last heartbeat. A VM the user stopped is refused with 409. A leftover domain on the old primary is undefined on a best-effort basis. Writes after the last replica are lost by design. Going back to the primary site is D-042.

**D-041: Reverse replication.** Once a VM runs on a DR host it can be protected the other way. Those replicas go to `primary_replica_root` (`/srv/minihci/replicas`, pool `minihci-replicas`), which is mounted at the same path on every machine, like D-033. `replicas.dest_site` says where a replica went, `dr` for forward and `primary` for reverse, and older rows read as `dr`. This replaces the rule in D-034 that only VMs on a ready primary host are replicated. A forward failover only ever considers `dr` replicas.

**D-042: Planned failback.** The steps are: pause the DR guest, take a last incremental backup, destroy it, build an overlay on that replica, start it on a primary host, switch the VM row, and undefine the DR domain on a best-effort basis. Nothing is lost because the guest is paused before the last sync. Before the switch, undo resumes the DR guest; after it, undo refuses. Reverse protection is switched off afterwards and forward protection is not turned back on, the operator does that. The new disk stays an overlay on the reverse chain and is never flattened, so that chain has to stay where it is. Every run is a row in `dr_failbacks` with `failback_ms` and `data_loss_s`. A probe on the lab confirmed that libvirt backs up a paused domain and that the last write is in the backup.

**D-043: Chains and pruning per direction.** Chains and pruning are scoped by VM and `dest_site`, so a forward replica is never the base of a reverse one and pruning one direction leaves the other alone. A replica that is the VM's current disk, or one of its ancestors, is never pruned, so a running guest cannot lose its backing chain. Amends D-035.

**D-045: A stuck replication never blocks a fenced restart.** On the lab an open `vm.replicate` on a fenced host held the VM lock with host calls that never returned, and the restart queued behind it. Now failover ignores open `vm.replicate` tasks when it checks for open work on a VM. Every replicate step that calls the source host (`plan`, `backup`, `trim_checkpoints`) runs its calls in a thread and looks at the host once a second. When the host is marked `dead` the step fails and the normal rollback releases the lock. `record` and `prune` do not call the source host, and aborting `record` could delete a finished replica, so they are not watched. When a step is aborted, a cancel flag stops the abandoned thread after the call already in flight, and anything it leaves behind is removed by the next replicate's prune. A replicate therefore ends about a second after its host is marked dead. This replaces the old rule that an open replicate blocks failover and HA.
