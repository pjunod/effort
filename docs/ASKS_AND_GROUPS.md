# Asks, groups and effort links

Three registry records that sit beside efforts:

- **Asks** (`A-…`): a decision, approval, action or fact a session needs from
  the user. Each ask holds exactly one question, and the CLI refuses the
  common ways a statement or a bundle of questions gets dressed up as one. All open asks across every
  effort are listed together in the CLI (`effort ask list`) and in the
  dashboard's **Asks** view, which also shows on the phone apps. **Needs you**
  holds blocking, unanswered asks. **Notices** holds optional input,
  decisions already taken, and answers awaiting an agent’s follow-through.
- **Groups** (`G-…`): a named set of related efforts with a goal and standing
  notes. An effort can belong to several groups.
- **Links**: typed edges between two efforts (`blocks`, `slice-of`,
  `follows`, `related`). Each link shows on both efforts.

Like reviews, asks and groups have their own revision counters and event log.
Writing one never bumps an effort's revision, makes an owner's next write
stale, or takes over a handed-off effort. All three share the registry
database, its write lock and its backups. Asks and groups also share its
operations table, so `--op-id` replay works the same as for efforts. Links
take no `--op-id`. They are idempotent by their content instead: recording
an identical live link returns the existing one, and removing a link that is
already removed succeeds.

## Asks

### Kinds

| Kind | Use it when | Answer |
|---|---|---|
| `decision` | You need the user to choose between approaches | One of 2–4 options |
| `approval` | You want a go or no-go on a step that meets an `only_you` reason, such as a permanent delete. Merging never does | One of 2–4 options |
| `action` | Only the user can do the thing (sign in, plug in a device) | `done`, `wont` or `agent` (you do it after all), plus an optional note |
| `info` | You need a fact only the user has | Free text |

### What makes an ask valid

`effort ask create` lists every problem it finds at once and records nothing
until they are fixed.

- **One question.** It must end with `?` and be a single sentence of at most
  300 characters. A `?` inside a URL is ignored; any other `?` before the end
  is refused. Two questions joined by "…, and when should I…", "…, should I
  also…" or "and should I…" are refused, as is a statement added after a
  colon or dash ("OK to merge — I already ran the tests?").
- **Asked directly.** A `decision` or `info` question must open with a
  question word or an auxiliary (which, what, should, can, do, is, will,
  may, ok…). An `approval` or `action` may also be a direct request
  ("Merge example/ci-fleet#91?"), but not a statement such as "I already
  deployed it?". No kind may describe the user in the third person, such as
  "the user decides…?", "owner merges…?" or any name in
  `effort config --user-name` (names match case-sensitively, so a name like
  Will does not catch "will"). Nouns such as "the user profile page" are
  fine.
- **Limits.** These are heuristics. They catch the common ways statements
  pass for questions, not every way. The agent protocol asks agents to write
  real questions regardless.
- **Choices say what follows.** A `decision` or `approval` lists 2–4 distinct
  options. Each has a short label (no `?`) and a `consequence`: what you will
  do if that option is picked. `info` takes no choices. An `action` uses the
  standard choices and requires `done_when`.
- **Recommendation and expiry.** Give every ask a `recommendation` and
  future `expires_at` with a timezone. Use `{option, why}` for decision,
  approval and action asks, and `{path, why}` for a free-text info ask.
  The path describes what to do with the fact still unknown. An action
  recommendation can be `agent` or `wont`. The user supplies `done`.
  Recommend a path that the agent has authority to take without an
  answer. For example, recommend holding a protected deploy pending
  permission while preparing the next release step.
- **Context stays short.** `context` is at most 1,200 characters. Longer
  background belongs in the effort's checkpoint or in a file listed in
  `references`.
- **Blocking is explicit.** Set `blocking: true` only when work must stop
  until the user answers. Only those open asks produce a badge or appear in
  Attention. Use `false` when you can advance the effort in the meantime.
- **Blocking asks say why only the user can answer.** `only_you` is required
  when `blocking` is true: `irreversible`, `outside` (new money, or people and
  public things outside the user's systems), `scope` (agreed scope or visible
  product behavior) or `user-only` (a fact, credential or physical action).
  If none applies, the agent decides and records the choice with `decided`.
- **Blocking asks take 30 seconds to read.** Question, context, options,
  recommendation and `done_when` total at most 150 words. The standard action
  choices and `references` are not counted. Notices and decisions already
  taken are exempt from this and from `only_you`. Both checks apply when an
  ask is created, so asks recorded earlier are unaffected.
- **No duplicates.** An open ask on the same effort with the same question is
  refused. To change an ask, create its replacement with `supersedes`.

### Lifecycle

```text
open ──answer──▶ answered ──ack──▶ (answered, acknowledged)
  │                 ▲
  ├──expiry or proceed──▶ defaulted ──answer (confirm or override)──┘
  ├──withdraw──▶ withdrawn
  └──(new ask with supersedes)──▶ superseded
```

- **At expiry.** The service timer selects the recorded recommendation
  and adds a `defaulted` notice, including the time and selection. CLI
  entry points also apply due choices when the dashboard is off. The
  owning session sees the path on its next resume. A room paused for that
  ask can continue. The fallback carries the agent's existing authority.
  An actual user answer is recorded separately.
- **Existing asks.** An open ask keeps any recorded deadline and fallback.
  A deadline that has already passed takes effect during the first sweep.
  An open ask without a deadline gets seven days from the initial update.
  The registry supplies a conservative fallback when one is missing or
  would require assuming an action is done.
- **Decided while the user was away.** For a choice you already made,
  use `decided: {option, why}` or record it with `effort ask proceed`.
  The notice can still receive a human answer. If an answer overrides a
  selection, reconcile the work and record authorized scope changes with
  `effort scope`.
- **Answers reach whoever continues.** The asking session receives the
  answer, or it goes to the effort thread if the session is unknown. Run
  `effort ask ack` after acting on it. The session can see unanswered
  blockers, notices, and outstanding answers on resume.
- **Finishing or deleting.** Completing an effort closes its current
  asks and notices, including stale blocking asks.
  Reopening the effort starts with a fresh inbox. Use `effort ask show`
  or `effort ask list --effort ID --status all` to inspect its past records.
  Deleting the effort removes its ask records.

### Checkpoint lint

A checkpoint, handoff or create whose `next` names the user prints a warning
when the effort has no open blocking ask. Names that count are "user", "owner" and any
name added with `effort config --user-name NAME`. Something like "Sam plugs
in the Apple TV" is an ask written as a statement. Record it with `effort ask create`.

## Groups

A group document holds `title`, `goal`, standing `notes` (constraints that
apply to every member, shown on each member's `resume`) and `members`.
Archiving a group hides it from listings without changing its members.

`effort group import-origins` creates one group for each traced `origin.key`
that does not have one yet, with the traced efforts as members. It is safe to
run again. A key that cannot be imported is reported and skipped, the rest
are still imported, and the command exits 1. A later `trace` with a key that already has a group adds the effort
to that group.

The group summary (`effort group show`, and the dashboard's Groups view) shows
for each member:

- status and criteria met / total
- stale flag
- blocking asks
- PRs from the PR audit
- the dashboard's live-session signal (dashboard only)

## Links

| Kind | From the source | From the target |
|---|---|---|
| `blocks` | Blocks E-… | Blocked by E-… |
| `slice-of` | Slice of E-… | Has slice E-… |
| `follows` | Follows E-… | Followed by E-… |
| `related` | Related to E-… | Related to E-… |

`blocks` and `slice-of` refuse cycles. Removing a link keeps it in the table
with who removed it and when. Deleting an effort removes its asks, its links
and its group memberships.
