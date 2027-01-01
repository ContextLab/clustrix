"""NumPy and SciPy loops as tutorials and notebooks write them (see
tests/property/loop_corpus.py for the format)."""

from tests.property.loop_corpus import Loop

LOOPS = [
    # ------------------------------------------------------------------
    # numpy, divisible
    # ------------------------------------------------------------------
    Loop(
        name="numpy_bootstrap_means_seed_per_resample",
        divisible=True,
        why="each resample builds its own generator from seed + b",
        needs="numpy",
        source="""
import numpy as np

def f(data, n_boot, seed):
    boot_means = []
    for b in range(n_boot):
        rng = np.random.default_rng(seed + b)
        sample = rng.choice(data, size=len(data), replace=True)
        boot_means.append(float(sample.mean()))
    return boot_means

ARGS = lambda: (np.linspace(0.0, 10.0, 50), 40, 1234)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_row_norms_preallocated",
        divisible=True,
        why="each iteration writes its own slot of a preallocated array",
        needs="numpy",
        source="""
import numpy as np

def f(X):
    norms = np.empty(X.shape[0])
    for i in range(X.shape[0]):
        norms[i] = np.linalg.norm(X[i])
    return norms.round(10).tolist()

ARGS = lambda: (np.arange(60, dtype=float).reshape(20, 3),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_column_zscore",
        divisible=True,
        why="each column is standardised from its own values into its own column",
        needs="numpy",
        source="""
import numpy as np

def f(X):
    Z = np.zeros_like(X)
    for j in range(X.shape[1]):
        col = X[:, j]
        Z[:, j] = (col - col.mean()) / col.std()
    return Z.round(8)

ARGS = lambda: (np.sin(np.arange(120, dtype=float)).reshape(10, 12) * 5 + 3,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_save_one_file_per_item",
        divisible=True,
        why="each item is saved to its own file; nothing is read back in the loop",
        needs="numpy",
        source="""
import os
import numpy as np

OUT = "out_numpy_save_one_file_per_item"

def f(arrays):
    os.makedirs(OUT, exist_ok=True)
    for i, arr in enumerate(arrays):
        np.save(os.path.join(OUT, f"item_{i:03d}.npy"), arr * 2)
    return len(arrays)

ARGS = lambda: ([np.arange(k, k + 5) for k in range(12)],)

def observe():
    names = sorted(os.listdir(OUT))
    return [(n, np.load(os.path.join(OUT, n)).tolist()) for n in names]
""",
    ),
    Loop(
        name="numpy_print_progress",
        divisible=True,
        why="printing progress is output; each value depends only on its item",
        needs="numpy",
        source="""
import numpy as np

def f(batches):
    results = []
    n = len(batches)
    for i, x in enumerate(batches):
        v = float(np.sqrt(x).sum())
        print(f"[{i + 1}/{n}] batch sum of roots = {v:.4f}")
        results.append(v)
    return results

ARGS = lambda: ([np.arange(1, 20 + k, dtype=float) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_random_walk_per_trial_seeded",
        divisible=True,
        why="each trial seeds its own generator with [base, trial]",
        needs="numpy",
        source="""
import numpy as np

def f(n_trials, n_steps, base):
    finals = []
    for trial in range(n_trials):
        rng = np.random.default_rng([base, trial])
        steps = rng.choice([-1, 1], size=n_steps)
        finals.append(int(steps.sum()))
    return finals

ARGS = lambda: (30, 200, 7)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_legacy_seed_each_iteration",
        divisible=True,
        why="np.random.seed(i) at the top of each iteration fixes its draws",
        needs="numpy",
        source="""
import numpy as np

def f(n):
    vals = []
    for i in range(n):
        np.random.seed(i)
        vals.append(float(np.random.rand()))
    return vals

ARGS = lambda: (16,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_dict_items_mean_std",
        divisible=True,
        why="each entry's statistics depend only on its own array",
        needs="numpy",
        source="""
import numpy as np

def f(groups):
    stats = {}
    for name, values in groups.items():
        stats[name] = (round(float(np.mean(values)), 8), round(float(np.std(values)), 8))
    return stats

ARGS = lambda: ({f"g{k}": np.arange(k, 3 * k + 5, dtype=float) for k in range(10)},)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_fft_peak_comprehension",
        divisible=True,
        why="each peak index depends only on its signal",
        needs="numpy",
        source="""
import numpy as np

def f(signals):
    peaks = [int(np.argmax(np.abs(np.fft.rfft(s)))) for s in signals]
    return peaks

def _signals():
    t = np.linspace(0, 1, 256, endpoint=False)
    return [np.sin(2 * np.pi * k * t) + 0.3 * np.cos(2 * np.pi * 3 * t) for k in range(5, 17)]

ARGS = lambda: (_signals(),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_errstate_log_ratio",
        divisible=True,
        why="errstate is entered and left inside each iteration; each ratio uses its pair",
        needs="numpy",
        source="""
import numpy as np

def f(A, B):
    out = []
    for a, b in zip(A, B):
        with np.errstate(divide="ignore", invalid="ignore"):
            r = np.log(a / b)
        out.append(round(float(r[np.isfinite(r)].sum()), 8))
    return out

def _args():
    A = [np.array([0.0, 1.0, 2.0, k + 1.0]) for k in range(10)]
    B = [np.array([0.0, 0.0, 1.0, 2.0 + k]) for k in range(10)]
    return A, B

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_seterr_before_loop",
        divisible=True,
        why="seterr is set once before the loop; each quotient depends only on its row",
        needs="numpy",
        source="""
import numpy as np

def f(num, den):
    old = np.seterr(all="ignore")
    ratios = []
    for i in range(len(num)):
        q = num[i] / den[i]
        ratios.append([float(v) if np.isfinite(v) else str(v) for v in q])
    np.seterr(**old)
    return ratios

ARGS = lambda: (np.arange(30, dtype=float).reshape(10, 3), np.tile([0.0, 1.0, 2.0], (10, 1)))
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_dot_total_plus_equals",
        divisible=True,
        why="a += total over per-row dot products",
        needs="numpy",
        source="""
import numpy as np

def f(X, w):
    total = 0.0
    for row in X:
        total += float(row @ w)
    return total

ARGS = lambda: (np.arange(40, dtype=float).reshape(10, 4), np.array([0.5, -1.0, 2.0, 0.25]))
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_nested_pairwise_distances",
        divisible=True,
        why="each (i, j) entry is computed from points i and j only",
        needs="numpy",
        source="""
import numpy as np

def f(P):
    n = len(P)
    D = np.zeros((n, n))
    for i in range(n):
        for j in range(n):
            D[i, j] = np.sqrt(((P[i] - P[j]) ** 2).sum())
    return D.round(8).tolist()

ARGS = lambda: (np.stack([np.cos(np.arange(10)), np.sin(np.arange(10) * 0.7)], axis=1),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_skip_nan_rows_continue",
        divisible=True,
        why="rows with NaN are skipped; each mean uses its own row",
        needs="numpy",
        source="""
import numpy as np

def f(X):
    row_means = []
    for row in X:
        if np.isnan(row).any():
            continue
        row_means.append(float(row.mean()))
    return row_means

def _args():
    X = np.arange(48, dtype=float).reshape(12, 4)
    X[2, 1] = np.nan
    X[7, 3] = np.nan
    return (X,)

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_helper_moving_average",
        divisible=True,
        why="the helper smooths each signal on its own",
        needs="numpy",
        source="""
import numpy as np

def moving_average(x, k):
    return np.convolve(x, np.ones(k) / k, mode="valid")

def f(signals):
    smoothed = []
    for s in signals:
        smoothed.append(moving_average(s, 5).round(8).tolist()[:4])
    return smoothed

ARGS = lambda: ([np.sin(np.arange(30) * 0.1 * (k + 1)) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_class_simulator_per_seed",
        divisible=True,
        why="the simulator keeps no state between runs; each run seeds its own generator",
        needs="numpy",
        source="""
import numpy as np

class Simulator:
    def __init__(self, n_agents, p_infect):
        self.n_agents = n_agents
        self.p_infect = p_infect

    def run(self, seed):
        rng = np.random.default_rng(seed)
        infected = np.zeros(self.n_agents, dtype=bool)
        infected[0] = True
        for _ in range(10):
            contacts = rng.random(self.n_agents) < self.p_infect * infected.mean()
            infected |= contacts
        return int(infected.sum())

def f(seeds):
    sim = Simulator(200, 0.9)
    results = {}
    for seed in seeds:
        results[seed] = sim.run(seed)
    return results

ARGS = lambda: (list(range(100, 112)),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_module_config_frequency_sweep",
        divisible=True,
        why="module config is only read; noise is seeded per frequency",
        needs="numpy",
        source="""
import numpy as np

CONFIG = {"n_samples": 500, "noise": 0.1, "fs": 100.0}

def f(freqs):
    amplitudes = []
    for k, freq in enumerate(freqs):
        t = np.arange(CONFIG["n_samples"]) / CONFIG["fs"]
        rng = np.random.default_rng(k)
        y = np.sin(2 * np.pi * freq * t) + CONFIG["noise"] * rng.standard_normal(t.size)
        amplitudes.append(round(float(np.abs(y).max()), 8))
    return amplitudes

ARGS = lambda: ([1.0, 2.0, 3.5, 5.0, 7.5, 10.0, 12.0, 15.0, 20.0],)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_window_views_of_module_buffer",
        divisible=True,
        why="each window is a read-only view of a module array",
        needs="numpy",
        source="""
import numpy as np

BUFFER = np.arange(200).reshape(20, 10)

def f(n_windows, width):
    sums = []
    for i in range(n_windows):
        window = BUFFER[i * width:(i + 1) * width]
        sums.append(int(window.sum()))
    return sums

ARGS = lambda: (10, 2)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_fill_module_results_array",
        divisible=True,
        why="each iteration writes its own slot of a module array; none is read",
        needs="numpy",
        source="""
import numpy as np

RESULTS = np.zeros(12)

def f(scale):
    for i in range(len(RESULTS)):
        RESULTS[i] = scale * i ** 2
    return float(scale)

ARGS = lambda: (0.5,)
observe = lambda: RESULTS.tolist()
""",
    ),
    Loop(
        name="numpy_monte_carlo_pi_batches",
        divisible=True,
        why="each batch seeds its own generator; hits are summed with +=",
        needs="numpy",
        source="""
import numpy as np

def f(n_batches, batch_size):
    inside = 0
    for b in range(n_batches):
        rng = np.random.default_rng(1000 + b)
        pts = rng.random((batch_size, 2))
        inside += int(((pts ** 2).sum(axis=1) <= 1.0).sum())
    return 4.0 * inside / (n_batches * batch_size)

ARGS = lambda: (20, 1000)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_polyfit_per_dataset",
        divisible=True,
        why="each fit uses only its dataset",
        needs="numpy",
        source="""
import numpy as np

def f(datasets):
    fits = []
    for x, y in datasets:
        coeffs = np.polyfit(x, y, 2)
        fits.append(np.round(coeffs, 6).tolist())
    return fits

def _datasets():
    x = np.linspace(-2, 2, 25)
    return [(x, (k + 1) * x ** 2 - k * x + 0.5 * np.sin(5 * x)) for k in range(10)]

ARGS = lambda: (_datasets(),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_linalg_solve_per_system",
        divisible=True,
        why="each system is solved on its own",
        needs="numpy",
        source="""
import numpy as np

def f(systems):
    solutions = []
    for A, b in systems:
        x = np.linalg.solve(A, b)
        solutions.append(x.round(8).tolist())
    return solutions

def _systems():
    out = []
    for k in range(10):
        A = np.eye(3) * (k + 2) + np.arange(9).reshape(3, 3) * 0.1
        b = np.array([1.0, k, -k])
        out.append((A, b))
    return out

ARGS = lambda: (_systems(),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_histogram_dict_comprehension",
        divisible=True,
        why="each histogram depends only on its group's values",
        needs="numpy",
        source="""
import numpy as np

def f(groups):
    counts = {k: np.histogram(v, bins=5, range=(0, 1))[0].tolist() for k, v in groups.items()}
    return counts

ARGS = lambda: ({f"subject_{k:02d}": (np.arange(40) * (k + 1) % 37) / 37.0 for k in range(10)},)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_savetxt_per_subject",
        divisible=True,
        why="each subject gets its own csv file",
        needs="numpy",
        source="""
import os
import numpy as np

OUT = "out_numpy_savetxt_per_subject"

def f(data):
    os.makedirs(OUT, exist_ok=True)
    for subject, trials in data.items():
        summary = np.column_stack([trials.mean(axis=1), trials.std(axis=1)])
        np.savetxt(os.path.join(OUT, f"{subject}.csv"), summary, delimiter=",", fmt="%.6f")
    return sorted(data)

ARGS = lambda: ({f"s{k:02d}": np.arange(12, dtype=float).reshape(3, 4) * (k + 1) for k in range(9)},)

def observe():
    out = []
    for name in sorted(os.listdir(OUT)):
        with open(os.path.join(OUT, name)) as fh:
            out.append((name, fh.read()))
    return out
""",
    ),
    Loop(
        name="numpy_cumsum_into_columns",
        divisible=True,
        why="each column's cumulative sum stays within that column",
        needs="numpy",
        source="""
import numpy as np

def f(X):
    out = np.empty_like(X)
    for i in range(X.shape[1]):
        out[:, i] = np.cumsum(X[:, i])
    return out

ARGS = lambda: (np.arange(40, dtype=float).reshape(4, 10) - 15,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_eigvalsh_per_matrix",
        divisible=True,
        why="each matrix's eigenvalues depend only on that matrix",
        needs="numpy",
        source="""
import numpy as np

def f(mats):
    spectra = []
    for M in mats:
        S = (M + M.T) / 2
        spectra.append(np.linalg.eigvalsh(S).round(8).tolist())
    return spectra

ARGS = lambda: ([np.arange(16, dtype=float).reshape(4, 4) * (k + 1) % 7 for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_seedsequence_spawn_children",
        divisible=True,
        why="each iteration gets its own spawned child seed",
        needs="numpy",
        source="""
import numpy as np

def f(n_workers, n_draws):
    children = np.random.SeedSequence(42).spawn(n_workers)
    means = []
    for child in children:
        rng = np.random.default_rng(child)
        means.append(float(rng.normal(size=n_draws).mean()))
    return means

ARGS = lambda: (12, 100)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_one_generator_per_item",
        divisible=True,
        why="each generator in the list is drawn from by one iteration only",
        needs="numpy",
        source="""
import numpy as np

def f(seeds):
    rngs = [np.random.default_rng(s) for s in seeds]
    draws = []
    for rng in rngs:
        draws.append(float(rng.exponential(2.0)))
    return draws

ARGS = lambda: (list(range(20, 32)),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_logistic_map_bifurcation",
        divisible=True,
        why="x restarts from x0 for every r",
        needs="numpy",
        source="""
import numpy as np

def f(rs, x0, n_iter, n_keep):
    attractors = {}
    for r in rs:
        x = x0
        for _ in range(n_iter):
            x = r * x * (1 - x)
        tail = []
        for _ in range(n_keep):
            x = r * x * (1 - x)
            tail.append(round(x, 8))
        attractors[float(r)] = sorted(set(tail))
    return attractors

ARGS = lambda: (np.linspace(2.8, 3.9, 12).round(4), 0.5, 300, 8)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_weighted_average_enumerate_zip",
        divisible=True,
        why="each weighted average uses its own array and weights",
        needs="numpy",
        source="""
import numpy as np

def f(arrays, weights):
    out = {}
    for i, (a, w) in enumerate(zip(arrays, weights)):
        out[f"s{i}"] = round(float(np.average(a, weights=w)), 8)
    return out

ARGS = lambda: (
    [np.arange(5, dtype=float) + k for k in range(10)],
    [np.array([1.0, 2.0, 3.0, 2.0, 1.0]) * (k + 1) for k in range(10)],
)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_rank_rows_argsort",
        divisible=True,
        why="each row is ranked into its own row of the output",
        needs="numpy",
        source="""
import numpy as np

def f(X):
    ranks = np.empty(X.shape, dtype=int)
    for i in range(X.shape[0]):
        ranks[i] = np.argsort(np.argsort(X[i]))
    return ranks.tolist()

ARGS = lambda: ((np.arange(60).reshape(10, 6) * 7) % 11,)
observe = lambda: None
""",
    ),
    # ------------------------------------------------------------------
    # numpy, not divisible
    # ------------------------------------------------------------------
    Loop(
        name="numpy_shared_rng_seeded_once",
        divisible=False,
        why="one generator seeded before the loop is drawn from in every iteration",
        needs="numpy",
        source="""
import numpy as np

def f(n_trials):
    rng = np.random.default_rng(0)
    trial_means = []
    for i in range(n_trials):
        x = rng.normal(loc=i, size=10)
        trial_means.append(float(x.mean()))
    return trial_means

ARGS = lambda: (15,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_legacy_seed_once_before_loop",
        divisible=False,
        why="the global RandomState seeded once is drawn from in every iteration",
        needs="numpy",
        source="""
import numpy as np

def f(n_trials):
    np.random.seed(123)
    stds = []
    for trial in range(n_trials):
        x = np.random.randn(50)
        stds.append(float(x.std()))
    return stds

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_random_walk_running_position",
        divisible=False,
        why="each position adds to the position the previous step left",
        needs="numpy",
        source="""
import numpy as np

def f(n_steps):
    pos = 0.0
    positions = []
    for i in range(n_steps):
        step = np.random.default_rng(i).normal()
        pos += step
        positions.append(round(pos, 10))
    return positions

ARGS = lambda: (20,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_ewma_inplace",
        divisible=False,
        why="s[i] reads s[i - 1] written by the previous iteration",
        needs="numpy",
        source="""
import numpy as np

def f(x, alpha):
    s = np.empty_like(x)
    s[0] = x[0]
    for i in range(1, len(x)):
        s[i] = alpha * x[i] + (1 - alpha) * s[i - 1]
    return s.round(10).tolist()

ARGS = lambda: (np.sin(np.arange(20) * 0.5) * 10, 0.3)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_gradient_descent_epochs",
        divisible=False,
        why="each epoch updates the weights the previous epoch left",
        needs="numpy",
        source="""
import numpy as np

def f(X, y, lr, epochs):
    w = np.zeros(X.shape[1])
    losses = []
    for epoch in range(epochs):
        resid = X @ w - y
        grad = X.T @ resid / len(y)
        w -= lr * grad
        losses.append(round(float((resid ** 2).mean()), 10))
    return losses, w.round(10).tolist()

def _args():
    X = np.column_stack([np.ones(30), np.linspace(0, 1, 30), np.linspace(0, 1, 30) ** 2])
    y = 1.0 + 2.0 * X[:, 1] - 0.5 * X[:, 2]
    return X, y, 0.5, 25

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_power_iteration",
        divisible=False,
        why="each iteration multiplies the vector the previous one normalised",
        needs="numpy",
        source="""
import numpy as np

def f(A, n_iter):
    v = np.ones(A.shape[0])
    history = []
    for _ in range(n_iter):
        v = A @ v
        v /= np.linalg.norm(v)
        history.append(round(float(v @ A @ v), 10))
    return history

ARGS = lambda: (np.array([[4.0, 1.0, 0.0], [1.0, 3.0, 1.0], [0.0, 1.0, 2.0]]), 15)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_matrix_power_cache",
        divisible=False,
        why="each power is built from the cached power an earlier iteration stored",
        needs="numpy",
        source="""
import numpy as np

CACHE = {}

def f(A, n):
    CACHE[0] = np.eye(A.shape[0])
    traces = []
    for k in range(1, n):
        CACHE[k] = CACHE[k - 1] @ A
        traces.append(round(float(np.trace(CACHE[k])), 8))
    return traces

ARGS = lambda: (np.array([[0.9, 0.1], [0.2, 0.8]]), 12)
observe = lambda: sorted(CACHE)
""",
    ),
    Loop(
        name="numpy_append_log_and_count",
        divisible=False,
        why="each iteration appends to one file and reads back what earlier ones wrote",
        needs="numpy",
        source="""
import os
import numpy as np

PATH = "out_numpy_append_log_and_count.csv"

def f(arrays):
    with open(PATH, "w") as fh:
        fh.write("idx,mean\\n")
    line_counts = []
    for i, a in enumerate(arrays):
        with open(PATH, "a") as fh:
            fh.write(f"{i},{a.mean():.6f}\\n")
        with open(PATH) as fh:
            line_counts.append(len(fh.read().splitlines()))
    return line_counts

ARGS = lambda: ([np.arange(k + 1, dtype=float) for k in range(10)],)

def observe():
    with open(PATH) as fh:
        return fh.read()
""",
    ),
    Loop(
        name="numpy_savetxt_append_one_file",
        divisible=False,
        why="every iteration appends rows to one shared file",
        needs="numpy",
        source="""
import numpy as np

PATH = "out_numpy_savetxt_append_one_file.txt"

def f(blocks):
    open(PATH, "w").close()
    for block in blocks:
        with open(PATH, "a") as fh:
            np.savetxt(fh, block, fmt="%.4f")
    return len(blocks)

ARGS = lambda: ([np.arange(6, dtype=float).reshape(2, 3) + k for k in range(10)],)

def observe():
    with open(PATH) as fh:
        return fh.read()
""",
    ),
    Loop(
        name="numpy_kalman_filter_1d",
        divisible=False,
        why="the estimate and its variance carry from one measurement to the next",
        needs="numpy",
        source="""
import numpy as np

def f(measurements, q, r):
    x_est, p = 0.0, 1.0
    estimates = []
    for z in measurements:
        p = p + q
        k = p / (p + r)
        x_est = x_est + k * (z - x_est)
        p = (1 - k) * p
        estimates.append(round(float(x_est), 10))
    return estimates

ARGS = lambda: (5.0 + np.sin(np.arange(20) * 1.3), 1e-3, 0.25)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_global_id_counter",
        divisible=False,
        why="each id reads the module counter the previous iteration incremented",
        needs="numpy",
        source="""
import numpy as np

NEXT_ID = 0

def f(arrays):
    global NEXT_ID
    labelled = []
    for a in arrays:
        NEXT_ID += 1
        labelled.append((NEXT_ID, float(np.median(a))))
    return labelled

ARGS = lambda: ([np.arange(k, k + 7, dtype=float) for k in range(10)],)
observe = lambda: NEXT_ID
""",
    ),
    Loop(
        name="numpy_previous_frame_difference",
        divisible=False,
        why="prev carries the last iteration's frame into the next",
        needs="numpy",
        source="""
import numpy as np

def f(frames):
    prev = None
    diffs = []
    for frame in frames:
        if prev is not None:
            diffs.append(float(np.abs(frame - prev).mean()))
        prev = frame
    return diffs

ARGS = lambda: ([np.arange(16, dtype=float).reshape(4, 4) * (k % 3) + k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_rng_passed_as_argument",
        divisible=False,
        why="the caller's generator is drawn from in every iteration",
        needs="numpy",
        source="""
import numpy as np

def f(data, rng, n_perm):
    observed = data[:10].mean() - data[10:].mean()
    null = []
    for _ in range(n_perm):
        perm = rng.permutation(data)
        null.append(float(perm[:10].mean() - perm[10:].mean()))
    return float(observed), null

ARGS = lambda: (np.arange(20, dtype=float), np.random.default_rng(7), 12)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_prefix_sum_rows_inplace",
        divisible=False,
        why="row i adds row i - 1, which the previous iteration already updated",
        needs="numpy",
        source="""
import numpy as np

def f(X):
    X = X.copy()
    for i in range(1, X.shape[0]):
        X[i] += X[i - 1]
    return X.tolist()

ARGS = lambda: (np.arange(30).reshape(10, 3),)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_shuffle_deck_shared_rng",
        divisible=False,
        why="the same deck and generator are reshuffled by every iteration",
        needs="numpy",
        source="""
import numpy as np

def f(n_hands):
    rng = np.random.default_rng(5)
    deck = np.arange(52)
    hands = []
    for hand in range(n_hands):
        rng.shuffle(deck)
        hands.append(deck[:5].tolist())
    return hands

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_simulated_annealing",
        divisible=False,
        why="the current solution and temperature carry across iterations",
        needs="numpy",
        source="""
import numpy as np

def energy(x):
    return float((x ** 2).sum() + 3 * np.sin(3 * x).sum())

def f(n_iter, seed):
    rng = np.random.default_rng(seed)
    x = np.array([2.0, -1.5])
    temp = 1.0
    trace = []
    for i in range(n_iter):
        cand = x + rng.normal(scale=0.3, size=2)
        delta = energy(cand) - energy(x)
        if delta < 0 or rng.random() < np.exp(-delta / temp):
            x = cand
        temp *= 0.95
        trace.append(round(energy(x), 8))
    return trace

ARGS = lambda: (30, 11)
observe = lambda: None
""",
    ),
    Loop(
        name="numpy_newton_warm_start",
        divisible=False,
        why="each Newton solve starts from the root the previous one found",
        needs="numpy",
        source="""
import numpy as np

def f(targets):
    x = 1.0
    roots = []
    for c in targets:
        for _ in range(6):
            x = x - (x ** 3 - c) / (3 * x ** 2)
        roots.append(float(x))
    return roots

ARGS = lambda: (np.linspace(1.0, 30.0, 12).tolist(),)
observe = lambda: None
""",
    ),
    # ------------------------------------------------------------------
    # scipy, divisible
    # ------------------------------------------------------------------
    Loop(
        name="scipy_ttest_per_column",
        divisible=True,
        why="each column's test uses only that column",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

def f(X):
    results = []
    for j in range(X.shape[1]):
        t, p = stats.ttest_1samp(X[:, j], 0.0)
        results.append((round(float(t), 8), round(float(p), 8)))
    return results

ARGS = lambda: (np.sin(np.arange(200, dtype=float)).reshape(20, 10) + np.linspace(-0.5, 0.5, 10),)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_curve_fit_per_dataset",
        divisible=True,
        why="each fit uses only its dataset and a fixed p0",
        needs="scipy",
        source="""
import numpy as np
from scipy.optimize import curve_fit

def decay(t, a, k, c):
    return a * np.exp(-k * t) + c

def f(t, datasets):
    params = []
    for y in datasets:
        popt, pcov = curve_fit(decay, t, y, p0=(1.0, 1.0, 0.0))
        params.append(np.round(popt, 5).tolist())
    return params

def _args():
    t = np.linspace(0, 4, 40)
    data = [(k + 1) * np.exp(-(0.5 + 0.1 * k) * t) + 0.2 + 0.01 * np.sin(7 * t) for k in range(10)]
    return t, data

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_bootstrap_ci_random_state_per_item",
        divisible=True,
        why="each bootstrap gets its own random_state",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

def f(samples):
    cis = []
    for i, x in enumerate(samples):
        res = stats.bootstrap((x,), np.mean, n_resamples=200, random_state=i, method="percentile")
        ci = res.confidence_interval
        cis.append((round(float(ci.low), 8), round(float(ci.high), 8)))
    return cis

ARGS = lambda: ([np.arange(20, dtype=float) * (k + 1) % 13 for k in range(8)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_minimize_parameter_sweep",
        divisible=True,
        why="each minimisation starts from the same x0 and uses its own a",
        needs="scipy",
        source="""
from scipy import optimize

def f(a_values):
    best = {}
    for a in a_values:
        res = optimize.minimize(lambda x: (x[0] - a) ** 2 + 0.1 * x[0] ** 4, x0=[0.0])
        best[a] = round(float(res.x[0]), 5)
    return best

ARGS = lambda: ([0.5 * k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_butter_filtfilt_each_signal",
        divisible=True,
        why="the filter is designed once and only read; each signal is filtered alone",
        needs="scipy",
        source="""
import numpy as np
from scipy import signal

def f(signals):
    b, a = signal.butter(4, 0.2)
    filtered = []
    for s in signals:
        filtered.append(signal.filtfilt(b, a, s)[:5].round(8).tolist())
    return filtered

ARGS = lambda: ([np.sin(np.arange(100) * 0.05 * (k + 1)) + np.cos(np.arange(100) * 2.5) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_quad_per_parameter",
        divisible=True,
        why="each integral depends only on its k",
        needs="scipy",
        source="""
import numpy as np
from scipy import integrate

def f(ks):
    values = []
    for k in ks:
        val, err = integrate.quad(lambda x: np.exp(-k * x ** 2), 0, np.inf)
        values.append(round(val, 10))
    return values

ARGS = lambda: ([0.5 + 0.25 * k for k in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_solve_ivp_per_initial_condition",
        divisible=True,
        why="each solve starts from its own initial condition",
        needs="scipy",
        source="""
import numpy as np
from scipy.integrate import solve_ivp

def lotka_volterra(t, z, a, b, c, d):
    x, y = z
    return [a * x - b * x * y, -c * y + d * x * y]

def f(initial_conditions):
    finals = []
    for x0, y0 in initial_conditions:
        sol = solve_ivp(lotka_volterra, (0, 5), [x0, y0], args=(1.5, 1.0, 3.0, 1.0), t_eval=[5.0], rtol=1e-8)
        finals.append(np.round(sol.y[:, -1], 5).tolist())
    return finals

ARGS = lambda: ([(1.0 + 0.2 * k, 1.0) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_interp1d_per_curve",
        divisible=True,
        why="each interpolator is built from its own curve",
        needs="scipy",
        source="""
import numpy as np
from scipy.interpolate import interp1d

def f(curves, x_new):
    values = []
    for x, y in curves:
        fn = interp1d(x, y, kind="cubic")
        values.append(round(float(fn(x_new)), 8))
    return values

def _curves():
    x = np.linspace(0, 1, 11)
    return [(x, np.sin((k + 1) * x)) for k in range(10)]

ARGS = lambda: (_curves(), 0.55)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_kdtree_query_batches",
        divisible=True,
        why="the tree is built once and only queried",
        needs="scipy",
        source="""
import numpy as np
from scipy.spatial import cKDTree

def f(points, query_batches):
    tree = cKDTree(points)
    neighbours = []
    for q in query_batches:
        d, idx = tree.query(q, k=3)
        neighbours.append(idx.tolist())
    return neighbours

def _args():
    grid = np.stack(np.meshgrid(np.arange(6.0), np.arange(6.0)), axis=-1).reshape(-1, 2)
    queries = [np.array([[0.1 * k, 0.37 * k], [5.0 - 0.3 * k, 0.21 + 0.4 * k]]) for k in range(10)]
    return grid, queries

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_pearsonr_dict_items",
        divisible=True,
        why="each correlation uses only its own pair",
        needs="scipy",
        source="""
import numpy as np
from scipy.stats import pearsonr

def f(pairs):
    correlations = {}
    for name, (x, y) in pairs.items():
        r, p = pearsonr(x, y)
        correlations[name] = (round(float(r), 8), round(float(p), 8))
    return correlations

def _pairs():
    x = np.arange(30, dtype=float)
    return {f"region_{k}": (x, x * (k - 4) + 10 * np.sin(x * (k + 1))) for k in range(10)}

ARGS = lambda: (_pairs(),)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_lu_determinant_per_matrix",
        divisible=True,
        why="each determinant comes from its own LU factorisation",
        needs="scipy",
        source="""
import numpy as np
from scipy import linalg

def f(mats):
    dets = []
    for M in mats:
        P, L, U = linalg.lu(M)
        sign = round(linalg.det(P))
        dets.append(round(float(sign * np.prod(np.diag(U))), 6))
    return dets

ARGS = lambda: ([np.eye(4) * (k + 1) + np.arange(16).reshape(4, 4) * 0.1 for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_find_peaks_comprehension",
        divisible=True,
        why="each peak count depends only on its trace",
        needs="scipy",
        source="""
import numpy as np
from scipy.signal import find_peaks

def f(traces):
    counts = [len(find_peaks(s, height=0.5)[0]) for s in traces]
    return counts

ARGS = lambda: ([np.sin(np.linspace(0, 2 * np.pi * (k + 1), 400)) for k in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_norm_ppf_dict_comprehension",
        divisible=True,
        why="each critical value depends only on its alpha",
        needs="scipy",
        source="""
from scipy import stats

def f(alphas):
    critical = {alpha: round(float(stats.norm.ppf(1 - alpha / 2)), 10) for alpha in alphas}
    return critical

ARGS = lambda: ([0.2, 0.1, 0.05, 0.025, 0.01, 0.005, 0.001, 0.0005, 0.0001],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_rvs_random_state_per_item",
        divisible=True,
        why="each draw passes random_state=i",
        needs="scipy",
        source="""
from scipy import stats

def f(n):
    means = []
    for i in range(n):
        x = stats.norm.rvs(loc=1.0, scale=2.0, size=30, random_state=i)
        means.append(float(x.mean()))
    return means

ARGS = lambda: (14,)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_brentq_root_per_parameter",
        divisible=True,
        why="each root is bracketed on the same fixed interval",
        needs="scipy",
        source="""
from scipy.optimize import brentq

def f(cs):
    roots = []
    for c in cs:
        roots.append(round(brentq(lambda x: x ** 3 + x - c, 0, 10), 10))
    return roots

ARGS = lambda: ([1.0 + 2.5 * k for k in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_welch_psd_save_per_channel",
        divisible=True,
        why="each channel's spectrum is saved to its own file",
        needs="scipy",
        source="""
import os
import numpy as np
from scipy import signal

OUT = "out_scipy_welch_psd_save_per_channel"

def f(eeg, fs):
    os.makedirs(OUT, exist_ok=True)
    peaks = []
    for ch in range(eeg.shape[0]):
        freqs, psd = signal.welch(eeg[ch], fs=fs, nperseg=64)
        np.save(os.path.join(OUT, f"ch{ch:02d}.npy"), psd)
        peaks.append(float(freqs[np.argmax(psd)]))
    return peaks

def _args():
    t = np.arange(256) / 128.0
    eeg = np.stack([np.sin(2 * np.pi * (4 + 2 * k) * t) for k in range(10)])
    return eeg, 128.0

ARGS = _args

def observe():
    out = []
    for name in sorted(os.listdir(OUT)):
        out.append((name, np.load(os.path.join(OUT, name)).round(8).tolist()[:3]))
    return out
""",
    ),
    Loop(
        name="scipy_expm_into_columns",
        divisible=True,
        why="each time point fills its own column from the same generator matrix",
        needs="scipy",
        source="""
import numpy as np
from scipy.linalg import expm

def f(Q, p0, times):
    probs = np.zeros((len(p0), len(times)))
    for i, t in enumerate(times):
        probs[:, i] = p0 @ expm(Q * t)
    return probs.round(8)

ARGS = lambda: (
    np.array([[-0.5, 0.3, 0.2], [0.1, -0.4, 0.3], [0.2, 0.2, -0.4]]),
    np.array([1.0, 0.0, 0.0]),
    np.linspace(0, 10, 11),
)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_spline_smoothing_sweep",
        divisible=True,
        why="each smoothing factor fits its own spline to the same data",
        needs="scipy",
        source="""
import numpy as np
from scipy.interpolate import UnivariateSpline

def f(x, y, s_values):
    residuals = []
    for s in s_values:
        spl = UnivariateSpline(x, y, s=s)
        residuals.append(round(float(spl.get_residual()), 6))
    return residuals

def _args():
    x = np.linspace(0, 10, 50)
    y = np.sin(x) + 0.2 * np.cos(7 * x)
    return x, y, [0.5 * k for k in range(1, 11)]

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_mannwhitney_print_results",
        divisible=True,
        why="printing is output; each test uses only its own pair of groups",
        needs="scipy",
        source="""
import numpy as np
from scipy.stats import mannwhitneyu

def f(control, treatments):
    pvals = []
    for name, treated in treatments:
        stat, p = mannwhitneyu(control, treated, alternative="two-sided")
        print(f"{name}: U={stat:.1f}, p={p:.4g}")
        pvals.append(round(float(p), 10))
    return pvals

ARGS = lambda: (np.arange(15, dtype=float), [(f"dose_{k}", np.arange(15, dtype=float) + 0.7 * k) for k in range(10)])
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_least_squares_per_subject",
        divisible=True,
        why="each subject's fit uses only that subject's data",
        needs="scipy",
        source="""
import numpy as np
from scipy.optimize import least_squares

def residuals(params, x, y):
    slope, intercept = params
    return slope * x + intercept - y

def f(subjects):
    fits = {}
    for subject_id, (x, y) in subjects.items():
        res = least_squares(residuals, x0=[1.0, 0.0], args=(x, y))
        fits[subject_id] = np.round(res.x, 6).tolist()
    return fits

def _subjects():
    x = np.linspace(0, 5, 20)
    return {f"sub-{k:02d}": (x, (0.5 + k) * x - k + 0.1 * np.sin(3 * x)) for k in range(10)}

ARGS = lambda: (_subjects(),)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_trapezoid_per_row",
        divisible=True,
        why="each row is integrated into its own slot",
        needs="scipy",
        source="""
import numpy as np
from scipy import integrate

def f(Y, x):
    areas = np.zeros(Y.shape[0])
    for i in range(Y.shape[0]):
        areas[i] = integrate.trapezoid(Y[i], x)
    return areas.round(10).tolist()

def _args():
    x = np.linspace(0, np.pi, 50)
    return np.stack([np.sin(x) * (k + 1) for k in range(10)]), x

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_convex_hull_area_per_cloud",
        divisible=True,
        why="each point cloud is drawn from its own default_rng(seed + i)",
        needs="scipy",
        source="""
import numpy as np
from scipy.spatial import ConvexHull

SEED = 2024

def f(n_clouds, n_points):
    areas = []
    for i in range(n_clouds):
        rng = np.random.default_rng(SEED + i)
        pts = rng.normal(size=(n_points, 2))
        hull = ConvexHull(pts)
        areas.append(round(float(hull.volume), 8))
    return areas

ARGS = lambda: (12, 40)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_lfilter_zi_reset_per_signal",
        divisible=True,
        why="the initial state is recomputed from each signal's first sample",
        needs="scipy",
        source="""
import numpy as np
from scipy import signal

def f(signals):
    b, a = signal.butter(2, 0.1)
    zi = signal.lfilter_zi(b, a)
    outputs = []
    for s in signals:
        y, _ = signal.lfilter(b, a, s, zi=zi * s[0])
        outputs.append(y[-3:].round(8).tolist())
    return outputs

ARGS = lambda: ([np.cos(np.arange(60) * 0.2) + k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_class_experiment_per_condition",
        divisible=True,
        why="the analyser keeps no state; each condition is analysed alone",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

class Experiment:
    def __init__(self, baseline):
        self.baseline = baseline

    def analyze(self, sample):
        t, p = stats.ttest_ind(sample, self.baseline)
        d = (sample.mean() - self.baseline.mean()) / np.sqrt((sample.var(ddof=1) + self.baseline.var(ddof=1)) / 2)
        return {"t": round(float(t), 8), "p": round(float(p), 8), "d": round(float(d), 8)}

def f(baseline, conditions):
    exp = Experiment(baseline)
    report = {}
    for cond, sample in conditions.items():
        report[cond] = exp.analyze(sample)
    return report

ARGS = lambda: (
    np.sin(np.arange(25, dtype=float)),
    {f"cond_{k}": np.sin(np.arange(25, dtype=float) * 1.1) + 0.1 * k for k in range(10)},
)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_entropy_with_errstate",
        divisible=True,
        why="each entropy depends only on its distribution",
        needs="scipy",
        source="""
import numpy as np
from scipy.stats import entropy

def f(counts):
    ents = []
    for c in counts:
        with np.errstate(divide="ignore", invalid="ignore"):
            p = c / c.sum()
        ents.append(round(float(entropy(p, base=2)), 10))
    return ents

ARGS = lambda: ([np.array([k, 1, 0, 2 * k + 1], dtype=float) for k in range(10)],)
observe = lambda: None
""",
    ),
    # ------------------------------------------------------------------
    # scipy, not divisible
    # ------------------------------------------------------------------
    Loop(
        name="scipy_shared_randomstate_rvs",
        divisible=False,
        why="one RandomState made before the loop is drawn from in every iteration",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

def f(n_sims):
    rs = np.random.RandomState(0)
    pvals = []
    for i in range(n_sims):
        a = stats.norm.rvs(size=20, random_state=rs)
        b = stats.norm.rvs(loc=0.5, size=20, random_state=rs)
        pvals.append(round(float(stats.ttest_ind(a, b).pvalue), 10))
    return pvals

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_lfilter_streaming_state",
        divisible=False,
        why="the filter state zi carries from one chunk to the next",
        needs="scipy",
        source="""
import numpy as np
from scipy import signal

def f(chunks):
    b, a = signal.butter(3, 0.15)
    zi = np.zeros(max(len(a), len(b)) - 1)
    out = []
    for chunk in chunks:
        y, zi = signal.lfilter(b, a, chunk, zi=zi)
        out.append(y.round(8).tolist()[-2:])
    return out

ARGS = lambda: ([np.sin(np.arange(k * 20, (k + 1) * 20) * 0.3) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_minimize_warm_start",
        divisible=False,
        why="each minimisation starts from the previous solution",
        needs="scipy",
        source="""
import numpy as np
from scipy.optimize import minimize

def f(lambdas):
    x0 = np.array([2.0, -2.0])
    path = []
    for lam in lambdas:
        res = minimize(lambda w: (w[0] - 1) ** 2 + (w[1] + 0.5) ** 2 + lam * (w ** 2).sum(), x0, method="BFGS")
        x0 = res.x
        path.append(np.round(res.x, 6).tolist())
    return path

ARGS = lambda: ([0.1 * k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_piecewise_ode_segments",
        divisible=False,
        why="each segment starts from the state the previous segment ended in",
        needs="scipy",
        source="""
import numpy as np
from scipy.integrate import solve_ivp

def damped(t, y, u):
    return [y[1], -0.5 * y[1] - 4.0 * y[0] + u]

def f(controls, dt):
    y = [1.0, 0.0]
    states = []
    for k, u in enumerate(controls):
        sol = solve_ivp(damped, (k * dt, (k + 1) * dt), y, args=(u,), rtol=1e-8, atol=1e-10)
        y = sol.y[:, -1].tolist()
        states.append([round(v, 6) for v in y])
    return states

ARGS = lambda: ([0.0, 1.0, 1.0, 0.0, -1.0, -1.0, 0.0, 0.5, 0.5, 0.0], 0.5)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_sequential_beta_update",
        divisible=False,
        why="each batch updates the posterior the previous batch left",
        needs="scipy",
        source="""
from scipy import stats

def f(batches, a0, b0):
    a, b = a0, b0
    summaries = []
    for successes, trials in batches:
        a += successes
        b += trials - successes
        lo, hi = stats.beta.interval(0.95, a, b)
        summaries.append((a, b, round(float(lo), 8), round(float(hi), 8)))
    return summaries

ARGS = lambda: ([(3, 10), (5, 10), (2, 10), (7, 10), (4, 10), (6, 10), (5, 10), (8, 10), (1, 10), (5, 10)], 1, 1)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_kdtree_growing_point_set",
        divisible=False,
        why="each new point is compared with the points earlier iterations accepted",
        needs="scipy",
        source="""
import numpy as np
from scipy.spatial import cKDTree

def f(candidates, min_dist):
    accepted = [candidates[0]]
    flags = []
    for p in candidates[1:]:
        tree = cKDTree(np.array(accepted))
        d, _ = tree.query(p)
        ok = bool(d >= min_dist)
        if ok:
            accepted.append(p)
        flags.append(ok)
    return flags, len(accepted)

ARGS = lambda: ([np.array([np.cos(1.7 * k) * k * 0.1, np.sin(2.3 * k) * k * 0.1]) for k in range(20)], 0.3)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_global_seed_then_rvs",
        divisible=False,
        why="the global NumPy state seeded once is drawn from by every rvs call",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

def f(n):
    np.random.seed(42)
    medians = []
    for i in range(n):
        x = stats.expon.rvs(scale=1.0 + i, size=25)
        medians.append(float(np.median(x)))
    return medians

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_curve_fit_p0_from_previous",
        divisible=False,
        why="each fit's starting guess is the previous fit's parameters",
        needs="scipy",
        source="""
import numpy as np
from scipy.optimize import curve_fit

def gaussian(x, amp, mu, sigma):
    return amp * np.exp(-((x - mu) ** 2) / (2 * sigma ** 2))

def f(x, spectra):
    p0 = [1.0, 0.0, 1.0]
    fits = []
    for y in spectra:
        popt, _ = curve_fit(gaussian, x, y, p0=p0)
        p0 = popt
        fits.append(np.round(popt, 5).tolist())
    return fits

def _args():
    x = np.linspace(-5, 5, 60)
    spectra = [(1 + 0.1 * k) * np.exp(-((x - 0.2 * k) ** 2) / (2 * (1 + 0.05 * k) ** 2)) for k in range(10)]
    return x, spectra

ARGS = _args
observe = lambda: None
""",
    ),
    Loop(
        name="scipy_append_results_file",
        divisible=False,
        why="every test appends its line to one shared results file",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

PATH = "out_scipy_append_results_file.tsv"

def f(groups):
    with open(PATH, "w") as fh:
        fh.write("group\\tW\\tp\\n")
    for name, x in groups:
        w, p = stats.shapiro(x)
        with open(PATH, "a") as fh:
            fh.write(f"{name}\\t{w:.6f}\\t{p:.6f}\\n")
    return len(groups)

ARGS = lambda: ([(f"g{k}", np.sin(np.arange(20, dtype=float) * (k + 1) * 0.37)) for k in range(10)],)

def observe():
    with open(PATH) as fh:
        return fh.read()
""",
    ),
    Loop(
        name="scipy_interpolator_cache",
        divisible=False,
        why="the module cache an iteration reads was filled by an earlier iteration",
        needs="scipy",
        source="""
import numpy as np
from scipy.interpolate import CubicSpline

TABLES = {
    "low": (np.linspace(0, 1, 6), np.linspace(0, 1, 6) ** 2),
    "high": (np.linspace(0, 1, 6), np.sqrt(np.linspace(0, 1, 6))),
}
CACHE = {}

def f(requests):
    values = []
    for table, x in requests:
        if table not in CACHE:
            CACHE[table] = CubicSpline(*TABLES[table])
        values.append(round(float(CACHE[table](x)), 10))
    return values

ARGS = lambda: ([("low" if k % 3 else "high", 0.05 + 0.09 * k) for k in range(10)],)
observe = lambda: sorted(CACHE)
""",
    ),
    Loop(
        name="scipy_metropolis_chain",
        divisible=False,
        why="each step proposes from the chain's current state",
        needs="scipy",
        source="""
import numpy as np
from scipy import stats

def f(n_steps, seed):
    rng = np.random.default_rng(seed)
    x = 0.0
    chain = []
    for step in range(n_steps):
        prop = x + rng.normal(scale=0.8)
        log_ratio = stats.norm.logpdf(prop, 2.0, 1.0) - stats.norm.logpdf(x, 2.0, 1.0)
        if np.log(rng.random()) < log_ratio:
            x = prop
        chain.append(round(float(x), 10))
    return chain

ARGS = lambda: (30, 99)
observe = lambda: None
""",
    ),
]
