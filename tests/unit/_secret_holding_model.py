"""A project module that holds a token beside what a loop reads, for
``test_parallelize``'s tests of what a job is sent. The tests set the
token here, in the caller, after importing this module (a token a module
reads from the environment as it is imported is the same); a job's
process that imports this file has none."""

SCALE = 3
SECRET = ""


class Tag:
    # An ordinary object with a ``SECRET`` of its own.
    def __init__(self, SECRET):
        self.SECRET = SECRET


class Settings:
    SCALE = 3
    SECRET = ""


class Outer:
    class Inner:
        SCALE = 3
        SECRET = ""


def by_name(value, owner, name):
    # Reads an attribute of what it is handed by a name computed at run time.
    return value * getattr(owner, name)


def by_class(value, other):
    # Reads ``Settings.SCALE`` exactly, and a ``SECRET`` of another object.
    return value * Settings.SCALE + len(other.SECRET)


class Account:
    # An instance holds its own ``SECRET``, which ``label`` reads.
    SECRET = ""

    def __init__(self):
        self.SECRET = "public"

    def label(self):
        return len(self.SECRET)


class Rebinder:
    # ``label`` rebinds ``self`` before it reads ``self.SECRET``.
    SECRET = ""

    def label(self, other):
        self = other
        return len(self.SECRET)


def boosted(value):
    # Reads a global the caller may add after importing the module.
    import _boost_target_model as target

    return value * getattr(target, "BOOST", 1)


def reads_scale():
    return SCALE


def never_loads_its_default(value, helper=reads_scale):
    # ``helper``'s default is a function that reads ``SCALE``; this code
    # never loads ``helper``.
    return value


def loads_its_default(value, helper=reads_scale):
    return helper() + value
