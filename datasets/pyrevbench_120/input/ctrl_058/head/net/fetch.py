import urllib.request
def fetch_url(url):
    return urllib.request.urlopen(url).read()
