"""Render a reconciler template the way the reconciler does, validate it, then install it.

Usage: render_config.py TEMPLATE DATA_JSON DEST MODE VALIDATE...
VALIDATE is a command. The token {} becomes the path of the rendered temp file.
Prints "changed" when DEST got new content. Needs the repository on PYTHONPATH.
"""
import json
import os
import subprocess
import sys
import tempfile

from appliance_common.pipeline import render

template_path, data_path, dest, mode, *validate = sys.argv[1:]
with open(template_path) as f, open(data_path) as g:
    text = render(f.read(), json.load(g))
try:
    with open(dest) as f:
        if f.read() == text:
            sys.exit(0)
except FileNotFoundError:
    pass
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=os.path.basename(dest) + ".")
try:
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, int(mode, 8))
    if validate:
        subprocess.run([tmp if a == "{}" else a for a in validate], check=True, stdout=subprocess.DEVNULL)
    os.replace(tmp, dest)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
print("changed")
