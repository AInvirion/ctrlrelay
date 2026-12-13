"""How well this node's runs are going, over the last 7 and 30 days (#230).

Per node only: numbers across machines belong to the control plane (#251),
which can read each node's ``/api/status``. Everything here is computed
from what the state database already holds; nothing is written here.

A **run** is one row in ``sessions`` (one dispatch of one pipeline on one
repo; a blocked run resumed after an answer is the same row). A run is in
a window when its ``started_at`` is in ``[now - days * 86400, now]``, both
ends included. Its outcome is the row's ``status`` as it is now, so a run
that was blocked and has since been answered and finished counts as done.

Per window, overall and per repo:

- ``started``: runs started in the window.
- ``done``, ``failed``, ``blocked``: of those, the ones whose status is now
  that value. ``running``: still ``running`` (working now, or left behind by
  a daemon that stopped mid-run). ``other``: any other status, so the five
  always add up to ``started``.
- ``success_rate``: ``done / (done + failed + blocked)``, rounded to three
  places; ``null`` when none of the runs has finished. Runs still running
  are left out of both sides.
- ``time_to_pr_s``: ``{"median", "n"}`` over the runs ctrlrelay recorded a
  PR for: seconds from the run's ``started_at`` to its first ``pr_opened``
  event (recorded once the PR is confirmed on GitHub, before CI is waited
  for). ``n`` is how many runs that is; ``median`` is ``null`` when ``n`` is
  0. ``time_to_merge_s`` is the same, to the run's first ``merged`` event.
- ``came_back``: distinct issues dispatched again in the window after an
  earlier run on the same repo and issue had ended ``done`` (its
  ``ended_at`` is before the new run's ``started_at``). The earlier run may
  be older than the window. The window's ``came_back_issues`` lists them.
- ``reopened``: issues the relay finished (it saw their PR merge, then
  closed them) that were reopened on GitHub in the window, by the time of
  GitHub's ``reopened`` event; one per finish, so an issue finished and
  reopened twice counts twice. The window's ``reopened_issues`` lists them.
  The poller notices a reopen (see ``ctrlrelay.core.reopens``) only for an
  issue its search returns, and only for finishes recorded since the
  ``issue_finishes`` table was created (then filled from the ``merged``
  events still kept).

- ``cost_per_run``: what the runs that **ended** (``done`` or ``failed``)
  used, from the usage the token budget (#223) records on the session row
  (``sessions.usage_detail``). Blocked and running runs are left out: their
  count still grows when they go on. ``{"tokens", "cost_usd",
  "runs_without_usage"}``. ``tokens`` is ``{"median", "total", "n"}`` over
  the ``n`` ended runs whose usage was recorded and read in full, counted
  the way the budget counts (input + cache writes + output; cache reads
  left out). ``cost_usd`` is the same over those of them whose agent
  reported a cost (``total_cost_usd``, summed over the session's spawns),
  rounded to 4 places, or ``null`` when none did. ``runs_without_usage`` is
  the ended runs left out: no usage recorded (from before #223, or a
  backend that is not measured) or usage that could not be read in full.
  They are never read as 0.

``null`` where a number cannot be known, with the reason in the window's
``unavailable``, never a guess:

- ``cost_per_run``: ``null`` when no run that ended in the window has its
  token usage recorded: the database predates the record (#223), no run
  has ended, or every ended run is from before it (or was not measured).
- ``reopened``: ``null`` when the database predates the record of finished
  issues (``issue_finishes``), or it could not be read.
- ``stuck``: of the runs started in the window, the ones the relay stopped
  as stuck (#224); they are also counted in ``failed``. Runs stopped over
  their token budget (#223) are counted in ``failed`` only. Runs from before the
  relay recorded this are not counted. ``null`` only when the database
  predates the record (``sessions.stuck_reason``).
- ``time_to_pr_s``/``time_to_merge_s``: ``null`` when the events table
  cannot be read, or when the events it still holds cannot cover every run
  in the window. The daemon deletes events older than ``web.history_days``
  (oldest first), so every event at or after the oldest one left is still
  there, and a run that started at or after it has all its events. A run
  that started before it may have lost its ``pr_opened``. So the times are
  shown only when no run in the window started before the oldest event
  kept (and, with runs in the window, at least one event is kept). This is
  decided from the database, never from the setting: raising
  ``web.history_days`` does not bring deleted events back.

Events stamped after ``now`` (a clock that was corrected) are not read.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from ctrlrelay.core.budget import RunUsage, is_budget_reason
from ctrlrelay.web.links import github_url

WINDOWS = (7, 30)
# The most issues one window's ``came_back_issues`` (or
# ``reopened_issues``) lists; the count still counts all of them.
CAME_BACK_LIMIT = 50
_PR_KINDS = ("pr_opened", "merged")
_OUTCOMES = ("done", "failed", "blocked", "running")
USAGE_COLUMNS = ("usage_tokens", "usage_detail")
COST_DB_GAP = (
    "this database predates the record of token usage (#223); restart the "
    "daemon to add it"
)
COST_NO_RUNS_GAP = "no run ended in this window"
_ENDED = ("done", "failed")
STUCK_GAP = (
    "this database predates the record of stuck runs (#224); restart the "
    "daemon to add it"
)
EVENTS_GAP = "events could not be read"
REOPEN_GAP = (
    "this database predates the record of finished issues; restart the "
    "daemon to add it"
)


def window_start(now: int, days: int) -> int:
    return int(now) - int(days) * 86_400


# --- reads (inside the caller's read transaction) ------------------------------


def read_runs(conn: Any, since: int, now: int) -> list[dict[str, Any]]:
    """Every run started in ``[since, now]``.

    Each row carries ``stuck_reason`` only when the database has that
    column (#224), and ``usage_detail`` only when it has the usage columns
    (#223); a database the daemon has not migrated yet does not, and the
    page then says the number is unknown rather than 0.
    """
    columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    stuck = ", stuck_reason" if "stuck_reason" in columns else ""
    usage = ", usage_detail" if set(USAGE_COLUMNS) <= columns else ""
    rows = conn.execute(
        f"""SELECT id, repo, issue_number, status, started_at{stuck}{usage}
           FROM sessions WHERE started_at >= ? AND started_at <= ?""",
        (int(since), int(now)),
    ).fetchall()
    return [dict(r) for r in rows]


def read_came_back(conn: Any, since: int, now: int) -> list[dict[str, Any]]:
    """Runs started in ``[since, now]`` on an issue where an earlier run had
    already ended ``done`` before this one started.

    ``d.issue_number IS NOT NULL`` is implied by the join and changes no
    row. It is there for the cost: without it SQLite's plan for this schema
    can pair every done run with every run of its repo, including the runs
    that have no issue (secops sweeps) and so can never match."""
    rows = conn.execute(
        """SELECT DISTINCT l.id, l.repo, l.issue_number, l.started_at
           FROM sessions l JOIN sessions d
             ON d.repo = l.repo AND d.issue_number = l.issue_number
            AND d.issue_number IS NOT NULL
            AND d.id != l.id AND d.status = 'done'
            AND d.ended_at IS NOT NULL AND d.ended_at < l.started_at
           WHERE l.issue_number IS NOT NULL
             AND l.started_at >= ? AND l.started_at <= ?""",
        (int(since), int(now)),
    ).fetchall()
    return [dict(r) for r in rows]


def read_reopens(conn: Any, since: int, now: int) -> list[dict[str, Any]] | None:
    """Every reopen recorded in ``[since, now]``, or ``None`` when the
    database has no ``issue_finishes`` table yet (the daemon creates it on
    its next start), so the count is unknown rather than 0."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='issue_finishes'"
    ).fetchone()
    if not exists:
        return None
    rows = conn.execute(
        """SELECT repo, issue_number, reopened_at FROM issue_finishes
           WHERE reopened_at >= ? AND reopened_at <= ?""",
        (int(since), int(now)),
    ).fetchall()
    return [dict(r) for r in rows]


def read_pr_times(conn: Any, since: int, now: int) -> dict[str, Any]:
    """``{"times", "oldest_ts"}``: per session, the first ``pr_opened`` and
    ``merged`` event time in ``[since, now]``, and the time of the oldest
    event the table still holds (``None`` when it holds none)."""
    marks = ",".join("?" for _ in _PR_KINDS)
    rows = conn.execute(
        f"""SELECT session_id, kind, MIN(ts) AS ts FROM events
            WHERE session_id IS NOT NULL AND ts >= ? AND ts <= ?
              AND kind IN ({marks})
            GROUP BY session_id, kind""",
        (int(since), int(now), *_PR_KINDS),
    ).fetchall()
    times: dict[str, dict[str, int]] = {}
    for r in rows:
        times.setdefault(r["session_id"], {})[r["kind"]] = int(r["ts"])
    (oldest,) = conn.execute("SELECT MIN(ts) FROM events").fetchone()
    return {"times": times, "oldest_ts": None if oldest is None else int(oldest)}


def _coverage_gap(
    runs: list[dict[str, Any]], oldest_ts: int | None, days: int,
) -> str | None:
    """Why the kept events cannot give these runs' PR times, or ``None``
    when they can (see the module docstring)."""
    if not runs:
        return None
    if oldest_ts is None:
        return "no events are kept, so these runs' PR times cannot be read"
    early = sum(1 for r in runs if r["started_at"] < oldest_ts)
    if not early:
        return None
    kept = datetime.fromtimestamp(oldest_ts, UTC).isoformat()
    return (
        f"the oldest event kept is from {kept}, after {early} of these runs "
        f"started, so their PR times may have been deleted; keep events for "
        f"at least {days} days (web.history_days) to show this"
    )


# --- shaping -------------------------------------------------------------------


def _median(values: list[int]) -> dict[str, Any]:
    return {
        "median": int(round(statistics.median(values))) if values else None,
        "n": len(values),
    }


def _measured(run: dict[str, Any]) -> RunUsage | None:
    """The run's recorded usage, or ``None`` when there is none or it
    cannot be read in full (a floor is not a run's usage)."""
    raw = run.get("usage_detail")
    if raw is None:
        return None
    try:
        usage = RunUsage.from_json(json.loads(raw))
    except (ValueError, RecursionError, TypeError):
        return None
    return usage if usage.complete else None


def _spend(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """``cost_per_run`` for these runs (see the module docstring), or
    ``None`` when none of the ended ones has its usage measured."""
    if not all("usage_detail" in r for r in runs):
        return None
    tokens: list[int] = []
    costs: list[float] = []
    without = 0
    for run in runs:
        if run["status"] not in _ENDED:
            continue
        usage = _measured(run)
        if usage is None:
            without += 1
            continue
        tokens.append(usage.counted)
        if usage.cost_usd is not None:
            costs.append(usage.cost_usd)
    if not tokens:
        return None
    return {
        "tokens": {
            "median": int(round(statistics.median(tokens))),
            "total": sum(tokens),
            "n": len(tokens),
        },
        "cost_usd": (
            {
                "median": round(statistics.median(costs), 4),
                "total": round(sum(costs), 4),
                "n": len(costs),
            }
            if costs else None
        ),
        "runs_without_usage": without,
    }


def _cost_gap(runs: list[dict[str, Any]]) -> str:
    """Why ``cost_per_run`` is ``null`` for these runs."""
    if not all("usage_detail" in r for r in runs):
        return COST_DB_GAP
    ended = sum(1 for r in runs if r["status"] in _ENDED)
    if not ended:
        return COST_NO_RUNS_GAP
    return (
        f"none of the {ended} run(s) that ended has its token usage recorded "
        "(runs from before #223, on a backend that is not measured, or whose "
        "usage could not be read); they are not counted as 0"
    )


def _counts(
    runs: list[dict[str, Any]],
    pr_times: dict[str, dict[str, int]] | None,
    came_back: int,
    reopened: int | None = None,
) -> dict[str, Any]:
    by_status = dict.fromkeys(_OUTCOMES, 0)
    other = 0
    to_pr: list[int] = []
    to_merge: list[int] = []
    for run in runs:
        started = run["started_at"]
        if type(started) is not int:
            raise TypeError(f"session {run['id']!r} has started_at {started!r}")
        if run["status"] in by_status:
            by_status[run["status"]] += 1
        else:
            other += 1
        if pr_times is not None:
            times = pr_times.get(run["id"], {})
            if "pr_opened" in times:
                to_pr.append(max(0, times["pr_opened"] - started))
            if "merged" in times:
                to_merge.append(max(0, times["merged"] - started))
    finished = by_status["done"] + by_status["failed"] + by_status["blocked"]
    return {
        "started": len(runs),
        **by_status,
        "other": other,
        "success_rate": (
            round(by_status["done"] / finished, 3) if finished else None
        ),
        "time_to_pr_s": None if pr_times is None else _median(to_pr),
        "time_to_merge_s": None if pr_times is None else _median(to_merge),
        "came_back": came_back,
        "reopened": reopened,
        "stuck": (
            sum(
                1 for r in runs
                if r["stuck_reason"] and not is_budget_reason(r["stuck_reason"])
            )
            if all("stuck_reason" in r for r in runs)
            else None
        ),
        "cost_per_run": _spend(runs),
    }


def _issues(rows: Iterable[dict[str, Any]]) -> list[tuple[str, int]]:
    return sorted({(r["repo"], int(r["issue_number"])) for r in rows})


def _window(
    days: int,
    *,
    now: int,
    runs: list[dict[str, Any]],
    came_back: list[dict[str, Any]],
    pr_times: dict[str, dict[str, int]] | None,
    oldest_ts: int | None,
    events_reason: str | None,
    reopens: list[dict[str, Any]] | None = None,
    reopens_reason: str | None = None,
) -> dict[str, Any]:
    since = window_start(now, days)
    runs = [r for r in runs if r["started_at"] >= since]
    back = _issues(r for r in came_back if r["started_at"] >= since)
    reopened = (
        None if reopens is None
        else sorted(
            (r["repo"], int(r["issue_number"]))
            for r in reopens if int(r["reopened_at"]) >= since
        )
    )

    unavailable: dict[str, str] = {}
    if _spend(runs) is None:
        unavailable["cost_per_run"] = _cost_gap(runs)
    if reopened is None:
        unavailable["reopened"] = reopens_reason or REOPEN_GAP
    if not all("stuck_reason" in r for r in runs):
        unavailable["stuck"] = STUCK_GAP
    times = pr_times
    reason = events_reason
    if reason is None:
        reason = _coverage_gap(runs, oldest_ts, days)
    if reason is not None or times is None:
        times = None
        reason = reason or EVENTS_GAP
        unavailable["time_to_pr_s"] = reason
        unavailable["time_to_merge_s"] = reason

    repos = sorted(
        {r["repo"] for r in runs} | {repo for repo, _ in back}
        | {repo for repo, _ in reopened or []}
    )
    by_repo = []
    for repo in repos:
        mine = [r for r in runs if r["repo"] == repo]
        n_back = sum(1 for rp, _ in back if rp == repo)
        n_reopened = (
            None if reopened is None
            else sum(1 for rp, _ in reopened if rp == repo)
        )
        by_repo.append({"repo": repo, **_counts(mine, times, n_back, n_reopened)})

    return {
        "days": days,
        "since_ts": since,
        "since": datetime.fromtimestamp(since, UTC).isoformat(),
        "until_ts": int(now),
        "until": datetime.fromtimestamp(now, UTC).isoformat(),
        "overall": _counts(
            runs, times, len(back), None if reopened is None else len(reopened),
        ),
        "by_repo": by_repo,
        "came_back_issues": [
            {"repo": repo, "issue_number": n, "url": github_url(repo, n)}
            for repo, n in back[:CAME_BACK_LIMIT]
        ],
        "reopened_issues": [
            {"repo": repo, "issue_number": n, "url": github_url(repo, n)}
            for repo, n in sorted(set(reopened or []))[:CAME_BACK_LIMIT]
        ],
        "unavailable": unavailable,
    }


def build_numbers(
    *,
    now: int,
    runs: list[dict[str, Any]],
    came_back: list[dict[str, Any]],
    events: dict[str, Any] | None,
    events_reason: str | None = None,
    reopens: list[dict[str, Any]] | None = None,
    reopens_reason: str | None = None,
) -> dict[str, Any]:
    """``{"windows": [<7 days>, <30 days>]}`` from rows read for the longest
    window. ``events`` is :func:`read_pr_times`'s answer, or ``None`` when
    the events could not be read (``events_reason`` says why). ``reopens``
    is :func:`read_reopens`'s, or ``None`` when unknown (``reopens_reason``
    says why when it is not that the table is missing)."""
    if events is None and events_reason is None:
        events_reason = EVENTS_GAP
    pr_times = None if events is None else events["times"]
    oldest_ts = None if events is None else events["oldest_ts"]
    return {
        "windows": [
            _window(
                days, now=now, runs=runs, came_back=came_back,
                pr_times=pr_times, oldest_ts=oldest_ts,
                events_reason=events_reason,
                reopens=reopens, reopens_reason=reopens_reason,
            )
            for days in WINDOWS
        ],
    }
