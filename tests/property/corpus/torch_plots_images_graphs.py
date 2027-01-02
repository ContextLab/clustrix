"""Corpus loops using torch, matplotlib, PIL, networkx and sympy, written the
way tutorials and notebooks write them (see tests/property/loop_corpus.py)."""

from tests.property.loop_corpus import Loop

TORCH = [
    Loop(
        name="torch_eval_batches_no_grad",
        divisible=True,
        why="the model is only read; each batch's predictions depend on that batch",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(0)
model = nn.Sequential(nn.Linear(4, 8), nn.ReLU(), nn.Linear(8, 3))
model.eval()

def f(batches):
    preds = []
    for batch in batches:
        with torch.no_grad():
            logits = model(batch)
        preds.append(logits.argmax(dim=1).tolist())
    return preds

def _batches():
    g = torch.Generator().manual_seed(1)
    return [torch.randn(5, 4, generator=g) for _ in range(10)]

ARGS = lambda: (_batches(),)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_per_seed_tiny_training",
        divisible=True,
        why="each seed reseeds the global generator and trains its own model",
        needs="torch",
        source="""
import torch
import torch.nn as nn

X = torch.linspace(-1, 1, 16).unsqueeze(1)
Y = 3 * X + 0.5

def f(seeds):
    final_losses = {}
    for seed in seeds:
        torch.manual_seed(seed)
        model = nn.Linear(1, 1)
        opt = torch.optim.SGD(model.parameters(), lr=0.1)
        for step in range(5):
            opt.zero_grad()
            loss = ((model(X) - Y) ** 2).mean()
            loss.backward()
            opt.step()
        final_losses[seed] = round(loss.item(), 6)
    return final_losses

ARGS = lambda: (list(range(10)),)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_epoch_training_loop",
        divisible=False,
        why="optimizer.step changes the weights every later epoch trains from",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(0)
model = nn.Linear(3, 1)
optimizer = torch.optim.SGD(model.parameters(), lr=0.05)
loss_fn = nn.MSELoss()
X = torch.arange(24, dtype=torch.float32).reshape(8, 3) / 10
y = X.sum(dim=1, keepdim=True)

def f(epochs):
    history = []
    for epoch in range(epochs):
        optimizer.zero_grad()
        loss = loss_fn(model(X), y)
        loss.backward()
        optimizer.step()
        history.append(round(loss.item(), 6))
    return history

ARGS = lambda: (12,)
observe = lambda: [round(v, 6) for v in model.weight.flatten().tolist()]
""",
    ),
    Loop(
        name="torch_feature_extraction_per_sample",
        divisible=True,
        why="a fixed encoder is applied to each sample on its own",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(3)
encoder = nn.Sequential(nn.Conv2d(1, 2, 3), nn.ReLU(), nn.AdaptiveAvgPool2d(1))

@torch.no_grad()
def embed(x):
    return encoder(x.unsqueeze(0)).flatten()

def f(samples):
    features = {}
    for i, x in enumerate(samples):
        features[i] = [round(v, 6) for v in embed(x).tolist()]
    return features

def _samples():
    g = torch.Generator().manual_seed(7)
    return [torch.rand(1, 6, 6, generator=g) for _ in range(9)]

ARGS = lambda: (_samples(),)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_rand_unseeded_noise",
        divisible=False,
        why="torch.rand draws from the global generator seeded once before the loop",
        needs="torch",
        source="""
import torch

def f(values):
    torch.manual_seed(0)
    noisy = []
    for v in values:
        noise = torch.rand(3)
        noisy.append(round((v + noise).sum().item(), 6))
    return noisy

ARGS = lambda: ([float(k) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_generator_per_item",
        divisible=True,
        why="each item draws from its own Generator seeded from the item",
        needs="torch",
        source="""
import torch

def f(n):
    means = []
    for i in range(n):
        g = torch.Generator().manual_seed(i)
        sample = torch.randn(4, generator=g)
        means.append(round(sample.mean().item(), 6))
    return means

ARGS = lambda: (12,)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_inplace_running_buffer",
        divisible=False,
        why="add_ on a buffer made outside the loop; each snapshot reads earlier adds",
        needs="torch",
        source="""
import torch

BUFFER = torch.zeros(4)

def f(rows):
    snapshots = []
    for row in rows:
        BUFFER.add_(row)
        snapshots.append(BUFFER.clone().tolist())
    return snapshots

ARGS = lambda: ([torch.full((4,), float(k)) for k in range(10)],)
observe = lambda: BUFFER.tolist()
""",
    ),
    Loop(
        name="torch_inplace_normalize_each_row",
        divisible=True,
        why="each iteration reads and rewrites only its own row of the tensor",
        needs="torch",
        source="""
import torch

DATA = torch.arange(1, 41, dtype=torch.float32).reshape(10, 4)

def f(n_rows):
    for i in range(n_rows):
        DATA[i] = DATA[i] / DATA[i].norm()
    return [round(v, 6) for v in DATA.sum(dim=1).tolist()]

ARGS = lambda: (10,)
observe = lambda: [[round(v, 6) for v in r] for r in DATA.tolist()]
""",
    ),
    Loop(
        name="torch_loss_ema_smoothing",
        divisible=False,
        why="the smoothed loss carries the previous iteration's value",
        needs="torch",
        source="""
import torch

def f(losses):
    ema = None
    smoothed = []
    for loss in losses:
        value = loss.item()
        ema = value if ema is None else 0.9 * ema + 0.1 * value
        smoothed.append(round(ema, 6))
    return smoothed

ARGS = lambda: ([torch.tensor(1.0 / (k + 1)) for k in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_accuracy_totals",
        divisible=True,
        why="correct and total are += sums of per-batch counts",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(5)
classifier = nn.Linear(6, 4)

def f(loader):
    correct = 0
    total = 0
    for inputs, labels in loader:
        with torch.no_grad():
            outputs = classifier(inputs)
        _, predicted = torch.max(outputs, 1)
        total += labels.size(0)
        correct += (predicted == labels).sum().item()
    return correct, total, round(100 * correct / total, 4)

def _loader():
    g = torch.Generator().manual_seed(2)
    return [
        (torch.randn(8, 6, generator=g), torch.randint(0, 4, (8,), generator=g))
        for _ in range(10)
    ]

ARGS = lambda: (_loader(),)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_dropout_train_mode",
        divisible=False,
        why="dropout in train mode draws masks from the global generator seeded once",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(0)
net = nn.Sequential(nn.Linear(5, 5), nn.Dropout(p=0.5), nn.Linear(5, 1))
net.train()

def f(batches):
    outs = []
    for batch in batches:
        outs.append([round(v, 6) for v in net(batch).detach().flatten().tolist()])
    return outs

ARGS = lambda: ([torch.ones(2, 5) * k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_per_sample_gradients",
        divisible=True,
        why="each sample clears the gradient before its own backward pass",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(1)
model = nn.Linear(3, 1)

def f(xs, ys):
    grads = []
    for x, y in zip(xs, ys):
        model.zero_grad()
        loss = (model(x) - y).pow(2).sum()
        loss.backward()
        grads.append([round(v, 6) for v in model.weight.grad.flatten().tolist()])
    return grads

def _data():
    g = torch.Generator().manual_seed(4)
    xs = [torch.randn(3, generator=g) for _ in range(10)]
    ys = [torch.randn(1, generator=g) for _ in range(10)]
    return xs, ys

ARGS = _data
observe = lambda: [round(v, 6) for v in model.weight.grad.flatten().tolist()]
""",
    ),
    Loop(
        name="torch_softmax_comprehension",
        divisible=True,
        why="each row's softmax depends only on the row",
        needs="torch",
        source="""
import torch

def f(logits):
    probs = [[round(p, 6) for p in torch.softmax(row, dim=0).tolist()] for row in logits]
    return probs

ARGS = lambda: ([torch.arange(4, dtype=torch.float32) * k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_conv_filter_bank",
        divisible=True,
        why="each kernel's response is computed from the fixed image",
        needs="torch",
        source="""
import torch
import torch.nn.functional as F

IMAGE = torch.arange(64, dtype=torch.float32).reshape(1, 1, 8, 8) / 64

def f(kernels):
    responses = {}
    for k, kernel in enumerate(kernels):
        out = F.conv2d(IMAGE, kernel.view(1, 1, 3, 3), padding=1)
        responses[f"k{k}"] = round(out.abs().mean().item(), 6)
    return responses

def _kernels():
    g = torch.Generator().manual_seed(9)
    return [torch.randn(3, 3, generator=g) for _ in range(8)]

ARGS = lambda: (_kernels(),)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_manual_gradient_descent",
        divisible=False,
        why="x is updated in place each step and the next step starts from it",
        needs="torch",
        source="""
import torch

def f(steps, lr):
    x = torch.tensor([3.0], requires_grad=True)
    path = []
    for step in range(steps):
        y = (x - 1) ** 2
        y.backward()
        with torch.no_grad():
            x -= lr * x.grad
        x.grad.zero_()
        path.append(round(x.item(), 6))
    return path

ARGS = lambda: (15, 0.1)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_lr_scheduler_steps",
        divisible=False,
        why="scheduler.step changes the learning rate every later epoch reads",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(0)
model = nn.Linear(2, 1)
opt = torch.optim.SGD(model.parameters(), lr=1.0)
scheduler = torch.optim.lr_scheduler.StepLR(opt, step_size=2, gamma=0.5)

def f(epochs):
    lrs = []
    for epoch in range(epochs):
        lrs.append(scheduler.get_last_lr()[0])
        opt.step()
        scheduler.step()
    return lrs

ARGS = lambda: (10,)
observe = lambda: scheduler.get_last_lr()
""",
    ),
    Loop(
        name="torch_save_checkpoint_per_seed",
        divisible=True,
        why="each seed builds its own model and saves it to its own file",
        needs="torch",
        source="""
import os
import torch
import torch.nn as nn

OUT = "out_torch_save_checkpoint_per_seed"

def f(seeds):
    os.makedirs(OUT, exist_ok=True)
    names = []
    for seed in seeds:
        torch.manual_seed(seed)
        m = nn.Linear(2, 2)
        path = os.path.join(OUT, f"model_{seed}.pt")
        torch.save(m.state_dict(), path)
        names.append(os.path.basename(path))
    return names

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        state = torch.load(os.path.join(OUT, name), weights_only=True)
        out[name] = [round(v, 6) for v in state["weight"].flatten().tolist()]
    return out

ARGS = lambda: (list(range(8)),)
""",
    ),
    Loop(
        name="torch_running_metric_tracker",
        divisible=False,
        why="the logged running mean reads the tracker's sums from earlier batches",
        needs="torch",
        source="""
import torch

class MeanMetric:
    def __init__(self):
        self.total = 0.0
        self.count = 0

    def update(self, values):
        self.total += values.sum().item()
        self.count += values.numel()

    def compute(self):
        return self.total / self.count

def f(batches):
    metric = MeanMetric()
    log = []
    for i, batch in enumerate(batches):
        metric.update(batch)
        log.append((i, round(metric.compute(), 6)))
    return log

ARGS = lambda: ([torch.arange(k, k + 4, dtype=torch.float32) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_print_batch_loss",
        divisible=True,
        why="each batch's loss is computed and printed on its own",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(2)
model = nn.Linear(4, 1)
criterion = nn.MSELoss()

def f(batches):
    losses = []
    for i, (x, y) in enumerate(batches):
        with torch.no_grad():
            loss = criterion(model(x), y)
        print(f"batch {i}: loss {loss.item():.4f}")
        losses.append(round(loss.item(), 6))
    return losses

def _batches():
    g = torch.Generator().manual_seed(6)
    return [(torch.randn(3, 4, generator=g), torch.randn(3, 1, generator=g)) for _ in range(10)]

ARGS = lambda: (_batches(),)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_collect_then_cat",
        divisible=True,
        why="outputs are appended per input and concatenated after the loop",
        needs="torch",
        source="""
import torch
import torch.nn as nn

torch.manual_seed(8)
head = nn.Linear(3, 2)

def f(chunks):
    outs = []
    for chunk in chunks:
        outs.append(head(chunk).detach())
    stacked = torch.cat(outs)
    return [[round(v, 6) for v in r] for r in stacked.tolist()]

ARGS = lambda: ([torch.full((2, 3), float(k)) for k in range(9)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_random_crop_global_rng",
        divisible=False,
        why="torch.randint draws crop offsets from the global generator seeded once",
        needs="torch",
        source="""
import torch

def f(images):
    torch.manual_seed(42)
    crops = []
    for img in images:
        top = torch.randint(0, 4, (1,)).item()
        left = torch.randint(0, 4, (1,)).item()
        crops.append(round(img[top:top + 4, left:left + 4].sum().item(), 4))
    return crops

ARGS = lambda: ([torch.arange(64, dtype=torch.float32).reshape(8, 8) + k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_seeded_augment_per_index",
        divisible=True,
        why="the global generator is reseeded from the index before each draw",
        needs="torch",
        source="""
import torch

BASE_SEED = 1000

def f(images):
    augmented = []
    for idx, img in enumerate(images):
        torch.manual_seed(BASE_SEED + idx)
        if torch.rand(1).item() > 0.5:
            img = torch.flip(img, dims=[1])
        jitter = torch.randn_like(img) * 0.01
        augmented.append(round((img + jitter).sum().item(), 5))
    return augmented

ARGS = lambda: ([torch.arange(16, dtype=torch.float32).reshape(4, 4) * k for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_kfold_fresh_model",
        divisible=True,
        why="each fold seeds and trains its own model on its own split",
        needs="torch",
        source="""
import torch
import torch.nn as nn

CONFIG = {"lr": 0.1, "steps": 4, "k": 8}
X = torch.linspace(0, 1, 32).unsqueeze(1)
Y = torch.sin(3 * X)

def make_model():
    return nn.Sequential(nn.Linear(1, 4), nn.Tanh(), nn.Linear(4, 1))

def train(model, x, y):
    opt = torch.optim.SGD(model.parameters(), lr=CONFIG["lr"])
    for _ in range(CONFIG["steps"]):
        opt.zero_grad()
        loss = ((model(x) - y) ** 2).mean()
        loss.backward()
        opt.step()
    return model

def f():
    scores = []
    for fold in range(CONFIG["k"]):
        torch.manual_seed(fold)
        mask = torch.arange(32) % CONFIG["k"] == fold
        model = train(make_model(), X[~mask], Y[~mask])
        with torch.no_grad():
            val = ((model(X[mask]) - Y[mask]) ** 2).mean().item()
        scores.append(round(val, 6))
    return scores

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Loop(
        name="torch_best_epoch_global",
        divisible=False,
        why="each epoch compares against the best loss an earlier epoch recorded",
        needs="torch",
        source="""
import math
import torch

BEST = {"loss": math.inf, "epoch": -1}

def f(val_losses):
    improved = []
    for epoch, loss in enumerate(val_losses):
        value = loss.item()
        if value < BEST["loss"]:
            BEST["loss"] = value
            BEST["epoch"] = epoch
            improved.append(epoch)
    return improved

ARGS = lambda: ([torch.tensor(v) for v in [5.0, 4.0, 4.5, 3.0, 3.5, 2.0, 2.5, 2.2, 1.0, 1.5]],)
observe = lambda: dict(BEST)
""",
    ),
    Loop(
        name="torch_early_stopping_patience",
        divisible=False,
        why="training state, best loss and patience counter carry across epochs; may break",
        needs="torch",
        source="""
import torch
import torch.nn as nn

def f(max_epochs, patience):
    torch.manual_seed(0)
    model = nn.Linear(2, 1)
    opt = torch.optim.SGD(model.parameters(), lr=0.5)
    x = torch.tensor([[0.0, 1.0], [1.0, 0.0], [1.0, 1.0], [0.0, 0.0]])
    y = torch.tensor([[1.0], [1.0], [0.0], [0.0]])
    best = float("inf")
    wait = 0
    history = []
    for epoch in range(max_epochs):
        opt.zero_grad()
        loss = ((model(x) - y) ** 2).mean()
        loss.backward()
        opt.step()
        history.append(round(loss.item(), 6))
        if loss.item() < best - 1e-4:
            best = loss.item()
            wait = 0
        else:
            wait += 1
        if wait >= patience:
            break
    return history

ARGS = lambda: (40, 3)
observe = lambda: None
""",
    ),
    Loop(
        name="torch_hparam_grid_nested",
        divisible=True,
        why="each (lr, wd) pair reseeds and trains its own model",
        needs="torch",
        source="""
import torch
import torch.nn as nn

X = torch.linspace(-1, 1, 10).unsqueeze(1)
Y = 2 * X

def f(lrs, wds):
    results = {}
    for lr in lrs:
        for wd in wds:
            torch.manual_seed(0)
            model = nn.Linear(1, 1)
            opt = torch.optim.SGD(model.parameters(), lr=lr, weight_decay=wd)
            for _ in range(3):
                opt.zero_grad()
                loss = ((model(X) - Y) ** 2).mean()
                loss.backward()
                opt.step()
            results[(lr, wd)] = round(loss.item(), 6)
    return results

ARGS = lambda: ([0.01, 0.05, 0.1, 0.2], [0.0, 0.01])
observe = lambda: None
""",
    ),
    Loop(
        name="torch_batchnorm_running_stats",
        divisible=False,
        why="batchnorm in train mode updates running_mean from every batch in order",
        needs="torch",
        source="""
import torch
import torch.nn as nn

bn = nn.BatchNorm1d(3)
bn.train()

def f(batches):
    means = []
    for batch in batches:
        bn(batch)
        means.append([round(v, 6) for v in bn.running_mean.tolist()])
    return means

ARGS = lambda: ([torch.arange(12, dtype=torch.float32).reshape(4, 3) * k for k in range(10)],)
observe = lambda: [round(v, 6) for v in bn.running_mean.tolist()]
""",
    ),
    Loop(
        name="torch_skip_empty_batches",
        divisible=True,
        why="each batch's mean depends only on the batch; empty ones are skipped",
        needs="torch",
        source="""
import torch

def f(batches):
    means = []
    for b in batches:
        if b.numel() == 0:
            continue
        means.append(round(b.mean().item(), 6))
    return means

ARGS = lambda: ([torch.arange(k % 3 and k, dtype=torch.float32) for k in range(12)],)
observe = lambda: None
""",
    ),
]

MPL = [
    Loop(
        name="mpl_one_figure_per_item_savefig",
        divisible=True,
        why="each item gets its own figure, saved to its own file and closed",
        needs="matplotlib",
        source="""
import hashlib
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT = "out_mpl_one_figure_per_item_savefig"

def f(series):
    os.makedirs(OUT, exist_ok=True)
    for i, s in enumerate(series):
        fig, ax = plt.subplots(figsize=(2, 2))
        ax.plot(s)
        ax.set_title(f"series {i}")
        fig.savefig(f"{OUT}/{i}.png", dpi=30, metadata={"Software": None})
        plt.close(fig)
    return len(series)

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        with open(os.path.join(OUT, name), "rb") as fh:
            out[name] = hashlib.sha256(fh.read()).hexdigest()
    return out

ARGS = lambda: ([[k * j for j in range(5)] for k in range(8)],)
""",
    ),
    Loop(
        name="mpl_plot_all_on_current_figure",
        divisible=False,
        why="every item is drawn onto the one current pyplot figure saved after the loop",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(series):
    plt.figure(figsize=(3, 2))
    for name, ys in series.items():
        plt.plot(ys, label=name)
    plt.legend()
    plt.savefig("out_mpl_plot_all_on_current_figure.png", dpi=30, metadata={"Software": None})
    n_lines = len(plt.gca().get_lines())
    plt.close()
    return n_lines

def observe():
    import matplotlib.image as mpimg
    img = mpimg.imread("out_mpl_plot_all_on_current_figure.png")
    return (img.shape, round(float(img.sum()), 3))

ARGS = lambda: ({f"run{k}": [k + j * 0.5 for j in range(6)] for k in range(8)},)
""",
    ),
    Loop(
        name="mpl_subplots_grid_oo",
        divisible=False,
        why="every item draws on an axes of the one figure saved after the loop",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(series):
    fig, axes = plt.subplots(2, 4, figsize=(4, 2))
    for ax, (i, s) in zip(axes.flat, enumerate(series)):
        ax.plot(s)
        ax.set_title(str(i))
    fig.savefig("out_mpl_subplots_grid_oo.png", dpi=30, metadata={"Software": None})
    counts = [len(ax.lines) for ax in axes.flat]
    plt.close(fig)
    return counts

def observe():
    import matplotlib.image as mpimg
    img = mpimg.imread("out_mpl_subplots_grid_oo.png")
    return (img.shape, round(float(img.sum()), 3))

ARGS = lambda: ([[j ** (k % 3) for j in range(5)] for k in range(8)],)
""",
    ),
    Loop(
        name="mpl_histogram_data",
        divisible=True,
        why="each sample's histogram counts depend only on the sample",
        needs="matplotlib",
        source="""
import numpy as np

def f(samples):
    hist_data = []
    for s in samples:
        counts, edges = np.histogram(s, bins=5, range=(0, 1))
        hist_data.append(counts.tolist())
    return hist_data

def _samples():
    return [np.random.default_rng(k).random(50) for k in range(10)]

ARGS = lambda: (_samples(),)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_figure_api_counts",
        divisible=True,
        why="each item builds its own Figure with the OO API",
        needs="matplotlib",
        source="""
from matplotlib.figure import Figure

def f(n):
    stats = []
    for i in range(n):
        fig = Figure(figsize=(2, 2))
        ax = fig.add_subplot()
        ax.plot(range(i + 2))
        ax.scatter(range(i + 1), range(i + 1))
        if i % 2:
            ax.axhline(0.5)
        stats.append((len(ax.lines), len(ax.collections), ax.get_xlim()[1] > 0))
    return stats

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_pyplot_new_figure_each",
        divisible=True,
        why="each item opens a new pyplot figure, saves it to its own file, closes it",
        needs="matplotlib",
        source="""
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

OUT = "out_mpl_pyplot_new_figure_each"

def f(powers):
    os.makedirs(OUT, exist_ok=True)
    x = np.linspace(0, 1, 20)
    for p in powers:
        plt.figure(figsize=(2, 2))
        plt.plot(x, x ** p)
        plt.title(f"x^{p}")
        plt.savefig(os.path.join(OUT, f"power_{p}.png"), dpi=25, metadata={"Software": None})
        plt.close()
    return sorted(os.listdir(OUT))

def observe():
    import matplotlib.image as mpimg
    return {
        name: round(float(mpimg.imread(os.path.join(OUT, name)).sum()), 3)
        for name in sorted(os.listdir(OUT))
    }

ARGS = lambda: (list(range(1, 9)),)
""",
    ),
    Loop(
        name="mpl_forgot_to_close_figures",
        divisible=False,
        why="each new figure's number reads how many figures earlier items left open",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(datasets):
    numbers = []
    for data in datasets:
        plt.figure()
        plt.plot(data)
        numbers.append(plt.gcf().number)
    return numbers

ARGS = lambda: ([[k, k + 1, k * 2] for k in range(9)],)
observe = lambda: len(plt.get_fignums())
""",
    ),
    Loop(
        name="mpl_legend_one_axes",
        divisible=False,
        why="every item adds a line to the one axes the legend is built from",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(data):
    fig, ax = plt.subplots()
    for name, values in data.items():
        ax.plot(values, label=name)
    leg = ax.legend()
    labels = [t.get_text() for t in leg.get_texts()]
    plt.close(fig)
    return labels

ARGS = lambda: ({f"model_{k}": [k, k / 2, k / 3] for k in range(8)},)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_colormap_colors",
        divisible=True,
        why="each color is looked up from a fixed colormap",
        needs="matplotlib",
        source="""
import matplotlib

cmap = matplotlib.colormaps["viridis"]

def f(n):
    colors = [tuple(round(c, 6) for c in cmap(i / (n - 1))) for i in range(n)]
    return colors

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_savefig_svg_per_item",
        divisible=True,
        why="each item writes its own SVG file from its own figure",
        needs="matplotlib",
        source="""
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

matplotlib.rcParams["svg.hashsalt"] = "corpus"
OUT = "out_mpl_savefig_svg_per_item"

def f(values):
    os.makedirs(OUT, exist_ok=True)
    for k, v in enumerate(values):
        fig, ax = plt.subplots(figsize=(2, 1))
        ax.bar(["a", "b", "c"], [v, v * 2, v * 3])
        fig.savefig(f"{OUT}/bar_{k:02d}.svg", metadata={"Date": None})
        plt.close(fig)
    return len(values)

def observe():
    sizes = {}
    for name in sorted(os.listdir(OUT)):
        with open(os.path.join(OUT, name)) as fh:
            sizes[name] = len(fh.read())
    return sizes

ARGS = lambda: ([1, 2, 3, 5, 8, 13, 21, 34],)
""",
    ),
    Loop(
        name="mpl_measure_text_widths",
        divisible=True,
        why="each label is added, measured and removed, leaving the figure as found",
        needs="matplotlib",
        source="""
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

def f(labels):
    fig = Figure(figsize=(4, 1), dpi=50)
    canvas = FigureCanvasAgg(fig)
    renderer = canvas.get_renderer()
    widths = {}
    for label in labels:
        t = fig.text(0, 0, label)
        widths[label] = round(t.get_window_extent(renderer).width, 3)
        t.remove()
    return widths, len(fig.texts)

ARGS = lambda: (["a", "bb", "ccc", "loss", "accuracy", "epoch", "x", "WWW"],)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_pyplot_subplot_state",
        divisible=False,
        why="plt.subplot draws into the current pyplot figure every item shares",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(metrics):
    plt.figure(figsize=(4, 2))
    for k, (name, values) in enumerate(metrics.items()):
        plt.subplot(2, 4, k + 1)
        plt.plot(values)
        plt.title(name)
    n_axes = len(plt.gcf().axes)
    plt.savefig("out_mpl_pyplot_subplot_state.png", dpi=25, metadata={"Software": None})
    plt.close()
    return n_axes

def observe():
    import matplotlib.image as mpimg
    img = mpimg.imread("out_mpl_pyplot_subplot_state.png")
    return (img.shape, round(float(img.sum()), 3))

ARGS = lambda: ({f"m{k}": [k, k + 1, k - 1] for k in range(8)},)
""",
    ),
    Loop(
        name="mpl_rcparams_set_each_item",
        divisible=True,
        why="each item sets the linewidth before drawing, never reading an earlier value",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(widths):
    drawn = []
    for w in widths:
        plt.rcParams["lines.linewidth"] = w
        fig, ax = plt.subplots()
        (line,) = ax.plot([0, 1], [0, 1])
        drawn.append(line.get_linewidth())
        plt.close(fig)
    return drawn

ARGS = lambda: ([0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0],)
observe = lambda: plt.rcParams["lines.linewidth"]
""",
    ),
    Loop(
        name="mpl_rcparams_set_sometimes",
        divisible=False,
        why="items that do not set the linewidth read the one an earlier item set",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(n):
    drawn = []
    for i in range(n):
        if i % 3 == 0:
            plt.rcParams["lines.linewidth"] = 1 + i
        fig, ax = plt.subplots()
        (line,) = ax.plot([0, 1], [i, i])
        drawn.append(line.get_linewidth())
        plt.close(fig)
    return drawn

ARGS = lambda: (10,)
observe = lambda: plt.rcParams["lines.linewidth"]
""",
    ),
    Loop(
        name="mpl_imshow_per_array",
        divisible=True,
        why="each array is shown on its own figure and saved to its own file",
        needs="matplotlib",
        source="""
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

OUT = "out_mpl_imshow_per_array"

def f(arrays):
    os.makedirs(OUT, exist_ok=True)
    for i, arr in enumerate(arrays):
        fig, ax = plt.subplots(figsize=(1, 1))
        ax.imshow(arr, cmap="gray")
        ax.axis("off")
        fig.savefig(os.path.join(OUT, f"img{i}.png"), dpi=20, metadata={"Software": None})
        plt.close(fig)
    return len(arrays)

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        img = plt.imread(os.path.join(OUT, name))
        out[name] = (img.shape, round(float(img.sum()), 3))
    return out

ARGS = lambda: ([np.arange(16).reshape(4, 4) * k for k in range(1, 9)],)
""",
    ),
    Loop(
        name="mpl_tick_locations",
        divisible=True,
        why="each limit's ticks come from a new locator",
        needs="matplotlib",
        source="""
from matplotlib.ticker import MaxNLocator

def f(limits):
    ticks = {}
    for lim in limits:
        locator = MaxNLocator(nbins=5)
        ticks[lim] = [round(t, 6) for t in locator.tick_values(0, lim).tolist()]
    return ticks

ARGS = lambda: ([1, 3, 7, 10, 42, 99, 250, 1000],)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_color_cycle_one_axes",
        divisible=False,
        why="each ax.plot takes the next color from the axes' cycle earlier lines advanced",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(clusters):
    fig, ax = plt.subplots()
    colors = []
    for pts in clusters:
        (line,) = ax.plot(pts, "o")
        colors.append(line.get_color())
    plt.close(fig)
    return colors

ARGS = lambda: ([[k, k + 1] for k in range(12)],)
observe = lambda: None
""",
    ),
    Loop(
        name="mpl_bar_chart_helper_per_group",
        divisible=True,
        why="a helper draws and saves each group to its own file",
        needs="matplotlib",
        source="""
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT = "out_mpl_bar_chart_helper_per_group"

def plot_group(name, values, path):
    fig, ax = plt.subplots(figsize=(2, 2))
    ax.bar(range(len(values)), values)
    ax.set_title(name)
    fig.savefig(path, dpi=25, metadata={"Software": None})
    plt.close(fig)

def f(groups):
    os.makedirs(OUT, exist_ok=True)
    saved = []
    for name, values in groups.items():
        path = os.path.join(OUT, f"{name}.png")
        plot_group(name, values, path)
        saved.append(path)
    return saved

def observe():
    return {
        name: round(float(plt.imread(os.path.join(OUT, name)).sum()), 3)
        for name in sorted(os.listdir(OUT))
    }

ARGS = lambda: ({f"group_{c}": [i + 1 for i in range(k + 1)] for k, c in enumerate("abcdefgh")},)
""",
    ),
    Loop(
        name="mpl_global_figure_registry",
        divisible=True,
        why="each item stores a new figure under its own key in a module dict",
        needs="matplotlib",
        source="""
from matplotlib.figure import Figure

FIGURES = {}

def f(names):
    for k, name in enumerate(names):
        fig = Figure()
        ax = fig.add_subplot()
        for j in range(k % 3 + 1):
            ax.plot([0, j])
        FIGURES[name] = fig
    return sorted(FIGURES)

ARGS = lambda: ([f"fig{k}" for k in range(9)],)
observe = lambda: {name: len(fig.axes[0].lines) for name, fig in sorted(FIGURES.items())}
""",
    ),
    Loop(
        name="mpl_cumulative_curve_data",
        divisible=False,
        why="each point of the cumulative curve reads the running sum earlier items left",
        needs="matplotlib",
        source="""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

def f(values):
    cum = 0.0
    ys = []
    for v in values:
        cum += v
        ys.append(cum)
    fig, ax = plt.subplots()
    ax.step(range(len(ys)), ys)
    n = len(ax.lines)
    plt.close(fig)
    return ys, n

ARGS = lambda: ([0.5 * k for k in range(12)],)
observe = lambda: None
""",
    ),
]

PIL = [
    Loop(
        name="pil_resize_and_save_each",
        divisible=True,
        why="each image is made, resized and saved to its own file",
        needs="PIL",
        source="""
import hashlib
import os
from PIL import Image

OUT = "out_pil_resize_and_save_each"

def f(colors):
    os.makedirs(OUT, exist_ok=True)
    for i, color in enumerate(colors):
        img = Image.new("RGB", (32, 24), color)
        small = img.resize((16, 12))
        small.save(os.path.join(OUT, f"{i:02d}.png"))
    return len(colors)

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        with open(os.path.join(OUT, name), "rb") as fh:
            out[name] = hashlib.sha256(fh.read()).hexdigest()
    return out

ARGS = lambda: ([(k * 30, 255 - k * 30, 100) for k in range(8)],)
""",
    ),
    Loop(
        name="pil_thumbnail_from_numpy",
        divisible=True,
        why="each image is built from its own seeded array and thumbnailed",
        needs="PIL",
        source="""
import numpy as np
from PIL import Image

def f(shapes):
    sizes = []
    for k, (h, w) in enumerate(shapes):
        rng = np.random.default_rng(k)
        arr = rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)
        img = Image.fromarray(arr)
        img.thumbnail((8, 8))
        sizes.append((img.size, img.getpixel((0, 0))))
    return sizes

ARGS = lambda: ([(10 + k, 20 - k) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_blur_stats",
        divisible=True,
        why="each image is blurred and measured on its own",
        needs="PIL",
        source="""
from PIL import Image, ImageFilter, ImageStat

def f(images):
    stats = []
    for img in images:
        blurred = img.filter(ImageFilter.GaussianBlur(radius=1))
        st = ImageStat.Stat(blurred)
        stats.append([round(m, 4) for m in st.mean] + [round(s, 4) for s in st.stddev])
    return stats

def _images():
    out = []
    for k in range(9):
        img = Image.new("L", (12, 12), 0)
        img.paste(255, (k, k, k + 3, k + 3))
        out.append(img)
    return out

ARGS = lambda: (_images(),)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_draw_shared_canvas",
        divisible=False,
        why="every item draws on the one canvas made before the loop",
        needs="PIL",
        source="""
from PIL import Image, ImageDraw

def f(boxes):
    canvas = Image.new("RGB", (40, 40), "white")
    draw = ImageDraw.Draw(canvas)
    for i, (x, y) in enumerate(boxes):
        draw.rectangle([x, y, x + 8, y + 8], fill=(i * 25, 0, 255 - i * 25))
    return canvas.histogram()[:16], canvas.getpixel((10, 10))

ARGS = lambda: ([(k * 3, k * 4) for k in range(9)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_contact_sheet_paste",
        divisible=False,
        why="every tile is pasted into the one sheet image made before the loop",
        needs="PIL",
        source="""
from PIL import Image

def f(tiles, cols):
    w, h = tiles[0].size
    sheet = Image.new("L", (w * cols, h * ((len(tiles) + cols - 1) // cols)))
    for idx, tile in enumerate(tiles):
        sheet.paste(tile, ((idx % cols) * w, (idx // cols) * h))
    return sheet.size, sum(sheet.getdata())

ARGS = lambda: ([Image.new("L", (6, 6), 20 * k) for k in range(10)], 4)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_floodfill_regions",
        divisible=False,
        why="each flood fill's region depends on what earlier fills colored",
        needs="PIL",
        source="""
from PIL import Image, ImageDraw

def f(seeds):
    canvas = Image.new("L", (30, 30), 0)
    draw = ImageDraw.Draw(canvas)
    draw.line([(0, 15), (29, 15)], fill=255)
    draw.line([(15, 0), (15, 29)], fill=255)
    filled = []
    for k, pt in enumerate(seeds):
        before = canvas.getpixel(pt)
        ImageDraw.floodfill(canvas, pt, 10 + k * 20)
        filled.append((before, canvas.getpixel(pt)))
    return filled

ARGS = lambda: ([(2, 2), (20, 2), (2, 20), (20, 20), (5, 5), (25, 3), (3, 25), (25, 25)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_grayscale_histograms_dict",
        divisible=True,
        why="each image's histogram depends only on the image",
        needs="PIL",
        source="""
from PIL import Image

def f(images):
    hists = {name: img.convert("L").histogram()[::32] for name, img in images.items()}
    return hists

ARGS = lambda: ({f"img{k}": Image.new("RGB", (5, 5), (k * 30, k * 10, 200)) for k in range(8)},)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_rotate_save_jpeg",
        divisible=True,
        why="each image is rotated and written to its own JPEG file",
        needs="PIL",
        source="""
import os
from PIL import Image

OUT = "out_pil_rotate_save_jpeg"

def f(angles):
    os.makedirs(OUT, exist_ok=True)
    base = Image.new("RGB", (20, 10), (200, 50, 50))
    base.paste((0, 0, 255), (0, 0, 5, 10))
    for angle in angles:
        rotated = base.rotate(angle, expand=True)
        rotated.save(os.path.join(OUT, f"rot_{angle:03d}.jpg"), quality=90)
    return sorted(os.listdir(OUT))

def observe():
    out = {}
    for name in sorted(os.listdir(OUT)):
        with Image.open(os.path.join(OUT, name)) as im:
            out[name] = (im.size, im.convert("L").getpixel((0, 0)))
    return out

ARGS = lambda: ([0, 15, 30, 45, 90, 135, 180, 270],)
""",
    ),
    Loop(
        name="pil_resize_cache_global",
        divisible=False,
        why="the module cache an earlier item filled is read by later items of the same size",
        needs="PIL",
        source="""
from PIL import Image

BASE = Image.new("RGB", (64, 64), (10, 120, 240))
CACHE = {}

def f(sizes):
    pixels = []
    for size in sizes:
        if size not in CACHE:
            CACHE[size] = BASE.resize((size, size))
        pixels.append(CACHE[size].getpixel((0, 0)))
    return pixels

ARGS = lambda: ([8, 16, 8, 32, 16, 4, 8, 32, 4, 2],)
observe = lambda: sorted(CACHE)
""",
    ),
    Loop(
        name="pil_crop_grid_extrema",
        divisible=True,
        why="each box is cropped from the fixed image and measured",
        needs="PIL",
        source="""
import numpy as np
from PIL import Image

IMG = Image.fromarray(np.arange(256, dtype=np.uint8).reshape(16, 16))

def f(boxes):
    crops = []
    for i, box in enumerate(boxes):
        crop = IMG.crop(box)
        crops.append((i, crop.size, crop.getextrema()))
    return crops

ARGS = lambda: ([(k, k, k + 4, k + 6) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_nested_color_grid",
        divisible=True,
        why="each (r, g) pair makes its own image",
        needs="PIL",
        source="""
from PIL import Image

def f(levels):
    gray = {}
    for r in levels:
        for g in levels:
            img = Image.new("RGB", (4, 4), (r, g, 0))
            gray[(r, g)] = img.convert("L").getpixel((0, 0))
    return gray

ARGS = lambda: ([0, 64, 128, 255],)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_running_blend",
        divisible=False,
        why="each frame is blended into the accumulator the previous frame left",
        needs="PIL",
        source="""
from PIL import Image

def f(frames):
    acc = Image.new("L", (6, 6), 0)
    trace = []
    for frame in frames:
        acc = Image.blend(acc, frame, 0.5)
        trace.append(acc.getpixel((0, 0)))
    return trace

ARGS = lambda: ([Image.new("L", (6, 6), 25 * k) for k in range(10)],)
observe = lambda: None
""",
    ),
    Loop(
        name="pil_pipeline_class_per_image",
        divisible=True,
        why="a configured pipeline object is only read; each image is processed alone",
        needs="PIL",
        source="""
from PIL import Image, ImageOps

class Pipeline:
    def __init__(self, size, border):
        self.size = size
        self.border = border

    def process(self, img):
        img = ImageOps.fit(img, self.size)
        img = ImageOps.expand(img, border=self.border, fill=0)
        img = ImageOps.grayscale(img)
        return img.size, img.getpixel((self.border, self.border))

PIPE = Pipeline(size=(8, 8), border=2)

def f(images):
    results = []
    for img in images:
        results.append(PIPE.process(img))
    return results

ARGS = lambda: ([Image.new("RGB", (10 + k, 12), (k * 20, 90, 30)) for k in range(9)],)
observe = lambda: None
""",
    ),
]

NX = [
    Loop(
        name="nx_degree_clustering_per_node",
        divisible=True,
        why="the graph is only read; each node's metrics are its own",
        needs="networkx",
        source="""
import networkx as nx

G = nx.karate_club_graph()

def f(nodes):
    metrics = {}
    for n in nodes:
        metrics[n] = (G.degree(n), round(nx.clustering(G, n), 6))
    return metrics

ARGS = lambda: (list(range(12)),)
observe = lambda: None
""",
    ),
    Loop(
        name="nx_shortest_paths_per_source",
        divisible=True,
        why="each source's path lengths are computed from the unchanged graph",
        needs="networkx",
        source="""
import networkx as nx

def f(G, sources):
    eccentricity = {}
    for s in sources:
        lengths = nx.single_source_shortest_path_length(G, s)
        eccentricity[s] = max(lengths.values())
    return eccentricity

ARGS = lambda: (nx.grid_2d_graph(4, 5), [(i, j) for i in range(4) for j in range(0, 5, 2)])
observe = lambda: None
""",
    ),
    Loop(
        name="nx_erdos_renyi_per_param",
        divisible=True,
        why="each (p, seed) builds its own graph with its own seed",
        needs="networkx",
        source="""
import networkx as nx

def f(ps, seeds):
    rows = []
    for p in ps:
        for s in seeds:
            G = nx.erdos_renyi_graph(30, p, seed=s)
            rows.append((p, s, G.number_of_edges(), nx.number_connected_components(G)))
    return rows

ARGS = lambda: ([0.02, 0.05, 0.1, 0.2], [0, 1, 2])
observe = lambda: None
""",
    ),
    Loop(
        name="nx_add_edges_then_count_components",
        divisible=False,
        why="each iteration adds an edge to the graph and reads the components so far",
        needs="networkx",
        source="""
import networkx as nx

G = nx.empty_graph(12)

def f(new_edges):
    components = []
    for u, v in new_edges:
        G.add_edge(u, v)
        components.append(nx.number_connected_components(G))
    return components

ARGS = lambda: ([(0, 1), (2, 3), (1, 2), (4, 5), (6, 7), (5, 6), (8, 9), (3, 4), (10, 11), (9, 10)],)
observe = lambda: sorted(G.edges())
""",
    ),
    Loop(
        name="nx_remove_hubs_iteratively",
        divisible=False,
        why="each step removes the current hub from the graph earlier steps shrank",
        needs="networkx",
        source="""
import networkx as nx

def f(G, steps):
    H = G.copy()
    giant = []
    for _ in range(steps):
        hub = max(H.degree, key=lambda nd: (nd[1], -nd[0]))[0]
        H.remove_node(hub)
        giant.append(len(max(nx.connected_components(H), key=len)))
    return giant

ARGS = lambda: (nx.barabasi_albert_graph(40, 2, seed=3), 10)
observe = lambda: None
""",
    ),
    Loop(
        name="nx_add_weighted_edges_only",
        divisible=True,
        why="each iteration only adds its own edge; no iteration reads the graph",
        needs="networkx",
        source="""
import networkx as nx

G = nx.Graph()

def f(edges):
    for u, v, w in edges:
        G.add_edge(u, v, weight=w)
    return G.number_of_nodes(), G.number_of_edges()

ARGS = lambda: ([(k, k + 1, k * 0.5) for k in range(10)],)
observe = lambda: sorted(G.edges(data="weight"))
""",
    ),
    Loop(
        name="nx_pagerank_per_seed_graph",
        divisible=True,
        why="each seed builds its own graph and ranks it",
        needs="networkx",
        source="""
import networkx as nx

def f(seeds):
    top = []
    for seed in seeds:
        G = nx.barabasi_albert_graph(20, 2, seed=seed)
        pr = nx.pagerank(G)
        best = max(pr, key=pr.get)
        top.append((seed, best, round(pr[best], 4)))
    return top

ARGS = lambda: (list(range(8)),)
observe = lambda: None
""",
    ),
    Loop(
        name="nx_bfs_layers_comprehension",
        divisible=True,
        why="each source's BFS reads the fixed graph",
        needs="networkx",
        source="""
import networkx as nx

G = nx.cycle_graph(10)
G.add_edges_from([(0, 5), (2, 7)])

def f(sources):
    depth = [len(list(nx.bfs_layers(G, [s]))) for s in sources]
    return depth

ARGS = lambda: (list(range(10)),)
observe = lambda: None
""",
    ),
    Loop(
        name="nx_set_node_attributes",
        divisible=True,
        why="each node writes its own attribute from degrees no iteration changes",
        needs="networkx",
        source="""
import networkx as nx

G = nx.path_graph(10)

def f():
    for n in G.nodes:
        G.nodes[n]["score"] = G.degree(n) * 2 + n
    return [G.nodes[n]["score"] for n in G.nodes]

ARGS = lambda: ()
observe = lambda: dict(G.nodes(data="score"))
""",
    ),
    Loop(
        name="nx_greedy_coloring_manual",
        divisible=False,
        why="each node's color reads the colors earlier nodes were given",
        needs="networkx",
        source="""
import networkx as nx

def f(G):
    colors = {}
    for n in sorted(G.nodes):
        used = {colors[m] for m in G[n] if m in colors}
        c = 0
        while c in used:
            c += 1
        colors[n] = c
    return colors

ARGS = lambda: (nx.petersen_graph(),)
observe = lambda: None
""",
    ),
    Loop(
        name="nx_random_walks_shared_rng",
        divisible=False,
        why="every walk draws from one random.Random seeded before the loop",
        needs="networkx",
        source="""
import random
import networkx as nx

def f(G, starts, length):
    rng = random.Random(0)
    walks = []
    for start in starts:
        walk = [start]
        for _ in range(length):
            walk.append(rng.choice(sorted(G[walk[-1]])))
        walks.append(walk)
    return walks

ARGS = lambda: (nx.karate_club_graph(), list(range(10)), 5)
observe = lambda: None
""",
    ),
    Loop(
        name="nx_print_neighbors",
        divisible=True,
        why="each node's neighbors are printed from the fixed graph",
        needs="networkx",
        source="""
import networkx as nx

def f(G):
    for n in list(G)[:10]:
        print(n, sorted(G[n]))
    return G.number_of_nodes()

ARGS = lambda: (nx.wheel_graph(12),)
observe = lambda: None
""",
    ),
]

SYMPY = [
    Loop(
        name="sympy_diff_each_expression",
        divisible=True,
        why="each expression is differentiated on its own",
        needs="sympy",
        source="""
import sympy as sp

x = sp.symbols("x")

def f(exprs):
    derivs = []
    for e in exprs:
        derivs.append(str(sp.diff(sp.sympify(e), x)))
    return derivs

ARGS = lambda: (["x**2", "sin(x)", "exp(2*x)", "log(x)", "x*cos(x)", "1/x", "tan(x)", "sqrt(x)"],)
observe = lambda: None
""",
    ),
    Loop(
        name="sympy_simplify_dict",
        divisible=True,
        why="each expression is simplified on its own",
        needs="sympy",
        source="""
import sympy as sp

def f(items):
    results = {}
    for name, s in items.items():
        results[name] = str(sp.simplify(sp.sympify(s)))
    return results

ARGS = lambda: ({
    "a": "sin(x)**2 + cos(x)**2",
    "b": "(x**2 - 1)/(x - 1)",
    "c": "exp(log(x))",
    "d": "x*(x + 1) - x**2",
    "e": "(x + 1)**2 - x**2 - 2*x",
    "g": "2*sin(x)*cos(x)",
    "h": "log(x*y) - log(x)",
    "k": "(a + b)**2 - a**2",
},)
observe = lambda: None
""",
    ),
    Loop(
        name="sympy_substitute_values",
        divisible=True,
        why="each value is substituted into the same fixed expression",
        needs="sympy",
        source="""
import sympy as sp

x = sp.symbols("x")
EXPR = x**3 - 2 * x + sp.Rational(1, 3)

def f(values):
    out = []
    for v in values:
        out.append(str(EXPR.subs(x, v)))
    return out

ARGS = lambda: ([sp.Rational(k, 2) for k in range(-4, 6)],)
observe = lambda: None
""",
    ),
    Loop(
        name="sympy_taylor_partial_sums",
        divisible=False,
        why="each partial sum adds a term to the series the earlier terms built",
        needs="sympy",
        source="""
import sympy as sp

x = sp.symbols("x")

def f(n_terms):
    series = sp.Integer(0)
    approx = []
    for k in range(n_terms):
        series += x**k / sp.factorial(k)
        approx.append(str(series.subs(x, 1)))
    return approx

ARGS = lambda: (10,)
observe = lambda: None
""",
    ),
    Loop(
        name="sympy_newton_iterations",
        divisible=False,
        why="each Newton step starts from the estimate the previous step produced",
        needs="sympy",
        source="""
import sympy as sp

x = sp.symbols("x")
F = x**2 - 2
DF = sp.diff(F, x)

def f(steps):
    estimate = sp.Rational(1)
    trace = []
    for i in range(steps):
        estimate = estimate - F.subs(x, estimate) / DF.subs(x, estimate)
        trace.append(str(estimate))
    return trace

ARGS = lambda: (8,)
observe = lambda: None
""",
    ),
    Loop(
        name="sympy_solve_per_coefficient",
        divisible=True,
        why="each coefficient's equation is solved on its own",
        needs="sympy",
        source="""
import sympy as sp

x = sp.symbols("x")

def f(coeffs):
    sols = {}
    for a in coeffs:
        sols[a] = sorted(str(s) for s in sp.solve(x**2 - a, x))
    return sols

ARGS = lambda: ([1, 2, 3, 4, 9, 16, 5, 25],)
observe = lambda: None
""",
    ),
]

LOOPS = TORCH + MPL + PIL + NX + SYMPY
