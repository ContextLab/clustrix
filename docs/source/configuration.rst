.. _configuration:

Configuration
=============

Every setting Clustrix has lives on one dataclass, ``clustrix.config.ClusterConfig``,
and there is exactly one instance of it per process. This page covers all of
the fields on that dataclass: what each one actually does, what its real
default is, and -- for the ones that read like settings but change nothing --
that it is inert.

Defaults quoted here were read out of the dataclass, and the field list was
checked the same way.
Concretely, every name returned by ``dataclasses.fields(ClusterConfig)``
appears somewhere below, either with an effect or in the table of fields that
have none.

.. contents:: On this page
   :local:
   :depth: 2


Where configuration comes from
------------------------------

**On first use.** ``import clustrix`` reads no files. The first call that
actually needs the configuration -- ``get_config()``, ``configure()``,
``save_config()``, or anything inside clustrix that reaches them -- triggers a
one-time search of these paths, in order, stopping at the first that exists:

1. ``<config dir>/config.yml``
2. ``<config dir>/config.yaml``
3. ``<config dir>/config.json``
4. ``./clustrix.yml``
5. ``./clustrix.yaml``
6. ``./clustrix.json``

``<config dir>`` is ``~/.clustrix``, unless ``CLUSTRIX_CONFIG_DIR`` is set, in
which case it is that (expanded).

The search is deferred so that importing the library reads neither your home
directory nor your working directory before you have asked it for anything,
and an unreadable ``~/.clustrix`` cannot make ``import clustrix`` raise
``PermissionError``. The singleton itself is built at import; only the file
read waits.

A candidate that **cannot be examined at all** -- an unreadable directory, a
dead automount -- is logged at ``WARNING`` and the search moves on to the next
one.

A candidate that **is found and then fails to load** -- malformed YAML, a
misspelled setting -- raises ``clustrix.config.ConfigFileError``. It is not
skipped: skipping it would leave the process running on built-in defaults
while you believed your file was in force; a ``cluster_host`` that never took effect
means the job runs somewhere other than where you said. Fix the file, move it
aside, or call ``clustrix.config.load_config(path)`` with a different one --
an explicit load replaces the configuration and supersedes the search.

Note item 4: a ``clustrix.yml`` in the current working directory is picked up
automatically, at first use. Changing directory afterwards does not reload it.

**One file, not a merge.** The search adopts the first file that exists and
reads no other: a personal ``~/.clustrix/config.yml`` and a lab's committed
``./clustrix.yml`` are not combined field by field, so with both present the
lab file has no effect at all. Each existing file that was not read is logged
at ``WARNING`` (``Not reading ./clustrix.yml: clustrix uses only the first
configuration file it finds, and ~/.clustrix/config.yml came first``), and the
file that was read is logged at ``INFO``. To use the lab file's settings, copy
what you need into the file that is read, or load the lab file explicitly with
``clustrix.config.load_config(path)``, which replaces the configuration
wholesale (the trust rules below still apply to it). Layering one file under
another is tracked in
`#187 <https://github.com/ContextLab/clustrix/issues/187>`_.

.. warning::

   **Items 4-6 are not trusted with your credentials.** Nobody chooses a
   working-directory configuration file by being in the directory --
   ``git clone`` followed by ``cd`` is the whole of what it takes for a
   repository to supply one, and it usually wins outright, because
   ``~/.clustrix/clustrix.yml`` is not in this list at all (``config.yml``
   is). Adopting one therefore emits a ``UserWarning`` naming the file, and
   what such a file may set is limited.

   These are **removed** when the file is read, each group with a
   ``UserWarning`` that names them and why: ``cluster_host``,
   ``cluster_packages``, ``venv_post_install_commands``, ``module_loads``,
   ``pre_execution_commands``, ``environment_variables``,
   ``plain_environment_variables`` (they run commands or set the
   environment of your jobs), the HuggingFace account settings, and
   ``remote_work_dir`` (reset to ``~/.clustrix/jobs``), and the connection
   settings ``username``, ``cluster_port``, ``key_file``, ``password``,
   ``use_env_password``, ``password_env_var``, ``ssh_host_key_policy`` and
   ``hf_image`` (``config.CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
   one warning each, naming where to set it instead). Partition, resources
   and the rest take effect.

   Name the host and the connection settings yourself: in
   ``clustrix.configure(cluster_host=...)``, in ``~/.clustrix/config.yml``,
   or in a file you load with ``clustrix.config.load_config(path)``. A
   credential stored in ``~/.clustrix/.env`` that names no host is offered
   to the configuration's ``cluster_host`` and to no other host;
   ``SSH_HOST`` beside the secret (``SSH_PASSWORD`` or
   ``SSH_PRIVATE_KEY_PATH``) names the one host it is for. ``SSH_HOST``
   counts only in ``~/.clustrix/.env``: under ``CLUSTRIX_CONFIG_DIR`` the
   ``.env`` in the redirected directory still supplies secrets, but its
   ``SSH_HOST`` only restricts them -- they go to no other host, and to
   that one only when it is the configuration's ``cluster_host``. Under a
   redirect ``~/.clustrix/.env`` is read first.

   **Items 1-3 are trusted only while** ``<config dir>`` **is**
   ``~/.clustrix`` **or a directory** ``~/.clustrix`` **lists.**
   The reason to trust them is that putting a file in your own
   ``~/.clustrix`` is something you did; that reason does not survive the
   *directory* being named by ``CLUSTRIX_CONFIG_DIR``, because an
   environment variable is inherited from whatever started the process and a
   repository-shipped ``.envrc``, ``Makefile`` or devcontainer definition
   sets one for every command run inside the checkout. (``HOME`` is
   different: **the process environment is trusted -- whoever sets** ``HOME``
   **chooses the configuration**, because it decides which ``~/.clustrix``
   is read, just as whoever sets ``PATH`` or ``PYTHONPATH`` chooses what
   runs. ``CLUSTRIX_CONFIG_DIR`` chooses where configuration is read and
   written, and a directory it names is trusted only when that
   ``~/.clustrix`` lists it. clustrix never sets either variable, or any
   other, from what it reads: a ``.env`` is read, not exported.) Neither the owner nor
   the mode of the directory tells the two apart -- a clone's files are
   yours and mode 0644 like any checkout -- so the record that does is one
   the clone cannot write: ``~/.clustrix/trusted_config_dirs.json``, a JSON
   array recording each directory's resolved absolute path and its identity
   (``st_dev``, ``st_ino``), written 0600 (in a directory created 0700) by

   .. code-block:: console

      $ clustrix trust-config-dir /path/to/your/config-dir
      $ clustrix trust-config-dir --remove /path/to/your/config-dir

   (see :ref:`cli`). The command never writes into the directory it lists,
   and refuses ``/``, ``$HOME`` and any directory containing ``$HOME``, and
   a path with whitespace around it or any part of it or a control or
   line-separator character. It also refuses a directory another user owns,
   or that everyone, or a group other than your private group, can write
   to: every file in a listed directory is trusted as yours, so one another
   user could put there would be too. Listing also warns about any file
   already directly in it, or in its ``profiles/``, that fails the same
   rule. The same rule is checked again on every read of a trusted file,
   for ``~/.clustrix`` as well as a listed directory, and for the file as
   well as its directory: a directory or file that has since become
   writable by others is refused, and the message names the fix (for
   example ``chmod go-w ~/.clustrix``). A directory made with the default
   umask (022, or 002 with a private group) passes.

   *Your private group* is your primary group when it is named as you are,
   lists no members, and is no other account's primary group as
   ``getent passwd`` (Python's ``pwd.getpwall``) enumerates them; accounts
   a directory service (LDAP, Active Directory) does not enumerate are not
   seen. *Access control lists* are evaluated too: on macOS the extended
   ACL (``chmod +a``), refused when any ``allow`` entry gives someone other
   than you ``write``/``add_file``, ``append``/``add_subdirectory``,
   ``delete_child``, ``writesecurity`` or ``chown`` (remove it with
   ``chmod -N``); on Linux ``system.posix_acl_access`` (a write for a named
   user other than you, the owning group, a named group or others -- the
   private group excuses nothing here) and ``system.nfs4_acl`` (an
   ``ALLOW`` entry with a write bit for anyone but ``OWNER@``, or
   ``GROUP@`` unless the group is your private group), removed with
   ``setfacl -b``; ``system.posix_acl_default`` is judged like the access
   ACL, and the three are read directly, whether or not ``listxattr`` names
   them. On macOS an inheritable or inherited ``allow`` entry
   (``file_inherit``, ``directory_inherit``, ``inherited``) counts like any
   other. On a university cluster's NFS home and in a Docker container's
   overlay home, ``~/.clustrix`` was trusted, a listed directory beside it
   was refused, and on NFS a group-writable ``~/.clustrix`` whose group
   every cluster user is in was refused (``docs/evidence/config-directory-trust.txt``).

   *What this protects against.* No other unprivileged account on the
   machine can put or change a file in a trusted configuration directory,
   judged on the open directory and file: owner, mode bits, and the access
   control list entries clustrix can read. It does not protect against
   root, the administrators of a file server or container host, or anyone
   who can already write elsewhere in your home directory.

   .. list-table:: Out of scope
      :header-rows: 1
      :widths: 40 60

      * - Not checked
        - Why
      * - root, and a file server's or container host's administrators
        - They can change any file; no check made from your account stops them.
      * - Anyone who can write elsewhere in ``$HOME``
        - They can already change your shell start-up files.
      * - The filesystem and mount flags of ``~/.clustrix``
        - clustrix does not claim to be stronger than the home directory it
          lives in (the ``~/.ssh`` standard): an NFS home or a container's
          root holds a trusted configuration.
      * - ACLs of directories above the trusted one
        - Only the directory and the file read are judged.

   *Two tiers.* ``~/.clustrix`` (by identity) is held to the standard
   ``~/.ssh`` is: refused for another owner, for the mode bits, or for an
   access control list entry clustrix reads that grants someone else a
   write -- and nothing else, so it works on an NFS home directory or in a
   container. A listed directory is refused for all of that and also
   wherever clustrix cannot rule a write out: an access control list it
   cannot read, or of a kind it does not read (any other Linux ``system.*``
   attribute: ``system.richacl``, ``system.cifs_acl``,
   ``system.nfs4_acl_xdr``, ...), or a filesystem whose permissions are not
   only its mode bits. On Linux the filesystem must be ext2/ext3/ext4, xfs,
   btrfs, tmpfs or f2fs (``fstatfs``' ``f_type``); NFS, CIFS/SMB, GPFS, ZFS,
   overlay (a container's root), FUSE, vfat and anything that cannot be
   identified are refused. On macOS the filesystem must be APFS or HFS+,
   local, and must not ignore ownership (a removable or ``-owners off``
   volume, on which every file appears to be yours). The message says to
   keep that configuration in ``~/.clustrix``. Every entry of every access
   control list is read, so an entry that cannot be read never hides a
   later grant; and a macOS ACL that was returned but cannot be parsed is
   refused in both tiers, since it exists and what it allows is unknown.
   The tier is decided from the directory as opened (its device and inode
   against ``~/.clustrix``'s), not from how its path is spelled. ACLs on
   other platforms, and the ACLs of directories *above* the trusted one,
   are not evaluated. On Windows nothing is evaluated: ``~/.clustrix`` is
   trusted, and a directory cannot be listed ("its permissions are not
   evaluated on Windows; keep this configuration in ~/.clustrix").
   ``~/.clustrix`` or its ``profiles/`` being a junction is refused.

   The list itself, ``~/.clustrix/trusted_config_dirs.json``, grants only
   while it and ``~/.clustrix`` are yours alone by ``~/.clustrix``'s rule: it is
   read through ``~/.clustrix``'s descriptor without following a symlink,
   and otherwise no listed directory is trusted, with a warning naming the
   fix. (Files in the listed directories are still not trusted as ordinary
   files elsewhere.) ``clustrix trust-config-dir``, adding or removing,
   refuses to rewrite such a list, so what another user put in it is never
   rewritten as yours: review or remove the file, then list your
   directories again. A fix is printed as a command only when the path can be
   shown as it is; a name with a control character is shown escaped, with
   the advice to rename or remove it.

   A listed directory counts only while its path
   still reaches that same directory, by identity: a directory listed inside
   a repository that a ``git pull`` replaces -- with another directory, a
   symlink, or by turning a parent into one -- stops counting, with a
   warning saying to run the command again, and so does an entry written by
   an older clustrix without the identity. A file trusted because of the
   directory it is in is read *from that directory*: clustrix opens the
   directory, checks its identity again on the open descriptor, and opens
   the file beneath it without following a symlink, so renaming the
   directory or the file between the check and the read cannot put other
   bytes in their place. Only a file directly in ``~/.clustrix`` or a
   listed directory, or in the real (not symlinked) ``profiles/`` directly
   in one, is trusted for where it is. Any other file in or beneath one of
   them, or beneath the configuration directory -- a subdirectory, a
   symlinked ``profiles/``, a listed directory that has been replaced (even
   inside another listed one) -- is untrusted (``redirected-config-dir``),
   even when you name it in a call. Spellings are
   compared by identity and also casefolded and Unicode-normalised, so a
   path that does not exist yet, or one spelled in another case, is not
   let through. A listed entry counts as a configuration directory for the
   stricter rules (an old profile store needing adoption) whether or not
   it is still the directory listed, and a file trusted anywhere else is
   refused if, once opened, its directory turns out to be one of these.
   (Where Python cannot open a file relative to a
   directory -- Windows -- both identities are checked again after the read,
   and the read is refused if either changed; that narrows the window to
   the read itself rather than closing it.) Listing it vouches for that
   directory and its ``profiles/`` subdirectory only, and ``profiles/``
   (of a listed directory or of ``~/.clustrix``) only while it is a real
   directory inside it rather than a symlink: a file is trusted when the
   directory it is in is ``~/.clustrix``, a listed directory, or the
   ``profiles/`` of one, and never because a directory further up is listed -- that includes
   a ``.env``, whose ``SSH_HOST`` names a host only from such a directory.
   ``--remove`` matches the path as given, its resolved path, or (while it
   exists) the same directory under another name, and exits 1, printing the
   list, when nothing on the list matches.

   A listed directory loads everything, like ``~/.clustrix``. An **unlisted**
   one still loads, but without ``cluster_host`` and the connection settings
   listed above: each is removed with a ``UserWarning`` that names it and the
   command to run if the directory is yours. The rest of the file applies.
   The redirect itself is unchanged and still what you want in a container
   or on a shared machine; list the directory, or name the host in your own
   script as below.

   **What an untrusted file can set.** clustrix takes the host, port,
   username, key file, password settings, host-key policy, HuggingFace
   account and image, cluster commands, work directory and cache directories
   only from: your Python calls, ``~/.clustrix``, a directory you listed with
   ``clustrix trust-config-dir``, or a file you name (other than
   ``./clustrix.yml`` or a file in an unlisted ``$CLUSTRIX_CONFIG_DIR``). From
   any other file or URL they are discarded when read, with a warning, and
   are never saved. Other settings (partition, resources, backend) are still
   read from such files.

   The settings are removed from each settings mapping the file holds --
   the file itself, or each profile in a bundle -- before anything else sees
   them, so a profile *named* like a setting is filtered like any other. A
   file from such a location is also read without YAML anchors and aliases,
   and every configuration file, from anywhere, is refused if it uses a
   merge key (``<<``), nests more than 64 levels, holds more than 100,000
   values, or holds a set, a tuple, a timestamp or binary data. A
   ``profiles`` mapping beside any setting is refused rather than cut down.
   Each refusal names the file, the line and column, and the kind of
   problem -- never the text of the file.

   Because the host is gone at the read, nothing is recorded about it:
   naming the host yourself afterwards, in
   ``configure(cluster_host=...)`` or by typing it into the widget, is you
   choosing it, and set the port, account and key in the same call. So
   under ``CLUSTRIX_CONFIG_DIR`` this works:

   .. code-block:: python

      # cluster-required: needs an SSH host and a key
      import clustrix

      clustrix.configure(
          cluster_type="slurm",
          cluster_host="login.hpc.example.edu",
          username="me",
          key_file="~/.ssh/id_ed25519",
      )

   **A host vouches only for itself.** The settings an untrusted file may
   not set were removed when it was read, so naming the host with
   ``configure(cluster_host=...)`` brings none of them back. Set the port,
   account and key in the same call.

   **In the notebook widget**, typing your own hostname into the Host field
   and pressing Apply is you naming a host. A profile read from a file you
   did not choose has no host to select: the file's host was removed when
   it was read.

   **Nothing records where a setting came from.** A configuration or
   profile holds nothing an untrusted source set, so a save, an export or
   the profile store writes the settings and nothing about their source;
   ``config_sources``, ``profile_sources`` and ``settings_checked_at_read``
   keys an earlier development version wrote are applied when read
   (``config.effective_trust``, the one function that reads them; a
   profile's own record can only remove more than the store's says, never
   vouch for itself) and not
   written again. A profile store clustrix writes says ``store_format: 2``.

   Every way of reading a file -- the automatic search,
   ``load_config(path)``, ``ClusterConfig.load_from_file(path)``,
   ``ProfileManager.import_profile(path)`` or ``load_from_file(path)``, or
   the widget's ``load_url`` or Load -- classifies the path with one
   function (``config.classify``), and one function reads every such file,
   URL and ``.env`` (``config.read_settings``), so
   ``import_profile("clustrix.yml")`` is the working-directory file
   exactly as the search reads it. The path is expanded (``~``) and
   resolved once, and that one path is checked, read, hashed and
   classified. A named file anywhere inside an unlisted
   ``$CLUSTRIX_CONFIG_DIR`` -- its ``config.yml``, its profile store, any
   other file -- is untrusted too, and a file the widget's Load offers from
   its list is treated as one clustrix found. A file that two of these
   rules describe at once (a ``./clustrix.yml`` linked to the profile
   store) gets the stricter answer. For one file, no way of reading it is
   more trusted than another.

   **To adopt a project's configuration on purpose**, put the settings into
   ``~/.clustrix/config.yml`` *yourself*, list the directory with
   ``clustrix trust-config-dir``, or name the host in your own script as
   above.

   **A profile with no recorded source.** An earlier development version of
   clustrix wrote ``unrecorded-provenance`` for a profile whose source it did
   not know, and a profile store older still records nothing at all. Nothing
   says who put such a profile there -- a profile a repository supplied was
   copied into ``~/.clustrix`` by the very buttons users press -- and
   clustrix does not guess: working the source out from where the store sits
   would give ``~/.clustrix``, which is trusted, and so would protect nobody
   whose store had already been written into. Silence fails closed.

   So such a profile is **withheld**: it is not loaded, and a warning names
   it and the command below. It stays in the store exactly as written,
   still marked, through every save; no new profile can take its name, and
   ``ProfileManager.remove_profile(name)`` discards it unread. A profile the
   store records as coming from an untrusted source is not withheld: it
   loads without the settings only a trusted source may set.

   **After upgrading, run this once** if the warning names profiles you
   recognise -- every one of them; a profile you do not recognise is the
   thing this is protecting you from:

   .. code-block:: console

      $ clustrix adopt-profiles

   It rewrites the store (``~/.clustrix/profiles/profiles.yml``, or
   ``--store PATH``) with those profiles confirmed, keeping the file as it
   was beside it as ``profiles.yml.before-adoption.bak``. From Python:
   ``clustrix.adopt_profile_store()``. Adopting never gives back a setting
   a record said an untrusted source set. The first time clustrix opens a
   store it can read in full, it also rewrites it in its own format, keeping
   the original as ``profiles.yml.before-store-format-2.bak``.

   A store is recognised by what it holds and where, not by its name: a
   profile bundle without ``store_format: 2`` anywhere inside
   ``~/.clustrix``, the configuration directory or a listed directory --
   those ``.bak`` files included -- has its unrecorded profiles withheld
   however it is read, ``load_from_file(path)`` included.

   **What** ``load_config(path)`` **does and does not mean.** A file named
   in a call -- ``load_config(path)``, ``ClusterConfig.load_from_file``,
   ``ProfileManager.import_profile`` and ``load_from_file``, the widget's
   ``load_url`` -- is trusted, because the call is code
   you run, and that code could as easily call
   ``configure(cluster_host=...)`` itself: naming a path adds no power. What
   clustrix guards against is configuration *picked up without being asked
   for* -- a ``clustrix.yml`` in the working directory, a directory a
   repository's ``.envrc`` points ``CLUSTRIX_CONFIG_DIR`` at, a ``.env``, a
   bundle the widget finds, a URL. So ``./clustrix.yml`` (or a ``config.yml``
   in an unlisted ``CLUSTRIX_CONFIG_DIR``) stays untrusted even when named,
   to any of them and by any spelling of its path, since the search would
   read the same bytes.
   Trust is not a check on the contents: ``load_config`` on a file shipped
   under any other name trusts it. Point ``load_config`` at files you wrote.

**At runtime.** ``clustrix.configure(**kwargs)`` sets fields on the existing
instance. ``load_config(path)`` -- imported from ``clustrix.config``, not
re-exported at the package top level -- replaces the instance wholesale from a
file. Both reject unknown names rather than accepting them silently:

.. code-block:: python

   import clustrix

   try:
       clustrix.configure(cleanup_remote_files=True)
   except ValueError as exc:
       print(exc)

.. code-block:: text

   Unknown configuration parameter: cleanup_remote_files

``configure`` also checks types and ranges, and applies nothing when any
keyword is refused:

.. code-block:: python

   import clustrix

   before = clustrix.get_config().cluster_host
   for bad in ({"default_cores": "four"}, {"cluster_host": "h", "default_cores": 0}):
       try:
           clustrix.configure(**bad)
       except ValueError as exc:
           print(exc)
   print(clustrix.get_config().cluster_host == before)

.. code-block:: text

   default_cores='four' is not valid: expected int, got str.
   default_cores=0 is not valid: use a positive number of cores, or -1 for every core available.
   True

**From the command line.** ``clustrix config --option value`` and
``clustrix load file`` change the configuration and save it to
``<config dir>/config.yml``, item 1 of the search above, so the next process
starts from it. A save never writes a password, a token or
``environment_variables``, so when the file being replaced holds one, the
command writes it back if it is the value in use and otherwise refuses,
changing nothing and naming each setting that would be lost. See :doc:`cli`.

.. _config-from-a-url:

**From a URL.** ``load_config`` also takes an ``https://`` URL, and so do
``ProfileManager.import_profile`` and the notebook widget's
:meth:`~clustrix.ModernClustrixWidget.load_url`:

.. code-block:: python

   # cluster-required: fetches a file from the network
   from clustrix.config import load_config

   load_config("https://example.org/lab/clustrix.yml")

How it is fetched:

- Only ``https://``. ``http://`` and every other scheme are refused before
  anything is sent, and so is a URL holding a user name or password, a
  space, a control or a non-ASCII character (percent-encode it). Redirects
  are followed by clustrix, not urllib: at most five
  (``URL_CONFIG_MAX_REDIRECTS``), each only to another ``https://`` URL, and
  the body of a redirect is never read. The server's
  certificate is checked against the system's trusted certificates, or
  against the ``ssl.SSLContext`` passed as ``ssl_context=``.
- The whole fetch -- connecting, TLS, every redirect, every header and
  every byte -- must finish within 10 seconds in all
  (``clustrix.config.URL_CONFIG_TIMEOUT_SECONDS``); it runs on a worker
  thread whose connection is shut at the deadline, so a server that answers
  a byte at a time cannot hold it open. And a response larger
  than 256,000 bytes (``URL_CONFIG_MAX_BYTES``) is refused unread.
- A path ending in ``.json`` is parsed as JSON; anything else as YAML, with
  anchors and aliases refused, because an alias repeats a node without
  repeating its bytes and so slips past the size limit.
- Messages show the URL without its query or fragment, so a
  ``?token=...`` does not end up in a traceback.

In a notebook, ``clustrix.configurator("https://example.org/lab/clustrix.yml")``
opens the widget with that configuration in the form. The Result box names the
URL and the settings that were left out. Nothing is applied until **Apply** is
pressed. A file that cannot be fetched or read is reported in the Result box, and
the widget opens without it.

**A URL configuration is never trusted**, although you named it. A path
names bytes you hold; a URL names bytes whoever controls the server can
change between one run and the next, unseen. Its source is ``url``, one of
``clustrix.config.UNTRUSTED_CONFIG_SOURCES``, and a ``config_sources``
record in the document cannot change that. So, when it is read, these are
reset to their defaults, each named in a ``UserWarning``:

- ``hf_token``, ``hf_username``, ``hf_namespace``, ``hf_resource_group_id``,
  ``hf_data_repo``, ``hf_allow_gpu_flavors`` -- they choose whose Hugging Face account and
  repository your jobs and data go to and what hardware you are billed for;
- ``cluster_packages``, ``venv_post_install_commands``, ``module_loads``,
  ``pre_execution_commands``, ``environment_variables``,
  ``plain_environment_variables`` -- they become commands, or the
  environment of commands, run on the cluster under your account;
- ``remote_work_dir`` -- it holds the job scripts and environments that run
  as you;
- ``username``, ``cluster_port``, ``key_file``, ``password``,
  ``use_env_password``, ``password_env_var``, ``ssh_host_key_policy`` and
  ``hf_image`` -- they decide which account and key log in, whether host
  keys are verified and which container receives your Hugging Face token
  (see :ref:`untrusted-security-settings`).

``cluster_host`` is removed too. Everything else in it is used as written --
the backend, partition and resources among them. A URL configuration
therefore describes how to run, but not where to log in -- unless it is
pinned.

**Pinning a URL by its digest.** ``sha256=`` names the SHA-256 digest, in
hex, that the fetched bytes must have:

.. code-block:: python

   # cluster-required: fetches a file from the network
   load_config(
       "https://example.org/lab/clustrix.yml",
       sha256="b11d3f9a41b0e700c67bd1eda9826d80b4f75183a7b0ecd1d5ce85d18a2a33a1",
   )

A mismatch raises ``ValueError`` naming both digests and the URL, and
nothing is loaded. A match makes the configuration trusted, with source
``runtime``, the same as ``configure(...)``: nothing is reset, its host is
offered your key file and stored credentials, and ``ssh_host_key_policy``
and ``hf_image`` are honoured. The reasoning is that trust follows who chose
the content. Without a digest, whoever controls the server chose it; with
one, the digest in your own code fixes the content exactly, as if you had
pasted its text into the call. A ``config_sources`` record in a pinned
document is dropped as well. An ``hf_token`` or ``password`` in a pinned file
is used too, and everyone who can read the URL can read it. There is no other way to make a URL
configuration trusted. ``import_profile`` and
:meth:`~clustrix.ModernClustrixWidget.load_url` take ``sha256=`` too, as does
``clustrix.configurator``, and
``load_config`` and ``import_profile`` check it for a local path as well.

``load_config`` goes further and suggests the field you probably meant:

.. code-block:: text

   ValueError: bad.yml contains unknown setting(s): cleanup_remote_files
   (did you mean cleanup_on_success?)

**Per call.** The decorator takes ``cores``, ``memory``, ``time``,
``partition``, ``gpus``, ``parallel`` and ``async_submit``, and four extras:
``hf_flavor`` and ``hf_timeout`` (:ref:`decorator-extras`), ``data`` and
``no_data`` (:doc:`input_files`). ``cores``, ``memory``, ``time`` and
``partition`` override ``default_cores``, ``default_memory``,
``default_time`` and ``default_partition``. ``parallel=True`` divides the
function's loop (:doc:`parallel_loops`); no setting does. Any other keyword -- ``cluster_type``, ``queue``,
``hf_token`` or ``key_file`` among them -- is reported as having no effect;
``environment=`` raises. ``cluster_type=`` is also told where to set the
backend and where the call ran (``the backend is set with
clustrix.configure(cluster_type=...); this call ran on this machine
(cluster_type='local')``), and ``hf_flavor``/``hf_timeout`` on any other
backend are reported as ignored. See :doc:`api/decorator`.

**Effective precedence**

Settings are not layered file over file: only the one file the search adopts
is read (see *One file, not a merge* above).

1. ``@cluster(...)`` arguments.
2. ``clustrix.configure()`` / direct attribute assignment.
3. The configuration file found by the first-use search.
4. Dataclass defaults.

There is **no** general environment-variable layer. Nothing reads a
``CLUSTRIX_<FIELD>`` variable, and no environment variable assigns to a field
on ``ClusterConfig``. Documentation elsewhere that lists "environment
variables" as a general precedence level is describing something the code does
not do.

Clustrix does read the environment for other purposes. Those uses group as
follows, and not one of them writes to a configuration field.

*Where configuration lives.* ``CLUSTRIX_CONFIG_DIR`` chooses the directory
searched on first use and written by ``save_config``; unless
``clustrix trust-config-dir`` has listed it, the file found there does not
set the host or the connection settings (see the warning at the top of this
page). It is read at the moment
of the search, not at import, so setting it after ``import clustrix`` but
before the first ``get_config()`` still takes effect.

*What happens on import.* ``CLUSTRIX_AUTO_WIDGET`` displays the notebook
widget when clustrix is imported.

*Credentials.* Whatever name you put in ``password_env_var`` supplies an SSH
password. ``FlexibleCredentialManager`` -- the fallback used when neither
``key_file`` nor ``password`` is set -- reads ``SSH_HOST``, ``SSH_USERNAME``,
``SSH_PASSWORD``, ``SSH_PRIVATE_KEY_PATH``, ``SSH_PORT``, ``HF_TOKEN`` (or
``HUGGINGFACE_TOKEN``), ``HUGGINGFACE_USERNAME`` and ``HF_USERNAME``, from a
``.env`` file or from the process environment, and switches to its CI source
when ``GITHUB_ACTIONS`` is ``"true"``. A stored SSH credential goes to one
host and no other: if it sets ``SSH_HOST``, that host must be the one being
connected to; if it does not, ``cluster_host`` must have come from a source
you chose (see the warning above). ``SSH_HOST`` counts only when it is in the
``.env`` file, beside the secret it vouches for: an ``SSH_HOST`` exported in
the shell names no host, so a password from the environment goes only to a
``cluster_host`` you chose. The HuggingFace backend reads
``HF_TOKEN`` directly as well, and looks for the token
that ``hf auth login`` cached where ``huggingface_hub`` does (``HF_TOKEN_PATH``,
``HF_HOME``, ``XDG_CACHE_HOME``). The key-setup helper in ``auth_fallbacks`` has
its own list (``credential_release.HOST_NAMED_PASSWORD_VARIABLES`` and
``HOSTLESS_PASSWORD_VARIABLES``): ``CLUSTRIX_PASSWORD_<HOST>`` and
``CLUSTER_PASSWORD_<HOST>``, with the host name upper-cased and its dots
turned into underscores, for that host only; and ``CLUSTRIX_DEFAULT_PASSWORD``
and ``CLUSTER_PASSWORD``, which name no host and so are used only for a
``cluster_host`` you chose. A host name containing anything but letters,
digits, ``.`` and ``-`` names no variable, since ``hpc_example_edu`` and
``hpc.example.edu`` would spell the same one. There is no ``<HOST>_PASSWORD``
form: a suffix cannot tell a host from any other ``*_PASSWORD`` variable, and
a file naming the host ``db`` would have received ``DB_PASSWORD``. All of
these hand a credential to the authentication path; none of them writes to
``ClusterConfig``.

*Variables clustrix sets for its own remote code.* ``CLUSTRIX_PACKAGES``,
``CLUSTRIX_PAYLOAD`` and
``CLUSTRIX_HMAC_KEY`` are written into the HuggingFace container by the
submitter and read back by the program running inside it. All
three are job secrets, which other members of an organization cannot read. In other words,
these are an internal channel between the two halves of one
submission, and you do not set them yourself.

Reading and saving
~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from clustrix.config import ClusterConfig

   cfg = ClusterConfig(cluster_type="ssh", cluster_host="host.example.edu",
                       username="me", password="hunter2")
   print("password is masked in repr:", "hunter2" not in repr(cfg))

``__repr__`` masks secret-bearing fields as ``***`` so a token cannot land in a
traceback, a log line or a notebook cell.

``ClusterConfig.save_to_file`` and ``clustrix.config.save_config`` write with
mode 0600 -- applied via
``os.open``'s mode argument and re-applied with ``fchmod`` before any content
is written, so a newly created file never exists at wider permissions even
momentarily, and overwriting a pre-existing looser file also tightens it.
A file clustrix did not write may be wider: reading any configuration file
that holds a secret field (``password``, a token) while other users can read
it (any group or other permission bit) emits a ``UserWarning`` naming the
fields, the mode and ``chmod 600 <path>``. The value is never shown, and the
file is still read.
Secret-bearing fields are **omitted by default**; pass ``include_secrets=True``
to write them anyway. Which fields count as secret is derived from field
*names* (``secret``, ``token``, ``password``, ``api_key``, ``access_key``,
``*_key``, ``client_id``, ``tenant_id``, ``subscription_id``), so a newly added
credential field is covered automatically. ``environment_variables`` is
never written, whole: it is a mapping whose keys and values are yours, so
clustrix cannot tell a setting from a token and does not guess (the mapping
fields in ``config.UNCLASSIFIABLE_FIELDS``, with ``gpu_requirements`` and
``venv_info``). Put values that are not secret in
``plain_environment_variables``, which is saved.

A save writes only the settings whose value differs from ``ClusterConfig()``'s
(``config.without_defaults``), so a default that changes in a later release is
not kept in the file as somebody's choice. ``default_cores`` is the exception
in one direction: it is written when it was set, even to ``4``, and left out
when it was not, whatever it holds.

.. _config-files-from-0-1:

Files saved by clustrix 0.1
~~~~~~~~~~~~~~~~~~~~~~~~~~~

0.1.1's ``save_config`` wrote every field, defaults included, so a file it
saved carries the settings that have since been removed
(``conda_env_name``, ``python_executable``, ``local_parallel_threshold`` and
the rest of ``config.REMOVED_SAVED_SETTINGS``). No later save writes them.
A file holding any of them is read as 0.1's (``config._written_by_0_1``),
and three of 0.1.1's defaults in it are read as unset
(``config._without_0_1_defaults``):

``default_cores: 4``
   Read as not given. An ``ssh`` or ``slurm`` job still asks for 4 CPUs; a
   divided loop on this machine uses every CPU. Any other count in the file
   is used as written.

``remote_work_dir: /tmp/clustrix``
   Dropped, so the default ``~/.clustrix/jobs`` applies: jobs and their
   results go there instead. A warning names both directories:

   .. code-block:: text

      <file> was saved by clustrix 0.1 and carries its default remote_work_dir
      /tmp/clustrix, a directory every user of a host shares. It has been
      ignored: jobs go to ~/.clustrix/jobs. To keep a work directory, set
      remote_work_dir to one of your own.

   Any other ``remote_work_dir`` in the file is kept.

``cluster_type: slurm`` with no ``cluster_host``
   Dropped, so the backend is ``local``, and a call runs on this machine, as
   it did under 0.1. Without this a call would raise, because a ``slurm``
   configuration with no host has nowhere to send the job. With a
   ``cluster_host`` the ``slurm`` is kept. No warning is logged.

``api_key: null``, which every 0.1.1 file carries, is dropped; ``api_key``
set to anything else raises, as the other removed settings do. A file
without any removed setting is not read as 0.1's: ``default_cores: 4`` there
is a 4 somebody chose and caps a local loop.


Choosing a backend
------------------

.. list-table::
   :header-rows: 1
   :widths: 22 12 66

   * - Field
     - Default
     - Effect
   * - ``cluster_type``
     - ``"local"``
     - One of ``local``, ``ssh``, ``slurm``, ``huggingface``
       (``SUPPORTED_CLUSTER_TYPES``; see :doc:`backends`). Anything else raises a ``ValueError``
       that names the supported set. The default runs on this machine. A
       ``cluster_host`` given without a ``cluster_type`` -- in
       ``configure()``, a ``ClusterConfig`` or a file -- is refused, because
       the host would be ignored: say ``ssh`` or ``slurm``. An ``ssh`` or
       ``slurm`` configuration with no host raises ``ValueError`` when a
       decorated function is called -- see :ref:`execution-model`. PBS,
       SGE, Kubernetes and the cloud VM providers are not supported; see :ref:`removed-backends`. This is a
       *configuration* setting and not a ``@cluster`` keyword: passing
       ``@cluster(cluster_type=...)`` warns and has no effect.
   * - ``cluster_host``
     - ``None``
     - The SSH host. Required by ``ssh`` and ``slurm``; refused with
       ``local``; not used by ``huggingface``.
   * - ``cluster_port``
     - ``22``
     - Port passed to paramiko.
   * - ``prefer_local_parallel``
     - ``False``
     - Forces local execution even when a ``cluster_host`` is configured.

Connection and authentication
-----------------------------

.. list-table::
   :header-rows: 1
   :widths: 22 12 66

   * - Field
     - Default
     - Effect
   * - ``username``
     - ``None``
     - SSH username. Falls back to ``$USER``.
   * - ``key_file``
     - ``None``
     - Path to a private key. **Tried first**, before ``password``.
   * - ``password``
     - ``None``
     - Used only if ``key_file`` is unset. If both are unset, clustrix asks
       ``FlexibleCredentialManager`` (``.env``, environment, GitHub Actions),
       and failing that falls back to the SSH agent and default keys.
   * - ``use_env_password``
     - ``False``
     - Enables reading the password from ``password_env_var``.
   * - ``password_env_var``
     - ``""``
     - Name of the environment variable holding the password.
   * - ``ssh_host_key_policy``
     - ``"reject"``
     - ``"reject"`` refuses an unknown host key and prints the ``ssh-keyscan``
       command to add it. ``"auto_add"`` trusts unknown keys -- insecure, and
       never the default. Any other value raises at construction time.
       ``"auto_add"`` is honoured **only from a configuration you chose**;
       see :ref:`untrusted-security-settings` below.
   * - ``ssh_connect_timeout``
     - ``30``
     - Seconds paramiko waits to connect. The OS default is minutes, which
       turns an unreachable host into a hang rather than an error.

``ssh_port`` is not a field. ``configure(ssh_port=N)``,
``ClusterConfig(ssh_port=N)`` and an ``ssh_port`` key in a configuration
file are accepted as an alias for ``cluster_port``, with a
``DeprecationWarning``.

.. code-block:: python

   from clustrix.config import ClusterConfig

   try:
       ClusterConfig(ssh_host_key_policy="yolo")
   except ValueError as exc:
       print(exc)

.. code-block:: text

   Invalid ssh_host_key_policy='yolo'. Valid values are 'reject' (default,
   secure) or 'auto_add' (insecure, trusts unknown host keys automatically).


.. _untrusted-security-settings:

Settings an untrusted configuration may not make
------------------------------------------------

A configuration read from somewhere nobody chose -- a ``./clustrix.yml``
that arrived with a ``git clone``, a directory ``$CLUSTRIX_CONFIG_DIR`` was
pointed at that ``~/.clustrix`` does not list, a URL without ``sha256``, a
profile bundle the notebook widget found outside ``~/.clustrix``
(``config.UNTRUSTED_CONFIG_SOURCES``) -- may not choose the host, and the
settings below aim a secret or choose code that runs just as directly.
Each is removed when the file is read, with a warning that begins
``Ignoring <names> from the <source> configuration`` and names where to
set it instead, so no later rebuild of the configuration brings it back.
They are ``cluster_host`` and the settings listed in
``config.HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
``CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
``WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
``LOCAL_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`` (``local_cache_dir``,
where data packages are unpacked, and ``local_work_dir``) and
``CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``; all of them are
``config.SETTINGS_ONLY_A_TRUSTED_SOURCE``. Because of that, a secret that
names no host goes to a configuration's own ``cluster_host``, whichever
file the rest of the configuration came from, and to no other host.

``username``, ``cluster_port``, ``key_file``, ``password``, ``use_env_password``, ``password_env_var``
   They decide which account logs in, on which port, with which key or
   password. Set them with ``clustrix.configure(...)``, in
   ``~/.clustrix/config.yml``, or in a file you load with
   ``clustrix.load_config(path)``.

``ssh_host_key_policy``
   ``"auto_add"`` turns host key verification off. That is what stops a
   machine-in-the-middle, and it is *persistent*: the key is appended to
   your ``~/.ssh/known_hosts``, so the host stays trusted for every later
   process on the machine, clustrix's and your own ``ssh`` alike. From an
   untrusted configuration it is removed when the file is read, and host
   keys are verified.

``hf_image``
   A HuggingFace job hands its container your function, its arguments and
   the key its result is trusted by, as job secrets, so naming the image is
   naming who receives them. From an untrusted configuration it is removed when the file is
   read, and the compiled-in default image is used.

``cluster_packages``, ``venv_post_install_commands``, ``module_loads``, ``pre_execution_commands``, ``environment_variables``, ``plain_environment_variables``
   These become commands on the cluster under your account: packages and
   post-install commands in the environment build, module loads and
   pre-execution commands in the job script. The environment variables are
   exported before the job runs bash and Python, and some of them --
   ``BASH_ENV``, ``LD_PRELOAD``, ``PYTHONPATH``, ``PATH`` -- choose what code
   runs, so both variable settings are treated as commands too. From an
   untrusted configuration each is removed when the file is read, with a
   warning naming it, so no later rebuild of the configuration brings it
   back. The HuggingFace account settings (``hf_token``, ``hf_namespace``,
   ``hf_username``, ``hf_data_repo``, ``hf_allow_gpu_flavors``) are removed
   the same way.

``remote_work_dir``
   Job directories, the downloaded uv and Python (``tools/``) and both
   environments (``envs/``) live under it. The build refuses a ``tools/`` or
   ``envs/`` that is not your own and private, and the work directory itself
   is checked (:ref:`work-root-check`), but that check trusts an ACL it
   could not read. From an untrusted configuration it is always reset to
   ``~/.clustrix/jobs``, with a warning, and the job runs there.

See also :ref:`configuration from a URL <config-from-a-url>`.

A setting not named in this section is used as an untrusted configuration
wrote it -- the backend, partitions and resources, timeouts,
``replicate_local_environment``, ``excluded_packages`` and ``hf_flavor``
among them (a GPU flavor still needs ``hf_allow_gpu_flavors``) -- while the
credential rules above still decide whether anything stored is sent to the
host it names.

``ssh_host_key_policy`` and ``hf_image`` are never applied from a notebook
profile at all (``profile_manager.NOT_APPLIED_FROM_A_PROFILE``). The widget's
*Test connection*, *Run test job*, *Save* and *Apply*, and
``%clustrix config <profile>``, rebuild a configuration from a profile; the
rebuild keeps an untrusted profile's source, so what it may not set stays
refused.

In every case the fix is the same as for a refused credential: move the
setting into ``~/.clustrix/config.yml``, pass it to ``configure()``, or name
the file yourself with ``load_config(path)``.


Resources
---------

.. list-table::
   :header-rows: 1
   :widths: 22 14 64

   * - Field
     - Default
     - Effect
   * - ``default_cores``
     - ``4`` (unset)
     - CPUs per job (``--cpus-per-task`` on SLURM). Locally, the number of
       worker processes a divided loop uses; ``-1`` means every CPU available
       to the process and is refused for a SLURM job. ``0`` is refused. Left
       unset, an ``ssh`` or ``slurm`` job asks for 4 and a local loop uses
       every CPU; a value you set -- 4 included, in ``configure()``,
       ``ClusterConfig(...)`` or a file -- is used everywhere. The unset
       value is not written by ``save_to_file``.
   * - ``default_memory``
     - ``"8GB"``
     - Rewritten per scheduler by ``normalize_memory``: ``8G`` for SLURM.
   * - ``default_time``
     - ``"01:00:00"``
     - Wall-clock limit directive.
   * - ``default_partition``
     - ``None``
     - ``#SBATCH --partition``. Omitted when unset.
   * - ``max_parallel_jobs``
     - ``100``
     - The largest number of jobs a divided loop is submitted as on ``ssh``,
       ``slurm`` and ``huggingface``. A divided loop has never been run on
       ``huggingface``: it is not among the cases run on HuggingFace Jobs
       for ``docs/evidence/usecase-matrix.txt``. See :doc:`parallel_loops`.

Paths and the remote environment
--------------------------------

.. list-table::
   :header-rows: 1
   :widths: 26 20 54

   * - Field
     - Default
     - Effect
   * - ``remote_work_dir``
     - ``"~/.clustrix/jobs"``
     - Parent of every job directory, and of the ``auto_stage`` input store
       (``data/``). A leading ``~/`` is expanded against the
       remote ``$HOME`` before SFTP touches it. Home-relative rather than
       ``/tmp`` on purpose: on SLURM a compute node has its own
       ``/tmp``, so an environment built on the login node is simply absent at
       run time and the job dies with exit 127 before writing diagnostics.
       Before a job directory or the input store is made, the directory is
       checked on the cluster and must be private; the rules are in
       :ref:`work-root-check`. A directory other members of a group can
       write to -- a lab's shared project directory -- is refused: use a
       directory of your own, such as ``/scratch/<you>/clustrix``.
   * - ``local_work_dir``
     - ``None``
     - Base directory for the *filesystem utilities* when operating locally.
       Defaults to the current working directory. Does not affect job
       execution.
   * - ``local_cache_dir``
     - ``"~/.clustrix/cache"``
     - Where a staged data package lands when it is materialized without an
       explicit destination: the files go under
       ``<local_cache_dir>/data-packages/<package id>``. That same
       subdirectory is the only thing ``DataPackage.delete`` clears out
       locally -- never the cache directory above it, and never the originals
       you packaged.
   * - ``venv_setup_timeout``
     - ``1800``
     - Seconds allowed for building the remote environment. Exceeding it
       raises ``TimeoutError``. The first build on a host downloads uv and a
       CPython as well as the packages -- a full mirror with torch was 6 GB
       and took 317 s on an idle test cluster -- and later jobs with the same
       packages reuse it; see :ref:`two-venv`.
   * - ``replicate_local_environment``
     - not set: ``True`` on ``ssh`` and ``slurm``, ``False`` on
       ``huggingface``
     - ``True``: mirror every installed ``name==version`` into the remote
       execution environment (and into the HuggingFace container). ``False``:
       install only the packages the job was detected to need -- the ones the
       serialized function and the project code shipped with it import --
       plus ``cluster_packages``. Left unset, it follows ``cluster_type``,
       also when that is changed later, and is not written to a saved file.
       A value you set, or one in a file, holds on every backend.
   * - ``excluded_packages``
     - ``[]``
     - Names to leave out of either set. A package that cannot be
       installed on the cluster is skipped and named in a warning without
       this (see :ref:`two-venv`); listing it here leaves it out before the
       install is tried.
   * - ``torch_index``
     - ``"auto"``
     - Where a mirrored ``torch``/``torchvision``/``torchaudio`` comes from on
       ``ssh`` and ``slurm``. ``"cpu"``: PyTorch's CPU-only index, without the
       CUDA-only packages PyPI's Linux torch requires. ``"pypi"``: as pinned.
       ``"auto"``: ``"cpu"`` on an ``ssh`` host where ``nvidia-smi -L`` lists
       no GPU, otherwise ``"pypi"``. See :ref:`two-venv`.
   * - ``cluster_packages``
     - ``[]``
     - Extra installs for VENV2. Either a string (``"torch"``,
       ``"torch==2.1.0"``) or a dict ``{"package": ..., "pip_args": ...,
       "timeout": ...}``. Also honoured by the HuggingFace backend (string form
       and the ``package`` key).
   * - ``venv_post_install_commands``
     - ``[]``
     - Commands run with VENV2 activated after installs finish. One that
       fails fails the build.
   * - ``module_loads``
     - ``[]``
     - ``module load <name>`` lines. Pasted unquoted, therefore validated.
   * - ``environment_variables``
     - ``{}``
     - Exported in the job. Names are validated as shell identifiers, and
       names bash reserves or overwrites (``UID``, ``EUID``, ``PPID``,
       ``GROUPS``, ``SHELLOPTS``, ``BASHOPTS``, ``BASHPID``, ``IFS``,
       ``ENV``, ``PS4``, ``_``, any ``BASH_*``) are refused; values are
       quoted, and one holding a NUL character is refused by name (no
       environment can hold it). For values that may be secret: never saved to a
       configuration file, masked in the widget, and on ``ssh``/``slurm``
       never written into ``job.sh`` -- see :doc:`execution_model`. Use
       ``plain_environment_variables`` for the rest.
   * - ``plain_environment_variables``
     - ``[]``
     - ``NAME=value`` lines for variables that are **not secret**:
       ``["OMP_NUM_THREADS=4"]``. Exported like ``environment_variables``,
       but saved in configuration files and profiles and shown as typed in
       the widget. A name set in both takes the value from
       ``environment_variables``.
   * - ``pre_execution_commands``
     - ``[]``
     - Raw shell lines emitted before execution. Not validated, not quoted.

.. code-block:: python

   import clustrix

   clustrix.configure(
       cluster_type="local",
       replicate_local_environment=True,
       excluded_packages=["torch"],          # never mirror this one
       cluster_packages=["polars==0.20.31"], # but do install this one
   )
   cfg = clustrix.get_config()
   print(cfg.excluded_packages, cfg.cluster_packages)


Execution behaviour
-------------------

.. list-table::
   :header-rows: 1
   :widths: 26 12 62

   * - Field
     - Default
     - Effect
   * - ``async_submit``
     - ``False``
     - Return an ``AsyncJobResult`` immediately instead of blocking. Locally
       a loop marked ``parallel=True`` is divided as in a direct call. On a
       cluster the two together raise ``ValueError``, and automatic input
       staging does not apply to such a call.
       The job runs under a copy of the configuration taken at submission,
       and a ``huggingface`` one runs on HuggingFace Jobs.
   * - ``job_poll_interval``
     - ``30``
     - The **longest** wait, in seconds, between checks for a job's result.
       Polling starts one second apart and backs off to this value, so a
       short job returns quickly whatever it is set to.
   * - ``job_wait_timeout``
     - ``86400``
     - Seconds to keep polling before giving up on a scheduler job and raising
       ``TimeoutError``. The job is deliberately **not** cancelled. The
       message names the remote directory and, on ``ssh``/``slurm``, the job's
       record key: ``clustrix.resume(KEY)`` collects the result once the job
       has finished, and ``clustrix cancel KEY`` stops it. Set it to ``None``
       to wait indefinitely. The default of 24
       hours is generous because a real queue wait legitimately runs into
       hours; a job that is held or stuck behind a queue that never clears
       would otherwise hang the caller with no way out but Ctrl-C.
   * - ``cleanup_on_success``
     - ``True``
     - ``rm -rf`` the remote job directory after a successful collection. A
       **failed** job's directory is always kept. Staged input data is not
       touched.
   * - ``show_progress``
     - ``True``
     - Print short messages while a call on ``ssh``, ``slurm`` or
       ``huggingface`` is sent, waits for a machine, runs and finishes. In a
       notebook they are ordinary output; elsewhere they go to standard
       error, so a script's own output stays clean. With
       ``async_submit=True`` the later ones appear under whichever cell is
       running or ran last. ``False`` turns them off.
   * - ``max_result_bytes``
     - ``1000000000``
     - The largest result this machine will read: ``result.pkl`` or
       ``error.pkl`` on ``ssh`` and ``slurm``, the result or error block in
       a HuggingFace Job's log. A result is read whole into memory to be
       verified and unpickled, so a larger one is refused with
       ``ResultTooLargeError`` (a ``RuntimeError``) and not read; on ``ssh``
       and ``slurm`` the job directory is not removed. See :ref:`result-size-limit`. Zero or less
       is refused.

.. _decorator-extras:

Backend-specific settings
-------------------------

HuggingFace Jobs (``cluster_type="huggingface"``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 26 20 54

   * - Field
     - Default
     - Effect
   * - ``hf_namespace``
     - ``None``
     - Org or user the job runs under. Falls back to ``hf_username``. Usually
       needs to be an org: a personal account is often not on a plan that can
       run jobs.
   * - ``hf_resource_group_id``
     - ``None``
     - A resource group of the ``hf_namespace`` organization to bill jobs to,
       so that the group's monthly spending limit applies; or ``"auto"``. See
       :ref:`Spending limits <hf-resource-groups>`. Honoured **only from a configuration you
       chose**.
   * - ``hf_token``
     - ``None``
     - Falls back to the token ``hf auth login`` wrote (honouring
       ``HF_TOKEN_PATH``, ``HF_HOME`` and ``XDG_CACHE_HOME``). The first
       source that is set is used. Space around the token is dropped; text
       that is not one line of ASCII without spaces is refused.
   * - ``hf_flavor``
     - ``None`` -> ``"cpu-basic"``
     - Hardware tier. Falls back to ``hf_hardware``.
   * - ``hf_allow_gpu_flavors``
     - ``False``
     - Any flavor not starting with ``cpu-`` is refused unless this is true.
   * - ``hf_image``
     - ``None`` -> ``python:<your minor>-slim``
     - Must match your local Python minor version, because dill payloads carry
       CPython bytecode. Honoured **only from a configuration you chose**; see
       :ref:`untrusted-security-settings` below.
   * - ``hf_job_timeout``
     - ``None`` -> ``"30m"``
     - Job timeout. Per-call override: ``@cluster(hf_timeout="2h")``.

.. _hf-resource-groups:

**Spending limits.** On an Enterprise plan, an organization's administrators can
give a resource group a monthly spending limit. HuggingFace applies it to jobs
billed to the group:

.. code-block:: python

    import clustrix

    clustrix.configure(
        cluster_type="huggingface",
        hf_namespace="my-org",
        hf_resource_group_id="0123456789abcdef01234567",
    )

Then ``clustrix.huggingface_spending()`` shows the month's limits and spending.

* ``hf_resource_group_id="auto"`` stands for the only group the token's account
  has in ``hf_namespace``. When it has none there, or several, the job is not
  submitted; the error lists the groups with their ids. In the widget, **Find my
  groups** looks them up, and several are offered in a list.
* HuggingFace accepts a job whose group does not exist and bills the
  organization. So before a job is submitted clustrix asks which groups the
  token belongs to, and refuses a group that is not one of them.
* When the limit is reached, HuggingFace refuses new jobs, and the error says
  why. It also cancels running ones, without giving a reason. The error for a
  canceled job of a group says that the limit may be the reason.
* A running job is not stopped at the exact amount. In one test a job on
  ``a10g-small`` with a limit of 5 cents was canceled after 344 seconds and
  cost 12 cents.
* A member needs the role ``write`` in the group to run jobs there. In the same
  test, ``contributor`` was refused.
* ``huggingface_spending()`` returns this month's limits and spending. A token
  that may not read HuggingFace's own figures gets an estimate, marked
  ``estimated``, of the jobs that clustrix submitted. The widget's **Test
  connection** shows the same.
* The setting limits the jobs of whoever uses it. It does not stop somebody from
  submitting a job without it; only the organization's own settings can.
* Job folders and large data packages go to a bucket and a repository of the
  group's own, named after it.

Two of these can be overridden per call: ``@cluster(hf_flavor=...)`` and
``@cluster(hf_timeout=...)``. ``hf_namespace``, ``hf_token`` and
``hf_username`` are read only from the configuration (and, for the token,
from ``HF_TOKEN`` or the ``hf auth login`` cache); passed to ``@cluster``
they are reported as having no effect.

.. code-block:: python

   from clustrix.config import ClusterConfig
   from clustrix.hf_jobs import HFJobsManager

   manager = HFJobsManager(ClusterConfig(cluster_type="huggingface"))
   try:
       manager._flavor({"hf_flavor": "a10g-small"})
   except ValueError as exc:
       print(exc)

.. code-block:: text

   Flavor 'a10g-small' is a GPU flavor and bills by the second. Set
   hf_allow_gpu_flavors=True to confirm you intend to pay for it; otherwise use
   a CPU flavor (default: cpu-basic).

Input files and data packages
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Two settings control automatic staging of input files on ``ssh`` and
``slurm`` (:doc:`input_files`):

.. list-table::
   :header-rows: 1
   :widths: 28 18 54

   * - Field
     - Default
     - Effect
   * - ``auto_stage``
     - ``True``
     - Find the local files a call names and make them available to its
       jobs.
   * - ``auto_stage_max_bytes``
     - ``1000000000``
     - A call naming more local input than this raises ``StagingError``
       before anything is copied.
   * - ``auto_stage_on_mismatch``
     - ``"error"``
     - What happens when an input is on the cluster at the same path and is
       not the same data. ``"error"`` stops the call and says what differs.
       ``"use_cluster"`` runs the job on the cluster's copy as it is and
       logs a warning naming each input that differs.

Four control declared data packages (:doc:`data_packages`). Small packages
travel inside the pickled payload; larger ones go to a private HuggingFace
dataset repository, which an ``ssh`` or ``slurm`` worker cannot read.

.. list-table::
   :header-rows: 1
   :widths: 28 18 54

   * - Field
     - Default
     - Effect
   * - ``hf_data_repo``
     - ``None``
     - Repo that oversized packages are uploaded to. Unset, the repo is
       ``<namespace>/clustrix-data``, with the namespace taken from
       ``hf_namespace``, then ``hf_username``, then whatever the token's
       ``whoami()`` reports.
   * - ``stage_inline_max_bytes``
     - ``1048576`` (1 MB)
     - Packages smaller than this carry their file contents inside the package
       object, so no remote store is involved and there is nothing to clean up
       afterwards.
   * - ``stage_warn_bytes``
     - ``104857600`` (100 MB)
     - At or above this, staging logs a warning before starting. A transfer
       that takes minutes with no output is indistinguishable from a hang.
   * - ``stage_max_bytes``
     - ``5368709120`` (5 GB)
     - At or above this, staging refuses outright and names the largest file.
       Raise it if you genuinely mean to move that much over the network.

Nothing staged is reclaimed automatically. There is no TTL and no reaper --
deleting a package is always something you do, through
``DataPackage.delete``, and the automatic staging store under
``<remote_work_dir>/data/`` is yours to remove.

Settings that currently have no effect
--------------------------------------

These fields exist on ``ClusterConfig``, are accepted by ``configure()``, are
saved and loaded -- but no execution code
path reads them. Setting one to a non-default value now produces a warning
naming the field and why it is dead (#161); defaults stay silent. They are
listed here so you do not tune something that cannot change anything.

============================  ===========================================
Field                         Status
============================  ===========================================
``gpu_detection_enabled``     Not read; warns when set. Nothing probes the
                              cluster for GPUs when an environment is built.
``auto_gpu_packages``         Not read; warns when set.
``cuda_version_preference``   Not read; warns when set.
``gpu_memory_fraction``       Not read; warns when set.
``prefer_gpu_execution``      Not read; warns when set.
``gpu_requirements``          Not read; warns when set.
``rapids_ecosystem``          Not read; warns when set.
``max_gpu_parallel_jobs``     Not read; warns when set.
``auto_gpu_parallel``         Not read. There is no automatic
                              cross-GPU parallelization; parallelize across
                              GPUs inside your own function. The field is
                              accepted, and passing it to ``@cluster`` warns.
``cache_credentials``         Not read; warns when set.
``credential_cache_ttl``      Not read; warns when set.
``default_queue``             Accepted, but read by no backend.
                              A non-empty value produces a warning when a
                              decorated function runs. Use
                              ``default_partition`` on SLURM.
``hf_hardware``               Read only as a fallback for ``hf_flavor``.
                              Set ``hf_flavor``.
``venv_info``                 Neither read nor written. A submission passes
                              the environments it built to the job-script
                              generator as an argument instead.
============================  ===========================================


A worked configuration
----------------------

.. code-block:: python

   # cluster-required: needs a real SLURM cluster and credentials
   import clustrix

   clustrix.configure(
       cluster_type="slurm",
       cluster_host="hpc.example.edu",
       username="researcher",
       key_file="~/.ssh/id_ed25519",
       remote_work_dir="/scratch/researcher/clustrix",
       default_cores=8,
       default_memory="32GB",
       default_time="04:00:00",
       default_partition="compute",
       module_loads=["cuda/12.1"],
       plain_environment_variables=["OMP_NUM_THREADS=8"],
       excluded_packages=["tensorflow-macos", "tensorflow-metal"],
       cluster_packages=["torch==2.1.0"],
       job_poll_interval=15,
       cleanup_on_success=False,   # keep job dirs while you are debugging
   )

   @clustrix.cluster(cores=16, memory="64GB", time="08:00:00")
   def train(dataset_path):
       import torch
       return torch.load(dataset_path).mean().item()

The same thing as a file, loadable with
``from clustrix.config import load_config; load_config("my-cluster.yml")``.
Named ``clustrix.yml`` it is also picked up automatically when it sits in the
working directory -- along with the credential restriction described above:

.. code-block:: yaml

   cluster_type: slurm
   cluster_host: hpc.example.edu
   username: researcher
   key_file: ~/.ssh/id_ed25519
   remote_work_dir: /scratch/researcher/clustrix
   default_cores: 8
   default_memory: 32GB
   default_time: "04:00:00"
   default_partition: compute
   module_loads:
     - cuda/12.1
   plain_environment_variables:
     - OMP_NUM_THREADS=8
   excluded_packages:
     - tensorflow-macos
     - tensorflow-metal
   cluster_packages:
     - torch==2.1.0
   job_poll_interval: 15
   cleanup_on_success: false


See also
--------

* :doc:`execution_model` -- what each of these settings changes, and when.
* :doc:`limitations` -- the cases no setting can fix.
