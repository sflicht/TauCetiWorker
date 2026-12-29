"""Park a finished roadmap commit that a local source guard blocked, and resume it once it passes.

A roadmap round is all-or-nothing: `prepare_checkout` discards whatever the previous round left
unpushed. That is right for unfinished work, but wrong for one case seen in production. On 3 and
4 Dec 2026 two rounds finished their mathematics (whole-library build and local axiom check green)
and then could not push, because the installed TauCetiTools source guard rejected
`set_option doc.verso true` in `TauCeti/Algebra/Lie/FullCartan.lean`, a line already on main
that the repository permits. "Never push red" is the correct rule, so each agent kept its commit
somewhere ad hoc, released its claim and stopped; nothing ever came back to that work, and each
round had cost two to three hours of subscription quota. After the guard was fixed, the same
commits verified cleanly.

This module gives that situation a narrow, checked path instead:

- `capture` runs on the host after an ordinary roadmap round that published nothing and whose
  agent left a PR body in the round's handoff directory. It keeps the commit only when the host can
  see the failure is outside the change: exactly one commit on the round's base, touching only
  library files, carrying exactly one target marker, and the cheap `sources` phase of the shared
  local checks (seconds; no build) fails citing only files the commit does not change. That is evidence of
  an unchanged diagnostic location, not proof of causality; it is enough because resuming still
  needs the full local verification to pass.
- `candidates` lists parked records, retiring expired or exhausted ones to `expired/` (never
  deleting retained work), and rate-limits rechecks.
- The worker (`work_units.resume_parked_roadmap`) applies a record's patch on fresh main, reruns
  the same `sources` phase, and only when it now passes and the target is neither open, landed nor
  claimed, launches a short agent session with prompts/roadmap-resume.md, which runs the full local
  verification and publishes through the normal wrappers. `settle` removes the record once its
  branch is published.

No gate is relaxed: parking never publishes anything, and a resumed commit must pass every phase
of the local verification, then CI, like any other PR.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .runtime_status import atomic_json
from .targets import _markers, valid_target_slug

SCHEMA = "tauceti-roadmap-parked/v1"
MAX_AGE_S = 7 * 86400  # a week of main moving on is long enough; older records go to manual recovery
MAX_LAUNCHES = 2  # agent sessions spent resuming one record; gate rechecks themselves are free
RECHECK_S = 3600  # how often a still-blocked record's guard is rechecked (a few seconds each time)
SOURCES_TIMEOUT_S = 900
LIBRARY_PREFIX = "TauCeti/"
WILDCARDS = frozenset({"", "any", "auto"})
_AREA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_RECORD_DIR = re.compile(r"^\d+-[0-9a-f]{8}$")
_RECORD_STRINGS = ("repository", "worker", "branch", "base", "head")
_OBJECT_ID = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_TIMESTAMP = 1e12
# The source guards cite `<path>:<line>: ...` (check_source_options, check-imports) or raise
# `local-checks: <path>: ...` (the roadmap/review import boundary).
_CITED = re.compile(r"^(?:local-checks: )?(?P<path>[^\s:][^:\n]*\.lean)(?::\d+)?: ")
# What a failing `sources` run prints besides its findings.
_PROGRESS = ("scope: ", "check-imports: all local imports exist")
# How `git apply` reports a patch that no longer fits, as opposed to a lock, disk or identity error.
_CONFLICT = re.compile(r"patch does not apply|patch failed|error:.*apply|does not match index", re.I)


def root(state: Path) -> Path:
    return Path(state) / "roadmap-parking"


def handoff_dir(state: Path) -> Path:
    """The parking handoff root. Each eligible round gets its own directory under this path."""
    return root(state) / "handoff"


def reset_handoff(state: Path) -> Path:
    """An empty shared handoff, kept for direct capture tests. Production rounds use `prepare_handoff`."""
    path = handoff_dir(state)
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


def prepare_handoff(state: Path, token: str) -> Path | None:
    """A fresh, empty handoff for one eligible authoring round. None when it cannot be prepared.

    A reused path is removed and confirmed empty. Failure disables capture for this round; it never
    raises into a round whose parking offer is optional."""
    if not token or "/" in token or token in {".", ".."}:
        return None
    path = handoff_dir(state) / token
    try:
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True, exist_ok=False)
        if any(path.iterdir()):
            return None
    except OSError:
        return None
    return path


def concrete_area(value: object) -> str | None:
    """A real roadmap directory name, never a wildcard such as `any` or `auto`."""
    if isinstance(value, str) and value not in WILDCARDS and _AREA.fullmatch(value):
        return value
    return None


def release_handoff(path: Path | None) -> None:
    """Remove an unused empty handoff. A request left for recovery is kept."""
    if path is None:
        return
    try:
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
            parent = path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
    except OSError:
        return


def bounded_timestamp(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0 <= number <= _MAX_TIMESTAMP


@dataclass
class Parked:
    path: Path
    record: dict

    @property
    def key(self) -> tuple[str, str]:
        return self.record["focus"], self.record["id"]

    @property
    def patch(self) -> Path:
        return self.path / "change.patch"

    @property
    def message(self) -> Path:
        return self.path / "message.txt"

    @property
    def body(self) -> Path:
        return self.path / "body.md"

    def save(self) -> None:
        atomic_json(self.path / "record.json", self.record)


def _git(checkout: Path, *args, check=True, env=None) -> str:
    result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, check=False, env=env)
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
    return result.stdout.strip()


def _git_bytes(checkout: Path, *args) -> bytes:
    result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, check=False)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
    return result.stdout


def sources_check(checkout: Path, base: str, *, runner=subprocess.run) -> tuple[int, str]:
    """Run only the `sources` phase of the shared local checks (import, option and boundary guards;
    Lean's header parser at most, no build) against `base`, as the agent's `verify` would have. Returns (exit, output).

    The host calls TauCetiTools in isolated mode (`-I`), not through `tauceti-local-checks`, whose
    `python -c` child would put the checkout first on `sys.path`: an agent-written module there must
    not be able to stand in for the installed checks."""
    argv = [
        sys.executable,
        "-I",
        "-c",
        "import sys; from tauceti_tools.templates import run_script; raise SystemExit(run_script('local_checks.py', sys.argv[1:]))",
        "sources",
        "--policy",
        "ordinary",
        "--base",
        base,
    ]
    env = {**os.environ, "TAUCETI_PROJECT_ROOT": str(checkout)}
    try:
        result = runner(
            argv, cwd=checkout, env=env, capture_output=True, text=True, timeout=SOURCES_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 75, f"sources check could not run: {error}"
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def guard_findings(output: str, checkout: Path) -> set[str] | None:
    """Library files the guard output names, relative to the checkout, or None when any line of the
    output is not a recognized guard finding or progress line (a mixed or unexpected failure)."""
    cited = set()
    top = Path(checkout).resolve()
    for line in output.splitlines():
        if not line.strip() or line.startswith(_PROGRESS):
            continue
        match = _CITED.match(line)
        if match is None:
            return None
        path = Path(match["path"])
        try:
            relative = (path.resolve() if path.is_absolute() else (top / path).resolve()).relative_to(top)
        except ValueError:
            return None  # a finding outside the checkout is not a library-source finding
        cited.add(relative.as_posix())
    return cited


def _changed(checkout: Path, base: str) -> list[str]:
    """Paths the commit changes, unquoted (`-z`), so non-ASCII names compare with guard output."""
    raw = subprocess.run(
        ["git", "-C", str(checkout), "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        capture_output=True,
        check=True,
    ).stdout
    return sorted(os.fsdecode(p) for p in raw.split(b"\0") if p)


def _exists(checkout: Path, base: str, path: str) -> bool:
    return (
        subprocess.run(["git", "-C", str(checkout), "cat-file", "-e", f"{base}:{path}"], capture_output=True).returncode
        == 0
    )


def capture(
    state: Path,
    checkout: Path,
    base: str,
    *,
    wid: str,
    area: str,
    repository: str,
    runner=subprocess.run,
    now=None,
    handoff: Path | None = None,
) -> tuple[Parked | None, str]:
    """Retain this round's blocked commit if the request is valid. Returns (record, reason)."""
    handoff = Path(handoff) if handoff is not None else handoff_dir(state)
    body_file = handoff / "body.md"
    if not body_file.is_file():
        return None, "no parking request"
    try:
        branch = _git(checkout, "symbolic-ref", "--short", "HEAD")
        head = _git(checkout, "rev-parse", "HEAD")
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        dirty = _git(checkout, "status", "--porcelain", "--untracked-files=all")
        changed = _changed(checkout, base)
    except (OSError, subprocess.CalledProcessError) as error:
        return None, f"cannot read the checkout ({error})"
    if not (branch.startswith("roadmap/") and branch.endswith(f"-{wid}")):
        return None, f"HEAD is on {branch!r}, not this worker's roadmap/<slug>-{wid} branch"
    if parents != [base]:
        return None, "the branch is not exactly one commit on this round's base"
    if dirty:
        return None, "the checkout has uncommitted or untracked changes"
    if not changed or any(not p.startswith(LIBRARY_PREFIX) for p in changed):
        return None, f"the commit must change only {LIBRARY_PREFIX} files"
    recorded = concrete_area(area)
    if recorded is None:
        return None, "parking needs the concrete roadmap this round pinned or drew"
    body = body_file.read_text(errors="replace")
    if not body.strip():
        return None, "the parking request body is empty"
    markers = list(_markers(body))
    if len(markers) != 1:
        return None, f"the PR body needs exactly one tauceti-target marker (found {len(markers)})"
    (focus, ident), _marker = markers[0]
    if concrete_area(focus) is None or not valid_target_slug(ident):
        return None, "the target marker needs a concrete roadmap and a valid target id"
    rc, output = sources_check(checkout, base, runner=runner)
    if rc == 0:
        return None, "the sources guard passes; nothing is blocking this commit"
    if rc == 75:
        return None, "the sources guard could not run (resources or environment); not parking"
    cited = guard_findings(output, checkout)
    if cited is None:
        return None, "the sources guard printed something other than library-file findings"
    if not cited:
        return None, "the sources guard failed without naming a library file"
    if inside := sorted(cited & set(changed)):
        return None, f"the sources guard cites files this commit changes: {', '.join(inside)}"
    untracked = [p for p in sorted(cited) if not p.startswith(LIBRARY_PREFIX) or not _exists(checkout, base, p)]
    if untracked:
        return (
            None,
            f"the sources guard cites files that are not tracked library files on the base: {', '.join(untracked)}",
        )
    now = time.time() if now is None else now
    record = dict(
        schema=SCHEMA,
        id=ident,
        focus=focus,
        area=recorded,
        repository=repository,
        worker=wid,
        branch=branch,
        base=base,
        head=head,
        changed=changed,
        blocked_by=dict(phase="sources", cited=sorted(cited), excerpt=output[-2000:]),
        reason=(handoff / "reason.txt").read_text(errors="replace")[:500] if (handoff / "reason.txt").is_file() else "",
        created_at=now,
        checked_at=now,
        launches=0,
    )
    parked_dir = root(state) / "parked"
    parked_dir.mkdir(parents=True, exist_ok=True)
    final = parked_dir / f"{int(now)}-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=parked_dir) as tmp:
        staged = Path(tmp) / "record"
        staged.mkdir()
        patch = _git_bytes(checkout, "diff", "--binary", "--full-index", base, head)
        message = _git_bytes(checkout, "log", "-1", "--format=%B", head)
        paths = sorted(changed)
        record["changed"] = paths
        record["patch_sha256"] = payload_digest(patch, message, paths)
        (staged / "change.patch").write_bytes(patch)
        (staged / "message.txt").write_bytes(message)
        (staged / "body.md").write_text(body)
        atomic_json(staged / "record.json", record)
        os.replace(staged, final)
    shutil.rmtree(handoff, ignore_errors=True)
    return Parked(final, record), f"parked {focus}/{ident} ({head[:12]}), blocked by {', '.join(sorted(cited))}"


def _valid_record(path: Path, record: object) -> bool:
    """Whether `record` and its files are complete enough to resume or retire."""
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        return False
    if concrete_area(record.get("area")) is None or concrete_area(record.get("focus")) is None:
        return False
    if not valid_target_slug(record.get("id")):
        return False
    for key in _RECORD_STRINGS:
        if not isinstance(record.get(key), str) or not record.get(key):
            return False
    if not _OBJECT_ID.fullmatch(record["head"]) or not _OBJECT_ID.fullmatch(record["base"]):
        return False
    if not valid_resume_branch(record["branch"], record["worker"]):
        return False
    if not bounded_timestamp(record.get("created_at")):
        return False
    if "checked_at" in record and not bounded_timestamp(record.get("checked_at")):
        return False
    if "launches" not in record:
        return False
    launches = record.get("launches")
    if not isinstance(launches, int) or isinstance(launches, bool) or launches < 0:
        return False
    blocked = record.get("blocked_by")
    if not isinstance(blocked, dict) or blocked.get("phase") != "sources":
        return False
    cited = blocked.get("cited")
    if not isinstance(cited, list) or not cited or any(not isinstance(item, str) or not item.strip() for item in cited):
        return False
    if (
        not (path / "change.patch").is_file()
        or not (path / "message.txt").is_file()
        or not (path / "body.md").is_file()
    ):
        return False
    paths = record.get("changed")
    if (
        not isinstance(paths, list)
        or not paths
        or paths != sorted(paths)
        or any(not isinstance(item, str) or not item for item in paths)
    ):
        return False
    digest = record.get("patch_sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return False
    if payload_digest((path / "change.patch").read_bytes(), (path / "message.txt").read_bytes(), paths) != digest:
        return False
    try:
        body = (path / "body.md").read_text()
    except UnicodeDecodeError:
        return False
    if not body.strip():
        return False
    markers = list(_markers(body))
    return len(markers) == 1 and markers[0][0] == (record["focus"], record["id"])


def quarantine(path: Path, *, log=lambda _m: None) -> Path | None:
    """Move a damaged record out of rotation, keeping its files for manual recovery."""
    dest_root = path.parent.parent / "quarantine"
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        target = dest_root / path.name
        if target.exists():
            target = dest_root / f"{path.name}-{uuid.uuid4().hex[:8]}"
        os.replace(path, target)
    except OSError as error:
        log(f"roadmap parking: damaged record {path.name} could not be quarantined ({error})")
        return None
    log(f"roadmap parking: damaged record kept at {target}")
    return target


def _load(path: Path) -> Parked | None:
    try:
        record = json.loads((path / "record.json").read_text())
    except (ValueError, RecursionError, TypeError, UnicodeDecodeError):
        return None
    try:
        if not _valid_record(path, record):
            return None
    except RecursionError:
        return None
    return Parked(path, record)


def retire(parked: Parked, reason: str) -> Path:
    """Move a record out of rotation, keeping it for manual recovery.

    The first retirement reason is kept. A later call only retries the move."""
    if not parked.record.get("retired_because"):
        parked.record.update(retired_at=time.time(), retired_because=reason)
        parked.save()
    expired = parked.path.parent.parent / "expired"
    expired.mkdir(parents=True, exist_ok=True)
    target = expired / parked.path.name
    os.replace(parked.path, target)
    parked.path = target
    return target


def parked_present(state: Path, *, log=lambda _m: None) -> bool:
    """Whether any parked record directory exists. Unreadable storage skips parking."""
    parked_dir = root(state) / "parked"
    try:
        if not parked_dir.is_dir():
            return False
        return any(_RECORD_DIR.fullmatch(path.name) and path.is_dir() for path in parked_dir.iterdir())
    except OSError as error:
        log(f"roadmap parking: cannot read parked records ({error}); skipping parking")
        return False


def valid_resume_branch(branch: object, worker: object) -> bool:
    """A stored roadmap branch: `roadmap/` family, this worker's suffix, and a legal Git ref."""
    if not isinstance(branch, str) or not isinstance(worker, str) or not worker:
        return False
    if not branch.startswith("roadmap/") or not branch.endswith(f"-{worker}") or any(c in branch for c in " \0\n\t"):
        return False
    try:
        branch.encode("utf-8")
        worker.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True).returncode == 0


def candidates(state: Path, *, now=None, log=lambda _m: None) -> list[Parked]:
    """Parked records due for a gate recheck, oldest first. Expired or exhausted ones are retired."""
    now = time.time() if now is None else now
    found = []
    parked_dir = root(state) / "parked"
    try:
        entries = sorted(parked_dir.iterdir()) if parked_dir.is_dir() else ()
    except OSError as error:
        log(f"roadmap parking: cannot read parked records ({error}); skipping parking")
        return []
    for path in entries:
        if path.name.startswith(".") or not path.is_dir() or not _RECORD_DIR.fullmatch(path.name):
            continue
        try:
            parked = _load(path)
        except OSError as error:
            log(f"roadmap parking: cannot read {path.name} ({error}); retrying later")
            continue
        if parked is None:
            quarantine(path, log=log)
            continue
        if parked.record.get("retired_because"):
            try:
                retire(parked, parked.record["retired_because"])
            except OSError as error:
                log(f"roadmap parking: cannot move retired record {path.name} ({error})")
            continue
        try:
            created = float(parked.record["created_at"])
            checked = float(parked.record["checked_at"]) if "checked_at" in parked.record else 0.0
            launches = int(parked.record["launches"])
        except (TypeError, ValueError, KeyError, OverflowError):
            quarantine(path, log=log)
            continue
        if now - created > MAX_AGE_S or launches >= MAX_LAUNCHES:
            reason = "expired" if now - created > MAX_AGE_S else "exhausted"
            try:
                kept = retire(parked, reason)
            except OSError as error:
                log(
                    f"roadmap parking: {parked.record['focus']}/{parked.record['id']} is {reason} "
                    f"but could not be moved ({error})"
                )
                continue
            log(f"roadmap parking: {parked.record['focus']}/{parked.record['id']} {reason}; kept at {kept}")
            continue
        if now - checked < RECHECK_S:
            continue
        found.append(parked)
    found.sort(
        key=lambda parked: (
            float(parked.record["checked_at"]) if "checked_at" in parked.record else 0.0,
            parked.path.name,
        )
    )
    return found


def resume_branch(checkout: Path, parked: Parked) -> str:
    """A branch name no local ref holds yet: the original name first, then `-r<N>` per attempt,
    inserted before the worker suffix so per-worker attribution still matches. Neither a create-only
    push nor branch creation can then clobber an earlier attempt."""
    original = parked.record["branch"]
    suffix = f"-{parked.record.get('worker', '')}"
    stem = original[: -len(suffix)] if suffix != "-" and original.endswith(suffix) else original
    tail = suffix if stem != original else ""
    attempt = int(parked.record.get("launches", 0)) + 1
    while True:
        name = original if attempt == 1 else f"{stem}-r{attempt}{tail}"
        if not _ref(checkout, name):
            return name
        attempt += 1


def _ref(checkout: Path, branch: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(checkout), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
        ).returncode
        == 0
    )


class Unavailable(Exception):
    """Local git trouble unrelated to the record (identity, checkout); retry later, keep the record."""


def head_state(checkout: Path) -> tuple[str | None, str]:
    """(attached branch or None when detached, HEAD commit): what `restore` must put back."""
    symbolic = subprocess.run(
        ["git", "-C", str(checkout), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True
    )
    if symbolic.returncode == 0:
        branch = symbolic.stdout.strip() or None
    elif symbolic.returncode == 1:
        branch = None
    else:
        raise Unavailable(f"cannot read the checkout branch ({(symbolic.stderr or symbolic.stdout).strip()})")
    try:
        head = _git(checkout, "rev-parse", "HEAD")
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot read HEAD ({error})") from error
    return branch, head


def apply(checkout: Path, parked: Parked) -> str:
    """Apply the kept commit on the prepared HEAD, detached, so no branch moves.

    Returns `applied` when the checkout now has exactly one new single-parent commit with a nonempty
    diff, `integrated` when Git replayed the patch and HEAD's tree equals the prepared tree, `unexpected`
    when replay succeeded with a different topology, and `conflict` when the patch no longer applies.
    Unavailable for local trouble that says nothing about the patch."""
    if subprocess.run(["git", "-C", str(checkout), "var", "GIT_COMMITTER_IDENT"], capture_output=True).returncode:
        raise Unavailable("git has no committer identity in this checkout")
    try:
        _git(checkout, "checkout", "-q", "--detach")
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot detach the checkout ({error})") from error
    before = _git(checkout, "rev-parse", "HEAD")
    result = subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "-c",
            "apply.whitespace=nowarn",
            "apply",
            "--index",
            "--whitespace=nowarn",
            str(parked.patch),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        try:
            staged = _changed_index(checkout)
        except (OSError, subprocess.CalledProcessError) as error:
            raise Unavailable(f"cannot read the staged replay ({error})") from error
        expected = list(parked.record.get("changed") or [])
        if not staged and trees_equal(checkout, before):
            return "integrated"
        if staged != expected or any(not path.startswith(LIBRARY_PREFIX) for path in staged):
            _git(checkout, "reset", "--hard", "-q", before)
            return "unexpected"
        try:
            _git(checkout, "commit", "-q", "-F", str(parked.message))
        except (OSError, subprocess.CalledProcessError) as error:
            raise Unavailable(f"cannot commit the replayed change ({error})") from error
        if applied_commit(checkout, before) and _changed(checkout, before) == expected:
            return "applied"
        if trees_equal(checkout, before):
            return "integrated"
        return "unexpected"
    _git(checkout, "reset", "--hard", "-q", check=False)
    reverse = subprocess.run(
        ["git", "-C", str(checkout), "apply", "--check", "--reverse", str(parked.patch)],
        capture_output=True,
        text=True,
    )
    if reverse.returncode == 0:
        return "integrated"
    text = result.stdout + result.stderr
    if _CONFLICT.search(text) or "already exists" in text:
        return "conflict"
    raise Unavailable(f"git apply failed for a reason other than a conflict: {text.strip()[-300:]}")


def applied_commit(checkout: Path, base: str) -> bool:
    """Whether applying the patch left exactly one new single-parent commit with a nonempty diff."""
    try:
        head = _git(checkout, "rev-parse", "HEAD")
        parents = _git(checkout, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot read the applied commit ({error})") from error
    return head != base and parents == [base] and not trees_equal(checkout, base)


def trees_equal(checkout: Path, base: str) -> bool:
    """Whether HEAD and `base` name the same tree, the only safe already-integrated case."""
    try:
        return _git(checkout, "rev-parse", "HEAD^{tree}") == _git(checkout, "rev-parse", f"{base}^{{tree}}")
    except (OSError, subprocess.CalledProcessError) as error:
        raise Unavailable(f"cannot compare the applied tree ({error})") from error


def restore(checkout: Path, state: tuple[str | None, str]) -> None:
    """Put the checkout back exactly as prepared; raise Unavailable if that cannot be confirmed."""
    branch, head = state
    try:
        rebase_apply = Path(_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "rebase-apply"))
        if rebase_apply.exists():
            _git(checkout, "am", "--abort")
        _git(checkout, "reset", "--hard", "-q", head)
        _git(checkout, "checkout", "-q", "-f", *(("--detach", head) if branch is None else (branch,)))
        _git(checkout, "clean", "-fdxq", "-e", ".lake")
        dirty = _git(checkout, "status", "--porcelain")
        restored = head_state(checkout)
    except (OSError, subprocess.CalledProcessError, Unavailable) as error:
        raise Unavailable(f"could not restore the prepared checkout after a parked-commit recheck ({error})") from error
    if restored != state or dirty or rebase_apply.exists():
        raise Unavailable("could not restore the prepared checkout after a parked-commit recheck")


def start_branch(checkout: Path, parked: Parked) -> str:
    """Create the resumption's branch at the applied commit (never resetting an existing one)."""
    last_error = None
    saved_launches = parked.record.get("launches", 0)
    try:
        for _ in range(8):
            name = resume_branch(checkout, parked)
            try:
                _git(checkout, "checkout", "-q", "-b", name)
            except (OSError, subprocess.CalledProcessError) as error:
                last_error = error
                parked.record["launches"] = int(parked.record.get("launches", 0)) + 1
                continue
            parked.record["launches"] = saved_launches
            parked.record["resume_branch"] = name
            parked.save()
            return name
    finally:
        parked.record["launches"] = saved_launches
    raise Unavailable(f"cannot create a resume branch ({last_error})")


def payload_digest(diff: bytes, message: bytes, paths: list[str]) -> str:
    """SHA-256 of the binary diff, the commit message and the sorted changed-path list."""
    digest = hashlib.sha256()
    digest.update(diff)
    digest.update(b"\0")
    digest.update(message)
    digest.update(b"\0")
    digest.update("\n".join(paths).encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _changed_index(checkout: Path) -> list[str]:
    raw = subprocess.run(
        ["git", "-C", str(checkout), "diff", "--cached", "--name-only", "--no-renames", "-z"],
        capture_output=True,
        check=True,
    ).stdout
    return sorted(os.fsdecode(path) for path in raw.split(b"\0") if path)


def patch_matches(parked: Parked) -> bool:
    """Whether the stored diff, message and path list still match the capture digest."""
    digest = parked.record.get("patch_sha256")
    paths = parked.record.get("changed")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest) or not isinstance(paths, list):
        return False
    return payload_digest(parked.patch.read_bytes(), parked.message.read_bytes(), paths) == digest


def replayed_paths(checkout: Path, base: str) -> list[str]:
    """Sorted paths the replayed commit changes."""
    return _changed(checkout, base)


def library_only_change(checkout: Path, base: str) -> bool:
    """Whether the applied commit still changes only library files."""
    changed = _changed(checkout, base)
    return bool(changed) and all(path.startswith(LIBRARY_PREFIX) for path in changed)


def object_tree(checkout: Path, rev: str) -> str | None:
    """The tree of `rev`, or None when that object is not available locally."""
    result = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", f"{rev}^{{tree}}"], capture_output=True, text=True
    )
    if result.returncode:
        return None
    return result.stdout.strip() or None


def mark_checked(parked: Parked, *, now=None) -> None:
    parked.record["checked_at"] = time.time() if now is None else now
    parked.save()


def mark_launch(parked: Parked, *, now=None) -> None:
    """Count the launch just before the agent starts, so a crash mid-round still uses up an attempt."""
    updated = dict(parked.record)
    updated.update(launches=int(parked.record.get("launches", 0)) + 1, launched_at=time.time() if now is None else now)
    atomic_json(parked.path / "record.json", updated)
    parked.record = updated


def refund_launch(parked: Parked) -> None:
    """Undo a launch counted before a refusal that never started the agent."""
    launches = int(parked.record.get("launches", 0))
    if launches > 0:
        updated = dict(parked.record)
        updated["launches"] = launches - 1
        updated.pop("launched_at", None)
        atomic_json(parked.path / "record.json", updated)
        parked.record = updated


def settle(parked: Parked, published: dict | None, *, log=lambda _m: None) -> None:
    """After a resumption: once its branch is published, move the record to `expired/` (kept, since a
    push can succeed while opening the PR fails); otherwise keep it for another try while any remain."""
    branch = parked.record.get("resume_branch")
    name = f"{parked.record['focus']}/{parked.record['id']}"
    if published and branch in published:
        log(f"roadmap parking: {name} published as {branch}; record kept at {retire(parked, 'published')}")
        return
    if int(parked.record.get("launches", 0)) >= MAX_LAUNCHES:
        log(f"roadmap parking: {name} not published after {MAX_LAUNCHES} tries; kept at {retire(parked, 'exhausted')}")
