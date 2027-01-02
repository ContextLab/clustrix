"""Skip conditions shared by tests, defined once."""

import os

import pytest

from clustrix import job_records

#: For tests whose point is that clustrix handles a file it is *denied*.
#: The superuser is denied nothing -- a ``chmod 000`` file reads normally --
#: so under root (most containers, some CI images) there is no refusal to
#: handle and the test would fail for a reason unrelated to the code.
needs_permission_denial = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="running as root: a 0o000 file is still readable, so nothing is denied",
)

# POSIX permission bits express "only the owner may read this file". Windows
# has no such bit: readability is governed by NTFS ACLs, ``os.fchmod`` does not
# exist there before Python 3.13, and ``os.chmod`` only toggles the read-only
# attribute. So on Windows there is no mode for these tests to assert, because
# clustrix genuinely does not (and with only stdlib cannot) restrict who may
# read a saved config file. That gap is documented for users in
# docs/source/limitations.rst -- it is a real Windows caveat, not a test
# inconvenience. (Job records, which it could not protect, are not kept on
# Windows at all: job_records.records_refused_on.)
_POSIX_MODE_REASON = (
    "File permission bits are a POSIX property; on Windows readability is "
    "governed by NTFS ACLs and chmod only toggles the read-only attribute, so "
    "'owner-only readable' is not a property that exists to be asserted. See "
    "docs/source/limitations.rst."
)

requires_posix_modes = pytest.mark.skipif(os.name == "nt", reason=_POSIX_MODE_REASON)

#: For a test of what a job record does: none is kept on Windows, where
#: test_on_windows_no_record_is_written_or_read (tests/unit/test_job_records.py)
#: says what happens instead.
requires_job_records = pytest.mark.skipif(
    bool(job_records.records_refused_on(os.name)),
    reason=job_records.NO_RECORDS_ON_WINDOWS,
)
