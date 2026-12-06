"""
    .. module:: automationpodcoupling
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Contains a UpnpCoordinatorIntegration object to use for working with the nodes of a cluster

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Any, Dict, List, Tuple, TYPE_CHECKING

from ccai.landscaping.coupling.coordinatorcoupling import CoordinatorCoupling
from ccai.landscaping.integrationclasses import INTEGRATION_CLASS_NETWORK_UPNP

from ccai.landscaping.coordinators.upnp.upnpcoordinator import UpnpCoordinator, normalize_udn


# Types imported only for type checking purposes
if TYPE_CHECKING:
    from ccai.landscaping.landscape import Landscape


def is_upnp_device_config(device_info):
    """
        Determines if a device configuration represents a UPNP device.

        :param device_info: Device configuration dictionary.

        :returns: ``True`` if the device is configured as a UPNP device.
    """

    is_upnp_dev = False

    dev_type = device_info["deviceType"]
    if dev_type == INTEGRATION_CLASS_NETWORK_UPNP:
        is_upnp_dev = True

    return is_upnp_dev


class UpnpCoordinatorIntegration(CoordinatorCoupling):
    """
        The UpnpCoordinatorIntegration handle the requirement registration for the UPNP coordinator.  The coordinator
        discovers devices, so with 'allow_unknown_devices' the landscape creates it even when no UPnP device is declared
        (discovery mode).
    """

    COORDINATOR_TYPE = UpnpCoordinator

    integration_root: str = "apod"
    integration_section: str = "devices"
    integration_leaf: str = "deviceType"
    integration_class: str = INTEGRATION_CLASS_NETWORK_UPNP

    discovers_unknown_devices: bool = True

    def __init__(self, *args, **kwargs):
        """
            The default contructor for an :class:`UpnpCoordinatorIntegration`.
        """
        super(UpnpCoordinatorIntegration, self).__init__(*args, **kwargs)
        return

    @classmethod
    def attach_to_framework(cls, **kwargs):
        """
            Attaches this coupling to the test framework and registers it as an integration dependency.

            Registration MUST happen in the framework-attachment phase: the landscape's ``activate_integration``
            step (which runs between framework attachment and environment attachment) consults the registered
            couplings to decide which coordinators to create.  The coupling registers even when the landscape
            declares no UPnP device, the integration layer then creates the coordinator only in discovery mode
            ('allow_unknown_devices').

            :param kwargs: Keyword arguments forwarded by the sequencer, ``landscape`` is the landscape.
        """
        landscape = kwargs["landscape"]
        cls.landscape = landscape

        layer_integ = landscape.layer_integration
        layer_integ.register_integration_dependency(cls)

        return

    @classmethod
    def collect_resources(cls):
        """
            This API is called so the `IntegrationCoupling` can connect with a resource management
            system and gain access to the resources required for the automation run.

            :raises :class:`akit.exceptions.AKitResourceError`:
        """
        return

    @classmethod
    def create_coordinator(cls, landscape: "Landscape") -> object:
        """
            This API is called so that the landscape can create a coordinator for a given integration role.
        """
        cls.coordinator = UpnpCoordinator(landscape)
        return cls.coordinator

    @classmethod
    def declare_precedence(cls) -> int:
        """
            This API is called so that the IntegrationCoupling can declare an ordinal precedence that should be
            utilized for bringing up its integration state.
        """
        # We need to call the base class, it sets the 'logger' member
        precedence = super(UpnpCoordinatorIntegration, cls).declare_precedence()
        return precedence

    @classmethod
    def diagnostic(cls, label: str, level: int, diag_folder: str):
        """
            The API is called by the :class:`akit.sequencer.Sequencer` object when the automation sequencer is
            building out a diagnostic package at a diagnostic point in the automation sequence.  Example diagnostic
            points are:

            * pre-run
            * post-run

            Each diagnostic package has its own storage location so derived :class:`akit.scope.ScopeCoupling` objects
            can simply write to their specified output folder.

            :param label: The label associated with this diagnostic.
            :param level: The maximum diagnostic level to run dianostics for.
            :param diag_folder: The output folder path where the diagnostic information should be written.
        """

        return

    @classmethod
    def establish_presence(cls) -> Tuple[List[str], dict]:
        """
            This API is called so the `IntegrationCoupling` can establish presence with any compute or storage
            resources.

            :returns: A tuple with a list of error messages for failed connections and dict of connectivity
            reports for devices devices based on the coordinator.
        """
        presence_errors = []
        presence_results = {}
        
        if cls.coordinator is not None:
            cls.coordinator.establish_presence()
            
        return (presence_errors, presence_results)

    @classmethod
    def validate_item_configuration(cls, item_info: Dict[str, Any]) -> Tuple[List[str], List[str]]:
        """
            Validate a 'network/upnp' device declaration.  The 'USN' is the UDN of the device ('uuid:...' or the bare
            UUID), 'hint' is accepted as an alias of the UDN.

            -   deviceType: network/upnp
                name: livingroom
                USN: uuid:BO5EBO5E-F00D-F00D-FEED-000C8A000001

            :param item_info: The device declaration.

            :returns: A tuple with the list of errors and the list of warnings.
        """
        errors = []
        warnings = []

        usn_value = item_info.get("USN", None)
        hint_value = item_info.get("hint", None)

        usn_udn = normalize_udn(usn_value) if isinstance(usn_value, str) else ""
        hint_udn = normalize_udn(hint_value) if isinstance(hint_value, str) else ""

        if len(usn_udn) == 0 and len(hint_udn) == 0:
            errmsg = "Device configuration 'network/upnp' must have a 'USN' field (the UDN of the device) or a 'hint' field (an alias of the UDN)."
            errors.append(errmsg)
        elif len(usn_udn) > 0 and len(hint_udn) > 0 and usn_udn != hint_udn:
            errmsg = "Device configuration 'network/upnp' has a 'USN' and a 'hint' that name different devices."
            errors.append(errmsg)

        return errors, warnings
