"""
    .. module:: upnpdevice
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Module containing the :class:`UpnpDevice` class, the landscape device of a UPnP device.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Optional, TYPE_CHECKING

from ccai.errors.exceptions import SemanticError

from ccai.landscaping.integrationclasses import INTEGRATION_CLASS_NETWORK_UPNP
from ccai.landscaping.landscapedevice import LandscapeDevice
from ccai.landscaping.friendlyidentifier import FriendlyIdentifier

if TYPE_CHECKING:
    from ccai.landscaping.landscape import Landscape
    from ccai.landscaping.coordinatorbase import CoordinatorBase
    from ccai.landscaping.extensions.protocol.upnpprotocolextension import UpnpProtocolExtension

# Canonical extension key for the UPnP protocol extension, the integration class of UPnP devices.
# Centralised here so the producer side (UpnpCoordinator -> device.attach_extension) and the
# consumer side (this property) cannot drift apart.
UPNP_EXTENSION_KEY = INTEGRATION_CLASS_NETWORK_UPNP


class UpnpDevice(LandscapeDevice):
    """
        Represents a UPnP device of the landscape, a device declared with 'deviceType: network/upnp' or a
        device that the UPnP coordinator discovered.  The device is identified by its UDN, the UPnP
        protocol extension is attached once the device is found on the network.
    """

    def __init__(self, lscape: "Landscape", coordinator: "CoordinatorBase",
                 friendly_id: FriendlyIdentifier, device_type: str, device_config: dict, udn: str):
        """
            Constructs an :class:`UpnpDevice` instance.

            :param lscape: Owning landscape instance.
            :param coordinator: Coordinator responsible for this device.
            :param friendly_id: Friendly identifier for the device.
            :param device_type: The declared device type.
            :param device_config: Configuration dictionary.
            :param udn: The normalized UDN of the device (lower case, without the 'uuid:' prefix).
        """
        super().__init__(lscape, coordinator, friendly_id, device_type, device_config)

        self._udn = udn
        self._discovered_ipaddr: Optional[str] = None
        return

    @property
    def discovered_ipaddr(self) -> Optional[str]:
        """
            The IP address that the device was found at by the UPnP discovery, ``None`` until it is found.
        """
        ipaddr = None

        with self.begin_locked_scope() as locked:
            ipaddr = self._discovered_ipaddr

        return ipaddr

    @property
    def ipaddr(self) -> Optional[str]:
        """
            The IP address of the device: the address the device was found at by the UPnP discovery, else
            the 'ipaddr' or 'host' of its configuration, else ``None``.
        """
        ipaddr = self.discovered_ipaddr

        if ipaddr is None and (self._configured_ipaddr is not None or self._host is not None):
            ipaddr = self._resolve_ipaddress()

        return ipaddr

    @property
    def udn(self) -> str:
        """
            The normalized UDN of the device (lower case, without the 'uuid:' prefix).
        """
        return self._udn

    @property
    def upnp(self) -> "UpnpProtocolExtension":
        """
            Returns the UPnP protocol extension associated with this device.

            :raises SemanticError: When no UPnP extension has been attached to this device.  This
                                   indicates API misuse: the device was not found on the network
                                   (or the coordinator failed to attach the extension during landscape
                                   activation), or a caller is using a device that was never wired for UPnP.
        """
        if UPNP_EXTENSION_KEY not in self._extensions:
            err_msg_lines = [
                "No UPnP protocol extension is attached to this device.",
                "    DEVICE: {}".format(self._friendly_id.full_identifier),
                "    EXPECTED EXTENSION KEY: {}".format(UPNP_EXTENSION_KEY),
                "    ATTACHED EXTENSION KEYS: {}".format(sorted(self._extensions.keys())),
            ]
            err_msg = "\n".join(err_msg_lines)
            raise SemanticError(err_msg)
        ext = self._extensions[UPNP_EXTENSION_KEY]
        return ext

    def enhance(self):
        """
            Called to allow a device to enhance its metadata past what is declared in the configuration
            file.  The UPnP coordinator enhances the device when it finds the device on the network.
        """
        return

    def update_discovered_ipaddr(self, ipaddr: str) -> None:
        """
            Called by the UPnP coordinator to record the IP address that the device was found at.

            :param ipaddr: The IP address of the device.
        """
        with self.begin_locked_scope() as locked:
            self._discovered_ipaddr = ipaddr

        return
