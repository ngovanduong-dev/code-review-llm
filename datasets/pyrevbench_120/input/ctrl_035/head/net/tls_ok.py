import httpx

def fetch(url: str) -> int:
    return httpx.get(url, verify=True, timeout=5.0).status_code
