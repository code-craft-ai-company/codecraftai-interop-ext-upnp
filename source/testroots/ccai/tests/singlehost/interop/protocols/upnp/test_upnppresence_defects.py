"""
    Reproductions for the Mythos findings on UpnpPresence and UpnpSearchWindow
    (MYT-009, MYT-046, MYT-047, MYT-218, MYT-272, MYT-366, MYT-367).  Every test FAILS on the
    current code and passes once the defect is fixed.

    Nothing here listens on a network address: the callback HTTP handling is driven through a
    socketpair, the presence is started with no interfaces (no multicast or callback sockets), and
    the M-SEARCH socket it creates is never bound.  The presence needs an established application
    persona (testbase provides one when the file runs in the repo's test tree).
"""

import socket
import threading
import time
import weakref

from datetime import datetime, timedelta

import ccai.testbase as testbase

from ccai.interop.protocols.upnp.upnppresence import UpnpPresence
from ccai.interop.protocols.upnp.upnpsearchwindow import UpnpSearchWindow


class _ActiveWindow:
    def __init__(self):
        self.added = []

    def is_active(self):
        return True

    def add_device(self, usn, detail):
        self.added.append(usn)


def _presence() -> UpnpPresence:
    return UpnpPresence(presence_interfaces=[])


def test_myt009_msearch_reply_without_server_header_is_tolerated():
    presence = _presence()
    reply = b"HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\nUSN: uuid:x::upnp:rootdevice\r\n\r\n"
    try:
        presence.process_msearch_reply(("192.0.2.5", 1900), reply)
    except KeyError as xcpt:
        raise AssertionError("a reply without SERVER/LOCATION raised %r on the receive thread" % xcpt) from None
    return


def test_myt046_dispatch_pool_runs_work_packets():
    presence = _presence()
    # Keep the M-SEARCH thread out of this test: open its start gate and return.
    presence._thread_entry_for_msearch = lambda sgate: sgate.set()  # pylint: disable=protected-access
    presence.start()
    try:
        called = threading.Event()
        presence._dispatch_pool.push_work((lambda *args: called.set(), ("lo", ("127.0.0.1", 1), None)))  # pylint: disable=protected-access
        testbase.assert_equal(called.wait(2.0), True,
                              "the GENA dispatch pool did not run a (callable, args) work packet")
    finally:
        presence._running = False  # pylint: disable=protected-access
    return


def test_myt047_stop_returns_promptly():
    presence = _presence()
    presence.start()

    stopper = threading.Thread(target=presence.stop, daemon=True)
    stopper.start()
    stopper.join(3.0)
    testbase.assert_equal(stopper.is_alive(), False,
                          "UpnpPresence.stop() did not return within 3s (blocked recvfrom/accept never wakes)")
    return


def test_myt218_location_on_foreign_host_is_not_fetched():
    presence = _presence()
    fetched = []
    presence._query_manager.query_device_description = lambda url, *a, **k: fetched.append(url)  # pylint: disable=protected-access
    window = _ActiveWindow()
    presence._search_windows["w"] = weakref.ref(window)  # pylint: disable=protected-access

    reply = (b"HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\nUSN: uuid:x::upnp:rootdevice\r\n"
             b"SERVER: x UPnP/1.0 y\r\nLOCATION: http://127.0.0.1:8500/v1/agent/self\r\n\r\n")
    presence.process_msearch_reply(("192.0.2.5", 1900), reply)

    testbase.assert_equal(fetched, [], "LOCATION on a host other than the replying device was fetched")
    return


def _callback_exchange(presence: UpnpPresence, request: bytes, close_write: bool = True) -> bytes:
    server_side, client_side = socket.socketpair()
    server_side.settimeout(5.0)
    client_side.settimeout(5.0)
    try:
        client_side.sendall(request)
        if close_write:
            client_side.shutdown(socket.SHUT_WR)
        presence._running = True  # pylint: disable=protected-access
        worker = threading.Thread(target=presence._process_callback,  # pylint: disable=protected-access
                                  args=("lo", ("127.0.0.1", 40000), server_side), daemon=True)
        worker.start()
        worker.join(5.0)
        reply = b""
        try:
            while True:
                chunk = client_side.recv(4096)
                if not chunk:
                    break
                reply += chunk
        except OSError:
            pass
        return reply
    finally:
        presence._running = False  # pylint: disable=protected-access
        client_side.close()


def test_myt272_oversized_content_length_is_rejected():
    presence = _presence()
    reply = _callback_exchange(
        presence,
        b"NOTIFY / HTTP/1.1\r\nHOST: 127.0.0.1\r\nNT: upnp:event\r\nNTS: upnp:propchange\r\n"
        b"SID: uuid:unknown\r\nContent-Length: 10000000\r\n\r\n<e:propertyset/>"
    )
    testbase.assert_equal(reply.startswith(b"HTTP/1.1 413") or reply.startswith(b"HTTP/1.1 400")
                          or reply.startswith(b"HTTP/1.1 412"), True,
                          "a 10 MB Content-Length was accepted and answered %r" % reply[:40])
    return


def test_myt366_callback_without_sid_gets_412():
    presence = _presence()
    reply = _callback_exchange(presence, b"NOTIFY / HTTP/1.1\r\nHOST: x\r\nContent-Length: 3\r\n\r\nabc")
    testbase.assert_equal(reply.startswith(b"HTTP/1.1 412"), True,
                          "request without SID was answered %r instead of 412" % reply[:40])
    return


class _WindowOwner:
    def search_window_closed(self, window_id):
        return


def test_myt367_empty_limit_to_waits_for_the_window():
    owner = _WindowOwner()
    start = datetime.now()
    window = UpnpSearchWindow(owner, "w", start, start + timedelta(seconds=2), 0.1, limit_to=[])
    started = time.monotonic()
    window.start()
    window.wait(timeout=5)
    elapsed = time.monotonic() - started
    testbase.assert_equal(elapsed >= 1.5, True,
                          "a 2s window with limit_to=[] closed after %.2fs" % elapsed)
    return


def test_myt561_search_socket_is_bound_and_has_a_timeout():
    # The socket module is replaced, so no socket is opened; only the setup calls are recorded
    from unittest.mock import patch
    from ccai.interop.protocols.upnp import upnppresence

    class _RecordingSocket:
        def __init__(self, *args):
            self.calls = []

        def bind(self, addr):
            self.calls.append(("bind", addr))

        def settimeout(self, value):
            self.calls.append(("settimeout", value))

        def close(self):
            self.calls.append(("close",))

    with patch.object(upnppresence.socket, "socket", _RecordingSocket):
        sock = _presence()._create_search_socket()  # pylint: disable=protected-access

    testbase.assert_equal(sock.calls, [("bind", ("", 0)), ("settimeout", upnppresence.UPNP_SOCKET_POLL_TIMEOUT)])
    return
