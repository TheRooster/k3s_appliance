"""Kernel argument lines of worker images (specs/generic-worker-ops-plan.md, R3). The backend checks the lines of an
upload with check(), the installer checks the line of built-in Alpine with it, and ipxe.py fills in the URLs with
render(). A line goes into the kernel command of an iPXE script: a control character would end the line, $ starts an
iPXE setting expansion, and || && ; start another command.

Placeholders: {base_url} is the URL of the version's directory for the node's architecture, with a trailing slash.
{url:<role>} is the URL of the file of that role, such as {url:root} or {url:modloop}."""
import re

MAX_LENGTH = 1024
ROLE = re.compile(r"[a-z][a-z0-9_]{0,31}")
PLACEHOLDER = re.compile(r"\{(base_url|url:(%s))\}" % ROLE.pattern)
# iPXE ends a command at these, and what follows would start a new command. They are refused anywhere in the
# arguments, inside a word too, because the check must not depend on how iPXE splits words.
SEPARATORS = ("||", "&&", ";")


def check(value, roles):
    """value, or raise ValueError with the reason. roles are the file roles that {url:<role>} may name."""
    if not isinstance(value, str) or len(value) > MAX_LENGTH:
        raise ValueError("kernel_args must be a string of at most %d characters" % MAX_LENGTH)
    if not all(" " <= c <= "~" for c in value):
        raise ValueError("kernel_args may hold printable ASCII characters only")
    if "$" in value:
        raise ValueError("kernel_args may not hold $, which iPXE expands")
    for found in PLACEHOLDER.finditer(value):
        if found.group(2) and found.group(2) not in roles:
            raise ValueError("kernel_args names {url:%s}, and there is no %s file" % (found.group(2), found.group(2)))
    rest = PLACEHOLDER.sub("", value)
    if "{" in rest or "}" in rest:
        raise ValueError("kernel_args may hold braces only in {base_url} and {url:<role>}")
    if any(sep in value for sep in SEPARATORS):
        raise ValueError("kernel_args may not hold the iPXE command separators || && ;")
    return value


def render(value, base_url, files):
    """value with the placeholders filled in. base_url ends with a slash. files maps each role to its file name."""
    return PLACEHOLDER.sub(lambda m: base_url if m.group(1) == "base_url" else base_url + files[m.group(2)], value)
