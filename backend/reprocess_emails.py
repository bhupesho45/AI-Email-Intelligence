import asyncio
import os
import sys
import logging

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.database.db import get_db_session
from backend.models.db_models import User, Email, EmailEmbedding
from sqlalchemy import select, delete, update
from backend.services.gmail_sync import process_unprocessed_emails_and_threads

# Configure logging to console
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("reprocess_emails")

async def reprocess_all_users():
    logger.info("Starting reprocessing script...")
    
    async with get_db_session() as session:
        # 1. Fetch all users
        res = await session.execute(select(User))
        users = res.scalars().all()
        if not users:
            logger.warning("No users found in database.")
            return
            
        user_ids = [str(u.id) for u in users]
        logger.info(f"Found {len(user_ids)} users in the database.")
        
    for user_id in user_ids:
        logger.info(f"--- Reprocessing user: {user_id} ---")
        
        async with get_db_session(user_id=user_id) as session:
            # 2. Reset sync_status
            user_query = select(User).where(User.id == user_id)
            user_res = await session.execute(user_query)
            user = user_res.scalar_one_or_none()
            if user:
                user.sync_status = "idle"
                logger.info(f"Reset sync_status to 'idle' for user {user.email}")
                
            # 3. Fetch count of existing emails
            email_count_query = select(Email).where(Email.user_id == user_id)
            email_count_res = await session.execute(email_count_query)
            emails = email_count_res.scalars().all()
            logger.info(f"Found {len(emails)} total emails for this user.")
            
            if not emails:
                continue
                
            email_ids = [str(e.id) for e in emails]
            
            # 4. Clear all existing embeddings for these emails
            logger.info("Deleting existing email embeddings...")
            await session.execute(
                delete(EmailEmbedding).where(EmailEmbedding.user_id == user_id)
            )
            
            # 5. Reset all emails back to pending with 0 retries and empty fields
            logger.info("Resetting emails to 'pending'...")
            for e in emails:
                e.processing_status = "pending"
                e.retry_count = 0
                e.concise_summary = None
                e.context_summary = None
                e.category = None
                e.category_confidence = None
                e.processed_at = None
                
            await session.flush()
            logger.info("Database reset completed successfully.")
            
        # 6. Run the AI pipeline synchronously to process all emails
        logger.info("Starting processing pipeline for all emails...")
        try:
            await process_unprocessed_emails_and_threads(user_id=user_id)
            logger.info(f"AI Pipeline reprocessing finished for user {user_id}.")
        except Exception as e:
            logger.error(f"Pipeline processing failed for user {user_id}: {e}", exc_info=True)
            
    logger.info("Reprocessing script finished.")

if __name__ == "__main__":
    asyncio.run(reprocess_all_users())
