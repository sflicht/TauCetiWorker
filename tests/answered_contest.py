#!/usr/bin/env python3
"""A contest the engine found already answered is not re-offered from a stale watermark.

The github-state mirror can keep an integer `replies_through` that lags GitHub, while still
reporting the history complete. Survey then re-offers the same contest; the engine, reading
GitHub directly, returns unchanged. After that round the worker records the answered reply id
for this head, per worker and on the host, and selection plus dispatch honour it.

The record is a reply id, not a timestamp. A contest round that posts only some of the replies
writes no answered record, so an unanswered reply on another rubric stays offered.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fixtures.review_runtime_stub import install_runtime_stub

install_runtime_stub()

from tauceti_worker import activity, peer_claims
from tauceti_worker import work_units as wu
from tauceti_worker.activity import Round
from tauceti_worker.config import NoProgress
from tauceti_worker.review_state import Meta, ReviewState
from tauceti_worker.survey import Candidate, Counters, PRInfo, Survey

sv = __import__("tauceti_worker.survey", fromlist=["survey"])

HEAD = "a" * 40
OTHER = "b" * 40
STALE_THROUGH = 5099033119
ANSWERED_REPLY = 5100410476
NEWER_REPLY = 5100410477


def contest_row(reply_id, *, head=HEAD, through=STALE_THROUGH, rubric="api-design"):
    return {
        "pr": {
            "number": 10,
            "author": {"login": "science"},
            "headRefOid": head,
            "headRefName": "roadmap/work",
            "headRepositoryOwner": {"login": "science"},
            "headRepository": {"name": "TauCeti"},
            "labels": [{"name": "roadmap/Other"}],
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"context": "build", "state": "SUCCESS"}],
        },
        "review": {
            "meta": {
                "head_sha": HEAD,
                "runs": [{"verdict": "request_changes"}],
                "states": {rubric: "blocking_request", "reuse": "blocking_request"},
                "replies_through": through,
            },
            "markers": [],
            "rebase_heads": [],
            "contest": {"id": reply_id, "rubric": rubric, "created_at": "2026-12-30T12:00:00Z"},
            "issue_complete": True,
            "review_complete": True,
        },
    }


class AnsweredContest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = SimpleNamespace(
            wid="test",
            sbcache=root / "sb",
            store_dir=root / "review",
            state=root,
            home=root / "home",
            quota_cache=root / "quota",
            logdir=root,
        )
        self.gh = SimpleNamespace(
            repo="org/repo",
            open_prs=lambda: self.fail("survey must stay on the compact snapshot"),
            issue_comments=lambda *_: self.fail("survey must stay on the compact snapshot"),
            review_comments=lambda *_: self.fail("survey must stay on the compact snapshot"),
            fresh_claim_age=lambda *_: None,
            rebase_requested=lambda *_: False,
            add_reaction=lambda *_: True,
            remove_reaction=lambda *_: True,
            pr_view=lambda *_: {"headRefOid": HEAD, "isDraft": False, "state": "OPEN", "labels": []},
        )
        self.counters = Counters(self.cfg)
        self.rs = ReviewState(self.cfg, self.gh)
        for item in (
            patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://state.test", "TAUCETI_ROADMAP_SKIP": ""}),
            patch("tauceti_worker.survey.me", return_value="science"),
        ):
            item.start()
            self.addCleanup(item.stop)

    def review_survey(self, rows, counters=None):
        with patch("tauceti_worker.github_state.read_survey", return_value=(True, rows)):
            result = sv.survey(
                self.cfg,
                self.gh,
                ReviewState(self.cfg, self.gh),
                counters or self.counters,
                stages=["review"],
                selected_roadmap="auto",
                cached_only=True,
            )
        return [(c.pr, c.contest, c.contest_reply_id, c.reason) for c in result.reviewable.actionable]

    def offered_contest(self, reply_id, **kwargs):
        return self.review_survey([contest_row(reply_id, **kwargs)])

    def clean_board(self, *, through=ANSWERED_REPLY, states=None, head=HEAD, provenance="fresh"):
        return Meta(
            {
                "head_sha": head,
                "replies_through": through,
                "states": states or {"api-design": "blocking_request", "reuse": "blocking_request"},
            },
            provenance,
        )

    def drive_contest(
        self,
        *,
        changed,
        reply_id=ANSWERED_REPLY,
        rubric="api-design",
        outcome=None,
        log_lines=None,
        board=None,
        counters=None,
    ):
        recorded = []
        board = self.clean_board() if board is None else board
        w = SimpleNamespace(
            gh=self.gh,
            cfg=self.cfg,
            counters=counters or self.counters,
            rs=SimpleNamespace(
                review_rounds=lambda *_: 1,
                bust=lambda _: None,
                gh_meta=lambda pr, force=False: board,
            ),
        )
        candidate = SimpleNamespace(pr=10, head=HEAD, contest=rubric, contest_reply_id=reply_id)
        lines = ["review preparation check: unchanged:completed (0.010s)"] if log_lines is None else log_lines

        def engine(*args, **kwargs):
            log = args[1]
            log.write_text("\n".join(lines) + "\n")
            path = log.parent / "review-results" / (log.stem + ".json")
            path.parent.mkdir(exist_ok=True)
            payload = {"head_sha": HEAD, "changed": changed}
            if outcome:
                payload["outcome"] = outcome
            path.write_text(json.dumps(payload))
            return 0

        with (
            patch.object(wu.time, "strftime", return_value="fixed"),
            patch.object(wu, "run_to_logfile", side_effect=engine),
            patch.object(wu, "me", return_value="tester"),
            patch.object(wu, "_sync_review_outbox", return_value=0),
            patch.object(activity, "emit"),
            patch.object(
                wu.peer_claims,
                "note_answered_contest",
                side_effect=lambda scope, pr, head, rid: recorded.append((pr, head, rid)),
            ),
        ):
            round_ = Round("w")
            round_.select("review")
            rc = wu.do_review(w, None, candidate, SimpleNamespace(work_model="claude"), False)
            round_.finish(NoProgress("other candidates exhausted") if rc is None else None)
        return rc, recorded

    def test_stale_watermark_does_not_reoffer_an_unchanged_contest(self):
        # (a) Complete history, stale integer watermark, contest still looks unanswered.
        self.assertEqual(
            self.offered_contest(ANSWERED_REPLY),
            [(10, "api-design", ANSWERED_REPLY, "author contest on api-design")],
        )
        rc, recorded = self.drive_contest(changed=False)
        self.assertIsNone(rc)
        self.assertEqual(recorded, [(10, HEAD, ANSWERED_REPLY)])
        self.assertEqual(self.counters.answered_contest_reply(10, HEAD), ANSWERED_REPLY)
        self.assertEqual(self.offered_contest(ANSWERED_REPLY), [])

        # Dispatch honours the same record when a later survey still sees the stale watermark.
        contest = Candidate(10, HEAD, "", contest="api-design", contest_reply_id=ANSWERED_REPLY)
        worker = SimpleNamespace(
            rs=SimpleNamespace(
                gh_meta=lambda pr, force=False: Meta(
                    {"head_sha": HEAD, "replies_through": STALE_THROUGH, "states": {"api-design": "blocking_request"}},
                    "fresh",
                ),
                ledger_clean_head=lambda pr: HEAD,
                newest_contest_reply=lambda pr, force=False: {"id": ANSWERED_REPLY, "rubric": "api-design"},
                bust=lambda pr: None,
            ),
            gh=self.gh,
            counters=self.counters,
            cfg=self.cfg,
        )
        survey = Survey(worker_id="test")
        survey.open_prs = [
            PRInfo(
                number=10,
                head_oid=HEAD,
                head_ref="b",
                head_owner="o",
                head_repo="r",
                is_draft=False,
                mergeable="MERGEABLE",
                author="science",
                build_success=True,
                build_failed=False,
            )
        ]
        self.assertFalse(wu._still_actionable("review", worker, survey, contest))

    def test_a_newer_author_reply_is_still_offered(self):
        # (b) The answered record covers the reply the engine saw, not a later one.
        self.drive_contest(changed=False)
        self.assertEqual(
            self.offered_contest(NEWER_REPLY),
            [(10, "api-design", NEWER_REPLY, "author contest on api-design")],
        )

    def test_a_new_head_gets_a_normal_review(self):
        # (c) The record is keyed by head. A push is reviewed even if the old contest was answered.
        self.drive_contest(changed=False)
        row = contest_row(ANSWERED_REPLY, head=OTHER)
        row["review"]["meta"]["head_sha"] = HEAD
        offered = self.review_survey([row])
        self.assertEqual(len(offered), 1)
        self.assertEqual(offered[0][0], 10)
        self.assertEqual(offered[0][1], "")
        self.assertIn("head not cleanly reviewed", offered[0][3])

    def test_a_partial_contest_round_writes_no_answered_record(self):
        # (d) A round that posts can halt after one rubric. Recording that as answered would hide
        # an unanswered reply on another rubric, which is the #1434 failure.
        rc, recorded = self.drive_contest(changed=True, reply_id=20, rubric="reuse")
        self.assertEqual(rc, 0)
        self.assertEqual(recorded, [])
        self.assertEqual(self.counters.answered_contest_reply(10, HEAD), 0)
        # Timestamp unchanged-review records from the posting round must not close the later reply
        # while an integer watermark is present.
        self.counters.record_unchanged_review(10, HEAD, at=1_800_000_000)
        self.assertEqual(
            self.offered_contest(30, through=20, rubric="reuse"),
            [(10, "reuse", 30, "author contest on reuse")],
        )

    def test_a_diff_guard_unchanged_result_writes_no_answered_record(self):
        rc, recorded = self.drive_contest(changed=False, outcome="diff-guard")
        self.assertIsNone(rc)
        self.assertEqual(recorded, [])
        self.assertEqual(self.counters.answered_contest_reply(10, HEAD), 0)
        self.assertEqual(
            self.offered_contest(ANSWERED_REPLY),
            [(10, "api-design", ANSWERED_REPLY, "author contest on api-design")],
        )

    def test_unavailable_thread_history_writes_no_answered_record(self):
        rc, recorded = self.drive_contest(
            changed=False,
            log_lines=[
                "Thread reply history unavailable; cannot establish that there is no new contest.",
                "Review unchanged: already published; selecting other work.",
            ],
        )
        self.assertIsNone(rc)
        self.assertEqual(recorded, [])
        self.assertEqual(self.counters.answered_contest_reply(10, HEAD), 0)
        self.assertEqual(
            self.offered_contest(ANSWERED_REPLY),
            [(10, "api-design", ANSWERED_REPLY, "author contest on api-design")],
        )

    def blocked_board(self, through, *, blocked="correctness", skipped="reuse"):
        return self.clean_board(
            through=through,
            states={blocked: "blocking_block", skipped: "absent", "api-design": "blocking_request"},
        )

    def test_a_block_halt_does_not_hide_an_unanswered_reply_on_the_skipped_rubric(self):
        # Two workers share host state. Worker A posts a block and stops; the board's global
        # replies_through is the max id any rubric saw. Worker B's empty ledger then sees
        # unchanged:completed. Recording that max would hide the skipped rubric's reply.
        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        for blocked_reply, skipped_reply in ((30, 20), (20, 30)):
            with self.subTest(blocked=blocked_reply, skipped=skipped_reply):
                self.counters = Counters(self.cfg)
                newest = max(blocked_reply, skipped_reply)
                with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
                    rc, recorded = self.drive_contest(
                        changed=False,
                        reply_id=newest,
                        rubric="correctness" if blocked_reply == newest else "reuse",
                        board=self.blocked_board(newest),
                    )
                    self.assertIsNone(rc)
                    self.assertEqual(recorded, [])
                    self.assertEqual(peer_claims.answered_contest_reply("org/repo", 10, HEAD), 0)
                    peer = Counters(SimpleNamespace(state=Path(shared.name) / f"peer-{newest}"))
                    offered = self.review_survey(
                        [contest_row(newest, through=10, rubric="correctness" if blocked_reply == newest else "reuse")],
                        counters=peer,
                    )
                    self.assertEqual(
                        offered[0][:3],
                        (10, "correctness" if blocked_reply == newest else "reuse", newest),
                    )
                # After the higher reply is gone, the skipped rubric's reply is the one offered.
                # Recording it from an unchanged round would hide a contest that never ran.
                self.counters = Counters(self.cfg)
                with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
                    rc, recorded = self.drive_contest(
                        changed=False,
                        reply_id=skipped_reply,
                        rubric="reuse",
                        board=self.blocked_board(max(blocked_reply, skipped_reply)),
                    )
                    self.assertIsNone(rc)
                    self.assertEqual(recorded, [])
                    peer = Counters(SimpleNamespace(state=Path(shared.name) / f"peer-left-{skipped_reply}"))
                    self.assertEqual(
                        self.review_survey(
                            [contest_row(skipped_reply, through=10, rubric="reuse")],
                            counters=peer,
                        )[0][:3],
                        (10, "reuse", skipped_reply),
                    )

    def test_a_peer_honours_only_the_host_shared_record(self):
        # (e) Another worker on the host has no per-worker file, only the shared record.
        shared = tempfile.TemporaryDirectory()
        self.addCleanup(shared.cleanup)
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=shared.name):
            peer_claims.note_answered_contest("org/repo", 10, HEAD, ANSWERED_REPLY)
            peer = Counters(SimpleNamespace(state=Path(shared.name) / "peer-state"))
            self.assertEqual(peer.answered_contest_reply(10, HEAD), 0)
            self.assertEqual(self.review_survey([contest_row(ANSWERED_REPLY)], counters=peer), [])
            self.assertEqual(
                self.review_survey([contest_row(NEWER_REPLY)], counters=peer),
                [(10, "api-design", NEWER_REPLY, "author contest on api-design")],
            )


if __name__ == "__main__":
    unittest.main()
