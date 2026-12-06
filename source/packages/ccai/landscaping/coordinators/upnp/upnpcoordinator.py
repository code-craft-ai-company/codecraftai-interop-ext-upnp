"""
    .. module:: upnpcoordinator
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Contains the UpnpCoordinator which is used for managing connectivity upnp devices visible in the automation landscape.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Optional, TYPE_CHECKING, Tuple, Union

import os
import threading
import traceback
import uuid
import weakref

from urllib.parse import urlparse

from ccai.errors.exceptions import ConfigurationError

from ccai.xmodules.xlogging.enhancedloggers import getEnhancedLogger

from ccai.thisapp.wellknown import ThisApplicationSingleton
from ccai.thisapp.contextpaths import ContextPaths

from ccai.networking.arp import get_arp_table
from ccai.networking.interfaces import get_interface_for_ip
from ccai.networking.trafficcapturecontext import TrafficCaptureContext

import ccai.interop.protocols.upnp as upnp_module

from ccai.landscaping.constants import DeviceExtensionType
from ccai.landscaping.coordinatorbase import CoordinatorBase, DeviceNotFoundResult
from ccai.landscaping.friendlyidentifier import FriendlyIdentifier
from ccai.landscaping.integrationclasses import INTEGRATION_CLASS_NETWORK_UPNP
from ccai.landscaping.landscapedevice import LandscapeDevice
from ccai.landscaping.landscapeparameters import LandscapeActivationParams
from ccai.landscaping.extensions.protocol.upnpprotocolextension import UpnpProtocolExtension
from ccai.landscaping.extensions.protocol.protocolextension import ProtocolExtension

from ccai.landscaping.coordinators.upnp.upnpdevice import UpnpDevice, UPNP_EXTENSION_KEY

from ccai.interop.protocols.upnp.model.devices.upnprootdevice import UpnpRootDevice
from ccai.interop.protocols.upnp.model.devices.upnprootdevice import device_description_load
from ccai.interop.protocols.upnp.model.devices.upnprootdevice import device_description_find_components

from ccai.interop.protocols.upnp.devicequerymanager import DeviceQueryManager
from ccai.interop.protocols.upnp.model.devices.upnpdevicefactory import UpnpDeviceFactory
from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail
from ccai.interop.protocols.upnp.upnppresence import UpnpPresence, ROOT_DEVICE_NOTIFICATION_ANY
from ccai.interop.protocols.upnp.constants import MSearchKeys, MSearchRouteKeys
from ccai.interop.protocols.upnp.model.upnpdevicehint import UpnpDeviceHint
from ccai.interop.protocols.upnp.constants import UPNP_DEVICE1_NAMESPACE


# Types imported only for type checking purposes
if TYPE_CHECKING:
    from ccai.landscaping.landscape import Landscape

EMPTY_LIST = []

UPNP_DIR = os.path.dirname(upnp_module.__file__)

# The default length in seconds of the SSDP discovery window that runs while connectivity is established
DEFAULT_DISCOVERY_WINDOW_LENGTH = 20

# The interfaces that are excluded from discovery unless the context configures
# ContextPaths.UPNP_EXCLUDE_INTERFACES
DEFAULT_EXCLUDE_INTERFACES = ["lo"]


def normalize_udn(identifier: str) -> str:
    """
        Normalizes a UPnP device identifier to the key that devices are identified by: the UDN without
        the 'uuid:' prefix and without a '::<class>' suffix, in lower case.  'uuid:ABC-1::upnp:rootdevice',
        'uuid:abc-1' and 'ABC-1' all normalize to 'abc-1'.

        :param identifier: A USN, a UDN or a bare UUID.

        :returns: The normalized UDN, an empty string when the identifier has no device part.
    """
    udn = identifier.strip()

    if udn[:5].lower() == "uuid:":
        udn = udn[5:]

    sep_index = udn.find("::")
    if sep_index > -1:
        udn = udn[:sep_index]

    udn = udn.strip().lower()

    return udn


def normalize_mac_address(mac: str) -> str:
    """
        Normalizes a MAC address for comparison: lower case with ':' separators.

        :param mac: The MAC address, with ':' or '-' separators.

        :returns: The normalized MAC address.
    """
    norm_mac = mac.strip().lower().replace("-", ":")
    return norm_mac


class UpnpCoordinator(CoordinatorBase):
    """
        The UpnpCoordinator utilizes the expected device declarations of type 'network/upnp' to establish and maintain connectivity
        and interoperability with UPNP based network devices.  The UpnpCoordinator will scan all interfaces except for the excluded
        interfaces.  It relies on :class:`UpnpPresence` for SSDP discovery, notifications, and subscription callbacks.

        The landscape drives the coordinator:

        * :meth:`create_landscape_device` creates an :class:`UpnpDevice` for each declaration, identified by the
          declared UDN ('USN', or 'hint' as an alias of the UDN).
        * :meth:`activate` does the local setup.
        * :meth:`establish_connectivity` starts the presence, discovers the devices with SSDP and attaches the UPnP
          extension ('network/upnp') to the declared devices that were found.  A declared device that was not
          found is reported as a :class:`DeviceNotFoundResult`.  With 'allow_unknown_devices' the devices that
          are not declared are added to the landscape (discovery mode), also when they announce themselves later
          while the presence runs.
    """
    # pylint: disable=attribute-defined-outside-init

    logger = getEnhancedLogger()

    def __init__(self, lscape: "Landscape", *args, control_point=None, workers: int = 5, presence: Optional[UpnpPresence] = None,
                 discovery_window: float = DEFAULT_DISCOVERY_WINDOW_LENGTH, **kwargs):
        """
            Initializes the :class:`UpnpCoordinator` instance.  The presence is created but not started,
            nothing goes on the network until connectivity is established.

            :param lscape: Landscape this coordinator is associated with.
            :param control_point: Optional UPNP control point object (kept for compatibility, not used).
            :param workers: Number of worker threads to create.
            :param presence: An optional UpnpPresence instance for device discovery. If None, a new instance will be created.
            :param discovery_window: The length in seconds of the SSDP discovery window.
        """
        # pylint: disable=unused-argument
        super(UpnpCoordinator, self).__init__(lscape, *args, **kwargs)

        # ============================ Fixed Variables ============================
        # These variables are fixed at the start of the UpnpCoordinator and because
        # they are fixed, we don't protect them with the lock.

        if presence is None:
            self._presence = UpnpPresence()
        else:
            self._presence = presence

        self._worker_count = workers
        self._discovery_window = discovery_window

        self._factory = UpnpDeviceFactory()
        # The device query manager is created when it is first used, it needs the application persona
        self._query_manager: Optional[DeviceQueryManager] = None

        self._local_udn = uuid.getnode()

        self._match_table = {
            "modelName": ('upnp', UpnpRootDevice._matches_model_name), # pylint: disable=protected-access
            "modelNumber": ('upnp', UpnpRootDevice._matches_model_number) # pylint: disable=protected-access
        }

        # ======================= Coordinator Lock Variables =======================
        # These variables are protected and read/write synchronized by the coordinator
        # lock.  They are all prefixed with _cl_ so it is easy to identify in code
        # if the lock is being held properly when the variables are being accessed.
        # The base class creates the lock, '_cl_children' (normalized UDN -> UpnpDevice)
        # and the expected, found, matched and missing device lists (normalized UDNs).

        self._running = False
        self._activated = False
        self._allow_unknown_devices = False
        self._allow_missing_devices = False
        self._upnp_recording = False
        self._excluded_interfaces = list(DEFAULT_EXCLUDE_INTERFACES)

        # The declarations of the devices, normalized UDN -> device configuration
        self._cl_declarations: Dict[str, dict] = {}

        # The UDNs of the UPnP devices that are declared with 'skip: true', they are not added in
        # discovery mode
        self._cl_skipped_udns = set()

        # The UPnP extensions of the devices that were found, normalized UDN -> extension
        self._cl_extensions: Dict[str, UpnpRootDevice] = {}

        # The UDNs of the devices that are being attached by a worker after an alive notification
        self._cl_pending_attach = set()

        # A lookup table from hint -> device for devices that are watched, the watched devices
        # are devices that are auto-subscribed when presence is established
        self._cl_watched_devices = {}

        # Callback capture management dictionaries
        self._cl_callback_traffic_capture_from = {}

        # A cache for dynamic protocol extension classes to prevent memory leaks
        self._cl_dynamic_extension_classes = {}

        # Track registered presence handlers to avoid duplicate registration
        self._cl_registered_root_device_notifications = set()

        return

    @property
    def local_udn(self) -> str:
        """
            Returns a local UDN for this device.
        """
        return self._local_udn

    @property
    def presence(self) -> UpnpPresence:
        """
            Returns the UpnpPresence instance used for device discovery.
        """
        return self._presence

    @property
    def watch_devices(self) -> List[LandscapeDevice]:
        """
            Returns a list of the devices being watched by the UPNP coordinator.
        """
        wlist = []

        self._coord_lock.acquire()
        try:
            wlist = [wd for wd in self._cl_watched_devices.values()]
        finally:
            self._coord_lock.release()

        return wlist

    def activate(self, activation_params: LandscapeActivationParams):
        """
            Called by the :class:`LandscapeOperationalLayer` to activate the coordinator.  Only local setup
            is done here: the activation parameters and the interfaces to exclude are recorded.  The devices
            are discovered when connectivity is established.

            :param activation_params: The activation parameters of the landscape.
        """
        self._apply_activation_params(activation_params)

        exclude_interfaces = list(DEFAULT_EXCLUDE_INTERFACES)

        this_app = ThisApplicationSingleton()
        context = this_app.context
        runtime_exclude_interfaces = context.lookup(ContextPaths.UPNP_EXCLUDE_INTERFACES)
        if runtime_exclude_interfaces is not None:
            exclude_interfaces = list(runtime_exclude_interfaces)

        skipped_udns = self._collect_skipped_udns()

        with self.begin_locked_coordinator_scope() as locked:
            self._excluded_interfaces = exclude_interfaces
            self._cl_skipped_udns = skipped_udns
            self._activated = True

        return

    def create_landscape_device(self, landscape: "Landscape", device_info: Dict[str, Any]) -> Tuple[FriendlyIdentifier, UpnpDevice]:
        """
            Called by the landscape integration layer to create the landscape device of a UPnP device declaration.
            This is bookkeeping only, nothing goes on the network.

            :param landscape: The landscape the device belongs to.
            :param device_info: The device declaration, 'USN' (or 'hint' as an alias) is the UDN of the device.

            :returns: The friendly identifier and the device.

            :raises ConfigurationError: When the declaration has no UDN, when 'USN' and 'hint' name different devices,
                                        or when another declaration has the same UDN.
        """
        udn = self._udn_from_declaration(device_info)

        dev_type = device_info.get("deviceType", INTEGRATION_CLASS_NETWORK_UPNP)

        fid = FriendlyIdentifier("uuid:{}".format(udn), udn)

        with self.begin_locked_coordinator_scope() as locked:
            if udn in self._cl_children:
                errmsg_lines = [
                    "Two UPnP device declarations have the same UDN '{}'.".format(udn),
                    "DEVICE:"
                ]
                for key, val in device_info.items():
                    errmsg_lines.append("    {}: {}".format(key, val))
                errmsg = os.linesep.join(errmsg_lines)
                raise ConfigurationError(errmsg)

        device = UpnpDevice(landscape, self, fid, dev_type, device_info, udn)

        with self.begin_locked_coordinator_scope() as locked:
            self._cl_children[udn] = device
            self._cl_declarations[udn] = device_info
            self._cl_expected_devices.append(udn)

        return fid, device

    def establish_connectivity(self, activation_params: LandscapeActivationParams):
        """
            Called by the :class:`LandscapeOperationalLayer` to establish connectivity with the devices.  The presence
            is started, the devices are discovered with SSDP and the UPnP extension is attached to the declared devices
            that were found.  In discovery mode ('allow_unknown_devices') the devices that are not declared are added to
            the landscape.

            :param activation_params: Activation parameters used during initialization.

            :returns: One result per declared device: ``(udn, ipaddr, True, None, None, None)`` for a device that was found,
                      ``(udn, ipaddr, None, None, None, exc)`` for a device that was found but failed, and a
                      :class:`DeviceNotFoundResult` for a declared device that was not found.
        """
        self._apply_activation_params(activation_params)

        if not self._activated:
            self.activate(activation_params)

        results = []

        discovered = self._discover_devices()

        with self.begin_locked_coordinator_scope() as locked:
            declarations = dict(self._cl_declarations)
            skipped_udns = set(self._cl_skipped_udns)
            for udn in discovered.keys():
                if udn not in self._cl_found_devices:
                    self._cl_found_devices.append(udn)

        missing = []

        for udn, device_info in declarations.items():
            device = self.lookup_device_by_key(udn)

            if udn in discovered:
                device_detail = discovered[udn]
                ipaddr = device_detail.evidence.ip
                try:
                    self._attach_extension(device, device_detail, device_info)
                    results.append((udn, ipaddr, True, None, None, None))
                except Exception as xcpt: # pylint: disable=broad-except
                    # The device was found but does not work, the operational layer reports it as a failure
                    self.logger.error("The UPnP device '{}' at {} was found, but its UPnP extension could not be attached:{}{}".format(
                        udn, ipaddr, os.linesep, traceback.format_exc()))
                    results.append((udn, ipaddr, None, None, None, xcpt))
            else:
                missing.append(udn)
                detail = "The device was not found by SSDP discovery (window {}s, excluded interfaces {}).".format(
                    self._discovery_window, self._excluded_interfaces)
                results.append(DeviceNotFoundResult(udn, None, detail))

        with self.begin_locked_coordinator_scope() as locked:
            for udn in missing:
                if udn not in self._cl_missing_devices:
                    self._cl_missing_devices.append(udn)

        if len(missing) > 0:
            errmsg_lines = [
                "The declared UPnP devices were not found:",
                "MISSING DEVICES:"
            ]
            for udn in missing:
                errmsg_lines.append("    {} ({})".format(udn, self._describe_declaration(declarations[udn])))
            errmsg = os.linesep.join(errmsg_lines)
            self.logger.error(errmsg)

        if self._allow_unknown_devices:
            for udn, device_detail in discovered.items():
                if udn in declarations or udn in skipped_udns:
                    continue
                self._add_discovered_device(udn, device_detail)

        self._log_scan_results(discovered, missing)

        self._start_presence_notifications()

        return results

    def create_callback_traffic_capture_context(self, fromip: str):
        """
            Creates a :class:`TrafficCaptureContext` for capturing callback
            traffic from the specified IP address.

            :param fromip: Source IP address of the callback traffic.

            :returns: The created :class:`TrafficCaptureContext` instance.
        """
        identifier = uuid.uuid4()
        context = TrafficCaptureContext(self, identifier, fromip, self.destroy_callback_traffic_capture_context)

        self._coord_lock.acquire()
        try:
            if fromip in self._cl_callback_traffic_capture_from:
                self._cl_callback_traffic_capture_from[fromip][context.identifier] = context
            else:
                self._cl_callback_traffic_capture_from[fromip] = {context.identifier: context}
        finally:
            self._coord_lock.release()

        return context

    def destroy_callback_traffic_capture_context(self, context: TrafficCaptureContext):
        """
            Destroys a traffic capture context previously created for callback
            monitoring.

            :param context: The context object to destroy.
        """
        fromip = context.fromip
        identifier = context.identifier

        self._coord_lock.acquire()
        try:
            if fromip in self._cl_callback_traffic_capture_from:
                fromip_table = self._cl_callback_traffic_capture_from[fromip]
                if identifier in fromip_table:
                    del fromip_table[identifier]
        finally:
            self._coord_lock.release()

        return

    def capture_subscription_callback(self, sender_ip: str, headers: dict, body: bytes):
        """
            Captures subscription callback traffic for diagnostics.

            :param sender_ip: The IP address of the sender.
            :param headers: The HTTP headers associated with the callback.
            :param body: The body content of the callback request.
        """
        capture_to = None
        self._coord_lock.acquire()
        try:
            if sender_ip in self._cl_callback_traffic_capture_from:
                capture_to = [cc for cc in self._cl_callback_traffic_capture_from[sender_ip].values()]
        finally:
            self._coord_lock.release()

        if capture_to is not None:
            for cc in capture_to:
                cc.append_capture(headers, body)

        return

    def establish_presence(self):
        """
            Establishes presence subscriptions for all watched devices.
        """
        watched_devices = self.watch_devices

        for wdev in watched_devices:
            wdev.upnp.set_auto_subscribe(True, factory=self._factory)

        return

    def lookup_callback_url_for_interface(self, ifname: str) -> str:
        """
            The callback url that is utilized by devices to determine the URL that should be used as a callback
            for a given network interface.

            :param ifname: The interface name of the interface to get the callback url for.

            :returns: Returns the callback url being monitored by the coordinator for a given interface.
        """
        callback_url = None

        if self._presence is not None:
            callback_url = self._presence.form_callback_url_for_interface(ifname)

        return callback_url

    def lookup_device_by_mac(self, mac: str) -> Union[LandscapeDevice, None]:
        """
            Lookup a UPNP device by its MAC address.  The MAC address is resolved to the IP addresses that the
            ARP table of this host has for it, and the device that was discovered at one of those addresses
            is returned.

            :param mac: The mac address of the device to search for.

            :returns: The device found with the associated MAC address or None
        """

        found = None

        norm_mac = normalize_mac_address(mac)

        mac_ips = set()
        for arp_entry in get_arp_table():
            entry_mac = arp_entry.get("MACAddress", None)
            entry_ip = arp_entry.get("IPAddress", None)
            if entry_mac is not None and entry_ip is not None and normalize_mac_address(entry_mac) == norm_mac:
                mac_ips.add(entry_ip)

        if len(mac_ips) > 0:
            children = self.children
            for nxtdev in children:
                if isinstance(nxtdev, UpnpDevice) and nxtdev.discovered_ipaddr in mac_ips:
                    found = nxtdev
                    break

        return found

    def lookup_device_by_upnp_hint(self, hint: Union[str, UpnpDeviceHint]) -> Union[UpnpRootDevice, None]:
        """
            Lookup a UPNP device by its hint, the hint is the UDN of the device.

            :param hint: The hint of the device to search for.

            :returns: The UPnP extension of the device with the UDN or None
        """
        hint_str = hint.get_hint() if isinstance(hint, UpnpDeviceHint) else hint

        found = self._lookup_extension_by_udn(normalize_udn(hint_str), "lookup_device_by_upnp_hint", hint_str)

        return found

    def lookup_device_by_upnp_usn(self, usn: str) -> Union[UpnpRootDevice, None]:
        """
            Lookup a UPNP device by its USN id.

            :param usn: The USN (or UDN) of the device to search for.

            :returns: The UPnP extension of the device with the USN or None
        """

        found = self._lookup_extension_by_udn(normalize_udn(usn), "lookup_device_by_upnp_usn", usn)

        return found

    def lookup_device_list_by_usn(self, usnlist: List[str]) -> List[UpnpRootDevice]:
        """
            Lookup a list of UPNP devices by their USN id.

            :param usnlist: A list of USN identifiers for devices to search for.

            :returns: A list of the UPnP extensions of the devices found with USN(s) in the usn search list.
        """
        found = []

        self._coord_lock.acquire()
        try:
            for usn in usnlist:
                udn = normalize_udn(usn)
                if udn in self._cl_extensions:
                    found.append(self._cl_extensions[udn])
        finally:
            self._coord_lock.release()

        return found

    def shutdown(self):
        """
            Shuts down the coordinator and cleans up resources including the UpnpPresence.
        """
        registered_usns = []
        self._coord_lock.acquire()
        try:
            registered_usns = list(self._cl_registered_root_device_notifications)
            self._cl_registered_root_device_notifications.clear()
        finally:
            self._coord_lock.release()

        if self._presence is not None:
            for usn in registered_usns:
                self._presence.unregister_root_device_notification_handler(usn, self._handle_root_device_notification)
        if self._presence is not None and self._presence.is_running:
            self._presence.stop()
            self._presence.cleanup()

        self._running = False

        return

    def wakeup_device(self, usn, dev_hint):
        """
            Attempts to wake up a device using implementation specific means.

            :param usn: The USN of the device to wake.
            :param dev_hint: Additional hint information about the device.

            :raises: NotImplementedError indicating this functionality is not yet implemented.
        """
        raise NotImplementedError("Device wakeup functionality is not yet implemented for UPnP coordinator")

    def _add_discovered_device(self, udn: str, device_detail: UpnpDeviceDetail):
        """
            Adds a device that is not declared to the landscape (discovery mode).  The device is named from the
            friendlyName of its description, its UPnP extension is attached and it is registered with the landscape.
            A device whose extension cannot be attached is logged and not added.

            :param udn: The normalized UDN of the device.
            :param device_detail: The detail of the device from discovery.
        """
        lscape = self.landscape

        with self.begin_locked_coordinator_scope() as locked:
            if udn in self._cl_children:
                return

        try:
            description = device_detail.description
            if description is None:
                # The search window did not get the description, it is needed for the name of the device
                description = self._get_query_manager().query_device_description(device_detail.evidence.location)

            name = udn
            if description is not None and description.friendlyName:
                name = description.friendlyName

            device_config = {
                "deviceType": INTEGRATION_CLASS_NETWORK_UPNP,
                "name": name,
                "USN": "uuid:{}".format(udn)
            }

            fid = FriendlyIdentifier("uuid:{}".format(udn), udn)
            device = UpnpDevice(lscape, self, fid, INTEGRATION_CLASS_NETWORK_UPNP, device_config, udn)

            with self.begin_locked_coordinator_scope() as locked:
                if udn in self._cl_children:
                    return
                self._cl_children[udn] = device

            self._attach_extension(device, device_detail, None)
        except Exception: # pylint: disable=broad-except
            # A discovered device that does not work is not added, the declared devices are not affected.
            # ConfigurationError and SemanticError are BaseExceptions in this suite and are not caught here.
            self.logger.error("The discovered UPnP device '{}' at {} could not be added:{}{}".format(
                udn, device_detail.evidence.ip, os.linesep, traceback.format_exc()))
            with self.begin_locked_coordinator_scope() as locked:
                if udn not in self._cl_extensions:
                    self._cl_children.pop(udn, None)
            return

        # The registration holds the landscape lock, it is not called with the coordinator lock held
        lscape.layer_integration.register_discovered_device(self, fid, device)

        self.logger.info("Added the discovered UPnP device '{}' ({}) at {}.".format(udn, name, device_detail.evidence.ip))

        return

    def _apply_activation_params(self, activation_params: LandscapeActivationParams):
        """
            Records the activation parameters that the coordinator uses.

            :param activation_params: The activation parameters of the landscape.
        """
        self._allow_unknown_devices = getattr(activation_params, "allow_unknown_devices", False)
        self._allow_missing_devices = getattr(activation_params, "allow_missing_devices", False)
        return

    def _attach_extension(self, device: UpnpDevice, device_detail: UpnpDeviceDetail, configinfo: Optional[dict]):
        """
            Creates the UPnP extension of a device that was found on the network and attaches it to the device.

            :param device: The landscape device.
            :param device_detail: The detail of the device from discovery.
            :param configinfo: The declaration of the device, ``None`` for a discovered device.
        """
        evidence = device_detail.evidence
        ip_addr = evidence.ip
        location = evidence.location
        udn = device.udn

        with self.begin_locked_coordinator_scope() as locked:
            already_attached = udn in self._cl_extensions

        if already_attached:
            # The device already has its extension, it was attached by an earlier discovery
            return

        docTree = device_description_load(location)
        if docTree is None:
            errmsg = "Unable to load the description of the UPnP device '{}' from {}.".format(udn, location)
            raise RuntimeError(errmsg)

        # {urn:schemas-upnp-org:device-1-0}root
        namespaces = {"": UPNP_DEVICE1_NAMESPACE}

        deviceDescParts = device_description_find_components(location, docTree, namespaces=namespaces)
        devNode, urlBase, manufacturer, modelName, modelNumber, modelDescription = deviceDescParts

        dev_extension = self._create_root_device(manufacturer, modelName, modelNumber, modelDescription)

        dev_extension.record_description(ip_addr, urlBase, manufacturer, modelName, docTree, devNode,
                                         namespaces=namespaces, upnp_recording=self._upnp_recording)

        deviceinfo = self._build_device_info_from_detail(device_detail)

        coord_ref = weakref.ref(self)
        basedevice_ref = weakref.ref(device)

        dev_extension.initialize(coord_ref, basedevice_ref, deviceinfo[MSearchKeys.USN_DEV], location, configinfo, deviceinfo)

        dev_extension.refresh_description(ip_addr, self._factory, docTree.getroot(), namespaces=namespaces)
        dev_extension.mark_alive()

        device.attach_extension(UPNP_EXTENSION_KEY, dev_extension)
        device.update_discovered_ipaddr(ip_addr)
        device.update_match_table(self._match_table)
        device.initialize_features()

        lscape = self.landscape
        lscape.layer_integration.register_device_extension_association(DeviceExtensionType.UPNP, device)

        with self.begin_locked_coordinator_scope() as locked:
            self._cl_extensions[udn] = dev_extension
            if udn in self._cl_declarations and udn not in self._cl_matched_devices:
                self._cl_matched_devices.append(udn)
            if udn in self._cl_missing_devices:
                self._cl_missing_devices.remove(udn)
            if udn not in self._cl_found_devices:
                self._cl_found_devices.append(udn)

        return

    def _build_device_info_from_detail(self, device_detail: UpnpDeviceDetail) -> dict:
        """
            Build a device info dictionary from a device detail object.

            :param device_detail: The UPnP device detail object.

            :returns: A dictionary in the format expected by the coordinator.
        """
        evidence = device_detail.evidence
        ip_addr = evidence.ip
        usn = evidence.usn
        usn_dev, usn_cls = self._split_usn(usn)
        if usn_dev is None:
            usn_dev = evidence.usn_dev
        if usn_cls is None:
            usn_cls = evidence.usn_cls
        ifname = get_interface_for_ip(ip_addr) if ip_addr else None

        routes = {}
        if ifname is not None and ip_addr is not None:
            routes[ifname] = {
                MSearchRouteKeys.IFNAME: ifname,
                MSearchRouteKeys.IP: ip_addr
            }

        device_info = dict(evidence.other) if evidence.other is not None else {}
        device_info.update({
            MSearchKeys.IP: ip_addr,
            MSearchKeys.LOCATION: evidence.location,
            MSearchKeys.USN: usn,
            MSearchKeys.USN_DEV: usn_dev,
            MSearchKeys.USN_CLS: usn_cls,
            MSearchKeys.ROUTES: routes
        })

        return device_info

    def _collect_skipped_udns(self) -> set:
        """
            Collects the UDNs of the UPnP devices that the landscape configuration declares with 'skip: true'.
            The configuration layer does not hand skipped declarations to the coordinator, in discovery mode
            these devices are not added.

            :returns: The set of normalized UDNs.
        """
        skipped = set()

        lscape = self.landscape
        layer_config = getattr(lscape, "layer_configuration", None)
        landscape_info = getattr(layer_config, "landscape_info", None) if layer_config is not None else None

        if isinstance(landscape_info, dict) and isinstance(landscape_info.get("apod", None), dict):
            for section_items in landscape_info["apod"].values():
                if not isinstance(section_items, list):
                    continue
                for item in section_items:
                    if isinstance(item, dict) and item.get("deviceType", None) == INTEGRATION_CLASS_NETWORK_UPNP and item.get("skip", False):
                        identifier = item.get("USN", None) or item.get("hint", None)
                        if isinstance(identifier, str) and len(normalize_udn(identifier)) > 0:
                            skipped.add(normalize_udn(identifier))

        return skipped

    def _create_root_device(self, manufacturer: str, model_name: str, model_number: str, model_description: str) -> UpnpRootDevice:
        """
            Create a root UPNP device using the provided manufacturer and modelNumber provided.  If no
            device is found for the provided manufacturer and model_number then a generic UPNP root device
            will be instantiated using the manufacturer, model_number and model_description.

            :param manufacturer: The manufacturer of the root device to instantiate.
            :param model_name: The modelName of the root device to instantiate.
            :param model_number: The model_number of the root device to instantiate.
            :param model_description: The description to give to a device when it is instantiated.

            :returns: A upnp root device instance.
        """
        # Create a minimal device detail object for the factory method
        from ccai.interop.protocols.upnp.model.description.basic1devicedesc import Basic1DeviceDesc
        from ccai.interop.protocols.upnp.model.description.specversion import SpecVersion

        # Create spec version (UPnP 1.0)
        spec_version = SpecVersion(major=1, minor=0)

        # Create minimal device description with the provided parameters
        device_desc = Basic1DeviceDesc(
            specVersion=spec_version,
            deviceType="urn:schemas-upnp-org:device:Basic:1",
            friendlyName=f"{manufacturer} {model_name}",
            manufacturer=manufacturer,
            modelName=model_name,
            modelNumber=model_number,
            modelDescription=model_description,
            UDN=f"uuid:{self._local_udn}",
            serialNumber="",
            manufacturerURL="",
            modelURL="",
            UPC="",
            presentationURL=""
        )

        # Create minimal device evidence (this would normally come from discovery)
        device_evidence = DeviceEvidence(
            usn=f"uuid:{self._local_udn}::upnp:rootdevice",
            status="ssdp:alive",
            server="Unknown/1.0 UPnP/1.0 Unknown/1.0",
            location="http://unknown/description.xml",
            ip="0.0.0.0",
            other={},
            presence=self._presence
        )

        # Create device detail object that the factory expects
        device_detail = UpnpDeviceDetail(device_desc, device_evidence)

        dev = self._factory.create_root_device_instance(device_detail)

        if type(dev) is UpnpRootDevice:
            dev = UpnpProtocolExtension(device_detail, self._presence)
        elif isinstance(dev, UpnpRootDevice) and not isinstance(dev, ProtocolExtension):
            # If the device is a UpnpRootDevice but not a ProtocolExtension, we need to
            # dynamically mixin the ProtocolExtension capability so the device can be
            # fully integrated into the landscape as an extension.

            base_cls = dev.__class__
            new_cls = None

            self._coord_lock.acquire()
            try:
                if base_cls in self._cl_dynamic_extension_classes:
                    new_cls = self._cl_dynamic_extension_classes[base_cls]
                else:
                    # Define the dynamic class name
                    cls_name = f"{base_cls.__name__}ProtocolExtension"

                    # Define the initialize method wrapper to ensure both initializers are called
                    def initialize_wrapper(self, coord_ref, basedevice_ref, extid, location, configinfo, deviceinfo):
                        # Call base class initialize (UpnpRootDevice logic)
                        base_cls.initialize(self, coord_ref, basedevice_ref, extid, location, configinfo, deviceinfo)
                        # Call ProtocolExtension initialize (Extension logic)
                        ProtocolExtension.initialize(self, coord_ref, basedevice_ref, extid, location, configinfo, deviceinfo=deviceinfo)

                    # Define the __init__ wrapper to handle initialization
                    def init_wrapper(self, device_detail, presence=None):
                        try:
                            # Try initializing base class with presence
                            base_cls.__init__(self, device_detail, presence)
                        except TypeError:
                            # Fallback if base class doesn't accept presence
                            base_cls.__init__(self, device_detail)
                            if presence is not None:
                                # Assuming UpnpRootDevice method is available
                                self.set_presence(presence)

                        ProtocolExtension.__init__(self)

                    # Create the new class
                    new_cls = type(cls_name, (base_cls, ProtocolExtension), {
                        "__init__": init_wrapper,
                        "initialize": initialize_wrapper,
                        "__module__": base_cls.__module__
                    })
                    self._cl_dynamic_extension_classes[base_cls] = new_cls
            finally:
                self._coord_lock.release()

            dev = new_cls(device_detail, self._presence)

        return dev

    def _describe_declaration(self, device_info: dict) -> str:
        """
            Creates a short description of a device declaration for messages.

            :param device_info: The device declaration.

            :returns: The description.
        """
        desc_parts = []
        for key in ("name", "USN", "hint"):
            if key in device_info:
                desc_parts.append("{}={}".format(key, device_info[key]))
        desc = " ".join(desc_parts)
        return desc

    def _discover_devices(self) -> Dict[str, UpnpDeviceDetail]:
        """
            Starts the presence, if it is not running, and runs an SSDP discovery window.  When devices are
            declared and unknown devices are not allowed, the window ends once all the declared devices are found.

            :returns: The devices that were found, normalized UDN -> device detail (the first reply for a UDN).
        """
        with self.begin_locked_coordinator_scope() as locked:
            declared_udns = list(self._cl_declarations.keys())
            exclude_interfaces = list(self._excluded_interfaces)

        if not self._presence.is_running:
            # Filter out excluded interfaces from presence monitoring
            presence_interfaces = [ifname for ifname in self._presence.presence_interfaces
                                   if ifname not in exclude_interfaces]
            self._presence.start(presence_interfaces=presence_interfaces)

        limit_to = None
        if len(declared_udns) > 0 and not self._allow_unknown_devices:
            limit_to = [UpnpDeviceHint(udn) for udn in declared_udns]

        discovery_window = self._presence.discover_devices(limit_to=limit_to, window_length=self._discovery_window)
        discovery_window.wait()

        discovered_by_usn = discovery_window.devices_found

        discovered = self._match_discovered_by_udn(discovered_by_usn)

        return discovered

    def _get_query_manager(self) -> DeviceQueryManager:
        """
            Gets the device query manager that loads device descriptions, it is created on first use.

            :returns: The device query manager.
        """
        with self.begin_locked_coordinator_scope() as locked:
            if self._query_manager is None:
                self._query_manager = DeviceQueryManager()
            query_manager = self._query_manager

        return query_manager

    def _handle_root_device_notification(self, ifname: str, from_ip: str, usn: str, nt: str, nts: str, msg_info: dict):
        """
            Handles root device notifications received by the UpnpPresence.  An alive notification marks a known device
            alive, attaches a declared device that was missing, or (discovery mode) adds a device that is not declared.
            A byebye notification marks a known device unavailable, the device stays in the landscape.  Notifications
            for a known device from another address than the device's address are ignored.

            :param ifname: Interface name the notification was received on.
            :param from_ip: The IP address of the sender.
            :param usn: The USN from the notification.
            :param nt: The NT value from the notification.
            :param nts: The NTS value from the notification.
            :param msg_info: The parsed notification headers.
        """
        usn_device, usn_class = self._split_usn(usn)
        if usn_device is None or usn_class is None:
            self.logger.warning("Malformed USN in notification: %s", usn)
            return

        if usn_class != "upnp:rootdevice":
            return

        udn = normalize_udn(usn_device)

        extension = None
        device = None
        with self.begin_locked_coordinator_scope() as locked:
            extension = self._cl_extensions.get(udn, None)
            device = self._cl_children.get(udn, None)
            skipped = udn in self._cl_skipped_udns
            pending = udn in self._cl_pending_attach

        if extension is not None:
            known_ip = device.discovered_ipaddr if isinstance(device, UpnpDevice) else extension.IPAddress
            if known_ip is not None and from_ip != known_ip:
                self.logger.warning("Ignoring the {} notification for the UPnP device '{}' from {}, the device is at {}.".format(
                    nts, udn, from_ip, known_ip))
                return

            if nts == "ssdp:alive":
                extension.mark_alive()
            elif nts == "ssdp:byebye":
                extension.mark_byebye()

        elif nts == "ssdp:alive" and not skipped and not pending:
            # A declared device that was missing, or a device that is not declared in discovery mode
            if device is not None or self._allow_unknown_devices:
                location = msg_info.get(MSearchKeys.LOCATION, None)
                location_host = None
                if location is not None:
                    try:
                        location_host = urlparse(location).hostname
                    except ValueError:
                        location_host = None

                if location_host is None or location_host != from_ip:
                    self.logger.info("Ignoring the alive notification for the UPnP device '{}' from {} with LOCATION {}.".format(
                        udn, from_ip, location))
                    return

                with self.begin_locked_coordinator_scope() as locked:
                    if udn in self._cl_pending_attach or udn in self._cl_extensions:
                        return
                    self._cl_pending_attach.add(udn)

                # The description is fetched by a worker of the presence, not on the receive thread
                self._presence.dispatch_work(self._process_alive_of_new_device, (udn, usn, from_ip, location, dict(msg_info)))

        return

    def _log_scan_results(self, discovered: Dict[str, UpnpDeviceDetail], missing: List[str]):
        """
            Logs the results of the device scan.

            :param discovered: The devices that were found, normalized UDN -> device detail.
            :param missing: The normalized UDNs of the declared devices that were not found.
        """
        with self.begin_locked_coordinator_scope() as locked:
            matched = list(self._cl_matched_devices)

        devmsg_lines = ["FOUND DEVICES:"]
        for udn, device_detail in discovered.items():
            devmsg_lines.append("    %s (ip=%s)" % (udn, device_detail.evidence.ip))
        devmsg_lines.append("")

        devmsg_lines.append("MATCHING DEVICES:")
        for udn in matched:
            devmsg_lines.append("    %s" % udn)
        devmsg_lines.append("")

        if len(missing) > 0:
            devmsg_lines.append("MISSING DEVICES:")
            for udn in missing:
                devmsg_lines.append("    %s" % udn)
            devmsg_lines.append("")

        devmsg = os.linesep.join(devmsg_lines)
        self.logger.info(devmsg)

        return

    def _lookup_extension_by_udn(self, udn: str, lookup_name: str, lookup_key: str) -> Union[UpnpRootDevice, None]:
        """
            Looks up the UPnP extension of a device by its normalized UDN.

            :param udn: The normalized UDN.
            :param lookup_name: The name of the public lookup method, for the debug message.
            :param lookup_key: The key that was passed to the public lookup method, for the debug message.

            :returns: The UPnP extension or None
        """
        found = None

        self._coord_lock.acquire()
        try:
            found = self._cl_extensions.get(udn, None)

            if found is None:
                errmsg_lines = [
                    "{} did not find a device for {}.".format(lookup_name, lookup_key),
                    "DEVICE UDN(s):"
                ]
                for nxtudn in self._cl_extensions.keys():
                    errmsg_lines.append("    {}".format(nxtudn))
                errmsg = os.linesep.join(errmsg_lines)
                self.logger.debug(errmsg)
        finally:
            self._coord_lock.release()

        return found

    def _match_discovered_by_udn(self, discovered_by_usn: Dict[str, UpnpDeviceDetail]) -> Dict[str, UpnpDeviceDetail]:
        """
            Indexes the devices found by a discovery window by their normalized UDN.  Matching is on the UDN only,
            the first device detail found for a UDN is kept and entries without a device part are skipped.

            :param discovered_by_usn: The devices found, USN -> device detail.

            :returns: The devices found, normalized UDN -> device detail.
        """
        discovered = {}

        for usn, device_detail in discovered_by_usn.items():
            if usn is None or len(usn) == 0:
                self.logger.debug("Discovered device entry has no USN; skipping.")
                continue

            udn = normalize_udn(usn)
            if len(udn) == 0:
                self.logger.debug("Discovered device entry has a USN without a device part (%s); skipping.", usn)
                continue

            if udn not in discovered:
                discovered[udn] = device_detail

        return discovered

    def _normalize_name(self, name: str) -> str:
        """
            Normalizes a name by removing non-alphanumeric characters.

            :param name: A name to normalize.

            :returns: The normalized name with all the non-alphanumeric characters removed.
        """
        # pylint: disable=no-self-use

        normal_chars = [ nc for nc in name if str.isalnum(nc) ]
        normal_name = ''.join(normal_chars)

        return normal_name

    def _process_alive_of_new_device(self, udn: str, usn: str, from_ip: str, location: str, msg_info: dict):
        """
            Runs on a worker of the presence for an alive notification of a device that has no extension yet: a declared
            device that was missing is attached, a device that is not declared is added in discovery mode.

            :param udn: The normalized UDN of the device.
            :param usn: The USN from the notification.
            :param from_ip: The IP address of the sender.
            :param location: The LOCATION of the device description.
            :param msg_info: The parsed notification headers.
        """
        try:
            device_desc = self._get_query_manager().query_device_description(location)
            if device_desc is None:
                self.logger.info("Unable to get the description of the UPnP device '{}' from {}.".format(udn, location))
                return

            evidence = DeviceEvidence(usn=usn, status="alive", server=msg_info.get(MSearchKeys.SERVER, None), location=location,
                                      ip=from_ip, other=msg_info, presence=self._presence)
            device_detail = UpnpDeviceDetail(device_desc, evidence)

            device = self.lookup_device_by_key(udn)
            if device is not None:
                with self.begin_locked_coordinator_scope() as locked:
                    configinfo = self._cl_declarations.get(udn, None)
                self._attach_extension(device, device_detail, configinfo)
                self.logger.info("The declared UPnP device '{}' that was missing is now available at {}.".format(udn, from_ip))
            elif self._allow_unknown_devices:
                self._add_discovered_device(udn, device_detail)
        finally:
            with self.begin_locked_coordinator_scope() as locked:
                self._cl_pending_attach.discard(udn)

        return

    def _split_usn(self, usn: str) -> Tuple[Optional[str], Optional[str]]:
        """
            Split a USN string into device and class components.

            :param usn: The USN string to split.

            :returns: Tuple of (usn_device, usn_class).
        """
        usn_device = None
        usn_class = None

        if usn and "::" in usn:
            parts = usn.split("::")
            if len(parts) >= 1 and parts[0]:
                usn_device = parts[0].removeprefix("uuid:")
            if len(parts) >= 2:
                usn_class = parts[1]

        return usn_device, usn_class

    def _start_presence_notifications(self):
        """
            Registers for the root device notifications of the presence, so the coordinator follows devices that
            become unavailable or available again, and (discovery mode) devices that announce themselves later.
        """
        should_register = False

        with self.begin_locked_coordinator_scope() as locked:
            self._running = True
            if ROOT_DEVICE_NOTIFICATION_ANY not in self._cl_registered_root_device_notifications:
                self._cl_registered_root_device_notifications.add(ROOT_DEVICE_NOTIFICATION_ANY)
                should_register = True

        if should_register:
            self._presence.register_root_device_notification_handler(ROOT_DEVICE_NOTIFICATION_ANY, self._handle_root_device_notification)

        return

    def _udn_from_declaration(self, device_info: Dict[str, Any]) -> str:
        """
            Gets the normalized UDN of a device declaration.  The 'USN' of the declaration is the UDN of the device,
            'hint' is accepted as an alias of the UDN.

            :param device_info: The device declaration.

            :returns: The normalized UDN.

            :raises ConfigurationError: When the declaration has no UDN, or 'USN' and 'hint' name different devices.
        """
        usn_value = device_info.get("USN", None)
        hint_value = device_info.get("hint", None)

        usn_udn = normalize_udn(usn_value) if isinstance(usn_value, str) else ""
        hint_udn = normalize_udn(hint_value) if isinstance(hint_value, str) else ""

        errmsg = None
        if len(usn_udn) == 0 and len(hint_udn) == 0:
            errmsg = "A 'network/upnp' device declaration must have a 'USN' (the UDN of the device) or a 'hint' (an alias of the UDN)."
        elif len(usn_udn) > 0 and len(hint_udn) > 0 and usn_udn != hint_udn:
            errmsg = "The 'USN' and the 'hint' of a 'network/upnp' device declaration name different devices."

        if errmsg is not None:
            errmsg_lines = [errmsg, "DEVICE:"]
            for key, val in device_info.items():
                errmsg_lines.append("    {}: {}".format(key, val))
            errmsg = os.linesep.join(errmsg_lines)
            raise ConfigurationError(errmsg)

        udn = usn_udn if len(usn_udn) > 0 else hint_udn

        return udn
