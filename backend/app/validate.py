"""Checks of request fields that more than one route uses."""
import posixpath
import re

MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# One lowercase DNS label.
HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# A block device name such as sda or nvme0n1.
DISK = re.compile(r"^[A-Za-z0-9_.-]+$")
# A device as a mount names it: uuid:, partuuid:, lv:, md:, serial: or wwn: and a value, or a device name saved
# before those existed.
DISK_REF = re.compile(r"^((uuid|partuuid|lv|md|serial|wwn):[A-Za-z0-9._-]{1,128}|[A-Za-z0-9_.-]+)$")
OS_CHOICES = ("alpine",)           # design doc 1: v1 targets Alpine only
FS_CHOICES = ("ext4", "xfs")
# No spaces or newlines: the value becomes a field of /etc/fstab.
MOUNTPOINT = re.compile(r"/[A-Za-z0-9._/-]*")


class Invalid(ValueError):
    """A request field is wrong. The message goes to the client."""


def check_mountpoint(point):
    if (not isinstance(point, str) or not MOUNTPOINT.fullmatch(point) or point.startswith("//")
            or posixpath.normpath(point) != point):
        raise Invalid("mountpoint must be a normalized absolute path of letters, digits and . _ - /")
