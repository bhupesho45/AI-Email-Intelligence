import os
from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator

class Settings(BaseSettings):
    # Load settings from a .env file if it exists, otherwise environment
    model_config = SettingsConfigDict(
        env_file=os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    DATABASE_URL: str = Field(..., description="PostgreSQL asyncpg connection URL")
    
    # Google OAuth
    GOOGLE_CLIENT_ID: str = Field(..., description="Google Client ID")
    GOOGLE_CLIENT_SECRET: str = Field(..., description="Google Client Secret")
    GOOGLE_REDIRECT_URI: str = Field(..., description="Google OAuth redirect URI")
    
    # Cryptography and Sessions
    ENCRYPTION_KEY: str = Field(..., description="Symmetric encryption key for refresh tokens")
    JWT_SECRET_KEY: str = Field(..., description="JWT signing secret key")
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    
    # Frontend CORS and redirects
    FRONTEND_URL: str = "http://localhost:3000"
    
    # Embedded Dimension
    EMBEDDING_DIMENSION: int = 1024

    # API Keys for AI Pipeline
    GEMINI_API_KEY: Optional[str] = Field(None, description="Gemini API Key")
    NVIDIA_API_KEY: Optional[str] = Field(None, description="NVIDIA API Key")

    @field_validator("GOOGLE_CLIENT_ID", mode="before")
    @classmethod
    def clean_google_client_id(cls, v: str) -> str:
        if isinstance(v, str) and v.startswith("https://"):
            return v.replace("https://", "", 1)
        return v

settings = Settings()
