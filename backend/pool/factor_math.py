from hashlib import sha256
import json
import warnings

import numpy as np
from scipy.stats import spearmanr
from sklearn.decomposition import FactorAnalysis
from sklearn.exceptions import ConvergenceWarning
from sklearn.preprocessing import StandardScaler

SEED = 1084
MIN_PRIMARY_LOADING = 0.45
RETENTION_RHO = 0.90
MODEL_FIELDS = ("item_ids", "mean", "scale", "components", "noise_variance")


class UnfitObservation(ValueError):
    """冻结答卷不足以拟合或打分。"""


class ModelMismatch(ValueError):
    """重建的模型无法与原报告输入摘要或载荷对齐。"""


def numeric_matrix(items, surveys):
    """按给定条目顺序把原始观察翻成可建模的数值（反向题先记 6 - 原始分）。"""
    numeric = []
    for survey in surveys:
        scores = {answer.item_id: answer.raw_value for answer in survey.marks}
        row = []
        for item in items:
            if item.id not in scores:
                raise UnfitObservation(f"冻结答卷缺少条目 {item.code}，无法验算。")
            row.append(6 - scores[item.id] if item.reversed else scores[item.id])
        numeric.append(row)
    return numeric


def input_digest(numeric):
    return sha256(json.dumps(numeric, separators=(",", ":")).encode()).hexdigest()


def _signature(findings):
    rows = findings.get("items") if isinstance(findings, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    signature = {}
    for row in rows:
        try:
            item_id = int(row["item_id"])
            signature[item_id] = tuple(round(float(value), 4) for value in row["loadings"])
        except (KeyError, TypeError, ValueError):
            return None
        if len(signature[item_id]) != 2:
            return None
    return signature


def _model_signature(model):
    try:
        ids = [int(value) for value in model["item_ids"]]
        components = np.asarray(model["components"], dtype=float)
    except (KeyError, TypeError, ValueError):
        return None
    if components.shape != (2, len(ids)):
        return None
    return {item_id: tuple(round(float(value), 4) for value in components[:, index])
            for index, item_id in enumerate(ids)}


def _usable_model(model):
    if not isinstance(model, dict) or any(field not in model for field in MODEL_FIELDS):
        return False
    try:
        ids = [int(value) for value in model["item_ids"]]
        mean = np.asarray(model["mean"], dtype=float)
        scale = np.asarray(model["scale"], dtype=float)
        components = np.asarray(model["components"], dtype=float)
        noise = np.asarray(model["noise_variance"], dtype=float)
    except (TypeError, ValueError):
        return False
    if components.shape != (2, len(ids)) or not 0 < len(ids):
        return False
    if mean.shape != (len(ids),) or scale.shape != (len(ids),) or noise.shape != (len(ids),):
        return False
    if len(set(ids)) != len(ids):
        return False
    if not np.all(np.isfinite(mean)) or not np.all(np.isfinite(components)) or not np.all(np.isfinite(noise)):
        return False
    return bool(np.all(scale > 0) and np.all(noise > 0))


def _fit_numeric(items, numeric):
    data = np.asarray(numeric, dtype=float)
    if data.ndim != 2 or data.shape[0] < 2 or data.shape[1] != len(items):
        raise UnfitObservation("冻结答卷样本不足，无法拟合。")
    if np.any(np.ptp(data, axis=0) == 0):
        raise UnfitObservation("有条目没有组内变化，无法拟合。请补采不同评分。")
    scaler = StandardScaler().fit(data)
    standardized = scaler.transform(data)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", ConvergenceWarning)
        factor = FactorAnalysis(n_components=2, rotation="varimax", random_state=SEED,
                                svd_method="lapack", max_iter=1000).fit(standardized)
    if any(issubclass(w.category, ConvergenceWarning) for w in seen):
        raise UnfitObservation("因子估计未收敛，不能据此修订观察表。")
    components = factor.components_.copy()
    for row in components:
        if row[np.argmax(abs(row))] < 0:
            row *= -1
    # Stable display order with the leading item first, independent of sign.
    components = np.asarray(sorted(components, key=lambda row: int(np.argmax(abs(row)))))
    details = []
    for i, (item, load) in enumerate(zip(items, components.T, strict=True)):
        main = int(np.argmax(abs(load))) + 1
        details.append({"item_id": item.id, "code": item.code, "reverse": item.reversed,
                        "loadings": [round(float(value), 4) for value in load],
                        "primary": main, "strong": bool(abs(load[main - 1]) >= MIN_PRIMARY_LOADING),
                        "communality": round(float(sum(load ** 2)), 4),
                        "residual": round(float(factor.noise_variance_[i]), 4)})
    digest = input_digest(numeric)
    return {"method": "FactorAnalysis / varimax", "dimensions": 2, "seed": SEED,
            "count": len(data), "iterations": int(factor.n_iter_),
            "log_likelihood": round(float(factor.loglike_[-1]), 4),
            "input_sha256": digest,
            "model": {
                "item_ids": [item.id for item in items],
                "mean": [float(value) for value in scaler.mean_],
                "scale": [float(value) for value in scaler.scale_],
                "components": [[float(value) for value in row] for row in components],
                "noise_variance": [float(value) for value in factor.noise_variance_],
                "seed": SEED,
                "input_sha256": digest,
            },
            "items": details}


def identify_factors(items, surveys):
    return _fit_numeric(items, numeric_matrix(items, surveys))


def resolve_model(items, surveys, findings):
    """返回核校时的模型参数；旧报告缺失参数时重建并核对摘要与载荷。

    返回 (model, meta)。任何无法与原报告对齐的情况都抛出 ModelMismatch，
    调用方据此拒绝验算而不是拿一个可疑模型打分。
    """
    if not isinstance(findings, dict):
        raise ModelMismatch("核校报告缺少载荷结果，不能验算。")
    target = _signature(findings)
    if target is None:
        raise ModelMismatch("核校报告缺少可核对的载荷，不能验算。")
    numeric = numeric_matrix(items, surveys)
    actual = input_digest(numeric)
    expected = findings.get("input_sha256")
    if expected and expected != actual:
        raise ModelMismatch("冻结答卷与报告输入摘要不一致，不能验算。")
    stored = findings.get("model")
    expected_ids = [int(item.id) for item in items]
    stored_digest = stored.get("input_sha256") if isinstance(stored, dict) else None
    if (_usable_model(stored) and [int(value) for value in stored["item_ids"]] == expected_ids
            and stored_digest == actual and _model_signature(stored) == target):
        return stored, {"rebuilt": False, "input_sha256": actual,
                        "seed": stored.get("seed", SEED)}
    rebuilt = _fit_numeric(items, numeric)
    if expected != rebuilt["input_sha256"]:
        raise ModelMismatch("重建模型的输入摘要与原始报告不一致，不能验算。")
    if _signature(rebuilt) != target:
        raise ModelMismatch("重建模型的载荷与原始报告不一致，不能验算。")
    return rebuilt["model"], {"rebuilt": True, "input_sha256": rebuilt["input_sha256"],
                              "seed": rebuilt["seed"]}


def _latent_scores(standardized, components, noise):
    weight = components / noise
    covariance = np.linalg.inv(np.eye(components.shape[0]) + weight @ components.T)
    return (standardized @ weight.T) @ covariance


def factor_scores(model, data, kept_ids=None):
    """用模型参数计算 Thomson 因子分；kept_ids 为空时按整张观察表打分。"""
    ids = [int(value) for value in model["item_ids"]]
    if kept_ids is None:
        index = list(range(len(ids)))
    else:
        positions = {item_id: offset for offset, item_id in enumerate(ids)}
        try:
            index = [positions[int(item_id)] for item_id in kept_ids]
        except KeyError as error:
            raise UnfitObservation("留题名单包含模型以外的条目。") from error
    mean = np.asarray(model["mean"], dtype=float)
    scale = np.asarray(model["scale"], dtype=float)
    components = np.asarray(model["components"], dtype=float)
    noise = np.asarray(model["noise_variance"], dtype=float)
    standardized = (np.asarray(data, dtype=float) - mean) / scale
    return _latent_scores(standardized[:, index], components[:, index], noise[index])


def score_subset(model, item_map, surveys, indices, kept_ids=None):
    """只对选中的答卷行打分，便于逐组验算而不用整表重复解析。"""
    items = [item_map[int(item_id)] for item_id in model["item_ids"]]
    numeric = numeric_matrix(items, [surveys[index] for index in indices])
    return factor_scores(model, numeric, kept_ids)


def group_correlations(full_scores, retained_scores, threshold=RETENTION_RHO):
    """逐因子比较整表与留题得分，返回每个因子的斯皮尔曼相关。"""
    correlations = []
    for factor in range(full_scores.shape[1]):
        before, after = full_scores[:, factor], retained_scores[:, factor]
        if len(before) < 2 or np.ptp(before) == 0 or np.ptp(after) == 0:
            correlations.append({"factor": factor + 1, "rho": None, "passed": False})
            continue
        rho = float(spearmanr(before, after).statistic)
        finite = bool(np.isfinite(rho))
        correlations.append({"factor": factor + 1,
                             "rho": round(rho, 6) if finite else None,
                             "passed": finite and rho >= threshold})
    return correlations
