"""Neutral names for the machines and accounts an evidence run touches.

The output of ``verify_cluster_usecases.py`` and ``collect_execution_evidence.py``
is committed under ``docs/evidence/``, so it must not name the hosts or the
accounts it ran on. A :class:`Redactor` learns those names -- as soon as each
is read, before anything that can fail and print it -- and rewrites every line
before it is printed:

* a target's host, and every address it resolves to, becomes its label
  ("SLURM cluster", "ssh GPU host"); any other machine in the same domain, or
  a worker hostname the script registers with :meth:`Redactor.node`, becomes
  "<label> node <n>", numbered in the order they appear;
* this machine's hostname becomes "local";
* a ``remote_work_dir`` given as an absolute path becomes ``<remote_work_dir>``;
* a path ending in a username (a home directory) becomes ``~``, and any other
  occurrence of the username -- this machine's, a target's, a HuggingFace
  token owner's -- ``<user>``; a HuggingFace namespace or organisation
  becomes ``<hf namespace>``.

Matching ignores case. :func:`install` puts one in front of ``sys.stdout`` and
``sys.stderr``, so a traceback is rewritten too, and keeps what was written so
:meth:`Redactor.leaks` can check it afterwards: the last line of defence is to
look for every raw name the run learned in what it actually printed.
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

#: A character that may continue a hostname on either side.
_NAME_CHAR = r"A-Za-z0-9-"


def _isolated(text: str) -> Pattern[str]:
    """``text``, any case and with any domain after it, as a whole hostname."""
    return re.compile(
        rf"(?<![{_NAME_CHAR}.]){re.escape(text)}(?:\.[A-Za-z0-9-]+)*"
        rf"(?![{_NAME_CHAR}])",
        re.IGNORECASE,
    )


def _word(text: str) -> Pattern[str]:
    """``text``, any case, between non-alphanumerics (``_`` and ``-`` count)."""
    return re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])", re.IGNORECASE
    )


#: Where a scheduler's message names the node a job ran on.
#: Case-sensitive, lowercase, and with a digit or a dot in the name, so that
#: "RUN ON THE LOGIN NODE" or "on node failure" does not make a word a node.
_SCHEDULER_NODE = re.compile(
    r"(?:\bON|\bon node)\s+([a-z0-9-]*[0-9.][a-z0-9.-]*[a-z0-9])"
)


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def addresses_of(host: str) -> List[str]:
    """Every address ``host`` resolves to here; none if it does not resolve."""
    try:
        found = socket.getaddrinfo(host, None)
    except OSError:
        return []
    return sorted({str(entry[4][0]) for entry in found})


class Redactor:
    """Rewrites text so it names no host and no account."""

    def __init__(self) -> None:
        # Applied in this order: work directories, exact names, domains, homes,
        # words. An exact name comes before its domain so that this machine,
        # in the same domain as a cluster, is "local".
        self._work_dirs: List[Tuple[str, str]] = []
        self._names: Dict[str, str] = {}
        self._domains: List[Tuple[Pattern[str], str]] = []
        self._nodes: Dict[str, str] = {}
        self._words: Dict[str, str] = {}
        self._bare_domains: set = set()
        #: The label of the target being configured, for nodes named in
        #: scheduler messages.
        self._current = "target"
        #: Every raw value learned, for :meth:`leaks`.
        self.raw: set = set()
        for name in {socket.gethostname(), platform.node()}:
            if name:
                self.name(name, "local")
        home = str(Path.home())
        if home not in ("", "/"):
            self._work_dirs.append((home, "~"))
            self.raw.add(home)
        self.user(getpass.getuser())

    def name(self, host: str, label: str) -> None:
        """Print ``host``, and its first label when it has a domain, as ``label``."""
        key = host.lower()
        self._names.setdefault(key, label)
        self.raw.add(key)
        if "." in host and not _is_address(host):
            short, domain = key.split(".", 1)
            self._names.setdefault(short, label)
            self.raw.add(short)
            self.domain(domain)

    def domain(self, domain: str) -> None:
        """A domain printed on its own (``example.edu``) becomes ``<domain>``."""
        if "." in domain:
            self._bare_domains.add(domain.lower())
            self.raw.add(domain.lower())

    def node(self, host: str, label: str) -> None:
        """A machine a target's job reported running on, printed as a node."""
        if not host or host.lower() in self._names:
            return
        count = sum(1 for v in self._nodes.values() if v.startswith(label + " "))
        self._nodes[host.lower()] = f"{label} node {count + 1}"
        self.name(host, self._nodes[host.lower()])

    def user(self, username: Optional[str], replacement: str = "<user>") -> None:
        """A username (or namespace) to print as ``replacement``."""
        if username:
            self._words.setdefault(username.lower(), replacement)
            self.raw.add(username.lower())

    def target(
        self,
        label: str,
        host: Optional[str] = None,
        username: Optional[str] = None,
        remote_work_dir: Optional[str] = None,
    ) -> None:
        """Learn what one target is called and what it must not be called."""
        self._current = label
        if host:
            self.name(host, label)
            for address in addresses_of(host):
                self.name(address, label)
            if "." in host and not _is_address(host):
                domain = host.split(".", 1)[1]
                if "." in domain:
                    pattern = re.compile(
                        rf"(?<![{_NAME_CHAR}.])[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
                        rf"\.{re.escape(domain)}(?![{_NAME_CHAR}])",
                        re.IGNORECASE,
                    )
                    self._domains.append((pattern, label))
        if remote_work_dir and remote_work_dir.startswith("/"):
            path = remote_work_dir.rstrip("/")
            self._work_dirs.append((path, "<remote_work_dir>"))
            self.raw.add(path.lower())
        self.user(username)

    def _domain_node(self, match: "re.Match[str]", label: str) -> str:
        found = match.group(0)
        if found.lower() not in self._names:
            self.node(found, label)
        return self._names[found.lower()]

    def __call__(self, text: str) -> str:
        # "CANCELLED AT ... ON n042", "on node gpu-a": a scheduler's stderr
        # names the node before any result has.
        for found in _SCHEDULER_NODE.finditer(text):
            self.node(found.group(1).rstrip("."), self._current)
        for path, replacement in sorted(self._work_dirs, key=lambda p: -len(p[0])):
            text = re.sub(re.escape(path), replacement, text, flags=re.IGNORECASE)
        for name in sorted(self._names, key=len, reverse=True):
            text = _isolated(name).sub(self._names[name], text)
        for pattern, label in self._domains:
            text = pattern.sub(lambda m, label=label: self._domain_node(m, label), text)
        for domain in sorted(self._bare_domains, key=len, reverse=True):
            text = re.sub(
                rf"(?<![{_NAME_CHAR}.]){re.escape(domain)}(?![{_NAME_CHAR}])",
                "<domain>",
                text,
                flags=re.IGNORECASE,
            )
        for word, replacement in self._words.items():
            if replacement == "<user>":
                home = rf"(?<![\w~/])/(?:[\w.-]+/)*{re.escape(word)}(?![\w.-])"
                text = re.sub(home, "~", text, flags=re.IGNORECASE)
            text = _word(word).sub(replacement, text)
        return text

    def leaks(self, text: str) -> List[str]:
        """The raw names learned during the run that ``text`` still contains."""
        return sorted(raw for raw in self.raw if raw and _word(raw).search(text))


class _RedactingStream(io.TextIOBase):
    """A text stream that redacts what is written, keeping a copy."""

    def __init__(self, stream, redact: Redactor, written: List[str]) -> None:
        self._stream = stream
        self._redact = redact
        self._written = written

    def write(self, text: str) -> int:
        redacted = self._redact(text)
        self._written.append(redacted)
        self._stream.write(redacted)
        return len(text)

    def flush(self) -> None:
        self._stream.flush()


#: Everything the installed streams have written, redacted.
WRITTEN: List[str] = []


def install(redact: Redactor) -> None:
    """Redact everything printed from now on, errors included."""
    sys.stdout = _RedactingStream(sys.stdout, redact, WRITTEN)
    sys.stderr = _RedactingStream(sys.stderr, redact, WRITTEN)


def write_if_clean(redact: Redactor, output: Optional[str] = None) -> int:
    """Check everything printed for raw names; write ``output`` only if clean.

    Returns 3 -- after saying loudly that names leaked, without printing
    them, and without writing ``output`` -- when one did, else 0. Call it
    in a ``finally``: it is the backstop for a name some code path printed
    before it was learned.
    """
    sys.stdout.flush()
    text = "".join(WRITTEN)
    leaked = redact.leaks(text)
    if leaked:
        sys.__stderr__.write(
            f"\nREDACTION FAILED: {len(leaked)} raw host or account name(s) "
            "appear in the output, so it was not written. Do not commit any "
            "copy of it. (The names are not printed here.)\n"
        )
        return 3
    if output:
        Path(output).write_text(text, encoding="utf-8")
    return 0


def learn_hf_account(redact: Redactor, token: str) -> None:
    """Learn the HuggingFace token owner and their organisations.

    Raises when the account cannot be looked up: a run that cannot learn the
    names it would print does not start.
    """
    from huggingface_hub import whoami

    try:
        me = whoami(token=token)
    except Exception as error:  # noqa: BLE001 -- any failure stops the target
        raise RuntimeError(
            "could not look up the HuggingFace account, so its names could not "
            f"be redacted ({type(error).__name__})"
        ) from None
    redact.user(me.get("name"))
    for org in me.get("orgs") or []:
        redact.user(org.get("name"), "<hf namespace>")
