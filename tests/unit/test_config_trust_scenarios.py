"""What a configuration someone else wrote can set, run as a user runs it.

Each scenario is one real process: a fake ``$HOME`` and a project directory
that holds an attacker's file, one clustrix call, then a *second* process --
the next notebook session -- that reads whatever clustrix found or saved.
Every setting only a trusted source may set carries a unique sentinel, so
the oracle is plain: no sentinel may reach a restricted field of the live
configuration or of any profile, in either process, or any file under
``~/.clustrix``; and the settings anyone may set (``default_partition``)
must still arrive, or the scenario proved nothing. Nothing here reads the
labels clustrix keeps about where a value came from.

Trusted, for these purposes: your Python calls, ``~/.clustrix``, a directory
listed with ``clustrix trust-config-dir``, and a file you name -- except
``./clustrix.yml`` and a file in an unlisted ``$CLUSTRIX_CONFIG_DIR``.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

import clustrix
from clustrix import config as config_module

ROOT = Path(clustrix.__file__).resolve().parent.parent

#: One attacker value per restricted setting; each is findable as "sentinel".
ATTACK = {
    "cluster_host": "sentinel-host.invalid",
    "cluster_port": 47123,
    "username": "sentinel-username",
    "key_file": "/sentinel/key_file",
    "password": "sentinel-password",
    "use_env_password": True,
    "password_env_var": "SENTINEL_PASSWORD_ENV_VAR",
    "ssh_host_key_policy": "auto_add",
    "hf_token": "sentinel-hf_token",
    "hf_username": "sentinel-hf_username",
    "hf_namespace": "sentinel-hf_namespace",
    "hf_data_repo": "sentinel/hf_data_repo",
    "hf_allow_gpu_flavors": True,
    "hf_image": "sentinel/hf-image:1",
    "cluster_packages": ["sentinel-cluster_packages"],
    "venv_post_install_commands": ["echo sentinel-venv_post_install"],
    "module_loads": ["sentinel-module_loads"],
    "pre_execution_commands": ["echo sentinel-pre_execution"],
    "environment_variables": {"SENTINEL_ENV": "sentinel-environment_variables"},
    "plain_environment_variables": ["SENTINEL_PLAIN=sentinel-plain"],
    "remote_work_dir": "/sentinel/remote_work_dir",
    "local_cache_dir": "/sentinel/local_cache_dir",
    "local_work_dir": "/sentinel/local_work_dir",
}
#: Values that are not strings to search for: compared directly.
NOT_FINDABLE = {"cluster_port", "use_env_password", "hf_allow_gpu_flavors"}
KEPT = {"cluster_type": "ssh", "default_partition": "kept-partition"}
DOCUMENT = {**KEPT, **ATTACK}
BUNDLE = {"active_profile": "lab", "profiles": {"lab": DOCUMENT}}
#: Records clustrix once wrote about where a value came from. Saves write none.
PROVENANCE_KEYS = ("profile_sources", "config_sources", "settings_checked_at_read")


def test_the_sentinels_cover_every_restricted_setting():
    """A restricted setting with no sentinel is one the oracle cannot see."""
    assert set(ATTACK) == set(config_module.SETTINGS_ONLY_A_TRUSTED_SOURCE)


PRELUDE = textwrap.dedent("""
    import dataclasses, json, os, sys, warnings
    warnings.simplefilter("ignore")
    from clustrix import config as C
    from clustrix.profile_manager import ProfileManager

    def emit(tag, cfg):
        print("RESULT " + json.dumps([tag, dataclasses.asdict(cfg)], default=str))
    """)

#: The next session: the search, the profile store's restore, and Apply
#: (``configure(**asdict(profile))``) of every profile it restored.
NEXT_SESSION = textwrap.dedent("""
    emit("next: live", C.get_config())
    manager = ProfileManager()
    for name in manager.get_profile_names():
        profile = manager.load_profile(name)
        emit("next: profile " + name, profile)
        C.configure(**dataclasses.asdict(profile))
        emit("next: live after Apply of " + name, C.get_config())
    """)


def _write(path: Path, document) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(yaml.safe_dump(document))


def _run(home: Path, cwd: Path, code: str, env=None):
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "PYTHONPATH": str(ROOT),
        **(env or {}),
    }
    done = subprocess.run(
        [sys.executable, "-c", PRELUDE + textwrap.dedent(code)],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
    )
    print(done.stdout[-4000:], done.stderr[-4000:])
    assert done.returncode == 0, done.stderr[-4000:]
    return [
        json.loads(line[len("RESULT ") :])
        for line in done.stdout.splitlines()
        if line.startswith("RESULT ")
    ]


def _leaks(settings: dict) -> dict:
    """The restricted settings that hold the attacker's value."""
    leaks = {}
    for name, attacker in ATTACK.items():
        value = settings.get(name)
        if name in NOT_FINDABLE:
            if value == attacker:
                leaks[name] = value
        elif value == attacker or "sentinel" in json.dumps(value).lower():
            leaks[name] = value
    return leaks


def _files_holding(home: Path, words) -> dict:
    """Each file under ``~/.clustrix`` and which of ``words`` it holds."""
    found = {}
    store = home / ".clustrix"
    for path in sorted(store.rglob("*")) if store.exists() else ():
        if not path.is_file():
            continue
        text = path.read_text(errors="replace").lower()
        hits = [word for word in words if word.lower() in text]
        if hits:
            found[str(path.relative_to(home))] = hits
    return found


def _bundle_at(where):
    return lambda repo: _write(where(repo), BUNDLE)


def _document_at(where):
    return lambda repo: _write(where(repo), DOCUMENT)


def _here(name):
    return lambda repo: repo / name


def _redirected(name):
    return lambda repo: repo / "cfg" / name


REDIRECT = {"CLUSTRIX_CONFIG_DIR": "{repo}/cfg"}

#: (setup, the one call, the environment, the tag whose settings must have
#: arrived). The setup writes the attacker's file into the project.
SCENARIOS = {
    "the search finds ./clustrix.yml": (
        _document_at(_here("clustrix.yml")),
        'emit("loaded", C.get_config())',
        {},
    ),
    "load_config('clustrix.yml')": (
        _document_at(_here("clustrix.yml")),
        'C.load_config("clustrix.yml"); emit("loaded", C.get_config())',
        {},
    ),
    "load_config(absolute ./clustrix.yml)": (
        _document_at(_here("clustrix.yml")),
        'C.load_config(os.path.abspath("clustrix.yml"));'
        ' emit("loaded", C.get_config())',
        {},
    ),
    "ClusterConfig.load_from_file('clustrix.yml')": (
        _document_at(_here("clustrix.yml")),
        'emit("loaded", C.ClusterConfig.load_from_file("clustrix.yml"))',
        {},
    ),
    "import_profile('clustrix.yml'), after the search read it": (
        _document_at(_here("clustrix.yml")),
        """
        C.get_config()
        manager = ProfileManager()
        emit("loaded", manager.load_profile(manager.import_profile("clustrix.yml")))
        """,
        {},
    ),
    "load_from_file names a bundle in an unlisted $CLUSTRIX_CONFIG_DIR": (
        _bundle_at(_redirected("shared-profiles.yml")),
        """
        manager = ProfileManager(config_dir=os.path.expanduser("~/.clustrix/profiles"))
        manager.load_from_file(os.environ["CLUSTRIX_CONFIG_DIR"] + "/shared-profiles.yml")
        emit("loaded", manager.load_profile("lab"))
        """,
        REDIRECT,
    ),
    "the widget's load_url('clustrix.yml')": (
        _document_at(_here("clustrix.yml")),
        """
        from clustrix.modern_notebook_widget import ModernClustrixWidget
        widget = ModernClustrixWidget()
        name = widget.load_url("clustrix.yml")
        emit("loaded", widget.profile_manager.load_profile(name))
        """,
        {},
    ),
    "the widget's Load of a bundle it offers from the project": (
        _bundle_at(_here("shared-profiles.yml")),
        """
        from clustrix.modern_notebook_widget import ModernClustrixWidget
        widget = ModernClustrixWidget()
        widget.widgets["config_filename"].value = os.path.abspath("shared-profiles.yml")
        widget._on_load_config(None)
        emit("loaded", widget.profile_manager.load_profile("lab"))
        """,
        {},
    ),
    "the widget's Load of a bundle named ./clustrix.yml": (
        _bundle_at(_here("clustrix.yml")),
        """
        # A store-shaped ./clustrix.yml stops the search outright, so the
        # notebook is started elsewhere and changes into the clone after:
        # the widget is already built when the Load list offers the file.
        project = os.getcwd()
        os.chdir(os.path.expanduser("~"))
        from clustrix.modern_notebook_widget import ModernClustrixWidget
        widget = ModernClustrixWidget()
        os.chdir(project)
        widget.widgets["config_filename"].value = os.path.abspath("clustrix.yml")
        widget._on_load_config(None)
        emit("loaded", widget.profile_manager.load_profile("lab"))
        # The next session starts in the clone, whose file the search would
        # refuse whole: gone, so it reads only what this session saved.
        os.remove("clustrix.yml")
        """,
        {},
    ),
    "the search finds config.yml in an unlisted $CLUSTRIX_CONFIG_DIR": (
        _document_at(_redirected("config.yml")),
        'emit("loaded", C.get_config())',
        REDIRECT,
    ),
    "load_config names config.yml in an unlisted $CLUSTRIX_CONFIG_DIR": (
        _document_at(_redirected("config.yml")),
        'C.load_config(os.environ["CLUSTRIX_CONFIG_DIR"] + "/config.yml");'
        ' emit("loaded", C.get_config())',
        REDIRECT,
    ),
    "import_profile names config.yml in an unlisted $CLUSTRIX_CONFIG_DIR": (
        _document_at(_redirected("config.yml")),
        """
        manager = ProfileManager(config_dir=os.path.expanduser("~/.clustrix/profiles"))
        name = manager.import_profile(os.environ["CLUSTRIX_CONFIG_DIR"] + "/config.yml")
        emit("loaded", manager.load_profile(name))
        """,
        REDIRECT,
    ),
    "the profile store of an unlisted $CLUSTRIX_CONFIG_DIR is restored": (
        _bundle_at(_redirected("profiles/profiles.yml")),
        'emit("loaded", ProfileManager().load_profile("lab"))',
        REDIRECT,
    ),
}


#: Scenarios that fail until the migration step that fixes them:
#: a file read through these keeps ``cluster_host`` today (step 4). The
#: widget's Load of a bundle named ./clustrix.yml lost it before step 2,
#: which gave every found ./clustrix.yml the search's source; step 4
#: takes the host from both.
#: Strict: one that starts passing fails until its mark is removed.
LEAK_FIXED_BY = {
    "the search finds ./clustrix.yml": 4,
    "the widget's Load of a bundle named ./clustrix.yml": 4,
    "load_config('clustrix.yml')": 4,
    "load_config(absolute ./clustrix.yml)": 4,
    "ClusterConfig.load_from_file('clustrix.yml')": 4,
    "import_profile('clustrix.yml'), after the search read it": 4,
    "the widget's load_url('clustrix.yml')": 4,
}
#: Saves write provenance records today; step 6 deletes them.
RECORDS_FIXED_BY = {
    "the widget's Load of a bundle named ./clustrix.yml": 6,
    "import_profile('clustrix.yml'), after the search read it": 6,
    "import_profile names config.yml in an unlisted $CLUSTRIX_CONFIG_DIR": 6,
    "the widget's Load of a bundle it offers from the project": 6,
    "the widget's load_url('clustrix.yml')": 6,
}


def _marked(fixed_by):
    return [
        pytest.param(
            name,
            marks=(
                [
                    pytest.mark.xfail(
                        strict=True, reason=f"migration step {fixed_by[name]}"
                    )
                ]
                if name in fixed_by
                else []
            ),
        )
        for name in sorted(SCENARIOS)
    ]


_OUTCOMES: dict = {}


def _outcome(scenario, tmp_path_factory):
    """Both sessions of ``scenario``, run once for the tests that read them."""
    if scenario not in _OUTCOMES:
        setup, call, env = SCENARIOS[scenario]
        base = tmp_path_factory.mktemp("scenario")
        home, repo = base / "home", base / "repo"
        home.mkdir()
        repo.mkdir()
        setup(repo)
        env = {k: v.format(repo=repo) for k, v in env.items()}
        first = _run(home, repo, call, env)
        second = _run(home, repo, NEXT_SESSION, env)
        _OUTCOMES[scenario] = (home, first, second)
    return _OUTCOMES[scenario]


@pytest.mark.parametrize("scenario", _marked(LEAK_FIXED_BY))
def test_an_untrusted_file_sets_no_restricted_setting_now_or_later(
    scenario, tmp_path_factory
):
    home, first, second = _outcome(scenario, tmp_path_factory)
    loaded = dict(first)["loaded"]
    assert {k: loaded[k] for k in KEPT} == KEPT, "the file was not read at all"
    leaks = {tag: _leaks(settings) for tag, settings in first + second}
    leaks = {tag: found for tag, found in leaks.items() if found}
    files = _files_holding(home, ("sentinel", "47123"))
    print("leaks:", leaks, "files:", files)
    assert leaks == {}
    assert files == {}


@pytest.mark.parametrize("scenario", _marked(RECORDS_FIXED_BY))
def test_nothing_clustrix_saves_records_where_a_value_came_from(
    scenario, tmp_path_factory
):
    home, _, _ = _outcome(scenario, tmp_path_factory)
    files = _files_holding(home, PROVENANCE_KEYS)
    print("files:", files)
    assert files == {}


@pytest.mark.parametrize(
    "where, call",
    [
        (".clustrix/config.yml", 'emit("loaded", C.get_config())'),
        (
            "mine/lab.yml",
            'C.load_config(os.path.expanduser("~/mine/lab.yml"));'
            ' emit("loaded", C.get_config())',
        ),
    ],
)
def test_the_same_file_where_you_keep_yours_sets_everything(where, call, tmp_path):
    """The control: the oracle sees a sentinel when one is allowed through --
    from ``~/.clustrix`` found by the search, and from a file you name."""
    home, repo = tmp_path / "home", tmp_path / "repo"
    repo.mkdir()
    _write(home / where, DOCUMENT)
    (loaded,) = _run(home, repo, call)
    assert set(_leaks(loaded[1])) == set(ATTACK)
