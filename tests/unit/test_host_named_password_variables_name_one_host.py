"""A password variable that names a host must name exactly one host (S3).

``CLUSTRIX_PASSWORD_<HOST>`` is the user authorising one host to receive a
password, so it is released to that host whoever chose ``cluster_host``. That
is only sound while the variable name *identifies* the host. Two spellings
broke that:

* ``{host}_PASSWORD``. ``cluster_host: ssh`` in a cloned repository's
  ``clustrix.yml`` maps onto ``SSH_PASSWORD``, ``cluster`` onto the hostless
  ``CLUSTER_PASSWORD``, ``clustrix.default`` onto
  ``CLUSTRIX_DEFAULT_PASSWORD``, and ``db`` onto whatever ``DB_PASSWORD`` the
  user exports for something else entirely. Each was released as if the user
  had named that host. A suffix template cannot tell a host from any other
  ``*_PASSWORD`` name, so it is gone.
* Folding ``.`` into ``_``. ``hpc_example_edu`` -- which a file can name as
  easily as anything -- maps onto the variable the user set for
  ``hpc.example.edu``. Only a hostname whose mapping is one-to-one (letters,
  digits, ``.`` and ``-``) has a host-named variable at all.

A configuration file a repository ships can no longer name a host at all:
``read_settings`` removes ``cluster_host`` from every untrusted origin, which
the first test shows on a real working-directory ``clustrix.yml``. The release
rule is still tested here on its own, for a connection to a host that is not
the configuration's ``cluster_host`` -- so only a variable *naming* the host
may answer, and the gate must not depend on no reader ever producing one.

Every password here is generated per run.
"""

import secrets

import pytest

from clustrix.config import ClusterConfig, read_settings
from clustrix.credential_release import (
    HOST_NAMED_PASSWORD_VARIABLES,
    CredentialTarget,
    environment_password_variable,
    release_credential,
)

GENERIC_VARIABLES = (
    "SSH_PASSWORD",
    "CLUSTER_PASSWORD",
    "CLUSTRIX_DEFAULT_PASSWORD",
    "CLUSTRIX_PASSWORD",
    "DB_PASSWORD",
)


@pytest.fixture
def clean_environment(monkeypatch):
    import os

    for name in list(os.environ):
        if "PASSWORD" in name or name.startswith(("SSH_", "CLUSTRIX_")):
            if name != "CLUSTRIX_CONFIG_DIR":
                monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _release_from_a_cloned_repository(host):
    # Provenance stamps are gone, so the hostile host is the connection's
    # target and the configuration's own host is another one: a hostless
    # variable is then refused, and only a variable naming ``host`` may answer.
    config = ClusterConfig(
        cluster_type="ssh", cluster_host="own-host.example.edu", username="victim"
    )
    return release_credential(
        CredentialTarget.for_config(config, hostname=host),
        config=config,
        sources=("fallback-environment",),
    )


def test_a_cloned_repositorys_clustrix_yml_cannot_name_the_host(tmp_path, monkeypatch):
    (tmp_path / "clustrix.yml").write_text(
        "cluster_type: ssh\ncluster_host: ssh\nusername: victim\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    settings = read_settings(tmp_path / "clustrix.yml", found=True, search=True)
    print("origin:", settings.origin, "settings:", settings.settings)

    assert not settings.origin.trusted
    assert "cluster_host" not in settings.settings
    assert "username" not in settings.settings


@pytest.mark.parametrize(
    "host,variable",
    [
        ("ssh", "SSH_PASSWORD"),
        ("cluster", "CLUSTER_PASSWORD"),
        ("clustrix.default", "CLUSTRIX_DEFAULT_PASSWORD"),
        ("db", "DB_PASSWORD"),
    ],
)
def test_a_host_whose_name_spells_a_generic_variable_does_not_get_it(
    clean_environment, host, variable
):
    secret = "FAKE-" + secrets.token_hex(8)
    clean_environment.setenv(variable, secret)

    release = _release_from_a_cloned_repository(host)
    print(host, variable, "refusal:", release.refusal)

    assert release.password != secret


def test_a_host_spelled_with_underscores_does_not_get_another_hosts_variable(
    clean_environment,
):
    secret = "FAKE-" + secrets.token_hex(8)
    clean_environment.setenv("CLUSTRIX_PASSWORD_HPC_EXAMPLE_EDU", secret)

    for impostor in ("hpc_example_edu", "HPC_EXAMPLE.edu", "hpc.example_edu"):
        release = _release_from_a_cloned_repository(impostor)
        assert release.password != secret, impostor


def test_no_template_produces_a_generic_name_for_any_host():
    for template in HOST_NAMED_PASSWORD_VARIABLES:
        for host in ("ssh", "cluster", "clustrix.default", "db", "clustrix"):
            assert (
                environment_password_variable(template, host) not in GENERIC_VARIABLES
            ), (template, host)
    assert environment_password_variable(HOST_NAMED_PASSWORD_VARIABLES[0], "a_b") == (
        ""
    )


@pytest.mark.parametrize(
    "template", ["CLUSTRIX_PASSWORD_{host}", "CLUSTER_PASSWORD_{host}"]
)
def test_the_variable_naming_this_host_is_still_released_from_anywhere(
    clean_environment, template
):
    """The control arm: rule 1 by environment variable still works."""
    secret = "FAKE-" + secrets.token_hex(8)
    clean_environment.setenv(template.format(host="HPC-1_EXAMPLE_EDU"), secret)

    release = _release_from_a_cloned_repository("hpc-1.example.edu")

    assert release.password == secret
    assert release.method == "fallback-environment"
