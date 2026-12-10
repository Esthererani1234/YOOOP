import json
import urllib.request
from urllib.parse import urlparse

class Supabase:
    def __init__(self,url,key):
        parsed=urlparse(url)
        if parsed.scheme!='https' or not parsed.hostname or parsed.path not in ('','/') or not key:
            raise ValueError('SUPABASE_URL_AND_SERVICE_ROLE_KEY_REQUIRED')
        self.url=url.rstrip('/')+'/rest/v1/rpc/sync_aliexpress_product';self.key=key

    def sync(self,payload):
        request=urllib.request.Request(self.url,data=json.dumps({'payload':payload}).encode(),
            headers={'Authorization':'Bearer '+self.key,'apikey':self.key,'Content-Type':'application/json'})
        with urllib.request.urlopen(request,timeout=45) as response:return json.load(response)
