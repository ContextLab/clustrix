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
        _payload.pop('exception_chain', None)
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

# A SIGINT the job receives (scancel --signal=INT, an administrator)
# is not the user's error: recorded, so the report carries no
# iteration mark and a function that swallowed it still fails.
_interrupted = []

try:
    import os
    if not os.path.exists('function_deserialized.pkl'):
        raise FileNotFoundError('function_deserialized.pkl not found - VENV1 deserialization may have failed')
    with open('function_deserialized.pkl', 'rb') as f:
        exec_data = _ser.load(f)
    
    _local_modules = exec_data.get('local_modules_bytes')
    _shipped_modules = set()
    if _local_modules:
        import sys as _sys
        for _name, _module in _ser.loads(_local_modules).items():
            if _sys.modules.setdefault(_name, _module) is _module:
                _shipped_modules.add(_name)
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
    def _number_shipped_code(shipped_modules):
        import copyreg, gc, multiprocessing.reduction, pickle, sys, types
        code, numbers = [], {}
        def importable(name, qualname, o):
            if type(name) is not str or name == '__main__' or name in shipped_modules:
                return False
            found = sys.modules.get(name)
            for part in qualname.split('.'):
                named = issubclass(type(found), (types.ModuleType, type))
                found = vars(found).get(part) if named else None
                if type(found) is staticmethod:
                    found = found.__func__
            return found is o
        def look_at(o):
            if type(o) is types.FunctionType:
                name = o.__module__
            elif issubclass(type(o), type) and type(o) not in copyreg.dispatch_table:
                # Only a class made by a class statement says its module here.
                name = vars(o).get('__module__')
                if name is None:
                    return
            else:
                return
            if not importable(name, o.__qualname__, o):
                numbers[id(o)] = len(code)
                code.append(o)
        for o in gc.get_objects():
            try:
                look_at(o)
            except Exception:
                pass  # a library's class that will not be looked at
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
            spawning = multiprocessing.context.get_spawning_popen()
            started = [c._popen for c in list(multiprocessing.process._children)]
            for popen in [spawning] + started:
                if (
                    type(popen).__module__.startswith('multiprocessing.')
                    and popen.method != 'fork'
                    and (popen is spawning or popen.poll() is None)
                ):
                    raise pickle.PicklingError(
                        repr(o) + ' was sent with the job, and a process started by '
                        + popen.method + ' cannot load it. Use '
                        + 'multiprocessing.get_context(' + repr('fork') + ').'
                    )
            return shipped_code, (number,)
        multiprocessing.reduction.ForkingPickler.reducer_override = reducer_override
    _number_shipped_code(_shipped_modules)
    
    # Execute the function
    import signal as _signal
    def _on_sigint(_signum, _frame):
        _interrupted.append(_signum)
        raise KeyboardInterrupt
    if _signal.getsignal(_signal.SIGINT) is not _signal.SIG_IGN:
        _signal.signal(_signal.SIGINT, _on_sigint)
    result = func(*args, **kwargs)
    if _interrupted:
        raise KeyboardInterrupt
    print('Function execution completed successfully')
    
    # Save result for VENV1 to serialize
    with open('result_raw.pkl', 'wb') as f:
        _ser.dump(result, f, protocol=4)
    
except BaseException as e:
    if isinstance(e, SystemExit) and getattr(
        globals().get('func'), '__name__', None
    ) not in ('__cx_pre', '__cx_body', '__cx_post', '__cx_rest'):
        raise
    print('VENV2 - Error during execution:', str(e))
    traceback.print_exc()
    import os as _os
    _payload = {'error': str(e), 'traceback': traceback.format_exc(), 'stage': 'venv2_execute'}
    _entry = (getattr(sys, '_clustrix_marks', None) or {}).get(id(e))
    _payload['iteration_mark'] = (
        _entry[1]
        if _entry is not None and _entry[0] is e and not _interrupted
        else None
    )
    def _exception_links(error):
        import builtins
        groups = getattr(builtins, 'BaseExceptionGroup', None)
        found = []
        index = {}
        pending = [error]
        while pending:
            current = pending.pop(0)
            if id(current) in index:
                continue
            index[id(current)] = len(found)
            found.append(current)
            for linked in (current.__cause__, current.__context__):
                if linked is not None:
                    pending.append(linked)
            if groups is not None and isinstance(current, groups):
                pending.extend(current.exceptions)
        links = []
        for current in found:
            cause = current.__cause__
            context = current.__context__
            links.append((None if cause is None else index[id(cause)], None if context is None else index[id(context)], bool(current.__suppress_context__)))
        return (found, links)
    _payload['exception_chain'] = _exception_links(e)
    try:
        _ser.dumps(_payload['exception_chain'], protocol=4)
    except Exception:
        _payload['exception_chain'] = None
    try:
        _blob = _ser.dumps(dict(_payload, exception=e), protocol=4)
    except Exception:
        _payload.pop('exception_chain', None)
        _blob = pickle.dumps(_payload, protocol=4)
    with open('error_venv2_execute.pkl', 'wb') as f:
        f.write(_blob)
    if not _os.path.exists('error.pkl'):
        with open('error.pkl', 'wb') as f:
            f.write(_blob)
    if not isinstance(e, Exception):
        sys.exit(1)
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
        _payload.pop('exception_chain', None)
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
