"""
    .. module:: origin
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Helpers that keep the URLs a UPnP device description names on the device that served it.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Optional

from urllib.parse import urlparse


def url_hostname(url: Optional[str]) -> Optional[str]:
    """
        Gets the host name of an absolute URL, in lower case.

        :param url: The URL.

        :returns: The host name, or None when the URL is None, relative or cannot be parsed.
    """
    hostname = None

    if url is not None:
        try:
            hostname = urlparse(url).hostname
        except ValueError:
            hostname = None

    if hostname is not None:
        hostname = hostname.lower()

    return hostname


def is_url_on_host(url: Optional[str], hostname: Optional[str]) -> bool:
    """
        Indicates if a URL from a device description stays on the device's host.  A relative URL stays on the
        host, an absolute URL stays on the host when its host name is the host name given.  When no host name is
        given there is nothing to compare with and the URL is accepted.

        :param url: The URL from the device description.
        :param hostname: The host name of the device (the host the description was loaded from).

        :returns: True when the URL stays on the host.
    """
    on_host = True

    if url is not None and hostname is not None:
        url_host = url_hostname(url)
        if url_host is not None and url_host != hostname.lower():
            on_host = False

    return on_host
