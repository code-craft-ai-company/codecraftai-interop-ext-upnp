
from typing import Tuple

import os
import re

# The characters that are kept when a name reported by a device is used as a file or directory name,
# every other character is replaced with an underscore
UNSAFE_PATH_CHARACTERS = re.compile(r"[^A-Za-z0-9._-]")


def make_safe_path_component(name: str) -> str:
    """
        Reduces a name that is reported by a device (such as a manufacturer, model name, service agency
        or service name) to a name that is safe to use as a single file or directory name.  Characters
        other than letters, digits, '.', '_' and '-' are replaced with '_' and leading dots are replaced,
        so the name cannot contain a path separator and cannot be '.' or '..'.

        :param name: The name reported by the device.

        :returns: The name reduced to a safe file or directory name.
    """
    safe_name = UNSAFE_PATH_CHARACTERS.sub("_", name)

    stripped = safe_name.lstrip(".")
    safe_name = "_" * (len(safe_name) - len(stripped)) + stripped

    if len(safe_name) == 0:
        safe_name = "_"

    return safe_name


def verify_path_within_directory(root_directory: str, target_path: str) -> str:
    """
        Verifies that a path stays inside a root directory once it is resolved.

        :param root_directory: The directory that the path must stay inside of.
        :param target_path: The path to verify.

        :returns: The resolved target path.

        :raises ValueError: If the resolved target path is outside of the root directory.
    """
    root_real = os.path.realpath(root_directory)
    target_real = os.path.realpath(target_path)

    if os.path.commonpath([root_real, target_real]) != root_real:
        errmsg = f"The path '{target_path}' is outside of the directory '{root_directory}'."
        raise ValueError(errmsg)

    return target_real

def normalize_model_name(device_model_name: str) -> str:
    """
        Removes un-interesting or problematic characters from the model name.
        
        :param device_model_name: The device model name to normalize.
        
        :returns: The normalized model name with spaces removed.
        
        :raises ValueError: If device_model_name is None or empty.
    """
    if device_model_name is None:
        raise ValueError("device_model_name cannot be None")
    
    if not device_model_name.strip():
        raise ValueError("device_model_name cannot be empty")
    
    norm_model_name = device_model_name.replace(" ", "")
    return norm_model_name


def parse_device_type(device_type_str: str) -> Tuple[str, str]:
    """
        Parses a device type string and returns the Agency and the Name of the device type.
        
        :param device_type_str: The device type string to parse (e.g., "urn:schemas-upnp-org:device:MediaRenderer:1").
        
        :returns: A tuple containing the agency and device name.
        
        :raises ValueError: If the device_type_str is not a valid device URN format.
    """
    parts = device_type_str.split(":")
    
    if len(parts) != 5:
        errmsg = f"The device string provided '{device_type_str}' does not have the expected format 'urn:agency:device:name:version' (expected exactly 5 parts, got {len(parts)})."
        raise ValueError(errmsg)
    
    scheme = parts[0]
    agency = parts[1]
    dev_label = parts[2]
    device_name = parts[3]
    # version = parts[4] (not used in return but validates format)

    if scheme.lower() != "urn":
        errmsg = f"The device string provided '{device_type_str}' is not a urn."
        raise ValueError(errmsg)

    if dev_label.lower() != "device":
        errmsg = f"The device string provided '{device_type_str}' is not a device string."
        raise ValueError(errmsg)

    return agency, device_name


def parse_service_type(service_type_str: str) -> Tuple[str, str]:
    """
        Parses a service type string and returns the Agency and the Name of the service type.
        
        :param service_type_str: The service type string to parse (e.g., "urn:schemas-upnp-org:service:ContentDirectory:1").
        
        :returns: A tuple containing the agency and service name.
        
        :raises ValueError: If the service_type_str is not a valid service URN format.
    """
    parts = service_type_str.split(":")
    
    # Example of properly formed service type: "urn:schemas-upnp-org:service:ContentDirectory:1"
    if len(parts) != 5:
        errmsg = f"The service string provided '{service_type_str}' does not have the expected format 'urn:agency:service:name:version' (expected exactly 5 parts, got {len(parts)})."
        raise ValueError(errmsg)
    
    scheme = parts[0]
    agency = parts[1]
    svc_label = parts[2]
    service_name = parts[3]
    # version = parts[4] (not used in return but validates format)

    if scheme.lower() != "urn":
        errmsg = f"The service string provided '{service_type_str}' is not a urn."
        raise ValueError(errmsg)

    if svc_label.lower() != "service":
        errmsg = f"The service string provided '{service_type_str}' is not a service string."
        raise ValueError(errmsg)

    return agency, service_name

