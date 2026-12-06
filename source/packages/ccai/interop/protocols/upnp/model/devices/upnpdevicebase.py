"""
    .. module:: upnpdevice
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Module containing the :class:`UpnpDevice` class and associated diagnostic.
    
    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
    
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Dict, List, Optional, Union, TYPE_CHECKING

from ccai.xmodules.xlogging.enhancedloggers import getEnhancedLogger
import threading
import weakref

import requests

from ccai.interop.protocols.upnp.constants import UPNP_HEADERS
from ccai.interop.protocols.upnp.origin import is_url_on_host, url_hostname
from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail

from ccai.interop.protocols.upnp.upnperrors import UpnpServiceNotAvailableError

from ccai.interop.protocols.upnp.model.services.upnpserviceproxy import UpnpServiceProxy

from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
from ccai.interop.protocols.upnp.model.description.basic1devicedesc import Basic1DeviceDesc
from ccai.interop.protocols.upnp.model.description.embeddeddevicedesc import EmbeddedDeviceDesc
from ccai.interop.protocols.upnp.model.description.servicedesc import ServiceDesc


# Types imported only for type checking purposes
if TYPE_CHECKING:
    from ccai.interop.protocols.upnp.model.devices.upnpdevicefactory import UpnpDeviceFactory


logger = getEnhancedLogger()


class UpnpDeviceBase:
    """
        The UPNP Root device is the base device for the hierarchy that is
        associated with a unique network devices location.  The :class:`RootDevice`
        and its subdevices are linked by thier location url.

        http://www.upnp.org/specs/arch/UPnP-arch-DeviceArchitecture-v1.0.pdf
    """

    MANUFACTURER = "unknown"
    MODEL_NUMBER = "unknown"
    MODEL_DESCRIPTION = "unknown"

    def __init__(self, device_detail: UpnpDeviceDetail):
        """
            Creates a root device object.
        """
        super(UpnpDeviceBase, self).__init__()

        self._device_detail = device_detail
        self._device_description = device_detail.description
        self._device_evidence = device_detail.evidence

        if self.device_description.manufacturer is not None:
            self.MANUFACTURER = self.device_description.manufacturer
        
        if self.device_description.modelNumber is not None:
            self.MODEL_NUMBER = self.device_description.modelNumber

        if self.device_description.modelDescription is not None:
            self.MODEL_DESCRIPTION = self.device_description.modelDescription

        self._host = None
        self._urlBase: str = None

        self._device_lock = threading.RLock()

        self._embedded_devices = {}
        
        self._services_descriptions = {}
        self._services = {}
        
        # We must have an initial device description in order to be able to create a
        # device instance.   Processes the serviceList and deviceList in the device
        # description to populate the service description and embedded device description
        # lookup tables.
        self._service_descriptions = {}
        serviceList = self._device_description.serviceList
        if serviceList is not None:
            for serviceInfo in serviceList:
                svckey = serviceInfo.get_extension_key()
                self._service_descriptions[svckey] = serviceInfo

        self._embedded_device_descriptions = {}
        deviceList = self._device_description.deviceList
        if deviceList is not None:
            for deviceInfo in self._device_description.deviceList:
                devkey = deviceInfo.get_extension_key()
                self._embedded_device_descriptions[devkey] = deviceInfo

        return

    @property
    def device_description(self) -> Union[Basic1DeviceDesc, None]:
        """
            Returns the device description from the UPNP device.
        """
        return self._device_description

    @property
    def device_detail(self) -> UpnpDeviceDetail:
        """
            Returns the device detail object that contains the device description and evidence.
        """
        return self._device_detail

    @property
    def device_evidence(self) -> DeviceEvidence:
        """
            Returns the device evidence from the UPNP device.
        """
        return self._device_evidence

    @property
    def host(self) -> str:
        """
            Returns the host associated with the UPNP device.
        """
        return self._host

    @property
    def services(self) -> List[UpnpServiceProxy]:
        """
            Returns a list of service proxies associated with the UPNP device.
        """
        service_list = None

        self._device_lock.acquire()
        try:
            service_list = [svc for svc in self._services.values()]
        finally:
            self._device_lock.release()

        return service_list

    @property
    def services_descriptions(self):
        """
            Returns a table of service descriptions associated with the UPNP device.
        """
        return self._services_descriptions

    @property
    def URLBase(self) -> str:
        """
            Returns the base URL for the UPNP device that is used with any relative URLs in devices or service
            description documents.
        """
        return self._urlBase

    def as_dict(self, brief=False):
        """
            Creates a dictionary description of the device and its sub devices and services.
        """
        rtnval = None
        
        self._device_lock.acquire()
        try:
            rtnval = self._device_description.as_dict(brief=brief)
        finally:
            self._device_lock.release()

        return rtnval

    def assemble_device(self, factory: "UpnpDeviceFactory"):
        """
            Assembles any additional information needed for the device to transition to an operational state.  This is
            called after the device has been created and the root device description has been loaded.  The root device
            description contains brief information about services so it is necessary to formalize a way to take a device
            with incomplete information and retrieve the extended information needed for full operation.

            :param factory: The UpnpDeviceFactory that is used to create the device.
        """
        
        # When we enhance the device, we go out and retrieve the service descriptions and populate the
        # service descriptions table.  We also populate the embedded device descriptions table.
        self._populate_services_descriptions(self._device_description)

        if self._device_description.deviceList is not None:
            for device_desc in self._device_description.deviceList:
                self._populate_embedded_device_descriptions(factory, device_desc)

        return

    def get_service_description(self, serviceType: str, extra_headers: Optional[Dict[str, str]] = None) -> ServiceDesc:
        """
            Gets the service description for the specified service type.

            :param serviceType: The service type to lookup the service description for.
            :param extra_headers: Optional extra headers to include in the request.

            :returns: Returns the description information for the service type if found or None if not found.
            
            :raises ValueError: If URLBase is not set for the device.
        """
        svc_desc = None

        for nxtsvc in self._device_description.serviceList:
            if nxtsvc.serviceType == serviceType:
                if self.URLBase is None:
                    raise ValueError("URLBase must be set for the device before retrieving service descriptions.")
                
                fullurl = self.URLBase.rstrip("/") + "/" + nxtsvc.SCPDURL.lstrip("/")

                headers = {
                    "User-Agent": UPNP_HEADERS.USER_AGENT
                }

                if extra_headers is not None:
                    headers.update(extra_headers)

                resp: requests.Response = requests.get(fullurl, headers=headers, timeout=30)
                if resp.status_code == 200:
                    svc_content = resp.text
                    svc_desc = ServiceDesc.process_service_description(svc_content)
                    break

        return svc_desc

    def lookup_service(self, service_key: str, allow_none: bool=False, factory: Optional["UpnpDeviceFactory"] = None) -> Union[UpnpServiceProxy, None]:
        """
            Looks up a service proxy using the service key specified.

            :param service_key: The key identifying the service to lookup.
            :param allow_none: If ``True``, no exception is raised when the service cannot be found.
            :param factory: Optional factory used to create a service instance when one does not exist.

            :returns: The service proxy for the provided key or ``None``.
        """
        svc = None

        self._device_lock.acquire()
        try:
            if service_key in self._services:
                svc = self._services[service_key]

            elif factory is not None and service_key in self._service_descriptions:
                svc_desc = self._service_descriptions[service_key]

                # Check again if another thread created the service while we were waiting
                if service_key in self._services:
                    svc = self._services[service_key]
                else:
                    # Create device reference while lock is held to ensure consistency
                    device_ref = weakref.ref(self)
                    # Release lock during service creation to avoid potential deadlocks
                    self._device_lock.release()
                    try:
                        temp_svc = factory.create_service_instance(svc_desc, device_ref)
                    finally:
                        self._device_lock.acquire()

                    # Double-check pattern: verify the service wasn't created by another thread
                    # while we were creating our instance
                    if service_key in self._services:
                        # Another thread beat us to it, use their instance
                        svc = self._services[service_key]
                        # Our temp_svc will be garbage collected automatically
                    elif temp_svc is not None:
                        # We successfully created the service, store it
                        self._services[service_key] = temp_svc
                        svc = temp_svc
        finally:
            self._device_lock.release()

        if svc is None and not allow_none:
            errmsg = "The service service_key={} was not found or is not available.".format(service_key)
            raise UpnpServiceNotAvailableError(501, errmsg)

        return svc

    def to_json(self, brief=False):
        """
            Creates a json description of the device and its sub devices and services.
        """
        rtnval = None
        
        self._device_lock.acquire()
        try:
            rtnval = self._device_description.to_json(brief=brief)
        finally:
            self._device_lock.release()

        return rtnval

    def _populate_embedded_device_descriptions(self, factory: "UpnpDeviceFactory", device_description: EmbeddedDeviceDesc):
        """
            Takes in a device description and processes it for embedded devices.

            :param factory: The :class:`UpnpDeviceFactory` used to instantiate embedded devices when the
                            UPNP device description is processed.
            :param device_description: The :class:`EmbeddedDeviceDesc` object describing the embedded device.
        """
        devkey = device_description.get_extension_key()
        
        dev_instance: "UpnpDeviceBase" = factory.create_embedded_device_instance(device_description)

        self._device_lock.acquire()
        try:
            if devkey not in self._embedded_device_descriptions:
                self._embedded_device_descriptions[devkey] = device_description

            self._embedded_devices[devkey] = dev_instance
        finally:
            self._device_lock.release()

        dev_instance.assemble_device(factory)

        return

    def _populate_services_descriptions(self, device_description: Basic1DeviceDesc):
        """
            Takes in a device description and processes it for service descriptions.

            :param device_description: The Basic1DeviceDesc object that contains information about the device and its services. This could be the
                                       root device description or an embedded device description.

        """

        service_descriptions = {}

        if device_description.serviceList is None:
            return

        # pylint: disable=protected-access
        for serviceInfo in device_description.serviceList:

            service_url = serviceInfo.SCPDURL
            if service_url is None:
                logger.warning("Service %s has no SCPDURL, skipping service description retrieval", 
                             serviceInfo.serviceId)
                continue
                
            if not service_url.startswith("http"):
                if self._urlBase is None:
                    raise ValueError("The URLBase for the device must be set before processing service descriptions.")

                # Handle relative URL construction more carefully
                # Remove leading slashes but preserve the original if it was just "/"
                if service_url == "/":
                    # Root path is valid, use it as-is
                    clean_service_url = ""
                else:
                    clean_service_url = service_url.lstrip("/")
                    
                # Check if we have a valid path after cleaning
                if not clean_service_url and service_url != "/":
                    logger.warning("Service %s has invalid SCPDURL '%s', skipping service description retrieval", 
                                 serviceInfo.serviceId, service_url)
                    continue
                    
                # Construct the full URL
                base_url = self._urlBase.rstrip("/")
                if clean_service_url:
                    service_url = f"{base_url}/{clean_service_url}"
                else:
                    # Handle root path case - ensure trailing slash for root path
                    service_url = f"{base_url}/"

            # An absolute SCPDURL must stay on the device's host
            if not is_url_on_host(service_url, url_hostname(self._urlBase)):
                logger.warning("Service %s has an SCPDURL '%s' on another host than the device (%s), skipping service description retrieval",
                               serviceInfo.serviceId, service_url, self._urlBase)
                continue

            # Process both relative and absolute URLs
            try:
                svc_desc_resp: requests.Response = requests.get(service_url, timeout=30)
                svc_desc_resp.raise_for_status()  # Raises HTTPError for bad HTTP status codes
                
                # If we were able to obtain the service description document, then we can process it in order to
                # get the extended service description information needed to lookup any pre-existing code generated
                # service interop proxy classes.
                svckey = serviceInfo.get_extension_key()
                
                try:
                    service_descriptions[svckey] = ServiceDesc.process_service_description(svc_desc_resp.text)
                except Exception as parse_err:
                    logger.warning("Failed to parse service description for service %s at URL %s: %s", 
                                 serviceInfo.serviceId, service_url, str(parse_err))
                    # Continue processing other services even if one fails to parse
                    
            except requests.exceptions.Timeout:
                logger.warning("Timeout retrieving service description for service %s at URL %s", 
                             serviceInfo.serviceId, service_url)
            except requests.exceptions.HTTPError as http_err:
                logger.warning("HTTP error retrieving service description for service %s at URL %s: %s", 
                             serviceInfo.serviceId, service_url, str(http_err))
            except requests.exceptions.RequestException as req_err:
                logger.warning("Network error retrieving service description for service %s at URL %s: %s", 
                             serviceInfo.serviceId, service_url, str(req_err))
            except Exception as general_err:
                logger.error("Unexpected error retrieving service description for service %s at URL %s: %s", 
                           serviceInfo.serviceId, service_url, str(general_err))

        self._device_lock.acquire()
        try:
            self._services_descriptions = service_descriptions
        finally:
            self._device_lock.release()

        return

    
