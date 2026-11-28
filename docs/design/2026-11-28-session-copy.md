# Session copy

Date: 2026-11-28. Status: accepted.

## Intent

A consumer wants one user to hand a conversation to a colleague in the same tenant, so the colleague can continue
it with the agent. The colleague gets their own copy: a new session in their own profile, which runs in their own
sandbox and is theirs to rename, continue or delete. The original is never changed.

keel owns the transcript, so the copy happens inside keel: the transcript never passes through the consumer, image
blobs and compaction state copy exactly, and one transaction makes it all-or-nothing. The consumer copies its own
state (files in the profile's mount, its own records) around this call.

## API

```
POST /v1/profiles/{profile_id}/sessions/{session_id}/copy
{"to_profile": "<profile>", "session_id": "<new id>", "kind": "<kind>"?, "rewrite": [["<old>", "<new>"], ...]?}
→ 201 {"session": <session>, "message_ids": {"<source message id>": <new message id>, ...}}
```

- Both profiles must exist and belong to the caller's tenant. A missing session, a missing target profile and a
  profile of another tenant all answer 404 (`session_not_found` / `profile_not_found`), like every other route.
- 409 `session_busy` while the source session has a run queued, running or stopping (the copy would miss its turn).
- 409 `session_exists` when the new id is taken under any profile.
- 400 `invalid_input` for a bad id or kind, or a bad `rewrite`: at most 8 pairs of 1–1,024 characters each, with no
  quote, backslash or control character (the pairs are applied inside JSON text, where those would need escaping).
- The target profile must be admitted (not being deleted).

`message_ids` lets the consumer re-link records it keeps per message (for example which run wrote which message).

## What is copied

| Copied | Not copied |
|---|---|
| Title (freed as `title (n)` when the target uses it) and its source | Runs and run events |
| `created_at`; `last_active_at` is the copy time, so it tops the target's list | The frozen system prompt, provider, model and tool list: the target's next run builds its own from its own profile |
| Kind (the request's, else the source's) | Context-token bookkeeping and a failed-compaction mark |
| Every message in order, inactive ones included, with its active flag, text and image parts and tool calls | Reasoning items: opaque to all but the provider and model that made them, and replaying foreign ones has made providers fail |
| Each referenced image blob, under a new blob id owned by the target | Memory entries and changes, observations, learned-skill evidence, feedback, reviews and dreams |
| The compaction summary, its head/tail and the pruned marker, re-pointed at the copied messages | |
| The terminal's cwd | |
| History-search rows for the copied user and assistant messages, under the target profile | |

Copied messages have no `run_id`; the runs they came from belong to the source profile.

## Self-references

A conversation names its own place: tool calls run `ls <workdir>/<session>/charts`, tool results print paths, the
summary and the cwd repeat them. In the copy, every occurrence of the source session id in text parts, tool-call
arguments, the summary and the cwd becomes the new id. Session ids are unique opaque strings, so a plain replace is
safe. Then each `rewrite` pair is applied in order to the same fields. keel does not know a consumer's mount layout;
a consumer whose paths also name the profile (for example a per-profile mount root) passes that prefix as a pair.

Files the agent wrote are not keel's: the consumer copies them into the target's mount itself, under the new id.

## Concurrency

Both profiles' advisory locks are taken in sorted order, so two copies in opposite directions cannot deadlock, and a
profile deletion fence waits for the copy or refuses it. The busy check and the copy are in the same transaction.

## Tests

`tests/test_session_copy.py`: the copy round trip (messages, active flags, blobs, tool calls, summary ids, cwd,
rewrites, reasoning dropped, source byte-for-byte unchanged), title freeing, the search index, every refusal writing
nothing, and the API's status codes, including a second tenant's key.
