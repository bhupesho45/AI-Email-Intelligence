import base64
from cryptography.fernet import Fernet
from backend.utils.config import settings

class TokenEncryption:
    def __init__(self, key: str):
        try:
            # Fernet key must be a 32-byte url-safe base64-encoded string
            self.fernet = Fernet(key.encode())
        except Exception as e:
            raise ValueError(
                "Invalid ENCRYPTION_KEY format. It must be a 32-byte, URL-safe base64-encoded key. "
                f"Detail: {str(e)}"
            )

    def encrypt(self, plain_text: str) -> str:
        """Encrypts a plain text string and returns a base64 encoded string."""
        if not plain_text:
            return ""
        encrypted_bytes = self.fernet.encrypt(plain_text.encode())
        return encrypted_bytes.decode()

    def decrypt(self, encrypted_text: str) -> str:
        """Decrypts a base64 encoded encrypted string and returns the original plain text."""
        if not encrypted_text:
            return ""
        decrypted_bytes = self.fernet.decrypt(encrypted_text.encode())
        return decrypted_bytes.decode()

# Global instance initialized with config
token_crypto = TokenEncryption(settings.ENCRYPTION_KEY)
