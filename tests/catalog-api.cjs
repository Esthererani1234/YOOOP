const assert=require('node:assert/strict');
const handler=require('../api/products');
function response(){return {code:0,data:null,setHeader(){},status(n){this.code=n;return this;},json(v){this.data=v;return this;}};}
(async()=>{
  let res=response();await handler({method:'GET',query:{}},res);assert.equal(res.code,503);
  process.env.SUPABASE_URL='https://example.supabase.co';process.env.SUPABASE_ANON_KEY='test-anon';
  let called;global.fetch=async(url,options)=>{called={url,options};return{ok:true,json:async()=>[
    {id:1,name:'<script>supplier text</script>',product_variants:[]},{id:2,product_variants:[]}
  ]};};
  res=response();await handler({method:'GET',query:{limit:'1',q:'lamp'}},res);
  assert.equal(res.code,200);assert.equal(res.data.next,'1');assert.equal(res.data.products.length,1);
  const u=new URL(called.url);assert.equal(u.searchParams.get('limit'),'2');assert.equal(u.searchParams.get('status'),'eq.active');
  assert.ok(u.searchParams.get('eligibility_until').startsWith('gt.'));
  res=response();await handler({method:'GET',query:{after:'1);drop table products'}},res);assert.equal(res.code,400);
  global.fetch=async()=>({ok:false});res=response();await handler({method:'GET',query:{}},res);assert.equal(res.code,502);
  console.log('Catalog API checks passed.');
})();
