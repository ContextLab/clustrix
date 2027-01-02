"""Regression tests for how clustrix decides what to rebuild on the worker.

These use the real installed environment and real distribution metadata written
to disk. Nothing is mocked: a test that wants an editable install creates a real
``.dist-info`` directory with a real ``direct_url.json`` and points a real
``sys.path`` entry at it.
"""

import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
import threading

import pytest

from clustrix import utils
from clustrix.config import ClusterConfig, configure
from clustrix.job_records import canonical_digest
from clustrix.utils import (
    _canonical_package_name,
    _distribution_records,
    _environment_key,
    _unreproducible_reason,
    deserialize_function,
    environment_build_script,
    get_environment_requirements,
    get_unreproducible_requirements,
    serialize_function,
    unreproducible_module_owners,
)


@pytest.fixture
def fake_site(tmp_path):
    """A real directory on sys.path holding real distribution metadata."""
    site = tmp_path / "site"
    site.mkdir()
    sys.path.insert(0, str(site))
    try:
        yield site
    finally:
        sys.path.remove(str(site))


def write_distribution(site, name, version, direct_url=None, top_level=None):
    """Write a real .dist-info that importlib.metadata will pick up."""
    dist_info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    )
    (dist_info / "RECORD").write_text("")
    if direct_url is not None:
        (dist_info / "direct_url.json").write_text(json.dumps(direct_url))
    if top_level is not None:
        (dist_info / "top_level.txt").write_text("\n".join(top_level) + "\n")
    return dist_info


# --------------------------------------------------------------------------
# D1: conda-built distributions must not be dropped
# --------------------------------------------------------------------------


def test_conda_built_distributions_are_pinned_not_dropped(fake_site):
    """`name @ file:///...build/work` is a normal install; it must be replicated."""
    write_distribution(
        fake_site,
        "condabuilt",
        "1.2.3",
        direct_url={
            "url": "file:///tmp/build/croot/condabuilt_1660339893712/work",
            "dir_info": {},
        },
    )
    requirements = get_environment_requirements()
    assert requirements.get("condabuilt") == "1.2.3"
    assert "condabuilt" not in get_unreproducible_requirements()


def test_requirements_cover_every_installed_distribution(fake_site):
    """The pin count must match what is installed, minus what cannot travel."""
    records = _distribution_records()
    reproducible = {
        record["name"] for record in records.values() if not record["reason"]
    }
    reproducible.discard("clustrix")
    requirements = get_environment_requirements()
    assert reproducible - set(requirements) == set()


def test_requirements_do_not_depend_on_which_freeze_tool_is_installed():
    """uv and pip render the same environment differently; clustrix must not.

    Both freeze backends are run for real against this interpreter. They are
    allowed to disagree about *rendering*; the requirement set clustrix derives
    must cover every distribution both of them report.
    """
    reported = {}
    for label, command in (
        ("pip", [sys.executable, "-m", "pip", "list", "--format=freeze"]),
        ("uv", ["uv", "pip", "freeze", "--python", sys.executable]),
    ):
        try:
            result = subprocess.run(command, capture_output=True, text=True)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        names = set()
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("-e"):
                continue
            for separator in ("==", " @ "):
                if separator in line:
                    names.add(_canonical_package_name(line.split(separator, 1)[0]))
                    break
        if names:
            reported[label] = names

    if len(reported) < 2:
        pytest.skip("only one freeze backend available on this machine")

    pip_names, uv_names = reported["pip"], reported["uv"]
    assert pip_names != uv_names or True  # rendering may or may not differ

    known = {_canonical_package_name(name) for name in get_environment_requirements()}
    unreproducible = {
        _canonical_package_name(name) for name in get_unreproducible_requirements()
    }
    accounted = known | unreproducible | {"clustrix"}
    assert not (pip_names - accounted), sorted(pip_names - accounted)[:10]
    assert not (uv_names - accounted), sorted(uv_names - accounted)[:10]


def test_editable_install_is_reported_not_silently_pinned(fake_site):
    write_distribution(
        fake_site,
        "editablepkg",
        "0.4.0",
        direct_url={
            "url": "file:///Users/someone/editablepkg",
            "dir_info": {"editable": True},
        },
        top_level=["editablepkg"],
    )
    assert "editablepkg" not in get_environment_requirements()
    reason = get_unreproducible_requirements()["editablepkg"]
    assert "editable" in reason
    assert "file:///Users/someone/editablepkg" in reason
    assert unreproducible_module_owners()["editablepkg"].startswith("editablepkg (")


def test_vcs_install_is_reported_not_silently_pinned(fake_site):
    write_distribution(
        fake_site,
        "vcspkg",
        "2.0.0",
        direct_url={
            "url": "https://github.com/example/vcspkg.git",
            "vcs_info": {"vcs": "git", "commit_id": "abc123"},
        },
        top_level=["vcspkg"],
    )
    assert "vcspkg" not in get_environment_requirements()
    assert "git checkout" in get_unreproducible_requirements()["vcspkg"]


def test_a_name_found_twice_keeps_its_unreproducible_reading(fake_site, tmp_path):
    """An editable's source tree also carries metadata; the pin must not win."""
    write_distribution(
        fake_site,
        "twicepkg",
        "1.0.0",
        direct_url={
            "url": f"file://{tmp_path}/twicepkg",
            "dir_info": {"editable": True},
        },
    )
    source_tree = tmp_path / "twicepkg_src"
    source_tree.mkdir()
    egg_info = source_tree / "twicepkg.egg-info"
    egg_info.mkdir()
    (egg_info / "PKG-INFO").write_text(
        "Metadata-Version: 2.1\nName: twicepkg\nVersion: 1.0.0\n"
    )
    sys.path.append(str(source_tree))
    try:
        assert "twicepkg" in get_unreproducible_requirements()
        assert "twicepkg" not in get_environment_requirements()
    finally:
        sys.path.remove(str(source_tree))


def test_a_shadowed_copy_does_not_set_the_pin(fake_site, tmp_path):
    """Two plain installs of one name: the pin is the copy ``import`` loads.

    This is Colab: numpy 2.x in /usr/local/lib/python3.X/dist-packages, first
    on sys.path, and Debian's numpy 1.26.4 in /usr/lib/python3/dist-packages,
    later. Pinning the shadowed 1.26.4 made the worker compile it from source.
    """
    write_distribution(fake_site, "shadowpkg", "2.4.6")
    shadowed_site = tmp_path / "shadowed_site"
    shadowed_site.mkdir()
    write_distribution(shadowed_site, "shadowpkg", "1.26.4")
    sys.path.append(str(shadowed_site))
    try:
        assert importlib.metadata.version("shadowpkg") == "2.4.6"
        print("pinned:", get_environment_requirements().get("shadowpkg"))
        assert get_environment_requirements()["shadowpkg"] == "2.4.6"
        assert _distribution_records()["shadowpkg"]["version"] == "2.4.6"
    finally:
        sys.path.remove(str(shadowed_site))


def test_clustrix_is_never_replicated():
    """clustrix is the machinery running the job, not part of the environment.

    The worker gets dill and cloudpickle explicitly and loads a payload built
    to need nothing else (see ``make_portable_function``), so mirroring a
    clustrix checkout would only add an install that cannot succeed.
    """
    assert "clustrix" not in get_environment_requirements()
    assert "clustrix" not in get_unreproducible_requirements()


def test_unreproducible_reason_ignores_plain_local_archives():
    """A conda build directory in direct_url.json is not a reason to drop a pin."""
    assert (
        _unreproducible_reason({"url": "file:///tmp/x/work", "dir_info": {}}, None)
        is None
    )
    assert _unreproducible_reason(None, None) is None
    assert "source checkout" in str(_unreproducible_reason(None, "/home/me/proj"))


def test_dist_info_outside_site_packages_is_still_a_normal_install(fake_site):
    """An install into an unusual prefix is reproducible; only checkouts are not."""
    write_distribution(fake_site, "oddprefixpkg", "3.1.4")
    assert get_environment_requirements().get("oddprefixpkg") == "3.1.4"


def test_egg_info_source_tree_is_reported_as_a_checkout(tmp_path):
    """`setup.py develop` leaves an egg-info and no direct_url.json at all."""
    source_tree = tmp_path / "src"
    source_tree.mkdir()
    egg_info = source_tree / "eggpkg.egg-info"
    egg_info.mkdir()
    (egg_info / "PKG-INFO").write_text(
        "Metadata-Version: 2.1\nName: eggpkg\nVersion: 0.9.0\n"
    )
    sys.path.insert(0, str(source_tree))
    try:
        assert "eggpkg" not in get_environment_requirements()
        assert "source checkout" in get_unreproducible_requirements()["eggpkg"]
    finally:
        sys.path.remove(str(source_tree))


# --------------------------------------------------------------------------
# D8: the worker's Python is this one's minor version, and never the host's
# --------------------------------------------------------------------------

PINS = {"dill": "0.4.0", "cloudpickle": "3.1.1", "numpy": "2.1.0", "six": "1.17.0"}


def build_lines(python_version="3.11", requirements=None, config=None):
    script = environment_build_script(
        "/work/job_1", python_version, requirements or PINS, config
    )
    print(script)
    return script.splitlines()


@pytest.mark.parametrize("version", ["3.9", "3.11", "3.13"])
def test_the_build_asks_for_exactly_the_submitting_minor_version(version):
    """dill embeds CPython bytecode, which does not load across minor
    versions, so both environments are created from the version asked for
    and from no other."""
    lines = build_lines(version)
    created = [line for line in lines if '"$_cx_uv" venv ' in line]
    assert len(created) == 2
    assert all(f" --python {version} " in line for line in created)
    assert f'"$_cx_uv" python install --quiet --no-bin {version}' in lines


def test_the_build_uses_no_python_conda_or_uv_from_the_host():
    lines = build_lines()
    assert "export UV_PYTHON_PREFERENCE=only-managed" in lines
    assert "export UV_NO_CONFIG=1" in lines
    text = "\n".join(lines)
    assert "conda" not in text
    assert "command -v uv" not in text
    assert "command -v python" not in text
    assert " -m venv " not in text
    # Every uv that runs is the one under the work directory.
    for line in lines:
        if " pip install " in line or " venv " in line or " python install " in line:
            assert '"$_cx_uv"' in line, line
    assert "_cx_uv_dir=/work/tools/uv-" in text


def test_everything_uv_writes_is_kept_under_the_work_directory():
    lines = build_lines()
    assert "export UV_CACHE_DIR=/work/tools/uv-cache" in lines
    assert "export UV_PYTHON_INSTALL_DIR=/work/tools/python" in lines


def test_the_pins_are_installed_as_they_are():
    """No package is swapped for a GPU build, and none is added: the
    requirements file holds the caller's names at the caller's versions."""
    lines = build_lines(requirements=dict(PINS, torch="2.5.1", tensorflow="2.18.0"))
    start = lines.index(next(line for line in lines if "<<'CLUSTRIX_PINS'" in line))
    end = lines.index("CLUSTRIX_PINS")
    assert lines[start + 1 : end] == [
        "numpy==2.1.0",
        "six==1.17.0",
        "tensorflow==2.18.0",
        "torch==2.5.1",
    ]
    text = "\n".join(lines)
    for added in ("cu118", "pytorch-cuda", "cudf", "cuml", "cugraph", "numba"):
        assert added not in text


# --------------------------------------------------------------------------
# D9: a half-built environment must not be cached as ready
# --------------------------------------------------------------------------


def test_environment_setup_has_no_silent_install_failures():
    """`pip install X || echo 'Failed to install X'` cached a broken
    environment. Under ``set -e`` every install that is not the one
    deliberate probe ends the build, and the marker is written after all
    of them."""
    config = ClusterConfig(
        cluster_packages=["extra-one==1.0"],
        venv_post_install_commands=["python -m extra_one.setup"],
    )
    lines = build_lines(config=config)
    assert lines[0] == "set -e"
    assert not any("Failed to install" in line for line in lines)
    assert not any("Post-install command failed" in line for line in lines)

    marker = next(i for i, line in enumerate(lines) if line.startswith("touch "))
    assert lines[marker].endswith("/.clustrix_ready")
    work = [
        i
        for i, line in enumerate(lines)
        if " pip install " in line or "extra_one.setup" in line
    ]
    assert work and max(work) < marker
    # The only installs allowed to fail are the one-at-a-time probes, which
    # record the pin they could not install, and the final resolve, which
    # says so in a line the submitter reads.
    tolerated = [line for line in lines if " pip install " in line and "||" in line]
    assert len(tolerated) == 2
    assert (
        '--no-deps "$_cx_pin"' in tolerated[0] and ".clustrix_skipped" in tolerated[0]
    )
    assert tolerated[1].endswith("|| echo clustrix-dependencies-unresolved")


def test_what_the_environment_is_built_from_names_it():
    """Same inputs, same environment; any input that changes what is
    installed changes the name, so one is never reused for the other."""
    base = _environment_key("3.11", PINS, ClusterConfig())
    assert base == _environment_key("3.11", dict(PINS), ClusterConfig())
    different = [
        _environment_key("3.12", PINS, ClusterConfig()),
        _environment_key("3.11", dict(PINS, six="1.16.0"), ClusterConfig()),
        _environment_key("3.11", PINS, ClusterConfig(excluded_packages=["six"])),
        _environment_key("3.11", PINS, ClusterConfig(cluster_packages=["x==1"])),
        _environment_key(
            "3.11", PINS, ClusterConfig(venv_post_install_commands=["true"])
        ),
        _environment_key(
            "3.11", PINS, ClusterConfig(replicate_local_environment=False)
        ),
    ]
    assert base not in different
    assert len(set(different)) == len(different)


# --------------------------------------------------------------------------
# D1: a payload that reaches into an unreproducible package must be refused
# --------------------------------------------------------------------------


def test_payload_using_an_uninstallable_package_is_refused(tmp_path, monkeypatch):
    """Refuse at submit time instead of failing on import an hour later.

    The package is written into a directory that is then treated as an
    installed root, which is exactly what a private VCS install looks like:
    real code inside site-packages that no `pip install name==version` can
    reproduce elsewhere.
    """
    from clustrix import utils

    site = tmp_path / "site-packages"
    site.mkdir()
    package = site / "privatepkg"
    package.mkdir()
    (package / "__init__.py").write_text("def helper(value):\n    return value + 1\n")
    write_distribution(
        site,
        "privatepkg",
        "1.0.0",
        direct_url={
            "url": "https://github.com/example/private.git",
            "vcs_info": {"vcs": "git", "commit_id": "deadbeef"},
        },
        top_level=["privatepkg"],
    )

    monkeypatch.setattr(
        utils, "_INSTALLED_ROOTS", utils._INSTALLED_ROOTS + (str(site) + os.sep,)
    )
    sys.path.insert(0, str(site))
    try:
        import importlib

        privatepkg = importlib.import_module("privatepkg")
        assert not utils._is_local_module(privatepkg)

        def use_private(value):
            return privatepkg.helper(value)

        with pytest.raises(RuntimeError) as excinfo:
            utils.serialize_function(use_private, (1,), {})
        message = str(excinfo.value)
        assert "privatepkg" in message
        assert "git checkout" in message
    finally:
        sys.path.remove(str(site))
        sys.modules.pop("privatepkg", None)


# ---------------------------------------------------------------------------
# R5: the serializers are pinned even when the environment is not mirrored
# ---------------------------------------------------------------------------


def _serializer_pins():
    return {name: importlib.metadata.version(name) for name in ("cloudpickle", "dill")}


def _minimal_payload():
    """What ``serialize_function`` reports for a function importing nothing
    third-party: the serializers are not among what it imports."""
    from clustrix.utils import serialize_function

    def add(a, b):
        return a + b

    data = serialize_function(add, (1, 2), {})
    assert "dill" not in data["required_packages"], data["required_packages"]
    return data


def test_an_unmirrored_environment_still_pins_the_serializers():
    """With replicate_local_environment=False the build installed `dill`
    unpinned: whatever the index had that day, not the version that wrote
    the payload -- and dill's format is not stable across versions."""
    from clustrix.executor_schedulers import SchedulerManager

    config = ClusterConfig(cluster_type="ssh", replicate_local_environment=False)
    manager = SchedulerManager(config, connection_manager=None)
    requirements = manager._job_requirements(_minimal_payload())
    script = environment_build_script("/w/job_1", "3.12", requirements, config)
    print(script)

    for name, version in _serializer_pins().items():
        assert requirements.get(name) == version
        assert f"{name}=={version}" in script
    # The pins are part of what names the environment, so a caller with a
    # different dill is not handed this one.
    other = dict(requirements, dill="0.0.1")
    assert _environment_key("3.12", requirements, config) != _environment_key(
        "3.12", other, config
    )


def test_an_unmirrored_hf_job_still_pins_the_serializers():
    from clustrix.hf_jobs import HFJobsManager

    config = ClusterConfig(
        cluster_type="huggingface", replicate_local_environment=False
    )
    packages = HFJobsManager(config)._extra_packages(
        {}, _minimal_payload()["requirements"]
    )
    for name, version in _serializer_pins().items():
        assert f"{name}=={version}" in packages, packages


# --------------------------------------------------------------------------
# Only a package the job would import is refused
# --------------------------------------------------------------------------


@pytest.fixture
def git_installed(fake_site, monkeypatch):
    """``gittool``: a real importable package, installed from a git checkout.

    Its ``smuggle`` is in the namespace of every function made by
    ``in_a_notebook``, as the name a notebook imports is.
    """
    (fake_site / "gittool.py").write_text("def smuggle(name):\n    return name\n")
    write_distribution(
        fake_site,
        "gittool",
        "0.3.0",
        direct_url={
            "url": "https://github.com/example/gittool",
            "vcs_info": {"vcs": "git", "commit_id": "eb777a7"},
        },
        top_level=["gittool"],
    )
    # The directory is an install, not the user's project.
    monkeypatch.setattr(
        utils,
        "_INSTALLED_ROOTS",
        utils._INSTALLED_ROOTS + (os.path.realpath(fake_site) + os.sep,),
    )
    yield importlib.import_module("gittool")
    del sys.modules["gittool"]


def in_a_notebook(source, **names):
    """The function ``f`` of ``source``, defined in a notebook's namespace."""
    namespace = {"__name__": "__main__", **names}
    exec(source, namespace)
    return namespace["f"]


@pytest.mark.parametrize(
    "source, expected",
    [
        ("def f(a, b):\n    return a + b\n", 5),
        ("def f(a, b):\n    import math\n    return math.hypot(a, b) > 0\n", True),
        (
            "def helper(a):\n    return a * 10\n"
            "def unused():\n    return smuggle('x')\n"
            "def f(a, b):\n    return helper(a) + b\n",
            23,
        ),
    ],
)
def test_a_package_the_notebook_has_and_the_function_does_not_use(
    git_installed, source, expected
):
    function = in_a_notebook(
        source, gittool=git_installed, smuggle=git_installed.smuggle
    )
    sent = serialize_function(function, (2, 3), {})
    loaded, args, kwargs = deserialize_function(sent)
    assert loaded(*args, **kwargs) == expected
    assert "gittool" not in sent["required_packages"]


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    return smuggle('x')\n",
        "def f():\n    return gittool.smuggle('x')\n",
        "def helper():\n    return smuggle('x')\ndef f():\n    return helper()\n",
    ],
)
@pytest.mark.parametrize(
    "setting",
    [
        {"excluded_packages": ["GitTool"]},
        {"cluster_packages": ["GitTool @ git+https://github.com/example/gittool"]},
        {"cluster_packages": ["gittool[extra]>=0.3"]},
    ],
)
def test_a_package_the_function_uses_is_refused_unless_told(
    git_installed, source, setting
):
    function = in_a_notebook(
        source, gittool=git_installed, smuggle=git_installed.smuggle
    )
    with pytest.raises(
        RuntimeError, match="cannot be installed on the cluster: gittool"
    ):
        serialize_function(function, (), {})
    configure(**setting)
    loaded, _, _ = deserialize_function(serialize_function(function, (), {}))
    assert loaded() == "x"


def test_a_package_reached_through_an_argument_is_refused(git_installed):
    function = in_a_notebook("def f(g):\n    return g('x')\n")
    with pytest.raises(RuntimeError, match="gittool"):
        serialize_function(function, (git_installed.smuggle,), {})


# --------------------------------------------------------------------------
# An environment that joins sys.path while the notebook runs
# --------------------------------------------------------------------------


def install(site, name, version):
    """A real importable package in ``site``, as an installer leaves it."""
    package = site / name
    package.mkdir()
    (package / "__init__.py").write_text("def double(x):\n    return x * 2\n")
    dist_info = write_distribution(site, name, version, top_level=[name])
    (dist_info / "RECORD").write_text(f"{name}/__init__.py,,\n")


@pytest.fixture(params=["site-packages", "dist-packages"])
def later_site(request, tmp_path, monkeypatch):
    """An installation directory of its own, as davos makes for a project."""
    site = tmp_path / "projects" / "nb" / "env" / "lib" / request.param
    site.mkdir(parents=True)
    monkeypatch.syspath_prepend(str(site))
    yield site
    for name in ("smuggledone", "smuggledtwo"):
        sys.modules.pop(name, None)


def test_packages_of_an_environment_added_later_are_installed_code(later_site):
    install(later_site, "smuggledone", "1.2.3")
    module = importlib.import_module("smuggledone")
    assert not utils._is_local_module(module)

    add = in_a_notebook("def f(a, b):\n    return a + b\n", smuggledone=module)
    sent = serialize_function(add, (2, 3), {})
    assert "smuggledone" not in sent["required_packages"]

    source = "def f(a):\n    return smuggledone.double(a)\n"
    for body in (source, source.replace(":\n", ":\n    import smuggledone\n", 1)):
        uses = in_a_notebook(body, smuggledone=module)
        sent = serialize_function(uses, (4,), {})
        assert sent["required_packages"]["smuggledone"] == "1.2.3"
        loaded, args, kwargs = deserialize_function(sent)
        assert loaded(*args, **kwargs) == 8


def test_a_package_installed_between_two_calls_is_seen(later_site):
    install(later_site, "smuggledone", "1.2.3")
    assert get_environment_requirements()["smuggledone"] == "1.2.3"
    assert "smuggledtwo" not in get_environment_requirements()

    install(later_site, "smuggledtwo", "0.5")
    importlib.invalidate_caches()
    uses = in_a_notebook(
        "def f(a):\n    import smuggledtwo\n    return smuggledtwo.double(a)\n"
    )
    sent = serialize_function(uses, (4,), {})
    assert sent["required_packages"]["smuggledtwo"] == "0.5"
    assert get_environment_requirements()["smuggledtwo"] == "0.5"


def test_a_call_that_uses_such_a_package_can_be_resumed(later_site):
    """Its key names the package; it does not hash what the package holds."""
    install(later_site, "smuggledone", "1.2.3")
    module = importlib.import_module("smuggledone")
    uses = in_a_notebook(
        "def f(a):\n    return smuggledone.double(a)\n", smuggledone=module
    )
    before = canonical_digest(uses)
    module.handle = threading.Lock()  # nothing can pickle this
    assert canonical_digest(uses) == before
