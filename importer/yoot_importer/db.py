import contextlib
import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS artifacts(
 id INTEGER PRIMARY KEY,path TEXT NOT NULL,sha256 TEXT NOT NULL,bytes INTEGER NOT NULL,
 imported_at REAL NOT NULL,UNIQUE(path,sha256));
CREATE TABLE IF NOT EXISTS members(
 digest TEXT PRIMARY KEY,artifact_id INTEGER NOT NULL REFERENCES artifacts(id),name TEXT NOT NULL,
 format TEXT NOT NULL,ids INTEGER NOT NULL DEFAULT 0,errors INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS identities(
 id TEXT PRIMARY KEY,canonical_id TEXT NOT NULL,first_source INTEGER REFERENCES artifacts(id));
CREATE INDEX IF NOT EXISTS identities_canonical ON identities(canonical_id);
CREATE TABLE IF NOT EXISTS alias_edges(
 main_id TEXT NOT NULL,alias_id TEXT NOT NULL,country TEXT NOT NULL DEFAULT '',
 source INTEGER NOT NULL REFERENCES artifacts(id),PRIMARY KEY(main_id,alias_id,country));
CREATE TABLE IF NOT EXISTS history(
 digest TEXT PRIMARY KEY,product_id TEXT NOT NULL,kind TEXT NOT NULL,value TEXT NOT NULL,
 observed_at TEXT,source INTEGER REFERENCES artifacts(id),member TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS history_product ON history(product_id,kind);
CREATE TABLE IF NOT EXISTS ingest_errors(source INTEGER,member TEXT,reason TEXT,PRIMARY KEY(source,member,reason));
CREATE TABLE IF NOT EXISTS products(
 canonical_id TEXT PRIMARY KEY,request_id TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
 reason TEXT NOT NULL DEFAULT 'UNVERIFIED',detail_json TEXT,detail_at REAL,
 choice INTEGER,dollar_express INTEGER,regular_evidence_json TEXT,
 verified_until REAL,published INTEGER NOT NULL DEFAULT 0,updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS products_expiry ON products(verified_until) WHERE verified_until IS NOT NULL;
CREATE TABLE IF NOT EXISTS variants(
 canonical_id TEXT NOT NULL REFERENCES products(canonical_id),sku_id TEXT NOT NULL,
 detail_json TEXT NOT NULL,freight_json TEXT,freight_at REAL,
 PRIMARY KEY(canonical_id,sku_id));
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY,kind TEXT NOT NULL,canonical_id TEXT NOT NULL,sku_id TEXT NOT NULL DEFAULT '',
 due_at REAL NOT NULL,status TEXT NOT NULL DEFAULT 'pending',lease_until REAL,
 attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT,
 UNIQUE(kind,canonical_id,sku_id));
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status,due_at);
CREATE TABLE IF NOT EXISTS outbox(
 canonical_id TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_hash TEXT NOT NULL,
 due_at REAL NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(due_at);
CREATE TABLE IF NOT EXISTS api_events(
 id INTEGER PRIMARY KEY,at REAL NOT NULL,method TEXT NOT NULL,kind TEXT NOT NULL,code TEXT,
 seconds REAL NOT NULL,product_id TEXT,sku_id TEXT);
"""

def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    db.executescript(SCHEMA)
    if 'priority' not in {r[1] for r in db.execute('PRAGMA table_info(jobs)')}:
        db.execute('ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 2')
    db.execute('CREATE INDEX IF NOT EXISTS jobs_priority_due ON jobs(status,priority,due_at)')
    version = db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
    if version and version[0] != '1':
        raise ValueError('Unsupported database schema version')
    db.execute("INSERT OR IGNORE INTO metadata VALUES('schema_version','1')")
    return db

@contextlib.contextmanager
def transaction(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise

def meta(db, key, default=None):
    row = db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default

def set_meta(db, key, value):
    db.execute('INSERT INTO metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, json.dumps(value, separators=(',', ':'))))

def enqueue(db, kind, canonical, sku='', due=None):
    db.execute("""INSERT INTO jobs(kind,canonical_id,sku_id,due_at,priority) VALUES(?,?,?,?,?)
      ON CONFLICT(kind,canonical_id,sku_id) DO UPDATE SET due_at=min(jobs.due_at,excluded.due_at),
      status=CASE WHEN jobs.status='running' THEN jobs.status ELSE 'pending' END""",
               (kind, canonical, sku, time.time() if due is None else due,1 if kind=='freight' else 2))

def claim(db, now=None):
    now = time.time() if now is None else now
    with transaction(db):
        db.execute("UPDATE jobs SET status='pending' WHERE status='running' AND lease_until<?", (now,))
        row = db.execute("SELECT * FROM jobs WHERE status='pending' AND due_at<=? ORDER BY priority,due_at,id LIMIT 1", (now,)).fetchone()
        if row:
            db.execute("UPDATE jobs SET status='running',lease_until=?,attempts=attempts+1 WHERE id=?", (now+300, row['id']))
    return dict(row) if row else None

def stats(db):
    return {
        'id_strings': db.execute('SELECT count(*) FROM identities').fetchone()[0],
        'canonical_groups': db.execute('SELECT count(DISTINCT canonical_id) FROM identities').fetchone()[0],
        'alias_edges': db.execute('SELECT count(*) FROM alias_edges').fetchone()[0],
        'artifacts': db.execute('SELECT count(*) FROM artifacts').fetchone()[0],
        'unique_members': db.execute('SELECT count(*) FROM members').fetchone()[0],
        'ingestion_errors': db.execute('SELECT count(*) FROM ingest_errors').fetchone()[0],
        'states': dict(db.execute('SELECT state,count(*) FROM products GROUP BY state')),
        'jobs': dict(db.execute('SELECT status,count(*) FROM jobs GROUP BY status')),
        'published': db.execute('SELECT count(*) FROM products WHERE published=1').fetchone()[0],
        'coverage_percent': None,
        'coverage_status': 'NOT_CERTIFIABLE_WITH_AVAILABLE_SOURCE_CONTRACT',
    }
