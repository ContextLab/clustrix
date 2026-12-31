"""Profile management system for cluster configurations."""

import contextlib
import logging
import os
import shlex
import stat
import ssl
import time
import urllib.parse
import warnings
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Any, Tuple

try:
    import fcntl
except ImportError:  # Windows: msvcrt instead; see ProfileManager._store_lock
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # everywhere but Windows
    msvcrt = None  # type: ignore[assignment]
from dataclasses import asdict

from .config import (
    ClusterConfig,
    Settings,
    config_document,
    get_config_dir,
    read_settings,
    display_url,
    shown_key,
    store_document,
    strip_secret_fields,
    without_defaults,
    write_config_file_securely,
    write_text_securely,
)

logger = logging.getLogger(__name__)

#: Profile settings never forwarded to ``configure()`` when a profile is
#: applied, by the widget's Apply or by ``%clustrix config <profile>``. Both
#: weaken a check -- host-key verification, and which container image is
#: handed the HuggingFace token -- so selecting a profile does not set them.
#: They stay in the profile; setting them is done in code.
NOT_APPLIED_FROM_A_PROFILE = frozenset({"ssh_host_key_policy", "hf_image"})


#: The widest a clustrix-owned directory may be: the owner, nobody else.
#: Traversal alone is enough to reach a file inside by name even when the
#: directory cannot be listed, so the group and other bits all have to go.
PRIVATE_DIR_MODE = 0o700


def _warn_if_too_wide(path: Path) -> None:
    """Report an *existing* directory that other local users can enter.

    Reports; it does not change it. That is a reversal of the previous
    behaviour, which chmod-ed any clustrix-owned ancestor down to 0700, and
    the reversal is deliberate:

    * ``_clustrix_owned`` stopped at the configuration directory, so with
      ``CLUSTRIX_CONFIG_DIR=$HOME`` -- an entirely supported setting, and the
      documented answer for containers and CI images -- the directory it
      narrowed to 0700 was ``$HOME`` itself.
    * A configuration directory deliberately shared with a group, mode 0770
      on a shared research machine, was silently forced to 0700 and the
      group locked out of a directory the user had set up for them.

    Both are the same overreach. A directory clustrix created is clustrix's
    to mode; a directory that was already there belongs to whoever made it,
    and re-moding it is a decision only they can take. So the user is handed
    the exact command instead. Nothing is lost that they cannot get back in
    one line, and the files clustrix writes are 0600 in their own right --
    the directory mode is defence in depth, not the guarantee.

    ``$HOME`` and everything above it are not even mentioned: see
    :func:`_clustrix_owned`, which no longer yields them, because a warning
    that fires on every ordinary machine is one nobody reads.
    """
    if os.name == "nt":
        # Windows reports every directory as 0o777: access is decided by
        # ACLs, which st_mode does not show, so the mode says nothing about
        # who can reach the files and the warning would fire on every
        # directory on every Windows machine.
        return
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if not mode & ~PRIVATE_DIR_MODE:
        return
    warnings.warn(
        f"{path} is mode {oct(mode)}, which lets other local users reach the "
        f"files inside it by name. Configuration files, profiles and the "
        f".env credential file all live here. clustrix will not change the "
        f"mode of a directory it did not create -- run: "
        f"chmod {oct(PRIVATE_DIR_MODE)[2:]} {path}",
        stacklevel=3,
    )


def _mkdir_private(directory: Path) -> None:
    """Create ``directory`` and any missing parent, each mode 0700.

    ``Path.mkdir(parents=True, mode=0o700)`` applies the mode to the leaf
    only -- the parents are created with the default permissions, so
    ``~/.clustrix`` ended up 0755 while ``~/.clustrix/profiles`` under it
    was 0700. Profiles are the user's cluster coordinates and usernames;
    nothing under the clustrix config directory is other people's
    business. Each level is therefore created explicitly, and then
    ``chmod``-ed to exactly 0700 -- ``mkdir``'s mode argument is masked by
    the umask, so it guarantees nothing on its own. Under ``umask 0022`` a
    0700 request lands as 0755, and under ``umask 0200`` it lands as 0500,
    a directory clustrix cannot then write into: creating the parent that
    way made the very next ``mkdir`` fail with ``PermissionError``. The
    ``chmod`` has to happen level by level, before the child is attempted.

    Directories that already exist are reported rather than re-moded --
    they are not clustrix's to change. See :func:`_warn_if_too_wide`.
    """
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent

    created = set()
    for path in reversed(missing):
        # The literal is deliberate and must stay one: the static guard in
        # tests/unit/test_credential_file_permissions.py cannot verify a
        # mode it has to resolve a name to reach, so it rejects one. It is
        # the same value as PRIVATE_DIR_MODE below.
        path.mkdir(mode=0o700, exist_ok=True)
        # Ours, brand new, and empty: set the mode outright rather than
        # narrowing, and without a warning about a mode the umask chose.
        path.chmod(PRIVATE_DIR_MODE)
        created.add(path)

    for path in _clustrix_owned(directory):
        if path not in created:
            _warn_if_too_wide(path)


def _clustrix_owned(directory: Path):
    """``directory`` and the ancestors of it that are clustrix's concern.

    Ownership stops at the configuration directory: creating
    ``~/.clustrix/profiles`` is a reason to look at ``~/.clustrix``, and
    never a reason to look at ``$HOME``. A ``directory`` outside the
    configuration directory entirely -- ``ProfileManager(config_dir=...)``
    with somewhere of the caller's choosing -- yields only itself, since
    clustrix asked for that one leaf and nothing above it.

    ``$HOME`` and everything above it are excluded outright, and that is not
    the same rule as "stop at the configuration directory". The two coincide
    only while the configuration directory is *inside* ``$HOME``.
    ``CLUSTRIX_CONFIG_DIR=$HOME`` is supported and documented, and it made
    the configuration directory ``$HOME``: ``ProfileManager()`` then asked
    for ``$HOME/profiles``, this yielded ``$HOME``, and the caller chmod-ed
    the user's home directory from 0755 to 0700. A home directory is the
    user's, whatever any environment variable makes it also mean.
    """
    forbidden: set = set()
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        # No determinable home directory (a service account, a scrubbed
        # environment). Nothing can then be shown to be at or above it, so
        # the configuration-directory rule below is all there is.
        pass
    else:
        forbidden = {home, *home.parents}

    if directory in forbidden:
        return
    yield directory
    try:
        config_dir = get_config_dir().resolve()
        resolved = directory.resolve()
    except OSError:
        return
    if resolved in forbidden:
        return
    if resolved == config_dir or config_dir not in resolved.parents:
        return
    for parent in resolved.parents:
        if parent in forbidden:
            return
        yield parent
        if parent == config_dir:
            return


#: Top-level key an earlier development version wrote into the profile
#: store, recording per profile the configuration source it carried.
#: Read by :func:`clustrix.config.read_settings` and
#: :func:`adopt_profile_store`; never written by a save.


#: The command that confirms withheld profiles. Named by every message about
#: them, so it is written down once.
ADOPT_COMMAND = "clustrix adopt-profiles"


def _move_aside_once(path: Path, suffix: str) -> None:
    """Keep the store as it is now beside it, once: ``<name><suffix>``.

    Moved, not copied (``os.replace`` keeps the inode, so the bytes are
    neither read nor rewritten), and made owner-only. The caller writes the
    new store straight after, under the store's lock, having read what it
    needs first. An existing backup is kept -- it is the oldest, most
    original one -- and the store is then simply replaced.
    """
    backup = path.with_name(path.name + suffix)
    if not backup.exists():
        os.replace(path, backup)
        os.chmod(backup, 0o600)


#: Locked for the length of one read-merge-write. A file of its own,
#: because the store is replaced on every save and a lock held on the
#: old inode excludes nobody.
LOCK_FILENAME = ".profiles.lock"


@contextlib.contextmanager
def _locked_store(config_dir: Path) -> Iterator[None]:
    """Hold the store in ``config_dir`` for one read-merge-write, against
    other sessions.

    An advisory ``flock`` on an empty file beside the store; on Windows,
    which has no ``fcntl``, ``msvcrt.locking`` on the file's first byte.
    The file stays; the lock is released when the handle closes, so a
    crashed session leaves nothing held.

    Windows used to take no lock at all ("only as atomic as the interval
    between its read and its write"), and that interval lost work: four
    processes creating five profiles each on GitHub's Windows runner
    left ten of the twenty missing.
    """
    lock_path = config_dir / LOCK_FILENAME
    # Appending nothing creates the file 0600 if it is missing and never
    # replaces one that is there -- replacing it would hand a second
    # session a different inode to lock.
    write_text_securely(lock_path, "", append=True)
    with open(lock_path, "r") as handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
            return
        # LK_LOCK retries for about ten seconds and then raises; a save
        # waiting on another session's save waits for as long as it takes.
        # Locking past the end of a file is allowed, so the file stays
        # empty.
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                continue
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _withheld_refusal(name: str) -> ValueError:
    return ValueError(
        f"Profile '{name}' is saved but withheld: an earlier development "
        f"version of clustrix wrote it with no record of where it came from. "
        f"If you recognise it, run {ADOPT_COMMAND}; remove_profile('{name}') "
        f"discards it."
    )


def adopt_profile_store(store_path: Optional[str] = None) -> List[str]:
    """Say, once, that the withheld profiles in a store are yours.

    ``clustrix adopt-profiles`` runs this. A store an earlier development
    version of clustrix wrote may hold profiles with no record of where they
    came from -- an entry recorded ``unrecorded-provenance``, or any entry of
    a store in your configuration directory that predates
    ``clustrix.config.STORE_FORMAT_KEY``. Nothing says who put them
    there, and a profile a repository supplied was copied into that store by
    the very mutators users press, so they load without the settings only a
    trusted source may set (host, account, key, commands, directories) until
    you confirm them here. Check that you recognise every profile first.

    The store is rewritten in this clustrix's format with those entries as
    written -- read from disk here, under the store's lock: ``read_settings``
    hands them over in ``Settings.held_back`` and nothing anywhere keeps
    them in memory -- and no record, after the file as it was is kept
    beside it (``profiles.yml.before-adoption.bak``). An entry a record
    says came from an untrusted source is not withheld (the most
    restrictive record wins, ``clustrix.config.effective_trust()``): it
    lost what it may not set when it was read, and adopting cannot give it
    back.

    Returns the profiles confirmed, in file order; an empty list means the
    store withheld nothing and was left as it is.
    """
    if store_path is None:
        path = get_config_dir() / "profiles" / ProfileManager.STORE_FILENAME
    else:
        path = Path(store_path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"No profile store at {path}")

    with _locked_store(path.parent):
        settings = read_settings(path, found=True, report=False)
        if settings.shape != "profiles":
            raise ValueError(f"{path} does not contain a profile bundle")
        held = dict(settings.held_back)
        if not held:
            return []
        unusable = [str(name) for name, entry in settings.profiles if entry is None]
        if unusable:
            raise ValueError(
                f"{path} holds profiles that cannot be read "
                f"({', '.join(shown_key(n) for n in unusable)}); fix or remove them, then run "
                f"{ADOPT_COMMAND} again"
            )
        active = (settings.records or {}).get("active_profile")
        _move_aside_once(path, ".before-adoption.bak")
        write_config_file_securely(
            path, store_document(active, {**dict(settings.profiles), **held}, {})
        )
    return list(held)


class ProfileManager:
    """Manages cluster configuration profiles with save/load functionality."""

    def __init__(self, config_dir: Optional[str] = None):
        """Initialize ProfileManager with default or custom config directory.

        When ``config_dir`` is omitted, this defers to
        ``clustrix.config.get_config_dir()`` (a ``profiles`` subdirectory of
        it) rather than hardcoding ``~/.clustrix/profiles``. That keeps
        ``CLUSTRIX_CONFIG_DIR`` in effect for callers -- including the
        widget's default ``ProfileManager()`` -- so tests and containers
        never read or write a real user's ``~/.clustrix``.
        """
        if config_dir is None:
            self.config_dir = get_config_dir() / "profiles"
        else:
            self.config_dir = Path(config_dir).expanduser()
        try:
            _mkdir_private(self.config_dir)
        except OSError as e:
            # An unwritable config directory must not stop the widget from
            # opening. Profiles then live for the session only, and _persist
            # reports the same problem when it tries to save.
            warnings.warn(f"Cannot create profile directory {self.config_dir}: {e}")

        self.profiles: Dict[str, ClusterConfig] = {}
        self.active_profile: Optional[str] = None
        self._announced_dropped_secrets = False
        #: True while the store on disk holds something ``_restore`` could
        #: not read. ``_persist`` sets the file aside before writing over it.
        self._store_holds_unread_data = False
        #: The store as it stood the last time this manager read or wrote it
        #: (raw, per profile), and this manager's own profiles at that same
        #: moment (in the form they are saved in). Together they are the
        #: common ancestor ``_merge_from_disk`` needs to tell "another
        #: session changed this" from "I changed this".
        self._synced_disk: Dict[str, Any] = {}
        self._synced_ours: Dict[str, Any] = {}
        self._load_default_profiles()
        self._mark_synced({})
        self._restore()

    #: Starting points for each backend clustrix supports, so the dropdown is
    #: something to choose from rather than a single entry to edit. Each is a
    #: usable shape with sensible resources; the fields only the user can know
    #: -- host, username, namespace -- are deliberately blank, and the widget's
    #: validation names them before anything is submitted.
    #:
    #: These are templates: clone one, fill it in, and save.
    BUILTIN_PROFILES: Dict[str, Dict[str, Any]] = {
        "Local (all CPUs)": {
            # default_cores is left unset, as it is with no configuration at
            # all: a local loop uses every CPU this process may use, and the
            # widget's CPUs field opens empty (config._CoresNotGiven).
            "cluster_type": "local",
            "default_memory": "16GB",
            "default_time": "01:00:00",
        },
        "SLURM cluster": {
            "cluster_type": "slurm",
            "default_cores": 8,
            "default_memory": "32GB",
            "default_time": "02:00:00",
            "remote_work_dir": "~/.clustrix/jobs",
        },
        "SSH remote machine": {
            "cluster_type": "ssh",
            "default_cores": 4,
            "default_memory": "16GB",
            "default_time": "01:00:00",
            "remote_work_dir": "~/.clustrix/jobs",
        },
        "HuggingFace Jobs (CPU)": {
            "cluster_type": "huggingface",
            "hf_flavor": "cpu-basic",
            # A container is empty and lives for one job: only what the
            # function imports is installed, not this whole environment.
            "replicate_local_environment": False,
            "default_cores": 2,
            "default_memory": "8GB",
            "default_time": "01:00:00",
        },
        "HuggingFace Jobs (GPU)": {
            # hf_allow_gpu_flavors stays False: GPU flavors bill by the second,
            # so running one is an explicit decision, not a side effect of
            # picking a profile. Submitting without it fails with a message
            # saying exactly that.
            "cluster_type": "huggingface",
            "hf_flavor": "a10g-small",
            "hf_allow_gpu_flavors": False,
            "replicate_local_environment": False,
            "default_cores": 4,
            "default_memory": "16GB",
            "default_time": "01:00:00",
        },
    }

    #: Selected when the widget opens and nothing else is configured.
    DEFAULT_PROFILE = "Local (all CPUs)"

    def _load_default_profiles(self) -> None:
        """Install the built-in templates if no profiles exist yet."""
        if self.profiles:
            return
        for name, settings in self.BUILTIN_PROFILES.items():
            self.profiles[name] = ClusterConfig(**settings)
        self.active_profile = self.DEFAULT_PROFILE

    #: Where profiles live between sessions.
    STORE_FILENAME = "profiles.yml"

    @property
    def store_path(self) -> Path:
        return self.config_dir / self.STORE_FILENAME

    def _restore(self) -> None:
        """Reload profiles saved by an earlier session.

        Without this the profile system forgot everything on kernel restart:
        the built-in templates were re-seeded and anything the user had built
        was gone, which made the whole profile row feel like scratch space.
        A store that cannot be read must not stop the widget from opening, so
        the built-ins stand and the problem is reported rather than raised.

        **Nobody named this file.** It is discovered from ``config_dir``, so
        it carries the provenance of where it was found rather than
        ``explicit-file``: inside ``~/.clustrix`` the user put it there, and
        anywhere else -- a directory ``CLUSTRIX_CONFIG_DIR`` named, a
        directory a caller passed to ``ProfileManager`` -- it is ambient. A
        repository shipping an ``.envrc`` that sets ``CLUSTRIX_CONFIG_DIR``
        plus a ``profiles/profiles.yml`` under it needed no ``config.yml`` at
        all to choose ``cluster_host``, and until this said so the config came
        back marked ``runtime`` and the victim's exported ``SSH_PASSWORD``
        reached the repository's host.
        """
        if not self.store_path.exists():
            return
        problems: Dict[str, str] = {}
        try:
            loaded, raw_profiles, active, settings = self._read_bundle(
                str(self.store_path), found=True, problems=problems
            )
            withheld = [name for name, _ in settings.held_back]
            if not loaded:
                # Every saved profile is withheld: the templates stand, and
                # none may take a withheld profile's name.
                loaded = {
                    name: config
                    for name, config in self.profiles.items()
                    if name not in withheld
                }
            self._adopt(loaded, active)
            self._mark_synced(raw_profiles)
        except Exception as e:  # noqa: BLE001
            self._store_holds_unread_data = True
            warnings.warn(
                f"Could not read saved profiles from {self.store_path}: {e}. "
                "The built-in profiles are shown instead. The file has not "
                "been changed, and it will be moved aside to a .bak file "
                "next to it before any new profile is saved."
            )
            return
        if problems:
            # The readable profiles are loaded; the others exist only in the
            # file, so the file is still not safe to write over.
            self._store_holds_unread_data = True
            details = "; ".join(
                f"{shown_key(name)}: {why}" for name, why in problems.items()
            )
            warnings.warn(
                f"{len(problems)} saved profile(s) in {self.store_path} could "
                f"not be read and were skipped ({details}). The file has not "
                "been changed, and it will be moved aside to a .bak file "
                "next to it before any profile is saved."
            )
        if withheld:
            self._warn_withheld(withheld, self.store_path, "")
        self._convert_store(settings)

    @staticmethod
    def _warn_withheld(names: List[str], path: Path, option: str) -> None:
        warnings.warn(
            f"{len(names)} profile(s) in {path} "
            f"({', '.join(shown_key(n) for n in names)}) were "
            f"saved by an earlier development version of clustrix with no "
            f"record of where they came from, so they are not loaded: nothing "
            f"says who put them there. They stay in the file. If you "
            f"recognise every one, run: {ADOPT_COMMAND}{option}"
        )

    def _withheld_on_disk(self) -> Dict[str, Dict[str, Any]]:
        """The store's withheld entries, read from disk now; never kept.

        A store that could not be read is set aside before the next save
        (:meth:`_set_unread_store_aside`), withheld entries and all, so it
        has none to keep or to refuse names for.
        """
        if self._store_holds_unread_data or not self.store_path.exists():
            return {}
        settings = read_settings(str(self.store_path), found=True, report=False)
        return dict(settings.held_back)

    def _refuse_withheld_name(self, *names: Any) -> None:
        """A withheld profile's name is taken: a profile saved under it
        would replace an entry nobody has looked at."""
        withheld = self._withheld_on_disk()
        for name in names:
            if name in withheld:
                raise _withheld_refusal(name)

    def _convert_store(self, settings: Any) -> None:
        """Rewrite, once, a trusted store an earlier development version
        wrote, in this clustrix's format.

        Only when every profile in it loaded and nothing in it is unread,
        since anything else would be lost; the store as it was is then kept
        beside it (``profiles.yml.before-store-format-2.bak``). A store with
        an entry that could not be read is left as it is -- it is its own
        backup -- and moved aside, whole, before the next save
        (:meth:`_set_unread_store_aside`). What is written
        is what was read: the filtered profiles -- a record that said an
        untrusted source supplied one was applied at the read -- and each
        withheld entry as written, still marked (read again from disk by
        :meth:`save_to_file`), so the rewrite confirms nothing
        (:func:`adopt_profile_store` does). A store in an untrusted
        location is not rewritten: it is not clustrix's to change.
        """
        if settings.current_format or not settings.origin.trusted:
            return
        try:
            with self._store_lock():
                if self._store_holds_unread_data:
                    return
                withheld = self._withheld_on_disk()
                _move_aside_once(self.store_path, ".before-store-format-2.bak")
                self._write(self.store_path, withheld)
                self._mark_synced(self._raw_profiles(self.store_path))
        except OSError as e:
            # The profiles are loaded and filtered; only the rewrite is
            # missing, so it is tried again next time.
            logger.warning("Could not rewrite %s: %s", self.store_path, e)

    def _set_unread_store_aside(self) -> None:
        """Move a store ``_restore`` could not fully read out of the way.

        ``_persist`` writes what is in memory, and after a failed restore
        that is the built-in templates -- so the first mutation used to
        replace every profile the user had saved with six templates. One
        unknown key in one profile was enough. A file that could not be read
        is never written over: it is renamed, in place and with its mode, to
        a name that says what it is, and the user is told where it went.
        """
        stamp = time.strftime("%Y%m%dT%H%M%S")
        backup = self.store_path.with_name(
            f"{self.store_path.name}.unreadable-{stamp}.bak"
        )
        attempt = 1
        while backup.exists():
            attempt += 1
            backup = self.store_path.with_name(
                f"{self.store_path.name}.unreadable-{stamp}-{attempt}.bak"
            )
        os.replace(self.store_path, backup)
        self._store_holds_unread_data = False
        warnings.warn(
            f"{self.store_path} held profiles clustrix could not read, so it "
            f"was kept as {backup} rather than overwritten. Fix that file "
            "and copy it back to recover them."
        )

    @staticmethod
    def _persisted_form(config: ClusterConfig) -> Dict[str, Any]:
        """A profile as ``save_to_file`` writes it: fields, secrets left out."""
        return strip_secret_fields(asdict(config))

    def _mark_synced(self, raw_profiles: Dict[str, Any]) -> None:
        """Record that memory and the store agree as of now."""
        self._synced_disk = dict(raw_profiles)
        self._synced_ours = {
            name: self._persisted_form(config) for name, config in self.profiles.items()
        }

    LOCK_FILENAME = LOCK_FILENAME

    def _store_lock(self) -> Any:
        """Hold the store for one read-merge-write (:func:`_locked_store`)."""
        return _locked_store(self.config_dir)

    def _merge_from_disk(self) -> None:
        """Fold in what another session saved since this one last looked.

        Every manager holds the whole profile set in memory and ``_persist``
        writes the whole set, so with two notebooks open the last one to
        save silently erased whatever the other had created -- measured: two
        managers each create a profile, and a third sees only the second
        one's. This is a three-way merge against the state recorded by
        ``_mark_synced``. Per profile: a change made here wins; otherwise a
        change made on disk (an edit, an addition, a removal) is taken;
        where both sides changed the same profile, this session's version is
        kept, because it is the one in front of the user.
        """
        if not self.store_path.exists():
            return
        problems: Dict[str, str] = {}
        try:
            # Quiet: the restore already said what this store may not set.
            on_disk, raw_profiles, _, _ = self._read_bundle(
                str(self.store_path), found=True, problems=problems, report=False
            )
        except Exception as e:  # noqa: BLE001
            # Whatever is there now, this manager cannot read it -- so it is
            # set aside before the save, exactly as after a failed restore.
            self._store_holds_unread_data = True
            warnings.warn(
                f"{self.store_path} changed since this session read it and "
                f"can no longer be read ({e}); nothing from it was merged."
            )
            return
        if problems:
            self._store_holds_unread_data = True
        if raw_profiles == self._synced_disk:
            return

        merged: Dict[str, ClusterConfig] = {}
        for name in [*self.profiles, *(n for n in on_disk if n not in self.profiles)]:
            ours = self.profiles.get(name)
            ours_now = None if ours is None else self._persisted_form(ours)
            changed_here = ours_now != self._synced_ours.get(name)
            changed_on_disk = raw_profiles.get(name) != self._synced_disk.get(name)
            chosen = ours if changed_here or not changed_on_disk else on_disk.get(name)
            if chosen is not None:
                merged[name] = chosen
        if merged:
            self._adopt(merged, self.active_profile)

    def _persist(self, discard: Tuple[str, ...] = ()) -> None:
        """Write profiles out so the next session starts where this one left off.

        ``discard`` names withheld entries to leave out of the store.
        """
        try:
            with self._store_lock():
                self._merge_from_disk()
                if self._store_holds_unread_data and self.store_path.exists():
                    self._set_unread_store_aside()
                withheld = self._withheld_on_disk()
                for name in discard:
                    withheld.pop(name, None)
                self._write(self.store_path, withheld)
                self._mark_synced(self._raw_profiles(self.store_path))
        except Exception as e:  # noqa: BLE001
            warnings.warn(f"Could not save profiles to {self.store_path}: {e}")

    def _check_new_profile(self, name: Any, config: Any = None) -> None:
        """Refuse a profile that could not be saved or selected afterwards.

        An empty name is a dropdown entry nobody can see, and a ``dict`` in
        place of a ``ClusterConfig`` was accepted here and then failed inside
        every later ``_persist`` -- for every profile, not just that one.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A profile name must be a non-empty string")
        if config is not None and not isinstance(config, ClusterConfig):
            raise TypeError(
                f"Profile {name!r} must be a ClusterConfig, not "
                f"{type(config).__name__}; build one with ClusterConfig(**settings)"
            )

    def create_profile(self, name: str, config: ClusterConfig) -> None:
        """Create a new configuration profile."""
        self._check_new_profile(name, config)
        if name in self.profiles:
            raise ValueError(f"Profile '{name}' already exists")
        self._refuse_withheld_name(name)

        self.profiles[name] = config
        self.active_profile = name

        self._persist()

    def clone_profile(self, original_name: str, new_name: Optional[str] = None) -> str:
        """Clone an existing profile with a new name."""
        if original_name not in self.profiles:
            raise ValueError(f"Profile '{original_name}' does not exist")

        if new_name is None:
            # Auto-generate name
            base_name = f"{original_name} (copy)"
            counter = 1
            new_name = base_name
            withheld = self._withheld_on_disk()
            while new_name in self.profiles or new_name in withheld:
                new_name = f"{base_name} {counter}"
                counter += 1

        self._check_new_profile(new_name)
        if new_name in self.profiles:
            raise ValueError(f"Profile '{new_name}' already exists")
        self._refuse_withheld_name(new_name)

        # Create a copy of the config
        original_config = self.profiles[original_name]
        new_config = ClusterConfig(**asdict(original_config))

        self.profiles[new_name] = new_config
        self.active_profile = new_name
        self._persist()
        return new_name

    def remove_profile(self, name: str) -> None:
        """Remove a profile. Cannot remove if it's the only profile.

        A withheld profile (one ``clustrix adopt-profiles`` has not
        confirmed) is discarded from the store, unread.
        """
        if name not in self.profiles and name in self._withheld_on_disk():
            self._persist(discard=(name,))
            return
        if len(self.profiles) <= 1:
            raise ValueError("Cannot remove the last remaining profile")

        if name not in self.profiles:
            raise ValueError(f"Profile '{name}' does not exist")

        del self.profiles[name]

        # Update active profile if necessary
        if self.active_profile == name:
            self.active_profile = next(iter(self.profiles.keys()))

        self._persist()

    def load_profile(self, name: str) -> ClusterConfig:
        """Return a profile by name.

        Reading a profile does not select it. It used to: `load_profile` set
        `active_profile` as a side effect, so merely inspecting profiles in a
        loop left the last one inspected marked active. Use
        `set_active_profile` to switch.
        """
        if name not in self.profiles:
            raise ValueError(f"Profile '{name}' does not exist")

        return self.profiles[name]

    def save_profile(self, name: str, config: ClusterConfig) -> None:
        """Save/update a profile configuration."""
        self._check_new_profile(name, config)
        if name not in self.profiles:
            self._refuse_withheld_name(name)
        self.profiles[name] = config
        if self.active_profile is None:
            self.active_profile = name

        self._persist()

    def rename_profile(self, old_name: str, new_name: str) -> None:
        """Rename an existing profile."""
        if old_name not in self.profiles:
            self._refuse_withheld_name(old_name)
            raise ValueError(f"Profile '{old_name}' does not exist")

        self._check_new_profile(new_name)
        if new_name in self.profiles:
            raise ValueError(f"Profile '{new_name}' already exists")
        self._refuse_withheld_name(new_name)

        config = self.profiles.pop(old_name)
        self.profiles[new_name] = config

        if self.active_profile == old_name:
            self.active_profile = new_name

        self._persist()

    def get_profile_names(self) -> List[str]:
        """Get list of all profile names."""
        return list(self.profiles.keys())

    def get_active_profile(self) -> Optional[ClusterConfig]:
        """Get the currently active profile configuration."""
        if self.active_profile and self.active_profile in self.profiles:
            return self.profiles[self.active_profile]
        return None

    def set_active_profile(self, name: str) -> ClusterConfig:
        """Set the active profile and return its configuration."""
        if name not in self.profiles:
            raise ValueError(f"Profile '{name}' does not exist")

        self.active_profile = name
        self._persist()
        return self.profiles[name]

    def _announce_dropped_secrets(self, persisted: Dict[str, Any]) -> None:
        """Say once that credentials were left out of the file.

        Compares what is about to be written against what is held in
        memory. Warning once per manager rather than per save is the point:
        ``_persist()`` fires from seven mutators, so a per-save warning
        would be noise and would be filtered out, which is the same as not
        warning at all.

        A field is reported only when it holds something. An empty
        ``environment_variables`` mapping is dropped by
        ``strip_secret_fields`` like a populated one, and warning about the
        loss of nothing would fire for every profile ever saved -- a notice
        that always fires is one nobody reads.
        """
        if self._announced_dropped_secrets:
            return
        dropped = {
            field
            # Only the profiles being written: an export writes one, and every
            # other profile's settings were reported as dropped from it.
            for name, config in self.profiles.items()
            if name in persisted
            for field, value in without_defaults(asdict(config)).items()
            if value and field not in persisted[name]
        }
        if not dropped:
            return
        self._announced_dropped_secrets = True

        warnings.warn(
            "Profiles are not a credential store: "
            f"{', '.join(sorted(dropped))} were not written to disk and will "
            "not survive a restart. They still work for the rest of this "
            "session. To supply a password without writing it to disk, set "
            "password_env_var to the name of an environment variable holding "
            "it. environment_variables, gpu_requirements and venv_info are "
            "withheld for the same reason: their keys and values are yours, "
            "so clustrix cannot tell a setting from a token and does not "
            "guess.",
            stacklevel=3,
        )

    def save_to_file(self, filepath: str) -> None:
        """Save all profiles to a configuration file, owner-readable only.

        Written over the store itself, the store's withheld profiles are
        kept, as they are on disk and still marked; to any other file, only
        the profiles this manager holds.

        Two properties this deliberately shares with
        :meth:`clustrix.config.ClusterConfig.save_to_file`, because it used
        to have neither:

        **Mode.** The write goes through ``write_text_securely``, so the
        file is 0600 from the instant it exists. It used to be a plain
        ``open(..., "w")``, which under the default umask leaves the file
        0644 -- readable by every other local user (issue #111).

        **Secrets.** Passwords, tokens and API keys are dropped, with no
        ``include_secrets`` escape hatch, so a profile bundle can never
        hold a credential in plaintext. ``asdict(config)`` used to route
        straight around the filtering that ``ClusterConfig.save_to_file``
        applies, and wrote them.

        Dropping rather than offering an opt-in is the deliberate call,
        for three reasons:

        1. **Nobody asked for this write.** ``_persist()`` fires
           automatically from seven mutators -- creating, cloning,
           renaming, removing, saving, importing a profile, or merely
           switching the active one. ``include_secrets=True`` on
           ``ClusterConfig.save_to_file`` is a considered act by a caller
           who named a path; there is no equivalent moment here at which
           a user could consent to their password being written out.
        2. **One file, every profile.** ``profiles.yml`` is a bulk store,
           so a single leak is as many credentials as the user has hosts.
        3. **There is a supported channel.** ``password_env_var`` (kept:
           it names a variable, it is not itself a secret) is how a
           credential is meant to reach clustrix without being written to
           disk -- see ``CLAUDE.md``.

        The cost is bounded and in-memory only: a secret set on a profile
        stays usable for the rest of the session, it simply does not
        survive a restart. That is the intended trade, and it is said out
        loud once per session rather than happening silently -- discarding
        something the user typed without telling them would be its own
        surprise.
        """
        path = Path(filepath)
        self._write(path, self._withheld_on_disk() if path == self.store_path else {})

    def _write(self, path: Path, withheld: Dict[str, Dict[str, Any]]) -> None:
        """:meth:`save_to_file`, with ``withheld`` -- the store's withheld
        entries, read from disk by the caller -- written back as they are."""
        # No record of where a profile came from: none is needed, because
        # nothing a source clustrix does not trust set is ever in a profile
        # -- it was removed when the file was read. Withheld profiles are
        # not in memory at all; their entries go back as they are on disk.
        profiles = {
            name: strip_secret_fields(asdict(config))
            for name, config in self.profiles.items()
        }
        self._announce_dropped_secrets(profiles)
        withheld = {
            name: strip_secret_fields(entry) for name, entry in withheld.items()
        }
        taken = sorted(set(withheld) & set(profiles))
        if taken:
            # Every mutator refuses these names; only a concurrent writer
            # could get here, and neither entry is dropped for the other.
            raise _withheld_refusal(taken[0])
        write_config_file_securely(
            path, store_document(self.active_profile, profiles, withheld)
        )

    def load_from_file(
        self,
        filepath: str,
        *,
        found: bool = False,
        problems: Optional[Dict[str, str]] = None,
    ) -> None:
        """Replace the current profiles with those in `filepath`.

        Built either way or not at all. This used to clear self.profiles and
        then populate it entry by entry, so a single unreadable profile left
        the manager holding a partial set with the built-in templates gone and
        active_profile naming something that no longer existed.

        Where the file came from is ``clustrix.config.classify``'s answer,
        through ``read_settings``: ``found`` is False for a path a caller
        named and True for a file clustrix found itself -- the store
        ``_restore`` reads, or one the widget's Load offers.

        ``problems``, when given, turns a profile that cannot be built from
        a failure of the whole load into an entry in that mapping (name to
        reason) and the rest are loaded. ``_restore`` passes it, so one
        profile written by a newer clustrix does not hide the others; a
        caller who does not pass it keeps the all-or-nothing behaviour.
        """
        loaded, _, active, settings = self._read_bundle(
            filepath, found=found, problems=problems
        )
        withheld = [name for name, _ in settings.held_back]
        where = str(settings.origin.path or filepath)
        adopt = f"{ADOPT_COMMAND} --store {shlex.quote(where)}"
        if not loaded:
            # Every profile in it is withheld: replacing this manager's
            # profiles with none would leave nothing to show or select.
            raise ValueError(
                f"{where} holds only profiles saved by an earlier development "
                f"version of clustrix with no record of where they came from "
                f"({', '.join(shown_key(n) for n in withheld)}), so none was loaded. If you "
                f"recognise every one, run: {adopt}"
            )
        self._adopt(loaded, active)
        if withheld:
            self._warn_withheld(withheld, Path(where), f" --store {shlex.quote(where)}")

    def _adopt(self, loaded: Dict[str, ClusterConfig], active: Any) -> None:
        """Make ``loaded`` the profile set. Swapped in whole, never piecemeal."""
        self.profiles = loaded
        # An active profile naming something absent would make
        # get_active_profile() return None for the rest of the session.
        self.active_profile = (
            active if active in self.profiles else next(iter(self.profiles), None)
        )

    @staticmethod
    def _read_document(
        filepath: str, *, found: bool, report: bool = True
    ) -> Dict[str, Any]:
        """The parsed bundle at ``filepath``: a mapping, or an error."""
        return ProfileManager._bundle_document(
            read_settings(filepath, found=found, report=report).document,
            filepath,
        )

    @staticmethod
    def _bundle_document(data: Any, filepath: str) -> Dict[str, Any]:
        """``data`` checked to be a bundle: a mapping with a ``profiles``
        mapping, or an error naming ``filepath``."""
        if not isinstance(data, dict):
            raise ValueError(f"{filepath} does not contain a profile bundle")
        profiles_section = data.get("profiles") or {}
        if not isinstance(profiles_section, dict):
            raise ValueError(f"'profiles' in {filepath} is not a mapping")
        data["profiles"] = profiles_section
        return data

    def _raw_profiles(self, filepath: Path) -> Dict[str, Any]:
        """The ``profiles`` mapping of the store, exactly as it is on disk."""
        # Bookkeeping after a save: the store this session just wrote,
        # filtered like any read of it, and warned about only at restore.
        return dict(
            self._read_document(str(filepath), found=True, report=False)["profiles"]
        )

    def _read_bundle(
        self,
        filepath: str,
        *,
        found: bool,
        problems: Optional[Dict[str, str]] = None,
        report: bool = True,
    ) -> Tuple[Dict[str, ClusterConfig], Dict[str, Any], Any, Settings]:
        """Build every profile in ``filepath`` without touching this manager.

        Returns the profiles, the canonical ``profiles`` mapping they were
        built from, the bundle's ``active_profile`` and what
        ``read_settings`` read. See :meth:`load_from_file` for ``found`` and
        ``problems``.
        """
        settings = read_settings(filepath, found=found, report=report)
        filepath = str(settings.origin.path or filepath)
        data = self._bundle_document(settings.document, filepath)

        loaded: Dict[str, ClusterConfig] = {}
        profiles_section = data["profiles"]
        for name, config_dict in profiles_section.items():
            try:
                if not isinstance(name, str) or not name.strip():
                    # YAML reads an unquoted `on:` as True and `2:` as 2. A
                    # profile keyed by a non-string cannot be shown in a
                    # menu or named in a command, and adopting one as the
                    # active profile left every later session unable to
                    # open the widget until the file was edited by hand.
                    raise ValueError(
                        f"Profile name {name!r} in {filepath} is not text; "
                        "quote it in the file"
                    )
                if not isinstance(config_dict, dict):
                    raise ValueError(f"Profile {name!r} in {filepath} is not a mapping")
                loaded[name] = ClusterConfig.from_file_content(
                    config_dict, origin=f"Profile {name!r} in {filepath}"
                )
            except (TypeError, ValueError) as e:
                if problems is None:
                    raise
                problems[str(name)] = str(e)

        if not loaded and not settings.held_back:
            raise ValueError(f"{filepath} contains no profiles")

        return loaded, dict(profiles_section), data.get("active_profile"), settings

    def export_profile(self, profile_name: str, filepath: str) -> None:
        """Export a single profile to a file, owner-readable only.

        Same two rules as :meth:`save_to_file`, and for a stronger reason:
        an exported profile is a file made to be sent to a colleague or
        committed to a repository, which is the last place a password
        should be.

        Both rules come from :func:`clustrix.config.config_document`.
        """
        if profile_name not in self.profiles:
            raise ValueError(f"Profile '{profile_name}' does not exist")

        config_data = config_document(self.profiles[profile_name])
        self._announce_dropped_secrets({profile_name: config_data})
        write_config_file_securely(Path(filepath), config_data)

    def import_profile(
        self,
        filepath: str,
        profile_name: Optional[str] = None,
        *,
        sha256: Optional[str] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> str:
        """Import a single profile from a file or an ``https://`` URL.

        A URL or a file is read by ``clustrix.config.read_settings``
        (``sha256`` and ``ssl_context`` are passed to it). Without ``sha256``
        a URL is untrusted: the settings only a trusted source may set, the
        host included, are removed with a warning. With it, the bytes must
        have that digest and the profile is the caller's, as from
        ``configure()``. For a file, ``sha256`` is checked the same way.

        The name defaults to the file's (or the URL path's) stem. A profile
        of that name is replaced by the import only when it holds every
        setting the file makes, and nothing else but defaults -- so importing the same file again, as re-running
        a notebook does, does not add a copy each time, and an import never
        overwrites a setting somebody made. Otherwise a free name is made by
        adding `` (1)``, `` (2)``...
        """
        # Never a constant here, or ``import_profile("clustrix.yml")`` is
        # trusted: the source is the classifier's, through the one reader.
        settings = read_settings(
            filepath,
            found=False,
            sha256=sha256,
            ssl_context=ssl_context,
            allow_url=True,
        )
        config_dict: Any = settings.document
        read_from = settings.origin.path
        if read_from is None:
            stem = Path(urllib.parse.urlsplit(filepath).path).stem
            origin = display_url(filepath)
        else:
            stem = read_from.stem
            origin = filepath

        config = ClusterConfig.from_file_content(config_dict, origin=origin)

        if profile_name is None:
            profile_name = stem or "Imported"
        self._check_new_profile(profile_name)

        original_name = profile_name
        counter = 1
        withheld = self._withheld_on_disk()
        while profile_name in withheld or (
            profile_name in self.profiles
            and not self._holds_the_same(
                self.profiles[profile_name], config, config_dict
            )
        ):
            profile_name = f"{original_name} ({counter})"
            counter += 1

        self.profiles[profile_name] = config
        self.active_profile = profile_name

        self._persist()
        return profile_name

    def _holds_the_same(
        self, existing: ClusterConfig, config: ClusterConfig, document: Any
    ) -> bool:
        """Whether replacing ``existing`` with ``config`` loses nothing:
        they agree on every setting ``document`` makes, and every other
        setting of ``existing`` is its default. Compared as saved, so
        secrets are not compared."""
        old, new = self._persisted_form(existing), self._persisted_form(config)
        defaults = self._persisted_form(ClusterConfig())
        return all(
            old.get(key) == (new.get(key) if key in document else defaults.get(key))
            for key in old
        )
