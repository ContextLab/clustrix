#!/bin/bash
#SBATCH --job-name=clustrix
#SBATCH --output=/remote/job/slurm-%j.out
#SBATCH --error=/remote/job/slurm-%j.err
#SBATCH --cpus-per-task=2
#SBATCH --mem=4G
#SBATCH --time=01:00:00
#SBATCH --partition=gpu
#SBATCH --no-requeue
_clustrix_secret_env=/remote/job/.clustrix_environment
_clustrix_exit_record=/remote/job/job.exit; trap '_clustrix_end=$?; rm -f "$_clustrix_secret_env"; echo "$_clustrix_end" > "$_clustrix_exit_record.tmp" && mv -f "$_clustrix_exit_record.tmp" "$_clustrix_exit_record"' EXIT
_clustrix_key=; if [ -e /remote/job/.clustrix_result_key ]; then IFS= read -r _clustrix_key < /remote/job/.clustrix_result_key; rm -f /remote/job/.clustrix_result_key || exit 1; fi
if ! type module >/dev/null 2>&1; then for _clustrix_m in /etc/profile.d/modules.sh /usr/share/modules/init/bash /etc/profile.d/lmod.sh /etc/profile.d/z00_lmod.sh /usr/share/lmod/lmod/init/bash; do if [ -r "$_clustrix_m" ]; then . "$_clustrix_m"; break; fi; done; fi
module load python/3.11 || { echo 'clustrix: module load python/3.11 failed, so the job was not run. Check module_loads.' >&2; exit 1; }
module load cuda/12.1 || { echo 'clustrix: module load cuda/12.1 failed, so the job was not run. Check module_loads.' >&2; exit 1; }
if [ ! -f /remote/job/.clustrix_environment ]; then echo 'clustrix: the file carrying environment_variables is not in the job directory (it is deleted once read, so a requeued or restarted job cannot be given them again: resubmit), so the job was not run.' >&2; exit 1; fi; . /remote/job/.clustrix_environment; _clustrix_env_rc=$?; rm -f /remote/job/.clustrix_environment || exit 1; if [ "$_clustrix_env_rc" -ne 0 ]; then echo 'clustrix: setting environment_variables failed (see the error above), so the job was not run.' >&2; exit 1; fi
echo hello
cd /remote/job
# Two-venv approach for cross-version compatibility
# VENV1: Serialization/deserialization with compatible Python
# VENV2: Function execution with proper environment

# Step 1: Use VENV1 to deserialize function data
. /remote/job/venv1_serialization/bin/activate || exit 1
python -c "
import pickle
try:
    import dill as _ser
except ImportError:
    try:
        import cloudpickle as _ser
    except ImportError:
        raise RuntimeError(
            'clustrix needs dill (or at least cloudpickle) in this '
            'environment: the function, its arguments and its result '
            'are exchanged as dill bytes, which stdlib pickle cannot '
            'read. Install it on the cluster (pip install dill) and '
            're-submit.')
import sys
import traceback

print('VENV1 - Reading function data')
print('Python version:', sys.version)

try:
    with open('function_data.pkl', 'rb') as f:
        data = pickle.load(f)
    
    # The function, its arguments and (in stage 3) its result are
    # handed on as bytes and never rebuilt here. This environment
    # holds clustrix's serializers and nothing else, so rebuilding
    # them needed every package they touch: a numpy array as an
    # argument or a return value died in this stage on
    # ModuleNotFoundError. Re-serializing the rebuilt function also
    # dropped every project-local module the caller had embedded by
    # value. VENV2 is the one place the user's objects exist.
    _handoff = {}
    for _name in ('function', 'args', 'kwargs'):
        if not isinstance(data.get(_name), bytes):
            raise ValueError('function_data.pkl has no serialized ' + _name)
        _handoff[_name + '_bytes'] = data[_name]
    _handoff['local_modules_bytes'] = data.get('local_modules')
    with open('function_deserialized.pkl', 'wb') as f:
        _ser.dump(_handoff, f, protocol=4)
    
    print('VENV1 - Function data prepared for VENV2 using', _ser.__name__)
    
except Exception as e:
    print('VENV1 - Error during deserialization:', str(e))
    traceback.print_exc()
    import os as _os
    _payload = {'error': str(e), 'traceback': traceback.format_exc(), 'stage': 'venv1_deserialize'}
    try:
        _blob = _ser.dumps(dict(_payload, exception=e), protocol=4)
    except Exception:
        _blob = pickle.dumps(_payload, protocol=4)
    with open('error_venv1_deserialize.pkl', 'wb') as f:
        f.write(_blob)
    if not _os.path.exists('error.pkl'):
        with open('error.pkl', 'wb') as f:
            f.write(_blob)
    raise
"
_clustrix_status=$?

# Step 2: Use VENV2 to execute the function
deactivate
if [ "$_clustrix_status" -eq 0 ]; then
. /remote/job/venv2_execution/bin/activate || exit 1
/remote/job/venv2_execution/bin/python -c "
import pickle
try:
    import dill as _ser
except ImportError:
    try:
        import cloudpickle as _ser
    except ImportError:
        raise RuntimeError(
            'clustrix needs dill (or at least cloudpickle) in this '
            'environment: the function, its arguments and its result '
            'are exchanged as dill bytes, which stdlib pickle cannot '
            'read. Install it on the cluster (pip install dill) and '
            're-submit.')
import sys
import traceback

print('VENV2 - Executing function')
print('Python version:', sys.version)

try:
    import os
    if not os.path.exists('function_deserialized.pkl'):
        raise FileNotFoundError('function_deserialized.pkl not found - VENV1 deserialization may have failed')
    with open('function_deserialized.pkl', 'rb') as f:
        exec_data = _ser.load(f)
    
    _local_modules = exec_data.get('local_modules_bytes')
    if _local_modules:
        import sys as _sys
        for _name, _module in _ser.loads(_local_modules).items():
            _sys.modules.setdefault(_name, _module)
    # The caller's own bytes: dill first, cloudpickle when dill
    # cannot, which is the order the caller's serializer uses. When
    # neither can, both reasons are reported -- they usually differ,
    # and dill's tends to name the object it could not rebuild.
    try:
        func = _ser.loads(exec_data['function_bytes'])
    except Exception as _first:
        try:
            import cloudpickle
            func = cloudpickle.loads(exec_data['function_bytes'])
        except Exception as _second:
            raise RuntimeError(
                'Could not deserialize the function on the worker. '
                + _ser.__name__ + ' said ' + type(_first).__name__ + ': ' + str(_first)
                + '; cloudpickle said ' + type(_second).__name__ + ': ' + str(_second)
            ) from _second
    args = _ser.loads(exec_data['args_bytes'])
    kwargs = _ser.loads(exec_data['kwargs_bytes'])
    def _number_shipped_code(roots):
        import functools, multiprocessing.reduction, pickle, sys, types
        code, numbers, seen, stack = [], {}, {}, list(roots)
        def by_name(o):
            found = sys.modules.get(o.__module__)
            for part in o.__qualname__.split('.'):
                named = issubclass(type(found), (types.ModuleType, type))
                found = vars(found).get(part) if named else None
            return found is o
        while stack:
            o = stack.pop()
            if o is None or id(o) in seen or type(o) in (int, float, str, bytes, bool):
                continue
            seen[id(o)] = o
            # type(o), never isinstance: a proxy may raise when asked its class.
            kind = type(o)
            if issubclass(kind, types.ModuleType):
                if sys.modules.get(o.__name__) is not o:
                    stack.extend(list(vars(o).values()))
            elif kind is types.FunctionType:
                if by_name(o):
                    continue
                numbers[id(o)] = len(code)
                code.append(o)
                stack += [o.__closure__, o.__defaults__, o.__kwdefaults__, vars(o)]
                home = sys.modules.get(o.__module__)
                if home is None or vars(home) is not o.__globals__:
                    stack.append(o.__globals__)
            elif issubclass(kind, type):
                if by_name(o):
                    continue
                numbers[id(o)] = len(code)
                code.append(o)
                stack += list(vars(o).values()) + list(o.__bases__)
            elif kind in (list, tuple, set, frozenset):
                if len(o) <= 1000:
                    stack += list(o)
            elif kind in (dict, types.MappingProxyType):
                if len(o) <= 1000:
                    stack += list(o.values())
            elif kind is types.CellType:
                try:
                    stack.append(o.cell_contents)
                except ValueError:
                    pass
            elif kind is types.MethodType:
                stack += [o.__func__, o.__self__]
            elif kind in (staticmethod, classmethod):
                stack.append(o.__func__)
            elif kind is property:
                stack += [o.fget, o.fset, o.fdel]
            elif kind is functools.partial:
                stack += [o.func, o.args, o.keywords]
            elif not by_name(kind):
                stack.append(kind)
                try:
                    stack.append(object.__getattribute__(o, '__dict__'))
                except Exception:
                    pass
        def shipped_code(number):
            return code[number]
        shipped_code.__module__ = '_clustrix_shipped'
        shipped_code.__qualname__ = 'shipped_code'
        module = types.ModuleType('_clustrix_shipped')
        module.shipped_code = shipped_code
        sys.modules['_clustrix_shipped'] = module
        def reducer_override(pickler, o):
            number = numbers.get(id(o))
            if number is None:
                return NotImplemented
            import multiprocessing.context, multiprocessing.process
            started = [multiprocessing.context.get_spawning_popen()]
            started += [c._popen for c in list(multiprocessing.process._children)]
            for popen in started:
                if popen is not None and popen.method != 'fork':
                    raise pickle.PicklingError(
                        repr(o) + ' was sent with the job, and a process started by '
                        + popen.method + ' cannot load it. Use '
                        + 'multiprocessing.get_context(' + repr('fork') + ').'
                    )
            return shipped_code, (number,)
        multiprocessing.reduction.ForkingPickler.reducer_override = reducer_override
    _number_shipped_code([func, args, kwargs])
    
    # Execute the function
    result = func(*args, **kwargs)
    print('Function execution completed successfully')
    
    # Save result for VENV1 to serialize
    with open('result_raw.pkl', 'wb') as f:
        _ser.dump(result, f, protocol=4)
    
except Exception as e:
    print('VENV2 - Error during execution:', str(e))
    traceback.print_exc()
    import os as _os
    _payload = {'error': str(e), 'traceback': traceback.format_exc(), 'stage': 'venv2_execute'}
    try:
        _blob = _ser.dumps(dict(_payload, exception=e), protocol=4)
    except Exception:
        _blob = pickle.dumps(_payload, protocol=4)
    with open('error_venv2_execute.pkl', 'wb') as f:
        f.write(_blob)
    if not _os.path.exists('error.pkl'):
        with open('error.pkl', 'wb') as f:
            f.write(_blob)
    raise
"
_clustrix_status=$?
deactivate
fi

# Step 3: Use VENV1 to sign the result, or the earlier stage's
# error report. The key reaches this program, and no other, on
# descriptor 3, after the function's process has exited.
. /remote/job/venv1_serialization/bin/activate || exit 1
export CLUSTRIX_STAGE_STATUS="$_clustrix_status"
exec 3<<<"$_clustrix_key"
python -c "
import pickle
try:
    import dill as _ser
except ImportError:
    try:
        import cloudpickle as _ser
    except ImportError:
        raise RuntimeError(
            'clustrix needs dill (or at least cloudpickle) in this '
            'environment: the function, its arguments and its result '
            'are exchanged as dill bytes, which stdlib pickle cannot '
            'read. Install it on the cluster (pip install dill) and '
            're-submit.')
import os
import sys
import traceback
try:
    with open(3) as _keyf:
        _CLUSTRIX_KEY = _keyf.read().strip()
except OSError:
    _CLUSTRIX_KEY = ''
_status = int(os.environ.pop('CLUSTRIX_STAGE_STATUS', '1') or 1)

if _status != 0:
    # An earlier stage failed. Sign the report it left, and end
    # with its status; there is no result to sign.
    if os.path.exists('error.pkl'):
        with open('error.pkl', 'rb') as f:
            _blob = f.read()
        import hashlib as _hashlib
        import hmac as _hmac
        if _CLUSTRIX_KEY:
            _tag = _hmac.new(_CLUSTRIX_KEY.encode(), _blob, _hashlib.sha256).hexdigest()
            with open('error.pkl.hmac', 'w') as _sigf:
                _sigf.write(_tag)
    sys.exit(_status)

print('VENV1 - Signing result')

try:
    if not os.path.exists('result_raw.pkl'):
        raise FileNotFoundError('result_raw.pkl not found - VENV2 execution may have failed')
    # Bytes in, the same bytes out: see stage 1 for why the result
    # is not rebuilt in this environment.
    with open('result_raw.pkl', 'rb') as f:
        _payload_bytes = f.read()
    # Moved, not copied: a copy kept the result on the cluster twice.
    os.replace('result_raw.pkl', 'result.pkl')
    
    # Tag the result so the caller can tell it apart from anything
    # else that may have been written into this directory. Loading a
    # pickle executes code, so the caller must not do it on trust.
    import hashlib as _hashlib
    import hmac as _hmac
    if _CLUSTRIX_KEY:
        _tag = _hmac.new(_CLUSTRIX_KEY.encode(), _payload_bytes, _hashlib.sha256).hexdigest()
        with open('result.pkl.hmac', 'w') as _sigf:
            _sigf.write(_tag)
    
    print('Result serialized successfully')
    
except Exception as e:
    print('VENV1 - Error during result serialization:', str(e))
    traceback.print_exc()
    import os as _os
    _payload = {'error': str(e), 'traceback': traceback.format_exc(), 'stage': 'venv1_serialize'}
    try:
        _blob = _ser.dumps(dict(_payload, exception=e), protocol=4)
    except Exception:
        _blob = pickle.dumps(_payload, protocol=4)
    with open('error_venv1_serialize.pkl', 'wb') as f:
        f.write(_blob)
    if not _os.path.exists('error.pkl'):
        with open('error.pkl', 'wb') as f:
            f.write(_blob)
        import hashlib as _hashlib
        import hmac as _hmac
        if _CLUSTRIX_KEY:
            _tag = _hmac.new(_CLUSTRIX_KEY.encode(), _blob, _hashlib.sha256).hexdigest()
            with open('error.pkl.hmac', 'w') as _sigf:
                _sigf.write(_tag)
    raise
"
_clustrix_rc=$?; exec 3<&-; [ "$_clustrix_status" -eq 0 ] || exit "$_clustrix_status"; exit "$_clustrix_rc"
