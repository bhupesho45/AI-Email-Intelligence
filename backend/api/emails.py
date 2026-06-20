import logging
import json
import base64
import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, func
from typing import Optional, List
from pydantic import BaseModel
from email.mime.text import MIMEText
from backend.database.db import get_db_session
from backend.models.db_models import User, Thread, Email
from backend.api.auth import get_current_user_id
from backend.services.gmail_sync import call_gemini_api, decrypt_and_refresh_token

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/api/emails", tags=["emails"])

@router.get("/stats")
async def get_emails_stats(user_id: str = Depends(get_current_user_id)):
    """
    Retrieves high-level summary metrics of emails and processing progress.
    """
    async with get_db_session(user_id=user_id) as session:
        # Get user for last sync time
        user_query = select(User).where(User.id == user_id)
        user_res = await session.execute(user_query)
        db_user = user_res.scalar_one_or_none()
        if not db_user:
            raise HTTPException(status_code=404, detail="User not found")

        # Counts
        total_emails_query = select(func.count(Email.id)).where(Email.user_id == user_id)
        total_emails = (await session.execute(total_emails_query)).scalar() or 0

        total_threads_query = select(func.count(Thread.id)).where(Thread.user_id == user_id)
        total_threads = (await session.execute(total_threads_query)).scalar() or 0

        processed_emails_query = select(func.count(Email.id)).where(
            Email.user_id == user_id,
            Email.processing_status == "completed"
        )
        processed_emails = (await session.execute(processed_emails_query)).scalar() or 0

        pending_emails_query = select(func.count(Email.id)).where(
            Email.user_id == user_id,
            Email.processing_status.in_(["pending", "processing"])
        )
        pending_emails = (await session.execute(pending_emails_query)).scalar() or 0

        return {
            "total_emails": total_emails,
            "total_threads": total_threads,
            "processed_emails": processed_emails,
            "pending_emails": pending_emails,
            "last_sync_at": db_user.last_sync_at
        }


@router.get("/categories")
async def get_email_categories_stats(user_id: str = Depends(get_current_user_id)):
    """
    Retrieves list of categories and counts for the active user.
    """
    valid_categories = ["Job", "Finance", "Newsletter", "Notification", "Personal", "Work", "Other"]
    category_counts = {cat: 0 for cat in valid_categories}

    async with get_db_session(user_id=user_id) as session:
        query = select(Email.category, func.count(Email.id)).where(
            Email.user_id == user_id
        ).group_by(Email.category)
        res = await session.execute(query)
        
        for category, count in res.all():
            if category in category_counts:
                category_counts[category] = count
            else:
                # Add to Other if it somehow isn't in our checklist
                category_counts["Other"] += count
                
    return category_counts


@router.get("/insights")
async def get_email_insights(user_id: str = Depends(get_current_user_id)):
    """
    Returns compiled insights from emails: upcoming deadlines, job opportunities,
    finance alerts, and important notifications.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(Email).where(Email.user_id == user_id).order_by(Email.received_at.desc()).limit(150)
        res = await session.execute(query)
        emails = res.scalars().all()
        
        deadlines = []
        job_opportunities = []
        finance_alerts = []
        important_notifications = []
        
        for e in emails:
            insights = e.ai_insights or {}
            
            # 1. Deadlines extraction
            email_deadlines = insights.get("deadlines", [])
            for d in email_deadlines:
                deadlines.append({
                    "id": str(e.id),
                    "subject": e.subject or "No Subject",
                    "sender": e.sender or "Unknown",
                    "received_at": e.received_at.isoformat() if e.received_at else "",
                    "date": d.get("date", ""),
                    "description": d.get("description", "")
                })
                
            # 2. Job Opportunities
            if e.category == "Job":
                is_interview = len(insights.get("interview_dates", [])) > 0
                job_opportunities.append({
                    "id": str(e.id),
                    "subject": e.subject or "No Subject",
                    "sender": e.sender or "Unknown",
                    "received_at": e.received_at.isoformat() if e.received_at else "",
                    "details": e.concise_summary or "",
                    "is_interview": is_interview,
                    "is_priority": e.is_priority
                })
                
            # 3. Finance Alerts
            if e.category == "Finance":
                finance_alerts.append({
                    "id": str(e.id),
                    "subject": e.subject or "No Subject",
                    "sender": e.sender or "Unknown",
                    "received_at": e.received_at.isoformat() if e.received_at else "",
                    "details": e.concise_summary or ""
                })
                
            # 4. Important Notifications
            if e.category == "Notification" and e.is_priority:
                important_notifications.append({
                    "id": str(e.id),
                    "subject": e.subject or "No Subject",
                    "sender": e.sender or "Unknown",
                    "received_at": e.received_at.isoformat() if e.received_at else "",
                    "details": e.priority_reason or e.concise_summary or ""
                })
                
        return {
            "deadlines": deadlines[:20],
            "job_opportunities": job_opportunities[:20],
            "finance_alerts": finance_alerts[:20],
            "important_notifications": important_notifications[:20]
        }


@router.get("")
async def list_emails(
    category: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    user_id: str = Depends(get_current_user_id)
):
    """
    Lists emails associated with the active user, with optional category filtering.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(Email).where(Email.user_id == user_id)
        if category:
            query = query.where(Email.category == category)
            
        # Order by received date descending
        query = query.order_by(Email.received_at.desc()).limit(limit).offset(offset)
        res = await session.execute(query)
        emails = res.scalars().all()
        
        return [
            {
                "id": str(e.id),
                "sender": e.sender,
                "recipient": e.recipient,
                "subject": e.subject,
                "concise_summary": e.concise_summary,
                "processing_status": e.processing_status,
                "received_at": e.received_at,
                "category": e.category,
                "is_read": e.is_read,
                "is_starred": e.is_starred,
                "thread_id": str(e.thread_id),
                "is_priority": e.is_priority,
                "priority_reason": e.priority_reason
            }
            for e in emails
        ]


@router.get("/{id}")
async def get_email_details(
    id: str,
    user_id: str = Depends(get_current_user_id)
):
    """
    Retrieves details for a specific email.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(Email).where(Email.id == id, Email.user_id == user_id)
        res = await session.execute(query)
        email = res.scalar_one_or_none()
        
        if not email:
            raise HTTPException(status_code=404, detail="Email not found")
            
        return {
            "id": str(email.id),
            "sender": email.sender,
            "recipient": email.recipient,
            "subject": email.subject,
            "body": email.body,
            "concise_summary": email.concise_summary,
            "context_summary": email.context_summary,
            "processing_status": email.processing_status,
            "received_at": email.received_at,
            "category": email.category,
            "is_read": email.is_read,
            "is_starred": email.is_starred,
            "thread_id": str(email.thread_id),
            "is_priority": email.is_priority,
            "priority_reason": email.priority_reason,
            "ai_insights": email.ai_insights
        }


@router.get("/threads/{id}")
async def get_thread_details(
    id: str,
    user_id: str = Depends(get_current_user_id)
):
    """
    Retrieves details of a thread and all of its chronologically sorted emails.
    """
    async with get_db_session(user_id=user_id) as session:
        # Get the thread
        thread_query = select(Thread).where(Thread.id == id, Thread.user_id == user_id)
        thread_res = await session.execute(thread_query)
        thread = thread_res.scalar_one_or_none()
        
        if not thread:
            raise HTTPException(status_code=404, detail="Thread not found")
            
        # Get emails sorted chronologically
        emails_query = select(Email).where(
            Email.thread_id == id,
            Email.user_id == user_id
        ).order_by(Email.received_at.asc())
        emails_res = await session.execute(emails_query)
        emails = emails_res.scalars().all()
        
        return {
            "id": str(thread.id),
            "gmail_thread_id": thread.gmail_thread_id,
            "subject": thread.subject,
            "thread_summary": thread.thread_summary,
            "participants": thread.participants,
            "last_message_at": thread.last_message_at,
            "messages": [
                {
                    "id": str(e.id),
                    "sender": e.sender,
                    "recipient": e.recipient,
                    "subject": e.subject,
                    "body": e.body,
                    "concise_summary": e.concise_summary,
                    "context_summary": e.context_summary,
                    "processing_status": e.processing_status,
                    "received_at": e.received_at,
                    "category": e.category,
                    "is_read": e.is_read,
                    "is_starred": e.is_starred,
                    "is_priority": e.is_priority,
                    "priority_reason": e.priority_reason,
                    "ai_insights": e.ai_insights
                }
                for e in emails
            ]
        }


# Request/Response schemas for compose/reply draft & send
class DraftComposeRequest(BaseModel):
    prompt: str
    tone: Optional[str] = "Professional"

class DraftReplyRequest(BaseModel):
    thread_id: str
    prompt: str
    tone: Optional[str] = "Professional"

class EmailSendRequest(BaseModel):
    recipient: str
    subject: str
    body: str
    thread_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: Optional[str] = None


@router.post("/draft/compose")
async def generate_compose_draft(
    req: DraftComposeRequest,
    user_id: str = Depends(get_current_user_id)
):
    """
    Generates subject and body for a new email draft based on user prompt.
    """
    prompt = req.prompt.strip()
    tone = req.tone or "Professional"
    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt cannot be empty")
        
    system_prompt = (
        f"You are a helpful AI email assistant composer.\n"
        f"Based on the user's instructions, write a complete email draft containing a subject and a body.\n"
        f"The tone of the email must be strictly: {tone}.\n\n"
        f"Instructions: {prompt}\n\n"
        f"Respond strictly in JSON format matching this schema:\n"
        f"{{\n"
        f"  \"subject\": \"email subject line\",\n"
        f"  \"body\": \"email body content\"\n"
        f"}}\n"
    )
    
    draft_config = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "subject": {"type": "STRING"},
                "body": {"type": "STRING"}
            },
            "required": ["subject", "body"]
        }
    }
    
    try:
        draft_res = await call_gemini_api(system_prompt, generation_config=draft_config)
        draft_data = json.loads(draft_res)
        return draft_data
    except Exception as e:
        logger.error(f"Failed to generate compose draft: {e}")
        raise HTTPException(status_code=500, detail="Failed to generate draft using AI")
 
 
@router.post("/draft/reply")
async def generate_reply_draft(
    req: DraftReplyRequest,
    user_id: str = Depends(get_current_user_id)
):
    """
    Generates a contextual reply draft for an existing thread.
    """
    thread_id = req.thread_id
    prompt = req.prompt.strip()
    tone = req.tone or "Professional"
    
    async with get_db_session(user_id=user_id) as session:
        # Get thread Details
        thread_query = select(Thread).where(Thread.id == thread_id, Thread.user_id == user_id)
        thread_res = await session.execute(thread_query)
        thread = thread_res.scalar_one_or_none()
        if not thread:
            raise HTTPException(status_code=404, detail="Thread not found")
            
        # Get thread emails in chronological order
        emails_query = select(Email).where(
            Email.thread_id == thread_id,
            Email.user_id == user_id
        ).order_by(Email.received_at.asc())
        emails_res = await session.execute(emails_query)
        emails = list(emails_res.scalars().all())
        if not emails:
            raise HTTPException(status_code=404, detail="No emails found in this thread")
            
    # Compile history flow
    thread_history_parts = []
    for idx, e in enumerate(emails):
        thread_history_parts.append(
            f"Email #{idx+1} (From: {e.sender}, Date: {e.received_at}):\n"
            f"Content:\n{e.body[:1500] if e.body else '[No content]'}\n"
        )
    thread_history_text = "\n".join(thread_history_parts)
    
    system_prompt = (
        f"You are a helpful AI email assistant composer.\n"
        f"Write a contextual reply draft to the email thread conversation history provided below.\n"
        f"Follow the user's instructions carefully. The tone of the reply email must be strictly: {tone}.\n\n"
        f"Thread History:\n{thread_history_text}\n\n"
        f"User Instructions: {prompt}\n\n"
        f"Respond strictly in JSON format matching this schema:\n"
        f"{{\n"
        f"  \"body\": \"contextual reply email body content\"\n"
        f"}}\n"
    )
    
    reply_config = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "body": {"type": "STRING"}
            },
            "required": ["body"]
        }
    }
    
    # Identify last email metadata for threading headers
    last_email = emails[-1]
    last_msg_id = last_email.message_id or last_email.message_id_header
    parent_references = last_email.references or ""
    new_references = f"{parent_references} {last_msg_id}".strip() if last_msg_id else parent_references
    
    # Recipient should be the sender of the last email
    recipient = last_email.sender or ""
    # Extract email from recipient (e.g. Recruiter <recruiting@amazon.com> -> recruiting@amazon.com)
    import email.utils
    parsed_address = email.utils.parseaddr(recipient)
    recipient_email = parsed_address[1] if parsed_address[1] else recipient
    
    subject = last_email.subject or ""
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
        
    try:
        reply_res = await call_gemini_api(system_prompt, generation_config=reply_config)
        reply_data = json.loads(reply_res)
        
        return {
            "recipient": recipient_email,
            "subject": subject,
            "body": reply_data.get("body", ""),
            "thread_id": str(thread.id),
            "gmail_thread_id": thread.gmail_thread_id,
            "in_reply_to": last_msg_id,
            "references": new_references
        }
    except Exception as e:
        logger.error(f"Failed to generate reply draft: {e}")
        raise HTTPException(status_code=500, detail="Failed to generate reply draft using AI")


@router.post("/send")
async def send_email(
    req: EmailSendRequest,
    user_id: str = Depends(get_current_user_id)
):
    """
    Sends an email using the Gmail API, preserving threading headers if provided.
    """
    recipient = req.recipient.strip()
    subject = req.subject.strip()
    body = req.body
    
    if not recipient or not subject or not body:
        raise HTTPException(status_code=400, detail="Recipient, subject, and body are required")
        
    async with get_db_session(user_id=user_id) as session:
        # Fetch the user to refresh the access token
        user_query = select(User).where(User.id == user_id)
        user_res = await session.execute(user_query)
        user = user_res.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
            
        try:
            access_token = await decrypt_and_refresh_token(user)
        except Exception as e:
            logger.error(f"Failed to refresh user Gmail token: {e}")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Failed to refresh Google credentials")
            
    # Build MIME Text message
    message = MIMEText(body)
    message["to"] = recipient
    message["from"] = user.email
    message["subject"] = subject
    
    if req.in_reply_to:
        message["In-Reply-To"] = req.in_reply_to
    if req.references:
        message["References"] = req.references
        
    # Standard raw email base64 encoding for Gmail API send
    raw_bytes = message.as_bytes()
    raw_base64 = base64.urlsafe_b64encode(raw_bytes).decode("utf-8")
    
    payload = {"raw": raw_base64}
    
    # If replying, we must find the gmail thread ID
    if req.thread_id:
        # Retrieve the thread to get the gmail_thread_id
        async with get_db_session(user_id=user_id) as session:
            thread_query = select(Thread).where(Thread.id == req.thread_id, Thread.user_id == user_id)
            thread_res = await session.execute(thread_query)
            thread_obj = thread_res.scalar_one_or_none()
            if thread_obj:
                payload["threadId"] = thread_obj.gmail_thread_id
                
    # Post to Google Gmail API
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=payload, timeout=20.0)
            response.raise_for_status()
            res_data = response.json()
            logger.info(f"Successfully sent email to {recipient} via Gmail API. msgId: {res_data.get('id')}")
            return {
                "status": "success",
                "message": "Email sent successfully",
                "gmail_message_id": res_data.get("id"),
                "gmail_thread_id": res_data.get("threadId")
            }
        except httpx.HTTPStatusError as he:
            logger.error(f"Gmail API send failed: {he.response.text}")
            raise HTTPException(status_code=he.response.status_code, detail=f"Gmail API send error: {he.response.text}")
        except Exception as e:
            logger.error(f"Failed to post send email request: {e}")
            raise HTTPException(status_code=500, detail="Failed to deliver email through Google server")
