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
   a secret is staged in a private dataset, encrypted.
2. The container runs a small bootstrap that installs dill, decodes the
   payload, calls the function, and prints the base64 of the dill-serialized
   result, encrypted, between two marker lines.
3. This side reads the job's logs and decrypts what is between the markers.
   What the function itself prints, and the traceback of an exception it
   raises, are in the log as plain text.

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
import hashlib
import hmac
import logging
import os
import re
import secrets
import sys
import time
import uuid
from typing import Any, Deque, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .credential_release import HUGGINGFACE_ENDPOINT, huggingface_client_kwargs
from .utils import (
    ResultTooLargeError,
    local_module_registration_lines,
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
    from huggingface_hub import HfApi
    from huggingface_hub.errors import HfHubHTTPError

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


DEFAULT_TIMEOUT = "30m"

#: A job that has only just finished may still be flushing its log stream.
LOG_FETCH_ATTEMPTS = 3
LOG_FETCH_DELAY_SECONDS = 2.0

#: The largest encoded payload sent as a job secret; a larger one is staged.
#: A secret is an environment variable inside the container, and Linux takes
#: none over 128 KiB: HuggingFace accepts such a job and then fails it with
#: "Environment variable is over 128 KiB" (seen from 130 KiB up; 127 ran).
MAX_PAYLOAD_BYTES = 120 * 1024

#: The largest serialized result a job prints. HuggingFace keeps nothing of a
#: log that is too long: a job that returned 9 MB was read back, and one that
#: returned 11 MB completed with an empty log. What the function prints is in
#: the same log.
MAX_RESULT_BYTES = 8 * 1000 * 1000

#: Private dataset repo used to hand a job a payload too large for a secret.
#: Created on first use under the job's namespace.
PAYLOAD_REPO_NAME = "clustrix-payloads"


def _token_from_hf_cli_cache() -> Optional[str]:
    """The token `hf auth login` writes, if there is one.

    HF_HOME relocates that whole directory, so a user who sets it -- common on
    shared machines and clusters with small home quotas -- was being told to log
    in again despite already having done so.
    """
    hf_home = os.environ.get("HF_HOME")
    home = (
        hf_home
        if hf_home
        else os.path.join(os.path.expanduser("~"), ".cache", "huggingface")
    )
    try:
        with open(os.path.join(home, "token")) as handle:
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
        + "\n".join(shipped_code_in_pools_lines("[f,a,kw]"))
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


def _bootstrap_source() -> str:
    """The program the container runs.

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
        "_pkgs=['dill','cloudpickle','cryptography']+os.environ.get('CLUSTRIX_PACKAGES','').split()\n"
        "subprocess.run([sys.executable,'-m','pip','install','-q']+_pkgs,check=True)\n"
        "import dill\n"
        "from cryptography.hazmat.primitives.ciphers.aead import AESGCM\n"
        f"_aes=AESGCM(hashlib.sha256({_SEAL_LABEL!r}+k).digest())\n"
        # Takes the exact bytes to emit: this process never rebuilds the
        # function's objects, it only encrypts and signs what the function's
        # process wrote. Encrypted, because every member of an organization
        # can read its jobs' logs.
        "def emit(begin,end,b):\n"
        "    _n=os.urandom(12)\n"
        "    b=_n+_aes.encrypt(_n,b,None)\n"
        "    print(begin)\n"
        "    print(hmac.new(k,b,hashlib.sha256).hexdigest())\n"
        # 76-character lines (encodebytes), never one line of the whole
        # result: the reader refuses what it cannot bound line by line.
        "    print(base64.encodebytes(b).decode(),end='')\n"
        "    print(end)\n"
        # A payload too big for a secret is staged, encrypted, in a private
        # dataset repo and named here instead. CLUSTRIX_HF_TOKEN is delivered
        # as a job secret, and is only sent when staging was actually needed.
        "_enc=os.environ.pop('CLUSTRIX_PAYLOAD','')\n"
        "if _enc:\n"
        "    _data=base64.b64decode(_enc)\n"
        "else:\n"
        "    from huggingface_hub import hf_hub_download\n"
        "    _f=hf_hub_download(repo_id=os.environ['CLUSTRIX_PAYLOAD_REPO'],\n"
        "        filename=os.environ['CLUSTRIX_PAYLOAD_FILE'],repo_type='dataset',\n"
        # ``endpoint`` explicitly, for the reason every client built in this
        # process names it (route 13b): huggingface_hub falls back to
        # $HF_ENDPOINT, and here the environment is the *container's* --
        # which a container image sets in its own ENV. Without this, the
        # image chosen by the configuration also chose where the token this
        # line carries was sent.
        f"        endpoint={HUGGINGFACE_ENDPOINT!r},\n"
        # Popped for the same reason: an account token must not still be in
        # the environment when third-party code starts running.
        "        token=os.environ.pop('CLUSTRIX_HF_TOKEN'))\n"
        "    with open(_f) as _fh:\n"
        "        _data=base64.b64decode(_fh.read())\n"
        "    _data=_aes.decrypt(_data[:12],_data[12:],None)\n"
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
        "if os.path.exists(_out):\n"
        "    with open(_out,'rb') as _fh:\n"
        "        _o=_fh.read()\n"
        "    _kind,_b=_o[:1],_o[1:]\n"
        "else:\n"
        # The function's process ended without reporting: sys.exit(), a
        # signal, the kernel's OOM killer. Say so, signed, rather than leave
        # the caller to find no block at all.
        "    _kind=b'e'\n"
        "    _why='the function process ended with status '+str(_rc)+"
        "' before it reported a result'\n"
        "    if _rc==-9:\n"
        "        _why+='. Status -9 means it was killed, which is what happens when '"
        "+'a job runs out of memory. Use less, or a larger hf_flavor'\n"
        "    _b=dill.dumps({'error':_why,'traceback':''})\n"
        f"if _kind==b'r' and len(_b)>{MAX_RESULT_BYTES}:\n"
        "    _kind=b'e'\n"
        "    _b=dill.dumps({'error':'an error: the function finished, but its result '"
        "+'is '+str(round(len(_b)/1e6,1))+' MB and a HuggingFace job can return '"
        f"+'at most {MAX_RESULT_BYTES // 10**6} MB. Return less, or have the function write it '"
        "+'to a dataset and return its name.','traceback':''})\n"
        "if _kind==b'r':\n"
        f"    emit('{RESULT_BEGIN}','{RESULT_END}',_b)\n"
        "else:\n"
        f"    emit('{ERROR_BEGIN}','{ERROR_END}',_b)\n"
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

#: Where :meth:`HFJobsManager._stage_payload` puts a payload in its repo.
STAGED_PAYLOAD_PATH = re.compile(r"payloads/[0-9a-f]{32}\.b64")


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


class HFJobsManager:
    """Submit clustrix functions to HuggingFace Jobs and collect their results."""

    def __init__(self, config):
        self.config = config
        self._api: Optional[Any] = None
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._token: Optional[str] = None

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
            # The error used to say "or export HF_TOKEN" while reading only the
            # config field, so following its own advice did not work. Honour
            # the environment variable it names -- and the one the HuggingFace
            # CLI itself writes.
            token = getattr(self.config, "hf_token", None) or os.environ.get("HF_TOKEN")
            if not token:
                token = _token_from_hf_cli_cache()
            if not token:
                raise RuntimeError(
                    "No HuggingFace token configured. Set hf_token in your "
                    "clustrix config, export HF_TOKEN, or run `hf auth login`."
                )
            # ``endpoint`` explicitly: without it ``huggingface_hub``
            # takes $HF_ENDPOINT, so an inherited environment variable
            # chose where the released token was sent. Route 13b.
            self._api = HfApi(token=token, **huggingface_client_kwargs())
            # Held so a staged job can be handed a token as a secret. Only
            # staged jobs get one; see submit_job.
            self._token = token
        return self._api

    def _namespace(self) -> Optional[str]:
        return job_namespace(self.config)

    def _image(self) -> str:
        """Container image, defaulting to the local Python minor version.

        dill payloads carry CPython bytecode, so the container has to run the
        same minor version as the caller or unpickling raises "unknown opcode".

        **Only a configuration the user chose may name it**, and only one
        can: a staged job hands ``CLUSTRIX_HF_TOKEN`` to whatever this
        returns, as a job secret, so ``hf_image`` is one of the settings
        :func:`clustrix.config.read_settings` removes from every untrusted
        source, and a profile never applies it.

        The image is not merely a place the token sits, either: a container
        image carries its own ``ENV``, and ``huggingface_hub`` reads
        ``$HF_ENDPOINT`` -- so an attacker-chosen image redirects the
        bootstrap's own download. That half is closed separately, by
        :func:`_bootstrap_source` pinning ``endpoint=``.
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

        * the local environment, mirrored when ``replicate_local_environment``
          is on, minus anything in ``excluded_packages``. The container starts
          from a bare Python image, so without this a function importing numpy
          fails here while running fine on a cluster;
        * ``cluster_packages``, for anything the local environment does not
          have. Entries may be bare names, pinned specs, or the dict form the
          SSH path accepts for pip options.

        Unlike the cluster backends, containers are ephemeral: this reinstalls
        on every job. Set ``replicate_local_environment=False`` when the
        function only needs the standard library.
        """
        excluded = {
            str(name).lower()
            for name in (getattr(self.config, "excluded_packages", None) or [])
        }
        packages: List[str] = []

        if getattr(self.config, "replicate_local_environment", True):
            for name, version in sorted((requirements or {}).items()):
                if name.lower() not in excluded:
                    packages.append(f"{name}=={version}")
        else:
            # The serializers are pinned whatever else is installed: the
            # payload was written by these versions, and the bootstrap's own
            # unpinned `dill` would otherwise be whatever the index has.
            packages += [
                f"{name}=={version}"
                for name, version in sorted(serializer_requirements().items())
            ]

        declared = job_config.get("cluster_packages")
        if not declared:
            declared = getattr(self.config, "cluster_packages", None)
            # A package spec is code that runs in the container holding
            # CLUSTRIX_HF_TOKEN, so an untrusted source cannot set it: it is
            # removed when such a file is read.
        for spec in declared or []:
            if isinstance(spec, str) and spec.strip():
                packages.append(spec.strip())
            elif isinstance(spec, dict) and spec.get("package"):
                packages.append(str(spec["package"]))

        # pip takes these as argv, so a name with a space would split into two.
        return [p for p in packages if " " not in p]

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

    # -- payload staging -----------------------------------------------

    def _payload_repo(self) -> str:
        """The private dataset repo used to hand large payloads to a job."""
        configured = getattr(self.config, "hf_payload_repo", None)
        if configured:
            return str(configured)
        # Without a namespace the job runs under the token's own account
        # (HfApi.run_job resolves namespace=None the same way), so the
        # payload goes there too rather than to a repo named "None/...".
        namespace = self._namespace() or self.api.whoami()["name"]
        return f"{namespace}/{PAYLOAD_REPO_NAME}"

    def _stage_payload(self, encoded: str) -> Dict[str, str]:
        """Put an oversized payload in a private dataset and describe where.

        A job secret holds about a hundred kilobytes -- fine for a function,
        useless for data. Staging lifts that cap without asking the caller to
        restructure their code. ``encoded`` is encrypted by the caller: the
        members of an organization can read its private datasets, and a file
        deleted from one stays in its git history.
        """
        repo_id = self._payload_repo()
        path_in_repo = f"payloads/{uuid.uuid4().hex}.b64"

        self.api.create_repo(
            repo_id=repo_id, repo_type="dataset", private=True, exist_ok=True
        )
        self.api.upload_file(
            path_or_fileobj=encoded.encode(),
            path_in_repo=path_in_repo,
            repo_id=repo_id,
            repo_type="dataset",
            commit_message="clustrix job payload",
        )
        logger.info(
            "Staged %d-byte payload at %s/%s", len(encoded), repo_id, path_in_repo
        )
        return {"repo_id": repo_id, "path_in_repo": path_in_repo}

    def _unstage_payload(self, staged: Optional[Dict[str, str]]) -> None:
        """Remove a staged payload once the job no longer needs it.

        Best effort by design: a payload left behind is clutter in a private
        repo, and raising here would replace the caller's real result -- or
        their real error -- with a cleanup failure.
        """
        if not staged:
            return
        try:
            self.api.delete_file(
                path_in_repo=staged["path_in_repo"],
                repo_id=staged["repo_id"],
                repo_type="dataset",
                commit_message="clustrix job payload cleanup",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Could not delete staged payload %s/%s: %s",
                staged["repo_id"],
                staged["path_in_repo"],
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

        # serialize_function() has already done the work: "function" is dill
        # (or cloudpickle, or pickle) bytes and "args"/"kwargs" are pickle
        # bytes. Re-wrapping them rather than re-serializing keeps this
        # backend on exactly the same payload every other backend receives.
        payload = _job_payload(func_data)
        encoded = base64.b64encode(payload).decode()
        # Fresh per job: the key only has to outlive this one result.
        hmac_key = secrets.token_hex(32)
        staged: Optional[Dict[str, str]] = None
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
                "staging it through a private dataset.",
                len(encoded),
                breakdown,
                MAX_PAYLOAD_BYTES,
            )
            staged = self._stage_payload(
                base64.b64encode(_sealed(hmac_key, payload)).decode()
            )

        flavor = self._flavor(job_config)
        timeout = (
            job_config.get("hf_timeout")
            or getattr(self.config, "hf_job_timeout", None)
            or DEFAULT_TIMEOUT
        )
        image = self._image()
        packages = " ".join(
            self._extra_packages(job_config, func_data.get("requirements"))
        )

        logger.info(
            "Submitting HuggingFace Job (image=%s flavor=%s namespace=%s payload=%dB)",
            image,
            flavor,
            self._namespace(),
            len(encoded),
        )

        self.api  # resolve credentials before they are needed below
        env = {"CLUSTRIX_PACKAGES": packages}
        job_secrets = {"CLUSTRIX_HMAC_KEY": hmac_key}
        if staged:
            # The payload is not in the environment; say where it is instead.
            # The token goes as a *secret* and only on staged jobs, so an
            # ordinary job never carries account credentials into a container.
            env["CLUSTRIX_PAYLOAD_REPO"] = staged["repo_id"]
            env["CLUSTRIX_PAYLOAD_FILE"] = staged["path_in_repo"]
            env["CLUSTRIX_PACKAGES"] = f"{packages} huggingface_hub".strip()
            if not self._token:
                raise RuntimeError(
                    "A staged payload can only be read by the job with a "
                    "token, and none was resolved."
                )
            job_secrets["CLUSTRIX_HF_TOKEN"] = self._token
        else:
            # Never the environment, which every member of an organization
            # can read back from the job, during and after it.
            job_secrets["CLUSTRIX_PAYLOAD"] = encoded

        if record is not None:
            # Before the job exists, as on ssh/slurm: a client that dies
            # between here and the id leaves a record that says so.
            record.staged(None, hmac_key, hf_staged=staged)
        try:
            job = self.api.run_job(
                image=image,
                command=["python", "-c", _bootstrap_source()],
                env=env,
                secrets=job_secrets,
                flavor=flavor,
                timeout=timeout,
                namespace=self._namespace(),
            )
        except Exception as refusal:
            # Nothing is going to collect this payload now.
            self._unstage_payload(staged)
            self._explain_refusal(refusal)
            raise

        self._jobs[job.id] = {
            "flavor": flavor,
            "image": image,
            "hmac_key": hmac_key,
            "staged": staged,
        }
        if record is not None:
            record.submitted(job.id)
        logger.info("HuggingFace Job %s submitted", job.id)
        return job.id

    def _explain_refusal(self, refusal: Exception) -> None:
        """Add to HuggingFace's own message what to do about it."""
        status = getattr(getattr(refusal, "response", None), "status_code", None)
        where = self._namespace() or "your own account"
        advice = {
            401: "The HuggingFace token was not accepted: it is mistyped, "
            "expired or revoked. Log in again, or set hf_token.",
            402: f"HuggingFace Jobs are billed to {where}, which has no credit "
            "left, or was never set up to pay for them.",
            403: f"The HuggingFace token may not start jobs in {where}. A "
            "fine-grained token needs the permission to run Jobs there, and you "
            "need to be a member who may (hf_namespace names the organization).",
        }.get(status or 0)
        if advice and isinstance(refusal, HfHubHTTPError):
            refusal.append_to_message(f"\n\n{advice}")

    def recorded_job_problem(
        self, job_id: Any, staged: Optional[Dict[str, Any]]
    ) -> Optional[str]:
        """Why a job record's id or staged payload cannot be trusted, if so.

        A record is a file on disk, and what it names is acted on: the job
        id is asked about and cancelled, and the staged payload is deleted
        from a repo the token can write. So the id must be one HuggingFace
        gives (:data:`HF_JOB_ID`), and the payload one :meth:`_stage_payload`
        writes: in this configuration's payload repo, under
        :data:`STAGED_PAYLOAD_PATH`.
        """
        if not isinstance(job_id, str) or not HF_JOB_ID.fullmatch(job_id):
            return f"{job_id!r} is not a HuggingFace job id"
        if staged is None:
            return None
        if not isinstance(staged, dict) or set(staged) != {"repo_id", "path_in_repo"}:
            return f"its staged payload {staged!r} is not one clustrix writes"
        path = staged["path_in_repo"]
        if not isinstance(path, str) or not STAGED_PAYLOAD_PATH.fullmatch(path):
            return f"{path!r} is not a payload path clustrix writes"
        repo = self._payload_repo()
        if staged["repo_id"] != repo:
            return f"{staged['repo_id']!r} is not the payload repo ({repo!r})"
        return None

    def track(
        self, job_id: str, hmac_key: str, staged: Optional[Dict[str, str]] = None
    ) -> None:
        """Take on a job another process submitted, from its record (#183).

        The result is then verified with the recorded key exactly as one
        submitted here is (:meth:`wait_for_result`).
        """
        self._jobs[job_id] = {"hmac_key": hmac_key, "staged": staged}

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
            # as truncated is what makes _wait_for_result read the logs again.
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
            # bandit B301: bytes whose HMAC verified just above.
            return dill.loads(_opened(hmac_key, verified))  # nosec B301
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
        bound = 4 * (limit // 3 + 1) * 4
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

    def wait_for_result(self, job_id: str) -> Any:
        """Block until the job finishes, then return its result.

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
        hmac_key = tracked["hmac_key"]

        try:
            return self._wait_for_result(job_id, hmac_key)
        finally:
            # The job has finished one way or another; nothing will read the
            # staged payload again.
            self._unstage_payload(tracked.get("staged"))

    def _read_blocks(self, job_id: str, logs: List[str], hmac_key: str):
        """``(result, exception to raise, failure worth a re-read)`` of a log.

        Both kinds of block are looked at before any failure counts: log
        lines are not authenticated, so a decoy RESULT block that is
        oversized, garbled or unsigned must not hide the genuine ERROR block
        of a function that raised, nor a decoy ERROR block the genuine
        result. ``result`` is ``_MISSING`` unless a RESULT block verified.
        The exception is the remote one when the container shipped it (the
        real object, raised as is), else a :class:`RemoteExecutionError`.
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
        original = error.get("exception") if isinstance(error, dict) else None
        if isinstance(original, BaseException):
            return _MISSING, original, None
        return (
            _MISSING,
            RemoteExecutionError(
                f"HuggingFace Job {job_id} raised {error['error']}\n"
                f"Remote traceback:\n{error['traceback']}"
            ),
            None,
        )

    def _wait_for_result(self, job_id: str, hmac_key: str) -> Any:
        info = self.api.wait_for_job(job_id, namespace=self._namespace())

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

        tail = "\n".join(tail_lines) if tail_lines else "<no logs returned>"
        stage = str(getattr(info.status, "stage", "") or "unknown")
        reason = getattr(info.status, "message", None) or "no reason given"
        raise RuntimeError(
            f"HuggingFace Job {job_id} produced no clustrix result marker. "
            f"HuggingFace says it ended as {stage}: {reason}. If it ran out of "
            "time, raise hf_job_timeout, or @cluster(hf_timeout=...); if out of "
            f"memory, use a larger hf_flavor. Last log lines:\n{tail}"
        )

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a running job. Returns True if the API accepted the request.

        A False here means the job may still be running and still billing, so
        callers must not treat it as "cancelled" -- see executor_core.

        A job whose cancellation failed is still tracked: it may still be
        running, so its result key and staged payload are kept for a retry or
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
            self._unstage_payload(tracked.get("staged"))
        return True
