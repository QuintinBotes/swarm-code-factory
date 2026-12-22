"""Turn a rendered compose file into one that cannot reach the internet (#758).

    docker compose config --format json | python3 offline_compose.py > offline.json

Every image must already be here and every network is internal. The api starts only after
``no-way-out``, a container on all of those networks, has failed to reach the internet.
``--probe`` prints the Python that container runs. Used by ``offline-install.sh``.
"""

from __future__ import annotations

import json
import sys
from typing import Any

# Exits 0 when nothing outside answers. By address: a failing name lookup proves less.
PROBE = """
import socket, sys
for address in ("1.1.1.1", "8.8.8.8"):
    try:
        socket.create_connection((address, 443), timeout=5).close()
    except OSError:
        continue
    sys.exit(f"reached {address}")
print("no way out")
"""


def offline(config: dict[str, Any]) -> dict[str, Any]:
    for network in config["networks"].values():
        network["internal"] = True
    services = config["services"]
    services["no-way-out"] = {
        "image": services["api"]["image"],
        "entrypoint": ["python", "-c", PROBE],
        "networks": dict.fromkeys(config["networks"]),
        "restart": "no",
    }
    services["api"].setdefault("depends_on", {})["no-way-out"] = {
        "condition": "service_completed_successfully",
        "required": True,
    }
    for service in services.values():
        service.pop("build", None)
        service["pull_policy"] = "never"
    return config


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        print(PROBE)
    else:
        json.dump(offline(json.load(sys.stdin)), sys.stdout)
