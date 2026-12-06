import httpx
def post_hook(url):
    return httpx.get(url, verify=False).status_code
