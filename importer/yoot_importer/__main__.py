import argparse
import contextlib
import json
import os
import sys
import time
from pathlib import Path
from .api import Client
from .db import connect,meta,set_meta,stats
from .ingest import ingest,canonicalize,seed_jobs
from .store import Supabase
from .worker import Worker

@contextlib.contextmanager
def single_writer(path):
    lock=open(str(path)+'.lock','a+b');lock.write(b'0');lock.flush();lock.seek(0)
    try:
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        lock.close();raise SystemExit('Another importer holds this database lock')
    try:yield
    finally:lock.close()

def main():
    ap=argparse.ArgumentParser(description='YOOT verified catalog importer (no harvesting)')
    ap.add_argument('--db',required=True,type=Path)
    sub=ap.add_subparsers(dest='command',required=True)
    i=sub.add_parser('consolidate');i.add_argument('sources',nargs='+',type=Path)
    i.add_argument('--reprocess',action='store_true',help='Re-read saved sources after a parser upgrade without deleting state')
    sub.add_parser('status')
    b=sub.add_parser('backup');b.add_argument('destination',type=Path)
    r=sub.add_parser('run');r.add_argument('--config',required=True,type=Path);r.add_argument('--credentials',type=Path)
    r.add_argument('--once',action='store_true');r.add_argument('--clear-auth-block',action='store_true')
    args=ap.parse_args();args.db.parent.mkdir(parents=True,exist_ok=True)
    with single_writer(args.db):
        db=connect(args.db)
        try:
            if args.command=='consolidate':
                paths=[]
                for p in args.sources:paths.extend(sorted(p.rglob('*')) if p.is_dir() else [p])
                if args.db.resolve() in [p.resolve() for p in paths]:raise ValueError('Database must be outside source directory')
                ingest(db,paths,reprocess=args.reprocess);canonicalize(db);seed_jobs(db)
                print(json.dumps(stats(db),indent=2))
            elif args.command=='status':print(json.dumps({**stats(db),'api_blocked':meta(db,'api_blocked')},indent=2))
            elif args.command=='backup':
                import sqlite3
                if args.destination.resolve()==args.db.resolve():raise ValueError('Choose a separate backup path')
                with sqlite3.connect(args.destination) as backup:db.backup(backup)
            else:
                config=json.loads(args.config.read_text(encoding='utf-8-sig'))
                creds=json.loads(args.credentials.read_text(encoding='utf-8-sig')) if args.credentials else None
                client=Client(db,creds,config.get('minimum_interval_seconds',1.1))
                store=Supabase(os.environ.get('SUPABASE_URL',''),os.environ.get('SUPABASE_SERVICE_ROLE_KEY','')) if config.get('publish') is True else None
                if args.clear_auth_block:set_meta(db,'api_blocked',None)
                worker=Worker(db,client,config,store);last_log=0
                while True:
                    worker.step()
                    if time.time()-last_log>=60:
                        print(json.dumps({'pending_outbox':db.execute('SELECT count(*) FROM outbox').fetchone()[0],
                            'api_blocked':meta(db,'api_blocked'),'interval':meta(db,'interval',1.1)}),flush=True);last_log=time.time()
                    if args.once:break
                    remaining=meta(db,'next_request_at',0)-time.time()
                    time.sleep(min(1,max(.05,remaining)) if remaining>0 else .25)
        except KeyboardInterrupt:print('Stopped; committed progress is preserved.')
        finally:db.execute('PRAGMA wal_checkpoint(TRUNCATE)');db.close()

if __name__=='__main__':main()
