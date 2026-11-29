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
   a credential stored in ``~/.clustrix/.env`` that does not name a host of
   its own is **not** offered to a ``cluster_host`` that came from one.

   Other settings in such a file are affected too. These are **removed**
   when the file is read, each group with a ``UserWarning`` that names them
   and why: ``cluster_packages``, ``venv_post_install_commands``,
   ``module_loads``, ``pre_execution_commands``, ``environment_variables``,
   ``plain_environment_variables`` (they run commands or set the
   environment of your jobs), the HuggingFace account settings, and
   ``remote_work_dir`` (reset to ``~/.clustrix/jobs``), and the connection
   settings ``username``, ``cluster_port``, ``key_file``, ``password``,
   ``use_env_password``, ``password_env_var``, ``ssh_host_key_policy`` and
   ``hf_image`` (``config.CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
   one warning each, naming where to set it instead). The ``cluster_host``
   stays, recorded as named by an untrusted source. Partition, resources and
   the rest take effect.

   Three things make the credential available again:

   - Put ``SSH_HOST`` in ``~/.clustrix/.env``, beside the secret it vouches
     for (``SSH_PASSWORD`` or ``SSH_PRIVATE_KEY_PATH``). That is you naming
     the recipient, in a file only you can write. The port and user name the
     file may not set go in ``clustrix.configure(...)``. ``SSH_HOST`` counts only in
     ``~/.clustrix/.env``: under ``CLUSTRIX_CONFIG_DIR`` the ``.env`` in the
     redirected directory still supplies secrets, but its ``SSH_HOST`` does
     not vouch for a host, because it sits beside the file that named the
     host. It still restricts: its secrets go to no other host, and to that
     one only when the host was chosen by you as above. Under a
     redirect ``~/.clustrix/.env`` is read first.
   - Name the host in ``clustrix.configure(cluster_host=...)`` as the first
     clustrix call of the process, before anything reads the configuration
     (see below).
   - Move the settings into ``~/.clustrix/config.yml``, delete the
     working-directory file, unset ``CLUSTRIX_CONFIG_DIR`` if it is set,
     and start a new process.

   Both remedies name ``~/.clustrix`` rather than ``<config dir>``. The
   placeholder is right for *where clustrix looks*, and wrong here: under a
   ``CLUSTRIX_CONFIG_DIR`` redirect it stands for a directory somebody else
   chose, so a sentence about authorising a host would be pointing at a
   file the redirector controls.

   ``configure(cluster_host=...)`` and ``load_config(path)`` are **not** on
   that list, however obvious they look. See the next paragraph.

   **Items 1-3 are trusted only while** ``<config dir>`` **is**
   ``~/.clustrix`` **or a directory** ``~/.clustrix`` **lists.**
   The reason to trust them is that putting a file in your own
   ``~/.clustrix`` is something you did; that reason does not survive the
   *directory* being named by ``CLUSTRIX_CONFIG_DIR``, because an
   environment variable is inherited from whatever started the process and a
   repository-shipped ``.envrc``, ``Makefile`` or devcontainer definition
   sets one for every command run inside the checkout. Neither the owner nor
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
   line-separator character. A listed directory counts only while its path
   is still that same directory and no part of the path is a symlink: a
   directory listed inside a repository that a ``git pull`` replaces -- with
   a symlink, or by turning a parent into one -- stops counting, with a
   warning saying to run the command again, and so does an entry written by
   an older clustrix without the identity. Listing it vouches for that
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

   **Provenance follows the hostname, not the object, and it is permanent
   within the process.** Once an untrusted file has named a ``cluster_host``,
   rebuilding a config around that same hostname does not make it your
   choice -- ``dataclasses.replace(config, ...)``,
   ``configure(**asdict(config))`` (which is what the notebook widget's
   *Apply* button does) and any other round trip all leave it untrusted.
   Handing a value back through a function is not evidence that anyone chose
   it.

   That is why typing ``configure(cluster_host="the-same-host")`` yourself
   *after* the configuration was read does not lift the refusal either,
   even though you really did type it: the widget's *Apply* button makes
   that exact call, with that exact hostname, on a config it read out of the
   file. The two are the same call. The record is never cleared and there is
   no API to clear it. ``load_config(path)`` or
   ``ClusterConfig.load_from_file(path)`` on a file at one of these
   untrusted locations (``./clustrix.yml``, a redirected
   ``$CLUSTRIX_CONFIG_DIR``) is read exactly as the search reads that file:
   the same settings are removed with the same warnings, and its host is
   recorded the same way. Naming a path you did not write is not choosing
   it, and a later ``configure(cluster_host=...)`` has none of its removed
   settings to adopt.

   **The exception: your script names the host first.** When
   ``configure(cluster_host=...)`` is the first clustrix call -- before
   ``get_config()``, the widget or anything else has read a file -- nothing in
   the process can have produced that hostname but your own code. The live
   configuration that call builds is then trusted for that host, even if
   the search it runs next finds a redirected ``config.yml`` naming the same
   one. The file still taints the hostname: every other object holding it,
   and any later ``configure`` naming it, is refused as above. So under
   ``CLUSTRIX_CONFIG_DIR`` this works:

   .. code-block:: python

      # cluster-required: needs an SSH host and a key
      import clustrix

      clustrix.configure(
          cluster_type="slurm",
          cluster_host="login.hpc.example.edu",
          username="me",
          key_file="~/.ssh/id_ed25519",
      )

   **A host vouches only for itself.** The connection settings an untrusted
   file may not set were removed when it was read, so naming the host with
   ``configure(cluster_host=...)`` brings none of them back. On a
   configuration recorded as untrusted, that call also removes every
   setting listed below that it does not change, with the same warnings --
   passing the value the configuration already holds, as
   ``configure(**asdict(cfg))`` does, does not count as choosing it. Set the
   port, account and key in the same call.

   **In the notebook widget**, typing your own hostname into the Host field
   and pressing Apply is you naming a host. Selecting, renaming, duplicating,
   exporting or importing a profile is not, and a profile whose host came
   from a file you did not choose keeps the refusal.

   **A save writes the source down.** What a save writes is a credential
   decision one restart later, so a configuration that came from an untrusted
   source is saved with a top-level ``config_sources`` key recording that.
   The record can only ever *lower* trust: a file claiming ``runtime`` for
   itself is ignored. The record keeps a stored credential from the host.
   Beside it clustrix writes ``settings_checked_at_read: true``
   (``config.CHECKED_AT_READ_KEY``; in a profile store, a mapping from
   profile name to ``true``), and only for a configuration whose restricted
   settings it actually removed when reading the untrusted source, or read
   back already marked: what such a file holds was set by you, so a file
   saved into ``~/.clustrix`` or a listed directory keeps the port, account
   or key you set after the untrusted read. A file or profile entry
   recording an untrusted source **without** its own mark -- written by a
   clustrix from before this check, or a configuration recorded untrusted
   only because an untrusted source named the same host -- has them removed
   when it is read, with the same warnings.

   **Every writer of a configuration file does this.**
   ``ClusterConfig.save_to_file(path)``, ``clustrix.config.save_config(path)``,
   ``clustrix config --config-file <path>`` and
   ``ProfileManager.export_profile(name, path)`` all write the same key, for
   the same reason: any of them can be pointed at ``~/.clustrix/config.yml``
   from inside a cloned repository, and what a save writes is a credential
   decision one restart later. In the flat single-configuration file those
   write, the key holds the source directly::

       cluster_type: ssh
       cluster_host: cluster.example.edu
       username: researcher
       config_sources: working-directory

   Reading such a file -- by the automatic search, ``load_config(path)``,
   ``ClusterConfig.load_from_file(path)``,
   ``ProfileManager.import_profile(path)`` or ``load_from_file(path)``, or
   the widget's ``load_url`` or Load -- says so, removes the settings only a
   trusted source may set unless the file says this clustrix already removed
   them (below), and refuses the credential; the automatic search names the
   file and the line to delete if the settings are in fact yours. Every one
   of those calls classifies the path with one function
   (``config.classify``), and one function reads every such file, URL
   and ``.env`` (``config.read_settings``), so
   ``import_profile("clustrix.yml")`` is the
   working-directory file exactly as the search reads it. The path is
   expanded (``~``) and resolved once, and that one path is checked, read,
   hashed and classified. A named file anywhere inside an unlisted
   ``$CLUSTRIX_CONFIG_DIR`` -- its ``config.yml``, its profile store, any
   other file -- is untrusted too, and a file the widget's Load offers from
   its list is treated as one clustrix found. A file that two of these
   rules describe at once (a ``./clustrix.yml`` linked to the profile store)
   gets the stricter answer. For one file, no way of reading it is more
   trusted than another.

   **To adopt a project's configuration on purpose**, do what
   ``clustrix`` already tells you to do for a working-directory file: put
   the settings into ``~/.clustrix/config.yml`` *yourself* and start a new
   process. A file you wrote records nothing, and a file that records
   nothing is yours -- which is the whole difference between moving a
   configuration and pressing a button that moves it for you. If you would
   rather keep the file where it is, ``SSH_HOST=<host>`` in the credential
   file is authorisation for that one host, as always.

   The cost is a refusal when a ``./clustrix.yml`` names the host you were
   going to use anyway. Those two cases are genuinely indistinguishable, so
   the refusal is the safe half of the pair, and the two remedies above are
   the way out: ``SSH_HOST`` is authorisation no round trip can manufacture,
   and a new process starts with an empty record.

   **A saved profile remembers where it came from.** That record is
   per-process, but the notebook widget's profile store is not. Seven of its
   operations write ``<config dir>/profiles/profiles.yml`` as a side effect
   -- creating, cloning, renaming, removing or saving a profile, importing
   one, and merely *switching* which is active -- so a profile read out of a
   bundle a repository shipped ends up inside your own configuration
   directory, where re-deriving its provenance from the file's location
   would call it yours. Clustrix therefore writes the source down beside
   each profile and restores it with them: an untrusted profile stays
   untrusted across restarts, and carries the same refusal. A recorded
   source can only ever *lower* trust -- a bundle claiming ``runtime`` for
   its own profiles is ignored -- so a project-local profile you deliberately
   keep is kept, along with the reason it is not handed your credential.
   Deleting the profile and starting a new process is what clears it.

   **A profile with no recorded source.** A profile store that says nothing
   about where a profile came from is not trusted for it, and clustrix does
   not guess: working the source out from where the store sits would give
   ``~/.clustrix``, which is trusted, and so would protect nobody whose
   store had already been written into. Silence fails closed.

   What you see the first time you open such a store is a warning naming the
   profiles concerned, and, if you go on to use one with a stored credential
   that names no host, a refusal explaining the same thing. Nothing is
   deleted and every profile still loads with every field: a store in
   ``~/.clustrix`` or a listed directory is your own save in your own
   directory, and dropping its settings would silently break every
   upgrader's profiles. That is the **accepted residual**, and it is made
   visible: the first read also logs a ``WARNING`` naming each setting only
   a trusted source may set that each such profile holds, saying the store
   predates provenance records and that re-saving a profile records it.
   clustrix then writes ``unrecorded-provenance`` for those profiles into
   the store's ``profile_sources``, so the warning is given once and the
   credential is still refused. Every other way of connecting --
   SSH keys, a credential that names its host, ``configure()`` in your own
   Python -- is unaffected.

   Two things clear it. ``SSH_HOST=<host>`` in the credential file is
   authorisation for that one host, as always. Or, once you have looked at
   the list in the warning and recognise every profile on it:

   .. code-block:: python

      import clustrix
      clustrix.adopt_profile_store()   # then start a new process

   That records, for each profile the store had no answer for, that you named
   the store yourself -- the same thing passing a path to
   ``ProfileManager.load_from_file`` has always meant. It is not a way to
   grant trust: a profile the store *does* record as untrusted is left
   exactly as it is, however often you run it. Look at the list first; a
   profile you do not recognise is the thing this is protecting you from.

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

**A URL configuration is never trusted**, although you named it. A path
names bytes you hold; a URL names bytes whoever controls the server can
change between one run and the next, unseen. Its source is ``url``, one of
``clustrix.config.UNTRUSTED_CONFIG_SOURCES``, and a ``config_sources``
record in the document cannot change that. So, when it is read, these are
reset to their defaults, each named in a ``UserWarning``:

- ``hf_token``, ``hf_username``, ``hf_namespace``, ``hf_data_repo``,
  ``hf_allow_gpu_flavors`` -- they choose whose Hugging Face account and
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

Everything else in it is used as written -- the backend, host, partition and
resources among them. The ``cluster_host`` it names is recorded, for the rest
of the process, as named by an untrusted source, exactly as for a
``./clustrix.yml`` from a cloned repository (see the warning at the top of
this page): no stored credential is released to it, and
``configure(cluster_host=...)`` naming the same host does not lift that. A
URL configuration naming an ``ssh`` or ``slurm`` host therefore describes
the host but cannot, by itself, log in to it -- unless it is pinned.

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
document is dropped as well. There is no other way to make a URL
configuration trusted. ``import_profile`` and
:meth:`~clustrix.ModernClustrixWidget.load_url` take ``sha256=`` too, and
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
``default_time`` and ``default_partition``; ``parallel`` overrides
``auto_parallel``. Any other keyword -- ``cluster_type``, ``queue``,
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
``HF_TOKEN`` directly as well, and honours ``HF_HOME`` when locating the token
that ``hf auth login`` cached. The key-setup helper in ``auth_fallbacks`` has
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
``CLUSTRIX_PAYLOAD``, ``CLUSTRIX_PAYLOAD_REPO``, ``CLUSTRIX_PAYLOAD_FILE`` and
``CLUSTRIX_HMAC_KEY`` are written into the HuggingFace container by the
submitter and read back by the program running inside it. In other words,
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

Clustrix already refuses to hand a stored credential to a ``cluster_host``
that came from somewhere nobody chose -- a ``./clustrix.yml`` that arrived
with a ``git clone``, a directory ``$CLUSTRIX_CONFIG_DIR`` was pointed at
that ``~/.clustrix`` does not list, a URL, a profile bundle the notebook
widget found outside ``~/.clustrix``, or a notebook-widget profile whose
store does not record where it came from (``config.UNTRUSTED_CONFIG_SOURCES``).
The settings below aim a secret or choose code that runs just as directly,
so they follow the same rule: each is removed when the file is read, with a
warning that begins ``Ignoring <names> from the <source> configuration`` and
names where to set it instead, so no later rebuild of the configuration
brings it back. They are listed in
``config.HF_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
``CLUSTER_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
``WORK_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``,
``LOCAL_DIR_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET`` (``local_cache_dir``,
where data packages are unpacked, and ``local_work_dir``) and
``CONNECTION_SETTINGS_ONLY_A_TRUSTED_SOURCE_MAY_SET``. An unlisted
``$CLUSTRIX_CONFIG_DIR`` (or a bundle the widget found) also loses
``cluster_host``; the other untrusted sources keep it, recorded as untrusted.

An untrusted *location* removes them whatever the file says. In a trusted
location, a ``config_sources`` (or ``profile_sources``) record naming an
untrusted source removes them too, unless that entry carries its own
``settings_checked_at_read`` mark, which this clustrix writes only where it
removed them at the untrusted read. A profile store in ``~/.clustrix`` or a
listed directory that records nothing about a profile keeps every field
(the accepted residual above, logged once), unless the profile's own entry
carries a ``config_sources`` naming an untrusted source: the least trusted
of the location, the store's record and the entry's own record is the one
that counts.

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
   A staged HuggingFace job hands ``CLUSTRIX_HF_TOKEN`` to its container as
   a job secret, so naming the image is naming who receives your account
   token. From an untrusted configuration it is removed when the file is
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
     - ``True``
     - ``True``: mirror every installed ``name==version`` into the remote
       execution environment (and into the HuggingFace container). ``False``:
       install only the packages the job was detected to need -- the ones the
       serialized function and the project code shipped with it import --
       plus ``cluster_packages``.
   * - ``excluded_packages``
     - ``[]``
     - Names to leave out of that mirror. A package that cannot be
       installed on the cluster is skipped and named in a warning without
       this (see :ref:`two-venv`); listing it here leaves it out before the
       install is tried.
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
       names bash reserves (``UID``, ``EUID``, ``PPID``, ``SHELLOPTS``,
       ``BASHOPTS``, ``IFS``, ``ENV``, ``PS4``, any ``BASH_*``) are refused;
       values are quoted. For values that may be secret: never saved to a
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
   * - ``auto_parallel``
     - ``True``
     - Divide a qualifying top-level loop among worker processes (locally)
       or jobs (remotely). The function's return value is unchanged. See
       :doc:`parallel_loops`, including what cannot be checked.
       ``@cluster(parallel=...)`` overrides it per function.
   * - ``async_submit``
     - ``False``
     - Return an ``AsyncJobResult`` immediately instead of blocking. Locally
       a loop is divided as in a direct call; on a cluster, loop
       division and automatic input staging do not apply to such a call.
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
       ``TimeoutError``. The job is deliberately **not** cancelled, and the
       message names the remote directory so the result can still be collected
       by hand. Set it to ``None`` to wait indefinitely. The default of 24
       hours is generous because a real queue wait legitimately runs into
       hours; a job that is held or stuck behind a queue that never clears
       would otherwise hang the caller with no way out but Ctrl-C.
   * - ``cleanup_on_success``
     - ``True``
     - ``rm -rf`` the remote job directory after a successful collection. A
       **failed** job's directory is always kept. Staged input data is not
       touched.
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
   * - ``hf_token``
     - ``None``
     - Falls back to the token ``hf auth login`` wrote (honouring ``HF_HOME``).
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

One field is read by code but is **not** a dataclass field:
``hf_payload_repo``, which ``HFJobsManager._payload_repo`` looks up with
``getattr``. Because ``configure()`` rejects unknown names, it cannot be set
through the normal path; it defaults to ``<namespace>/clustrix-payloads``.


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
