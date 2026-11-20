# MailOps production release review

The currently prepared package is `staged-v11`. Its verified release digest is `6a256d62fee9239dd543c278d56adc8bcd5e18d79d9f590a34c426aeb6e65787`. The read-only review digest is `09489f6f38320edce8aa5c193c57f3afccb0dc55c8066adacf51a5873a881075`. These values identify this package and review, not owner authorization. They must be regenerated after any change.

From the candidate directory, inspect them without deploying:

```sh
/opt/homebrew/bin/python3.12 scripts/prepare-release.py verify release-review/staged-v11
/opt/homebrew/bin/python3.12 scripts/deploy-approved.py release-review/staged-v11
```

The review lists the existing launchd jobs to be stopped and restarted and four proposed jobs: the dispatcher and three Codex handoff receivers. It describes the target, backup, pre-activation restoration and post-activation recovery boundary. Codex receives message previews through its configured provider; its output is a draft for human review. Outlook synchronization is intended to remain read-only.

The installer is implemented in the candidate, not yet installed or exercised against live launchd services. Its automatic restoration covers caught failures before activation. After activation begins, the current database must be preserved. The candidate offers an owner-reviewed forward-recovery command using the same staged release; older-code rollback still needs compatibility verification. The old snapshot must not overwrite later work. An exact-v9 synthetic rehearsal, before the v10 recovery-message change, restored prior code and data after a pre-activation failure and preserved a new write after a failed activation. Service controls and disk-space checks were simulated. Isolated tests and a synthetic handoff do not establish a successful live deployment or end-to-end recovery.

A fresh live online backup passed an integrity check. Details are in `../../mailops-live-backup-review/BACKUP-INFO.md`. The live database already has migrations 18 and 19 from an unconfirmed source. The older nightly snapshot must not replace current data.

The owner confirmed hearing a synthetic dispatcher sound while listening. The macOS banner and scheduled production alert delivery remain unverified. The release also needs enough free space for the installer snapshots and reserve. Complete the exact-release rehearsal and resolve these gates before requesting explicit owner approval of the final review. Approval is not inferred from this file or an agent's statement.

The exact v11 package was rehearsed against a temporary copy of the verified backup on LaCie. The restored database matched the original SHA-256, and the temporary copy was removed. LaCie-specific metadata workarounds were needed; live service control and macOS metadata were not exercised.
