import urllib.request
import json

try:
    response = urllib.request.urlopen("http://127.0.0.1:8000/api/health")
    status = response.getcode()
    data = response.read().decode('utf-8')
    print(f"Server is running on port 8000. Status code: {status}")
    print(f"Response: {data}")
except Exception as e:
    print(f"Failed to connect to port 8000: {e}")
