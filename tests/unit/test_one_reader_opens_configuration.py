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
import dataclasses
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
    # read_settings' bytes, opened beneath the trusted directory they were
    # judged in (dir_fd), or re-checked after the read where there is none.
    ("config.py", "_read_anchored"): CONFIGURATION,
    ("config.py", "_read_then_recheck"): CONFIGURATION,
    # read_settings' bytes for an origin trusted without an anchor, refused
    # if, once opened, the file is in a configuration directory after all.
    ("config.py", "_read_unanchored"): CONFIGURATION,
    ("config.py", "_not_yours_alone_at"): (
        "opens a directory or file only to fstat it and read its ACL; no bytes"
    ),
    ("config.py", "_judge_directory"): (
        "opens a directory (O_DIRECTORY, O_NOFOLLOW) only to fstat it and read "
        "its ACL; no bytes"
    ),
    ("config.py", "_opened_in_a_config_dir"): (
        "opens directories only (O_DIRECTORY), to compare their identities"
    ),
    (
        "config.py",
        "_listed_entries",
    ): (
        "~/.clustrix/trusted_config_dirs.json, the trust list: verified by "
        "default, as it is only for _restricting_directories"
    ),
    ("config.py", "_parsed_list"): "the trust list's JSON array",
    ("config.py", "_trust_list_bytes"): (
        "the trust list, opened beneath ~/.clustrix's descriptor (O_NOFOLLOW) "
        "and read only when both are yours alone"
    ),
    ("config.py", "write_text_securely"): "writes a file (os.open/os.fdopen for 0600)",
    ("cli_credentials.py", "_write_credentials_to_env_file"): (
        "the .env text it rewrites, lines kept; values are never parsed here"
    ),
    ("profile_manager.py", "_locked_store"): "the store's lock file",
    ("auto_stage.py", "_local_sample_digest"): "a staged input file, hashed",
    ("executor_connections.py", "ConnectionManager.create_remote_file"): "SFTP write",
    ("executor_connections.py", "ConnectionManager.read_remote_file"): "SFTP read",
    ("hf_jobs.py", "_token_from_hf_cli_cache"): "the HuggingFace CLI's token file",
    # Job records (job_records.py): JobRecord.load reads a record only from
    # the user's own configuration directory, a private file opened without
    # following a symlink; the rest hash code and data or keep the secret.
    ("decorator.py", "_submit_or_adopt"): "a job record (JobRecord.load)",
    ("decorator.py", "resume"): "a job record (JobRecord.load)",
    ("executor_core.py", "ClusterExecutor._record_hf_failure"): "a job record",
    ("executor_core.py", "ClusterExecutor._refuse_if_delivered_elsewhere"): (
        "a job record"
    ),
    ("executor_core.py", "ClusterExecutor._wait_for_scheduler_result"): (
        "a job record"
    ),
    ("job_status.py", "_Checker._live"): "a job record (JobRecord.load)",
    ("job_status.py", "_Checker._record_and_executor"): "a job record",
    ("job_records.py", "_Digester._module_parts"): "a module's source, hashed",
    ("job_records.py", "path_digest.file_digest"): "an input file, hashed",
    ("job_records.py", "_records_secret"): "writes the records secret (0600)",
    ("job_records.py", "_read_private_json"): "a private job-records JSON file",
    ("job_records.py", "_read_if_unchanged"): "a job-records file, unless swapped",
    ("hf_jobs.py", "HFJobsManager._decode_between"): "an HMAC-verified result",
    ("hf_jobs.py", "HFJobsManager._read_folder"): "a result the job's key decrypted",
    ("hf_jobs.py", "_open_file"): "an encrypted result, downloaded a moment ago",
    ("hf_jobs.py", "_seal_file"): "nothing: it writes the encrypted payload",
    ("loop_calls.py", "_table"): "clustrix's own library_calls.json, beside it",
    ("loop_workers.py", "_survives_pickling"): "a pickle round trip in memory",
    ("loop_workers.py", "_Worker.run"): "a chunk result from a worker",
    ("loop_workers.py", "worker_main"): "the parent's pickled task on a pipe",
    ("parallelize.py", "_kept_arguments"): (
        "the JSON a divided loop's errored piece put in its own iteration "
        "mark: positions of the error's arguments, no configuration"
    ),
    ("parallelize.py", "_settle_states"): (
        "the JSON a divided loop's job put in its signed result or error "
        "mark: labels and digests of its own state, no configuration"
    ),
    ("parallelize.py", "_settle_uncovered"): (
        "the JSON a divided loop's errored piece put in its own iteration "
        "mark: module names and digests, no configuration"
    ),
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
        ("config.py", "_read_anchored"),
        ("config.py", "_read_then_recheck"),
        ("config.py", "_read_unanchored"),
    }
    assert set(_functions_calling({"_read_unanchored"})) == {
        ("config.py", "read_settings")
    }
    # Trust is judged once, by the read: a caller wanting a file's trust
    # takes Settings.origin. A second classify call could judge the file
    # differently from the read (a .env's trust was once taken that way).
    assert set(_functions_calling({"classify"})) == {("config.py", "read_settings")}
    # The anchored reads are read_settings' own: nothing else reaches them.
    assert set(_functions_calling({"_read_anchored"})) == {
        ("config.py", "read_settings")
    }
    assert set(_functions_calling({"_read_then_recheck"})) == {
        ("config.py", "_read_anchored")
    }
    assert set(_functions_calling({"_read_descriptor"})) == {
        ("config.py", "_read_anchored"),
        ("config.py", "_read_then_recheck"),
        ("config.py", "_read_unanchored"),
        # The trust list (JSON, not configuration), whose bytes only
        # _parsed_list parses.
        ("config.py", "_trust_list_bytes"),
    }
    # Granting (_listed_entries) and rewriting (trust_config_dir) read the
    # list only through the check.
    assert set(_functions_calling({"_trust_list_bytes"})) == {
        ("config.py", "_listed_entries"),
        ("config.py", "trust_config_dir"),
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
        ("config.py", "_parsed_list"),
    }
    # The trust list's JSON is parsed only from what _listed_entries and
    # trust_config_dir read.
    assert set(_functions_calling({"_parsed_list"})) == {
        ("config.py", "_listed_entries"),
        ("config.py", "trust_config_dir"),
    }


#: None: a profile store's records are read by ``effective_trust`` and
#: written by ``store_document``, both in config.py.
CONFIG_SOURCE_NAMES_ALLOWED_OUTSIDE_CONFIG_PY: set = set()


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
    assert set(used) <= CONFIG_SOURCE_NAMES_ALLOWED_OUTSIDE_CONFIG_PY


#: The record keys and the marker an earlier development version wrote, by
#: constant and by spelling.
RECORD_NAMES = {
    "CONFIG_SOURCES_KEY",
    "PROFILE_SOURCES_KEY",
    "CHECKED_AT_READ_KEY",
    "CONFIG_SOURCE_UNRECORDED_PROVENANCE",
}
RECORD_SPELLINGS = {
    "config_sources",
    "profile_sources",
    "settings_checked_at_read",
    "unrecorded-provenance",
}
#: The functions that may touch them: the one trust decision, the one
#: reader of a bundle's record about an entry, and the one writer of a store.
RECORD_READERS = {
    "effective_trust",
    "_trust_of_record",
    "_store_record",
    "_named_trust",
    "store_document",
}


def test_only_effective_trust_reads_a_provenance_record():
    """Two code paths that each read a record reach two answers (an entry's
    own ``config_sources`` was once ignored by one of them). Every path
    consumes ``effective_trust``'s answer instead; module-level definitions
    are the only other place the names appear."""
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                name = None
                if isinstance(node, ast.Name) and node.id in RECORD_NAMES:
                    name = node.id
                if isinstance(node, ast.Constant) and node.value in RECORD_SPELLINGS:
                    name = repr(node.value)
                if name:
                    found.append((path.name, function.name, name))
        if path.name != "config.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.alias) and node.name in RECORD_NAMES:
                    found.append((path.name, "<import>", node.name))
    print(sorted(set(found)))
    outside = {f for f in found if f[0] != "config.py" or f[1] not in RECORD_READERS}
    assert outside == set()
    assert {f[1] for f in found} == RECORD_READERS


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

MALFORMED["laughs.yml"] = (
    "password: hunter2\n"
    + "a0: &a0 [hunter2, hunter2, hunter2, hunter2, hunter2]\n"
    + "".join(
        f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}, *a{i - 1}, *a{i - 1}, *a{i - 1}]\n"
        for i in range(1, 12)
    )
)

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
    "laughs.yml": None,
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
    the project and must leave no trace: the live configuration is what it
    was, and clustrix keeps no record of the hosts a file named."""
    host = "probed-only.example.invalid"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "clustrix.yml").write_text(
        f"cluster_type: ssh\ncluster_host: {host}\n", encoding="utf-8"
    )
    monkeypatch.chdir(repo)
    before = dataclasses.asdict(config_module._config)

    read_settings("clustrix.yml", found=True)
    config_module._read_config_bundle(repo / "clustrix.yml")
    widget = pytest.importorskip("clustrix.modern_notebook_widget")
    widget.ModernClustrixWidget._looks_like_a_profile_bundle(repo / "clustrix.yml")
    after = dataclasses.asdict(config_module._config)
    print(before == after)
    assert after == before
    assert not hasattr(config_module, "_HOSTS_NAMED_BY_UNTRUSTED_SOURCES")


def test_read_settings_is_the_one_maker_of_settings_and_always_filters():
    """No function can be handed what an untrusted origin set: ``Settings``
    is built in ``read_settings`` alone, from ``_canonical``'s answer (the
    normalised, filtered form); the parser's raw output reaches nothing else
    (above)."""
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
    construction = built[0][2]
    assert len(construction.args) == 2 and not construction.keywords
    canonical = construction.args[1]
    assert isinstance(canonical, ast.Starred)
    assert _call_name(canonical.value) == "_canonical"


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


def _laughs(levels):
    """A billion-laughs document: each level is five aliases of the last."""
    return "cluster_type: ssh\na0: &a0 [x, x, x, x, x]\n" + "".join(
        f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}, *a{i - 1}, *a{i - 1}, *a{i - 1}]\n"
        for i in range(1, levels)
    )


def test_an_untrusted_file_may_not_use_yaml_aliases(tmp_path, monkeypatch):
    """5**12 values in thirteen lines: refused at the first alias, fast."""
    import time

    monkeypatch.chdir(tmp_path)
    (tmp_path / "clustrix.yml").write_text(_laughs(13), encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(yaml.YAMLError, match="anchors and aliases"):
        read_settings("clustrix.yml", found=True)
    assert time.monotonic() - started < 5


def test_a_trusted_file_with_too_many_values_through_aliases_is_refused(tmp_path):
    """A file you name may use aliases, but what they expand to is bounded."""
    import time

    path = tmp_path / "mine.yml"
    path.write_text(_laughs(13), encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(yaml.YAMLError, match="levels of nesting or"):
        read_settings(str(path), found=False)
    assert time.monotonic() - started < 5
    # A few aliases are still fine.
    path.write_text(
        "cluster_type: ssh\nmodule_loads: &m [gcc]\n" "environment_variables: {}\n",
        encoding="utf-8",
    )
    assert read_settings(str(path), found=False).document["module_loads"] == ["gcc"]


def test_a_trusted_files_cycle_is_refused_not_walked_forever(tmp_path):
    import time

    path = tmp_path / "mine.yml"
    path.write_text("cluster_type: ssh\nmodule_loads: &m [*m]\n", encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(yaml.YAMLError, match="levels of nesting or"):
        read_settings(str(path), found=False)
    assert time.monotonic() - started < 5


#: Every name a profile could be given that is also a setting or an alias.
SETTING_NAMES = sorted(
    {f.name for f in __import__("dataclasses").fields(ClusterConfig)}
    | set(config_module.DEPRECATED_SETTING_ALIASES)
)


@pytest.mark.parametrize("shape", ["bundle", "named"])
def test_a_profile_named_like_a_setting_is_still_filtered(tmp_path, shape):
    """A profile's name is data. Named ``cluster_host``, ``default_partition``
    or any other setting or alias, it is still a profile, and its settings
    mapping loses every restricted value."""
    unlisted = tmp_path / "shared"
    unlisted.mkdir()
    hostile = {name: f"sentinel-{name}" for name in SETTINGS_ONLY_A_TRUSTED_SOURCE}
    profiles = {name: {"cluster_type": "ssh", **hostile} for name in SETTING_NAMES}
    document = (
        {"active_profile": "cluster_host", "profiles": profiles}
        if shape == "bundle"
        else profiles
    )
    path = unlisted / "profiles.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    if shape == "named":
        # Keyed by setting names, the bare shape *is* a settings mapping:
        # each "profile" is a setting given a mapping it does not take, and
        # the read is refused before any of it reaches a consumer.
        with pytest.raises(ValueError, match="of a type it does not take") as no:
            read_settings(str(path), found=True)
        print(no.value)
        assert "sentinel-" not in _everything_shown(no.value)
        return
    with __import__("warnings").catch_warnings():
        __import__("warnings").simplefilter("ignore")
        settings = read_settings(str(path), found=True)
    print(settings.shape, [name for name, _ in settings.profiles][:5])
    assert settings.origin.trusted is False
    assert settings.shape == "profiles"
    assert sorted(name for name, _ in settings.profiles) == SETTING_NAMES
    for name, mapping in settings.profiles:
        assert mapping == {"cluster_type": "ssh"}, name
    assert "sentinel-" not in repr(settings.document)


@pytest.mark.parametrize("document", [[1, 2], "a string", 42])
def test_a_document_of_no_shape_a_reader_takes_is_refused_in_fixed_words(
    tmp_path, monkeypatch, document
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clustrix.yml").write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="neither a mapping of settings") as raised:
        read_settings("clustrix.yml", found=True)
    assert raised.value.__context__ is None


def test_a_merge_bomb_in_a_file_you_name_is_refused_before_it_expands(tmp_path):
    """Nested ``<<`` merges: each level copies the last level's pairs five
    times, so twelve lines stand for 5**12 pairs before anything is built.
    Refused while composing, quickly, from a trusted file too."""
    import time

    lines = ["l0: &l0 {a: 1, b: 2, c: 3, d: 4, e: 5}"]
    for i in range(1, 13):
        merged = ", ".join(f"*l{i - 1}" for _ in range(5))
        lines.append(f"l{i}: &l{i} {{<<: [{merged}], k{i}: {i}}}")
    path = tmp_path / "mine.yml"
    path.write_text("cluster_type: ssh\n" + "\n".join(lines) + "\n", encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(yaml.YAMLError, match="merge key") as raised:
        read_settings(str(path), found=False)
    print(raised.value)
    assert time.monotonic() - started < 5
    assert raised.value.__context__ is None


def test_one_merge_key_is_refused_too(tmp_path):
    path = tmp_path / "mine.yml"
    path.write_text("base: &b {cluster_type: ssh}\nmine:\n  <<: *b\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError, match="merge key"):
        read_settings(str(path), found=False)


@pytest.mark.parametrize(
    "value",
    [
        "!!set {hunter2: null}",
        "!!omap [{hunter2: 1}]",
        "!!pairs [{hunter2: 1}]",
        "2026-11-29",
        "!!binary aHVudGVyMg==",
    ],
    ids=["set", "omap", "pairs", "timestamp", "binary"],
)
@pytest.mark.parametrize("trusted", [True, False], ids=["named", "found"])
def test_a_value_of_a_kind_no_setting_takes_is_refused(
    tmp_path, monkeypatch, value, trusted
):
    """Only mappings, lists, strings, numbers, booleans and null: anything
    else SafeLoader can build is refused, from any origin, in fixed words."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clustrix.yml").write_text(
        f"cluster_type: ssh\nmodule_loads: {value}\n", encoding="utf-8"
    )
    location = str(tmp_path / "mine.yml") if trusted else "clustrix.yml"
    if trusted:
        (tmp_path / "clustrix.yml").rename(location)
    with pytest.raises(yaml.YAMLError, match="a value of a kind no setting") as no:
        read_settings(location, found=not trusted)
    shown = _everything_shown(no.value)
    print(shown)
    assert "hunter2" not in shown


@pytest.mark.parametrize("beside", ["cluster_host", "default_partition", "mystery"])
def test_profiles_beside_anything_but_its_records_is_refused(
    tmp_path, monkeypatch, beside
):
    """``profiles`` beside a setting (or any other key) is neither a bundle
    nor a settings mapping: refused, never silently cut down to a bundle."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clustrix.yml").write_text(
        yaml.safe_dump(
            {
                "profiles": {"lab": {"cluster_type": "ssh"}},
                "active_profile": "lab",
                beside: "sentinel-beside",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="neither a mapping of settings") as no:
        read_settings("clustrix.yml", found=True)
    assert "sentinel-" not in _everything_shown(no.value)
    # Only the records clustrix writes may stand beside it.
    (tmp_path / "clustrix.yml").write_text(
        yaml.safe_dump(
            {
                "profiles": {"lab": {"cluster_type": "ssh"}},
                "active_profile": "lab",
                "profile_sources": {"lab": "runtime"},
            }
        ),
        encoding="utf-8",
    )
    assert read_settings("clustrix.yml", found=True).shape == "profiles"


def test_an_untrusted_file_is_warned_about_only_for_values_it_chose(
    tmp_path, monkeypatch
):
    """Every restricted setting is removed; only a value other than the
    default is named. A store clustrix saved holds every field, so the
    notebook tutorial printed a paragraph per default per profile."""
    import warnings

    defaults = config_module.ClusterConfig()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clustrix.yml").write_text(
        yaml.safe_dump(
            {
                "cluster_type": "ssh",
                "cluster_port": defaults.cluster_port,
                "ssh_host_key_policy": defaults.ssh_host_key_policy,
                "remote_work_dir": defaults.remote_work_dir,
                "hf_allow_gpu_flavors": defaults.hf_allow_gpu_flavors,
                "username": "sentinel-user",
            }
        ),
        encoding="utf-8",
    )
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        settings = config_module.read_settings("clustrix.yml", found=False)
    messages = [str(w.message) for w in said]
    print(settings.origin.source, messages)
    assert not settings.origin.trusted
    for name in ("cluster_port", "ssh_host_key_policy", "remote_work_dir", "username"):
        assert settings.document.get(name) is None, name
    assert len(messages) == 1 and "Ignoring username " in messages[0]
