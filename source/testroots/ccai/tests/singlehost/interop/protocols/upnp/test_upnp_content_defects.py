"""
    Reproductions for the Mythos findings on UPnP description/content parsing, SOAP and evented
    variables (MYT-042, MYT-217, MYT-359, MYT-360, MYT-362, MYT-363, MYT-558, MYT-740, MYT-744,
    MYT-860).  Every test FAILS on the current code and passes once the defect is fixed.

    UpnpServiceProxy and DeviceQueryManager need an established application persona (testbase
    provides one when the file runs in the repo's test tree).
"""

import time

from unittest.mock import patch
from xml.etree.ElementTree import fromstring as xml_fromstring

import ccai.testbase as testbase

from ccai.interop.protocols.upnp.constants import UPNP_SUBSCRIPTION_NOTIFY_RESPONSE_OK, UPNP_DEVICE1_NAMESPACE
from ccai.interop.protocols.upnp.content import didllite
from ccai.interop.protocols.upnp.content.didllite import (
    DidlItemMusicTrack, DidlLitePacket, DidlResource, parse_didl_lite_packet
)
from ccai.interop.protocols.upnp.mapping.devicedetailmapper import DeviceDetailMapper
from ccai.interop.protocols.upnp.model.description.deviceevidence import DeviceEvidence
from ccai.interop.protocols.upnp.model.description.specversion import SpecVersion
from ccai.interop.protocols.upnp.model.services.upnpserviceproxy import UpnpServiceProxy
from ccai.interop.protocols.upnp.soap import SoapProcessor, remove_extraneous_xml_declarations


class _Presence:
    """ A weak-referenceable stand-in for UpnpPresence. """


def _description(device_xml: str) -> str:
    return (
        f'<?xml version="1.0"?><root xmlns="{UPNP_DEVICE1_NAMESPACE}">'
        '<specVersion><major>1</major><minor>0</minor></specVersion>'
        f'<URLBase>http://192.0.2.5:8091/</URLBase>{device_xml}</root>'
    )


ROOT_DEVICE_HEAD = (
    '<deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>'
    '<friendlyName>Den</friendlyName><manufacturer>Bose</manufacturer>'
    '<modelName>SoundTouch 10</modelName><modelNumber>1</modelNumber>'
    '<UDN>uuid:BO5EBO5E-F00D-F00D-FEED-000C8A000001</UDN>'
)


def test_myt042_device_evidence_accepts_no_presence():
    # UpnpEmbeddedDevice (and UpnpRootDevice.initialize with no presence) build evidence with presence=None.
    try:
        evidence = DeviceEvidence(usn="uuid:emb::upnp:rootdevice", status="embedded", server="Embedded/1.0",
                                  location="embedded://localhost/embedded", ip="127.0.0.1", other={}, presence=None)
    except TypeError as xcpt:
        raise AssertionError("DeviceEvidence(presence=None) raised %r" % xcpt) from None
    testbase.assert_equal(evidence.presence, None)
    return


def test_myt042_embedded_device_can_be_constructed():
    from ccai.interop.protocols.upnp.model.description.embeddeddevicedesc import EmbeddedDeviceDesc
    from ccai.interop.protocols.upnp.model.devices.upnpembeddeddevice import UpnpEmbeddedDevice

    desc = EmbeddedDeviceDesc(specVersion=SpecVersion(major=1, minor=0),
                              deviceType="urn:schemas-upnp-org:device:MediaServer:1", friendlyName="emb",
                              manufacturer="BOSE", modelName="m", modelNumber="1", UDN="uuid:emb-1")
    try:
        UpnpEmbeddedDevice(desc)
    except TypeError as xcpt:
        raise AssertionError("UpnpEmbeddedDevice construction raised %r" % xcpt) from None
    return


def test_myt217_xml_declaration_strip_is_linear():
    content = "<?xml " * 10000
    started = time.monotonic()
    remove_extraneous_xml_declarations(content)
    elapsed = time.monotonic() - started
    testbase.assert_equal(elapsed < 1.0, True, "60 KB of '<?xml ' took %.2fs (quadratic regex)" % elapsed)
    return


def test_myt359_gena_ok_response_ends_header_block():
    testbase.assert_equal(UPNP_SUBSCRIPTION_NOTIFY_RESPONSE_OK.endswith(b"\r\n\r\n"), True,
                          "GENA 200 OK response does not end with CRLFCRLF")
    return


def test_myt360_didl_to_xml_is_well_formed_and_escaped():
    res = DidlResource(uri="http://192.0.2.5/a.mp3?x=1&y=2", protocol_info="http-get:*:audio/mpeg:*")
    track = DidlItemMusicTrack(oid="1", parent_id="0", restricted=True, title="Rock & Roll", res=res, creator="me")
    xml_text = DidlLitePacket([track]).to_xml()
    try:
        root = xml_fromstring(xml_text)
    except Exception as xcpt:  # pylint: disable=broad-except
        raise AssertionError("DidlLitePacket.to_xml() is not well-formed XML: %r" % xcpt) from None
    title = root.find(".//{http://purl.org/dc/elements/1.1/}title")
    testbase.assert_equal(title is not None and title.text == "Rock & Roll", True)
    return


def test_myt362_usn_with_empty_device_part_does_not_crash():
    evidence = DeviceEvidence(usn="::upnp:rootdevice", status="alive", server="s", location="http://x/",
                              ip="192.0.2.5", other={}, presence=_Presence())
    try:
        usn_dev = evidence.usn_dev
    except UnboundLocalError as xcpt:
        raise AssertionError("usn_dev raised %r" % xcpt) from None
    testbase.assert_equal(isinstance(usn_dev, str), True)
    return


def test_myt363_embedded_device_without_model_number_parses():
    doc = _description(
        '<device>' + ROOT_DEVICE_HEAD +
        '<deviceList><device>'
        '<deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>'
        '<friendlyName>Den server</friendlyName><manufacturer>Bose</manufacturer>'
        '<modelName>SoundTouch 10</modelName><UDN>uuid:emb-0001</UDN>'
        '</device></deviceList></device>'
    )
    root_el = xml_fromstring(doc)
    namespaces = {"": UPNP_DEVICE1_NAMESPACE}
    try:
        desc = DeviceDetailMapper.create_root_device_description(root_el, namespaces, SpecVersion(major=1, minor=0))
    except TypeError as xcpt:
        raise AssertionError("embedded device without <modelNumber> made the description unparsable: %r" % xcpt) from None
    testbase.assert_equal(len(desc.deviceList), 1)
    return


class _Resp:
    def __init__(self, content: bytes):
        self.status_code = 200
        self.content = content

    def iter_content(self, chunk_size=1):
        for index in range(0, len(self.content), chunk_size):
            yield self.content[index:index + chunk_size]

    def close(self):
        return


def test_myt558_device_of_unmapped_manufacturer_is_described():
    from ccai.interop.protocols.upnp import devicequerymanager
    from ccai.interop.protocols.upnp.devicequerymanager import DeviceQueryManager

    doc = _description(
        '<device><deviceType>urn:schemas-upnp-org:device:ZonePlayer:1</deviceType>'
        '<friendlyName>Kitchen</friendlyName><manufacturer>Sonos, Inc.</manufacturer>'
        '<modelName>One</modelName><UDN>uuid:RINCON_000E58000001</UDN></device>'
    ).encode()

    qmgr = DeviceQueryManager()
    with patch.object(devicequerymanager.requests, "get", return_value=_Resp(doc)) as get_patch:
        desc = qmgr.query_device_description("http://192.0.2.5:1400/xml/device_description.xml")

    testbase.assert_equal(desc is not None, True,
                          "a device whose manufacturer has no registered mapper is dropped from discovery")
    # MYT-218: the description is read without following redirects
    testbase.assert_equal(get_patch.call_args.kwargs.get("allow_redirects"), False)
    return


def test_myt218_oversized_device_description_is_not_parsed():
    from ccai.interop.protocols.upnp import devicequerymanager
    from ccai.interop.protocols.upnp.devicequerymanager import DeviceQueryManager

    doc = _description(
        '<device><deviceType>urn:schemas-upnp-org:device:ZonePlayer:1</deviceType>'
        '<friendlyName>' + ('x' * (devicequerymanager.UPNP_MAX_DESCRIPTION_SIZE + 10)) + '</friendlyName>'
        '<manufacturer>Sonos, Inc.</manufacturer><modelName>One</modelName><UDN>uuid:RINCON_000E58000001</UDN></device>'
    ).encode()

    qmgr = DeviceQueryManager()
    with patch.object(devicequerymanager.requests, "get", return_value=_Resp(doc)):
        desc = qmgr.query_device_description("http://192.0.2.5:1400/xml/device_description.xml")

    testbase.assert_equal(desc, None, "a device description larger than the limit was parsed")
    return


def test_myt740_parse_module_example_didl_packet():
    try:
        objects = parse_didl_lite_packet(didllite.EXAMPLE_DIDL_PACKET)
    except Exception as xcpt:  # pylint: disable=broad-except
        raise AssertionError("parse_didl_lite_packet(EXAMPLE_DIDL_PACKET) raised %r" % xcpt) from None
    testbase.assert_equal(len(objects) > 0, True)
    return


def test_myt744_entity_declaration_surfaces_defusedxml_error():
    processor = SoapProcessor()
    try:
        processor.parse_response("Play", b'<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>')
    except AttributeError as xcpt:
        raise AssertionError("defusedxml rejection masked as %r" % xcpt) from None
    except ValueError:
        pass
    return


class _RenderingControl(UpnpServiceProxy):
    SERVICE_TYPE = "urn:schemas-upnp-org:service:RenderingControl:1"
    SERVICE_EVENT_VARIABLES = {
        "Mute": {"data_type": "boolean", "default": None, "allowed_list": None},
        "Volume": {"data_type": "ui2", "default": None, "allowed_list": None},
    }


def test_myt860_evented_values_follow_declared_data_type():
    proxy = _RenderingControl()
    ns = "urn:schemas-upnp-org:event-1-0"
    pset = xml_fromstring(
        f'<e:propertyset xmlns:e="{ns}"><e:property><Mute>0</Mute></e:property>'
        '<e:property><Volume>42</Volume></e:property></e:propertyset>'
    )
    proxy._update_event_variables("192.0.2.5", "dev", pset.findall("{%s}property" % ns))  # pylint: disable=protected-access

    testbase.assert_equal(proxy.lookup_event_variable("Volume").value, 42)
    testbase.assert_equal(proxy.lookup_event_variable("Mute").value, False)
    return


def test_myt218_description_urls_stay_on_the_description_host():
    from ccai.interop.protocols.upnp.model.devices.upnprootdevice import device_description_find_components
    from ccai.interop.protocols.upnp.origin import is_url_on_host
    from xml.etree.ElementTree import ElementTree

    testbase.assert_equal(is_url_on_host("/ctl", "192.0.2.5"), True)
    testbase.assert_equal(is_url_on_host("http://192.0.2.5:9000/ctl", "192.0.2.5"), True)
    testbase.assert_equal(is_url_on_host("http://169.254.169.254/latest", "192.0.2.5"), False)

    # The description names a URLBase on another host than the LOCATION; the URLBase is not used
    doc = (
        f'<?xml version="1.0"?><root xmlns="{UPNP_DEVICE1_NAMESPACE}">'
        '<specVersion><major>1</major><minor>0</minor></specVersion>'
        '<URLBase>http://169.254.169.254/</URLBase>'
        '<device><deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType><friendlyName>Den</friendlyName>'
        '<manufacturer>Acme</manufacturer><modelName>One</modelName><UDN>uuid:abc-1</UDN></device></root>'
    )
    doc_tree = ElementTree(xml_fromstring(doc))
    _, url_base, _, _, _, _ = device_description_find_components("http://192.0.2.5:8091/desc.xml", doc_tree,
                                                                 namespaces={"": UPNP_DEVICE1_NAMESPACE})
    testbase.assert_equal(url_base, "http://192.0.2.5:8091")
    return


def test_myt218_absolute_control_url_on_another_host_is_not_called():
    from ccai.interop.protocols.upnp.model.services import upnpserviceproxy

    proxy = _RenderingControl()
    proxy._proxy_set_call_parameters("192.0.2.5:8091", "http://192.0.2.5:8091",  # pylint: disable=protected-access
                                     "http://169.254.169.254/ctl", "/evt")

    posted = []
    raised = None
    with patch.object(upnpserviceproxy.requests, "post", side_effect=lambda *args, **kwargs: posted.append(args)):
        try:
            proxy.call_action("GetVolume", {"InstanceID": 0, "Channel": "Master"})
        except RuntimeError as xcpt:
            raised = xcpt

    testbase.assert_equal(posted, [], "a controlURL on another host was called")
    testbase.assert_equal(raised is not None, True)
    return
