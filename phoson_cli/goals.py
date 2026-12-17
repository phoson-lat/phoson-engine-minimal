"""Long-running goals: keep the agent working until an independent reviewer agrees.

``/goal <objective>`` hands the agent an objective it pursues across as many
turns as it takes (hours, days, weeks). A :class:`GoalManager` belongs to one
:class:`~phoson_cli.controller.SessionController` and is a *wake provider*
(like :class:`~phoson_cli.tasks.TaskManager`): after every turn it queues the
next one, and the controller's wake loop runs it as soon as the agent is idle.

Protocol with the agent (plain text, no extra tool):

- ``GOAL_COMPLETE: <summary + evidence>`` — the agent claims the goal is met;
  an independent reviewer (a fresh, read-only-ish sub-agent that did not do
  the work) verifies it. Approved → the goal is *achieved*; rejected → the
  reviewer's feedback is sent back and work continues.
- ``GOAL_BLOCKED: <reason>`` — a human decision/access is needed; the goal
  pauses as *blocked*.
- anything else — the agent is simply told to keep going.

Guard rails: a periodic checkpoint review every ``review_every`` turns (also
catches a goal that is done but never declared), budgets (turns, wall-clock
hours, cost), exponential backoff on repeated errors, pause when the user
interrupts a turn, and a cap on rejected completion claims before handing
back to a human. State is persisted (atomic JSON) so goals survive restarts.

This module has no UI or engine dependencies: the controller injects the
reviewer, the cost reader and the notifier.
"""

import os
import re
import sys
import json
import time
import uuid
import asyncio
import logging
import contextlib
from typing import Any, Literal
from pathlib import Path
from dataclasses import field, asdict, dataclass
from collections.abc import Callable, Iterator, Awaitable

_LOGGER = logging.getLogger(__name__)

COMPLETE_MARKER = "GOAL_COMPLETE:"
BLOCKED_MARKER = "GOAL_BLOCKED:"

#: Leading glyph of a goal status notice; ``formatting.render_notice`` colours
#: the line from it (done=ok, review=accent, paused/stopped=warn).
GLYPH_DONE = "✓"
GLYPH_REVIEW = "◌"
GLYPH_PAUSED = "⏸"
GLYPH_STOPPED = "■"

GoalStatus = Literal["active", "paused", "blocked", "achieved", "stopped", "exhausted"]
_TERMINAL = frozenset({"achieved", "stopped", "exhausted"})

DEFAULT_MAX_TURNS = 500
DEFAULT_REVIEW_EVERY = 10
DEFAULT_MAX_REJECTIONS = 5
#: Consecutive failed turns before the goal pauses for a human.
MAX_CONSECUTIVE_ERRORS = 5
#: Pause between two goal turns, so an instantly-finishing turn never spins.
PACE_SECONDS = 2.0
_BACKOFF_BASE_SECONDS = 30.0
_BACKOFF_MAX_SECONDS = 600.0
_REPORT_CHARS = 6000
_FEEDBACK_CHARS = 4000
_HISTORY_KEEP = 20

_VERDICT_RE = re.compile(r"^\s*\**VERDICT:\s*(APPROVED|REJECTED)\b", re.I | re.M)


@dataclass
class Goal:
    """One goal and everything needed to resume it after a restart."""

    id: str
    objective: str
    session_id: str
    cwd: str = ""
    criteria: str = ""
    status: str = "active"
    created_at: float = 0.0
    updated_at: float = 0.0
    turns: int = 0
    turns_since_review: int = 0
    rejections: int = 0
    consecutive_errors: int = 0
    max_turns: int = DEFAULT_MAX_TURNS
    max_hours: float | None = None
    max_cost_usd: float | None = None
    review_every: int = DEFAULT_REVIEW_EVERY
    max_rejections: int = DEFAULT_MAX_REJECTIONS
    #: Spend attributed to this goal so far (survives restarts and session
    #: changes); ``cost_seen`` is the session total last folded into it.
    spent_usd: float = 0.0
    cost_seen: float = 0.0
    #: Bumped on every start/pause/resume/stop so a stale reviewer run can
    #: tell its result no longer applies.
    review_gen: int = 0
    #: ``work`` (agent turns) or ``reviewing`` (a reviewer run is in flight).
    phase: str = "work"
    #: Text of the next wake; empty while a turn / review is in flight.
    wake_text: str = ""
    #: A wake was delivered and its turn has not ended yet.
    in_flight: bool = False
    next_at: float = 0.0
    note: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL

    def summary_line(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        age = _format_age(now - self.created_at)
        text = (
            f"[{self.id}] {self.status} · {self.turns} turns · {age} · "
            f"{self.objective[:70]}"
        )
        if self.note and self.status != "active":
            text += f" — {self.note[:80]}"
        return text


@dataclass(frozen=True)
class GoalWake:
    """A delivered wake: the text that becomes the next user message."""

    goal_id: str
    text: str
    #: Duck-typed by the controller's wake rendering (``monitor``/``kind``).
    monitor: str = "goal"
    kind: str = "goal"


def _try_lock(fd: int) -> bool:
    """Take a non-blocking exclusive lock on ``fd``; False if it is held."""
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


Reviewer = Callable[[str], Awaitable[str]]
Notifier = Callable[[str, str], None]


class GoalManager:
    """Own the goals of one controller; implements the wake-provider protocol."""

    #: How long a save waits for the goals-file lock before leaving its
    #: changes pending for the next save.
    LOCK_TIMEOUT_S = 5.0

    def __init__(
        self,
        path: Path | None = None,
        *,
        reviewer: Reviewer | None = None,
        cost_fn: Callable[[], float] | None = None,
        notify: Notifier | None = None,
        now: Callable[[], float] = time.time,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._path = path
        self.reviewer = reviewer
        self._cost_fn = cost_fn
        self._notify = notify
        self._now = now
        self._on_change = on_change
        self._goals: dict[str, Goal] = {}
        self._reviews: set[asyncio.Task] = set()
        self._synced: dict[str, dict[str, Any]] = {}
        self._needs_recovery: set[str] = set()
        #: Goals whose turn or review this manager is running right now.
        self._live: set[str] = set()
        self._load()

    # ── persistence ───────────────────────────────────────────────────────

    def _read_disk(self) -> dict[str, dict[str, Any]]:
        if self._path is None or not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _LOGGER.warning("Could not read goals file %s", self._path, exc_info=True)
            return {}
        items = raw.get("goals", []) if isinstance(raw, dict) else []
        return {
            item["id"]: item
            for item in items
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }

    @staticmethod
    def _from_dict(item: dict[str, Any]) -> Goal | None:
        known = set(Goal.__dataclass_fields__)
        try:
            return Goal(**{k: v for k, v in item.items() if k in known})
        except TypeError:
            return None

    def _load(self) -> None:
        for gid, item in self._read_disk().items():
            goal = self._from_dict(item)
            if goal is None:
                continue
            goal.cost_seen = self._cost()
            self._goals[gid] = goal
            # What is on disk, so a later change (including recovery) differs
            # from it and gets written back.
            self._synced[gid] = asdict(goal)
            if self._interrupted(goal):
                self._needs_recovery.add(gid)

    @staticmethod
    def _interrupted(goal: Goal) -> bool:
        """Active goal left mid-turn or mid-review by a process that died."""
        return goal.status == "active" and (
            goal.phase == "reviewing" or (goal.in_flight and not goal.wake_text)
        )

    def _recover(self, goal: Goal) -> None:
        """Re-arm a goal whose previous process died mid-turn or mid-review."""
        goal.phase = "work"
        goal.in_flight = False
        # The first prompt may never have reached durable history, so
        # restate the whole goal rather than a one-line continuation.
        goal.wake_text = _first_prompt(goal)
        goal.next_at = 0.0

    def _recover_session(self, session_id: str | None) -> None:
        """Recover interrupted goals of the session this controller runs.

        Done lazily, per session: a goal another window is still driving must
        not be "recovered" out from under it just because this one loaded the
        shared file.
        """
        if not self._needs_recovery:
            return
        wanted = [
            gid
            for gid in list(self._needs_recovery)
            if (goal := self._goals.get(gid)) is not None
            and (session_id is None or goal.session_id == session_id)
        ]
        if not wanted:
            return

        def recover(disk: dict[str, dict[str, Any]]) -> None:
            # Runs under the file lock, on the record as it is *now*.
            for gid in wanted:
                goal = self._goals[gid]
                self._needs_recovery.discard(gid)
                item = disk.get(gid)
                fresh = self._from_dict(item) if item is not None else None
                if fresh is not None and asdict(fresh) != self._synced.get(gid):
                    # Another window moved this goal on since we loaded it:
                    # take its state and leave the recovery to whoever owns it.
                    goal.__dict__.update(fresh.__dict__)
                    self._synced[gid] = asdict(goal)
                elif gid not in self._live and self._interrupted(goal):
                    self._recover(goal)

        self._save(before_write=recover)

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Exclusive cross-process lock around the goals file.

        An OS lock (``flock`` / ``msvcrt.locking``) on a side file: it is held
        for exactly as long as its owner has the descriptor open and is
        released by the OS if the owner dies, so it can never expire under an
        active writer. Raises ``TimeoutError`` (an ``OSError``) if it cannot be
        taken within ``LOCK_TIMEOUT_S``: the caller keeps its changes pending
        and retries on the next save instead of writing without the lock.
        """
        assert self._path is not None
        lock = self._path.with_suffix(".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
        try:
            deadline = time.monotonic() + self.LOCK_TIMEOUT_S
            while not _try_lock(fd):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"goals file is locked: {lock}")
                time.sleep(0.02)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)

    def _save(
        self, before_write: Callable[[dict[str, dict[str, Any]]], None] | None = None
    ) -> None:
        """Write this manager's changes, merged with what other windows saved.

        Every controller sharing ``sessions_dir`` shares one file, so a save
        is a locked read-modify-write: only goals *this* manager changed
        replace their disk entry, and goals created or updated elsewhere are
        adopted instead of being overwritten by a stale snapshot.
        """
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:  # noqa: BLE001 — a UI refresh must not lose state
                _LOGGER.debug("goal on_change failed", exc_info=True)
        if self._path is None:
            if before_write is not None:
                before_write({})
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._file_lock():
                disk = self._read_disk()
                if before_write is not None:
                    before_write(disk)
                changed: set[str] = set()
                for gid, goal in self._goals.items():
                    current = asdict(goal)
                    if current == self._synced.get(gid):
                        continue
                    # A goal another window finished stays finished: a stale
                    # copy (e.g. a late recovery) must not reopen it.
                    on_disk = disk.get(gid)
                    if (
                        on_disk is not None
                        and on_disk.get("status") in _TERMINAL
                        and not goal.is_terminal
                    ):
                        continue
                    disk[gid] = current
                    changed.add(gid)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"goals": list(disk.values())}, indent=1),
                    encoding="utf-8",
                )
                tmp.replace(self._path)
        except OSError:
            _LOGGER.warning("Could not save goals to %s", self._path, exc_info=True)
            return
        for gid, item in disk.items():
            if gid in changed:
                continue
            fresh = self._from_dict(item)
            if fresh is None:
                continue
            local = self._goals.get(gid)
            if local is None:
                self._goals[gid] = fresh
            else:
                local.__dict__.update(fresh.__dict__)
        for gid, goal in self._goals.items():
            self._synced[gid] = asdict(goal)

    def _say(self, level: str, text: str) -> None:
        if self._notify is not None:
            try:
                self._notify(level, text)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("goal notify failed", exc_info=True)

    # ── queries ───────────────────────────────────────────────────────────

    def goals(self, cwd: str | None = None) -> list[Goal]:
        found = [g for g in self._goals.values() if cwd is None or g.cwd == cwd]
        return sorted(found, key=lambda g: g.created_at)

    def get(self, goal_id: str) -> Goal | None:
        goal_id = goal_id.strip().lstrip("#")
        if goal_id in self._goals:
            return self._goals[goal_id]
        matches = [g for gid, g in self._goals.items() if gid.startswith(goal_id)]
        return matches[0] if len(matches) == 1 and goal_id else None

    def active(self, session_id: str | None = None) -> Goal | None:
        for goal in self._goals.values():
            if goal.is_active and (session_id is None or goal.session_id == session_id):
                return goal
        return None

    def has_active(self) -> bool:
        return any(g.is_active for g in self._goals.values())

    # ── lifecycle ─────────────────────────────────────────────────────────

    def create(
        self,
        objective: str,
        session_id: str,
        cwd: str = "",
        *,
        criteria: str = "",
        max_turns: int | None = None,
        max_hours: float | None = None,
        max_cost_usd: float | None = None,
        review_every: int | None = None,
    ) -> Goal:
        """Start a goal for ``session_id``.

        Raises:
            ValueError: Empty objective, or the session already has an
                active goal.
        """
        objective = objective.strip()
        if not objective:
            raise ValueError("A goal needs an objective.")
        existing = self.active(session_id)
        if existing is not None:
            raise ValueError(
                f"Goal [{existing.id}] is already active in this session "
                "(/goal stop it first)."
            )
        now = self._now()
        goal = Goal(
            id=uuid.uuid4().hex[:6],
            objective=objective,
            session_id=session_id,
            cwd=cwd,
            criteria=criteria.strip(),
            created_at=now,
            updated_at=now,
            max_turns=max_turns or DEFAULT_MAX_TURNS,
            max_hours=max_hours,
            max_cost_usd=max_cost_usd,
            review_every=DEFAULT_REVIEW_EVERY if review_every is None else review_every,
            cost_seen=self._cost(),
        )
        goal.wake_text = _first_prompt(goal)
        self._goals[goal.id] = goal
        self._save()
        return goal

    def _finish(self, goal: Goal, status: str, note: str = "") -> None:
        self._live.discard(goal.id)
        goal.review_gen += 1
        goal.status = status
        goal.note = note
        goal.phase = "work"
        goal.wake_text = ""
        goal.in_flight = False
        goal.updated_at = self._now()
        self._save()

    def stop(self, goal_id: str) -> Goal | None:
        goal = self.get(goal_id)
        if goal is None or goal.is_terminal:
            return goal
        self._finish(goal, "stopped", "stopped by the user")
        return goal

    def pause(self, goal_id: str, note: str = "paused by the user") -> Goal | None:
        goal = self.get(goal_id)
        if goal is None or not goal.is_active:
            return goal
        self._account(goal)
        self._live.discard(goal.id)
        goal.review_gen += 1
        goal.status = "paused"
        goal.note = note
        goal.wake_text = ""
        goal.updated_at = self._now()
        self._save()
        return goal

    def resume(self, goal_id: str, session_id: str | None = None) -> Goal | None:
        """Reactivate a paused/blocked goal (optionally rebinding the session).

        Returns ``None`` for an unknown id.

        Raises:
            ValueError: The goal is finished, or the session has another
                active goal.
        """
        goal = self.get(goal_id)
        if goal is None:
            return None
        if goal.is_terminal:
            raise ValueError(f"Goal [{goal.id}] is {goal.status}; start a new one.")
        target = session_id or goal.session_id
        other = self.active(target)
        if other is not None and other.id != goal.id:
            raise ValueError(f"Goal [{other.id}] is already active in this session.")
        rebound = target != goal.session_id
        goal.session_id = target
        goal.review_gen += 1
        goal.status = "active"
        goal.note = ""
        goal.phase = "work"
        goal.in_flight = False
        goal.consecutive_errors = 0
        goal.next_at = 0.0
        # Spending so far stays on the goal; the new session's running total
        # becomes the reference for what is spent from here on.
        goal.cost_seen = self._cost()
        # A different session has none of the earlier conversation: restate
        # the whole goal instead of a one-line continuation.
        goal.wake_text = (
            _first_prompt(goal) if rebound else _continue_prompt(goal, resumed=True)
        )
        goal.updated_at = self._now()
        self._save()
        return goal

    # ── wake-provider protocol ────────────────────────────────────────────

    def _due(self, session_id: str | None) -> list[Goal]:
        self._recover_session(session_id)
        # A limit reached while idle (or restored after a long downtime) must
        # end the goal before another turn is dispatched, not after it.
        for goal in list(self._goals.values()):
            if (
                goal.is_active
                and goal.phase == "work"
                and not goal.in_flight
                and (session_id is None or goal.session_id == session_id)
            ):
                reason = self._budget_exhausted(goal)
                if reason:
                    self._finish(goal, "exhausted", reason)
                    self._say(
                        "warn", f"{GLYPH_STOPPED} Goal {goal.id} · stopped, {reason}"
                    )
        now = self._now()
        return [
            g
            for g in self._goals.values()
            if g.is_active
            and g.phase == "work"
            and g.wake_text
            and g.next_at <= now
            and (session_id is None or g.session_id == session_id)
        ]

    def pending_wakes(self, session_id: str | None = None) -> list[GoalWake]:
        return [GoalWake(g.id, g.wake_text) for g in self._due(session_id)]

    def drain_pending_wakes(self, session_id: str | None = None) -> list[GoalWake]:
        candidates = self._due(session_id)
        if not candidates:
            return []
        claimed: list[GoalWake] = []

        def claim(disk: dict[str, dict[str, Any]]) -> None:
            # Under the file lock, against the record as it is now: if another
            # window paused/stopped/advanced the goal since we last saw it,
            # adopt that instead of overwriting it with a stale claim.
            for goal in candidates:
                item = disk.get(goal.id)
                fresh = self._from_dict(item) if item is not None else None
                clean = asdict(goal) == self._synced.get(goal.id)
                if (
                    fresh is not None
                    and clean
                    and asdict(fresh) != self._synced.get(goal.id)
                ):
                    goal.__dict__.update(fresh.__dict__)
                    self._synced[goal.id] = asdict(goal)
                    continue
                claimed.append(GoalWake(goal.id, goal.wake_text))
                goal.wake_text = ""
                goal.in_flight = True
                self._live.add(goal.id)

        self._save(before_write=claim)
        # The save can fail (lock timeout): then nothing was persisted and the
        # claims are void; keep only wakes whose goal is still ours to run.
        return [
            w
            for w in claimed
            if (g := self._goals.get(w.goal_id)) is not None
            and g.is_active
            and g.in_flight
            and g.id in self._live
        ]

    def render_wake_message(self, events: list[GoalWake]) -> str:
        return "\n\n".join(event.text for event in events)

    def monitor_status(self) -> str | None:
        goal = self.active()
        if goal is None:
            return None
        return f"🎯 goal {goal.turns}t" + (
            " (review)" if goal.phase == "reviewing" else ""
        )

    # ── turn end: decide what happens next ────────────────────────────────

    def on_turn_end(self, outcome: Any, session_id: str) -> None:
        """Called by the controller after every turn of ``session_id``."""
        goal = self.active(session_id)
        # Only a turn this goal started counts: a turn that was already
        # running when the goal was created (or while it waited for a
        # review) must not consume its first prompt.
        if goal is None or goal.phase != "work" or not goal.in_flight:
            return
        self._account(goal)
        now = self._now()
        status = getattr(outcome, "status", "")
        goal.in_flight = False
        self._live.discard(goal.id)
        goal.updated_at = now

        if status == "cancelled":
            self.pause(goal.id, "interrupted by the user")
            self._say(
                "info",
                f"{GLYPH_PAUSED} Goal {goal.id} · paused, turn interrupted "
                "— /goal resume to continue",
            )
            return
        if status != "done":
            goal.consecutive_errors += 1
            if goal.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                self.pause(goal.id, f"{goal.consecutive_errors} turns failed in a row")
                self._say(
                    "warn",
                    f"{GLYPH_PAUSED} Goal {goal.id} · paused after repeated "
                    "errors — /goal resume to retry",
                )
                return
            delay = min(
                _BACKOFF_BASE_SECONDS * 2 ** (goal.consecutive_errors - 1),
                _BACKOFF_MAX_SECONDS,
            )
            goal.next_at = now + delay
            goal.wake_text = _continue_prompt(goal, retry=True)
            self._save()
            return

        goal.consecutive_errors = 0
        goal.turns += 1
        goal.turns_since_review += 1
        report = (getattr(outcome, "final_content", None) or "").strip()

        blocked = _marker_text(report, BLOCKED_MARKER)
        if blocked is not None:
            goal.status = "blocked"
            goal.note = blocked[:300] or "the agent asked for help"
            goal.wake_text = ""
            self._save()
            self._say(
                "warn",
                f"{GLYPH_PAUSED} Goal {goal.id} · blocked: {goal.note} "
                "— reply, then /goal resume",
            )
            return

        reason = self._budget_exhausted(goal)
        if reason:
            self._finish(goal, "exhausted", reason)
            self._say("warn", f"{GLYPH_STOPPED} Goal {goal.id} · stopped, {reason}")
            return

        claimed = _marker_text(report, COMPLETE_MARKER)
        periodic = (
            bool(goal.review_every) and goal.turns_since_review >= goal.review_every
        )
        if (claimed is not None or periodic) and self.reviewer is not None:
            self._start_review(goal, report, claimed is not None)
            return

        goal.next_at = now + PACE_SECONDS
        goal.wake_text = _continue_prompt(goal)
        self._save()

    def _budget_exhausted(self, goal: Goal) -> str:
        if goal.turns >= goal.max_turns:
            return f"reached the turn limit ({goal.max_turns})"
        if goal.max_hours is not None:
            if self._now() - goal.created_at >= goal.max_hours * 3600:
                return f"reached the time limit ({goal.max_hours:g} h)"
        if goal.max_cost_usd is not None:
            spent = goal.spent_usd + max(0.0, self._cost() - goal.cost_seen)
            if spent >= goal.max_cost_usd:
                return f"reached the cost limit (${goal.max_cost_usd:g})"
        return ""

    def _account(self, goal: Goal) -> None:
        """Fold the session spend since last look into the goal's own total."""
        now = self._cost()
        goal.spent_usd += max(0.0, now - goal.cost_seen)
        goal.cost_seen = now

    def rebase_costs(self, session_id: str) -> None:
        """``session_id`` became the controller's session: re-anchor its goals.

        Only that session's goals: the cost total now readable belongs to it,
        not to goals bound to other sessions.
        """
        for gid, goal in self._goals.items():
            if goal.is_active and goal.session_id == session_id:
                goal.cost_seen = self._cost()
            # Opening a session is when interrupted work in it is picked up:
            # a record another window is still driving looks identical to an
            # orphan, so only goals of the session being opened are candidates.
            if (
                goal.session_id == session_id
                and gid not in self._live
                and self._interrupted(goal)
            ):
                self._needs_recovery.add(gid)

    def _cost(self) -> float:
        if self._cost_fn is None:
            return 0.0
        try:
            return float(self._cost_fn())
        except Exception:  # noqa: BLE001
            return 0.0

    # ── review ────────────────────────────────────────────────────────────

    def _start_review(self, goal: Goal, report: str, claimed: bool) -> None:
        goal.phase = "reviewing"
        goal.review_gen += 1
        gen = goal.review_gen
        self._live.add(goal.id)
        goal.wake_text = ""
        self._save()
        what = "completion claimed" if claimed else f"checkpoint at turn {goal.turns}"
        self._say(
            "info",
            f"{GLYPH_REVIEW} Goal {goal.id} · {what} — reviewer verifying…",
        )
        try:
            task = asyncio.get_running_loop().create_task(
                self._review(goal, report, claimed, gen), name=f"goal:{goal.id}:review"
            )
        except RuntimeError:  # no loop (sync caller): skip the review, keep going
            goal.phase = "work"
            goal.wake_text = _continue_prompt(goal)
            self._save()
            return
        self._reviews.add(task)
        task.add_done_callback(self._reviews.discard)
        task.add_done_callback(
            lambda _t, g=goal, n=gen: (
                self._live.discard(g.id) if g.review_gen == n else None
            )
        )

    async def _review(self, goal: Goal, report: str, claimed: bool, gen: int) -> None:
        assert self.reviewer is not None
        verdict: bool | None = None
        feedback = ""
        try:
            text = await self.reviewer(_review_prompt(goal, report, claimed))
            verdict, feedback = parse_verdict(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a failed review is not a verdict
            _LOGGER.warning("Goal review failed", exc_info=True)
            feedback = f"the reviewer could not run ({exc})"
        if not goal.is_active or goal.phase != "reviewing" or goal.review_gen != gen:
            return  # stopped/paused/resumed while the reviewer worked
        # The reviewer's spend is already in the session total: fold it into
        # the goal before any outcome (a pause would otherwise lose it).
        self._account(goal)
        now = self._now()
        goal.phase = "work"
        goal.updated_at = now
        goal.turns_since_review = 0
        goal.history = [
            *goal.history,
            {
                "at": now,
                "turn": goal.turns,
                "claimed": claimed,
                "verdict": {True: "approved", False: "rejected", None: "inconclusive"}[
                    verdict
                ],
                "feedback": feedback[:1000],
            },
        ][-_HISTORY_KEEP:]

        if verdict is True:
            self._finish(goal, "achieved", "approved by the reviewer")
            self._say(
                "info",
                f"{GLYPH_DONE} Goal {goal.id} achieved · "
                f"{goal.turns} turn{'s' if goal.turns != 1 else ''} · "
                "reviewer approved",
            )
            return
        if verdict is False and claimed:
            goal.rejections += 1
            if goal.rejections >= goal.max_rejections:
                goal.status = "paused"
                goal.note = f"reviewer rejected {goal.rejections} completion claims"
                goal.wake_text = ""
                self._save()
                self._say(
                    "warn",
                    f"{GLYPH_PAUSED} Goal {goal.id} · paused, {goal.note} "
                    "— review it, then /goal resume",
                )
                return
        goal.next_at = now + PACE_SECONDS
        goal.wake_text = _feedback_prompt(goal, verdict, claimed, feedback)
        self._save()

    async def aclose(self) -> None:
        """Cancel in-flight reviews; their goals are re-armed on next load."""
        for task in list(self._reviews):
            task.cancel()
        for task in list(self._reviews):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


# ── pure helpers ──────────────────────────────────────────────────────────


def parse_verdict(text: str) -> tuple[bool | None, str]:
    """``(approved, feedback)`` from a reviewer reply; ``None`` if unparseable.

    The last ``VERDICT: APPROVED|REJECTED`` line wins; everything before it
    is the reviewer's analysis (kept as feedback).
    """
    matches = list(_VERDICT_RE.finditer(text or ""))
    if not matches:
        return None, (text or "").strip()[-_FEEDBACK_CHARS:]
    last = matches[-1]
    body = (text[: last.start()] + text[last.end() :]).strip()
    return last.group(1).upper() == "APPROVED", body[-_FEEDBACK_CHARS:]


def _marker_text(report: str, marker: str) -> str | None:
    """Text after ``marker`` when a line of ``report`` starts with it."""
    for index, line in enumerate(report.splitlines()):
        stripped = line.strip().lstrip("*_`# ").strip()
        if stripped.upper().startswith(marker):
            rest = stripped[len(marker) :].strip()
            tail = "\n".join(report.splitlines()[index + 1 :]).strip()
            return (rest + ("\n" + tail if tail else "")).strip()
    return None


def _format_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 86400:
        return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 60}m"


def _goal_block(goal: Goal) -> str:
    text = f"Goal: {goal.objective}"
    if goal.criteria:
        text += f"\nAcceptance criteria: {goal.criteria}"
    return text


def _short(goal: Goal, limit: int = 100) -> str:
    text = " ".join(goal.objective.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_MARKERS_HINT = f"`{COMPLETE_MARKER}` + evidence when done, `{BLOCKED_MARKER}` if stuck"

#: Every goal message opens with ``[GOAL] <kind>[ · <detail>]``: the model reads
#: it as-is and the front ends parse it (``formatting.render_goal_turn``) to draw
#: a compact card instead of a user-coloured wall of text.
GOAL_HEADER = "[GOAL]"
#: Closes a goal message, so anything the user typed after it stays separate.
GOAL_END = "[/GOAL]"
#: Reviewer feedback is model-written text derived from project files: it is
#: delimited so the controller can mark it ``untrusted`` (never the user's own
#: intent for the permission guardian), while the objective stays trusted.
FEEDBACK_OPEN = "<goal-reviewer-feedback>"
FEEDBACK_CLOSE = "</goal-reviewer-feedback>"


def _first_prompt(goal: Goal) -> str:
    # The only long goal message: later turns are one-liners.
    return (
        f"{GOAL_HEADER} start\n"
        f"{_goal_block(goal)}\n"
        "Long-running goal: work autonomously over as many turns as it takes, "
        "without asking for confirmation; you are re-activated after every "
        f"turn. When fully achieved, end with a line `{COMPLETE_MARKER}` + "
        "summary and evidence (files, tests, commands); an independent "
        "reviewer verifies it against the real project, so never claim early. "
        f"If you need a human, end with `{BLOCKED_MARKER} <need>`.\n{GOAL_END}"
    )


def _continue_prompt(goal: Goal, *, retry: bool = False, resumed: bool = False) -> str:
    detail = "retry" if retry else "resumed" if resumed else f"turn {goal.turns + 1}"
    note = {
        "retry": "The previous turn failed; retry it. ",
        "resumed": "The goal was resumed; re-check the current state first. ",
    }.get(detail, "")
    return (
        f"{GOAL_HEADER} continue · {detail}\n"
        f"{note}{_short(goal)} — {_MARKERS_HINT}.\n{GOAL_END}"
    )


def _feedback_prompt(
    goal: Goal, verdict: bool | None, claimed: bool, feedback: str
) -> str:
    if verdict is False and claimed:
        head = f"rejected · {goal.rejections}/{goal.max_rejections}"
    elif verdict is False:
        head = f"checkpoint · turn {goal.turns}"
    else:
        head = "no-verdict"
    body = feedback or "(none)"
    # Removing a tag can splice its neighbours into a new one
    # (``</goal-reviewer-</goal-reviewer-feedback>feedback>``): repeat until
    # no delimiter is left.
    while FEEDBACK_CLOSE in body or FEEDBACK_OPEN in body:
        body = body.replace(FEEDBACK_CLOSE, "").replace(FEEDBACK_OPEN, "")
    return (
        f"{GOAL_HEADER} {head}\n"
        f"Goal: {_short(goal)}\n"
        f"{FEEDBACK_OPEN}\n{body}\n{FEEDBACK_CLOSE}\n"
        f"Fix it, then {_MARKERS_HINT}.\n{GOAL_END}"
    )


def split_untrusted(text: str) -> list[tuple[str, bool]]:
    """Split a message into ``(text, untrusted)`` parts around reviewer feedback.

    Only the delimited feedback (tags included) is untrusted; everything else,
    objective and instructions, keeps the user's authority.
    """
    parts: list[tuple[str, bool]] = []
    rest = text
    while FEEDBACK_OPEN in rest:
        before, _, tail = rest.partition(FEEDBACK_OPEN)
        body, sep, after = tail.partition(FEEDBACK_CLOSE)
        if not sep:  # unterminated: treat the whole remainder as untrusted
            body, after = tail, ""
        if before:
            parts.append((before, False))
        parts.append((f"{FEEDBACK_OPEN}{body}{FEEDBACK_CLOSE}", True))
        rest = after
    if rest or not parts:
        parts.append((rest, False))
    return parts


def _review_prompt(goal: Goal, report: str, claimed: bool) -> str:
    why = (
        "The agent claims the goal is complete."
        if claimed
        else "This is a periodic checkpoint: decide whether the goal is "
        "already fully met and what is still missing."
    )
    return (
        "You are an independent reviewer. You did NOT do this work and must "
        "not trust the agent's own report: verify the real state of the "
        "project with your tools (read files, search, run the tests or "
        "commands that prove the goal). Do not modify any file.\n\n"
        f"{_goal_block(goal)}\n\n{why}\n\n"
        f"Agent's latest report:\n---\n{report[-_REPORT_CHARS:]}\n---\n\n"
        "Reply with your findings. If something is missing or wrong, list "
        "concrete, actionable items. END your reply with exactly one line: "
        "`VERDICT: APPROVED` only if every part of the goal is met and "
        "verified, otherwise `VERDICT: REJECTED`."
    )
