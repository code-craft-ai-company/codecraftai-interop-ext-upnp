"""
    Reproductions for the Mythos findings on UpnpRootDevice eventing and properties
    (MYT-043, MYT-044, MYT-045, MYT-271, MYT-364, MYT-365, MYT-559, MYT-560, MYT-743).
    Every test FAILS on the current code and passes once the defect is fixed.

    Devices are built the way the repo's own test_upnprootdevice.py builds them.  MYT-045 uses a
    real UpnpPresence (not started) and patches requests.request, so nothing goes on the wire;
    the "remote" device is 127.0.0.2, which routes over lo whose address is 127.0.0.1.
"""

import threading
import weakref

from datetime import datetime, timedelta
from urllib.parse import urlparse
from unittest.mock import patch

import ccai.testbase as testbase

from ccai.interop.protocols.upnp import upnppresence
from ccai.interop.protocols.upnp.constants import MSearchRouteKeys
from ccai.interop.protocols.upnp.model.description.basic1devicedesc import Basic1DeviceDesc
from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
from ccai.interop.protocols.upnp.model.description.specversion import SpecVersion
from ccai.interop.protocols.upnp.model.devices.upnprootdevice import UpnpRootDevice
from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail
from ccai.interop.protocols.upnp.upnppresence import UpnpPresence


class DummyService:
    SERVICE_EVENT_VARIABLES = {"evt": object()}
    SERVICE_TYPE = "urn:schemas-upnp-org:service:AVTransport:1"

    def __init__(self):
        self.eventSubURL = "/event"
        self._subscription_id = None
        self._subscription_expiration = None
        self.event_updates = []

    def get_extension_key(self):
        return "avt"

    def _update_subscription_details(self, sid, expires):
        self._subscription_id = sid
        self._subscription_expiration = expires

    def _update_event_variables(self, sender_ip, usn_dev, nodes):
        self.event_updates.append(sender_ip)

    def invalidate_subscription(self):
        self._subscription_id = None

    def renew_subscription(self):
        raise ConnectionError("device briefly unreachable")

    @property
    def subscription_id(self):
        return self._subscription_id


class RecordingPresence:
    """ Follows UpnpPresence.service_subscribe's contract: renew=True needs a sid. """

    def __init__(self):
        self.subscribes = []
        self.unsubscribes = []
        self._n = 0

    def service_subscribe(self, host_ip, subscribe_url, subscribe_timeout_secs, callback, custom_headers=None, sid=None, renew=False):
        self.subscribes.append({"host_ip": host_ip, "sid": sid, "renew": renew})
        if renew and sid is None:
            raise ValueError("A 'sid' must be provided when renewing a subscription.")
        self._n += 1
        return sid or "uuid:sub-%d" % self._n, datetime.now() + timedelta(seconds=1800)

    def service_unsubscribe(self, host_ip, subscribe_url, subscription_id, custom_headers=None):
        self.unsubscribes.append(subscription_id)

    def discard_subscription_callback(self, sid):
        return


def _build_root_device(presence, service, device_ip="127.0.0.1") -> UpnpRootDevice:
    device = object.__new__(UpnpRootDevice)
    device._device_lock = threading.RLock()
    device._subscriptions = {}
    device._sid_to_service_lookup = {}
    device._services = {service.get_extension_key(): service}
    device._embedded_devices = {}
    device._primary_route = {MSearchRouteKeys.IP: device_ip}
    device._ip_address = device_ip
    device._presence_ref = weakref.ref(presence)
    device._coordinator_ref = None
    device._basedevice_ref = None
    device._urlBase = "http://%s:8091/" % device_ip
    device._available = True
    device._auto_subscribe = True
    device._subscription_scheduler_thread = None
    device._subscription_scheduler_stop = threading.Event()
    device._services_to_resubscribe = []
    device._last_event_seq = {}
    device._device_evidence = DeviceEvidence(usn="uuid:dev-1::upnp:rootdevice", status="alive", server="s",
                                             location=device._urlBase + "desc.xml", ip=device_ip, other={},
                                             presence=presence)
    return device


def test_myt043_subscribe_after_unsubscribe():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service)

    sid, _ = device.events_subscribe(service)
    device.events_unsubscribe(service, subscription_id=sid)
    try:
        device.events_subscribe(service)
    except RuntimeError as xcpt:
        raise AssertionError("re-subscribe after unsubscribe raised %r" % xcpt) from None
    return


def test_myt044_first_subscription_from_renew_path_is_initial_subscribe():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service)

    # UpnpServiceProxy.renew_subscription (the auto-subscribe path) always asks for renew=True.
    try:
        device.events_subscribe(service, renew=True)
    except ValueError as xcpt:
        raise AssertionError("first subscription via renew path raised %r" % xcpt) from None
    testbase.assert_equal(presence.subscribes[0]["renew"], False)
    return


class _Resp:
    status_code = 200
    headers = {"SID": "uuid:sub-remote", "TIMEOUT": "Second-1800"}
    content = b""


def test_myt045_subscribe_to_device_on_another_address_finds_callback_interface():
    presence = UpnpPresence(presence_interfaces=[])
    # The loopback interface is named differently on each platform ('lo' on Linux, 'lo0' on macOS,
    # a GUID on Windows): use the interface the routing table picks for 127.0.0.2, which is not an
    # address of any interface, so the old get_interface_for_ip(device_ip) lookup found nothing.
    ifname = presence._find_callback_interface("127.0.0.2", urlparse("http://127.0.0.2:8091/"))  # pylint: disable=protected-access
    testbase.assert_true(ifname is not None, "no local interface routes to 127.0.0.2")
    presence._callback_address_from_iface[ifname] = ("127.0.0.1", 50505)  # pylint: disable=protected-access
    service = DummyService()
    device = _build_root_device(presence, service, device_ip="127.0.0.2")

    with patch.object(upnppresence.requests, "request", return_value=_Resp()) as req:
        try:
            device.events_subscribe(service)
        except RuntimeError as xcpt:
            raise AssertionError("subscribe to a device at 127.0.0.2 (routed via lo) raised %r" % xcpt) from None
    testbase.assert_equal(req.called, True)
    return


def test_myt271_event_from_other_host_is_ignored():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service, device_ip="192.0.2.5")
    device._sid_to_service_lookup["uuid:sub-1"] = service  # pylint: disable=protected-access

    body = (b'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
            b'<e:property><TransportState>PLAYING</TransportState></e:property></e:propertyset>')
    device.process_subscription_callback("192.0.2.99", "uuid:sub-1", {"SID": "uuid:sub-1"}, body)

    testbase.assert_equal(service.event_updates, [], "a NOTIFY from 192.0.2.99 updated a device at 192.0.2.5")
    return


def test_myt271_replayed_or_out_of_order_event_seq_is_ignored():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service, device_ip="192.0.2.5")
    device._sid_to_service_lookup["uuid:sub-1"] = service  # pylint: disable=protected-access

    body = (b'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
            b'<e:property><TransportState>PLAYING</TransportState></e:property></e:propertyset>')
    for seq in ("0", "1", "1", "0", "2"):
        device.process_subscription_callback("192.0.2.5", "uuid:sub-1", {"SID": "uuid:sub-1", "SEQ": seq}, body)

    testbase.assert_equal(len(service.event_updates), 3, "replayed or out-of-order SEQ events were applied")
    return


def test_myt364_services_and_embedded_devices_return_objects():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service)
    embedded = object()
    device._embedded_devices = {"urn:schemas-upnp-org:device:MediaServer:1": embedded}  # pylint: disable=protected-access

    testbase.assert_equal(device.services, [service])
    testbase.assert_equal(device.embedded_devices, [embedded])
    return


def test_myt365_unsubscribe_sends_unsubscribe_for_events_subscribe_sid():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service)

    sid, _ = device.events_subscribe(service)
    device.events_unsubscribe(service)

    testbase.assert_equal(presence.unsubscribes, [sid], "no UNSUBSCRIBE sent for the SID events_subscribe created")
    testbase.assert_equal(sid in device._sid_to_service_lookup, False)  # pylint: disable=protected-access
    return


def test_myt559_failed_renewal_keeps_subscription_for_retry():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service)
    soon = datetime.now() + timedelta(seconds=5)
    device._subscriptions[service.SERVICE_TYPE] = ("uuid:sub-1", soon)  # pylint: disable=protected-access
    device._sid_to_service_lookup["uuid:sub-1"] = service  # pylint: disable=protected-access

    def failing_subscribe(*args, **kwargs):
        raise ConnectionError("device briefly unreachable")

    presence.service_subscribe = failing_subscribe
    try:
        device.events_subscribe(service, renew=True)
    except ConnectionError:
        pass

    testbase.assert_equal(service.SERVICE_TYPE in device._subscriptions, True,  # pylint: disable=protected-access
                          "a single failed renewal removed the subscription record, the scheduler never retries")
    return


def test_myt560_alive_after_byebye_restores_eventing():
    presence = RecordingPresence()
    service = DummyService()
    device = _build_root_device(presence, service)
    device.events_subscribe(service)

    with patch.object(UpnpRootDevice, "_start_subscription_scheduler", lambda self: None), \
         patch.object(UpnpRootDevice, "_stop_subscription_scheduler", lambda self: None):
        device.mark_byebye()
        device.mark_alive()

    testbase.assert_equal(len(device._subscriptions) > 0, True,  # pylint: disable=protected-access
                          "auto-subscribed device stays without subscriptions after byebye + alive")
    return


def test_myt743_ext_and_extra_properties():
    desc = Basic1DeviceDesc(specVersion=SpecVersion(major=1, minor=0),
                            deviceType="urn:schemas-upnp-org:device:MediaRenderer:1", friendlyName="Den",
                            manufacturer="BOSE", modelName="SoundTouch 10", UDN="uuid:dev-1")
    presence = UpnpPresence(presence_interfaces=[])
    evidence = DeviceEvidence(usn="uuid:dev-1::upnp:rootdevice", status="alive", server="s",
                              location="http://192.0.2.5:8091/desc.xml", ip="192.0.2.5",
                              other={"EXT": "", "X-VENDOR": "1"}, presence=presence)
    device = UpnpRootDevice(UpnpDeviceDetail(desc, evidence), presence)
    try:
        ext = device.ext
        extra = device.extra
    except AttributeError as xcpt:
        raise AssertionError("ext/extra raised %r" % xcpt) from None
    testbase.assert_equal(ext, "")
    testbase.assert_equal(isinstance(extra, dict), True)
    return
