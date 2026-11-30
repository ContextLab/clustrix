.. _cli:

Command line
============

Installing the package installs a ``clustrix`` command. Every transcript on
this page was produced by running the command shown, in a fresh home
directory, against a real ``sshd`` on ``127.0.0.1:2222``. The home directory
is shown as ``/home/researcher``.

.. code-block:: console

   $ clustrix --help
   Usage: clustrix [OPTIONS] COMMAND [ARGS]...

     Clustrix CLI - Distributed computing for Python functions.

   Options:
     --help  Show this message and exit.

   Commands:
     adopt-profiles    Confirm the withheld profiles in your profile store...
     cancel            Cancel the job recorded under KEY, or every piece of...
     config            Show Clustrix settings, or change them and save the...
     credentials       Manage Clustrix credentials.
     jobs              List the job records on this machine (never their...
     load              Load configuration from a file and make it the default.
     ssh-setup         Set up SSH keys for cluster authentication.
     status            Show where @cluster runs, or what the job recorded...
     trust-config-dir  List PATH as a $CLUSTRIX_CONFIG_DIR you trust, in...

``clustrix config``
-------------------

Without options it prints the settings in effect:

.. code-block:: console

   $ clustrix config
   Current Clustrix Configuration:
     cluster_type: local
     cluster_host: None
     username: None
     default_cores: not set (4 per ssh or slurm job; every CPU locally)
     default_memory: 8GB
     default_time: 01:00:00

With options it changes those settings **and saves them** to the per-user
configuration file, ``<config dir>/config.yml`` (``~/.clustrix/config.yml``
unless ``CLUSTRIX_CONFIG_DIR`` is set). The next process, a Python session
included, starts from that file.

.. code-block:: console

   $ clustrix config --cluster-type slurm --cluster-host 127.0.0.1 --port 2222 --username clx --key-file ~/.ssh/id_ed25519 --cores 2 --memory 4GB --time 00:30:00
   Configuration updated successfully!
   Configuration saved to /home/researcher/.clustrix/config.yml
   $ clustrix config
   Current Clustrix Configuration:
     cluster_type: slurm
     cluster_host: 127.0.0.1
     cluster_port: 2222
     username: clx
     key_file: ~/.ssh/id_ed25519
     default_partition: None
     remote_work_dir: ~/.clustrix/jobs
     default_cores: 2
     default_memory: 4GB
     default_time: 00:30:00

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Option
     - Sets
   * - ``--cluster-type``
     - ``cluster_type``: one of ``local``, ``ssh``, ``slurm``,
       ``huggingface``
   * - ``--cluster-host``
     - ``cluster_host``
   * - ``--port``
     - ``cluster_port`` (default ``22``)
   * - ``--username``
     - ``username``
   * - ``--key-file``
     - ``key_file``, the private key used to log in
   * - ``--partition``
     - ``default_partition``
   * - ``--remote-work-dir``
     - ``remote_work_dir``, where job files go on the cluster
   * - ``--cores``
     - ``default_cores``; ``-1`` means every core available
   * - ``--memory``
     - ``default_memory`` (for example ``8GB``)
   * - ``--time``
     - ``default_time`` (for example ``04:00:00``)
   * - ``--config-file PATH``
     - Save to this file instead of the per-user file. A file saved this way
       is not read automatically; load it with ``clustrix load``.

Other settings (the rest of :doc:`configuration`) have no option. Put them in a YAML file and use
``clustrix load``, or use :func:`clustrix.configure` in Python.

Values are validated, and nothing is saved when one is refused:

.. code-block:: console

   $ clustrix config --cores 0
   Error: default_cores=0 is not valid: use a positive number of cores, or -1 for every core available.
   $ echo $?
   1
   $ clustrix config --memory lots
   Error: default_memory='lots' is not valid: expected a size such as '16GB' or '512MB', above zero.
   $ clustrix config --time forever
   Error: default_time='forever' is not valid: expected a duration such as '04:00:00' (HH:MM:SS, or D-HH:MM:SS) with minutes and seconds below 60.

The same rule applies to ``default_memory`` and ``default_time`` in
``configure()``, ``ClusterConfig(...)``, a configuration file and the
notebook widget.

**What is saved.** Only the settings that differ from their defaults are
written. After the first example above the file holds:

.. code-block:: console

   $ cat ~/.clustrix/config.yml
   cluster_host: 127.0.0.1
   cluster_type: slurm
   default_cores: 2
   default_memory: 4GB
   default_time: 00:30:00
   username: clx

**Back to this machine.** ``--cluster-type local`` with no ``--cluster-host``
clears the host, since ``local`` takes none; naming a host as well is
refused:

.. code-block:: console

   $ clustrix config --cluster-type local
   Configuration updated successfully!
   Configuration saved to /home/researcher/.clustrix/config.yml
   $ clustrix config --cluster-type local --cluster-host h
   Error: configure() names a cluster_host together with cluster_type='local', which runs on this machine: the host would be ignored and the work would run here. Say which it is: cluster_type='ssh' for one remote machine, cluster_type='slurm' for a SLURM scheduler, or cluster_host=None to run on this machine.

``--cluster-type ssh`` or ``slurm`` with no host is saved, but a
``@cluster`` call made under it raises ``ValueError`` (there is nowhere to
send the job) rather than running on this machine.

There is no ``--api-key`` option. Secrets are never written
to the configuration file: passwords, tokens and environment-variable
mappings are left out of what is saved. The file is created with mode
``0600`` in a directory with mode ``0700``.

A file you wrote by hand can hold one of them. When the file being replaced
holds a ``password``, a token or ``environment_variables``, ``clustrix
config`` and ``clustrix load`` write it back if it is the value in use, and
otherwise change nothing and say what would be lost:

.. code-block:: console

   $ cat ~/.clustrix/config.yml
   cluster_type: ssh
   cluster_host: 127.0.0.1
   username: clx
   password: hunter2
   $ clustrix config --memory 16GB
   Configuration updated successfully!
   Configuration saved to /home/researcher/.clustrix/config.yml
   $ cat ~/.clustrix/config.yml
   cluster_host: 127.0.0.1
   cluster_type: ssh
   default_memory: 16GB
   password: hunter2
   username: clx
   $ cat site.yml
   cluster_type: ssh
   cluster_host: 127.0.0.1
   username: clx
   $ clustrix load site.yml
   Error: Saving to /home/researcher/.clustrix/config.yml would remove the password it holds: passwords, tokens and environment_variables are never written by a save. Nothing was changed. Edit /home/researcher/.clustrix/config.yml by hand instead (a password can also come from password_env_var).
   $ echo $?
   1

If the per-user file holds named profiles saved by the notebook widget,
``clustrix config`` refuses to overwrite it and says so.

``clustrix load``
-----------------

Reads a YAML or JSON configuration file, makes it the configuration, and
saves the result to the per-user file. The loaded file replaces the previous
configuration; it is not merged into it.

.. code-block:: console

   $ cat site.yml
   cluster_type: slurm
   cluster_host: 127.0.0.1
   cluster_port: 2222
   username: clx
   key_file: /tmp/clustrix-local-cluster/id_ed25519
   remote_work_dir: /home/clx/clustrix-docs
   default_cores: 1
   $ clustrix load site.yml
   Configuration loaded from site.yml
   Configuration saved to /home/researcher/.clustrix/config.yml
   $ clustrix load nope.yml
   Error: File not found
   $ echo $?
   1

``clustrix trust-config-dir``
-----------------------------

Lists a directory you point ``CLUSTRIX_CONFIG_DIR`` at as yours, so that the
configuration found there sets everything, as ``~/.clustrix`` does. An
unlisted one loads without ``cluster_host`` and the connection settings
(``username``, ``cluster_port``, ``key_file``, the password settings,
``ssh_host_key_policy``, ``hf_image``), each named in a warning that gives
this command. The list is ``~/.clustrix/trusted_config_dirs.json``; nothing
is written into the directory listed.

.. code-block:: console

   $ clustrix trust-config-dir --help
   Usage: clustrix trust-config-dir [OPTIONS] PATH

     List PATH as a $CLUSTRIX_CONFIG_DIR you trust, in ~/.clustrix.

     An unlisted redirected directory still loads, without the settings that
     decide who receives a secret. Writes only
     ~/.clustrix/trusted_config_dirs.json, never anything in PATH.

   Options:
     --remove  Take PATH off the list instead.
     --help    Show this message and exit.
   $ clustrix trust-config-dir /home/researcher/lab-config
   Trusted /home/researcher/lab-config (list: /home/researcher/.clustrix/trusted_config_dirs.json)
   $ clustrix trust-config-dir /home/researcher
   Error: /home/researcher is your home directory or contains it; list the configuration directory itself
   $ echo $?
   1
   $ clustrix trust-config-dir --remove /home/researcher/lab-config
   Removed /home/researcher/lab-config (list: /home/researcher/.clustrix/trusted_config_dirs.json)

It refuses ``/``, ``$HOME`` and any directory containing ``$HOME``, and a
path with whitespace around it or any part of it or a control or
line-separator character. A listed directory vouches for itself and its
``profiles/`` subdirectory, and for nothing under them. ``--remove`` matches
the path as given, its resolved path, or the same directory; a path that
matches nothing on the list exits 1:

.. code-block:: console

   $ clustrix trust-config-dir --remove /home/researcher/elsewhere
   Error: /home/researcher/elsewhere is not listed in /home/researcher/.clustrix/trusted_config_dirs.json; listed: /home/researcher/lab-config
 See
:doc:`configuration`.

``clustrix status``
-------------------

Connects to the configured ``ssh`` or ``slurm`` host and reports the outcome.
The exit status is ``0`` when the connection succeeds and ``1`` when it
fails, so it can be used in a script.

With no such host there is nothing to connect to, and that is not a failure:
it says where ``@cluster`` runs a function instead, in the same words as
``%clustrix status``, and exits ``0``.

.. code-block:: console

   $ clustrix status
   backend      : local
   resources    : every CPU (8 here), 8GB, 01:00:00
   connection   : not checked (no ssh or slurm host is configured)
   $ echo $?
   0

That is a fresh installation on a machine with eight CPUs: ``cluster_type``
defaults to ``local``, so the function runs on this machine, and with no
``default_cores`` set a divided loop uses every CPU. With
``default_cores`` set, the line gives that number. For ``huggingface`` the backend is named and no
connection is attempted: this command does not check a HuggingFace token.

A port nothing listens on is reported as that, not as a credential
problem:

.. code-block:: console

   $ clustrix config --port 2299
   Configuration updated successfully!
   Configuration saved to /home/researcher/.clustrix/config.yml
   $ clustrix status
   Cluster Status:
     Type: slurm
     Host: 127.0.0.1
     Port: 2299
     User: clx
     Connection: ✗ Failed
     Error: Connection refused on 127.0.0.1:2299: nothing accepted an SSH connection there. Check cluster_host and cluster_port (the port is usually 22).

A host that has never been connected to is refused (see
:ref:`host-key-verification`):

.. code-block:: console

   $ clustrix status
   Cluster Status:
     Type: slurm
     Host: 127.0.0.1
     Port: 2222
     User: clx
     Connection: ✗ Failed
     Error: Host key verification failed for '[127.0.0.1]:2222': this host is not in your known_hosts file(s), so clustrix refused the connection rather than risk a machine-in-the-middle attack.
     Offered key: ssh-ed25519 SHA256:nLQunshUKOZ2kusu6pk9hFdkoD0rUrhWiWqAeTzS5Ys

   To fix this:
     1. If the fingerprint above matches the one the host's administrators publish, record exactly this key: the notebook widget's 'Trust this host', clustrix.ssh_security.trust_offered_host_key(error) on this exception, or from a shell:
          mkdir -p -m 700 /home/researcher/.ssh && printf '%s\n' '[127.0.0.1]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDJjjfVeF0tBhpbntUBSQq6vC7bZJ3Z9FWM7Qg/KXGiJ' >> /home/researcher/.ssh/known_hosts && chmod 600 /home/researcher/.ssh/known_hosts
        then retry.
     2. If you understand the risk and want clustrix to trust unknown host keys automatically (NOT recommended -- this is exactly the behavior that enables MITM attacks), set on ClusterConfig:
          ssh_host_key_policy="auto_add"

   $ echo $?
   1

The shell command appends exactly the key that was offered -- it does not
scan the host again, which would trust whatever answered the second time --
and works when ``~/.ssh`` does not exist yet. After checking the fingerprint
and running it:

.. code-block:: console

   $ mkdir -p -m 700 /home/researcher/.ssh && printf '%s\n' '[127.0.0.1]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDJjjfVeF0tBhpbntUBSQq6vC7bZJ3Z9FWM7Qg/KXGiJ' >> /home/researcher/.ssh/known_hosts && chmod 600 /home/researcher/.ssh/known_hosts
   $ clustrix status
   Cluster Status:
     Type: slurm
     Host: 127.0.0.1
     Port: 2222
     User: clx
     Connection: ✓ Connected
   $ echo $?
   0

``clustrix jobs`` and ``clustrix status KEY``
---------------------------------------------

An ``ssh``, ``slurm`` or ``huggingface`` call keeps a record of its job in
``~/.clustrix/jobs/<key>.json`` (see :doc:`api/public_api`). ``clustrix
jobs`` lists those records. ``--live`` also asks the scheduler what each job
is doing, and ``clustrix status KEY`` asks about one job. Neither command
waits for a job, downloads a result or prints a record's result key. Each
line shows the first twelve characters of the call key, the backend and
host, the scheduler's job id, the recorded state and, when asked for, the
live state.

The transcripts below use the ``site.yml`` above with ``default_memory:
200MB``, after its host key was added. ``nap.py`` calls a ``@cluster``
function that sleeps for 25 seconds and returns ``"rested"``. It ran in the
background:

.. code-block:: console

   $ clustrix jobs
   No job records.
   $ python nap.py &
   $ clustrix jobs --live
   53fba67e0ad2  slurm@127.0.0.1  job 1062  recorded submitted  live running
   $ clustrix status 53fba67e0ad224e58afebaacdd8416b8548001919774fca6fe75d694d450a4f5
   53fba67e0ad2  slurm@127.0.0.1  job 1062  recorded submitted  live running
     submitted 2026-11-28 22:11:05, updated 2026-11-28 22:11:05

After ``nap.py`` has printed ``rested``:

.. code-block:: console

   $ clustrix status 53fba67e0ad224e58afebaacdd8416b8548001919774fca6fe75d694d450a4f5
   53fba67e0ad2  slurm@127.0.0.1  job 1062  recorded delivered  live completed  (recorded as delivered)
     submitted 2026-11-28 22:11:05, updated 2026-11-28 22:11:38
   $ clustrix status 0000000000000000000000000000000000000000000000000000000000000000
   No job record 0000000000000000000000000000000000000000000000000000000000000000; clustrix.jobs() lists the records on this machine.
   $ echo $?
   1

The live state is one of ``queued``, ``running``, ``completed``, ``failed``,
``cancelled`` and ``unknown``. A host that cannot be reached gives
``unknown`` and the reason. A record is checked only when it is for the
configured target (backend, host, port, user and ``remote_work_dir``). Any
other record is not checked, and its host is not connected to:

.. code-block:: console

   $ clustrix config --cluster-type local
   Configuration updated successfully!
   Configuration saved to /home/researcher/.clustrix/config.yml
   $ clustrix jobs --live
   53fba67e0ad2  slurm@127.0.0.1  job 1062  recorded delivered  live not checked  (not checked: record is for slurm on 127.0.0.1; configure that target to check it)

For a divided loop, each piece is a job with a record of its own, and the
pieces share a group key (``group`` in :func:`clustrix.jobs`).
``clustrix status GROUP`` shows the loop as a whole (``loop e81cb1dfaa77: 4 of 4
done, live completed`` for one that has finished), then one line per piece.
A HuggingFace job's line shows its namespace where a host would be
(``huggingface@contextlab``). See :doc:`resuming_jobs`.

``clustrix cancel KEY``
-----------------------

``clustrix cancel KEY`` stops a recorded job as an interrupted call stops
it: ``scancel`` on SLURM, a kill of the job's process on an ssh host. Its
record then says ``cancelled``, so the next identical call submits it again.
With a loop's group key it cancels every piece that has not finished. A job
that has already completed or failed is left alone: a completed one's
result can still be collected. ``status`` and ``cancel`` both take the
twelve characters ``clustrix jobs`` shows. The exit status is non-zero when
nothing was cancelled, for an unknown key, and for a record for another
target, which is refused without connecting to its host.

Here ``nap.py`` called ``nap(600)`` from another terminal:

.. code-block:: console

   $ clustrix jobs --live
   c266f8b32ad3  slurm@127.0.0.1  job 1538  recorded submitted  live running
   $ clustrix cancel c266f8b32ad3
   c266f8b32ad3  slurm@127.0.0.1  job 1538  recorded submitted  cancelled
   $ clustrix jobs --live
   c266f8b32ad3  slurm@127.0.0.1  job 1538  recorded cancelled  live cancelled  (recorded as cancelled)
   $ clustrix cancel c266f8b32ad3
   c266f8b32ad3  slurm@127.0.0.1  job 1538  recorded cancelled  not cancelled: recorded as cancelled
   $ echo $?
   1

The waiting ``nap.py`` then ended with
``JobFailedError: Job 1538 was cancelled (according to sacct:
state=CANCELLED ...)``. A cancel line shows the state the record had when
it was read, then the outcome.

``clustrix ssh-setup``
----------------------

Generates an SSH key, installs the public key on the host using your
password once, and optionally writes a ``~/.ssh/config`` entry. See
:doc:`ssh_setup`.

.. code-block:: console

   $ clustrix ssh-setup --help
   Usage: clustrix ssh-setup [OPTIONS]

     Set up SSH keys for cluster authentication.

   Options:
     --host TEXT               Cluster hostname  [required]
     --user TEXT               Username for cluster access  [required]
     --port INTEGER            SSH port (default: 22)
     --alias TEXT              Alias name for SSH config entry
     --key-type [ed25519|rsa]  SSH key type
     --force-refresh           Force generation of new SSH keys
     --key-file TEXT           A key to check first (default: the configured
                               key_file, when the configuration names this
                               host)
     --help                    Show this message and exit.

It first looks for a key that already works and stops if it finds one: the
``--key-file`` given, used as given; or else the configured ``key_file`` when
the configuration's ``cluster_host`` is this ``--host`` and the credential
gate releases the key to it -- a working-directory ``clustrix.yml`` or an
unlisted ``CLUSTRIX_CONFIG_DIR`` cannot set ``key_file`` at all (see
:doc:`configuration`); then the keys in ``~/.ssh``. It
then prompts for the password; the password is not accepted as an option. In
this documentation build the command was run up to the password prompt and
not beyond it.

``clustrix credentials``
------------------------

Manages the credential file ``<config dir>/.env``.

.. code-block:: console

   $ clustrix credentials --help
   Usage: clustrix credentials [OPTIONS] COMMAND [ARGS]...

     Manage Clustrix credentials.

   Options:
     --help  Show this message and exit.

   Commands:
     edit   Open credential file in editor.
     list   List available credentials (values masked).
     reset  Reset credential file to template.
     setup  Interactive credential setup wizard.
     test   Test all configured credentials; exit 1 unless every one works.

.. code-block:: console

   $ clustrix credentials list
   🔑 Clustrix Credential Status
   ==================================================
   📁 Config Directory: /home/researcher/.clustrix
   📄 Credential File: /home/researcher/.clustrix/.env
   📋 .env File Exists: ✅

   📊 Credential Sources:
     ✅ DotEnvCredentialSource
     ✅ EnvironmentCredentialSource
     ❌ GitHubActionsCredentialSource

   🔐 Available Credentials:
     ❌ SSH: Not configured
     ❌ HUGGINGFACE: Not configured

   💡 No credentials configured. Run 'clustrix credentials setup' to get started.

Two credential kinds exist, ``SSH`` and ``HUGGINGFACE``. An environment
variable overrides the same name in ``.env``, except ``SSH_HOST``: the host
a stored credential names comes only from ``.env``, and only when the secret
it vouches for came from there too. An exported ``SSH_HOST`` names no host.

Values in ``.env`` are written in single quotes and read literally. A value
such as ``pa$$word`` or ``${HOME}`` is used exactly as written; there is no
``${VAR}`` expansion.

A stored SSH credential is offered only to the host it names (``SSH_HOST``),
or to a host that came from a configuration source you chose. A host named
by a configuration file that was merely found in the working directory does
not receive stored credentials, and a directory selected by
``CLUSTRIX_CONFIG_DIR`` that ``clustrix trust-config-dir`` has not listed
does not set the host at all; see :doc:`configuration`.

``credentials setup``, ``edit`` and ``reset`` are interactive and were not
run for this page.
