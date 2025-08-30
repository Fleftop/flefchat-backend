from database import SessionLocal
from models import User, Chat, ChatMember, Message

db = SessionLocal()

# Удаляем все сообщения, участников, чаты, пользователей
db.query(Message).delete()
db.query(ChatMember).delete()
db.query(Chat).delete()
db.query(User).delete()
db.commit()

print("База очищена!")
