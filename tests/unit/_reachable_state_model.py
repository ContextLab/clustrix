"""A project module with state of its own, for
``test_cluster_splits_loops``: a counter a helper increments after
importing this module inside its body, and a class whose class attribute a
classmethod appends to. A divided loop must see a change to either."""

counter = 0
#: A setting a script overrides after importing this module
#: (``model.DT = 0.01``), read by ``step``.
DT = 0.1


class Registry:
    items: list = []

    @classmethod
    def register(cls, x):
        cls.items.append(x)
        return len(cls.items)


def reset():
    global counter
    counter = 0
    Registry.items.clear()


def step(x):
    return x * DT


class Holder:
    """Made in the loop: its methods are called on a value of unknown type."""

    def compute(self, x):
        return x * x


def make_holder():
    return Holder()
