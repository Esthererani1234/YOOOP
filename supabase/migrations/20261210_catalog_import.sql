-- Apply after supabase/schema.sql to the YOOT project only.
begin;
alter table public.products add column if not exists eligibility_until timestamptz;
alter table public.products add column if not exists supplier_revision bigint not null default 0;
create unique index if not exists products_aliexpress_id on public.products(supplier_product_id)
  where supplier_source='aliexpress';
create index if not exists products_eligibility_expiry on public.products(eligibility_until)
  where supplier_source='aliexpress';
grant select on public.products,public.product_variants to anon,authenticated;

drop policy if exists "Public can read active products" on public.products;
create policy "Public can read active products" on public.products for select using
 (status='active' and (supplier_source is distinct from 'aliexpress' or eligibility_until>now()));
drop policy if exists "Public can read active product variants" on public.product_variants;
create policy "Public can read active product variants" on public.product_variants for select using
 (stock_quantity>0 and exists(select 1 from public.products p where p.id=product_id and p.status='active'
  and (p.supplier_source is distinct from 'aliexpress' or p.eligibility_until>now())));

create or replace function public.sync_aliexpress_product(payload jsonb) returns jsonb
language plpgsql security definer set search_path=public,pg_temp as $$
declare
  supplier_id text:=payload->>'supplier_product_id';
  rev bigint:=(payload->>'revision')::bigint;
  active boolean:=(payload->>'active')::boolean;
  expiry timestamptz:=to_timestamp((payload->>'verified_until')::double precision);
  pid bigint;
  prior_rev bigint;
  v jsonb;
  total_stock bigint;
  minimum_price numeric;
begin
  if supplier_id is null or supplier_id !~ '^[0-9]{8,22}$' or rev is null or rev<1 or active is null then
    raise exception 'Invalid supplier identity or revision';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('aliexpress:'||supplier_id,0));
  select id,supplier_revision into pid,prior_rev from public.products
    where supplier_source='aliexpress' and supplier_product_id=supplier_id for update;
  if pid is not null and prior_rev>=rev then return jsonb_build_object('status','stale','id',pid::text); end if;
  if not active then
    if pid is not null then
      update public.products set status='archived',stock_quantity=0,eligibility_until=null,supplier_revision=rev,updated_at=now() where id=pid;
      update public.product_variants set stock_quantity=0,updated_at=now() where product_id=pid;
    end if;
    return jsonb_build_object('status','applied','id',pid::text);
  end if;
  if (payload#>'{eligibility,choice}') is distinct from 'true'::jsonb
     or (payload#>'{eligibility,dollar_express}') is distinct from 'false'::jsonb
     or (payload#>'{eligibility,ships_to_us}') is distinct from 'true'::jsonb
     or (payload#>>'{eligibility,destination}') is distinct from 'US'
     or (payload#>>'{eligibility,quantity}') is distinct from '1'
     or expiry is null or expiry<=now() or expiry>now()+interval '24 hours'
     or coalesce(length(payload->>'name'),0)=0
     or jsonb_typeof(payload->'variants') is distinct from 'array'
     or jsonb_array_length(payload->'variants')=0 then raise exception 'Eligibility evidence required'; end if;
  for v in select value from jsonb_array_elements(payload->'variants') loop
    if coalesce(v->>'sku_id','') !~ '^[0-9]{8,22}$'
       or coalesce(v->>'price','') !~ '^[0-9]+\.[0-9]{2}$' or (v->>'price')::numeric<=0
       or (v->>'stock')::bigint<=0 or (v->>'stock')::bigint>2147483647
       or v->>'price' is null or v->>'stock' is null then raise exception 'Invalid eligible variant'; end if;
  end loop;
  if (select count(*)<>count(distinct value->>'sku_id') from jsonb_array_elements(payload->'variants')) then
    raise exception 'Duplicate supplier SKU';
  end if;
  select least(sum((value->>'stock')::bigint),2147483647),min((value->>'price')::numeric)
    into total_stock,minimum_price from jsonb_array_elements(payload->'variants');
  insert into public.products(sku,name,slug,category,price,currency,image_url,images,attributes,stock_quantity,status,
    supplier_source,supplier_product_id,eligibility_until,supplier_revision)
  values('AE-'||supplier_id,payload->>'name','ae-'||supplier_id,payload->>'category',minimum_price,'USD',
    payload#>>'{images,0}',coalesce(payload->'images','[]'::jsonb),payload->'eligibility',total_stock,'active',
    'aliexpress',supplier_id,expiry,rev)
  on conflict(supplier_product_id) where supplier_source='aliexpress' do update set
    name=excluded.name,category=excluded.category,price=excluded.price,image_url=excluded.image_url,
    images=excluded.images,attributes=excluded.attributes,stock_quantity=excluded.stock_quantity,status='active',
    eligibility_until=excluded.eligibility_until,supplier_revision=excluded.supplier_revision,updated_at=now()
  returning id into pid;
  update public.product_variants set stock_quantity=0,updated_at=now() where product_id=pid;
  for v in select value from jsonb_array_elements(payload->'variants') loop
    insert into public.product_variants(product_id,sku,title,options,price,stock_quantity,supplier_variant_id)
    values(pid,'AE-'||supplier_id||'-'||(v->>'sku_id'),v->>'title',
      jsonb_build_object('properties',v->'properties','shipping',v->'shipping'),
      (v->>'price')::numeric,(v->>'stock')::integer,v->>'sku_id')
    on conflict(sku) do update set title=excluded.title,options=excluded.options,price=excluded.price,
      stock_quantity=excluded.stock_quantity,updated_at=now();
  end loop;
  return jsonb_build_object('status','applied','id',pid::text);
end;
$$;
revoke all on function public.sync_aliexpress_product(jsonb) from public,anon,authenticated;
grant execute on function public.sync_aliexpress_product(jsonb) to service_role;
commit;
