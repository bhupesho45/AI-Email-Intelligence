# AI Gmail Intelligence Platform Architecture

This document provides a comprehensive overview of the design, workflow, data schemas, security controls, and processing pipelines implemented in the **AI Gmail Intelligence Platform**.

---

## 1. System Architecture Overview

The system is designed as a secure, multi-user, intelligent client layer on top of the Google Gmail API. It leverages advanced LLM techniques (Retrieval-Augmented Generation, classification, intent routing) and vector databases to parse, summarize, categorize, and query user inbox data in near real-time.

```mermaid
graph TD
    User([User Browser]) <--> |Next.js Frontend / React| FE[Frontend App]
    FE <--> |FastAPI HTTP / JSON| BE[FastAPI Backend]
    BE <--> |SQLAlchemy ORM| DB[(PostgreSQL / pgvector)]
    BE <--> |HTTPS / OAuth| GoogleAPI[Google Gmail API]
    BE <--> |HTTPS / JSON| GeminiAPI[Google Gemini 2.5 Flash]
    BE <--> |HTTPS / JSON| NvidiaAPI[NVIDIA NIM Embeddings]
```

---

## 2. Authentication & Authorization (OAuth Flow)

To ensure secure access to Gmail API data without storing raw user credentials, the application implements a standard Google OAuth 2.0 Authorization Code flow with PKCE-like state validations.

### OAuth Sequence Flow

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant FE as Next.js Frontend
    participant BE as FastAPI Backend
    participant Google as Google OAuth Server
    
    User->>FE: Click "Login with Google"
    FE->>BE: GET /api/auth/google/login
    BE-->>FE: 302 Redirect to Google Authorization Page
    FE->>Google: Redirect with Client ID, Scopes, Redirect URI, State
    User->>Google: Authenticate & Authorize Gmail Scopes
    Google-->>FE: 302 Redirect to Redirect URI with Authorization Code
    FE->>BE: GET /api/auth/google/callback?code=CODE&state=STATE
    BE->>Google: POST /token (Exchange Code for Access & Refresh Tokens)
    Google-->>BE: Return Access Token & Refresh Token
    BE->>BE: Encrypt Refresh Token using AES-256 GCM
    BE->>DB: Upsert User record (Email, Name, Encrypted Refresh Token)
    BE->>BE: Issue secure, HttpOnly, SameSite Session Cookie
    BE-->>FE: 302 Redirect back to /dashboard
```

### Key Security Implementations:
1. **HttpOnly & SameSite Cookies**: User sessions are established using stateless/stateful cookies marked `HttpOnly`, `Secure` (in production), and `SameSite=Lax` to mitigate Cross-Site Scripting (XSS) and Cross-Site Request Forgery (CSRF).
2. **AES-256 GCM Encryption**: Refresh tokens are encrypted symmetrically before storing in the database. The secret key is managed via env variables (`ENCRYPTION_KEY`).
3. **Dynamic Token Refreshing**: Whenever a Gmail sync or email sending action is triggered, the backend decrypts the user's refresh token and fetches a fresh ephemeral access token from Google's servers.

---

## 3. Real-Time Gmail Sync & AI Processing Pipeline

Synchronization occurs on demand or via webhooks. The sync architecture is split into a **fast fetching loop** and a **decoupled asynchronous background processing worker queue** to keep the user interface responsive.

### Pipeline Workflow

```mermaid
flowchart TD
    Start([Sync Gmail Triggered]) --> GetToken[Refresh Google Access Token]
    GetToken --> FetchList[Fetch Recent Message/Thread IDs via Gmail API]
    FetchList --> CheckDB{Does Message Exist in DB?}
    CheckDB -- Yes --> UpdateLabels[Update Labels & Starred/Read Status]
    CheckDB -- No --> FetchThread[Fetch Complete Message & Body Details]
    FetchThread --> SavePending[Save to DB with processing_status = pending]
    UpdateLabels --> LoopEnd
    SavePending --> LoopEnd[End Fast Sync Loop]
    
    LoopEnd --> AsyncTrigger[Trigger AI Processing Background Task]
    
    AsyncTrigger --> Worker[Query Pending/Failed Emails where retry_count < 3]
    Worker --> StatusProc[Set status = processing]
    StatusProc --> GeminiSummary[Call Gemini: Generate Concise & Context-Aware Summaries]
    GeminiSummary --> GeminiCat[Call Gemini: Categorize Email into Job, Finance, Newsletter, etc.]
    GeminiCat --> ChunkBody[Chunk Body into Paragraphs/Sub-chunks]
    ChunkBody --> NvidiaEmbed[Call NVIDIA nim: Generate 1024-dimension Embeddings]
    NvidiaEmbed --> SaveDBSummaries[Save summaries, category, and vector embeddings to DB]
    SaveDBSummaries --> AllCompleted{Are all thread emails processed?}
    AllCompleted -- Yes --> GenThreadSummary[Call Gemini: Generate cohesive thread summary]
    AllCompleted -- No --> End[Set status = completed / Increment retry_count on error]
    GenThreadSummary --> SaveThread[Save Thread Summary to DB]
    SaveThread --> End
```

---

## 4. Retrieval-Augmented Generation (RAG) Chat Engine

The core conversational AI relies on a Hybrid RAG pipeline that handles two classes of query intents, performs multi-user context retrieval, incorporates short-term chat memory, and provides strict citation attribution.

### RAG Pipeline Mechanics

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant FE as Frontend Dashboard
    participant Router as Chat Router (/api/chat)
    participant Gemini as Gemini 2.5 Flash
    participant DB as Vector/Keyword DB
    
    User->>FE: Type query: "What was discussed about Kubernetes?"
    FE->>Router: POST /api/chat/sessions/{id}/query
    Router->>DB: Query Session Memory (Fetch last 6 history items)
    Router->>Gemini: Classification Prompt (Is it a metadata/SQL query or a content/RAG query?)
    Gemini-->>Router: JSON (intent=RAG, filter=none, category=none)
    
    Note over Router, DB: Hybrid Retrieval Stage
    Router->>Router: Call NVIDIA NIM Embeddings for Query Vector
    Router->>DB: pgvector Cosine Distance Search (Limit 5 chunks)
    Router->>DB: PostgreSQL FTS keyword match on Subject/Body (Limit 5)
    Router->>Router: Merge & Deduplicate retrieved emails
    
    Router->>Gemini: Call Gemini with Email Context + Memory + Anti-Hallucination instructions
    Gemini-->>Router: JSON response (answer markdown + citations list)
    Router->>DB: Persist history record & update session timestamp
    Router-->>FE: Return answer & citations JSON
    FE->>User: Display answer text & citation chips
```

### Intent Classification Routing
* **SQL Intent**: Queries that target metadata values (e.g., "Show me my unread job emails" or "Find starred newsletters") are classified as SQL. The backend bypasses the vector search and runs query filters directly on `is_read`, `is_starred`, `has_attachment`, and `category` fields, returning precise emails.
* **RAG Intent**: Content-heavy questions (e.g., "Who sent me the email about Project Delta?") are routed to the hybrid search pipeline.

### Retrieval Safeguards & Fallbacks
* **NVIDIA NIM Fallback**: If the NVIDIA embedding API fails or tokens expire, the backend logs the warning and falls back strictly to PostgreSQL Full-Text Keyword Search (FTS) to prevent server crashes.
* **Scope Constraint**: Every query explicitly enforces `user_id` filters across emails, embeddings, and chat histories, preventing unauthorized access in a multi-tenant environment.
* **Anti-Hallucination Controls**: Prompt instructions strictly mandate that if the requested information is absent from the context, Gemini must return: *"I couldn't find anything about that in your emails."*

---

## 5. Database Schema & Multi-Tenancy Design

The database uses PostgreSQL (configured with the `pgvector` extension) to achieve relational consistency and high-dimensional semantic search capability.

```mermaid
erDiagram
    users ||--o{ threads : owns
    users ||--o{ emails : owns
    users ||--o{ chat_sessions : owns
    users ||--o{ chat_history : owns
    threads ||--o{ emails : contains
    emails ||--o{ email_embeddings : chunks
    chat_sessions ||--o{ chat_history : contains

    users {
        uuid id PK
        string email UK
        string name
        string refresh_token_encrypted
        string sync_status
        timestamp last_sync_at
    }

    threads {
        uuid id PK
        uuid user_id FK
        string gmail_thread_id
        string subject
        string thread_summary
        jsonb participants
        timestamp last_message_at
    }

    emails {
        uuid id PK
        uuid user_id FK
        uuid thread_id FK
        string gmail_message_id
        string message_id
        string in_reply_to
        string references
        string sender
        string recipient
        string subject
        string body
        string concise_summary
        string context_summary
        string category
        string processing_status
        integer retry_count
        boolean is_read
        boolean is_starred
        boolean has_attachment
        integer attachment_count
        timestamp received_at
        timestamp processed_at
    }

    email_embeddings {
        uuid id PK
        uuid email_id FK
        uuid user_id FK
        integer chunk_index
        string chunk_text
        vector embedding_vector "1024-dim"
    }

    chat_sessions {
        uuid id PK
        uuid user_id FK
        string title
        timestamp created_at
        timestamp updated_at
    }

    chat_history {
        uuid id PK
        uuid session_id FK
        uuid user_id FK
        string question
        string answer
        jsonb citations
        timestamp created_at
    }
```

---

## 6. Security & Multi-Tenant Isolation

1. **User Scoping (RLS Pattern)**: Since database connections are handled programmatically via FastAPI dependencies, all repository endpoints accept a validated `user_id` (retrieved from secure session decoding) and explicitly append `WHERE user_id = :user_id` to database queries.
2. **Gmail API Scopes**: The application requests minimal scopes required to sync and compose messages:
   - `https://www.googleapis.com/auth/gmail.modify` (sync, update read/unread flags, write drafts)
   - `https://www.googleapis.com/auth/gmail.send` (send mail drafts)
   - `openid`, `email`, `profile` (identify authenticated session details)
3. **MIME Structure Preservation**: When replying to emails, the application maintains the SMTP protocol standard:
   - **`In-Reply-To`**: Set to the parent email's standard `Message-ID` header.
   - **`References`**: Appends the parent message IDs to preserve thread indexing inside external mail apps.
