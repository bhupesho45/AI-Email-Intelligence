-- Enable the pgvector extension to support embedding vectors
CREATE EXTENSION IF NOT EXISTS vector;

-- Create helper function to retrieve user ID from either direct Supabase Auth or API session context
CREATE OR REPLACE FUNCTION current_app_user_id() RETURNS UUID AS $$
DECLARE
  supabase_uid text;
  app_uid text;
BEGIN
  -- Try getting the Supabase authenticated user ID
  BEGIN
    supabase_uid := current_setting('request.jwt.claim.sub', true);
  EXCEPTION WHEN OTHERS THEN
    supabase_uid := NULL;
  END;

  -- Try getting the API application custom session user ID
  BEGIN
    app_uid := current_setting('app.current_user_id', true);
  EXCEPTION WHEN OTHERS THEN
    app_uid := NULL;
  END;

  IF supabase_uid IS NOT NULL AND supabase_uid <> '' THEN
    RETURN supabase_uid::uuid;
  ELSIF app_uid IS NOT NULL AND app_uid <> '' THEN
    RETURN app_uid::uuid;
  ELSE
    RETURN NULL;
  END IF;
END;
$$ LANGUAGE plpgsql STABLE;

-------------------------------------------------------------------------------
-- 1. USERS TABLE
-------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    google_id VARCHAR(255) UNIQUE NOT NULL,
    email VARCHAR(255) UNIQUE NOT NULL,
    name VARCHAR(255),
    refresh_token_encrypted TEXT,
    last_sync_at TIMESTAMP WITH TIME ZONE,
    history_id BIGINT,
    sync_status VARCHAR(50) DEFAULT 'idle' NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL
);

-- Enable RLS on users
ALTER TABLE users ENABLE ROW LEVEL SECURITY;

-- Users can read/write only their own record
CREATE POLICY users_isolation_policy ON users
    FOR ALL
    USING (id = current_app_user_id());

-------------------------------------------------------------------------------
-- 2. THREADS TABLE
-------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS threads (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    gmail_thread_id VARCHAR(255) NOT NULL,
    subject TEXT,
    thread_summary TEXT,
    participants JSONB,
    last_message_at TIMESTAMP WITH TIME ZONE,
    UNIQUE (user_id, gmail_thread_id)
);

-- Enable RLS on threads
ALTER TABLE threads ENABLE ROW LEVEL SECURITY;

-- Thread access policy
CREATE POLICY threads_isolation_policy ON threads
    FOR ALL
    USING (user_id = current_app_user_id());

-------------------------------------------------------------------------------
-- 3. EMAILS TABLE
-------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS emails (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    thread_id UUID NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    gmail_message_id VARCHAR(255) NOT NULL,
    message_id TEXT,
    message_id_header TEXT,
    in_reply_to TEXT,
    "references" TEXT,
    sender TEXT,
    recipient TEXT,
    subject TEXT,
    body TEXT,
    concise_summary TEXT,
    context_summary TEXT,
    category VARCHAR(100),
    category_confidence DOUBLE PRECISION,
    processing_status VARCHAR(50) DEFAULT 'pending' NOT NULL,
    processed_at TIMESTAMP WITH TIME ZONE,
    labels TEXT[],
    label_ids TEXT[],
    received_at TIMESTAMP WITH TIME ZONE NOT NULL,
    is_read BOOLEAN DEFAULT FALSE NOT NULL,
    is_starred BOOLEAN DEFAULT FALSE NOT NULL,
    has_attachment BOOLEAN DEFAULT FALSE NOT NULL,
    attachment_count INTEGER DEFAULT 0 NOT NULL,
    gmail_history_id BIGINT,
    is_priority BOOLEAN DEFAULT FALSE NOT NULL,
    priority_reason TEXT,
    ai_insights JSONB,
    CONSTRAINT emails_user_id_gmail_message_id_key UNIQUE (user_id, gmail_message_id)
);

-- Enable RLS on emails
ALTER TABLE emails ENABLE ROW LEVEL SECURITY;

-- Email access policy
CREATE POLICY emails_isolation_policy ON emails
    FOR ALL
    USING (user_id = current_app_user_id());

-------------------------------------------------------------------------------
-- 4. EMAIL EMBEDDINGS TABLE
-------------------------------------------------------------------------------
-- Note: Changed to 1024 dimensions to support standard NVIDIA NIM models (like llama-3.2-nv-embedqa-1b-v2) and fit pgvector's HNSW index dimension limit (< 2000).
CREATE TABLE IF NOT EXISTS email_embeddings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email_id UUID NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding_vector VECTOR(1024) NOT NULL
);

-- Enable RLS on email_embeddings
ALTER TABLE email_embeddings ENABLE ROW LEVEL SECURITY;

-- Embeddings access policy
CREATE POLICY email_embeddings_isolation_policy ON email_embeddings
    FOR ALL
    USING (user_id = current_app_user_id());

-- Create HNSW Vector Index on embedding_vector for high-performance approximate nearest neighbor search
-- Using cosine distance (<=> operator)
CREATE INDEX IF NOT EXISTS email_embeddings_hnsw_idx 
ON email_embeddings 
USING hnsw (embedding_vector vector_cosine_ops);

-------------------------------------------------------------------------------
-- 5. CHAT SESSIONS TABLE
-------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL
);

-- Enable RLS on chat_sessions
ALTER TABLE chat_sessions ENABLE ROW LEVEL SECURITY;

-- Chat sessions access policy
CREATE POLICY chat_sessions_isolation_policy ON chat_sessions
    FOR ALL
    USING (user_id = current_app_user_id());

-------------------------------------------------------------------------------
-- 6. CHAT HISTORY TABLE
-------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_history (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    sources JSONB,
    citations JSONB,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL
);

-- Enable RLS on chat_history
ALTER TABLE chat_history ENABLE ROW LEVEL SECURITY;

-- Chat history access policy
CREATE POLICY chat_history_isolation_policy ON chat_history
    FOR ALL
    USING (user_id = current_app_user_id());
