# Parked roadmap commits

A roadmap round is all-or-nothing: whatever it leaves unpushed is discarded by the next round's
checkout preparation. Parking is the one exception, for a narrow case: the round's commit is
finished, but the shared local verification stops in its `sources` phase on a file the commit does
not change, a fault in the installed guard or in `main` rather than in the work. On 3–4 Dec 2026
two rounds were lost this way to a TauCetiTools guard that rejected `set_option doc.verso true`
already on `main`.

Code: `tauceti_worker/roadmap_parking.py`, wired into `work_units.do_roadmap`. Prompts: the
parking paragraph in `prompts/roadmap.md` (both variants) and `prompts/roadmap-resume.md`.

## When it applies

Only host (non-Bubble) roadmap rounds with no target list, `--source`, umbrella or cross-source
inventory, since those constraints are not re-checked when a parked commit resumes. A `--goal`
round whose lists branch is unavailable falls back to an ordinary round in one of the goal's
areas and resumes only parked work from that fallback area.

Capture also needs a concrete host area: a pin, a Fleet focus, a goal fallback, or the area a
default/`auto` round drew. An empty or `any` round leaves the choice to the agent and does not
park.

## Capture

An eligible fresh authoring round with a concrete host area gets its own empty handoff directory
under `<state>/roadmap-parking/handoff/`. The agent commits as it would before pushing, writes its
PR body to that round's `body.md` and the blocking diagnostic to `reason.txt`. If the handoff
cannot be prepared, capture is disabled for that round and the round still runs. Unused empty
handoff directories are removed at the end of the round. After a round that published nothing,
the worker keeps the commit only if all hold:

- the checkout is clean and on this worker's `roadmap/<slug>-<worker>` branch, exactly one commit on
  the round's prepared base, changing only `TauCeti/` files;
- the body is nonempty and carries exactly one `tauceti-target` marker, counted as occurrences
  rather than distinct keys;
- the recorded designated area is the concrete roadmap the host pinned or drew. The body is not
  parsed for an area. A wildcard such as `any` is never stored;
- the marker's target id passes the shared target-slug check;
- the worker's own run of the `sources` phase (TauCetiTools, isolated Python; seconds, no build)
  fails, every output line is a recognised finding or progress line, and every cited file is a
  tracked library file on the base that the commit does not change.

It then stores `change.patch` as raw `format-patch` bytes, a SHA-256 of those bytes, plus `body.md`
and `record.json`, under `<state>/roadmap-parking/parked/<id>/`. Records whose patch digest,
branch, head, citations or launch counter are damaged are quarantined.

## Resume

At the start of an eligible round, before authoring, the worker looks for parked records only when
the parked directory can be read and holds at least one record. An unreadable directory is logged
and the round authors fresh work. It takes at most one record due for a recheck (hourly). A goal
fallback is restricted to the area it drew. Resume uses the scope already selected for the round,
not the area a later authoring draw chose for the ordinary prompt. A focused or pinned round
resumes only records whose designated area is that pin. A global round without a goal keeps to
the current core selection: both the designated area and the target focus must be current core
areas. `--all-roadmaps`, or a repository that marks no roadmap core, leaves every area eligible.
A global round does not gain a Fleet exception or a README-prerequisite exception at resume time.
The effective skip list applies to both the designated area and the target focus; an explicit pin
still overrides the skip of that pinned area.

Without launching an agent it checks that no open or merged pull request carries the marker. One
merged listing is used for both the marker check and coverage. A truncated listing that cannot
prove absence defers the record and records the recheck time. Among records eligible for this
round's scope, the worker picks the one with the oldest `checked_at` (a missing time counts as
oldest; ties break by directory name). Every path that consumes the check updates `checked_at`.
A merged partial marker does not complete the target, matching target-list semantics. The first
eligible superseded record ends the scan and the round authors fresh work. The worker verifies
the patch digest, applies the patch detached on the prepared base with whitespace repair disabled,
and requires exactly one new single-parent commit with a nonempty diff that still changes only
library files. A clean replay is retired as already integrated only when the resulting tree equals
the prepared tree; any other successful topology is quarantined. It reruns `sources` and takes
the authoring claim. Holds for the designated area and focus are read before the resume branch is
checked out. A claim-namespace lookup failure keeps the record and continues to ordinary
authoring. If any step fails, the checkout is restored exactly as prepared (the round stops if
that cannot be confirmed). If all pass, the commit gets a fresh local branch and the agent runs
`prompts/roadmap-resume.md`: full local verification on current `main`, then the usual
`git-safe-push` and `gh-safe-pr-create`. The launch is charged when that resume is prepared. Only
an `AdmissionUnavailable` or `AgentLaunchUnavailable` raised before the agent process starts
refunds the attempt and restores the prepared checkout. A returned refusal, a guardian exit, or a
failure after the process starts stays charged; the two-launch cap and seven-day expiry bound
that cost. Damaged records are quarantined, not resumed. Older records whose stored area is a
wildcard are left for manual recovery. A patch digest is mandatory. If the saved head is not
available locally, the same-base tree comparison is skipped and the patch is replayed with the
digest and library-only checks. Citation plausibility beyond a non-blank library path, and a
fault-injected exception that misreports a started process as a pre-start failure, remain
documented limitations.

## Limits and recovery

A record gets two agent launches and lives seven days. Only a typed pre-start refusal raised
before the agent process starts is refunded. A returned refusal costs an attempt. Records that expire, run out of launches, no longer apply, are already on
main, are superseded by an open or merged pull request, or have been published move to
`<state>/roadmap-parking/expired/<id>/` with a `retired_because` field; damaged records move to
`<state>/roadmap-parking/quarantine/<id>/`. Nothing is deleted. To recover one by hand, `git am`
its `change.patch` on `main` and use its `body.md`.
