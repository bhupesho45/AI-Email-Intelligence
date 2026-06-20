import asyncio
import os
import base64
import email.utils
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Tuple, Optional
import httpx
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import BackgroundTasks

from backend.database.db import get_db_session
from backend.models.db_models import User, Thread, Email, EmailEmbedding
from backend.utils.config import settings
from backend.utils.crypto import token_crypto

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Setup basic console handler if no handlers are set up
if not logger.handlers:
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    ch.setFormatter(formatter)
    logger.addHandler(ch)


async def decrypt_and_refresh_token(user: User) -> str:
    """Decrypts a user's refresh token and exchanges it for a new access token."""
    if not user.refresh_token_encrypted:
        raise ValueError("No refresh token found for this user. OAuth flow must be completed again.")
    
    refresh_token = token_crypto.decrypt(user.refresh_token_encrypted)
    
    async with httpx.AsyncClient() as client:
        response = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token"
            },
            timeout=15.0
        )
        response.raise_for_status()
        data = response.json()
        return data["access_token"]


async def make_gmail_api_request(
    client: httpx.AsyncClient,
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]] = None,
    method: str = "GET",
    json_data: Optional[Dict[str, Any]] = None,
    retries: int = 5,
    initial_backoff: float = 1.0
) -> Dict[str, Any]:
    """
    Executes a request to Google API with rate limit handling,
    Retry-After support, and exponential backoff with jitter.
    """
    backoff = initial_backoff
    for attempt in range(retries):
        try:
            if method.upper() == "POST":
                response = await client.post(url, headers=headers, params=params, json=json_data, timeout=20.0)
            else:
                response = await client.get(url, headers=headers, params=params, timeout=20.0)
            
            # 1. Handle HTTP 429 (Too Many Requests)
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        sleep_time = float(retry_after)
                    except ValueError:
                        sleep_time = backoff
                else:
                    sleep_time = backoff
                
                logger.warning(f"Gmail API 429 Rate Limit. Retrying in {sleep_time}s. Attempt {attempt + 1}/{retries}")
                await asyncio.sleep(sleep_time)
                backoff *= 2.0
                continue
            
            # 2. Handle Google 403 rateLimitExceeded
            if response.status_code == 403:
                try:
                    err_json = response.json()
                    errors = err_json.get("error", {}).get("errors", [])
                    reasons = [e.get("reason") for e in errors]
                    if "rateLimitExceeded" in reasons or "userRateLimitExceeded" in reasons:
                        sleep_time = backoff
                        logger.warning(f"Gmail API 403 Rate Limit. Retrying in {sleep_time}s. Attempt {attempt + 1}/{retries}")
                        await asyncio.sleep(sleep_time)
                        backoff *= 2.0
                        continue
                except Exception:
                    pass
            
            # Handle other HTTP errors
            response.raise_for_status()
            return response.json()
            
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (500, 502, 503, 504):
                sleep_time = backoff
                logger.warning(f"Gmail API Server Error {e.response.status_code}. Retrying in {sleep_time}s. Attempt {attempt + 1}/{retries}")
                await asyncio.sleep(sleep_time)
                backoff *= 2.0
                continue
            raise
        except (httpx.RequestError, asyncio.TimeoutError) as e:
            sleep_time = backoff
            logger.warning(f"Gmail API Network/Timeout Error: {str(e)}. Retrying in {sleep_time}s. Attempt {attempt + 1}/{retries}")
            await asyncio.sleep(sleep_time)
            backoff *= 2.0
            continue
            
    # Final attempt: raise exception if still failing
    if method.upper() == "POST":
        response = await client.post(url, headers=headers, params=params, json=json_data, timeout=20.0)
    else:
        response = await client.get(url, headers=headers, params=params, timeout=20.0)
    response.raise_for_status()
    return response.json()


def parse_message_payload(payload: Dict[str, Any]) -> Tuple[str, int]:
    """
    Recursively decodes the message body (HTML preferred, plaintext fallback)
    and counts files/attachments.
    """
    body = ""
    attachment_count = 0

    def traverse(part: Dict[str, Any]):
        nonlocal body, attachment_count
        mime_type = part.get("mimeType", "")
        filename = part.get("filename", "")
        body_data = part.get("body", {}).get("data", "")

        if filename:
            attachment_count += 1

        if mime_type == "text/html" and body_data:
            try:
                body = base64.urlsafe_b64decode(body_data).decode("utf-8", errors="ignore")
            except Exception:
                pass
        elif mime_type == "text/plain" and body_data and not body:
            try:
                body = base64.urlsafe_b64decode(body_data).decode("utf-8", errors="ignore")
            except Exception:
                pass

        parts = part.get("parts", [])
        for p in parts:
            traverse(p)

    traverse(payload)
    return body, attachment_count


def extract_header(headers: List[Dict[str, str]], name: str) -> Optional[str]:
    """Helper to extract a header value case-insensitively."""
    name_lower = name.lower()
    for h in headers:
        if h.get("name", "").lower() == name_lower:
            return h.get("value")
    return None


def extract_participants(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Gathers unique participants (From, To, Cc) from a list of thread messages."""
    seen_emails = set()
    participants = []
    
    for msg in messages:
        payload = msg.get("payload", {})
        headers = payload.get("headers", [])
        
        for h_name in ("from", "to", "cc"):
            val = extract_header(headers, h_name)
            if not val:
                continue
            parsed_addresses = email.utils.getaddresses([val])
            for name, email_addr in parsed_addresses:
                if email_addr:
                    email_addr_lower = email_addr.lower().strip()
                    if email_addr_lower not in seen_emails:
                        seen_emails.add(email_addr_lower)
                        participants.append({
                            "name": name.strip() or None,
                            "email": email_addr_lower
                        })
    return participants


def chunk_email_body(text: str, max_tokens: int = 1500) -> List[str]:
    """
    Estimate tokens (heuristic: 1 token ~ 4 characters).
    Split text by paragraphs (\n\n) if total estimated tokens > max_tokens,
    maintaining chronological order.
    """
    if not text:
        return []
    
    estimated_tokens = len(text) / 4.0
    if estimated_tokens <= max_tokens:
        return [text]
        
    paragraphs = text.split("\n\n")
    chunks = []
    current_chunk = []
    current_tokens = 0
    
    for para in paragraphs:
        para_tokens = len(para) / 4.0
        if para_tokens > max_tokens:
            # If the paragraph itself is too large, flush current chunk and split paragraph
            if current_chunk:
                chunks.append("\n\n".join(current_chunk))
                current_chunk = []
                current_tokens = 0
            
            # Split paragraph into smaller pieces by words
            words = para.split(" ")
            sub_chunk = []
            sub_tokens = 0
            for word in words:
                word_tokens = (len(word) + 1) / 4.0
                if sub_tokens + word_tokens > max_tokens:
                    if sub_chunk:
                        chunks.append(" ".join(sub_chunk))
                    sub_chunk = [word]
                    sub_tokens = word_tokens
                else:
                    sub_chunk.append(word)
                    sub_tokens += word_tokens
            if sub_chunk:
                chunks.append(" ".join(sub_chunk))
        else:
            if current_tokens + para_tokens > max_tokens:
                if current_chunk:
                    chunks.append("\n\n".join(current_chunk))
                current_chunk = [para]
                current_tokens = para_tokens
            else:
                current_chunk.append(para)
                current_tokens += para_tokens
                
    if current_chunk:
        chunks.append("\n\n".join(current_chunk))
        
    return chunks


async def call_gemini_api(prompt: str, generation_config: Optional[Dict[str, Any]] = None) -> str:
    """Helper to run a prompt against Google Gemini 2.5 Flash."""
    api_key = settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set in settings or environment.")
    
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent?key={api_key}"
    headers = {"Content-Type": "application/json"}
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ]
    }
    if generation_config:
        payload["generationConfig"] = generation_config
    
    import random
    async with httpx.AsyncClient() as client:
        backoff = 2.0
        for attempt in range(6):
            try:
                res = await client.post(url, headers=headers, json=payload, timeout=25.0)
                if res.status_code == 429:
                    jitter = random.uniform(0.5, 1.5)
                    sleep_time = backoff * jitter
                    logger.warning(f"Gemini API rate limited (429). Retrying in {sleep_time:.2f}s... Attempt {attempt+1}/6")
                    await asyncio.sleep(sleep_time)
                    backoff *= 2.0
                    continue
                if res.status_code == 503:
                    jitter = random.uniform(0.5, 1.5)
                    sleep_time = backoff * jitter
                    logger.warning(f"Gemini API service unavailable (503). Retrying in {sleep_time:.2f}s... Attempt {attempt+1}/6")
                    await asyncio.sleep(sleep_time)
                    backoff *= 2.0
                    continue
                res.raise_for_status()
                data = res.json()
                text_out = data["candidates"][0]["content"]["parts"][0]["text"]
                return text_out.strip()
            except Exception as e:
                jitter = random.uniform(0.5, 1.5)
                sleep_time = backoff * jitter
                logger.warning(f"Gemini API attempt {attempt+1} failed: {e}. Retrying in {sleep_time:.2f}s...")
                await asyncio.sleep(sleep_time)
                backoff *= 2.0
        raise RuntimeError("Failed to obtain response from Gemini API after retries.")


async def analyze_email_with_ai(subject: str, sender: str, body: str) -> Dict[str, Any]:
    """
    Analyzes the email content with Gemini 2.5 Flash in a single unified schema-constrained call.
    Extracts concise summary, context summary, category, category confidence, priority flags,
    deadlines, interview dates, key entities, and action items.
    """
    import json
    truncated_body = body[:8000] if body else "[No Body]"
    
    prompt = (
        f"You are an advanced AI email assistant. Analyze the following email subject, sender, and body content, "
        f"and perform the following tasks:\n"
        f"1. Generate a concise, one-sentence summary (max 20 words) that captures the core essence of the email. Do not use prefixes like 'This email discusses...' or 'The sender is...'. Make it look like a natural summary.\n"
        f"2. Generate a detailed context-aware summary (3-5 sentences) summarizing context, key details, and next action items.\n"
        f"3. Classify into one of the allowed categories: Job, Finance, Newsletter, Notification, Personal, Work, Other.\n"
        f"   Detailed classification and keyword guidelines:\n"
        f"   - Job: Anything related to job hunting, recruitment, computer science, software engineering, programming, resumes, cover letters, tech interviews, coding assessments, recruiters, or internship postings.\n"
        f"     Keywords/Concepts: job, recruitment, recruiter, software engineer, developer, computer science, programming, coding assessment, technical test, resume, cv, interview, internship, career.\n"
        f"   - Personal: Casual conversation between real individual human senders (friends, family, personal contacts), as well as personal shopping, retail order confirmations, e-commerce purchases, delivery status, and casual store purchases.\n"
        f"     Keywords/Concepts: shopping, purchase, order confirmation, retail, store, shipped, delivered, cart, checkout, receipt (from a store), dinner plans, mom, dad, friend, casual chat.\n"
        f"   - Finance: Direct money related alerts, banking statements, invoices, salary deposits, investment updates, bank transaction receipts, credit card charges, payroll, or business billing statements.\n"
        f"     Keywords/Concepts: bank, money, salary, pay slip, payroll, deposit, invoice, bill, bank statement, transaction alert, credit card charge, wire transfer, billing statement, payment due.\n"
        f"   - Newsletter: Subscription updates, blog feeds, marketing campaigns, promotions, or weekly read digests.\n"
        f"   - Notification: Automated system alerts, login alerts, password reset codes, calendar invites, meeting updates, code build alerts, or auto-responders.\n"
        f"   - Work: Professional, work-related business updates, task assignments, business deliverables, planning meetings, or client discussions (excluding job applications/recruiting).\n"
        f"   - Other: Any email that doesn't clearly fit into the categories above.\n\n"
        f"Use the following few-shot examples to understand the categorization rules:\n"
        f"  - Example A: From 'recruiter@google.com' with subject 'Software Engineer Interview Invitation' -> Classify as 'Job' (related to computer science job/interview).\n"
        f"  - Example B: From 'billing@aws.amazon.com' with subject 'Your AWS Invoice' -> Classify as 'Finance' (business/service invoice).\n"
        f"  - Example C: From 'security-alert@account.com' with subject 'New login detected' -> Classify as 'Notification' (automated warnings, logins, reset alerts).\n"
        f"  - Example D: From 'newsletter@substack.com' with subject 'JavaScript Weekly Digest' -> Classify as 'Newsletter' (marketing, subscriptions, digests).\n"
        f"  - Example E: From 'mom@family.com' with subject 'Dinner plans next weekend' -> Classify as 'Personal' (messages from family/friends).\n"
        f"  - Example F: From 'colleague@office.com' with subject 'Final review of Project Delta schema' -> Classify as 'Work' (workplace, client/project communication, deadlines).\n"
        f"  - Example G: From 'amazon.com' with subject 'Your Amazon.com order #123-456' -> Classify as 'Personal' (shopping, retail order receipt).\n"
        f"  - Example H: From 'alerts@chase.com' with subject 'Direct Deposit Posted' -> Classify as 'Finance' (banking deposit, money transfer).\n"
        f"  - Example I: From 'github-actions@github.com' with subject '[GitHub] Build passed for repo' -> Classify as 'Notification' (automated system status).\n\n"
        f"4. Detect if it is high priority (is_priority = true) based on: short deadlines, interview invites, critical system alerts, "
        f"or urgent requests from collaborators. Provide a short explanation in priority_reason.\n"
        f"5. Extract action items (list of strings).\n"
        f"6. Extract deadlines (list of objects with 'date' and 'description').\n"
        f"7. Extract interview dates (list of objects with 'date' and 'description').\n"
        f"8. Identify key entities: companies, people, technologies mentioned.\n\n"
        f"Sender: {sender}\n"
        f"Subject: {subject}\n"
        f"Content:\n{truncated_body}"
    )
    
    generation_config = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "concise_summary": {"type": "STRING"},
                "context_summary": {"type": "STRING"},
                "category": {
                    "type": "STRING",
                    "enum": ["Job", "Finance", "Newsletter", "Notification", "Personal", "Work", "Other"]
                },
                "category_confidence": {"type": "NUMBER"},
                "is_priority": {"type": "BOOLEAN"},
                "priority_reason": {"type": "STRING"},
                "actions": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"}
                },
                "deadlines": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "date": {"type": "STRING"},
                            "description": {"type": "STRING"}
                        },
                        "required": ["date", "description"]
                    }
                },
                "interview_dates": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "date": {"type": "STRING"},
                            "description": {"type": "STRING"}
                        },
                        "required": ["date", "description"]
                    }
                },
                "key_entities": {
                    "type": "OBJECT",
                    "properties": {
                        "companies": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"}
                        },
                        "people": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"}
                        },
                        "technologies": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"}
                        }
                    },
                    "required": ["companies", "people", "technologies"]
                }
            },
            "required": [
                "concise_summary", "context_summary", "category", "category_confidence",
                "is_priority", "priority_reason", "actions", "deadlines", "interview_dates", "key_entities"
            ]
        }
    }
    
    try:
        response_text = await call_gemini_api(prompt, generation_config=generation_config)
        return json.loads(response_text)
    except Exception as e:
        logger.error(f"Error in unified AI analysis: {e}")
        # Return fallback values
        return {
            "concise_summary": subject or (body[:100] if body else "No summary available."),
            "context_summary": body[:300] if body else "No context summary available.",
            "category": "Other",
            "category_confidence": 0.0,
            "is_priority": False,
            "priority_reason": "Fallback categorization due to processing error.",
            "actions": [],
            "deadlines": [],
            "interview_dates": [],
            "key_entities": {"companies": [], "people": [], "technologies": []}
        }


async def call_gemini_embedding(text_chunk: str) -> List[float]:
    """Calls Google Gemini API to generate 1024-dimension embeddings."""
    api_key = settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set in settings or environment.")
        
    url = f"https://generativelanguage.googleapis.com/v1/models/gemini-embedding-001:embedContent?key={api_key}"
    headers = {"Content-Type": "application/json"}
    payload = {
        "model": "models/gemini-embedding-001",
        "content": {
            "parts": [
                {"text": text_chunk}
            ]
        },
        "outputDimensionality": 1024
    }
    
    import random
    async with httpx.AsyncClient() as client:
        backoff = 2.0
        for attempt in range(6):
            try:
                res = await client.post(url, headers=headers, json=payload, timeout=20.0)
                if res.status_code in (429, 503):
                    jitter = random.uniform(0.5, 1.5)
                    sleep_time = backoff * jitter
                    logger.warning(f"Gemini Embedding API status {res.status_code}. Retrying in {sleep_time:.2f}s... Attempt {attempt+1}/6")
                    await asyncio.sleep(sleep_time)
                    backoff *= 2.0
                    continue
                res.raise_for_status()
                return res.json()["embedding"]["values"]
            except Exception as e:
                jitter = random.uniform(0.5, 1.5)
                sleep_time = backoff * jitter
                logger.warning(f"Gemini Embedding API attempt {attempt+1} failed: {e}. Retrying in {sleep_time:.2f}s...")
                await asyncio.sleep(sleep_time)
                backoff *= 2.0
        raise RuntimeError("Failed to generate Gemini embedding after retries.")


async def generate_nvidia_embedding(text_chunk: str) -> List[float]:
    """
    Calls NVIDIA integrate API to generate 1024-dimension embeddings,
    automatically falling back to Gemini embeddings if NVIDIA is unauthorized, expired or fails.
    """
    api_key = settings.NVIDIA_API_KEY or os.getenv("NVIDIA_API_KEY")
    if not api_key:
        logger.warning("NVIDIA_API_KEY not set. Falling back to Gemini embedding-001.")
        return await call_gemini_embedding(text_chunk)
        
    url = "https://integrate.api.nvidia.com/v1/embeddings"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "nvidia/nv-embedqa-e5-v5",
        "input": [text_chunk],
        "encoding_format": "float",
        "input_type": "passage"
    }
    
    async with httpx.AsyncClient() as client:
        backoff = 1.0
        for attempt in range(4):
            try:
                res = await client.post(url, headers=headers, json=payload, timeout=15.0)
                if res.status_code in (401, 403, 429):
                    logger.warning(f"NVIDIA API returned status {res.status_code}. Falling back to Gemini embedding.")
                    return await call_gemini_embedding(text_chunk)
                res.raise_for_status()
                data = res.json()
                return data["data"][0]["embedding"]
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (401, 403):
                    logger.warning(f"NVIDIA API status error {e.response.status_code}. Falling back to Gemini embedding.")
                    return await call_gemini_embedding(text_chunk)
                logger.warning(f"NVIDIA API error: {e.response.text}. Retrying...")
                await asyncio.sleep(backoff)
                backoff *= 2.0
            except Exception as e:
                logger.warning(f"NVIDIA API request exception: {e}. Retrying...")
                await asyncio.sleep(backoff)
                backoff *= 2.0
                
        logger.error("NVIDIA embedding failed after all attempts. Falling back to Gemini embedding.")
        return await call_gemini_embedding(text_chunk)


async def generate_thread_summary(emails_data: List[Dict[str, Any]]) -> str:
    """
    Chronologically sort email details, compile them with body content,
    and call Gemini to generate a high-quality thread summary containing key decisions, action items, and outcomes.
    """
    if not emails_data:
        return "No emails in this thread to summarize."
        
    sorted_emails = sorted(emails_data, key=lambda e: e.get("received_at") or datetime.min.replace(tzinfo=timezone.utc))
    
    compiled_parts = []
    for idx, e in enumerate(sorted_emails):
        sender = e.get("sender") or "Unknown"
        subject = e.get("subject") or "No Subject"
        received_at = e.get("received_at")
        date_str = received_at.strftime("%Y-%m-%d %H:%M:%S") if received_at else "Unknown Date"
        
        body_snip = e.get("body") or ""
        body_snip = body_snip[:1000] if body_snip else "[No Content]"
        
        compiled_parts.append(
            f"--- Email #{idx+1} ---\n"
            f"Date: {date_str}\n"
            f"From: {sender}\n"
            f"Subject: {subject}\n"
            f"Content Snip:\n{body_snip}\n"
        )
        
    compiled_text = "\n".join(compiled_parts)
    
    prompt = (
        f"Analyze the following email thread and generate a structured, chronological thread-level summary.\n"
        f"You must summarize the flow of the conversation, identify key decisions, track action items (with assignees), and summarize outcomes.\n\n"
        f"Format your response exactly as follows:\n"
        f"- **Summary**: [Provide a concise, 2-3 sentence overview of the conversation topic and progression.]\n"
        f"- **Decisions**: [List key decisions made, or 'None'.]\n"
        f"- **Action Items**: [List action items, who is responsible for each, and deadlines if mentioned, or 'None'.]\n"
        f"- **Outcomes**: [List final outcomes or next steps, or 'None'.]\n\n"
        f"Thread Emails:\n{compiled_text}"
    )
    
    try:
        thread_summary = await call_gemini_api(prompt)
        return thread_summary.strip()
    except Exception as e:
        logger.error(f"Error generating thread summary: {e}")
        if sorted_emails:
            sub = sorted_emails[0].get('subject') or 'No Subject'
            return f"- **Summary**: Conversation flow starting with subject '{sub}'.\n- **Decisions**: None\n- **Action Items**: None\n- **Outcomes**: None"
        return "No thread summary available."


async def process_email_ai_pipeline(
    user_id: str,
    email_id: str,
    subject: str,
    sender: str,
    body: str
) -> None:
    """
    Executes the post-store AI pipeline:
    Checks if already completed/processing -> Set status to processing -> Summaries -> Categorization -> NVIDIA Embeddings -> DB updates -> Set status to completed/failed
    """
    logger.info(f"AI Pipeline: Starting pipeline for email {email_id}")
    
    # 1. Update status to 'processing'
    try:
        async with get_db_session(user_id=user_id) as session:
            email_query = select(Email).where(Email.id == email_id, Email.user_id == user_id)
            email_res = await session.execute(email_query)
            db_email = email_res.scalar_one_or_none()
            if not db_email:
                logger.error(f"AI Pipeline: Email {email_id} not found for user {user_id}")
                return
            
            # Prevent duplicate processing
            if db_email.processing_status in ("processing", "completed"):
                logger.info(f"AI Pipeline: Email {email_id} is already in state '{db_email.processing_status}', skipping.")
                return
                
            db_email.processing_status = "processing"
    except Exception as e:
        logger.error(f"AI Pipeline: Failed to set status to processing for email {email_id}: {e}")
        return

    # 2. Run AI processing steps and update fields
    try:
        analysis = await analyze_email_with_ai(subject, sender, body)
        
        async with get_db_session(user_id=user_id) as session:
            email_query = select(Email).where(Email.id == email_id, Email.user_id == user_id)
            email_res = await session.execute(email_query)
            db_email = email_res.scalar_one_or_none()
            if not db_email:
                raise ValueError(f"Email {email_id} disappeared from DB.")
                
            db_email.concise_summary = analysis.get("concise_summary", "")
            db_email.context_summary = analysis.get("context_summary", "")
            db_email.category = analysis.get("category", "Other")
            db_email.category_confidence = analysis.get("category_confidence", 0.0)
            db_email.is_priority = analysis.get("is_priority", False)
            db_email.priority_reason = analysis.get("priority_reason", "")
            db_email.ai_insights = {
                "actions": analysis.get("actions", []),
                "deadlines": analysis.get("deadlines", []),
                "interview_dates": analysis.get("interview_dates", []),
                "key_entities": analysis.get("key_entities", {"companies": [], "people": [], "technologies": []})
            }
            
            if body:
                chunks = chunk_email_body(body, max_tokens=1500)
                chunks = chunks[:5]
                
                for idx, chunk in enumerate(chunks):
                    emb_query = select(EmailEmbedding).where(
                        EmailEmbedding.email_id == email_id,
                        EmailEmbedding.chunk_index == idx
                    )
                    emb_res = await session.execute(emb_query)
                    if emb_res.scalar_one_or_none():
                        continue
                        
                    try:
                        embedding_vector = await generate_nvidia_embedding(chunk)
                        db_emb = EmailEmbedding(
                            email_id=email_id,
                            user_id=user_id,
                            chunk_index=idx,
                            chunk_text=chunk,
                            embedding_vector=embedding_vector
                        )
                        session.add(db_emb)
                    except ValueError as ve:
                        if "unauthorized" in str(ve).lower():
                            logger.warning("AI Pipeline: Skipping embeddings due to NVIDIA API trial key expiration.")
                            break
                        else:
                            raise
                            
            db_email.processing_status = "completed"
            db_email.processed_at = datetime.now(timezone.utc)
            
        logger.info(f"AI Pipeline: Successfully completed pipeline for email {email_id}")

        # 3. Automatic draft creation for incoming emails
        try:
            import json
            async with get_db_session(user_id=user_id) as session:
                user_q = select(User).where(User.id == user_id)
                user_res = await session.execute(user_q)
                db_user = user_res.scalar_one_or_none()
                
                email_q = select(Email, Thread).join(Thread, Thread.id == Email.thread_id).where(Email.id == email_id, Email.user_id == user_id)
                email_res = await session.execute(email_q)
                row = email_res.first()
                
            if db_user and row:
                db_email, db_thread = row
                sender_email = (db_email.sender or "").lower()
                user_email_lower = (db_user.email or "").lower()
                
                if db_user.refresh_token_encrypted and sender_email and user_email_lower not in sender_email:
                    is_automated = db_email.category in ("Newsletter", "Notification")
                    if not is_automated:
                        logger.info(f"Auto-Draft: Generating draft reply for email {email_id} from {db_email.sender}")
                        
                        draft_prompt = (
                            f"You are a professional AI email assistant. Draft a polite, context-aware reply to the following email.\n"
                            f"Keep the reply quick, crisp, and concise (under 50 words, maximum 2-3 sentences) while maintaining a helpful and professional tone.\n\n"
                            f"From: {db_email.sender}\n"
                            f"Subject: {db_email.subject}\n"
                            f"Content:\n{db_email.body[:4000] if db_email.body else '[No Content]'}\n\n"
                            f"Respond strictly in JSON format matching this schema:\n"
                            f"{{\n"
                            f"  \"reply_body\": \"Write the quick and concise draft reply content here.\"\n"
                            f"}}"
                        )
                        
                        draft_schema = {
                            "responseMimeType": "application/json",
                            "responseSchema": {
                                "type": "OBJECT",
                                "properties": {
                                    "reply_body": {"type": "STRING"}
                                },
                                "required": ["reply_body"]
                            }
                        }
                        
                        draft_res = await call_gemini_api(draft_prompt, generation_config=draft_schema)
                        draft_data = json.loads(draft_res)
                        reply_body = draft_data.get("reply_body", "")
                        
                        if reply_body:
                            from email.mime.text import MIMEText
                            import base64
                            
                            message = MIMEText(reply_body)
                            message["to"] = db_email.sender
                            message["from"] = db_user.email
                            
                            reply_subject = db_email.subject or ""
                            if not reply_subject.lower().startswith("re:"):
                                reply_subject = f"Re: {reply_subject}"
                            message["subject"] = reply_subject
                            
                            last_msg_id = db_email.message_id or db_email.message_id_header
                            if last_msg_id:
                                message["In-Reply-To"] = last_msg_id
                                parent_references = db_email.references or ""
                                message["References"] = f"{parent_references} {last_msg_id}".strip()
                                
                            raw_bytes = message.as_bytes()
                            raw_base64 = base64.urlsafe_b64encode(raw_bytes).decode("utf-8")
                            
                            draft_payload = {
                                "message": {
                                    "raw": raw_base64,
                                    "threadId": db_thread.gmail_thread_id
                                }
                            }
                            
                            draft_url = "https://gmail.googleapis.com/gmail/v1/users/me/drafts"
                            access_token = await decrypt_and_refresh_token(db_user)
                            gmail_headers = {
                                "Authorization": f"Bearer {access_token}",
                                "Content-Type": "application/json"
                            }
                            
                            async with httpx.AsyncClient() as client:
                                res = await client.post(draft_url, headers=gmail_headers, json=draft_payload, timeout=20.0)
                                if res.status_code == 200:
                                    draft_info = res.json()
                                    logger.info(f"Auto-Draft: Successfully created draft in Gmail for email {email_id}. Draft ID: {draft_info.get('id')}")
                                else:
                                    logger.error(f"Auto-Draft: Failed to create draft in Gmail. Status: {res.status_code}, Response: {res.text}")
        except Exception as draft_err:
            logger.error(f"Auto-Draft: Error generating/creating draft for email {email_id}: {draft_err}")
        
    except Exception as e:
        logger.error(f"AI Pipeline: Pipeline failed for email {email_id}: {e}", exc_info=True)
        # Retry logic: increment retry_count, fail if >= 3, otherwise set to pending for retry
        try:
            async with get_db_session(user_id=user_id) as session:
                email_query = select(Email).where(Email.id == email_id, Email.user_id == user_id)
                email_res = await session.execute(email_query)
                db_email = email_res.scalar_one_or_none()
                if db_email:
                    db_email.retry_count += 1
                    if db_email.retry_count >= 3:
                        db_email.processing_status = "failed"
                        logger.error(f"AI Pipeline: Email {email_id} has exceeded maximum retries (3) and is set to failed.")
                    else:
                        db_email.processing_status = "pending"
                        logger.info(f"AI Pipeline: Email {email_id} set back to pending for retry (retry_count: {db_email.retry_count}).")
        except Exception as fe:
            logger.error(f"AI Pipeline: Failed to update status for email {email_id}: {fe}")


async def process_unprocessed_emails_and_threads(user_id: str, limit: Optional[int] = None) -> None:
    """
    Background worker loop scoped to user_id.
    Processes all emails that are pending or failed (with retry_count < 3), and updates thread summaries.
    Optional limit can prioritize the latest N emails.
    """
    logger.info(f"AI Pipeline: Starting process_unprocessed_emails_and_threads for user {user_id} (limit: {limit})")
    
    emails_to_process = []
    async with get_db_session(user_id=user_id) as session:
        query = select(Email).where(
            Email.user_id == user_id,
            Email.processing_status.in_(["pending", "failed"]),
            Email.retry_count < 3
        ).order_by(Email.received_at.desc())
        
        if limit is not None:
            query = query.limit(limit)
            
        res = await session.execute(query)
        emails = res.scalars().all()
        for e in emails:
            emails_to_process.append({
                "id": str(e.id),
                "subject": e.subject,
                "sender": e.sender,
                "body": e.body,
                "thread_id": str(e.thread_id)
            })
            
    if not emails_to_process:
        logger.info("AI Pipeline: No pending/failed emails found to process.")
        return
        
    logger.info(f"AI Pipeline: Found {len(emails_to_process)} emails to process.")
    
    processed_thread_ids = set()
    for item in emails_to_process:
        try:
            await process_email_ai_pipeline(
                user_id=user_id,
                email_id=item["id"],
                subject=item["subject"],
                sender=item["sender"],
                body=item["body"]
            )
            # Add a small delay between processing individual emails to respect Gemini API rate limits
            await asyncio.sleep(1.2)
        except Exception as err:
            logger.error(f"AI Pipeline: Error processing email {item['id']}: {err}")
    
    for item in emails_to_process:
        processed_thread_ids.add(item["thread_id"])
        
    for thread_id in processed_thread_ids:
        try:
            async with get_db_session(user_id=user_id) as session:
                query = select(Email).where(Email.thread_id == thread_id, Email.user_id == user_id)
                res = await session.execute(query)
                thread_emails = res.scalars().all()
                
                all_completed = all(e.processing_status == "completed" for e in thread_emails)
                if not all_completed:
                    logger.info(f"AI Pipeline: Thread {thread_id} has incomplete emails, skipping thread summary.")
                    continue
                    
                emails_data = []
                for e in thread_emails:
                    emails_data.append({
                        "sender": e.sender,
                        "subject": e.subject,
                        "concise_summary": e.concise_summary,
                        "body": e.body,
                        "received_at": e.received_at
                    })
                    
                thread_summary = await generate_thread_summary(emails_data)
                
                thread_query = select(Thread).where(Thread.id == thread_id, Thread.user_id == user_id)
                thread_res = await session.execute(thread_query)
                db_thread = thread_res.scalar_one_or_none()
                if db_thread:
                    db_thread.thread_summary = thread_summary
                    logger.info(f"AI Pipeline: Updated thread {thread_id} summary.")
        except Exception as te:
            logger.error(f"AI Pipeline: Failed to update summary for thread {thread_id}: {te}")
async def sync_gmail_thread(
    session: AsyncSession,
    client: httpx.AsyncClient,
    headers: Dict[str, str],
    user_id: str,
    gmail_thread_id: str
) -> List[Dict[str, Any]]:
    """
    Fetches the complete Gmail thread details, parses messages,
    upserts thread and email records, and triggers the AI pipeline for new messages.
    Returns the list of new or pending/failed emails in this thread.
    """
    thread_url = f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{gmail_thread_id}"
    try:
        thread_data = await make_gmail_api_request(client, thread_url, headers=headers)
    except Exception as e:
        logger.error(f"Failed to fetch thread {gmail_thread_id}: {e}")
        return []
        
    messages = thread_data.get("messages", [])
    if not messages:
        return []
        
    # Get thread attributes from first and all messages
    first_msg = messages[0]
    payload = first_msg.get("payload", {})
    headers_list = payload.get("headers", [])
    subject = extract_header(headers_list, "subject") or "[No Subject]"
    
    participants = extract_participants(messages)
    
    # Calculate last_message_at based on internalDate of last message
    last_msg = messages[-1]
    last_date_ms = int(last_msg.get("internalDate", "0"))
    last_message_at = datetime.fromtimestamp(last_date_ms / 1000.0, tz=timezone.utc)
    
    # Upsert Thread record
    thread_query = select(Thread).where(Thread.user_id == user_id, Thread.gmail_thread_id == gmail_thread_id)
    thread_res = await session.execute(thread_query)
    db_thread = thread_res.scalar_one_or_none()
    
    if not db_thread:
        db_thread = Thread(
            user_id=user_id,
            gmail_thread_id=gmail_thread_id,
            subject=subject,
            participants=participants,
            last_message_at=last_message_at
        )
        session.add(db_thread)
        await session.flush()  # assign db_thread.id UUID
        logger.info(f"Created new thread {db_thread.id} for gmail_thread_id {gmail_thread_id}")
    else:
        db_thread.subject = subject
        db_thread.participants = participants
        db_thread.last_message_at = last_message_at
        await session.flush()
        logger.info(f"Updated existing thread {db_thread.id} for gmail_thread_id {gmail_thread_id}")
        
    emails_needing_processing = []
    
    # Upsert Emails and run pipeline
    for msg in messages:
        msg_id_gmail = msg.get("id")
        msg_history_id = int(msg.get("historyId", "0"))
        
        msg_payload = msg.get("payload", {})
        msg_headers = msg_payload.get("headers", [])
        
        # Parse fields
        message_id_val = extract_header(msg_headers, "Message-ID")
        in_reply_to_val = extract_header(msg_headers, "In-Reply-To")
        references_val = extract_header(msg_headers, "References")
        sender_val = extract_header(msg_headers, "From")
        recipient_val = extract_header(msg_headers, "To")
        msg_subject = extract_header(msg_headers, "Subject") or subject
        
        # Check label IDs
        label_ids_list = msg.get("labelIds", [])
        is_read_val = "UNREAD" not in label_ids_list
        is_starred_val = "STARRED" in label_ids_list
        
        # Parse internal date
        internal_date_ms = int(msg.get("internalDate", "0"))
        received_at_val = datetime.fromtimestamp(internal_date_ms / 1000.0, tz=timezone.utc)
        
        # Extract body and attachments count
        body_val, attach_count = parse_message_payload(msg_payload)
        has_attach_val = attach_count > 0
        
        # Check if email already exists
        email_query = select(Email).where(Email.user_id == user_id, Email.gmail_message_id == msg_id_gmail)
        email_res = await session.execute(email_query)
        db_email = email_res.scalar_one_or_none()
        
        is_new_email = False
        if not db_email:
            is_new_email = True
            db_email = Email(
                user_id=user_id,
                thread_id=db_thread.id,
                gmail_message_id=msg_id_gmail,
                message_id=message_id_val,
                message_id_header=message_id_val,
                in_reply_to=in_reply_to_val,
                references=references_val,
                sender=sender_val,
                recipient=recipient_val,
                subject=msg_subject,
                body=body_val,
                labels=label_ids_list,
                label_ids=label_ids_list,
                received_at=received_at_val,
                is_read=is_read_val,
                is_starred=is_starred_val,
                has_attachment=has_attach_val,
                attachment_count=attach_count,
                gmail_history_id=msg_history_id
            )
            session.add(db_email)
            await session.flush()
            logger.info(f"Created new email {db_email.id} for gmail_message_id {msg_id_gmail} in thread {db_thread.id}")
            emails_needing_processing.append({
                "id": str(db_email.id),
                "subject": db_email.subject,
                "sender": db_email.sender,
                "body": db_email.body,
                "thread_id": str(db_thread.id)
            })
        else:
            # Update labels/statuses even if already synced
            db_email.labels = label_ids_list
            db_email.label_ids = label_ids_list
            db_email.is_read = is_read_val
            db_email.is_starred = is_starred_val
            db_email.gmail_history_id = msg_history_id
            # Also update reply-to headers in case they were missing
            db_email.message_id = message_id_val
            db_email.message_id_header = message_id_val
            db_email.in_reply_to = in_reply_to_val
            db_email.references = references_val
            await session.flush()
            logger.info(f"Updated existing email {db_email.id} for gmail_message_id {msg_id_gmail}")
            if db_email.processing_status in ("pending", "failed") and db_email.retry_count < 3:
                emails_needing_processing.append({
                    "id": str(db_email.id),
                    "subject": db_email.subject,
                    "sender": db_email.sender,
                    "body": db_email.body,
                    "thread_id": str(db_thread.id)
                })
            
    return emails_needing_processing


async def sync_user_gmail(user_id: str, background_tasks: BackgroundTasks = None) -> None:
    """
    Main job running in background to synchronize the user's Gmail box,
    performing token refresh, listing, threading, and pipeline execution.
    """
    import os
    logger.info(f"sync_user_gmail background job started for user_id: {user_id}")
    
    # 1. Load User and update status to syncing
    user_email = None
    user_history_id = None
    user_last_sync_at = None
    
    try:
        async with get_db_session() as session:
            query = select(User).where(User.id == user_id)
            result = await session.execute(query)
            user = result.scalar_one_or_none()
            
            if not user:
                logger.error(f"Sync failed: User {user_id} not found in database.")
                return
                
            # Set state to syncing
            user.sync_status = "syncing"
            
            # Cache values to local variables to prevent detached session access
            user_email = user.email
            user_history_id = user.history_id
            user_last_sync_at = user.last_sync_at
            
        logger.info(f"User {user_id} ({user_email}) status set to 'syncing' in DB.")
    except Exception as e:
        logger.error(f"Failed to set user sync status to 'syncing': {e}", exc_info=True)
        return

    sync_success = False
    try:
        # 2. Get Access Token
        logger.info(f"Decrypting and refreshing token for user {user_email}...")
        async with get_db_session() as session:
            query = select(User).where(User.id == user_id)
            result = await session.execute(query)
            user = result.scalar_one_or_none()
            if not user:
                logger.error("User disappeared from database between status updates.")
                return
            access_token = await decrypt_and_refresh_token(user)
            headers = {"Authorization": f"Bearer {access_token}"}
            
        async with httpx.AsyncClient() as client:
            # 3. Retrieve Latest Profile History ID
            profile_url = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
            logger.info("Retrieving Gmail user profile to get latest historyId...")
            profile_data = await make_gmail_api_request(client, profile_url, headers=headers)
            latest_history_id = int(profile_data.get("historyId", "0"))
            logger.info(f"Retrieved latest historyId: {latest_history_id}")
            
            thread_ids_to_sync = set()
            use_incremental = False
            
            # 4. Attempt Incremental Sync via Gmail History API
            if user_history_id:
                history_url = "https://gmail.googleapis.com/gmail/v1/users/me/history"
                params = {
                    "startHistoryId": user_history_id,
                    "historyTypes": "messageAdded"
                }
                try:
                    logger.info(f"Attempting incremental sync using startHistoryId: {user_history_id}")
                    history_data = await make_gmail_api_request(client, history_url, headers=headers, params=params)
                    history_records = history_data.get("history", [])
                    
                    # Paginate history records if needed
                    while "nextPageToken" in history_data and history_data["nextPageToken"]:
                        params["pageToken"] = history_data["nextPageToken"]
                        history_data = await make_gmail_api_request(client, history_url, headers=headers, params=params)
                        history_records.extend(history_data.get("history", []))
                        
                    for record in history_records:
                        # Process messages added
                        for msg_added in record.get("messagesAdded", []):
                            msg_ref = msg_added.get("message", {})
                            if msg_ref.get("threadId"):
                                thread_ids_to_sync.add(msg_ref["threadId"])
                        # Fallback: check messages
                        for msg in record.get("messages", []):
                            if msg.get("threadId"):
                                thread_ids_to_sync.add(msg["threadId"])
                                
                    use_incremental = True
                    logger.info(f"Incremental sync query complete. Gathered {len(thread_ids_to_sync)} unique threads.")
                except httpx.HTTPStatusError as e:
                    logger.warning(f"History API failed ({e.response.status_code}). Falling back to search sync.")
                    
            # 5. Full/Search Fallback Sync
            if not use_incremental:
                list_url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
                params = {"maxResults": 100} # Fetch message listings to parse threads
                
                if user_last_sync_at:
                    unix_time = int(user_last_sync_at.timestamp())
                    params["q"] = f"after:{unix_time}"
                    logger.info(f"Full sync: Querying messages after timestamp {unix_time}")
                else:
                    logger.info("Initial sync: Querying first page of inbox messages")
                    
                messages_data = await make_gmail_api_request(client, list_url, headers=headers, params=params)
                message_list = messages_data.get("messages", [])
                
                # Fetch more pages if we haven't gathered enough threads (limit 10 threads to keep sync fast and avoid rate limits)
                temp_threads = {m.get("threadId") for m in message_list if m.get("threadId")}
                
                while "nextPageToken" in messages_data and len(temp_threads) < 10:
                    params["pageToken"] = messages_data["nextPageToken"]
                    messages_data = await make_gmail_api_request(client, list_url, headers=headers, params=params)
                    page_messages = messages_data.get("messages", [])
                    message_list.extend(page_messages)
                    for m in page_messages:
                        if m.get("threadId"):
                            temp_threads.add(m["threadId"])
                            
                thread_ids_to_sync = list(temp_threads)[:10]
                logger.info(f"Search sync gathered {len(thread_ids_to_sync)} threads to sync.")
                
            # 6. Fetch and store thread information
            total_emails_processed = 0
            success_count = 0
            import uuid
            for idx, t_id in enumerate(thread_ids_to_sync):
                if total_emails_processed >= 6:
                    logger.info(f"Sync target reached: processed {total_emails_processed} emails. Stopping thread ingestion.")
                    break
                logger.info(f"Syncing thread {idx + 1}/{len(thread_ids_to_sync)}: {t_id}")
                try:
                    emails_needing_processing = []
                    async with get_db_session(user_id=user_id) as session:
                        emails_needing_processing = await sync_gmail_thread(session, client, headers, user_id, t_id)
                    
                    if emails_needing_processing:
                        thread_emails_processed = 0
                        for email_item in emails_needing_processing:
                            if total_emails_processed >= 6:
                                logger.info("Reached maximum sync limit of 6 emails during thread processing.")
                                break
                            
                            logger.info(f"Inline Processing: Starting pipeline for email {email_item['id']} ({total_emails_processed + 1}/6)")
                            await process_email_ai_pipeline(
                                user_id=user_id,
                                email_id=email_item["id"],
                                subject=email_item["subject"],
                                sender=email_item["sender"],
                                body=email_item["body"]
                            )
                            total_emails_processed += 1
                            thread_emails_processed += 1
                            # Add a small delay between processing individual emails to respect Gemini API rate limits
                            await asyncio.sleep(1.5)
                        
                        if thread_emails_processed > 0:
                            success_count += 1
                            # Update thread summary sequentially for this thread
                            try:
                                async with get_db_session(user_id=user_id) as session:
                                    query = select(Email).where(
                                        Email.thread_id == uuid.UUID(emails_needing_processing[0]["thread_id"]),
                                        Email.user_id == user_id
                                    )
                                    res = await session.execute(query)
                                    thread_emails = res.scalars().all()
                                    
                                    # Only generate summary if all emails in the thread are completed
                                    if all(e.processing_status == "completed" for e in thread_emails):
                                        emails_data = [{
                                            "sender": e.sender,
                                            "subject": e.subject,
                                            "concise_summary": e.concise_summary,
                                            "body": e.body,
                                            "received_at": e.received_at
                                        } for e in thread_emails]
                                        
                                        thread_summary = await generate_thread_summary(emails_data)
                                        
                                        thread_query = select(Thread).where(
                                            Thread.id == uuid.UUID(emails_needing_processing[0]["thread_id"]),
                                            Thread.user_id == user_id
                                        )
                                        thread_res = await session.execute(thread_query)
                                        db_thread = thread_res.scalar_one_or_none()
                                        if db_thread:
                                            db_thread.thread_summary = thread_summary
                                            logger.info(f"AI Pipeline: Updated thread {emails_needing_processing[0]['thread_id']} summary.")
                            except Exception as te:
                                logger.error(f"AI Pipeline: Failed to update summary for thread {emails_needing_processing[0]['thread_id']}: {te}")
                                
                except Exception as thread_err:
                    logger.error(f"Error syncing thread {t_id}: {thread_err}", exc_info=True)
                        
            # 7. Update User Sync Offsets
            async with get_db_session(user_id=user_id) as session:
                query = select(User).where(User.id == user_id)
                result = await session.execute(query)
                db_user = result.scalar_one_or_none()
                if db_user:
                    db_user.sync_status = "idle"
                    db_user.last_sync_at = datetime.now(timezone.utc)
                    db_user.history_id = latest_history_id
                    
            logger.info(f"Sync completed. Successfully processed {success_count}/{len(thread_ids_to_sync)} threads.")
            sync_success = True
                
    except Exception as e:
        logger.error(f"Gmail sync process encountered critical error: {e}", exc_info=True)
    finally:
        if not sync_success:
            logger.info(f"Sync failed or was aborted. Resetting user {user_id} sync_status to 'failed'.")
            try:
                async with get_db_session() as session:
                    query = select(User).where(User.id == user_id)
                    result = await session.execute(query)
                    db_user = result.scalar_one_or_none()
                    if db_user:
                        db_user.sync_status = "failed"
            except Exception as fe:
                logger.error(f"Failed to reset user sync status to 'failed' in finally block: {fe}")
                
# Global execution lock or similar is not strictly needed for FastAPI background tasks,
# but can be added if double-trigger protection is desired.
