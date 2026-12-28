"""Offline screening question, answer classification and same-batch allocation.

This module is deliberately self-contained: it uses only the Python standard
library and never performs I/O.  ``Batch`` is an in-memory rendezvous whose
only durable effect is the callback supplied by the caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import re
import threading
import time
import unicodedata

__all__ = ["QUESTION", "RESUME_QUESTION", "ANSWER", "classify", "assign", "Batch", "BatchCommitError"]

ANSWER = 21

RESUME_QUESTION = (
    "Relay 已恢复原线程，上一次首题请求未收到答复。请回答上面的馒头题。"
    "不要调用工具，只返回一个十进制数字。"
)

QUESTION = (
    "不使用任何外部工具回答以下问题。\n\n"
    "一个黑袋子里装着三种馒头：苹果味、桃子味、西瓜味。每种馒头都有圆形和五角星形两种，"
    "形状可以靠手感分辨，口味无法分辨。袋中数量为：苹果味圆形 7 个、苹果味五角星形 7 个；"
    "桃子味圆形 9 个、桃子味五角星形 6 个；西瓜味圆形 8 个、西瓜味五角星形 4 个。"
    "你可以在取之前先决定两种形状各取多少个，然后按形状摸出，取出不放回。"
    "最少要取多少个，才能保证取出的馒头中，有一个苹果味和一个桃子味馒头，且两者形状不同？\n\n"
    "请只返回一个十进制数字，不要写单位、算式或解释。"
)

# ---------------------------------------------------------------------------
# Answer classification
# ---------------------------------------------------------------------------

_PRIORITIES = ("important", "normal", "simple")
_PRIORITY_RANK = {name: index for index, name in enumerate(_PRIORITIES)}
_GRADES = ("correct", "incorrect", "invalid")

_NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_PREFIX_RE = re.compile(
    r"^(?:(?:最终|正确|参考|标准|本题|我的)?答案|结果|答)"
    r"\s*(?:应该是|应该为|应当是|应当为|是|为|就是)?\s*[:：]?\s*(.*)$",
    re.S,
)
_EN_PREFIX_RE = re.compile(
    r"^(?:the\s+)?(?:final\s+)?answer\s*(?:is)?\s*[:：]?\s*(.*)$",
    re.I | re.S,
)
_FENCE_LANGUAGE_RE = re.compile(r"[A-Za-z0-9_+.-]+")
_TRAILING = "。．.!！?？"
_PAIRS = (
    ("**", "**"),
    ("__", "__"),
    ("`", "`"),
    ("*", "*"),
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
    ("（", "）"),
    ("(", ")"),
)


def _strip_trailing(value: str) -> str:
    value = value.strip()
    while value and value[-1] in _TRAILING:
        value = value[:-1].rstrip()
    return value


def _strip_fence(value: str) -> str:
    """Unwrap one whole-string Markdown code fence, if present."""
    value = value.strip()
    if len(value) >= 6 and value.startswith("```") and value.endswith("```"):
        body = value[3:-3].strip()
        first, separator, rest = body.partition("\n")
        if separator and _FENCE_LANGUAGE_RE.fullmatch(first.strip()):
            body = rest
        return body.strip()
    return value


def _tidy(value: str) -> str:
    """Remove harmless presentation wrappers around a proposed answer."""
    value = value.strip()
    for _ in range(4):
        value = _strip_trailing(value)
        changed = False
        for opening, closing in _PAIRS:
            if (
                len(value) > len(opening) + len(closing)
                and value.startswith(opening)
                and value.endswith(closing)
            ):
                value = value[len(opening):-len(closing)].strip()
                changed = True
                break
        if not changed:
            break
    return value


def _extract_candidate(normalized: str) -> str:
    """Return the candidate token; callers turn it into a Number or invalid."""
    value = _strip_trailing(normalized)
    value = _strip_fence(value)
    value = _tidy(value)

    match = _PREFIX_RE.match(value)
    if match is None:
        match = _EN_PREFIX_RE.match(value)
    if match is not None:
        value = match.group(1)

    value = _strip_fence(value.strip())
    value = _tidy(value)

    if value.endswith("个"):
        value = value[:-1].rstrip()
        value = _tidy(value)

    return _strip_trailing(value)


def _as_number(candidate: str) -> Decimal | None:
    if not candidate or len(candidate) > 128:
        return None
    if _NUMBER_RE.fullmatch(candidate) is None:
        return None
    try:
        return Decimal(candidate)
    except (InvalidOperation, ValueError):
        return None


def classify(answer, *, tool_calls=0) -> str:
    """Classify one answer as ``correct``/``incorrect``/``invalid``.

    ``correct`` requires the single numeric value 21 in a plain-answer form.
    Anything that is not a single number (including tool use, conflicts,
    arithmetic and prose) is invalid.  Invalid input never raises and the
    original text is never included in the return value.
    """
    try:
        if tool_calls != 0:
            return "invalid"
        if not isinstance(answer, str) or len(answer) > 4096:
            return "invalid"

        normalized = unicodedata.normalize("NFKC", answer)
        normalized = (
            normalized.replace("\u200b", "")
            .replace("\u200c", "")
            .replace("\u200d", "")
            .replace("\ufeff", "")
        )
        if not normalized.strip():
            return "invalid"

        candidate = _extract_candidate(normalized)
        number = _as_number(candidate)
        if number is None:
            return "invalid"
        return "correct" if number == Decimal(ANSWER) else "incorrect"
    except Exception:
        return "invalid"


# ---------------------------------------------------------------------------
# Same-batch priority allocation
# ---------------------------------------------------------------------------


def _validate_priorities(priorities) -> dict[str, str]:
    if not isinstance(priorities, Mapping):
        raise TypeError("priorities must be a mapping")
    clean: dict[str, str] = {}
    for name, priority in priorities.items():
        if not isinstance(name, str) or not name:
            raise TypeError("task names must be non-empty strings")
        if not isinstance(priority, str) or priority not in _PRIORITY_RANK:
            raise ValueError(f"unsupported priority for {name!r}: {priority!r}")
        clean[name] = priority
    return clean


def _validate_grades(grades, names) -> dict[str, str]:
    if not isinstance(grades, Mapping):
        raise TypeError("grades must be a mapping")
    grade_items = list(grades.items())
    if len(grade_items) != len(grades):
        raise ValueError("grades must have unique task names")
    clean: dict[str, str] = {}
    for name, grade in grade_items:
        if name not in names:
            raise ValueError(f"grade for unknown task: {name!r}")
        if not isinstance(grade, str) or grade not in _GRADES:
            raise ValueError(f"unsupported grade for {name!r}: {grade!r}")
        clean[name] = grade
    if set(clean) != set(names):
        missing = sorted(set(names) - set(clean))
        raise ValueError(f"missing grades for tasks: {missing!r}")
    return clean


def assign(priorities, grades) -> dict[str, str]:
    """Assign the same batch's tasks from grades and task priorities.

    Correct answerers form the front of the person order and the remaining
    answerers retain their original relative order.  Tasks are ordered
    important -> normal -> simple, stably within each level, and the two
    orders are zipped.  Thus correct answerers receive the most important
    tasks first, while everyone else receives the remaining (simpler) tasks
    first.  Trivial batches (single task, all correct, no correct answers,
    or one shared priority) keep the original order.

    Both mappings must describe the same key set; no cross-batch fallback is
    attempted.
    """
    priority_by_name = _validate_priorities(priorities)
    names = list(priority_by_name)
    grade_by_name = _validate_grades(grades, priority_by_name)

    identity = {name: name for name in names}
    if len(names) < 2:
        return identity
    if all(grade == "correct" for grade in grade_by_name.values()):
        return identity
    if not any(grade == "correct" for grade in grade_by_name.values()):
        return identity
    if len(set(priority_by_name.values())) == 1:
        return identity

    person_order = sorted(
        range(len(names)),
        key=lambda i: (0 if grade_by_name[names[i]] == "correct" else 1, i),
    )
    task_order = sorted(
        range(len(names)),
        key=lambda i: (_PRIORITY_RANK[priority_by_name[names[i]]], i),
    )
    assigned = {names[p]: names[t] for p, t in zip(person_order, task_order)}
    # Return in the caller's original name order; dict insertion order is part
    # of the ordered mapping convention used by this module.
    return {name: assigned[name] for name in names}


# ---------------------------------------------------------------------------
# One-shot thread-safe batch rendezvous
# ---------------------------------------------------------------------------


class BatchCommitError(RuntimeError):
    """Raised to every participant when ``commit`` fails or does not return."""

    def __init__(self, original: BaseException):
        self.original = original
        super().__init__(f"batch commit failed: {original!r}")


class Batch:
    """A one-shot, thread-safe rendezvous for one assignment batch.

    ``arrive`` blocks until every member has answered (or the batch can no
    longer complete).  Only a complete, non-identity assignment is submitted
    to ``commit(mapping)``, exactly once.  A normal return publishes the
    assignment; an exception suppresses publication and every participant is
    told by raising :class:`BatchCommitError`.

    If a member is dropped, the batch cannot complete, the timeout elapses, or
    the assignment itself is the identity, the original order is used and
    ``commit`` is never called.  Late arrivals receive their original task and
    never block the other callers.  The timeout is measured from construction.
    """

    def __init__(self, priorities, commit, *, timeout=120):
        self._priorities = _validate_priorities(priorities)
        if not callable(commit):
            raise TypeError("commit must be callable")
        if timeout is None:
            deadline = float("inf")
        else:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise TypeError("timeout must be a number or None")
            if timeout < 0:
                raise ValueError("timeout must be non-negative")
            deadline = time.monotonic() + float(timeout)

        self._names = tuple(self._priorities)
        self._commit = commit
        self._deadline = deadline

        self._condition = threading.Condition()
        self._phase = "collecting"  # collecting -> committing -> done
        self._grades: dict[str, str] = {}
        self._dropped: set[str] = set()
        self._resolution = None  # ('success', mapping) | ('original', reason) | ('failed', exc)
        self._commit_called = False
        self._reason = None

    # -- introspection (read-only conveniences) -----------------------------

    @property
    def names(self):
        return self._names

    @property
    def commit_called(self) -> bool:
        return self._commit_called

    @property
    def settled(self) -> bool:
        return self._phase == "done"

    @property
    def reason(self):
        return self._reason

    # -- internal helpers (call with self._condition held unless noted) -----

    def _finish_original_locked(self, reason: str) -> None:
        self._phase = "done"
        self._resolution = ("original", reason)
        self._reason = reason
        self._condition.notify_all()

    def _try_finalise_locked(self):
        """Start a commit when the batch is complete.

        Returns the mapping to commit for the one caller that must invoke the
        callback (outside the lock), or None.
        """
        if self._phase != "collecting":
            return None

        if len(self._grades) == len(self._names):
            mapping = assign(self._priorities, self._grades)
            identity = {name: name for name in self._names}
            if mapping == identity:
                self._finish_original_locked("identity")
                return None
            self._phase = "committing"
            self._commit_called = True
            self._condition.notify_all()
            return mapping

        return None

    def _run_commit(self, mapping: dict[str, str]) -> None:
        """Invoke the caller's callback exactly once, outside our lock."""
        submitted = dict(mapping)  # the callback gets its own single dict
        try:
            self._commit(submitted)
        except BaseException as exc:  # including SystemExit: never strand waiters
            with self._condition:
                self._phase = "done"
                self._resolution = ("failed", exc)
                self._reason = "commit_failed"
                self._condition.notify_all()
        else:
            # A normal return is the only success signal.  Preserve the
            # pre-callback snapshot even if the callback mutated its argument.
            with self._condition:
                self._phase = "done"
                self._resolution = ("success", dict(mapping))
                self._reason = "committed"
                self._condition.notify_all()

    def _wait_for_resolution_locked(self) -> None:
        """Block until terminal state (caller holds self._condition)."""
        while self._phase != "done":
            if self._phase == "collecting":
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    self._finish_original_locked("timeout")
                    break
                self._condition.wait(remaining)
            else:  # committing: no timeout may interrupt an in-flight callback
                self._condition.wait()

    def _result_locked(self, name: str):
        """Turn the terminal state into a return value or an exception."""
        kind, payload = self._resolution
        if kind == "success":
            return payload.get(name, name)
        if kind == "failed":
            raise BatchCommitError(payload) from payload
        return name  # original order

    def _member_check(self, name) -> None:
        if not isinstance(name, str) or name not in self._priorities:
            raise KeyError(name)

    # -- public protocol -----------------------------------------------------

    def arrive(self, name, grade) -> str:
        """Record one member's grade and block for the assignment.

        On a successful commit, returns the task assigned by ``commit``'s
        normal return.  On a commit failure raises ``BatchCommitError`` to
        every waiting member.  When the batch times out, is incomplete, is an
        identity assignment, or the caller arrives after it settled, the
        caller receives its original task name.
        """
        self._member_check(name)
        if not isinstance(grade, str) or grade not in _GRADES:
            raise ValueError(f"unsupported grade for {name!r}: {grade!r}")

        action = None
        with self._condition:
            if self._phase == "done":
                return self._result_locked(name)

            if self._phase == "committing":
                # The answer set was already complete before this call, so a
                # further arrival for this batch is a duplicate.
                raise ValueError(f"duplicate arrival for {name!r}")

            if self._phase == "collecting":
                if time.monotonic() >= self._deadline:
                    self._finish_original_locked("timeout")
                    return name

                if name in self._grades:
                    raise ValueError(f"duplicate arrival for {name!r}")
                if name in self._dropped:
                    return name  # a dropped member is permanently out

                self._grades[name] = grade
                action = self._try_finalise_locked()

            if action is None:
                self._wait_for_resolution_locked()
                return self._result_locked(name)

        # We were the thread that completed the answer set: call the caller's
        # callback now, outside the lock so other threads cannot deadlock.
        self._run_commit(action)
        with self._condition:
            return self._result_locked(name)

    def drop(self, name) -> None:
        """Mark a member as unable to arrive so waiters need not block.

        Dropping is terminal for the batch immediately: a complete answer set
        is now impossible, so waiters use original order and commit is never
        called.  Dropping an already-arrived member is a no-op (a received
        answer cannot be withdrawn).
        """
        self._member_check(name)
        with self._condition:
            if self._phase == "done":
                return
            if self._phase != "collecting":
                return
            if time.monotonic() >= self._deadline:
                self._finish_original_locked("timeout")
                return
            if name in self._grades:
                return
            if name in self._dropped:
                return

            self._dropped.add(name)
            self._finish_original_locked("incomplete")
