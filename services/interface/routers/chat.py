"""
Router: /api/v1/chat — Chat API backed by PostgreSQL.

Provides a Matrix-compatible REST surface for the Flutter client.
All auth is via /chat/login + /chat/register which issue HMAC tokens
signed by routers.auth.create_access_token; subsequent calls attach
the token as X-Access-Token (or Authorization: Bearer).

Storage:
  - users  → chat_user (services.user_db)
  - rooms → chat_room + chat_room_member
  - messages → chat_message

The sync endpoint uses long-polling with a since parameter (Unix ms
or a base64-encoded pagination cursor) and returns a next_batch cursor.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Header, HTTPException, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from dependencies import verify_api_key
from routers.auth import (
    _hash_password,
    _verify_password,
    create_access_token,
    parse_access_token,
    log_audit,
)
from services.user_db import execute, fetch_all, fetch_one, managed_session

_log = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])


# ════════════════════════════════════════════════════════════════════
# Schemas
# ════════════════════════════════════════════════════════════════════

class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    display_name: Optional[str] = Field(None, max_length=256)
    client_uid: Optional[str] = Field(None, max_length=64)


class LoginRequest(BaseModel):
    username: str
    password: str


class AuthResponse(BaseModel):
    ok: bool = True
    data: dict


class DeleteAccountRequest(BaseModel):
    erase: bool = Field(False)


class SyncAccountRequest(BaseModel):
    local_uid: str
    password: Optional[str] = None
    display_name: Optional[str] = None


class SyncAccountResponse(BaseModel):
    ok: bool = True
    data: dict


class RoomResponse(BaseModel):
    ok: bool = True
    data: dict


class MessagesResponse(BaseModel):
    ok: bool = True
    data: dict


class SyncResponse(BaseModel):
    ok: bool = True
    data: dict


class CreateRoomRequest(BaseModel):
    name: Optional[str] = None
    topic: Optional[str] = None
    invite: Optional[list[str]] = None
    invitees: Optional[list[str]] = None  # alias for invite
    is_direct: bool = False

    @property
    def all_invitees(self) -> list[str]:
        seen: list[str] = []
        for lst in (self.invite, self.invitees):
            if lst:
                for x in lst:
                    if x not in seen:
                        seen.append(x)
        return seen


class SendMessageRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=8192)
    msgtype: str = Field("m.text", max_length=32)
    # 多媒体扩展：图片/视频/音频/文件用 url 引用 feed 媒体；位置用 location
    url: Optional[str] = Field(None, max_length=2048)
    mime: Optional[str] = Field(None, max_length=128)
    size: Optional[int] = Field(None, ge=0)
    # 位置消息：经纬度 + 描述
    lat: Optional[float] = None
    lon: Optional[float] = None
    # 通话信令
    call_state: Optional[str] = Field(None, max_length=32)  # offer/answer/candidate/ringing/end
    sdp: Optional[str] = Field(None, max_length=65536)
    # 消息元数据（扩展，JSON 序列化）
    extra: Optional[dict] = None


class DisplayNameRequest(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=256)


# ════════════════════════════════════════════════════════════════════
# Helpers — token extraction, user resolution, cursor encoding
# ════════════════════════════════════════════════════════════════════

def _extract_token(x_access_token: Optional[str], authorization: Optional[str]) -> Optional[str]:
    if x_access_token:
        return x_access_token
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return None


async def resolve_user_from_token(token: Optional[str]) -> Optional[dict]:
    """Return chat_user row dict given a valid HMAC token, else None."""
    if not token:
        return None
    try:
        payload = parse_access_token(token)
    except Exception:
        return None
    if payload is None:
        return None
    uid = payload.get("id")
    if not uid:
        return None
    row = await fetch_one(
        "SELECT * FROM chat_user WHERE id = CAST(:uid AS UUID) AND is_deleted = FALSE AND is_active = TRUE",
        {"uid": str(uid)},
    )
    if not row:
        return None
    # Reject tokens issued before the last logout
    logged_out_at = row.get("logged_out_at")
    if logged_out_at:
        try:
            token_iat = payload.get("iat", 0)
            # logged_out_at is a datetime; convert to epoch seconds
            from datetime import datetime, timezone
            if isinstance(logged_out_at, str):
                logged_out_at = datetime.fromisoformat(logged_out_at.replace("Z", "+00:00"))
            if isinstance(logged_out_at, datetime):
                logout_ts = int(logged_out_at.timestamp())
                if token_iat <= logout_ts:
                    return None
        except Exception:
            pass
    return row


async def _auth_user(
    x_access_token: Annotated[Optional[str], Header()] = None,
    authorization: Annotated[Optional[str], Header()] = None,
) -> dict:
    user = await resolve_user_from_token(_extract_token(x_access_token, authorization))
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
        )
    return user


# Cursor helpers — encode pagination state as URL-safe base64 JSON.
# We store both the last-seen microsecond timestamp and the last-seen row id
# so that two messages within the same microsecond cannot be re-returned.
def _encode_cursor(ts_ms: int, last_id: Optional[int] = None) -> str:
    obj: dict = {"ts": ts_ms}
    if last_id is not None:
        obj["id"] = int(last_id)
    raw = json.dumps(obj).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(cursor: str) -> tuple[int, Optional[int]]:
    """Return (ts_ms, last_id). Empty cursor → (0, None)."""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode())
        obj = json.loads(raw)
        ts = int(obj.get("ts") or 0)
        mid = obj.get("id")
        mid = int(mid) if mid is not None else None
        return ts, mid
    except Exception:
        try:
            return int(cursor), None
        except Exception:
            return 0, None


def _row_to_room(row: dict) -> dict:
    return {
        "room_id": str(row["id"]) if not str(row["id"]).startswith("!") else str(row["id"]),
        "name": row.get("name"),
        "topic": row.get("description"),
        "is_direct": row.get("room_type") == "dm",
    }


def _row_to_message(row: dict) -> dict:
    sent_at = row.get("sent_at")
    if sent_at is None:
        ts = 0
    elif isinstance(sent_at, (int, float)):
        ts = int(sent_at)
    else:
        # datetime → ms since epoch
        try:
            ts = int(sent_at.timestamp() * 1000)
        except Exception:
            ts = 0
    return {
        "event_id": row.get("server_msg_id") or str(row["id"]),
        "room_id": str(row["room_id"]),
        "sender": str(row["sender_id"]),
        "msgtype": row.get("msg_type") or "m.text",
        "body": row.get("content") or "",
        "timestamp": ts,
        "url": row.get("content_url") if "content_url" in row.keys() else None,
        "mime": row.get("mime_type") if "mime_type" in row.keys() else None,
        "size": row.get("size_bytes") if "size_bytes" in row.keys() else None,
        "lat": row.get("lat") if "lat" in row.keys() else None,
        "lon": row.get("lon") if "lon" in row.keys() else None,
        "call_state": row.get("call_state") if "call_state" in row.keys() else None,
        "sdp": row.get("sdp") if "sdp" in row.keys() else None,
    }


# ════════════════════════════════════════════════════════════════════
# Auth endpoints
# ════════════════════════════════════════════════════════════════════

@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(
    req: RegisterRequest,
    auth: str = Depends(verify_api_key),
):
    async with managed_session() as sess:
        existing = (await sess.execute(
            text("SELECT id, username FROM chat_user WHERE username = :u AND is_deleted = FALSE"),
            {"u": req.username},
        )).first()
        if existing:
            raise HTTPException(409, "用户名已存在")

        uid = uuid.uuid4()
        pwd_hash = _hash_password(req.password)
        await sess.execute(text(
            """INSERT INTO chat_user
               (id, username, display_name, password_hash, client_uid, sync_status, is_active, is_deleted)
               VALUES (:id, :u, :dn, :ph, :cuid, 'synced', TRUE, FALSE)
            """
        ), {
            "id": str(uid),
            "u": req.username,
            "dn": req.display_name,
            "ph": pwd_hash,
            "cuid": req.client_uid,
        })
        await sess.commit()

    token = create_access_token(str(uid), req.username)
    log_audit(actor=req.username, action="register", resource=f"chat_user:{uid}",
              detail={"client_uid": req.client_uid})
    return {
        "ok": True,
        "data": {
            "user_id": str(uid),
            "access_token": token,
            "device_id": None,
            "home_server": "zzcc.local",
        },
    }


@router.post("/login", response_model=AuthResponse)
async def login(
    req: LoginRequest,
    auth: str = Depends(verify_api_key),
):
    row = await fetch_one(
        "SELECT * FROM chat_user WHERE username = :u AND is_deleted = FALSE AND is_active = TRUE",
        {"u": req.username},
    )
    if not row or not row.get("password_hash"):
        raise HTTPException(401, "用户不存在或密码错误")
    if not _verify_password(req.password, row["password_hash"]):
        raise HTTPException(401, "用户不存在或密码错误")

    await execute(
        "UPDATE chat_user SET last_login_at = NOW(), logged_out_at = NULL, updated_at = NOW() WHERE id = :id",
        {"id": str(row["id"])},
    )
    token = create_access_token(str(row["id"]), row["username"])
    log_audit(actor=row["username"], action="login", resource=f"chat_user:{row['id']}")
    return {
        "ok": True,
        "data": {
            "user_id": str(row["id"]),
            "access_token": token,
            "device_id": None,
            "home_server": "zzcc.local",
            "display_name": row.get("display_name"),
        },
    }


@router.post("/logout")
async def logout(
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    uid = str(user["id"])
    await execute(
        "UPDATE chat_user SET logged_out_at = NOW(), updated_at = NOW() WHERE id = :id",
        {"id": uid},
    )
    log_audit(actor=user["username"], action="logout", resource=f"chat_user:{uid}")
    return {"ok": True, "data": {"message": "Logged out", "user_id": uid}}


class DeleteAccountRequest(BaseModel):
    erase: bool = False


@router.post("/delete-account")
async def delete_account(
    req: DeleteAccountRequest = DeleteAccountRequest(),
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    uid = str(user["id"])
    if req.erase:
        await execute(
            "UPDATE chat_user SET is_deleted = TRUE, is_active = FALSE, updated_at = NOW() WHERE id = :id",
            {"id": uid},
        )
        await execute(
            "UPDATE chat_identity_binding SET binding_value = CONCAT('deleted:', binding_value) WHERE user_id = :id",
            {"id": uid},
        )
        await execute(
            "UPDATE chat_room_member SET user_id = gen_random_uuid() WHERE user_id = :id",
            {"id": uid},
        )
        await execute(
            "UPDATE chat_message SET is_deleted = TRUE WHERE sender_id = :id",
            {"id": uid},
        )
    else:
        await execute(
            "UPDATE chat_user SET is_active = FALSE, updated_at = NOW() WHERE id = :id",
            {"id": uid},
        )
    log_audit(actor=user["username"], action="delete_account",
              resource=f"chat_user:{uid}", detail={"erase": req.erase})
    return {"ok": True, "data": {"user_id": uid, "erase": req.erase}}


@router.post("/sync-account", response_model=SyncAccountResponse, status_code=status.HTTP_201_CREATED)
async def sync_account(
    req: SyncAccountRequest,
    auth: str = Depends(verify_api_key),
):
    """Upsert a locally-created account onto the server by local_uid (client_uid)."""
    row = await fetch_one(
        "SELECT * FROM chat_user WHERE client_uid = :cuid AND is_deleted = FALSE",
        {"cuid": req.local_uid},
    )
    was_created = False
    async with managed_session() as sess:
        if row:
            sets = "display_name = COALESCE(:dn, display_name), updated_at = NOW(), sync_status = 'synced'"
            if req.password:
                sets += ", password_hash = :ph"
            await sess.execute(text(
                f"UPDATE chat_user SET {sets} WHERE id = :id"
            ), {
                "id": str(row["id"]),
                "dn": req.display_name,
                "ph": _hash_password(req.password) if req.password else None,
            })
        else:
            uid = uuid.uuid4()
            await sess.execute(text(
                """INSERT INTO chat_user
                   (id, username, display_name, password_hash, client_uid, sync_status, is_active, is_deleted)
                   VALUES (:id, :u, :dn, :ph, :cuid, 'synced', TRUE, FALSE)
                """
            ), {
                "id": str(uid),
                "u": req.local_uid,
                "dn": req.display_name,
                "ph": _hash_password(req.password) if req.password else None,
                "cuid": req.local_uid,
            })
            row = {
                "id": str(uid),
                "username": req.local_uid,
                "display_name": req.display_name,
                "password_hash": _hash_password(req.password) if req.password else None,
            }
            was_created = True
        await sess.commit()

    token = create_access_token(str(row["id"]), row["username"])
    log_audit(actor=row["username"], action="sync_account",
              resource=f"chat_user:{row['id']}", detail={"created": was_created})
    return {
        "ok": True,
        "data": {
            "user_id": str(row["id"]),
            "access_token": token,
            "was_created": was_created,
        },
    }


# ════════════════════════════════════════════════════════════════════
# Profile endpoints
# ════════════════════════════════════════════════════════════════════

@router.get("/profile/{user_id}", response_model=RoomResponse)
async def get_profile(
    user_id: str,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    row = await fetch_one(
        "SELECT id, username, display_name, avatar_url, is_active, created_at FROM chat_user WHERE id = CAST(:id AS UUID) AND is_deleted = FALSE",
        {"id": user_id},
    )
    if not row:
        raise HTTPException(404, "用户不存在")
    return {"ok": True, "data": {
        "user_id": str(row["id"]),
        "name": row.get("display_name") or row.get("username"),
        "display_name": row.get("display_name"),
        "username": row.get("username"),
        "avatar_url": row.get("avatar_url"),
        "active": row.get("is_active"),
    }}


@router.put("/profile/displayname", response_model=RoomResponse)
async def set_display_name(
    body: DisplayNameRequest,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    await execute(
        "UPDATE chat_user SET display_name = :dn, updated_at = NOW() WHERE id = :id",
        {"dn": body.display_name, "id": str(user["id"])},
    )
    log_audit(actor=user["username"], action="set_display_name", resource=f"chat_user:{user['id']}")
    return {"ok": True, "data": {"user_id": str(user["id"]), "display_name": body.display_name}}


# ════════════════════════════════════════════════════════════════════
# Room endpoints
# ════════════════════════════════════════════════════════════════════

@router.get("/rooms", response_model=RoomResponse)
async def list_rooms(
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    rooms = await fetch_all(
        """SELECT r.*,
                  (SELECT COUNT(*) FROM chat_message m
                     WHERE m.room_id = r.id AND m.is_deleted = FALSE
                       AND m.sender_id <> :me) AS unread_count,
                  (SELECT m2.content FROM chat_message m2
                     WHERE m2.room_id = r.id AND m2.is_deleted = FALSE
                     ORDER BY m2.sent_at DESC LIMIT 1) AS last_body,
                  (SELECT m3.sent_at FROM chat_message m3
                     WHERE m3.room_id = r.id AND m3.is_deleted = FALSE
                     ORDER BY m3.sent_at DESC LIMIT 1) AS last_ts
            FROM chat_room r
            JOIN chat_room_member rm ON rm.room_id = r.id
            WHERE r.id IS NOT NULL AND r.is_deleted = FALSE
              AND rm.user_id = CAST(:me AS UUID)""",
        {"me": str(user["id"])},
    )
    payload = []
    for r in rooms:
        d = _row_to_room(r)
        d["unread_count"] = int(r.get("unread_count") or 0)
        d["last_message"] = r.get("last_body")
        d["last_message_ts"] = int(r["last_ts"].timestamp() * 1000) if r.get("last_ts") and hasattr(r["last_ts"], "timestamp") else None
        payload.append(d)
    return {"ok": True, "data": {"rooms": payload}}


@router.post("/rooms", response_model=RoomResponse, status_code=status.HTTP_201_CREATED)
async def create_room(
    req: CreateRoomRequest,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    room_id = uuid.uuid4()
    uid = str(user["id"])
    async with managed_session() as sess:
        await sess.execute(text(
            """INSERT INTO chat_room (id, name, description, room_type, owner_id, is_deleted)
               VALUES (:id, :name, :topic, :rtype, CAST(:owner AS UUID), FALSE)
            """
        ), {
            "id": str(room_id),
            "name": req.name,
            "topic": req.topic,
            "rtype": "dm" if req.is_direct else "private",
            "owner": uid,
        })
        await sess.execute(text(
            """INSERT INTO chat_room_member (room_id, user_id, role)
               VALUES (CAST(:rid AS UUID), CAST(:uid AS UUID), 'owner')
            """
        ), {"rid": str(room_id), "uid": uid})
        for invitee in req.all_invitees:
            try:
                await sess.execute(text(
                    """INSERT INTO chat_room_member (room_id, user_id, role)
                       VALUES (CAST(:rid AS UUID), CAST(:inv AS UUID), 'member')
                       ON CONFLICT DO NOTHING
                    """
                ), {"rid": str(room_id), "inv": invitee})
            except Exception as exc:
                _log.warning("invite_skip %s: %s", invitee, exc)
        await sess.commit()

    log_audit(actor=user["username"], action="create_room",
              resource=f"chat_room:{room_id}")
    return {
        "ok": True,
        "data": {
            "room_id": str(room_id),
            "name": req.name,
            "topic": req.topic,
            "is_direct": req.is_direct,
        },
    }


@router.post("/rooms/{room_id}/join", response_model=RoomResponse)
async def join_room(
    room_id: str,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    room_id_u = uuid.UUID(room_id)
    uid = str(user["id"])
    await execute(
        """INSERT INTO chat_room_member (room_id, user_id, role)
           VALUES (CAST(:rid AS UUID), CAST(:uid AS UUID), 'member')
           ON CONFLICT (room_id, user_id) DO NOTHING
        """,
        {"rid": str(room_id_u), "uid": uid},
    )
    log_audit(actor=user["username"], action="join_room",
              resource=f"chat_room:{room_id}")
    return {"ok": True, "data": {"room_id": str(room_id_u), "action": "joined"}}


@router.post("/rooms/{room_id}/leave")
async def leave_room(
    room_id: str,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    try:
        rid = str(uuid.UUID(room_id))
    except Exception:
        raise HTTPException(400, "invalid room_id")
    await execute(
        "DELETE FROM chat_room_member WHERE room_id = CAST(:rid AS UUID) AND user_id = CAST(:uid AS UUID)",
        {"rid": rid, "uid": str(user["id"])},
    )
    log_audit(actor=user["username"], action="leave_room",
              resource=f"chat_room:{rid}")
    return {"ok": True, "data": {"room_id": rid, "action": "left"}}


# ════════════════════════════════════════════════════════════════════
# Message endpoints
# ════════════════════════════════════════════════════════════════════

@router.get("/rooms/{room_id}/messages", response_model=MessagesResponse)
async def get_messages(
    room_id: str,
    limit: int = 50,
    from_token: Optional[str] = None,
    from_start: bool = False,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    try:
        rid = str(uuid.UUID(room_id))
    except Exception:
        raise HTTPException(400, "invalid room_id")
    limit = min(max(limit, 1), 500)

    since_ms, since_id = _decode_cursor(from_token) if from_token else (0, None)
    if since_ms > 0 or since_id is not None:
        rows = await fetch_all(
            """SELECT * FROM chat_message
               WHERE room_id = CAST(:rid AS UUID) AND is_deleted = FALSE
                 AND sent_at >= to_timestamp(:ts / 1000.0)
               ORDER BY sent_at ASC, id ASC
               LIMIT :lim""",
            {"rid": rid, "ts": since_ms, "lim": limit},
        )
        # Skip rows at or before the cursor (idempotent pagination).
        if since_id is None:
            rows = [r for r in rows if _row_to_message(r)["timestamp"] > since_ms]
        else:
            rows = [r for r in rows if int(r["id"]) > since_id]
    else:
        if from_start:
            rows = await fetch_all(
                """SELECT * FROM chat_message
                   WHERE room_id = CAST(:rid AS UUID) AND is_deleted = FALSE
                   ORDER BY sent_at ASC, id ASC
                   LIMIT :lim""",
                {"rid": rid, "lim": limit},
            )
        else:
            rows = await fetch_all(
                """SELECT * FROM chat_message
                   WHERE room_id = CAST(:rid AS UUID) AND is_deleted = FALSE
                   ORDER BY sent_at DESC
                   LIMIT :lim""",
                {"rid": rid, "lim": limit},
            )
            rows.reverse()

    messages = [_row_to_message(r) for r in rows]
    next_batch = None
    if messages:
        last = rows[-1]
        last_id = int(last["id"]) if "id" in last else None
        next_batch = _encode_cursor(messages[-1]["timestamp"], last_id)
    return {"ok": True, "data": {"messages": messages, "next_batch": next_batch}}


@router.post("/rooms/{room_id}/messages", response_model=RoomResponse)
async def send_message(
    room_id: str,
    req: SendMessageRequest,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    try:
        rid = str(uuid.UUID(room_id))
    except Exception:
        raise HTTPException(400, "invalid room_id")
    uid = str(user["id"])

    member = await fetch_one(
        "SELECT room_id FROM chat_room_member WHERE room_id = CAST(:rid AS UUID) AND user_id = CAST(:uid AS UUID)",
        {"rid": rid, "uid": uid},
    )
    if not member:
        raise HTTPException(403, "not a member of this room")

    server_msg_id = f"${uuid.uuid4()}"
    client_msg_id = f"msg-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    # 校验消息类型：允许 Matrix 风格类型 + 多媒体扩展
    _allowed = {"m.text", "m.image", "m.audio", "m.video", "m.file", "m.location", "m.call"}
    mt = req.msgtype if req.msgtype in _allowed else "m.text"
    await execute(
        """INSERT INTO chat_message
           (room_id, sender_id, content, msg_type, client_msg_id, server_msg_id,
            content_url, mime_type, size_bytes, lat, lon, call_state, sdp)
           VALUES (CAST(:rid AS UUID), CAST(:uid AS UUID), :body, :mt, :cid, :sid,
                   :curl, :mime, :size, :lat, :lon, :cstate, :sdp)
        """,
        {"rid": rid, "uid": uid, "body": req.body, "mt": mt, "cid": client_msg_id,
         "sid": server_msg_id, "curl": req.url, "mime": req.mime, "size": req.size,
         "lat": req.lat, "lon": req.lon, "cstate": req.call_state, "sdp": req.sdp},
    )
    log_audit(actor=user["username"], action="send_message",
              resource=f"chat_room:{rid}")
    return {"ok": True, "data": {
        "event_id": server_msg_id,
        "room_id": rid,
        "sender": uid,
        "msgtype": mt,
        "body": req.body,
        "timestamp": int(time.time() * 1000),
        "url": req.url,
        "mime": req.mime,
        "size": req.size,
        "lat": req.lat,
        "lon": req.lon,
        "call_state": req.call_state,
    }}


# ════════════════════════════════════════════════════════════════════
# Sync (long-polling)
# ════════════════════════════════════════════════════════════════════

_SYNC_MAX_WAIT_S = 30.0
_SYNC_POLL_INTERVAL_S = 1.0


@router.get("/sync", response_model=SyncResponse)
async def sync(
    since: Optional[str] = None,
    timeout: int = 30000,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    """Long-poll for new messages. Returns per-room new_messages and next_batch."""
    uid = str(user["id"])
    max_wait_s = min(max(timeout, 0) / 1000.0, _SYNC_MAX_WAIT_S)
    deadline = time.monotonic() + max_wait_s

    since_ts_ms, since_id = _decode_cursor(since) if since else (0, None)
    if since_ts_ms <= 0:
        since_ts_ms = 0

    result: dict = {"rooms": {}}
    next_batch_ts = since_ts_ms
    next_batch_id = since_id

    while True:
        new_messages_by_room: dict[str, list[dict]] = {}
        if since_id is None and since_ts_ms == 0:
            rows = await fetch_all(
                """SELECT m.id, m.room_id, m.sender_id, m.content, m.msg_type,
                         m.client_msg_id, m.server_msg_id, m.sent_at
                   FROM chat_message m
                   JOIN chat_room_member rm ON rm.room_id = m.room_id
                   WHERE m.is_deleted = FALSE
                     AND rm.user_id = CAST(:uid AS UUID)
                   ORDER BY m.sent_at ASC, m.id ASC
                   LIMIT 500""",
                {"uid": uid},
            )
        else:
            rows = await fetch_all(
                """SELECT m.id, m.room_id, m.sender_id, m.content, m.msg_type,
                         m.client_msg_id, m.server_msg_id, m.sent_at
                   FROM chat_message m
                   JOIN chat_room_member rm ON rm.room_id = m.room_id
                   WHERE m.is_deleted = FALSE
                     AND rm.user_id = CAST(:uid AS UUID)
                     AND m.sent_at >= to_timestamp(:ts / 1000.0)
                   ORDER BY m.sent_at ASC, m.id ASC
                   LIMIT 500""",
                {"uid": uid, "ts": since_ts_ms},
            )
            if since_id is not None:
                rows = [r for r in rows if int(r["id"]) > since_id]
            else:
                rows = [r for r in rows if _row_to_message(r)["timestamp"] > since_ts_ms]

        if rows:
            for r in rows:
                msg = _row_to_message(r)
                rid = msg["room_id"]
                new_messages_by_room.setdefault(rid, []).append(msg)
                ts = msg["timestamp"]
                if ts > next_batch_ts:
                    next_batch_ts = ts
                next_batch_id = int(r["id"])

        if new_messages_by_room:
            for rid, msgs in new_messages_by_room.items():
                result["rooms"].setdefault(rid, {"new_messages": [], "limited": False, "prev_batch": None})
                result["rooms"][rid]["new_messages"].extend(msgs)

        if new_messages_by_room or time.monotonic() >= deadline:
            break
        await asyncio.sleep(_SYNC_POLL_INTERVAL_S)

    result["next_batch"] = _encode_cursor(next_batch_ts, next_batch_id)
    return {"ok": True, "data": result}


# ════════════════════════════════════════════════════════════════════
# SNN 聊天智能体（微信式交互窗口）
# ════════════════════════════════════════════════════════════════════

# SNN 智能体固定用户名（聊天窗口对话对象）
_SNN_BOT_USERNAME = "snn_bot"
_SNN_ADMIN_USERNAME = "snn_admin_user"


async def _get_or_create_snn_bot() -> dict:
    """获取或创建 SNN 智能体账号（聊天窗口对话对象）。

    幂等：存在则返回，不存在则创建（固定 client_uid 标识）。
    密码用固定哈希（无实际登录需求，仅供房间成员引用）。
    """
    bot = await fetch_one(
        "SELECT id, username, display_name, client_uid FROM chat_user WHERE username = :u",
        {"u": _SNN_BOT_USERNAME},
    )
    if bot:
        return bot
    bot_id = str(uuid.uuid4())
    pw_hash = _hash_password(uuid.uuid4().hex)  # 随机密码，不可登录
    await execute(
        """INSERT INTO chat_user (id, username, password_hash, display_name, client_uid, role)
           VALUES (CAST(:id AS UUID), :u, :ph, 'SNN 智能体', 'snn-bot-001', 'bot')
        """,
        {"id": bot_id, "u": _SNN_BOT_USERNAME, "ph": pw_hash},
    )
    bot = await fetch_one(
        "SELECT id, username, display_name, client_uid FROM chat_user WHERE username = :u",
        {"u": _SNN_BOT_USERNAME},
    )
    return bot or {"id": bot_id, "username": _SNN_BOT_USERNAME, "display_name": "SNN 智能体"}


async def _get_or_create_snn_admin() -> dict:
    """获取或创建管理平台聊天者账号（与 SNN 智能体对话的"管理员"身份）。

    管理平台是内部工具，无真实用户登录。用固定账号代表"管理员"
    与 SNN 对话，消息 sender 可区分（admin vs bot）。
    """
    admin = await fetch_one(
        "SELECT id, username, display_name FROM chat_user WHERE username = :u",
        {"u": _SNN_ADMIN_USERNAME},
    )
    if admin:
        return admin
    admin_id = str(uuid.uuid4())
    pw_hash = _hash_password(uuid.uuid4().hex)  # 随机密码，不可登录
    await execute(
        """INSERT INTO chat_user (id, username, password_hash, display_name, client_uid, role)
           VALUES (CAST(:id AS UUID), :u, :ph, '管理员', 'snn-admin-001', 'admin')
        """,
        {"id": admin_id, "u": _SNN_ADMIN_USERNAME, "ph": pw_hash},
    )
    admin = await fetch_one(
        "SELECT id, username, display_name FROM chat_user WHERE username = :u",
        {"u": _SNN_ADMIN_USERNAME},
    )
    return admin or {"id": admin_id, "username": _SNN_ADMIN_USERNAME, "display_name": "管理员"}


class SnnChatStartRequest(BaseModel):
    """启动 SNN 聊天：获取/创建 SNN 智能体 DM 房间。"""
    auto_create: bool = True


@router.post("/snn/start", response_model=RoomResponse)
async def snn_chat_start(
    req: SnnChatStartRequest,
    auth: str = Depends(verify_api_key),
):
    """获取或创建管理员与 SNN 智能体的 DM 房间（管理平台用，无需用户登录）。

    返回：{bot, admin, room, admin_access_token}。
    admin_access_token 是管理平台聊天者账号的访问令牌，前端用它作为
    Bearer 调 send_message/reply——消息 sender 区分管理员/SNN。
    幂等：已存在 admin+bot 的 DM 则复用，否则创建。
    """
    bot = await _get_or_create_snn_bot()
    admin = await _get_or_create_snn_admin()
    bot_id = str(bot["id"])
    admin_id = str(admin["id"])

    # 查找已存在的 admin+bot DM 房间
    existing = await fetch_one(
        """SELECT r.id FROM chat_room r
           JOIN chat_room_member m1 ON m1.room_id = r.id AND m1.user_id = CAST(:admin AS UUID)
           JOIN chat_room_member m2 ON m2.room_id = r.id AND m2.user_id = CAST(:bot AS UUID)
           WHERE r.room_type = 'dm' AND r.is_deleted = FALSE
           LIMIT 1""",
        {"admin": admin_id, "bot": bot_id},
    )
    if existing:
        room_id = str(existing["id"])
    else:
        room_id = str(uuid.uuid4())
        async with managed_session() as sess:
            await sess.execute(text(
                """INSERT INTO chat_room (id, name, description, room_type, owner_id, is_deleted)
                   VALUES (:id, 'SNN 智能体', '与 SNN 智能体的对话', 'dm', CAST(:bot AS UUID), FALSE)
                """
            ), {"id": room_id, "bot": bot_id})
            await sess.execute(text(
                """INSERT INTO chat_room_member (room_id, user_id, role)
                   VALUES (CAST(:rid AS UUID), CAST(:bot AS UUID), 'bot')
                """
            ), {"rid": room_id, "bot": bot_id})
            await sess.execute(text(
                """INSERT INTO chat_room_member (room_id, user_id, role)
                   VALUES (CAST(:rid AS UUID), CAST(:admin AS UUID), 'member')
                """
            ), {"rid": room_id, "admin": admin_id})
            await sess.commit()

    admin_token = create_access_token(admin_id, admin.get("username", _SNN_ADMIN_USERNAME), "admin")

    return {"ok": True, "data": {
        "bot": {"id": bot_id, "username": bot.get("username"), "display_name": bot.get("display_name")},
        "admin": {"id": admin_id, "username": admin.get("username"), "display_name": admin.get("display_name")},
        "room": {"room_id": room_id, "name": "SNN 智能体", "is_direct": True},
        "admin_access_token": admin_token,
    }}


@router.get("/snn/bot", response_model=RoomResponse)
async def snn_chat_bot(
    auth: str = Depends(verify_api_key),
):
    """获取 SNN 智能体账号信息（不创建房间，管理平台用）。"""
    bot = await _get_or_create_snn_bot()
    return {"ok": True, "data": {
        "bot": {"id": str(bot["id"]), "username": bot.get("username"), "display_name": bot.get("display_name")},
    }}


class ChatMediaUploadResponse(BaseModel):
    ok: bool = True
    data: dict


@router.post("/media", response_model=ChatMediaUploadResponse)
async def chat_media_upload(
    file: UploadFile = File(...),
    auth: str = Depends(verify_api_key),
):
    """微信式聊天多媒体上传（图片/语音/视频/文件）。

    复用 feed 媒体存储（MediaStore），返回可访问 URL。
    前端拿到 URL 后以 m.image/m.audio/m.video/m.file 类型发消息。
    管理平台用——仅需 X-API-Key，不要求用户登录。
    """
    try:
        from services import feed as feed_svc
    except Exception as exc:
        raise HTTPException(500, f"feed service unavailable: {exc}")
    data = await file.read()
    if len(data) > feed_svc._MAX_UPLOAD_BYTES:
        raise HTTPException(413, "文件过大")
    ext = feed_svc._safe_ext(file.filename or "")
    store = feed_svc.media_store()
    media_id = feed_svc.new_media_id()
    path, url = store.save(media_id, ext, data)
    mime = feed_svc._MEDIA_MIME.get(ext, file.content_type or "application/octet-stream")
    kind = ("image" if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}
            else "audio" if ext in {".mp3", ".m4a", ".aac"}
            else "video" if ext in {".mp4", ".m4v", ".mov", ".webm"}
            else "file")
    log_audit(actor=user["username"], action="chat_media_upload",
              resource=f"media:{media_id}")
    return {"ok": True, "data": {
        "media_id": media_id,
        "url": url,
        "kind": kind,
        "mime": mime,
        "size": len(data),
    }}


class SnnCallRequest(BaseModel):
    room_id: str
    call_state: str = Field(..., max_length=32)  # offer/answer/candidate/ringing/end
    sdp: Optional[str] = Field(None, max_length=65536)
    # 流信息（SRS）：语音/视频通话用 RTMP 推流，Web 拉 HLS/WebRTC
    stream_id: Optional[str] = Field(None, max_length=128)
    hls_url: Optional[str] = Field(None, max_length=512)


class SnnCallResponse(BaseModel):
    ok: bool = True
    data: dict


@router.post("/call", response_model=SnnCallResponse)
async def snn_call(
    req: SnnCallRequest,
    user: dict = Depends(_auth_user),
    auth: str = Depends(verify_api_key),
):
    """通话信令：SNN 语音/视频通话信令转发。

    SRS 流约定：
      - 主叫推 RTMP rtmp://127.0.0.1:1935/live/{stream_id}
      - 对端拉 HLS http://127.0.0.1:8090/hls/live/{stream_id}/index.m3u8
    call_state: offer/answer/candidate/ringing/end
    """
    try:
        from services import feed as feed_svc
        srs = feed_svc.srs_client()
    except Exception:
        srs = None
    stream_id = req.stream_id or f"snn_call_{uuid.uuid4().hex[:10]}"
    info = {}
    if srs is not None:
        try:
            info = await srs.get_stream_info("live", stream_id)
        except Exception:
            info = {}
    return {"ok": True, "data": {
        "call_state": req.call_state,
        "room_id": req.room_id,
        "stream_id": stream_id,
        "rtmp_url": f"rtmp://127.0.0.1:1935/live/{stream_id}",
        "hls_url": f"http://127.0.0.1:8090/hls/live/{stream_id}/index.m3u8",
        "stream_active": bool(info.get("active")),
        "sdp": req.sdp,
    }}


class SnnReplyRequest(BaseModel):
    room_id: str
    question: str = Field(..., min_length=1, max_length=8192)
    session_id: Optional[str] = Field(None, max_length=64)
    engine: str = Field("v2", max_length=16)


class SnnReplyResponse(BaseModel):
    ok: bool = True
    data: dict


async def _llm_teacher_task(signal, memory_context, snn_dec, llm_dec=None):
    """LLM 教师蒸馏——响应发出后执行（2026-12-28）。

    背景：原实现串在 snn_reply 请求路径上，每次聊天回复都要
    `await engine._llm_reasoning(...)`（实测 ~5s，超时 30s）+ 
    `train_from_feedback`（2.7s），端到端 7~8s。而这两步只产出学习信号，
    不参与回复内容（回复已由 SNN 语块 / 算术结果给出）。
    改为 Starlette BackgroundTasks：响应先返回，学习在后台完成。

    失败不影响回复，仅记 warning。
    """
    try:
        from services.brain import reasoning as _rsn
        from services.brain import snn_region as _snn_mod

        if llm_dec is None and getattr(_rsn.engine, "llm_api_key", None):
            _llm_teach_res = await _rsn.engine._llm_reasoning(
                signal, [], memory_context or {}, intent="chitchat",
            )
            if _llm_teach_res is not None:
                llm_dec = _llm_teach_res.decision
        if not llm_dec:
            return
        _was_correct = (snn_dec == llm_dec)
        # 2026-12-29：train_from_feedback 是同步 CPU（实测 2.7s，含 _auto_save
        # 的 json.dumps ~400ms）。BackgroundTasks 跑在事件循环线程里，同步调用
        # 会把整个循环堵死：log_decision / remember / 其它脑区全部被拖到 2~7s，
        # SNN 区甚至被协调器 2s 预算杀掉退化成 concepts JSON。改到工作线程。
        _train = await asyncio.to_thread(
            _snn_mod.snn_region.train_from_feedback,
            signal=signal,
            correct_decision=llm_dec,
            was_correct=_was_correct,
            wrong_decision=snn_dec or llm_dec,
        )
        _log.info("chat llm_teach: snn=%s llm=%s correct=%s train=%s",
                  snn_dec, llm_dec, _was_correct, _train.get("ok"))
    except Exception as _exc:
        _log.warning("chat llm_teach failed: %s", _exc)


def _snn_bit_readout(memory_updates) -> Optional[dict]:
    """从 memory_updates 取 SNN 位读出账本（2027-01-01，§8.15）。

    两种形态兼容（与 math_concepts 同一读法）：
      v2 正常路径 → memory_updates["snn"]["logic_bit_readout"]
      v1 回退路径 → memory_updates["logic_bit_readout"]（扁平）
    返回 {"value": int, "bits": {"3": 0|1, "2": 0|1, "1": 0|1, "0": 0|1}, "window": n}；
    取不到 → None。2027-01-01（§8.20）位读出扩到 4 位（0-15）。
    """
    try:
        mu = memory_updates or {}
        _snn = mu.get("snn")
        rd = (_snn.get("logic_bit_readout") if isinstance(_snn, dict) else None) \
            or mu.get("logic_bit_readout")
        if not isinstance(rd, dict):
            return None
        val = int(rd.get("value") or 0)
        bits = {str(k): int((v or {}).get("bit") or 0)
                for k, v in (rd.get("bits") or {}).items() if isinstance(v, dict)}
        return {"value": val, "bits": bits,
                "window": rd.get("window")}
    except Exception:
        return None


def _snn_bits_match(bits_value, result_text) -> Optional[bool]:
    """SNN 位读出（bit3..bit0）与规则层算术结果的一致性。

    四位读出 value = (n >> 3 & 1)*8 + (n >> 2 & 1)*4 + (n >> 1 & 1)*2 + (n & 1)
    = n & 0b1111（0-15）。
    结果非整数 / 负数 → None（不比较）。
    """
    try:
        n = int(str(result_text).strip())
    except Exception:
        return None
    if n < 0:
        return None
    return int(bits_value) == (n & 0b1111)


@router.post("/snn/reply", response_model=SnnReplyResponse)
async def snn_reply(
    req: SnnReplyRequest,
    background: BackgroundTasks,
    auth: str = Depends(verify_api_key),
):
    """SNN 智能体回复：把用户聊天消息送进 brain 推理，生成 bot 回复。

    流程：
    1. 用 brain 的 /ask 逻辑构造信号并推理（v2 引擎，感知+感受前置）
    2. 决策/回复文本作为 bot 消息插入聊天房间
    3. 返回 bot 回复

    延迟导入 services.brain 避免循环依赖（brain 不 import chat）。
    """
    _t_req0 = time.time()
    try:
        from models.brain import NeuralSignal, infer_modality as _inf_mod
        from services.brain import reasoning as _rsn, memory as _mem
        from services.brain.broker import broker as _broker
        from services.brain.reasoning_v2 import ReasoningEngineV2
        from services.brain import snn_region as _snn_mod
    except Exception as exc:
        raise HTTPException(500, f"brain service unavailable: {exc}")

    # 构造信号：废弃金额决策。SNN 聊天是语义对话，不做审批/报销决策。
    # 不用 brain._infer_signal_type（会把"帮我审批500元报销"分成 approval_pending），
    # 不注入金额（避免触发 auto_approve/escalate 金额决策）。
    # 类型固定 chat → _classify_signal 归为 CHITCHAT → LLM 对话 prompt
    # （decision=chat, chat_reply, reason=回复文本），不走业务规则。
    sig_type = "chat"
    payload = {"question": req.question, "text": req.question}
    inferred_urgency = 30

    signal = NeuralSignal(
        type=sig_type,
        modality=_inf_mod(payload),
        payload=payload,
        source="chat_snn",
        urgency=inferred_urgency,
        context={},
    )

    # 推理（v2 引擎）
    from services.db import managed_session as _db_session
    _t0 = time.time()
    _tmark = []
    try:
        async with _db_session() as db:
            wm = _mem.working_memory.get_context(req.session_id or f"chat_snn_{signal.id}")
            memory_context = await _broker.retrieve_for_signal(db, signal.to_dict())
            _tmark.append(("retrieve", time.time()))
            v2 = ReasoningEngineV2(_rsn.engine)
            cognition = await v2.reason(signal, wm, db, memory_context=memory_context)
            _tmark.append(("reason", time.time()))
            await _mem.log_decision(db, {
                "signal_id": cognition.signal_id,
                "signal_type": signal.type,
                "decision": cognition.decision,
                "confidence": cognition.confidence,
                "reasoning_level": cognition.reasoning_level,
                "reasoning": cognition.reasoning,
                "actions": [a.to_dict() for a in cognition.actions],
            })
            _tmark.append(("log_decision", time.time()))
            # 海马体写回闭环：SNN 聊天决策 → PG 情景/技能 + NebulaGraph 语义图谱。
            # 2026-12-05 用户洞察："海马体部分功能基于知识图谱，SNN→图谱没打通"。
            # 此前 snn_reply 只写 log_decision（PG），不调 broker.remember，
            # 导致 SNN 聊天决策不沉淀为语义记忆。此处补写回（best-effort）。
            await _broker.remember_signal_and_cognition(
                db, signal.to_dict(), cognition.to_dict(), []
            )
            _tmark.append(("remember", time.time()))
            # LLM 教师蒸馏（聊天路径补接）：LLM 对比 SNN 决策，一致→强化 / 分歧→纠偏。
            # 此前 _llm_teach_snn 只在 /brain/ask(v1) 调用，聊天(v2)缺——用户最常走的路径无教师。
            # v2 对 chitchat 强制禁用 LLM（SNN 唯一回复源，用户 2026-12-01 设计），
            # 但教师蒸馏是学习信号非生成信号——这里单独调 LLM 作纯教师（不进决策）。
            # 2026-12-28：改为响应后执行（BackgroundTasks）。原实现串在请求路径上：
            # 每次 await LLM（~5s，超时 30s）+ train_from_feedback（2.7s）→ 端到端 7~8s。
            # 这两步只产出学习信号、不参与回复内容，故移到响应发出之后。
            _llm_dec = None
            _snn_dec = None
            try:
                _coord = (cognition.memory_updates or {}).get("coordinator", {}) or {}
                for _r in (_coord.get("results", []) or []):
                    if not isinstance(_r, dict):
                        continue
                    if _r.get("region") == "llm" and _r.get("has_result"):
                        _llm_dec = _r.get("decision")
                    if _r.get("region") == "snn" and _r.get("has_result"):
                        _snn_dec = _r.get("decision")
            except Exception:
                pass
            background.add_task(_llm_teacher_task, signal, memory_context, _snn_dec, _llm_dec)
            await db.commit()
            _tmark.append(("commit", time.time()))
            # 慢请求分段耗时（冷启动首问 13~18s 时定位用）
            _tot = (time.time() - _t0) * 1000
            if _tot > 2000:
                _prev = _t0
                _parts = []
                for _nm, _ts in _tmark:
                    _parts.append("%s=%.0fms" % (_nm, (_ts - _prev) * 1000))
                    _prev = _ts
                _log.warning("snn_reply slow %.0fms | %s", _tot, ", ".join(_parts))
    except Exception as exc:
        _log.warning("snn_reply inference failed: %s", exc)
        cognition = None

    # 生成 bot 回复：纯 SNN 真实输出编码（不再用 LLM 文本，不再回人读格式化字符）。
    # 用户 2026-12-01: "不要回这些格式化字符，要 snn 真实输出内容编码后的东西"。
    # 把 SNN 认知的真实数据(主导概念/概念向量/感受/模态/决策)编码为 JSON，
    # 前端识别 JSON 渲染为结构化卡片。不做 [SNN 认知] 前缀的人读包装。
    # SNN 位读出（2027-01-01，§8.15）：SNN 自己算出的位值（bit3*8 + bit2*4）。
    # 业务侧首次消费：① 算术分支做交叉校验；② 回复体 / 响应里带上位值。
    _bit_rd = None
    _bit_val = None
    _bit_match = None
    if cognition is not None:
        decision = cognition.decision
        conf = cognition.confidence
        _bit_rd = _snn_bit_readout(getattr(cognition, "memory_updates", None))
        _bit_val = _bit_rd["value"] if _bit_rd is not None else None
        # 用户 2026-12-01：SNN 学会「意图→语块→字符」，回复要是正常交流文本。
        # 优先从 cognition.actions 取 chat_reply 的 reason（语块真实文本），
        # 这是 SNN 自己学会的回复，不再用 JSON 结构化字符。
        lexeme_text = None
        lexeme_id = None
        # 网内整合整句（§8.20，BRAIN_BIND_RESULT 默认 on）：chat_reply 的 params 带
        # bind=True → 文本是网内「结果是 + 数字字」拼出的整句，不是外部 demo。
        _bind_params = None
        for _a in (cognition.actions or []):
            if _a.type == "chat_reply" and (_a.reason or _a.params.get("reply_text")):
                lexeme_text = _a.reason or _a.params.get("reply_text")
                lexeme_id = _a.params.get("lexeme_id")
                if (_a.params or {}).get("bind"):
                    _bind_params = dict(_a.params or {})
                break
        _bind_sentence = bool(_bind_params)
        # ── 通用算术题（用户 2026-12-09）：SNN 识别算术意图，规则层精确计算 ──
        # 算术是通用结构化逻辑（非业务特化），SNN 是脉冲网络不做数值运算。
        # SNN 识别意图（arithmetic 概念），本层执行精确计算返回结果。
        # 算术题优先于 lexeme 回复（确定性通用逻辑，计算结果应覆盖退化语块）。
        _arith_reply = None
        try:
            _q_text = str((signal.payload or {}).get("text", "")) or str((request.question or ""))
            # ── SNN 数学概念优先（2026-12-26，BRAIN_MATH_PERCEPTION）──
            # 此前是「正则 solve 无条件算 → SNN 概念只用于事后决定显不显示」，
            # 算术根本不经 SNN。现在先看 SNN 自己有没有点亮 math_* 概念
            # （那是「运算符→概念」学到的边，不是查表）：
            #   点亮 → 认可这是算式，再调 solve 出精确数值（脉冲网不做数值运算）
            #   没点亮 → 不进入算术分支，回落到语块/概念回复
            # 开关关（默认）时 snn_math_concepts 为 None → 走原逻辑，零回归。
            _mu_arith = getattr(cognition, "memory_updates", {}) or {}
            # 两种形态都要兼容：
            #   走 coordinator（v2 正常路径）→ 按 region 名嵌套，
            #       键是 memory_updates["snn"]["math_concepts"]（coordinator.py:490-505）
            #   回退 v1.reason（plan 为 None）→ 扁平，
            #       键是 memory_updates["math_concepts"]（snn_region._decode_output）
            _snn_block = _mu_arith.get("snn")
            if isinstance(_snn_block, dict):
                _snn_math = _snn_block.get("math_concepts")
            else:
                _snn_math = _mu_arith.get("math_concepts")
            if _snn_math is None:
                # 老路径：SNN 数学通道未启用，保持原行为
                from services.brain.arithmetic import solve as _arith_solve
                _math_ok, _math_r = _arith_solve(_q_text)
                if _math_ok:
                    _arith_reply = _math_r
            elif _snn_math:
                from services.brain.arithmetic import solve as _arith_solve
                _math_ok, _math_r = _arith_solve(_q_text)
                if _math_ok:
                    _arith_reply = _math_r
        except Exception:
            _arith_reply = None
        if _arith_reply is not None:
            if _bind_sentence and lexeme_text:
                # 网内整合结构已产出整句（「结果是 八」）：SNN 自己完成
                # 位读出 → 数字字槽 → 绑定门 → 表达，优先于规则层的阿拉伯数字格式。
                reply_text = lexeme_text
                _bind_dv = _bind_params.get("bind_digit_value")
                _bit_match = (int(_bit_val) == int(_bind_dv)
                              if (_bit_val is not None and _bind_dv is not None)
                              else None)
                if _bit_match is False:
                    _log.warning(
                        "chat bind(%s): snn_bits=%s 与数字字槽 %s 不一致",
                        _bind_params.get("bind_template"), _bit_val, _bind_dv)
            else:
                reply_text = f"结果是 {_arith_reply}"
                # SNN 位读出交叉校验：规则层结果低四位（bit3..bit0）应与 SNN 读出 value 一致。
                # 不一致只告警不改回复（规则引擎是确定性权威，SNN 是脉冲网近似）；
                # 一致性结果进响应体，供上层/前端观测「SNN 自己算的位」。
                _bit_match = (_snn_bits_match(_bit_val, _arith_reply)
                              if _bit_val is not None else None)
                if _bit_match is False:
                    _log.warning(
                        "chat arithmetic: snn_bits=%s 与结果 %s 不一致（低四位 %s）",
                        _bit_val, _arith_reply, int(_arith_reply) & 0b1111
                        if str(_arith_reply).strip().lstrip("-").isdigit() else "?")
        # 优先从 cognition.actions 取 chat_reply 的 reason（语块真实文本），
        # 这是 SNN 自己学会的回复，不再用 JSON 结构化字符。
        elif lexeme_text:
            reply_text = lexeme_text
        else:
            mu = getattr(cognition, "memory_updates", {}) or {}
            concepts_info = mu.get("concepts", {})
            v2_info = mu.get("_v2", {})
            sentience_info = mu.get("sentience", {})
            # 主导概念
            dominant = v2_info.get("dominant_concepts") or []
            dom_list = [
                {"concept": d.get("concept") or d.get("name") or "",
                 "strength": float(d.get("strength") or d.get("value") or 0.0)}
                for d in dominant
            ]
            # 概念向量（全部激活概念，按强度降序）
            cvec = concepts_info.get("concepts", {}) if isinstance(concepts_info, dict) else {}
            cvec_dict = {k: float(v) for k, v in cvec.items() if float(v) > 0.05}
            # 感受状态（6 维）
            sent = sentience_info.get("sentiments", {}) if isinstance(sentience_info, dict) else {}
            sent_dict = {k: float(v) for k, v in sent.items() if float(v) > 0.05}
            # 模态时序
            activation_order = concepts_info.get("activation_order", {}) if isinstance(concepts_info, dict) else {}
            modal_dict = {k: float(v) for k, v in activation_order.items()}
            # ── 通用算术题（用户 2026-12-09）：SNN 识别算术意图，规则层精确计算 ──
            # SNN 是脉冲网络，不做数值运算；算术是通用结构化逻辑（非业务特化），
            # SNN 识别意图（arithmetic 概念），本层执行精确计算返回结果。
            _q_text = str((signal.payload or {}).get("text", "")) or str((request.question or ""))
            _math_solved = None
            try:
                # 与上方同一道门（SNN 数学概念优先）：三态语义
                #   None（未启用/未训练）→ 老路径照旧
                #   {}（SNN 说这不是算式）→ 不进入算术分支
                #   非空 → 认可为算式，调 solve 出精确数值
                _mu2 = getattr(cognition, "memory_updates", {}) or {}
                _sb2 = _mu2.get("snn")
                _snn_math2 = (_sb2.get("math_concepts")
                              if isinstance(_sb2, dict)
                              else _mu2.get("math_concepts"))
                if _snn_math2 is None or _snn_math2:
                    from services.brain.arithmetic import solve as _arith_solve
                    _math_ok, _math_r = _arith_solve(_q_text)
                    if _math_ok:
                        _math_solved = _math_r
            except Exception:
                _math_solved = None
            # SNN 真实输出编码：JSON（机器可读，前端结构化渲染）
            snn_output = {
                "dominant_concepts": dom_list,
                "concepts": cvec_dict,
                "sentiments": sent_dict,
                "modal_order": modal_dict,
                "decision": decision or "chat",
                "confidence": round(conf, 3),
                "signal_id": cognition.signal_id,
                # SNN 位读出（2027-01-01，§8.15）：SNN 自己算出的位值
                "snn_bits": _bit_rd,
            }
            # 算术结果：SNN 识别到算术意图且计算成功，用计算结果作回复
            if _math_solved is not None and any(
                k in cvec_dict for k in ("arithmetic", "math_add", "math_sub",
                                         "math_mul", "math_div", "math_sqrt", "math_compare")
            ):
                reply_text = f"结果是 {_math_solved}"
                snn_output["arithmetic"] = {"result": _math_solved, "expression": _q_text}
            # 对外求知（curiosity_request）：SNN 遇到不认识的信号类型时主动向外求
            # 知，把 unknown_types 附到回复体，前端渲染为“求知提示”块。
            # 此前缺口：动作只被 executor 记录，用户侧完全看不到 SNN 在“我不认
            # 识这个”。生物对应：未知刺激 → 主动询问，应让用户感知到。
            _curiosity = [a for a in (cognition.actions or []) if a.type == "curiosity_request"]
            if _curiosity:
                _c = _curiosity[0]
                snn_output["curiosity"] = {
                    "unknown_types": _c.params.get("unknown_types", []),
                    "reason": _c.reason or "",
                }
            if _math_solved is None:
                reply_text = json.dumps(snn_output, ensure_ascii=False)
    else:
        decision = None
        conf = 0.0
        reply_text = json.dumps({
            "error": "SNN 推理暂不可用",
            "decision": None,
            "confidence": 0.0,
        }, ensure_ascii=False)

    # 作为 bot 消息插入聊天房间
    _t_post0 = time.time()
    bot = await _get_or_create_snn_bot()
    bot_id = str(bot["id"])
    sid = f"${uuid.uuid4()}"
    await execute(
        """INSERT INTO chat_message
           (room_id, sender_id, content, msg_type, client_msg_id, server_msg_id)
           VALUES (CAST(:rid AS UUID), CAST(:bot AS UUID), :body, 'm.text', :cid, :sid)
        """,
        {"rid": req.room_id, "bot": bot_id, "body": reply_text,
         "cid": f"snn-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}", "sid": sid},
    )
    try:
        _t_end = time.time()
        if (_t_end - _t_req0) * 1000 > 2000:
            _log.warning(
                "snn_reply total %.0fms | pre=%.0fms(到推理前) post=%.0fms(落消息+bot) rest=%.0fms",
                (_t_end - _t_req0) * 1000,
                (_t0 - _t_req0) * 1000,
                (_t_end - _t_post0) * 1000,
                max(0.0, (_t_end - _t_req0) * 1000 - (_t0 - _t_req0) * 1000
                    - (_t_end - _t_post0) * 1000))
    except Exception:
        pass
    return {"ok": True, "data": {
        "event_id": sid,
        "room_id": req.room_id,
        "sender": bot_id,
        "msgtype": "m.text",
        "body": reply_text,
        "decision": decision,
        "confidence": conf,
        "signal_id": cognition.signal_id if cognition else None,
        # SNN 位读出（§8.15）：value/bits 进响应体；bits_match 仅算术题有值
        "snn_bits": _bit_rd,
        "bits_match": _bit_match,
        # 网内整合模板（§8.21）：bind:result / bind:sum；非整合整句 → None
        "bind_template": ((_bind_params or {}).get("bind_template")
                          if cognition is not None else None),
        "timestamp": int(time.time() * 1000),
    }}
