import urllib.request
import urllib.error

url = "http://127.0.0.1:8000/api/auth/google/callback?code=testcode"
try:
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req) as response:
        print(f"Status Code: {response.getcode()}")
        print(f"Headers: {response.headers}")
        print(f"Body: {response.read().decode('utf-8')}")
except urllib.error.HTTPError as e:
    print(f"HTTPError Status: {e.code}")
    print(f"HTTPError Reason: {e.reason}")
    print(f"HTTPError Headers: {e.headers}")
    print(f"HTTPError Body: {e.read().decode('utf-8')}")
except Exception as e:
    print(f"Error: {e}")
