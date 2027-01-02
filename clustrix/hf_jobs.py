"""HuggingFace Jobs execution backend.

HF Jobs runs a container, executes a command, and exits. That is exactly
clustrix's model -- hand over a function, run it, collect a result -- which is
why this backend exists alongside the SSH and scheduler ones, and why it is
the substrate the integration tests run against: it needs no cluster
reservation, no VPN and no institutional SSH credentials.

How a job is carried out
------------------------
There is no shared filesystem between here and the container, so the function
travels inside the job itself:

1. The function, its arguments and its keyword arguments are serialized with
   dill and base64-encoded into the ``CLUSTRIX_PAYLOAD`` job secret. A job's
   secrets are the one part of it that other members of an organization cannot
   read: its environment and its log are open to them. A payload too large for
   a secret is put, encrypted, in the job's folder of a private bucket.
2. The container runs a small bootstrap that installs dill, decodes the
   payload, calls the function, and writes the dill-serialized result,
   encrypted, to the job's folder, which is mounted in the container -- so the
   container needs no HuggingFace token for it. Where the token may not make a
   bucket, the result is printed instead, as base64 between two marker lines.
3. This side downloads and decrypts the result, or reads it from the job's
   logs, and deletes the folder. What the function itself prints, and the
   traceback of an exception it raises, are in the log as plain text.

Deserializing a dill payload executes arbitrary code, so the result is not
trusted on sight. Each job is given a fresh random key as a *secret*; the
bootstrap prints an HMAC-SHA256 of the bytes it emitted, and this side refuses
to unpickle anything whose tag does not verify. That bounds the trust to
"whoever holds the per-job key", rather than "whoever can write into the log
stream we happen to read". (The same weakness in the SSH and scheduler paths
is tracked as #121.)

Because dill embeds CPython bytecode, which is not portable across minor
versions, the container image defaults to the *local* interpreter's version.
Overriding ``hf_image`` with a mismatched Python is the single most likely way
to get an "unknown opcode" failure out of this backend.
"""

import base64
import binascii
import collections
import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import sys
import tempfile
import time
import uuid
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import mirrors_local_environment
from .credential_release import huggingface_client_kwargs
from .pip_failure import pip_failure
from .utils import (
    ResultTooLargeError,
    job_requirements,
    local_module_registration_lines,
    missing_module_note,
    serializer_requirements,
    shipped_code_in_pools_lines,
)

logger = logging.getLogger(__name__)

try:
    import dill

    DILL_AVAILABLE = True
except ImportError:  # pragma: no cover - dill is a hard dependency of clustrix
    DILL_AVAILABLE = False

try:
    from huggingface_hub import HfApi, Volume
    from huggingface_hub.errors import HfHubHTTPError
    from huggingface_hub.utils import (
        are_progress_bars_disabled,
        disable_progress_bars,
        enable_progress_bars,
    )

    HF_AVAILABLE = True
except ImportError:
    HfApi = None  # type: ignore[assignment,misc]
    HfHubHTTPError = None  # type: ignore[assignment,misc]
    HF_AVAILABLE = False


#: Sentinel distinguishing "no block found" from "the block held None".
#: A function that legitimately returns None must not look like a missing
#: result, or every such call fails with "produced no clustrix result marker".
_MISSING = object()

#: Lines of a job's log outside its marker blocks kept for an error message.
_LOG_TAIL_LINES = 30
#: How much of each of those lines is kept.
_LOG_TAIL_LINE_CHARS = 2000

RESULT_BEGIN = "---CLUSTRIX-RESULT-BEGIN---"
RESULT_END = "---CLUSTRIX-RESULT-END---"
ERROR_BEGIN = "---CLUSTRIX-ERROR-BEGIN---"
ERROR_END = "---CLUSTRIX-ERROR-END---"

#: Flavors whose names start with this are CPU tiers. Everything else HF
#: offers is a GPU tier that bills by the second.
#:
#: The gate is a prefix test rather than a list of GPU names on purpose: HF
#: adds hardware regularly (a100x8, h200x8 and rtx-pro-6000x8 all postdate the
#: first draft of this file), and a stale denylist fails *open* -- it would
#: have waved through an h200x8 while carefully blocking an "h100" that does
#: not exist. A prefix test fails closed.
CPU_FLAVOR_PREFIX = "cpu-"


def is_gpu_flavor(flavor: str) -> bool:
    """True for any flavor that is not one of the CPU tiers."""
    return not str(flavor).startswith(CPU_FLAVOR_PREFIX)


DEFAULT_FLAVOR = "cpu-basic"


def job_namespace(config: Any) -> Optional[str]:
    """The namespace a job for ``config`` is submitted to: ``hf_namespace``,
    else the older ``hf_username``. ``None`` means neither is set, and
    Hugging Face then runs the job, and bills it, under the token's own
    account. The one definition; whatever reports where a job goes reads it
    here."""
    return getattr(config, "hf_namespace", None) or getattr(config, "hf_username", None)


#: ``hf_resource_group_id="auto"``: the one group the account has in
#: ``hf_namespace``.
AUTO_RESOURCE_GROUP = "auto"

#: What "auto" was found to stand for, and when, by endpoint, digest of the
#: token and organization. Every job record and data package asks, and
#: HuggingFace limits how often an account may be looked up.
_only_groups: Dict[Tuple[str, str, str], Tuple[float, Dict[str, str]]] = {}
_ONLY_GROUP_SECONDS = 600


def _named(groups: List[Dict[str, str]]) -> str:
    return ", ".join(f"{group['name']} ({group['id']})" for group in groups)


class SeveralResourceGroupsError(ValueError):
    """``"auto"`` could stand for any of ``groups``, so none was used."""

    def __init__(self, organization: str, groups: List[Dict[str, str]]):
        super().__init__(organization, groups)
        self.organization, self.groups = organization, groups

    def __str__(self) -> str:
        return (
            f"This HuggingFace account has {len(self.groups)} resource groups in "
            f"{self.organization}, so hf_resource_group_id={AUTO_RESOURCE_GROUP!r} "
            f"does not say which one pays: {_named(self.groups)}. Set it to the id "
            "of one of them, for example clustrix.configure("
            f"hf_resource_group_id={self.groups[0]['id']!r}). Nothing was "
            "submitted."
        )


def resource_group_id(config: Any) -> Optional[str]:
    """The id of the group ``config`` names, with "auto" looked up."""
    wanted = getattr(config, "hf_resource_group_id", None)
    if wanted == AUTO_RESOURCE_GROUP:
        group = HFJobsManager(config).resource_group()
        return group["id"] if group else None
    return wanted or None


DEFAULT_TIMEOUT = "30m"

#: A job that has only just finished may still be flushing its log stream.
LOG_FETCH_ATTEMPTS = 3
LOG_FETCH_DELAY_SECONDS = 2.0

#: The largest encoded payload sent as a job secret; a larger one is put in
#: the job's folder.
#: A secret is an environment variable inside the container, and Linux takes
#: none over 128 KiB: HuggingFace accepts such a job and then fails it with
#: "Environment variable is over 128 KiB" (seen from 130 KiB up; 127 ran).
MAX_PAYLOAD_BYTES = 120 * 1024

#: The largest serialized result a job prints, which it does only when it has
#: no folder to write it to. HuggingFace keeps nothing of a
#: log that is too long: a job that returned 9 MB was read back, and one that
#: returned 11 MB completed with an empty log. What the function prints is in
#: the same log.
MAX_RESULT_BYTES = 8 * 1000 * 1000

#: The private bucket that holds a folder for each job, created on first use
#: under the job's namespace. A bucket, not a dataset: a file deleted from a
#: dataset stays in its git history.
JOB_BUCKET_NAME = "clustrix-jobs"
#: Where a job sees its own folder, and nothing else of the bucket.
JOB_MOUNT = "/clustrix-job"
#: A job's folder in the bucket.
JOB_FOLDER = re.compile(r"[0-9a-f]{32}")
#: The files in it: the arguments too large for a secret, and what the function
#: returned or raised.
PAYLOAD_FILE, RESULT_FILE, ERROR_FILE = "payload", "result", "error"


class InvalidHuggingFaceTokenError(RuntimeError):
    """What was found where a HuggingFace token belongs cannot be one."""


#: A token travels in an HTTP header: one line of printable ASCII, no spaces.
_TOKEN_SHAPE = re.compile(r"[\x21-\x7e]+")

_REFUSAL_OF_IT = (
    "{where} does not look like a HuggingFace token: it is not one line of "
    "plain letters, digits and symbols without spaces. It was not sent, and no "
    "other token was tried. Copy a token from "
    "https://huggingface.co/settings/tokens, then {remedy}."
)


def checked_huggingface_token(token: Any, where: str, remedy: str) -> str:
    """``token`` without the space around it, if it can be a token.

    Raises :class:`InvalidHuggingFaceTokenError` with ``where`` it came from
    and the ``remedy``. Unchecked, pasted text failed inside the HTTP client
    with a ``UnicodeEncodeError`` that named neither. No part of the text is
    in the error, nor in a variable of the frames it passes through.
    """
    token = str(token).strip()
    if not _TOKEN_SHAPE.fullmatch(token):
        del token  # not in a frame that a traceback may print
        raise InvalidHuggingFaceTokenError(
            _REFUSAL_OF_IT.format(where=where, remedy=remedy)
        )
    return token


def huggingface_token(config: Any) -> Optional[str]:
    """The token every HuggingFace client of clustrix is given, or ``None``.

    The first of the ``hf_token`` setting, ``HF_TOKEN`` and the saved login
    that is set at all; if that one is no token, this raises instead of
    trying the next.
    """
    if getattr(config, "hf_token", None):
        return checked_huggingface_token(
            config.hf_token,
            "The text in the hf_token setting",
            "set it again: clustrix.configure(hf_token=...), or the Token field "
            "of the widget",
        )
    if os.environ.get("HF_TOKEN"):
        return checked_huggingface_token(
            os.environ["HF_TOKEN"],
            "The text in the HF_TOKEN environment variable",
            "set HF_TOKEN to it. If a Colab secret supplies HF_TOKEN, correct "
            "the secret and run the cell that reads it again",
        )
    saved = _token_from_hf_cli_cache()
    if saved is None:
        return None
    try:
        return checked_huggingface_token(
            saved,
            f"The saved HuggingFace login, the file {_hf_token_file()},",
            "log in again with huggingface_hub.login() or `hf auth login`",
        )
    finally:
        del saved  # not in a frame that a traceback may print


def _hf_token_file() -> str:
    """The file `hf auth login` writes.

    Looked for where ``huggingface_hub`` looks: ``HF_TOKEN_PATH`` names the
    file, ``HF_HOME`` its directory, ``XDG_CACHE_HOME`` the directory above.
    Its own constant is not used, because it is fixed when that library is
    first imported. A user who sets one of these -- common on shared machines
    and clusters with small home quotas -- was being told to log in again
    despite already having done so.
    """
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join("~", ".cache")
    home = os.environ.get("HF_HOME") or os.path.join(cache, "huggingface")
    path = os.environ.get("HF_TOKEN_PATH") or os.path.join(home, "token")
    return os.path.expandvars(os.path.expanduser(path))


def _token_from_hf_cli_cache() -> Optional[str]:
    """What the file `hf auth login` writes holds, if there is one."""
    try:
        # A byte that is not text is replaced, and so refused with the rest:
        # a UnicodeDecodeError carries the file's content.
        with open(_hf_token_file(), encoding="utf-8", errors="replace") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _constant_time_equals(candidate: str, expected: str) -> bool:
    """Constant-time compare that tolerates junk in the candidate.

    ``hmac.compare_digest`` raises TypeError on a non-ASCII str, and the
    candidate comes off a log stream, so it may be anything at all. A tag that
    cannot even be encoded is simply not a match.
    """
    try:
        return hmac.compare_digest(candidate.encode("ascii"), expected.encode("ascii"))
    except (UnicodeEncodeError, AttributeError):
        return False


#: Keeps the encryption key apart from the signing key it is derived from.
_SEAL_LABEL = b"clustrix-seal"
#: What encryption adds to the bytes it covers: a 12-byte nonce, a 16-byte tag.
_SEAL_OVERHEAD = 28


def _cipher(key: str) -> AESGCM:
    """The cipher of one job, from the job's key.

    Derived, so a job record needs to keep one key to verify and read a
    result. The bootstrap derives the same one.
    """
    return AESGCM(hashlib.sha256(_SEAL_LABEL + key.encode()).digest())


def _sealed(key: str, data: bytes) -> bytes:
    """``data`` encrypted under the job's key: a 12-byte nonce, then AES-GCM."""
    nonce = os.urandom(12)
    return nonce + _cipher(key).encrypt(nonce, data, None)


def _opened(key: str, sealed: bytes) -> bytes:
    """What :func:`_sealed`, or the bootstrap, encrypted."""
    return _cipher(key).decrypt(sealed[:12], sealed[12:], None)


#: Files are encrypted in pieces of this size: AES-GCM takes at most 2 GB at a
#: time, and what does not fit in memory twice should not have to.
_PIECE = 64 * 1024 * 1024


def _piece_label(name: str, index: int, last: bool) -> bytes:
    """What a piece is authenticated as: so that none can be dropped, moved, or
    passed off as part of another file."""
    return f"{name}:{index}:{int(last)}".encode()


def _seal_file(key: str, name: str, data: bytes, path: str) -> None:
    """Write ``data`` encrypted, as the job's file ``name``."""
    cipher, view = _cipher(key), memoryview(data)
    count = max(1, -(-len(view) // _PIECE))
    with open(path, "wb") as handle:
        for index in range(count):
            nonce = os.urandom(12)
            piece = view[index * _PIECE : (index + 1) * _PIECE]
            label = _piece_label(name, index, index == count - 1)
            handle.write(nonce + cipher.encrypt(nonce, piece, label))


def _open_file(key: str, name: str, path: str) -> bytes:
    """What :func:`_seal_file`, or the bootstrap, wrote.

    Raises:
        cryptography.exceptions.InvalidTag: it is not that file, whole, written
            with this job's key.
    """
    cipher, data = _cipher(key), bytearray()
    step = _PIECE + _SEAL_OVERHEAD
    count = max(1, -(-os.path.getsize(path) // step))
    with open(path, "rb") as handle:
        for index in range(count):
            sealed = handle.read(step)
            if len(sealed) < _SEAL_OVERHEAD:
                raise InvalidTag
            label = _piece_label(name, index, index == count - 1)
            data += cipher.decrypt(sealed[:12], sealed[12:], label)
    return bytes(data)


@contextlib.contextmanager
def _quiet_transfer(size: int) -> Iterator[None]:
    """No progress bar for a transfer too small to wait for."""
    if size > 50 * 1000 * 1000 or are_progress_bars_disabled():
        yield
        return
    disable_progress_bars()
    try:
        yield
    finally:
        enable_progress_bars()


def _function_runner_source() -> str:
    """The program that runs the user's function, in a process of its own.

    It never holds the signing key: the bootstrap that does starts it with
    the key already gone from the environment, and it hands back bytes for
    the bootstrap to sign. Arguments: the payload file, which it deletes
    once read, and the file to write its outcome to -- ``r`` and the dill
    bytes of the return value, or ``e`` and those of an error report.
    """
    return (
        "import os,sys,traceback\n"
        "import cloudpickle\n"
        "import dill\n"
        "_ser=dill\n"
        "with open(sys.argv[1],'rb') as _fh:\n"
        "    p=dill.loads(_fh.read())\n"
        "os.unlink(sys.argv[1])\n"
        "try:\n"
        # Project modules the function imports inside its body travel as a
        # payload of their own; registered exactly as the SSH and SLURM
        # worker registers them.
        + "\n".join(local_module_registration_lines("p.get('local_modules')")) + "\n"
        "    try:\n"
        "        f=dill.loads(p['function'])\n"
        "    except Exception:\n"
        # serialize_function() falls back to cloudpickle when dill cannot
        # handle a function, so the container has to try both.
        "        f=cloudpickle.loads(p['function'])\n"
        # dill, not pickle: args may carry classes defined in the caller's
        # __main__, which stdlib pickle can only store by qualified name.
        "    a=dill.loads(p['args'])\n"
        "    kw=dill.loads(p['kwargs'])\n"
        + "\n".join(shipped_code_in_pools_lines())
        + "\n"
        "    r=f(*a,**kw)\n"
        "    _out=b'r'+dill.dumps(r)\n"
        "except Exception as e:\n"
        # The exception OBJECT travels alongside the message so the caller can
        # catch the type the function raised. An exception that will not
        # serialize must not suppress the error report itself.
        "    _p={'error':str(e),'traceback':traceback.format_exc()}\n"
        "    try:\n"
        "        dill.dumps(e)\n"
        "        _p['exception']=e\n"
        "    except Exception:\n"
        "        pass\n"
        "    _out=b'e'+dill.dumps(_p)\n"
        # The traceback stays in the job log.
        "    traceback.print_exc()\n"
        "with open(sys.argv[2],'wb') as _fh:\n"
        "    _fh.write(_out)\n"
    )


#: The widget's names for the settings that messages here point at.
RESOURCE_GROUP_FIELD_LABEL = "Resource group ID"
CLONE_ENVIRONMENT_LABEL = "Install my local packages on the worker"
PACKAGES_LABEL = "Packages to install for the job"

#: Lines of a job's log kept in :attr:`PackageInstallError.error_log`.
_INSTALL_LOG_LINES = 2000

#: The last line of a job whose packages could not be installed.
PIP_FAILED = "clustrix: pip could not install the packages of this job"


def _bootstrap_source(mount: str = JOB_MOUNT) -> str:
    """The program the container runs. ``mount`` is where the job's folder is.

    Kept as a single ``python -c`` string so a job needs no uploaded files.
    Everything it emits is tagged with an HMAC over the emitted bytes, keyed
    by the per-job secret, so the caller can tell its own output apart from
    anything else that reaches the log stream.

    **The function does not run in this process.** It used to, so the
    function -- and every package it imports -- could read the key from this
    program's globals and print a validly tagged forgery, which the caller
    then unpickles: code execution on the submitting machine. The function
    runs in a child process (:func:`_function_runner_source`) started after
    the key has left the environment, and on Linux this process is marked
    not dumpable first, which makes its memory and its ``/proc`` entries --
    where a popped variable is still visible in the original environment
    block -- unreadable to that child.
    """
    return (
        "import base64,hashlib,hmac,os,subprocess,sys,tempfile\n"
        # pop, not [] , and before pip runs: the key is the only thing that
        # distinguishes a real result block from one printed by anything else
        # in this container. Whatever can read it can emit a validly tagged
        # forgery, so it leaves the environment before any third-party code
        # -- including a package's own install hooks -- gets to run.
        "k=os.environ.pop('CLUSTRIX_HMAC_KEY').encode()\n"
        # The function and its arguments too: a package that is built prints
        # its errors, with the environment in them if it likes, to the log.
        "_enc=os.environ.pop('CLUSTRIX_PAYLOAD','')\n"
        # PR_SET_DUMPABLE (4) = 0. Linux only; elsewhere there is no /proc to
        # read another process's memory through.
        "try:\n"
        "    import ctypes\n"
        "    ctypes.CDLL(None).prctl(4,0,0,0,0)\n"
        "except Exception:\n"
        "    pass\n"
        # The base image carries nothing but Python. Everything the function
        # imports has to be installed here, so CLUSTRIX_PACKAGES names what
        # config.cluster_packages asked for -- the same field the SSH and SLURM
        # backends honour, so a function is not tied to one backend.
        "_pkgs=['dill','cloudpickle','cryptography']+os.environ.pop('CLUSTRIX_PACKAGES','').splitlines()\n"
        # Nothing of pip in the log unless it fails, and then not the command
        # or the list of packages: HuggingFace shows a job's log to its whole
        # organization. What it printed about the last package it collected is
        # what failed; older pips do not name that package in the error.
        "_piplog=tempfile.TemporaryFile('w+',errors='replace')\n"
        "_pip=subprocess.run([sys.executable,'-m','pip','install','--progress-bar','off']+_pkgs,"
        "stdout=_piplog,stderr=subprocess.STDOUT)\n"
        "if _pip.returncode:\n"
        "    _piplog.seek(0)\n"
        "    _said=_piplog.read().splitlines()\n"
        "    _at=[0]+[_i for _i,_l in enumerate(_said) if _l.startswith(('Collecting ','Processing '))]\n"
        # Each of these names packages that were no trouble.
        "    _fine=('Downloading ','Using cached ','Installing collected packages')\n"
        "    for _l in _said[_at[-1]:]:\n"
        "        if not _l.strip().startswith(_fine):\n"
        "            print(_l)\n"
        f"    print('{PIP_FAILED}')\n"
        "    sys.exit(1)\n"
        "import dill\n"
        "from cryptography.hazmat.primitives.ciphers.aead import AESGCM\n"
        f"_aes=AESGCM(hashlib.sha256({_SEAL_LABEL!r}+k).digest())\n"
        # Takes the exact bytes to emit: this process never rebuilds the
        # function's objects, it only encrypts and signs what the function's
        # process wrote. Encrypted, because every member of an organization
        # can read its jobs' logs.
        "def emit(begin,end,b):\n"
        # The function may have left its last line of output unfinished.
        "    print()\n"
        "    _n=os.urandom(12)\n"
        "    b=_n+_aes.encrypt(_n,b,None)\n"
        "    print(begin)\n"
        "    print(hmac.new(k,b,hashlib.sha256).hexdigest())\n"
        # 76-character lines (encodebytes), never one line of the whole
        # result: the reader refuses what it cannot bound line by line.
        "    print(base64.encodebytes(b).decode(),end='')\n"
        "    print(end)\n"
        # The job's files, in pieces: _seal_file and _open_file, again.
        f"_dir,_piece={mount!r},{_PIECE}\n"
        "def _label(name,i,last):\n"
        "    return (name+':'+str(i)+':'+str(int(last))).encode()\n"
        "def _pieces(size,step):\n"
        "    return max(1,-(-size//step))\n"
        "def save(name,path):\n"
        # The first byte of the outcome says which kind it is.
        "    _n=_pieces(os.path.getsize(path)-1,_piece)\n"
        "    _to=os.path.join(_dir,name)\n"
        "    with open(path,'rb') as _r, open(_to+'.part','wb') as _w:\n"
        "        _r.read(1)\n"
        "        for _i in range(_n):\n"
        "            _x=os.urandom(12)\n"
        "            _w.write(_x+_aes.encrypt(_x,_r.read(_piece),_label(name,_i,_i==_n-1)))\n"
        "        _w.flush()\n"
        "        os.fsync(_w.fileno())\n"
        "    os.replace(_to+'.part',_to)\n"
        # A payload too big for a secret is in the job's folder.
        "if _enc:\n"
        "    _data=base64.b64decode(_enc)\n"
        "else:\n"
        f"    _p=os.path.join(_dir,'{PAYLOAD_FILE}')\n"
        "    _n=_pieces(os.path.getsize(_p),_piece+28)\n"
        "    _data=b''\n"
        "    with open(_p,'rb') as _fh:\n"
        "        for _i in range(_n):\n"
        "            _s=_fh.read(_piece+28)\n"
        f"            _data+=_aes.decrypt(_s[:12],_s[12:],_label('{PAYLOAD_FILE}',_i,_i==_n-1))\n"
        "_d=tempfile.mkdtemp()\n"
        "_in=os.path.join(_d,'payload')\n"
        "_out=os.path.join(_d,'outcome')\n"
        "with open(_in,'wb') as _fh:\n"
        "    _fh.write(_data)\n"
        "sys.stdout.flush()\n"
        # Base64, because the bootstrap may hold no quote, backslash or dollar
        # sign (see test_bootstrap_survives_shell_embedding) and the runner's
        # source, spelled as a literal, would need all three.
        "_runner=base64.b64decode('"
        + base64.b64encode(_function_runner_source().encode()).decode()
        + "').decode()\n"
        "_rc=subprocess.run([sys.executable,'-c',_runner,_in,_out]).returncode\n"
        "if not os.path.exists(_out):\n"
        # The function's process ended without reporting: sys.exit(), a
        # signal, the kernel's OOM killer. Say so, signed, rather than leave
        # the caller to find no block at all.
        "    _why='the function process ended with status '+str(_rc)+"
        "' before it reported a result'\n"
        "    if _rc==-9:\n"
        "        _why+='. Status -9 means it was killed, which is what happens when '"
        "+'a job runs out of memory. Use less, or a larger hf_flavor'\n"
        "    with open(_out,'wb') as _fh:\n"
        "        _fh.write(b'e'+dill.dumps({'error':_why,'traceback':''}))\n"
        "with open(_out,'rb') as _fh:\n"
        "    _kind=_fh.read(1)\n"
        "_saved=False\n"
        "if os.path.isdir(_dir):\n"
        "    try:\n"
        f"        save('{RESULT_FILE}' if _kind==b'r' else '{ERROR_FILE}',_out)\n"
        "        _saved=True\n"
        # Not the end: a small result can still be printed.
        "    except OSError as _x:\n"
        "        print('clustrix: could not write to the job folder:',_x)\n"
        "if not _saved:\n"
        "    with open(_out,'rb') as _fh:\n"
        "        _b=_fh.read()[1:]\n"
        f"    if _kind==b'r' and len(_b)>{MAX_RESULT_BYTES}:\n"
        "        _kind=b'e'\n"
        "        _b=dill.dumps({'error':'an error: the function finished, but its result '"
        "+'is '+str(round(len(_b)/1e6,1))+' MB, and without a bucket a HuggingFace job '"
        f"+'can return at most {MAX_RESULT_BYTES // 10**6} MB. Use a token that may write '"
        "+'to buckets in the namespace of the job, or have the function write it '"
        "+'to a dataset and return its name.','traceback':''})\n"
        f"    if _kind==b'e' and len(_b)>{MAX_RESULT_BYTES}:\n"
        "        _b=dill.dumps({'error':'an exception too large to return: '"
        "+str(round(len(_b)/1e6,1))+' MB with what it carries. Its message and '"
        "+'traceback are in the log of the job','traceback':''})\n"
        "    if _kind==b'r':\n"
        f"        emit('{RESULT_BEGIN}','{RESULT_END}',_b)\n"
        "    else:\n"
        f"        emit('{ERROR_BEGIN}','{ERROR_END}',_b)\n"
        # A function raising ValueError is an ordinary outcome that clustrix
        # re-raises locally with its original type -- not a failed job, so the
        # process exits cleanly. Exiting non-zero marked the job ERROR in the
        # Hugging Face console and sent the account owner a "status changed to
        # ERROR" email for every such exception. Only a failure to *report*,
        # or a function process that did not end normally, is a job failure:
        # if emit() raises, this exit is never reached.
        "sys.exit(_rc)\n"
    )


def _job_payload(func_data: Dict[str, Any]) -> bytes:
    """The bytes a job carries: what ``serialize_function`` produced.

    Re-wrapped rather than re-serialized, so this backend runs exactly the
    payload every other backend receives -- ``local_modules`` included: the
    project modules a function imports inside its body, which this backend
    used to drop, so such a function failed here and nowhere else.
    """
    return dill.dumps(
        {
            "function": func_data["function"],
            "args": func_data["args"],
            "kwargs": func_data["kwargs"],
            "local_modules": func_data.get("local_modules"),
        },
        protocol=4,
    )


#: A HuggingFace job id: 24 lowercase hex digits, as every real job
#: submitted from clustrix has had (e.g. ``6b0ba8256c5d61fff18ea793``).
HF_JOB_ID = re.compile(r"[0-9a-f]{24}")


#: On each job billed to a resource group. HuggingFace does not say which
#: group a job is billed to; :mod:`clustrix.hf_spending` reads this.
RESOURCE_GROUP_LABEL = "clustrix-resource-group"

#: HuggingFace's own words are "Resource group spend limit reached".
_SPEND_LIMIT = re.compile(r"spend(ing)? limit", re.IGNORECASE)
SPEND_LIMIT_ADVICE = (
    "The resource group has reached its spending limit for this calendar month. "
    "Jobs billed to it are refused, and running ones stopped, until the month "
    "ends or an administrator of the group raises the limit. "
    "clustrix.huggingface_spending() shows the limit and what was spent."
)


def stage_status(stage: str) -> str:
    """clustrix's status for a HuggingFace job stage (``JobStage``'s values).

    ``SCHEDULING`` -- a job waiting for hardware -- used to be missing, so a
    job just submitted reported ``unknown``.
    """
    if stage in ("COMPLETED", "SUCCEEDED"):
        return "completed"
    if stage in ("ERROR", "FAILED", "CANCELED", "CANCELLED", "DELETED"):
        return "failed"
    if stage == "RUNNING":
        return "running"
    if stage in ("SCHEDULING", "PENDING", "QUEUED", "UPDATING"):
        return "queued"
    return "unknown"


class RemoteExecutionError(RuntimeError):
    """The remote function raised. Distinct from a transport problem."""


class PackageInstallError(RuntimeError):
    """A job ended because pip could not install one of its packages.

    ``error_log`` is the job's log, which holds what pip said of it.
    """

    def __init__(self, message: str, error_log: str = ""):
        super().__init__(message)
        self.error_log = error_log


class UnreadableResultError(RuntimeError):
    """What a job reported is there, and no later try will read it."""


class HFJobsManager:
    """Submit clustrix functions to HuggingFace Jobs and collect their results."""

    def __init__(self, config):
        self.config = config
        self._api: Optional[Any] = None
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._group: Optional[Dict[str, str]] = None
        self._whoami: Optional[Dict[str, Any]] = None

    # -- setup ---------------------------------------------------------

    @property
    def api(self):
        """The authenticated ``HfApi``, created on first use."""
        if self._api is None:
            if not HF_AVAILABLE:
                raise RuntimeError(
                    "huggingface_hub is not installed. "
                    "Install it with: pip install huggingface_hub"
                )
            token = huggingface_token(self.config)
            if not token:
                raise RuntimeError(
                    "No HuggingFace token configured. Set hf_token in your "
                    "clustrix config, export HF_TOKEN, or run `hf auth login`."
                )
            # ``endpoint`` explicitly: without it ``huggingface_hub``
            # takes $HF_ENDPOINT, so an inherited environment variable
            # chose where the released token was sent. Route 13b.
            self._api = HfApi(token=token, **huggingface_client_kwargs())
        return self._api

    def _namespace(self) -> Optional[str]:
        return job_namespace(self.config)

    def _image(self) -> str:
        """Container image, defaulting to the local Python minor version.

        dill payloads carry CPython bytecode, so the container has to run the
        same minor version as the caller or unpickling raises "unknown opcode".

        **Only a configuration the user chose may name it**, and only one
        can: whatever this returns is handed the function, its arguments and
        the key its result is trusted by, as job secrets, and what it signs is
        unpickled here. So ``hf_image`` is one of the settings
        :func:`clustrix.config.read_settings` removes from every untrusted
        source, and a profile never applies it.
        """
        configured = getattr(self.config, "hf_image", None)
        default = f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"
        if not configured:
            return default
        return configured

    def _extra_packages(
        self, job_config: Dict[str, Any], requirements: Optional[Dict[str, str]] = None
    ) -> List[str]:
        """Packages to pip install in the container before the function runs.

        Two sources, both the same fields the SSH and SLURM backends read, so a
        dependency declared once works on every backend:

        * ``requirements``, from :func:`clustrix.utils.job_requirements`:
          what the function was found to import, or the local environment
          when ``replicate_local_environment`` was set. Minus anything in
          ``excluded_packages`` but the serializers. The container starts
          from a bare Python image. With the setting off, this backend used
          to install only the serializers, so a function importing numpy
          could not run;
        * ``cluster_packages``, for anything the local environment does not
          have. Entries may be bare names, pinned specs, or the dict form the
          SSH path accepts for pip options.

        Unlike the cluster backends, containers are ephemeral: this reinstalls
        on every job, which is why it does not mirror unless told to.
        """
        excluded = {
            str(name).lower()
            for name in (getattr(self.config, "excluded_packages", None) or [])
        }
        # The serializers are pinned whatever else is installed: the
        # payload was written by these versions, and the bootstrap's own
        # unpinned `dill` would otherwise be whatever the index has.
        serializers = serializer_requirements()
        packages: List[str] = [
            f"{name}=={version}"
            for name, version in sorted((requirements or {}).items())
            if name in serializers or name.lower() not in excluded
        ]

        declared = job_config.get("cluster_packages")
        if not declared:
            declared = getattr(self.config, "cluster_packages", None)
            # A package spec is code that runs in the container holding
            # the job's secrets, so an untrusted source cannot set it: it is
            # removed when such a file is read.
        for spec in declared or []:
            if isinstance(spec, str) and spec.strip():
                packages.append(spec.strip())
            elif isinstance(spec, dict) and spec.get("package"):
                packages.append(str(spec["package"]))

        return packages

    def _flavor(self, job_config: Dict[str, Any]) -> str:
        flavor = (
            job_config.get("hf_flavor")
            or getattr(self.config, "hf_flavor", None)
            or getattr(self.config, "hf_hardware", None)
            or DEFAULT_FLAVOR
        )
        if is_gpu_flavor(flavor) and not getattr(
            self.config, "hf_allow_gpu_flavors", False
        ):
            raise ValueError(
                f"Flavor {flavor!r} is a GPU flavor and bills by the second. "
                "Set hf_allow_gpu_flavors=True to confirm you intend to pay "
                f"for it; otherwise use a CPU flavor (default: "
                f"{DEFAULT_FLAVOR})."
            )
        return flavor

    def groups_in(self, organization: Optional[str]) -> List[Dict[str, str]]:
        """The ``id`` and ``name`` of each group the token has there.

        ``whoami`` lists them for a member whose role in the organization is
        ``no_access`` too, and whose rights all come from a group.
        """
        return [
            {"id": group["id"], "name": group["name"]}
            for org in self._account().get("orgs") or []
            if org.get("name") == organization
            for group in org.get("resourceGroups") or []
        ]

    def resource_group(self) -> Optional[Dict[str, str]]:
        """The ``id`` and ``name`` of the group jobs are billed to, or ``None``.

        **Checked here because HuggingFace does not.** A job whose group does
        not exist, or belongs to another organization than its namespace, is
        accepted and billed to the organization, outside the group's spending
        limit (tried 2026-12-31). So a group that cannot be confirmed to be
        one of the token's own stops the submission.

        :data:`AUTO_RESOURCE_GROUP` is the token's only group there. With
        none, or several, it stops the submission: which one pays is not
        guessed.
        """
        wanted = getattr(self.config, "hf_resource_group_id", None)
        if not wanted:
            return None
        organization = getattr(self.config, "hf_namespace", None)
        if not organization:
            raise ValueError(
                "hf_resource_group_id needs hf_namespace, the organization the "
                "group belongs to: without it HuggingFace ignores the group."
            )
        if wanted == AUTO_RESOURCE_GROUP:
            self._group = self._only_group(organization)
            return self._group
        if self._group is not None and self._group == {
            "id": wanted,
            "name": self._group["name"],
            "organization": organization,
        }:
            return self._group
        groups = self.groups_in(organization)
        for group in groups:
            if group["id"] == wanted:
                self._group = {**group, "organization": organization}
                return self._group
        raise ValueError(
            f"{wanted!r} is not a resource group of {organization} that this "
            "HuggingFace token belongs to, so the job was not submitted: "
            "HuggingFace would have billed it to the organization, outside the "
            "group's spending limit. The token's groups there: "
            f"{_named(groups) or 'none'}."
        )

    def _only_group(self, organization: str) -> Dict[str, str]:
        """What :data:`AUTO_RESOURCE_GROUP` stands for in ``organization``."""
        key = (
            str(self.api.endpoint),
            hashlib.sha256(str(self.api.token).encode()).hexdigest(),
            organization,
        )
        when, group = _only_groups.get(key, (0.0, None))
        if group is not None and time.monotonic() - when < _ONLY_GROUP_SECONDS:
            return group
        if group is not None:
            self._whoami = None
        groups = self.groups_in(organization)
        if not groups:
            raise ValueError(
                f"hf_resource_group_id is {AUTO_RESOURCE_GROUP!r}, but this "
                f"HuggingFace account has no resource group in {organization}. "
                "Ask an administrator of the organization to add it to one, or "
                "clear hf_resource_group_id to have jobs billed to "
                f"{organization} itself. Nothing was submitted."
            )
        if len(groups) > 1:
            raise SeveralResourceGroupsError(organization, groups)
        group = {**groups[0], "organization": organization}
        _only_groups[key] = (time.monotonic(), group)
        logger.info(
            "HuggingFace jobs are billed to resource group %s (%s), the only one "
            "this account has in %s",
            group["name"],
            group["id"],
            organization,
        )
        return group

    def _group_shown(self) -> Optional[str]:
        """The configured group for a message, without asking HuggingFace."""
        wanted = getattr(self.config, "hf_resource_group_id", None)
        if wanted == AUTO_RESOURCE_GROUP and self._group is not None:
            return f"{self._group['name']} ({self._group['id']})"
        return wanted

    # -- the job's folder -----------------------------------------------

    def _job_bucket(self) -> str:
        """The private bucket that holds a folder for each job.

        In an organization, one for each person and resource group. A member
        whose role is ``contributor`` can write only to what they made, so a
        shared one would serve whoever came first; and a bucket belongs to one
        group, whose members alone can use it.
        """
        # Without a namespace the job runs under the token's own account
        # (HfApi.run_job resolves namespace=None the same way), so the
        # bucket is there too rather than at "None/...".
        person = self._account()["name"]
        namespace = self._namespace() or person
        if namespace == person:
            return f"{person}/{JOB_BUCKET_NAME}"
        return f"{namespace}/{JOB_BUCKET_NAME}-{person}{self._group_suffix()}"

    def _account(self) -> Dict[str, Any]:
        """Whose token this is, asked once: HuggingFace limits how often."""
        if self._whoami is None:
            try:
                self._whoami = self.api.whoami()
            except HfHubHTTPError as refusal:
                if refusal.response.status_code == 401:
                    self._explain_refusal(refusal)
                raise
        return self._whoami

    def _group_suffix(self) -> str:
        group = getattr(self.config, "hf_resource_group_id", None)
        if group == AUTO_RESOURCE_GROUP:
            group = self._only_group(self.config.hf_namespace)["id"]
        return f"-{group}" if group else ""

    def _new_folder(self) -> Optional[Dict[str, str]]:
        """A new job's folder, or ``None`` if the token may have no bucket.

        A bucket folder comes into being with its first file, so only the
        bucket is made here.
        """
        bucket = self._job_bucket()
        group = self.resource_group()
        try:
            self.api.create_bucket(
                bucket,
                private=True,
                exist_ok=True,
                resource_group_id=group["id"] if group else None,
            )
        except HfHubHTTPError as refusal:
            if refusal.response.status_code not in (401, 403):
                self._explain_refusal(refusal)
                raise
            try:
                self.api.bucket_info(bucket)
            except HfHubHTTPError:
                logger.warning(
                    "The HuggingFace token may not make the private bucket %s, so "
                    "this job's result comes back through its log: at most %d MB, "
                    "less whatever the function prints.",
                    bucket,
                    MAX_RESULT_BYTES // 10**6,
                )
                return None
        return {"bucket_id": bucket, "folder": uuid.uuid4().hex}

    def _put_payload(self, folder: Dict[str, str], key: str, payload: bytes) -> None:
        """Put a payload too large for a job secret in the job's folder."""
        with tempfile.TemporaryDirectory() as scratch:
            sealed = os.path.join(scratch, PAYLOAD_FILE)
            _seal_file(key, PAYLOAD_FILE, payload, sealed)
            with _quiet_transfer(len(payload)):
                self.api.batch_bucket_files(
                    folder["bucket_id"],
                    add=[(sealed, f"{folder['folder']}/{PAYLOAD_FILE}")],
                )

    def _folder_files(self, folder: Dict[str, str]) -> Dict[str, int]:
        """The names and sizes of the files in a job's folder."""
        prefix = folder["folder"] + "/"
        return {
            entry.path[len(prefix) :]: entry.size
            for entry in self.api.list_bucket_tree(
                folder["bucket_id"], prefix=prefix, recursive=True
            )
            if entry.path.startswith(prefix)
            and getattr(entry, "size", None) is not None
        }

    def discard(self, job_id: str) -> None:
        """Delete a job's folder: its result was collected, or never will be.

        Best effort by design: a folder left behind is encrypted clutter in a
        private bucket, and raising here would replace the caller's real
        result -- or their real error -- with a cleanup failure.
        """
        self._delete_folder(self._jobs.get(job_id, {}).get("folder"))

    def _delete_folder(self, folder: Optional[Dict[str, str]]) -> None:
        if not folder:
            return
        try:
            names = [f"{folder['folder']}/{n}" for n in self._folder_files(folder)]
            if names:
                self.api.batch_bucket_files(folder["bucket_id"], delete=names)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Could not delete the job folder %s/%s: %s",
                folder["bucket_id"],
                folder["folder"],
                e,
            )

    # -- submission ----------------------------------------------------

    def submit_job(
        self,
        func_data: Dict[str, Any],
        job_config: Dict[str, Any],
        record: Optional[Any] = None,
    ) -> str:
        """Serialize a function into a HuggingFace Job and start it.

        ``record`` is the call's job record (#183): it is given the job's
        result key before the job is started and its id after, so another
        process can take the result back (:meth:`track`).
        """
        if not DILL_AVAILABLE:
            raise RuntimeError("dill is required to submit HuggingFace Jobs")

        group = self.resource_group()
        # serialize_function() has already done the work: "function" is dill
        # (or cloudpickle, or pickle) bytes and "args"/"kwargs" are pickle
        # bytes. Re-wrapping them rather than re-serializing keeps this
        # backend on exactly the same payload every other backend receives.
        payload = _job_payload(func_data)
        encoded = base64.b64encode(payload).decode()
        # Fresh per job: the key only has to outlive this one result.
        hmac_key = secrets.token_hex(32)
        folder = self._new_folder()
        in_folder = False
        # Everything that can refuse the job, before anything is uploaded.
        flavor = self._flavor(job_config)
        timeout = (
            job_config.get("hf_timeout")
            or getattr(self.config, "hf_job_timeout", None)
            or DEFAULT_TIMEOUT
        )
        image = self._image()
        packages = "\n".join(
            self._extra_packages(job_config, job_requirements(self.config, func_data))
        )
        if len(encoded) > MAX_PAYLOAD_BYTES:
            # Say which part is big. The old message blamed "closing over" the
            # data, which is wrong as often as not: a module-level table in the
            # user's own package gets embedded with that package, and nothing
            # in the message pointed at it.
            breakdown = ", ".join(
                f"{part}={len(func_data[part])}B"
                for part in ("function", "args", "kwargs")
                if func_data.get(part)
            )
            logger.info(
                "Payload is %d bytes (%s), over the %d-byte limit of a job secret; "
                "putting it in the job's private bucket folder.",
                len(encoded),
                breakdown,
                MAX_PAYLOAD_BYTES,
            )
            if folder is None:
                raise RuntimeError(
                    f"The function and its arguments are {len(encoded):,} bytes "
                    f"({breakdown}). Over {MAX_PAYLOAD_BYTES:,} they travel in a "
                    f"private bucket, {self._job_bucket()}, which the "
                    "HuggingFace token may not make or write to. Give it that "
                    "permission, or pass less and load the data in the function."
                )
            in_folder = True

        logger.info(
            "Submitting HuggingFace Job (image=%s flavor=%s namespace=%s payload=%dB)",
            image,
            flavor,
            self._namespace(),
            len(encoded),
        )

        self.api  # resolve credentials before they are needed below
        # A secret too: a package may be named by a URL with a password in it.
        job_secrets = {"CLUSTRIX_HMAC_KEY": hmac_key, "CLUSTRIX_PACKAGES": packages}
        if not in_folder:
            # Never the environment, which every member of an organization
            # can read back from the job, during and after it.
            job_secrets["CLUSTRIX_PAYLOAD"] = encoded

        billing: Dict[str, Any] = {}
        if group:
            billing["resource_group_id"] = group["id"]
            billing["labels"] = {RESOURCE_GROUP_LABEL: group["id"]}

        if record is not None:
            # Before the job exists, as on ssh/slurm: a client that dies
            # between here and the id leaves a record that says so.
            record.staged(None, hmac_key, hf_folder=folder)
        try:
            if folder and in_folder:
                self._put_payload(folder, hmac_key, payload)
            job = self.api.run_job(
                image=image,
                command=["python", "-c", _bootstrap_source()],
                secrets=job_secrets,
                flavor=flavor,
                timeout=timeout,
                namespace=self._namespace(),
                volumes=(
                    [
                        Volume(
                            type="bucket",
                            source=folder["bucket_id"],
                            path=folder["folder"],
                            mount_path=JOB_MOUNT,
                            read_only=False,
                        )
                    ]
                    if folder
                    else None
                ),
                **billing,
            )
        except BaseException as refusal:
            # Nothing is going to collect this payload now. That includes a
            # Ctrl-C: if the job was made all the same, nobody has its id, and
            # without its arguments it ends at once instead of running.
            if in_folder:
                self._delete_folder(folder)
            if isinstance(refusal, Exception):
                self._explain_refusal(refusal)
            raise

        self._jobs[job.id] = {
            "flavor": flavor,
            "image": image,
            "hmac_key": hmac_key,
            "folder": folder,
            "url": job.url,
        }
        if record is not None:
            record.submitted(job.id)
        logger.info("HuggingFace Job %s submitted", job.id)
        return job.id

    def _explain_refusal(self, refusal: Exception) -> None:
        """Add to HuggingFace's own message what to do about it."""
        if not isinstance(refusal, HfHubHTTPError):
            return
        status = refusal.response.status_code
        where = self._namespace() or "your own account"
        group = self._group_shown()
        if status in (402, 403) and _SPEND_LIMIT.search(str(refusal)):
            refusal.append_to_message(f"\n\n{SPEND_LIMIT_ADVICE}")
            return
        advice = {
            401: "The HuggingFace token was not accepted: it is mistyped, "
            "expired or revoked. Log in again, or set hf_token.",
            402: f"HuggingFace Jobs are billed to {where}, which has no credit "
            "left, or was never set up to pay for them.",
            403: f"The HuggingFace token may not start jobs in {where}. A "
            "fine-grained token needs the permission to run Jobs there, and you "
            "need to be a member who may (hf_namespace names the organization)."
            + (
                f" Or resource group {group} has reached its spending limit for "
                "the month: clustrix.huggingface_spending() shows it."
                if group
                else self._group_may_be_needed(refusal)
            ),
        }.get(status)
        if advice:
            refusal.append_to_message(f"\n\n{advice}")

    def _group_may_be_needed(self, refusal: Any) -> str:
        """More for a refusal to start a job, when no group is set and the
        account has some: a member may be allowed jobs in a group alone."""
        if "job.write" not in f"{refusal} {refusal.response.text}":
            return ""
        organization = self._namespace()
        try:
            groups = self.groups_in(organization)
        except Exception as e:  # noqa: BLE001 - the refusal matters more
            logger.info("Could not look up resource groups: %s", e)
            return ""
        if not groups:
            return ""
        value = repr(groups[0]["id"])
        if len(groups) == 1:
            value += f" or {AUTO_RESOURCE_GROUP!r}"
        return (
            " Another possible cause: this account may only be allowed to run "
            "jobs inside a resource group, and hf_resource_group_id is not set. "
            f"Its groups in {organization}: {_named(groups)}. To use one, set "
            f"clustrix.configure(hf_resource_group_id=...) to {value}, or fill in "
            f"'{RESOURCE_GROUP_FIELD_LABEL}' in the widget."
        )

    def recorded_job_problem(
        self, job_id: Any, folder: Optional[Dict[str, Any]]
    ) -> Optional[str]:
        """Why a job record's id or folder cannot be trusted, if so.

        A record is a file on disk, and what it names is acted on: the job
        id is asked about and cancelled, and the folder is deleted from a
        bucket the token can write. So the id must be one HuggingFace gives
        (:data:`HF_JOB_ID`), and the folder one :meth:`_new_folder` makes: in
        a job bucket of this configuration, and named as :data:`JOB_FOLDER`.
        """
        if not isinstance(job_id, str) or not HF_JOB_ID.fullmatch(job_id):
            return f"{job_id!r} is not a HuggingFace job id"
        if folder is None:
            return None
        if not isinstance(folder, dict) or set(folder) != {"bucket_id", "folder"}:
            return f"its job folder {folder!r} is not one clustrix writes"
        name = folder["folder"]
        if not isinstance(name, str) or not JOB_FOLDER.fullmatch(name):
            return f"{name!r} is not a job folder clustrix makes"
        # By its form, so that reading a record asks HuggingFace nothing.
        bucket = folder["bucket_id"]
        namespace = self._namespace()
        shape = (
            (re.escape(namespace) if namespace else r"[\w.-]+")
            + f"/{JOB_BUCKET_NAME}"
            + (rf"(-[\w.-]+{self._group_suffix()})?" if namespace else "")
        )
        if not isinstance(bucket, str) or not re.fullmatch(shape, bucket):
            return f"{bucket!r} is not a job bucket of this configuration"
        return None

    def track(
        self, job_id: str, hmac_key: str, folder: Optional[Dict[str, str]] = None
    ) -> None:
        """Take on a job another process submitted, from its record (#183).

        The result is then verified with the recorded key exactly as one
        submitted here is (:meth:`wait_for_result`).
        """
        self._jobs[job_id] = {"hmac_key": hmac_key, "folder": folder}

    # -- status and results --------------------------------------------

    def get_job_status(self, job_id: str) -> str:
        """Map an HF job stage onto clustrix's vocabulary (:func:`stage_status`)."""
        info = self.api.inspect_job(job_id=job_id, namespace=self._namespace())
        stage = str(getattr(info.status, "stage", "") or "").upper()
        status = stage_status(stage)
        if status == "unknown":
            logger.warning(
                "Unrecognised HuggingFace job stage %r for %s", stage, job_id
            )
        return status

    def _decode_between(self, lines, begin: str, end: str, hmac_key: str) -> Any:
        """Decode the payload the bootstrap printed between two markers.

        Returns ``_MISSING`` when the block is absent, so that a function
        which legitimately returned ``None`` is not mistaken for a job that
        produced nothing.

        The first line after the opening marker is the HMAC of the payload
        bytes, checked with a constant-time compare *before* anything reaches
        dill, because unpickling is code execution.

        Both markers are only honoured while actually inside a block. A
        function is free to print anything it likes, including a line that
        happens to equal one of these markers, and that must not be able to
        truncate or hijack the real block.

        Selection is by *verification*, not by position. Taking the first
        block that appeared meant a function that printed a decoy -- four
        lines, no key needed -- decided what the caller read, and at best
        turned a successful job into "integrity check failed". Every block is
        considered and the last one whose tag verifies wins: the bootstrap
        emits the genuine block after the function has returned, so the last
        authentic block is the real one.
        """
        blocks: List[List[str]] = []
        current: Optional[List[str]] = None
        for line in lines:
            line = line.strip()
            if current is None:
                if line == begin:
                    current = []
                continue
            if line == end:
                blocks.append(current)
                current = None
                continue
            if line:
                current.append(line)
        if current:
            # A block whose end marker has not been flushed yet still gets a
            # look: that is what a truncated tail looks like, and reporting it
            # as truncated is what makes _result_in_log read the logs again.
            blocks.append(current)
        if not blocks:
            return _MISSING

        decode_error: Optional[Exception] = None
        too_large: Optional[ResultTooLargeError] = None
        verified: Optional[bytes] = None
        limit = self.config.max_result_bytes
        for block in blocks:
            if len(block) < 2:
                continue
            tag, chunks = block[0], block[1:]
            encoded = "".join(chunks)
            # Refused before decoding: base64 is 4 characters for 3 bytes.
            # Recorded, not raised: log lines are not authenticated, so an
            # oversized decoy must not stand in for a block that verifies.
            padding = encoded[-2:].count("=")
            size = len(encoded) // 4 * 3 - padding - _SEAL_OVERHEAD
            if size > limit:
                too_large = ResultTooLargeError(
                    "The HuggingFace Job's result", size, limit
                )
                continue
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as e:
                decode_error = e
                continue
            expected = hmac.new(hmac_key.encode(), raw, hashlib.sha256).hexdigest()
            if _constant_time_equals(tag, expected):
                verified = raw

        if verified is not None:
            try:
                data = _opened(hmac_key, verified)
            except (InvalidTag, ValueError):
                raise UnreadableResultError(
                    "HuggingFace Job result is signed but not encrypted: the job "
                    "was submitted by an earlier version of clustrix. Run it again."
                ) from None
            # bandit B301: bytes the cipher authenticated just above.
            return dill.loads(data)  # nosec B301
        if too_large is not None:
            raise too_large

        if decode_error is not None:
            # Truncated or interleaved logs, not an attack. Saying "integrity
            # check failed" here would send someone hunting a forgery that
            # never happened.
            raise RuntimeError(
                "HuggingFace Job result could not be decoded; the log stream "
                f"appears truncated or interleaved ({decode_error}). Re-run "
                "the job."
            ) from decode_error

        raise RuntimeError(
            "HuggingFace Job result failed its integrity check: no block in "
            "the log carries an HMAC matching the per-job key. Refusing to "
            "deserialize it."
        )

    def _decode_or_failure(self, lines, begin: str, end: str, hmac_key: str):
        """:meth:`_decode_between`, with its RuntimeError returned, not raised."""
        try:
            return self._decode_between(lines, begin, end, hmac_key), None
        except RuntimeError as failure:
            return _MISSING, failure

    def _bounded_logs(self, lines, job_id: str) -> Tuple[List[str], List[str]]:
        """The job's marker blocks, and the last lines outside them (#126).

        The result arrives base64-encoded in the log among whatever the
        function printed. Only the lines of a marker block (markers
        included) are kept, which is all :meth:`_decode_between` reads, and
        the last :data:`_LOG_TAIL_LINES` other lines, each cut to
        :data:`_LOG_TAIL_LINE_CHARS` characters, for the message when
        no result is found; everything else is dropped as it streams by.
        What is kept is counted at its real size in memory
        (``sys.getsizeof``) and refused above four times the base64 size of
        a ``max_result_bytes`` result: an encoded line costs about 1.65
        times its length, and a function may print decoy blocks.

        Not bounded here: the HTTP stream inside ``huggingface_hub``, which
        assembles each line before it is handed over, so one enormous line
        is held once before it is refused. The bootstrap prints the result
        in 76-character lines, so a genuine result never makes one.
        """
        limit = self.config.max_result_bytes
        # The nonce and tag of the encryption, and the lines around the block.
        bound = 4 * ((limit + _SEAL_OVERHEAD) // 3 + 1) * 4 + 1024
        ends = {RESULT_BEGIN: RESULT_END, ERROR_BEGIN: ERROR_END}
        kept: List[str] = []
        tail: Deque[str] = collections.deque(maxlen=_LOG_TAIL_LINES)
        held = 0
        inside: Optional[str] = None
        for line in lines:
            if len(line) > bound:
                # Already assembled by the HTTP client, but not kept.
                raise ResultTooLargeError(
                    f"A line of HuggingFace Job {job_id}'s log", len(line), limit
                )
            marker = line.strip()
            if inside is None and marker not in ends:
                # Bounded in bytes as well as lines: a printed line is cut.
                tail.append(line[:_LOG_TAIL_LINE_CHARS])
                continue
            if inside is None:
                inside = ends[marker]
            elif marker == inside:
                inside = None
            held += sys.getsizeof(line)
            if held > bound:
                raise ResultTooLargeError(
                    f"HuggingFace Job {job_id}'s log (its result blocks)",
                    None,
                    limit,
                )
            kept.append(line)
        return kept, list(tail)

    def job_url(self, job_id: str) -> Optional[str]:
        """The page of a job this manager submitted."""
        return self._jobs[job_id].get("url")

    def wait_for_result(
        self,
        job_id: str,
        on_status: Callable[[str, str], None] = lambda job_id, status: None,
    ) -> Any:
        """Block until the job finishes, then return its result.

        ``on_status`` is told the job id and its status while it waits for a
        machine and when it runs.

        Raises whatever the function raised remotely, with the remote
        traceback attached to the message -- a stack that ends inside a
        container is useless without it.
        """
        tracked = self._jobs.get(job_id)
        if tracked is None:
            raise RuntimeError(
                f"HuggingFace Job {job_id} was not submitted by this manager, "
                "so its per-job verification key is unknown and its result "
                "cannot be trusted."
            )
        folder = tracked.get("folder")
        namespace = self._namespace()
        # wait_for_job rides out a failed poll; inspect_job alone does not.
        for stages in (["SCHEDULING", "RUNNING"], ["RUNNING"]):
            info = self.api.wait_for_job(job_id, namespace=namespace, stages=stages)
            on_status(job_id, stage_status(str(info.status.stage)))
        info = self.api.wait_for_job(job_id, namespace=namespace)
        kind, value = self._read_folder(folder, tracked["hmac_key"])
        if kind is None and folder:
            # Written from inside the container; it may not be listed yet.
            time.sleep(LOG_FETCH_DELAY_SECONDS)
            kind, value = self._read_folder(folder, tracked["hmac_key"])
        if kind is None:
            # No folder, or nothing could be written to it.
            value = self._result_in_log(job_id, tracked["hmac_key"], info)
        elif kind == ERROR_FILE:
            raise self._reported(job_id, value)
        return value

    def _read_folder(
        self, folder: Optional[Dict[str, str]], key: str
    ) -> Tuple[Optional[str], Any]:
        """``(RESULT_FILE or ERROR_FILE, what it holds)``, or ``(None, None)``.

        The size is checked before anything is downloaded, and nothing is
        unpickled that this job's key did not encrypt.
        """
        if not folder:
            return None, None
        files = self._folder_files(folder)
        name = next((n for n in (RESULT_FILE, ERROR_FILE) if n in files), None)
        if name is None:
            return None, None
        limit = self.config.max_result_bytes
        pieces = max(1, -(-files[name] // (_PIECE + _SEAL_OVERHEAD)))
        size = files[name] - pieces * _SEAL_OVERHEAD
        if size > limit:
            raise ResultTooLargeError("The HuggingFace Job's result", size, limit)
        with tempfile.TemporaryDirectory() as scratch:
            local = os.path.join(scratch, name)
            with _quiet_transfer(size):
                self.api.download_bucket_files(
                    folder["bucket_id"],
                    files=[(f"{folder['folder']}/{name}", local)],
                    raise_on_missing_files=True,
                )
            try:
                data = _open_file(key, name, local)
            except InvalidTag:
                raise UnreadableResultError(
                    "HuggingFace Job result failed its integrity check: the file "
                    "in the job's folder was not written, whole, with the "
                    "per-job key. Refusing to deserialize it."
                ) from None
        # bandit B301: bytes the cipher authenticated just above.
        return name, dill.loads(data)  # nosec B301

    def has_result(self, job_id: str, returned: bool = False) -> bool:
        """Whether what a finished job reported can still be read.

        ``returned`` asks for a returned value only, not for an exception: a
        process can crash as it exits, after its function returned and the
        result was saved, and HuggingFace then calls the job failed.
        """
        tracked = self._jobs[job_id]
        folder = tracked.get("folder")
        files = self._folder_files(folder) if folder else {}
        if RESULT_FILE in files:
            return True
        if ERROR_FILE in files:
            return not returned
        # A job that could not write to its folder printed what it had.
        try:
            lines, _ = self._bounded_logs(
                self.api.fetch_job_logs(job_id=job_id, namespace=self._namespace()),
                job_id,
            )
        except ResultTooLargeError:
            return True
        blocks = [(RESULT_BEGIN, RESULT_END)]
        if not returned:
            blocks.append((ERROR_BEGIN, ERROR_END))
        for begin, end in blocks:
            found, failure = self._decode_or_failure(
                lines, begin, end, tracked["hmac_key"]
            )
            if found is not _MISSING or isinstance(failure, ResultTooLargeError):
                return True
        return False

    def _reported(self, job_id: str, error: Any) -> BaseException:
        """The exception to raise for what a job's function raised.

        The remote one when the container shipped it (the real object, raised
        as is), else a :class:`RemoteExecutionError`.
        """
        if job_id in self._jobs:
            self._jobs[job_id]["raised"] = True
        original = error.get("exception") if isinstance(error, dict) else None
        if isinstance(original, BaseException):
            if isinstance(original, ModuleNotFoundError) and original.name:
                note = missing_module_note(original.name, self.config)
                if hasattr(original, "add_note"):
                    original.add_note(note)
                else:  # Python 3.10
                    logger.error("%s", note)
            return original
        return RemoteExecutionError(
            f"HuggingFace Job {job_id} raised {error['error']}\n"
            f"Remote traceback:\n{error['traceback']}"
        )

    def raised(self, job_id: str) -> bool:
        """Whether the job's own report was read, and was an exception."""
        return bool(self._jobs.get(job_id, {}).get("raised"))

    def _read_blocks(self, job_id: str, logs: List[str], hmac_key: str):
        """``(result, exception to raise, failure worth a re-read)`` of a log.

        Both kinds of block are looked at before any failure counts: log
        lines are not authenticated, so a decoy RESULT block that is
        oversized, garbled or unsigned must not hide the genuine ERROR block
        of a function that raised, nor a decoy ERROR block the genuine
        result. ``result`` is ``_MISSING`` unless a RESULT block verified.
        """
        result, result_failure = self._decode_or_failure(
            logs, RESULT_BEGIN, RESULT_END, hmac_key
        )
        if result is not _MISSING:
            return result, None, None
        error, error_failure = self._decode_or_failure(
            logs, ERROR_BEGIN, ERROR_END, hmac_key
        )
        if error is _MISSING:
            return _MISSING, None, result_failure or error_failure
        return _MISSING, self._reported(job_id, error), None

    def _result_in_log(self, job_id: str, hmac_key: str, info: Any) -> Any:
        """The result a finished job printed, or raises what it reported."""
        # fetch_job_logs returns whatever is available now, and a job that has
        # only just finished may still be flushing. A truncated tail looks
        # exactly like a missing result, so give it a couple of chances before
        # concluding the job produced nothing.
        last_error: Optional[Exception] = None
        tail_lines: List[str] = []
        for attempt in range(LOG_FETCH_ATTEMPTS):
            if attempt:
                time.sleep(LOG_FETCH_DELAY_SECONDS)
            logs, tail_lines = self._bounded_logs(
                self.api.fetch_job_logs(job_id=job_id, namespace=self._namespace()),
                job_id,
            )
            result, raised, failure = self._read_blocks(job_id, logs, hmac_key)
            if result is not _MISSING:
                return result
            if raised is not None:
                raise raised
            if failure is not None:
                last_error = failure  # truncated/garbled: worth one more read

        if last_error is not None:
            raise last_error
        if PIP_FAILED in map(str.strip, tail_lines[-3:]):
            raise self._install_failure(job_id)

        tail = "\n".join(tail_lines) if tail_lines else "<no logs returned>"
        stage = str(getattr(info.status, "stage", "") or "unknown")
        reason = getattr(info.status, "message", None)
        raise RuntimeError(self._why_no_result(job_id, stage, reason, tail))

    def _install_failure(self, job_id: str) -> PackageInstallError:
        """Which package pip could not install, why, and what to change."""
        log = self.api.fetch_job_logs(job_id=job_id, namespace=self._namespace())
        lines = list(
            collections.deque(
                (line.rstrip("\n")[:_LOG_TAIL_LINE_CHARS] for line in log),
                maxlen=_INSTALL_LOG_LINES,
            )
        )
        packages, reason = pip_failure(lines)
        if mirrors_local_environment(self.config):
            advice = (
                "This job was given every package installed on this machine, because "
                "replicate_local_environment is on. To install only what the "
                "function imports, use "
                "clustrix.configure(replicate_local_environment=False), or untick "
                f"'{CLONE_ENVIRONMENT_LABEL}' in the widget's advanced settings. "
                "A package the function needs all the same can be named in "
                f"cluster_packages ('{PACKAGES_LABEL}' in the widget)."
            )
        else:
            advice = (
                "The function imports it, something it imports needs it, or "
                "cluster_packages names it. Name a version that can be installed "
                f"in cluster_packages ('{PACKAGES_LABEL}' in the widget), and "
                "leave out the version of this machine with excluded_packages."
            )
        return PackageInstallError(
            f"{' and '.join(packages) or 'A package'} could not be installed for "
            f"HuggingFace Job {job_id}{': ' + reason if reason else ''}. "
            f"The function did not run.\n{advice}\n"
            "What pip said is in this exception's .error_log, and in the job's log "
            "on HuggingFace.",
            "\n".join(lines),
        )

    def _why_no_result(
        self, job_id: str, stage: str, reason: Optional[str], tail: str
    ) -> str:
        """What to say about a job that ended and left no result."""
        if reason and _SPEND_LIMIT.search(reason):
            return f"HuggingFace stopped Job {job_id} ({reason}). {SPEND_LIMIT_ADVICE}"
        advice = (
            "If it ran out of time, raise hf_job_timeout, or "
            "@cluster(hf_timeout=...); if out of memory, use a larger hf_flavor."
        )
        if stage in ("CANCELED", "CANCELLED"):
            # A job stopped at its group's limit ends like this, with no
            # message: nothing HuggingFace returns says which it was.
            advice = "It was canceled, and clustrix did not cancel it."
            group = self._group_shown()
            if group:
                advice += (
                    f" Resource group {group} may have reached its spending limit "
                    "for the month. An administrator of the group can see that; "
                    "a new job is refused if it has."
                )
        return (
            f"HuggingFace Job {job_id} produced no clustrix result marker. "
            f"HuggingFace says it ended as {stage}: {reason or 'no reason given'}. "
            f"{advice} Last log lines:\n{tail}"
        )

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a running job. Returns True if the API accepted the request.

        A False here means the job may still be running and still billing, so
        callers must not treat it as "cancelled" -- see executor_core.

        A job whose cancellation failed is still tracked: it may still be
        running, so its result key and folder are kept for a retry or
        for collecting its result. It used to be forgotten either way, which
        left a billing job nothing could cancel again or verify.
        """
        try:
            self.api.cancel_job(job_id=job_id, namespace=self._namespace())
        except Exception as e:
            logger.error("Could not cancel HuggingFace Job %s: %s", job_id, e)
            return False
        tracked = self._jobs.pop(job_id, None)
        if tracked:
            self._delete_folder(tracked.get("folder"))
        return True
