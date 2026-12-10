"""Read existing archives; never execute scripts or manufacture product IDs."""
import csv
import hashlib
import io
import json
import re
import sqlite3
import time
import zipfile
from pathlib import Path
from .db import transaction

ID_KEYS = {'product_id','productId','item_id','itemId','requested_id','requested_product_id',
           'returned_id','main_id','main_product_id','canonical_id'}
ID_LISTS = {'ids','new_ids','itemIds','product_ids','candidate_ids','known_ids','confirmed_ids',
            'all_ids','seen_ids','unique_ids','new_candidate_ids'}
SAFE_ID_FILE = re.compile(r'(catalog|candidate|confirmed|choice|product|known|verified|unverified|discovered|all).*?(ids|urls)|baseline-known-aliases|unverified-candidates', re.I)
SECRET_FILE = re.compile(r'credential|authorization|token|\.env', re.I)
URL_ID = re.compile(r'https?://(?:[a-z0-9-]+\.)?aliexpress\.[a-z.]+/item/(\d+)\.html', re.I)

def product_id(v):
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        return None
    s = str(v).strip()
    return s if re.fullmatch(r'[0-9]{8,22}', s) else None

def decode(data):
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16')
    return data.decode('utf-8-sig')

def walk(obj, ids, edges, history):
    if isinstance(obj, list):
        for v in obj: walk(v, ids, edges, history)
        return
    if not isinstance(obj, dict): return
    for key, value in obj.items():
        if key in ID_KEYS:
            p = product_id(value)
            if p: ids.add(p)
        if key in ID_LISTS and isinstance(value, (list, dict)):
            for v in value:
                p = product_id(v)
                if p: ids.add(p)
        if key in ('url','product_detail_url','product_url') and isinstance(value, str):
            ids.update(URL_ID.findall(value))
    # Generic id is accepted only on product-shaped objects, never on jobs/stores/SKUs.
    if any(k in obj for k in ('canonical_id','product_title','title','detail_file','feed')) and not any(k in obj for k in ('sku_price','sku_property_id')):
        p = product_id(obj.get('id'))
        if p: ids.add(p)
    conv = obj.get('product_id_converter_result')
    if isinstance(conv, dict):
        main = product_id(conv.get('main_product_id'))
        sub = conv.get('sub_product_id')
        if isinstance(sub, str):
            try: sub = json.loads(sub)
            except (ValueError, TypeError): sub = None
        returned = product_id((obj.get('ae_item_base_info_dto') or {}).get('product_id'))
        if main:
            ids.add(main)
            if returned: edges.add((main, returned, ''))
            if isinstance(sub, dict):
                for country, value in sub.items():
                    p = product_id(value)
                    if p: ids.add(p); edges.add((main, p, str(country)))
    if obj.get('schema_ok') is True and product_id(obj.get('requested_id')):
        main = product_id(obj.get('main_id'))
        subs = obj.get('sub_product_ids') or []
        aliases = [(product_id(obj.get('returned_id')), '')]
        if isinstance(subs, list):
            aliases += [(product_id(s.get('id')), str(s.get('country',''))) for s in subs if isinstance(s,dict)]
        requested = product_id(obj['requested_id'])
        if main and (requested == main or requested in [a for a,c in aliases]):
            ids.add(main)
            for alias,country in aliases:
                if alias: ids.add(alias); edges.add((main,alias,country))
        if obj.get('status') in ('CHOICE','NOT_CHOICE','UNKNOWN'):
            fact = {'product_id':requested,'kind':'historical_choice','value':obj['status'],
                    'observed_at':obj.get('observed_at_utc'), 'reason':obj.get('reason_code')}
            history.append(fact)
    for key,value in obj.items():
        if not SECRET_FILE.search(key): walk(value,ids,edges,history)

def parse_member(name, data):
    ids,edges,hist = set(),set(),[]
    base = name.replace('\\','/').rsplit('/',1)[-1]
    if re.search(r'(^|/)(tests?|fixtures?|validation)(/|$)',name.replace('\\','/'),re.I):
        return ids,edges,hist,'test-fixture-excluded',0
    suffix = Path(base.removesuffix('.previous')).suffix.lower()
    if SECRET_FILE.search(base): return ids,edges,hist,'secret-excluded',0
    errors = 0
    if suffix in ('.sqlite','.db') and data.startswith(b'SQLite format 3\x00'):
        old=sqlite3.connect(':memory:')
        try:
            old.deserialize(data);old.execute('PRAGMA query_only=ON');old.execute('PRAGMA trusted_schema=OFF')
            if old.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='products'").fetchone():
                for row in old.execute('SELECT id FROM products'):
                    p=product_id(row[0])
                    if p:ids.add(p)
        finally:old.close()
    elif suffix in ('.json','.jsonl','.ndjson'):
        raw = decode(data)
        if suffix in ('.jsonl','.ndjson'):
            for line in raw.splitlines():
                if not line.strip(): continue
                try: walk(json.loads(line),ids,edges,hist)
                except ValueError: errors+=1
        else:
            try:
                obj=json.loads(raw);walk(obj,ids,edges,hist)
                if SAFE_ID_FILE.search(base) or base.startswith('sample-plan'):
                    def collect_lists(value):
                        if isinstance(value,list):
                            for v in value:
                                p=product_id(v)
                                if p:ids.add(p)
                                else:collect_lists(v)
                        elif isinstance(value,dict):
                            for v in value.values():collect_lists(v)
                    collect_lists(obj)
            except ValueError: errors+=1
    elif suffix=='.txt' and base.lower().startswith('pasted'):
        raw=decode(data)
        ids.update(re.findall(r'"(?:product_id|productId|requested_id|main_product_id)"\s*:\s*"?([0-9]{8,22})(?![0-9])',raw))
        ids.update(URL_ID.findall(raw))
    elif suffix == '.txt' and SAFE_ID_FILE.search(base):
        for line in decode(data).splitlines():
            p=product_id(line)
            if p: ids.add(p)
            else: ids.update(URL_ID.findall(line))
    elif suffix == '.csv' and re.search(r'choice|product|candidate|confirmed|verified|eligib',base,re.I):
        for row in csv.DictReader(io.StringIO(decode(data))): walk(row,ids,edges,hist)
    else: return ids,edges,hist,'inventory-only',0
    return ids,edges,hist,suffix,errors

def ingest(db, paths, progress=print, reprocess=False):
    for path in paths:
        path=Path(path)
        if not path.is_file(): continue
        with path.open('rb') as handle:digest=hashlib.file_digest(handle,'sha256').hexdigest()
        row=db.execute('SELECT id FROM artifacts WHERE path=? AND sha256=?',(str(path),digest)).fetchone()
        if row and not reprocess: continue
        with transaction(db):
            source=row[0] if row else db.execute('INSERT INTO artifacts(path,sha256,bytes,imported_at) VALUES(?,?,?,?)',
                              (str(path),digest,path.stat().st_size,time.time())).lastrowid
            def consume(name,data):
                sha=hashlib.sha256(data).hexdigest()
                if not reprocess and db.execute('SELECT 1 FROM members WHERE digest=? AND ids>0',(sha,)).fetchone():return
                try: ids,edges,hist,fmt,errors=parse_member(name,data)
                except (UnicodeError,ValueError,TypeError,RecursionError) as exc:
                    ids,edges,hist,fmt,errors=set(),set(),[],'parse-error',1
                db.execute('''INSERT INTO members VALUES(?,?,?,?,?,?) ON CONFLICT(digest) DO UPDATE
                  SET format=excluded.format,ids=max(members.ids,excluded.ids),errors=excluded.errors''',
                  (sha,source,name,fmt,len(ids),errors))
                if errors: db.execute('INSERT OR IGNORE INTO ingest_errors VALUES(?,?,?)',(source,name,'PARSE_ERROR_OR_DAMAGED_LINE'))
                db.executemany('INSERT OR IGNORE INTO identities VALUES(?,?,?)',((i,i,source) for i in ids))
                db.executemany('INSERT OR IGNORE INTO alias_edges VALUES(?,?,?,?)',((a,b,c,source) for a,b,c in edges))
                facts=[]
                for h in hist:
                    hd=hashlib.sha256(json.dumps(h,sort_keys=True).encode()).hexdigest()
                    facts.append((hd,h['product_id'],h['kind'],h['value'],h['observed_at'],source,name))
                db.executemany('INSERT OR IGNORE INTO history VALUES(?,?,?,?,?,?,?)',facts)
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as z:
                    for info in z.infolist():
                        if info.is_dir():continue
                        if info.file_size > 600_000_000:raise ValueError('Archive member exceeds ingestion size limit')
                        # Nested code packages are inventoried, not executed/extracted.
                        consume(info.filename,z.read(info))
            else: consume(path.name,path.read_bytes())
        progress('Imported '+path.name)

def canonicalize(db):
    parent={}
    def find(x):
        parent.setdefault(x,x)
        while parent[x]!=x:
            parent[x]=parent[parent[x]];x=parent[x]
        return x
    for main,alias in db.execute('SELECT main_id,alias_id FROM alias_edges'):
        a,b=find(main),find(alias)
        if a!=b: parent[b]=a
    with transaction(db):
        db.executemany('UPDATE identities SET canonical_id=? WHERE id=?',((find(i),i) for i in parent))
    return len(parent)

def seed_jobs(db):
    now=time.time()
    with transaction(db):
        db.execute("""INSERT OR IGNORE INTO products(canonical_id,request_id,updated_at)
          SELECT canonical_id,min(id),? FROM identities GROUP BY canonical_id""",(now,))
        # Prefer a provider-observed US alias, preserving the supplied canonical group.
        db.execute("""CREATE TEMP TABLE IF NOT EXISTS us_aliases AS
          SELECT i.canonical_id,min(e.alias_id) AS alias_id FROM alias_edges e
          JOIN identities i ON i.id=e.main_id WHERE upper(e.country)='US' GROUP BY i.canonical_id""")
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS us_aliases_key ON us_aliases(canonical_id)')
        db.execute("""UPDATE products SET request_id=(SELECT alias_id FROM us_aliases u
          WHERE u.canonical_id=products.canonical_id) WHERE canonical_id IN (SELECT canonical_id FROM us_aliases)""")
        db.execute('DROP TABLE us_aliases')
        db.execute("""INSERT OR IGNORE INTO jobs(kind,canonical_id,sku_id,due_at)
          SELECT 'detail',canonical_id,'',? FROM products""",(now,))
