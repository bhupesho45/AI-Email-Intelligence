import uuid
from sqlalchemy import Column, String, DateTime, Boolean, ForeignKey, Integer, BigInteger, JSON, text, Float
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import relationship
from pgvector.sqlalchemy import Vector
from backend.database.db import Base
from backend.utils.config import settings

class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    google_id = Column(String(255), unique=True, nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    name = Column(String(255), nullable=True)
    refresh_token_encrypted = Column(String, nullable=True)
    last_sync_at = Column(DateTime(timezone=True), nullable=True)
    history_id = Column(BigInteger, nullable=True)
    sync_status = Column(String(50), nullable=False, default="idle", server_default=text("'idle'"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))

    # Relationships
    threads = relationship("Thread", back_populates="user", cascade="all, delete-orphan")
    emails = relationship("Email", back_populates="user", cascade="all, delete-orphan")
    embeddings = relationship("EmailEmbedding", back_populates="user", cascade="all, delete-orphan")
    chat_sessions = relationship("ChatSession", back_populates="user", cascade="all, delete-orphan")
    chat_history = relationship("ChatHistory", back_populates="user", cascade="all, delete-orphan")


class Thread(Base):
    __tablename__ = "threads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    gmail_thread_id = Column(String(255), nullable=False)
    subject = Column(String, nullable=True)
    thread_summary = Column(String, nullable=True)
    participants = Column(JSON, nullable=True)
    last_message_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    user = relationship("User", back_populates="threads")
    emails = relationship("Email", back_populates="thread", cascade="all, delete-orphan")


class Email(Base):
    __tablename__ = "emails"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    thread_id = Column(UUID(as_uuid=True), ForeignKey("threads.id", ondelete="CASCADE"), nullable=False)
    gmail_message_id = Column(String(255), nullable=False)
    message_id = Column(String, nullable=True)
    message_id_header = Column(String, nullable=True)
    in_reply_to = Column(String, nullable=True)
    references = Column(String, nullable=True)
    sender = Column(String, nullable=True)
    recipient = Column(String, nullable=True)
    subject = Column(String, nullable=True)
    body = Column(String, nullable=True)
    concise_summary = Column(String, nullable=True)
    context_summary = Column(String, nullable=True)
    processing_status = Column(String(50), nullable=False, default="pending", server_default=text("'pending'"))
    processed_at = Column(DateTime(timezone=True), nullable=True)
    category = Column(String(100), nullable=True)
    category_confidence = Column(Float, nullable=True)
    labels = Column(ARRAY(String), nullable=True)
    label_ids = Column(ARRAY(String), nullable=True)
    received_at = Column(DateTime(timezone=True), nullable=False)
    
    # Metadata Fields
    is_read = Column(Boolean, nullable=False, default=False, server_default=text("FALSE"))
    is_starred = Column(Boolean, nullable=False, default=False, server_default=text("FALSE"))
    has_attachment = Column(Boolean, nullable=False, default=False, server_default=text("FALSE"))
    attachment_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    gmail_history_id = Column(BigInteger, nullable=True)
    retry_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    is_priority = Column(Boolean, nullable=False, default=False, server_default=text("FALSE"))
    priority_reason = Column(String, nullable=True)
    ai_insights = Column(JSON, nullable=True)

    # Relationships
    user = relationship("User", back_populates="emails")
    thread = relationship("Thread", back_populates="emails")
    embeddings = relationship("EmailEmbedding", back_populates="email", cascade="all, delete-orphan")


class EmailEmbedding(Base):
    __tablename__ = "email_embeddings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    email_id = Column(UUID(as_uuid=True), ForeignKey("emails.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    chunk_index = Column(Integer, nullable=False)
    chunk_text = Column(String, nullable=False)
    
    # Configurable dimension based on NVIDIA NIM model settings
    embedding_vector = Column(Vector(settings.EMBEDDING_DIMENSION), nullable=False)

    # Relationships
    email = relationship("Email", back_populates="embeddings")
    user = relationship("User", back_populates="embeddings")


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))

    # Relationships
    user = relationship("User", back_populates="chat_sessions")
    chat_history = relationship("ChatHistory", back_populates="chat_session", cascade="all, delete-orphan")


class ChatHistory(Base):
    __tablename__ = "chat_history"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    session_id = Column(UUID(as_uuid=True), ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    question = Column(String, nullable=False)
    answer = Column(String, nullable=False)
    sources = Column(JSON, nullable=True)
    citations = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))

    # Relationships
    chat_session = relationship("ChatSession", back_populates="chat_history")
    user = relationship("User", back_populates="chat_history")
