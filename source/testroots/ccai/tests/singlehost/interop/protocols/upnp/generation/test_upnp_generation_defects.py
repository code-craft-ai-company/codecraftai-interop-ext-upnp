"""
    Reproductions for the Mythos findings on the UPnP scan and service-proxy generator
    (MYT-008, MYT-216, MYT-361, MYT-741, MYT-742).  Every test FAILS on the current code
    and passes once the defect is fixed.
"""

import ast
import importlib.util
import os
import shutil
import tempfile

from types import SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import fromstring as xml_fromstring

import ccai.testbase as testbase

from ccai.interop.protocols.upnp.generation import upnpscan
from ccai.interop.protocols.upnp.generation.common import normalize_model_name
from ccai.interop.protocols.upnp.generation.upnpserviceproxygenerator import (
    generate_upnp_service_proxy,
    process_service_state_table,
)


SCPD_NS = "urn:schemas-upnp-org:service-1-0"


def _state_table(xml_body: str):
    root = xml_fromstring(
        f'<scpd xmlns="{SCPD_NS}"><serviceStateTable>{xml_body}</serviceStateTable></scpd>'
    )
    namespaces = {"": SCPD_NS}
    node = root.find("serviceStateTable", namespaces=namespaces)
    return process_service_state_table(node, namespaces=namespaces)


def _generate(variables_table: dict, events_table: dict) -> str:
    return generate_upnp_service_proxy(
        "ACME", "urn:schemas-upnp-org:service:Test:1", "Test1", "Test1ServiceProxy",
        variables_table, {}, events_table, {}
    )


def _class_body_names(source: str):
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            names = []
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name):
                            names.append(tgt.id)
            return names, node
    return [], None


class _FakeResponse:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self):
        return


def test_myt008_scan_device_description_stays_inside_scan_directory():
    work = tempfile.mkdtemp(prefix="upnp-scan-")
    try:
        devices_dir = os.path.join(work, "scan", "devices")
        os.makedirs(devices_dir)
        desc = SimpleNamespace(manufacturer="Bose", locationURL="http://192.0.2.5/desc.xml")
        # <devices>/Bose/../../../escaped-device.xml == <work>/escaped-device.xml
        device_name = normalize_model_name("../../../escaped-device")

        with patch.object(upnpscan.requests, "get", return_value=_FakeResponse(b"ATTACKER BYTES")):
            upnpscan.pull_device_description(devices_dir, device_name, desc)

        escaped = os.path.join(work, "escaped-device.xml")
        testbase.assert_equal(os.path.exists(escaped), False,
                              "device description was written outside the scan directory: %s" % escaped)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return


def test_myt008_scan_service_description_stays_inside_scan_directory():
    work = tempfile.mkdtemp(prefix="upnp-scan-")
    try:
        services_dir = os.path.join(work, "scan", "services")
        os.makedirs(services_dir)
        desc = SimpleNamespace(baseURL="http://192.0.2.5/", friendlyName="x")
        svc = SimpleNamespace(serviceType="urn:../../escaped-agency:service:Name:1", SCPDURL="/scpd.xml")

        with patch.object(upnpscan.requests, "get", return_value=_FakeResponse(b"ATTACKER BYTES")):
            upnpscan.pull_service_description(services_dir, desc, svc)

        escaped_dir = os.path.join(work, "escaped-agency")
        testbase.assert_equal(os.path.exists(escaped_dir), False,
                              "service description directory was created outside the scan directory: %s" % escaped_dir)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return


def test_myt216_generator_does_not_inject_code_from_scpd_strings():
    evil_type = 'string"}}\n    INJECTED = __import__("os").getpid()\n    X = {"a": {"b": "c'
    variables = {"Volume": {"name": "Volume", "dataType": evil_type, "sendEvents": "yes"}}
    source = _generate(variables, dict(variables))

    names, _ = _class_body_names(source)
    testbase.assert_equal("INJECTED" in names, False,
                          "SCPD dataType text became a statement in the generated class body: %s" % names)
    return


def test_myt361_generated_proxy_imports_resolve():
    variables, _types, events = _state_table(
        '<stateVariable sendEvents="yes"><name>Volume</name><dataType>ui2</dataType></stateVariable>'
    )
    source = _generate(variables, events)

    tree = ast.parse(source)
    unresolved = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            if importlib.util.find_spec(node.module.split(".")[0]) is None:
                unresolved.append(node.module)
                continue
            try:
                spec = importlib.util.find_spec(node.module)
            except ModuleNotFoundError:
                spec = None
            if spec is None:
                unresolved.append(node.module)

    testbase.assert_equal(unresolved, [], "generated proxy imports modules that do not exist")
    return


def test_myt741_generated_allowed_list_is_a_list():
    variables, _types, events = _state_table(
        '<stateVariable sendEvents="no"><name>TransportState</name><dataType>string</dataType>'
        '<allowedValueList><allowedValue>PLAYING</allowedValue><allowedValue>STOPPED</allowedValue></allowedValueList>'
        '</stateVariable>'
    )
    source = _generate(variables, events)

    _names, cls = _class_body_names(source)
    table = None
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign) and getattr(stmt.targets[0], "id", None) == "SERVICE_DEFAULT_VARIABLES":
            table = ast.literal_eval(stmt.value)

    allowed = table["TransportState"]["allowed_list"]
    testbase.assert_equal(isinstance(allowed, list), True,
                          "allowed_list is %s %r, expected a list" % (type(allowed).__name__, allowed))
    return


def test_myt742_state_variable_without_sendevents_is_evented():
    variables, _types, events = _state_table(
        '<stateVariable><name>Volume</name><dataType>ui2</dataType></stateVariable>'
    )
    testbase.assert_equal("Volume" in events, True,
                          "UDA default sendEvents='yes' not applied; events table: %s" % list(events))
    return
