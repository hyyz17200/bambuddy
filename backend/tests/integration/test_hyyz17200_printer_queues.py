"""The printer cards' queues with each job once (hyyz17200)."""

import inspect

import pytest

from backend.app.models.print_queue import PrintQueueItem

pytestmark = [pytest.mark.integration]

FORK = "/api/v1/hyyz17200/bulk/printer-queues"
UPSTREAM = "/api/v1/bulk/printer-queues"


async def _get(async_client, path, params, headers=None):
    response = await async_client.get(path, params=params, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


def _expand(compact):
    jobs = {item["id"]: item for item in compact["items"]}
    return {printer_id: [jobs[i] for i in ids] for printer_id, ids in compact["lists"].items()}


async def _farm(db_session, printer_factory, archive_factory):
    a1 = [await printer_factory(model="A1") for _ in range(4)]
    p1 = await printer_factory(model="P1S")
    archive = await archive_factory(a1[0].id)
    rows = [
        PrintQueueItem(archive_id=archive.id, printer_id=None, target_model="A1", status="pending", position=n)
        for n in range(6)
    ]
    rows += [
        PrintQueueItem(archive_id=archive.id, printer_id=a1[1].id, status="pending", position=2),
        PrintQueueItem(archive_id=archive.id, printer_id=p1.id, status="pending", position=1),
        PrintQueueItem(archive_id=archive.id, printer_id=a1[2].id, status="printing", position=9),
        PrintQueueItem(archive_id=archive.id, printer_id=a1[3].id, status="completed", position=10),
    ]
    db_session.add_all(rows)
    await db_session.commit()
    return [p.id for p in (*a1, p1)]


class TestSameAsUpstream:
    async def test_every_list_matches(self, async_client, db_session, printer_factory, archive_factory):
        ids = await _farm(db_session, printer_factory, archive_factory)
        for status in ("pending", "printing", "pending,printing", None):
            params = {"ids": ",".join(map(str, ids))}
            if status:
                params["status"] = status
            upstream = await _get(async_client, UPSTREAM, params)
            fork = await _get(async_client, FORK, params)
            assert _expand(fork) == upstream, status

    async def test_each_job_is_sent_once(self, async_client, db_session, printer_factory, archive_factory):
        ids = await _farm(db_session, printer_factory, archive_factory)
        params = {"ids": ",".join(map(str, ids)), "status": "pending"}
        fork = await _get(async_client, FORK, params)
        upstream = await _get(async_client, UPSTREAM, params)
        assert len(fork["items"]) == len({item["id"] for item in fork["items"]}) == 8
        assert sum(len(jobs) for jobs in upstream.values()) == 4 * 6 + 2

    async def test_read_own_sees_only_own_jobs(self, async_client, db_session, printer_factory, archive_factory):
        from backend.tests.integration.test_bulk_reads_api import _admin_token, _auth, _user

        printer = await printer_factory()
        archive = await archive_factory(printer.id)
        admin = await _admin_token(async_client)
        jwt, user_id = await _user(async_client, admin, "owner", ["queue:read_own"])
        db_session.add_all(
            [
                PrintQueueItem(archive_id=archive.id, printer_id=printer.id, status="pending", created_by_id=user_id),
                PrintQueueItem(archive_id=archive.id, printer_id=printer.id, status="pending"),
            ]
        )
        await db_session.commit()
        params = {"ids": str(printer.id), "status": "pending"}
        fork = await _get(async_client, FORK, params, headers=_auth(jwt))
        assert [item["created_by_id"] for item in fork["items"]] == [user_id]
        assert _expand(fork) == await _get(async_client, UPSTREAM, params, headers=_auth(jwt))

    async def test_no_permission_no_queues(self, async_client, printer_factory):
        from backend.tests.integration.test_bulk_reads_api import _admin_token, _auth, _user

        printer = await printer_factory()
        admin = await _admin_token(async_client)
        jwt, _ = await _user(async_client, admin, "nobody", ["printers:read"])
        response = await async_client.get(FORK, params={"ids": str(printer.id)}, headers=_auth(jwt))
        assert response.status_code == 403


class TestUpstreamContracts:
    def test_the_route_function_the_fork_calls(self):
        from backend.app.api.routes import bulk

        params = list(inspect.signature(bulk.list_queue_by_printers).parameters)
        assert params == ["ids", "status", "db", "auth_result", "printer_scope"]
