"""
    Tests for the UpnpCoordinator port to the landscaping 1.5 coordinator model (MYT-050, D41, D42).

    The landscape is a stand-in with the real integration and operational layers.  SSDP discovery is
    replaced by a fake presence; device descriptions are served by an HTTP server on the loopback
    interface, so the real description load and extension attach paths run without the LAN.

    Needs an established application persona (testbase provides one in the repo's test tree).
"""

from typing import List

import http.server
import threading

from unittest.mock import MagicMock

import ccai.testbase as testbase

from ccai.errors.exceptions import ConfigurationError, SemanticError

from ccai.xmodules.xthreading.lockscopes import LockedScope

from ccai.landscaping.coordinatorbase import DeviceNotFoundResult
from ccai.landscaping.landscapeparameters import LandscapeActivationParams
from ccai.landscaping.layers.landscapeintegrationlayer import LandscapeIntegrationLayer
from ccai.landscaping.layers.landscapeoperationallayer import LandscapeOperationalLayer

from ccai.landscaping.coordinators.upnp.upnpcoordinator import UpnpCoordinator, normalize_udn
from ccai.landscaping.coordinators.upnp.upnpcoordinatorcoupling import UpnpCoordinatorIntegration
from ccai.landscaping.coordinators.upnp.upnpdevice import UpnpDevice, UPNP_EXTENSION_KEY

from ccai.interop.protocols.upnp.constants import UPNP_DEVICE1_NAMESPACE
from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail


DECLARED_UDN = "aaaaaaaa-1111-2222-3333-000000000001"
UNDECLARED_UDN = "bbbbbbbb-1111-2222-3333-000000000002"


def _description_xml(udn: str, friendly_name: str) -> bytes:
    xml = (
        f'<?xml version="1.0"?><root xmlns="{UPNP_DEVICE1_NAMESPACE}">'
        '<specVersion><major>1</major><minor>0</minor></specVersion>'
        '<device><deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>'
        f'<friendlyName>{friendly_name}</friendlyName><manufacturer>Acme Test Devices</manufacturer>'
        '<modelName>Widget</modelName><modelNumber>7</modelNumber>'
        f'<UDN>uuid:{udn.upper()}</UDN></device></root>'
    )
    return xml.encode("utf-8")


class _DescriptionHandler(http.server.BaseHTTPRequestHandler):

    descriptions = {
        "/declared.xml": _description_xml(DECLARED_UDN, "Declared Widget"),
        "/undeclared.xml": _description_xml(UNDECLARED_UDN, "Kitchen Widget"),
    }

    def do_GET(self):  # pylint: disable=invalid-name
        body = self.descriptions.get(self.path, None)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        return

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        return


class _LoopbackDescriptionServer:

    def __init__(self):
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DescriptionHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        return

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
        return False

    def url(self, path: str) -> str:
        return "http://127.0.0.1:{}{}".format(self._server.server_address[1], path)


class _StandInConfigurationLayer:

    def __init__(self, landscape_info: dict):
        self.landscape_info = landscape_info
        return

    def get_device_configs(self) -> List[dict]:
        return []

    def get_service_configs(self) -> List[dict]:
        return []


class _StandInLandscape:

    def __init__(self, landscape_info: dict = None):
        self.interactive_mode = False
        self.credential_manager = MagicMock()
        self.landscape_lock = threading.RLock()
        self.layer_configuration = _StandInConfigurationLayer({} if landscape_info is None else landscape_info)
        self.layer_integration = LandscapeIntegrationLayer(self)
        self.layer_operational = LandscapeOperationalLayer(self)
        return

    def begin_locked_landscape_scope(self) -> LockedScope:
        return LockedScope(self.landscape_lock)


def _build_landscape(allow_unknown_devices: bool, landscape_info: dict = None) -> _StandInLandscape:
    lscape = _StandInLandscape(landscape_info)
    lscape.layer_integration.initialize_landscape(LandscapeActivationParams(allow_unknown_devices=allow_unknown_devices))
    lscape.layer_operational._initialize_operational_pools()  # pylint: disable=protected-access
    return lscape


def _detail(udn: str, location: str, ip: str = "127.0.0.1") -> UpnpDeviceDetail:
    evidence = DeviceEvidence(usn="uuid:{}::upnp:rootdevice".format(udn.upper()), status="ssdp:alive",
                              server="Test/1.0 UPnP/1.0 Test/1.0", location=location, ip=ip, other={}, presence=None)
    return UpnpDeviceDetail(None, evidence)


def _fake_presence(devices_found: dict) -> MagicMock:
    presence = MagicMock()
    presence.is_running = True
    window = MagicMock()
    window.devices_found = devices_found
    window.wait.return_value = True
    presence.discover_devices.return_value = window
    # Work queued for the dispatch pool runs inline
    presence.dispatch_work.side_effect = lambda func, args: func(*args)
    return presence


def _declare(coord: UpnpCoordinator, lscape, **decl):
    device_info = {"deviceType": "network/upnp", "name": "declared"}
    device_info.update(decl)
    return coord.create_landscape_device(lscape, device_info)


def test_normalize_udn_forms():
    testbase.assert_equal(normalize_udn("uuid:ABC-1::upnp:rootdevice"), "abc-1")
    testbase.assert_equal(normalize_udn(" uuid:abc-1 "), "abc-1")
    testbase.assert_equal(normalize_udn("ABC-1"), "abc-1")
    return


def test_create_landscape_device_is_bookkeeping_keyed_by_udn():
    lscape = _StandInLandscape()
    presence = _fake_presence({})
    coord = UpnpCoordinator(lscape, presence=presence)

    fid, device = _declare(coord, lscape, USN="uuid:{}".format(DECLARED_UDN.upper()))

    testbase.assert_equal(isinstance(device, UpnpDevice), True)
    testbase.assert_equal(fid.identity, DECLARED_UDN)
    testbase.assert_equal(coord.expected_devices, [DECLARED_UDN])
    testbase.assert_equal(coord.lookup_device_by_key(DECLARED_UDN) is device, True)
    testbase.assert_equal(presence.start.called or presence.discover_devices.called, False)
    testbase.assert_equal(device.ipaddr, None)

    raised = None
    try:
        device.upnp  # pylint: disable=pointless-statement
    except SemanticError as xcpt:
        raised = xcpt
    testbase.assert_equal(raised is not None, True, "UpnpDevice.upnp without an extension must raise SemanticError")
    return


def test_create_landscape_device_rejects_duplicate_and_conflicting_declarations():
    lscape = _StandInLandscape()
    coord = UpnpCoordinator(lscape, presence=_fake_presence({}))

    _declare(coord, lscape, USN="uuid:{}".format(DECLARED_UDN))

    dup_error = None
    try:
        _declare(coord, lscape, hint=DECLARED_UDN.upper())
    except ConfigurationError as xcpt:
        dup_error = xcpt
    testbase.assert_equal(dup_error is not None, True, "a second declaration of the same UDN must raise ConfigurationError")

    conflict_error = None
    try:
        _declare(coord, lscape, USN="uuid:{}".format(UNDECLARED_UDN), hint="something-else")
    except ConfigurationError as xcpt:
        conflict_error = xcpt
    testbase.assert_equal(conflict_error is not None, True, "a USN and hint naming different devices must raise ConfigurationError")

    errors, _ = UpnpCoordinatorIntegration.validate_item_configuration({"deviceType": "network/upnp", "name": "x"})
    testbase.assert_equal(len(errors), 1)
    errors, _ = UpnpCoordinatorIntegration.validate_item_configuration({"deviceType": "network/upnp", "hint": DECLARED_UDN})
    testbase.assert_equal(errors, [])
    return


def test_establish_connectivity_attaches_found_device_and_reports_missing():
    missing_udn = "cccccccc-1111-2222-3333-000000000003"

    with _LoopbackDescriptionServer() as server:
        location = server.url("/declared.xml")
        lscape = _build_landscape(allow_unknown_devices=False)
        presence = _fake_presence({"uuid:{}::upnp:rootdevice".format(DECLARED_UDN.upper()): _detail(DECLARED_UDN, location)})
        coord = UpnpCoordinator(lscape, presence=presence)

        _, declared = _declare(coord, lscape, USN="uuid:{}".format(DECLARED_UDN))
        _declare(coord, lscape, hint=missing_udn)

        params = LandscapeActivationParams()
        coord.activate(params)
        testbase.assert_equal(presence.discover_devices.called, False, "activate must not go on the network")

        results = coord.establish_connectivity(params)

    not_found = [r for r in results if isinstance(r, DeviceNotFoundResult)]
    found = [r for r in results if not isinstance(r, DeviceNotFoundResult)]

    testbase.assert_equal([r.host for r in not_found], [missing_udn])
    testbase.assert_equal(found, [(DECLARED_UDN, "127.0.0.1", True, None, None, None)])
    testbase.assert_equal(coord.missing_devices, [missing_udn])
    testbase.assert_equal(coord.matched_devices, [DECLARED_UDN])

    ext = declared.upnp
    testbase.assert_equal(declared.extensions[UPNP_EXTENSION_KEY] is ext, True)
    testbase.assert_equal(UPNP_EXTENSION_KEY, "network/upnp")
    testbase.assert_equal(declared.ipaddr, "127.0.0.1")
    testbase.assert_equal(coord.lookup_device_by_upnp_hint(DECLARED_UDN.upper()) is ext, True)
    testbase.assert_equal(coord.lookup_device_by_upnp_usn("uuid:{}::upnp:rootdevice".format(DECLARED_UDN)) is ext, True)

    # Discovery is limited to the declared devices when unknown devices are not allowed
    limit_to = presence.discover_devices.call_args.kwargs["limit_to"]
    testbase.assert_equal(sorted(h.get_hint() for h in limit_to), sorted([DECLARED_UDN, missing_udn]))
    return


def test_establish_connectivity_reports_found_device_that_fails_as_failure():
    lscape = _build_landscape(allow_unknown_devices=False)
    # Nothing listens at this loopback location, so the description cannot be loaded
    presence = _fake_presence({"uuid:{}::upnp:rootdevice".format(DECLARED_UDN): _detail(DECLARED_UDN, "http://127.0.0.1:9/declared.xml")})
    coord = UpnpCoordinator(lscape, presence=presence)
    _declare(coord, lscape, USN=DECLARED_UDN)

    results = coord.establish_connectivity(LandscapeActivationParams())

    testbase.assert_equal(len(results), 1)
    host, ipaddr, status, _, _, exc = results[0]
    testbase.assert_equal(isinstance(results[0], DeviceNotFoundResult), False)
    testbase.assert_equal((host, ipaddr, status), (DECLARED_UDN, "127.0.0.1", None))
    testbase.assert_equal(isinstance(exc, RuntimeError), True)
    testbase.assert_equal(coord.missing_devices, [])
    return


def test_discovery_mode_registers_undeclared_devices():
    with _LoopbackDescriptionServer() as server:
        lscape = _build_landscape(allow_unknown_devices=True)
        presence = _fake_presence({"uuid:{}::upnp:rootdevice".format(UNDECLARED_UDN): _detail(UNDECLARED_UDN, server.url("/undeclared.xml"))})
        coord = UpnpCoordinator(lscape, presence=presence)

        results = coord.establish_connectivity(LandscapeActivationParams(allow_unknown_devices=True))

    testbase.assert_equal(results, [])
    testbase.assert_equal(presence.discover_devices.call_args.kwargs["limit_to"], None)

    devices = lscape.layer_integration.get_devices()
    testbase.assert_equal(len(devices), 1)
    device = devices[0]
    testbase.assert_equal(isinstance(device, UpnpDevice), True)
    testbase.assert_equal(device.name, "Kitchen Widget")
    testbase.assert_equal(device.identity, UNDECLARED_UDN)
    testbase.assert_equal(device.upnp.available, True)
    testbase.assert_equal(UNDECLARED_UDN in lscape.layer_operational.available_devices, True)
    return


def test_discovery_mode_skips_devices_declared_with_skip():
    landscape_info = {"apod": {"devices": [{"deviceType": "network/upnp", "USN": "uuid:" + UNDECLARED_UDN, "skip": True}]}}
    with _LoopbackDescriptionServer() as server:
        lscape = _build_landscape(allow_unknown_devices=True, landscape_info=landscape_info)
        presence = _fake_presence({"uuid:{}::upnp:rootdevice".format(UNDECLARED_UDN): _detail(UNDECLARED_UDN, server.url("/undeclared.xml"))})
        coord = UpnpCoordinator(lscape, presence=presence)
        coord.establish_connectivity(LandscapeActivationParams(allow_unknown_devices=True))

    testbase.assert_equal(lscape.layer_integration.get_devices(), [])
    return


def test_alive_notification_registers_new_device_and_byebye_keeps_it():
    with _LoopbackDescriptionServer() as server:
        lscape = _build_landscape(allow_unknown_devices=True)
        presence = _fake_presence({})
        coord = UpnpCoordinator(lscape, presence=presence)
        coord.establish_connectivity(LandscapeActivationParams(allow_unknown_devices=True))

        testbase.assert_equal(lscape.layer_integration.get_devices(), [])

        usn = "uuid:{}::upnp:rootdevice".format(UNDECLARED_UDN)
        alive_info = {"LOCATION": server.url("/undeclared.xml"), "SERVER": "Test/1.0"}

        # A notification whose LOCATION is on another host than the sender is ignored
        coord._handle_root_device_notification("lo", "127.0.0.2", usn, "upnp:rootdevice", "ssdp:alive", alive_info)  # pylint: disable=protected-access
        testbase.assert_equal(lscape.layer_integration.get_devices(), [])

        coord._handle_root_device_notification("lo", "127.0.0.1", usn, "upnp:rootdevice", "ssdp:alive", alive_info)  # pylint: disable=protected-access

    devices = lscape.layer_integration.get_devices()
    testbase.assert_equal(len(devices), 1)
    device = devices[0]
    testbase.assert_equal(device.name, "Kitchen Widget")

    # A byebye from another address than the device's is ignored
    coord._handle_root_device_notification("lo", "127.0.0.2", usn, "upnp:rootdevice", "ssdp:byebye", {})  # pylint: disable=protected-access
    testbase.assert_equal(device.upnp.available, True)

    # A byebye marks the device unavailable; it stays in the landscape
    coord._handle_root_device_notification("lo", "127.0.0.1", usn, "upnp:rootdevice", "ssdp:byebye", {})  # pylint: disable=protected-access
    testbase.assert_equal(device.upnp.available, False)
    testbase.assert_equal(lscape.layer_integration.get_devices(), [device])
    return


def test_alive_notification_without_allow_unknown_devices_does_not_register():
    with _LoopbackDescriptionServer() as server:
        lscape = _build_landscape(allow_unknown_devices=False)
        coord = UpnpCoordinator(lscape, presence=_fake_presence({}))
        coord.establish_connectivity(LandscapeActivationParams())

        usn = "uuid:{}::upnp:rootdevice".format(UNDECLARED_UDN)
        coord._handle_root_device_notification("lo", "127.0.0.1", usn, "upnp:rootdevice", "ssdp:alive",  # pylint: disable=protected-access
                                               {"LOCATION": server.url("/undeclared.xml")})

    testbase.assert_equal(lscape.layer_integration.get_devices(), [])
    return


def test_coupling_discovers_unknown_devices_and_registers_at_framework_attach():
    testbase.assert_equal(UpnpCoordinatorIntegration.discovers_unknown_devices, True)

    landscape = MagicMock()
    previous_landscape = UpnpCoordinatorIntegration.landscape
    try:
        UpnpCoordinatorIntegration.attach_to_framework(landscape=landscape)
    finally:
        UpnpCoordinatorIntegration.landscape = previous_landscape
    landscape.layer_integration.register_integration_dependency.assert_called_once_with(UpnpCoordinatorIntegration)
    testbase.assert_equal(UpnpCoordinatorIntegration.get_integration_key(), "apod:devices:deviceType:network/upnp")
    return
