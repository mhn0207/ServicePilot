"""沙盒退款核验的人工作业接口。所有身份均来自访问令牌。"""
import asyncio
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from agents.sandbox_tools import REVIEW_PATTERN
from tooling.sandbox_store import ReviewAlreadyDecided


ReviewId = Annotated[str, Path(pattern=f"^{REVIEW_PATTERN}$")]
QueueStatus = Literal["pending_manual_review", "approved", "rejected", "all"]


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approved", "rejected"]
    reason: str = Field(min_length=1, max_length=500)


def refund_review_router(get_store) -> APIRouter:
    router = APIRouter(tags=["Sandbox refund reviews"])

    def access(request, response, *, admin):
        response.headers["Cache-Control"] = "no-store"
        account = request.state.account
        if not account:
            raise HTTPException(401, "业务沙盒需要有效 Bearer Token")
        if admin and account["role"] != "admin":
            raise HTTPException(403, "该接口需要管理员权限")
        store = get_store()
        if store is None:
            raise HTTPException(404, "业务沙盒未启用")
        return store, account["user_id"]

    async def read_or_decide(operation, *args):
        try:
            result = await asyncio.to_thread(operation, *args)
        except ReviewAlreadyDecided:
            raise HTTPException(409, "该核验单已结案，请刷新查看最终决定") from None
        except sqlite3.Error:
            raise HTTPException(503, "业务沙盒暂时不可用") from None
        if result is None:
            raise HTTPException(404, "未找到沙盒退款核验单")
        return result

    @router.get("/sandbox/refund-reviews/{review_id}")
    async def customer_review(review_id: ReviewId, request: Request, response: Response):
        store, owner = access(request, response, admin=False)
        return await read_or_decide(store.refund_review, owner, review_id)

    @router.get("/admin/refund-reviews")
    async def queue(request: Request, response: Response, status: QueueStatus = "pending_manual_review",
                    limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
        store, _ = access(request, response, admin=True)
        return await read_or_decide(store.review_queue, status, limit, offset)

    @router.get("/admin/refund-reviews/{review_id}")
    async def admin_review(review_id: ReviewId, request: Request, response: Response):
        store, _ = access(request, response, admin=True)
        return await read_or_decide(store.admin_review, review_id)

    @router.post("/admin/refund-reviews/{review_id}/decision")
    async def decide(review_id: ReviewId, body: ReviewDecision, request: Request, response: Response):
        store, reviewer = access(request, response, admin=True)
        return await read_or_decide(store.decide_review, review_id, reviewer, body.decision, body.reason)

    return router
