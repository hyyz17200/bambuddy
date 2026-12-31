"""Offline bed override contract. No slicer projects or device state required."""

import hashlib
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.hyyz17200 import sd_reuse
from backend.app.hyyz17200.bed_override import checked, process
from backend.app.hyyz17200.migrations import run_migrations
from backend.app.hyyz17200.sd_reuse import file_sha256
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.utils.threemf_tools import inject_gcode_into_3mf
from backend.tests.integration import test_hyyz17200_sd_reuse as sd
from backend.tests.integration.test_print_queue_api import TestPrintQueueAPI as QueueFixtures
from backend.tests.unit import test_scheduler_keep_warm as warm, test_scheduler_preheat as heat
from backend.tests.unit.test_scheduler_busy_defer_2598 import dispatch_case  # noqa: F401
from backend.tests.unit.test_scheduler_dispatch_failures import _dispatch

PLATE = "Metadata/plate_1.gcode"
CODE = b"""; total layer number: 2
; print_sequence = by layer
; printer_model = Bambu Lab A1
; filament_type = PETG
; machine_start_gcode = M140 S65 M190 S65
; EXECUTABLE_BLOCK_START
  M140 S65 ; preheat
  M190 S65; wait
  M190 S65
; CHANGE_LAYER
G1 X4
; CHANGE_LAYER
;_SET_FAN_SPEED_CHANGING_LAYER
M104 S250
M140 S70 ; set bed temperature
G1 X9
M140 S0
; EXECUTABLE_BLOCK_END
"""
BED = {"first": 75, "later": 76, "original_first": 65, "original_later": 70}


def make(path, code=CODE):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(PLATE, code)
        z.writestr(PLATE + ".md5", hashlib.md5(code, usedforsecurity=False).hexdigest().upper())
        z.writestr("Metadata/plate_2.gcode", b"other")
    return path


@pytest.mark.parametrize("same_before", [True, False])
@pytest.mark.parametrize("same_after", [True, False])
def test_exact_bytes_and_reuse(tmp_path, same_before, same_after):
    line = b"M140 S70 ; set bed temperature\n"
    code = CODE.replace(line, b"") if same_before else CODE
    path = make(tmp_path / "in.3mf", code)
    old_hash = file_sha256(path)
    values = {**BED, "later": 75 if same_after else 76, "original_later": 65 if same_before else 70}
    result = process(path, 1, values, write=True)
    again = process(path, 1, values, write=True)
    try:
        assert file_sha256(result) == file_sha256(again) != old_hash == file_sha256(path)
        expected = CODE.replace(b"  M140 S65", b"  M140 S75").replace(b"  M190 S65", b"  M190 S75")
        expected = expected.replace(
            line, b"" if same_after and same_before else line.replace(b"70", str(values["later"]).encode())
        )
        with zipfile.ZipFile(result) as z:
            assert z.read(PLATE) == expected
            assert z.read(PLATE + ".md5") == hashlib.md5(expected, usedforsecurity=False).hexdigest().upper().encode()
            assert z.read("Metadata/plate_2.gcode") == b"other"
        swap = b"M140 S55\nM190 S55\nM140 S0"
        injected = inject_gcode_into_3mf(result, 1, None, swap.decode())
        try:
            with zipfile.ZipFile(injected) as z:
                final = z.read(PLATE)
                assert (
                    final.index(b"M190 S75")
                    < final.index(b"M140 S0")
                    < final.index(swap)
                    < final.index(b"; EXECUTABLE_BLOCK_END")
                )
                assert z.read(PLATE + ".md5") == hashlib.md5(final, usedforsecurity=False).hexdigest().upper().encode()
        finally:
            injected.unlink()
    finally:
        result.unlink()
        again.unlink()


@pytest.mark.parametrize(
    "code",
    [
        CODE.replace(b"M190 S65", b"M190 S64"),
        CODE.replace(b"M190", b"M140"),
        CODE.replace(b"G1 X9", b"G1 X9\nM140 S60"),
        CODE.replace(b"by layer", b"by object"),
        CODE.replace(b"; CHANGE_LAYER", b"; unknown", 1),
        CODE + CODE,
        CODE + b"M190 S55\nM140 S0\n",
        CODE.replace(b"PETG", b"PETG;PETG"),
        CODE.replace(b"Lab A1", b"Lab P1P"),
        CODE.replace(b"M140 S70", b"M140 R70"),
        CODE.replace(b"M140 S0", b"M140 S50"),
    ],
)
async def test_unsupported_in_preview_and_submit(tmp_path, code):
    path = make(tmp_path / "in.3mf", code)
    with pytest.raises(ValueError):
        process(path, 1)
    with pytest.raises(HTTPException):
        await checked(path, 1, BED, ["A1"])


@pytest.mark.parametrize(
    ("model", "value"),
    [("A1", 101), ("A1M", 81), ("A1 mini", 81), ("P2S", 111), ("A1", 29), ("A1", True), ("A1", 30.5)],
)
async def test_limits(tmp_path, model, value):
    with pytest.raises(HTTPException):
        await checked(make(tmp_path / "in.3mf"), 1, {**BED, "first": value}, [model])


@pytest.mark.parametrize("same", [True, False])
def test_legacy_no_wait(tmp_path, same):
    code = CODE.replace(b"  M190 S65; wait\n  M190 S65\n", b"")
    if same:
        code = code.replace(b"M140 S70 ; set bed temperature\n", b"")
    path = make(tmp_path / "old.3mf", code)
    assert process(path, 1)["later"] == (65 if same else 70)
    out = process(path, 1, {**BED, "original_later": 65 if same else 70}, write=True)
    try:
        with zipfile.ZipFile(out) as z:
            expected = CODE.replace(b"  M190 S65; wait\n  M190 S65\n", b"")
            assert z.read(PLATE) == expected.replace(b"  M140 S65", b"  M140 S75").replace(b"M140 S70", b"M140 S76")
    finally:
        out.unlink()


@pytest.mark.parametrize("used", [b"1", b"2", b"2,4"])
def test_plate_filaments(tmp_path, used):
    code = CODE.replace(b"; filament_type = PETG", b"; filament: " + used + b"\n; filament_type = PETG;ABS;ASA;PLA")
    path = make(tmp_path / "project.3mf", code)
    assert process(path, 1)["first"] == 65


@pytest.mark.parametrize("command", [b"M140 S60", b"M190 S60"])
async def test_toolchange_bed_command_rejected(tmp_path, command):
    code = CODE.replace(b"; filament_type = PETG", b"; filament: 1,2\n; filament_type = PETG;PLA")
    swap = b"; CP TOOLCHANGE START\nT1\n" + command + b"\n; CP TOOLCHANGE END"
    path = make(tmp_path / "swap.3mf", code.replace(b"G1 X4", swap))
    with pytest.raises(ValueError, match="structure"):
        process(path, 1)
    with pytest.raises(HTTPException):
        await checked(path, 1, BED, ["A1"])


async def test_one_layer_and_missing_plate(tmp_path):
    path = make(
        tmp_path / "in.3mf",
        CODE.split(b"G1 X4")[0].replace(b"number: 2", b"number: 1") + b"G1 X4\nM140 S0\n; EXECUTABLE_BLOCK_END\n",
    )
    assert process(path, 1)["later"] is None
    assert (await checked(path, 1, {"first": 60}, ["A1"]))["later"] is None
    for src, plate in [(path, 1), (path, 3), (path, None), (tmp_path / "bare.gcode", 1)]:
        with pytest.raises(HTTPException):
            await checked(src, plate, BED, ["A1"])


@pytest.mark.parametrize("failure", ["rewrite", "inject", "off", "bad_list", "bad_string", "bad_range", "bad_fields"])
async def test_dispatch(dispatch_case, failure):  # noqa: F811
    path = dispatch_case.base_dir / "archives/job.3mf"
    original = make(path).read_bytes()

    async def setup(db, item):
        item.plate_id = 1
        item.hyyz17200_bed = BED if failure != "off" else None
        if failure.startswith("bad"):
            item.hyyz17200_bed = {
                "bad_list": [],
                "bad_string": "broken",
                "bad_fields": {"first": 75},
                "bad_range": {**BED, "first": 101},
            }[failure]
        item.gcode_injection = failure == "inject"
        await db.commit()

    extra = []
    if failure == "rewrite":
        extra = [patch("backend.app.hyyz17200.bed_override.process", side_effect=OSError("disk full"))]
    if failure == "inject":
        extra = [
            patch.object(PrintScheduler, "_get_setting", AsyncMock(return_value='{"A1MINI":{"end_gcode":"M190 S55"}}')),
            patch("backend.app.utils.threemf_tools.inject_gcode_into_3mf", return_value=None),
        ]
    with patch(
        "backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", new_callable=AsyncMock
    ) as toast:
        ctx = await _dispatch(dispatch_case, extra=extra, before=setup)
    if failure == "off":
        assert ctx.upload.await_args.args[2].read_bytes() == original
        ctx.start.assert_called_once()
    else:
        assert ctx.item.status == "failed" and "Bed override" in ctx.item.error_message
        ctx.upload.assert_not_awaited()
        ctx.start.assert_not_called()
        ctx.delete.assert_not_awaited()
        ctx.failed.assert_awaited_once()
        assert ctx.failed.await_args.kwargs["reason"] == ctx.item.error_message
        toast.assert_awaited_once()
        assert toast.await_args.kwargs["queue_item_id"] == ctx.item.id
    assert path.read_bytes() == original


async def test_dispatch_uploads_modified_copy_then_cleans_up(dispatch_case):  # noqa: F811
    path = dispatch_case.base_dir / "archives/job.3mf"
    original = make(path).read_bytes()

    async def setup(db, item):
        item.plate_id = 1
        item.hyyz17200_bed = BED
        item.gcode_injection = True
        await db.commit()

    captured = []

    async def upload(ip, access, local, remote, **kwargs):
        with zipfile.ZipFile(local) as z:
            captured.append((local, z.read(PLATE)))
        return True

    cache = MagicMock()
    ctx = await _dispatch(
        dispatch_case,
        before=setup,
        extra=[
            patch.object(PrintScheduler, "_get_setting", AsyncMock(return_value='{"A1MINI":{"end_gcode":"M190 S55"}}')),
            patch("backend.app.services.print_scheduler.upload_file_async", upload),
            patch("backend.app.services.print_scheduler.cache_3mf_download", cache),
        ],
    )
    ctx.start.assert_called_once()
    [(local, code)] = captured
    assert not local.exists()
    assert code.index(b"M190 S75") < code.index(b"M140 S76") < code.index(b"M140 S0") < code.index(b"M190 S55")
    assert cache.call_args.args[2] == path and path.read_bytes() == original


async def test_hold_and_preheat():
    scheduler = PrintScheduler()
    item = warm._make_item(bed_temperature=60)
    item.hyyz17200_bed = BED
    client = warm._make_client()
    with (
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch.object(scheduler, "_get_printer", AsyncMock(return_value=heat._make_printer("A1"))),
    ):
        pm.get_status.return_value = warm._make_state()
        item.hyyz17200_bed = {"first": 120}
        await warm._run(scheduler, items=[item])
        client.set_bed_temperature.assert_not_called()
        item.hyyz17200_bed = BED
        pm.get_client.return_value = client
        await warm._run(scheduler, items=[item])
    client.set_bed_temperature.assert_called_once_with(75)
    client = heat._make_client()
    item.preheat_override = "on"
    item.preheat_chamber_target_override = 0
    with (
        patch.object(scheduler, "_get_bool_setting", AsyncMock(return_value=False)),
        patch.object(scheduler, "_get_int_setting", heat._ints(preheat_soak_seconds=0)),
        patch("backend.app.services.print_scheduler.printer_manager") as pm,
        patch("backend.app.services.print_scheduler.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = heat._make_state(75, 0)
        await scheduler._preheat_and_soak(AsyncMock(), item, heat._make_printer("A1"), item.archive)
    client.set_bed_temperature.assert_called_once_with(75)


class TestBedApi:
    printer_factory = QueueFixtures.printer_factory
    archive_factory = QueueFixtures.archive_factory

    async def test_library_model_and_reassignment(self, async_client, printer_factory, tmp_path, db_session):
        await printer_factory(model="A1", ip_address="127.0.0.1")
        mini = await printer_factory(model="A1 Mini", ip_address="127.0.0.2")
        path = make(tmp_path / "job.gcode.3mf")
        entry = LibraryFile(file_path=str(path), filename=path.name, file_type="3mf", file_size=path.stat().st_size)
        db_session.add(entry)
        await db_session.commit()
        params = {"library_file_id": entry.id, "plate_id": 1}
        url = "/api/v1/queue/"
        preview = await async_client.get("/api/v1/hyyz17200/bed-override", params=params)
        assert preview.json()["later"] == 70
        job = await async_client.post(
            url, json={**params, "target_model": "A1", "hyyz17200_bed": {"first": 81, "later": 70}}
        )
        assert job.status_code == 200, job.text
        item = url + str(job.json()["id"])
        changed = await async_client.patch(item, json={"printer_id": mini.id, "target_model": None})
        assert changed.status_code == 400 and "range" in changed.text
        assert (await async_client.get(item)).json()["hyyz17200_bed"]["first"] == 81

    async def test_create_edit_retry_and_reprint(
        self, async_client, printer_factory, archive_factory, tmp_path, db_session
    ):
        printer = await printer_factory(model="A1", ip_address="127.0.0.1")
        path = make(tmp_path / "job.3mf")
        archive = await archive_factory(file_path=str(path))
        params = {"archive_id": archive.id, "plate_id": 1}
        url = "/api/v1/queue/"
        preview = "/api/v1/hyyz17200/bed-override"
        assert (await async_client.get(preview, params=params)).json()["first"] == 65
        args = {**params, "printer_id": printer.id, "quantity": 2}
        for v in [101, 75.5, "75", True]:
            assert (
                await async_client.post(url, json={**args, "hyyz17200_bed": {"first": v, "later": 76}})
            ).status_code in (400, 422)
        args["hyyz17200_bed"] = {"first": 75, "later": 76}
        response = await async_client.post(url, json=args)
        assert response.status_code == 200, response.text
        jobs = (await async_client.get(url)).json()
        assert len(jobs) == 2 and all(j["hyyz17200_bed"] == BED for j in jobs)
        job = url + str(jobs[0]["id"])
        assert (await async_client.patch(job, json={"hyyz17200_bed": {"first": 72, "later": 74}})).json()[
            "hyyz17200_bed"
        ]["first"] == 72
        assert (await async_client.patch(job, json={"hyyz17200_bed": None})).json()["hyyz17200_bed"] is None
        source = await db_session.get(PrintQueueItem, jobs[1]["id"])
        for status, expected in [
            ("pending", BED),
            ("printing", BED),
            ("skipped", BED),
            ("cancelled", BED),
            ("failed", BED),
            ("completed", None),
        ]:
            source.status = status
            await db_session.commit()
            copy = await async_client.post(url + "duplicate", json={"item_ids": [source.id]})
            new_id = copy.json()["created_ids"][0]
            assert (await async_client.get(url + str(new_id))).json()["hyyz17200_bed"] == expected
        make(path, CODE.replace(b"M190", b"M140"))
        assert (await async_client.get(preview, params=params)).json()["reason"] == "structure"
        assert (await async_client.post(url, json=args)).status_code == 400

    async def test_kept_apart_from_external_spool_only(
        self, async_client, printer_factory, archive_factory, tmp_path, db_session
    ):
        """Upstream's "External spool only" (#4128) and the bed override are stored, edited and copied separately."""
        printer = await printer_factory(model="A1", ip_address="127.0.0.1")
        path = make(tmp_path / "job.3mf")
        with zipfile.ZipFile(path, "a") as z:
            z.writestr(
                "Metadata/slice_info.config",
                '<config><plate><metadata key="index" value="1"/>'
                '<filament id="1" type="PETG" color="#FF0000" used_g="5" tray_info_idx=""/></plate></config>',
            )
        archive = await archive_factory(file_path=str(path))
        url = "/api/v1/queue/"

        async def both(item_id):
            job = (await async_client.get(url + str(item_id))).json()
            return job["hyyz17200_bed"], job["external_spool_only"]

        created = await async_client.post(
            url,
            json={
                "archive_id": archive.id,
                "plate_id": 1,
                "printer_id": printer.id,
                "quantity": 2,
                "hyyz17200_bed": {"first": 75, "later": 76},
                "external_spool_only": True,
            },
        )
        assert created.status_code == 200, created.text
        jobs = [j["id"] for j in (await async_client.get(url)).json()]
        assert len(jobs) == 2
        assert [await both(j) for j in jobs] == [(BED, True)] * 2

        copy = await async_client.post(url + "duplicate", json={"item_ids": [jobs[0]]})
        assert await both(copy.json()["created_ids"][0]) == (BED, True)

        changed = await async_client.patch(url + str(jobs[0]), json={"external_spool_only": False})
        assert changed.status_code == 200, changed.text
        assert await both(jobs[0]) == (BED, False)
        changed = await async_client.patch(url + str(jobs[1]), json={"hyyz17200_bed": None})
        assert changed.status_code == 200, changed.text
        assert await both(jobs[1]) == (None, True)


async def test_sd_card_uses_rewritten_bytes(tmp_path, monkeypatch):
    card = sd.FakeCard()
    monkeypatch.setattr(sd_reuse, "_rename_sync", card.rename)
    monkeypatch.setattr(sd_reuse, "_settings", sd_reuse.SdReuseSettings(enabled=True))
    monkeypatch.setattr(sd_reuse, "_sent", {})
    path = make(tmp_path / "job.3mf")
    raw = card.uploader()
    upload = sd_reuse._wrap_upload(raw)
    await sd._send(upload, path)
    sd._printed(card)
    for first, uploads in [(75, 2), (75, 2), (76, 3)]:
        result = process(path, 1, {**BED, "first": first}, write=True)
        try:
            assert await sd._send(upload, result)
            assert raw.await_count == uploads
            sd._printed(card)
        finally:
            result.unlink()


async def test_upgrade_and_reopen(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'old.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE print_queue (id INTEGER PRIMARY KEY,status TEXT,printer_id INTEGER,gate_acknowledged BOOLEAN,completed_at DATETIME)"
            )
        )
        await conn.execute(text("CREATE TABLE hyyz17200_maintenance_dispatch(id INTEGER PRIMARY KEY)"))
        await conn.execute(text("INSERT INTO print_queue(id,status) VALUES(1,'pending')"))
        with patch("backend.app.hyyz17200.migrations.load_hidden_codes", AsyncMock()):
            await run_migrations(conn)
            await run_migrations(conn)
        assert (await conn.execute(text("SELECT status,hyyz17200_bed FROM print_queue"))).one() == ("pending", None)
        await conn.execute(PrintQueueItem.__table__.update().values(hyyz17200_bed=BED))
    await engine.dispose()
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        assert (
            await conn.scalar(PrintQueueItem.__table__.select().with_only_columns(PrintQueueItem.hyyz17200_bed)) == BED
        )
    await engine.dispose()
