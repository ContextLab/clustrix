.. _parallel-loops:

Loop parallelisation
====================

If a function decorated with ``@cluster`` contains a loop whose iterations do
not depend on each other, Clustrix runs the iterations in parallel and returns
what the function would have returned. The function is not rewritten by you
and takes no special arguments.

This page says which loops qualify, where the pieces run, what is checked
while they run, and what cannot be checked at all. The implementation is
``clustrix/parallelize.py``.

.. contents:: On this page
   :local:
   :depth: 1

An example
----------

.. code-block:: python

   import math

   import clustrix
   from clustrix import cluster, configure

   configure(cluster_type="local")


   @cluster(cores=4)
   def simulate(seeds):
       totals = []
       for seed in seeds:
           total = 0.0
           for i in range(1, 200_000):
               total += math.sin(seed + i) / i
           totals.append(total)
       return max(totals)


   print(clustrix.explain(simulate))
   print(simulate(range(8)))

Saved as a script and run on a 4-CPU machine, this prints:

.. code-block:: text

   simulate:
     line 12: `for seed in seeds` -- SPLIT
         collected in order: totals
         private to each iteration: i, seed, total
     code before the loop runs in the caller
     code after the loop runs in the caller
     its calls: nothing found that keeps the loop in order
   1.0707919409038549

The return value is the same object a plain call returns: here a float, not a
list of per-worker results.

``clustrix.explain``
--------------------

.. autofunction:: clustrix.explain
   :no-index:

``explain`` takes a function (decorated or not), runs nothing, and returns a
string. Print it before relying on a loop being divided. Its last line says
whether a call the loop makes keeps it in order (below, "What the loop's
calls decide"), naming the call or the library class and where the loop
reached it; read without the values the function has before the loop or the
items, a call reached through them is decided when the function runs. For a
loop that cannot be divided it gives the line and the reason:

.. code-block:: python

   import clustrix


   def running_total(values):
       total = 0
       history = []
       for value in values:
           total = total + value
           history.append(total)
       return history


   print(clustrix.explain(running_total))

.. code-block:: text

   running_total:
     line 7: `for value in values` -- not split
         line 8: total is read before the iteration assigns it, so it carries a value from the previous iteration

Which loops are divided
-----------------------

Only a statement at the top level of the decorated function is considered:

* a ``for`` loop, or
* a statement that is one comprehension with a single ``for``
  (``squares = [f(x) for x in xs]``).

A ``while`` loop, a loop inside a helper function that the decorated function
calls, and a loop nested under ``if``, ``with`` or ``try`` are not considered;
``explain`` reports ``no loop at the top level of the function to split``.
At most one loop per function is divided: the first that qualifies.

Every name the loop body uses must be one of three kinds.

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Kind
     - Meaning
   * - private to each iteration
     - Assigned in the body before it is read there, and not used after the
       loop.
   * - read-only
     - Defined before the loop and only read in it.
   * - collected in order
     - Defined before the loop and only written in it, by ``acc.append(x)``
       (or another method call whose result is discarded), ``acc[k] = v``,
       ``acc.attr = v``, ``acc += v`` or ``acc = acc + v`` -- and of a type
       whose write is known to do nothing else (below).

Writes to a collected name are not performed by the workers. Each write is
recorded, and the records are replayed on the real object in the original
iteration order after all pieces have finished. The result is therefore the
one a sequential run produces, including the order of a list, the insertion
order of a dict and the rounding of a floating-point sum.

A write made later must do nothing the loop's other calls could have seen,
so the loop is divided only when the object it writes to is exactly one of
these, checked before any piece runs:

* a built-in container: ``list``, ``dict``, ``set``, ``deque``,
  ``defaultdict``, ``OrderedDict``, ``Counter`` (any method but ``sort``),
* a NumPy array or torch tensor, for ``a[i] = v``; a pandas ``DataFrame``,
  for ``df[column] = values`` with a plain label as ``column``,
* a number, text, container, array, tensor or pandas object, for ``+=``,
* a plain attribute of an object of yours (no property, no
  ``__setattr__``), or a listed container it holds
  (``run.losses.append(v)``),
* a logger, when every handler, filter and formatter it reaches is a
  library's.

A method of a class of yours (``results.add(x)``), of a progress bar
(``bar.update(1)``), a figure, a writer or a random generator keeps the loop
in order, and so does a key whose ``__hash__`` or ``__eq__``, or a
``default_factory``, does more than compute. Collect into a container and
hand it to the object after the loop to have such a loop divided.

What prevents a split
~~~~~~~~~~~~~~~~~~~~~

Each line below is the reason ``explain`` printed for a function written to
trigger it.

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - In the loop
     - Reported as
   * - A value carried between iterations
     - ``total is read before the iteration assigns it, so it carries a value
       from the previous iteration``
   * - ``break``
     - ``break stops the loop early, so later iterations depend on earlier
       ones``
   * - ``return``
     - ``the loop body returns``
   * - A variable assigned in the loop and used after it (this includes the
       loop variable)
     - ``last is assigned in the loop and used after it, which depends on
       which iteration ran last``
   * - A change to something the function did not create (a module-level
       list, array or object; a variable of an enclosing function)
     - ``RESULTS is not created in this function and the loop changes it; a
       change made in a worker would be lost. Create it inside the function
       and return it``
   * - The global ``random`` or ``numpy.random`` generator, **including
       seeding it** in each iteration, and torch's process-wide generator
       (``torch.rand``, ``randn``, ``randint``, ``manual_seed``, ... called
       without ``generator=``)
     - ``random.seed() uses a random generator shared by the whole process, so
       what it returns and what it leaves behind depend on the order of the
       iterations; create one per iteration instead, e.g. rng =
       np.random.default_rng(seed + i)``
   * - The same, in a function of your project that the body calls, read
       from that function's source (and the ones it calls, four deep). torch
       gets torch's advice
     - ``train_once() calls torch.manual_seed() (train_once, line 7),
       which uses a random generator shared by the whole process, ...;
       create one per iteration and pass it as generator=, e.g. g =
       torch.Generator().manual_seed(seed + i); torch.rand(3,
       generator=g)``
   * - A value passed to a function of your project that changes it: a
       method called as a statement of its own, its result unused, on the
       parameter or on a name bound to it or to part of it (``o.step()``,
       ``p = o; p.zero_grad()``); a built-in container's changing method
       anywhere in an expression (``x = o.pop()``, ``o.append(v)``,
       ``o.update(...)``, ...); an attribute or item assigned, deleted or
       augmented (``o.n += 1``, ``vars(o)[k] = v``); ``setattr``/``delattr``
       on it -- there or in a function it passes the value on to. Any other
       method whose result is used (``pattern.match(s)``, ``df.query(q)``,
       ``model.predict(X)``) is not taken to change its object: if it does,
       the run-time comparison of state below sees it
     - ``opt is passed to train_epoch, which changes it (opt, line 19), so
       an iteration can see what an earlier one did``
   * - A module global changed by a function of your project the body
       calls: one it declares ``global`` and assigns, an attribute or item
       of a module-level name stored or augmented (``STATE["n"] += 1``), a
       built-in container's changing method called on one
       (``CACHE.append(v)``), or ``next()`` on one (``next(COUNTER)``)
     - ``bump() changes the module global STATE (bump, line 4), which every
       iteration shares; a piece would change its own copy``
   * - The same in the body itself, where the change is a built-in
       container's changing method inside an expression
       (``out.append(state.setdefault(k, 0))``) or is made through a name
       bound in the body (``p = opt; p.step()``). ``out.append(opt.step())``
       is left to the run-time checks
     - ``the loop changes opt (a method called on it, or on a name bound to
       it, inside an expression), so an iteration can see what an earlier
       one did``
   * - A global looked up by a computed name, in the body or in a function
       of your project it calls: ``globals()[...]``, ``vars(module)``,
       ``module.__dict__``, ``getattr(module, name)`` with ``name`` not a
       literal, ``eval``, ``exec``, ``__import__``
     - ``the loop looks a global up by a computed name (globals(), vars(),
       getattr(module, name), ...), so which values it reads cannot be
       known before it runs``
   * - A function defined before the loop that reads a variable the loop, or
       the code after it, assigns
     - ``a function defined before the loop reads total, which is assigned
       again in or after the loop; it would go on seeing the old value``
   * - Inside the loop's own ``try`` or ``with``, any write to a collector
       (a name defined before the loop; ``with open(p, "w") as fh:
       fh.write(...)`` changes ``fh``, which belongs to the iteration, and
       is divided) other than ``acc.append(v)``, ``acc.appendleft(v)`` and ``acc[k] = v``:
       ``counts[k] += 1`` under ``except KeyError``, ``seen.remove(x)`` under
       ``contextlib.suppress``, and ``extend``, ``add``, ``update``,
       ``insert`` or ``total += v``, each of which can raise for an argument
       of the wrong kind. The three that are postponed are postponed only on
       an exact ``list`` or ``collections.deque`` (``append``,
       ``appendleft``) or ``dict`` (``acc[k] = v``, its key hashed when the
       write is logged, inside the handler); that is checked before any
       piece runs, and on any other type, a subclass included, the loop runs
       in order.
     - ``counts is changed inside try or with by something that can raise,
       and whether it raises decides what the loop does next; a split would
       make the change after the loop``
   * - A file opened for appending in the loop: ``open(p, "a")``,
       ``path.open("a")``, ``df.to_csv(p, mode="a")`` (any ``mode=`` that
       appends). Divided, the pieces would append in the order they ran,
       not the loop's. A file of its own per item (``open(f"{i}.txt",
       "w")``) is divided
     - ``row.to_csv(...) opens a file for appending; divided, the pieces
       would append to it in the order they ran, not the loop's``
   * - Assigning to an attribute of a function, class or module
       (``f.count = ...``)
     - ``f is not created in this function and the loop changes it; ...``
   * - ``for box.last in xs`` -- a loop target that is not a plain variable
     - ``the loop assigns each item to box.last, which is not a plain
       variable, so every iteration writes to the same place``

Some functions are not analysed at all, and ``explain`` says ``not analysed``
with the reason:

* a function containing a ``global`` or ``nonlocal`` statement, anywhere;
* a function wrapped by another decorator (``@cluster`` on top of
  ``@functools.wraps``-style wrapper): the split would be made from the inner
  function's source and skip the wrapper. Put ``@cluster`` directly on the
  function that has the loop;
* a method that uses ``super()`` or a class-private name (``self.__x``);
* a function whose file was edited after it was imported, so the source on
  disk is no longer the code that runs;
* a generator, a coroutine, a ``functools.partial``, a callable object.

A function whose loop is not divided still runs, as one unit. Locally, a
warning says that ``cores`` had no effect for that function.

.. note::

   Reusing a loop variable name later in the function counts as "used after
   the loop". Two consecutive loops that both use ``for v in ...`` leave the
   first one undivided for that reason. Give them different variable names.

Where the pieces run
--------------------

.. list-table::
   :header-rows: 1
   :widths: 18 82

   * - Backend
     - What happens
   * - ``local`` (no ``cluster_host``)
     - The loop is divided among ``cores`` worker processes on this machine.
       ``cores=-1`` means every CPU available to the process
       (``SLURM_CPUS_PER_TASK`` is honoured, then the CPU affinity mask), and
       so does giving neither ``cores`` nor ``default_cores``. A
       ``default_cores`` you set -- with ``configure()``, in
       ``ClusterConfig(...)`` or in a file, 4 included -- caps it. When
       ``gpus`` is not given and ``nvidia-smi`` lists GPUs, each worker is
       given one of them through ``CUDA_VISIBLE_DEVICES``, in turn (see
       below). The code before and after the loop runs in the calling
       process. ``async_submit=True`` runs the same divided loop on a thread
       and returns a handle at once.
   * - ``ssh``, ``slurm``
     - The items are cut into at most ``max_parallel_jobs`` contiguous pieces
       and each piece is submitted as one job with the resources the
       decorator names: ``@cluster(cores=4, memory="8GB")`` describes each
       job, not the total. The code before and after the loop runs as its own
       job, unless it only unpacks arguments or returns what was collected,
       in which case it runs in the caller. If one job fails, the jobs after
       it are cancelled and the error is raised. If the code before the
       loop makes or changes files by a relative path (``os.makedirs(
       "results")``, ``open("log.txt", "w")``, ``Path("out").mkdir()``),
       the function runs as one job instead, with a warning: that code would
       run in a job directory of its own, and the pieces, each in another,
       would not find what it made. Running them all in one directory is
       not done, because inputs are linked into each job's own directory
       (:ref:`limitation-input-files`). Make the directory inside the loop
       (``os.makedirs("results", exist_ok=True)``) or use an absolute path.
   * - ``huggingface``
     - Same as ``ssh``/``slurm``: one HuggingFace job per piece. A divided
       loop is not among the cases that were run on HuggingFace Jobs
       (:ref:`backend-evidence`).

``cores=-1`` with ``cluster_type="slurm"`` raises ``ValueError``: a scheduler
has to be asked for a number.

Local behaviour in more detail
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* The workers are ordinary Python subprocesses that are kept between calls.
  They are not started with ``multiprocessing``, so a script without an
  ``if __name__ == "__main__":`` guard is not re-run inside each worker.
* The first call of a function divides its loop and measures, in the workers,
  what an iteration costs: the time of the ``for`` statement alone, not the
  checks each piece makes before and after its iterations. A later call is divided only if that measurement
  says the whole loop would take at least 0.2 seconds; otherwise it runs in
  the calling process, and is timed again. With logging at ``INFO`` the
  message is, for example, ``tiny: its loop is too short to be worth dividing
  (about 0.001s in all); it runs in this process.`` The measurement is per
  iteration and comes from the previous call, so a small test run followed
  by the real one with heavier arguments runs the real one undivided; when
  that run takes 0.2 s or more, a ``WARNING`` says so (``... this call took
  12.4s. The next call is divided.``).
* Starting the workers costs about 1 to 4 seconds the first time; they are
  kept for later calls.
* What the iterations print is shown after the loop has finished, in
  iteration order.
* Each worker's numerical libraries are told their share of the CPUs
  (``OMP_NUM_THREADS``, ``OPENBLAS_NUM_THREADS``, ``MKL_NUM_THREADS``,
  ``NUMEXPR_NUM_THREADS``, ``VECLIB_MAXIMUM_THREADS``: the CPUs divided by
  the workers), GPU workers included. A variable you set yourself is left as
  it is.
* A decorated function called from inside an iteration that is already
  running in a worker is not divided again.
* The workers do not outlive the process that started them. If it is killed
  -- ``SIGTERM``, ``SIGKILL``, a restarted notebook kernel -- each worker
  exits within about a second, in the middle of whatever iteration it was
  running: a file that iteration was writing is left as it is, and a
  process the iteration itself started is not stopped.
* The loop's items are listed before it is divided only when they come from
  a container or an iterator that merely walks one; a generator runs the
  loop in order (see `What is checked while the loop runs`_).

On SLURM
~~~~~~~~

The function below was run against a single-node SLURM installation with
``max_parallel_jobs=4``. It returns the job ID each iteration saw.

.. code-block:: python

   # cluster-required: needs a SLURM login node
   from clustrix import cluster, configure

   configure(
       cluster_type="slurm",
       cluster_host="login.cluster.example.edu",
       username="researcher",
       remote_work_dir="/scratch/researcher/clustrix",
       max_parallel_jobs=4,
   )


   @cluster(cores=1, memory="500MB", time="00:05:00")
   def job_ids(n):
       import os

       seen = []
       for i in range(n):
           seen.append((i, os.environ.get("SLURM_JOB_ID")))
       return seen


   print(job_ids(8))

.. code-block:: text

   INFO clustrix.decorator: job_ids: running its loop as 4 job(s) of up to 2 iteration(s).
   [(0, '196'), (1, '196'), (2, '197'), (3, '197'), (4, '198'), (5, '198'), (6, '199'), (7, '199')]

There are no SLURM job arrays yet. Each piece is a separate ``sbatch``
submission, and Clustrix does not throttle beyond ``max_parallel_jobs``
(default 100); set it to what your site allows.

A job has a cost of its own whatever it computes: submission, waiting in
the queue, finding the environment, starting two interpreters, collecting
the result. On the single-node SLURM installation used for testing, a
simulated user's loop of 1000 iterations that did 0.0005 s of work in all
ran as 100 jobs and took 207 s. Each piece now times its own iterations.
When a divided run spent at least 10 s, and more than ten times the
iterations' work, on everything else (not counting the time the first job took to find or build the environment), a warning says so; and the next call
of that function runs its loop as one job (with a warning) unless the work
expected from the last measurement has grown to a tenth of what the jobs
cost. ``parallel=False`` says so in the code; a lower ``max_parallel_jobs``
makes fewer, larger jobs.

Files a job writes stay on the cluster and are not brought back. When a
job succeeds its directory is deleted (``cleanup_on_success=True``, the
default), so a result that contains paths inside job directories
(``os.path.abspath("out.txt")`` returned from an iteration) is reported
with a warning: those files are gone. Write them under an absolute path of
your own, return their contents, or set ``cleanup_on_success=False``.

Stopping a call that is waiting for jobs
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

On ``ssh`` and ``slurm``, interrupting the call cancels the jobs it started
and has not collected -- the pieces of a divided loop, or the one job of a
function that was not divided:

* **Ctrl-C** (``KeyboardInterrupt``), in a terminal or a notebook.
* **SIGTERM** -- ``kill``, a batch system's time limit, a notebook server
  shutting down. While a call waits, clustrix turns the signal into an
  exception in the main thread, the jobs are cancelled, and the process
  then ends by SIGTERM as it would have (exit status 143 in a shell). If
  your program has installed its own SIGTERM handler, that handler is left
  in charge: the jobs are cancelled if it raises (``sys.exit`` does) and
  keep running if it returns. A call made from a thread other than the main
  one is not covered by SIGTERM. With ``async_submit=True``, Ctrl-C in
  ``get_result()``, and Ctrl-C or SIGTERM while Python waits for
  outstanding jobs at exit, cancel them too.

When one piece of a divided loop fails -- it raised, its submission was
refused, the environment build outlasted ``venv_setup_timeout``, or the
connection timed out -- the loop's other pieces that are still queued or
running are cancelled, and the exception carries a note naming them (on
Python 3.11 and later; the log says so on every version). Pieces that had
finished keep their results for an identical call.

Not covered: **SIGKILL** (``kill -9``), a crash of the interpreter, and
loss of power or network cannot be caught. The jobs stay on the cluster:
``clustrix jobs`` lists them, ``clustrix cancel KEY`` (a piece's key, or the
loop's group key for every piece) stops them, and calling the function again
takes back the pieces that finished and runs only the rest. A job that
outlasts ``job_wait_timeout`` is not cancelled, and neither are the loop's
other pieces: the client stopped waiting, but the job may only be queued,
as for a single job (the exception is ``JobWaitTimeout``, a
``TimeoutError``).

What is checked while the loop runs
-----------------------------------

Reading source code can show that a loop is unsafe to divide. It cannot show
that one is safe, because it cannot see what a called function does. These
checks on real values run behind the source analysis:

Aliasing
   Before any piece is sent, everything the body reads -- its values, the
   items, and a generator it loops over -- is searched for any object that
   can also be reached from what the loop collects into (``seen = out``
   followed by ``out.append(f(seen, x))``), and for any NumPy array or torch
   tensor whose memory overlaps an array or tensor the loop collects into:
   ``torch.from_numpy(out)``, ``out.numpy()``, ``out.view(-1)`` and
   ``np.frombuffer(out)`` share memory without reaching each other. The
   search follows containers, attributes, closures, classes and NumPy
   object arrays, and what the code the body calls reaches: the module
   globals a function of your project names (called plainly, as a method,
   a property or a metaclass property), its closure cells and defaults, and
   the data of your classes and of the project modules it has imported --
   ``HOLDER["out"] = out`` followed by ``out.append(len(seen()))``, where
   ``seen`` returns ``HOLDER["out"]``. It visits at most five million
   objects; beyond that the loop runs in order, because an unfinished
   search has shown nothing.

Items produced as the loop goes
   A list, a dict, an array, a ``range`` and iterators that only walk those
   (``zip``, ``enumerate``, ``reversed``, ``itertools.product``, ...) are
   listed before the loop is divided -- only when everything they will pull
   from is, all the way down, such a container of exactly that type (not a
   subclass, which may define its own ``__iter__``). ``itertools.chain``
   pulls from each of its arguments, and ``chain.from_iterable(x)`` from
   each element of ``x``, so those must be containers too:
   ``chain.from_iterable([batches(log)])`` over a generator, or
   ``chain(range(2), LazyIterable())``, runs in order. Listed early, the
   generator's side effects all happened before the first iteration, and
   one that raised half way left nothing of the iterations before it. A generator, ``map``, ``filter``, an
   open file or any other iterator is **not**: it may read what the loop
   changes, raise half way, print, or never end, and listing it first would
   move all of that to before the first iteration. Such a loop runs in order
   and the message says ``it runs over a generator, which produces its items
   as the loop goes; wrap it in list(...) if they can all be produced before
   the first iteration``. So ``for p in Path(d).glob("*.csv")`` is divided
   only as ``sorted(Path(d).glob("*.csv"))``. The same happens when the body
   can reach the iterator it runs over (``next(it)`` inside ``for x in it``),
   and for an object whose iteration is its own Python code (a class with an
   ``__iter__``) or a proxy's target's (a ``types.MappingProxyType`` or a
   ``weakref.proxy`` of such an object): it is asked for its iterator once,
   as the loop would ask, and that iterator is judged.

   When the loop is run in order after all, it runs over the object itself
   only if iterating it again runs no Python code: exactly a ``list``,
   ``tuple``, ``range``, ``str``, ``bytes``, ``bytearray``, ``dict`` or one of
   its views, ``set``, ``frozenset``, ``collections.deque``,
   ``collections.defaultdict``, ``array.array`` or ``numpy.ndarray``. So an
   iteration reads each item when it reaches it, as in a direct call. Any
   other object -- a subclass of these, an ``OrderedDict`` (its iteration
   hashes each key), a proxy, a ``memoryview`` -- is run over as the items
   listed before the loop.

   A few library producers whose source was read and found to only read
   what they were made from are listed early too (``listable`` in
   ``clustrix/library_calls.json``, each entry with its reason): a pandas
   ``groupby``, an ``Index``, a ``Series``, ``df.iterrows()``,
   ``df.items()``, ``df.itertuples()``, a NumPy ``flat`` iterator, and
   scikit-learn's ``KFold``-family, ``ShuffleSplit``-family and
   ``TimeSeriesSplit`` ``.split()``. Not when the object is a subclass from
   another package or holds an object of one; not a splitter that shuffles
   with a ``random_state`` other than an int (it would draw from a generator
   the body may share); and not when the body can reach the frame or Series
   the items are taken from (``scale(df)`` inside ``for k, g in
   df.groupby(...)``), since a change it made would reach a later item. An
   ``Index`` cannot be changed in place, and a splitter reads ``X`` when the
   first fold is asked for, so for those the body may reach them.

Mutation
   Each piece fingerprints, before and after it runs, the values it reads,
   the items it was given, and all the state the loop can reach other than
   its own variables. A difference means an iteration changed something the
   others share, and the loop runs in order. That state is found by the same
   search as random generators (below), starting from what the body names
   and following calls, attributes, bound methods, classes, closures and
   defaults, through every function of your project it reaches:

   * the module-level data each such function's code names;
   * its closure cells (``nonlocal count; count += 1``), its defaults and
     keyword-only defaults (``def f(x, seen=[])``) and its own attributes
     (``f.calls += 1``);
   * every module of your project it imports -- ``import m``, ``from m
     import x``, ``importlib.import_module("m")`` with the name written out
     -- all of that module's data (``m.counter += 1``); a module reached as
     ``m.attribute`` contributes the attributes the code names;
   * the data in the ``__dict__`` of every class of your project it
     reaches, the class of every value it reaches among them
     (``type(self).n += 1``, ``K.n += 1`` in a ``staticmethod``,
     ``cls.items.append(x)`` in a ``classmethod``, a class in another
     module).

   Modules, functions, classes and a function's cache
   (``functools.lru_cache``, ``functools.cache``) count as code, not data: a
   cache fills in each worker and is not compared. That changes nothing for
   a cached function whose result the loop only reads; a mutable result the
   loop changes (``table().append(x)``) is each worker's own, and the
   divided loop's answer is wrong with no check to see it.

   A fingerprint is two digests: of the value's pickle and of its state --
   containers by their contents, arrays by their data, tensors by their data
   and ``.grad`` (``backward()`` accumulates there, which a tensor's pickle
   leaves out), a torch module by its parameters, buffers and submodules
   (and every attribute a subclass of your project adds), an optimizer by
   its ``state_dict()``, an instance of a class of your project by its
   attributes and slots, anything else by its pickle. The second sees a
   change to an object whose pickle leaves out what changed.

   State that cannot be read -- an object that cannot be pickled, such as a
   ``queue.Queue``, a lock, an open file or a socket -- makes the loop run in
   order before anything is divided, with the reason naming it: ``the global
   JOBS of tasks (a Queue) cannot be read, so a change to it in a piece could
   not be seen``. What the loop collects into is the only state exempt, as
   described above.

Values whose pickle loses their state
   Each piece is sent a pickled copy. Before anything is divided, every
   value the body reads, and the module-level data its functions name, is
   compared with a pickled copy of itself by the state digest above. One
   that differs (a ``__reduce__`` that returns a fresh object, a
   ``__getstate__`` that drops a counter) is not divided: a piece would
   start from an empty copy, and a change made to it there could not be
   seen. The message says ``the pickle of memory does not keep its state,
   so a change to it in a piece could not be seen``. A DataFrame, a NumPy
   array, a fitted scikit-learn estimator and a trained torch model and
   optimizer pass this check.

   Some values pickle as a name that only the calling script can resolve:
   a ``functools.lru_cache`` function defined in the script, or an object
   whose ``__reduce__`` returns the name of one of the script's globals. A
   worker's ``__main__`` is not the script, so a local worker cannot load
   the piece. The loop then runs in order in the calling process, and the
   message says so, naming what could not be found (``what the loop needs
   could not be loaded in a worker process (AttributeError was raised while
   unpickling it: nothing named cached_square could be found there)``). Pieces that
   did load had already run, so anything they do besides computing happened
   in that attempt as well.

State the caller set
   A worker imports a module of your project from its file, so a value set
   on it before the call (``model.DT = 0.01``) is not what a helper reading
   ``model.DT`` sees there. The caller's digest of the module-level data
   the loop's functions reach goes with each piece, which compares it with
   its own before its first iteration. When they differ and the loop
   changed nothing, the message says ``the global DT of model is not what
   it is here``, and the loop runs in order -- after the pieces ran, so
   their side effects happened once already. Pass such a setting as an
   argument.

Values too big to compare
   The state digest reads at most 100000 objects of one value. A value the
   loop reads or reaches that holds more (a list of that many lists), and a
   piece's items that do, are not divided over: a digest of part of them
   would be the same before and after a change to the rest. The message
   says ``holds more than 100000 objects to compare``.

Hidden randomness
   The state of the global ``random`` and NumPy generators, and of torch's
   CPU generator, is compared around each piece, which catches a helper that
   draws from them. torch's CUDA generators are not read (that would
   initialise CUDA); a GPU's random state is listed below.

   So is every other random generator the loop can reach: a
   ``random.Random``, a NumPy ``Generator``, ``RandomState``, bit generator
   or ``SeedSequence`` (``spawn`` moves only the last), and, when torch is
   already loaded, a ``torch.Generator``. The search starts from what the
   body names and follows containers, attributes, closures, default
   arguments, bound methods, classes, and the globals that a function's code
   names; a module is entered only through the attributes the code that
   reached it names. That covers ``rng = np.random.default_rng(0)`` at
   module level read by a helper, the same in an imported project module,
   in a helper's default argument, in a module-level object
   (``NET.run(a)``), and ``model.RNG.normal()`` written in the body. A
   simulated user's loops of each kind were divided before this check, and
   every piece drew the same numbers. A generator that appears during a
   piece (one made on first use) counts as moved. Dict keys are searched as
   well as values. Only the bit generator's state is read, never the object
   pickled -- and, for a generator with an instance ``__dict__`` (a
   ``random.Random`` subclass whose ``random()`` keeps a counter there,
   which ``getstate()`` does not show and its pickle drops), that
   ``__dict__`` too. A function without readable source that looks globals
   up by a computed name has all of its module's globals searched. Functions and classes of the
   standard library and of installed packages are not entered, so a
   generator kept inside an installed library is not seen. The search
   visits at most five million objects; beyond that the loop runs in
   order.

Identity
   An object that existed before the loop is not copied into what the loop
   collects: ``out.append(row)`` collects ``row`` itself, so a later
   ``row.append(1)`` shows in ``out`` exactly as in a sequential run. This
   holds for objects found through containers and attributes, and through
   your project's code: a global, default or closure of a function, an
   attribute of a class (a ``MISSING = object()`` sentinel). One that has no
   such path -- an element of a set, what ``lru_cache`` holds -- keeps the
   loop in order.

What comes back
   What the loop collects is made in another process, so each piece checks,
   after its loop, that a copy is as good as the original. Each object must
   be one that existed before the loop (above), or be of a type whose copy
   is known to be complete and be held by nothing but the results. Known
   are numbers, text, dates, paths, containers, NumPy arrays (read-only and
   masked ones and polynomials included), torch tensors, pandas objects,
   random generators, objects of your own classes whose pickle keeps all of
   them, and fitted scikit-learn models built from these. A NaN stays one
   object wherever it was one, since ``in`` finds it by that. Kept in order:

   * a tensor with a graph (``loss`` rather than ``loss.item()``), or with a
     gradient,
   * a view, or a ``detach()``, of memory something else still holds,
   * an exception: its traceback and its cause do not survive a copy,
   * a sympy expression: sympy keeps equal expressions as one object, and
     some of what one means rests on that,
   * an object whose class leaves part of it out of its pickle, a class or a
     function made in the loop, a generator, a lock, an open file,
   * an object of a compiled library that is not on the list.

   The references to an object are counted to tell whether anything else
   holds it. From Python 3.14, and on a build without the GIL, that count
   cannot be relied on, and a loop that collects anything but plain values
   runs in order there.

When a check fails, the split is abandoned and the original loop runs once,
in order. The code before the loop is not run a second time. A warning says
why, and says so when the failed attempt had already run the loop's side
effects once:

.. code-block:: python

   from clustrix import cluster, configure

   configure(cluster_type="local")


   @cluster(cores=4)
   def mutates_shared(rows):
       out = []
       for row in rows:
           row.append(1)
           out.append(len(row))
       return out


   print(mutates_shared([[0], [1], [2], [3]]))

.. code-block:: text

   WARNING clustrix.decorator: mutates_shared: not split -- the loop changed the items being looped over, which its iterations share. That was found after the loop had been run in pieces, so anything it does besides computing (writing a file, calling a service) happened in that attempt as well. The loop ran in order instead, so the result is the one a direct call gives. It will not be divided again in this session; pass parallel=False to say so in the code.
   [2, 2, 2, 2]

What the loop's calls decide
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Before anything is divided, clustrix reads every call the loop makes --
into your project's functions, methods and classes, as below -- and looks
each library call up in ``clustrix/library_calls.json``. Four kinds keep
the loop in order:

* a call that changes state of the process no check reads:
  ``matplotlib.pyplot`` (each piece would draw into its own process's
  current figure, and the caller's ``savefig`` would save an empty plot),
  the module-level ``logging.info(...)``-style functions (which configure
  the root logger when it has no handler) and logging configuration
  (``setLevel``, ``addHandler``, ``basicConfig``), ``os.chdir``,
  ``np.seterr``, ``warnings.filterwarnings``, seeding a generator,
  ``torch.set_*``;
* a record handed to a logger the loop does not own (``LOG.info(...)``,
  ``LOG`` a module-level logger, or one a helper uses): in a piece it goes
  to the worker's handlers, which are not yours, so a handler you added in
  this process (a file, a list a test reads, a notebook's) would not get
  it. That was measured: such a handler received nothing from a divided
  loop. A logger bound to a variable of the function before the loop
  (``log = logging.getLogger(__name__)``) is not called in the pieces: its
  calls are made here after the loop, in order, and the loop is divided if
  every handler it reaches is a library's (one you wrote runs your code);
* a library call the table does not list, whose effects cannot be told;
* a call that tells which object it is handed: ``id(x)``, ``hash(x)``,
  ``sys.getrefcount(x)``. A piece has copies, for which the answer is
  another. (``hash()`` inside a ``__hash__`` is not one.)

A package in the table is listed for what its functions compute. One of them
that sets something every caller shares is not covered by that: it is told by
its name (``set...``, ``reset...``, ``register...``, ``enable...``,
``use``) or because its own code assigns a global, in the version you have
installed (``calendar.setfirstweekday``, ``np.setbufsize``,
``matplotlib.style.use``, ``Sized.register``). What such a function calls in
turn is not read. As a second check, the settings of the libraries loaded --
those of ``calendar``, ``zoneinfo``, ``socket``, NumPy, SciPy, matplotlib,
scikit-learn, torch and every logger -- are read before and after each
piece's loop, and one that changed, or that you had set and the worker has
not, runs the loop in order.

The calls of the code *before* the loop are read too: it runs once, in the
caller, so a setting it makes there (``pd.set_option(...)``,
``np.set_printoptions(...)``, ``np.seterr(...)``) is not one the pieces, in
other processes, have, and the loop runs in order (``pandas.set_option(),
before the loop, changes state of the process that the pieces would not
have``). Seeding a process-wide generator there is the exception: what a
piece draws from one is refused or caught whatever it was seeded with.

A collector's method call whose result is unused is made after the loop, in
order, like ``out.append(v)``: only a built-in container's or a logger's,
which leave what they are handed as it was. ``rng.shuffle(deck)`` or
``model.fit(X)`` on an object from before the loop keeps it in order.

An operator counts as a call of its operand's class: ``a + b``, ``a < b``,
``x in c``, ``c[k] = v``, ``for _ in c``, ``with c:``, a property read, and
``sorted(xs)`` comparing its elements. A builtin type's method computes; a
class of your project has its method read; a library class's is looked up
in the table. When the operand's type cannot be told before the loop runs,
every class of your project the loop can reach that defines the method is
read, and each library the loop calls or reaches must list the operator as
safe on what it makes (``operators`` in the table: the standard library,
NumPy, pandas, torch, SciPy, scikit-learn, xarray, polars and JAX); otherwise
the loop runs in order, unless you trust that library. An in-place operator on a
view of an array the loop reaches (``v = OUTER[:]; v += 1``) changes that
array, which its state digest sees after the pieces ran: the loop then
runs in order.

.. code-block:: text

   WARNING clustrix.decorator: plots: not split -- line 9: matplotlib.pyplot.plot() changes state of the process that no check reads, so pieces in other processes would each start from their own and the caller's would not be changed. The loop ran in order instead, ...

If an unlisted package only computes -- changes nothing but the arguments
it is handed and reaches nothing outside the process (no file, socket,
process or global setting) -- say so, and its calls count as safe:

.. code-block:: python

   @cluster(cores=8, trust=["mylib"])     # covers mylib.sub.f as well
   def score_all(items):
       return [mylib.score(item) for item in items]

That is your assertion, not a check: clustrix does not read ``mylib``'s
code. Calls with effects outside the process (files, sockets) and calls
whose value differs between processes (a pid, a clock) are divided as
before; what they give up is the witness below.

The overlap witness
~~~~~~~~~~~~~~~~~~~

When every call the loop makes is to your project's code (read from its
source, through helpers, methods, ``functools.partial`` and lambdas; a
class through the ``__new__``, ``__init__`` and ``__post_init__`` it
inherits, ``self.method()`` and ``super()``) or to a library function
listed as safe in ``clustrix/library_calls.json`` (or trusted) -- and every
function such a library call is handed (``map(f, xs)``,
``sorted(xs, key=f)``, ``df.apply(f)``) is one of those too, known before
the loop runs (a function the loop picks from a list as it goes gives no
witness) -- each piece runs the first item of the piece after it once more, after its own items. What that extra iteration
prints, logs or warns is thrown away, and it writes to a log of its own.
The caller compares what it wrote with what the same iteration wrote as the
first of its own piece. If they differ, an iteration depends on what earlier
ones left behind somewhere no digest reads, and the loop runs again in
order::

    @functools.lru_cache(maxsize=None)
    def table():
        return []

    def count(x):
        t = table()
        t.append(x)
        return len(t)

    # out.append(count(x)) over 8 items in 4 pieces came back
    # [1, 2, 1, 2, 1, 2, 1, 2]; now: "iteration 3 gave a different result
    # when run again after iterations 1-2 in their process than it did as
    # the first of its own piece", and the loop runs in order.

It costs one iteration per piece. It is a sample, not a proof: one
iteration at each boundary, compared by what it wrote. A loop that calls
anything with effects outside the process, or a function clustrix does not
know, gets no witness (``logging.DEBUG`` says why), because the extra
iteration would happen for real. That includes a method called on a value
the loop makes, whose type is not known before it runs, unless its name is
one no common type uses for anything but computing (``strip``, ``append``,
``sum``, ``reshape``: ``pure_methods`` in the table): ``x.fit(...)`` or
``row.get(...)`` gives no witness. Packages that read or write files are
listed function by function (``pandas.concat`` is safe,
``pandas.read_csv`` and a frame's ``to_*`` methods are not; a name the table
does not list keeps the loop in order, above). The witness is skipped too for a loop
that records a process id, a clock, an ``id()``, the working directory,
an environment variable or the host name, which would differ between the two runs by itself (each ssh or
slurm piece runs in its own job directory, with its own
``CUDA_VISIBLE_DEVICES``).

.. _parallel-loops-unseen:

What no check can see
---------------------

The checks cover the values the loop was handed. They do not cover state that
lives anywhere else:

* which object a number, a string, or a tuple or frozenset of those is:
  ``1.5 is x`` can be true in a direct call and false in a divided one.
  (NaN is kept: above.) For the same reason ``repr()`` of an object without
  one of its own shows another address,
* the memory layout of an array: one that is not contiguous comes back
  contiguous, with the same values,
* state a compiled object of a listed type keeps where neither its pickle
  nor its attributes show it,
* a global reached through ``sys.modules[name]`` or a frame
  (``inspect.currentframe()``, ``sys._getframe()``), and the part of a
  library object its pickle leaves out (a ``logging.Logger`` travels as its
  name; ``LOG.setLevel(...)`` in the loop keeps it in order, as a listed
  stateful call) -- except where the overlap witness (above) sees the next
  iteration come out differently,
* state the search above does not reach: a module of your project
  imported by a computed name (``import_module(name)``), the module
  globals, class attributes and caches of the standard library and of
  installed packages (their functions and classes are not entered), a
  function's cache (counted as code, above), and anything held only by C
  code. The reachable state that is fingerprinted covers ``RESULTS.append(i)``
  on a list a helper returned -- a shape from an adversarial review in which
  a direct call returned 8 and the divided one 0, each worker appending to
  its own copy,
* a library's internal state, a random generator inside an installed
  library included, and a function's effects that its source does not show
  (a method called on an object whose type is not known before it runs,
  code compiled from a string, code of an installed package),
* files and databases,
* a GPU's random state,
* process-wide settings made before the loop other than those every piece
  is given as the caller's: NumPy's error handling and print options
  (``np.seterr``, ``np.set_printoptions``), the ``decimal`` context, the
  recursion limit, ``sys.set_int_max_str_digits``, the locale's
  ``LC_COLLATE``, ``LC_TIME``, ``LC_NUMERIC`` and ``LC_MONETARY``, pandas
  options, matplotlib ``rcParams`` (not ``backend``) and torch's default
  dtype; a local worker also starts with the interpreter's flags (``-O``,
  ``-X``, ``-W``; not ``-E``, ``-I`` or ``-P``). The settings of a library
  the worker cannot import are left out. On ``ssh``, ``slurm`` or
  HuggingFace each setting sent is checked against a closed list -- exact
  keys, exact value types: NumPy's options and error actions, the
  ``decimal`` context's fields, pandas' ``display``, ``mode``, ``compute``
  and ``future`` options clustrix lists, the ``rcParams`` of how a figure
  is drawn that it lists (no hook, path or command), torch's floating
  dtypes -- and anything else changed (``np.set_printoptions(formatter=...)``,
  ``figure.hooks``, a pandas ``styler`` option) keeps the loop in one job,
  so that nothing but plain listed values is sent. Not carried, anywhere:
  the umask (a file a piece writes gets its process's), ``LC_CTYPE`` (set
  from the environment in every process), ``sys.float_repr_style`` and
  the hash seed, torch's thread count (it changes the order of a float
  sum), and on a job the interpreter's flags; an environment variable
  assigned, or a setting changed by an unlisted or trusted library, is not
  seen, and a worker process does not have it. ``np.seterr(...="call")``
  or ``"log"`` keeps the loop in order everywhere: the function
  ``np.seterrcall`` set is not given to a piece. A locale is sent to a job
  only as a name (letters, digits, ``_ . @ -``), never a path. When the
  loop is not divided over ``ssh``, ``slurm`` or HuggingFace and runs in
  order as one job, that job runs under its own process's settings, as
  any job does: none of the settings above is carried to it,
* a library function replaced by another library's own function
  (``json.dumps = orjson.dumps``): a worker imports ``json`` as it is.
  Where the loop's code reads a library module's attribute that holds a
  function, lambda, class or ``functools.partial`` of your project
  (``json.dumps = my_dumps``), the loop runs in order; another library's
  object put there is not told from the library's own,
* an object one of your modules' globals holds and the loop is handed too
  (``x in m.REG`` over ``list(m.REG)``) is one object in a piece only as
  far as it is found: where the loop's code reads that global by a name
  written in it, or a value sent holds it, and it is not a number, a
  string, a class, a module, a NumPy dtype or an object pickling gives back
  as itself, the loop runs in order before any piece runs; one reached only
  by a name computed at run time is not seen,
* of an error a piece raised, only its top-level ``args`` that were the
  piece's items or the values it was handed are your own objects again
  (``error.args[0] is item``); an object nested in one, an attribute of the
  exception, its notes and the members of an exception group are the
  piece's copies,
* a module attribute assigned at run time is seen in part. Each global of
  your project's modules (``settings.SCALE = 10`` after ``import
  settings``) is sent with the pieces and put in the worker's module before
  any iteration runs, its state checked there; a piece whose module holds
  the caller's value already uses its own. When the loop reaches the
  module as an object and one of its globals cannot be read, the loop runs
  in order before any piece runs. When the worker's module differs and the
  caller's value cannot be sent (it cannot be pickled, or its pickle is
  over 1 MB), every piece that meets it stops before its first iteration
  and the loop runs in order -- but a piece in another worker whose module
  already held the caller's value may have run by then, so what it does
  besides computing may happen twice. A module the loop does not reach is
  compared without its functions' code (a function edited in its file
  after you imported it is not seen there), a value of it holding more
  than 10000 objects is not compared, one whose pickle is over 100 kB is
  not sent (a piece whose module holds another keeps its own), and a
  module a piece imports only while it runs is compared after the piece
  ran. The globals sent are those of the modules the loop reaches, of the
  modules they import, and of any an earlier call's local pieces had; a
  job on an ``ssh``/``slurm``/HuggingFace host is sent, by value, only
  those the loop's code reads by a name written in it (a name a function
  looks up in its own module; an attribute named on a module or on a
  top-level class of yours -- not ``self.N``, not ``cfg.KEY`` on an
  ordinary object, not a name computed at run time, not what only the
  code before or after the loop reads), and no digest of anything: the
  job
  digests what its own modules hold and its loop reaches, returns that
  with its result, and your process compares. On those backends a
  difference is therefore found only after the pieces ran, and what they
  did besides computing (writing a file, calling a service) happens again
  when the loop then runs in order -- which happens whenever a module
  global you changed after importing it, read by the loop or not, is not
  among those sent; local workers are checked before any piece runs. A
  piece
  that has another of your modules (one it imported by a route clustrix
  does not see, such as unpickling an item) reports its globals, which
  are compared after it ran: where one differs, the loop runs again in
  order, and what the pieces did besides computing happened twice. A
  global you deleted (``del settings.EXTRA``) is still the file's
  in a piece -- or the value an earlier call put in a reused worker. The
  flags a piece's ``decimal`` arithmetic raises (``Inexact``) are not set
  in your context. Local workers are kept
  between calls; each task carries the caller's ``sys.path``, and a worker
  one of whose imported modules has changed on disk since hands the task
  to a freshly started worker,
* the iteration order of a set of strings (or of anything else hashed by
  content or address): it depends on the process, as it does between two
  runs of Python. ``list(vocabulary)`` inside the loop and after it can
  disagree. Sort such a set. Setting ``PYTHONHASHSEED`` is not enough: the
  workers inherit it, but a set rebuilt from a pickle can still iterate in
  a different order from the one it was copied from,
* ``sys.argv`` and other state of the interpreter that started the program,
* a change to the part of an installed library's object that its pickle
  leaves out (the state of such an object is its pickle); an object of
  your project whose pickle leaves its state out is refused (above).

Such side effects still happen once per iteration, but in an unspecified
order across pieces, and in a different process from the caller. In a local
run, a helper that stored each item in a module-level dict left that dict
empty in the calling process, because the writes happened in the workers.

If the iterations of your loop communicate through anything other than the
names the table above describes, turn the feature off for that function.

When an iteration raises
~~~~~~~~~~~~~~~~~~~~~~~~

Only an error from the first piece is raised as it is, and only when that
piece passes the same checks its result would have had to pass: it changed
nothing its iterations share, drew from no random number generator the
loop can reach, and started from the state the caller has (a project
module a worker imports afresh does not have what the caller set after
importing it). Such a piece starts from what a direct call starts from and
runs the first iterations, so its error is the one a direct call raises. A
first piece that fails one of those checks may have raised an error a
direct call never meets -- one drawn from a worker's own generator, or a
``KeyError`` from a module setting the caller made -- and so may a later
piece, which starts without what the iterations before it changed (through
a helper whose effect no check sees, say). In each of these cases, and when
the error cannot be placed in the first piece, the loop is run again, in
order (in the calling process locally, as one job on a cluster), a warning
says so and why, and what that run does is the answer: the value a direct
call returns, or the error it raises. Locally, the loop is
also run again in order when it collects into something the caller passed
in, so that object holds what was collected before the error, as it would
after a direct call; and when a write the split postpones could itself have
raised (``remaining.remove(x)``), so that whichever error comes first in
order is the one raised. On a cluster the caller's objects are never
touched, with or without a split.

Any exception the loop's own code raises counts, ``BaseException`` too: a
``class Stop(BaseException)``, a ``KeyboardInterrupt`` or ``GeneratorExit``
raised in an iteration is handled like a ``ValueError``. A call of
``sys.exit()`` in the loop body keeps the loop in order. A ``SystemExit``
raised in an iteration otherwise (``raise SystemExit(3)``, or ``sys.exit``
in a helper whose source is not available) is raised in the caller, as a
direct call exits: the first piece's as it is, a later piece's by running
the loop in order -- locally and on ``ssh`` or ``slurm``. A job that is not
part of a divided loop and calls ``sys.exit()`` ends with its status, as it
ends a direct call's process, and the call fails. Each piece's iterations run under
the caller's warning filters and ``defaultaction``, wherever the piece
runs: a warning the caller has made an error
(``warnings.simplefilter("error")``) is raised in the iteration that
warns, as in a direct call (a filter by module matches the loop's own
module), and one it ignores is ignored. A job is sent a filter's warning
category, other than a builtin one, by its name, and matches it by name.
A job on ``ssh`` or ``slurm`` that
is not a piece of a divided loop runs under its own filters. A local
piece's warnings that the filters let through are issued again in the
calling process, under its filters: as many as a direct call shows under
``"always"``, once under ``"default"``. A job's are in its log. What a
``"default"``, ``"once"`` or ``"module"`` filter shows depends on the
warnings before it, which a piece does not have: a body that records
warnings (``catch_warnings(record=True)``) or replaces ``showwarning``
while such a filter applies is found after its piece has run, and the
loop runs again in order (found through ``warnings.catch_warnings``: a
``catch_warnings`` imported by name before the call is not watched). Ctrl-C and
SIGTERM are not the loop's: they stop the call, cancel its jobs and run
nothing again, whether they reach the calling process or a local worker.
A SIGINT a job receives (``scancel --signal=INT``) fails that job with
``KeyboardInterrupt``, which is raised as it is, with no second run.

Only an error the loop's own code raised in an iteration is answered by
running the loop again. Anything else from a piece -- a result whose
signature does not verify, a host key that does not match, a lost
connection, a job that failed, was cancelled or ran out of memory, a local
worker that died -- is raised as it is, and no second run or job is
started.

What the pieces printed is shown only with the error it came with; when the
loop runs again in order, that run prints. What the pieces wrote elsewhere
(a file, a service) has happened, once for the divided attempt and again
for the run in order, and iterations after the failing one may have run.

On Python 3.11 and later an error from the first piece carries a note
naming the iteration, for example ``Raised in iteration 3 of 12 (a dict of
1 item) of the loop in sweep, which clustrix had divided among processes;
the results of the other iterations are not returned. ...`` The item itself
is shown only when it is a number, ``bool``, ``None``, or a short tuple
(exactly ``tuple``, not a namedtuple or other subclass) of those
(``iteration 3 of 12 (item 0.7)``). Anything else, ``str`` and ``bytes``
included -- they are often paths, names or tokens -- is named by its type
and length (``iteration 3 of 12 (a str of 14 characters)``), because the
note is printed and logged. The exception keeps the item, unrendered, as
``error._clustrix_failed_item``. An error that no iteration raised -- a job
that outlasted ``job_wait_timeout``, an environment that could not be built
-- is raised as it is, with no such note, and the loop is not run again.

As in a direct call, one failing iteration means no return value. To keep
the results of the others, catch the error inside the body and collect it:

.. code-block:: python

   from clustrix import cluster, configure

   configure(cluster_type="local")


   @cluster(cores=4)
   def sweep(alphas):
       results = {}
       for alpha in alphas:
           try:
               results[alpha] = 1 / (alpha - 0.7)
           except ZeroDivisionError as error:
               results[alpha] = error
       return results


   print(sweep([0.5, 0.6, 0.7, 0.8]))

.. code-block:: text

   {0.5: -5.000000000000001, 0.6: -10.000000000000002, 0.7: ZeroDivisionError('float division by zero'), 0.8: 9.999999999999991}

Any write to ``results`` inside ``try`` other than ``results[k] = v``,
``append`` and ``appendleft`` keeps the loop undivided (see the table
above). There is no ``on_error`` option.

.. _parallel-loops-gpus:

GPUs
----

``@cluster(gpus=N)`` says that each job needs ``N`` GPUs. For a divided loop
that means each piece.

.. code-block:: python

   from clustrix import cluster, configure

   configure(cluster_type="slurm", cluster_host="login.example.edu",
             username="researcher", default_partition="gpu",
             max_parallel_jobs=8)


   @cluster(gpus=1, cores=4, memory="16GB", time="04:00:00")
   def train_all(settings):
       scores = {}
       for name, setting in settings.items():
           scores[name] = train_and_score(setting)   # one job, one GPU, each
       return scores

.. list-table::
   :header-rows: 1
   :widths: 18 82

   * - Backend
     - What ``gpus=N`` does
   * - ``slurm``
     - Adds ``#SBATCH --gres=gpu:N`` to every job. The scheduler chooses the
       devices, sets ``CUDA_VISIBLE_DEVICES`` in the job and holds a job
       back while the devices are busy. A request the partition cannot meet
       is refused by ``sbatch``, and that message is what you see.
   * - ``ssh``
     - There is no scheduler, so every call first asks the host which GPUs
       it has (once per Python session) and raises if there are fewer than
       ``N``. When a loop is divided, each piece is given its own devices
       through ``CUDA_VISIBLE_DEVICES``, and there are no more pieces than
       ``GPUs // N``. A function whose loop is not divided is one job,
       given the first ``N`` devices. Nothing stops two such calls made at
       once from both being given them: there is no scheduler.
   * - local
     - The same, with worker processes in place of jobs: at most
       ``min(cores, GPUs // N)`` workers, each started seeing only its own
       devices. A function that is not divided runs in this process and
       sees every GPU it does.
   * - local, ``gpus`` not given
     - A divided loop keeps one worker per CPU, and each worker is started
       with one of the GPUs this process may use in ``CUDA_VISIBLE_DEVICES``,
       in turn: with 12 workers and 8 GPUs, four GPUs are each shared by two
       workers. The assignment is logged at INFO by ``clustrix.decorator``.
       With no ``nvidia-smi``, or ``CUDA_VISIBLE_DEVICES=""``, nothing is
       set; a function that is not divided, and ``gpus=0``, are left alone.
   * - ``huggingface``
     - No effect, with a warning. The hardware is the flavor: pass
       ``hf_flavor``.

If the host or this machine has fewer GPUs than one job needs, the call
raises ``ValueError`` (``gpus=1 was requested and 0 GPU(s) were found on
...``) instead of running without one. That holds on every local and
``ssh`` route -- a function with no loop, ``cores=1``, ``parallel=False``
and ``async_submit=True`` included -- and nothing is submitted.

The GPUs counted are the ones the calling process may use. If
``CUDA_VISIBLE_DEVICES`` is set -- by a scheduler, a container or you --
the devices handed to the pieces are taken from *that* list, in its order
and its spelling (indices or ``GPU-...`` UUIDs): a process restricted to
device ``3`` gives its workers device ``3``, never ``0``. An entry is used
only if ``nvidia-smi`` lists such a device, so a variable left in a shell
profile on a machine without a GPU does not count as one. On an ``ssh``
host the variable is read from the environment a job would start in.

.. warning::

   How far this has been run. The output is in
   ``docs/evidence/usecase-matrix.txt``.

   On an ``ssh`` host with eight RTX A6000s, 24 of 24 cases returned the
   correct answer. A function with ``gpus=1`` computed on ``NVIDIA RTX
   A6000`` with PyTorch ``2.15.0+cu132``, and a divided loop with ``gpus=1``
   ran as 4 pieces whose ``CUDA_VISIBLE_DEVICES`` were ``0``, ``1``, ``2``
   and ``3``.

   On a GPU partition of a university SLURM cluster, 24 of 24 cases returned
   the correct answer. The computation ran on ``NVIDIA A100 80GB PCIe MIG
   3g.40gb``. The 4 pieces of the divided loop were separate jobs; between
   them they reported two different MIG device ids, three reporting the
   same one.

   The SLURM path was also run against a scheduler configured with two
   placeholder resources of type ``gpu``, which are not graphics cards: the
   request is accepted, two pieces run at a time, and pieces that overlap
   are given different devices
   (``tests/real_world/test_gpu_requests_real.py``).

   Locally (``cluster_type="local"``), on a machine with eight RTX A6000s
   and 64 CPUs, a divided loop with no ``gpus`` ran as 64 worker processes
   whose ``CUDA_VISIBLE_DEVICES`` were ``0`` to ``7``, each value given to
   eight of them, and each saw exactly one device
   (``tests/real_world/test_local_gpu_assignment_real.py``).

   ``gpus=2``, on the same ``ssh`` host: a function with no loop saw
   ``CUDA_VISIBLE_DEVICES`` ``0,1``, PyTorch counted 2 devices, and the
   computation ran on each. A divided loop ran as 4 pieces whose devices
   were ``0,1``, ``2,3``, ``4,5`` and ``6,7``, PyTorch counting 2 in each.
   ``gpus=9`` raised ``ValueError``.

   With ``cluster_type="local"``, run on that host: a divided loop with
   ``gpus=1`` ran as 8 pieces, one device each, ``0`` to ``7``; with
   ``gpus=2`` as 4 pieces, ``0,1`` to ``6,7``, PyTorch counting 2 in each;
   ``gpus=9`` raised ``ValueError``.

   ``gpus=2`` on the SLURM GPU partition: a function with no loop was given
   two ``NVIDIA A100 80GB PCIe MIG 3g.40gb`` instances; PyTorch counted 2
   and the computation ran on each.

   **Not run:** more than two GPUs per job (``gpus=3`` or more); a divided
   loop with ``gpus=2`` on SLURM; and any HuggingFace GPU flavor other than
   ``t4-small``, on which a computation ran on a ``Tesla T4`` with torch
   ``2.15.0+cu132`` (there the flavor is the hardware and ``gpus`` has no
   effect). Check ``CUDA_VISIBLE_DEVICES`` in your first job.

Random state on a GPU is outside what the run-time checks can see; seed it
per iteration, as with any generator.

Sources of randomness that keep no state in the process -- ``secrets``,
``os.urandom``, ``uuid.uuid4``, ``random.SystemRandom`` -- are not checked
and not refused. They read the operating system's random source on every
call, so a divided loop draws from the same distribution as a sequential
one; there is no seed whose sequence dividing would repeat or reorder. The
values themselves differ from run to run, divided or not.

Turning it off
--------------

.. code-block:: python

   from clustrix import cluster, configure

   configure(cluster_type="local", cluster_host=None)


   @cluster(parallel=False)
   def one_unit(values):
       out = []
       for value in values:
           out.append(value * 2)
       return out


   print(one_unit([1, 2, 3]))

``@cluster(parallel=False)`` applies to one function.
``configure(auto_parallel=False)`` applies to every function that does not
say otherwise. The default is on.

Not available
-------------

* SLURM job arrays.
* ``auto_gpu_parallel``. It is accepted, warns, and does nothing. What
  ``gpus=N`` has and has not been run on is in the warning above.
* Division of a loop inside a helper function, or nested under ``if``,
  ``with`` or ``try``.
* An ``on_error`` option that returns the other iterations' results; catch
  the error in the body instead (`When an iteration raises`_).

See also
--------

* :doc:`api/decorator` for the decorator's parameters.
* :doc:`limitations` for limits unrelated to loops.
