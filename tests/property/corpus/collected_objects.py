"""Loops whose iterations collect objects rather than numbers: fitted models,
arrays, frames, tensors, results of library calls (see
tests/property/loop_corpus.py). The other groups hardly ever do."""

from tests.property.loop_corpus import Loop

LOOPS = [
    Loop(
        name="collect_sklearn_ridge_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.linear_model import Ridge
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = Ridge(alpha=s)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_lasso_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.linear_model import Lasso
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = Lasso(alpha=s / 100)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.coef_, 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_logistic_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.linear_model import LogisticRegression
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = LogisticRegression(C=s)
        model.fit(X, LAB)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_tree_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.tree import DecisionTreeClassifier
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = DecisionTreeClassifier(max_depth=s, random_state=0)
        model.fit(X, LAB)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_forest_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.ensemble import RandomForestClassifier
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = RandomForestClassifier(n_estimators=4, max_depth=s, random_state=0)
        model.fit(X, LAB)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_boosting_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.ensemble import GradientBoostingRegressor
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = GradientBoostingRegressor(n_estimators=5, max_depth=s, random_state=0)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_hist_boosting_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = HistGradientBoostingRegressor(max_iter=5, max_depth=s + 1, random_state=0)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_svc_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.svm import SVC
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = SVC(C=s)
        model.fit(X, LAB)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_knn_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.neighbors import KNeighborsClassifier
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = KNeighborsClassifier(n_neighbors=s)
        model.fit(X, LAB)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_naive_bayes_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.naive_bayes import GaussianNB
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = GaussianNB(var_smoothing=s * 1e-9)
        model.fit(X, LAB)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_mlp_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.neural_network import MLPRegressor
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = MLPRegressor(hidden_layer_sizes=(4,), max_iter=300, tol=1.0, random_state=s)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_kmeans_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.cluster import KMeans
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = KMeans(s + 1, n_init=1, random_state=0)
        model.fit(X, Y)
        models.append(model)
    return [m.labels_.tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_gmm_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.mixture import GaussianMixture
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = GaussianMixture(s, random_state=0)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.means_, 5).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_pca_models",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.decomposition import PCA
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = PCA(min(s, 4))
        model.fit(X, Y)
        models.append(model)
    return [np.round(np.abs(m.components_), 5).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_scaled_pipelines",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = make_pipeline(StandardScaler(), Ridge(alpha=s))
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.predict(X), 6).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_gaussian_processes",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.gaussian_process import GaussianProcessRegressor
from sklearn.gaussian_process.kernels import RBF
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = GaussianProcessRegressor(RBF(s), optimizer=None)
        model.fit(X, Y)
        models.append(model)
    return [np.round(m.predict(X[:3]), 4).tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_grid_searches",
        divisible=True,
        why="each model is fitted on its own setting",
        source="""
import numpy as np
from sklearn.linear_model import Ridge
from sklearn.model_selection import GridSearchCV
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(settings):
    models = []
    for s in settings:
        model = GridSearchCV(Ridge(), {'alpha': [s, s * 10]}, cv=3)
        model.fit(X, Y)
        models.append(model)
    return [m.best_params_ for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_models_by_name",
        divisible=True,
        why="each model is fitted on its own",
        source="""
import numpy as np
from sklearn.linear_model import LinearRegression, Ridge
from sklearn.tree import DecisionTreeRegressor
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(candidates):
    fitted = {}
    for name, model in candidates:
        fitted[name] = type(model)(**model.get_params()).fit(X, Y)
    return {name: round(m.score(X, Y), 6) for name, m in fitted.items()}

ARGS = lambda: ([('ols', LinearRegression()), ('ridge', Ridge()), ('tree', DecisionTreeRegressor(max_depth=2, random_state=0))],)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_sklearn_folds",
        divisible=True,
        why="each fold is fitted on its own rows",
        source="""
import numpy as np
from sklearn.linear_model import LinearRegression
from sklearn.model_selection import KFold
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(folds):
    results = []
    for train, test in folds:
        model = LinearRegression().fit(X[train], Y[train])
        results.append({"model": model, "pred": model.predict(X[test]), "test": test})
    return [(np.round(r["pred"], 6).tolist(), r["test"].tolist()) for r in results]

ARGS = lambda: (list(KFold(5).split(X)),)
observe = lambda: None
""",
        needs="sklearn",
    ),
    Loop(
        name="collect_scipy_curve_fits",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(optimize.curve_fit(lambda x, a, b: a * x + b, X[:, 0], k * X[:, 0] + 1))
    return [[np.round(p, 5).tolist() for p in r] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_minimize_results",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(optimize.minimize(lambda v: ((v - k) ** 2).sum(), np.zeros(2)))
    return [(np.round(r.x, 4).tolist(), r.success) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_root_results",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(optimize.root_scalar(lambda v: v * v - k, bracket=[0, 9]))
    return [round(r.root, 6) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_ode_solutions",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(integrate.solve_ivp(lambda t, y: -k * y, (0, 1), [1.0]))
    return [np.round(r.y, 5).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_ttests",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(stats.ttest_ind(X[:, 0], X[:, 1] + k))
    return [(round(float(r.statistic), 6), round(float(r.pvalue), 6)) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_linear_regressions",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(stats.linregress(X[:, 0], k * Y))
    return [round(float(r.slope), 6) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_kdes",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(stats.gaussian_kde(X[:, 0] * k))
    return [np.round(r([0.5]), 6).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_frozen_distributions",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(stats.norm(loc=k))
    return [round(float(r.cdf(0)), 6) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_splines",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(interpolate.CubicSpline(np.arange(5.0), np.arange(5.0) ** k))
    return [float(r(2.5)) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_interpolators",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(interpolate.interp1d(np.arange(5.0), np.arange(5.0) * k))
    return [float(r(2.5)) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_sparse_matrices",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(sparse.csr_matrix(np.eye(4) * k))
    return [r.toarray().tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_linkages",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(hierarchy.linkage(X[:10] * k, 'ward'))
    return [np.round(r, 5).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_kd_trees",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(spatial.cKDTree(X * k))
    return [r.query(X[0])[1] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_hulls",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(spatial.ConvexHull(X[:, :2] * k))
    return [round(r.area, 6) for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_scipy_filters",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
from scipy import interpolate, optimize, sparse, stats, signal, integrate, spatial
from scipy.cluster import hierarchy
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(signal.butter(2, k / 10))
    return [[np.round(p, 6).tolist() for p in r] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="scipy",
    ),
    Loop(
        name="collect_numpy_svds",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.linalg.svd(X[:5] * k))
    return [[np.round(np.abs(p), 5).tolist() for p in r] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_histograms",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.histogram(X[:, 0] * k, bins=4))
    return [[p.tolist() for p in r] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_masked",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.ma.masked_less(X[:, 0] * k, 1))
    return [r.filled(-1).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_polynomials",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.polynomial.Polynomial.fit(X[:, 0], k * Y, 1))
    return [np.round(r.coef, 5).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_poly1d",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.poly1d([k, 1]))
    return [r.coeffs.tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_transposed",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append((X * k).T)
    return [r.tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_reshaped",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.arange(6 * k).reshape(-1, 2))
    return [r.tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_broadcast_grids",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.meshgrid(np.arange(k), np.arange(2)))
    return [[p.tolist() for p in r] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_split_parts",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.split(np.arange(12) * k, 3))
    return [[p.tolist() for p in r] for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_generators_per_item",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.random.default_rng(k))
    return [r.random(2).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_numpy_dates",
        divisible=True,
        why="each result comes from its own item",
        source="""
import numpy as np
rng = np.random.default_rng(0)
X = rng.random((60, 4))
Y = X @ [1.0, -2.0, 0.5, 3.0]
LAB = (Y > Y.mean()).astype(int)

def f(ks):
    results = []
    for k in ks:
        results.append(np.arange('2026-01-01', '2026-01-04', dtype='datetime64[D]') + k)
    return [r.astype(str).tolist() for r in results]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="numpy",
    ),
    Loop(
        name="collect_pandas_group_frames",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    parts = {}
    for name, part in df.groupby("g"):
        parts[name] = part.assign(z=part["v"] - part["v"].mean())
    return {k: p.to_dict("list") for k, p in parts.items()}

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_group_frames_as_they_are",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    parts = []
    for name, part in df.groupby("g"):
        parts.append(part)
    return [p.to_dict("list") for p in parts]

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_group_arrays",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    arrays = {}
    for name, part in df.groupby("g"):
        arrays[name] = part["v"].to_numpy()
    return {k: a.tolist() for k, a in arrays.items()}

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_group_values",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    arrays = []
    for name in ["a", "b", "c"]:
        arrays.append(df[df["g"] == name]["v"].values)
    return np.concatenate(arrays).tolist()

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_series_rows",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    rows = []
    for k in range(5):
        rows.append(pd.Series({"k": k, "total": float((df["v"] * k).sum())}))
    return pd.DataFrame(rows).to_dict("list")

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_describes",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    out = {}
    for name in ["v", "w"]:
        out[name] = df[name].describe()
    return pd.DataFrame(out).round(6).to_dict()

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_csv_parts",
        divisible=True,
        why="each result comes from its own group or item",
        source=r"""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

import io
def f(df):
    parts = []
    for k in range(4):
        parts.append(pd.read_csv(io.StringIO(f"name,x\nn{k},{k}\nm{k},{k + 1}")))
    return pd.concat(parts, ignore_index=True).to_dict("list")

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_rolling",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    out = []
    for w in [1, 2, 3]:
        out.append(df["v"].rolling(w).mean().dropna())
    return [s.tolist() for s in out]

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_pandas_pivots",
        divisible=True,
        why="each result comes from its own group or item",
        source="""
import pandas as pd
import numpy as np
DF = pd.DataFrame({'g': list('aabbcc'), 'v': np.arange(6.0), 'w': np.arange(6)})

def f(df):
    out = []
    for column in ["v", "w"]:
        out.append(df.pivot_table(index="g", values=column, aggfunc=["mean", "max"]))
    return [t.to_numpy().tolist() for t in out]

ARGS = lambda: (DF,)
observe = lambda: None
""",
        needs="pandas",
    ),
    Loop(
        name="collect_torch_outputs_no_grad",
        divisible=True,
        why="each result comes from its own item",
        source="""
import torch

def f(ks):
    torch.manual_seed(0)
    model = torch.nn.Linear(3, 2)
    outputs = []
    with torch.no_grad():
        baseline = model(torch.zeros(1, 3))
    for k in ks:
        with torch.no_grad():
            outputs.append(model(torch.ones(2, 3) * k) - baseline)
    return torch.cat(outputs).tolist()

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="torch",
    ),
    Loop(
        name="collect_torch_detached_numpy",
        divisible=True,
        why="each result comes from its own item",
        source="""
import torch

def f(ks):
    torch.manual_seed(0)
    model = torch.nn.Linear(3, 2)
    outputs = []
    for k in ks:
        outputs.append(model(torch.ones(2, 3) * k).detach().cpu().numpy())
    return [o.round(5).tolist() for o in outputs]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="torch",
    ),
    Loop(
        name="collect_torch_losses_items",
        divisible=True,
        why="each result comes from its own item",
        source="""
import torch

def f(ks):
    torch.manual_seed(0)
    model = torch.nn.Linear(3, 1)
    losses = []
    for k in ks:
        losses.append((model(torch.ones(2, 3) * k) ** 2).mean().detach())
    return torch.stack(losses).tolist()

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="torch",
    ),
    Loop(
        name="collect_torch_models_per_seed",
        divisible=True,
        why="each result comes from its own item",
        source="""
import torch

def train(seed):
    generator = torch.Generator().manual_seed(seed)
    model = torch.nn.Linear(2, 1)
    with torch.no_grad():
        for p in model.parameters():
            p.copy_(torch.randn(p.shape, generator=generator))
    optimizer = torch.optim.SGD(model.parameters(), lr=0.01)
    x = torch.randn(8, 2, generator=generator)
    for _ in range(3):
        optimizer.zero_grad()
        ((model(x) - 1) ** 2).mean().backward()
        optimizer.step()
    return model

def f(seeds):
    models = []
    for seed in seeds:
        models.append(train(seed))
    return [m.weight.tolist() for m in models]

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="torch",
    ),
    Loop(
        name="collect_torch_state_dicts_per_seed",
        divisible=True,
        why="each result comes from its own item",
        source="""
import torch

def train(seed):
    generator = torch.Generator().manual_seed(seed)
    weight = torch.randn(2, 2, generator=generator, requires_grad=True)
    (weight ** 2).sum().backward()
    return {"weight": weight.detach() - 0.1 * weight.grad}

def f(seeds):
    states = {}
    for seed in seeds:
        states[seed] = train(seed)
    return {k: s["weight"].tolist() for k, s in states.items()}

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="torch",
    ),
    Loop(
        name="collect_torch_image_tensors",
        divisible=True,
        why="each result comes from its own item",
        source="""
import torch

def f(ks):
    batch = []
    for k in ks:
        batch.append(torch.arange(12.0).reshape(3, 2, 2) / k)
    return torch.stack(batch).shape, torch.stack(batch).sum().item()

ARGS = lambda: ([1, 2, 3, 4, 5],)
observe = lambda: None
""",
        needs="torch",
    ),
    Loop(
        name="collect_std_paths",
        divisible=True,
        why="each result comes from its own item",
        source="""
from pathlib import Path

def f(ks):
    results = []
    for k in ks:
        results.append(Path('data') / f'{k}.csv')
    return [str(r) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_fractions",
        divisible=True,
        why="each result comes from its own item",
        source="""
from fractions import Fraction

def f(ks):
    results = []
    for k in ks:
        results.append(Fraction(k, 7))
    return [r for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_dates",
        divisible=True,
        why="each result comes from its own item",
        source="""
import datetime

def f(ks):
    results = []
    for k in ks:
        results.append(datetime.date(2026, 1, k) + datetime.timedelta(days=k))
    return [r for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_matches",
        divisible=True,
        why="each result comes from its own item",
        source=r"""
import re

def f(ks):
    results = []
    for k in ks:
        results.append(re.match(r'(\\w)-(\\d+)', f'a-{k}'))
    return [r.group(2) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_urls",
        divisible=True,
        why="each result comes from its own item",
        source="""
from urllib.parse import urlparse

def f(ks):
    results = []
    for k in ks:
        results.append(urlparse(f'http://x.org/{k}?a=1'))
    return [r.path for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_uuids",
        divisible=True,
        why="each result comes from its own item",
        source="""
import uuid

def f(ks):
    results = []
    for k in ks:
        results.append(uuid.UUID(int=k))
    return [r for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_addresses",
        divisible=True,
        why="each result comes from its own item",
        source="""
import ipaddress

def f(ks):
    results = []
    for k in ks:
        results.append(ipaddress.ip_address(k))
    return [r for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_xml",
        divisible=True,
        why="each result comes from its own item",
        source="""
import xml.etree.ElementTree as ET

def f(ks):
    results = []
    for k in ks:
        results.append(ET.fromstring(f'<a n="{k}"/>'))
    return [r.attrib for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_dataclasses",
        divisible=True,
        why="each result comes from its own item",
        source="""
from dataclasses import dataclass, field

@dataclass
class Run:
    k: int
    scores: list = field(default_factory=list)

def f(ks):
    results = []
    for k in ks:
        results.append(Run(k, [k, k * 2]))
    return [r for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_namespaces",
        divisible=True,
        why="each result comes from its own item",
        source="""
from types import SimpleNamespace

def f(ks):
    results = []
    for k in ks:
        results.append(SimpleNamespace(k=k, squares=[k * k]))
    return [r.squares for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_bytes",
        divisible=True,
        why="each result comes from its own item",
        source="""
import io

def f(ks):
    results = []
    for k in ks:
        results.append(io.BytesIO(bytes([k])))
    return [r.getvalue() for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_errors",
        divisible=True,
        why="each result comes from its own item",
        source="""
def parse(k):
    if k % 2:
        raise ValueError(f'odd: {k}')
    return k

def attempt(k):
    try:
        return parse(k)
    except ValueError as error:
        return error

def f(ks):
    results = []
    for k in ks:
        results.append(attempt(k))
    return [str(r) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_std_partials",
        divisible=True,
        why="each result comes from its own item",
        source="""
import functools

def f(ks):
    results = []
    for k in ks:
        results.append(functools.partial(pow, k))
    return [r(2) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
    ),
    Loop(
        name="collect_networkx_graphs",
        divisible=True,
        why="each result comes from its own item",
        source="""
import networkx as nx

def f(ks):
    results = []
    for k in ks:
        results.append(nx.path_graph(k))
    return [sorted(r.edges) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
        needs="networkx",
    ),
    Loop(
        name="collect_sympy_expressions",
        divisible=True,
        why="each result comes from its own item",
        source="""
import sympy

def f(ks):
    results = []
    for k in ks:
        results.append(sympy.expand((sympy.Symbol('x') + k) ** 2))
    return [str(r) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
        needs="sympy",
    ),
    Loop(
        name="collect_pillow_images",
        divisible=True,
        why="each result comes from its own item",
        source="""
from PIL import Image

def f(ks):
    results = []
    for k in ks:
        results.append(Image.new('L', (4, 4), k).resize((2, 2)))
    return [r.tobytes() for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
        needs="PIL",
    ),
    Loop(
        name="collect_matplotlib_figures",
        divisible=True,
        why="each result comes from its own item",
        source="""
import matplotlib
matplotlib.use('Agg')
from matplotlib.figure import Figure

def draw(k):
    figure = Figure()
    figure.subplots().plot([0, k])
    return figure

def f(ks):
    results = []
    for k in ks:
        results.append(draw(k))
    return [len(r.axes) for r in results]

ARGS = lambda: (list(range(1, 7)),)
observe = lambda: None
""",
        needs="matplotlib",
    ),
]
