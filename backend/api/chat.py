import logging
import json
import os
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, func, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel

from backend.database.db import get_db_session
from backend.models.db_models import User, ChatSession, ChatHistory, Email, EmailEmbedding
from backend.api.auth import get_current_user_id
from backend.services.gmail_sync import call_gemini_api, generate_nvidia_embedding

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/api/chat", tags=["chat"])

# Request/Response schemas
class SessionCreate(BaseModel):
    title: Optional[str] = None

class SessionRename(BaseModel):
    title: str

class QueryRequest(BaseModel):
    question: str


@router.get("/sessions")
async def list_chat_sessions(user_id: str = Depends(get_current_user_id)):
    """
    List all chat sessions for the active user sorted by updated_at descending.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(ChatSession).where(
            ChatSession.user_id == user_id
        ).order_by(ChatSession.updated_at.desc())
        res = await session.execute(query)
        sessions = res.scalars().all()
        return [
            {
                "id": str(s.id),
                "title": s.title,
                "created_at": s.created_at,
                "updated_at": s.updated_at
            }
            for s in sessions
        ]


@router.post("/sessions")
async def create_chat_session(
    data: Optional[SessionCreate] = None,
    user_id: str = Depends(get_current_user_id)
):
    """
    Create a new chat session with a default title.
    """
    title = (data.title or "New Conversation").strip()
    async with get_db_session(user_id=user_id) as session:
        new_session = ChatSession(
            user_id=user_id,
            title=title
        )
        session.add(new_session)
        await session.flush()
        return {
            "id": str(new_session.id),
            "title": new_session.title,
            "created_at": new_session.created_at,
            "updated_at": new_session.updated_at
        }


@router.patch("/sessions/{id}")
async def rename_chat_session(
    id: str,
    data: SessionRename,
    user_id: str = Depends(get_current_user_id)
):
    """
    Rename an existing chat session title.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(ChatSession).where(ChatSession.id == id, ChatSession.user_id == user_id)
        res = await session.execute(query)
        chat_session = res.scalar_one_or_none()
        if not chat_session:
            raise HTTPException(status_code=404, detail="Session not found")
        chat_session.title = data.title.strip()
        chat_session.updated_at = datetime.now(timezone.utc)
        return {"status": "success", "title": chat_session.title}


@router.delete("/sessions/{id}")
async def delete_chat_session(
    id: str,
    user_id: str = Depends(get_current_user_id)
):
    """
    Delete a chat session and all associated chat history records.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(ChatSession).where(ChatSession.id == id, ChatSession.user_id == user_id)
        res = await session.execute(query)
        chat_session = res.scalar_one_or_none()
        if not chat_session:
            raise HTTPException(status_code=404, detail="Session not found")
        await session.delete(chat_session)
        return {"status": "success", "message": "Session deleted successfully"}


@router.get("/sessions/{id}/history")
async def get_chat_history(
    id: str,
    user_id: str = Depends(get_current_user_id)
):
    """
    Retrieve full conversation history for a specific chat session.
    """
    async with get_db_session(user_id=user_id) as session:
        # Verify session ownership
        s_query = select(ChatSession).where(ChatSession.id == id, ChatSession.user_id == user_id)
        s_res = await session.execute(s_query)
        if not s_res.scalar_one_or_none():
            raise HTTPException(status_code=404, detail="Session not found")
            
        h_query = select(ChatHistory).where(
            ChatHistory.session_id == id,
            ChatHistory.user_id == user_id
        ).order_by(ChatHistory.created_at.asc())
        h_res = await session.execute(h_query)
        records = h_res.scalars().all()
        
        return [
            {
                "id": str(r.id),
                "question": r.question,
                "answer": r.answer,
                "citations": r.citations or [],
                "created_at": r.created_at
            }
            for r in records
        ]


@router.post("/sessions/{id}/query")
async def query_chat_session(
    id: str,
    req: QueryRequest,
    user_id: str = Depends(get_current_user_id)
):
    """
    Executes the RAG pipeline on a specific chat session:
    1. Query Intent Classification
    2. Context Retrieval (Hybrid pgvector search + FTS keyword search)
    3. Conversation Memory lookup (last 4-6 history items)
    4. Structured Gemini prompt execution with RAG anti-hallucination controls
    5. Save citations and responses to db
    """
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question cannot be empty")
        
    is_processing = False
    async with get_db_session(user_id=user_id) as session:
        # 1. Verify session ownership
        s_query = select(ChatSession).where(ChatSession.id == id, ChatSession.user_id == user_id)
        s_res = await session.execute(s_query)
        chat_session = s_res.scalar_one_or_none()
        if not chat_session:
            raise HTTPException(status_code=404, detail="Session not found")
            
        # Check if background processing is still running
        pending_query = select(func.count(Email.id)).where(
            Email.user_id == user_id,
            Email.processing_status.in_(["pending", "processing"])
        )
        pending_res = await session.execute(pending_query)
        pending_count = pending_res.scalar() or 0
        is_processing = pending_count > 0
            
        # 2. Retrieve Conversation Memory (last 6 messages / 3 turns)
        h_query = select(ChatHistory).where(
            ChatHistory.session_id == id,
            ChatHistory.user_id == user_id
        ).order_by(ChatHistory.created_at.desc()).limit(6)
        h_res = await session.execute(h_query)
        history_records = list(h_res.scalars().all())
        history_records.reverse()  # chronological order
        
    # Build conversation memory text for context
    history_parts = []
    for r in history_records:
        history_parts.append(f"User: {r.question}\nAssistant: {r.answer}\n")
    history_text = "\n".join(history_parts)

    # 3. Intent Classification via Gemini
    intent_prompt = (
        f"Analyze this user question and classify its retrieval intent based on the conversation memory context.\n"
        f"Choose intent = SQL if the user is asking to list, show, find, or count emails based on status metadata "
        f"(unread, starred/important, priority, attachments) or simple category/sender searches.\n"
        f"Otherwise, if they ask details, summaries, concepts, or semantic content (e.g. 'What was discussed about Kubernetes?'), select intent = RAG.\n"
        f"Also extract any specific metadata filters from the question:\n"
        f"  - is_unread: true if asking for unread emails.\n"
        f"  - is_starred: true if asking for starred/flagged/starred important emails.\n"
        f"  - is_priority: true if asking for priority or important emails.\n"
        f"  - category: Job, Finance, Newsletter, Notification, Personal, Work, Other, or none.\n"
        f"  - sender: Name or email domain of the sender, or none.\n"
        f"  - has_deadlines: true if asking for deadlines, due dates, or upcoming timeline events.\n"
        f"  - has_interview_dates: true if asking for interview dates or recruiter updates.\n"
        f"  - semantic_query: A refined search phrase to feed into the semantic search engine (e.g. if question is 'Which companies rejected me?', semantic_query should be 'rejection not moving forward unsuccessful application').\n\n"
        f"Conversation Memory:\n{history_text if history_text else '[No previous messages]'}\n\n"
        f"User Question: {question}\n\n"
        f"Respond strictly in JSON format matching the schema."
    )
    
    intent_config = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "intent": {"type": "STRING", "enum": ["SQL", "RAG"]},
                "is_unread": {"type": "BOOLEAN"},
                "is_starred": {"type": "BOOLEAN"},
                "is_priority": {"type": "BOOLEAN"},
                "category": {
                    "type": "STRING",
                    "enum": ["Job", "Finance", "Newsletter", "Notification", "Personal", "Work", "Other", "none"]
                },
                "sender": {"type": "STRING"},
                "has_deadlines": {"type": "BOOLEAN"},
                "has_interview_dates": {"type": "BOOLEAN"},
                "semantic_query": {"type": "STRING"}
            },
            "required": [
                "intent", "is_unread", "is_starred", "is_priority", "category",
                "sender", "has_deadlines", "has_interview_dates", "semantic_query"
            ]
        }
    }
    
    intent = "RAG"
    is_unread = False
    is_starred = False
    is_priority = False
    category_val = "none"
    sender_val = "none"
    has_deadlines = False
    has_interview_dates = False
    semantic_query = question
    
    try:
        classification_res = await call_gemini_api(intent_prompt, generation_config=intent_config)
        classification_data = json.loads(classification_res)
        intent = classification_data.get("intent", "RAG")
        is_unread = classification_data.get("is_unread", False)
        is_starred = classification_data.get("is_starred", False)
        is_priority = classification_data.get("is_priority", False)
        category_val = classification_data.get("category", "none")
        sender_val = classification_data.get("sender", "none")
        has_deadlines = classification_data.get("has_deadlines", False)
        has_interview_dates = classification_data.get("has_interview_dates", False)
        semantic_query = classification_data.get("semantic_query", question)
        logger.info(
            f"Chat Intent Classification: intent={intent}, is_unread={is_unread}, is_starred={is_starred}, "
            f"is_priority={is_priority}, category={category_val}, sender={sender_val}, "
            f"has_deadlines={has_deadlines}, has_interview_dates={has_interview_dates}, semantic_query={semantic_query}"
        )
    except Exception as ce:
        logger.error(f"Failed to classify query intent: {ce}. Defaulting to RAG.")
        
    retrieved_emails = []
    
    async with get_db_session(user_id=user_id) as session:
        # 4. Context Retrieval Block
        if intent == "SQL":
            # Metadata query execution
            query = select(Email).where(Email.user_id == user_id)
            if is_unread:
                query = query.where(Email.is_read == False)
            if is_starred:
                query = query.where(Email.is_starred == True)
            if is_priority:
                query = query.where(Email.is_priority == True)
            if has_deadlines:
                query = query.where(Email.ai_insights.op("->")("deadlines").isnot(None))
            if has_interview_dates:
                query = query.where(Email.ai_insights.op("->")("interview_dates").isnot(None))
                
            if category_val and category_val != "none":
                query = query.where(Email.category == category_val)
                
            if sender_val and sender_val != "none":
                query = query.where(Email.sender.ilike(f"%{sender_val}%"))
                
            query = query.order_by(Email.received_at.desc()).limit(15)
            res = await session.execute(query)
            retrieved_emails = list(res.scalars().all())
            logger.info(f"SQL Intent retrieved {len(retrieved_emails)} metadata emails.")
            
            if not retrieved_emails:
                logger.info("SQL Intent retrieved 0 emails. Falling back to Hybrid RAG retrieval.")
                intent = "RAG"
                
        if intent == "RAG":
            # Hybrid RAG retrieval
            # 1. Semantic pgvector search
            semantic_results = []
            try:
                embedding = await generate_nvidia_embedding(semantic_query)
                emb_query = (
                    select(Email, EmailEmbedding.embedding_vector.cosine_distance(embedding))
                    .join(Email, Email.id == EmailEmbedding.email_id)
                    .where(EmailEmbedding.user_id == user_id)
                )
                if is_unread:
                    emb_query = emb_query.where(Email.is_read == False)
                if is_starred:
                    emb_query = emb_query.where(Email.is_starred == True)
                if is_priority:
                    emb_query = emb_query.where(Email.is_priority == True)
                if category_val and category_val != "none":
                    emb_query = emb_query.where(Email.category == category_val)
                if sender_val and sender_val != "none":
                    emb_query = emb_query.where(Email.sender.ilike(f"%{sender_val}%"))
                    
                emb_query = emb_query.order_by(EmailEmbedding.embedding_vector.cosine_distance(embedding)).limit(10)
                emb_res = await session.execute(emb_query)
                semantic_results = [(row[0], row[1]) for row in emb_res.all()]
            except Exception as se:
                logger.error(f"Semantic search failed or NVIDIA token expired: {se}. Falling back strictly to keyword search.")
                await session.rollback()
                
            # 2. Keyword Full-Text Search
            fts_results = []
            try:
                # Use PostgreSQL FTS plainto_tsquery and rank by ts_rank
                fts_query = select(
                    Email,
                    func.ts_rank(
                        func.to_tsvector('english', func.coalesce(Email.subject, '') + ' ' + func.coalesce(Email.body, '')),
                        func.plainto_tsquery('english', semantic_query)
                    ).label('ts_rank')
                ).where(
                    Email.user_id == user_id,
                    text("to_tsvector('english', coalesce(emails.subject, '') || ' ' || coalesce(emails.body, '')) @@ plainto_tsquery('english', :question)")
                )
                if is_unread:
                    fts_query = fts_query.where(Email.is_read == False)
                if is_starred:
                    fts_query = fts_query.where(Email.is_starred == True)
                if is_priority:
                    fts_query = fts_query.where(Email.is_priority == True)
                if category_val and category_val != "none":
                    fts_query = fts_query.where(Email.category == category_val)
                if sender_val and sender_val != "none":
                    fts_query = fts_query.where(Email.sender.ilike(f"%{sender_val}%"))
                    
                fts_query = fts_query.params(question=semantic_query).order_by(text("ts_rank DESC")).limit(10)
                fts_res = await session.execute(fts_query)
                fts_results = [(row[0], row[1]) for row in fts_res.all()]
            except Exception as fe:
                logger.error(f"PostgreSQL FTS search failed: {fe}. Falling back to simple ilike keyword search.")
                await session.rollback()
                # Fallback to simple ilike
                words = [w.strip() for w in semantic_query.split() if len(w.strip()) > 2]
                if words:
                    conditions = [Email.subject.ilike(f"%{word}%") | Email.body.ilike(f"%{word}%") for word in words]
                    fallback_query = select(Email).where(Email.user_id == user_id, or_(*conditions))
                    if is_unread:
                        fallback_query = fallback_query.where(Email.is_read == False)
                    if is_starred:
                        fallback_query = fallback_query.where(Email.is_starred == True)
                    if is_priority:
                        fallback_query = fallback_query.where(Email.is_priority == True)
                    if category_val and category_val != "none":
                        fallback_query = fallback_query.where(Email.category == category_val)
                    if sender_val and sender_val != "none":
                        fallback_query = fallback_query.where(Email.sender.ilike(f"%{sender_val}%"))
                        
                    fallback_query = fallback_query.order_by(Email.received_at.desc()).limit(10)
                    fallback_res = await session.execute(fallback_query)
                    fts_results = [(e, 0.1) for e in fallback_res.scalars().all()]
                
            # Merge & Deduplicate & Rerank
            email_scores = {}
            for email, distance in semantic_results:
                sim = 1.0 - distance
                email_scores[email.id] = {
                    "email": email,
                    "score": sim * 2.0  # Weight semantic matches higher for quality
                }
            for email, rank in fts_results:
                if email.id in email_scores:
                    email_scores[email.id]["score"] += rank * 1.0  # Add FTS rank
                else:
                    email_scores[email.id] = {
                        "email": email,
                        "score": rank * 1.0
                    }
            
            sorted_by_score = sorted(email_scores.values(), key=lambda x: x["score"], reverse=True)
            retrieved_emails = [x["email"] for x in sorted_by_score][:15]
            logger.info(f"Hybrid RAG retrieved {len(retrieved_emails)} unique emails after reranking.")

    # 5. Format Context and Memory
    context_parts = []
    for idx, e in enumerate(retrieved_emails):
        date_str = e.received_at.strftime("%Y-%m-%d") if e.received_at else "Unknown Date"
        body_snip = e.body[:1500] if e.body else "[No body]"
        context_parts.append(
            f"--- EMAIL #{idx + 1} ---\n"
            f"ID: {e.id}\n"
            f"Sender: {e.sender}\n"
            f"Subject: {e.subject}\n"
            f"Date: {date_str}\n"
            f"Category: {e.category}\n"
            f"Status: {'Unread' if not e.is_read else 'Read'}, {'Starred' if e.is_starred else 'Normal'}\n"
            f"Content Snip:\n{body_snip}\n"
        )
    context_text = "\n".join(context_parts) if context_parts else "[No relevant emails found]"
    
    history_parts = []
    for r in history_records:
        history_parts.append(f"User: {r.question}\nAssistant: {r.answer}\n")
    history_text = "\n".join(history_parts)
    
    # 6. Structured RAG Generation with Anti-Hallucination Prompt
    rag_prompt = (
        f"You are a helpful and precise RAG email assistant.\n"
        f"Answer the user's question based ONLY on the retrieved email context provided below. Never use external knowledge.\n"
        f"If the answer cannot be determined from the context (e.g. no relevant emails were found or the emails do not contain the answer), "
        f"generate an appropriate, friendly, and specific response indicating what you searched for but couldn't find in their emails (for example, if they asked about job rejections, reply 'I couldn't find any recent job rejection emails in your inbox' or 'There are no recent job rejections found in your emails').\n"
        f"For every factual claim you make, you must cite the corresponding source email from the context. "
        f"Populate the citations list with the exact email details (ID, Subject, Sender, Date).\n\n"
        f"Retrieved Email Context:\n{context_text}\n\n"
        f"Conversation Memory:\n{history_text}\n"
        f"Current Question: {question}\n\n"
        f"Respond strictly in JSON format matching this schema:\n"
        f"{{\n"
        f"  \"answer\": \"your markdown-formatted answer containing references like [1] or [2]\",\n"
        f"  \"citations\": [\n"
        f"    {{\n"
        f"      \"email_id\": \"uuid\",\n"
        f"      \"sender\": \"sender address\",\n"
        f"      \"subject\": \"email subject\",\n"
        f"      \"date\": \"YYYY-MM-DD\"\n"
        f"    }}\n"
        f"  ]\n"
        f"}}\n"
    )
    
    rag_config = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "answer": {
                    "type": "STRING"
                },
                "citations": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "email_id": {"type": "STRING"},
                            "sender": {"type": "STRING"},
                            "subject": {"type": "STRING"},
                            "date": {"type": "STRING"}
                        },
                        "required": ["email_id", "sender", "subject", "date"]
                    }
                }
            },
            "required": ["answer", "citations"]
        }
    }
    
    answer_text = "I couldn't find anything about that in your emails."
    citations_list = []
    
    try:
        response_raw = await call_gemini_api(rag_prompt, generation_config=rag_config)
        response_json = json.loads(response_raw)
        answer_text = response_json.get("answer", "").strip()
        raw_citations = response_json.get("citations", [])
        
        # Validate citations against actual retrieved emails to prevent hallucinations
        retrieved_map = {str(e.id): e for e in retrieved_emails}
        validated_citations = []
        for cit in raw_citations:
            cit_id = cit.get("email_id")
            if cit_id and cit_id in retrieved_map:
                actual_email = retrieved_map[cit_id]
                date_str = actual_email.received_at.strftime("%Y-%m-%d") if actual_email.received_at else ""
                validated_citations.append({
                    "email_id": str(actual_email.id),
                    "sender": actual_email.sender or "Unknown",
                    "subject": actual_email.subject or "No Subject",
                    "date": date_str
                })
            else:
                logger.warning(f"Citation validation failed: email_id {cit_id} not found in retrieved emails")
        citations_list = validated_citations
    except Exception as re:
        logger.error(f"RAG Prompt generation failed: {re}")
        answer_text = "I'm sorry, but I encountered an error communicating with my AI model (this could be due to API rate limits). Please try sending your question again in a few moments."
        citations_list = []
        
    if is_processing and not answer_text.startswith("I'm sorry, but I encountered an error"):
        answer_text += "\n\n*(Note: Background AI processing is currently running for some of your emails. Results might be incomplete until it finishes.)*"
        
    # 7. Persist conversation history and update session updated_at
    async with get_db_session(user_id=user_id) as session:
        # Create history record
        history_record = ChatHistory(
            session_id=id,
            user_id=user_id,
            question=question,
            answer=answer_text,
            sources=citations_list, # backward compatibility
            citations=citations_list
        )
        session.add(history_record)
        
        # Update session timestamp and title if it was default
        s_query = select(ChatSession).where(ChatSession.id == id, ChatSession.user_id == user_id)
        s_res = await session.execute(s_query)
        db_session = s_res.scalar_one_or_none()
        if db_session:
            db_session.updated_at = datetime.now(timezone.utc)
            if db_session.title == "New Conversation":
                # Generate a short 3-5 word title based on the first question
                title_prompt = (
                    f"Create a short, concise chat title (maximum 3-5 words) summarizing this user query.\n"
                    f"Do not use quotes or introductory text. Return only the title.\n\n"
                    f"Query: {question}"
                )
                try:
                    short_title = await call_gemini_api(title_prompt)
                    db_session.title = short_title.strip().replace('"', '')
                except Exception:
                    pass
                    
    return {
        "answer": answer_text,
        "citations": citations_list
    }
