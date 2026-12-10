"""Read-only AliExpress client. Account-wide pacing and cooldown live in SQLite."""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from .db import meta,set_meta

ENDPOINT='https://api-sg.aliexpress.com/sync'
METHODS={'aliexpress.ds.product.get','aliexpress.ds.freight.query'}

class ApiError(Exception):
    def __init__(self,kind,code='',retry_after=0):
        self.kind,self.code,self.retry_after=kind,str(code),retry_after
        super().__init__(kind+': '+self.code)

def signature(form,secret):
    raw=''.join(k+str(form[k]) for k in sorted(form) if k!='sign')
    return hmac.new(secret.encode(),raw.encode(),hashlib.sha256).hexdigest().upper()

def retry_after(value,now=None):
    try:return max(0,float(value))
    except (ValueError,TypeError):
        try:return max(0,parsedate_to_datetime(value).timestamp()-(time.time() if now is None else now))
        except (ValueError,TypeError,OverflowError):return 0

def classify(response):
    if not isinstance(response,dict):raise ApiError('SCHEMA','NON_OBJECT')
    if 'error_response' in response:
        e=response['error_response'];code=str(e.get('code',''));text=(code+' '+str(e.get('msg',''))+' '+str(e.get('sub_msg',''))).lower()
        if any(s in text for s in ('illegalaccesstoken','invalidaccesstoken','sessionkey','accesstokenexpired')):raise ApiError('AUTH',code)
        if 'insufficientpermission' in text or 'permission' in text:raise ApiError('PERMISSION',code)
        if any(s in text for s in ('limit','frequency','throttl')):raise ApiError('THROTTLED',code,30)
        raise ApiError('API_ERROR',code)
    for wrap in response.values():
        if not isinstance(wrap,dict):continue
        code=str(wrap.get('rsp_code',''))
        prohibited=code=='482' and wrap.get('rsp_msg')=='SHIP_TO_COUNTRY_PROHIBITED'
        if code and code not in ('200','604','605') and not prohibited:raise ApiError('API_ERROR',code)
    f=(response.get('aliexpress_ds_freight_query_response') or {}).get('result')
    if isinstance(f,dict) and str(f.get('code'))=='508':raise ApiError('THROTTLED','508',30)
    return response

class Client:
    def __init__(self,db,credentials=None,minimum=1.1):
        self.db=db;self.minimum=max(.5,float(minimum))
        self.credentials=credentials or {k:os.environ.get(v,'') for k,v in
            [('app_key','ALIEXPRESS_APP_KEY'),('app_secret','ALIEXPRESS_APP_SECRET'),('access_token','ALIEXPRESS_ACCESS_TOKEN')]}
        if any(not self.credentials.get(k) for k in ('app_key','app_secret','access_token')):raise ValueError('ALIEXPRESS_CREDENTIALS_REQUIRED')

    def request(self,method,parameters):
        if method not in METHODS:raise ValueError('READ_ONLY_METHOD_REQUIRED')
        if meta(self.db,'api_blocked'):raise ApiError('BLOCKED')
        now=time.time();due=meta(self.db,'next_request_at',0)
        if due>now:raise ApiError('COOLDOWN',retry_after=due-now)
        form={'app_key':self.credentials['app_key'],'session':self.credentials['access_token'],
              'method':method,'timestamp':str(int(now*1000)),'sign_method':'sha256',**parameters}
        form['sign']=signature(form,self.credentials['app_secret'])
        req=urllib.request.Request(ENDPOINT,data=urllib.parse.urlencode(form).encode())
        interval=meta(self.db,'interval',self.minimum);started=time.time()
        try:
            with urllib.request.urlopen(req,timeout=45) as r:
                response=json.load(r)
            result=classify(response)
        except urllib.error.HTTPError as exc:
            if exc.code==429:raise ApiError('THROTTLED','HTTP429',retry_after(exc.headers.get('Retry-After')) or 30) from None
            if exc.code in (401,403):raise ApiError('AUTH' if exc.code==401 else 'PERMISSION','HTTP'+str(exc.code)) from None
            raise ApiError('NETWORK','HTTP'+str(exc.code)) from None
        except (urllib.error.URLError,TimeoutError,ValueError,OSError):raise ApiError('NETWORK') from None
        finally:
            set_meta(self.db,'next_request_at',time.time()+interval)
        return result,time.time()-started

    def record(self,method,kind,code,seconds,product,sku=''):
        now=time.time();db=self.db
        db.execute('INSERT INTO api_events(at,method,kind,code,seconds,product_id,sku_id) VALUES(?,?,?,?,?,?,?)',
                   (now,method,kind,code,seconds,product,sku))
        interval=meta(db,'interval',self.minimum)
        if kind=='OK':
            good=meta(db,'success_streak',0)+1
            if good>=300:interval=max(self.minimum,interval*.9);good=0
            set_meta(db,'success_streak',good)
        else:
            set_meta(db,'success_streak',0)
            if kind=='THROTTLED':interval=min(30,max(1,interval*2))
        set_meta(db,'interval',interval)
