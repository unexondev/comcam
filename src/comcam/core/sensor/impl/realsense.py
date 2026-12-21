from dataclasses import dataclass, replace

from comcam.core.sensor.sensor import *
from comcam.core.sensor.exceptions import *

# Realsense implementations
from comcam.util.formatter.impl.realsense import RSFormatter
from comcam.stream.profile.lifter.impl.realsense import RSProfileLifter

# Realsense API
from pyrealsense2 import sensor as rs2_sensor
from pyrealsense2 import frame as rs2_frame
from pyrealsense2 import option as rs2_option
from pyrealsense2 import camera_info as rs2_camera_info
from pyrealsense2 import stream_profile as rs2_stream_profile

# util packages
import numpy


@dataclass
class RSSensorOptions(SensorOptions):
    # define thresholds
    max_asic_temperature : float = 40.0
    """
    Maximum ASIC temperature value allowed for depth sensors.
    If this value is exceeded, related sensor will be suspended.
    """
    max_projector_temperature : float = 40.0
    """
    Maximum projector temperature value allowed for depth sensors.
    If this value is exceeded, related sensor will be suspended.
    """


class RSSensor(Sensor):

    def __init__(self,
                 sensor : rs2_sensor,
                 device_desc : DeviceDesc,
                 options : RSSensorOptions,
                 config : SensorConfig | None = None
                 ):

        # initialize Sensor base class
        super().__init__(
            device_desc=device_desc,
            options=options,
            config=config
        )

        # store the pyrealsense2 sensor instance
        self._sensor = sensor

        # create profile maps
        self._profile_map : dict[rs2_stream_profile, StreamProfile] = {}
        self._rs_profiles : list[rs2_stream_profile] = []
        # Lock-free snapshot read by librealsense USB callback thread to avoid
        # ABBA deadlock with `self._sensor.stop()` (which waits for callbacks).
        self._active_streams : dict[int, tuple[StreamProfile, object]] = {}


    def __hash__(self):

        return hash((self.device))


    def __eq__(self, other):

        if not isinstance(other, RSSensor):
            return NotImplemented

        return (self.device == other.device) # TODO


    def supported_stream_profiles(self):

        stream_profiles = set()

        for rs_profile_supported in self._sensor.profiles:

            converters = None
            try:
                converters = RSFormatter.get_converters(rs_profile_supported.format())
            except RuntimeError:
                continue

            profile_supported = None
            try:
                profile_supported = RSProfileLifter.lift(rs_profile_supported)
            except NotImplementedError:
                continue

            for fmt, converter in converters:
                stream_profiles.add(replace(profile_supported, format=fmt))

        return stream_profiles


    def open(self):

        with self._lock:
            self._open()


    def close(self, stop_before : bool = True):

        with self._lock:
            self._close(
                stop_before=stop_before
                )


    def start(self, open_before : bool = True):

        with self._lock:
            self._start(
                open_before=open_before
                )


    def stop(self):

        with self._lock:
            self._stop()


    def is_healthy(self):

        ss = self._sensor
        opts = self.opts

        with self._lock:

            if self._state != SensorState.STREAMING:
                # for Realsense API, sensor must be
                # streaming to check its health, if not;
                # just return `True`.
                return True

            # TODO: do we need another abstraction here?
            # suggestion: RSDepthSensor maybe?
            if ss.is_depth_sensor():
                """
                - Asic temperature
                - Projector temperature
                """
                opts_sensor = ss.get_supported_options()
                if rs2_option.asic_temperature in opts_sensor:

                    asic_temp = ss.get_option(rs2_option.asic_temperature)

                    if asic_temp > opts.max_asic_temperature:
                        return False

                if rs2_option.projector_temperature in opts_sensor:

                    projector_temp = ss.get_option(rs2_option.projector_temperature)

                    if projector_temp > opts.max_projector_temperature:
                        return False

            return True


    def _open(self):

        # check if sensor is configured
        self._sanity_check_open()

        # check if sensor is operational
        self._sanity_check_operational()

        # check if already open
        if self._state != SensorState.CLOSED:
            raise SensorStateError(
                "Sensor cannot be opened in its current state: %r" % self._state
                )

        # prepare to open
        self._prepare_open()

        # get realsense stream profiles
        profiles_rs = list(self._rs_profiles)
        if not profiles_rs:
            # fake (empty) stream can occur,
            # we don't want that
            raise SensorUnconfiguredError(
                "No stream profiles are passed, please configure sensor properly."
                )

        # open the sensor
        try:
            self._sensor.open(profiles=profiles_rs)
            super().open()

        except RuntimeError as err:
            self._fail()
            raise SensorOpenError(
                "Failed to open RealSense sensor."
                ) from err


    def _close(self, stop_before):

        # check if sensor is operational
        self._sanity_check_operational()

        if stop_before and self._state == SensorState.STREAMING:
            # stop the sensor first
            self._stop()

        if self._state != SensorState.OPENED:
            raise SensorStateError(
                "Sensor cannot be closed in its current state: %r" % self._state
                )

        # close the sensor now
        try:
            self._sensor.close()
            self._profile_map.clear()
            self._rs_profiles.clear()
            self._active_streams = {}
            super().close()

        except RuntimeError as err:
            self._fail()
            raise SensorCloseError(
                "Failed to close RealSense sensor."
                ) from err


    def _start(self, open_before):

        # check if sensor is operational
        self._sanity_check_operational()

        if open_before and self._state == SensorState.CLOSED:
            # open the sensor first
            self._open()

        if self._state != SensorState.OPENED:
            raise SensorStateError(
                "Sensor cannot be started in its current state: %r" % self._state
                )

        # start the sensor now
        try:
            self._sensor.start(
                callback=self._produce_stream_data
                )
            super().start()

        except RuntimeError as err:
            self._fail()
            raise SensorStartError(
                "Failed to start RealSense sensor."
                ) from err


    def _stop(self):

        # check if sensor is operational
        self._sanity_check_operational()

        # check if streaming
        if self._state != SensorState.STREAMING:
            raise SensorStateError(
                "Sensor cannot be stopped in its current state: %r" % self._state
                )

        # stop the sensor
        try:
            self._sensor.stop()
            super().stop()

        except RuntimeError as err:
            self._fail()
            raise SensorStopError(
                "Failed to stop RealSense sensor."
                ) from err


    def _prepare_open(self):

        self._profile_map.clear()
        self._rs_profiles.clear()
        active_streams : dict[int, tuple[StreamProfile, object]] = {}

        profile_pairs_supported = self._supported_stream_profiles_pair()

        for profile_requested in self._conf.profiles_iter():

            for rs_profile_supported, profile_supported in profile_pairs_supported:

                if profile_requested == profile_supported:

                    self._profile_map[rs_profile_supported] = profile_requested
                    self._rs_profiles.append(rs_profile_supported)
                    stream = self._conf.get_stream(profile_requested)
                    active_streams[rs_profile_supported.unique_id()] = (
                        profile_requested,
                        stream,
                    )

                    break

            else:
                raise SPNotSupportedError(
                    "Stream profile %r not supported by sensor." % profile_requested
                    )

        self._active_streams = active_streams


    def _produce_stream_data(self, frame : rs2_frame):

        # Read lock-free snapshot so librealsense's callback thread never deadlocks
        # against `_stop()` holding `self._lock` while waiting for `_sensor.stop()`.
        entry = self._active_streams.get(frame.profile.unique_id())
        if entry is None:
            return

        stream_profile, stream = entry
        data = frame.get_data()

        # Copy native frame buffer before returning so librealsense cannot reuse
        # the underlying memory while downstream consumers encode or process it.
        arr = numpy.asanyarray(data).copy()

        stream.put(
            RSFormatter.convert_to(
                arr,
                frame.profile.format(),
                stream_profile.format
                )
            )


    def _supported_stream_profiles_pair(self) -> list[tuple[rs2_stream_profile, StreamProfile]]:

        stream_profiles_pair = []

        for rs_profile_supported in self._sensor.profiles:

            converters = None
            try:
                converters = RSFormatter.get_converters(rs_profile_supported.format())
            except RuntimeError:
                continue

            profile_supported = None
            try:
                profile_supported = RSProfileLifter.lift(rs_profile_supported)
            except NotImplementedError:
                continue

            for fmt, converter in converters:
                stream_profiles_pair.append((rs_profile_supported, replace(profile_supported, format=fmt)))

        return stream_profiles_pair
