from typing import Dict, Set
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends, HTTPException, status
from sqlalchemy.orm import Session

from database import get_db
from security import decode_token
from models import ChatMember

router = APIRouter()

# Комнаты звонков: chat_id -> набор WS
class CallWSManager:
    def __init__(self) -> None:
        self.rooms: Dict[int, Set[WebSocket]] = {}
        self.user_by_ws: Dict[WebSocket, int] = {}

    async def accept(self, ws: WebSocket):
        await ws.accept()

    def join(self, chat_id: int, ws: WebSocket, user_id: int):
        self.rooms.setdefault(chat_id, set()).add(ws)
        self.user_by_ws[ws] = user_id

    def leave(self, chat_id: int, ws: WebSocket):
        try:
            self.rooms.get(chat_id, set()).discard(ws)
            self.user_by_ws.pop(ws, None)
            if chat_id in self.rooms and not self.rooms[chat_id]:
                del self.rooms[chat_id]
        except Exception:
            pass

    async def relay_to_others(self, chat_id: int, sender: WebSocket, payload: dict):
        for peer in list(self.rooms.get(chat_id, set())):
            if peer is sender:
                continue
            try:
                await peer.send_json(payload)
            except Exception:
                self.leave(chat_id, peer)

manager = CallWSManager()

def ensure_member(db: Session, chat_id: int, user_id: int):
    m = db.query(ChatMember).filter(
        ChatMember.chat_id == chat_id,
        ChatMember.user_id == user_id
    ).first()
    if not m:
        raise HTTPException(status_code=403, detail="Not a member of this chat")

@router.websocket("/ws/call/{chat_id}")
async def ws_call(chat_id: int, websocket: WebSocket, db: Session = Depends(get_db)):
    """
    Сигналинг WebRTC:
    Клиент подключается: ws://127.0.0.1:8000/ws/call/{chat_id}?token=JWT
    Сообщения:
      {type:"join"}
      {type:"offer", sdp:...}
      {type:"answer", sdp:...}
      {type:"ice-candidate", candidate:...}
      {type:"leave"}
    """
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    try:
        payload = decode_token(token)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    user_id = int(payload.get("sub") or 0)
    if not user_id:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # проверка членства в чате
    try:
        ensure_member(db, chat_id, user_id)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.accept(websocket)
    manager.join(chat_id, websocket, user_id)

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = (data.get("type") or "").lower()

            # Дополнительно проставим отправителя для клиента (удобно)
            data["from_user_id"] = user_id

            if msg_type in {"join", "offer", "answer", "ice-candidate", "leave"}:
                await manager.relay_to_others(chat_id, websocket, data)
            else:
                await websocket.send_json({"type": "error", "detail": "Unknown message type"})
    except WebSocketDisconnect:
        pass
    finally:
        manager.leave(chat_id, websocket)
