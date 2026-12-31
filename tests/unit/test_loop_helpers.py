"""The generated run-time checks of a divided loop, called directly.

The ``__cx_*`` helpers (``parallelize._HELPERS_SOURCE``) are compiled into
every split module. The end-to-end tests reach most of what they do, but
not every part of each digest: an earlier, static refusal often decides a
loop first. These tests call the helpers themselves, so that a part of a
digest that stopped reading something would fail here.
``scripts/mutate_loop_helpers.py`` found each case: a mutant that dropped
that part survived every other test.
"""

import ast
import collections
import collections.abc
import random as stdlib_random
import subprocess
import sys

import numpy as np
import pytest

import _hidden_rng_model as hidden_model
from clustrix import parallelize


def _helpers():
    # Through ``_helper_statements``, which reads ``_HELPERS_SOURCE`` when
    # first called: the mutation harness replaces that before tests run.
    # Programs run in a fresh interpreter are handed the source itself.
    namespace = {}
    module = ast.Module(body=list(parallelize._helper_statements()), type_ignores=[])
    exec(compile(module, "<clustrix helpers>", "exec"), namespace)
    return namespace


HELPERS = _helpers()


def helper(name):
    return HELPERS[parallelize._P + name]


def state(value, **kwargs):
    return helper("state")(value, **kwargs)


# -- __cx_state: what each kind of value is digested by -----------------------


def first():
    return 1


def second():
    return 1


def test_two_functions_digest_by_their_names():
    assert state(first) != state(second)


def test_a_defaultdict_digests_its_factory():
    assert state(collections.defaultdict(list)) != state(collections.defaultdict(set))


def test_an_object_array_digests_what_its_elements_hold():
    held = [1]
    array = np.empty(2, dtype=object)
    array[0], array[1] = held, [2]
    before = state(array)
    held.append(3)

    assert state(array) != before


class Tagged(list):
    pass


def test_a_list_subclass_digests_its_attributes():
    value = Tagged([1, 2])
    value.tag = "a"
    before = state(value)
    value.tag = "b"

    assert state(value) != before


def test_an_object_of_a_library_class_digests_by_its_pickle():
    import fractions

    assert state(fractions.Fraction(1, 2)) != state(fractions.Fraction(1, 3))


class OneSlot:
    __slots__ = ("value",)


class OnACType(collections.deque):
    """A project class whose only base is written in C: its contents are
    only in its pickle."""


class OwnRandom(stdlib_random.Random):
    pass


def test_a_slot_and_the_state_of_a_c_base_are_digested():
    """``deque`` and ``_random.Random`` are heap types from Python 3.12, as
    a class statement's are: told apart by their C methods. Before, a
    project ``deque`` or ``Random`` subclass digested the same after it
    changed."""
    held = OneSlot()
    held.value = 1
    before = state(held)
    held.value = 2
    assert state(held) != before

    queue = OnACType([1])
    before = state(queue)
    queue.append(2)
    assert state(queue) != before

    drawn = OwnRandom(1)
    before = state(drawn)
    drawn.random()
    assert state(drawn) != before


def test_a_tensor_digests_its_values_dtype_shape_and_requires_grad():
    torch = pytest.importorskip("torch")
    t = torch.zeros(4)
    before = state(t)
    t[2] = 1.0
    assert state(t) != before

    zeros = torch.zeros(4, dtype=torch.float32)
    assert state(zeros) != state(torch.zeros(4, dtype=torch.int32))
    assert state(zeros) != state(torch.zeros(2, 2, dtype=torch.float32))
    assert state(zeros) != state(torch.zeros(4, requires_grad=True))


def test_a_torch_module_digests_parameters_submodules_and_project_attributes():
    torch = pytest.importorskip("torch")

    class Net(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.scale = torch.nn.Parameter(torch.ones(2))
            self.inner = torch.nn.Linear(2, 2)
            self.calls = 0

    net = Net()
    before = state(net)
    with torch.no_grad():
        net.scale[0] = 5.0
    assert state(net) != before

    before = state(net)
    with torch.no_grad():
        net.inner.weight[0, 0] += 1.0
    assert state(net) != before

    before = state(net)
    net.calls += 1
    assert state(net) != before


def test_an_optimizer_digests_its_state_dict():
    torch = pytest.importorskip("torch")
    weights = [torch.nn.Parameter(torch.ones(2))]
    optimizer = torch.optim.SGD(weights, lr=0.1)
    before = state(optimizer)
    optimizer.param_groups[0]["lr"] = 0.2

    assert state(optimizer) != before


# -- __cx_rng_state ------------------------------------------------------------


def test_the_numpy_generator_digest_reads_its_key():
    """Two seeds leave the same position (624) and no cached gaussian: only
    the key differs."""
    np.random.seed(1)
    one = helper("rng_state")()
    np.random.seed(2)
    two = helper("rng_state")()

    assert one != two


def test_the_numpy_generator_digest_reads_its_position():
    """One draw moves the position and leaves the key as it was."""
    np.random.seed(1)
    np.random.random()
    before = helper("rng_state")()
    np.random.random()

    assert helper("rng_state")() != before


def test_the_rng_digest_imports_numpy_when_nothing_has():
    """A first iteration that imports NumPy must not look like it moved a
    generator: the digest before it imports NumPy itself."""
    source = parallelize._HELPERS_SOURCE
    program = (
        "import sys\n"
        f"exec(compile({source!r}, '<helpers>', 'exec'))\n"
        "assert 'numpy' not in sys.modules\n"
        f"{parallelize._P}rng_state()\n"
        "print('numpy' in sys.modules)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )

    assert done.stdout.strip() == "True"


# -- __cx_seal and __cx_stale: a logged write whose value changed later -------


def test_a_logged_record_whose_value_changes_afterwards_is_stale():
    row = [1, 2]
    record = (0, "extend", (row,), {})
    log, marks = [record], [helper("seal")(record, {})]
    assert marks[0]
    assert helper("stale")(log, marks, {}) is False

    row.append(3)

    assert helper("stale")(log, marks, {}) is True


def test_a_record_of_numbers_is_sealed_without_pickling():
    assert helper("seal")((0, "append", 1, 2.5, None), {}) == ""


def test_a_record_that_cannot_be_pickled_has_no_seal():
    import threading

    assert helper("seal")((0, "append", (threading.Lock(),), {}), {}) is None


def test_a_library_object_holding_a_set_digests_the_same_under_any_hash_seed():
    """Review E follow-up (sklearn_regression_alpha_sweep): a library object
    is digested by its pickle, and a set of strings pickles in an order the
    process's hash seed decides. sklearn's ``mean_squared_error`` encloses
    ``StrOptions`` sets, so its digest differed in every worker and the loop
    was refused -- in every later call too, through the modules a kept
    worker had seen. A set is digested by its elements whatever their
    order."""
    program = (
        "import argparse\n"
        "ns = {}\n"
        f"exec(compile({parallelize._HELPERS_SOURCE!r}, '<h>', 'exec'), ns)\n"
        f"P = {parallelize._P!r}\n"
        "words = ['w%d' % i for i in range(40)]\n"
        "held = argparse.Namespace(options=set(words),\n"
        "                          frozen=frozenset(words), nested=[{'a', 'b', 'c'}])\n"
        "print(ns[P + 'state'](held))\n"
    )
    digests = set()
    for seed in ("1", "2", "3"):
        done = subprocess.run(
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            check=True,
            env={**__import__("os").environ, "PYTHONHASHSEED": seed},
        )
        print(seed, done.stdout.strip(), done.stderr)
        digests.add(done.stdout.strip())
    assert len(digests) == 1, digests


def test_a_set_s_digest_still_tells_its_elements_apart():
    import argparse

    assert state(argparse.Namespace(s={"a", "b"})) != state(
        argparse.Namespace(s={"a", "c"})
    )
    assert state(argparse.Namespace(s={"a"})) != state(
        argparse.Namespace(s=frozenset({"a"}))
    )


# -- __cx_silence and __cx_speak: the witness's output is thrown away --------


def test_silence_discards_logging_and_both_descriptors_and_speak_restores():
    program = (
        "import logging, os, sys\n"
        "ns = {}\n"
        f"exec(compile({parallelize._HELPERS_SOURCE!r}, '<h>', 'exec'), ns)\n"
        f"P = {parallelize._P!r}\n"
        "out = sys.stdout\n"
        "logging.basicConfig(stream=sys.stderr, format='%(message)s')\n"
        "quiet = ns[P + 'silence']()\n"
        "os.write(1, b'fd1-hidden\\n')\n"
        "os.write(2, b'fd2-hidden\\n')\n"
        "print('print-hidden')\n"
        "logging.getLogger().error('log-hidden')\n"
        "ns[P + 'speak'](quiet)\n"
        "assert sys.stdout is out\n"
        "print('after')\n"
        "logging.getLogger().error('log-after')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )
    print(done.stdout, done.stderr)

    assert "hidden" not in done.stdout + done.stderr
    assert done.stdout.strip() == "after"
    assert done.stderr.strip() == "log-after"


# -- __cx_kinds: why a postponed write could raise ------------------------------


class OwnList(list):
    pass


def test_the_reason_a_collector_is_not_a_plain_container_names_its_kind():
    kinds = helper("kinds")
    env = {"acc": OwnList(), "log": OwnList()}

    handed = kinds(env, [("acc", "container")])
    written = kinds(env, [("log", "sequence")])

    assert "values it reads again" in handed and "OwnList" in handed
    assert "could raise" in written and "OwnList" in written
    assert kinds({"acc": []}, [("acc", "container"), ("acc", "sequence")]) is None


# -- __cx_opened: items that come from the object's own Python code -----------


class Indexed:
    def __getitem__(self, i):
        if i >= 3:
            raise IndexError
        return i


class Walks:
    def __iter__(self):
        yield from (1, 2)


def test_an_object_iterated_by_its_own_python_code_is_opened():
    opened = helper("opened")

    assert list(opened(Indexed())) == [0, 1, 2]
    assert type(opened(Indexed())) is not Indexed
    assert type(opened(Walks())).__name__ == "generator"
    values = [1, 2]
    assert opened(values) is values


# -- __cx_mark: which iteration raised ----------------------------------------


def test_marking_an_error_never_raises_and_skips_a_negative_position():
    import threading

    from clustrix.loop_workers import take_mark

    mark = helper("mark")
    error = ValueError("x")
    mark(error, -1, [1, 2], list, ())
    assert take_mark(error) is None

    # An item whose digest fails, and checks that raise: still recorded,
    # the failed check a reason, and nothing set on the exception.
    def checks():
        raise RuntimeError("a check failed")

    mark(error, 0, [threading.Lock()], checks, ("the caller's DT",))
    assert take_mark(error) == (
        0,
        1,
        None,
        ("what the piece changed, which could not be checked",),
    )
    mark(error, 0, [1], lambda: ["the global random number generator"], ("u",))
    assert take_mark(error) == (
        0,
        1,
        helper("item_digest")(1),
        ("the global random number generator", "u"),
    )
    assert vars(error) == {}


# -- __cx_witness_items --------------------------------------------------------


def test_no_witness_without_a_table_or_with_an_item_that_cannot_be_copied():
    import threading

    witness_items = helper("witness_items")
    digest = helper("item_digest")
    assert witness_items(None, [1]) is None
    assert witness_items([], [1]) is None
    assert witness_items([(1, digest(5), 7)], [5]) == [7]
    lock = threading.Lock()
    assert witness_items([(1, digest(5), lock)], [5]) is None


# -- __cx_generators: random generators the loop reaches without naming --------

import random  # noqa: E402

RNG_IN_A_LAMBDA = random.Random(1)
RNG_BY_NAME = random.Random(2)
RNG_NOT_NAMED = random.Random(3)


class Holder:
    value = 1


def draws_in_a_lambda():
    return list(map(lambda _: RNG_IN_A_LAMBDA.random(), range(2)))


def reads_by_a_computed_name(name):
    return getattr(Holder, name)


def reads_by_a_literal_name():
    return getattr(Holder, "value")


def generators(env):
    return helper("generators")((), env, None, {})


def found_ids(env):
    return set(generators(env))


def test_a_generator_used_in_a_nested_function_is_found():
    assert id(RNG_IN_A_LAMBDA) in found_ids({"f": draws_in_a_lambda})


def test_a_function_that_looks_names_up_reaches_every_global_and_one_that_does_not_only_its_own():
    assert id(RNG_BY_NAME) in found_ids({"f": reads_by_a_computed_name})
    assert id(RNG_NOT_NAMED) not in found_ids({"f": reads_by_a_literal_name})


def test_a_function_without_source_that_looks_names_up_reaches_every_global():
    space = {"Holder": Holder, "RNG": random.Random(4)}
    exec("def by_name(name):\n    return getattr(Holder, name)\n", space)

    assert id(space["RNG"]) in found_ids({"f": space["by_name"]})


def test_generators_held_in_containers_and_dict_keys_are_found():
    in_list, in_value, as_key = random.Random(5), random.Random(6), random.Random(7)
    holder = np.empty(1, dtype=object)
    in_array = random.Random(8)
    holder[0] = in_array

    found = found_ids(
        {"a": [in_list, 1], "b": {"k": in_value}, "c": {as_key: 1}, "d": holder}
    )

    assert {id(in_list), id(in_value), id(as_key), id(in_array)} <= found


def test_a_project_module_imported_inside_a_nested_function_is_searched(
    tmp_path, monkeypatch
):
    (tmp_path / "cx_rng_holder_for_test.py").write_text(
        "import random\nRNG = random.Random(9)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "cx_rng_holder_for_test", raising=False)
    space = {}
    exec(
        "def outer():\n"
        "    def inner():\n"
        "        import cx_rng_holder_for_test\n"
        "        return cx_rng_holder_for_test.RNG.random()\n"
        "    return inner()\n",
        space,
    )

    found = generators({"f": space["outer"]})

    assert id(sys.modules["cx_rng_holder_for_test"].RNG) in found


class Counting(random.Random):
    def __init__(self, seed):
        self.draws = 0
        super().__init__(seed)

    def random(self):
        self.draws += 1
        return super().random()


class Unreadable(random.Random):
    def getstate(self):
        raise RuntimeError("no state")


def test_generator_digests_see_a_subclass_counter_a_spawn_and_never_match_unreadable():
    counting = Counting(1)
    before = generators({"g": counting})[id(counting)][1]
    counting.draws += 1
    assert generators({"g": counting})[id(counting)][1] != before

    sequence = np.random.SeedSequence(1)
    before = generators({"s": sequence})[id(sequence)][1]
    sequence.spawn(1)
    assert generators({"s": sequence})[id(sequence)][1] != before

    broken = Unreadable(1)
    assert (
        generators({"u": broken})[id(broken)][1]
        != generators({"u": broken})[id(broken)][1]
    )


# -- __cx_dump and __cx_load: an object the loop was handed, sent as its path --


class Slotted:
    __slots__ = ("inner",)


class Plain:
    pass


def test_a_logged_object_reached_by_a_slot_or_an_attribute_comes_back_as_itself():
    """Dumped as ``("e", "a"), ("a", "inner")``, loaded by following that
    path here: through a slot on one object, through ``__dict__`` on the
    other."""
    slotted, plain = Slotted(), Plain()
    slotted.inner, plain.inner = [1], [2]
    env = {"a": slotted, "b": plain}
    known = {id(slotted.inner), id(plain.inner)}

    blob, used, problem = helper("dump")(
        [("append", slotted.inner), ("append", plain.inner)], known, env, [], None
    )
    loaded = helper("load")([(blob, 0)], env, [])

    assert (used, problem) == (["a", "b"], None)
    assert loaded[0][1] is slotted.inner and loaded[1][1] is plain.inner


def test_loading_a_path_whose_attribute_is_gone_says_so():
    plain = Plain()
    plain.inner = [2]
    blob, _, _ = helper("dump")(
        [plain.inner], {id(plain.inner)}, {"b": plain}, [], None
    )

    with pytest.raises(LookupError, match="could not find 'inner' on a Plain"):
        helper("load")([(blob, 0)], {"b": Plain()}, [])


def test_a_logged_object_inside_a_tuple_comes_back_as_itself():
    inner = [1]
    env = {"t": (0, inner)}

    blob, used, problem = helper("dump")([inner], {id(inner)}, env, [], None)

    assert (used, problem) == (["t"], None)
    assert helper("load")([(blob, 0)], env, [])[0] is inner


def test_a_log_that_cannot_be_pickled_says_what_it_held():
    import threading

    blob, used, problem = helper("dump")([threading.Lock()], set(), {}, [], None)

    assert (blob, used) == (None, [])
    assert problem.startswith("a value it collects, which cannot be copied")


def test_a_logged_object_in_a_list_beside_numbers_comes_back_as_itself():
    inner = [1]
    env = {"l": [0, inner]}

    blob, used, problem = helper("dump")([inner], {id(inner)}, env, [], None)

    assert (used, problem) == (["l"], None)
    assert helper("load")([(blob, 0)], env, [])[0] is inner


def test_output_written_before_the_witness_is_kept_and_its_own_is_dropped():
    """What was printed before is flushed first: the witness flushing the
    stream would otherwise send it to the null device."""
    source = parallelize._HELPERS_SOURCE
    program = (
        "import sys\n"
        f"exec(compile({source!r}, '<helpers>', 'exec'))\n"
        "print('before', end='')\n"
        f"quiet = {parallelize._P}silence()\n"
        "sys.__stdout__.write('witness')\n"
        "sys.__stdout__.flush()\n"
        f"{parallelize._P}speak(quiet)\n"
        "print('after', end='')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )

    assert done.stdout == "beforeafter"


def test_a_logged_object_inside_a_dict_value_comes_back_as_itself():
    inner = [1]
    env = {"d": {"n": 0, "k": inner}}

    blob, used, problem = helper("dump")([inner], {id(inner)}, env, [], None)

    assert (used, problem) == (["d"], None)
    assert helper("load")([(blob, 0)], env, [])[0] is inner


def test_a_closure_made_by_the_loop_body_is_named_and_not_sent(monkeypatch):
    """A function the loop body defines, with a closure, kept in the log,
    would carry that iteration's variables. The body's functions are told
    by their code object, one of the body's own constants. (This test used
    to make the function in a file named like the generated code's: the
    file name is what told them apart, and cloudpickle gives every function
    it ships by value that name too -- review D1.)"""
    space: dict = {}
    exec(
        compile(
            "def body():\n    x = 1\n    def kept():\n        return x\n"
            "    return kept\n"
            "def elsewhere():\n    x = 1\n    def other():\n        return x\n"
            "    return other\n",
            helper("dump").__code__.co_filename,
            "exec",
        ),
        space,
    )
    monkeypatch.setitem(HELPERS, parallelize._P + "body", space["body"])

    blob, _, problem = helper("dump")([space["body"]()], set(), {}, [], None)

    assert blob is None
    assert problem == (
        "the variables of a function defined in the loop body (kept), which is "
        "kept after its iteration"
    )
    # A closure from anywhere else -- a dataclass's ``__repr__``, a
    # ``super()`` method of a class shipped by value, here one compiled
    # under the very same file name -- is not the body's.
    blob, _, problem = helper("dump")([space["elsewhere"]()], set(), {}, [], None)
    assert problem is None and blob is not None


class Exposes:
    """An object NumPy makes arrays over (``__array_interface__``): each
    such array's base is the object itself, not an array."""

    def __init__(self, array):
        self.array = array
        self.__array_interface__ = array.__array_interface__


def test_two_arrays_over_the_same_buffer_object_are_found_to_share_memory():
    exposed = Exposes(np.zeros(4))
    first, second = np.asarray(exposed), np.asarray(exposed)

    assert helper("shared_view")({id(first): first, id(second): second}, {}) == (
        "two arrays it collects that share memory, which would come back as "
        "separate copies"
    )


# -- __cx_aliases and __cx_walk: what the body reads that reaches a collector --


def aliases(env, written, read):
    return helper("aliases")(env, written, read)


class KeepsAList:
    shared = []


def make_a_closure_over(value):
    def reads():
        return value

    return reads


def test_a_class_the_collector_holds_is_not_entered_from_the_collector_side():
    """Appending to ``out`` cannot change ``KeepsAList.shared``."""
    assert aliases({"out": [KeepsAList], "r": KeepsAList.shared}, ["out"], ["r"]) == []


def test_the_walk_follows_a_closure_cell_and_an_array_s_base():
    out = [[1]]
    holder = np.empty(2, dtype=object)
    holder[0] = out[0]
    view = holder[1:]  # does not hold out[0]; its base does

    env = {"out": out, "f": make_a_closure_over(out[0]), "v": view}

    # One reader at a time: the search does not enter an object twice.
    assert aliases(env, ["out"], ["f"]) == [("f", "out")]
    assert aliases(env, ["out"], ["v"]) == [("v", "out")]


def test_arrays_in_separate_memory_are_not_aliases():
    assert aliases({"out": [np.zeros(3)], "r": np.ones(3)}, ["out"], ["r"]) == []


def test_arrays_over_adjacent_bytes_are_not_aliases_and_overlapping_ones_are():
    """Byte ranges are half-open: ``[0, 4)`` and ``[4, 8)`` share nothing.
    Over a ``bytes`` object, which the walk does not enter."""
    data = bytes(8)
    collected = np.frombuffer(data, dtype=np.uint8, count=4)
    after = np.frombuffer(data, dtype=np.uint8, offset=4)
    overlapping = np.frombuffer(data, dtype=np.uint8, offset=3)

    assert aliases({"out": [collected], "r": after}, ["out"], ["r"]) == []
    assert aliases({"out": [collected], "r": overlapping}, ["out"], ["r"]) == [
        ("r", "out")
    ]


# -- __cx_lazy, __cx_pure_map, __cx_opened, __cx_listed ------------------------


def lazy(items, source=None):
    return helper("lazy")(items, {}, (), source)


def test_a_pure_map_over_a_generator_is_not_listed():
    produced = (i for i in range(3))

    assert "a generator" in lazy(map(np.arange(3).item, produced))


def test_chain_from_iterable_yields_the_inner_containers_elements_as_items():
    """``chain.from_iterable([[g]])`` yields ``g`` itself: it is an item, not
    a source to pull from."""
    import itertools

    produced = (i for i in range(3))

    assert lazy(itertools.chain.from_iterable([[produced]])) is None


def test_a_map_whose_function_is_not_callable_is_not_pure():
    assert helper("pure_map")(map((1, 2), [])) is False


class CountsIterCalls:
    def __init__(self):
        self.iter_calls = 0

    def __iter__(self):
        self.iter_calls += 1
        return iter([1])

    def __next__(self):
        return 1


def test_an_iterator_is_used_as_it_is_and_not_asked_for_another():
    items = CountsIterCalls()

    assert helper("opened")(items) is items
    assert items.iter_calls == 0


def test_a_listed_series_holding_a_foreign_object_is_refused_by_name():
    pandas = pytest.importorskip("pandas")
    series = pandas.Series([1, 2])
    series.__dict__["extra"] = Plain()

    named = pandas.Series.__module__  # "pandas" since pandas 3
    assert lazy(iter(series), series).endswith(
        f"({named}.Series holds a test_loop_helpers.Plain)"
    )


# -- __cx_generators with ``shared``: what the loop's code can reach ----------


TABLE = [0]


def reads_the_table():
    return TABLE, first()


reads_the_table.extra = {"calls": 0}


def test_the_shared_state_holds_data_globals_and_attributes_not_functions():
    shared = {}
    helper("generators")(("TABLE",), {"f": reads_the_table}, None, shared)

    assert shared == {
        "the global TABLE of test_loop_helpers": TABLE,
        "the attributes of reads_the_table": {"extra": {"calls": 0}},
    }


def test_without_shared_the_search_keeps_nothing_and_does_not_fail():
    assert helper("generators")((), {"f": reads_the_table}, None, None) == {}


def test_a_computed_lookup_enters_every_global_of_a_project_module_it_holds():
    """``getattr(model, name)`` may read any of the module's globals. In a
    namespace of its own: in this module, another function's code names
    ``hidden_model.RNG`` and would lead there anyway."""
    space = {"model": hidden_model}
    exec("def by_name(name):\n    return getattr(model, name)\n", space)  # nosec B102

    assert id(hidden_model.RNG) in found_ids({"f": space["by_name"]})


# -- the generated code's bookkeeping: note, hashed, speak, state, unkept -----


def test_a_noted_write_whose_value_changes_before_the_piece_ends_is_stale():
    """``out.extend(row)`` then ``row.append(3)``: replayed after the loop,
    the write would take row's later items."""
    row, log, marks = [1, 2], [], []
    helper("note")(log, marks, {}, (0, "extend", (row,), {}))
    assert helper("stale")(log, marks, {}) is False

    row.append(3)

    assert helper("stale")(log, marks, {}) is True


def test_a_key_is_hashed_where_the_loop_writes_it_and_handed_back():
    """In the loop's own ``try``, ``acc[k] = v`` raises for an unhashable key
    there, not when the write is replayed after the loop."""
    assert helper("hashed")(5) == 5
    with pytest.raises(TypeError, match="unhashable type: 'list'"):
        helper("hashed")([1])


def test_speaking_again_restores_the_warnings_machinery():
    import warnings

    filters, show = warnings.filters, warnings.showwarning

    helper("speak")(helper("silence")())

    assert warnings.filters is filters
    assert warnings.showwarning is show


def test_one_object_twice_is_digested_apart_from_two_equal_objects():
    """Whether two slots hold the same object is state: ``a.append(1)`` later
    changes both or one."""
    a = [1]

    assert state([a, a]) != state([a, list(a)])


def test_values_with_no_pieces_are_checked_and_pass():
    assert helper("unkept")([("v", [1])]) is None


def test_torch_s_generator_is_read_when_torch_is_loaded_without_being_asked_to_load():
    torch = pytest.importorskip("torch")

    assert helper("torch_rng")(False) == torch.random.get_rng_state().numpy().tobytes()


def test_torch_is_imported_for_its_generator_only_when_the_loop_imports_it():
    pytest.importorskip("torch")
    source = parallelize._HELPERS_SOURCE
    program = (
        "import sys\n"
        f"exec(compile({source!r}, '<helpers>', 'exec'))\n"
        f"print({parallelize._P}torch_rng(False), 'torch' in sys.modules)\n"
        f"print(type({parallelize._P}torch_rng(True)).__name__)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )

    assert done.stdout.split("\n")[:2] == ["None False", "bytes"]


@pytest.mark.parametrize("before, after", [(None, {}), ({}, None)])
def test_generators_that_could_not_all_be_found_are_reported(before, after):
    assert helper("moved")(before, after, ()) == [
        "the random generators the code it calls can reach, which could not all "
        "be found (more than 5000000 objects to search)"
    ]


def test_silencing_and_speaking_again_leaves_no_descriptor_open():
    import os

    open_before = len(os.listdir("/dev/fd"))

    helper("speak")(helper("silence")())

    assert len(os.listdir("/dev/fd")) == open_before


def test_no_witness_when_two_items_of_the_table_match_the_next_first_item():
    items = [7, 8]
    key = (len(items), helper("item_digest")(items[0]))
    table = [(*key, 7), (*key, 7)]

    assert helper("witness_items")(table, items) is None
    assert helper("witness_items")(table[:1], items) == [7]


def test_a_value_s_fingerprint_follows_its_pickle():
    fingerprint = helper("fingerprint")

    assert (
        fingerprint({"x": [1]}, ["x"])["x"][0] != fingerprint({"x": [2]}, ["x"])["x"][0]
    )


def test_classes_of_main_and_of_built_in_modules_are_told_apart(monkeypatch):
    """Under ``python -m pytest``, ``__main__`` is a file of an installed
    package; a class the user defined there is still theirs."""
    import importlib
    import itertools

    monkeypatch.setitem(
        sys.modules, "__main__", importlib.import_module("pytest.__main__")
    )
    _, library_class = helper("libraries")()
    mine = type("Mine", (), {"__module__": "__main__"})

    assert library_class(mine) is False
    assert library_class(itertools.chain) is True


def test_a_frame_s_column_named_random_state_is_not_taken_for_a_seed():
    """Only a seeded producer (a shuffling splitter) is asked for its
    ``random_state``; ``df.random_state`` here is a column."""
    pandas = pytest.importorskip("pandas")
    frame = pandas.DataFrame({"random_state": [1.5, 2.5], "b": [1, 2]})

    assert lazy(frame.iterrows()) is None


def test_columns_named_random_state_do_not_refuse_items_or_a_groupby():
    pandas = pytest.importorskip("pandas")
    frame = pandas.DataFrame({"random_state": [1.5, 2.5], "b": [1, 2]})
    groups = frame.groupby("b")

    assert lazy(frame.items()) is None
    assert lazy(iter(groups), groups) is None


def test_a_shuffle_split_reads_its_inputs_at_the_first_item_so_the_body_may_read_them():
    model_selection = pytest.importorskip("sklearn.model_selection")
    X = np.zeros((6, 2))
    splits = model_selection.ShuffleSplit(3, random_state=0).split(X)

    assert helper("lazy")(splits, {"X": X}, ["X"], None) is None


def test_a_flat_iterator_over_an_array_is_listable():
    assert lazy(np.zeros(3).flat) is None


@pytest.mark.parametrize(
    "make, shown",
    [
        (lambda df: (df.iterrows(), None), "DataFrame.iterrows(), a generator"),
        (lambda df: (df.items(), None), "DataFrame.items(), a generator"),
        (lambda df: (iter(df), df), "a DataFrame"),
    ],
)
def test_a_frame_the_body_reads_keeps_its_items_from_being_listed(make, shown):
    pandas = pytest.importorskip("pandas")
    frame = pandas.DataFrame({"a": [1, 2]})
    items, source = make(frame)

    assert helper("lazy")(items, {"df": frame}, ["df"], source) == (
        f"the loop body can reach what {shown} produces its items from (df), so "
        "a change it made could reach a later item"
    )


def test_an_object_in_a_logged_frame_s_object_column_comes_back_as_itself():
    pandas = pytest.importorskip("pandas")
    inner = [1]
    frame = pandas.DataFrame({"o": [inner, 2]})
    env = {"k": inner}

    blob, used, problem = helper("dump")(
        [frame], {id(inner): (0, inner)}, env, [], None
    )

    assert (used, problem) == (["k"], None)
    assert helper("load")([(blob, 0)], env, [])[0]["o"][0] is inner


def test_a_logged_array_the_loop_was_handed_itself_is_not_a_view():
    handed = np.zeros(3)

    assert helper("shared_view")({id(handed): handed}, {"x": (0, handed)}) is None


def test_a_handed_object_a_record_holds_stands_for_itself_in_its_seal():
    """The chunk's own change to what it was handed is seen by the
    fingerprints; the seal is about the record's other values."""
    handed = [1]
    known = {id(handed): (0, handed)}
    log, marks = [], []
    helper("note")(log, marks, known, (0, "append", (handed,), {}))

    handed.append(2)

    assert helper("stale")(log, marks, known) is False


class TupleWithAnAttribute(tuple):
    pass


def test_a_tuple_subclass_handed_to_a_logged_method_is_not_taken_as_fixed():
    value = TupleWithAnAttribute((1,))
    value.extra = []
    log, marks = [], []

    helper("note_handed")(log, marks, {}, (0, "update", (value,), {}))

    assert marks == [parallelize._HANDED_MARK]


class ListWithItsOwnGetitem(list):
    def __getitem__(self, index):
        return list.__getitem__(self, index)


def test_an_object_with_a_c_iter_is_not_asked_for_its_iterator_ahead_of_the_loop():
    items = ListWithItsOwnGetitem([1])

    assert helper("opened")(items) is items


def test_a_value_that_cannot_be_pickled_has_no_fingerprint():
    import threading

    assert helper("fingerprint")({"x": threading.Lock()}, ["x"]) == {"x": None}


def test_a_module_s_buffers_are_part_of_its_state():
    """``BatchNorm``'s running mean moves in training mode."""
    torch = pytest.importorskip("torch")
    norm = torch.nn.BatchNorm1d(2)
    before = state(norm)

    with torch.no_grad():
        norm.running_mean += 1

    assert state(norm) != before


class AKey:
    pass


def test_a_collected_object_used_as_a_dict_key_is_reached_through_the_dict():
    key = AKey()

    assert aliases({"out": [key], "r": {key: 1}}, ["out"], ["r"]) == [("r", "out")]


def test_a_reader_that_holds_a_collected_array_is_named_once():
    array = np.zeros(3)

    assert aliases({"out": [array], "r": array}, ["out"], ["r"]) == [("r", "out")]


def test_the_state_budget_counts_objects_not_atoms():
    assert state([[] for _ in range(9)], __cx_limit=10) is not None
    assert state([[] for _ in range(10)], __cx_limit=10) is None
    assert state(list(range(50)), __cx_limit=10) is not None


# -- what a loop run in order iterates, and what its items are read from -----


class AnArraySubclass(np.ndarray):
    pass


class AnArraySubclassWithItsOwnIteration(np.ndarray):
    def __iter__(self):
        return np.ndarray.__iter__(self)


class APythonMapping(collections.abc.Mapping):
    """Its iteration is Python code, which a proxy of it runs."""

    def __init__(self):
        self.keys_ = [1, 2]

    def __getitem__(self, key):
        return key

    def __len__(self):
        return len(self.keys_)

    def __iter__(self):
        return iter(self.keys_)


class HashedKey:
    """A key whose hashing and comparison are Python code."""

    def __init__(self, value):
        self.value = value

    def __hash__(self):
        return hash(self.value)

    def __eq__(self, other):
        return isinstance(other, HashedKey) and other.value == self.value


class ADictWithItsOwnIteration(dict):
    def __iter__(self):
        return iter(sorted(dict.keys(self)))


class AListSubclass(list):
    pass


class Referable:
    def __iter__(self):
        return iter([1, 2])


_REFERRED = Referable()


def _again_cases():
    import array
    import types
    import weakref

    keys = [HashedKey(1), HashedKey(2)]
    ordered = collections.OrderedDict((key, 1) for key in keys)
    cases = [
        ("ndarray", lambda: np.zeros(2), True),
        ("object ndarray", lambda: np.array([AKey(), AKey()], dtype=object), True),
        ("list", lambda: [AKey()], True),
        ("tuple", lambda: (AKey(),), True),
        ("range", lambda: range(3), True),
        ("str", lambda: "ab", True),
        ("bytes", lambda: b"ab", True),
        ("bytearray", lambda: bytearray(b"ab"), True),
        ("set", lambda: set(keys), True),
        ("frozenset", lambda: frozenset(keys), True),
        ("dict", lambda: dict.fromkeys(keys, 2), True),
        ("dict keys", lambda: dict.fromkeys(keys, 2).keys(), True),
        ("dict view", lambda: {1: AKey()}.values(), True),
        ("dict items", lambda: dict.fromkeys(keys, 2).items(), True),
        (
            "keys of a dict with its own __iter__",
            lambda: dict.keys(ADictWithItsOwnIteration.fromkeys(keys, 1)),
            True,
        ),
        ("deque", lambda: collections.deque([AKey()]), True),
        (
            "defaultdict",
            lambda: collections.defaultdict(list, {k: 2 for k in keys}),
            True,
        ),
        ("OrderedDict", lambda: collections.OrderedDict(ordered), False),
        ("OrderedDict keys", lambda: ordered.keys(), False),
        ("OrderedDict values", lambda: ordered.values(), False),
        ("OrderedDict items", lambda: ordered.items(), False),
        ("array", lambda: array.array("d", [1.0, 2.0]), True),
        ("subclass", lambda: np.zeros(2).view(AnArraySubclass), False),
        (
            "subclass with __iter__",
            lambda: np.zeros(2).view(AnArraySubclassWithItsOwnIteration),
            False,
        ),
        ("list subclass", lambda: AListSubclass([1]), False),
        (
            "a dict with its own __iter__",
            lambda: ADictWithItsOwnIteration({1: 2}),
            False,
        ),
        (
            "mappingproxy of a Python mapping",
            lambda: types.MappingProxyType(APythonMapping()),
            False,
        ),
        ("mappingproxy of a dict", lambda: types.MappingProxyType({1: 2}), False),
        ("weakref proxy", lambda: weakref.proxy(_REFERRED), False),
        ("memoryview", lambda: memoryview(b"ab"), False),
        ("list iterator", lambda: iter([1]), False),
        ("flat iterator", lambda: np.zeros(2).flat, False),
        ("generator", lambda: (i for i in range(2)), False),
    ]
    pandas = pytest.importorskip("pandas")
    cases.append(("Series", lambda: pandas.Series([1.0]), False))
    return cases


@pytest.mark.parametrize("index", range(34))
def test_only_an_object_iterated_wholly_in_c_is_iterated_again(index):
    """Only an object whose whole iteration is C code reading its own storage
    is iterated a second time: a C proxy hands iteration to what it wraps."""
    cases = _again_cases()
    assert len(cases) == 34
    name, make, again = cases[index]
    source = make()

    assert (helper("again")(source, source) is source) is again, name


@pytest.mark.parametrize("index", range(34))
def test_iterating_an_object_that_is_iterated_again_runs_no_python_code(index):
    """The audit behind the list ``again`` accepts: iterating each accepted
    object, holding the project's objects where it can, makes no call a
    profiler sees as Python code. A rejected proxy of a Python mapping is
    shown to make one, so the probe can see what it looks for."""
    name, make, again = _again_cases()[index]
    source = make()
    shown = {"mappingproxy of a Python mapping": "APythonMapping.__iter__"}
    shown.update(
        (case, "HashedKey.__hash__")
        for case in ("OrderedDict", "OrderedDict keys", "OrderedDict values")
    )
    if not again and name not in shown:
        pytest.skip("not iterated again")
    calls = []

    def profile(frame, event, arg):
        if event == "call":
            # ``co_qualname`` is 3.11's: the method's class and its name.
            owner = type(frame.f_locals["self"]).__name__
            calls.append(f"{owner}.{frame.f_code.co_name}")

    sys.setprofile(profile)
    try:
        for _ in source:
            pass
    finally:
        sys.setprofile(None)
    print(name, calls)
    if again:
        assert calls == [], name
    else:
        assert shown[name] in calls


def test_an_object_that_was_asked_for_its_iterator_is_not_iterated_again():
    source = [1]

    assert helper("again")(source, iter(source)) is None


def _reach(items, env, source=None):
    return helper("lazy")(items, env, list(env), source)


def test_the_body_reaching_what_an_iterator_reads_keeps_it_from_being_listed():
    a, values, d = np.zeros(3), [1, 2], {1: 2}

    assert "produces its items from (a)" in _reach(a.flat, {"a": a})
    assert "produces its items from (b)" in _reach(a.flat, {"b": a[1:]})
    assert "produces its items from (v)" in _reach(enumerate(values), {"v": values})
    assert "produces its items from (d)" in _reach(iter(d.values()), {"d": d})


def test_a_series_is_not_listed_when_the_body_reaches_the_array_it_was_made_over():
    pandas = pytest.importorskip("pandas")
    values, other = np.zeros(3), np.zeros(3)
    series = pandas.Series(values, copy=False)

    assert "produces its items from (v)" in _reach(iter(series), {"v": values}, series)
    assert _reach(iter(series), {"w": other}, series) is None


def test_what_cannot_change_may_be_reached():
    pair = (1, 2)

    assert _reach(enumerate(pair), {"t": pair}) is None


# -- classes whose metaclass runs code on every attribute read ----------------
#
# The checks read a class's flags, MRO, namespace, module and names. Read
# through ``getattr``, each ran the metaclass's ``__getattribute__``; one that
# raised escaped from the analysis as the call's error, which a direct call
# never raises. They are read through ``type``'s own slots.

_CLASS_SLOTS = frozenset(
    {
        "__flags__",
        "__mro__",
        "__dict__",
        "__module__",
        "__qualname__",
        "__name__",
        "__bases__",
    }
)


class MetaThatRaises(type):
    def __getattribute__(cls, name):
        if name in _CLASS_SLOTS:
            raise RuntimeError(f"{name} is not to be read through the metaclass")
        return super().__getattribute__(name)


class Guarded(metaclass=MetaThatRaises):
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


def reads_guarded(x):
    return Guarded


def test_no_class_in_the_helpers_names_a_helper_it_cannot_reach():
    """Inside a class body ``__cx_cls`` is compiled as ``_Tokens__cx_cls``:
    the digest pickler's tensor branch raised NameError, which its own
    ``except`` took for a tensor torch must pickle, and a failing item went
    unnamed. A class reaches a helper through a name bound outside it."""
    tree = ast.parse(parallelize._HELPERS_SOURCE)
    mangled = {
        (node.name, name.id)
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for name in ast.walk(node)
        if isinstance(name, ast.Name)
        and name.id.startswith("__")
        and not name.id.endswith("__")
    }

    assert mangled == set()


def test_a_guarded_class_is_a_project_class_and_digested_by_its_slots():
    _, library_class = helper("libraries")()

    assert library_class(Guarded) is False
    assert state(Guarded(3)) != state(Guarded(4))
    assert state(Guarded(3)) == state(Guarded(3))


def test_the_generator_walk_passes_a_guarded_class():
    assert id(RNG_BY_NAME) in found_ids({"f": reads_by_a_computed_name})
    assert found_ids({"f": reads_guarded, "g": Guarded}) == set()


def test_a_guarded_object_is_not_iterated_again_and_is_named_by_its_class():
    held = Guarded(1)

    assert helper("again")(held, held) is None
    assert helper("lazy")(iter([held]), {}, [], None) is None


def test_an_object_of_a_guarded_class_is_dumped_as_a_path():
    held = Guarded(5)
    blob, used, problem = helper("dump")([held], {id(held)}, {"h": held}, [], None)

    assert problem is None, problem


def test_a_set_subclass_is_digested_by_its_pickle_not_as_a_plain_set():
    """Re-audit of the set digest: a set subclass was written as its
    qualified name and elements alone, so two holding different attributes
    digested the same inside a library object. Only an exact set or
    frozenset is written as its sorted elements."""
    import argparse

    class Tagged(set):
        pass

    first, second = Tagged({1}), Tagged({1})
    first.tag, second.tag = "a", "b"
    assert state(argparse.Namespace(s=first)) != state(argparse.Namespace(s=second))


class _Node:
    __hash__ = object.__hash__


def test_a_set_that_reaches_itself_still_digests():
    """Re-audit of the set digest: a set holding an object that holds the
    set (``n.peers = {n}``) recursed without end, and a value the pickle
    reads became one no check could read. It digests, and differs from one
    whose set holds an object that does not reach back."""
    import argparse

    looped = argparse.Namespace(peers=None)
    member = _Node()
    member.back = looped
    looped.peers = {member}
    other = argparse.Namespace(peers={_Node()})
    print(state(looped), state(other))
    assert state(looped) is not None
    assert state(looped) != state(other)


def test_a_namespace_s_builtins_are_the_process_s_own():
    """``exec(code, namespace)`` leaves the interpreter's builtins in the
    namespace. IPython adds ``get_ipython`` and ``display`` to them, so a
    module global that is such a namespace differed from every worker's and
    the loop ran in order. Which builtins a process has is its own, as for a
    module's globals; what a namespace holds in their place is not."""
    import builtins

    program = (
        "import builtins\n"
        "from IPython.core.interactiveshell import InteractiveShell\n"
        "ns, namespace = {}, {}\n"
        f"exec(compile({parallelize._HELPERS_SOURCE!r}, '<h>', 'exec'), ns)\n"
        f"state = ns[{parallelize._P!r} + 'state']\n"
        "exec('x = 1', namespace)\n"
        "before = state(namespace)\n"
        "names = set(vars(builtins))\n"
        "with InteractiveShell.instance().builtin_trap:\n"
        "    print(sorted(set(vars(builtins)) - names))\n"
        "    print(before is not None and state(namespace) == before)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )
    added, same = done.stdout.splitlines()
    assert "get_ipython" in added
    assert same == "True"

    namespace = {}
    exec("x = 1", namespace)  # nosec B102
    before = state(namespace)
    copied = {**vars(builtins)}
    assert state({**namespace, "__builtins__": copied}) == before
    changed = {**vars(builtins), "len": sum}
    assert state({**namespace, "__builtins__": changed}) != before
    assert state({**namespace, "__builtins__": {}}) != before
    missing = {k: v for k, v in vars(builtins).items() if k != "open"}
    assert state({**namespace, "__builtins__": missing}) != before
