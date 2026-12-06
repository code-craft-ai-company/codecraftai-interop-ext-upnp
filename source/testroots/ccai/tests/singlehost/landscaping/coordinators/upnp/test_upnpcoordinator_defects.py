"""
    Reproductions for the Mythos findings on UpnpCoordinator (MYT-048, MYT-049, MYT-050,
    MYT-368, MYT-745, MYT-746).  Every test FAILS on the current code.

    D38: the coordinator is to be ported to the landscaping 1.4 coordinator model (the landscape
    drives it through create_landscape_device(landscape, device_info), as SshCoordinator does);
    nothing is added to Landscape.  The MYT-050 tests therefore check the coordinator contract and
    that no private Landscape attribute is used, not a particular port.  The MYT-746 test drove
    startup_scan; the port (D42) finds devices in establish_connectivity and reports a missing
    declared device as a DeviceNotFoundResult, so the call is adapted and the assertion kept.

    Needs an established application persona (testbase provides one in the repo's test tree).
"""

import inspect
import logging
import os
import re
import threading

from unittest.mock import MagicMock, patch

import ccai.testbase as testbase

from ccai.landscaping.coordinatorbase import CoordinatorBase, DeviceNotFoundResult
from ccai.landscaping.landscapeparameters import LandscapeActivationParams
from ccai.landscaping.landscape import Landscape

from ccai.landscaping.coordinators.upnp import upnpcoordinator
from ccai.landscaping.coordinators.upnp.upnpcoordinator import UpnpCoordinator


MODULE = "ccai.landscaping.coordinators.upnp.upnpcoordinator"


def _landscape_stub():
    lscape = MagicMock(spec=Landscape)
    lscape.interactive_mode = False
    return lscape


def test_myt048_coordinator_can_be_constructed():
    with patch(MODULE + ".UpnpPresence"), patch(MODULE + ".UpnpDeviceFactory"):
        try:
            UpnpCoordinator(_landscape_stub())
        except AttributeError as xcpt:
            raise AssertionError("UpnpCoordinator(lscape) raised %r" % xcpt) from None
    return


class _ContextPathsWithRuntimeHome:
    RUNTIME_HOME_DIRECTORY = "/environment/presence/home"
    UPNP_EXCLUDE_INTERFACES = "/configuration/runtime/networking/protocols/upnp/exclude_interfaces"


def _coordinator_past_myt048():
    with patch(MODULE + ".ContextPaths", _ContextPathsWithRuntimeHome), \
         patch(MODULE + ".UpnpPresence"), patch(MODULE + ".UpnpDeviceFactory"):
        return UpnpCoordinator(_landscape_stub())


def test_myt049_constructor_creates_instance_state():
    coord = _coordinator_past_myt048()
    missing = [name for name in ("_presence", "_factory", "_running", "_cl_watched_devices",
                                 "_cl_registered_root_device_notifications", "logger")
               if not hasattr(coord, name)]
    testbase.assert_equal(missing, [], "constructed coordinator lacks state created only by _initialize()")
    return


def test_myt050_implements_landscape_coordinator_contract():
    # LandscapeIntegrationLayer._initialize_landscape_devices calls coordinator.create_landscape_device(lscape, info);
    # LandscapeOperationalLayer.activate_coordinators calls coordinator.activate(params).
    not_overridden = [name for name in ("create_landscape_device", "activate")
                      if getattr(UpnpCoordinator, name, None) is getattr(CoordinatorBase, name, None)]
    testbase.assert_equal(not_overridden, [], "UpnpCoordinator does not implement the landscaping coordinator contract")
    return


def test_myt050_uses_no_landscape_attribute_that_does_not_exist():
    source = inspect.getsource(upnpcoordinator)
    used = set(re.findall(r"\blscape\.(_[A-Za-z_]\w*)", source))
    missing = sorted(name for name in used if not hasattr(Landscape, name))
    testbase.assert_equal(missing, [], "UpnpCoordinator calls Landscape members that do not exist")
    return


def test_myt368_split_usn_keeps_leading_d_of_uuid():
    usn_dev, usn_cls = UpnpCoordinator._split_usn(None, "uuid:d3adbeef-1111-2222-3333-444455556666::upnp:rootdevice")  # pylint: disable=protected-access
    testbase.assert_equal(usn_dev, "d3adbeef-1111-2222-3333-444455556666")
    testbase.assert_equal(usn_cls, "upnp:rootdevice")
    return


class _ChildWithoutMac:
    """ Like UpnpRootDevice / UpnpProtocolExtension: no MACAddress attribute. """
    basedevice = None
    USN = "uuid:dev-1::upnp:rootdevice"


def test_myt745_lookup_by_mac_with_children():
    coord = object.__new__(UpnpCoordinator)
    coord._coord_lock = threading.RLock()  # pylint: disable=protected-access
    coord._cl_children = {"http://192.0.2.5:8091/desc.xml": _ChildWithoutMac()}  # pylint: disable=protected-access
    # MYT-745 (D41/D42): the MAC is resolved through this host's ARP table, never a device attribute
    arp_table = [{"IPAddress": "192.0.2.5", "HWType": "eth0", "MACAddress": "00:0c:8a:00:00:01"}]
    try:
        with patch(MODULE + ".get_arp_table", return_value=arp_table):
            found = coord.lookup_device_by_mac("00:0c:8a:00:00:01")
    except AttributeError as xcpt:
        raise AssertionError("lookup_device_by_mac raised %r" % xcpt) from None
    testbase.assert_equal(found, None)
    return


def test_myt745_lookup_by_mac_finds_device_at_discovered_ip():
    lscape = _landscape_stub()
    with patch(MODULE + ".UpnpDeviceFactory"):
        coord = UpnpCoordinator(lscape, presence=MagicMock())
    _, device = coord.create_landscape_device(lscape, {"deviceType": "network/upnp", "name": "den", "USN": "uuid:dev-1"})
    device.update_discovered_ipaddr("192.0.2.5")
    arp_table = [{"IPAddress": "192.0.2.9", "HWType": "eth0", "MACAddress": "00:0c:8a:00:00:09"},
                 {"IPAddress": "192.0.2.5", "HWType": "eth0", "MACAddress": "00:0C:8A:00:00:01"}]
    with patch(MODULE + ".get_arp_table", return_value=arp_table):
        found = coord.lookup_device_by_mac("00-0c-8a-00-00-01")
        not_found = coord.lookup_device_by_mac("00:0c:8a:00:00:02")
    testbase.assert_equal(found is device, True)
    testbase.assert_equal(not_found, None)
    return


def test_myt746_missing_device_message_names_the_hint():
    # D42: the port reports a declared device that is not found from establish_connectivity as a
    # DeviceNotFoundResult (the landscape raises the ConfigurationError) and lists it in missing_devices.
    lscape = _landscape_stub()
    window = MagicMock()
    window.devices_found = {}
    presence = MagicMock()
    presence.is_running = True
    presence.discover_devices.return_value = window
    with patch(MODULE + ".UpnpDeviceFactory"):
        coord = UpnpCoordinator(lscape, presence=presence)
    if not hasattr(coord, "logger"):
        coord.logger = logging.getLogger("upnp-test")

    coord.create_landscape_device(lscape, {"deviceType": "network/upnp", "name": "den", "hint": "dev-hint-1234"})
    results = coord.establish_connectivity(LandscapeActivationParams())

    not_found = [r for r in results if isinstance(r, DeviceNotFoundResult)]
    message = " ".join("{} {}".format(r.host, r.detail) for r in not_found) if len(not_found) > 0 else None
    testbase.assert_equal(message is not None and "dev-hint-1234" in message, True,
                          "missing-device result does not name the hint: %r" % message)
    testbase.assert_equal(coord.missing_devices, ["dev-hint-1234"])
    return
