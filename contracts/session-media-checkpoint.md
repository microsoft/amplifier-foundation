# Same-session image checkpoint contract

The Foundation image pipeline supports fresh root-session PNG/JPEG observations
and reopening that same session using the existing canonical `transcript.jsonl`.
It does not select or enable a host graph. The host remains responsible for real
tool-call identity, policy, original expiry and the final effective posthook result.

## Final-result and persistence order

1. Stage original bytes with `SessionMediaStore.ingest_sync` (or async `ingest`),
   using `image-bytes` or an actual Core `ToolResult` with `core-tool-result`.
   Original PNG/JPEG bytes are validated, not recompressed or resized.
2. Execute the actual participating Core `tool:post` chain through the installed
   `MediaHookBridge`. Only its complete final effective result can supply refs.
   Null, removed output, redaction, denial or an incomplete witness must not fall
   back to the original staged result. Do not rerun the tool.
3. Publish only the surviving final refs, or drop the staged observation. Asset
   publication is not canonical durability.
4. Save the effective filtered/sanitized canonical rows using the host's existing
   save. The reserved `experimental.media.v1` carrier contains only `refs`; the
   sanitizer preserves exact JSON data, including `expires_at: null`.
5. While holding actual session writer ownership, acknowledge the settled primary:

```python
from amplifier_foundation.session.checkpoint import (
    acknowledge_legacy_checkpoint,
    verified_checkpoint_refs,
)

# Construct the store with checkpoint_verifier=verified_checkpoint_refs.
receipt = acknowledge_legacy_checkpoint(
    session_dir, session_id=session_id, expected_messages=actual_saved_rows,
)
media_store.acknowledge_checkpoint(receipt)
```

The compatibility name `verified_media_checkpoint_refs` is also legacy-only.
It never loads another receipt format. A serialized kind string cannot select
different durability or reconstruct receipt authority.

## Source binding and reload

The receipt verifies the exact primary file identity/content and canonical rows
after file and directory durability barriers (POSIX fsync or Windows NTFS
FlushFileBuffers, as specified below). It refuses pending append, backup recovery, symlink or
parent traversal, changed source, ambiguous JSON and altered/forged receipts.
`iter_refs()` verifies identity, stamp, and full raw-byte SHA-256 (including
blank lines and non-ref rows) before yielding any ref; iterators must still be
exhausted so the late post-yield source-replacement check runs.
The store exhausts verification, flushes each referenced record and flushes their
shared directory once before binding acceptance or retiring any staging. A failed
record-directory flush leaves staging available for a later acknowledgement.

After the source verifier finishes, a durable, unexpired image's verified asset
and committed record own its original bytes. The writer can retire that
observation's matching temporary body and staging receipt. Interrupted cleanup
is retried by a later ACK of the same ref. Request-only, dropped, expired,
unverified or unrelated staging evidence is left alone. Cleanup does not change
model access, original expiry or the need for a fresh ACK after reopening.
On Windows, the staging directory must also flush before in-memory acceptance
is installed. If the entries have already been removed when that flush fails,
a later ACK repeats the staging directory barrier even with both entries absent.
Duplicate-stage retirement and identical publication retries likewise cannot
bypass a previously failed owned-directory barrier.

### Windows NTFS durability boundary (Option A)

Windows qualifies local fixed NTFS with native, no-reparse, handle-bound file
identity and a pinned ancestor chain. Owned media objects use protected
TokenUser/SYSTEM DACLs. Every written canonical file and every created or mutated
directory in the owned session/media subtree MUST flush via FlushFileBuffers.
An access-denied error on any such file or directory is fatal; it is not a
successful acknowledgement or publication.

Checkpoint acknowledgement flushes the canonical transcript file and session
directory, then walks upward through pre-existing ancestors. It stops only at
ERROR_ACCESS_DENIED on a pre-existing ancestor above the session root (for
example C:\Users or C:\ for a standard user). Other errors still refuse.
This explicitly scoped Windows boundary does not promise a volume-root flush
or survival of volume failure, and does not require administrator privileges.
POSIX file and all-ancestor fsync behavior is unchanged.

Windows checkpoint stamps bind volume/file identity, size, LastWriteTime and
CreationTime (`st_birthtime_ns`, or `st_ctime_ns` on Python 3.11). NTFS ChangeTime
can change during background OS/filter metadata work without any content change;
it is not a Windows checkpoint invalidation signal. Both `verify()` and exhausted
`iter_refs()` also check the full primary SHA-256, so restored timestamps do not
authorize changed bytes. POSIX stamps retain their existing ctime check.

Only scalar `receipt.verify()` facts may be journaled; private paths, callbacks,
seals and live receipts are not durable authority. Reopening the same media store
requires a fresh ACK of the actual primary before model access. Current source
policy and original expiry remain separately checked.

`MediaPreparedProvider` binds the exact private count/send object and live
provider/model/options to one request lease. The host must abandon unused requests
with `release_media_request` and close/aclose the wrapper on teardown. Hydrated
pixels are private request data, never canonical history or diagnostic payloads.

A read-only host can serve an original download after the worker closes using
`resolve_checkpointed_ref_for_source_read(ref)`. The ref must belong to this
store and have a previously acknowledged durable record. The host supplies a
current `source_read_verifier` that authorizes the exact ref for `purpose="download"`.
The store checks the record, expiry and grant around the verified byte copy.
This operation neither acquires writer ownership nor grants model replay.
An existing published-only transfer remains available on its separate authority.

## Deliberate limits

Legacy ACK and each source revalidation scan history: O(history), with one decoded
row resident, but no bound within one huge JSON row. Repeated refs and provider
checks can repeat that work. Binary buffering uses the same securely opened
no-follow primary descriptor; it adds no cache or reusable verification authority
and does not skip any source checks. This is not a bounded-append implementation or a
latency SLA. Durability uses qualified POSIX descriptors or the Windows NTFS
boundary above; the participating positive bridge ABI is
exactly Core 2.0.2 and assumes a cooperative, explicitly owned host graph.

No transcript-v2, conversion, migration, activation, child forwarding, fork,
adoption or package-transfer API is added by this extraction. Indexed provider
support facts use their own v2 schema; that is not a transcript layout. Existing
text-only/unqualified routes must remain honest about unavailable images.