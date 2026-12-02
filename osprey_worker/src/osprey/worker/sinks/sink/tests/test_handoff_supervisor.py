from types import SimpleNamespace

import gevent
from gevent.event import Event
from osprey.worker.sinks.handoff_supervisor import HandoffSupervisor
from osprey.worker.sinks.output_handoff import OutputHandoff, SourcePosition


def test_supervisor_joins_accepted_handlers_before_final_output_flush() -> None:
    handoff = OutputHandoff(enabled=True)
    position = SourcePosition('actions', 0, 42)
    assert handoff.begin_poll()
    handoff.accept_poll_result([position])
    handoff.request_drain()
    calls = []
    supervisor = HandoffSupervisor(
        handoff,
        SimpleNamespace(
            holding=True,
            request_handoff_commit=lambda: calls.append('commit'),
            handoff_offsets=lambda: [],
            handoff_startup_status=lambda: {},
        ),
        SimpleNamespace(stop=lambda: calls.append('flush')),
        emit=lambda status: None,
    )
    supervisor.tick()
    gevent.sleep(0)
    assert not calls
    handoff.finish(position, 'completed')
    supervisor.tick()
    gevent.sleep(0)
    supervisor.tick()
    assert calls == ['flush', 'commit']
    assert not handoff.snapshot()['local_drained']


def test_deadline_blocks_without_cancelling_ongoing_output() -> None:
    handoff = OutputHandoff(enabled=True)
    handoff.request_drain()
    clock = [0.0]
    release = Event()
    complete = Event()

    def stop() -> None:
        release.wait()
        complete.set()

    supervisor = HandoffSupervisor(
        handoff,
        SimpleNamespace(
            holding=True,
            request_handoff_commit=lambda: False,
            handoff_offsets=lambda: [],
            handoff_startup_status=lambda: {},
        ),
        SimpleNamespace(stop=stop),
        deadline_seconds=2,
        clock=lambda: clock[0],
        emit=lambda status: None,
    )
    supervisor.tick()
    gevent.sleep(0)
    clock[0] = 3
    supervisor.tick()
    assert handoff.snapshot()['state'] == 'blocked'
    assert not complete.is_set()
    assert not supervisor._flush_task.dead
    release.set()
    gevent.sleep(0)
    assert complete.is_set()
    assert not handoff.snapshot()['local_drained']


def _steady_input(confirmed: bool) -> SimpleNamespace:
    return SimpleNamespace(
        holding=True,
        request_handoff_commit=lambda: True,
        handoff_commit_confirmed=lambda: confirmed,
        handoff_owns_nothing=lambda: False,
        handoff_offsets=lambda: [],
        handoff_startup_status=lambda: {},
    )


def test_steady_supervisor_exits_nonzero_when_blocked() -> None:
    handoff = OutputHandoff(enabled=True)
    exits: list[int] = []
    supervisor = HandoffSupervisor(
        handoff,
        _steady_input(False),
        SimpleNamespace(stop=lambda: None),
        emit=lambda _: None,
        exit_process=exits.append,
    )
    supervisor.tick()
    assert exits == []
    handoff.block('offset_commit_failed')
    supervisor.tick()
    assert exits == [1]


def test_steady_supervisor_exits_cleanly_only_after_drain_commit_is_confirmed() -> None:
    handoff = OutputHandoff(enabled=True)
    handoff.request_drain()
    exits: list[int] = []
    unconfirmed = HandoffSupervisor(
        handoff,
        _steady_input(False),
        SimpleNamespace(stop=lambda: None),
        emit=lambda _: None,
        exit_process=exits.append,
    )
    unconfirmed.tick()
    assert exits == []
    confirmed = HandoffSupervisor(
        handoff, _steady_input(True), SimpleNamespace(stop=lambda: None), emit=lambda _: None, exit_process=exits.append
    )
    confirmed.tick()
    assert exits == [0]


def test_maintenance_supervisor_never_exits_a_blocked_worker() -> None:
    handoff = OutputHandoff(enabled=True)
    handoff.block('offset_commit_failed')
    supervisor = HandoffSupervisor(
        handoff, _steady_input(True), SimpleNamespace(stop=lambda: None), emit=lambda _: None
    )
    supervisor.tick()
    assert handoff.snapshot()['state'] == 'blocked'


def test_multi_output_tolerates_side_effect_failures_but_blocks_on_clickhouse() -> None:
    from osprey.worker.sinks.sink.output_sink import MultiOutputSink

    class Failing:
        timeout = 1
        max_retries = 0
        manages_insert_transport = False

        def will_do_work(self, result: object) -> bool:
            return True

        def push(self, result: object) -> None:
            raise RuntimeError('relay-manager 500')

    tolerant = OutputHandoff(enabled=True, tolerate_record_failures=True)
    sink = MultiOutputSink([Failing()])
    sink._handoff = tolerant
    sink.push(SimpleNamespace())
    assert tolerant.snapshot()['state'] == 'running'
    assert tolerant.snapshot()['tolerated'] == {'required_output_failed': 1}

    clickhouse = Failing()
    clickhouse.manages_insert_transport = True
    blocking = OutputHandoff(enabled=True, tolerate_record_failures=True)
    sink = MultiOutputSink([clickhouse])
    sink._handoff = blocking
    sink.push(SimpleNamespace())
    assert blocking.snapshot()['state'] == 'blocked'


def test_steady_supervisor_exits_cleanly_when_draining_a_worker_without_partitions() -> None:
    handoff = OutputHandoff(enabled=True, tolerate_record_failures=True)
    handoff.request_drain()
    exits: list[int] = []
    idle = _steady_input(False)
    idle.handoff_owns_nothing = lambda: True
    HandoffSupervisor(
        handoff, idle, SimpleNamespace(stop=lambda: None), emit=lambda _: None, exit_process=exits.append
    ).tick()
    assert exits == [0]
