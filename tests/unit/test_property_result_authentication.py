"""Property tests: nothing a job hands back is unpickled unless it verifies (#126 §1).

``tests/unit/test_result_authentication.py`` pins the cases someone thought
of. These generate the rest: arbitrary payloads and keys, and every way of
getting a tag wrong -- truncated, extended, one character changed, the right
tag for different bytes, the right tag under another key, arbitrary text
(non-ASCII included) -- and the same for the payload under a genuine tag.

Each property is checked where clustrix actually reads a result:

* ``verify_signed_payload``, the one check every SSH/SLURM read goes through;
* ``SchedulerStatusManager.extract_original_exception``, which reads
  ``error.pkl`` and its tag over a real SSH connection to the in-process
  server (``tests/ssh_server.py``) and loads it if it verifies;
* ``ClusterExecutor._verify_result_signature``, which reads ``result.pkl``'s
  tag over the same real connection;
* ``HFJobsManager._decode_between``, which verifies and loads a HuggingFace
  Job's result from its log lines.

"Before any unpickle" is observed, not assumed: every payload that is refused
is a pickle whose loading would create a marker directory, and the property
asserts the directory never appears.
"""

import hashlib
import hmac
import os
import shutil
import stat
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import dill
import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from clustrix.config import ClusterConfig
from clustrix.executor_core import ClusterExecutor
from clustrix.executor_scheduler_status import SchedulerStatusManager
from clustrix.hf_jobs import RESULT_BEGIN, RESULT_END, HFJobsManager, _cipher
from clustrix.utils import (
    JOB_RESULT_KEY_NAME,
    PayloadAuthenticationError,
    verify_signed_payload,
)

from tests.ssh_server import LocalSSHServer

#: Spelled as a visible stand-in for scripts/check_for_secrets.py.
PASSWORD = "test-property-authentication"

HEX = "0123456789abcdef"

keys = st.text(alphabet=HEX, min_size=1, max_size=64)
payloads = st.binary(min_size=0, max_size=512)


def _sign(payload: bytes, key: str) -> str:
    return hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()


class _Marker:
    """Unpickling this creates ``path``: proof that a load happened."""

    def __init__(self, path: str):
        self.path = path

    def __reduce__(self):
        return (os.makedirs, (self.path,))


@st.composite
def wrong_tags(draw, genuine: str, payload: bytes, key: str):
    """A tag that is not ``genuine`` once surrounding whitespace is stripped."""
    kind = draw(
        st.sampled_from(
            [
                "truncated",
                "extended",
                "one character changed",
                "upper case",
                "tag of other bytes",
                "tag under another key",
                "arbitrary text",
                "empty",
            ]
        )
    )
    if kind == "truncated":
        tag = genuine[: draw(st.integers(0, len(genuine) - 1))]
    elif kind == "extended":
        tag = genuine + draw(
            st.text(min_size=1, max_size=8).filter(lambda s: s.strip() == s and s)
        )
    elif kind == "one character changed":
        at = draw(st.integers(0, len(genuine) - 1))
        other = draw(
            st.characters(codec="utf-8").filter(
                lambda c: c != genuine[at] and not c.isspace()
            )
        )
        tag = genuine[:at] + other + genuine[at + 1 :]
    elif kind == "upper case":
        tag = genuine.upper()
    elif kind == "tag of other bytes":
        other = draw(st.binary(max_size=64).filter(lambda b: b != payload))
        tag = _sign(other, key)
    elif kind == "tag under another key":
        tag = _sign(payload, draw(keys.filter(lambda k: k != key)))
    elif kind == "arbitrary text":
        tag = draw(st.text(max_size=80))
    else:
        tag = ""
    assume(tag.strip() != genuine)
    return kind, tag


@st.composite
def tampered_payloads(draw, payload: bytes):
    """Bytes that differ from ``payload``."""
    kind = draw(st.sampled_from(["bit flipped", "truncated", "extended", "other"]))
    if kind == "bit flipped" and payload:
        at = draw(st.integers(0, len(payload) - 1))
        bit = 1 << draw(st.integers(0, 7))
        return payload[:at] + bytes([payload[at] ^ bit]) + payload[at + 1 :]
    if kind == "truncated" and payload:
        return payload[: draw(st.integers(0, len(payload) - 1))]
    if kind == "extended":
        return payload + draw(st.binary(min_size=1, max_size=32))
    return draw(st.binary(max_size=64).filter(lambda b: b != payload))


# -- verify_signed_payload ---------------------------------------------------


@given(payload=payloads, key=keys, padding=st.sampled_from(["", "\n", " \n", "\t"]))
def test_the_genuine_tag_is_accepted_with_or_without_a_trailing_newline(
    payload, key, padding
):
    """``cat`` of the tag file may carry a newline; the check strips it."""
    verify_signed_payload(payload, _sign(payload, key) + padding, key, "job")


@given(data=st.data(), payload=payloads, key=keys)
def test_every_wrong_tag_is_refused_with_the_authentication_error(data, payload, key):
    """Refused, and refused as a ``PayloadAuthenticationError``.

    The type matters: callers let exactly that exception out to the user
    rather than falling back to the text logs, so a tag that made the check
    raise something else (a ``TypeError`` from ``hmac.compare_digest`` on
    non-ASCII text, say) would be reported as a different failure.
    """
    kind, tag = data.draw(wrong_tags(_sign(payload, key), payload, key))
    print(f"kind={kind!r} tag={tag!r}")

    with pytest.raises(PayloadAuthenticationError):
        verify_signed_payload(payload, tag, key, "job")


@given(data=st.data(), payload=payloads, key=keys)
def test_every_tampered_payload_is_refused_under_the_genuine_tag(data, payload, key):
    tampered = data.draw(tampered_payloads(payload))

    with pytest.raises(PayloadAuthenticationError):
        verify_signed_payload(tampered, _sign(payload, key), key, "job")


@given(payload=payloads, tag=st.one_of(st.none(), st.text(max_size=80)))
def test_without_a_key_nothing_is_accepted(payload, tag):
    for key in (None, ""):
        with pytest.raises(PayloadAuthenticationError):
            verify_signed_payload(payload, tag, key, "job")


# -- over real SSH: error.pkl and result.pkl as the client reads them -------


@pytest.fixture(scope="module")
def ssh(tmp_path_factory):
    """A real SSH server, and a real connection to it, for the module.

    The connection is made here, at module scope, which is *before* the
    function-scoped ``isolate_home`` in tests/conftest.py gives the test an
    empty ``$HOME``. ``auto_add`` appends the server's per-run key to
    ``~/.ssh/known_hosts``, so without a home of its own this fixture wrote
    a ``[127.0.0.1]:<port>`` line into the developer's real file on every
    run. It sets one up itself, for as long as the connection lives.
    """
    if sys.platform == "win32":
        pytest.skip("the in-process SSH server's exec channel runs a POSIX shell")
    home = tmp_path_factory.mktemp("home")
    (home / ".ssh").mkdir(mode=0o700)
    root = tmp_path_factory.mktemp("served")
    with (
        pytest.MonkeyPatch.context() as env,
        LocalSSHServer(root=str(root), password=PASSWORD) as server,
    ):
        env.setenv("HOME", str(home))
        env.setenv("USERPROFILE", str(home))
        config = ClusterConfig(
            cluster_type="ssh",
            cluster_host=server.host,
            cluster_port=server.port,
            username="tester",
            password=PASSWORD,
            ssh_host_key_policy="auto_add",
            remote_work_dir=str(root),
        )
        executor = ClusterExecutor(config)
        executor.connect()
        # Where auto_add put the key: here, and so not in anyone's real file.
        assert (
            (home / ".ssh" / "known_hosts")
            .read_text()
            .startswith(f"[{server.host}]:{server.port} ")
        )
        try:
            yield config, executor, root
        finally:
            executor.disconnect()


def _job_directory(root: Path) -> Path:
    directory = root / f"job_{uuid.uuid4().hex}"
    directory.mkdir()
    return directory


@settings(suppress_health_check=[HealthCheck.too_slow], max_examples=25)
@given(data=st.data(), key=keys)
def test_a_forged_error_report_is_refused_over_ssh_and_never_loaded(data, key, ssh):
    """The whole client path for ``error.pkl``: SFTP read, ``cat`` of the tag
    over an exec channel, verification, and -- only if it verifies -- dill."""
    config, executor, root = ssh
    directory = _job_directory(root)
    marker = directory / "unpickled"
    payload = dill.dumps(_Marker(str(marker)), protocol=4)
    genuine = _sign(payload, key)
    tamper_payload = data.draw(st.booleans())
    if tamper_payload:
        written = data.draw(tampered_payloads(payload))
        tag = genuine
    else:
        written = payload
        _, tag = data.draw(wrong_tags(genuine, payload, key))
    (directory / "error.pkl").write_bytes(written)
    (directory / "error.pkl.hmac").write_text(tag, encoding="utf-8")
    jobs = {"job": {"remote_dir": str(directory), "result_key": key}}

    try:
        with pytest.raises(PayloadAuthenticationError):
            SchedulerStatusManager(
                config, executor.connection_manager
            ).extract_original_exception("job", jobs)
        assert not marker.exists(), "the forged error.pkl was unpickled"
    finally:
        shutil.rmtree(directory)


@settings(suppress_health_check=[HealthCheck.too_slow], max_examples=25)
@given(data=st.data(), key=keys)
def test_a_forged_result_tag_is_refused_over_ssh(data, key, ssh):
    """``result.pkl``'s tag, read the way ``_wait_for_scheduler_result`` does."""
    config, executor, root = ssh
    directory = _job_directory(root)
    payload = data.draw(payloads)
    _, tag = data.draw(wrong_tags(_sign(payload, key), payload, key))
    (directory / "result.pkl.hmac").write_text(tag, encoding="utf-8")
    executor.scheduler_manager.active_jobs["job"] = {
        "remote_dir": str(directory),
        "result_key": key,
    }

    try:
        with pytest.raises(PayloadAuthenticationError):
            executor._verify_result_signature("job", str(directory), payload)
    finally:
        executor.scheduler_manager.active_jobs.clear()
        shutil.rmtree(directory)


def test_the_genuine_error_report_is_loaded_over_ssh(ssh, tmp_path):
    """The positive control for the two properties above: the same path,
    given a correctly signed report, does load it."""
    config, executor, root = ssh
    directory = _job_directory(root)
    key = "ab" * 32
    raised = ValueError("raised remotely")
    payload = dill.dumps({"exception": raised, "error": "x", "traceback": ""})
    (directory / "error.pkl").write_bytes(payload)
    (directory / "error.pkl.hmac").write_text(_sign(payload, key) + "\n")
    jobs = {"job": {"remote_dir": str(directory), "result_key": key}}

    got = SchedulerStatusManager(
        config, executor.connection_manager
    ).extract_original_exception("job", jobs)

    assert isinstance(got, ValueError) and str(got) == "raised remotely"


# -- HuggingFace: verified and loaded from log lines ------------------------


def _encrypted(payload: bytes, key: str) -> bytes:
    """As the job encrypts it, with a fixed nonce so examples reproduce."""
    nonce = bytes(12)
    return nonce + _cipher(key).encrypt(nonce, payload, None)


def _block(payload: bytes, tag: str, width: int = 76):
    import base64

    encoded = base64.b64encode(payload).decode()
    return [
        RESULT_BEGIN,
        tag,
        *(encoded[i : i + width] for i in range(0, len(encoded), width)),
        RESULT_END,
    ]


@pytest.fixture(scope="module")
def hf_marker(tmp_path_factory):
    """One path for every example: its length is part of the payload, and a
    payload whose length changed between examples made the strategy flaky."""
    return tmp_path_factory.mktemp("hf") / "unpickled"


@given(data=st.data(), key=keys)
def test_a_forged_huggingface_block_is_never_loaded(data, key, hf_marker):
    marker = hf_marker
    payload = _encrypted(dill.dumps(_Marker(str(marker)), protocol=4), key)
    genuine = _sign(payload, key)
    if data.draw(st.booleans()):
        lines = _block(data.draw(tampered_payloads(payload)), genuine)
    else:
        _, tag = data.draw(wrong_tags(genuine, payload, key))
        # A tag line is one line of the log; the decoder strips each line.
        assume("\n" not in tag and "\r" not in tag and tag.strip())
        lines = _block(payload, tag)
    manager = HFJobsManager(ClusterConfig(max_result_bytes=1_000_000))

    with pytest.raises(RuntimeError):
        manager._decode_between(lines, RESULT_BEGIN, RESULT_END, key)
    assert not marker.exists(), "a forged HuggingFace result was unpickled"


@given(payload=payloads, key=keys)
def test_the_genuine_huggingface_block_round_trips(payload, key):
    value = _encrypted(dill.dumps(payload), key)
    manager = HFJobsManager(ClusterConfig(max_result_bytes=1_000_000))

    got = manager._decode_between(
        _block(value, _sign(value, key)), RESULT_BEGIN, RESULT_END, key
    )

    assert got == payload


# -- replay, concurrency and umask: the job directory and its key (#126 §5) --


def _prepared_job(executor, root):
    """A job directory and key made exactly as a submission makes them."""
    directory, key = executor.scheduler_manager._prepare_job_dir(str(root))
    return Path(directory), key


def test_an_earlier_jobs_signed_result_is_refused_in_a_later_job(ssh):
    """Replay: copy a genuinely signed ``result.pkl`` (and its tag) from one
    job into the directory of the next. Each job is given a fresh key at
    submission, so the copy is refused -- and the same bytes still verify in
    the job that made them, so the refusal is the key's doing."""
    config, executor, root = ssh
    earlier, earlier_key = _prepared_job(executor, root)
    later, later_key = _prepared_job(executor, root)
    payload = dill.dumps({"result": "from the earlier job"})
    tag = _sign(payload, earlier_key) + "\n"
    for directory in (earlier, later):
        (directory / "result.pkl").write_bytes(payload)
        (directory / "result.pkl.hmac").write_text(tag)
    executor.scheduler_manager.active_jobs.update(
        {
            "earlier": {"remote_dir": str(earlier), "result_key": earlier_key},
            "later": {"remote_dir": str(later), "result_key": later_key},
        }
    )

    try:
        assert earlier_key != later_key
        executor._verify_result_signature("earlier", str(earlier), payload)
        with pytest.raises(PayloadAuthenticationError):
            executor._verify_result_signature("later", str(later), payload)
    finally:
        executor.scheduler_manager.active_jobs.clear()
        shutil.rmtree(earlier)
        shutil.rmtree(later)


def test_concurrent_submissions_get_their_own_private_directory_and_key(ssh):
    """Sixteen submissions at once over one connection, under umask 000 in
    the process that serves SFTP and runs ``mkdir``: every one gets its own
    directory at 0700 and its own 64-hex-digit key, in a file at 0600 that
    holds exactly that key."""
    config, executor, root = ssh
    previous = os.umask(0)
    try:
        with ThreadPoolExecutor(16) as pool:
            jobs = list(pool.map(lambda _: _prepared_job(executor, root), range(16)))
    finally:
        os.umask(previous)

    try:
        assert len({directory for directory, _ in jobs}) == 16
        assert len({key for _, key in jobs}) == 16
        for directory, key in jobs:
            key_file = directory / JOB_RESULT_KEY_NAME
            print(directory.name, oct(stat.S_IMODE(directory.stat().st_mode)))
            assert len(key) == 64 and set(key) <= set(HEX)
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
            assert key_file.read_text() == key
    finally:
        for directory, _ in jobs:
            shutil.rmtree(directory)
