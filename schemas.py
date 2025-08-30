from pydantic import BaseModel, EmailStr, Field
from typing import List, Optional
from datetime import datetime

# --- auth ---
class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)

class LoginRequest(BaseModel):
    username: str
    password: str

class UserPublic(BaseModel):
    id: int
    username: str
    email: EmailStr
    class Config:
        from_attributes = True

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"

# --- chats/messages ---
class ChatCreate(BaseModel):
    members: List[str] = Field(min_items=1)
    title: Optional[str] = None  # нужно для группового чата (если участников > 1)

class ChatBasic(BaseModel):
    id: int
    is_group: bool
    title: Optional[str] = None
    class Config:
        from_attributes = True

class MessageCreate(BaseModel):
    chat_id: int
    content: str = Field(min_length=1, max_length=5000)

class MessagePublic(BaseModel):
    id: int
    chat_id: int
    sender_id: int
    content: str
    created_at: datetime  # ВАЖНО: datetime, а не str
    class Config:
        from_attributes = True
