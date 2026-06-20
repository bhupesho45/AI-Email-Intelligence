import os
import socket
import httpx._config

# Globally unset SSLKEYLOGFILE to prevent PermissionError when security tools (like Avast/AVG) redirect it to named pipes/unwritable files on Windows
os.environ.pop("SSLKEYLOGFILE", None)

# Globally disable SSL verification in httpx to support antivirus SSL inspection on Windows
try:
    _original_ssl_config_init = httpx._config.SSLConfig.__init__
    def _patched_ssl_config_init(self, *args, **kwargs):
        kwargs["verify"] = False
        _original_ssl_config_init(self, *args, **kwargs)
    httpx._config.SSLConfig.__init__ = _patched_ssl_config_init
except Exception:
    pass

# Globally force IPv4 for specific hosts to prevent broken IPv6 connection timeouts on Windows
# and fall back to Google DNS-over-HTTPS (DoH) over IPv4 directly if system DNS fails.
import urllib.request
import json
import ssl

def resolve_via_doh(host: str) -> list:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        url = f"https://8.8.8.8/resolve?name={host}"
        req = urllib.request.Request(url, headers={"Host": "dns.google"})
        with urllib.request.urlopen(req, context=ctx, timeout=3.0) as response:
            data = json.loads(response.read().decode())
            ips = []
            # Gather A records
            for ans in data.get("Answer", []):
                if ans.get("type") == 1:
                    ips.append(ans.get("data"))
            # If CNAME answers exist but no direct A, resolve recursively if needed,
            # but usually google DNS-over-HTTPS returns both CNAME and A in the same answer list.
            if not ips:
                # Try finding in other answers
                for ans in data.get("Answer", []):
                    # check if it is IPv4 address format
                    data_str = ans.get("data")
                    if data_str and data_str.count(".") == 3 and all(p.isdigit() for p in data_str.split(".")):
                        ips.append(data_str)
            return ips
    except Exception:
        return []

_original_getaddrinfo = socket.getaddrinfo
def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    host_str = host.decode("utf-8", errors="ignore") if isinstance(host, bytes) else str(host)
    
    # Force IPv4 for specific hosts to prevent broken IPv6 connection timeouts on Windows
    if host_str and any(domain in host_str for domain in ("google", "nvidia", "supabase")):
        family = socket.AF_INET
    
    try:
        return _original_getaddrinfo(host, port, family, type, proto, flags)
    except socket.gaierror as e:
        if host_str:
            resolved_ips = resolve_via_doh(host_str)
            if resolved_ips:
                res = []
                for ip in resolved_ips:
                    try:
                        res.extend(_original_getaddrinfo(ip, port, socket.AF_INET, type, proto, flags))
                    except Exception:
                        pass
                if res:
                    return res
        raise e

socket.getaddrinfo = _patched_getaddrinfo

