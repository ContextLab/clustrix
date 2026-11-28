"""Neutral names for the machines and accounts an evidence run touches.

The output of ``verify_cluster_usecases.py`` and ``collect_execution_evidence.py``
is committed under ``docs/evidence/``, so it must not name the hosts or the
accounts it ran on. A :class:`Redactor` learns those names as each target is
configured and rewrites every line before it is printed:

* a target's host becomes its label ("SLURM cluster", "ssh GPU host"), and any
  other machine in the same domain -- a compute node the scheduler chose --
  becomes "<label> node <n>", numbered in the order they appear;
* this machine's hostname becomes "local", and its username, like each
  target's, ``<user>``;
* a ``remote_work_dir`` given as an absolute path becomes ``<remote_work_dir>``;
* a path ending in the username (a home directory) becomes ``~``, and any
  other occurrence of the username ``<user>``.

:func:`install` puts one in front of ``sys.stdout`` and ``sys.stderr``, so a
traceback is rewritten too. A name the redactor was never told about, and that
is not in a target's domain, is printed as it is.
"""

import getpass
import io
import ipaddress
import platform
import re
import socket
import sys
from pathlib import Path
from typing import Dict, List, Optional, Pattern, Tuple

#: A character that may continue a hostname or username on either side.
_NAME_CHAR = r"A-Za-z0-9-"


def _isolated(text: str) -> str:
    """A pattern for ``text`` not glued to a longer name on either side."""
    return rf"(?<![{_NAME_CHAR}]){re.escape(text)}(?![{_NAME_CHAR}])"


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class Redactor:
    """Rewrites text so it names no host and no account."""

    def __init__(self) -> None:
        # Applied in this order: work directories, exact names, domains, homes,
        # usernames. An exact name comes before its domain so that this
        # machine, in the same domain as a cluster, is "local".
        self._work_dirs: List[Tuple[str, str]] = []
        self._names: Dict[str, str] = {}
        self._domains: List[Tuple[Pattern[str], str]] = []
        self._nodes: Dict[str, str] = {}
        self._users: List[str] = []
        for name in {socket.gethostname(), platform.node()}:
            if name:
                self.name(name, "local")
        home = str(Path.home())
        if home not in ("", "/"):
            self._work_dirs.append((home, "~"))
        self._users.append(getpass.getuser())

    def name(self, host: str, label: str) -> None:
        """Print ``host``, and its first label when it has a domain, as ``label``."""
        self._names[host] = label
        if "." in host and not _is_address(host):
            self._names.setdefault(host.split(".", 1)[0], label)

    def target(
        self,
        label: str,
        host: Optional[str] = None,
        username: Optional[str] = None,
        remote_work_dir: Optional[str] = None,
    ) -> None:
        """Learn what one target is called and what it must not be called."""
        if host:
            self.name(host, label)
            if "." in host and not _is_address(host):
                domain = host.split(".", 1)[1]
                if "." in domain:
                    pattern = re.compile(
                        rf"(?<![{_NAME_CHAR}.])[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
                        rf"\.{re.escape(domain)}(?![{_NAME_CHAR}])"
                    )
                    self._domains.append((pattern, label))
        if remote_work_dir and remote_work_dir.startswith("/"):
            self._work_dirs.append((remote_work_dir.rstrip("/"), "<remote_work_dir>"))
        if username and username not in self._users:
            self._users.append(username)

    def _node(self, match: "re.Match[str]", label: str) -> str:
        found = match.group(0)
        if found in self._names:
            return self._names[found]
        if found not in self._nodes:
            count = sum(1 for v in self._nodes.values() if v.startswith(label + " "))
            self._nodes[found] = f"{label} node {count + 1}"
        return self._nodes[found]

    def __call__(self, text: str) -> str:
        for path, replacement in sorted(self._work_dirs, key=lambda p: -len(p[0])):
            text = text.replace(path, replacement)
        for name in sorted(self._names, key=len, reverse=True):
            text = re.sub(_isolated(name), self._names[name], text)
        for pattern, label in self._domains:
            text = pattern.sub(lambda m, label=label: self._node(m, label), text)
        for user in self._users:
            home = rf"(?<![\w~/])/(?:[\w.-]+/)*{re.escape(user)}(?![\w.-])"
            text = re.sub(home, "~", text)
            text = re.sub(
                rf"(?<![A-Za-z0-9]){re.escape(user)}(?![A-Za-z0-9])", "<user>", text
            )
        return text


class _RedactingStream(io.TextIOBase):
    """A text stream that redacts what is written before passing it on."""

    def __init__(self, stream, redact: Redactor) -> None:
        self._stream = stream
        self._redact = redact

    def write(self, text: str) -> int:
        self._stream.write(self._redact(text))
        return len(text)

    def flush(self) -> None:
        self._stream.flush()


def install(redact: Redactor) -> None:
    """Redact everything printed from now on, errors included."""
    sys.stdout = _RedactingStream(sys.stdout, redact)
    sys.stderr = _RedactingStream(sys.stderr, redact)
