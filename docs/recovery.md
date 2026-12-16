# Manual Transaction Recovery Guide

When an `apply` or `recover` run stops mid-flight, normal crash recovery uses the CLI's shell-safe command form:

```sh
octopus-kb recover --vault <vault> -- <id>
```

`octopus-kb` refuses automatic cleanup or rollback whenever evidence is incomplete, ownership is unproven, or an unexplained transaction folder exists. These refusals preserve evidence so a partially synced replica or crash during cleanup cannot discard the only rollback backup.

Typical refusals that lead here:

- `legacy_txn_ownership_unproven:<id>` — a legacy bare `.octopus-kb/txn/<id>/` folder failed byte-hash verification, is missing a required file, or has live `wiki/` pages that still reflect an active retry during `rolled_back` cleanup.
- `legacy_txn_evidence_missing:<id>` — a `pending` legacy bare audit's `.octopus-kb/txn/<id>/` folder is completely missing (possibly already moved into `.octopus-kb/legacy-quarantine/<id>.<n>/`).
- `legacy_txn_ambiguous:<id>` — a bare `.octopus-kb/txn/<id>/` folder cannot be uniquely matched to one non-terminal audit.
- `orphan_transaction:<name>` — `.octopus-kb/txn/<name>/` has no matching audit record in `.octopus-kb/audit/`.
- `recovery_refused:<path>:backup_missing_or_corrupt` — a backup file required to roll back `<path>` is missing (including when quarantined evidence exists in `.octopus-kb/legacy-quarantine/<id>.<n>/`).

---

## Step 0: Preparation (Always Do This First)

Before moving, restoring, or deleting any file:

1. **Pause all writers** — stop any running `octopus-kb` commands, editors, and sync clients (Obsidian Sync, iCloud, Dropbox, Syncthing, Git sync).
2. **Reconcile all replicas** — wait until every replica finishes syncing `.octopus-kb/audit/` and `.octopus-kb/txn/`. Many partial-sync refusals clear automatically once current audit records and transaction files arrive, and normal `octopus-kb recover --vault <vault> -- <id>` will then succeed directly.
3. **Take a full backup** — copy the entire vault (including `.octopus-kb/`) to a location **outside the vault**.
4. **Determine whether another attempt exists** — inspect `.octopus-kb/audit/<id>*.json`, `.octopus-kb/txn/`, and `.octopus-kb/legacy-quarantine/`, and compare live `wiki/` files against each audit record's `file_hashes` and `created_inodes`.

---

## Procedure by Case

### 1. Confirmed Terminal Transaction with Residual Folder (Incomplete Terminal Cleanup)

A crash during legacy terminal cleanup (`applied`, `rolled_back`, or `rolled_back_with_conflicts` with `cleanup_pending: true`) can leave a partial bare `.octopus-kb/txn/<id>/` folder missing an already-unlinked file. Automatic cleanup refuses because a missing file cannot prove ownership.

**Use this procedure ONLY when all of the following are confirmed:**

- The audit record is terminal (`applied`, `rolled_back`, or `rolled_back_with_conflicts`).
- No outstanding retry (`pending` attempt) exists on this machine or any other replica.
- You have independently verified the terminal audit against the live `wiki/` pages (for `rolled_back`, no modified page holds `after_sha256` and no created page still exists with its recorded inode or hash; for `applied`, live pages match the applied state).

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

If the audit status is **`pending`**, if ownership or replica state is **uncertain**, or if a `pending` legacy transaction fails with `legacy_txn_evidence_missing:<id>` or `legacy_txn_ambiguous:<id>`:

- **Leave `.octopus-kb/txn/`, `.octopus-kb/audit/`, `.octopus-kb/legacy-quarantine/`, and `wiki/` untouched.**
- Do **not** delete transaction folders or hand-edit audit status fields. There is no generally safe automated shortcut.
- Obtain the matching complete evidence (`backup/`, `new/`, and current audit JSON files) from a trusted replica or backup.
- If the refusal message names a quarantined folder such as `.octopus-kb/legacy-quarantine/<id>.<n>`:
  1. Verify the SHA-256 hashes of every file in `.octopus-kb/legacy-quarantine/<id>.<n>/backup/` and `new/` against the `pending` audit's `file_hashes` (`before_sha256` and `after_sha256`).
  2. Only after confirming an exact match (and keeping your external backup), copy or move that verified directory back to `.octopus-kb/txn/<id>` when no other directory exists there.
  3. Run:

     ```sh
     octopus-kb recover --vault <vault> -- <id>
     ```

---

## Inspecting and Eventually Removing `.octopus-kb/legacy-quarantine/`

Starting in v0.6.2, `octopus-kb` **never** automatically deletes a legacy bare `.octopus-kb/txn/<id>/` folder (or any file inside it). Whenever terminal cleanup would have deleted a bare `txn/<id>/` folder (in full or in part), `octopus-kb` atomically renames the entire folder to:

```text
.octopus-kb/legacy-quarantine/<id>.<n>/
```

where `<n>` is the next free positive integer (`1`, `2`, ...), fsyncs both parent directories, and then clears `cleanup_pending`.

Key properties:

- **Not an open transaction:** Open-transaction scans ignore `.octopus-kb/legacy-quarantine/`, so quarantined legacy folders do not block new applies or normal work.
- **Control-tree checked:** `check_control_tree` validates `.octopus-kb/legacy-quarantine/` like other writable control namespaces (refusing symlinks and non-regular files inside it).
- **Scoped folders unaffected:** New attempt-scoped folders (`.octopus-kb/txn/<id>.a<N>/`) still use validated deletion on terminal cleanup.

### How to Inspect

1. List quarantined folders and matching audits:

   ```sh
   ls -la "<vault>/.octopus-kb/legacy-quarantine"
   ls -la "<vault>/.octopus-kb/audit"
   ```

2. Check each `.octopus-kb/audit/<id>*.json` file to confirm every attempt for `<id>` is closed (`cleanup_pending` absent/false, no `pending` attempt).
3. If an audit ended in `rolled_back_with_conflicts`, inspect `.octopus-kb/legacy-quarantine/<id>.<n>/backup/` against your live `wiki/` pages and merge or confirm any conflicting edits.
4. Compare file digests (`shasum -a 256`) inside `backup/` and `new/` if you need to verify which attempt a quarantined folder came from.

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
