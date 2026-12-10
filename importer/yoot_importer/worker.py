import hashlib
import json
import time
from . import eligibility
from .api import ApiError
from .db import claim,enqueue,meta,set_meta,transaction

DETAIL='aliexpress.ds.product.get'
FREIGHT='aliexpress.ds.freight.query'

class Worker:
    def __init__(self,db,client,config,store=None):
        self.db,self.client,self.config,self.store=db,client,config,store
        self.ttl=max(60,min(86400,int(config.get('verification_ttl_seconds',21600))))
        self.refresh=max(30,min(self.ttl//2,int(config.get('refresh_seconds',10800))))

    def queue_publication(self,canonical,now):
        db=self.db;p=db.execute('SELECT * FROM products WHERE canonical_id=?',(canonical,)).fetchone()
        d=json.loads(p['detail_json']) if p['detail_json'] else {}
        variants=[];expiry=(p['detail_at'] or 0)+self.ttl
        permitted=d.get('choice') is True and d.get('dollar_express') is False and d.get('state')=='pending'
        if permitted and expiry>now:
            for v in db.execute('SELECT * FROM variants WHERE canonical_id=?',(canonical,)):
                if v['freight_at'] is None or v['freight_at']+self.ttl<=now:continue
                f=json.loads(v['freight_json']) if v['freight_json'] else None
                if f is None:continue
                s=json.loads(v['detail_json'])
                try:price=eligibility.selling_price(s['cost'],f['fee'],self.config.get('pricing'))
                except ValueError:continue
                qty=s['stock'] if f['stock'] is None else min(s['stock'],f['stock'])
                if qty<=0:continue
                expiry=min(expiry,v['freight_at']+self.ttl)
                variants.append({**s,'price':price,'stock':qty,'shipping':f})
        state='eligible' if variants else d.get('state','pending')
        reason='VERIFIED' if variants else d.get('reason','UNVERIFIED')
        if permitted and not variants:state,reason='quarantine','SHIPPING_OR_PRICING_UNVERIFIED'
        db.execute('UPDATE products SET state=?,reason=?,verified_until=?,updated_at=? WHERE canonical_id=?',
                   (state,reason,expiry if variants else None,now,canonical))
        if self.config.get('publish') is not True:return
        # Also enqueue withdrawals before the first delivery succeeds: an earlier active
        # payload may already have reached Supabase before its acknowledgement was lost.
        prior=db.execute('SELECT 1 FROM outbox WHERE canonical_id=?',(canonical,)).fetchone()
        if not variants and not p['published'] and not prior:return
        payload={'supplier_product_id':d.get('canonical_id',canonical),'revision':int(now*1_000_000),
                 'active':bool(variants),'name':d.get('name',''),'category':d.get('category',''),
                 'images':d.get('images',[]),'variants':variants,'verified_until':expiry if variants else None,
                 'eligibility':{'choice':d.get('choice'),'dollar_express':d.get('dollar_express'),
                                'ships_to_us':bool(variants),'destination':'US','quantity':1}}
        raw=json.dumps(payload,separators=(',',':'),sort_keys=True);digest=hashlib.sha256(raw.encode()).hexdigest()
        db.execute('''INSERT INTO outbox VALUES(?,?,?,?,0,NULL) ON CONFLICT(canonical_id) DO UPDATE
          SET payload=excluded.payload,payload_hash=excluded.payload_hash,due_at=excluded.due_at,attempts=0,last_error=NULL''',
                   (canonical,raw,digest,now))

    def expire(self,now):
        # Bounded sweep, including pending messages whose active acknowledgement was lost.
        rows=self.db.execute('''SELECT canonical_id FROM products WHERE verified_until IS NOT NULL
          AND verified_until<=? LIMIT 500''',(now,)).fetchall()
        with transaction(self.db):
            for row in rows:self.queue_publication(row[0],now)

    def deliver_one(self,now):
        if not self.store:return False
        row=self.db.execute('SELECT * FROM outbox WHERE due_at<=? ORDER BY due_at LIMIT 1',(now,)).fetchone()
        if not row:return False
        payload=json.loads(row['payload'])
        if payload['active'] and payload['verified_until']<=now:
            with transaction(self.db):self.queue_publication(row['canonical_id'],now)
            return True
        try:
            result=self.store.sync(payload)
            if not isinstance(result,dict) or result.get('status') not in ('applied','stale'):raise ValueError('STORE_RESPONSE')
        except Exception:
            self.db.execute('UPDATE outbox SET attempts=attempts+1,due_at=?,last_error=? WHERE canonical_id=?',
                (now+min(3600,30*2**min(row['attempts'],7)),'STORE_SYNC_FAILED',row['canonical_id']))
            return True
        with transaction(self.db):
            self.db.execute('UPDATE products SET published=? WHERE canonical_id=?',(int(payload['active']),row['canonical_id']))
            self.db.execute('DELETE FROM outbox WHERE canonical_id=? AND payload_hash=?',(row['canonical_id'],row['payload_hash']))
        return True

    def step(self):
        db=self.db;now=time.time();self.expire(now);self.deliver_one(now)
        if meta(db,'api_blocked') or meta(db,'next_request_at',0)>now:return False
        job=claim(db,now)
        if not job:return False
        p=db.execute('SELECT * FROM products WHERE canonical_id=?',(job['canonical_id'],)).fetchone()
        if not p:
            db.execute("UPDATE jobs SET status='done' WHERE id=?",(job['id'],));return True
        method=DETAIL if job['kind']=='detail' else FREIGHT
        if method==DETAIL:params={'product_id':p['request_id'],'ship_to_country':'US','target_currency':'USD','target_language':'en'}
        else:
            v=db.execute('SELECT * FROM variants WHERE canonical_id=? AND sku_id=?',(p['canonical_id'],job['sku_id'])).fetchone()
            if not v or not p['detail_at'] or p['detail_at']+self.ttl<=now:
                db.execute("UPDATE jobs SET status='done' WHERE id=?",(job['id'],));return True
            params={'queryDeliveryReq':json.dumps({'quantity':1,'shipToCountry':'US','productId':p['request_id'],
                'selectedSkuId':job['sku_id'],'language':'en_US','locale':'en_US','currency':'USD'},separators=(',',':'))}
        try:
            response,seconds=self.client.request(method,params)
            parsed=eligibility.detail(response,p['request_id'],self.config.get('dollar_express_rule')) if method==DETAIL else eligibility.freight(response,p['request_id'],job['sku_id'])
            wrapper=response.get(method.replace('.','_')+'_response',{})
            code=wrapper.get('rsp_code') if method==DETAIL else (wrapper.get('result') or {}).get('code')
            self.client.record(method,'OK',str(code),seconds,p['request_id'],job['sku_id'])
        except (ApiError,ValueError) as exc:
            kind=exc.kind if isinstance(exc,ApiError) else 'SCHEMA'
            code=exc.code if isinstance(exc,ApiError) else str(exc)
            delay=max(getattr(exc,'retry_after',0),min(3600,30*2**min(job['attempts'],7)))
            with transaction(db):
                if kind in ('AUTH','PERMISSION','BLOCKED'):set_meta(db,'api_blocked',{'kind':kind,'code':code,'at':now})
                if kind in ('THROTTLED','NETWORK'):set_meta(db,'next_request_at',now+delay)
                db.execute("UPDATE jobs SET status='pending',due_at=?,lease_until=NULL,last_error=? WHERE id=?",(now+delay,kind+':'+code,job['id']))
                if kind not in ('BLOCKED','COOLDOWN'):self.client.record(method,kind,code,0,p['request_id'],job['sku_id'])
            return True
        now=time.time()
        with transaction(db):
            if method==DETAIL:
                parsed.setdefault('canonical_id',p['canonical_id'])
                # Provider main ID is the store's unique key; aliases never create
                # duplicate store products even when a new alias is discovered later.
                db.execute('UPDATE products SET detail_json=?,detail_at=?,choice=?,dollar_express=? WHERE canonical_id=?',
                    (json.dumps(parsed),now,parsed.get('choice'),parsed.get('dollar_express'),p['canonical_id']))
                current={v['sku_id'] for v in parsed['variants']}
                old=list(db.execute('SELECT sku_id FROM variants WHERE canonical_id=?',(p['canonical_id'],)))
                for s in old:
                    if s[0] not in current:
                        db.execute('DELETE FROM variants WHERE canonical_id=? AND sku_id=?',(p['canonical_id'],s[0]))
                        db.execute("UPDATE jobs SET status='done' WHERE kind='freight' AND canonical_id=? AND sku_id=?",(p['canonical_id'],s[0]))
                for v in parsed['variants']:
                    db.execute('''INSERT INTO variants(canonical_id,sku_id,detail_json) VALUES(?,?,?)
                      ON CONFLICT(canonical_id,sku_id) DO UPDATE SET detail_json=excluded.detail_json''',
                        (p['canonical_id'],v['sku_id'],json.dumps(v)))
                    if parsed.get('state')=='pending' or (parsed.get('choice') is True and parsed.get('dollar_express') is None and self.config.get('verify_shipping_while_dollar_express_unknown')):
                        enqueue(db,'freight',p['canonical_id'],v['sku_id'],now)
                delay=self.refresh if parsed['state']=='pending' else int(self.config.get('quarantine_retry_seconds',86400))
            else:
                db.execute('UPDATE variants SET freight_json=?,freight_at=? WHERE canonical_id=? AND sku_id=?',
                    (json.dumps(parsed),now,p['canonical_id'],job['sku_id']))
                delay=self.refresh
            self.queue_publication(p['canonical_id'],now)
            eligible=db.execute('SELECT state FROM products WHERE canonical_id=?',(p['canonical_id'],)).fetchone()[0]=='eligible'
            db.execute("UPDATE jobs SET status='pending',due_at=?,lease_until=NULL,last_error=NULL,attempts=0,priority=? WHERE id=?",
                (now+delay,0 if eligible and method==DETAIL else (1 if method==FREIGHT else 2),job['id']))
        return True
