"""Local accounting for explicitly enabled maintenance; never a global cutover gate."""

from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal

from gevent.lock import Semaphore

Disposition = Literal['completed', 'skipped', 'failed']


@dataclass(frozen=True)
class SourcePosition:
    topic: str
    partition: int
    offset: int


class OutputHandoff:
    """Keep accepted work accounted for while admission is closed.

    Uncertainty is sticky. Completing an accepted handler does not resolve its
    output, and a deadline or membership change cannot cancel accepted work.
    Rows and immutable insert payloads remain owned by the output sink.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        max_pending_bytes: int = 16 * 1024 * 1024,
        tolerate_record_failures: bool = False,
    ):
        if max_pending_bytes <= 0:
            raise ValueError('positive output capacity required')
        self.enabled = enabled
        self.max_pending_bytes = max_pending_bytes
        self._lock = Semaphore()
        self._state = 'running'
        self._poll_active = False
        self._membership_poll = False
        self._accepted: dict[SourcePosition, None] = {}
        self._accepted_total = 0
        self._finished: Counter[Disposition] = Counter()
        self._last_offset: dict[tuple[str, int], int] = {}
        self._actions: dict[int, tuple[Any, SourcePosition]] = {}
        self._output_owners: dict[object, tuple[int, int]] = {}
        self._delivery_owners: dict[object, tuple[int, int]] = {}
        self._pending_bytes = 0
        self._pending_batches = 0
        self._pending_deliveries = 0
        self._delivery_bytes = 0
        self._reasons: set[str] = set()
        # Always-on checkpoints keep the pre-existing per-record policy: a
        # record whose rules or side-effect sinks fail is logged and settled,
        # never replayed forever. Only lost ClickHouse rows block.
        self.tolerate_record_failures = tolerate_record_failures
        self._tolerated: Counter[str] = Counter()
        self._flushers: list[Any] = []

    def _admission_open(self) -> bool:
        return not self.enabled or (
            self._state == 'running' and self._pending_bytes + self._delivery_bytes < self.max_pending_bytes
        )

    @property
    def admission_open(self) -> bool:
        with self._lock:
            return self._admission_open()

    def begin_poll(self) -> bool:
        with self._lock:
            if not self._admission_open() or self._poll_active:
                return False
            self._poll_active = True
            self._membership_poll = False
            return True

    def begin_membership_poll(self) -> bool:
        with self._lock:
            if self._poll_active:
                return False
            self._poll_active = True
            self._membership_poll = True
            return True

    def accept_poll_result(self, positions: list[SourcePosition]) -> None:
        with self._lock:
            if not self._poll_active:
                raise ValueError('no outstanding poll')
            self._poll_active = False
            if self._membership_poll and positions:
                self._block('invalid_source_record')
            self._membership_poll = False
            # A poll advances offsets before returning. Account for its entire
            # result even if drain was requested while that poll was running.
            for position in positions:
                key = (position.topic, position.partition)
                if position.offset <= self._last_offset.get(key, -1):
                    self._block('duplicate_source_position')
                    raise ValueError('source position already accepted')
                self._accepted[position] = None
                self._accepted_total += 1
                self._last_offset[key] = position.offset

    def bind_action(self, action: Any, position: SourcePosition) -> None:
        with self._lock:
            if position not in self._accepted or self._accepted[position] is not None or id(action) in self._actions:
                self._block('invalid_source_record')
                raise ValueError('action requires an outstanding accepted source')
            # Retaining the object prevents identity reuse until handler completion.
            self._actions[id(action)] = (action, position)

    def source_for_action(self, action: Any) -> SourcePosition | None:
        with self._lock:
            binding = self._actions.get(id(action))
            if binding is None or binding[0] is not action:
                self._block('invalid_source_record')
                return None
            return binding[1]

    def request_drain(self) -> bool:
        with self._lock:
            if not self.enabled or self._state == 'blocked':
                return False
            if self._state == 'paused':
                # No work was admitted. A reset-derived startup position is
                # not an accepted boundary and must never be committed.
                self._block('startup_cancelled')
            elif self._state == 'running':
                self._state = 'draining'
            return True

    def pause_before_intake(self) -> None:
        with self._lock:
            if not self.enabled or self._state != 'running' or self._accepted_total or self._poll_active:
                raise ValueError('startup pause requires untouched maintenance intake')
            self._state = 'paused'

    def activate_before_intake(self) -> bool:
        with self._lock:
            if (
                not self.enabled
                or self._state != 'paused'
                or self._accepted_total
                or self._poll_active
                or self._pending_bytes
                or self._pending_batches
                or self._pending_deliveries
                or self._reasons
            ):
                return False
            self._state = 'running'
            return True

    def _block(self, reason: str) -> None:
        if self.enabled:
            self._state = 'blocked'
            self._reasons.add(reason)

    def block(self, reason: str) -> None:
        allowed = {
            'insert_outcome_unknown',
            'insert_not_sent',
            'output_capacity_exceeded',
            'classification_failed',
            'required_output_failed',
            'kafka_delivery_failed',
            'membership_changed',
            'offset_commit_failed',
            'drain_deadline',
            'invalid_source_record',
            'transport_guard_unavailable',
            'duplicate_source_position',
            'startup_cancelled',
        }
        if reason not in allowed:
            raise ValueError('unknown handoff failure category')
        with self._lock:
            self._block(reason)

    def finish(self, position: SourcePosition, disposition: Disposition) -> None:
        if disposition not in {'completed', 'skipped', 'failed'}:
            raise ValueError('unknown classification disposition')
        with self._lock:
            if position not in self._accepted or self._accepted[position] is not None:
                raise ValueError('action is not outstanding')
            del self._accepted[position]
            self._finished[disposition] += 1
            self._actions = {key: binding for key, binding in self._actions.items() if binding[1] != position}
            if disposition == 'failed':
                if self.tolerate_record_failures:
                    self._tolerated['classification_failed'] += 1
                else:
                    self._block('classification_failed')

    def record_failure(self, reason: str) -> None:
        """A per-record failure that loses no ClickHouse row."""
        if self.tolerate_record_failures:
            with self._lock:
                self._tolerated[reason] += 1
            return
        self.block(reason)

    def register_flusher(self, flush: Any) -> None:
        self._flushers.append(flush)

    def request_flush(self) -> None:
        for flush in self._flushers:
            flush()

    def set_pending_output(self, *, bytes_pending: int, batches_pending: int, owner: object = None) -> None:
        if bytes_pending < 0 or batches_pending < 0:
            raise ValueError('negative pending output')
        with self._lock:
            if bytes_pending or batches_pending:
                self._output_owners[owner] = (bytes_pending, batches_pending)
            else:
                self._output_owners.pop(owner, None)
            self._pending_bytes = sum(value[0] for value in self._output_owners.values())
            self._pending_batches = sum(value[1] for value in self._output_owners.values())
            if self._pending_bytes + self._delivery_bytes > self.max_pending_bytes:
                self._block('output_capacity_exceeded')
            elif self._state == 'drained' and (bytes_pending or batches_pending):
                self._block('required_output_failed')

    def set_pending_deliveries(self, count: int, *, bytes_pending: int = 0, owner: object = None) -> None:
        if count < 0 or bytes_pending < 0 or (count == 0 and bytes_pending != 0):
            raise ValueError('negative pending deliveries')
        with self._lock:
            if count or bytes_pending:
                self._delivery_owners[owner] = (count, bytes_pending)
            else:
                self._delivery_owners.pop(owner, None)
            self._pending_deliveries = sum(value[0] for value in self._delivery_owners.values())
            self._delivery_bytes = sum(value[1] for value in self._delivery_owners.values())
            if self._pending_bytes + self._delivery_bytes > self.max_pending_bytes:
                self._block('output_capacity_exceeded')
            if self._state == 'drained' and count:
                self._block('required_output_failed')

    def membership_changed(self) -> None:
        with self._lock:
            # A pristine startup pause has neither accepted work nor a drain
            # certificate. Group joins can change its assignment safely.
            if self._state == 'paused' and not self._accepted_total:
                return
            self._block('membership_changed')

    def certify(self, *, committed: bool) -> bool:
        with self._lock:
            if (
                not self.enabled
                or self._state not in {'draining', 'drained'}
                or not committed
                or self._poll_active
                or any(value is None for value in self._accepted.values())
                or self._pending_bytes
                or self._pending_batches
                or self._pending_deliveries
                or self._reasons
            ):
                return False
            self._state = 'drained'
            return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            values = list(self._accepted.values())
            return {
                'enabled': self.enabled,
                'state': self._state,
                'local_drained': self.enabled and self._state == 'drained',
                'poll_active': self._poll_active,
                'accepted': self._accepted_total,
                'active': len(values),
                'completed': self._finished['completed'],
                'skipped': self._finished['skipped'],
                'failed': self._finished['failed'],
                'pending_bytes': self._pending_bytes + self._delivery_bytes,
                'pending_batches': self._pending_batches,
                'pending_deliveries': self._pending_deliveries,
                'blocked_reasons': sorted(self._reasons),
                'tolerated': dict(self._tolerated),
            }
