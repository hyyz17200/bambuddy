"""Batch previous-success reads without carrying decisions into the next job."""

import ast
import inspect
import random
from datetime import datetime, timedelta, timezone
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

import backend.app.main  # noqa: F401 - register() installs the wrapper on the singleton
from backend.app.api.routes.print_queue import resume_queue_after_failure
from backend.app.core.printer_scope import ALL_PRINTERS, PrinterScope
from backend.app.hyyz17200 import previous_success
from backend.app.hyyz17200.migrations import run_migrations
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler
from backend.tests.integration.test_queue_todo_3615 import URL, _quiet_scheduler_state, make_item
from backend.tests.unit.test_expected_print_rollback import expected_print_tables
from backend.tests.unit.test_scheduler_busy_reasons_3018 import _scheduler, one_printer

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _install(instance):
    with patch("backend.app.services.print_scheduler.scheduler", instance):
        previous_success.install()


@pytest.fixture
def scheduler():
    """A scheduler of its own with the wrapper on, and upstream's method beside it."""
    instance = PrintScheduler()
    upstream = instance._check_previous_success
    _install(instance)
    return instance, upstream


async def _printers(db, count):
    printers = [
        Printer(name=f"A1-{i:03d}", serial_number=f"SN{i:05d}", ip_address=f"10.0.0.{i}", access_code="1", model="A1")
        for i in range(count)
    ]
    db.add_all(printers)
    await db.flush()
    return [p.id for p in printers]


def _job(printer_id, status, minutes_ago=None, acknowledged=False, position=0):
    return PrintQueueItem(
        printer_id=printer_id,
        status=status,
        position=position,
        completed_at=None if minutes_ago is None else NOW - timedelta(minutes=minutes_ago),
        gate_acknowledged=acknowledged,
    )


async def _same_answers(db, instance, upstream, items, printer_ids):
    for item in items:
        failed = set()
        for pid in [None, *printer_ids]:
            if pid is None and item.printer_id is None:
                continue
            expected = await upstream(db, item, printer_id=pid)
            assert await instance._check_previous_success(db, item, printer_id=pid) is expected, (item.id, pid)
            if pid is not None and not expected:
                failed.add(pid)
        assert await instance._failed_printers_for_model(db, item, "A1", None, ALL_PRINTERS) == failed


class TestSameAsUpstream:
    async def test_random_history(self, db_session, scheduler):
        instance, upstream = scheduler
        rng = random.Random(4021)
        printer_ids = await _printers(db_session, 8)
        statuses = ["completed", "failed", "cancelled", "aborted", "skipped", "pending", "printing"]
        for n in range(400):
            db_session.add(
                _job(
                    rng.choice([*printer_ids, None]),
                    rng.choice(statuses),
                    # Equal completion times and missing ones, so the id breaks ties.
                    minutes_ago=rng.choice([None, rng.randint(0, 30)]),
                    acknowledged=rng.random() < 0.2,
                    position=n,
                )
            )
        await db_session.commit()
        items = (await db_session.execute(select(PrintQueueItem))).scalars().all()
        await _same_answers(db_session, instance, upstream, items, printer_ids)

    async def test_the_asking_job_is_left_out(self, db_session, scheduler):
        instance, upstream = scheduler
        (pid,) = await _printers(db_session, 1)
        older = _job(pid, "failed", minutes_ago=10)
        newest = _job(pid, "completed", minutes_ago=1)
        db_session.add_all([older, newest])
        await db_session.commit()
        # Asked for the newest job itself, the one before it counts: it failed.
        assert await instance._check_previous_success(db_session, newest) is False
        assert await upstream(db_session, newest) is False
        assert await instance._check_previous_success(db_session, older) is True

    async def test_no_history_passes(self, db_session, scheduler):
        instance, _ = scheduler
        (pid,) = await _printers(db_session, 1)
        item = _job(None, "pending")
        db_session.add(item)
        await db_session.commit()
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is True

    async def test_no_printer_at_all_matches_upstream(self, db_session, scheduler):
        instance, upstream = scheduler
        item = _job(None, "pending")
        db_session.add(_job(None, "failed", minutes_ago=1))
        db_session.add(item)
        await db_session.commit()
        assert await instance._check_previous_success(db_session, item) is await upstream(db_session, item)

    async def test_model_location_active_and_creator_scope_match_upstream(self, db_session, scheduler, printer_factory):
        instance, _ = scheduler
        a = await printer_factory(model="X1C", location="East")
        b = await printer_factory(model="x1c", location="West")
        inactive = await printer_factory(model="X1C", location="East", is_active=False)
        other = await printer_factory(model="P1S", location="East")
        item = _job(None, "pending")
        db_session.add(item)
        db_session.add_all([_job(p.id, "aborted", minutes_ago=3) for p in (a, b, inactive, other)])
        await db_session.commit()
        for location, scope, expected in (
            (None, ALL_PRINTERS, {a.id, b.id}),
            ("East", ALL_PRINTERS, {a.id}),
            (None, PrinterScope(frozenset({b.id})), {b.id}),
            ("East", PrinterScope(frozenset({b.id})), set()),
            (None, PrinterScope(frozenset()), set()),
        ):
            args = (db_session, item, "Bambu Lab X1 Carbon", location, scope)
            assert await PrintScheduler()._failed_printers_for_model(*args) == expected
            assert await instance._failed_printers_for_model(*args) == expected


class TestBatching:
    async def test_one_query_per_model_job_independent_of_printer_count(self, db_session, scheduler):
        instance, _ = scheduler
        printer_ids = await _printers(db_session, 97)
        for pid in printer_ids:
            db_session.add(_job(pid, "completed", minutes_ago=5))
        items = [_job(None, "pending", position=i) for i in range(30)]
        db_session.add_all(items)
        await db_session.commit()

        statements = []

        def count(state):
            statements.append(state.statement)

        event.listen(db_session.sync_session, "do_orm_execute", count)
        try:
            for item in items:
                assert not await instance._failed_printers_for_model(db_session, item, "A1", None, ALL_PRINTERS)
        finally:
            event.remove(db_session.sync_session, "do_orm_execute", count)
        assert len(statements) == len(items)

    async def test_filament_reservation_also_batches_and_keeps_dispatch_order(self, db_session, scheduler):
        instance, _ = scheduler
        ids = await _printers(db_session, 8)
        item = PrintQueueItem(target_model="A1", require_previous_success=True)
        db_session.add(item)
        db_session.add_all([_job(pid, "failed", minutes_ago=1) for pid in ids[:6]])
        await db_session.commit()
        candidate = SimpleNamespace(target_model="A1", sliced_nozzle=None, extruder_nozzles=None, extruder_flows=None)
        with (
            patch("backend.app.services.print_scheduler.printer_manager.is_connected", return_value=True),
            patch("backend.app.services.print_scheduler.printer_manager.get_status", return_value=None),
            patch.object(instance, "_is_printer_idle", return_value=True),
            patch.object(instance, "_failed_printers_for_model", wraps=instance._failed_printers_for_model) as batch,
            patch.object(instance, "_check_previous_success", side_effect=AssertionError("per-printer read")),
        ):
            reserved = await instance._reservable_printer_for_model(
                db_session, [candidate], set(), item, ALL_PRINTERS, False
            )
        batch.assert_awaited_once()
        assert reserved.id == ids[6]

    @pytest.mark.sqlite_only
    async def test_repeated_migration_and_real_query_plans(self, test_engine, db_session, scheduler):
        instance, _ = scheduler
        (pid,) = await _printers(db_session, 1)
        item = _job(pid, "pending")
        db_session.add_all([_job(pid, "completed", minutes_ago=3), item])
        await db_session.commit()
        for _ in range(2):
            async with test_engine.begin() as conn:
                await run_migrations(conn)

        def capture(conn, cursor, statement, parameters, context, many):
            statements.append((statement, parameters))

        statements = []
        event.listen(test_engine.sync_engine, "before_cursor_execute", capture)
        try:
            assert await instance._check_previous_success(db_session, item)
            await db_session.commit()
            assert not await instance._failed_printers_for_model(db_session, item, "A1", None, ALL_PRINTERS)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", capture)
        assert len(statements) == 2
        conn = await db_session.connection()
        for statement, parameters in statements:
            plan = (await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)).all()
            details = [row[-1] for row in plan]
            assert any("SEARCH" in line and "ix_hyyz17200_previous_success" in line for line in details), details
            assert not any("TEMP B-TREE" in line for line in details), details

    @pytest.mark.usefixtures("_quiet_scheduler_state")
    async def test_todo_shares_only_within_one_request_and_candidate_group(
        self, async_client, db_session, printer_factory, make_item
    ):
        from backend.app.services.print_scheduler import scheduler

        printer = await printer_factory(model="A1", location="East")
        db_session.add(_job(printer.id, "failed", minutes_ago=3))
        await db_session.commit()
        jobs = [
            await make_item(None, target_model="A1", target_location=location, require_previous_success=True)
            for location in ("East", "East", "West")
        ]
        with (
            patch.object(scheduler, "_gate_models", {item.id: ["A1"] for item in jobs}),
            patch.object(scheduler, "_failed_printers_for_model", wraps=scheduler._failed_printers_for_model) as check,
        ):
            response = await async_client.get(URL)
            assert response.status_code == 200
            (entry,) = response.json()["groups"][0]["entries"]
            assert [job["id"] for job in entry["jobs"]] == [jobs[0].id, jobs[1].id]
            assert check.await_count == 2
            await resume_queue_after_failure(printer.id, db_session, None)
            assert (await async_client.get(URL)).json()["count"] == 0
            assert check.await_count == 4


class TestFreshness:
    async def test_a_loaded_history_row_is_not_reused_after_a_status_correction(self, one_printer, scheduler):
        instance, _ = scheduler
        pid = one_printer.printer_id
        async with one_printer.session_maker() as db:
            done = _job(pid, "completed", minutes_ago=1)
            item = _job(pid, "pending")
            db.add_all([done, item])
            await db.commit()
            assert await instance._check_previous_success(db, item)
            async with one_printer.session_maker() as other:
                await other.execute(update(PrintQueueItem).where(PrintQueueItem.id == done.id).values(status="failed"))
                await other.commit()
            assert done.status == "completed"  # Still in the identity map.
            assert not await instance._check_previous_success(db, item)

    async def test_an_unflushed_change_is_seen(self, db_session, scheduler):
        instance, _ = scheduler
        (pid,) = await _printers(db_session, 1)
        done = _job(pid, "completed", minutes_ago=5)
        item = _job(None, "pending")
        db_session.add_all([done, item])
        await db_session.commit()
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is True
        done.status = "failed"
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is False
        done.gate_acknowledged = True
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is True

    async def test_a_new_job_is_seen(self, db_session, scheduler):
        instance, _ = scheduler
        (pid,) = await _printers(db_session, 1)
        item = _job(None, "pending")
        db_session.add_all([_job(pid, "completed", minutes_ago=5), item])
        await db_session.commit()
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is True
        db_session.add(_job(pid, "aborted", minutes_ago=1))
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is False

    async def test_an_update_statement_is_seen(self, db_session, scheduler):
        instance, _ = scheduler
        (pid,) = await _printers(db_session, 1)
        done = _job(pid, "completed", minutes_ago=5)
        item = _job(None, "pending")
        db_session.add_all([done, item])
        await db_session.commit()
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is True
        await db_session.execute(update(PrintQueueItem).where(PrintQueueItem.id == done.id).values(status="failed"))
        assert await instance._check_previous_success(db_session, item, printer_id=pid) is False


async def _pinned(ctx, printer_id, position=1):
    item_id = await ctx.add_item(position=position)
    async with ctx.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
        item.printer_id = printer_id
        item.require_previous_success = True
        await db.commit()
    return item_id


async def _fail(ctx, printer_id):
    async with ctx.session_maker() as other:
        other.add(_job(printer_id, "failed", minutes_ago=1))
        await other.commit()


class TestConcurrentChanges:
    """File-backed SQLite, independent connections, deterministic interleavings."""

    @pytest.mark.parametrize("resume", [False, True])
    async def test_another_session_commits_between_two_printers(self, one_printer, resume):
        ctx = one_printer
        async with ctx.session_maker() as db:
            (second,) = await _printers(db, 1)
            await db.commit()
        first_id = await _pinned(ctx, ctx.printer_id)
        second_id = await _pinned(ctx, second, position=2)
        if resume:
            await _fail(ctx, second)
        async with _scheduler(ctx, idle=True) as instance:
            _install(instance)
            check = instance._check_previous_success

            async def between_jobs(db, item, printer_id=None):
                if item.id == second_id:
                    if resume:
                        async with ctx.session_maker() as other:
                            assert (await resume_queue_after_failure(second, other, None))["acknowledged"] == 1
                    else:
                        await _fail(ctx, second)
                return await check(db, item, printer_id)

            with (
                patch.object(instance, "_check_previous_success", between_jobs),
                patch.object(instance, "_dispatch_one", AsyncMock()) as dispatch,
                patch("backend.app.services.print_scheduler.notification_service.on_queue_job_skipped", AsyncMock()),
            ):
                await instance.check_queue()
        dispatched = [call.args[0] for call in dispatch.await_args_list]
        assert dispatched == ([first_id, second_id] if resume else [first_id])
        async with ctx.session_maker() as db:
            assert (await db.get(PrintQueueItem, second_id)).status == ("pending" if resume else "skipped")

    async def test_model_candidates_see_failure_and_resume_in_another_session(self, one_printer, scheduler):
        ctx = one_printer
        instance, _ = scheduler
        pid = ctx.printer_id
        async with ctx.session_maker() as db:
            item = _job(None, "pending")
            db.add(item)
            await db.commit()

            async def failed():
                return await instance._failed_printers_for_model(db, item, "X1C", None, ALL_PRINTERS)

            assert await failed() == set()
            await _fail(ctx, pid)
            assert await failed() == {pid}
            async with ctx.session_maker() as other:
                await resume_queue_after_failure(pid, other, None)
            assert await failed() == set()

    async def test_resume_after_a_negative_check_prevents_the_skip(self, one_printer):
        ctx = one_printer
        pid = ctx.printer_id
        item_id = await _pinned(ctx, pid)
        await _fail(ctx, pid)
        async with _scheduler(ctx, idle=True) as instance:
            _install(instance)
            check = instance._check_previous_success

            async def resume_after_check(db, item):
                result = await check(db, item)
                assert result is False
                async with ctx.session_maker() as other:
                    await resume_queue_after_failure(pid, other, None)
                return result

            with (
                patch.object(instance, "_check_previous_success", resume_after_check),
                patch(
                    "backend.app.services.print_scheduler.notification_service.on_queue_job_skipped", AsyncMock()
                ) as notify,
            ):
                await instance.check_queue()
        notify.assert_not_awaited()
        async with ctx.session_maker() as db:
            assert (await db.get(PrintQueueItem, item_id)).status == "pending"

    async def test_failure_after_selection_stops_dispatch_and_releases_claim(self, one_printer):
        ctx = one_printer
        pid = ctx.printer_id
        item_id = await _pinned(ctx, pid)
        async with _scheduler(ctx, idle=True) as instance:
            _install(instance)
            await _fail(ctx, pid)
            with patch.object(instance, "_start_print", AsyncMock()) as start:
                await instance._dispatch_one(item_id, pid)
            start.assert_not_awaited()
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            assert (item.status, item.dispatching_at) == ("pending", None)

    @pytest.mark.parametrize("change", ["cancel", "move", "disable"])
    async def test_changed_job_is_not_overwritten_by_a_skip(self, one_printer, change):
        ctx = one_printer
        pid = ctx.printer_id
        item_id = await _pinned(ctx, pid)
        await _fail(ctx, pid)
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            values = {
                "cancel": {"status": "cancelled"},
                "move": {"printer_id": None, "target_model": "X1C"},
                "disable": {"require_previous_success": False},
            }[change]
            async with ctx.session_maker() as other:
                await other.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(**values))
                await other.commit()
            assert not await previous_success.skip_if_still_failed(db, item)
            await db.refresh(item)
            assert item.status == ("cancelled" if change == "cancel" else "pending")
            assert item.error_message is None


@pytest.mark.parametrize(
    ("change", "expected", "reason"),
    [
        ("failure", "pending", "previous_print_failed"),
        ("cancel", "cancelled", "cancelled_mid_dispatch"),
        ("failure_without_gate", "printing", None),
        ("resume", "printing", None),
        ("no_history", "printing", None),
    ],
)
async def test_gate_at_print_command(
    test_engine, db_session, printer_factory, archive_factory, tmp_path, expected_print_tables, change, expected, reason
):
    """Use the real claim, upload completion and conditional UPDATE on either DB."""
    ctx = SimpleNamespace(session_maker=async_sessionmaker(test_engine, expire_on_commit=False), base_dir=tmp_path)
    pid = (await printer_factory()).id
    archive = await archive_factory(pid, file_path="job.3mf", filename="job.3mf")
    (tmp_path / archive.file_path).write_bytes(b"archive payload")
    item = PrintQueueItem(
        printer_id=pid,
        archive_id=archive.id,
        status="pending",
        require_previous_success=change != "failure_without_gate",
    )
    db_session.add(item)
    await db_session.commit()

    async def upload(*args, **kwargs):
        cleanup.reset_mock()  # Ignore the pre-upload delete of a possible old file.
        if change == "cancel":
            async with ctx.session_maker() as other:
                await other.execute(
                    update(PrintQueueItem).where(PrintQueueItem.id == item.id).values(status="cancelled")
                )
                await other.commit()
        elif change != "no_history":
            await _fail(ctx, pid)
            if change == "resume":
                async with ctx.session_maker() as other:
                    await resume_queue_after_failure(pid, other, None)
        return True

    async with _scheduler(ctx, idle=True) as instance:
        _install(instance)
        with (
            patch("backend.app.services.print_scheduler.upload_file_async", side_effect=upload) as send,
            patch("backend.app.services.print_scheduler.delete_file_async", AsyncMock()) as cleanup,
            patch("backend.app.services.print_scheduler.printer_manager.start_print", return_value=True) as start,
            patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", AsyncMock()) as toast,
        ):
            await instance._dispatch_one(item.id, pid)
        send.assert_awaited_once()
        if reason:
            start.assert_not_called()
            cleanup.assert_awaited_once()
            assert toast.await_args.kwargs["reason"] == reason
            assert not expected_print_tables._expected_prints
        else:
            start.assert_called_once()
            cleanup.assert_not_awaited()
            toast.assert_not_awaited()
    await db_session.refresh(item)
    assert (item.status, item.dispatching_at) == (expected, None)


class TestUpstreamContracts:
    def test_installed_on_the_singleton(self):
        from backend.app.services.print_scheduler import scheduler

        assert scheduler._check_previous_success is previous_success.check_previous_success
        assert scheduler._failed_printers_for_model is previous_success.failed_printers_for_model

    def test_model_candidate_filters_the_batch_copies(self):
        # Pin the whole query through execute, so an *extra* filter fails too.
        # Ignore formatting, comments and the dispatch ordering after the read.
        source = dedent(inspect.getsource(PrintScheduler._printers_for_model))
        method = ast.parse(source).body[0]
        body = method.body[1:] if ast.get_docstring(method) is not None else method.body
        expected = [
            "normalized_model = normalize_printer_model(model) or model",
            "query = select(Printer).where(func.lower(Printer.model) == normalized_model.lower())"
            ".where(Printer.is_active == True)",
            "if target_location:\n    query = query.where(Printer.location == target_location)",
            "if (clause := printer_scope.where_strict(Printer.id)) is not None:\n    query = query.where(clause)",
            "result = await db.execute(query)",
        ]
        assert [ast.unparse(stmt) for stmt in body[: len(expected)]] == expected, (
            "Check failed_printers_for_model against the new upstream candidate filters"
        )

    def test_the_query_the_batch_copies(self):
        source = inspect.getsource(PrintScheduler._check_previous_success)
        compact = "".join(source.split())
        assert 'PrintQueueItem.status.in_(["completed","failed","cancelled","aborted"])' in compact
        assert "PrintQueueItem.gate_acknowledged==False" in compact
        assert "PrintQueueItem.id!=item.id" in compact
        assert "order_by(PrintQueueItem.completed_at.desc().nulls_last(),PrintQueueItem.id.desc())" in compact
        assert ".limit(1)" in compact
        assert 'returnprev_item.statusin("completed","cancelled")' in compact
        assert "printer_idifprinter_idisnotNoneelseitem.printer_id" in compact
        assert list(inspect.signature(PrintScheduler._check_previous_success).parameters) == [
            "self",
            "db",
            "item",
            "printer_id",
        ]

    def test_the_scheduler_uses_the_batched_method(self):
        source = inspect.getsource(PrintScheduler._check_queue_pass)
        assert "await self._failed_printers_for_model(" in source
        assert list(inspect.signature(PrintScheduler._failed_printers_for_model).parameters)[1:] == list(
            inspect.signature(previous_success.failed_printers_for_model).parameters
        )

    def test_the_todo_list_asks_the_singleton(self):
        from backend.app.api.routes import print_queue

        source = inspect.getsource(print_queue.queue_todo)
        assert "scheduler as _scheduler" in source
        assert "_scheduler._failed_printers_for_model(" in source
