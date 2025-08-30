from typing import List
import asyncio
import uuid
from pathlib import Path

from fastapi import FastAPI, Depends, HTTPException, status, Query, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from database import get_db, Base, engine
from models import User, Chat, ChatMember, Message
from schemas import (
    RegisterRequest, LoginRequest, UserPublic, TokenResponse,
    ChatCreate, ChatBasic,
    MessageCreate, MessagePublic
)
from security import (
    hash_password, verify_password, create_access_token, get_current_user
)
from realtime import router as ws_router, manager
from calls import router as calls_router  # NEW

app = FastAPI()

# Создаём таблицы (dev)
Base.metadata.create_all(bind=engine)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------- Папки и статика ----------
BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
IMAGES_DIR = UPLOAD_DIR / "images"
VOICES_DIR = UPLOAD_DIR / "voices"
VIDEOS_DIR = UPLOAD_DIR / "videos"
FILES_DIR  = UPLOAD_DIR / "files"

for p in [IMAGES_DIR, VOICES_DIR, VIDEOS_DIR, FILES_DIR]:
    p.mkdir(parents=True, exist_ok=True)

# GET /files/** отдаёт содержимое uploads/*
app.mount("/files", StaticFiles(directory=str(UPLOAD_DIR)), name="files")

@app.get("/")
def home():
    return {"message": "Messenger backend is running!"}

# ================== AUTH ==================
@app.post("/auth/register", response_model=UserPublic, status_code=201)
def register(payload: RegisterRequest, db: Session = Depends(get_db)):
    existing = db.query(User).filter(
        (User.username == payload.username) | (User.email == payload.email)
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="Username or email already exists")

    user = User(
        username=payload.username,
        email=payload.email,
        password=hash_password(payload.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user

@app.post("/auth/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == payload.username).first()
    if not user or not verify_password(payload.password, user.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token({"sub": str(user.id), "username": user.username})
    return TokenResponse(access_token=token)

@app.get("/me", response_model=UserPublic)
def me(current_user: User = Depends(get_current_user)):
    return current_user

# ================== CHATS ==================
@app.post("/chats", response_model=ChatBasic, status_code=201)
def create_chat(payload: ChatCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    usernames = set(payload.members)
    if current_user.username in usernames:
        usernames.remove(current_user.username)

    users = db.query(User).filter(User.username.in_(list(usernames))).all()
    if len(users) != len(usernames):
        raise HTTPException(status_code=404, detail="One or more usernames not found")

    is_group = len(users) > 1
    if is_group and not payload.title:
        raise HTTPException(status_code=400, detail="Group chat requires a title")

    chat = Chat(is_group=is_group, title=payload.title)
    db.add(chat)
    db.flush()

    db.add(ChatMember(chat_id=chat.id, user_id=current_user.id))
    for u in users:
        db.add(ChatMember(chat_id=chat.id, user_id=u.id))

    db.commit()
    db.refresh(chat)
    return chat

@app.get("/chats", response_model=List[ChatBasic])
def my_chats(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    q = (
        db.query(Chat)
        .join(ChatMember, ChatMember.chat_id == Chat.id)
        .filter(ChatMember.user_id == current_user.id)
        .order_by(Chat.id.desc())
    )
    return q.all()

# ================== MESSAGES ==================
@app.post("/messages", response_model=MessagePublic, status_code=201)
async def send_message(
    payload: MessageCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    membership = db.query(ChatMember).filter(
        ChatMember.chat_id == payload.chat_id,
        ChatMember.user_id == current_user.id
    ).first()
    if not membership:
        raise HTTPException(status_code=403, detail="You are not a member of this chat")

    msg = Message(chat_id=payload.chat_id, sender_id=current_user.id, content=payload.content)
    db.add(msg)
    db.commit()
    db.refresh(msg)

    out = {
        "id": msg.id,
        "chat_id": msg.chat_id,
        "sender_id": msg.sender_id,
        "content": msg.content,
        "created_at": msg.created_at.isoformat(),
    }
    asyncio.create_task(manager.broadcast(payload.chat_id, out))
    return msg

@app.get("/messages", response_model=List[MessagePublic])
def list_messages(
    chat_id: int = Query(..., description="Chat ID"),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    membership = db.query(ChatMember).filter(
        ChatMember.chat_id == chat_id,
        ChatMember.user_id == current_user.id
    ).first()
    if not membership:
        raise HTTPException(status_code=403, detail="You are not a member of this chat")

    msgs = (
        db.query(Message)
        .filter(Message.chat_id == chat_id)
        .order_by(Message.id.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(msgs))

# ================== UPLOADS ==================
def _save_upload(file: UploadFile, dest_dir: Path, allowed_prefixes: List[str] | None = None) -> str:
    if allowed_prefixes:
        ct = (file.content_type or "").lower()
        if not any(ct.startswith(p) for p in allowed_prefixes):
            raise HTTPException(status_code=400, detail=f"Invalid content-type: {file.content_type}")
    ext = (file.filename or "").split(".")[-1].lower() if "." in (file.filename or "") else "bin"
    name = f"{uuid.uuid4().hex}.{ext}"
    dest = dest_dir / name
    with open(dest, "wb") as f:
        f.write(file.file.read())
    if dest_dir == IMAGES_DIR:
        return f"/files/images/{name}"
    if dest_dir == VOICES_DIR:
        return f"/files/voices/{name}"
    if dest_dir == VIDEOS_DIR:
        return f"/files/videos/{name}"
    return f"/files/files/{name}"

@app.post("/upload/image")
def upload_image(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    url = _save_upload(file, IMAGES_DIR, allowed_prefixes=["image/"])
    return {"url": url}

@app.post("/upload/voice")
def upload_voice(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    url = _save_upload(file, VOICES_DIR, allowed_prefixes=["audio/", "application/ogg"])
    return {"url": url}

@app.post("/upload/video")
def upload_video(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    url = _save_upload(file, VIDEOS_DIR, allowed_prefixes=["video/"])
    return {"url": url}

@app.post("/upload/file")
def upload_file_generic(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    url = _save_upload(file, FILES_DIR, allowed_prefixes=None)
    return {"url": url}

# ================== WebSocket ==================
app.include_router(ws_router)      # чат в реальном времени (текст)
app.include_router(calls_router)   # звонки (WebRTC сигналинг)

# ================== Тест: WS (чаты) ==================
@app.get("/ws-test", response_class=HTMLResponse)
def ws_test_page():
    return """
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>WS Test</title>
  <style>
    body { font-family: sans-serif; max-width: 720px; margin: 20px auto; }
    input, button { padding: 8px; margin: 4px 0; width: 100%; }
    #log { border: 1px solid #ccc; padding: 8px; height: 280px; overflow-y: auto; white-space: pre-wrap; }
  </style>
</head>
<body>
  <h2>WebSocket тест чата</h2>
  <label>Chat ID:</label>
  <input id="chatId" placeholder="например 1" />
  <label>JWT token (только сам токен, без слова Bearer):</label>
  <input id="token" placeholder="вставь access_token сюда" />
  <button id="connectBtn">Подключиться</button>
  <div id="log"></div>
  <label>Сообщение:</label>
  <input id="msg" />
  <button id="sendBtn">Отправить</button>

  <script>
    let ws;
    const log = (t) => { const el = document.getElementById('log'); el.textContent += t + "\\n"; el.scrollTop = el.scrollHeight; };

    document.getElementById('connectBtn').onclick = () => {
      const id = document.getElementById('chatId').value.trim();
      const token = document.getElementById('token').value.trim();
      if (!id || !token) { alert('Укажи chatId и токен'); return; }
      ws = new WebSocket(`ws://${location.host}/ws/chat/${id}?token=${encodeURIComponent(token)}`);
      ws.onopen = () => log('WS: connected');
      ws.onmessage = (e) => log('← ' + e.data);
      ws.onclose = () => log('WS: closed');
      ws.onerror = () => log('WS: error');
    };

    document.getElementById('sendBtn').onclick = () => {
      if (!ws || ws.readyState !== 1) { alert('Нет WS-соединения'); return; }
      const text = document.getElementById('msg').value;
      ws.send(JSON.stringify({ content: text }));
      document.getElementById('msg').value = '';
    };
  </script>
</body>
</html>
"""

# ================== Тест: ЗВОНОК (WebRTC) ==================
@app.get("/ui/call", response_class=HTMLResponse)
def ui_call_page():
    return """
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Audio Call Test</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 760px; margin: 24px auto; padding: 0 12px; }
    .row { margin: 10px 0; }
    input, button { padding: 10px; width: 100%; box-sizing: border-box; }
    button { cursor: pointer; }
    #log { margin-top: 12px; white-space: pre-wrap; border: 1px solid #ddd; padding: 10px; height: 220px; overflow-y: auto; }
    audio { width: 100%; margin-top: 8px; }
  </style>
</head>
<body>
  <h2>Аудиозвонок (WebRTC) — тест</h2>

  <div class="row">
    <label>JWT token (только сам токен):</label>
    <input id="token" placeholder="вставь access_token test3/test4" />
  </div>

  <div class="row">
    <label>Chat ID:</label>
    <input id="chatId" placeholder="например 1" />
  </div>

  <div class="row">
    <button id="connectBtn">Подключиться к сигналингу</button>
  </div>

  <div class="row">
    <button id="callBtn">Позвонить</button>
    <button id="hangupBtn">Завершить</button>
  </div>

  <div class="row">
    <strong>Локальный звук:</strong>
    <audio id="localAudio" controls autoplay muted></audio>
    <strong>Удалённый звук:</strong>
    <audio id="remoteAudio" controls autoplay></audio>
  </div>

  <div id="log"></div>

  <script>
    const log = (t) => { const el = document.getElementById('log'); el.textContent += t + "\\n"; el.scrollTop = el.scrollHeight; };

    const tokenEl = document.getElementById('token');
    const chatIdEl = document.getElementById('chatId');
    const connectBtn = document.getElementById('connectBtn');
    const callBtn = document.getElementById('callBtn');
    const hangupBtn = document.getElementById('hangupBtn');
    const localAudio = document.getElementById('localAudio');
    const remoteAudio = document.getElementById('remoteAudio');

    let pc, ws, localStream;

    const iceServers = [{ urls: "stun:stun.l.google.com:19302" }];

    async function ensureStream() {
      if (!localStream) {
        localStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        localAudio.srcObject = localStream;
      }
      return localStream;
    }

    function createPeer() {
      pc = new RTCPeerConnection({ iceServers });
      pc.onicecandidate = (e) => {
        if (e.candidate) {
          ws.send(JSON.stringify({ type: "ice-candidate", candidate: e.candidate }));
        }
      };
      pc.ontrack = (e) => {
        remoteAudio.srcObject = e.streams[0];
        log("Получили удалённый трек");
      };
    }

    connectBtn.onclick = async () => {
      const id = chatIdEl.value.trim();
      const token = tokenEl.value.trim();
      if (!id || !token) { alert("Нужны chatId и token"); return; }

      ws = new WebSocket(`ws://${location.host}/ws/call/${id}?token=${encodeURIComponent(token)}`);
      ws.onopen = () => log("WS: connected");
      ws.onclose = () => log("WS: closed");
      ws.onerror = () => log("WS: error");
      ws.onmessage = async (evt) => {
        const data = JSON.parse(evt.data || "{}");
        const t = (data.type || "").toLowerCase();

        if (t === "offer") {
          log("Пришёл offer");
          await ensureStream();
          if (!pc) createPeer();
          localStream.getTracks().forEach(tr => pc.addTrack(tr, localStream));
          await pc.setRemoteDescription(new RTCSessionDescription(data.sdp));
          const answer = await pc.createAnswer();
          await pc.setLocalDescription(answer);
          ws.send(JSON.stringify({ type: "answer", sdp: pc.localDescription }));
        } else if (t === "answer") {
          log("Пришёл answer");
          if (pc) {
            await pc.setRemoteDescription(new RTCSessionDescription(data.sdp));
          }
        } else if (t === "ice-candidate") {
          if (pc && data.candidate) {
            try { await pc.addIceCandidate(new RTCIceCandidate(data.candidate)); } catch {}
          }
        }
      };
    };

    callBtn.onclick = async () => {
      if (!ws || ws.readyState !== 1) { alert("Сначала подключись к сигналингу"); return; }
      await ensureStream();
      if (!pc) createPeer();
      localStream.getTracks().forEach(tr => pc.addTrack(tr, localStream));
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      ws.send(JSON.stringify({ type: "offer", sdp: pc.localDescription }));
      log("Отправили offer");
    };

    hangupBtn.onclick = () => {
      try { pc && pc.close(); } catch {}
      pc = null;
      log("Звонок завершён локально");
      try { ws && ws.send(JSON.stringify({ type: "leave" })); } catch {}
    };
  </script>
</body>
</html>
"""
