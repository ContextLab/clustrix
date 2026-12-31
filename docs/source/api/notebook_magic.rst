Notebook magics and the widget
==============================

Install the widget's dependencies with ``pip install "clustrix[widget]"``.

Magics
------

.. code-block:: ipython

   %load_ext clustrix

``%load_ext clustrix`` registers the magics below and puts ``cluster``,
``configure`` and ``get_config`` in the notebook's namespace if those names
are free. ``import clustrix`` also registers the magics. Neither displays
anything.

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Magic
     - Effect
   * - ``%%remote``
     - Shows the configuration widget, then runs the rest of the cell as
       ordinary code.
   * - ``%clustrix status``
     - Prints the backend ``@cluster`` would use now and its default
       resources; for ``ssh`` and ``slurm`` also the host, user and work
       directory. The backend is the one in effect, not the ``cluster_type``
       field: an ``ssh`` or ``slurm`` configuration with
       ``prefer_local_parallel`` set is reported as ``local
       (prefer_local_parallel is set; cluster_type is 'slurm')``. One with no
       ``cluster_host`` is reported as ``backend : none -- a call raises:``
       followed by the ``ValueError`` a ``@cluster`` call made under it
       raises. Returns nothing.
       ``%clustrix`` alone does the same.
   * - ``%clustrix config``
     - Prints the same summary and returns the ``ClusterConfig``.
   * - ``%clustrix config <profile>``
     - Makes a saved profile the live configuration. The profile replaces
       the configuration; it is not merged into it.
   * - ``%clustrix load <file>``
     - Loads a YAML or JSON configuration file.
   * - ``%%clusterfy``
     - Deprecated alias for ``%%remote``. It works and emits a
       ``DeprecationWarning``.

Every form except ``status`` returns the resulting ``ClusterConfig`` (IPython
shows it as the result of the line). Something you named that cannot be used
raises, whichever form named it: ``%clustrix load`` of a file that is missing
(``FileNotFoundError``) or will not load, and ``%clustrix config`` of a
profile that does not exist (``ValueError``, listing the ones that do). The
cell stops there rather than running on the configuration you meant to
replace. A line that is not a command only prints the usage and returns
``None``. From a real IPython session, with the returned values left out:

.. code-block:: text

   In [1]: %load_ext clustrix

   In [2]: %clustrix status
   backend      : local
   resources    : every CPU (12 here), 8GB, 01:00:00

   In [3]: %clustrix config nope
   ...
   ValueError: No profile named 'nope'. Available: HuggingFace Jobs (CPU), HuggingFace Jobs (GPU), Local (all CPUs), SLURM cluster, SSH remote machine

   In [4]: c = %clustrix config SSH remote machine
   ✅ Applied profile 'SSH remote machine'

   In [5]: print(c.cluster_type, c.default_cores, c.cluster_host)
   ssh 4 None

   In [6]: %clustrix frobnicate
   ❌ Unknown command 'frobnicate'. Try: status | config | config <profile> | load <file>

Setting the environment variable ``CLUSTRIX_AUTO_WIDGET=1`` before importing
Clustrix makes the widget appear on import. By default it does not.

The widget
----------

There is one widget, :class:`clustrix.ModernClustrixWidget`.

.. image:: ../_static/widget/first-run.png
   :alt: The widget on first use: the Local (all CPUs) profile, Local selected, not applied
   :width: 640px

The pictures on this page were taken in a real Jupyter Notebook 7 session by
``scripts/render_widget_screenshots.py``, which presses the widget's own
buttons; the connection pictures are against the single-node test cluster
of ``scripts/setup_local_slurm.sh`` (``clx@127.0.0.1:2222``). The widget
takes its colours from the notebook's theme:

.. image:: ../_static/widget/widget-slurm.png
   :alt: The same form in the dark theme with SLURM selected, which adds the Partition field
   :width: 640px

Three things are kept apart
~~~~~~~~~~~~~~~~~~~~~~~~~~~

* **The live configuration**: what ``@cluster`` uses now. The header names
  it ("@cluster currently runs on ...").
* **Saved profiles**: named configurations on disk.
* **The form**: a *draft* of the selected profile. Editing a field changes
  neither the profile nor the live configuration.

**Apply** saves the draft to the profile and makes it the live configuration
in one step. **Revert** discards the draft. A draft survives switching to
another profile and back for as long as the widget exists.

Two indicators
~~~~~~~~~~~~~~

* The pill in the header says only whether the form is what ``@cluster`` is
  using: *applied* or *not applied*.
* The pill beside the **Result** console reports the outcome of the last
  action (for example *connected*, *unknown host*, *export failed*).

Controls
~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Control
     - What it does
   * - Saved profile, Rename to, Duplicate, Delete
     - Choose, rename, copy and remove profiles. Five are provided at first:
       Local (all CPUs), SLURM cluster, SSH remote machine, HuggingFace
       Jobs (CPU) and HuggingFace Jobs (GPU). **Duplicate** copies
       what is on screen except a password or token that was entered: those
       are not copied, are no longer held afterwards, and the result panel
       says so.
   * - Where to run
     - One tile per supported backend: Local, SSH, SLURM, Hugging Face. The
       tiles are built from ``clustrix.config.SUPPORTED_CLUSTER_TYPES``.
   * - CPUs per job, Memory per job, Time limit per job
     - ``default_cores``, ``default_memory``, ``default_time``. On Local,
       CPUs is the number of worker processes a divided loop uses; ``-1``
       means every CPU. Left empty, the field leaves ``default_cores``
       unset, and its placeholder says what that means: every CPU on Local,
       4 for each SSH or SLURM job. A number typed there is applied as
       given, so a Local profile applied with 4 uses 4 workers, not every
       CPU.
   * - Partition
     - ``default_partition`` (SLURM only).
   * - Host, Port, Username
     - ``cluster_host``, ``cluster_port``, ``username`` (SSH and SLURM).
   * - Password
     - Used for this session only. Never written to a profile.
   * - ...or the environment variable that holds the password
     - ``password_env_var``.
   * - SSH key file
     - ``key_file``. Blank means the SSH agent and the default keys.
   * - Set up SSH key
     - Generates a key and installs it on the host, using the password above
       once. "Replace a key that already works" forces a new key.
   * - Directory on the host for job files
     - ``remote_work_dir``.
   * - Namespace, Hardware, Time limit per job, Token
     - HuggingFace Jobs: ``hf_namespace``, ``hf_flavor``,
       ``hf_job_timeout``, and a token used for this session only.
   * - Allow GPU hardware, which is billed per second
     - ``hf_allow_gpu_flavors``.
   * - Test connection
     - Connects and authenticates through the same code a job uses, without
       running a job.
   * - Run test job
     - Runs one small job end to end and shows where it ran. The job installs
       none of your local packages.
   * - Find my groups
     - Hugging Face only. Looks up the resource groups the account has in the
       namespace: one is filled in, several are offered in a list.
   * - Trust this host
     - Appears when a connection is refused because the host is unknown; see
       below.

**Advanced settings** adds: "Install my local packages on the
worker" (``replicate_local_environment``; until you change it, it shows the
default of the chosen backend, off for Hugging Face), "Delete job files on the host
after success" (``cleanup_on_success``), Packages to install for the job
(``cluster_packages``, one per line), Modules to load, the two
environment-variable fields described below, Shell commands to run before
the job, and the profiles file with **Export** and **Import**.

Variables for the job go in one of two fields, side by side, and which one
decides what happens to the value:

.. list-table::
   :header-rows: 1
   :widths: 24 38 38

   * -
     - Environment variables
     - Secret environment variables
   * - Setting
     - ``plain_environment_variables``
     - ``environment_variables``
   * - In the field
     - shown exactly as typed
     - ``NAME=••••`` once the field is left
   * - On **Apply**
     - saved in the profile, in plain text
     - kept in memory for this session; never written
   * - Export / Import
     - travel with the profile
     - not in the file
   * - **Duplicate**
     - copied to the new profile
     - not copied, and no longer held
   * - Notebook saved with widget state
     - in the ``.ipynb``
     - names only

Both take ``NAME=value``, one per line. Put ``OMP_NUM_THREADS=4`` in the
first and ``DB_PASSWORD=...`` in the second; nothing secret belongs in the
first, because it is saved and displayed. A line in the first field that is
not ``NAME=value`` is outlined and quoted in the result console, and Apply
is refused until it is fixed.

A name may be in both fields. The job gets the value from **Secret
environment variables**; the other stays in the profile and is used when no
secret one is held -- in a later session, for instance. The widget says so
in the result console when the second field is left and again on Apply. It
says the same of a name written twice in the first field, where the last
line wins.

.. image:: ../_static/widget/advanced.png
   :alt: The advanced settings expanded under an SSH form that Apply refused as invalid
   :width: 640px

**Export** writes every saved profile to the named file, without
credentials and without edits that have not been applied. **Import**
replaces every profile with the ones in the file. A bare file name is
resolved inside the Clustrix configuration directory.

A host seen for the first time
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Host keys are verified (:ref:`host-key-verification`). When the host is not
in ``known_hosts``, the widget shows the fingerprint of the key the host
offered and a **Trust this host** button. Pressing it records exactly that
key in ``~/.ssh/known_hosts`` and tries again. Check the fingerprint against
the one your cluster's administrators publish before pressing it.

.. image:: ../_static/widget/unknown-host.png
   :alt: Test connection to an unknown host: the SHA256 fingerprint it offered and the Trust this host button
   :width: 640px

After **Trust this host** the connection is retried and the console names
the ``known_hosts`` file the key was recorded in:

.. image:: ../_static/widget/trusted.png
   :alt: After Trust this host: connected, and the key recorded in known_hosts
   :width: 640px

``ssh_host_key_policy`` and ``hf_image`` are never applied from a profile.

.. _security-note:

Security note
~~~~~~~~~~~~~

The widget never writes a password, a token or a secret environment variable
to a profile or to an exported file. (What is typed into the plain
**Environment variables** field is written to both, and to a notebook saved
with widget state: that is what the field is for, and its help line says
so.) The notebook file is a different matter. If
JupyterLab's **Settings → Save Widget State Automatically** is on, the state
of every widget -- whatever is *in* each field -- is stored in the ``.ipynb``
file when the notebook is saved, where anyone who can read the file, or a
repository it is committed to, can read it. So the widget does not leave a
secret in a field:

Password and Token
   When you leave the field, what you typed is moved into the kernel's
   memory and the field is emptied; its placeholder changes to ``entered;
   kept in memory only``. A **Forget** button appears beside the field
   while something is held and drops it. The field is always empty, so
   emptying it does not forget anything -- the button does.

Secret environment variables
   When you leave the field, each value is moved into memory and its line
   is rewritten as ``NAME=••••``. The names stay readable; a value is never
   shown again. To edit:

   * leave a masked line alone and it keeps its value;
   * replace everything after the ``=`` to give a variable a new value;
   * delete a line to remove the variable; add a line to add one;
   * change the name on a masked line to rename the variable (one at a
     time: two renamed in one edit cannot be matched to their values and
     are reported as having none).

   Typing *into* the dots changes nothing and says so. A line that is not
   ``NAME=value`` is removed and reported without being shown back, in case
   it was a secret pasted on its own. One exception: a line that is a
   single valid name with no ``=`` (``DB_PASSWORD``) is kept as typed, on
   the reading that it is a name whose value is still to come -- so a secret
   that happens to look like a name, typed on a line by itself, **is** left
   in the field. Type ``NAME=value``.

With the setting on, a notebook saved after typing a password, a token and
variables into the widget in a real Jupyter Notebook 7 contained none of
the typed values (it does contain the variable *names*). That was checked in
one browser, in the light theme only. With the two variable fields, a
notebook saved the same way contained what was typed into **Environment
variables** and none of the values typed into **Secret environment
variables**; that was checked in headless Chromium against Jupyter
Notebook 7, in the light and the dark theme.

What still applies: a secret typed anywhere else in a notebook -- a code
cell, another widget -- is saved like any other text. If a notebook was
saved with a secret in it, clear its outputs and widget state and change
the secret. An SSH key, the secret environment-variable field, ``HF_TOKEN`` and
``hf auth login`` avoid typing one at all.

In code
-------

.. code-block:: python

   from clustrix import ModernClustrixWidget

   widget = ModernClustrixWidget()
   print(sorted(widget.widgets)[:5])
   print(widget.widgets["cluster_type"].value)
   container = widget.get_widget()   # the ipywidgets container; display it yourself

.. code-block:: text

   ['add_profile_btn', 'advanced_section', 'advanced_toggle', 'applied_pill', 'apply_btn']
   local

A profile can be loaded into the form from an ``https://`` URL, and
applied, from code:

.. code-block:: python

   # cluster-required: fetches a file from the network
   from clustrix import ModernClustrixWidget

   form = ModernClustrixWidget()
   form.load_url("https://example.org/lab/clustrix.yml")   # shows it; applies nothing
   # or, pinned to the file's SHA-256 digest, so that it is trusted:
   # form.load_url(url, sha256="b11d3f9a...")
   form.display()
   form.apply()   # exactly what the Apply button does

``load_url`` imports the file as a profile named after it (``clustrix`` here)
and selects it; loading the same file again replaces that profile rather
than adding a copy, unless it has settings the file does not make.
Without ``sha256=`` the profile is untrusted, and stays so after a restart:
what a URL configuration may not set, and why a host it names is not logged
in to with your credentials, is in :ref:`configuration from a URL
<config-from-a-url>`. With ``sha256=`` the download must have that digest,
and the profile is then trusted as ``configure()`` is; the tutorials load
their configurations this way. ``apply()`` raises
``RuntimeError`` when the form is not applied, and the Result box says why.

``clustrix.configurator()`` displays a new widget and returns ``None``.
``clustrix.configurator(url)`` does the same with the configuration at ``url``
in the form, through ``load_url``; ``sha256=`` pins it. A problem with the file
is shown in the Result box instead of being raised.
``create_modern_cluster_widget()`` returns the container without displaying it.

.. autoclass:: clustrix.ModernClustrixWidget
   :members: get_widget, display, set_status, load_url, show_url, apply
   :no-undoc-members:
   :no-special-members:

.. autofunction:: clustrix.configurator

.. autofunction:: clustrix.create_modern_cluster_widget

.. autofunction:: clustrix.load_ipython_extension
