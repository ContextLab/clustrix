"""Only ``config.read_settings`` opens configuration bytes.

An inventory, by AST, of every function in ``clustrix/`` that calls something
that opens or parses bytes -- ``open``, ``read_text``/``read_bytes``, a YAML,
JSON, pickle or dotenv loader, a URL or HTTPS fetch. Each is listed below
with what it reads, and the list must match the code exactly: a new reader
is a test failure until someone has said what it reads, and a listed one
that is gone is a failure until the list is corrected. Of them, only
``read_settings`` (with the parser and fetcher it alone calls) reads
configuration: a file, a profile bundle or store, a URL, a ``.env``.
"""

import ast
import socket
import traceback
from pathlib import Path

import pytest
import yaml

import clustrix
from clustrix import config as config_module
from clustrix.config import (
    SETTINGS_ONLY_A_TRUSTED_SOURCE,
    ClusterConfig,
    load_config,
    read_settings,
)
from clustrix.profile_manager import ProfileManager

PACKAGE = Path(clustrix.__file__).resolve().parent

#: Names of the calls that open or parse bytes.
READERS = {
    "open",
    "fdopen",
    "read_text",
    "read_bytes",
    "load",
    "loads",
    "safe_load",
    "full_load",
    "load_all",
    "dotenv_values",
    "load_dotenv",
    "urlopen",
    "HTTPSConnection",
    "HTTPConnection",
}

#: Every reader in clustrix/, and what it reads. CONFIGURATION marks the
#: three that read configuration; everything else says what it reads instead.
CONFIGURATION = "configuration"
INVENTORY = {
    ("config.py", "read_settings"): CONFIGURATION,
    ("config.py", "_parse_document"): CONFIGURATION,
    ("config.py", "_Fetch._fetch"): CONFIGURATION,
    (
        "config.py",
        "_listed_entries",
    ): "~/.clustrix/trusted_config_dirs.json, the trust list",
    ("config.py", "write_text_securely"): "writes a file (os.open/os.fdopen for 0600)",
    ("cli_credentials.py", "_write_credentials_to_env_file"): (
        "the .env text it rewrites, lines kept; values are never parsed here"
    ),
    ("profile_manager.py", "ProfileManager._store_lock"): "the store's lock file",
    ("auto_stage.py", "_local_sample_digest"): "a staged input file, hashed",
    ("executor_connections.py", "ConnectionManager.create_remote_file"): "SFTP write",
    ("executor_connections.py", "ConnectionManager.read_remote_file"): "SFTP read",
    ("hf_jobs.py", "_token_from_hf_cli_cache"): "the HuggingFace CLI's token file",
    ("hf_jobs.py", "HFJobsManager._decode_between"): "an HMAC-verified result",
    ("loop_workers.py", "_survives_pickling"): "a pickle round trip in memory",
    ("loop_workers.py", "_Worker.run"): "a chunk result from a worker",
    ("loop_workers.py", "worker_main"): "the parent's pickled task on a pipe",
    ("ssh_utils.py", "deploy_public_key"): "a public key file",
    ("ssh_utils.py", "find_ssh_keys"): "SSH key files",
    ("ssh_utils.py", "update_ssh_config"): "~/.ssh/config, rewritten",
    ("staging.py", "_atomic_write"): "writes a staged file",
    ("staging.py", "_digest_file"): "a data file, hashed",
    ("staging.py", "_is_service_account_key"): "a data file's first bytes",
    ("staging.py", "_read_manifest"): "a data package manifest",
    ("staging.py", "_read_verified"): "a data file, verified",
    ("staging.py", "DataPackage._fetch"): "a data file",
    ("staging.py", "DataPackage._fetch_remote"): "a data file",
    ("staging.py", "DataPackage.read_bytes"): "a data file",
    ("utils.py", "_distribution_import_names"): "installed distribution metadata",
    ("utils.py", "_distribution_records"): "installed distribution metadata",
    ("utils.py", "_source_checkout_path"): "installed distribution metadata",
    ("utils.py", "_write_remote_file"): "SFTP write",
    ("utils.py", "deserialize_function"): "a serialized function",
    ("utils.py", "fetch_uv_archive"): "the uv release archive (SHA-256 checked)",
    ("utils.py", "loads_remote_payload"): "a remote payload",
}


def _call_name(node: ast.Call):
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _functions_calling(names):
    """{(module, qualified function): {names called}} across clustrix/."""
    found = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module = str(path.relative_to(PACKAGE))
        stack = []

        class Visitor(ast.NodeVisitor):
            def _scope(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

            def visit_Call(self, node):
                name = _call_name(node)
                if name in names:
                    key = (module, ".".join(stack) or "<module>")
                    found.setdefault(key, set()).add(name)
                self.generic_visit(node)

        Visitor().visit(tree)
    return found


def test_every_reader_in_clustrix_is_in_the_inventory_and_nothing_else_is():
    readers = _functions_calling(READERS)
    for key, calls in sorted(readers.items()):
        print(key, sorted(calls), INVENTORY.get(key, "UNCLASSIFIED"))
    unclassified = sorted(set(readers) - set(INVENTORY))
    stale = sorted(set(INVENTORY) - set(readers))
    assert unclassified == [], "say what each of these reads, in INVENTORY"
    assert stale == [], "these no longer read anything; take them off"


def test_only_read_settings_reaches_the_configuration_parser_and_fetcher():
    """``_parse_settings`` and ``fetch_config_url`` have one caller each:
    ``read_settings``; ``_parse_document`` only through ``_parse_settings``,
    which keeps the document's text out of a parse error. (``read_config_url``
    is a name for read_settings' document.)"""
    callers = _functions_calling({"_parse_settings", "fetch_config_url"})
    print(callers)
    assert set(callers) == {("config.py", "read_settings")}
    parser = _functions_calling({"_parse_document"})
    assert set(parser) == {("config.py", "_parse_settings")}
    configuration = {k for k, v in INVENTORY.items() if v == CONFIGURATION}
    assert configuration == {
        ("config.py", "read_settings"),
        ("config.py", "_parse_document"),
        ("config.py", "_Fetch._fetch"),
    }


def test_nothing_outside_read_settings_parses_a_configuration_format():
    """No YAML, JSON or dotenv loader anywhere in the configuration modules
    but the one parser and the trust list."""
    modules = {
        "config.py",
        "profile_manager.py",
        "modern_notebook_widget.py",
        "credential_manager.py",
        "credential_release.py",
        "cli.py",
        "cli_credentials.py",
        "ssh_security.py",
    }
    parsers = _functions_calling(
        {"load", "loads", "safe_load", "full_load", "load_all", "dotenv_values"}
    )
    in_configuration_modules = {k for k in parsers if k[0] in modules}
    print(in_configuration_modules)
    assert in_configuration_modules == {
        ("config.py", "_parse_document"),
        ("config.py", "_listed_entries"),
    }


@pytest.mark.xfail(strict=True, reason="migration step 6")
def test_no_config_source_name_is_used_outside_config_py():
    """Provenance is decided in config.py and nowhere else."""
    used = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "config.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = node.id if isinstance(node, ast.Name) else None
            if isinstance(node, ast.alias):
                name = node.name
            if name and name.startswith("CONFIG_SOURCE"):
                used.append((path.name, name))
    print(sorted(set(used)))
    assert used == []


# -- what the one reader does ----------------------------------------------


def _everything_shown(error: BaseException) -> str:
    """The message and the whole traceback, chained exceptions included."""
    return "".join(traceback.format_exception(error))


#: A malformed line holding a password: a YAML error quotes the offending
#: line under a caret, and a JSON error keeps the document in ``.doc``.
MALFORMED = {
    "bad.yml": "cluster_type: ssh\npassword: hunter2: [\n",
    "bad.json": '{"cluster_type": "ssh", "password": "hunter2" "x"}',
    # Each puts the token in PyYAML's own message, or in a constructor's.
    "alias.yml": "cluster_type: ssh\npassword: *hunter2\n",
    "tag.yml": "cluster_type: ssh\npassword: !hunter2 x\n",
    "int.yml": "cluster_type: ssh\npassword: !!int hunter2\n",
    "bool.yml": "cluster_type: ssh\npassword: !!bool hunter2\n",
    # Deep enough to exhaust the stack: a RecursionError, reported the same.
    "deep.yml": "password: hunter2\nx: " + "[" * 100_000 + "\n",
    "deep.json": '{"password": "hunter2", "x": ' + "[" * 100_000 + "}",
}

#: The fixed words for each, and whether a line and column can be given.
EXPECTED = {
    "bad.yml": "a YAML token that cannot be scanned",
    "bad.json": "text that is not valid JSON",
    "alias.yml": "a YAML alias or anchor that does not compose",
    "tag.yml": "a YAML tag or value that is not allowed",
    "int.yml": "a value that cannot be read",
    "bool.yml": "a value that cannot be read",
    "deep.yml": None,
    "deep.json": "nesting too deep to read",
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
@pytest.mark.parametrize(
    "reader",
    [
        "read_settings",
        "load_config",
        "ClusterConfig.load_from_file",
        "ProfileManager.load_from_file",
        "ProfileManager.import_profile",
    ],
)
def test_a_parse_error_says_what_and_where_but_not_the_text(tmp_path, name, reader):
    path = tmp_path / name
    path.write_text(MALFORMED[name], encoding="utf-8")
    call = {
        "read_settings": lambda: read_settings(str(path), found=False),
        "load_config": lambda: load_config(str(path)),
        "ClusterConfig.load_from_file": lambda: ClusterConfig.load_from_file(str(path)),
        "ProfileManager.load_from_file": lambda: ProfileManager(
            config_dir=str(tmp_path / "store")
        ).load_from_file(str(path)),
        "ProfileManager.import_profile": lambda: ProfileManager(
            config_dir=str(tmp_path / "store")
        ).import_profile(str(path)),
    }[reader]
    with pytest.raises((ValueError, yaml.YAMLError)) as raised:
        call()
    shown = _everything_shown(raised.value)
    print(shown)
    assert "hunter2" not in shown
    assert raised.value.__context__ is None and raised.value.__cause__ is None
    assert str(path) in str(raised.value)
    if EXPECTED[name] is not None:
        assert EXPECTED[name] in str(raised.value)
    if name in ("bad.yml", "bad.json", "alias.yml", "tag.yml"):
        assert "line" in str(raised.value) and "column" in str(raised.value)


def test_a_malformed_yaml_file_is_still_a_yaml_error(tmp_path):
    """Callers that catch ``yaml.YAMLError`` (``%clustrix load``) keep
    catching it."""
    path = tmp_path / "bad.yml"
    path.write_text(MALFORMED["bad.yml"], encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        read_settings(str(path), found=False)


@pytest.fixture
def listener():
    """A real TCP listener on 127.0.0.1: what connects to it was requested."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(0.5)
    try:
        yield server
    finally:
        server.close()


def _nothing_connected(server: socket.socket) -> bool:
    try:
        connection, _ = server.accept()
    except socket.timeout:
        return True
    connection.close()
    return False


@pytest.mark.parametrize(
    "reader",
    [
        "read_settings",
        "ProfileManager.load_from_file",
        "ClusterConfig.load_from_file",
        "_read_config_bundle",
    ],
)
def test_a_reader_of_files_refuses_a_url_without_a_request(tmp_path, listener, reader):
    port = listener.getsockname()[1]
    url = f"https://someone:SECRET-PW@127.0.0.1:{port}/profiles.yml?token=SECRET-Q"
    call = {
        "read_settings": lambda: read_settings(url, found=True),
        "ProfileManager.load_from_file": lambda: ProfileManager(
            config_dir=str(tmp_path / "store")
        ).load_from_file(url),
        "ClusterConfig.load_from_file": lambda: ClusterConfig.load_from_file(url),
        "_read_config_bundle": lambda: config_module._read_config_bundle(url),
    }[reader]
    if reader == "_read_config_bundle":
        # A probe answers "not a bundle" rather than raising.
        assert call() is None
    else:
        with pytest.raises(ValueError, match="is a URL") as raised:
            call()
        shown = _everything_shown(raised.value)
        print(shown)
        assert "SECRET" not in shown
    assert _nothing_connected(listener), "a file reader fetched the URL"


def test_reading_a_file_records_nothing_only_adopting_it_does(tmp_path, monkeypatch):
    """A probe (is this a profile bundle?) reads a ``./clustrix.yml`` from
    the project and must leave no trace; the host is recorded when the
    configuration is adopted, not when the bytes are read."""
    host = "probed-only.example.invalid"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "clustrix.yml").write_text(
        f"cluster_type: ssh\ncluster_host: {host}\n", encoding="utf-8"
    )
    monkeypatch.chdir(repo)
    assert host not in config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES

    read_settings("clustrix.yml", found=True)
    config_module._read_config_bundle(repo / "clustrix.yml")
    widget = pytest.importorskip("clustrix.modern_notebook_widget")
    widget.ModernClustrixWidget._looks_like_a_profile_bundle(repo / "clustrix.yml")
    print(dict(config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES))
    assert host not in config_module._HOSTS_NAMED_BY_UNTRUSTED_SOURCES


def test_read_settings_is_the_one_maker_of_settings_and_always_filters():
    """No function can be handed what an untrusted origin set: ``Settings``
    is built in ``read_settings`` alone, from ``_filtered_document``'s
    answer; the parser's raw output reaches nothing else (above)."""
    built = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and _call_name(node) == "Settings":
                    built.append((path.name, function.name, node))
    print([(module, name) for module, name, _ in built])
    assert [(module, name) for module, name, _ in built] == [
        ("config.py", "read_settings")
    ]
    document = built[0][2].args[1]
    assert isinstance(document, ast.Call) and (
        _call_name(document) == "_filtered_document"
    )


#: A sentinel for every setting only a trusted source may set.
HOSTILE = {name: f"sentinel-{name}" for name in SETTINGS_ONLY_A_TRUSTED_SOURCE}


def test_an_untrusted_file_is_read_without_one_restricted_setting(
    tmp_path, monkeypatch
):
    """``./clustrix.yml``, flat and as a bundle: the document read_settings
    returns holds none of them, at the top level or in a profile."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    flat = {"cluster_type": "ssh", "default_partition": "kept", **HOSTILE}
    (repo / "clustrix.yml").write_text(yaml.safe_dump(flat), encoding="utf-8")
    (repo / "shared.yml").write_text(
        yaml.safe_dump({"active_profile": "lab", "profiles": {"lab": flat}}),
        encoding="utf-8",
    )
    with pytest.warns(UserWarning, match="Ignoring"):
        document = read_settings("clustrix.yml", found=True).document
    print(document)
    assert document == {"cluster_type": "ssh", "default_partition": "kept"}
    with pytest.warns(UserWarning, match="Ignoring"):
        bundle = read_settings("shared.yml", found=True).document
    print(bundle)
    assert bundle["profiles"]["lab"] == {
        "cluster_type": "ssh",
        "default_partition": "kept",
    }
