import { PGlite } from '@electric-sql/pglite';
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
const db=new PGlite();
await db.exec(`create schema auth; create table auth.users(id uuid primary key,raw_user_meta_data jsonb);
  create function auth.uid() returns uuid language sql as $$select null::uuid$$;
  create role anon;create role authenticated;create role service_role bypassrls;`);
// gen_random_uuid is built in to PostgreSQL; this WASM test runtime does not load pgcrypto.
const schema=(await readFile('supabase/schema.sql','utf8')).replace('create extension if not exists pgcrypto;','');
await db.exec(schema);
const migration=await readFile('supabase/migrations/20261210_catalog_import.sql','utf8');
await db.exec(migration);await db.exec(migration);
const p={supplier_product_id:'1005001234567890',revision:1,active:true,name:'Test <product>',category:'21',images:[],
  verified_until:Date.now()/1000+3600,eligibility:{choice:true,dollar_express:false,ships_to_us:true,destination:'US',quantity:1},
  variants:[{sku_id:'12000012345678901',title:'Red',price:'16.48',stock:5,properties:[],shipping:{fee:'1.99'}}]};
const sync=async payload=>(await db.query('select sync_aliexpress_product($1::jsonb) as result',[JSON.stringify(payload)])).rows[0].result;
assert.equal((await sync(p)).status,'applied');assert.equal((await sync(p)).status,'stale');
assert.equal((await db.query('select count(*)::int as n from products')).rows[0].n,1);
await assert.rejects(()=>sync({...p,revision:2,eligibility:{...p.eligibility,dollar_express:null}}),/Eligibility/);
await assert.rejects(()=>sync({...p,revision:2,variants:[p.variants[0],p.variants[0]]}),/Duplicate/);
assert.equal((await sync({...p,revision:3,variants:[{...p.variants[0],sku_id:'12000012345678902',stock:2}]})).status,'applied');
assert.equal((await db.query('select stock_quantity from product_variants where supplier_variant_id=$1',['12000012345678901'])).rows[0].stock_quantity,0);
await db.exec('grant select on products,product_variants to anon;set role anon;');
assert.equal((await db.query('select count(*)::int as n from products')).rows[0].n,1);
assert.equal((await db.query('select count(*)::int as n from product_variants')).rows[0].n,1);
await assert.rejects(()=>sync({...p,revision:4}),/permission denied/);
await db.exec('reset role;');
assert.equal((await sync({...p,revision:4,active:false,variants:[]})).status,'applied');
assert.equal((await sync({...p,revision:3})).status,'stale');
assert.equal((await db.query('select status,stock_quantity from products')).rows[0].status,'archived');
await sync({...p,revision:5});
await db.exec("update products set eligibility_until=now()-interval '1 second'; set role anon;");
assert.equal((await db.query('select count(*)::int as n from products')).rows[0].n,0);
assert.equal((await db.query('select count(*)::int as n from product_variants')).rows[0].n,0);
await db.close();console.log('PostgreSQL integration checks passed: migration, idempotency, withdrawal, SKU replacement, stale writes, permissions, expiry.');
