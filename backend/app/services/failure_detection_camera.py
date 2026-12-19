"""Shared camera capture for AI failure detection providers."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from backend.app.core.database import async_session
from backend.app.models.printer import Printer
from backend.app.services import camera_switch
from backend.app.services.printer_manager import printer_manager
from backend.app.utils.printer_cameras import CHAMBER, live_camera_for

logger = logging.getLogger(__name__)

CAMERA_NOT_LIVE = "camera_not_live"
# The view of a frame from an external camera, beside "chamber" and "birdseye".
EXTERNAL = "external"


class CameraNotLiveError(Exception):
    """The live view shows another camera than the one detection reads (#3870).

    Detection never switches cameras itself (the switch is global and would
    flicker every viewer's picture), so it waits until the camera is back.
    """

    code = CAMERA_NOT_LIVE

    def __init__(self, wanted: str, live: str):
        self.wanted = wanted
        self.live = live
        super().__init__(
            f"Detection reads the {wanted} camera, but the {live} camera is live. "
            f"It resumes when the {wanted} camera is live again."
        )


def _check_live_camera(printer, printer_id: int) -> str:
    """The built-in camera a frame now shows; raises if it is not detection's.

    With no live camera to compare (one camera, or not yet reported), the
    camera detection is set to: an unreported live camera must not bind the
    print to the other camera's baseline (#3870).
    """
    state = printer_manager.get_status(printer_id)
    live = live_camera_for(state)
    wanted = printer.detection_camera or CHAMBER
    if live is not None and live != wanted:
        raise CameraNotLiveError(wanted, live)
    return live or wanted


# hyyz17200: how old a buffered live frame may be for an AI check. A healthy A1
# sends one every 2-2.5 s, but some send one every 6-25 s for hours (seen
# 2026-12-19); a failure detector is still served by a frame that old, and a
# printer checked slowly is better than one not checked. Older than this, the
# camera has stalled while the connection stayed up.
DETECTION_FRAME_MAX_AGE = 20.0

# hyyz17200: other owners of a printer's camera connection that the gated path
# must not compete with (the fork's camera hold, also while it waits to retry).
_camera_claims: list[Callable[[int], bool]] = []


def register_camera_claim(claim: Callable[[int], bool]) -> None:
    """hyyz17200: ``claim(printer_id)`` True means the camera is someone else's."""
    if claim not in _camera_claims:
        _camera_claims.append(claim)


# hyyz17200: owners of a camera connection that can tell it has gone silent:
# ``probe(printer_id)`` is the wall time of its last frame once it counts as
# stuck, else None.
_silence_probes: list[Callable[[int], float | None]] = []


def register_camera_silence(probe: Callable[[int], float | None]) -> None:
    if probe not in _silence_probes:
        _silence_probes.append(probe)


def camera_silent_since(printer_id: int) -> float | None:
    """hyyz17200: since when the printer's camera has sent nothing, if it is stuck."""
    for probe in _silence_probes:
        since = probe(printer_id)
        if since is not None:
            return since
    return None


def format_clock(when: float, now: float | None = None) -> str:
    """hyyz17200: a wall time as the server's local clock, with the date when not recent."""
    now = time.time() if now is None else now
    fmt = "%H:%M" if now - when < 20 * 3600 else "%m-%d %H:%M"
    return time.strftime(fmt, time.localtime(when))


def _duration(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


@dataclass(frozen=True)
class FrameSkip:
    """hyyz17200: why a gated capture returned no frame.

    ``kind``: ``none`` (nothing buffered: the camera is connecting or
    reconnecting), ``old`` (the newest frame is older than the limit),
    ``checked`` (the newest frame is fresh but was checked already: the camera
    is slower than the check interval), ``untimed`` (a frame stored without its
    arrival). ``age``: seconds since the newest frame this gate has seen for
    the printer, across reconnects; None if it has seen none.
    """

    kind: str
    age: float | None = None
    # Wall time since which the camera's owner reports it stuck (no frame).
    silent_since: float | None = None

    @property
    def waiting(self) -> bool:
        """The last verdict is still about a fresh frame: wait for the next one."""
        return self.kind == "checked"

    def message(self, printer_id: int) -> str:
        if self.silent_since is not None:
            now = time.time()
            return (
                f"Camera of printer {printer_id} has sent no frame since {format_clock(self.silent_since, now)} "
                f"({_duration(max(0.0, now - self.silent_since))}); restarting the printer usually brings it back"
            )
        if self.kind == "checked":
            return f"Camera of printer {printer_id} has sent no new frame since the last check"
        if self.kind == "untimed":
            return f"Camera of printer {printer_id}: the buffered frame has no arrival time"
        if self.age is None:
            return f"Camera of printer {printer_id} has sent no frame yet (connecting)"
        suffix = " (reconnecting)" if self.kind == "none" else ""
        return f"Camera of printer {printer_id} has sent no new frame for {_duration(self.age)}{suffix}"


class DetectionFrameGate:
    """hyyz17200: which buffered live frames one detection provider may use.

    Owned by the provider, so what one provider read does not hide a frame
    from another. A frame qualifies once: it arrived at most ``max_age``
    seconds ago and this gate has not handed it out before. ``skip()`` says
    why the last capture through the gate returned none.
    """

    def __init__(self, max_age: float = DETECTION_FRAME_MAX_AGE, clock: Callable[[], float] | None = None) -> None:
        self.max_age = max_age
        self._clock = clock
        self._used: dict[int, int] = {}
        self._newest: dict[int, float] = {}  # arrival of the newest frame seen
        self._skips: dict[int, FrameSkip] = {}

    def now(self) -> float:
        if self._clock is not None:
            return self._clock()
        from backend.app.api.routes import camera as camera_routes

        return camera_routes._frame_clock()

    def begin(self, printer_id: int) -> None:
        """A capture starts: the previous one's skip no longer applies."""
        self._skips.pop(printer_id, None)

    def skip(self, printer_id: int) -> FrameSkip | None:
        """Why the last capture through this gate returned no frame, if it did."""
        return self._skips.get(printer_id)

    def take(self, printer_id: int, sample) -> tuple[bytes | None, str]:
        """The frame to check, or None and why not."""
        if sample is not None and sample.received_at is not None:
            newest = self._newest.get(printer_id)
            if newest is None or sample.received_at > newest:
                self._newest[printer_id] = sample.received_at
        newest = self._newest.get(printer_id)
        age = None if newest is None else max(0.0, self.now() - newest)
        if sample is None:
            return self._skipped(printer_id, FrameSkip("none", age), "no frame buffered yet")
        if sample.seq is None or sample.received_at is None:
            return self._skipped(printer_id, FrameSkip("untimed", age), "buffered frame has no arrival time")
        if age > self.max_age:
            return self._skipped(printer_id, FrameSkip("old", age), f"buffered frame is {age:.1f}s old")
        if self._used.get(printer_id) == sample.seq:
            return self._skipped(printer_id, FrameSkip("checked", age), "buffered frame was checked already")
        self._used[printer_id] = sample.seq
        self._skips.pop(printer_id, None)
        return sample.frame, "fresh"

    def _skipped(self, printer_id: int, skip: FrameSkip, why: str) -> tuple[None, str]:
        self._skips[printer_id] = skip
        return None, why

    def mark_silent(self, printer_id: int, since: float) -> None:
        """The skip of this capture is a stuck camera, silent since ``since``."""
        skip = self._skips.get(printer_id)
        if skip is not None and not skip.waiting:
            self._skips[printer_id] = replace(skip, silent_since=since)

    def forget(self, printer_id: int) -> None:
        self._used.pop(printer_id, None)
        self._newest.pop(printer_id, None)
        self._skips.pop(printer_id, None)


def _gated_live_frame(
    printer_id: int, frame_gate: DetectionFrameGate, *, external: bool = False
) -> tuple[bool, bytes | None]:
    """hyyz17200: ``(defer, frame)`` for a gated check, as live_frame_for_capture.

    Defers while a live upstream owns the camera, is still dialing it, or a
    claim holds it; then only a fresh, unused buffered frame is returned.
    """
    from backend.app.api.routes import camera as camera_routes

    defer, sample = camera_routes.live_frame_sample(printer_id)
    if not external and printer_id in camera_routes._external_frame_printers:
        sample = None  # an external camera's frame is not the built-in one's picture (#3870)
    if (
        not defer
        and not camera_routes.shared_camera_busy(printer_id)
        and not any(claim(printer_id) for claim in _camera_claims)
    ):
        return False, None
    frame, why = frame_gate.take(printer_id, sample)
    if frame is None:
        since = camera_silent_since(printer_id)
        if since is not None:
            frame_gate.mark_silent(printer_id, since)
        skip = frame_gate.skip(printer_id)
        # A camera slower than the check interval does this every other poll.
        level = logging.DEBUG if skip is not None and skip.waiting else logging.INFO
        logger.log(
            level,
            "AI failure detection: camera of printer %s is in use by a live stream and %s; "
            "skipping this poll rather than opening another connection",
            printer_id,
            why,
        )
    return True, frame


async def capture_detection_frame(
    printer_id: int,
    *,
    session_factory=async_session,
    timeout: int = 20,
    on_view: Callable[[str], None] | None = None,
    frame_gate: DetectionFrameGate | None = None,
) -> bytes | None:
    """Capture a JPEG, sharing live camera buffers to avoid competing readers.

    ``on_view`` is told which view the frame shows ("chamber", "birdseye" or
    "external") before the capture: detection keeps its long-term state per
    view, so a change of camera starts it over (#3870).

    hyyz17200: with ``frame_gate``, a live buffer is used only when its frame is
    fresh and new to that gate; otherwise the poll is skipped (None).
    """
    # Late import to avoid cycles at module load time
    from backend.app.services.camera import capture_camera_frame_bytes
    from backend.app.services.external_camera import capture_frame as capture_external_frame

    if frame_gate is not None:  # hyyz17200
        frame_gate.begin(printer_id)
    async with session_factory() as db:
        printer = await db.get(Printer, printer_id)
    if printer is None:
        raise ValueError(f"Printer {printer_id} not found")

    if frame_gate is not None:  # hyyz17200
        # The same view rule as the branches below, before a buffered frame is used.
        external = bool(printer.external_camera_enabled and printer.external_camera_url)
        gate_view = EXTERNAL if external else _check_live_camera(printer, printer_id)
        if on_view:
            on_view(gate_view)
        defer, frame = _gated_live_frame(printer_id, frame_gate, external=external)
        if defer:
            return frame

    if printer.external_camera_enabled and printer.external_camera_url:
        if on_view:
            on_view(EXTERNAL)
        # Same rule as the built-in branch below, which this used to skip:
        # an external camera is single-reader too, so polling while a viewer
        # is attached just fails (#2707).
        from backend.app.api.routes.camera import live_frame_for_capture

        defer, buffered = live_frame_for_capture(printer_id)
        if defer:
            if buffered:
                return buffered
            logger.info(
                "AI failure detection: viewer attached for printer %s but buffer empty; "
                "skipping this poll to avoid competing camera handle (#2707)",
                printer_id,
            )
            return None
        return await capture_external_frame(
            printer.external_camera_url,
            printer.external_camera_type or "",
            timeout=timeout,
            snapshot_url=printer.external_camera_snapshot_url,
        )

    # Built-in camera only: an external one is unaffected by the live-view switch.
    view = _check_live_camera(printer, printer_id)
    if on_view:
        on_view(view)

    # Reuse the fan-out broadcaster's buffered frame when a viewer is
    # already watching — avoids opening a second concurrent RTSP socket
    # on printers that allow only one camera connection (e.g. X2D
    # firmware 01.01.00.00; see #1271). Buffered frame is <1s old while
    # a viewer is connected.
    #
    # When a viewer is attached but no frame is buffered yet (startup
    # race, mid-reconnect), we DELIBERATELY skip this poll cycle instead
    # of falling through to capture_camera_frame_bytes. Opening a fresh
    # RTSP/chamber socket would compete with the live viewer and kick
    # the fan-out connection on most firmwares — exactly the freeze
    # reported in #1348. The poll loop retries in ~10s.
    from backend.app.api.routes.camera import wait_for_live_frame

    # The capture takes seconds: a live-view switch in that time (Studio, Handy)
    # would hand back the other camera's picture under this view's name, scored
    # against and added to the wrong baseline. Skip the poll.
    shows_other_camera = camera_switch.watch_capture(printer_id, printer.ip_address)
    # No wait for a frame: printers are polled one after another, so waiting on
    # this one delays every printer after it, and the next poll tries again.
    defer, frame = await wait_for_live_frame(printer_id, timeout=0)
    if defer and not frame:
        logger.info(
            "AI failure detection: viewer attached for printer %s but buffer empty; skipping this poll to avoid competing camera socket (#1348)",
            printer_id,
        )
        return None

    if not defer:
        frame = await capture_camera_frame_bytes(
            ip_address=printer.ip_address,
            access_code=printer.access_code,
            model=printer.model,
            timeout=timeout,
        )
    if frame is not None and shows_other_camera():
        logger.info(
            "AI failure detection: live view changed camera during the capture for printer %s; skipping this poll",
            printer_id,
        )
        return None
    return frame
