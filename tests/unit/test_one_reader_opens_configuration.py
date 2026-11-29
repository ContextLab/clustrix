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
from pathlib import Path

import pytest

import clustrix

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
    ("config.py", "_parse_settings"): CONFIGURATION,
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
    ``read_settings``. (``read_config_url`` is a name for its document.)"""
    callers = _functions_calling({"_parse_settings", "fetch_config_url"})
    print(callers)
    assert set(callers) == {("config.py", "read_settings")}
    configuration = {k for k, v in INVENTORY.items() if v == CONFIGURATION}
    assert configuration == {
        ("config.py", "read_settings"),
        ("config.py", "_parse_settings"),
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
        ("config.py", "_parse_settings"),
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
