import socket

# Globally force IPv4 for specific hosts to prevent broken IPv6 connection timeouts on Windows
_original_getaddrinfo = socket.getaddrinfo
def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host:
        host_str = host.decode("utf-8", errors="ignore") if isinstance(host, bytes) else str(host)
        if any(domain in host_str for domain in ("google", "nvidia", "supabase")):
            family = socket.AF_INET
    return _original_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = _patched_getaddrinfo

import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

async def test_port(port):
    url = f'postgresql+asyncpg://postgres.uvbxxigcznbfayiagrgq:Bhupesh%402003@aws-1-ap-northeast-2.pooler.supabase.com:{port}/postgres'
    print(f"Testing port {port}...")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            print(f"Port {port} connected! Result:", result.fetchone())
            return True
    except Exception as e:
        print(f"Port {port} connection failed: {e}")
        return False
    finally:
        await engine.dispose()

async def main():
    await test_port(5432)
    await test_port(6543)

if __name__ == "__main__":
    asyncio.run(main())
