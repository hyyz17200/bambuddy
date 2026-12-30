"""The fork's API routes, all under /hyyz17200."""

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes.cloud import resolve_api_key_cloud_owner
from backend.app.core.auth import (
    ApiKeyActor,
    QueueReviewRequired,
    RequestActor,
    RequestPrinterScope,
    RequireCameraStreamTokenIfAuthEnabled,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
    StreamOpener,
    require_ownership_permission,
)
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.hyyz17200 import (
    auto_unload,
    calibration_batch,
    camera_frames,
    enhanced_settings,
    maintenance_jobs,
    obico_scheduler,
    printer_import,
    printer_intake,
    printer_notes,
    printer_scan,
    slice_as_designed,
)
from backend.app.hyyz17200.hms_filter import load_hidden_codes, normalize_code
from backend.app.hyyz17200.models.hidden_fault import HiddenFault
from backend.app.models.printer import Printer
from backend.app.models.user import User
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.schemas.print_queue import PrintQueueItemResponse
from backend.app.schemas.printer import PrinterCreate

router = APIRouter(prefix="/hyyz17200", tags=["hyyz17200"])


class HiddenFaultResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    note: str


class HiddenFaultCreate(BaseModel):
    code: str
    note: str = Field(default="", max_length=200)

    @field_validator("code")
    @classmethod
    def _normalize_code(cls, value: str) -> str:
        return normalize_code(value)


class IntakeStopResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    printer_id: int
    stopped_at: datetime | None
    stopped_by: str | None


class IntakeUpdate(IgnoresNullForRequiredColumns):
    # Upstream's guard (test_not_null_update_schemas) wants every PUT body on this
    # mixin. ``stopped`` adds or deletes a row rather than being a column, so the
    # mixin changes nothing: a null is still a 422.
    __orm_table__ = "hyyz17200_printer_intake_stop"

    stopped: bool


class CalibrationPrinters(BaseModel):
    printer_ids: list[int] = Field(min_length=1, max_length=500)


class CalibrationStart(CalibrationPrinters):
    bed_leveling: bool = True
    vibration: bool = True
    motor_noise: bool = True


_CALIBRATION_ERROR_STATUS = {
    "batch_running": status.HTTP_409_CONFLICT,
    "kill_switch": status.HTTP_409_CONFLICT,
}


@router.get("/info")
async def get_fork_info(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SYSTEM_READ),
):
    """Tells a running instance apart from a plain upstream build."""
    return {"fork": "hyyz17200"}


@router.get("/settings")
async def get_enhanced_settings(
    db: AsyncSession = Depends(get_db, scope="function"),
    # printers:read, like the hidden faults: the printer page and the camera
    # wall read these to draw, for everyone who can see them.
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
) -> dict[str, dict]:
    """Every section of the Enhanced Settings page, defaults filled in."""
    return await enhanced_settings.read_all(db)


@router.put("/settings/{section}")
async def put_enhanced_settings_section(
    section: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
) -> dict:
    """Replace one section. Fields left out go back to their defaults."""
    model = enhanced_settings.SECTIONS.get(section)
    if model is None:
        raise HTTPException(status_code=404, detail="Unknown settings section")
    try:
        value = model.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False, include_context=False)) from exc
    await enhanced_settings.write_section(db, section, value)
    enhanced_settings.apply(section, value)
    return value.model_dump()


# "/camera/snapshot" in the path is what lets a request with only a ?token= past
# the auth middleware (PUBLIC_API_PATTERNS matches by substring). The token
# dependency here does the checking, including which printers the token may open.
@router.get("/printers/{printer_id}/camera/snapshot-cached")
async def get_cached_camera_frame(
    printer_id: int,
    interval: int = Query(default=30, ge=2, le=300),
    if_none_match: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db, scope="function"),
    _: StreamOpener = RequireCameraStreamTokenIfAuthEnabled,
):
    """The last good frame, at once: 204 until there is one, 304 if it has not changed.

    ``interval`` is how many seconds old a frame may get before another capture.
    """
    if await db.scalar(select(Printer.id).where(Printer.id == printer_id)) is None:
        camera_frames.forget(printer_id)
        raise HTTPException(status_code=404, detail="Printer not found")

    read = camera_frames.read_frame(printer_id, interval)
    headers = {"Cache-Control": "no-store", "X-Hyyz17200-Capture-Failures": str(read.failures)}
    if read.frame is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
    headers |= {"ETag": read.etag, "X-Hyyz17200-Frame-Age": str(read.age_seconds)}
    if if_none_match == read.etag:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=read.frame, media_type="image/jpeg", headers=headers)


@router.get("/hidden-faults", response_model=list[HiddenFaultResponse])
async def list_hidden_faults(
    db: AsyncSession = Depends(get_db, scope="function"),
    # printers:read, not settings:read: everyone who sees a printer card needs
    # this list to draw its badge the same way.
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
):
    result = await db.execute(select(HiddenFault).order_by(HiddenFault.code))
    return result.scalars().all()


@router.post("/hidden-faults", response_model=HiddenFaultResponse)
async def add_hidden_fault(
    body: HiddenFaultCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Hide a code. Adding one already listed just replaces its note."""
    fault = await db.get(HiddenFault, body.code)
    if fault is None:
        fault = HiddenFault(code=body.code, note=body.note)
        db.add(fault)
    else:
        fault.note = body.note
    await db.commit()
    await load_hidden_codes(db)
    return fault


@router.delete("/hidden-faults/{code}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_hidden_fault(
    code: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    try:
        fault = await db.get(HiddenFault, normalize_code(code))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if fault is None:
        raise HTTPException(status_code=404, detail="This code is not hidden")
    await db.delete(fault)
    await db.commit()
    await load_hidden_codes(db)


@router.get("/printers/intake-stops", response_model=list[IntakeStopResponse])
async def list_intake_stops(
    db: AsyncSession = Depends(get_db, scope="function"),
    # Everyone who sees a printer card needs this to draw it.
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
):
    """Printers that are not taking queue jobs."""
    return await printer_intake.list_stops(db)


@router.get("/auto-unload/status")
async def get_auto_unload_status(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    scope: PrinterScope = RequestPrinterScope,
):
    """Per printer the caller may see: why auto unload is not unloading it now,
    how long it has sat unchanged, and how its last unload went."""
    seen = auto_unload.snapshot(scope.allows)
    rows = (await db.execute(select(Printer.id, Printer.name, Printer.model, Printer.is_active))).all()
    printers = [
        {"printer_id": pid, "name": name, "model": model, "is_active": is_active, **seen["printers"].get(pid, {})}
        for pid, name, model, is_active in rows
        if scope.allows(pid)
    ]
    return {"enabled": seen["enabled"], "idle_minutes": seen["idle_minutes"], "printers": printers}


@router.get("/obico/scheduler")
async def get_obico_scheduler(
    db: AsyncSession = Depends(get_db, scope="function"),
    # The same as upstream's /obico/status, whose per-printer numbers these extend.
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
    scope: PrinterScope = RequestPrinterScope,
):
    """How the Obico checks are being scheduled: per printer the caller may see,
    how often it is checked and how long capture and the ML request take."""
    scheduler = obico_scheduler.scheduler
    if scheduler is None:
        raise HTTPException(status_code=503, detail="not_installed")
    seen = scheduler.snapshot(scope.allows)
    names = dict((await db.execute(select(Printer.id, Printer.name))).all())
    printers = [{"printer_id": pid, "name": names.get(pid), **row} for pid, row in seen.pop("printers").items()]
    printers.sort(key=lambda row: (row["name"] or "", row["printer_id"]))
    return {**seen, "printers": printers}


@router.put("/printers/{printer_id}/intake", response_model=IntakeUpdate)
async def put_printer_intake(
    printer_id: int,
    body: IntakeUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    # The permission maintenance mode needs, checked against the caller's
    # printer scope like upstream's own printer edits.
    user: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_UPDATE),
):
    """Stop or resume sending queue jobs to a printer. A running print is not touched."""
    if await db.scalar(select(Printer.id).where(Printer.id == printer_id)) is None:
        raise HTTPException(status_code=404, detail="Printer not found")
    await printer_intake.set_stopped(db, printer_id, body.stopped, user.username if user else None)
    return body


NoteKind = Literal["info", "todo", "done"]


def _note_body(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("A note cannot be empty")
    if len(value) > printer_notes.BODY_MAX_LENGTH:
        raise ValueError(f"A note is at most {printer_notes.BODY_MAX_LENGTH} characters")
    return value


class PrinterNoteCreate(BaseModel):
    body: str
    # info: a standing description; todo: something to look at; done: logged as
    # already done, straight to the history with no marker on the card.
    kind: NoteKind = "info"

    @field_validator("body")
    @classmethod
    def _check_body(cls, value: str | None) -> str | None:
        return _note_body(value)


class PrinterNoteUpdate(IgnoresNullForRequiredColumns):
    __orm_table__ = "hyyz17200_printer_note"

    body: str | None = None
    kind: NoteKind | None = None

    @field_validator("body")
    @classmethod
    def _check_body(cls, value: str | None) -> str | None:
        return _note_body(value)


class PrinterNoteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    printer_id: int
    kind: str
    body: str
    created_at: datetime | None
    created_by: str | None
    edited_at: datetime | None
    edited_by: str | None
    resolved_at: datetime | None
    resolved_by: str | None


class PrinterNoteSummary(BaseModel):
    printer_id: int
    todo_count: int
    info_count: int
    latest: str


@router.get("/printers/notes/summary", response_model=list[PrinterNoteSummary])
async def list_printer_note_summaries(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.MAINTENANCE_READ),
    scope: PrinterScope = RequestPrinterScope,
):
    """Every printer with "info" or "todo" notes, for the card markers."""
    return await printer_notes.summaries(db, scope.allows)


async def _ensure_note_printer(db: AsyncSession, printer_id: int) -> None:
    if await db.scalar(select(Printer.id).where(Printer.id == printer_id)) is None:
        raise HTTPException(status_code=404, detail="Printer not found")


async def _note_or_404(db: AsyncSession, printer_id: int, note_id: int):
    note = await printer_notes.get_note(db, printer_id, note_id)
    if note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return note


@router.get("/printers/{printer_id}/notes", response_model=list[PrinterNoteResponse])
async def list_printer_notes(
    printer_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.MAINTENANCE_READ),
):
    """A printer's notes: info, then todo, then done; each newest first."""
    await _ensure_note_printer(db, printer_id)
    return await printer_notes.list_notes(db, printer_id)


@router.post("/printers/{printer_id}/notes", response_model=PrinterNoteResponse)
async def add_printer_note(
    printer_id: int,
    body: PrinterNoteCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.MAINTENANCE_CREATE),
):
    await _ensure_note_printer(db, printer_id)
    return await printer_notes.add_note(db, printer_id, body.body, body.kind, user.username if user else None)


@router.patch("/printers/{printer_id}/notes/{note_id}", response_model=PrinterNoteResponse)
async def update_printer_note(
    printer_id: int,
    note_id: int,
    body: PrinterNoteUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.MAINTENANCE_UPDATE),
):
    """Edit the text or change the kind (todo -> done resolves, done -> todo reopens)."""
    note = await _note_or_404(db, printer_id, note_id)
    return await printer_notes.update_note(db, note, body=body.body, kind=body.kind, by=user.username if user else None)


@router.delete("/printers/{printer_id}/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_printer_note(
    printer_id: int,
    note_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.MAINTENANCE_DELETE),
):
    note = await _note_or_404(db, printer_id, note_id)
    await printer_notes.delete_note(db, note)


class MaintenanceJobSend(BaseModel):
    library_file_id: int
    # Stop the printer taking queue jobs once the job is on its way.
    stop_intake: bool = True
    # Take a plate off upstream's plate changer count (#3575) when the job finishes.
    uses_plate: bool = True


@router.post("/printers/{printer_id}/maintenance-job")
async def send_maintenance_job(
    printer_id: int,
    body: MaintenanceJobSend,
    db: AsyncSession = Depends(get_db, scope="function"),
    # Controlling the printer, plus what upstream's queue route needs: the job
    # is created through it.
    current_user: User | None = RequirePrinterPermissionIfAuthEnabled(
        Permission.PRINTERS_CONTROL, Permission.QUEUE_CREATE
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
    review_required: bool = QueueReviewRequired,
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Send one sliced file from the maintenance folder to the printer now,
    whatever its queue and its "stop taking jobs" say."""
    # Stopping intake is what the card's "Stop taking jobs" needs; checked before
    # anything is sent.
    if (
        body.stop_intake
        and current_user is not None
        and not current_user.has_permission(Permission.PRINTERS_UPDATE.value)
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="stop_intake_forbidden")
    item_id, intake_stopped = await maintenance_jobs.send(
        db,
        printer_id,
        body.library_file_id,
        body.stop_intake,
        uses_plate=body.uses_plate,
        current_user=current_user,
        printer_scope=printer_scope,
        review_required=review_required,
        actor=actor,
    )
    return {"queue_item_id": item_id, "intake_stopped": intake_stopped}


async def _printers_in_scope(db: AsyncSession, printer_ids: list[int], scope: PrinterScope) -> list[int]:
    """The ids, in order, once each; 404 if one does not exist or is not the caller's."""
    ids = list(dict.fromkeys(printer_ids))
    found = set((await db.execute(select(Printer.id).where(Printer.id.in_(ids)))).scalars().all())
    missing = sorted(pid for pid in ids if pid not in found or not scope.allows(pid))
    if missing:
        raise HTTPException(status_code=404, detail=f"Printer not found: {', '.join(map(str, missing))}")
    return ids


@router.get("/calibration/batch")
async def get_calibration_batch(
    db: AsyncSession = Depends(get_db, scope="function"),
    # Everyone who sees a printer card needs this to draw its calibration pill.
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    scope: PrinterScope = RequestPrinterScope,
):
    """The running batch calibration, or the last one; null when there has been none."""
    return await calibration_batch.read_latest(db, scope.allows)


@router.post("/calibration/preview")
async def preview_calibration_batch(
    body: CalibrationPrinters,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    scope: PrinterScope = RequestPrinterScope,
):
    """Per printer: whether it reports motor noise cancellation, and what would
    hold it up now. Asks the printers for a full report, so takes a few seconds."""
    ids = await _printers_in_scope(db, body.printer_ids, scope)
    return await calibration_batch.preview(db, ids)


@router.post("/calibration/batch")
async def start_calibration_batch(
    body: CalibrationStart,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    scope: PrinterScope = RequestPrinterScope,
):
    """Calibrate the printers one at a time, in the order given."""
    ids = await _printers_in_scope(db, body.printer_ids, scope)
    try:
        batch = await calibration_batch.create_batch(
            db,
            ids,
            bed_leveling=body.bed_leveling,
            vibration=body.vibration,
            motor_noise=body.motor_noise,
            by=user.username if user else None,
        )
    except calibration_batch.BatchError as exc:
        raise HTTPException(
            status_code=_CALIBRATION_ERROR_STATUS.get(exc.code, status.HTTP_400_BAD_REQUEST), detail=exc.code
        ) from exc
    return await calibration_batch.read_latest(db, scope.allows) or {"id": batch.id}


@router.post("/calibration/batch/cancel")
async def cancel_calibration_batch(
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
):
    """Stop the running batch. A printer calibrating now finishes on its own."""
    if not await calibration_batch.cancel_batch(db):
        raise HTTPException(status_code=404, detail="No batch calibration is running")
    return {"cancelled": True}


class SliceAsDesignedStart(BaseModel):
    file_ids: list[int] = Field(min_length=1, max_length=slice_as_designed.MAX_FILES)


@router.post("/library/slice-as-designed")
async def start_slice_as_designed(
    body: SliceAsDesignedStart,
    db: AsyncSession = Depends(get_db, scope="function"),
    # The same dependencies as upstream's single-file slice route, which each
    # file goes through.
    current_user: User | None = RequirePermissionIfAuthEnabled(Permission.LIBRARY_UPLOAD),
    api_key_cloud_owner: User | None = Depends(resolve_api_key_cloud_owner),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Slice the library 3MFs one at a time with their own settings. The
    results land next to each source as .gcode.3mf."""
    caller = slice_as_designed.Caller(current_user, api_key_cloud_owner, actor)
    batch = await slice_as_designed.create_batch(db, body.file_ids, caller)
    return slice_as_designed.serialize(batch)


@router.get("/library/slice-as-designed")
async def list_slice_as_designed(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.LIBRARY_UPLOAD),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """The caller's batches: running, queued and recently finished."""
    return [slice_as_designed.serialize(b) for b in slice_as_designed.list_batches(actor)]


@router.post("/library/slice-as-designed/{batch_id}/cancel")
async def cancel_slice_as_designed(
    batch_id: int,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.LIBRARY_UPLOAD),
    actor: User | ApiKeyActor | None = RequestActor,
):
    """Skip the files not started yet. The one slicing now finishes."""
    batch = slice_as_designed.cancel_batch(batch_id, actor)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return slice_as_designed.serialize(batch)


class PrinterImportProbe(BaseModel):
    ip_addresses: list[str] = Field(min_length=1, max_length=printer_import.MAX_IPS)


class PrinterImportOne(BaseModel):
    printer: PrinterCreate
    # Run upstream's MQTT probe before saving. Off skips it: the printer is
    # saved and connected straight away, and a wrong access code shows up as a
    # printer that does not connect.
    verify: bool = False


@router.post("/printers/import/probe")
async def probe_printers_for_import(
    body: PrinterImportProbe,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_CREATE),
):
    """Read each printer's serial number (and model, name when it says) from its IP."""
    return await printer_import.probe_ips(body.ip_addresses)


@router.post("/printers/import")
async def import_printer(
    body: PrinterImportOne,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_CREATE),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Add one printer through upstream's Add Printer route. The import page
    calls this once per row, in order."""
    try:
        printer = await printer_import.add_printer(body.printer, db, verify=body.verify)
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            detail = detail.get("code") or detail.get("message")
        elif isinstance(detail, str) and "serial number already exists" in detail:
            detail = "duplicate_serial"
        raise HTTPException(status_code=exc.status_code, detail=str(detail)) from exc
    return {"id": printer.id, "name": printer.name, "serial_number": printer.serial_number}


class PrinterScanStart(BaseModel):
    subnet: str = Field(min_length=1, max_length=43)


_SCAN_ERROR_STATUS = {"scan_running": status.HTTP_409_CONFLICT}


@router.post("/printers/scan")
async def start_printer_scan(
    body: PrinterScanStart,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Scan a subnet (up to a /16) for Bambu printers, in the background."""
    try:
        scan = await printer_scan.start(body.subnet)
    except printer_scan.ScanError as exc:
        raise HTTPException(status_code=_SCAN_ERROR_STATUS.get(str(exc), 400), detail=str(exc)) from exc
    return printer_scan.serialize(scan)


@router.get("/printers/scan")
async def get_printer_scan(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """The running or last scan: progress and the printers found so far."""
    return printer_scan.serialize(printer_scan.current())


@router.post("/printers/scan/stop")
async def stop_printer_scan(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.DISCOVERY_SCAN),
):
    """Stop the scan; the printers found so far stay in the result."""
    return printer_scan.serialize(printer_scan.stop())


class PrinterQueues(BaseModel):
    """``GET /bulk/printer-queues`` with each job once: its lists name the jobs by id."""

    items: list[PrintQueueItemResponse]
    lists: dict[int, list[int]]


@router.get("/bulk/printer-queues", response_model=PrinterQueues)
async def list_printer_queues(
    ids: str = Query(..., description="Comma-separated printer ids"),
    status: str | None = Query(None, description="Filter by status; several may be given comma-separated"),
    db: AsyncSession = Depends(get_db, scope="function"),
    auth_result: tuple[User | ApiKeyActor | None, bool] = Depends(
        require_ownership_permission(Permission.QUEUE_READ_ALL, Permission.QUEUE_READ_OWN)
    ),
    printer_scope: PrinterScope = RequestPrinterScope,
):
    """Upstream's per-printer queues without the copies.

    Upstream returns an "Any <model>" job in full under every printer of the
    model: 320 waiting A1 jobs on 97 A1s were 49.6 MB, every 30 seconds per
    open printers page. Here the jobs come once and each printer's list is ids
    in the same order; the frontend puts them back together.
    """
    from backend.app.api.routes import bulk

    queues = await bulk.list_queue_by_printers(
        ids=ids, status=status, db=db, auth_result=auth_result, printer_scope=printer_scope
    )
    items: dict[int, PrintQueueItemResponse] = {}
    for jobs in queues.values():
        for job in jobs:
            items.setdefault(job.id, job)
    return PrinterQueues(
        items=list(items.values()),
        lists={printer_id: [job.id for job in jobs] for printer_id, jobs in queues.items()},
    )


@router.get("/bed-override")
async def inspect_bed_override(
    archive_id: int | None = None,
    library_file_id: int | None = None,
    plate_id: int | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    actor: User | ApiKeyActor | None = RequestActor,
    printer_scope: PrinterScope = RequestPrinterScope,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.QUEUE_CREATE),
):
    import asyncio

    from backend.app.api.routes.print_queue import (
        LibraryFile,
        PrintArchive,
        _assert_can_queue_archive,
        _assert_can_queue_library_file,
    )
    from backend.app.core.config import settings
    from backend.app.hyyz17200.bed_override import process

    if bool(archive_id) == bool(library_file_id):
        raise HTTPException(400, "Choose one source")
    if archive_id:
        source = await db.get(PrintArchive, archive_id)
        if source:
            await _assert_can_queue_archive(source, actor, printer_scope)
    else:
        source = await db.scalar(LibraryFile.active().where(LibraryFile.id == library_file_id))
        if source:
            _assert_can_queue_library_file(source, actor)
    if not source:
        raise HTTPException(404, "Source not found")
    try:
        return await asyncio.to_thread(process, settings.base_dir / source.file_path, plate_id)
    except ValueError as exc:
        return {"reason": str(exc)}
    except Exception:
        return {"reason": "format"}
