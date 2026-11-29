"""Options that look like they choose a backend say where the call really ran.

Reported by a simulated grad student: ``@cluster(cluster_type="slurm")`` ran
the function on the laptop with "unrecognised option(s) cluster_type; they
have no effect", which says neither what to do nor where it ran; and
``@cluster(hf_flavor="t4-small")`` on a non-HuggingFace backend was taken
without a word. Each call here really runs, on this machine.
"""

import logging

from clustrix import cluster, configure


def twice(x):
    return 2 * x


def _warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name == "clustrix.decorator"
    ]


def test_cluster_type_points_at_configure_and_names_where_it_ran(caplog):
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        assert cluster(cluster_type="slurm")(twice)(21) == 42

    said = _warnings(caplog)
    print("\n".join(said))
    assert (
        "@cluster(cluster_type='slurm') does not choose a backend: the backend "
        "is set with clustrix.configure(cluster_type=...); this call ran on "
        "this machine (cluster_type='local')." in said
    )


def test_hf_flavor_off_huggingface_is_reported_as_ignored(caplog):
    configure(cluster_type="local")
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        assert cluster(hf_flavor="t4-small")(twice)(21) == 42

    said = _warnings(caplog)
    print("\n".join(said))
    assert any(
        "@cluster(hf_flavor='t4-small') is ignored: it applies only to "
        "HuggingFace Jobs, and this call ran on this machine" in s
        for s in said
    ), said


def test_neither_is_said_without_the_option(caplog):
    with caplog.at_level(logging.WARNING, logger="clustrix.decorator"):
        assert cluster(cores=2)(twice)(21) == 42
    assert not [s for s in _warnings(caplog) if "this call ran on" in s]
