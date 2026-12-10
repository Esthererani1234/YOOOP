(() => {
  const grid=document.getElementById('catalog'),status=document.getElementById('status'),more=document.getElementById('more');
  let next=null,busy=false,query='';
  const usd=value=>new Intl.NumberFormat('en-US',{style:'currency',currency:'USD'}).format(Number(value));
  function text(tag,value,parent){const el=document.createElement(tag);el.textContent=value;parent.append(el);return el;}
  async function load(reset=false){
    if(busy)return;busy=true;more.disabled=true;
    if(reset){grid.replaceChildren();next=null;}
    status.textContent='Loading catalog…';
    try {
      const params=new URLSearchParams({limit:'48',q:query});if(next)params.set('after',next);
      const response=await fetch('/api/products?'+params);
      if(!response.ok)throw new Error('The verified catalog is not available yet.');
      const data=await response.json();
      for(const p of data.products){
        const card=document.createElement('article');card.className='catalog-card';
        if(p.image_url){try{const u=new URL(p.image_url);if(u.protocol==='https:'){const img=document.createElement('img');img.src=u.href;img.alt=p.name;img.loading='lazy';card.append(img);}}catch{}}
        text('h2',p.name,card);
        const price=text('p','From '+usd(p.price),card);
        const select=document.createElement('select');select.setAttribute('aria-label','Available options for '+p.name);
        for(const v of p.product_variants.filter(v=>v.stock_quantity>0)){
          const option=document.createElement('option');option.value=String(v.id);option.textContent=(v.title||'Default option')+' — '+usd(v.price);
          option.dataset.price=v.price;option.dataset.stock=v.stock_quantity;select.append(option);
        }
        text('p','Verification valid until '+new Date(p.eligibility_until).toLocaleString(),card);
        select.addEventListener('change',()=>{price.textContent=usd(select.selectedOptions[0].dataset.price);});
        card.append(select);grid.append(card);
        const delay=new Date(p.eligibility_until).getTime()-Date.now();
        setTimeout(()=>{card.remove();},Math.max(0,Math.min(delay,2147483647)));
      }
      next=data.next;more.hidden=!next;status.textContent=grid.children.length?`${grid.children.length} verified products loaded.`:'No products currently meet all verification requirements.';
    } catch(error){status.textContent=error.message;more.hidden=true;}
    finally{busy=false;more.disabled=false;}
  }
  document.getElementById('catalogSearch').addEventListener('submit',event=>{event.preventDefault();if(busy)return;query=document.getElementById('search').value.trim();load(true);});
  more.addEventListener('click',()=>load());load(true);
})();
