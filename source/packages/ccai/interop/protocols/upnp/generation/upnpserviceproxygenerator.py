
"""
    .. module:: upnpgenerator
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Module that processes service descriptions and generates proxy service wrappers used
    to communicate with UPNP services.
    
    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>

"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


from typing import Optional, Tuple, Union

import io
import keyword
import os
import pprint
import sys

from xml.etree.ElementTree import Element
from xml.etree.ElementTree import fromstring as xml_fromstring

from ccai.xmodules.fspath import ensure_directory_is_package
from ccai.interop.protocols.upnp.generation.common import parse_service_type


# pylint: disable=unused-import

UPNP_SERVICE_NAMESPACE = "urn:schemas-upnp-org:service-1-0"


MANUFACTURER_TO_BASE_CLASSES = {
    'SonosInc': ("mojo.protocols.upnp.devices.embedded.upnpdevice", "SonosDevice")
}


CONTENT_PROXY_FILE_HEADER = """
    NOTE: This is a code generated file.  This file should not be edited directly.
"""


PROXY_BASE_CLASS_IMPORT = "from ccai.interop.protocols.upnp.model.services.upnpserviceproxy import UpnpServiceProxy"
PROXY_BASE_CLASS_NAME = "UpnpServiceProxy"


TEMPLATE_CLASS_PREFIX = """

from ccai.interop.protocols.upnp.aspects import AspectsUPnP, DEFAULT_UPNP_ASPECTS

%(base_class_import)s

class %(class_name)s(%(base_class_name)s):
    \"""
        This is a code generated proxy class to the %(service_name_doc)s service.
    \"""

    EXTENSION_KEY = %(extension_key)s

    SERVICE_MANUFACTURER = %(service_manufacturer)s
    SERVICE_TYPE = %(service_type)s

    SERVICE_DEFAULT_VARIABLES = %(svc_default_vars)s

    SERVICE_EVENT_VARIABLES = %(svc_event_vars)s
"""


TEMPLATE_ACTION_NO_RETURN = """
    def action_%(action_name)s(self%(in_params_comma)s%(in_params_list)s, *, aspects:AspectsUPnP=DEFAULT_UPNP_ASPECTS):
        \"""
            Calls the %(action_name)s action.
        \"""
        arguments = %(args_dict)s

        self.call_action(%(action_name_literal)s, arguments=arguments, aspects=aspects)

        return
"""


TEMPLATE_ACTION_WITH_RETURN = """
    def action_%(action_name)s(self%(in_params_comma)s%(in_params_list)s, *, extract_returns=True, aspects:AspectsUPnP=DEFAULT_UPNP_ASPECTS):
        \"""
            Calls the %(action_name)s action.

            :returns: %(out_params_list)s
        \"""
        arguments = %(args_dict)s

        out_params = self.call_action(%(action_name_literal)s, arguments=arguments, aspects=aspects)

        rtn_args = out_params
        if extract_returns:
            rtn_args = [out_params[k] for k in (%(out_params_list)s,)]
            if len(rtn_args) == 1:
                rtn_args = rtn_args[0]
            elif len(rtn_args) == 0:
                rtn_args = None

        return rtn_args
"""


def node_lower_strip_text(txt: Union[str, None]) -> Union[str, None]:
    """
        Converts text to lower case and strips leading and trailing whitespace if not None.

        :param txt: The text to convert to lower case and to strip.
    """
    if txt is not None:
        txt = txt.lower().strip()
    return txt


def node_strip_text(txt: Union[str, None]) -> Union[str, None]:
    """
        Strips leading and trailing whitespace from the given text if not None.

        :param txt: The text to strip.
    """
    if txt is not None:
        txt = txt.strip()
    return txt


def verify_generated_identifier(name: str, what: str) -> str:
    """
        Verifies that a name taken from a service description can be used as a Python identifier in
        generated code.  The names come from the device, so a name that is not a plain identifier
        is rejected instead of being written into the generated source.

        :param name: The name to verify.
        :param what: A description of what the name is used for, used in the error message.

        :returns: The verified name.

        :raises ValueError: If the name is not a valid Python identifier or is a Python keyword.
    """
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        errmsg = "The {} {!r} from the service description is not a valid Python identifier.".format(what, name)
        raise ValueError(errmsg)

    return name


def format_generated_literal(value, indent: str) -> str:
    """
        Formats a value as a Python literal for generated code.  Strings that come from a service
        description are always written with :func:`repr` so they cannot change the structure of the
        generated code.

        :param value: The value to format, a structure of dict, list, str and None values.
        :param indent: The indentation of the lines after the first line.

        :returns: The Python literal for the value.
    """
    literal = pprint.pformat(value, indent=4, width=120, sort_dicts=True)
    literal_lines = literal.splitlines()
    literal = ("\n" + indent).join(literal_lines)
    return literal


def default_service_id_for_service_type(service_type: str, service_name: str) -> str:
    """
        Creates the serviceId that a device normally publishes for a service type, following the
        convention of the UPnP Device Architecture 'urn:upnp-org:serviceId:<serviceName>'.

        :param service_type: The service type, such as 'urn:schemas-upnp-org:service:AVTransport:1'.
        :param service_name: The service name that is used when the service type is not a service URN.

        :returns: The serviceId for the service type.
    """
    id_name = service_name

    service_type_parts = service_type.split(":")
    if len(service_type_parts) == 5 and len(service_type_parts[3]) > 0:
        id_name = service_type_parts[3]

    service_id = "urn:upnp-org:serviceId:{}".format(id_name)
    return service_id


def generate_upnp_service_proxy(serviceManufacturer: str, serviceType: str, serviceName: str, className: str,
                                variablesTable: dict,typesTable: dict, eventsTable: dict, actionsTable: dict,
                                base_class_name: str=PROXY_BASE_CLASS_NAME,
                                base_class_import: str=PROXY_BASE_CLASS_IMPORT,
                                serviceId: Optional[str] = None) -> str:
    """
        Generates a service proxy using the parameters provided.  The names and values that come from
        the service description are written as Python literals with :func:`repr`, and the names that
        become Python identifiers (the class name, action names and argument names) must be valid
        identifiers.

        :param serviceManufacturer: The name of the manufacturer for the device that a service proxy is being generated for.
        :param serviceType: The service type of the service.
        :param serviceName: The name of the service the service proxy is being generated for.
        :param className: The name of the generated class.
        :param variablesTable: A table containing the information about the variables associated with a service.
        :param typesTable: A table containing the types associated with the variables used by the service.
        :param eventsTable: A table containing information about the events published by the services.
        :param actionsTable: A table containing information about the actions that can be called on the service.
        :param base_class_name: The name of the base class of the generated class.
        :param base_class_import: The import statement for the base class.
        :param serviceId: The serviceId that the devices publish for the service.  The 'EXTENSION_KEY' that
                          :class:`UpnpDeviceFactory` registers the class under is '<serviceType>/<serviceId>'.
                          Defaults to 'urn:upnp-org:serviceId:<serviceName>' (UPnP Device Architecture).

        :returns: The source code of the generated module.

        :raises ValueError: If a name that becomes a Python identifier is not a valid identifier.
    """
    # pylint: disable=unused-argument

    verify_generated_identifier(className, "class name")
    verify_generated_identifier(base_class_name, "base class name")

    if serviceId is None:
        serviceId = default_service_id_for_service_type(serviceType, serviceName)

    extension_key = "{}/{}".format(serviceType, serviceId)

    # The service name is written into the docstring, quotes and backslashes are escaped so it
    # cannot end the docstring
    service_name_doc = repr(str(serviceName)).replace("\\", "\\\\").replace('"', '\\"')

    variable_names_sorted = [ k for k in variablesTable.keys() ]
    variable_names_sorted.sort()

    event_variables = {}
    default_variables = {}

    for var_name in variable_names_sorted:
        variable_info = variablesTable[var_name]

        var_name = variable_info["name"]
        var_type = variable_info["dataType"]
        var_send_events = variable_info["sendEvents"]

        var_allowed_list = None
        if "allowedValueList" in variable_info:
            var_allowed_list = list(variable_info["allowedValueList"])

        var_default_value = None
        if "defaultValue" in variable_info:
            var_default_value = variable_info["defaultValue"]

        var_entry = {
            "data_type": var_type,
            "default": var_default_value,
            "allowed_list": var_allowed_list
        }

        if var_send_events == 'yes':
            event_variables[var_name] = var_entry
        else:
            default_variables[var_name] = var_entry

    class_fill_dict = {
        "base_class_name": base_class_name,
        "base_class_import": base_class_import,
        "class_name": className,
        "service_name_doc": service_name_doc,
        "extension_key": repr(extension_key),
        "service_manufacturer": repr(serviceManufacturer),
        "service_type": repr(serviceType),
        "svc_default_vars": format_generated_literal(default_variables, "    "),
        "svc_event_vars": format_generated_literal(event_variables, "    ")
    }

    spf = io.StringIO()
    spf.write('"""\n')
    spf.write(CONTENT_PROXY_FILE_HEADER)
    spf.write('"""\n')
    spf.write('\n')
    spf.write(TEMPLATE_CLASS_PREFIX % class_fill_dict)

    action_names_sorted = [ k for k in actionsTable.keys() ]
    action_names_sorted.sort()

    for action_name in action_names_sorted:

        action_info = actionsTable[action_name]

        verify_generated_identifier(action_name, "action name")

        in_params_list = ""
        out_params_list = ""

        args_dict = "{ }"
        args_in_keys = action_info["args_in_keys"]
        for arg_key in args_in_keys:
            verify_generated_identifier(arg_key, "argument name of action '{}'".format(action_name))
            if arg_key in ("self", "extract_returns", "aspects"):
                errmsg = "The argument name {!r} of action {!r} conflicts with a parameter of the generated method.".format(
                    arg_key, action_name)
                raise ValueError(errmsg)

        if len(args_in_keys) > 0:
            in_params_list = ", ".join(args_in_keys)
            args_dict = "{\n"
            for arg_key in args_in_keys:
                args_dict += '            %r: %s,\n' % (arg_key, arg_key)
            args_dict += "        }"

        in_params_comma = ""
        if len(in_params_list) > 0:
            in_params_comma = ", "

        args_out_keys = [ repr(ok) for ok in action_info["args_out_keys"] ]
        if len(args_out_keys) > 0:
            out_params_list = ", ".join(args_out_keys)

        action_fill = {
            "action_name": action_name,
            "action_name_literal": repr(action_name),
            "in_params_list": in_params_list,
            "in_params_comma": in_params_comma,
            "out_params_list": out_params_list,
            "args_dict": args_dict
        }
        if len(out_params_list) > 0:
            spf.write(TEMPLATE_ACTION_WITH_RETURN % action_fill)
        else:
            spf.write(TEMPLATE_ACTION_NO_RETURN % action_fill)

    return spf.getvalue()


def process_action_list(svcActionListNode: Element, namespaces: Optional[dict] = None) -> dict:
    """
        Processes the action list node for a service description and creates a table with all the actions available
        on the service.

        :param svcActionListNode: The action list xml node from the serivce description document.
        :param namespace: The namespace to use when processing the XML dom nodes.

        :returns: Returns a table of actions supported by the service.
    """
    actionsTable = {}

    actionNodeList = svcActionListNode.findall("action", namespaces=namespaces)
    for actionNode in actionNodeList:
        action_name_node = actionNode.find("name", namespaces=namespaces)
        if action_name_node is None:
            continue  # Skip actions without names
        action_name = node_strip_text(action_name_node.text)
        
        args_in_keys = []
        args_in_table = {}
        args_out_keys = []
        args_out_table = {}

        argumentListNode = actionNode.find("argumentList", namespaces=namespaces)
        if argumentListNode is not None:
            argumentNodeList = argumentListNode.findall("argument", namespaces=namespaces)
            for argumentNode in argumentNodeList:
                arg_info = {}
                
                arg_name_node = argumentNode.find("name", namespaces=namespaces)
                arg_direction_node = argumentNode.find("direction", namespaces=namespaces)
                
                if arg_name_node is None or arg_direction_node is None:
                    continue  # Skip arguments missing required fields
                    
                arg_name = node_strip_text(arg_name_node.text)
                arg_direction = node_lower_strip_text(arg_direction_node.text)

                arg_related = None
                argRelatedNode = argumentNode.find("relatedStateVariable", namespaces=namespaces)
                if argRelatedNode is not None:
                    arg_related = node_strip_text(argRelatedNode.text)

                arg_info["name"] = arg_name
                arg_info["direction"] = arg_direction
                arg_info["relatedStateVariable"] = arg_related

                if arg_direction == "in":
                    args_in_keys.append(arg_name)
                    args_in_table[arg_name] = arg_info
                elif arg_direction == "out":
                    args_out_keys.append(arg_name)
                    args_out_table[arg_name] = arg_info
                else:
                    raise ValueError("Invalid argument direction %s" % arg_direction)

        action_info = {
            "name": action_name,
            "args_in": args_in_table,
            "args_in_keys": args_in_keys,
            "args_out": args_out_table,
            "args_out_keys": args_out_keys
        }

        actionsTable[action_name] = action_info

    return actionsTable


def process_service_state_table(svcStateTableNode: Element, namespaces: Optional[dict] = None) -> Tuple[dict, dict, dict]:
    """
        Processes the action list node for a service description and creates a table with all the actions available
        on the service.

        :param svcStateTableNode: The state table XML node from the serivce description document.
        :param namespace: The namespace to use when processing the XML dom nodes.

        :returns: Returns tables for the variables, types and events supported by the service.
    """
    variablesTable = {}
    typesTable = {}
    eventsTable = {}

    stateVariableNodeList = svcStateTableNode.findall("stateVariable", namespaces=namespaces)

    for stateVariableNode in stateVariableNodeList:

        variable_info = {}

        var_name_node = stateVariableNode.find("name", namespaces=namespaces)
        if var_name_node is None:
            continue  # Skip variables without names
        var_name = node_strip_text(var_name_node.text)
        variable_info["name"] = var_name

        # The UPnP Device Architecture defaults 'sendEvents' to 'yes'
        send_events = "yes"
        if "sendEvents" in stateVariableNode.attrib:
            send_events = node_lower_strip_text(stateVariableNode.attrib["sendEvents"])
        else:
            sendEventsNode = stateVariableNode.find("sendEventsAttribute", namespaces=namespaces)
            if sendEventsNode is not None:
                send_events = node_lower_strip_text(sendEventsNode.text)

        variable_info["sendEvents"] = send_events

        var_type_node = stateVariableNode.find("dataType", namespaces=namespaces)
        if var_type_node is None:
            continue  # Skip variables without data types
        if var_type_node.text is None:
            continue  # Skip variables with empty data types
        var_type = var_type_node.text.strip()
        variable_info["dataType"] = var_type

        allowedValueListNode = stateVariableNode.find("allowedValueList", namespaces=namespaces)
        if allowedValueListNode is not None:
            allowed_value_list = []
            for allowedValueNode in allowedValueListNode.findall("allowedValue", namespaces=namespaces):
                allowed_value = node_strip_text(allowedValueNode.text)
                allowed_value_list.append(allowed_value)
            variable_info["allowedValueList"] = allowed_value_list

        defaultValueNode = stateVariableNode.find("defaultValue", namespaces=namespaces)
        if defaultValueNode is not None:
            default_value = node_strip_text(defaultValueNode.text)
            variable_info["defaultValue"] = default_value

        if var_name.startswith("A_ARG_TYPE_"):
            typesTable[var_name] = variable_info
        else:
            variablesTable[var_name] = variable_info
            if send_events == "yes":
                eventsTable[var_name] = variable_info

    return variablesTable, typesTable, eventsTable


def generate_service_proxies(svc_desc_directory: str, svc_proxy_directory: str):
    """
        Processes the XML service description documents in the description documents folder and generates the
        service proxy modules.  Then outputs the generated proxy modules to the service proxy foloder specified.

        :param svc_desc_directory: The directory that contains the service description documents to process.
        :param svc_proxy_directory: The directory that is the output directory for the service proxy modules.
    """
    for dirpath, _, filenames in os.walk(svc_desc_directory, topdown=True):
        for nxtfile in filenames:

            serviceType, nxtfile_ext = os.path.splitext(nxtfile)
            if nxtfile_ext != ".xml":
                continue

            serviceManufacturer = os.path.basename(dirpath)

            svc_content = None

            fullpath = os.path.join(dirpath, nxtfile)
            with open(fullpath, 'r') as xf:
                svc_content = xf.read()

            docNode = xml_fromstring(svc_content)
            if docNode is not None:

                namespaces = None
                doc_node_tag = docNode.tag
                # Extract namespace from tag format: {namespace}tagname
                if doc_node_tag.startswith("{") and "}" in doc_node_tag:
                    end_brace_pos = doc_node_tag.find("}")
                    if end_brace_pos > 1:  # Must have at least one character between { and }
                        default_ns = doc_node_tag[1:end_brace_pos]  # Extract between { and }
                        namespaces = {"": default_ns}

                variablesTable = {}
                typesTable = {}
                eventsTable = {}

                svcStateTableNode = docNode.find("serviceStateTable", namespaces=namespaces)
                if svcStateTableNode is not None:
                    variablesTable, typesTable, eventsTable = process_service_state_table(svcStateTableNode, namespaces=namespaces)

                if serviceType.find("DeviceProperties") > 0:
                    print("found")

                actionsTable = {}
                actionListNode = docNode.find("actionList", namespaces=namespaces)
                if actionListNode is not None:
                    actionsTable = process_action_list(actionListNode, namespaces=namespaces)

                ensure_directory_is_package(svc_proxy_directory, package_title="Services directory module")

                manufacturerDir = os.path.join(svc_proxy_directory, serviceManufacturer)
                if not os.path.exists(manufacturerDir):
                    os.makedirs(manufacturerDir)

                # Use the existing parse_service_type function for consistent parsing
                try:
                    service_agency, service_name_base = parse_service_type(serviceType)
                    # Extract version from the original serviceType if present
                    service_type_parts = serviceType.split(":")
                    if len(service_type_parts) >= 5:
                        version = service_type_parts[-1]
                        # Only append version if it's numeric and doesn't create redundancy
                        if version.isdigit():
                            # Check if service name already ends with this exact version number
                            if (service_name_base.endswith(version) and 
                                len(service_name_base) > len(version)):
                                # Verify it's a proper version suffix by checking the character before the version
                                prefix_part = service_name_base[:-len(version)]
                                # The character before version should not be a digit (proper version suffix)
                                if prefix_part and not prefix_part[-1].isdigit():
                                    serviceName = service_name_base  # Already has version
                                else:
                                    serviceName = service_name_base + version  # Append version
                            else:
                                serviceName = service_name_base + version  # Append version
                        else:
                            serviceName = service_name_base
                    else:
                        serviceName = service_name_base
                except ValueError as e:
                    print(f"Warning: Could not parse service type '{serviceType}': {e}", file=sys.stderr)
                    # Consistent fallback logic for backward compatibility
                    service_type_parts = serviceType.split(":")
                    if len(service_type_parts) >= 4:
                        # Use the service name part (4th element in URN format)
                        service_name_part = service_type_parts[3]
                        # Sanitize the service name part
                        service_name_part = service_name_part.replace("-", "")
                        
                        if len(service_type_parts) >= 5:
                            version_part = service_type_parts[4]
                            # Only append version if it's numeric and not already present
                            if version_part.isdigit() and not service_name_part.endswith(version_part):
                                serviceName = service_name_part + version_part
                            else:
                                serviceName = service_name_part
                        else:
                            serviceName = service_name_part
                    else:
                        # Last resort: create a safe service name from the entire service type
                        # Remove URN prefix and sanitize
                        safe_name = serviceType
                        if safe_name.startswith("urn:"):
                            # Remove common URN prefixes to shorten the name
                            safe_name = safe_name.replace("urn:schemas-upnp-org:service:", "")
                            safe_name = safe_name.replace("urn:", "")
                        # Replace problematic characters and limit length
                        safe_name = safe_name.replace(":", "").replace("-", "").replace(".", "")
                        # Limit to reasonable length and ensure it starts with a letter
                        serviceName = safe_name[:50] if safe_name else "UnknownService"
                        if len(serviceName) == 0 or not serviceName[0].isalpha():
                            serviceName = "Service" + serviceName if len(serviceName) > 0 else "UnknownService"

                className = serviceName + "ServiceProxy"
                file_base = className.lower() + ".py"

                dest_file_full = os.path.join(manufacturerDir, file_base)
                content = generate_upnp_service_proxy(serviceManufacturer, serviceType, serviceName,
                        className, variablesTable, typesTable, eventsTable, actionsTable)

                with open(dest_file_full, 'w') as df:
                    df.write(content)

            else:
                errmsg = "WARNING: No service node found in file:\n    %s\n" % fullpath
                print(errmsg, file=sys.stderr)

    return


