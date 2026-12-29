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

## Capture

An eligible fresh authoring round gets its own empty handoff directory under
`<state>/roadmap-parking/handoff/`. The agent commits as it would before pushing, writes its PR
body to that round's `body.md` and the blocking diagnostic to `reason.txt`. If the handoff cannot
be prepared, capture is disabled for that round and the round still runs. After a round that
published nothing, the worker keeps the commit only if all hold:

- the checkout is clean and on this worker's `roadmap/<slug>-<worker>` branch, exactly one commit on
  the round's prepared base, changing only `TauCeti/` files;
- the body carries exactly one `tauceti-target` marker, counted as occurrences rather than distinct
  keys;
- the recorded designated area is a concrete roadmap: the round's pin or draw, or, when the agent
  chose the roadmap, the `Consumer roadmap:` line after an upstream switch or the target
  `Roadmap:` line. A wildcard such as `any` is never stored;
- the worker's own run of the `sources` phase (TauCetiTools, isolated Python; seconds, no build)
  fails, every output line is a recognised finding or progress line, and every cited file is a
  tracked library file on the base that the commit does not change.

It then stores `change.patch`, `body.md` and `record.json` under
`<state>/roadmap-parking/parked/<id>/`.

## Resume

At the start of an eligible round, before authoring, the worker takes at most one record due for a
recheck (hourly) whose designated area matches the round (any area when the round is unrestricted).
A goal fallback is restricted to the area it drew. Resume uses the scope already selected for the
round, not the area a later authoring draw chose for the ordinary prompt. A focused round has a
concrete area and resumes only that area. A default or `auto` round stays global after that draw.
A global round without a goal keeps to the current core selection: it resumes a parked record
whose designated area is core, or a non-core area whose README a current core roadmap links as a
prerequisite. Those links are rendered Markdown links in a prerequisite paragraph; code examples,
comparison references and `#fragments` do not change the destination. A global round does not
gain a further Fleet exception at resume time. `--all-roadmaps`, or a repository that marks no
roadmap core, leaves every area eligible. The effective skip list applies to both the designated
area and the target focus; an explicit pin still overrides the skip of that pinned area.
Without launching an agent it checks that no open or merged pull request carries the marker. A
truncated merged listing that cannot prove absence defers the record. A merged partial marker
does not complete the target, matching target-list semantics. The first eligible superseded
record ends the scan and the round authors fresh work. The worker then applies the patch detached
on the prepared base and requires exactly one new single-parent commit with a nonempty diff; a
clean replay that leaves main unchanged is retired as already integrated. It reruns `sources` and
takes the authoring claim. A claim-namespace lookup failure keeps the record and continues to
ordinary authoring. If any step fails, the checkout is restored exactly as prepared (the round
stops if that cannot be confirmed). If all pass, the commit gets a fresh local branch and the
agent runs `prompts/roadmap-resume.md`: full local verification on current `main`, then the usual
`git-safe-push` and `gh-safe-pr-create`. A Fleet refusal before the agent starts refunds that
launch. Damaged records are quarantined, not resumed.

## Limits and recovery

A record gets two agent launches and lives seven days. A refusal before the agent starts does not
count as a launch. Records that expire, run out of launches, no longer apply, are already on
main, are superseded by an open or merged pull request, or have been published move to
`<state>/roadmap-parking/expired/<id>/` with a `retired_because` field; damaged records move to
`<state>/roadmap-parking/quarantine/<id>/`. Nothing is deleted. To recover one by hand, `git am`
its `change.patch` on `main` and use its `body.md`.
