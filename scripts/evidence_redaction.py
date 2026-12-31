"""Neutral names for the machines and accounts an evidence run touches.

The output of ``verify_cluster_usecases.py`` and ``collect_execution_evidence.py``
is committed under ``docs/evidence/``, so it must not name the hosts or the
accounts it ran on. Two rules keep it that way:

* **What a worker or scheduler reports about where it ran is not printed.**
  The scripts replace worker hostnames with neutral names by comparing values
  in memory, never report the SLURM nodelist, and print a failed job's
  summary without its scheduler error log (:func:`error_summary`).
* **Every name the scripts themselves read is rewritten** by a
  :class:`Redactor`, which learns each one as soon as it is read -- before
  anything that can fail and print it -- and never from printed text:

  - a target's host, with any domain after its short name, and every address
    it resolves to, becomes its label ("SLURM cluster", "ssh GPU host"); any
    other name in the target's domain becomes "<label> host", and the bare
    domain ``<domain>``;
  - this machine's hostname becomes "local";
  - a ``remote_work_dir`` given as an absolute path becomes
    ``<remote_work_dir>``;
  - a path ending in a username (a home directory) becomes ``~``, and any
    other occurrence of the username -- this machine's, a target's, a
    HuggingFace token owner's -- ``<user>``; a HuggingFace namespace or
    organisation becomes ``<hf namespace>``.

Matching ignores case. :func:`install` puts the redactor in front of
``sys.stdout`` and ``sys.stderr`` and keeps what was written, and
:func:`write_if_clean` -- called in a ``finally`` -- checks it for every raw
name learned and writes the evidence file only if none appears.
"""

import functools
import getpass
import io
import ipaddress
import os
import platform
import re
import socket
import sys
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Pattern, TextIO, Tuple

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


def error_summary(error: BaseException) -> str:
    """An exception's type, and only fields known to name nothing.

    Its message is never printed: remote error text is arbitrary -- a
    scheduler log, a path, a node in any of the forms schedulers use -- and
    no rule could list them. A ``JobFailedError`` adds its job id and
    outcome, which clustrix sets itself.
    """
    summary = type(error).__name__
    job_id, outcome = getattr(error, "job_id", None), getattr(error, "outcome", None)
    if isinstance(job_id, str) and isinstance(outcome, str):
        if re.fullmatch(r"[0-9A-Za-z_.-]+", job_id) and outcome.isalpha():
            summary += f": job {job_id} {outcome}"
    return summary


@functools.lru_cache(maxsize=1)
def _this_hosts_fqdn() -> str:
    """``socket.getfqdn()``, asked once per process: a reverse-DNS query,
    which takes ~30 s where it times out (GitHub's macOS runners)."""
    return socket.getfqdn()


def _is_a_terminal(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


class DebugLog:
    """What a failure really said, kept out of the committed evidence.

    :func:`error_summary` keeps a message out of the evidence because remote
    error text can name anything. That left a failed run saying only
    ``RuntimeError``, with nothing to debug from. So every failure is also
    reported in full here, through two channels the evidence never sees:

    * the terminal (``sys.__stderr__``, which :func:`install` does not
      capture): the exception type and message, through the redactor, so
      the names the run learned are still replaced on screen. Only when that
      stream is a terminal: redirected, it could land in a committed file,
      so only the log's path is written there;
    * a private file, created 0600 in a 0700 directory: the message and the
      whole traceback, chained causes included, unredacted -- it is the
      user's own record and is never committed.

    The default location is ``$CLUSTRIX_CONFIG_DIR`` or ``~/.clustrix``, under
    ``verify-logs/``, so it is outside the repository.
    """

    def __init__(self, script: str, path: Optional[str] = None) -> None:
        if path is None:
            base = Path(
                os.environ.get("CLUSTRIX_CONFIG_DIR") or Path.home() / ".clustrix"
            )
            directory = base / "verify-logs"
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            path = str(directory / f"{script}-{stamp}-{os.getpid()}.log")
        self.path = Path(path).expanduser()
        # Imported here: the redaction itself needs nothing but the standard
        # library, and both scripts put the repository on sys.path first.
        from clustrix.profile_manager import _mkdir_private

        _mkdir_private(self.path.parent)
        # O_EXCL: never append to, or follow a link to, a file already there.
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        # backslashreplace: an unencodable message must not fail the report.
        self._file = os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace")
        self.count = 0

    def report(
        self,
        error: BaseException,
        where: str,
        redact: "Redactor",
        terminal: Optional[TextIO] = None,
    ) -> None:
        """Record ``error``, raised in ``where``, in full; show it on screen."""
        self.count += 1
        try:
            full = "".join(traceback.format_exception(error))
            self._file.write(f"===== {self.count}: {where}\n{full}\n")
            self._file.flush()
        except Exception as failure:  # noqa: BLE001 - must not replace `error`
            # Only the type: the failure's own text could carry the message.
            sys.__stderr__.write(
                f"  (the private log could not be written: "
                f"{type(failure).__name__})\n"
            )
        out = terminal if terminal is not None else sys.__stderr__
        if out is None:
            return
        # The FAIL line was printed to stdout just before; keep the order.
        sys.stdout.flush()
        pointer = f"    full detail: {redact(str(self.path))} (#{self.count})\n"
        # The message goes to a screen only. Redirected (`2>&1 | tee`), this
        # stream can end up in a committed file, and a remote message can
        # name what no rule redacts -- so then only the pointer is written.
        if not _is_a_terminal(out):
            out.write(f"  detail for {where} is in the private log:\n{pointer}")
            out.flush()
            return
        shown = redact(f"{type(error).__name__}: {error}")
        out.write(
            f"  detail (not in the evidence) for {where}:\n"
            + "".join(f"    {line}\n" for line in shown.splitlines() or [""])
            + pointer
        )
        out.flush()

    def close(self) -> None:
        self._file.close()


class Redactor:
    """Rewrites text so it names no host and no account the run was told of."""

    def __init__(self) -> None:
        # Applied in this order: work directories, exact names, domains, homes,
        # words. An exact name comes before its domain so that this machine,
        # in the same domain as a cluster, is "local".
        self._work_dirs: List[Tuple[str, str]] = []
        self._names: Dict[str, str] = {}
        self._domains: Dict[str, Tuple[Pattern[str], str]] = {}
        self._words: Dict[str, str] = {}
        #: Every raw value learned, for :meth:`leaks`.
        self.raw: set = set()
        for name in {socket.gethostname(), platform.node(), _this_hosts_fqdn()}:
            if name:
                self.name(name, "local")
                if "." in name and not _is_address(name):
                    self.domain(name.split(".", 1)[1], "local")
        home = str(Path.home())
        if home not in ("", "/"):
            self._work_dirs.append((home, "~"))
            self.raw.add(home.lower())
        self.user(getpass.getuser())

    def name(self, host: str, label: str) -> None:
        """Print ``host``, with or without its domain, as ``label``."""
        key = host.lower()
        self._names.setdefault(key, label)
        self.raw.add(key)
        # The name a reverse lookup asks for (``getfqdn()`` can give one)
        # starts with a digit or two of an address, not with a short name.
        reverse = key.rstrip(".").endswith(".arpa")
        if "." in host and not _is_address(host) and not reverse:
            short = key.split(".", 1)[0]
            self._names.setdefault(short, label)
            self.raw.add(short)

    def domain(self, domain: str, label: str) -> None:
        """Any name in ``domain`` prints as "<label> host", the domain alone
        as ``<domain>`` -- leading labels and a leading dot included. A
        target sharing this machine's domain names it after itself."""
        domain = domain.lower()
        if "." not in domain:
            return
        if domain in self._domains and label == "local":
            return
        self.raw.add(domain)
        pattern = re.compile(
            rf"(?<![{_NAME_CHAR}])\.?((?:[A-Za-z0-9-]+\.)*){re.escape(domain)}"
            rf"(?![{_NAME_CHAR}])",
            re.IGNORECASE,
        )
        self._domains[domain] = (pattern, label)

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
        if host:
            self.name(host, label)
            for address in addresses_of(host):
                self.name(address, label)
            if "." in host and not _is_address(host):
                self.domain(host.split(".", 1)[1], label)
        if remote_work_dir and remote_work_dir.startswith("/"):
            path = remote_work_dir.rstrip("/")
            self._work_dirs.append((path, "<remote_work_dir>"))
            self.raw.add(path.lower())
        self.user(username)

    def __call__(self, text: str) -> str:
        for path, replacement in sorted(self._work_dirs, key=lambda p: -len(p[0])):
            text = re.sub(re.escape(path), replacement, text, flags=re.IGNORECASE)
        for name in sorted(self._names, key=len, reverse=True):
            text = _isolated(name).sub(self._names[name], text)
        for pattern, label in self._domains.values():
            text = pattern.sub(
                lambda m, label=label: f"{label} host" if m.group(1) else "<domain>",
                text,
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


def neutral_hosts(hosts: List[str], caller: str) -> Dict[str, str]:
    """Neutral names for the hosts workers reported, by comparison alone.

    The caller's own host is "the caller"; every other distinct value is
    "worker host <n>", in order of first appearance. Nothing is learned from
    the values, so nothing a worker reports can change what else is redacted.
    """
    names: Dict[str, str] = {}
    for host in hosts:
        if host in names:
            continue
        others = sum(1 for name in names.values() if name != "the caller")
        names[host] = "the caller" if host == caller else f"worker host {others + 1}"
    return names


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
