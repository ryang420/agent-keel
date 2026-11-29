# Session kinds the memory review skips

Status: proposed for 0.8.0 (2026-11-29).

## Goal

The background memory review (cross-session memory design §4) reads a session's new messages and saves what a user
said about themselves and what the assistant learned about the environment. It trusts a message with role `user`
as the user's own words.

A consumer that runs background jobs through a person's profile (session kinds design) writes those jobs' user
messages itself: a procedure, file paths, the skill to open. The review takes that text for the person's
instructions and saves it to their memory. In practice such entries restate the consumer's own job prompts, fill the
memory budget (a profile's `memory` store holds 2200 characters), push out what the person actually taught, and go
stale when the consumer changes its prompts.

A profile gets a list of session kinds the review never reads.

## API

`PUT /v1/profiles/{p}` takes an optional `memory_review_skip_kinds`: a list of session kinds (each matching the
session kind pattern `^[a-z][a-z0-9_-]{0,31}$`), at most 16, no duplicates. Omitted or `null` is the empty list, like
every other omitted profile field. Anything else is 400 `invalid_input`. The response echoes it.

A profile may set it with `memory` off; it then has no effect until `memory` is turned on.

## Behaviour

- A completed run in a session whose kind is listed does not extend the session's unreviewed range, so it never
  becomes a review job.
- Saving a profile removes the unreviewed ranges and the pending or failed review jobs of its sessions whose kind is
  listed. A review already running finishes; it read its range before the change.
- A session given a listed kind later (`PATCH …/sessions/{s}` or a run's `session_kind`) may still hold an
  unreviewed range; the queue step never turns a range of a listed kind into a job, and the profile's next update
  drops it.
- Sessions without a kind are always reviewed.
- Only the background review is affected. In a skipped session the model still sees memory and may still call the
  `memory` tool when the person asks; the session stays searchable with `session_search`; with `learning` on, its
  turns record no observations, because observations come from the review.

## Schema

Migration 16 adds `profiles.memory_review_skip_kinds TEXT NOT NULL DEFAULT '[]'`, a JSON list like `skills`.
Existing profiles skip nothing.

## Not in scope

- Skipping individual runs. The review works on a session's message range, so a mixed session would still be read
  around a skipped run; a consumer that needs this gives such work its own session kind.
- Telling the review which user messages a consumer wrote. A consumer that sends person-written and consumer-written
  messages in one session keeps the review on for it.
