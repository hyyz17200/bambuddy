"""Keep a printer's camera connected while its light is held (hyyz17200).

The printer's socket is faked; the upstream generator, the fan-out broadcaster
and the snapshot helpers are upstream's own.
"""

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from backend.app.api.routes import camera as camera_routes
from backend.app.hyyz17200 import camera_hold
from backend.app.services import camera_fanout

JPEG = b"\xff\xd8 frame \xff\xd9"


class FakeWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed

    async def wait_closed(self):
        return None


class FakeCamera:
    """The printer's port 6000: counts connections, frames on demand."""

    def __init__(self, monkeypatch):
        self.connections: list[tuple[asyncio.Queue, FakeWriter]] = []
        self.refuse = False
        # Accept connections but send nothing (a stuck A1 camera).
        self.silent = False
        # Set to an unset event to hold a dial open (the A1 still connecting).
        self.dialing: asyncio.Event | None = None
        self.peak_open = 0

        async def connect(ip_address, access_code, fps=5):
            if self.dialing is not None:
                await self.dialing.wait()
            if self.refuse:
                return None
            reader, writer = asyncio.Queue(), FakeWriter()
            if not self.silent:
                reader.put_nowait(JPEG)
            self.connections.append((reader, writer))
            self.peak_open = max(self.peak_open, len(self.open()))
            return reader, writer

        async def read(reader, timeout=10.0):
            return await reader.get()

        monkeypatch.setattr(camera_routes, "generate_chamber_image_stream", connect)
        monkeypatch.setattr(camera_routes, "read_next_chamber_frame", read)

    def open(self) -> list[FakeWriter]:
        return [w for _r, w in self.connections if not w.closed]

    def drop(self):
        """The printer closes the stream."""
        self.connections[-1][0].put_nowait(None)

    def send(self, frame: bytes = JPEG):
        """The printer sends one more frame on the open connection."""
        self.connections[-1][0].put_nowait(frame)


def printer(pid=1, **kw):
    values = {
        "id": pid,
        "ip_address": "10.0.0.1",
        "access_code": "12345678",
        "model": "A1",
        "external_camera_enabled": False,
        "external_camera_url": None,
        "detection_camera": None,
    }
    values.update(kw)
    return SimpleNamespace(**values)


async def until(condition, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
async def fresh(monkeypatch):
    monkeypatch.setattr(camera_fanout, "_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(camera_hold, "RETRY_SECONDS", 0.05)
    monkeypatch.setattr(camera_hold, "MAX_RETRY_SECONDS", 0.2)
    printers = {1: printer(1)}

    async def load(pid):
        return printers.get(pid)

    monkeypatch.setattr(camera_hold, "_load", load)
    yield printers
    camera_hold.release_all()
    await camera_fanout.shutdown_all_broadcasters()
    await asyncio.sleep(0.1)
    camera_hold._holds.clear()
    camera_hold._state.clear()
    camera_hold._heard.clear()
    camera_hold._silent.clear()
    camera_hold._alerted.clear()


@pytest.fixture
def cam(monkeypatch):
    return FakeCamera(monkeypatch)


class TestHolding:
    @pytest.mark.asyncio
    async def test_the_camera_stays_connected(self, cam):
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")

        assert len(cam.open()) == 1
        assert camera_routes.is_stream_active(1)
        # Snapshots and the Obico check take the held frame, not a connection.
        assert camera_routes.live_frame_for_capture(1) == (True, JPEG)
        assert camera_routes.try_get_active_buffered_frame(1) == JPEG

        camera_hold.hold({1})  # every pass asks again
        await asyncio.sleep(0.1)
        assert len(cam.connections) == 1

    @pytest.mark.asyncio
    async def test_a_live_viewer_shares_it(self, cam):
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")

        def factory(_event):  # never called: the held upstream is reused
            raise AssertionError("a second upstream")

        viewer = await camera_fanout.get_or_create_broadcaster("printer-1", factory)
        queue = await viewer.subscribe()
        await viewer.unsubscribe(queue)
        # The viewer leaving does not close the camera: the hold still watches.
        result = await camera_routes.stop_camera_stream(printer_id=1, _=None, viewer=None)
        assert result["skipped"] is True
        await asyncio.sleep(0.1)
        assert len(cam.open()) == 1

    @pytest.mark.asyncio
    async def test_letting_go_closes_it(self, cam):
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")

        camera_hold.hold(set())
        await until(lambda: not cam.open())
        assert not camera_routes.is_stream_active(1)
        assert camera_hold.held_printer_ids() == set()

    @pytest.mark.asyncio
    async def test_it_reconnects_when_the_printer_drops_it(self, cam):
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")

        cam.drop()
        await until(lambda: len(cam.connections) == 2 and camera_hold.state(1) == "streaming")
        assert len(cam.open()) == 1

    @pytest.mark.asyncio
    async def test_a_refused_camera_is_retried_with_backoff(self, cam, monkeypatch):
        cam.refuse = True
        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def sleep(seconds):
            sleeps.append(seconds)
            await real_sleep(0.01)

        monkeypatch.setattr(camera_hold, "_sleep", sleep)
        camera_hold.hold({1})
        await until(lambda: len(sleeps) >= 4)
        assert sleeps[:4] == [0.1, 0.2, 0.2, 0.2]
        assert 1 in camera_hold.held_printer_ids()

        cam.refuse = False
        await until(lambda: camera_hold.state(1) == "streaming")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kind",
        [
            {"model": "X1C"},
            {"external_camera_enabled": True, "external_camera_url": "http://cam"},
        ],
    )
    async def test_only_the_built_in_chamber_camera(self, cam, fresh, kind):
        fresh[1] = printer(1, **kind)
        camera_hold.hold({1})
        await until(lambda: (camera_hold.state(1) or "").startswith("skipped"))
        camera_hold.hold({1})
        await asyncio.sleep(0.05)
        assert cam.connections == []
        assert camera_hold.held_printer_ids() == set()


class Clock:
    def __init__(self, monkeypatch, start=1000.0):
        self.now = start
        monkeypatch.setattr(camera_routes, "_frame_clock", lambda: self.now)


class _Session:
    def __init__(self, printers):
        self.printers = printers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, _model, pid):
        return self.printers.get(pid)


OBICO_SETTINGS = {
    "snapshot_base_url": "http://bambuddy",
    "ml_url": "http://obico-ml",
    "ml_token": None,
    "sensitivity": "medium",
    "action": "notify",
}


class Obico:
    """A real Obico service; the ML API and the one-shot capture are counted fakes."""

    def __init__(self, monkeypatch, printers, cam):
        import httpx

        from backend.app.services import camera as camera_service, obico_detection

        camera_hold.install()
        self.ml_calls = 0
        self.one_shots = 0
        obico = self

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, params=None, headers=None):
                obico.ml_calls += 1
                return httpx.Response(200, json={"detections": []}, request=httpx.Request("GET", url))

        async def one_shot(**_kwargs):
            # A capture of its own is another connection to the camera.
            obico.one_shots += 1
            cam.peak_open = max(cam.peak_open, len(cam.open()) + 1)
            return b"\xff\xd8 one-shot \xff\xd9"

        monkeypatch.setattr(obico_detection.httpx, "AsyncClient", Client)
        monkeypatch.setattr(obico_detection, "async_session", lambda: _Session(printers))
        monkeypatch.setattr(camera_service, "capture_camera_frame_bytes", one_shot)
        self.svc = obico_detection.ObicoDetectionService()

    async def check(self, pid=1):
        status = SimpleNamespace(task_name="job", subtask_name="job", subtask_id="42")
        await self.svc._check_printer(pid, status, dict(OBICO_SETTINGS))

    def samples(self, pid=1) -> int:
        state = self.svc._states.get(pid)
        return state.frame_count if state is not None else 0

    def counts(self, pid=1) -> tuple[int, int, int]:
        """ML calls, valid samples, own camera connections."""
        return self.ml_calls, self.samples(pid), self.one_shots


async def received_at(pid, when):
    await until(lambda: (camera_routes._last_frame_received.get(pid) or (0, None))[1] == when)


class TestObicoOnTheHeldCamera:
    @pytest.mark.asyncio
    async def test_a_stalled_camera_is_not_checked_again(self, cam, fresh, monkeypatch):
        clock = Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")

        await obico.check()
        assert obico.counts() == (1, 1, 0)

        # The same frame again, still fresh: checked already. A camera slower
        # than the interval, not an error: the verdict stands.
        clock.now += 1.0
        await obico.check()
        assert obico.counts() == (1, 1, 0)
        assert 1 not in obico.svc._errors
        assert obico.svc._frame_gate.skip(1).waiting

        # The A1 stops sending but keeps the connection: 15.5 s on, still
        # waiting for the next frame; 30 s on, stalled.
        clock.now += 14.5
        await obico.check()
        assert 1 not in obico.svc._errors
        clock.now += 14.5
        await obico.check()
        assert obico.counts() == (1, 1, 0)
        assert obico.svc._errors[1] == "Camera of printer 1 has sent no new frame for 30s"
        assert camera_routes.is_stream_active(1)

        # Frames come again: the first one is checked.
        cam.send()
        await received_at(1, clock.now)
        await obico.check()
        assert obico.counts() == (2, 2, 0)
        assert 1 not in obico.svc._errors

        # The same bytes arriving again are another sample.
        clock.now += 2.0
        cam.send(JPEG)
        await received_at(1, clock.now)
        await obico.check()
        assert obico.counts() == (3, 3, 0)

        # A slow camera: a new frame 12 s on, 8 s old when checked.
        clock.now += 12.0
        cam.send()
        await received_at(1, clock.now)
        clock.now += 8.0
        await obico.check()
        assert obico.counts() == (4, 4, 0)

        # A frame nobody checked, past 20 s: skipped all the same.
        clock.now += 1.0
        cam.send()
        await received_at(1, clock.now)
        clock.now += 20.5
        await obico.check()
        assert obico.counts() == (4, 4, 0)
        assert obico.svc._errors[1] == "Camera of printer 1 has sent no new frame for 20s"
        assert len(cam.connections) == 1

    @pytest.mark.asyncio
    async def test_a_held_frame_of_the_other_camera_is_not_checked(self, cam, fresh, monkeypatch):
        # Two live-view cameras (#3870): the gate follows upstream's view rule.
        from backend.app.services import failure_detection_camera

        Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        state = SimpleNamespace(liveview_cameras=[4, 5], liveview_camera=5)
        monkeypatch.setattr(
            failure_detection_camera, "printer_manager", SimpleNamespace(get_status=lambda _printer_id: state)
        )
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")

        await obico.check()
        assert obico.counts() == (0, 0, 0)
        assert obico.svc._error_codes[1] == "camera_not_live"

        state.liveview_camera = 4
        await obico.check()
        assert obico.counts() == (1, 1, 0)
        assert obico.svc._state_views[1] == "chamber"

    async def test_the_check_waits_for_the_hold_to_reconnect(self, cam, fresh, monkeypatch):
        clock = Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        retry = asyncio.Event()
        real_sleep = asyncio.sleep

        async def sleep(_seconds):
            await retry.wait()
            retry.clear()

        monkeypatch.setattr(camera_hold, "_sleep", sleep)
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")
        await obico.check()
        assert obico.counts() == (1, 1, 0)

        # The printer drops the camera; the hold waits to retry.
        cam.drop()
        await until(lambda: camera_hold.state(1) == "retrying")
        assert not camera_routes.is_stream_active(1)
        clock.now += 15
        await obico.check()
        assert obico.counts() == (1, 1, 0)
        # How long since the last frame, across the reconnect.
        assert obico.svc._errors[1] == "Camera of printer 1 has sent no new frame for 15s (reconnecting)"

        # It redials, and the A1 has not answered yet.
        cam.dialing = asyncio.Event()
        retry.set()
        await until(lambda: camera_hold.state(1) == "connecting")
        await real_sleep(0.05)
        assert not camera_routes.is_stream_active(1)
        clock.now += 15
        await obico.check()
        assert obico.counts() == (1, 1, 0)

        # Connected: its first frame resumes the checks.
        assert obico.svc._errors[1] == "Camera of printer 1 has sent no new frame for 30s (reconnecting)"
        cam.dialing.set()
        await until(lambda: camera_hold.state(1) == "streaming")
        await obico.check()
        assert obico.counts() == (2, 2, 0)
        assert 1 not in obico.svc._errors
        assert len(cam.connections) == 2
        assert cam.peak_open == 1

    @pytest.mark.asyncio
    async def test_a_viewer_still_dialing_is_not_competed_with(self, cam, fresh, monkeypatch):
        Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        cam.dialing = asyncio.Event()

        def factory(event):
            return camera_routes.generate_chamber_mjpeg_stream(
                ip_address="10.0.0.1",
                access_code="12345678",
                model="A1",
                stream_id=camera_routes._new_fanout_stream_id(1),
                disconnect_event=event,
                printer_id=1,
            )

        viewer = await camera_fanout.get_or_create_broadcaster("printer-1", factory)
        queue = await viewer.subscribe()
        await asyncio.sleep(0.05)
        assert not camera_routes.is_stream_active(1)
        await obico.check()
        assert obico.counts() == (0, 0, 0)
        assert obico.svc._errors[1] == "Camera of printer 1 has sent no frame yet (connecting)"

        cam.dialing.set()
        await until(lambda: camera_routes.is_stream_active(1) and 1 in camera_routes._last_frames)
        await obico.check()
        assert obico.counts() == (1, 1, 0)
        assert cam.peak_open == 1
        await viewer.unsubscribe(queue)

    @pytest.mark.asyncio
    async def test_without_a_live_camera_it_captures_as_before(self, cam, fresh, monkeypatch):
        Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        await obico.check()
        await obico.check()
        assert obico.counts() == (2, 2, 2)

    @pytest.mark.asyncio
    async def test_the_limits_are_the_obico_checks_own(self, cam, fresh, monkeypatch):
        from backend.app.services.failure_detection_camera import DetectionFrameGate, capture_detection_frame

        clock = Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")
        await obico.check()
        assert obico.counts() == (1, 1, 0)

        def session():
            return _Session(fresh)

        # Another provider keeps its own record: Obico's read does not hide the frame.
        other = DetectionFrameGate()
        assert await capture_detection_frame(1, session_factory=session, frame_gate=other) == JPEG
        assert await capture_detection_frame(1, session_factory=session, frame_gate=other) is None
        # Callers without one (OctoEverywhere, snapshots) get the buffer as before, however old.
        clock.now += 60
        assert await capture_detection_frame(1, session_factory=session) == JPEG
        assert camera_routes.live_frame_for_capture(1) == (True, JPEG)
        assert obico.one_shots == 0

        # A deleted printer's record goes with it.
        obico.svc.forget_printer(1)
        assert 1 not in obico.svc._frame_gate._used
        assert 1 not in obico.svc._frame_gate._newest
        assert obico.svc._frame_gate.skip(1) is None

    @pytest.mark.asyncio
    async def test_a_capture_failing_elsewhere_keeps_the_upstream_message(self, cam, fresh, monkeypatch):
        """A skip from an earlier poll does not explain a later failure."""
        from backend.app.services import camera as camera_service

        clock = Clock(monkeypatch)
        obico = Obico(monkeypatch, fresh, cam)
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")
        await obico.check()
        clock.now += 1.0
        await obico.check()
        assert obico.svc._frame_gate.skip(1).waiting

        camera_hold.release(1)
        await until(lambda: not camera_routes.shared_camera_busy(1))

        async def no_frame(**_kwargs):
            return None

        monkeypatch.setattr(camera_service, "capture_camera_frame_bytes", no_frame)
        await obico.check()
        assert obico.svc._frame_gate.skip(1) is None
        assert obico.svc._errors[1] == "Failed to capture snapshot for printer 1"


class HoldClock:
    """camera_hold's two clocks, moved by hand."""

    def __init__(self, monkeypatch, start=5000.0, wall=1_766_000_000.0):
        self.mono = start
        self.wall_offset = wall - start
        monkeypatch.setattr(camera_hold, "_now", lambda: self.mono)
        monkeypatch.setattr(camera_hold, "_wall", lambda: self.mono + self.wall_offset)

    def wall(self, mono=None) -> float:
        return (self.mono if mono is None else mono) + self.wall_offset


class TestSilentCamera:
    """A camera that accepts the connection and then sends nothing."""

    @pytest.fixture
    def alerts(self, monkeypatch):
        sent: list[tuple[int, str, str]] = []

        async def send(printer_id, name, detail):
            sent.append((printer_id, name, detail))

        monkeypatch.setattr(camera_hold, "_send_alert", send)
        monkeypatch.setattr(camera_hold, "_print_key", lambda _pid: "job-1")
        return sent

    @pytest.fixture
    def sleeps(self, monkeypatch):
        waits: list[float] = []
        real_sleep = asyncio.sleep

        async def sleep(seconds):
            waits.append(seconds)
            await real_sleep(0.01)

        monkeypatch.setattr(camera_hold, "_sleep", sleep)
        return waits

    @pytest.mark.asyncio
    async def test_it_is_reported_once_and_redialed_slowly(self, cam, fresh, alerts, sleeps, monkeypatch):
        fresh[1].name = "A1-056"
        clock = HoldClock(monkeypatch)
        started = clock.mono
        cam.silent = True
        camera_hold.hold({1})
        await until(lambda: len(cam.connections) == 1)

        # Four minutes of nothing: not yet.
        clock.mono += 240
        cam.drop()
        await until(lambda: len(sleeps) >= 1)
        assert camera_hold.silent_since(1) is None
        assert alerts == []
        assert sleeps[-1] < camera_hold.SILENT_RETRY_SECONDS

        # Past five: reported since the hold started, redialed every 10 minutes.
        await until(lambda: len(cam.connections) == 2)
        clock.mono += 61
        cam.drop()
        await until(lambda: len(sleeps) >= 2)
        assert camera_hold.silent_since(1) == clock.wall(started)
        assert sleeps[-1] == camera_hold.SILENT_RETRY_SECONDS
        assert len(alerts) == 1
        printer_id, name, detail = alerts[0]
        assert (printer_id, name) == (1, "A1-056")
        assert "No camera frame since" in detail and "Restarting the printer" in detail
        assert 1 in camera_hold.held_printer_ids()

        # Still silent on the next try: no second notification for this print.
        await until(lambda: len(cam.connections) == 3)
        clock.mono += 600
        cam.drop()
        await until(lambda: len(sleeps) >= 3)
        assert len(alerts) == 1
        assert sleeps[-1] == camera_hold.SILENT_RETRY_SECONDS

        # A frame ends it.
        await until(lambda: len(cam.connections) == 4)
        cam.send()
        await until(lambda: camera_hold.state(1) == "streaming")
        assert camera_hold.silent_since(1) is None
        assert 1 not in camera_hold._silent

    @pytest.mark.asyncio
    async def test_a_new_print_is_reported_again(self, cam, fresh, alerts, sleeps, monkeypatch):
        clock = HoldClock(monkeypatch)
        cam.silent = True
        for job in ("job-1", "job-1", "job-2"):
            monkeypatch.setattr(camera_hold, "_print_key", lambda _pid, job=job: job)
            camera_hold.hold({1})
            await until(lambda: len(cam.connections) >= 1 and not cam.connections[-1][1].closed)
            clock.mono += 301
            cam.drop()
            await until(lambda: 1 in camera_hold._silent)
            # The print ends (or the printer drops off): the hold lets go.
            camera_hold.hold(set())
            await until(lambda: not cam.open())
            assert camera_hold.silent_since(1) is None
        assert len(alerts) == 2

    @pytest.mark.asyncio
    async def test_a_slow_camera_is_not_silent(self, cam, alerts, sleeps, monkeypatch):
        """A frame every few minutes is slow, not stuck."""
        clock = HoldClock(monkeypatch)
        camera_hold.hold({1})
        await until(lambda: camera_hold.state(1) == "streaming")
        for _ in range(4):
            clock.mono += 290
            cam.send()
            # Past the upstream's 5 fps limit, so the frame is passed on.
            await asyncio.sleep(0.25)
        assert camera_hold.silent_since(1) is None
        assert alerts == []

    @pytest.mark.asyncio
    async def test_the_ai_check_says_since_when(self, cam, fresh, alerts, sleeps, monkeypatch):
        from backend.app.services.failure_detection_camera import camera_silent_since, format_clock

        Clock(monkeypatch)
        clock = HoldClock(monkeypatch)
        started = clock.mono
        obico = Obico(monkeypatch, fresh, cam)
        cam.silent = True
        camera_hold.hold({1})
        await until(lambda: len(cam.connections) == 1)
        clock.mono += 400
        assert camera_silent_since(1) == clock.wall(started)

        await obico.check()
        assert obico.counts() == (0, 0, 0)
        message = obico.svc._errors[1]
        assert message.startswith(f"Camera of printer 1 has sent no frame since {format_clock(clock.wall(started))}")
        assert message.endswith("restarting the printer usually brings it back")

        camera_hold.release(1)
        assert camera_silent_since(1) is None


class TestUpstreamContracts:
    def test_the_silent_camera_notification(self):
        from backend.app.services.notification_service import NotificationService

        params = list(inspect.signature(NotificationService.on_printer_error).parameters)
        assert params[:5] == ["self", "printer_id", "printer_name", "error_type", "db"]
        assert "error_detail" in params

    def test_the_live_view_uses_the_same_upstream(self):
        source = inspect.getsource(camera_routes.camera_stream)
        assert 'fanout_key = f"printer-{printer_id}"' in source
        assert "stream_generator = generate_chamber_mjpeg_stream" in source
        assert "upstream_stream_id = _new_fanout_stream_id(printer_id)" in source
        params = inspect.signature(camera_routes.generate_chamber_mjpeg_stream).parameters
        for name in ("ip_address", "access_code", "model", "fps", "stream_id", "disconnect_event", "printer_id"):
            assert name in params

    def test_captures_take_the_live_frame(self):
        from backend.app.services import failure_detection_camera

        source = inspect.getsource(failure_detection_camera.capture_detection_frame)
        assert "await wait_for_live_frame(printer_id, timeout=0)" in source

    def test_the_obico_check_uses_its_own_frame_record(self):
        from backend.app import hyyz17200
        from backend.app.services import obico_detection

        source = inspect.getsource(obico_detection.ObicoDetectionService._capture_frame)
        assert "frame_gate=self._frame_gate" in source
        assert "camera_hold.install()" in inspect.getsource(hyyz17200.register)
        assert "live_frame_for_capture(printer_id)" in inspect.getsource(camera_routes._snapshot_response)

    def test_stop_keeps_a_watched_upstream(self):
        source = inspect.getsource(camera_routes.stop_camera_stream)
        assert "if remaining_subscribers >= 1:" in source

    def test_the_broadcaster_api(self):
        assert list(inspect.signature(camera_fanout.iter_subscriber).parameters)[:2] == ["broadcaster", "queue"]
        assert list(inspect.signature(camera_fanout.get_or_create_broadcaster).parameters) == [
            "key",
            "factory",
            "printer_id",
        ]
