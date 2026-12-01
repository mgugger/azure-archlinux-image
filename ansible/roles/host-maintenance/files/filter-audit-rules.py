#!/usr/bin/python
import os
import re
import sys
import tempfile
from pathlib import Path


path = Path(sys.argv[1])
content = path.read_text()
result = []
removed = 0

for line in content.splitlines(keepends=True):
    match = re.match(r"^\s*-w\s+(.+?)\s+-(?:p|k)\s+", line)
    references = [match.group(1)] if match else re.findall(r"-(?:F)\s+(?:path|dir|exe)=([^\s]+)", line)
    if references and any(not os.path.lexists(reference) for reference in references):
        removed += 1
        continue
    result.append(line)

if removed:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.writelines(result)
        os.chmod(temporary, path.stat().st_mode)
        os.chown(temporary, path.stat().st_uid, path.stat().st_gid)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise

print(removed)
