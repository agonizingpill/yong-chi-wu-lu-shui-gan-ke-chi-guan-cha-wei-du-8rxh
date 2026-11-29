from uuid import uuid4

from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from .audit import record
from .cohort_models import Cohort
from .cohorts import load_wave
from .constants import ReportState, RetentionState
from .factor_math import RETENTION_RHO, group_correlations, resolve_model, score_subset
from .form_models import FormItem, Item
from .report_control import get_report
from .retention_models import RetentionCheck
from .settings import QUEUE_KEY, REDIS_URL
from .survey_models import Survey


def get_check(db, check_id, *, lock=False):
    query = select(RetentionCheck).where(RetentionCheck.id == check_id)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, "找不到留题验算单。")
    return row


def display_check(row):
    return {"id": row.id, "batch": row.batch, "report_id": row.report_id, "wave_id": row.wave_id,
            "code": row.code, "state": row.state, "requested_by": row.requested_by,
            "item_ids": row.item_ids, "results": row.results, "passed": row.passed,
            "error": row.error}


def _ordered_unique(values):
    seen, ordered = set(), []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def queue_checks(db, data, actor):
    """一次提交可带多份留题名单，每份单独落一条验算单，各算各的。"""
    report = get_report(db, data.report_id, lock=True)
    wave = load_wave(db, report.wave_id, lock=True)
    if report.state != ReportState.APPROVED or report.findings is None:
        raise HTTPException(409, "留题验算需要已核校的因子报告。")
    form_ids = list(db.scalars(select(FormItem.item_id).where(FormItem.form_id == wave.form_id)
                               .order_by(FormItem.position)))
    plan = []
    for candidate in data.lists:
        item_ids = _ordered_unique(int(item_id) for item_id in candidate)
        if len(item_ids) != len(candidate):
            raise HTTPException(409, "留题名单内不能有重复条目。")
        if not item_ids or not set(item_ids) < set(form_ids):
            raise HTTPException(409, "留题名单必须是本轮观察表的非空真子集。")
        plan.append(item_ids)
    if not plan:
        raise HTTPException(422, "请至少提交一份留题名单。")
    batch = "RB-" + uuid4().hex[:10].upper()
    rows = [RetentionCheck(batch=batch, report_id=report.id, wave_id=wave.id,
                           code="RC-" + uuid4().hex[:10].upper(), state=RetentionState.QUEUED,
                           requested_by=actor, item_ids=item_ids, passed=False)
            for item_ids in plan]
    db.add_all(rows)
    for row in rows:
        record(db, actor, "queue_retention_check", f"{row.code}/{wave.code}")
    db.commit()
    enqueue(rows)
    return rows


def enqueue(rows):
    """Redis 只负责唤醒；数据库里的排队记录才是持久队列。"""
    if not rows:
        return
    try:
        Redis.from_url(REDIS_URL, socket_timeout=3, socket_connect_timeout=2).lpush(
            QUEUE_KEY, *(f"retention:{row.id}" for row in rows))
    except RedisError:
        pass


def _form_items(db, wave):
    return db.scalars(select(Item).join(FormItem, FormItem.item_id == Item.id)
                      .where(FormItem.form_id == wave.form_id).order_by(FormItem.position)).all()


def _surveys(db, wave):
    return db.scalars(select(Survey).where(Survey.wave_id == wave.id).order_by(Survey.id)).all()


def _ensure_model(db, check, report):
    """解析或重建核校模型，并落库以便中断后复用同一套参数。"""
    if isinstance(check.model, dict) and check.model.get("item_ids") is not None:
        return check.model
    wave = load_wave(db, check.wave_id)
    surveys = _surveys(db, wave)
    if not surveys:
        raise ValueError("本轮没有冻结答卷可供验算。")
    model, meta = resolve_model(_form_items(db, wave), surveys, report.findings)
    results = dict(check.results or {})
    results["model"] = meta
    results["threshold"] = RETENTION_RHO
    results.setdefault("groups", [])
    check.model, check.results = model, results
    db.commit()
    return model


def _pending_groups(db, check):
    """已完整写入结果的组不再重算；半途留下的记录会被补算覆盖。"""
    done = {entry["code"] for entry in (check.results or {}).get("groups", [])
            if entry.get("spearman") and entry.get("count", 0) > 0}
    cohorts = db.scalars(select(Cohort).where(Cohort.wave_id == check.wave_id).order_by(Cohort.code)).all()
    return [cohort for cohort in cohorts if cohort.code not in done]


def _score_group(db, check, report, cohort):
    wave = load_wave(db, check.wave_id)
    items = _form_items(db, wave)
    surveys = _surveys(db, wave)
    members = [index for index, survey in enumerate(surveys) if survey.cohort_id == cohort.id]
    if not members:
        raise ValueError(f"教练组 {cohort.code} 没有冻结答卷，无法验算。")
    model = _ensure_model(db, check, report)
    item_map = {item.id: item for item in items}
    full = score_subset(model, item_map, surveys, members)
    retained = score_subset(model, item_map, surveys, members, check.item_ids)
    correlations = group_correlations(full, retained)
    return {"cohort_id": cohort.id, "code": cohort.code, "count": len(members),
            "spearman": correlations, "passed": all(row["passed"] for row in correlations)}


def run_check(db, check_id):
    """计算一张验算单；已算完的组保留结果，只补未完成的组。"""
    check = get_check(db, check_id, lock=True)
    if check.state not in (RetentionState.QUEUED, RetentionState.RUNNING):
        db.rollback()
        return False
    try:
        report = get_report(db, check.report_id)
        if report.state != ReportState.APPROVED or report.findings is None:
            raise ValueError("源报告已不是已核校状态，不能验算。")
        check.state = RetentionState.RUNNING
        results = dict(check.results or {})
        results["threshold"] = RETENTION_RHO
        results["groups"] = [entry for entry in results.get("groups", [])
                             if entry.get("spearman") and entry.get("count", 0) > 0]
        check.results = results
        db.commit()
        for cohort in _pending_groups(db, check):
            outcome = _score_group(db, check, report, cohort)
            groups = [entry for entry in check.results["groups"] if entry["code"] != outcome["code"]]
            check.results = dict(check.results, groups=groups + [outcome])
            db.commit()
        order = {cohort.code: index for index, cohort in enumerate(
            db.scalars(select(Cohort).where(Cohort.wave_id == check.wave_id).order_by(Cohort.code)).all())}
        results = dict(check.results)
        results["groups"] = sorted(results["groups"], key=lambda entry: order.get(entry["code"], 0))
        check.results = results
        check.passed = bool(results["groups"]) and all(entry["passed"] for entry in results["groups"])
        check.state, check.error = RetentionState.READY, None
        record(db, "worker", "retention_" + check.state, check.code)
        db.commit()
    except Exception as error:  # noqa: BLE001
        db.rollback()
        check = get_check(db, check_id, lock=True)
        check.state, check.error, check.passed = RetentionState.FAILED, str(error)[:240], False
        record(db, "worker", "retention_failed", check.code)
        db.commit()
    return True


def do_pending(db):
    pending = db.scalar(select(RetentionCheck)
                        .where(RetentionCheck.state.in_([RetentionState.QUEUED, RetentionState.RUNNING]))
                        .order_by(RetentionCheck.id).limit(1).with_for_update(skip_locked=True))
    if pending is None:
        return False
    return run_check(db, pending.id)
