.. _parallel-loops:

Loop parallelisation
====================

A loop is divided only where you ask for it, with ``@cluster(parallel=True)``.
Without it, the function runs whole, exactly as you wrote it: clustrix does
not read or change its code. A call does go through a function of clustrix's.
So a function that calls itself reaches Python's recursion limit sooner,
``stacklevel=2`` in a warning names clustrix's file, and ``f.__code__`` and
``inspect.isgeneratorfunction(f)`` tell of clustrix's function and not of yours.

``parallel=True`` is a statement you make about your loop: *no pass depends
on another pass*. Clustrix checks what it can and stops with an error when it
finds that the statement does not hold. It cannot check everything, so the
statement is yours. Dask, Joblib, Numba and Ray work the same way: the person
who writes the loop says that its passes are independent.

In this page, a *pass* is one trip through the loop, and a *piece* is the
group of consecutive passes that one worker process or one job runs.

An example
----------

.. code-block:: python

   import numpy as np
   from clustrix import cluster


   @cluster(parallel=True, cores=4)
   def bootstrap(data, repeats):
       means = []
       for i in range(repeats):
           rng = np.random.default_rng(i)
           sample = rng.choice(data, size=len(data))
           means.append(sample.mean())
       return means


   data = np.random.default_rng(0).normal(size=50)
   means = bootstrap(data, 1000)

The 1000 passes are divided among 4 worker processes. ``means`` comes back in
loop order, as an ordinary call returns it. Each pass makes its own random
generator from ``i``, so the numbers do not depend on how the loop is divided.

The rules
---------

With ``parallel=True`` you say that these four things are true:

1. **No pass uses anything an earlier pass computed or changed.** The only
   exceptions are the ways of collecting results listed below.
2. **The loop does not change what it was given**: arrays, data frames,
   models and lists made before the loop, and objects at the top level of a
   module. Each piece works on its own copy, so such a change would be lost.
3. **Random numbers come from a generator made or seeded inside the pass**,
   from the loop variable. See `Random numbers`_.
4. **Everything the loop reads and everything it collects can be pickled.**
   Locks, database connections and files open for writing cannot, nor can
   compressed or binary files. A text file that ``open()`` opened for reading is
   sent with what it holds; it is clearer to open it in the pass.

Which loop is divided
---------------------

The first ``for`` statement at the top level of the function. If there is
none, the first statement whose value is a list, dictionary or set
comprehension, either directly or as the first argument of a call to a named
function, such as ``np.array([f(x) for x in xs])``.

The ``else`` of a loop runs after it, as usual. A loop inside ``if``, ``with``
or ``try``, or inside a helper function, is not
considered. A function has one divided loop; put a second one in a function of
its own. ``while`` loops are not divided. ``continue`` is allowed anywhere.
``break`` is allowed only in a loop inside the loop, and ``return`` and
``yield`` are not allowed in the loop at all.

The function's source must be available. It is in a script, a module, a
notebook and an IPython session. It is not for a function made with ``exec``.

Collecting results
------------------

These statements in the loop are carried out in the calling process, in loop
order, on your own objects:

.. list-table::
   :header-rows: 1
   :widths: 55 45

   * - Written in the loop
     - Notes
   * - ``out.append(v)``, ``out.extend(v)``, ``seen.add(v)``
     - ``out`` has to be a variable. For ``self.data.append(v)``, write
       ``data = self.data`` before the loop and ``data.append(v)`` in it.
   * - ``out[k] = v``
     - A list item, a dictionary key, an array element or slice, a data
       frame column. Here too ``out`` is a variable, not ``self.out``.
   * - ``out[k].append(v)``, ``out[k][j] = v``
     - A ``defaultdict(list)`` works.
   * - ``table.loc[k] = v``, and ``.iloc``, ``.at``, ``.iat``
     -
   * - ``total += v``, ``out[k] += v``
     - Any operator: ``-=``, ``*=`` and so on. The additions are made in loop
       order.

Printed output, warnings and log records come back too, in loop order, also
from the functions the loop calls. A warning is shown if your warning filters
say so, or those that the pass has set itself. Your own log handlers and filters get the
records, with the message and the traceback as text: a formatter that reads
``record.args`` or ``record.exc_info`` finds nothing there.

The loop must not read what it collects into. ``if len(out) < 10:`` and
``table[i] = 2 * table[i]`` are errors, because a pass cannot see what other
passes collected. For the second, write to a new array.

*What is written.* A pass may change a value after it has written it. The
result is the one an ordinary loop gives: an array keeps the numbers it was
given, and a list keeps the object. ``out.extend(v)``, and ``out += v`` for a
list ``out``, take in the pass what going through ``v`` gives: the rows of an
array or a tensor, the keys of a dictionary. If ``v`` raises an error part-way,
what it gave before is in ``out``, as in an ordinary loop. If ``v`` cannot be
gone through, that is an error at once, in the pass. For a data frame with a column of the type ``object``,
and in some nested collections, clustrix cannot know which of the two applies.
If ``v`` is then changed in the same pass, that is an error: write a copy, such
as ``v.copy()``.

*Lists and arrays.* With NumPy, ``out += an_array`` turns the list ``out`` into
an array. If other statements in the loop add to ``out`` too, that is an error.
``out.extend(an_array)`` keeps the list.

*When it is written.* The statements are carried out after the passes of a
piece have run, outside any ``try`` in the loop. A ``try`` around
``table[i] = text`` therefore does not catch the error of a text that is not a
number. Compute the value in the ``try`` and write it after:

.. code-block:: python

   import numpy as np
   from clustrix import cluster


   @cluster(parallel=True, cores=2)
   def parse(texts):
       table = np.zeros(len(texts))
       for i, text in enumerate(texts):
           try:
               value = float(text)
           except ValueError:
               value = -1
           table[i] = value
       return table


   print(parse(["1.5", "none", "2"]))

.. code-block:: text

   [ 1.5 -1.   2. ]

In the same way, counting with ``try: counts[w] += 1`` and
``except KeyError: counts[w] = 1`` raises a ``KeyError``. Use a ``Counter`` or
a ``defaultdict(int)`` made before the loop.

If a write fails, the rest of its pass has run already, and what that pass
printed is shown. In an ordinary loop it would have stopped there. The text of
the error can also differ a little: it may name another type of iterator, for
example.

The value is computed before the place to write it is looked up. If both
fail, you see the error of the value. In the same way, in
``x = np.array([f(y) for y in ys])`` the passes run before ``np.array`` is
looked up. ``out[k], v = ...``, which collects and
sets a variable in one statement, is an error: use two statements.

Random numbers
--------------

A generator made before the loop is copied to every piece in the same state,
so every piece would draw the same numbers. Make or seed it in the pass:

.. code-block:: python

   import random

   import numpy as np
   from clustrix import cluster


   @cluster(parallel=True, cores=2)
   def draws(repeats):
       out = []
       for i in range(repeats):
           rng = np.random.default_rng(i)
           r = random.Random(i)
           out.append((rng.normal(), r.random()))
       return out


   assert draws(4) == draws(4)

With PyTorch, call ``torch.manual_seed(i)`` at the top of the pass. With
scikit-learn, pass ``random_state=i``.

Some library code draws from the global generator even when the result does
not depend on it: scikit-learn's ``SVC`` and ``Lasso``, and going over a
PyTorch ``DataLoader``, shuffled or not. Pass ``random_state``, or seed the
generator at the top of the pass.

Two studies that both use the seeds 0, 1, 2, ... share their random numbers.
``np.random.default_rng([2024, i])`` gives each study its own.

These are errors:

* drawing from the global generator of ``random``, NumPy or PyTorch (CPU)
  without seeding it in the same pass;
* drawing from a generator made before the loop, also when it is in a helper
  function's module, a default argument, or an object the loop uses or goes
  over, such as a frozen SciPy distribution or a ``scipy.stats.qmc.Sobol``.

Seed the global generators with ``random.seed``, ``np.random.seed`` and
``torch.manual_seed``. Seeding through the generator object itself, as in
``torch.default_generator.manual_seed(i)``, is not noticed, and drawing after it
is an error.

PyTorch's GPU generators, and generators that an installed package keeps for
itself, are not checked. ``secrets``, ``os.urandom`` and ``uuid.uuid4`` have no
seed; they give different numbers on every run, divided or not.

What is checked
---------------

If a check fails, the call stops with ``clustrix.LoopError`` (a
``ValueError``). The message says what was found and what to change, and gives
the line where that is known.
Clustrix does not fall back to running the loop in order.

*When the function is decorated*, before anything runs:

* the function has a loop that can be divided (`Which loop is divided`_);
* no name is read in a pass before the pass gives it a value, which would
  mean that it is carried from one pass to the next. A name that is set only
  under an ``if`` is checked while the loop runs, also inside a ``try``;
* a pass takes no item from what the loop goes over: for
  ``for name in lines: value = next(lines)``, go over ``zip(lines, lines)``;
* a function made before the loop reads no variable that the loop sets, except
  the loop variable itself;
* the loop does not read what it collects into. A function from before the loop
  that reads it is checked while the loop runs, and so is a generator that
  gives the items;
* the loop variable, and names given a value in the loop, are not used after
  the loop.

*While the loop runs*, in each piece:

* what the loop collects into is not used in another way: through a second
  name, a function, an attribute of an object, or a view of the same array.
  ``results = self.results`` before the loop is fine as long as the passes do
  not look at ``self.results``. An ``isinstance`` check of it is not noticed. A
  view of a data frame, a sparse matrix, an ``array.array`` or a ``bytearray``
  is an error once an earlier pass has changed what it shows;
* no unseeded global random generator, and no generator made before the loop,
  was used;
* arrays, data frames, tensors, lists, dictionaries, sets and
  generators the loop was given are the same after the piece as before it;
* the loop does not change the list of folders that ``os.walk`` gives it. The
  walk is finished before the first pass, so that would have no effect;
* in a loop over the rows of the array it writes to, no pass has changed a row
  before that row's own pass;
* everything the loop needs can be sent, and everything it collected can be
  sent back. A tensor that still has its gradient history cannot, in either
  direction: give the loop ``x.detach()``, and collect ``loss.item()`` or
  ``x.detach()``.

An object of any other type, such as a model or an instance of your own
class, may be changed without harm, for example when it fills in a cache. That
gives a *warning* instead of an error: the change is lost. Create the object
inside the loop, or collect what you need from it.

For example:

.. code-block:: python

   from clustrix import LoopError, cluster


   def smooth(xs):
       level, out = 0.0, []
       for x in xs:
           level = 0.9 * level + 0.1 * x
           out.append(level)
       return out


   try:
       cluster(parallel=True)(smooth)
   except LoopError as error:
       print(error)

.. code-block:: text

   smooth (ex.py): line 7: `level` is read before this pass gives
   it a value, so it is carried from one pass to the next. Give it a value in
   each pass first. To add up a total, write `level += ...` and read it after
   the loop.

.. _parallel-loops-unseen:

What is not checked
~~~~~~~~~~~~~~~~~~~

If your loop does one of these, the result can be wrong and nothing says so:

* passes that share something outside Python's memory: a pass that reads a
  file, a database row or a web page another pass wrote;
* a value kept by a module you import: a counter or a list at its top level, or
  on one of its classes, that one of its functions changes. (A random generator
  there is checked, and so are the classes of your own file.)
* an object that leaves out part of itself when it is pickled. A tensor made
  under ``torch.inference_mode()``, for example, arrives as an ordinary one;
* ``isinstance(x, list)``, or ``x is None``, for an ``x`` that is what the loop
  collects into, reached in another way;
* a function that reads the loop variable as a global name;
* an iterator of your own that changes what it yields next because a pass
  changed an item (``os.walk`` is checked);
* a random generator or a counter in a module that is first imported in the
  pass. Import it at the top of your file;
* a collector that is reached through a class or an imported module;
* the order of a set. A set that is sent to a piece or back can have another
  order, whatever is in it: use ``sorted(names)`` where the order matters.
  ``hash()`` of a string also differs between Python processes.

Rare differences that are not in this list may remain. Before you rely on a new
loop, run it on a small input with and without ``parallel=True`` and compare the
two results:

.. code-block:: python

   import numpy as np
   from clustrix import cluster


   def means(data):
       out = []
       for row in data:
           out.append(row.mean())
       return out


   data = np.arange(12.0).reshape(4, 3)
   np.testing.assert_array_equal(
       cluster(parallel=True, cores=2)(means)(data), means(data)
   )

``clustrix.explain``
~~~~~~~~~~~~~~~~~~~~

``clustrix.explain(function)`` says what ``parallel=True`` would do, without
running anything. It takes the plain function or the decorated one:

.. code-block:: text

   bootstrap: the loop at line 9 can be divided.
   Brought back, in loop order:
     line 12: `means.append(sample.mean())`
   Each pass is given a copy of: data
   Whether the passes are independent is for you to know: with parallel=True you say that they are.

Differences from an ordinary call
---------------------------------

*Copies.* Each piece works on copies of what the loop reads, and what it
collects comes back as copies. What one pass collects twice stays one object.
Something made before the loop and collected by passes of two pieces becomes two
objects, and neither is the one you have. ``np.nan``, markers made with
``object()``, and functions and classes of your script, stay the same object. A
collected view of an array or a tensor is an array or a tensor of its own,
without the gaps that the view had between its numbers. The dimensions keep
their order in memory. The ``.grad`` of a
tensor or a model is not copied, to a piece or back. Collect
``p.grad.clone()`` if you need it. A ``backward()`` that adds to the ``.grad``
of a tensor from before the loop is an error, and of a model a warning.

An object of your own class that is used as a key comes back as a new key,
unless the class defines ``__eq__`` and ``__hash__``. If ``out`` already has
``model`` as a key, ``out[model] = score`` in the loop adds a second entry and
leaves the first as it was. Use a name or a number as the key.

*Caches.* A function of your script with ``functools.lru_cache`` starts each
piece with an empty cache of the same size.

*Progress bars.* ``for x in tqdm(xs)`` shows how the items were listed, not how
far the passes are. ``bar.update()`` on a bar made before the loop is an error.

*Last digits.* Results of numerical libraries can differ in the last digits.
Each worker uses fewer threads, and arrays can lie differently in memory.

*Lost changes.* Only what is listed under `Collecting results`_ comes back.
Changes to objects, caches and counters do not. Neither does anything drawn on
matplotlib's current figure: make a figure in the pass and save it.

*Settings.* The pieces run in other processes. Settings made before the loop
are not in force there: ``np.seterr``, ``decimal`` precision, pandas options,
matplotlib ``rcParams``, ``torch.no_grad()``, ``sys.setrecursionlimit``. Make
them inside the loop, at the top of every pass: a setting that one pass makes may
or may not be there in the next. These are passed on: your warning filters, and
on your own machine the environment variables and clustrix's own settings
(``configure``) as they are when the loop starts. With ``async_submit=True``
clustrix's settings are those of when you called the function. A library that
read a variable when it was imported does not read it again. ``sys.argv`` is also
different, and ``input()`` and ``breakpoint()`` do not work in a pass.

*Modules.* A piece imports your modules itself. At the start of a call each is in
the state its import leaves it in, whatever your program changed in it later
(what is seen of an earlier call's changes is under `Locally`_). If you edit a module
after you have imported it, the pieces may run the new code while your program
still has the old: restart Python, or the notebook's kernel.

*Order.* The things to loop over are listed first, so a generator is used up
before the first pass. Each pass gets its item as it was when the generator
gave it, with everything in it, also if the generator fills the same array or
the same list again. Only a class is not copied: if a generator gives the same
class again and again and changes its attributes in between, every pass sees the
last ones. If the passes collect
that array itself, an ordinary loop ends with its last numbers in every place,
and a divided loop with the numbers of each pass. The same holds for the groups
of ``itertools.groupby``, which an ordinary loop finds empty afterwards. Printed
output appears when a piece has finished. The passes of different pieces run at
the same time, so files are written in no fixed order. A file that is never
closed gives its ``ResourceWarning`` at another moment.

*Other programs.* What a program started by the loop prints, for example with
``subprocess.run``, goes to standard error in no fixed order. Capture it with
``capture_output=True`` and print it.

*Functions made in a pass.* A ``lambda: i`` that is collected keeps the ``i``
of its own pass. After an ordinary loop every one of them sees the last ``i``.

*Names in text.* A query in a variable, such as ``df.query(text)``, can use the
function's own variables (``@limit``). It cannot use names at the top level of
the module unless they are also written in the loop. ``globals()`` in the loop
has the names that the loop uses or that are written in a text in it.
``locals()`` has the function's variables. Using one of them that the loop
collects into is an error.

*Classes of your script.* A pass can save an object of a class that is
defined in your script or notebook. To read such a file, the loop must also
name the class; otherwise ``pickle.load`` says it cannot find it. A class in a
module of its own can always be read.

*Names.* The loop variable and names given a value in the loop do not exist
after it.

*Large inputs.* What the loop reads is copied to every piece, and compared
before and after it. An 800 MB array read by 4 workers added about 9 seconds
on the development machine. Load large data inside the loop, from a file, if
that is too slow.

*Short passes.* On the development machine, dividing a loop added about 2
microseconds to each pass, and more to send the item and the result: about 15
microseconds for an array of 32 numbers. With 4 workers, 10,000 passes of 0.1
milliseconds took less than half the time of an ordinary loop, and 10,000 passes
of 0.02 milliseconds took longer.

When a pass fails
-----------------

The exception is raised in your program, with its own type. An attribute of it
that cannot be sent, such as a lock, is left out, and a note says so. What the passes
before it collected is in place, and their output has been shown, as in an
ordinary loop. A note names the pass (Python 3.11 and later show it):

.. code-block:: text

   ValueError: diverged
   In pass 8 of 12 of the loop at line 4 of sweep.
   Raised in another process; its traceback:
   ...

If what failed was writing a collected value, the note says that instead. The
exception then comes from the statement that writes, with the traceback of
your own program.

Later passes may already have run. What they collected is discarded, but files
they wrote exist. To keep the other passes' results, catch the error in the
loop and collect it:

.. code-block:: python

   from clustrix import cluster


   def fit(setting):
       if setting == 0:
           raise ValueError("diverged")
       return 1 / setting


   @cluster(parallel=True, cores=2)
   def fit_all(settings):
       scores = {}
       for setting in settings:
           try:
               score = fit(setting)
           except ValueError as error:
               score = str(error)
           scores[setting] = score
       return scores


   print(fit_all([0, 1, 2]))

.. code-block:: text

   {0: 'diverged', 1: 1.0, 2: 0.5}

Where the pieces run
--------------------

The code before and after the loop runs in your program, on your machine, on
every backend. Only the loop is sent elsewhere.

.. list-table::
   :header-rows: 1
   :widths: 18 82

   * - Backend
     - What happens
   * - ``local``
     - The loop is divided among ``cores`` worker processes. Given neither
       ``cores`` nor ``default_cores``, or ``cores=-1``, there is one for
       every CPU this process may use (``SLURM_CPUS_PER_TASK`` is read first).
       ``cores=1`` uses one worker, under the same rules.
       ``async_submit=True`` runs the same divided loop and returns a handle
       at once.
   * - ``ssh``, ``slurm``
     - The loop is cut into at most ``max_parallel_jobs`` pieces, and each
       piece is one job. ``@cluster(cores=4, memory="8GB")`` describes each
       job, not the total. ``cores=-1`` is an error for ``slurm``: a scheduler
       needs a number.
   * - ``huggingface``
     - One HuggingFace job per piece. This has not been run on HuggingFace
       Jobs (:ref:`backend-evidence`).

On ``ssh``, ``slurm`` and ``huggingface``, ``parallel=True`` together with
``async_submit=True`` is an error.

If the function calls another function marked ``parallel=True`` inside its
loop, the inner loop runs as one piece, in the same process.

Because the code before the loop runs on your machine, a directory it makes
(``os.makedirs("results")``) is not on the cluster. Make it inside the loop.

Locally
~~~~~~~

* The workers are ordinary Python processes, kept between calls. Starting
  them takes about 1 to 4 seconds the first time. A script without an
  ``if __name__ == "__main__":`` guard is not run again in them.
* If a pass changes a setting of its worker, that worker is not used for another
  call: a new one is started. This is noticed for the variables of your own
  modules and of their classes (numbers, texts, lists, dictionaries, sets, and
  objects of the classes that the same module defines, unless a class has
  ``__slots__``); for the numbers, texts and ``True``/``False`` at the top
  level of an installed module; for Python's recursion limit, locale, garbage
  collector and root logger; for the pandas options and the ``rcParams``; and for
  PyTorch's default type and device, gradient mode, number of threads and
  deterministic mode. ``decimal`` and NumPy's ``seterr`` and ``set_printoptions``
  hold for the passes of one piece at most. Any other setting of a library stays
  as the pass left it, until the worker ends with your program.
* The loop is always divided, however short it is. If the passes take
  milliseconds, sending them costs more than it saves: leave ``parallel=True``
  out.
* Each worker's numerical libraries are told their share of the CPUs
  (``OMP_NUM_THREADS`` and the like), unless you set those variables yourself.

Processes that a pass starts locally
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A pass may start processes of its own: ``n_jobs=2`` in scikit-learn,
``multiprocessing``, ``concurrent.futures`` or ``subprocess``. They end when
your program does:

* When the program ends, or Ctrl-C stops the loop, each worker leaves as a
  Python program normally does, so ``atexit`` handlers run. After Ctrl-C the
  pass gets a ``KeyboardInterrupt`` first, so its ``finally`` blocks run. A
  worker that takes longer than 3 seconds is killed. Processes it leaves
  behind are sent SIGTERM and, after 1 second, SIGKILL.
* When one pass fails, the other workers of the loop are stopped in the same
  way.
* When a worker is killed in the middle of a pass (out of memory, for
  example), the processes it started are ended too. Its ``atexit`` handlers
  and ``finally`` blocks do not run.
* When your program itself is killed (``kill``, ``kill -9``), a worker with
  nothing to do leaves normally. One in the middle of a pass is ended at once,
  with what it started. Files it was writing stay unfinished.

What this does not cover:

* A process started in a session of its own (``start_new_session=True``,
  ``setsid``, a daemon) is not ended.
* A server that a pass starts and that should go on after your program must be
  started in a session of its own.
* Ctrl-Z suspends your program, but not a pass that is already running.
* On Windows, Ctrl-C and a failed pass end the other workers at once, without
  their ``finally`` blocks and ``atexit`` handlers. If your program is killed
  there, a pass that is running finishes first. This part has not been run on
  Windows.

On SLURM
~~~~~~~~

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


   @cluster(parallel=True, cores=1, memory="500MB", time="00:05:00")
   def job_ids(n):
       import os

       seen = []
       for i in range(n):
           seen.append((i, os.environ.get("SLURM_JOB_ID")))
       return seen


   print(job_ids(8))

This runs 4 jobs of 2 passes each. In the queue they are named
``job_ids.loop``. Each piece is its own ``sbatch``; there are no job arrays.
``max_parallel_jobs`` is 100 unless you set it. Set it to what your site
allows.

A job costs time whatever it computes: it is submitted, waits in the queue,
finds its environment and starts Python. A loop of 1000 passes that did 0.0005
seconds of work in all once ran as 100 jobs and took 207 seconds. When the
jobs cost at least 10 seconds and more than ten times the work, a warning says
so.

Files a job writes stay on the cluster. When a job succeeds, its directory is
deleted (``cleanup_on_success=True``, the default). A warning is given when a
result contains a path in a deleted directory. Write to an absolute path of
your own, return the contents, or set ``cleanup_on_success=False``.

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


   @cluster(parallel=True, gpus=1, cores=4, memory="16GB", time="04:00:00")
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
   ``docs/evidence/usecase-matrix.txt``. The runs with a divided loop were
   made before ``parallel=True`` was needed to divide one.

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

The random state of a GPU is not checked. Seed it in each pass.

Not available
-------------

* SLURM job arrays.
* ``auto_parallel``. It was removed: no loop is divided without the mark. In
  ``configure()`` and ``ClusterConfig()`` it is an error. In a saved file it
  is ignored.
* ``auto_gpu_parallel``. It is accepted, warns, and does nothing.
* An option that returns the other passes' results when one fails; see
  `When a pass fails`_.

See also
--------

* :doc:`api/decorator` for the decorator's parameters.
* :doc:`limitations` for limits unrelated to loops.
