import threading
import numpy as np
import pytest

pyrealsense2 = pytest.importorskip("pyrealsense2")

from comcam.core.sensor import DeviceDesc, SensorState
from comcam.core.sensor.impl.realsense import RSSensor, RSSensorOptions
from comcam.stream import Stream, StreamFormat, StreamType, VideoStreamProfile


class _FakeRSProfile:
    def __init__(self, uid: int, stream_type, fmt, width: int, height: int, fps: int):
        self._uid = uid
        self._stream_type = stream_type
        self._fmt = fmt
        self._width = width
        self._height = height
        self._fps = fps

    def unique_id(self) -> int:
        return self._uid

    def stream_type(self):
        return self._stream_type

    def format(self):
        return self._fmt

    def is_video_stream_profile(self) -> bool:
        return True

    def as_video_stream_profile(self):
        return self

    def width(self) -> int:
        return self._width

    def height(self) -> int:
        return self._height

    def fps(self) -> int:
        return self._fps


class _FakeRSFrame:
    def __init__(self, profile: _FakeRSProfile, data: np.ndarray):
        self.profile = profile
        self._data = data

    def get_data(self):
        return self._data


class _FakeRSSensor:
    def __init__(self, profiles: list[_FakeRSProfile]):
        self.profiles = profiles
        self.opened_profiles = None
        self.callback = None
        self.is_open = False
        self.is_streaming = False

    def open(self, profiles):
        self.opened_profiles = list(profiles)
        self.is_open = True

    def start(self, callback):
        self.callback = callback
        self.is_streaming = True

    def stop(self):
        # Simulate librealsense firing a final in-flight callback on a separate thread
        # while stop() is blocking to verify no ABBA deadlock with RSSensor._lock.
        if self.callback and self.opened_profiles:
            cb_frame = _FakeRSFrame(
                # Fresh wrapper instance with identical unique_id (mirrors pybind11)
                _FakeRSProfile(
                    self.opened_profiles[0].unique_id(),
                    self.opened_profiles[0].stream_type(),
                    self.opened_profiles[0].format(),
                    self.opened_profiles[0].width(),
                    self.opened_profiles[0].height(),
                    self.opened_profiles[0].fps(),
                ),
                np.zeros((2, 2, 3), dtype=np.uint8),
            )
            th = threading.Thread(target=self.callback, args=(cb_frame,))
            th.start()
            th.join(timeout=2.0)
            assert not th.is_alive(), "Deadlock detected during RealSense stop() callback!"
        self.is_streaming = False

    def close(self):
        self.is_open = False


def test_realsense_supported_profiles_and_lifecycle():
    rs_rgb = _FakeRSProfile(
        uid=101,
        stream_type=pyrealsense2.stream.color,
        fmt=pyrealsense2.format.rgb8,
        width=640,
        height=480,
        fps=30,
    )
    rs_y8 = _FakeRSProfile(
        uid=102,
        stream_type=pyrealsense2.stream.infrared,
        fmt=pyrealsense2.format.y8,
        width=640,
        height=480,
        fps=30,
    )
    fake_hw = _FakeRSSensor([rs_rgb, rs_y8])
    sensor = RSSensor(
        sensor=fake_hw,
        device_desc=DeviceDesc(product_name="Intel RealSense D415 - RGB", serial_number="123"),
        options=RSSensorOptions(),
    )

    supported = sensor.supported_stream_profiles()
    expected_rgb = VideoStreamProfile(
        stream_type=StreamType.COLOR,
        format=StreamFormat.RGB8,
        width=640,
        height=480,
        fps=30,
    )
    expected_ir = VideoStreamProfile(
        stream_type=StreamType.INFRARED,
        format=StreamFormat.GRAY8,
        width=640,
        height=480,
        fps=30,
    )
    assert expected_rgb in supported
    assert expected_ir in supported

    # Configure and start (open_before=True)
    stream = Stream()
    sensor.config.use(expected_rgb, stream)
    sensor.start(open_before=True)
    assert sensor.state == SensorState.STREAMING
    assert fake_hw.is_open and fake_hw.is_streaming

    # Emit a frame using a fresh pybind-like wrapper with matching unique_id,
    # then mutate the source buffer to verify RSSensor copies frame memory safely.
    raw = np.full((4, 4, 3), 77, dtype=np.uint8)
    frame_profile_clone = _FakeRSProfile(
        uid=101,
        stream_type=pyrealsense2.stream.color,
        fmt=pyrealsense2.format.rgb8,
        width=640,
        height=480,
        fps=30,
    )
    fake_hw.callback(_FakeRSFrame(frame_profile_clone, raw))
    raw[:] = 0  # simulate librealsense recycling buffer

    received = stream.wait(1000)
    assert received is not None
    assert int(received[0, 0, 0]) == 77

    # Stop & close (verifies no stale state error and no callback deadlock)
    sensor.close(stop_before=True)
    assert sensor.state == SensorState.CLOSED
    assert not fake_hw.is_streaming and not fake_hw.is_open

    # Reconfigure with a different profile and restart cleanly
    sensor.config.clear()
    stream2 = Stream()
    sensor.config.use(expected_ir, stream2)
    sensor.start(open_before=True)
    assert sensor.state == SensorState.STREAMING
    assert len(fake_hw.opened_profiles) == 1
    assert fake_hw.opened_profiles[0].unique_id() == 102
    sensor.close(stop_before=True)
    assert sensor.state == SensorState.CLOSED
