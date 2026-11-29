# clustrix/ — THE PACKAGE

Flat layout, no subpackages. `__init__.__all__` is the public API; everything else is internal.

## MODULE GROUPS

| Group | Modules | Notes |
|-|-|-|
| Entry | `decorator.py`, `async_executor_simple.py` | `@cluster`; one shared async executor per process |
| Loop division | `parallelize.py`, `loop_workers.py` | `plan`/`explain`/`run`; local workers are plain subprocesses, not `multiprocessing`. The only loop analyser |
| Execution | `executor_core.py`, `executor_connections.py`, `executor_schedulers.py`, `executor_scheduler_status.py`, `hf_jobs.py` | `executor.py` is a compat shim — edit the split modules, not the shim. A local job is refused here: local runs never reach `ClusterExecutor` |
| Config | `config.py`, `profile_manager.py` | `SUPPORTED_CLUSTER_TYPES` is the single backend list; no ClusterType enum |
| Auth/credentials | `auth_fallbacks.py`, `credential_manager.py`, `credential_release.py`, `cli_credentials.py` | Credential priority: an environment variable overrides the same name in `.env`; `.env` supplies the rest; GitHub Actions last. `.env` values are single-quoted and read literally. Every stored SSH secret is released through `credential_release.release_credential` |
| SSH | `ssh_security.py`, `ssh_utils.py` | Host-key policy lives ONLY in `ssh_security.configure_host_key_policy` |
| Notebook | `notebook_magic.py`, `notebook_magic_core.py`, `notebook_magic_fallback.py`, `modern_notebook_widget.py`, `widget_style.py`, `widget_controls.py` | One widget (`ModernClustrixWidget`); `notebook_magic.py` re-exports core; fallback provides no-IPython stubs |
| Data | `auto_stage.py`, `staging.py` | `auto_stage` = input files found and staged on ssh/slurm; `staging` = declared `data_package` objects |
| Misc | `utils.py` (serialization, two-venv commands, env setup, dependency detection), `filesystem.py` (read-only `cluster_*`), `cli.py` | `cli.py` is the `clustrix` entry point (`pyproject [project.scripts]`) |

## CONVENTIONS

- Serialization pairs come in symmetric dill/cloudpickle twins (`serialize_function`/`deserialize_function`, `serialize_result`/`deserialize_result`). Change one side → change both.
- Every remote result is HMAC-SHA256 verified before unpickling; the per-job key arrives as a 0600 file, never baked into world-readable `job.sh`; the job script reads it into an unexported shell variable and deletes it before anything the user wrote runs (`utils.result_key_capture_line`), and only stage 3 is handed it, on descriptor 3, after the function's process has exited. On HF the function runs in a child of the bootstrap, which holds the key (`hf_jobs._function_runner_source`).
- Two-venv execution: VENV1 (only dill/cloudpickle) moves bytes and signs the result; VENV2 runs the function and is the only place user objects exist. Both are built by clustrix (`utils.environment_build_script`: uv and a managed CPython under `<remote_work_dir>/tools/`; nothing installed on the host is used), content-keyed under `<remote_work_dir>/envs/` and reused. Commands generated in `utils.py`; round-trip tests in `tests/unit/test_two_venv_execution.py`.
- Removed config settings raise `ValueError` naming the replacement (`config._removed_setting_reason`) — never silently ignore a stale key.
- Extensive rationale comments with issue refs (#109–#159) are the house style. Keep them current when you change the code they explain.

## ANTI-PATTERNS

Root ANTI-PATTERNS apply in full — the two most likely to bite here: host-key policy only via `ssh_security.configure_host_key_policy`, and dill/cloudpickle only (never stdlib `pickle`) for function/result payloads. Module-local additions:

- No new module may read `cluster_type` as an enum — it is a plain `str`, validated against `SUPPORTED_CLUSTER_TYPES`.
- No test-awareness in production code (checking whether an object is a test double, env sniffing for pytest).
- No UI side effects at import time — widget display is opt-in (`%%remote`, `display_modern_widget()`, or `CLUSTRIX_AUTO_WIDGET=1`).
- No second loop analyser and no second widget.

## MECHANISM NOTES

Moved here from `CLAUDE.md`, which keeps the rules and points at this section. Each detail below exists because a silently wrong answer happened without it.

### Loop division (`parallelize.py`, `loop_workers.py`)

- `plan(func)` classifies every name the loop body touches as private to an iteration, read-only, or a write-only *collector* (`acc.append(x)`, `acc[k] = v`, `acc += v`, `acc = acc + v`, any discarded-result method call). The body never writes a collector: it logs each write, and `post` replays the log in iteration order — no associativity assumption, bit-identical float sums.
- **Refused, with line and reason:** a value carried between iterations, `break`, `return` in the loop, a value used after the loop, a change to anything the function did not create, **any** direct use of the global RNG (seeding included; `random`, `numpy.random`, and torch's `rand`/`randn`/`randint`/`manual_seed`/... without `generator=`, `parallelize._TORCH_RNG_CALLS`), a function defined before the loop that reads a variable assigned later. The same RNG rule, and "a value passed to a function that changes it in place", applied to the project functions the body calls, read from their source (`_helper_blockers`/`_helper`: plain-name and `module.name` calls only, functions that travel by value, four calls deep). "Changes" is `_changes_through` over `_aliases`: on the parameter or a name bound to (part of) it, a method called as a statement of its own (result discarded), a `_MUTATING_METHODS` method (the built-in containers' changing methods) anywhere in an expression, an attribute/item store, delete or augment, `setattr`/`delattr`, `vars(o)[k]`. Any other method whose result is used is not a change from source (an allowlist of reading methods refused regex, pandas and model calls by the dozen); the run-time state digest sees one. `_global_changes` refuses a helper that changes a module global from source: `global X` assigned, a store/augment on an attribute or item of a non-local name, a `_MUTATING_METHODS` call on one, `next()` on one. The body gets the same check for what `_analyse_loop` does not see (a change inside an expression, or through a body-bound alias). A global looked up by a computed name (`_dynamic_lookups`: `globals()`, `vars`, `__dict__`, `eval`, `exec`, `__import__`, `getattr` with a non-literal name) refuses the loop, in the body or a helper.
- **Not analysed at all** (only means what it does in one piece): a `global`/`nonlocal` statement; a function wrapped by another decorator (`plan` never calls `inspect.unwrap` — the wrapper's code would be skipped); code that is not what its source compiles to alone (`_compiles_to`: file edited after import, `super()`, class-private names).
- **Run-time checks** stand behind the static analysis (which can prove a loop unsafe, never safe): anything the body reads (values, items, a generator before it is listed) reaching an object a collector can reach; a read-only value or loop item changed by a chunk; the global `random`/NumPy state or torch's CPU generator moved (`__cx_torch_rng`; NumPy is imported first when installed; torch only when the loop body itself imports it, else it is read only if already loaded, and torch first loaded mid-chunk counts as a change; CUDA generators are not read); any other `random.Random`, NumPy `Generator`/`RandomState`/`BitGenerator`/`SeedSequence` or (torch already loaded) `torch.Generator` reachable from what the body names moved or appeared (`__cx_generators`: through containers, attributes, closures, defaults, bound methods, classes and the globals a function's `co_names` name; a module only through the attributes the referring code names; stdlib/site-packages code not entered; `_WALK_LIMIT`, past which the loop runs in order). The check imports through `importlib`, never an import statement, so it adds nothing to a job's detected requirements; a logged record that changed before the chunk ended (`__cx_seal`); a NumPy view of an array the loop was handed, or of another collected array; a collected value that cannot be copied; a closure made in the loop and kept. A failed check runs `rest` once, in order, on the environment `pre` produced (never `pre` twice).
- Items are listed before dividing only for containers and iterators that merely walk containers (the generated `__cx_lazy` helper; generated helpers are prefixed by `parallelize._P`). A generator, `map`, a file or any other iterator runs in order, unlisted, because listing it would run the producer before the first iteration.
- `__cx_lazy` lists an iterator only if every source it will pull from is, recursively, a walker or a container of an exact plain type; `chain`'s held iterables (its arguments, or `from_iterable`'s elements) are sources too.
- `__cx_generators` also walks dict keys, digests a found generator's instance `__dict__`, and walks every global of a function without source whose code names a dynamic lookup.
- On ssh/slurm every piece is known to pickle before any is submitted, so a piece that cannot be sent starts no job: the first payload (`env` and piece 1) is built, each other piece is pickled alone, and each later payload is built as it is submitted, so `env` is not held once per piece. The not-worth-dividing route (`should_split` false) falls back to the whole function on `CannotShip` like the others.
- `__cx_fingerprint` gives each value (pickle digest, `__cx_state` digest). `__cx_state` digests contents, independent of identity: containers (subclasses too, plus a defaultdict's factory), ndarray/tensor data, a torch `Module`/`Optimizer` by `state_dict()` (plus public attributes of a project subclass), a project class by `__dict__`/slots (plus its pickle when built on a C type), anything else (library objects, C objects) by its cloudpickle bytes; a memo keeps visited objects alive; 100k objects. `__cx_generators(..., shared, reads)` also collects the reachable state, keyed by a description: of each project function it enters, the data globals its code names ("the global X of module"; not modules, types, functions, methods, descriptors, `functools` wrappers such as `lru_cache`, nor the body's own outer names), closure cells ("the variable X of enclosing"), `__defaults__`/`__kwdefaults__`, its own `__dict__`, and the project modules it imports (bytecode `IMPORT_NAME`; `import_module("lit")` from source; a not-yet-imported project module is imported first, so its first import in a piece is not taken for a change); of each project class reached, its non-dunder `__dict__` entries ("the class attribute X of Cls"); of a project module reached by attribute, the named attributes. A function is taken to look globals up by computed name only from its source when it has one (`getattr(self, "n", 0)` does not). The body fingerprints `shared` around the piece; an entry whose fingerprint or state is None counts as changed. `__cx_unkept(values, reached, grads)` refuses an unreadable `reached` entry by name and type, then compares states with the pickled copy (`.grad` only when "grad" is among the names the code uses: torch does not pickle it). `__cx_fingerprint` digests the state before the pickle (reading a StringIO's state creates its `__dict__`, which once misattributed a change). `__cx_aliases` also refuses on overlapping memory between collector and reader arrays/tensors (`__cx_memory`). `__cx_lazy` names the object the loop runs over (`__cx_source`: "an Index", "a tqdm", "DataFrame.iterrows(), a generator" for a library generator). `__cx_dump` pickles a pandas ≥ 3 DataFrame/Series with no object dtypes on its own (a bytes persistent id; copy-on-write makes its shared arrays no view). `_changes_through` counts `out=` keywords; `_global_changes(node, func)` skips names that are modules and names closure variables (`nonlocal`, free variables) as such. `SplitFunctions.keeps(env)` (`__cx_keeps` → `__cx_unkept`) compares the state of each body value, outside value and shared global with that of its cloudpickle round trip in the caller before dividing, and `run` calls `unsplit` on a mismatch. Every digest pickles with `__cx_digest_pickler` (`__cx_state`'s pickle part, `__cx_fingerprint`, `__cx_item_digest`), which writes a torch tensor as its contents: torch pickles storage through `torch.save`, whose bytes name it by address. A module-level `torch.Generator` was refused at random as "does not keep its state", and a failing tensor item went unnamed. `__cx_libraries` is computed once per process (it was per value, and made a tiny loop measure as costly).
- The try/with rule applies to collectors (names defined before the loop); a name that exists only from inside the iteration (`with open(p, "w") as fh: fh.write(...)`) is private to it.
- A piece records the iteration that raised on the exception (`__cx_mark`); `run` adds a note giving its number, and the item only if it is a number, bool, None or a short exact `tuple` of those, else its type and length (never a str or bytes) (`_failed_iteration`, `_shown_item`; the mark carries a cloudpickle digest (`__cx_item_digest`, the same function on both sides), not the item; the item is kept on `error._clustrix_failed_item` only when the digest matches, or when one piece alone fits the position; when several fit by position only, the note names each iteration number and "(which one could not be told)" and no item is kept), and no note for an error no iteration raised. A value that cannot be pickled for a job (`CannotShip`, raised by the decorator's `shipped` with fixed text and the error's type only, the error as `__cause__`; `NotPicklable` likewise) runs `rest`, and if that cannot ship either, the whole function as one job (`__cx_whole`; `pre` then runs twice, and is said).
- A collector write inside `try`/`with` is postponed only if it cannot raise (`_may_be_deferred`/`_conditional_kind`): `acc.append(v)`/`acc.appendleft(v)` (`_APPENDING_METHODS`) on an exact `list` or `deque`, and `acc[k] = v` on an exact `dict`, its key hashed when the write is logged. The type is checked before any chunk runs (`__cx_kinds`); another type runs the loop in order. `extend`, `add`, `update`, `insert`, `acc[k] += v` and `total += v` there are refused.
- Module-level data the body names is fingerprinted and keeps its identity. The log never copies an object that existed before the loop: `__cx_dump` writes it as a path (variable or item, then list/tuple index, dict-value position, attribute) and `__cx_load` in `post` puts the original back.
- A `map_chunks` backend that cannot pickle raises `parallelize.CannotShip`.
- Locally, `cores` is the worker count (`-1`: every CPU this process may use; `SLURM_CPUS_PER_TASK` before the affinity mask). `ClusterConfig.default_cores` defaults to `config._CoresNotGiven(4)`, an `int` subclass that `config.default_cores_were_given` tells apart from a 4 somebody wrote; `config_document`/`strip_secret_fields` leave the unset one out of saved files. Each worker gets `CPUs // workers` BLAS/OpenMP threads (`loop_workers._threads_per_worker`, GPU pools included; a variable the user set is left alone). `cluster_type="local"` with a `cluster_host` raises.
- GPUs locally: `loop_workers.gpu_pool`; on ssh: `job_config["cuda_visible_devices"]`. Device ids come from `nvidia-smi` narrowed by the caller's `CUDA_VISIBLE_DEVICES` (`utils.usable_gpu_devices`), so `gpu_device_groups` takes ids, not a count. With no `gpus`, `utils.one_gpu_per_worker` assigns devices in turn (shared when workers outnumber GPUs), logged at INFO; no `nvidia-smi` or `CUDA_VISIBLE_DEVICES=""` sets nothing; the listing is asked once per process (`utils._GPU_LISTING`). An undivided function, and `gpus=0`, are left alone.
- On `ssh`/`slurm`, the code around the loop runs as its own job unless it only unpacks arguments or returns what was collected (`ParallelPlan.pre_is_cheap`/`post_is_cheap`). If that code changes files by a relative path (`ParallelPlan.pre_changes_files`, `_changes_files`), the function runs as one job with a warning: one shared directory was rejected because `auto_stage` links inputs into each job's own directory. Each piece times its loop (4th element of the body's result); `decorator._REMOTE_COST` keeps (work per iteration, overhead of the last divided run), warns when overhead is ≥10 s and >10× the work, and runs the next call as one job while the expected work is below that overhead. A result holding paths inside job directories (`executor_schedulers.JOB_PATH_PATTERN`, the whole string a one-line path of at most 4096 characters; one example logged, repr'd and cut to 200) is warned of when `cleanup_on_success`.

### Loop division: design note (what a piece can reach)

Written 2026-11-29 at 608ff75, after three adversarial reviews and the persona sweeps before them. A divided loop is correct only if no piece can reach state that the other pieces, or the caller, would have seen change. A piece's own locals and the values it was handed are checked directly. Everything below is about the other routes.

**1. The silent wrong answers found, and their class.** The class is the route by which a piece reached state that no check saw. "Was" is the commit the finding was made against. Scripts (not in the repo) are under the session scratchpad: `personas/sweeps/` (persona), `advrev/` (review 1), `adv/` (review 2), `adv3/` (review 3).

| # | Found in | Case | Class |
|-|-|-|-|
| 1 | persona, `s4_state` A | `rng = np.random.default_rng(42)` at module level, drawn from by a helper | G |
| 2 | persona, `s4_state` B, `s2b` | the generator in an imported project module (`model.RNG`) | G |
| 3 | persona, `s2b` | the generator as a helper's default argument | G |
| 4 | persona, `s2b` | the generator inside a module-level object (`NET.run(a)`) | G |
| 5 | persona | `model.RNG.normal()` written in the body | G |
| 6 | persona (ML) | `[train_epoch(model, opt, X, y) for _ in range(E)]`, the helper changing its arguments | V |
| 7 | persona (ML) | `torch.manual_seed` in a helper (caught only after the pieces ran) | G |
| 8 | review 1 (1e24003), `advrev/ce` e1, e7 | `chain.from_iterable([gen(log)])`: listing ran the generator before the loop | L |
| 9 | review 1 | a generator that raises after two items, the body appending to a caller's list | L |
| 10 | review 1, `ce` e2 | `chain(range(2), LazyIterable())` | L |
| 11 | review 1, `cb` b8, b13 | a `random.Random` subclass overriding `random()` (state in `__dict__`, not `getstate()`) | G |
| 12 | review 1, `cb` b3 | a generator as a dict key | G |
| 13 | review 1, `cb` b12 | a generator reached through `globals()["X"]` | N |
| 14 | review 1, `cc` c2–c9 | a helper changing an argument whose pickle drops its state: `setattr`, `return o.step()`, `v = o.step()`, `o += 1`, an alias, `vars(o)[k]`, a helper's helper, `out.append(opt.step())` | V |
| 15 | review 1, `ca3` a31, a33 | `with Ctx(get_acc()) as o: o.append(i)`, `o` a module global | S |
| 16 | review 2 (91c0493), `adv/c1` | `zip(gen, range)`, `zip_longest`, `enumerate(zip(gen))`, `zip(*[gen, range])`, `chain(zip(gen))`, `zip(CustomIter())`: zip holds its sources in a tuple | L |
| 17 | review 2, `adv/c9`, `c3` wp | a generator behind `weakref.ref`, `weakref.proxy`, `WeakValueDictionary` | G |
| 18 | review 2, `adv/c3`, `c8` | a helper writing a module global: `STATE["n"] += 1`, `next(CNT)`, `global X; X += 1` | S |
| 19 | review 2, `adv/c7` | a user `get()` that changes its object, whose `__reduce__` omits the state | V |
| 20 | review 3 (2f6d46f), `adv3/r1` classattr, classmeth, otherreg; `r3` static | `type(self).n += 1`, `K.n += 1` in a staticmethod, `cls.items.append` in a classmethod, a class in another module | S |
| 21 | review 3, `r1` nonlocal | `nonlocal n` in a helper's closure | S |
| 22 | review 3, `r1` mutdefault, `r2` kwdefault | a mutable default, a keyword-only one too | S |
| 23 | review 3, `r2` importmod, localimport | a module imported inside a helper (`import m`, `import_module("m")`), `m.counter += 1` | S |
| 24 | review 3, `r2` queue, `r5` queue | a module-global `queue.Queue` read with `.get()` | U |
| 25 | review 3, `r2` grad, grad_arg | `.grad` accumulated by `backward()` (torch does not pickle `.grad`) | V |
| 26 | review 3, `r1` torchview, `r2` torch2np, torchview_arg | a torch view of a NumPy or torch collector (`from_numpy`, `.numpy()`, `.view`) | M |

Not counted: `advrev/ca` a6 raised `NotPicklable` instead of falling back (loud, fixed in 6470b22); `advrev/ca2` a22 and `advrev/cb` b7 differ only because the harness runs the direct call and the divided one in one process on one global state; a pickling failure after some ssh pieces were submitted doubled side effects (fixed in 6470b22: every piece is pickled before any is sent).

Classes: **L** listing ran a producer early; **G** a random generator reached through code; **V** a value the piece was handed (or reached) changed where the digest could not see it; **S** shared state reached through code (globals, class attributes, closures, defaults, imported modules); **N** state reached by a computed name; **U** state that cannot be read at all; **M** memory shared with a collector.

**2. The mechanism for each class, and why it covers the class.**

- **L — `__cx_lazy`, an allowlist.** Items are listed before dividing only when the iterable, and every source it will pull from (recursively: an iterator's referents, the tuple of iterators `zip` holds, `chain`'s held iterables and `from_iterable`'s elements), is a walker of a known type or a container of an exact built-in type. Listing changes behaviour only if pulling an item runs code; those types run none. Anything else — a generator, `map`, a file, any class with `__iter__`/`__next__`, a subclass — is refused because it is not on the list, so a new kind of iterator is refused without anyone having to think of it.
- **G — global RNG comparison, static refusal of global-RNG calls (body and helpers), and the generator walk (`__cx_generators`).** A Python object can only be reached by a path of references from a name the code uses, or by a computed lookup (class N). The walk follows every kind of reference a path can take in project code — containers (keys too), attributes, slots, weak references, closures, defaults, bound methods, classes, and the globals and imports a project function's code names — and digests every `Random` (`getstate()` and instance `__dict__`), NumPy generator, bit generator, seed sequence and (torch loaded) `torch.Generator` it finds. The reachable-state digest (S) now also covers each generator as ordinary state. What a library's code reaches is not walked (route 15 below).
- **V — the state digest around each piece, plus the round-trip check before dividing (`__cx_unkept`).** A change a piece makes to a value is either visible in that value's state digest after the piece, which falls back, or it is in state the digest does not read. The digest reads all Python-level state of project objects (containers, `__dict__`, slots, recursively; tensors' data and `.grad`; a torch Module by `state_dict()`). State the pickle does not carry would make a worker start from different state: the round-trip check compares each value's state with its pickled copy's and refuses on a difference. The argument stops at objects whose state the digest takes to be their pickle bytes — library and C objects. A change to what such a pickle omits is invisible, and the round trip cannot tell, because both sides are the same bytes (route 14, open).
- **S — the reachable-state digest (`__cx_generators(..., shared)`), before and after each piece, plus `_global_changes` from source.** Python code reaches state outside its frame by exactly these routes: a global or builtin name, a closure cell, a default, an attribute of something it reaches (objects, classes, modules), an import, or a computed lookup. For every project function and class reached, transitively, the digest records the first five: named module globals, closure cells, `__defaults__`, `__kwdefaults__`, the function's `__dict__`, every project module it imports, and the class `__dict__` of every project class reached, including the class of every value reached. Any difference falls back. The sixth route is class N. Library code is not entered.
- **N — static refusal.** `globals()`, `vars()`, `__dict__`, `eval`, `exec`, `__import__` and `getattr` with a non-literal name refuse the loop, in the body or in a helper. A function without source whose code names one has all its module's globals walked. This is a list of spellings, not an argument: `sys.modules[name]` and frames (`inspect.currentframe()`, `sys._getframe()`) are not on it (route 10, open).
- **U — the digest is total.** Every entry the walk collects either digests or does not. One that does not (it cannot be pickled: a `Queue`, a lock, an open file, a `ContextVar`) refuses the loop before dividing, naming the entry and its type. Collectors are the only exception.
- **M — memory ranges before dividing (`__cx_memory`, `__cx_aliases`).** Two objects can share memory only if their buffers overlap in this process. The byte range of every NumPy array (`byte_bounds`) and torch tensor (`untyped_storage()` pointer and size) a collector reaches is compared with every one a reader reaches, which covers views and the NumPy–torch bridges whichever side made them. Buffers of other libraries (CuPy, JAX, `mmap`) are not compared.

**3. Every route by which a piece reaches state that is neither its own locals nor the values it was handed.**

| # | Route | Covered by | Status |
|-|-|-|-|
| 1 | values the body names (arguments, outer locals, the function's own globals, which are shipped by value) | state digest before/after; round-trip check | covered, except route 14 |
| 2 | the loop's items and what produces them | `__cx_lazy` allowlist; items in the digest | covered |
| 3 | the global RNGs (`random`, NumPy legacy, torch CPU) | compared around each piece; static refusal | covered; CUDA generators are not read (named) |
| 4 | module globals a helper names | reachable-state digest; `_global_changes` | covered within the piece; see route 9 |
| 5 | closure cells, `__defaults__`, `__kwdefaults__`, a function's `__dict__` | reachable-state digest | covered |
| 6 | project class attributes (classes reached, the class of each value reached) | reachable-state digest | covered |
| 7 | project modules a helper imports (`import m`, `from m import`, `import_module("lit")`) | reachable-state digest | covered |
| 8 | random generators anywhere on those paths, weak references included | generator walk; digest | covered |
| 9 | the value an importable project module had in the caller (`model.DT = 0.01` before the call) | nothing: a worker imports the module from its file, and the digest compares a piece only with itself | **open** — wrong answer in `personas/sweeps/s4_state.py` C; named |
| 10 | a global or module reached by computed name | `globals()`, `vars`, `getattr(x, var)`, `eval`, `exec`, `__import__` refused; `import_module(var)` named | **open** for `sys.modules[name]` and frames (`inspect.currentframe()`, `sys._getframe()`) — wrong answers in `adv3/p1.py` sysmodules, `adv3/p2.py` frame; named |
| 11 | state that cannot be pickled (queues, locks, files, `ContextVar`, thread-locals) | refusal naming it | covered |
| 12 | memory a reader shares with a collector | memory ranges (NumPy, torch) | covered for NumPy and torch; other buffer libraries named |
| 13 | `.grad` | in the tensor digest | covered |
| 14 | the part of a library or C object its pickle omits | nothing: such an object's state is read as its pickle | **open** — `adv3/p1.py` library_object (`logging.Logger.setLevel`); named |
| 15 | internals of the standard library and installed packages (their module globals, class attributes, caches, generators) | not entered | named |
| 16 | a function cache (`functools.lru_cache`, `cache`) | counted as code, not compared | **open** when the loop changes a mutable cached result — `adv3/p1.py` lru_mutable, `adv3/p2.py` lru_method; named |
| 17 | process-wide settings (`np.seterr`, `decimal` context, cwd, warnings filters, logging configuration, `torch.set_default_dtype`) | nothing | named (`s4_state` F shows `np.seterr`); a store to `os.environ` or `builtins` in the body is refused from source |
| 18 | files, databases, sockets, services | nothing | named; side effects happen once per iteration in unspecified order |
| 19 | GPU state and GPU random generators | nothing | named |
| 20 | set iteration order, `hash(str)`, `sys.argv` | nothing | named |
| 21 | `secrets`, `os.urandom`, `uuid4`, `SystemRandom`, clocks | not checked; dividing does not change their distribution | stated in `parallel_loops.rst` |

The probes `adv3/p1.py` and `adv3/p2.py` were written for this note and are not from a review. Routes 9, 10, 14 and 16 give silent wrong answers today. They are named in "What no check sees" (`CLAUDE.md`, `limitations.rst`, `parallel_loops.rst`) rather than fixed, because the direction is to plan before the next fix. One mechanism would cover route 9 and part of 16: compare, in each worker before its piece, the digest of the reachable state with the caller's digest of the same entries.

**4. What the checks cost** (`scratchpad/overhead.py`, 608ff75, 4 local workers on the development Mac, best of 3):

| Loop | Sequential | Divided | Round-trip check (caller, once) | Digest of what the body reads (each worker, twice per piece) |
|-|-|-|-|-|
| 24 iterations, each sorting two 1M-element slices of a 200 MB array | 1.714 s | 1.641 s | 0.186 s | 0.166 s |
| torch MLP (512–2048–512) over 16 batches of 4096 × 512 | 0.167 s | 0.407 s | 0.010 s | 0.007 s |

The digest costs about 0.8 ms per MB of array, twice per piece, in parallel across workers. Before 608ff75 that time was counted as the loop's own work, and a tiny loop measured as worth dividing again.

**Replay at 608ff75** (`scratchpad/replay.sh`; outputs in `scratchpad/replay/`). Every script in `advrev/` (7 modules), `adv/` (`c1`, `c6`, `c6b`, `c7`, `c4` and the runners `run2`, `run3`, `run8`, `run9`, `run10`) and `adv3/` (`r1`–`r10`, 102 cases) gives no wrong answer. Three lines are flagged by their harness and are not wrong answers:
- `adv/c1` "zip(gen fail)": both calls raise `ValueError('gen fail')` with the same lists; the divided tuple has an extra `__notes__` slot.
- `adv/c1` "chain.from_iterable([(gen,)])": only the generator's address in its repr differs.
- `advrev/cb` b7: the loop fell back, and the two runs share NumPy's global state in one process.

The same replay against the reviewed commits shows the findings the scripts encode (`scratchpad/replay_base_<commit>/`):
- 1e24003: rows 8, 11–15, 17–26. Zip was not yet listed then, so row 16 does not appear. The scripts' versions of rows 9 and 10 do not differ there; the review gave those two in prose.
- 91c0493: rows 15–26.
- 2f6d46f: the 16 DIFF lines of rows 20–26. In `personas/sweeps`, `s2_rng`, `s2b_rng_hidden`, `s4_state` and `s4b_state` are identical except:
- `s4_state` C: route 9, open.
- `s4_state`/`s4b_state` F: `np.seterr`, route 17.
- `s4b_state` I: undivided (a `global` statement); it differs because the harness's counter carries over between runs.

### Environment build (`utils.py`)

- `utils.environment_build_script` emits one bash script: it downloads uv (`UV_VERSION`, SHA-256 checked against `UV_ARCHIVES`) into `<remote_work_dir>/tools/`, has uv download a managed CPython of the caller's minor version (`UV_PYTHON_PREFERENCE=only-managed`, `UV_NO_CONFIG=1`, cache and Pythons under `tools/`), and builds `venv1_serialization` and `venv2_execution` under `<remote_work_dir>/envs/<key>/`, behind `.lock`, marked `.clustrix_ready` last.
- If the host cannot download uv, the script prints `clustrix-uv-needed <archive>` and exits 75; `setup_two_venv_environment` then downloads, verifies and uploads it over SFTP (`fetch_uv_archive`).
- A pin that cannot be installed is skipped and logged by name (whole set first, then one at a time with `--no-deps`; uv's error text is never parsed). `refuse_uninstallable_imports` refuses the job only when its own code imports the package (`imported_distributions` in the payload).

### Input staging (`auto_stage.py`)

- Finds the paths a call names: path-like values among the arguments at any depth; string constants in the function, in the project functions it calls, and in the globals they read. Keeps those that exist locally.
- A path already on the cluster at the same absolute path with the same data (names, sizes and SHA-256 on both sides; above `_HASH_LIMIT_BYTES`, 256 MB, names, sizes and the SHA-256 of up to 64 sampled 1 MB blocks — both ends of each file plus random offsets, `_choose_samples` — which finds a different version but not a small edit) is used in place. A difference raises `StagingError` unless `auto_stage_on_mismatch="use_cluster"`, which runs on the cluster's copy with a warning.
- Otherwise the input is uploaded once over SSH into a content-addressed store under `<remote_work_dir>/data/` and linked into each job directory at the relative path the code uses; an absolute path passed as an argument is rewritten.
- **Limits:** a path found in *code* must be inside the project (git top level, else cwd; the home directory, its ancestors and `/` are never a project) after resolving symlinks; a path passed as an *argument* may be anywhere; credentials are refused; nothing the cluster reports can widen that; above `auto_stage_max_bytes` (1 GB) the call stops and lists sizes. A path computed at run time (`os.path.join(root, f"{x}.csv")`, a glob, a path read from a config file) is not seen — pass it as an argument, list it in `@cluster(data=[...])`, or declare it with `staging.data_package`.
