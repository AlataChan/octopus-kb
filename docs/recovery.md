# Manual Transaction Recovery Guide

> **Upgrading a vault that v0.6.1 touched, or any synced vault: finish syncing first.**
> Before you run `octopus-kb recover` for the first time, let every sync client finish delivering `.octopus-kb/audit/`, `.octopus-kb/txn/` and `.octopus-kb/apply-log.jsonl` on every replica.
> Recovery can only judge the evidence present locally. If a later attempt's audit and its apply-log entry have not arrived yet, recovery cannot tell a committed retry from a first interrupted apply, and it may roll the page back.
> Records that arrive later do **not** restore the live text.
> - **Legacy bare folders** (`.octopus-kb/txn/<id>/`, written by v0.6.1): the committed bytes survive under `.octopus-kb/legacy-quarantine/<id>.<n>/new/`. Keep that folder until you have checked the live pages.
> - **Attempt folders** (`.octopus-kb/txn/<id>.a<N>/`, written by v0.6.2 and later): no copy is kept. Before recovering, save an independent copy of the whole vault, including `.octopus-kb/`, outside it.

When an `apply` or `recover` run stops mid-flight, normal crash recovery uses the CLI's shell-safe command form:

```sh
octopus-kb recover --vault <vault> -- <id>
```

`octopus-kb` refuses automatic cleanup or rollback whenever evidence is incomplete, ownership is unproven, or an unexplained transaction folder exists. These refusals preserve evidence so a partially synced replica or crash during cleanup cannot discard the only rollback backup.

Typical refusals that lead here:

- `txn_superseded:<id>@a<N>` / `legacy_txn_superseded:<id>@a<N>` — a `pending` audit (attempt-scoped `.octopus-kb/txn/<id>.a<N>/` uses `txn_superseded`; legacy bare `.octopus-kb/txn/<id>/` or `.octopus-kb/staging/<id>/` keeps the `legacy_txn_superseded` spelling) is contradicted by a valid `applied` record for `<id>` at the same or a later attempt (`a<N>`) in `.octopus-kb/apply-log.jsonl`, or by a later closed audit attempt.
- `apply_log_invalid_attempt:<id>` — a row matching `<id>` in `.octopus-kb/apply-log.jsonl` has a present `attempt` field that is not a positive integer (checked across all recovery branches — pending rollback and terminal cleanup, scoped and legacy layouts, every status — before any page mutation, deletion, or quarantine).
- `legacy_txn_ownership_unproven:<id>` — a legacy bare `.octopus-kb/txn/<id>/` folder failed byte-hash verification, is missing a required file, or has live `wiki/` pages that still reflect an active retry during `rolled_back` cleanup (real modifications where `before_sha256 != after_sha256` and created pages are checked; no-op modified pages where `before_sha256 == after_sha256` carry no evidence and are skipped).
- `legacy_txn_evidence_missing:<id>` — a `pending` legacy bare audit's `.octopus-kb/txn/<id>/` folder is completely missing (candidate copies may exist under `.octopus-kb/legacy-quarantine/<id>.<n>/`).
- `legacy_txn_ambiguous:<id>` — a bare `.octopus-kb/txn/<id>/` folder cannot be uniquely matched to one non-terminal audit.
- `orphan_transaction:<name>` — `.octopus-kb/txn/<name>/` has no matching audit record in `.octopus-kb/audit/`.
- `recovery_refused:<path>:backup_missing_or_corrupt` — a backup file required to roll back `<path>` is missing (including when candidate quarantined directories exist in `.octopus-kb/legacy-quarantine/<id>.<n>/`).
- `control_tree_unsafe:.octopus-kb/legacy-quarantine/...` — a symlink, non-regular file (such as a FIFO), or hard-linked regular file was found inside `.octopus-kb/legacy-quarantine/`.

---

## Step 0: Preparation (Always Do This First)

Before moving, restoring, or deleting any file:

1. **Pause local writers and let sync finish** — stop any running `octopus-kb` commands and editors so no new writes start, and wait until all sync clients (Obsidian Sync, iCloud, Dropbox, Syncthing, Git sync) finish syncing `.octopus-kb/audit/`, `.octopus-kb/txn/`, and `.octopus-kb/apply-log.jsonl` across every replica. Many partial-sync refusals (including `txn_superseded` and `legacy_txn_superseded`) clear automatically once current audit records and transaction files arrive, and normal `octopus-kb recover --vault <vault> -- <id>` will then succeed directly.
2. **Pause sync clients** — once every replica has finished syncing, pause sync clients before moving, restoring, or editing any files so intermediate manual repair steps are not propagated mid-procedure.
3. **Take a full backup** — copy the entire vault (including `.octopus-kb/`) to a location **outside the vault**.
4. **Inspect the audited staging path and attempt history** — inspect `.octopus-kb/audit/<id>*.json` (noting each record's `staging_path`, `attempt`, `status`, `cleanup_pending`, `file_hashes`, and `created_inodes`), `.octopus-kb/apply-log.jsonl`, `.octopus-kb/txn/`, and `.octopus-kb/legacy-quarantine/`, and compare live `wiki/` files against the audit records.

---

## Procedure by Case

### 1. Confirmed Terminal Transaction with Residual Folder (Incomplete Terminal Cleanup)

A crash during legacy terminal cleanup (`applied`, `rolled_back`, or `rolled_back_with_conflicts` with `cleanup_pending: true`) can leave a partial bare `.octopus-kb/txn/<id>/` folder missing an already-unlinked file. Automatic cleanup refuses because a missing file cannot prove ownership.

**Use this procedure ONLY when all of the following are confirmed:**

- The audit record is terminal (`applied`, `rolled_back`, or `rolled_back_with_conflicts`) and its `staging_path` is `.octopus-kb/txn/<id>`.
- No outstanding retry (`pending` attempt) exists on this machine or any other replica.
- You have independently verified the terminal audit against the live `wiki/` pages (for `rolled_back`, no modified page with a real change `before_sha256 != after_sha256` holds `after_sha256` — no-op modified pages where `before_sha256 == after_sha256` carry no evidence and are skipped — and no created page still exists with its recorded inode or hash; for `applied`, live pages match the applied state).

Steps:

1. Move the intact residual bare folder **outside the vault** for safekeeping (do not delete files inside it):

   ```sh
   mv "<vault>/.octopus-kb/txn/<id>" "/path/to/safekeeping/<id>"
   ```

2. Run recovery with the real vault path and proposal ID:

   ```sh
   octopus-kb recover --vault <vault> -- <id>
   ```

   This clears the `cleanup_pending` marker without modifying any `wiki/` page (the same path used when a terminal transaction's folder was already fully removed after completed cleanup).

3. Confirm no open transaction remains:

   ```sh
   octopus-kb inbox --vault <vault> --list --json
   ```

### 2. Verified Pre-Publication Orphan (`orphan_transaction:<name>`)

A crash during staging (before the pending audit JSON was published) can leave `.octopus-kb/txn/<name>/` containing `backup/` (and partial or no `new/`) with **no matching audit record**.

First confirm that the matching audit file is **not** simply delayed on another replica and that live `wiki/` pages are still in their pre-apply state.

- **If the matching audit exists on another replica:** do **not** move the folder out. Sync or restore the missing audit file into `.octopus-kb/audit/` and run:

  ```sh
  octopus-kb recover --vault <vault> -- <id>
  ```

- **If you have verified it is a genuine pre-publication crash (no audit exists anywhere and no commit happened):**
  1. Move the intact orphan folder **outside the vault** for safekeeping:

     ```sh
     mv "<vault>/.octopus-kb/txn/<name>" "/path/to/safekeeping/<name>"
     ```

  2. Verify the vault is unblocked (`octopus-kb inbox --vault <vault> --list --json` shows no `open_transaction`, and subsequent applies succeed).

### 3. Pending or Uncertain Transactions

If the audit status is **`pending`**, if ownership or replica state is **uncertain**, or if recovery fails with `legacy_txn_evidence_missing:<id>`, `legacy_txn_ambiguous:<id>`, or `recovery_refused:<path>:backup_missing_or_corrupt`:

- **Leave `.octopus-kb/txn/`, `.octopus-kb/audit/`, `.octopus-kb/legacy-quarantine/`, and `wiki/` untouched until you have verified the audited `staging_path`.**
- Do **not** delete transaction folders or hand-edit audit status fields. There is no generally safe automated shortcut.
- Obtain the matching complete evidence (`backup/`, `new/`, and current audit JSON files) from a trusted replica or backup. Remember that SHA-256 digests establish **content equality alone**, not which attempt produced a candidate copy; always verify provenance independently before restoring.
- Check the open `pending` audit's **`staging_path`** field and follow only the matching branch below:

  - **Bare legacy folder ONLY (`staging_path` is exactly `.octopus-kb/txn/<id>`):**
    The bare-folder restoration procedure below applies **only** to audits whose `staging_path` is literally `.octopus-kb/txn/<id>` (with no other non-terminal audit).
    1. If a candidate directory such as `.octopus-kb/legacy-quarantine/<id>.<n>/` is listed, independently confirm its provenance and verify the SHA-256 hashes of every file in `backup/` and `new/` against the `pending` audit's `file_hashes` (`before_sha256` and `after_sha256`).
    2. Only after confirming both provenance and an exact hash match (and keeping your external backup), copy or move that verified directory back to `.octopus-kb/txn/<id>` when no directory exists there.
    3. Run:

       ```sh
       octopus-kb recover --vault <vault> -- <id>
       ```

  - **Numbered attempt (`staging_path` is `.octopus-kb/txn/<id>.a<N>`):**
    - **Never** copy a quarantined directory (`.octopus-kb/legacy-quarantine/<id>.<n>/`) into the bare `.octopus-kb/txn/<id>` folder. Creating a bare `.octopus-kb/txn/<id>` folder beside a numbered attempt turns a missing-backup refusal into `legacy_txn_ambiguous:<id>`.
    - Restore independently verified evidence (such as a missing `backup/` file from a trusted replica or backup, confirmed by both provenance and SHA-256 against the `pending` audit's `file_hashes`) directly to the **exact audited numbered path `.octopus-kb/txn/<id>.a<N>/`** (for example, `.octopus-kb/txn/<id>.a<N>/backup/<rel_path>`).
    - Leave any candidate directory in `.octopus-kb/legacy-quarantine/<id>.<n>/` separate, then run:

      ```sh
      octopus-kb recover --vault <vault> -- <id>
      ```

### 4. Superseded Pending Audit or Invalid Apply-Log Row (`txn_superseded:<id>@a<N>`, `legacy_txn_superseded:<id>@a<N>`, `apply_log_invalid_attempt:<id>`)

Before any page mutation, deletion, or quarantine in **every** recovery branch — pending rollback and terminal cleanup (`applied`, `rolled_back`, `rolled_back_with_conflicts`), for both attempt-scoped `.octopus-kb/txn/<id>.a<N>/` and legacy bare `.octopus-kb/txn/<id>/` layouts — `octopus-kb` runs one shared log check (`_require_log_consistent`) that reads `.octopus-kb/apply-log.jsonl` with its strict byte-level reader:

- Every row matching `<id>` is validated regardless of row order or outcome; any present `attempt` value that is not a positive integer refuses with `apply_log_invalid_attempt:<id>`. (Rows without an `attempt` field and rows for other proposal IDs remain compatible.)
- For a `pending` audit of attempt `N`, if a valid `applied` log row has attempt `M >= N` or a later closed audit attempt `M > N` is visible, recovery refuses with `txn_superseded:<id>@a<M>` (or `legacy_txn_superseded:<id>@a<M>` for legacy layouts) and leaves every `wiki/` page, `.octopus-kb/txn/` folder, `cleanup_pending` marker, and audit record untouched.

This typically happens on a partially synced replica where an older `pending` audit arrived before a committed attempt's `applied` audit (`<id>.a<N>.json`), or where a row in `.octopus-kb/apply-log.jsonl` was edited or corrupted.

Steps:

1. **Do not** roll back, delete `.octopus-kb/txn/<id>.a<N>/` or `.octopus-kb/txn/<id>/`, or edit audit files.
2. **Let replicas finish syncing** so the current audit records (including `<id>.a<N>.json`) and an intact `.octopus-kb/apply-log.jsonl` arrive, then **pause sync clients**.
3. Run recovery again:

   ```sh
   octopus-kb recover --vault <vault> -- <id>
   ```

   Once the current `applied` audit and valid apply-log are present, recovery reports `already_applied`, preserves the committed pages, cleans up the attempt-scoped folder (or quarantines a legacy bare `.octopus-kb/txn/<id>/` folder), and clears `cleanup_pending`.
4. If `.octopus-kb/apply-log.jsonl` itself fails with `apply_log_torn` or `apply_log_invalid_attempt:<id>`, restore an untorn, valid copy from a trusted replica or backup before retrying recovery.

---

## Inspecting and Eventually Removing `.octopus-kb/legacy-quarantine/`

Starting in v0.6.2, `octopus-kb` **never** automatically deletes a legacy bare `.octopus-kb/txn/<id>/` folder (or any file inside it). Whenever terminal cleanup would have deleted a bare `txn/<id>/` folder (in full or in part), `octopus-kb` atomically renames the entire folder to:

```text
.octopus-kb/legacy-quarantine/<id>.<n>/
```

where `<n>` is the next free positive integer (`1`, `2`, ...), fsyncs both `.octopus-kb/legacy-quarantine/` and `.octopus-kb/txn/` (if present, including on retries after an interrupted move), and then clears `cleanup_pending`.

Key properties:

- **Not an open transaction:** Open-transaction scans ignore `.octopus-kb/legacy-quarantine/`, so quarantined legacy folders do not block new applies or normal work.
- **Control-tree checked:** `check_control_tree` validates `.octopus-kb/legacy-quarantine/` like other in-place control namespaces (refusing symlinks, non-regular files such as FIFOs, and hard-linked regular files inside it, all pointing to this guide).
- **Candidate hints only:** Recovery hints list only positive-numbered directories (`.octopus-kb/legacy-quarantine/<id>.<n>`) as candidates; non-directory entries and non-positive names are excluded.
- **Scoped folders unaffected:** New attempt-scoped folders (`.octopus-kb/txn/<id>.a<N>/`) still use validated deletion on terminal cleanup.

### How to Inspect

1. List quarantined folders and matching audits:

   ```sh
   ls -la "<vault>/.octopus-kb/legacy-quarantine"
   ls -la "<vault>/.octopus-kb/audit"
   ```

2. Check each `.octopus-kb/audit/<id>*.json` file to confirm every attempt for `<id>` is closed (`cleanup_pending` absent/false, no `pending` attempt).
3. If an audit ended in `rolled_back_with_conflicts`, inspect `.octopus-kb/legacy-quarantine/<id>.<n>/backup/` against your live `wiki/` pages and merge or confirm any conflicting edits.
4. Compare file digests (`shasum -a 256`) inside `backup/` and `new/` against the audit records to check content. Digests establish content equality only: two attempts that wrote the same bytes have identical digests, so establish which attempt a quarantined folder came from independently (replica history, timestamps, backups).

### When and How to Remove

Remove a `.octopus-kb/legacy-quarantine/<id>.<n>/` folder only after:

- All replicas are reconciled and no `pending` or `cleanup_pending` audit exists for `<id>`.
- All live `wiki/` pages (including any `rolled_back_with_conflicts` pages) are verified.
- You have an external backup of the vault.

Then archive or remove the verified folder manually:

```sh
mv "<vault>/.octopus-kb/legacy-quarantine/<id>.<n>" "/path/to/archive/"
# or, once archived and verified:
rm -rf "<vault>/.octopus-kb/legacy-quarantine/<id>.<n>"
```

Once all quarantined entries have been verified and removed, the empty `.octopus-kb/legacy-quarantine/` directory itself may also be removed (`rmdir "<vault>/.octopus-kb/legacy-quarantine"`).
