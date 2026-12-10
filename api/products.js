// Public, bounded catalog reads. No service-role key is used in the browser or here.
module.exports = async function handler(req, res) {
  res.setHeader('Cache-Control', 'no-store');
  if (req.method !== 'GET') return res.status(405).json({error: 'Method not allowed'});
  const {SUPABASE_URL, SUPABASE_ANON_KEY} = process.env;
  if (!SUPABASE_URL || !SUPABASE_ANON_KEY) return res.status(503).json({error: 'Catalog is not configured'});
  const limit = Math.min(100, Math.max(1, Number.parseInt(req.query.limit, 10) || 48));
  const after = String(req.query.after || '0');
  const id = req.query.id ? String(req.query.id) : null;
  if (!/^\d{1,19}$/.test(after) || (id && !/^\d{1,19}$/.test(id))) return res.status(400).json({error: 'Invalid cursor'});
  const params = new URLSearchParams({
    select: 'id,name,slug,category,price,currency,image_url,stock_quantity,eligibility_until,product_variants(id,title,price,stock_quantity,options)',
    supplier_source: 'eq.aliexpress', status: 'eq.active', eligibility_until: `gt.${new Date().toISOString()}`,
    id: id ? `eq.${id}` : `gt.${after}`, order: 'id.asc', limit: String(limit+1)
  });
  const q = String(req.query.q || '').trim().slice(0,120);
  if (q) params.set('name', `ilike.*${q.replace(/[%_*]/g, '')}*`);
  try {
    const result = await fetch(`${SUPABASE_URL.replace(/\/$/,'')}/rest/v1/products?${params}`, {
      headers: {apikey: SUPABASE_ANON_KEY, Authorization: `Bearer ${SUPABASE_ANON_KEY}`}, signal: AbortSignal.timeout(10000)
    });
    if (!result.ok) return res.status(502).json({error: 'Catalog temporarily unavailable'});
    const rows = await result.json();
    if (!Array.isArray(rows)) throw new Error('Invalid catalog response');
    // Postgres identity IDs are local store IDs; supplier IDs remain text end-to-end.
    if (rows.some(p=>!Number.isSafeInteger(p.id))) throw new Error('Unsafe store identity');
    const products = rows.slice(0,limit).map(p=>({...p,id:String(p.id)}));
    return res.status(200).json({products,next:rows.length>limit?products.at(-1).id:null});
  } catch (_) { return res.status(502).json({error: 'Catalog temporarily unavailable'}); }
};
