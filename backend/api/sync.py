import logging
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request, status
from sqlalchemy import select, func
from backend.database.db import get_db_session
from backend.models.db_models import User, Thread, Email
from backend.api.auth import get_current_user_id
from backend.services.gmail_sync import sync_user_gmail

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/api/sync", tags=["sync"])

@router.post("/gmail")
async def trigger_gmail_sync(
    background_tasks: BackgroundTasks,
    user_id: str = Depends(get_current_user_id)
):
    """
    Initiates Gmail synchronization for the active user session.
    Triggers a background task to process the inbox asynchronously.
    """
    logger.info(f"POST /api/sync/gmail called for user_id: {user_id}")
    async with get_db_session(user_id=user_id) as session:
        query = select(User).where(User.id == user_id)
        result = await session.execute(query)
        db_user = result.scalar_one_or_none()
        
        if not db_user:
            logger.error(f"Sync trigger failed: User {user_id} not found in database.")
            raise HTTPException(status_code=404, detail="User not found")
            
        if db_user.sync_status == "syncing":
            logger.info(f"Sync already active: User {user_id} sync_status is currently 'syncing'.")
            return {
                "status": "syncing",
                "message": "Gmail sync is already in progress"
            }
            
    # Add sync job to FastAPI background tasks
    logger.info(f"Adding sync_user_gmail background task for user_id: {user_id}")
    background_tasks.add_task(sync_user_gmail, user_id, background_tasks)
    
    return {
        "status": "syncing",
        "message": "Gmail synchronization successfully initiated in background"
    }


@router.get("/status")
async def get_sync_status(user_id: str = Depends(get_current_user_id)):
    """
    Retrieves the current sync status, last sync timestamp, and totals
    for emails and threads associated with the user session.
    """
    async with get_db_session(user_id=user_id) as session:
        # Get user record to read sync status
        user_query = select(User).where(User.id == user_id)
        user_res = await session.execute(user_query)
        db_user = user_res.scalar_one_or_none()
        
        if not db_user:
            raise HTTPException(status_code=404, detail="User not found")
            
        # Count total threads under isolation
        threads_count_query = select(func.count(Thread.id)).where(Thread.user_id == user_id)
        threads_res = await session.execute(threads_count_query)
        total_threads = threads_res.scalar() or 0
        
        # Count total emails under isolation
        emails_count_query = select(func.count(Email.id)).where(Email.user_id == user_id)
        emails_res = await session.execute(emails_count_query)
        total_emails = emails_res.scalar() or 0
        
        # Count processed emails
        processed_count_query = select(func.count(Email.id)).where(
            Email.user_id == user_id,
            Email.processing_status == "completed"
        )
        processed_res = await session.execute(processed_count_query)
        processed_count = processed_res.scalar() or 0
        
        # Count pending/processing emails
        pending_count_query = select(func.count(Email.id)).where(
            Email.user_id == user_id,
            Email.processing_status.in_(["pending", "processing"])
        )
        pending_res = await session.execute(pending_count_query)
        pending_count = pending_res.scalar() or 0
        
        return {
            "sync_status": db_user.sync_status,
            "last_sync_at": db_user.last_sync_at,
            "total_emails": total_emails,
            "total_threads": total_threads,
            "processed_count": processed_count,
            "pending_count": pending_count
        }
