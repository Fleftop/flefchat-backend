from typing import Dict, Set
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends, HTTPException, status
from sqlalchemy.orm import Session
from database import get_db
from security import decode_token
from models import ChatMember, Message
from datetime import datetime

router = APIRouter()
# chat_id -> множество открытых соединений
class WSManager:
    def __init__(self) -> None:
        self.rooms: Dict[int, Set[WebSocket]] = {}

    async def connect(self, chat_id: int, ws: WebSocket):
        await ws.accept()
        self.rooms.setdefault(chat_id, set()).add(ws)

    def disconnect(self, chat_id: int, ws: WebSocket):
        if chat_id in self.rooms and ws in self.rooms[chat_id]:
            self.rooms[chat_id].remove(ws)
            if not self.rooms[chat_id]:
                del self.rooms[chat_id]

    async def broadcast(self, chat_id: int, message: dict):
        # Рассылаем всем подключённым в этот чат
        for ws in list(self.rooms.get(chat_id, [])):
            try:
                await ws.send_json(message)
            except Exception:
                # оборванное соединение — аккуратно убираем
                self.disconnect(chat_id, ws)

manager = WSManager()

def _ensure_membership(db: Session, chat_id: int, user_id: int):
    m = db.query(ChatMember).filter(
        ChatMember.chat_id == chat_id,
        ChatMember.user_id == user_id
    ).first()
    if not m:
        raise HTTPException(status_code=403, detail="Not a member of this chat")

@router.websocket("/ws/chat/{chat_id}")
async def ws_chat(chat_id: int, websocket: WebSocket, db: Session = Depends(get_db)):
    """
    Подключение: ws://127.0.0.1:8000/ws/chat/{chat_id}?token=JWT
    1) Проверяем токен
    2) Проверяем, что пользователь состоит в чате
    3) Сохраняем входящие сообщения в БД и рассылаем всем участникам (реал-тайм)
    """
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        payload = decode_token(token)  # бросает HTTPException при невалидном токене
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    user_id = int(payload.get("sub", "0"))
    if not user_id:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # Проверим членство
    try:
        _ensure_membership(db, chat_id, user_id)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect(chat_id, websocket)
    try:
        while True:
            # Ждём JSON вида: {"content": "текст"}
            data = await websocket.receive_json()
            content = (data or {}).get("content")
            if not content:
                # пустые не принимаем
                await websocket.send_json({"error": "content is required"})
                continue

            # Сохраняем в БД
            msg = Message(chat_id=chat_id, sender_id=user_id, content=content)
            db.add(msg)
            db.commit()
            db.refresh(msg)

            # Готовим объект для фронта
            out = {
                "id": msg.id,
                "chat_id": msg.chat_id,
                "sender_id": msg.sender_id,
                "content": msg.content,
                "created_at": msg.created_at.isoformat() if isinstance(msg.created_at, datetime) else str(msg.created_at),
            }
            # Рассылаем всем в этом чате
            await manager.broadcast(chat_id, out)

    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(chat_id, websocket)
