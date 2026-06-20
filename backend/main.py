import backend.utils.windows_patch
from contextlib import asynccontextmanager
from sqlalchemy import text
from backend.database.db import get_db_session
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from backend.api.auth import router as auth_router
from backend.api.sync import router as sync_router
from backend.api.emails import router as emails_router
from backend.api.chat import router as chat_router
from backend.utils.config import settings

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Reset any stuck sync_status to idle and stuck processing emails to pending upon backend initialization/restart
    try:
        async with get_db_session() as session:
            await session.execute(
                text("UPDATE users SET sync_status = 'idle' WHERE sync_status = 'syncing'")
            )
            await session.execute(
                text("UPDATE emails SET processing_status = 'pending' WHERE processing_status = 'processing'")
            )
            print("Startup task: Reset syncing users and processing emails statuses.")
    except Exception as e:
        print(f"Startup task failed to reset statuses: {e}")
    yield

app = FastAPI(
    title="AI Gmail Intelligence Platform API",
    description="Backend foundation for the AI Gmail Intelligence Platform",
    version="0.1.0",
    lifespan=lifespan
)

# Configure CORS
# Note: allow_credentials=True is required to allow HTTP-only cookies in cross-origin requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routers
app.include_router(auth_router)
app.include_router(sync_router)
app.include_router(emails_router)
app.include_router(chat_router)

@app.get("/api/health")
async def health_check():
    """Simple API health check endpoint."""
    return {
        "status": "healthy",
        "service": "AI Gmail Intelligence Platform API"
    }

if __name__ == "__main__":
    import uvicorn
    # Start server locally on port 8000
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=True)
