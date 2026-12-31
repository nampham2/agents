"""Host adapters (catalogue entry T08): the only module that names a host.

T05 lands the per-host contract defaults and capabilities that contract validation needs, and the
`--version` probe recorded at freeze; T08 adds argv, environment and usage parsing.
"""

import os
import shutil
import subprocess
from typing import NamedTuple

NO_HOST = "none"
DEFAULT_HOST = "claude"
VERSION_TIMEOUT_SECONDS = 10.0


class HostDefaults(NamedTuple):
    tools: tuple[str, ...]
    allows_bypass: bool


HOSTS: dict[str, HostDefaults] = {
    "claude": HostDefaults(("Bash", "Read", "Edit", "Write", "Glob", "Grep"), True),
    "pi": HostDefaults(("read", "bash", "edit", "write"), False),
}
HOST_NAMES = (*HOSTS, NO_HOST)


def default_tools(name: str) -> list[str]:
    """The tool allowlist a contract gets when it names none; empty for `none`."""
    return list(HOSTS[name].tools) if name in HOSTS else []


def allows_bypass(name: str) -> bool:
    return name in HOSTS and HOSTS[name].allows_bypass


def host_version(name: str) -> str | None:
    """`<exe> --version` output, or None for `none`, a missing executable or a failing probe."""
    executable = shutil.which(name, path=os.environ.get("PATH")) if name in HOSTS else None
    if executable is None:
        return None
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = completed.stdout.decode("utf-8", "replace").strip()
    return text if completed.returncode == 0 and text else None
