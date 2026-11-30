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
import random as stdlib_random
import subprocess
import sys

import numpy as np
import pytest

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

    mark = helper("mark")
    error = ValueError("x")
    mark(error, -1, [1, 2])
    assert not hasattr(error, "_clustrix_iteration")

    mark(error, 0, [threading.Lock()])
    assert error._clustrix_iteration == (0, 1, None)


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
