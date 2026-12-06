"""
    .. module:: upnprootdevice
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Module containing the :class:`UpnpRootDevice` class and associated diagnostic.
    
    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
    
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Dict, List, Optional, Tuple, Union, TYPE_CHECKING

from ccai.xmodules.xlogging.enhancedloggers import getEnhancedLogger
import os
import re
import threading
import time
import traceback
import weakref

from datetime import datetime, timedelta
from urllib.parse import urlparse

from xml.etree.ElementTree import fromstring as xml_fromstring
from xml.etree.ElementTree import Element, ElementTree

import requests

from requests.compat import urljoin

from ccai.interop.protocols.upnp.constants import MSearchKeys, MSearchRouteKeys, UPNP_DEVICE1_NAMESPACE
from ccai.interop.protocols.upnp.aliases import StrSvcId, StrSvcType
from ccai.interop.protocols.upnp.constants import TIMEDELTA_RENEWAL_WINDOW
from ccai.interop.protocols.upnp.origin import is_url_on_host, url_hostname
from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
from ccai.interop.protocols.upnp.model.description.embeddeddevicedesc import EmbeddedDeviceDesc
from ccai.interop.protocols.upnp.model.devices.upnpdevicebase import UpnpDeviceBase
from ccai.interop.protocols.upnp.model.devices.upnpembeddeddevice import UpnpEmbeddedDevice
from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail


from ccai.interop.protocols.upnp.soap import NS_UPNP_EVENT

from ccai.interop.protocols.upnp.model.services.upnpserviceproxy import UpnpServiceProxy

import ccai.interop.protocols.upnp as upnp_module


# Types imported only for type checking purposes
if TYPE_CHECKING:
    from ccai.interop.protocols.upnp.upnppresence import UpnpPresence
    from ccai.interop.protocols.upnp.model.devices.upnpdevicefactory import UpnpDeviceFactory
    

UPNP_DIR = os.path.dirname(upnp_module.__file__)

REGEX_SUBSCRIPTION_TIMEOUT = re.compile("^Second-([0-9]+|infinite)", flags=re.IGNORECASE)

logger = getEnhancedLogger()

# The subscription id that marks the entry of a service in the subscriptions table while a subscription
# to the service is in progress.  An entry of '(None, None)' means the service is not subscribed.
SUBSCRIPTION_IN_PROGRESS = "<subscription-in-progress>"

# The SSDP header keys (and the keys that the coordinator adds to the device information) that are
# not reported as 'extra' headers of a device
STANDARD_SSDP_HEADER_KEYS = frozenset([
    "BOOTID.UPNP.ORG", "CACHE-CONTROL", "CONFIGID.UPNP.ORG", "DATE", "EXT", "HINT", "HOST", "IP",
    "LOCATION", "NT", "NTS", "OPT", "ROUTES", "SEARCHPORT.UPNP.ORG", "SERVER", "ST", "USN", "USN_CLS",
    "USN_DEV", "01-NLS"
])


def is_subscription_sid(sid: Optional[str]) -> bool:
    """
        Determines if a subscription id from the subscriptions table is the id of a subscription,
        rather than ``None`` or the in-progress marker.

        :param sid: The subscription id from the subscriptions table.

        :returns: ``True`` if the id is the id of a subscription.
    """
    rtnval = sid is not None and sid != SUBSCRIPTION_IN_PROGRESS
    return rtnval

# The largest event SEQ, the SEQ after it wraps to 1
UPNP_EVENT_SEQ_MAX = 4294967295


def parse_event_seq(headers: dict) -> Optional[int]:
    """
        Gets the SEQ of an event notification from its headers.

        :param headers: The headers of the event notification.

        :returns: The SEQ, or None when the notification has no SEQ or the SEQ is not a number.
    """
    event_seq = None

    seq_text = None
    for hkey, hval in headers.items():
        if isinstance(hkey, str) and hkey.upper() == "SEQ":
            seq_text = hval
            break

    if seq_text is not None:
        seq_text = str(seq_text).strip()
        if seq_text.isdigit():
            event_seq = int(seq_text)

    return event_seq


def is_newer_event_seq(event_seq: int, last_seq: int) -> bool:
    """
        Indicates if an event SEQ is newer than the SEQ of the last event of the subscription.  The SEQ wraps
        from UPNP_EVENT_SEQ_MAX to 1.

        :param event_seq: The SEQ of the event.
        :param last_seq: The SEQ of the last event that was accepted.

        :returns: True when the event is newer.
    """
    is_newer = event_seq > last_seq
    if not is_newer and last_seq == UPNP_EVENT_SEQ_MAX and event_seq >= 1:
        is_newer = True

    return is_newer


def device_description_load(location: str) -> Union[ElementTree, None]:
    """
        Gets the description document from the specified URL and loads the contents into an XML ElementTree.

        :param location: The url of where to get the device description.

        :returns: The XML ElementTree for the XML content from the device description or None.
    """
    # Imported here, the device query manager imports the device modules
    from ccai.interop.protocols.upnp.devicequerymanager import read_limited_response_content, UPNP_MAX_DESCRIPTION_SIZE

    docTree = None

    timeout = 30
    try:
        deadline = time.monotonic() + timeout
        resp: requests.Response = requests.get(location, timeout=timeout, allow_redirects=False, stream=True)
        try:
            if resp.status_code == 200:
                xmlcontent = read_limited_response_content(resp, UPNP_MAX_DESCRIPTION_SIZE, deadline, location)
                docTree = ElementTree(xml_fromstring(xmlcontent))
        finally:
            resp.close()  # Ensure response is properly closed
    except (requests.RequestException, Exception) as ex:
        # Log the error but return None to indicate failure
        logger.debug("Failed to load device description from '%s': %s", location, str(ex))

    return docTree

def device_description_find_components(location: str, docTree: ElementTree, namespaces: dict = {"": UPNP_DEVICE1_NAMESPACE}) -> Tuple[Element, str, str, str, str, str]:
    """
        Processes the device description and find the device description components.  The device
        description components are the manufacturer, modelName, modelNumber, modelDescription
        and the device description node.

        :param location: The URL location of where the device description document was obtained.
        :param docTree: The XML document ElementTree object.
        :param namespaces: A dictionary of namespaces to use when processing the device description document.

        :returns: A tuple with the (device node, urlBase, manufacturer, modelName, modelNumber, modelDescription)
        
        :raises: ValueError if the device description is malformed or missing required elements.
    """
    # pylint: disable=dangerous-default-value

    devNode = docTree.find("device", namespaces=namespaces)
    if devNode is None:
        raise ValueError(f"Device description from '{location}' is missing required 'device' element")

    urlBase = None
    root_node = docTree.getroot()
    baseURLNode = root_node.find("URLBase", namespaces=namespaces)
    if baseURLNode is None:
        baseURLNode = devNode.find("URLBase", namespaces=namespaces)
    if baseURLNode is not None:
        urlBase = baseURLNode.text

    url_parts = urlparse(location)
    host = url_parts.netloc

    # The URLs of the device stay on the host that served the description, a URLBase on another host is not used
    if urlBase is not None and not is_url_on_host(urlBase, url_hostname(location)):
        logger.warning("Ignoring the URLBase '%s' of the device description from '%s', it is on another host.", urlBase, location)
        urlBase = None

    # If urlBase was not set we need to try to use the schema and host as the urlBase
    if urlBase is None:
        # Validate that we have the necessary components for a valid URL
        if url_parts.scheme and host:
            urlBase = "%s://%s" % (url_parts.scheme, host)
        else:
            # Fallback to the original location if we can't construct a proper base URL
            logger.warning("Unable to construct URLBase from location '%s'. Using location as fallback.", location)
            urlBase = location

    manufacturer = None
    modelName = None
    modelNumber = None
    modelDescription = None

    manufacturerNode = devNode.find("manufacturer", namespaces=namespaces)
    if manufacturerNode is not None:
        manufacturer = manufacturerNode.text

    modelNameNode = devNode.find("modelName", namespaces=namespaces)
    if modelNameNode is not None:
        modelName = modelNameNode.text

    modelNumberNode = devNode.find("modelNumber", namespaces=namespaces)
    if modelNumberNode is not None:
        modelNumber = modelNumberNode.text

    modelDescNode = devNode.find("modelDescription", namespaces=namespaces)
    if modelDescNode is not None:
        modelDescription = modelDescNode.text

    return devNode, urlBase, manufacturer, modelName, modelNumber, modelDescription


class UpnpRootDevice(UpnpDeviceBase):
    """
        The UPNP Root device is the base device for the hierarchy that is
        associated with a unique network devices location.  The :class:`UpnpRootDevice`
        and its subdevices are linked by thier location url.

        http://www.upnp.org/specs/arch/UPnP-arch-DeviceArchitecture-v1.0.pdf
    """

    MANUFACTURER = "unknown"
    MODEL_NUMBER = "unknown"
    MODEL_DESCRIPTION = "unknown"

    SERVICE_NAMES = []

    def __init__(self, device_detail: UpnpDeviceDetail, presence: Optional["UpnpPresence"] = None):
        """
            Creates a root device object.
        """
        super(UpnpRootDevice, self).__init__(device_detail)

        self._presence_ref = weakref.ref(presence) if presence is not None else None

        self._server = None        

        self._specVersion = None

        self._host = None
        self._ip_address = None
        self._routes = None
        self._primary_route = None

        self._auto_subscribe = False
        self._mode = None

        self._subscriptions: Dict[StrSvcType, Tuple[StrSvcId, datetime]] = {}
        self._sid_to_service_lookup: Dict[str, UpnpServiceProxy] = {}
        self._variables = {}
        self._subscription_scheduler_stop = threading.Event()
        self._subscription_scheduler_thread: Optional[threading.Thread] = None

        # The services whose subscriptions were dropped because the device became unavailable, they are
        # subscribed again when the device becomes available and auto-subscribe is on
        self._services_to_resubscribe: List[UpnpServiceProxy] = []

        # The SEQ of the last event notification accepted for each subscription, sid -> SEQ
        self._last_event_seq: Dict[str, int] = {}

        self._last_alive = datetime.min
        self._last_byebye = datetime.min
        self._available = False

        self._coordinator_ref = None
        self._basedevice_ref = None
        self._extid = None
        self._location = None
        self._configinfo = None
        self._deviceinfo = None

        return

    @property
    def available(self) -> bool:
        """
            Returns the status of the device.
        """
        return self._available

    @property
    def cachecontrol(self) -> str:
        """
            The cache control timeout for the device from the MSEARCH response.
        """
        return self._device_evidence.other.get("CACHE-CONTROL")

    @property
    def embedded_device_descriptions(self) -> List[EmbeddedDeviceDesc]:
        """
            Returns the list of descriptions for the embedded device that are declared for this root device.
        """
        dev_desc_list = []

        dev_desc_list = [devdesc for devdesc in self._device_description.deviceList]

        return dev_desc_list

    @property
    def embedded_devices(self) -> List[UpnpEmbeddedDevice]:
        """
            Returns the list of embedded devices that are declared for this root device.
        """
        devices_list = None

        devices = self._embedded_devices
        if devices is not None:
            devices_list = [dev for dev in devices.values()]

        return devices_list

    @property
    def ext(self) -> str:
        """
            Returns the EXT header reported by the device in the MSEARCH response, ``None`` when the
            device did not report one.
        """
        ext = self._device_evidence.other.get(MSearchKeys.EXT, None)
        return ext

    @property
    def extra(self) -> dict:
        """
            Returns a dictionary that contains the extra thirdparty headers attached to UPNP MSEARCH responses,
            the headers that are not standard SSDP headers.
        """
        extra = {}
        for hkey, hval in self._device_evidence.other.items():
            if str(hkey).upper() not in STANDARD_SSDP_HEADER_KEYS:
                extra[hkey] = hval
        return extra

    @property
    def IPAddress(self) -> str:
        """
            Returns the ip address of the root device that was found when the device responded with its MSEARCH response.
        """
        return self._ip_address

    @property
    def last_alive(self) -> datetime:
        """
            The datetime marker of the last time a UPNP alive or MSEARCH response was received
            from this device.
        """
        return self._last_alive

    @property
    def last_byebye(self) -> datetime:
        """
            The datetime marker of the last time a UPNP byebye was received from this device.
        """
        return self._last_byebye

    @property
    def location(self) -> str:
        """
            The location of the device as specified in the MSEARCH response.
        """
        locurl = self._device_evidence.location
        return locurl

    @property
    def mode(self) -> str:
        """
            The virtual mode assocatied with a device.  A device might present a different set of
            services depending on its current mode of operation.
        """
        return self._mode

    @property
    def modelName(self) -> Union[str, None]:
        """
            The model name of the device as found in the device description or None.
        """
        mname = None
        desc = self._device_description
        if desc is not None:
            mname = desc.modelName
        return mname

    @property
    def modelNumber(self )-> Union[str, None]:
        """
            The model number of the device as found in the device description or None.
        """
        mnumber = None
        desc = self._device_description
        if desc is not None:
            mnumber = desc.modelNumber
        return mnumber

    @property
    def presence(self) -> Optional["UpnpPresence"]:
        """
            Returns the presence object associated with the UPNP device.
        """
        return self._presence_ref() if self._presence_ref is not None else None

    @property
    def coordinator(self):
        """
            Returns the coordinator associated with this device if one is registered.
        """
        coord = None
        if self._coordinator_ref is not None:
            coord = self._coordinator_ref()
        return coord

    @property
    def basedevice(self):
        """
            Returns the landscape base device that this UPnP device extends.
        """
        basedev = None
        if self._basedevice_ref is not None:
            basedev = self._basedevice_ref()
        return basedev

    @property
    def primary_route(self):
        """
            Returns the primary rout for this UPNP devices.
        """
        return self._primary_route

    @property
    def routes(self) -> list:
        """
            A list of routes that can be used to communicate with the device.
        """
        return self._routes

    @property
    def server(self) -> str:
        """
            The 'SERVER' key specified in the MSEARCH response for this device.
        """
        return self._server

    @property
    def extid(self) -> str:
        """
            Returns the coordinator assigned identifier for this device.
        """
        return self._extid

    @property
    def device_location(self) -> str:
        """
            Returns the device location URL set during initialization.
        """
        return self._location

    @property
    def services(self) -> List[UpnpServiceProxy]:
        """
            List of service proxies associated with this device.
        """
        services_list = None

        services = self._services
        if services is not None:
            services_list = [svc for svc in services.values()]

        return services_list

    @property
    def serialNumber(self) -> str:
        """
            The serial number number of the device as found in the device description.
        """
        desc = self._device_description
        return desc.serialNumber

    @property
    def USN(self) -> str:
        """
            The USN identifier specified in the MSEARCH response for this device.
        """
        return self._device_evidence.usn

    @property
    def USN_DEV(self) -> str:
        """
            The device component of the USN identifier specified in the MSEARCH response for this device.
        """
        return self._device_evidence.usn_dev

    @property
    def USN_CLS(self) -> str:
        """
            The class component of the USN identifier specified in the MSEARCH response for this device.
        """
        return self._device_evidence.usn_cls

    def as_dict(self, brief=False) -> dict:
        """
            Returns a description of this device as a python dictionary.

            :param brief: A booliean value which indicates if a brief or full description is desired.

            :returns: The python dictionary description of the device.
        """
        dval = super(UpnpRootDevice, self).as_dict(brief=brief)
        dval["IPAddress"] = self.IPAddress
        dval["USN"] = self.USN
        dval["USN_DEV"] = self.USN_DEV
        dval["USN_CLS"] = self.USN_CLS
        return dval


    def events_subscribe(self, service: UpnpServiceProxy, renew: bool = False, timeout: Optional[float] = None) -> Union[Tuple[str, datetime], Tuple[None, None]]:
        """
            Creates a subscription to the events for a UPnP service.

            :param service: The :class:`UpnpServiceProxy` to subscribe to.
            :param renew: Indicates if the subscription is being renewed.  When the service has no
                          subscription yet, an initial subscription is made.
            :param timeout: Optional timeout in seconds for the subscription.

            :returns: ``(sid, expires)`` of the subscription or ``(None, None)`` if no subscription occurred.
        """

        sub_sid = None
        sub_expires = None
        existing_sub_sid = None
        existing_sub_expires = None

        if len(service.SERVICE_EVENT_VARIABLES) > 0:
            service_type = service.SERVICE_TYPE

            # The entry that is restored when the subscription attempt fails, so a failed renewal keeps
            # the subscription record and the scheduler retries the renewal
            restore_entry = None

            with self._device_lock:
                # Check if subscription already exists or is in progress
                if service_type in self._subscriptions:
                    existing_sub_sid, existing_sub_expires = self._subscriptions[service_type]
                    if existing_sub_sid == SUBSCRIPTION_IN_PROGRESS:
                        # Another thread is already attempting subscription
                        raise RuntimeError(f"Subscription to service {service_type} is already in progress")

                    # Check for valid existing subscription
                    if existing_sub_sid is not None and existing_sub_expires is not None:
                        # Check if existing subscription needs renewal
                        check_time = datetime.now() + timedelta(seconds=TIMEDELTA_RENEWAL_WINDOW)
                        if check_time <= existing_sub_expires and not renew:
                            # Return existing valid subscription
                            return existing_sub_sid, existing_sub_expires

                        restore_entry = (existing_sub_sid, existing_sub_expires)

                # Mark subscription as in progress to prevent race conditions
                self._subscriptions[service_type] = (SUBSCRIPTION_IN_PROGRESS, None)

            try:
                svckey = service.get_extension_key()
                if svckey not in self._services:
                    raise RuntimeError(f"Service with key '{svckey}' is not available on this device. Cannot subscribe to events.")
                target_service = self._services[svckey]

                if self.URLBase is None:
                    raise RuntimeError("URLBase is not set for device. Cannot construct subscription URL.")
                if target_service.eventSubURL is None:
                    raise RuntimeError(f"Service {svckey} has no eventSubURL. Cannot subscribe to events.")

                subscribe_url = urljoin(self.URLBase.rstrip("/") + "/", target_service.eventSubURL)
                if not is_url_on_host(subscribe_url, url_hostname(self.URLBase)):
                    raise RuntimeError(f"The eventSubURL '{target_service.eventSubURL}' of service {svckey} is on another host than the device ({self.URLBase}).")

                presence = self.presence
                if presence is None:
                    raise RuntimeError("Presence reference was lost.")

                device_ip = self._get_device_ip()

                custom_headers = self.get_custom_subscribe_headers()

                # A renewal needs the id of the existing subscription, the first subscription of a service
                # (such as one triggered from the auto-subscribe renewal path) is an initial subscription.
                # A subscription that has already expired is not renewed, a new subscription is made.
                previous_sid = None
                stale_sid = None
                if renew and existing_sub_sid is not None:
                    if existing_sub_expires is not None and existing_sub_expires <= datetime.now():
                        stale_sid = existing_sub_sid
                    else:
                        previous_sid = existing_sub_sid

                sub_sid, sub_expires = presence.service_subscribe(
                    device_ip,
                    subscribe_url,
                    timeout,
                    self.process_subscription_callback,
                    custom_headers=custom_headers,
                    sid=previous_sid,
                    renew=previous_sid is not None
                )

                if sub_sid is None and previous_sid is not None:
                    # The device refused to renew the existing subscription (it may have expired on the device
                    # side). Drop the stale identifier and subscribe afresh so event delivery is not lost.
                    stale_sid = previous_sid
                    previous_sid = None
                    restore_entry = None
                    with self._device_lock:
                        self._sid_to_service_lookup.pop(stale_sid, None)
                        self._unregister_subscription_mapping(stale_sid)
                    sub_sid, sub_expires = presence.service_subscribe(
                        device_ip,
                        subscribe_url,
                        timeout,
                        self.process_subscription_callback,
                        custom_headers=custom_headers
                    )

                with self._device_lock:
                    if sub_sid is not None:
                        replaced_sid = previous_sid if previous_sid is not None else stale_sid
                        if replaced_sid is not None and replaced_sid != sub_sid:
                            if replaced_sid in self._sid_to_service_lookup:
                                del self._sid_to_service_lookup[replaced_sid]
                            self._event_seq_table().pop(replaced_sid, None)
                            self._unregister_subscription_mapping(replaced_sid)
                        self._sid_to_service_lookup[sub_sid] = target_service
                        self._subscriptions[service_type] = (sub_sid, sub_expires)
                        # Register the subscription with the coordinator for proper callback routing
                        self._register_subscription_mapping(sub_sid)
                    else:
                        # Remove the placeholder entry if subscription failed
                        if service_type in self._subscriptions:
                            del self._subscriptions[service_type]

                if sub_sid is not None:
                    # The service keeps the details of its subscription, so it can be unsubscribed
                    target_service._update_subscription_details(sub_sid, sub_expires) # pylint: disable=protected-access

            except Exception:
                # Restore the previous subscription record when a renewal failed, so the scheduler retries
                # it, otherwise clean up the placeholder entry
                with self._device_lock:
                    if restore_entry is not None:
                        self._subscriptions[service_type] = restore_entry
                    elif service_type in self._subscriptions:
                        del self._subscriptions[service_type]
                raise

        return sub_sid, sub_expires

    def events_unsubscribe(self, service: UpnpServiceProxy, subscription_id: Optional[str] = None):
        """
            Unsubscribes from the events for a UPnP service.

            :param service: The :class:`UpnpServiceProxy` to unsubscribe from.
            :param subscription_id: Optional explicit subscription ID to unsubscribe.  Defaults to the
                                    subscription of the service.
        """

        if len(service.SERVICE_EVENT_VARIABLES) > 0:
            # Get subscription ID before clearing the service subscription
            if subscription_id is None:
                subscription_id = service.subscription_id

            if subscription_id is None:
                with self._device_lock:
                    svc_type = service.SERVICE_TYPE
                    if svc_type in self._subscriptions:
                        table_sid, _ = self._subscriptions[svc_type]
                        if is_subscription_sid(table_sid):
                            subscription_id = table_sid

            presence = self.presence
            if presence is None:
                raise RuntimeError("Presence reference was lost.")

            if subscription_id is None:
                # Nothing to unsubscribe; ensure local state is cleared and exit early.
                service.invalidate_subscription()
                with self._device_lock:
                    svc_type = service.SERVICE_TYPE
                    if svc_type in self._subscriptions:
                        self._subscriptions[svc_type] = (None, None)
                return

            device_ip = self._get_device_ip()

            if self.URLBase is None:
                raise RuntimeError("URLBase is not set for device. Cannot construct subscription URL.")
            if service.eventSubURL is None:
                raise RuntimeError(f"Service {service.SERVICE_TYPE} has no eventSubURL. Cannot unsubscribe from events.")
                
            subscribe_url = urljoin(self.URLBase.rstrip("/") + "/", service.eventSubURL)
            if not is_url_on_host(subscribe_url, url_hostname(self.URLBase)):
                raise RuntimeError(f"The eventSubURL '{service.eventSubURL}' of service {service.SERVICE_TYPE} is on another host than the device ({self.URLBase}).")

            custom_headers = self.get_custom_subscribe_headers()
            presence.service_unsubscribe(device_ip, subscribe_url, subscription_id, custom_headers=custom_headers)
            service.invalidate_subscription()

            with self._device_lock:
                if subscription_id in self._sid_to_service_lookup:
                    del self._sid_to_service_lookup[subscription_id]
                self._event_seq_table().pop(subscription_id, None)
                self._unregister_subscription_mapping(subscription_id)

                svc_type = service.SERVICE_TYPE
                if svc_type in self._subscriptions:
                    self._subscriptions[svc_type] = (None, None)

        return

    subscribe_to_events = events_subscribe
    unsubscribe_to_events = events_unsubscribe

    def set_presence(self, presence: "UpnpPresence"):
        """
            Sets the presence object for this device.
            
            :param presence: The UpnpPresence object to associate with this device.
        """
        self._presence_ref = weakref.ref(presence)
        return

    def _get_device_ip(self) -> Optional[str]:
        """
            Returns the IP address of the device that is used to communicate with it, the IP address of
            the primary route, or the IP address that the device was found at.
        """
        device_ip = None

        if self._primary_route is not None and MSearchRouteKeys.IP in self._primary_route:
            device_ip = self._primary_route[MSearchRouteKeys.IP]
        else:
            device_ip = self.IPAddress

        return device_ip

    def get_custom_subscribe_headers(self) -> Optional[Dict[str, str]]:
        """
            An override-able method that allows for customization of the subscribe headers.
        """
        return None

    def lookup_embedded_device(self, device_type: str) -> Union[UpnpEmbeddedDevice, None]:
        """
            Looks up an embedded device by its device type identifier.

            :param device_type: The device type identifier of the embedded device to find.

            :returns: The specified UpnpEmbeddedDevice or None
        """
        device = None

        self._device_lock.acquire()
        try:
            device = self._embedded_devices.get(device_type)
        finally:
            self._device_lock.release()

        return device

    def mark_alive(self):
        """
        Mark the device as alive and update the last seen timestamp.
        """

        resubscribe_services = []
        restart_eventing = False

        self._device_lock.acquire()
        try:
            self._last_alive = datetime.now()

            # A device that comes back after it became unavailable gets its eventing back when
            # auto-subscribe is on: the subscriptions that were dropped are made again and the
            # renewal scheduler is restarted
            if not self._available and self._auto_subscribe:
                restart_eventing = True
                resubscribe_services = list(self._services_to_resubscribe)
                self._services_to_resubscribe = []

            self._available = True
        finally:
            self._device_lock.release()

        if restart_eventing:
            for svc in resubscribe_services:
                try:
                    self.events_subscribe(svc)
                except Exception:  # pylint: disable=broad-exception-caught
                    # The renewal scheduler and the auto-subscribe of the evented variables retry the
                    # subscription, the device stays available
                    logger.warning("Re-subscribing to service {} after the device became available failed:{}{}".format(
                        svc.SERVICE_TYPE, os.linesep, traceback.format_exc()))

            self._start_subscription_scheduler()

        return
    
    def initialize(self, coord_ref: weakref.ReferenceType, basedevice_ref: weakref.ReferenceType, extid: str, location: str, configinfo: dict, deviceinfo: dict):
        """
            Initializes the device with coordinator and landscape references.

            :param coord_ref: Weak reference to the coordinator managing this device.
            :param basedevice_ref: Weak reference to the landscape device this UPnP device extends.
            :param extid: The identifier associated with this device instance.
            :param location: The location URL for the device description.
            :param configinfo: Configuration information for the device.
            :param deviceinfo: Device discovery information.
        """

        self._coordinator_ref = coord_ref
        self._basedevice_ref = basedevice_ref
        self._extid = extid
        self._location = location
        self._configinfo = configinfo
        self._deviceinfo = deviceinfo

        if MSearchKeys.IP in deviceinfo:
            self._ip_address = deviceinfo[MSearchKeys.IP]

        if MSearchKeys.ROUTES in deviceinfo:
            routes_dict = deviceinfo[MSearchKeys.ROUTES]
            self._routes = list(routes_dict.values())

            if len(self._routes) > 0:
                self._primary_route = self._routes[0]

        # Update DeviceEvidence
        usn = deviceinfo.get("USN")
        if usn is None:
            usn_dev = deviceinfo.get(MSearchKeys.USN_DEV)
            usn_cls = deviceinfo.get(MSearchKeys.USN_CLS)
            if usn_dev and usn_cls:
                usn = f"{usn_dev}::{usn_cls}"
            elif usn_dev:
                usn = usn_dev
            else:
                usn = self._device_evidence.usn

        status = deviceinfo.get("NTS", self._device_evidence.status)
        server = deviceinfo.get("SERVER", self._device_evidence.server)

        new_evidence = DeviceEvidence(
            usn=usn,
            status=status,
            server=server,
            location=location,
            ip=self._ip_address or self._device_evidence.ip,
            other=deviceinfo,
            presence=self.presence
        )

        self._device_lock.acquire()
        try:
            self._device_evidence = new_evidence
        finally:
            self._device_lock.release()

        return

    def mark_byebye(self):
        """
        Mark the device as unavailable due to a byebye notification.
        """

        self.mark_unavailable(reason="byebye", byebye=True)

        return

    def mark_unavailable(self, reason: str="mark_unavailable", byebye: bool=False):
        """
            :param byebye: Indicates this method is being called from 'mark_byebye' as a result
                           of a byebye message being received.
        """

        subscription_ids = []
        additional_sids: List[str] = []
        stop_scheduler = self._subscription_scheduler_thread is not None

        self._device_lock.acquire()
        try:
            if byebye:
                self._last_byebye = datetime.now()

            if self._available:

                basedev = self.basedevice
                device_identity = basedev.identity if basedev is not None else self.USN_DEV

                self._available = False
                stop_scheduler = True

                additional_sids = [sid for sid in self._sid_to_service_lookup.keys()]
                subscription_type_list = [st for st in self._subscriptions.keys()]

                for svc_type in subscription_type_list:
                    sub_sid, _ = self._subscriptions[svc_type]

                    svc_obj = self._sid_to_service_lookup.get(sub_sid)

                    if svc_obj is not None:
                        if svc_obj not in self._services_to_resubscribe:
                            self._services_to_resubscribe.append(svc_obj)

                        # Call notify_byebye on each service object so we can mark all the
                        # references to variables as expired.
                        svc_obj.invalidate_subscription()

                    # Since we got a byebye, remove the subscription information
                    dbgmsg = "Removing subscription for device {} service {}, because of {}.".format(
                        device_identity, svc_type, reason
                    )
                    logger.debug(dbgmsg)
                    self._unregister_subscription_mapping(sub_sid)
                    if is_subscription_sid(sub_sid):
                        subscription_ids.append(sub_sid)
                        if sub_sid in self._sid_to_service_lookup:
                            del self._sid_to_service_lookup[sub_sid]
                    del self._subscriptions[svc_type]

                self._sid_to_service_lookup.clear()
                self._event_seq_table().clear()

        finally:
            self._device_lock.release()

        if stop_scheduler:
            self._stop_subscription_scheduler()

        cleanup_ids = list(set(subscription_ids + additional_sids))
        if len(cleanup_ids) > 0:
            self._cleanup_presence_callbacks(cleanup_ids)

        return

    def process_subscription_callback(self, sender_ip, sid: str, headers: dict, body: Union[str, bytes]):
        """
            This is used by the subscription callback thread to handoff work packets to the a worker thread
            and completes the processing of the subscription callback and routing to a UpnpRootDevice and
            UpnpServiceProxy instance.

            :param sender_ip: The IP address of the entity sending the update
            :param sid: The Subscription ID (sid) associated with the subscription callback
            :param headers: The HTTP headers contained in the callback response.
            :param body: The body content of the HTTP subscription callback.
        """
        # pylint: disable=unused-argument

        # Event notifications are only accepted from the device that the subscription was made with
        device_ip = self._get_device_ip()
        if device_ip is not None and sender_ip != device_ip:
            logger.warning("Ignoring an event notification for sid={} from {}, the device is at {}.".format(
                sid, sender_ip, device_ip))
            return

        coord = self.coordinator
        if coord is not None:
            coord.capture_subscription_callback(sender_ip, headers, body)

        service = None
        event_seq = parse_event_seq(headers)
        stale_seq = None

        self._device_lock.acquire()
        try:
            if sid in self._sid_to_service_lookup:
                service = self._sid_to_service_lookup[sid]

                # The SEQ of the events of a subscription increases, an event with a SEQ that is not newer than the
                # last accepted event is a replay or arrived out of order and is dropped
                if event_seq is not None:
                    last_seq = self._event_seq_table().get(sid, None)
                    if last_seq is not None and not is_newer_event_seq(event_seq, last_seq):
                        stale_seq = last_seq
                        service = None
                    else:
                        self._event_seq_table()[sid] = event_seq
        finally:
            self._device_lock.release()

        if stale_seq is not None:
            logger.warning("Ignoring an event notification for sid={} from {} with SEQ={}, the last event had SEQ={}.".format(
                sid, sender_ip, event_seq, stale_seq))

        if service is not None:
            docTree = ElementTree(xml_fromstring(body))

            psetNode = docTree.getroot()

            if psetNode is not None and psetNode.tag == "{%s}propertyset" % NS_UPNP_EVENT:
                propertyNodeList = psetNode.findall("{%s}property" % NS_UPNP_EVENT)

                service._update_event_variables(sender_ip, self.USN_DEV, propertyNodeList) # pylint: disable=protected-access

        return
    
    def _event_seq_table(self) -> Dict[str, int]:
        """
            Gets the table of the SEQ of the last event accepted for each subscription.  The caller holds the
            device lock.  The table is created when it is missing, for devices built without the constructor.

            :returns: The table, sid -> SEQ.
        """
        seq_table = self.__dict__.get("_last_event_seq", None)
        if seq_table is None:
            seq_table = {}
            self._last_event_seq = seq_table

        return seq_table

    def _register_subscription_mapping(self, sid: str):
        """
            Registers the subscription with the coordinator so callbacks can be routed.
        """
        return

    def _unregister_subscription_mapping(self, sid: str):
        """
            Unregisters the subscription from the coordinator so stale entries are removed.
        """
        return

    def query_device_description(self):
        """
            Queries the UPnP device for its description.
        """
        desc = device_description_load(self.location)
        return desc

    def record_description(self, ip_addr: str, urlBase: str, manufacturer: str, modelName: str, docTree: ElementTree, devNode: Element, namespaces: dict, upnp_recording: bool = False):
        """
            Records the device description.

            :param ip_addr: The IP address of the device.
            :param urlBase: The URLBase for the device.
            :param manufacturer: The manufacturer of the device.
            :param modelName: The model name of the device.
            :param docTree: The XML ElementTree of the device description.
            :param devNode: The device XML element.
            :param namespaces: The namespaces used in the XML.
            :param upnp_recording: Whether UPnP recording is enabled.
        """
        if upnp_recording:
            logger.debug("Recording description for device %s at %s", modelName, ip_addr)
        return

    def refresh_description(self, ip_addr: str, factory: "UpnpDeviceFactory", docTree: Element, namespaces: dict = None):
        """
            Refreshes the device description from the XML description.

            :param ip_addr: The IP address of the device.
            :param factory: The UpnpDeviceFactory instance.
            :param docTree: The root XML element of the device description.
            :param namespaces: The namespaces used in the XML.
        """
        if namespaces is None:
            namespaces = {"": UPNP_DEVICE1_NAMESPACE}

        from ccai.interop.protocols.upnp.mapping.devicedetailmapper import DeviceDetailMapper

        # We need specVersion from the root element
        specVersion, _ = DeviceDetailMapper.read_spec_version_and_manufacturer(docTree, namespaces)

        # docTree here is the root element (per UpnpCoordinator call)
        device_desc = DeviceDetailMapper.create_root_device_description(docTree, namespaces, specVersion, locationURL=self._location)

        self._device_lock.acquire()
        try:
            self._device_description = device_desc
            self._ip_address = ip_addr
            self._urlBase = device_desc.baseURL
        finally:
            self._device_lock.release()

        # Re-assemble device (services, embedded devices)
        self.assemble_device(factory)

        return

    def set_auto_subscribe(self, val, factory: Optional["UpnpDeviceFactory"] = None):
        """
        Enable or disable automatic service subscriptions.
        """

        if val:
            self._auto_subscribe = True
            self.subscribe_to_all_services(factory)
            self._start_subscription_scheduler()
        else:
            self._auto_subscribe = False
            self._stop_subscription_scheduler()
            self._unsubscribe_all_services()

        return

    def subscribe_to_all_services(self, factory: Optional["UpnpDeviceFactory"] = None):
        """
            The 'subscribe_to_all_services' method is overriden by derived objects in order
            to allow for bulk subscription to device services.

            ..note: Use with caution, if auto_subscribe is turned on, subscriptions are automatically
            created when the values of variables are attempted to be consumed via 'wait_for_value' and
            'wait_for_update'
        """

        for svc_name in self.SERVICE_NAMES:
            svc = self.lookup_service(svc_name, allow_none=True, factory=factory)
            if svc is not None:
                try:
                    self.subscribe_to_events(svc)
                except Exception:  # pylint: disable=broad-exception-caught
                    errmsg = traceback.format_exc()
                    logger.debug(errmsg)
            else:
                errmsg = "Lookup service failed for mfg={} svc={}".format(self.MANUFACTURER, svc_name)
                logger.debug(errmsg)

        return

    def _cleanup_presence_callbacks(self, subscription_ids: List[str]):
        """
            Remove subscription callbacks from the presence object without contacting the device.
        """
        presence = self.presence
        if presence is None:
            return

        for sid in subscription_ids:
            try:
                presence.discard_subscription_callback(sid)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Failed to discard subscription callback sid=%s", sid)

        return

    def _find_service_for_subscription(self, service_type: StrSvcType, sid: Optional[str]) -> Optional[UpnpServiceProxy]:
        """
            Locate the service proxy associated with a subscription entry.
        """
        service = None

        self._device_lock.acquire()
        try:
            if sid is not None and sid in self._sid_to_service_lookup:
                service = self._sid_to_service_lookup[sid]
            else:
                for svc_obj in self._services.values():
                    if svc_obj.SERVICE_TYPE == service_type:
                        service = svc_obj
                        break
        finally:
            self._device_lock.release()

        return service

    def _compute_scheduler_wait(self) -> float:
        """
            Determine how long the scheduler should wait before checking subscriptions again.
        """

        wait_seconds = TIMEDELTA_RENEWAL_WINDOW
        now = datetime.now()

        self._device_lock.acquire()
        try:
            if not self._auto_subscribe or len(self._subscriptions) == 0:
                wait_seconds = TIMEDELTA_RENEWAL_WINDOW
            else:
                for _, (_, sub_expires) in self._subscriptions.items():
                    if sub_expires is None:
                        wait_seconds = min(wait_seconds, TIMEDELTA_RENEWAL_WINDOW / 2)
                        continue

                    renew_in = (sub_expires - now).total_seconds() - TIMEDELTA_RENEWAL_WINDOW
                    if renew_in < 0:
                        renew_in = 0

                    wait_seconds = min(wait_seconds, max(renew_in, 1.0))
        finally:
            self._device_lock.release()

        return max(wait_seconds, 1.0)

    def _renew_subscriptions(self):
        """
            Iterate through active subscriptions and renew them ahead of expiry.
        """
        renew_targets: List[Tuple[StrSvcType, str, datetime, UpnpServiceProxy]] = []

        now = datetime.now()
        self._device_lock.acquire()
        try:
            if not self._auto_subscribe or not self._available:
                return

            for svc_type, (sid, expires) in self._subscriptions.items():
                if sid is None or expires is None:
                    continue

                if now + timedelta(seconds=TIMEDELTA_RENEWAL_WINDOW) >= expires:
                    svc_obj = self._find_service_for_subscription(svc_type, sid)
                    if svc_obj is not None:
                        renew_targets.append((svc_type, sid, expires, svc_obj))
        finally:
            self._device_lock.release()

        for svc_type, sid, expires, svc_obj in renew_targets:
            try:
                logger.debug(
                    "Renewing subscription sid=%s svc=%s (expires %s)", sid, svc_type, expires.isoformat()
                )
                svc_obj.renew_subscription()
            except Exception:  # pylint: disable=broad-exception-caught
                # The subscription record is kept, the scheduler retries the renewal on its next pass
                logger.warning("Failed to renew subscription sid=%s svc=%s, the renewal is retried:%s%s",
                               sid, svc_type, os.linesep, traceback.format_exc())

        return

    def _start_subscription_scheduler(self):
        """
            Start the lightweight scheduler that keeps subscriptions renewed.
        """
        self._device_lock.acquire()
        try:
            if self._subscription_scheduler_thread is not None and self._subscription_scheduler_thread.is_alive():
                return

            self._subscription_scheduler_stop.clear()

            scheduler_thread = threading.Thread(
                name=f"UpnpRootDevice-SubscriptionScheduler-{self.extid}",
                target=self._subscription_scheduler_loop,
                daemon=True
            )
            self._subscription_scheduler_thread = scheduler_thread
            scheduler_thread.start()
        finally:
            self._device_lock.release()

        return

    def _stop_subscription_scheduler(self):
        """
            Stop the subscription renewal scheduler.
        """
        scheduler_thread = None

        self._device_lock.acquire()
        try:
            self._subscription_scheduler_stop.set()
            scheduler_thread = self._subscription_scheduler_thread
            self._subscription_scheduler_thread = None
        finally:
            self._device_lock.release()

        if scheduler_thread is not None and scheduler_thread.is_alive():
            scheduler_thread.join(timeout=5.0)

        return

    def _subscription_scheduler_loop(self):
        """
            Loop that periodically checks subscriptions and renews them.
        """
        while not self._subscription_scheduler_stop.is_set():
            wait_time = self._compute_scheduler_wait()
            self._subscription_scheduler_stop.wait(wait_time)
            if self._subscription_scheduler_stop.is_set():
                break

            try:
                self._renew_subscriptions()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Subscription scheduler encountered an error.")

        return

    def _unsubscribe_all_services(self):
        """
            Unsubscribe from all known services and clear subscription tracking.
        """
        subscription_entries: List[Tuple[StrSvcType, Optional[str]]] = []

        self._device_lock.acquire()
        try:
            subscription_entries = [(svc_type, sid) for svc_type, (sid, _) in self._subscriptions.items()]
        finally:
            self._device_lock.release()

        for svc_type, sid in subscription_entries:
            svc_obj = self._find_service_for_subscription(svc_type, sid)
            if svc_obj is None:
                continue

            if is_subscription_sid(sid):
                try:
                    self.events_unsubscribe(svc_obj, subscription_id=sid)
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.debug("Failed to unsubscribe sid=%s svc=%s", sid, svc_type)
            else:
                svc_obj.invalidate_subscription()

        subscription_ids = [sid for _, sid in subscription_entries if is_subscription_sid(sid)]
        self._cleanup_presence_callbacks(subscription_ids)

        self._device_lock.acquire()
        try:
            self._subscriptions.clear()
            self._sid_to_service_lookup.clear()
        finally:
            self._device_lock.release()

        return

    def switch_modes(self, mode: str):
        """
            Called to trigger the switching of a devices mode of operation.  This function is
            device specific and needs to be overloaded by custom UPNP device implementations.
        """
        self._mode = mode
        raise NotImplementedError("UpnpRootDevice.switchModes must be overloaded by custom UPNP devices.") from None

    def to_json(self, brief=False) -> str:
        """
            Returns a description of this device in JSON format.

            :param brief: A booliean value which indicates if a brief or full description is desired.

            :returns: The JSON description of the device.
        """
        json_str = super(UpnpRootDevice, self).to_json(brief=brief)
        return json_str

    def _enhance_device_detail(self):
        """
            Can be implemented by custom devices in order to be able query for and enhance a devices
            information during the device update process.
        """
        # pylint: disable=no-self-use
        return

    def _locked_populate_embedded_devices(self, factory: "UpnpDeviceFactory", description: EmbeddedDeviceDesc):
        """
            Called in order to process embedded device descriptions and to instantiate embedded device instances.

            NOTE: This method should be called with the device lock held.
        """
        # Note: Lock ownership verification removed as _is_owned() is a private method
        # that may not be available in all Python versions. Callers must ensure proper locking.
            
        for deviceInfo in description.deviceList:

            devkey = deviceInfo.get_extension_key()

            if devkey not in self._embedded_devices:
                dev_inst = factory.create_embedded_device_instance(deviceInfo)
                self._embedded_devices[devkey] = dev_inst
                self._populate_services_descriptions(deviceInfo)
            else:
                dev_inst = self._embedded_devices[devkey]

            dev_inst.update_description(self._host, self._urlBase, deviceInfo)
        return

    def _locked_process_urlbase_node(self, urlBaseNode: Element, namespaces: Optional[dict] = None):
        """
            Called in order to process the base url information from the device description.

            :param urlBaseNode: The XML Element node that contains the urlBaseNode information.
            :param namespaces: A dictionary of namespaces to use when processing the device description.

            NOTE: This method should be called with the device lock held.
        """
        # Note: Lock ownership verification removed as _is_owned() is a private method
        # that may not be available in all Python versions. Callers must ensure proper locking.
            
        # pylint: disable=unused-argument

        if urlBaseNode.text is not None:
            self._urlBase = urlBaseNode.text.rstrip("/")
        else:
            self._urlBase = ""
        return

    def _matches_model_name(self, modelName: str) -> bool:
        """
            Method used to determine if the modelName passed matches the model name of this device.

            :param modelName: The modelName to evaluate for matching with this device.
        """
        matches = False
        if self.modelName == modelName:
            matches = True

        return matches

    def _matches_model_number(self, modelNumber: str)-> bool:
        """
            Method used to determine if the modelNumber passed matches the model number of this device.

            :param modelNumber: The modelNumber to evaluate for matching with this device.
        """
        matches = False
        if self.modelNumber == modelNumber:
            matches = True

        return matches


    def __str__(self):
        """
            Returns a brief description of the device as a string.
        """
        model_name = self.modelName if self.modelName is not None else "<unknown>"
        rtnstr = "%s: USN:%s IP=%s" % (model_name, self.USN, self.IPAddress)
        return rtnstr
