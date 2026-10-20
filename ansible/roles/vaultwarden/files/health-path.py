"""Print only the readiness path, never the rest of Vaultwarden's settings."""
import json
from pathlib import Path
import shlex
import sys
from urllib.parse import quote, urlsplit


def health_path(environment_file, config_file):
    domain = ""
    for line in Path(environment_file).read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "DOMAIN":
            words = shlex.split(value, comments=True)
            domain = words[0] if words else ""
    config = Path(config_file)
    if config.exists():
        # Settings saved by the admin UI take precedence over the environment.
        domain = json.loads(config.read_text()).get("domain") or domain
    return quote(urlsplit(domain).path.rstrip("/") + "/alive", safe="/%")


if __name__ == "__main__":
    print(health_path(*sys.argv[1:]))
