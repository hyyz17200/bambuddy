"""Previous-print checks for the queue and To do (#3965, #4021).

A model job can ask about a hundred printers. Look up their latest results
in one statement using the per-printer index in migrations.py. Never reuse
a scheduler decision across jobs: another session can finish a print or
acknowledge a failure between reads in the same SQLAlchemy transaction.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.printer_scope import PrinterScope
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.utils.printer_models import normalize_printer_model


def _previous_failed(printer_id, item_id: int):
    """The same lookback as PrintScheduler._check_previous_success.

    Correlate only to the candidate printer. In a guarded UPDATE the inner
    print_queue is the history, independent of the row being updated.
    """
    last_status = (
        select(PrintQueueItem.status)
        .where(PrintQueueItem.printer_id == printer_id)
        .where(PrintQueueItem.id != item_id)
        .where(PrintQueueItem.status.in_(("completed", "failed", "cancelled", "aborted")))
        .where(PrintQueueItem.gate_acknowledged == False)  # noqa: E712
        .order_by(PrintQueueItem.completed_at.desc().nulls_last(), PrintQueueItem.id.desc())
        .limit(1)
        .correlate(Printer)
        .scalar_subquery()
    )
    # A printer with no history is allowed to start its first job.
    return func.coalesce(last_status.in_(("failed", "aborted")), False)


async def check_previous_success(db: AsyncSession, item: PrintQueueItem, printer_id: int | None = None) -> bool:
    """A fresh scalar read, even if the previous ORM object is still loaded."""
    target = printer_id if printer_id is not None else item.printer_id
    return not await db.scalar(select(_previous_failed(target, item.id)))


async def failed_printers_for_model(
    db: AsyncSession,
    item: PrintQueueItem,
    model: str,
    target_location: str | None,
    printer_scope: PrinterScope,
) -> set[int]:
    """Apply _printers_for_model's filters. A set needs no dispatch ordering."""
    normalized_model = normalize_printer_model(model) or model
    query = select(Printer.id).where(
        func.lower(Printer.model) == normalized_model.lower(),
        Printer.is_active.is_(True),
    )
    if target_location:
        query = query.where(Printer.location == target_location)
    if (clause := printer_scope.where_strict(Printer.id)) is not None:
        query = query.where(clause)
    return set(await db.scalars(query.where(_previous_failed(Printer.id, item.id))))


async def skip_if_still_failed(db: AsyncSession, item: PrintQueueItem) -> bool:
    """A Resume, move or cancellation committed after the check must win."""
    result = await db.execute(
        update(PrintQueueItem)
        .where(PrintQueueItem.id == item.id)
        .where(PrintQueueItem.status == "pending")
        .where(PrintQueueItem.printer_id == item.printer_id)
        .where(PrintQueueItem.target_model == item.target_model)
        .where(PrintQueueItem.dispatching_at.is_(None))
        .where(PrintQueueItem.require_previous_success.is_(True))
        .where(_previous_failed(item.printer_id, item.id))
        .values(
            status="skipped",
            error_message="Previous print failed or was aborted",
            completed_at=datetime.now(timezone.utc),
            waiting_reason=None,
        )
        .returning(PrintQueueItem.id)
    )
    skipped = result.scalar_one_or_none() is not None
    await db.commit()
    return skipped


def dispatch_allowed(item: PrintQueueItem):
    """Recheck at the pending -> printing transition, after the upload."""
    if item.require_previous_success is not True:
        return true()
    return ~_previous_failed(item.printer_id, item.id)


def install() -> None:
    """Only the application singleton uses the fork's indexed reads."""
    from backend.app.services.print_scheduler import scheduler

    scheduler._check_previous_success = check_previous_success
    scheduler._failed_printers_for_model = failed_printers_for_model
