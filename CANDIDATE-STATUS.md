# MailOps reliability candidate

This directory is an isolated candidate. It is not the installed production release. Preparing it does not authorize deployment.

The candidate includes classifier and database-lock changes, invoice source evidence, a local urgent queue, and handoffs containing source IDs. The staged dispatcher submits a generic macOS notification and sound, retries open alerts, and wakes mapped launchd receivers. The receivers invoke Codex in an ephemeral read-only session and save a draft requiring human review. A synthetic handoff was processed by a real Codex subprocess, but the launchd wake-up is not installed or verified in production.

On November 6, the owner confirmed hearing the sound from a synthetic alert through the full dispatcher while listening. Earlier unattended tests were not heard or seen. The macOS banner and a scheduled production alert remain unverified; a subprocess return alone is only submission.

The candidate installer is wired through `scripts/deploy-approved.py` and `scripts/deploy-mailops.sh`. It verifies a digest, stops configured services, checks database holders, checkpoints and snapshots SQLite, stages migration, replaces files, and runs smoke checks. Before activation it attempts to restore the prior files and database on failure. After activation begins it preserves the current database and requires operator recovery, because restoring an old snapshot could discard new work. These procedures have been exercised in isolated tests, not on live services. They do not prove recovery from abrupt termination.

A fresh online backup was taken and checked; see `../mailops-live-backup-review/BACKUP-INFO.md`. The live database unexpectedly acquired candidate migration records 18 and 19 during an earlier test period, and the source remains unconfirmed. Do not overwrite it with the older nightly snapshot.

The guarded test run for the v9 candidate reported 478 tests with one loopback socket error under the sandbox; the affected test passed separately with loopback access. The complete suite did not pass in a single run. The guarded runner limits Python test access to the live SQLite path, but is not general operating-system containment. The exact v9 payload was rehearsed with a small synthetic SQLite database: a pre-activation failure restored prior code and data, and a simulated write during failed activation remained present. Service controls and the disk-space check were simulated. This is not a production-scale rehearsal, post-activation recovery, or live pilot.

`release-review/staged-v11` verified on November 5, 2026, with release digest `6a256d62fee9239dd543c278d56adc8bcd5e18d79d9f590a34c426aeb6e65787`. Its read-only deployment review has digest `09489f6f38320edce8aa5c193c57f3afccb0dc55c8066adacf51a5873a881075`. Reverify both after any change. Neither digest is an approval.

Remaining gates include sufficient disk space, an exact-release rehearsal, verified owner alert delivery, explicit owner approval of the final review, and a live pilot covering sync, handoff, invoice evidence, digest and recovery. Outlook must remain read-only. See `release-review/REVIEW.md` for the current review commands and scope.

A simulated launchd test also verified that retrying a partially failed `MacServices.start()` within the same process skips jobs that already started. The production command exits on activation failure; the current candidate has a separate forward-recovery command, which still needs live verification.

The exact v10 staged payload was also rehearsed with a small synthetic database. A pre-activation failure restored prior code; a failed activation followed by a simulated same-process service retry preserved a new write and passed SQLite integrity checking. Disk-space and service controls were simulated. The current candidate includes a separately reviewed forward-recovery command for restarting missing jobs without replacing the database. It has only isolated tests.

The macOS database-holder probe was tested against a temporary file and a real child process. It detected the open handle and reported clear after the child exited. This does not establish visibility of every possible live writer or prove live service shutdown.

On November 5, 2026, the exact v10 payload was rehearsed against a temporary LaCie copy of the verified live backup. Migration completed and the restored database matched the source SHA-256 `96ee16c4d10b9df9cbdc186c2efff06dd40d7e6692fc164909ce6e55b381878b`. The temporary directory was removed. LaCie metadata sidecars required test-only workarounds; macOS metadata, real service control, post-activation recovery and the live pilot were not verified.

A static inspection of the installed runtime on November 5 found that its `SCHEMA_MIGRATIONS` ends at version 15, while the verified backup is at version 19. Its initializer takes the schema setup path when the database version differs from its expected version. Compatibility and behavior of restoring that code against a newer database require testing; do not treat a code-only rollback as established safe.

A synthetic compatibility check initialized the installed version-15 code against a separate schema-19 database containing a post-activation marker. Initialization returned successfully, the schema remained 19, the marker remained present, and SQLite integrity was OK. This narrow check does not establish that all old-code workflows are compatible with the newer schema or that code-only rollback is safe.

The v11 candidate includes a separately reviewed forward-recovery command. It records the services intended for activation, verifies that the installed files match the staged release, and starts missing services without replacing the current database. Isolated tests cover partial activation, preservation of a new write, modified-code refusal, owner confirmation and already-running services. It is not a tested live recovery or a rollback to the older code.

The v11 guarded full suite ran 485 tests; one loopback-dependent test failed because the sandbox denied socket binding. That test passed separately with local loopback access.

On November 6, the exact v11 staged payload was rehearsed against the authorized temporary LaCie copy of the verified backup. Migration completed and the restored database SHA-256 matched the source (`96ee16c4d10b9df9cbdc186c2efff06dd40d7e6692fc164909ce6e55b381878b`). The temporary external copy was removed. Live service control and macOS metadata were not tested.

An isolated recovery test also resumed from the persisted release receipt in a separate Python process and verified that a write made during failed activation remained in the database. Service control was simulated.

On November 6, a new online backup attempt timed out after five minutes while production continued running. The partial snapshot was removed. The prior verified backup remains available, but it is a point-in-time copy and must not replace newer live data. The installed nightly job had previously refused to run due to low disk space.

A temporary launchd interval job using a synthetic database submitted the dispatcher alert successfully and was unloaded and removed. The owner did not hear that scheduled sound; the owner subsequently asked to stop sound diagnostics and focus on deployment and recovery.

On November 6, the owner approved and ran v11. Activation started all reviewed jobs, but the installer recorded `recovery_required` after dashboard health checks timed out. A later local health request returned HTTP 200 in 14.7 seconds; its endpoint built a full supervisor overview. The release snapshot at `~/Library/Application Support/GestionVeloraMailOps/var/release-backups/mailops-release-yrd9kr74/mailops.db` contains schema 19 and 8,974 messages. Do not overwrite the current live database with this snapshot.

The v12 candidate replaces the full supervisor overview in the health endpoint with a company lookup and raises the health timeout to 15 seconds. The equivalent read-only company lookup took 0.014 seconds on the live database. Isolated health, release and recovery tests passed. The v12 package is not approved or deployed.

The exact v12 payload completed an isolated LaCie rehearsal: its restored database matched the previously verified backup SHA-256, and the temporary copy was removed. LaCie metadata and live service control were not tested. All installed files were subsequently checked against the approved v11 proposal and matched. The v11 receipt remains `recovery_required`; v12 requires a new owner approval.
