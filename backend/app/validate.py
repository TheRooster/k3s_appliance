"""Checks of request fields that more than one route uses."""
import re

MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# One lowercase DNS label.
HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# A block device name such as sda or nvme0n1.
DISK = re.compile(r"^[A-Za-z0-9_.-]+$")


class Invalid(ValueError):
    """A request field is wrong. The message goes to the client."""
