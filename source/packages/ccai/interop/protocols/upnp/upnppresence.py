"""
    .. module:: UpnpPresence
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Module containing the :class:`UpnpPresence` class and associated diagnostic.
    
    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
    
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Callable, Dict, List, Optional, Tuple, Union

import inspect
import copy
import os
import re
import socket
import threading
import time
import uuid
import weakref
from urllib.parse import urlparse

from datetime import datetime, timedelta

import requests

from ccai.errors.raising import raise_for_http_status

from ccai.xmodules.xlogging.enhancedloggers import getEnhancedLogger
from ccai.xmodules.xformatting import indent_lines
from ccai.xmodules.xthreading.looper import Looper
from ccai.xmodules.xthreading.looperpool import LooperPool

from ccai.networking.constants import HTTP1_1_LINESEP, HTTP1_1_END_OF_HEADER
from ccai.networking.multicast import create_multicast_listener_socket_for_iface
from ccai.networking.interfaces import (
    get_all_ipv4_interfaces,
    get_correspondance_interface,
    get_correspondance_ip_address,
    get_ipv4_address,
    get_interface_for_ip,
)

from ccai.interop.protocols.upnp.constants import MSearchTargets, MSearchKeys
from ccai.interop.protocols.upnp.upnpsearchwindow import UpnpSearchWindow
from ccai.interop.protocols.upnp.model.upnpdevicedetail import UpnpDeviceDetail
from ccai.interop.protocols.upnp.devicequerymanager import DeviceQueryManager
from ccai.interop.protocols.upnp.constants import (
    UPNP_DEFAULT_SEARCH_WINDOW_LENGTH,
    UPNP_DEFAULT_SEARCH_MONITOR_INTERVAL,
    UPNP_SUBSCRIPTION_NOTIFY_RESPONSE_OK,
    UPNP_HEADERS
)

from ccai.interop.protocols.upnp.model.upnpdevicehint import UpnpDeviceHint
from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence


REGEX_NOTIFY_HEADER = re.compile(r"NOTIFY\s+\*\s+HTTP/1")

REGEX_SUBSCRIPTION_TIMEOUT = re.compile("^Second-([0-9]+|infinite)", flags=re.IGNORECASE)

logger = getEnhancedLogger()

# The timeout of the listening sockets, the receive loops wake up at this interval to check if the
# presence is still running so 'stop' returns promptly
UPNP_SOCKET_POLL_TIMEOUT = 1.0

# The time that 'stop' waits for each thread of the presence to end
UPNP_THREAD_JOIN_TIMEOUT = 5.0

# The time that the M-SEARCH thread waits before it creates a new socket after a socket error
UPNP_SOCKET_ERROR_BACKOFF = 1.0

# The limits for the subscription event (GENA NOTIFY) requests that devices send to the callback sockets
UPNP_CALLBACK_MAX_HEADER_SIZE = 8192
UPNP_CALLBACK_MAX_BODY_SIZE = 256 * 1024
UPNP_CALLBACK_READ_CHUNK_SIZE = 65536
UPNP_CALLBACK_DEADLINE = 30.0

# The USN key that a root device notification handler is registered under to receive the notifications
# of every root device, such as a coordinator that discovers devices that are not declared
ROOT_DEVICE_NOTIFICATION_ANY = "*"

UPNP_CALLBACK_RESPONSE_BAD_REQUEST = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
UPNP_CALLBACK_RESPONSE_PRECONDITION_FAILED = b"HTTP/1.1 412 Precondition Failed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
UPNP_CALLBACK_RESPONSE_TOO_LARGE = b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


class UpnpDispatchLooper(Looper):
    """
        The worker of the :class:`UpnpPresence` dispatch pool.  It runs the work packets that the presence
        queues, a work packet is a ``(callable, args)`` tuple.
    """

    def loop(self, packet) -> bool:
        """
            Runs a work packet.  An exception raised by the work is logged, so the worker keeps serving
            the queue.

            :param packet: The ``(callable, args)`` work packet.

            :returns: ``True`` so the worker continues with the next work packet.
        """
        work_func, work_args = packet

        try:
            work_func(*work_args)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("UpnpPresence: Error while running a dispatch work packet %r.", work_func)

        return True


class SsdpProtocol:
    """
        SSDP Protocol constants.
    """
    MULTICAST_ADDRESS = '239.255.255.250'
    PORT = 1900

    HEADERS = {
        "ST": MSearchTargets.ROOTDEVICE,
        "Man": "ssdp:discover",
        "MX": "1"
    }


SSDP_IPV6_MULTICAST_ADDRESS_LINK_LOCAL="FF02::C"
SSDP_IPV6_MULTICAST_ADDRESS_SITE_LOCAL="FF05::C"
SSDP_IPV6_MULTICAST_ADDRESS_ORG_LOCAL="FF08::C"
SSDP_IPV6_MULTICAST_ADDRESS_GLOBAL_LOCAL="FF0E::"


def notify_parse_request(content: bytes) -> Tuple[Dict[str, str], str]:
    """
        Takes in the content of the NOTIFY request and parses it into a
        python dictionary object.
        
        :param content: Notify request content as bytes.
        
        :returns: A tuple containing (headers_dict, body_content) from the Notify request
    """
    try:
        content = content.decode('utf-8')
    except UnicodeDecodeError as e:
        logger.error("Failed to decode NOTIFY request content as UTF-8: %s", e)
        return {}, ""

    resp_headers = {}
    body_content = ""

    mobj = REGEX_NOTIFY_HEADER.search(content)
    if mobj is not None:
        header_content = None

        if content.find("\r\n\r\n") > -1:
            header_content, body_content = content.split("\r\n\r\n", 1)
        elif content.find("\n\n") > -1:
            header_content, body_content = content.split("\n\n", 1)
        else:
            header_content = content

        resplines = header_content.splitlines(False)

        # Pop the NOTIFY header
        if len(resplines) > 0:
            resplines.pop(0)

        for nxtline in resplines:
            cidx = nxtline.find(":")
            if cidx > -1:
                key = nxtline[:cidx].upper()
                val = nxtline[cidx+1:].strip()
                resp_headers[key] = val

    return resp_headers, body_content


def parse_http_headers(header_content: bytes) -> Tuple[str, Dict[str, str]]:
    """
        Parses an HTTP header block and returns the request line and
        dictionary of header values.

        Empty lines received before the request line are ignored, as RFC 7230
        section 3.5 recommends for robustness.

        :param header_content: Raw bytes of the HTTP header.

        :returns: Tuple of the request line and a dictionary of headers.
        :raises: ValueError when the header block has no request line (it is
                 empty or made only of empty lines).
    """

    headers = {}
    header_lines = header_content.splitlines(False)

    # Skip the empty lines that may precede the request line.
    first_index = 0
    while first_index < len(header_lines) and len(header_lines[first_index].strip()) == 0:
        first_index += 1

    if first_index >= len(header_lines):
        errmsg_lines = [
            "The header content was not a valid HTTP request header, it has no request line.",
            "HEADER LENGTH: {} bytes in {} empty lines".format(len(header_content), len(header_lines)),
        ]
        errmsg = os.linesep.join(errmsg_lines)
        raise ValueError(errmsg)

    request_line_bytes = header_lines[first_index]
    try:
        req_line = request_line_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as e:
        logger.error("Failed to decode HTTP request line as UTF-8: %s", e)
        req_line = request_line_bytes.decode("utf-8", errors="replace").strip()

    for hline in header_lines[first_index + 1:]:
        name_end = hline.find(b":")
        if name_end > 0:
            try:
                hname = hline[:name_end].decode().strip().upper()
                hval = hline[name_end + 1:].decode().strip()
                if hname:
                    headers[hname] = hval
            except UnicodeDecodeError as e:
                logger.error("Failed to decode HTTP header as UTF-8: %s", e)
                continue

    return req_line, headers


def parse_ssdp_message(content: bytes) -> Dict[str, str]:
    """
        Takes in the content of the response of an MSEARCH request and parses it into a
        python dictionary object.
        
        :param content: MSearch response content as a bytes.
        
        :returns: A python dictionary with key and values from the MSearch response
    """
    try:
        content = content.decode('utf-8')
    except UnicodeDecodeError as e:
        logger.error("Failed to decode SSDP message content as UTF-8: %s", e)
        return {}

    respinfo = None

    resplines = content.splitlines(False)
    if len(resplines) > 0:
        header = resplines.pop(0).strip()
        if header.startswith("M-SEARCH * HTTP/") or header.startswith("NOTIFY * HTTP/") or header.startswith("HTTP/"):
            respinfo = {}
            for nxtline in resplines:
                cidx = nxtline.find(":")
                if cidx > -1:
                    key = nxtline[:cidx].upper()
                    val = nxtline[cidx+1:].strip()
                    respinfo[key] = val

    return respinfo


class UpnpPresenceId:
    """
        Identifier representing a device and its UPnP device class.
    """

    def __init__(self, device_id: str, device_class: str):
        """
            Construct an identifier for a device and its class.
        """
        self._device_id = device_id
        self._device_class = device_class
        return

    def to_usn(self) -> str:
        """
            Return the USN string for this presence identifier.
        """
        usn = f"uuid:{self._device_id}::{self._device_class}"
        return usn


class UpnpPresence:
    """
        The UpnpPresence class is used to manage the presence of a device on the network using SSDP. The UpnpPresence object
        maintains a multi-cast listening socket and thread that listens for incoming multi-cast SSDP messages allowing the
        UpnpPresence to establish a UPNP device presence on the network.

        The UpnpPresence class also maintains a multip-cast send and receive socket that is associated M-SEARCH activites on
        the network.  The purpose of the seperate M-SEARCH socket is because devices receiving M-SEARCH messages are going to send back
        responses in the form of a reply to the M-SEARCH request and not in the form of a broadcast.  This means we need to listend for
        M-SEARCH responses on the socket that the M-SEARCH messages were sent from.

        The M-SEARCH socket thread containuously calls the socket.recvfrom() method to listen for incoming M-SEARCH messages.  Because the
        socket is thread safe, when a 'discovery' call is made, then the calling thread simply sends the M-SEARCH message on the send side
        of the socket.

        This is a single use object.  Once it has been started and then stopped, it should not be reused.  Create a new
        :class:`UpnpPresence` instance if presence services are needed again.

    """


    def __init__(self, agent_id: Optional[UpnpPresenceId] = None, multicast_address = SsdpProtocol.MULTICAST_ADDRESS,
                 multicast_port = SsdpProtocol.PORT, presence_interfaces: Optional[List[str]] = None, interface_port: int = 80,
                 ttl: int=32):
        """
            :param agent_id: The id that is used to provide a presence for this node.  If not provided, the agent will
            not respond to M-SEARCH events.
            :param ttl: The time to live for the multicast packet
            0 = same host
            1 = same subnet
            32 = same site
            64 = same region
            128 = same continent
            255 = unrestricted scope
        """
        self._agent_id = agent_id

        self._multicast_address = multicast_address
        self._multicast_port = multicast_port
        self._interface_port = interface_port

        self._ttl = ttl

        self._lock = threading.Lock()
        
        self._running = False
        self._stop_called = False

        self._msearch_sock = None
        self._presence_sockets = {}
        self._callback_sockets = {}
        
        self._msearch_thread = None
        self._presence_threads = {}
        self._callback_threads = {}

        self._callback_address_from_iface: Dict[str, Tuple[str, int]] = {}
        
        self._dispatch_pool = None

        self._inactive_devices: Dict[str, DeviceEvidence] = {}
        self._active_devices: Dict[str, DeviceEvidence] = {}

        self._subscription_to_callback: Dict[str, Callable] = {}

        self._query_manager = DeviceQueryManager()

        self._search_windows: Dict[str, UpnpSearchWindow] = {}

        self._embedded_device_notifications_by_usn: Dict[str, List[Callable]] = {}
        self._root_device_notifications_by_usn: Dict[str, List[Callable]] = {}
        self._service_notifications_by_usn: Dict[str, List[Callable]] = {}

        self._presence_interfaces = None
        if presence_interfaces is not None:
            self._presence_interfaces = presence_interfaces
        else:
            # If no interfaces are specified, enumerate IPv4 capable interfaces
            self._presence_interfaces = get_all_ipv4_interfaces()

        return


    @property
    def active_devices(self) -> Dict[str, DeviceEvidence]:
        """
            Return a copy of the currently active devices.
        """
        rtnval = None

        self._lock.acquire()
        try:
            rtnval = copy.deepcopy(self._active_devices)
        finally:
            self._lock.release()

        return rtnval


    @property
    def inactive_devices(self) -> Dict[str, DeviceEvidence]:
        """
            Return a copy of devices that have gone inactive.
        """

        self._lock.acquire()
        try:
            rtnval = copy.deepcopy(self._inactive_devices)
        finally:
            self._lock.release()

        return rtnval


    @property
    def is_running(self) -> bool:
        """
            Returns whether the UpnpPresence is currently running.
            
            :returns: True if the presence service is running, False otherwise.
        """
        return self._running

    @property
    def presence_interfaces(self) -> List[str]:
        """
            Returns the list of network interfaces being monitored for presence.
            
            :returns: List of interface names.
        """
        return self._presence_interfaces

    @property
    def presence_endpoint(self) -> Tuple[str, int]:
        """
            Returns the endpoint that this presence is listening on.
            
            :returns: A tuple containing the IP address and port of the presence socket.
        """
        return self._multicast_address, self._multicast_port


    def discover_devices(self, limit_to: Optional[List[Union[UpnpDeviceHint, str]]]=None, custom_headers: Optional[Dict[str, str]] = None,
                         window_length: float = UPNP_DEFAULT_SEARCH_WINDOW_LENGTH,
                         monitor_interval: float = UPNP_DEFAULT_SEARCH_MONITOR_INTERVAL) -> UpnpSearchWindow:
        """
            Begin discovery of UPnP devices on the network.
            
            :param limit_to: Optional device hints to limit the search. Accepts a list of
                             :class:`UpnpDeviceHint` or strings.
            :param custom_headers: Optional additional search headers.
            :param window_length: How long the search window remains active.
            :param monitor_interval: Polling interval for search window updates.
            
            :returns: The created :class:`UpnpSearchWindow` instance.
        """

        st: str = MSearchTargets.ROOTDEVICE

        if not self._running:
            raise RuntimeError("The SSDP Scanner must be running before a discovery can be triggered.  Call 'start'.")

        msearch_msg_lines = [
            b'M-SEARCH * HTTP/1.1',
            b'HOST: %s:%d' % (SsdpProtocol.MULTICAST_ADDRESS.encode("utf-8"), SsdpProtocol.PORT),
            b'ST: %s' % st.encode("utf-8"),
            b'MX: 1',
            b'MAN: "ssdp:discover"'
        ]

        if custom_headers is not None:
            for hname, hval in custom_headers.items():
                hname = hname.upper().encode("utf-8")
                msearch_msg_lines.append(b'%s: %s' % (hname, hval.encode("utf-8")))

        msearch_msg_lines.append(b'')
        msearch_msg_lines.append(b'')

        msearch_msg = b"\r\n".join(msearch_msg_lines)
        
        start = datetime.now()
        end = start + timedelta(seconds=window_length)

        wid = str(uuid.uuid4())

        if limit_to is not None:
            normalized_limit_to = []
            for item in limit_to:
                if isinstance(item, UpnpDeviceHint):
                    normalized_limit_to.append(item)
                else:
                    normalized_limit_to.append(UpnpDeviceHint(str(item)))
        else:
            normalized_limit_to = None

        disco_window = UpnpSearchWindow(self, wid, start, end, monitor_interval, limit_to=normalized_limit_to)
        disco_window.start()

        self._lock.acquire()
        try:
            disco_window_ref = weakref.ref(disco_window)
            self._search_windows[wid] = disco_window_ref
        finally:
            self._lock.release()

        # We need to send the M-SEARCH message out on each interface that we are monitoring
        for ifname in self._presence_interfaces:
            sock = self._get_search_socket()

            # Determine if we can set the interface for the multicast packet
            ifaddr = get_ipv4_address(ifname)

            # Acquire lock to ensure atomic setting of interface and sending
            self._lock.acquire()
            try:
                if ifaddr:
                    try:
                        # IP_MULTICAST_IF expects 4-byte IP address in network byte order
                        # However, python socket.setsockopt can take a string IP address for IP_MULTICAST_IF on some platforms
                        # or an interface index. It's platform dependent.
                        # A safer way to send on a specific interface for multicast with a single socket (if bound to 0.0.0.0)
                        # is to use IP_MULTICAST_IF.

                        # On Linux/Unix, it often takes struct ip_mreq or just the IP string.
                        # socket.inet_aton(ifaddr) converts IP string to packed 4-byte string.

                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ifaddr))
                    except Exception as ex:
                        logger.debug(f"Failed to set IP_MULTICAST_IF for interface {ifname}: {ex}")

                try:
                    sock.sendto(msearch_msg, (self._multicast_address, self._multicast_port))
                except OSError as serr:
                    # If we get an OSError while sending, our socket is likely invalid and we need
                    # to force the socket to be re-freshed
                    # We are already holding the lock

                    # Close the socket we were using if it's still the current socket
                    if self._msearch_sock is sock:
                        try:
                            self._msearch_sock.close()
                        except Exception:
                            pass  # Ignore errors when closing socket
                        self._msearch_sock = None
                    elif sock is not None:
                        # If it's a different socket, still try to close our local reference
                        try:
                            sock.close()
                        except Exception:
                            pass  # Ignore errors when closing socket
                    raise
            finally:
                self._lock.release()

        return disco_window


    def dispatch_embedded_device_notification(self, ifname: str, from_ip: str, usn: str, nt: str, nts: str, msg_info: Dict[str, str]):
        """
            Dispatch a notification to the registered callback functions for an embedded device.
            
            :param usn: The USN of the root device.
            :param msg_info: The message detail of the notification.
        """
        self._lock.acquire()
        try:
            if usn in self._embedded_device_notifications_by_usn:
                # Don't make any calls while holding the upnp presence lock, make a copy of the recipients list
                # and release the lock before dispatching the notifications to registered callbacks
                recipients = [r for r in self._embedded_device_notifications_by_usn[usn]]
            else:
                recipients = []
        finally:
            self._lock.release()

        # Dispatch callbacks outside the lock to avoid holding it during potentially long operations
        for callback in recipients:
            try:
                callback(ifname, from_ip, usn, nt, nts, msg_info)
            except Exception as ex:
                # Log callback errors but don't let them stop other callbacks
                logger.error("Error in embedded device notification callback: %s", ex)

        return


    def dispatch_root_device_notification(self, ifname: str, from_ip: str, usn: str, nt: str, nts: str, msg_info: Dict[str, str]):
        """
            Dispatch a notification to the registered callback functions for the root device.
            
            :param usn: The USN of the root device.
            :param msg_info: The message detail of the notification.
        """
        self._lock.acquire()
        try:
            if usn in self._root_device_notifications_by_usn:
                # Don't make any calls while holding the upnp presence lock, make a copy of the recipients list
                # and release the lock before dispatching the notifications to registered callbacks
                recipients = [r for r in self._root_device_notifications_by_usn[usn]]
            else:
                recipients = []

            # The handlers registered for every root device also get the notification
            if usn != ROOT_DEVICE_NOTIFICATION_ANY and ROOT_DEVICE_NOTIFICATION_ANY in self._root_device_notifications_by_usn:
                for any_recipient in self._root_device_notifications_by_usn[ROOT_DEVICE_NOTIFICATION_ANY]:
                    if any_recipient not in recipients:
                        recipients.append(any_recipient)
        finally:
            self._lock.release()

        # Dispatch callbacks outside the lock to avoid holding it during potentially long operations
        for callback in recipients:
            try:
                callback(ifname, from_ip, usn, nt, nts, msg_info)
            except Exception as ex:
                # Log callback errors but don't let them stop other callbacks
                logger.error("Error in root device notification callback: %s", ex)

        return

    def dispatch_work(self, work_func: Callable, work_args: tuple):
        """
            Queues work to run on a worker of the presence dispatch pool, so work that is triggered by a
            notification (such as fetching a device description) does not run on a receive thread.  When
            the presence is not running, the work runs on the calling thread.

            :param work_func: The function to call.
            :param work_args: The arguments to call the function with.
        """
        dispatch_pool = self._dispatch_pool
        if dispatch_pool is not None and self._running:
            dispatch_pool.push_work((work_func, work_args))
        else:
            work_func(*work_args)

        return

    def dispatch_service_notification(self, ifname: str, from_ip: str, usn: str, nt: str, nts: str, msg_info: Dict[str, str]):
        """
            Dispatch a notification to the registered callback functions for a device service.
            
            :param ifname: The interface name that the notification was received on.
            :param from_ip: The IP address that the notification was received from.
            :param usn: The USN of the root device.
            :param nt: The NT (Notification Type) header value from the notification.
            :param nts: The NTS (Notification Sub-Type) header value from the notification.
            :param msg_info: The message detail of the notification.
        """
        self._lock.acquire()
        try:
            if usn in self._service_notifications_by_usn:
                # Don't make any calls while holding the upnp presence lock, make a copy of the recipients list
                # and release the lock before dispatching the notifications to registered callbacks
                recipients = [r for r in self._service_notifications_by_usn[usn]]
            else:
                recipients = []
        finally:
            self._lock.release()

        # Dispatch callbacks outside the lock to avoid holding it during potentially long operations
        for callback in recipients:
            try:
                callback(ifname, from_ip, usn, nt, nts, msg_info)
            except Exception as ex:
                # Log callback errors but don't let them stop other callbacks
                logger.error("Error in service notification callback: %s", ex)

        return


    def dispatch_subscription_event_callback(self, ifname: str, sid: str, svc_addr: Tuple[str, int], req_headers: Dict[str, str], req_body: bytes):

        service_event_callback = None
        self._lock.acquire()
        try:
            if sid in self._subscription_to_callback:
                service_event_callback = self._subscription_to_callback[sid]
        finally:
            self._lock.release()

        if service_event_callback is not None:
            try:
                signature = inspect.signature(service_event_callback)
                params = list(signature.parameters.values())
                accepts_varargs = any(p.kind == p.VAR_POSITIONAL for p in params)

                if accepts_varargs or len(params) == 5:
                    service_event_callback(ifname, sid, svc_addr, req_headers, req_body)
                elif len(params) == 4:
                    sender_ip = svc_addr[0]
                    service_event_callback(sender_ip, sid, req_headers, req_body)
                else:
                    logger.error(
                        "Subscription callback has unsupported signature. sid=%s params=%d",
                        sid,
                        len(params)
                    )
            except Exception as ex:
                logger.error("Error in subscription event callback sid=%s: %s", sid, ex)

        return


    def form_callback_url_for_interface(self, ifname: str) -> Union[str, None]:

        callback_url = None

        self._lock.acquire()
        try:
            if ifname in self._callback_address_from_iface:
                callback_addr, callback_port = self._callback_address_from_iface[ifname]

                callback_url = f"<http://{callback_addr}:{callback_port}/notify>"
        finally:
            self._lock.release()

        return callback_url


    def process_msearch(self, ifname: str, from_endpoint: Tuple[str, int], response: bytes):
        """
            Handle an incoming M-SEARCH message.
        """

        # We only process and respond to M-SEARCH messages if we have been given an identity
        # to respond as
        if self._agent_id is not None:
            from_ip = from_endpoint[0]
            
            msg_info = parse_ssdp_message(response)
            
            if msg_info is not None:
                # Process the M-SEARCH message info
                st = msg_info.get(MSearchKeys.ST, None)
                if st is not None:
                    logger.debug(f"M-SEARCH: ifname={ifname} from={from_ip} ST={st}")

                    # Check the ST header to see if it is a request for the root device
                    if st == MSearchTargets.ROOTDEVICE:

                        # Get the IP that should be used by a specific client to attempt to communicate with the local device
                        # We need to get the IP address that corresponds to the interface that the M-SEARCH request came in on
                        # because we might be listening on multiple networks, if we respond with the wrong IP address, then the
                        # client might not be able to communicate with us.
                        interface_ip = get_correspondance_ip_address(from_ip)

                        # If the ST header is for the root device, then we will respond with our presence
                        usn = self._agent_id.to_usn()
                        server = "Code Craft AI UPnP Presence Agent/1.0"
                        location = f"http://{interface_ip}:{self._interface_port}/upnp/device.xml"

                        response_lines = [
                            b"HTTP/1.1 200 OK",
                            b"ST: upnp:rootdevice",
                            b"USN: %s" % usn.encode("utf-8"),
                            b"SERVER: %s" % server.encode("utf-8"),
                            b"LOCATION: %s" % location.encode("utf-8"),
                            b"CACHE-CONTROL: max-age=1800",
                            b"",
                            b""
                        ]

                        response_msg = HTTP1_1_LINESEP.join(response_lines)

                        sock = self._get_presence_socket(ifname)
                        sock.sendto(response_msg, from_endpoint)

                else:
                    try:
                        response = response.decode()
                    except UnicodeDecodeError:
                        response = response.decode('utf-8', errors='replace')
                    response = indent_lines(response, 1, indent=4)

                    dbgmsg_lines = [
                        f"M-SEARCH message id not have an 'ST' field from={from_ip}:",
                        response
                    ]

                    dbgmsg = os.linesep.join(dbgmsg_lines)
                    logger.debug(dbgmsg)
            else:
                try:
                    response = response.decode()
                except UnicodeDecodeError:
                    response = response.decode('utf-8', errors='replace')
                response = indent_lines(response, 1, indent=4)

                dbgmsg_lines = [
                    f"Unable to process M-SEARCH message from={from_ip}:",
                    response
                ]

                dbgmsg = os.linesep.join(dbgmsg_lines)
                logger.debug(dbgmsg)
        
        return


    def process_notify(self, ifname: str, from_endpoint: Tuple[str, int], message: bytes):
        """
            Process a NOTIFY message from a UPnP device.
        """

        from_ip = from_endpoint[0]


        msg_info = parse_ssdp_message(message)

        if msg_info is not None:
            nts = msg_info.get("NTS")

            if MSearchKeys.USN in msg_info:

                if "NT" in msg_info:
                    nt = msg_info["NT"]
                    usn = msg_info["USN"]
                    status = None

                    ntparts = nt.split(":")

                    if nt == 'upnp:rootdevice':

                        if nts is not None:
                            self._update_device("NOTIFY", from_ip, usn, nts, msg_info)

                            self.dispatch_root_device_notification(ifname, from_ip, usn, nt, nts, msg_info)

                            logger.debug(
                                f"NOTIFY - DEVICE: ifname={ifname} nt={nt} usn={usn} from={from_ip}"
                            )
                        else:
                            logger.debug("NTS header missing for root device notification.")
    
                    elif len(ntparts) > 2:
                        nt_comp_type = ntparts[2]

                        if nt_comp_type == "service":
                            if nts is not None:
                                self.dispatch_service_notification(ifname, from_ip, usn, nt, nts, msg_info)

                                logger.debug(
                                    f"NOTIFY - SERVICE ifname={ifname} nt={nt} usn={usn} from={from_ip} service={nt} status={status}"
                                )
                            else:
                                logger.debug("NTS header missing for service notification.")
                        elif nt_comp_type == "device":
                            if nts is not None:
                                # This is an embedded device notification
                                self.dispatch_embedded_device_notification(ifname, from_ip, usn, nt, nts, msg_info)

                                logger.debug(
                                    f"NOTIFY - EMBEDDED DEVICE ifname={ifname} nt={nt} usn={usn} from={from_ip} status=<unknown>"
                                )
                            else:
                                logger.debug("NTS header missing for embedded device notification.")
                        else:
                            logger.debug(
                                f"NOTIFY - UNKNOWN TYPE ifname={ifname} nt={nt} usn={usn} from={from_ip} status=<unknown>"
                            )
                    else:
                        logger.debug(
                            f"NOTIFY - OTHER ifname={ifname} nt={nt} usn={usn} from={from_ip} status=<unknown>"
                        )
                else:
                    logger.debug(f"REPLY: from={from_ip} NT=<not found>")
            else:
                logger.debug(f"REPLY: from={from_ip} USN=<not found>")
        else:
            try:
                message = message.decode()
            except UnicodeDecodeError:
                message = message.decode('utf-8', errors='replace')
            message = indent_lines(message, 1, indent=4)

            dbgmsg_lines = [
                f"Unable to process NOTIFY message from={from_ip}:",
                message
            ]

            dbgmsg = os.linesep.join(dbgmsg_lines)
            logger.debug(dbgmsg)

        
        return


    def process_msearch_reply(self, from_endpoint: Tuple[str, int], response: bytes):
        """
            Handle a reply to one of our M-SEARCH queries.
        """

        from_ip = from_endpoint[0]

        reply_info = parse_ssdp_message(response)

        if reply_info is not None:
            if MSearchKeys.USN in reply_info:
                if "ST" in reply_info:
                    st = reply_info["ST"]

                    if st == 'upnp:rootdevice':
                        usn = reply_info["USN"]
                        server = reply_info.get("SERVER", None)
                        location = reply_info.get("LOCATION", None)

                        if location is None:
                            logger.debug(f"REPLY: from={from_ip} usn={usn} LOCATION=<not found>, the reply is ignored.")
                            return

                        # The description is only fetched from the device that replied, a LOCATION on
                        # another host is not followed
                        location_host = None
                        try:
                            location_host = urlparse(location).hostname
                        except ValueError:
                            location_host = None

                        if location_host != from_ip:
                            logger.info(f"REPLY: from={from_ip} usn={usn} has a LOCATION on another host ({location}), the reply is ignored.")
                            return

                        # Update our active device tables with then newly discovered device, pass along the 'ssdp:alive'
                        # notification subtype as a constant.  If a device replies to m-search requests, it is considered alive.
                        self._update_device("M-SEARCH", from_ip, usn, "ssdp:alive", reply_info)
                        
                        active_search_windows: List[UpnpSearchWindow] = []

                        # Check to see if there are any active search windows searching for devices
                        self._lock.acquire()
                        try:
                            for wid, search_window_ref in self._search_windows.items():
                                search_window: UpnpSearchWindow = search_window_ref()
                                if search_window is not None:
                                    # If the search window is still active, then add the device to the search window
                                    try:
                                        if search_window.is_active():
                                            active_search_windows.append(search_window)
                                    except AttributeError:
                                        # The search window object may have been garbage collected between
                                        # the None check and the method call, so we skip it
                                        logger.debug(f"Search window {wid} was garbage collected during processing")
                                        continue

                        finally:
                            self._lock.release()

                        # If there are any active search windows, then we will need to query the device for its description and then pass the device detail
                        # to the any active search windows.
                        if len(active_search_windows):
                            device_evidence = DeviceEvidence(usn=usn, status="alive", server=server, location=location, ip=from_ip, other=reply_info, presence=self)

                            # The description is fetched by a dispatch worker, not on the receive thread
                            wkpacket = (self._describe_device_for_search_windows, (usn, location, device_evidence, active_search_windows))
                            dispatch_pool = self._dispatch_pool
                            if dispatch_pool is not None and self._running:
                                dispatch_pool.push_work(wkpacket)
                            else:
                                self._describe_device_for_search_windows(usn, location, device_evidence, active_search_windows)

            else:
                logger.debug(f"REPLY: from={from_ip} USN=<not found>")
                
        else:
            try:
                response = response.decode()
            except UnicodeDecodeError:
                response = response.decode('utf-8', errors='replace')
            response = indent_lines(response, 1, indent=4)

            dbgmsg_lines = [
                f"Unable to process M-SEARCH reply message from={from_ip}:",
                response
            ]

            dbgmsg = os.linesep.join(dbgmsg_lines)
            logger.debug(dbgmsg)

        return


    def _describe_device_for_search_windows(self, usn: str, location: str, device_evidence: DeviceEvidence,
                                            search_windows: List[UpnpSearchWindow]):
        """
            Queries the description of a device that replied to an M-SEARCH and adds the device detail to the
            search windows that were active when the reply was received.

            :param usn: The USN of the device.
            :param location: The LOCATION of the device description.
            :param device_evidence: The evidence of the device from the M-SEARCH reply.
            :param search_windows: The search windows to add the device to.
        """
        device_desc = self._query_manager.query_device_description(location)
        if device_desc is not None:

            device_detail = UpnpDeviceDetail(device_desc, device_evidence)

            for search_window in search_windows:
                search_window.add_device(usn, device_detail)
        else:
            logger.error(f"Unable to get device description for {location}.")

        return

    def register_embedded_device_notification_handler(self, usn: str, notify_callback: Callable):
        """
            Register a callback function to be called when an embedded device is found.
            
            :param usn: The USN of the device to register the callback for.
            :param notify_callback: The callback function to call when the device is found.
        """
        self._lock.acquire()
        try:
            if usn in self._embedded_device_notifications_by_usn:
                self._embedded_device_notifications_by_usn[usn].append(notify_callback)
            else:
                self._embedded_device_notifications_by_usn[usn] = [notify_callback]
        finally:
            self._lock.release()
        return


    def register_root_device_notification_handler(self, usn: str, notify_callback: Callable):
        """
            Register a callback function to be called when a root device is found.
            
            :param usn: The USN of the device to register the callback for, or :data:`ROOT_DEVICE_NOTIFICATION_ANY`
                        to register the callback for the notifications of every root device.
            :param notify_callback: The callback function to call when the device is found.
        """
        self._lock.acquire()
        try:
            if usn in self._root_device_notifications_by_usn:
                self._root_device_notifications_by_usn[usn].append(notify_callback)
            else:
                self._root_device_notifications_by_usn[usn] = [notify_callback]
        finally:
            self._lock.release()
        return

    def unregister_root_device_notification_handler(self, usn: str, notify_callback: Optional[Callable] = None):
        """
            Unregister a callback function for a root device notification.

            :param usn: The USN of the device to unregister.
            :param notify_callback: Optional callback to remove. If None, all callbacks are removed.
        """
        self._lock.acquire()
        try:
            if usn in self._root_device_notifications_by_usn:
                if notify_callback is None:
                    del self._root_device_notifications_by_usn[usn]
                else:
                    callbacks = self._root_device_notifications_by_usn[usn]
                    if notify_callback in callbacks:
                        callbacks.remove(notify_callback)
                    if len(callbacks) == 0:
                        del self._root_device_notifications_by_usn[usn]
        finally:
            self._lock.release()
        return


    def register_service_notification_handler(self, usn: str, notify_callback: Callable):
        """
            Register a callback function to be called when a service is found.
            
            :param usn: The USN of the service to register the callback for.
            :param notify_callback: The callback function to call when the service is found.
        """
        self._lock.acquire()
        try:
            if usn in self._service_notifications_by_usn:
                self._service_notifications_by_usn[usn].append(notify_callback)
            else:
                self._service_notifications_by_usn[usn] = [notify_callback]
        finally:
            self._lock.release()
        return


    def search_window_closed(self, window_id: str):
        """
            Called when a search window is closed.  This method is used to remove the search window from the list of
            active search windows.
            
            :param window_id: The ID of the search window that was closed.
        """
        self._lock.acquire()
        try:
            if window_id in self._search_windows:
                del self._search_windows[window_id]
        finally:
            self._lock.release()
        return


    def service_subscribe(self, device_ip: str, subscribe_url: str, subscribe_timeout_secs: Optional[int], service_event_callback: Callable,
                        custom_headers: Optional[Dict[str, str]] = None, sid: Optional[str] = None, renew: bool = False) -> Union[Tuple[None, None], Tuple[str, datetime]]:
        """
            Subscribe to a remote service.

            :param device_ip: The ip address of the device that hosts the service.  The callback url is formed for the
                              local interface that is used to communicate with the device.
            :param subscribe_url: The url of the service to use for creating the subscription.
            :param subscribe_timeout_secs: Optional timeout in seconds for the subscription.
            :param service_event_callback: The callback that is called when events occur for the subscription.
            :param custom_headers: A optional set of custom headers to use when creating the subscription
            :param sid: Optional subscription identifier used when renewing an existing subscription.
            :param renew: Indicates if this is a renewal request.

            :returns: A tuple with the 'sid' subscription id of the new subscription and the expiration the subscription.
            :raises ValueError: If the ``TIMEOUT`` header contains an invalid value.
        """

        sub_sid = None
        sub_expires = None

        if renew and sid is None:
            errmsg = "A 'sid' must be provided when renewing a subscription."
            raise ValueError(errmsg)

        parsed_url = urlparse(subscribe_url)

        ifname = self._find_callback_interface(device_ip, parsed_url)

        callback_url = self.form_callback_url_for_interface(ifname)
        if callback_url is None:
            errmsg = f"No callback url found for ifname={ifname}"
            raise RuntimeError(errmsg) from None

        host_header = parsed_url.netloc or parsed_url.hostname or device_ip

        headers = { "HOST": host_header, "User-Agent": UPNP_HEADERS.USER_AGENT}
        if renew:
            headers["SID"] = sid
            if subscribe_timeout_secs is not None:
                headers["TIMEOUT"] = "Second-%s" % subscribe_timeout_secs
        else:
            headers.update({"CALLBACK": callback_url, "NT": "upnp:event"})
            if subscribe_timeout_secs is not None:
                headers["TIMEOUT"] = "Second-%s" % subscribe_timeout_secs

        if custom_headers is not None:
            headers.update(custom_headers)

        resp: requests.Response = requests.request("SUBSCRIBE", subscribe_url, headers=headers, timeout=30)

        if resp.status_code == 200:
            #============================== Example Expected Response Headers ==============================
            # SID: uuid:RINCON_7828CA09247C01400_sub0000000207
            # TIMEOUT: Second-86400
            # Server: Linux UPnP/1.0 Sonos/62.1-82260-monaco_dev (ZPS13)
            # Connection: close
            resp_headers: Dict[str, str] = {str(hk).upper(): hv for hk, hv in resp.headers.items()}

            nxtheader = None
            try:
                nxtheader = "SID"
                if nxtheader not in resp_headers:
                    raise KeyError(f"Missing required '{nxtheader}' header in subscription response")
                sub_sid = resp_headers[nxtheader]

                nxtheader = "TIMEOUT"
                if nxtheader not in resp_headers:
                    raise KeyError(f"Missing required '{nxtheader}' header in subscription response")
                sub_timeout_str = resp_headers[nxtheader]

                sub_timeout = None
                mobj = REGEX_SUBSCRIPTION_TIMEOUT.match(sub_timeout_str)
                if mobj is not None:
                    timeout_str = mobj.groups()[0]
                    if timeout_str == "infinite":
                        sub_timeout = 86400  # Default to 24 hours for infinite
                    else:
                        try:
                            sub_timeout = int(timeout_str)
                            # Validate reasonable timeout range (1 second to 7 days)
                            if sub_timeout < 1 or sub_timeout > 604800:
                                logger.warning("Timeout value %d is outside reasonable range (1-604800 seconds), using default", sub_timeout)
                                sub_timeout = 1800  # Default to 30 minutes
                        except ValueError as ve:
                            logger.warning("Invalid timeout value '%s' in TIMEOUT header: %s. Using default timeout.", timeout_str, ve)
                            sub_timeout = 1800  # Default to 30 minutes
                else:
                    logger.warning("Timeout header '%s' does not match expected pattern. Using default timeout.", sub_timeout_str)
                    sub_timeout = 1800  # Default to 30 minutes

                if sub_sid is not None:
                    sub_expires = datetime.now() + timedelta(seconds=sub_timeout)
                    self._lock.acquire()
                    try:
                        if renew and sid is not None:
                            if sid != sub_sid:
                                # Server returned different SID during renewal - this is unexpected
                                logger.warning("Server returned different SID during renewal. Expected: %s, Got: %s", sid, sub_sid)
                                # Remove the old callback since server gave us a new SID
                                self._subscription_to_callback.pop(sid, None)
                            # For renewal, always update/replace the callback mapping
                        self._subscription_to_callback[sub_sid] = service_event_callback
                    finally:
                        self._lock.release()
                
            except KeyError as kerr:
                errmsg = f"Event subscription response was missing in '{nxtheader}' header."
                raise KeyError(errmsg) from kerr
        elif renew and resp.status_code in (404, 412):
            logger.debug("Subscription renewal failed with status %s, attempting recovery.", resp.status_code)
        else:
            ctxmsg = f"While attempting to subscribe to subscribe_url={subscribe_url}"
            raise_for_http_status(resp.status_code, resp.content, ctxmsg)

        return sub_sid, sub_expires
    

    def service_unsubscribe(self, device_ip: str, subscribe_url: str, subscription_id: str, custom_headers: Optional[Dict[str, str]] = None):
        """
            Unsubscribe to a service.

            :param device_ip: The ip address of the device that hosts the service.
            :param subscribe_url: The url of the service to use for creating the subscription.
            :param subscription_id: The id of the subscription to unsubscribe from.
            :param custom_headers: A optional set of custom headers to use when creating the subscription
        """

        parsed_url = urlparse(subscribe_url)
        host_header = parsed_url.netloc or parsed_url.hostname or device_ip

        headers = { "HOST": host_header, "User-Agent":  UPNP_HEADERS.USER_AGENT, "SID": subscription_id}

        if custom_headers is not None:
            headers.update(custom_headers)
            
        resp: requests.Response = requests.request("UNSUBSCRIBE", subscribe_url, headers=headers, timeout=30)
        if resp.status_code != 200 and resp.status_code != 412:
            ctxmsg = "Error while unsubscribing from service."
            raise_for_http_status(resp.status_code, resp.content, ctxmsg)

        removal_reason = "UNSUBSCRIBE acknowledged" if resp.status_code == 200 else "subscription already expired"
        removed = False

        self._lock.acquire()
        try:
            removed = subscription_id in self._subscription_to_callback
            self._subscription_to_callback.pop(subscription_id, None)
        finally:
            self._lock.release()

        logger.debug("Subscription cleanup sid=%s removed=%s reason=%s", subscription_id, removed, removal_reason)

        return


    def _find_callback_interface(self, device_ip: str, parsed_url) -> Optional[str]:
        """
            Finds the local interface that is used to communicate with a device, the interface whose
            callback url the device is given.  An address of a local interface is used directly, for
            other addresses the routing table is consulted (a UDP connect, no packets are sent).

            :param device_ip: The IP address of the device.
            :param parsed_url: The parsed subscription url of the service of the device.

            :returns: The name of the local interface, or ``None`` if no interface is found.
        """
        ifname = get_interface_for_ip(device_ip)

        if ifname is None and device_ip is not None:
            ref_port = parsed_url.port
            if ref_port is None:
                ref_port = 443 if parsed_url.scheme == "https" else 80
            ifname, _ = get_correspondance_interface(device_ip, ref_port)

        return ifname

    def discard_subscription_callback(self, subscription_id: str):
        """
            Remove a subscription callback handler without issuing an unsubscribe request.

            :param subscription_id: The subscription identifier to remove from the callback table.
        """

        removed = False

        self._lock.acquire()
        try:
            removed = subscription_id in self._subscription_to_callback
            self._subscription_to_callback.pop(subscription_id, None)
        finally:
            self._lock.release()

        logger.debug("Subscription callback discard sid=%s removed=%s", subscription_id, removed)

        return


    def start(self, presence_interfaces: Optional[List[str]] = None):
        """
            Start background threads for presence monitoring and discovery.
            
            :param presence_interfaces: Optional list of network interfaces to monitor. If provided,
                                      this will override the interfaces configured during initialization.
        """

        self._lock.acquire()
        try:
            if self._running:
                raise RuntimeError("SSDP Scanner is already running.")
            
            # If presence_interfaces is provided, update the interfaces to monitor
            if presence_interfaces is not None:
                self._presence_interfaces = presence_interfaces
            
            # We only want start to be called once. We set running to true after start is called to prevent 
            # other calls to start. The creator of the object generally calls start before giving this object 
            # to any other threads. We need to set running to true first because the threads might exit if 
            # running is not set to true.
            self._running = True
        finally:
            self._lock.release()

        # Perform thread startup operations outside the lock to avoid holding it too long
        sgate = threading.Event()

        dispatch_pool = LooperPool(UpnpDispatchLooper, "am-upnp-dispatch", min_loopers=5, max_loopers=10, highwater=5, daemon=True)
        dispatch_pool.start_pool()

        self._dispatch_pool = dispatch_pool

        for ifname in self._presence_interfaces:

            # We need a presence thread and callback thread for each interface we want to support
            sgate.clear()
            presence_thread = threading.Thread(target=self._thread_entry_for_presence, name=f"am-upnp-presence-{ifname}", args=(sgate, ifname), daemon=True)
            presence_thread.start()
            sgate.wait()

            sgate.clear()
            callback_thread = threading.Thread(target=self._thread_entry_for_callback, name=f"am-upnp-callback-{ifname}", args=(sgate, ifname), daemon=True)
            callback_thread.start()
            sgate.wait()
        
            self._callback_threads[ifname] = callback_thread
            self._presence_threads[ifname] = presence_thread

        # Create the M-SEARCH thread once, outside the interface loop
        sgate.clear()
        self._msearch_thread = threading.Thread(target=self._thread_entry_for_msearch, name="am-upnp-search", args=(sgate,), daemon=True)
        self._msearch_thread.start()
        sgate.wait()

        return


    def stop(self) -> None:
        """Stop all running threads and close sockets."""

        if self._stop_called:
            return

        self._stop_called = True
        self._running = False

        self._lock.acquire()
        try:
            for sock in self._presence_sockets.values():
                self._shutdown_and_close_socket(sock)

            for sock in self._callback_sockets.values():
                self._shutdown_and_close_socket(sock)

            if self._msearch_sock is not None:
                self._shutdown_and_close_socket(self._msearch_sock)
        finally:
            self._lock.release()

        # The listening sockets have a timeout, so the threads notice that the presence is no longer
        # running within the poll timeout, the joins are bounded so 'stop' always returns
        for th in self._presence_threads.values():
            th.join(UPNP_THREAD_JOIN_TIMEOUT)

        for th in self._callback_threads.values():
            th.join(UPNP_THREAD_JOIN_TIMEOUT)

        if self._msearch_thread is not None:
            self._msearch_thread.join(UPNP_THREAD_JOIN_TIMEOUT)

        if self._dispatch_pool is not None:
            self._dispatch_pool.shutdown()

        return

    def cleanup(self) -> None:
        """Forcefully clean up sockets and thread references after stopping."""

        self.stop()

        self._lock.acquire()
        try:
            self._presence_sockets.clear()
            self._callback_sockets.clear()
            self._callback_address_from_iface.clear()

            self._msearch_sock = None
        finally:
            self._lock.release()

        self._presence_threads.clear()
        self._callback_threads.clear()
        self._msearch_thread = None

        return


    def _shutdown_and_close_socket(self, sock: socket.socket):
        """
            Shuts down and closes a socket of the presence.  A socket that is not connected cannot be
            shut down, that error is expected and the socket is still closed.

            :param sock: The socket to shut down and close.
        """
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            # Sockets that are not connected (listening and UDP sockets) cannot be shut down on every platform
            pass

        sock.close()

        return

    def _create_search_socket(self) -> socket.socket:
        """
            Creates the socket used for M-SEARCH operations.  The socket is bound to an ephemeral port, so
            the local address is known before 'recvfrom' is called (required on Windows), and it has a
            timeout, so the M-SEARCH thread checks if the presence is still running.

            :returns: The M-SEARCH socket.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.bind(("", 0))
            sock.settimeout(UPNP_SOCKET_POLL_TIMEOUT)
        except OSError:
            sock.close()
            raise

        return sock

    def _get_callback_socket(self, ifname: str) -> socket.socket:
        """
            Return or create a callback service socket.
        """

        sock = None

        self._lock.acquire()
        try:

            if ifname in self._callback_sockets:
                sock = self._callback_sockets[ifname]
            else:
                ifaddr = get_ipv4_address(ifname)
                if ifaddr is not None:
                    temp_sock = None
                    try:
                        temp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        
                        # Bind to port 0 so we can get an ephimeral port
                        temp_sock.bind((ifaddr, 0))

                        # Get the ephimeral port assigned to our callback socket
                        _, port = temp_sock.getsockname()

                        # Listen with a larger backlog to handle bursts
                        temp_sock.listen(5)

                        # The accept loop wakes up to check if the presence is still running
                        temp_sock.settimeout(UPNP_SOCKET_POLL_TIMEOUT)

                        callback_addr = (ifaddr, port)

                        # Only store the socket if all operations succeeded
                        self._callback_sockets[ifname] = temp_sock
                        self._callback_address_from_iface[ifname] = callback_addr
                        sock = temp_sock
                        
                    except Exception:
                        # Clean up the socket if any operation failed
                        if temp_sock is not None:
                            try:
                                temp_sock.close()
                            except Exception:
                                pass  # Ignore errors during cleanup
                        raise

        finally:
            self._lock.release()

        return sock


    def _get_presence_socket(self, ifname: str) -> socket.socket:
        """
            Return or create the multicast socket for a given interface.
        """

        sock = None

        self._lock.acquire()
        try:
            if ifname not in self._presence_sockets:
                sock: socket.socket = create_multicast_listener_socket_for_iface(
                    ifname,
                    self._multicast_address,
                    self._multicast_port,
                    family=socket.AF_INET,
                    ttl=self._ttl,
                    timeout=UPNP_SOCKET_POLL_TIMEOUT,
                )
                self._presence_sockets[ifname] = sock
            else:
                sock = self._presence_sockets[ifname]
        finally:
            self._lock.release()
            
        return sock


    def _get_search_socket(self) -> socket.socket:
        """
            Return or create the socket used for M-SEARCH operations.
        """

        sock = None

        self._lock.acquire()
        try:
            if self._msearch_sock is None:
                self._msearch_sock = self._create_search_socket()

            sock = self._msearch_sock
        finally:
            self._lock.release()
            
        return sock


    def _process_callback(self, ifname: str, svc_addr: Tuple[str, int], accepted_sock: socket.socket):
        """
            Processes a subscription event (GENA NOTIFY) request that a device sent to a callback socket.
            The header is read and checked before the body is read: a request without a known 'SID' is
            answered with 412, a request without 'NT'/'NTS' or with an invalid 'Content-Length' with 400,
            invalid 'NT'/'NTS' with 412 and a body larger than the limit with 413.  The connection has a
            total deadline.

            :param ifname: The interface the request was received on.
            :param svc_addr: The address of the sender.
            :param accepted_sock: The accepted connection.
        """

        deadline = time.monotonic() + UPNP_CALLBACK_DEADLINE

        try:
            header_content, initial_body = self._read_callback_header(svc_addr, accepted_sock, deadline)
            if header_content is None:
                return

            try:
                req_line, req_headers = parse_http_headers(header_content)
            except ValueError:
                logger.debug("Callback request without a request line. svc_addr=%s", svc_addr)
                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_BAD_REQUEST)
                return

            if not req_line.upper().startswith("NOTIFY "):
                logger.debug("Callback request is not a NOTIFY request. svc_addr=%s request=%r", svc_addr, req_line)
                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_BAD_REQUEST)
                return

            sid = req_headers.get("SID", None)
            if sid is None:
                dbgmsg_lines = [
                    "Received subscription notification without an SID. svc_addr={}".format(svc_addr),
                    "REQUEST HEADERS:"
                ]

                for hdr_key, hdr_val in req_headers.items():
                    dbgmsg_lines.append("    {}:{}".format(hdr_key, hdr_val))

                dbgmsg = os.linesep.join(dbgmsg_lines)
                logger.debug(dbgmsg)

                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_PRECONDITION_FAILED)
                return

            known_sid = False
            self._lock.acquire()
            try:
                known_sid = sid in self._subscription_to_callback
            finally:
                self._lock.release()

            if not known_sid:
                logger.debug("Received subscription notification for an unknown SID. svc_addr=%s sid=%s", svc_addr, sid)
                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_PRECONDITION_FAILED)
                return

            nt = req_headers.get("NT", None)
            nts = req_headers.get("NTS", None)
            if nt is None or nts is None:
                logger.debug("Subscription notification without NT or NTS. svc_addr=%s sid=%s", svc_addr, sid)
                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_BAD_REQUEST)
                return

            if nt != "upnp:event" or nts != "upnp:propchange":
                logger.debug("Subscription notification with NT=%r NTS=%r. svc_addr=%s sid=%s", nt, nts, svc_addr, sid)
                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_PRECONDITION_FAILED)
                return

            content_length = 0
            if "CONTENT-LENGTH" in req_headers:
                content_length_str = req_headers["CONTENT-LENGTH"].strip()
                if not content_length_str.isdigit():
                    logger.debug("Invalid Content-Length %r. svc_addr=%s sid=%s", content_length_str, svc_addr, sid)
                    accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_BAD_REQUEST)
                    return
                content_length = int(content_length_str)

            if content_length > UPNP_CALLBACK_MAX_BODY_SIZE:
                logger.warning("Subscription notification body of %d bytes exceeds the limit of %d bytes. svc_addr=%s sid=%s",
                               content_length, UPNP_CALLBACK_MAX_BODY_SIZE, svc_addr, sid)
                accepted_sock.sendall(UPNP_CALLBACK_RESPONSE_TOO_LARGE)
                return

            req_body = self._read_callback_body(svc_addr, accepted_sock, initial_body, content_length, deadline)
            if req_body is None:
                return

            #TODO: Add package capture support for debugging callback requests

            self.dispatch_subscription_event_callback(ifname, sid, svc_addr, req_headers, req_body)

            # Send success response only after successful processing
            accepted_sock.sendall(UPNP_SUBSCRIPTION_NOTIFY_RESPONSE_OK)

        except Exception as ex:
            logger.error("Error processing callback from %s: %s", svc_addr, str(ex))
            # Don't send success response on error
        finally:
            # Always close the socket
            try:
                accepted_sock.close()
            except Exception:
                pass  # Ignore errors when closing socket

        return

    def _read_callback_header(self, svc_addr: Tuple[str, int], accepted_sock: socket.socket,
                              deadline: float) -> Tuple[Optional[bytes], bytes]:
        """
            Reads the header of a callback request, at most :data:`UPNP_CALLBACK_MAX_HEADER_SIZE` bytes.

            :param svc_addr: The address of the sender.
            :param accepted_sock: The accepted connection.
            :param deadline: The monotonic time by which the request must have been read.

            :returns: The header content (without the terminator) and the body bytes that were read with
                      the header, or ``(None, b"")`` when no complete header was received.
        """
        received = b""

        while self._running:
            if time.monotonic() > deadline:
                logger.error("Callback request header was not received before the deadline. svc_addr=%s", svc_addr)
                return None, b""

            nxtbuff = accepted_sock.recv(1024)
            if len(nxtbuff) == 0:
                break

            received += nxtbuff

            header_end = received.find(HTTP1_1_END_OF_HEADER)
            if header_end > -1:
                header_content = received[:header_end]
                initial_body = received[header_end + len(HTTP1_1_END_OF_HEADER):]
                return header_content, initial_body

            if len(received) > UPNP_CALLBACK_MAX_HEADER_SIZE:
                logger.error("Callback message header exceeded max size. svc_addr=%s", svc_addr)
                return None, b""

        logger.error("Callback message missing header terminator. svc_addr=%s", svc_addr)
        return None, b""

    def _read_callback_body(self, svc_addr: Tuple[str, int], accepted_sock: socket.socket, initial_body: bytes,
                            content_length: int, deadline: float) -> Optional[bytes]:
        """
            Reads the body of a callback request in bounded chunks.

            :param svc_addr: The address of the sender.
            :param accepted_sock: The accepted connection.
            :param initial_body: The body bytes that were read together with the header.
            :param content_length: The length of the body from the 'Content-Length' header.
            :param deadline: The monotonic time by which the request must have been read.

            :returns: The body, or ``None`` when the body was not received completely.
        """
        body_parts = [initial_body[:content_length]]
        read_so_far = len(body_parts[0])

        while read_so_far < content_length:
            if not self._running or time.monotonic() > deadline:
                logger.error("Callback request body was not received before the deadline. svc_addr=%s", svc_addr)
                return None

            chunk_size = min(content_length - read_so_far, UPNP_CALLBACK_READ_CHUNK_SIZE)
            nxtbuff = accepted_sock.recv(chunk_size)
            if len(nxtbuff) == 0:
                logger.error("Callback request body ended after %d of %d bytes. svc_addr=%s", read_so_far, content_length, svc_addr)
                return None

            body_parts.append(nxtbuff)
            read_so_far += len(nxtbuff)

        req_body = b"".join(body_parts)
        return req_body


    def _thread_entry_for_callback(self, sgate: threading.Event, ifname: str):
        """
            Thread loop used to listen for subscription callbacks.
        """

        sock = self._get_callback_socket(ifname)

        sgate.set()

        while self._running:

            if sock is None:
                sock = self._get_callback_socket(ifname)
                if sock is None:
                    time.sleep(1)
                    continue

            try:
                # Wait untile we get a connection or the socket is closed on us.
                rcv_sock, rcv_addr =  sock.accept()
                rcv_sock.settimeout(10.0)

                # Queue the callback workpacket for dispatching by the dispatch pool
                wkpacket = (self._process_callback, (ifname, rcv_addr, rcv_sock))
                
                self._dispatch_pool.push_work(wkpacket)

            except socket.timeout:
                # A timeout is expected, it lets the loop re-check 'self._running' so the thread can exit
                pass

            except OSError:
                if not self._running:
                    # If we are not running, then the socket was likely closed by stop()
                    break
                logger.exception(
                    "Unexpected OSError in callback thread for %s.",
                    ifname,
                )
                self._lock.acquire()
                try:
                    if sock is not None:
                        sock.close()

                    self._callback_sockets.pop(ifname, None)
                finally:
                    self._lock.release()
                sock = None
                continue

            except Exception as xcpt:
                err_type = type(xcpt).__name__
                logger.exception(
                    "Unexpected %s in callback thread for %s.",
                    err_type,
                    ifname,
                )
                self._lock.acquire()
                try:
                    if sock is not None:
                        sock.close()

                    self._callback_sockets.pop(ifname, None)
                finally:
                    self._lock.release()

                sock = None

        return


    def _thread_entry_for_msearch(self, sgate: threading.Event):
        """
            Thread loop used to send and receive M-SEARCH discovery messages.
        """

        self._lock.acquire()
        try:
            if self._msearch_sock is not None:
                try:
                    self._msearch_sock.close()
                except Exception:
                    # Best-effort close of the stale search socket; it is replaced with a new socket below.
                    pass
            self._msearch_sock = self._create_search_socket()
        finally:
            self._lock.release()

        sgate.set()

        while self._running:

            sock = self._get_search_socket()

            try:
                resp, addr = sock.recvfrom(4096)

            except socket.timeout:
                # A receive timeout is expected; it lets the loop re-check 'self._running' so the thread can exit.
                continue

            except OSError:
                if not self._running:
                    # If we are not running, then the socket was likely closed by stop()
                    break

                logger.exception("Unexpected OSError in the M-SEARCH thread, the search socket is created again.")

                self._lock.acquire()
                try:
                    if sock is not None:
                        sock.close()

                    if self._msearch_sock is sock:
                        self._msearch_sock = None
                finally:
                    self._lock.release()

                # Back off before the socket is created again, so a persistent error does not spin
                time.sleep(UPNP_SOCKET_ERROR_BACKOFF)
                continue

            # A reply that cannot be processed is logged, the thread continues with the next reply
            try:
                if resp.startswith(b"HTTP/"):
                    self.process_msearch_reply(addr, resp)
                else:
                    logger.debug(resp)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("Error while processing an M-SEARCH reply from %s.", addr)

        return


    def _thread_entry_for_presence(self, sgate: threading.Event, ifname: str):
        """
            Thread loop used to listen for SSDP presence messages.
            
            The presence thread entry point is called when the presence thread is
            started. It listens for incoming SSDP messages and dispatches them.
        """

        sgate.set()

        while self._running:

            sock = self._get_presence_socket(ifname)

            try:
                msg_in, addr = sock.recvfrom(4096)

                if msg_in.startswith(b"M-SEARCH * HTTP/"):
                    self.process_msearch(ifname, addr, msg_in)

                elif msg_in.startswith(b"NOTIFY * HTTP/"):
                    self.process_notify(ifname, addr, msg_in)
                
                else:
                    logger.debug(msg_in)

            except socket.timeout:
                # A receive timeout is expected; it lets the loop re-check 'self._running' so the thread can exit.
                pass

            except OSError:
                if not self._running:
                    # If we are not running, then the socket was likely closed by stop()
                    break
                logger.exception(
                    "Unexpected OSError in presence thread for %s.",
                    ifname,
                )
                self._lock.acquire()
                try:
                    if sock is not None:
                        sock.close()

                    self._presence_sockets.pop(ifname, None)
                finally:
                    self._lock.release()

            except Exception as xcpt:
                err_type = type(xcpt).__name__
                logger.exception(
                    "Unexpected %s in presence thread for %s.",
                    err_type,
                    ifname,
                )
                self._lock.acquire()
                try:
                    if sock is not None:
                        sock.close()

                    self._presence_sockets.pop(ifname, None)
                finally:
                    self._lock.release()

        return


    def _update_device(self, context: str, from_ip: str, usn: str, nts: str, msg_info: Dict[str, str]):
        """
            Update the device tables based on an SSDP notification.
        """

        location = msg_info.get("LOCATION")
        server = msg_info.get("SERVER")
        status = "unknown"

        if nts == "ssdp:alive":
            status = 'active'
            
            device_evidence = DeviceEvidence(usn=usn, status=status, server=server, location=location, ip=from_ip, other=msg_info, presence=self)
            
            self._lock.acquire()
            try:
                # If we got an alive message and were able to get a new description from the device,
                # then we know it is now active, remove the old device detail from the inactive devices
                # list and add our new device detail to the active devices list. 
                if usn in self._inactive_devices:
                    del self._inactive_devices[usn]

                self._active_devices[usn] = device_evidence
            finally:
                self._lock.release()

        elif nts == "ssdp:byebye":
            status = 'inactive'

            # this is a device bye-bye
            device_evidence = DeviceEvidence(usn=usn, status=status, server=server, location=location, ip=from_ip, other=msg_info, presence=self)

            self._lock.acquire()
            try:

                if usn in self._active_devices:
                    del self._active_devices[usn]


                self._inactive_devices[usn] = device_evidence
            finally:
                self._lock.release()

        logger.info(
            f"UPDATE DEVICE: context={context} usn={usn} status={status} location={location}"
        )

        return
