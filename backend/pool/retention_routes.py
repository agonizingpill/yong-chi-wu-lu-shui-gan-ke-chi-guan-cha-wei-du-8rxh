from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from .auth import Current, Db, Supervisor
from .constants import RetentionState, Role
from .retention_control import display_check, get_check, queue_checks
from .retention_models import RetentionCheck

router = APIRouter(prefix="/retention", tags=["留题验算"])


class RetentionRequest(BaseModel):
    report_id: int = Field(gt=0)
    lists: list[list[int]] = Field(min_length=1, max_length=6)


@router.get("")
def list_checks(db: Db, actor: Current):
    query = select(RetentionCheck).order_by(RetentionCheck.id.desc())
    if actor.role == Role.VIEWER:
        query = query.where(RetentionCheck.state == RetentionState.READY, RetentionCheck.passed.is_(True))
    return [display_check(row) for row in db.scalars(query.limit(80))]


@router.get("/{check_id}")
def check_details(check_id: int, db: Db, actor: Current):
    row = get_check(db, check_id)
    if actor.role == Role.VIEWER and not (row.state == RetentionState.READY and row.passed):
        raise HTTPException(404, "找不到已通过的留题验算。")
    return display_check(row)


@router.post("", status_code=202)
def request_checks(body: RetentionRequest, db: Db, actor: Supervisor):
    return [display_check(row) for row in queue_checks(db, body, actor.username)]
