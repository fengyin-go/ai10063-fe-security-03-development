"""联合发布验收接口：预检、交付、审核席位、联合激活、线上清单核对。

所有接口都以发布号 + 入口（desk 反馈台 / app 业务入口）为主键，
两个入口独立交付、独立审核，只有同一版两边都通过才联合生效。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.release_acceptance import CHANNELS, ReleaseRoom, ReleaseRoomError

# 验收材料的存放根目录可用环境变量覆盖，便于测试隔离。
ROOM_ROOT = Path(os.environ.get("RELEASE_ROOM_ROOT", "runtime/release-room"))
room = ReleaseRoom(ROOM_ROOT)

router = APIRouter(prefix="/api/release-room", tags=["联合发布验收"])


def run(call, *args, **kwargs):
    """把领域规则错误翻译成统一结构的 HTTP 响应。"""
    try:
        return call(*args, **kwargs)
    except ReleaseRoomError as error:
        raise HTTPException(
            status_code=error.status,
            detail={"code": error.code, "message": error.message},
        )


class OpenPayload(BaseModel):
    release: str | None = None
    note: str = ""
    reviewers: dict[str, str] | None = None


class SubmitPayload(BaseModel):
    submitter: str = Field(min_length=1)
    package_dir: str | None = None
    # 内部排障附件路径；同名静态文件仍可公开，附件本身隔离交付。
    internal_attachments: list[str] = Field(default_factory=list)
    simulate_pack_failure: bool = False
    note: str = ""


class ApprovePayload(BaseModel):
    rev: int
    approver: str = Field(min_length=1)


class SeatTransferPayload(BaseModel):
    from_name: str = Field(min_length=1)
    to_name: str = Field(min_length=1)


class GrantPayload(BaseModel):
    reviewer: str = Field(min_length=1)


class OperatorPayload(BaseModel):
    operator: str = Field(min_length=1)


@router.get("/channels")
def channels() -> dict[str, Any]:
    return {
        "channels": [
            {"key": key, "label": label, "live_url": f"/live/{key}/"}
            for key, label in [
                ("desk", "反馈台静态目录"),
                ("app", "业务入口打包资产"),
            ]
        ]
    }


@router.post("/releases")
def open_release(payload: OpenPayload) -> dict[str, Any]:
    return run(room.open_release, payload.release, payload.note, payload.reviewers)


@router.get("/releases")
def list_releases() -> dict[str, Any]:
    return {"items": room.list_releases()}


@router.get("/releases/{release}")
def release_view(release: str) -> dict[str, Any]:
    return run(room.release_view, release)


@router.post("/preflight")
def preflight(package_dir: str) -> dict[str, Any]:
    """对任意本地试建包做预检：指出 404 映射与将被公开的具体静态文件。"""
    return run(room.preflight, Path(package_dir))


@router.post("/releases/{release}/channels/{channel}/submissions")
def submit(release: str, channel: str, payload: SubmitPayload) -> dict[str, Any]:
    return run(
        room.submit,
        release,
        channel,
        payload.submitter,
        Path(payload.package_dir) if payload.package_dir else None,
        [Path(item) for item in payload.internal_attachments],
        payload.simulate_pack_failure,
        payload.note,
    )


@router.get("/releases/{release}/channels/{channel}/revisions/{rev}")
def revision_view(release: str, channel: str, rev: int) -> dict[str, Any]:
    return run(room.get_revision, release, channel, rev)


@router.get("/releases/{release}/channels/{channel}/seat")
def seat_view(release: str, channel: str) -> dict[str, Any]:
    return run(room.seat_view, release, channel)


@router.post("/releases/{release}/channels/{channel}/seat/eligible")
def grant_eligible(release: str, channel: str, payload: GrantPayload) -> dict[str, Any]:
    return run(room.grant_reviewer, release, channel, payload.reviewer)


@router.post("/releases/{release}/channels/{channel}/seat/transfer")
def transfer_seat(
    release: str, channel: str, payload: SeatTransferPayload
) -> dict[str, Any]:
    return run(
        room.transfer_seat,
        release,
        channel,
        payload.from_name,
        payload.to_name,
    )


@router.post("/releases/{release}/channels/{channel}/approvals")
def approve(release: str, channel: str, payload: ApprovePayload) -> dict[str, Any]:
    return run(room.approve, release, channel, payload.rev, payload.approver)


@router.post("/releases/{release}/activate")
def activate(release: str, payload: OperatorPayload) -> dict[str, Any]:
    return run(room.activate, release, payload.operator)


@router.get("/releases/{release}/live-manifest")
def live_manifest(release: str) -> dict[str, Any]:
    """值班人核对联合生效的两份清单（含提交人、批准人、公开文件、隔离附件）。"""
    return run(room.live_manifest, release)


@router.get("/audit")
def audit(
    release: str | None = None,
    channel: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    return {"items": room.audit_tail(release=release, channel=channel, actor=actor)}
