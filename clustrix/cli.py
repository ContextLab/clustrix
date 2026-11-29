import click
import getpass
import sys
from datetime import datetime
from dataclasses import asdict
from pathlib import Path

import yaml

from .config import (
    ConfigFileError,
    _read_config_bundle,
    config_document,
    configure,
    default_config_file,
    default_cores_were_given,
    load_config,
    read_settings,
    withheld_settings,
    save_config_document,
    get_config,
    ClusterConfig,
    SUPPORTED_CLUSTER_TYPES,
)
from .executor import ClusterExecutor
from .credential_release import (
    CredentialTarget,
    hostname_matches,
    release_credential,
)
from .executor_core import terminal_safe
from .ssh_utils import setup_ssh_keys, detect_working_ssh_key
from .cli_credentials import (
    setup_credentials_interactive,
    list_credentials_command,
    test_credentials_command,
    edit_credentials_command,
    reset_credentials_command,
)


class _CleanErrorGroup(click.Group):
    """Report an unusable configuration file as an error, not a traceback.

    Every command reads the configuration, and a configuration file that was
    found but cannot be loaded raises ``ConfigFileError`` on first use. The
    message already names the file and what to do about it; this is the one
    place it is turned into ``Error: ...`` and exit status 1.
    """

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except ConfigFileError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_CleanErrorGroup)
def cli():
    """Clustrix CLI - Distributed computing for Python functions."""
    # The commands' output carries symbols (a key, a check mark) that a
    # stream in a legacy code page cannot encode -- stdout piped or
    # redirected on Windows is cp1252 -- and a print of one raised
    # UnicodeEncodeError before the command did anything. Replace what
    # cannot be encoded rather than crash on it.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def _save_configuration(config_file=None) -> Path:
    """Write the live configuration where the next process will find it.

    ``config_file`` is the path the user named, if they named one; otherwise
    it is the per-user configuration file, which is what makes
    ``clustrix config --cluster-host ...`` followed by ``clustrix status``
    work at all -- each is a separate process, and until this existed the
    first one changed nothing but its own memory. The document is
    ``config_document``'s, so secrets are left out and the file is
    owner-only, as ``ClusterConfig.save_to_file`` writes it.

    A file being replaced can hold what a save never writes: a hand-written
    password or ``environment_variables``. Those are kept when they are what
    the configuration in use holds, and otherwise the save is refused --
    replacing the file would drop them without a word.
    """
    if config_file is not None:
        destination = Path(config_file).expanduser()
    else:
        destination = default_config_file()
        if _read_config_bundle(destination) is not None:
            raise click.ClickException(
                f"{destination} holds named profiles saved by the notebook "
                f"widget, and saving here would replace all of them. Nothing "
                f"was changed. Move that file aside, or name another one "
                f"with --config-file and load it with 'clustrix load'."
            )
    live = get_config()
    kept = _withheld_settings_in(destination)
    held = withheld_settings(asdict(live))
    if kept != held:
        _refuse_to_lose_withheld_settings(destination, kept, held)
    # Equal, so these are both what the file already said and what is in
    # use: putting them back is no new disclosure.
    document = {**config_document(live), **kept}
    try:
        save_config_document(destination, document)
    except OSError as exc:
        raise click.ClickException(
            f"Could not write {destination}: {exc}. Nothing was saved."
        ) from exc
    return destination


def _withheld_settings_in(path: Path) -> dict:
    """The credentials and variables ``path`` already holds, if any."""
    if not path.is_file():
        return {}
    try:
        content = read_settings(path, found=False).document
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return withheld_settings(content) if isinstance(content, dict) else {}


def _refuse_to_lose_withheld_settings(destination: Path, kept: dict, held: dict):
    """A save cannot write these, so replacing the file would lose them."""
    unwritten = sorted(k for k in held if kept.get(k) != held[k])
    removed = sorted(k for k in kept if k not in held)
    losses = []
    if unwritten:
        losses.append(f"leave out the {', '.join(unwritten)} now in use")
    if removed:
        losses.append(f"remove the {', '.join(removed)} it holds")
    raise click.ClickException(
        f"Saving to {destination} would {' and '.join(losses)}: passwords, "
        f"tokens and environment_variables are never written by a save. "
        f"Nothing was changed. Edit {destination} by hand instead (a "
        f"password can also come from password_env_var)."
    )


@cli.command()
@click.option(
    "--cluster-type",
    type=click.Choice(list(SUPPORTED_CLUSTER_TYPES)),
    help="Type of cluster scheduler",
)
@click.option("--cluster-host", help="Cluster hostname")
@click.option("--port", "cluster_port", type=int, help="SSH port (default 22)")
@click.option("--username", help="Username for cluster access")
@click.option("--key-file", help="Private key used to log in to the cluster")
@click.option("--partition", help="Default SLURM partition")
@click.option(
    "--remote-work-dir",
    help="Directory on the cluster for job files (default ~/.clustrix/jobs)",
)
@click.option(
    "--cores", type=int, help="Default number of cores (-1 for every core available)"
)
@click.option("--memory", help="Default memory allocation (e.g., 8GB)")
@click.option("--time", help="Default time allocation (e.g., 04:00:00)")
@click.option(
    "--config-file",
    type=click.Path(),
    help="Save to this file instead of the per-user configuration file",
)
def config(
    cluster_type,
    cluster_host,
    cluster_port,
    username,
    key_file,
    partition,
    remote_work_dir,
    cores,
    memory,
    time,
    config_file,
):
    """Show Clustrix settings, or change them and save the change."""

    # ``is not None``, not truthiness: ``--cores 0`` is a value the user
    # typed, and it has to reach the validation that refuses it rather than
    # being mistaken for the option not having been given.
    config_updates = {
        name: value
        for name, value in (
            ("cluster_type", cluster_type),
            ("cluster_host", cluster_host),
            ("cluster_port", cluster_port),
            ("username", username),
            ("key_file", key_file),
            ("default_partition", partition),
            ("remote_work_dir", remote_work_dir),
            ("default_cores", cores),
            ("default_memory", memory),
            ("default_time", time),
        )
        if value is not None
    }
    # This machine takes no host, and there is no option that clears one, so
    # choosing it clears the host; naming one as well is still refused.
    if cluster_type == "local" and cluster_host is None:
        config_updates["cluster_host"] = None

    if config_updates or config_file:
        try:
            configure(**config_updates)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        destination = _save_configuration(config_file)
        click.echo("Configuration updated successfully!")
        click.echo(f"Configuration saved to {destination}")
        if config_file:
            click.echo(
                f"It is not read automatically from there; use "
                f"'clustrix load {config_file}' to make it the default."
            )
    else:
        # Display current configuration
        current_config = get_config()
        click.echo("Current Clustrix Configuration:")
        click.echo(f"  cluster_type: {current_config.cluster_type}")
        click.echo(f"  cluster_host: {current_config.cluster_host}")
        click.echo(f"  cluster_port: {current_config.cluster_port}")
        click.echo(f"  username: {current_config.username}")
        click.echo(f"  key_file: {current_config.key_file}")
        click.echo(f"  default_partition: {current_config.default_partition}")
        click.echo(f"  remote_work_dir: {current_config.remote_work_dir}")
        cores = current_config.default_cores
        if not default_cores_were_given(current_config):
            cores = f"not set ({cores} per ssh or slurm job; every CPU locally)"
        click.echo(f"  default_cores: {cores}")
        click.echo(f"  default_memory: {current_config.default_memory}")
        click.echo(f"  default_time: {current_config.default_time}")


@cli.command()
@click.argument("config_file", type=click.Path())
def load(config_file):
    """Load configuration from a file and make it the default."""
    try:
        load_config(config_file)
    except FileNotFoundError:
        click.echo("Error: File not found", err=True)
        raise SystemExit(1)
    except Exception as e:
        click.echo(f"Error loading configuration: {e}", err=True)
        raise SystemExit(1)
    destination = _save_configuration()
    click.echo(f"Configuration loaded from {config_file}")
    click.echo(f"Configuration saved to {destination}")


@cli.command(name="trust-config-dir")
@click.argument("path", type=click.Path())
@click.option("--remove", is_flag=True, help="Take PATH off the list instead.")
def trust_config_dir_command(path, remove):
    """List PATH as a $CLUSTRIX_CONFIG_DIR you trust, in ~/.clustrix.

    An unlisted redirected directory still loads, without the settings that
    decide who receives a secret. Writes only ~/.clustrix/trusted_config_dirs.json,
    never anything in PATH.
    """
    from .config import trust_config_dir, trusted_config_dirs_path

    try:
        resolved = trust_config_dir(path, remove=remove)
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        raise SystemExit(1)
    verb = "Removed" if remove else "Trusted"
    click.echo(f"{verb} {resolved} (list: {trusted_config_dirs_path()})")


@cli.command(name="adopt-profiles")
@click.option(
    "--store",
    type=click.Path(),
    help="The profile store to adopt (default: the one ProfileManager uses).",
)
def adopt_profiles_command(store):
    """Confirm the withheld profiles in your profile store are yours.

    A store an earlier development version of clustrix wrote may hold
    profiles with no record of where they came from; their host, account,
    key, commands and directories are not used until you run this. Check
    that you recognise every profile first. The store as it was is kept
    beside it as profiles.yml.before-adoption.bak.
    """
    from .profile_manager import adopt_profile_store

    try:
        adopted = adopt_profile_store(store)
    except (OSError, ValueError) as e:
        click.echo(f"Error: {e}", err=True)
        raise SystemExit(1)
    if adopted:
        from .config import shown_key

        click.echo(
            f"Adopted {len(adopted)} profile(s): "
            + ", ".join(shown_key(name) for name in adopted)
        )
    else:
        click.echo("Nothing to adopt: no profile in the store is withheld.")


def _when(stamp) -> str:
    if not stamp:
        return "-"
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")


def _one_line(text: str) -> str:
    """``text`` escaped for one line of a terminal listing.

    :func:`terminal_safe` keeps newlines and tabs, which multi-line output
    needs; here a newline in a field would print a line of its own that
    reads as another job's, so they are escaped too.
    """
    return terminal_safe(text).replace("\n", "\\n").replace("\t", "\\t")


def _job_line(entry: dict) -> str:
    """One recorded job: key, backend, job id, recorded and live state."""
    target = entry.get("target") or {}
    piece = entry.get("piece")
    parts = [
        entry["key"][:12],
        # A HuggingFace job has no host; its namespace is where it ran.
        f"{entry.get('backend')}@"
        f"{target.get('cluster_host') or target.get('hf_namespace') or '-'}",
        f"job {entry.get('job_id') or '-'}",
        f"recorded {entry.get('state')}",
    ]
    if piece:
        parts.append(f"piece {piece[0] + 1}/{piece[1]}")
    if "live" in entry:
        parts.append(f"live {entry['live'] or 'not checked'}")
    line = "  ".join(parts)
    if entry.get("note"):
        line += f"  ({entry['note']})"
    # Job ids, live states and notes come from records on disk and from the
    # backend (scheduler output, exception text); an escape sequence in one
    # would be acted on by the terminal.
    return _one_line(line)


@cli.command()
@click.option("--live", is_flag=True, help="Ask the backend what each job is doing.")
def jobs(live):
    """List the job records on this machine (never their result keys).

    With --live, each job whose record is for the configured target is
    asked about through the scheduler, without waiting for it; a record for
    another target is listed as not checked.
    """
    from .job_status import jobs as list_jobs

    listed = list_jobs(live=live)
    if not listed:
        click.echo("No job records.")
        return
    for entry in listed:
        click.echo(_job_line(entry))


def _job_status(key: str) -> None:
    """``clustrix status KEY``: one job, or every piece of one loop."""
    from .job_status import status as job_status

    try:
        found = job_status(key)
    except LookupError as error:
        click.echo(str(error), err=True)
        raise SystemExit(1)
    if "pieces" in found:
        click.echo(f"loop {key[:12]}: {found['summary']}, live {found['live']}")
        for entry in found["pieces"]:
            click.echo("  " + _job_line(entry))
        return
    click.echo(_job_line(found))
    click.echo(
        f"  submitted {_when(found.get('submitted_at'))}, "
        f"updated {_when(found.get('updated'))}"
    )


@cli.command()
@click.argument("key", required=False)
def status(key):
    """Show where @cluster runs, or what the job recorded under KEY is doing.

    With KEY (a call key or a divided loop's group key, from ``clustrix
    jobs``, or its first twelve characters): the job's recorded and live state, asked of the backend
    without waiting; exits non-zero for an unknown key.

    Without: with an ssh or slurm host configured, the host is connected
    to and the exit status says whether that worked. With none there is
    nothing to connect to, which is not a failure: functions run on this
    machine (or in HuggingFace Jobs), the summary says so in the words
    ``%clustrix status`` uses, and the exit status is 0.
    """
    if key:
        _job_status(key)
        return
    current_config = get_config()

    if not (
        current_config.cluster_host and current_config.cluster_type in ("ssh", "slurm")
    ):
        from .notebook_magic_core import _status_summary

        click.echo(_status_summary(current_config))
        click.echo("connection   : not checked (no ssh or slurm host is configured)")
        return

    click.echo("Cluster Status:")
    click.echo(f"  Type: {current_config.cluster_type}")
    click.echo(f"  Host: {current_config.cluster_host}")
    click.echo(f"  Port: {current_config.cluster_port}")
    click.echo(f"  User: {current_config.username}")

    # Try to connect and get status
    executor = None
    try:
        executor = ClusterExecutor(current_config)
        executor.connect()
        click.echo("  Connection: ✓ Connected")
    except Exception as e:
        click.echo("  Connection: ✗ Failed")
        click.echo(f"  Error: {e}")
        # A script asking "is the cluster up?" reads the exit status. This
        # used to be 0 either way.
        raise SystemExit(1)
    finally:
        if executor is not None:
            executor.disconnect()


@cli.command()
@click.argument("key")
def cancel(key):
    """Cancel the job recorded under KEY, or every piece of a loop.

    KEY is a call key or a divided loop's group key from ``clustrix jobs``
    (or its first twelve characters). The job is stopped (scancel, or a
    kill of its process on an ssh host) and recorded as cancelled. A job
    that has already finished is left alone. Exits non-zero for an unknown
    key, a record for another target, or a job that was not cancelled.
    """
    from .job_status import cancel as cancel_job

    try:
        done = cancel_job(key)
    except (LookupError, ValueError) as error:
        click.echo(str(error), err=True)
        raise SystemExit(1)
    for entry in done:
        click.echo(f"{_job_line(entry)}  {_one_line(entry['outcome'])}")
    if any(entry["outcome"] != "cancelled" for entry in done):
        raise SystemExit(1)


@cli.command(name="ssh-setup")
@click.option("--host", required=True, help="Cluster hostname")
@click.option("--user", required=True, help="Username for cluster access")
@click.option("--port", default=22, help="SSH port (default: 22)")
@click.option("--alias", help="Alias name for SSH config entry")
@click.option(
    "--key-type",
    default="ed25519",
    type=click.Choice(["ed25519", "rsa"]),
    help="SSH key type",
)
@click.option("--force-refresh", is_flag=True, help="Force generation of new SSH keys")
@click.option(
    "--key-file",
    help="A key to check first (default: the configured key_file, when the "
    "configuration names this host)",
)
def ssh_setup(host, user, port, alias, key_type, force_refresh, key_file):
    """Set up SSH keys for cluster authentication."""

    click.echo(f"🔐 Setting up SSH keys for {host}")
    click.echo(f"   Username: {user}")
    click.echo(f"   Port: {port}")
    if alias:
        click.echo(f"   Alias: {alias}")
    if force_refresh:
        click.echo("   🔄 Force refresh enabled")
    click.echo()

    # Create cluster config
    config = ClusterConfig(
        cluster_type="ssh",  # Default to SSH type for CLI
        cluster_host=host,
        username=user,
        cluster_port=port,
    )

    # Check for existing keys first (unless force refresh)
    if not force_refresh:
        click.echo("🔍 Checking for existing SSH keys...")
        # The configured key_file is a key, wherever it lives: checking only
        # ~/.ssh reported "No existing working SSH keys found" for a key that
        # worked. A key named with --key-file is used as given; the
        # configured one only when the configuration names this host and the
        # credential gate releases it to that host -- a cloned repository's
        # clustrix.yml can name key_file too.
        if key_file is None:
            configured = get_config()
            if hostname_matches(host, configured.cluster_host):
                release = release_credential(
                    CredentialTarget.for_config(configured),
                    config=configured,
                    sources=("config-field",),
                )
                # Only a released key path: a refusal (or a password the
                # gate releases instead) leaves the search to ~/.ssh.
                if release.key_path:
                    key_file = release.key_path
        existing_key = detect_working_ssh_key(
            host, user, port, key_files=[key_file] if key_file else ()
        )

        if existing_key:
            click.echo(f"✅ Found working SSH key: {existing_key}")
            click.echo("   No action needed. Use --force-refresh to generate new keys.")
            return
        else:
            click.echo("ℹ️  No existing working SSH keys found")

    # Get password securely
    click.echo("🔐 Enter your SSH password for initial authentication:")
    password = getpass.getpass("Password: ")

    if not password:
        click.echo("❌ Password is required for SSH key setup")
        raise SystemExit(1)

    click.echo()
    click.echo("🔧 Generating and deploying SSH keys...")

    try:
        # Setup SSH keys
        result = setup_ssh_keys(
            config,
            password=password,
            cluster_alias=alias,
            key_type=key_type,
            force_refresh=force_refresh,
        )

        # Clear password from memory
        password = None

        # Report results
        if result["success"]:
            click.echo("✅ SSH key setup completed successfully!")
            click.echo(f"   Private key: {result['key_path']}")
            click.echo(f"   Public key: {result['key_path']}.pub")

            if result["key_already_existed"]:
                click.echo("   Using existing working SSH key")
            else:
                click.echo("   Generated new SSH key")

            if result["key_deployed"]:
                click.echo("   Public key deployed to remote server")

            if result["connection_tested"]:
                click.echo("   Connection test successful")
            elif "connection_test_warning" in result["details"]:
                click.echo("   ⚠️  Connection test failed but key was deployed")
                click.echo("   The key may need time to propagate")

            if alias:
                click.echo(f"   SSH config updated for alias: {alias}")

            click.echo()
            click.echo("🎉 You can now use passwordless SSH authentication!")

        else:
            click.echo(f"❌ SSH key setup failed: {result['error']}")
            if result["details"]:
                click.echo("   Details:")
                for key, value in result["details"].items():
                    click.echo(f"     {key}: {value}")
            raise SystemExit(1)

    except Exception as e:
        click.echo(f"❌ Error during SSH key setup: {e}")
        raise SystemExit(1)


# Credential management commands
@cli.group()
def credentials():
    """Manage Clustrix credentials."""
    pass


@credentials.command("setup")
def credentials_setup():
    """Interactive credential setup wizard."""
    setup_credentials_interactive()


@credentials.command("list")
def credentials_list():
    """List available credentials (values masked)."""
    list_credentials_command()


@credentials.command("test")
def credentials_test():
    """Test all configured credentials; exit 1 unless every one works."""
    if not test_credentials_command():
        raise SystemExit(1)


@credentials.command("edit")
def credentials_edit():
    """Open credential file in editor."""
    edit_credentials_command()


@credentials.command("reset")
def credentials_reset():
    """Reset credential file to template."""
    reset_credentials_command()


if __name__ == "__main__":
    cli()
