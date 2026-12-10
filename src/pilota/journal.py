"""Durable replay of successful workflow steps."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from contextlib import suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Lock
from typing import Any, Protocol
from uuid import uuid4

from pydantic_core import to_jsonable_python

from pilota._threads import run_in_thread
from pilota.errors import JournalError

_FORMAT_VERSION = 1
_active_journal: ContextVar[Journal | None] = ContextVar("pilota_active_journal", default=None)
_parent_stack: ContextVar[tuple[int, ...]] = ContextVar("pilota_journal_parents", default=())
_sync_active_lock = Lock()
_sync_active_journal: Journal | None = None
_open_paths_lock = Lock()
_open_paths: dict[Path, Journal] = {}


class _JournalStore(Protocol):
    def load(self) -> list[_Record]: ...

    def append(self, record: _Record) -> None: ...

    def replace(self, records: list[_Record]) -> None: ...

    def archive(self) -> Path | None: ...


@dataclass(frozen=True)
class _Record:
    sequence: int
    parent: int | None
    kind: str
    fingerprint: str
    data: Mapping[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {
            "version": _FORMAT_VERSION,
            "sequence": self.sequence,
            "parent": self.parent,
            "kind": self.kind,
            "fingerprint": self.fingerprint,
            "data": self.data,
        }

    @classmethod
    def from_json(cls, value: object) -> _Record:
        if not isinstance(value, Mapping):
            raise JournalError("Journal record must be a JSON object")
        if value.get("version") != _FORMAT_VERSION:
            raise JournalError(f"Unsupported journal version: {value.get('version')!r}")
        sequence = value.get("sequence")
        parent = value.get("parent")
        kind = value.get("kind")
        fingerprint = value.get("fingerprint")
        data = value.get("data")
        if not isinstance(sequence, int) or sequence < 0:
            raise JournalError("Journal record sequence must be a non-negative integer")
        if parent is not None and (not isinstance(parent, int) or parent < 0):
            raise JournalError("Journal record parent must be a non-negative integer or null")
        if not isinstance(kind, str) or not kind:
            raise JournalError("Journal record kind must be a non-empty string")
        if not isinstance(fingerprint, str) or not fingerprint.startswith("sha256:"):
            raise JournalError("Journal record fingerprint must be a sha256 value")
        if not isinstance(data, Mapping):
            raise JournalError("Journal record data must be a JSON object")
        return cls(sequence, parent, kind, fingerprint, dict(data))


@dataclass(frozen=True)
class _JournalCall:
    """A single journal-aware operation."""

    sequence: int
    parent: int | None
    kind: str
    fingerprint: str
    replayed: Mapping[str, Any] | None = None
    replay_ended: bool = False


class _JsonlStore:
    def __init__(self, path: Path) -> None:
        self.path = path / "journal.jsonl" if path.is_dir() else path

    def load(self) -> list[_Record]:
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as error:
            raise JournalError(f"Could not read journal {self.path}: {error}") from error

        records: list[_Record] = []
        incomplete_tail = False
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                if index == len(lines) - 1:
                    incomplete_tail = True
                    break
                raise JournalError(
                    f"Journal contains invalid JSON on line {index + 1}: {error}"
                ) from error
            records.append(_Record.from_json(value))

        records.sort(key=lambda record: record.sequence)
        sequences = [record.sequence for record in records]
        if len(sequences) != len(set(sequences)):
            raise JournalError("Journal contains duplicate sequence numbers")
        if incomplete_tail:
            self.replace(records)
        return records

    def append(self, record: _Record) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            record.to_json(),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        try:
            with self.path.open("a+b") as stream:
                stream.seek(0, os.SEEK_END)
                if stream.tell() > 0:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        stream.seek(0, os.SEEK_END)
                        stream.write(b"\n")
                stream.seek(0, os.SEEK_END)
                stream.write(line + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as error:
            raise JournalError(f"Could not append journal {self.path}: {error}") from error

    def replace(self, records: list[_Record]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                for record in sorted(records, key=lambda item: item.sequence):
                    json.dump(
                        record.to_json(),
                        stream,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                    stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except OSError as error:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise JournalError(f"Could not replace journal {self.path}: {error}") from error

    def archive(self) -> Path | None:
        if not self.path.exists():
            return None
        archive = self.path.with_name(f"{self.path.name}.archive-{uuid4().hex[:12]}")
        temporary = archive.with_name(f".{archive.name}.{uuid4().hex}.tmp")
        try:
            with self.path.open("rb") as source, temporary.open("wb") as destination:
                while chunk := source.read(1024 * 1024):
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            os.replace(temporary, archive)
        except OSError as error:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise JournalError(f"Could not archive journal {self.path}: {error}") from error
        return archive


class Journal:
    """Record successful operations and replay them on a later run.

    One journal may be active per execution context and storage path.
    Successful agent calls and completed human answers are appended to a JSONL
    file. Failed operations leave no record and run again on the next invocation.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._store: _JournalStore = _JsonlStore(self.path)
        self._lock = Lock()
        self._begin_order = Condition()
        self._next_begin_ticket = 0
        self._serving_begin_ticket = 0
        self._records: list[_Record] = []
        self._cursor = 0
        self._sequence = 0
        self._matched: list[_Record] = []
        self._completed: dict[int, _Record] = {}
        self._skipped_parents: set[int] = set()
        self._sensitive_sequences: set[int] = set()
        self._replayed_any = False
        self._reported_replay_end = False
        self._entered = False
        self._active_token: Token[Journal | None] | None = None
        self._parent_token: Token[tuple[int, ...]] | None = None
        self._sync_fallback = False
        self._registered_path: Path | None = None

    @property
    def storage_path(self) -> Path:
        return self._store.path if isinstance(self._store, _JsonlStore) else self.path

    def __enter__(self) -> Journal:
        self._activate(sync_fallback=True)
        try:
            self._load()
        except Exception:
            self._deactivate()
            raise
        return self

    async def __aenter__(self) -> Journal:
        self._activate(sync_fallback=False)
        try:
            await run_in_thread(self._load)
        except BaseException:
            self._deactivate()
            raise
        return self

    def _activate(self, *, sync_fallback: bool) -> None:
        global _sync_active_journal
        if _open_journal(_active_journal.get()) is not None:
            raise JournalError("Only one Journal may be active in an execution context")
        if sync_fallback:
            with _sync_active_lock:
                if _sync_active_journal is not None:
                    raise JournalError("Only one sync Journal may be active in a process")
                _sync_active_journal = self
                self._sync_fallback = True
        storage_path = self.storage_path.resolve()
        with _open_paths_lock:
            if storage_path in _open_paths:
                if self._sync_fallback:
                    with _sync_active_lock:
                        if _sync_active_journal is self:
                            _sync_active_journal = None
                    self._sync_fallback = False
                raise JournalError(f"Journal path is already active: {storage_path}")
            _open_paths[storage_path] = self
            self._registered_path = storage_path
        self._active_token = _active_journal.set(self)
        self._parent_token = _parent_stack.set(())

    def _load(self) -> None:
        self._records = self._store.load()
        self._cursor = 0
        self._sequence = 0
        self._matched = []
        self._completed = {}
        self._skipped_parents = set()
        self._sensitive_sequences = set()
        self._replayed_any = False
        self._reported_replay_end = False
        self._entered = True

    def __exit__(self, *args: object) -> None:
        self._stop_operations()
        self._deactivate()

    async def __aexit__(self, *args: object) -> None:
        try:
            await run_in_thread(self._stop_operations)
        finally:
            self._deactivate()

    def _stop_operations(self) -> None:
        with self._lock:
            self._entered = False

    def _deactivate(self) -> None:
        global _sync_active_journal
        if self._parent_token is not None:
            _parent_stack.reset(self._parent_token)
            self._parent_token = None
        if self._active_token is not None:
            _active_journal.reset(self._active_token)
            self._active_token = None
        if self._sync_fallback:
            with _sync_active_lock:
                if _sync_active_journal is self:
                    _sync_active_journal = None
            self._sync_fallback = False
        if self._registered_path is not None:
            with _open_paths_lock:
                if _open_paths.get(self._registered_path) is self:
                    del _open_paths[self._registered_path]
            self._registered_path = None

    def begin(self, kind: str, fingerprint: str) -> _JournalCall:
        """Reserve an operation and return a saved result when it matches."""

        with self._lock:
            if not self._entered:
                raise JournalError("Journal operations require an active context")
            self._advance_skipped()
            sequence = self._sequence
            self._sequence += 1
            parent = self._parent_sequence()

            replayed: Mapping[str, Any] | None = None
            replay_ended = False
            if self._cursor < len(self._records):
                record = self._records[self._cursor]
                if record.sequence == sequence:
                    if (
                        record.parent == parent
                        and record.kind == kind
                        and record.fingerprint == fingerprint
                    ):
                        self._cursor += 1
                        self._matched.append(record)
                        self._replayed_any = True
                        replayed = record.data
                        if kind == "agent":
                            self._skipped_parents.add(sequence)
                    else:
                        self._diverge()
                        replay_ended = self._mark_replay_ended()
                elif record.sequence < sequence:
                    self._diverge()
                    replay_ended = self._mark_replay_ended()
                else:
                    replay_ended = self._mark_replay_ended()
            elif self._replayed_any:
                replay_ended = self._mark_replay_ended()

            return _JournalCall(
                sequence=sequence,
                parent=parent,
                kind=kind,
                fingerprint=fingerprint,
                replayed=replayed,
                replay_ended=replay_ended,
            )

    def complete(self, call: _JournalCall, data: Mapping[str, Any]) -> None:
        """Persist a fully successful operation."""

        with self._lock:
            if (
                not self._entered
                or call.replayed is not None
                or call.sequence in self._sensitive_sequences
            ):
                return
            record = _Record(
                sequence=call.sequence,
                parent=call.parent,
                kind=call.kind,
                fingerprint=call.fingerprint,
                data=dict(to_jsonable_python(data)),
            )
            self._store.append(record)
            self._completed[record.sequence] = record

    async def begin_async(self, kind: str, fingerprint: str) -> _JournalCall:
        with self._begin_order:
            ticket = self._next_begin_ticket
            self._next_begin_ticket += 1

        def begin_in_call_order() -> _JournalCall:
            with self._begin_order:
                self._begin_order.wait_for(lambda: self._serving_begin_ticket == ticket)
            try:
                return self.begin(kind, fingerprint)
            finally:
                with self._begin_order:
                    self._serving_begin_ticket += 1
                    self._begin_order.notify_all()

        return await run_in_thread(begin_in_call_order)

    async def complete_async(self, call: _JournalCall, data: Mapping[str, Any]) -> None:
        await run_in_thread(lambda: self.complete(call, data))

    async def invalidate_async(self, call: _JournalCall) -> _JournalCall:
        return await run_in_thread(lambda: self.invalidate(call))

    def invalidate(self, call: _JournalCall) -> _JournalCall:
        """Discard a replayed record when its external state is unavailable."""

        with self._lock:
            if call.replayed is None:
                return call
            self._matched = [record for record in self._matched if record.sequence != call.sequence]
            self._completed.pop(call.sequence, None)
            self._diverge()
            return _JournalCall(
                sequence=call.sequence,
                parent=call.parent,
                kind=call.kind,
                fingerprint=call.fingerprint,
                replay_ended=self._mark_replay_ended(),
            )

    def mark_sensitive(self) -> None:
        """Prevent all enclosing agent results from being persisted."""

        with self._lock:
            stack = _parent_stack.get()
            self._sensitive_sequences.update(stack)

    def operation(self, call: _JournalCall) -> _Operation:
        """Track nested journal operations below a parent call."""

        return _Operation(self, call.sequence)

    def _parent_sequence(self) -> int | None:
        stack = _parent_stack.get()
        return stack[-1] if stack else None

    def _push_parent(self, sequence: int) -> None:
        _parent_stack.set((*_parent_stack.get(), sequence))

    def _pop_parent(self, sequence: int) -> None:
        stack = _parent_stack.get()
        if not stack or stack[-1] != sequence:
            raise JournalError("Journal operation scopes exited out of order")
        _parent_stack.set(stack[:-1])

    def _advance_skipped(self) -> None:
        while self._cursor < len(self._records):
            record = self._records[self._cursor]
            if record.parent not in self._skipped_parents:
                return
            self._cursor += 1
            self._skipped_parents.add(record.sequence)
            self._sequence = max(self._sequence, record.sequence + 1)

    def _diverge(self) -> None:
        retained = {
            record.sequence: record for record in (*self._matched, *self._completed.values())
        }
        self._store.archive()
        self._store.replace(list(retained.values()))
        self._records = []
        self._cursor = 0
        self._matched = list(sorted(retained.values(), key=lambda record: record.sequence))
        self._completed = dict(retained)
        self._skipped_parents = set()

    def _mark_replay_ended(self) -> bool:
        if not self._replayed_any or self._reported_replay_end:
            return False
        self._reported_replay_end = True
        return True


class _Operation:
    def __init__(self, journal: Journal, sequence: int) -> None:
        self._journal = journal
        self._sequence = sequence

    def __enter__(self) -> None:
        self._journal._push_parent(self._sequence)

    def __exit__(self, *args: object) -> None:
        self._journal._pop_parent(self._sequence)


def active_journal() -> Journal | None:
    """Return the active journal for this execution context, if any."""

    return _open_journal(_active_journal.get()) or _open_journal(_sync_active_journal)


def _open_journal(journal: Journal | None) -> Journal | None:
    if journal is None or journal._active_token is None:
        return None
    return journal


def fingerprint(value: Mapping[str, Any]) -> str:
    """Create a stable fingerprint from JSON-compatible call inputs."""

    try:
        normalized = to_jsonable_python(value)
        encoded = json.dumps(
            normalized,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    except (TypeError, ValueError) as error:
        raise JournalError(f"Journal fingerprint input is not serializable: {error}") from error
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


__all__ = ["Journal"]
