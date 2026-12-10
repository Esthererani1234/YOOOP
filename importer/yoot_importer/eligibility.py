"""Conservative offer-level eligibility. Missing evidence never means eligible."""
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from urllib.parse import urlparse
from .ingest import product_id

def items(value):
    return value if isinstance(value,list) else ([value] if isinstance(value,dict) else [])

def amount(value):
    try:
        d=Decimal(str(value))
        return d if d.is_finite() and d>=0 else None
    except (InvalidOperation,ValueError,TypeError): return None

def stock(sku):
    values=[]
    for key in ('ipm_sku_stock','sku_available_stock'):
        v=sku.get(key)
        if v is not None:
            if isinstance(v,bool) or not re.fullmatch(r'[0-9]+',str(v)):return None
            values.append(int(v))
    return min(values) if values else None

def explicit_bool(v):
    if v is True or v=='yes':return True
    if v is False or v=='no':return False
    return None

def dollar_status(result, rule):
    # No guessed field names. A provider-confirmed field contract must be configured.
    if not rule or not rule.get('source') or not rule.get('path'):return None
    value=result
    for key in rule['path']:
        if not isinstance(value,dict) or key not in value:return None
        value=value[key]
    yes,no=rule.get('yes',True),rule.get('no',False)
    if type(value) is type(yes) and value==yes:return True
    if type(value) is type(no) and value==no:return False
    return None

def detail(response, requested, rule=None):
    wrap=response.get('aliexpress_ds_product_get_response',{})
    code=str(wrap.get('rsp_code',''))
    if code=='482' and wrap.get('rsp_msg')=='SHIP_TO_COUNTRY_PROHIBITED':
        return {'state':'unavailable','reason':'US_DESTINATION_PROHIBITED','variants':[]}
    if code in ('604','605'):return {'state':'unavailable','reason':'PRODUCT_UNAVAILABLE','variants':[]}
    r=wrap.get('result')
    if code!='200' or not isinstance(r,dict):raise ValueError('DETAIL_SCHEMA')
    base=r.get('ae_item_base_info_dto') or {}
    conv=r.get('product_id_converter_result') or {}
    main=product_id(conv.get('main_product_id'))
    returned=product_id(base.get('product_id'))
    subs=conv.get('sub_product_id',{})
    if isinstance(subs,str):
        try:subs=json.loads(subs)
        except ValueError:subs={}
    aliases={returned,main}
    if isinstance(subs,dict):aliases.update(product_id(v) for v in subs.values())
    if requested not in aliases:raise ValueError('PRODUCT_ID_MISMATCH')
    if not main:main=returned
    values=[]
    for p in items((r.get('ae_item_properties') or {}).get('ae_item_property')):
        if str(p.get('attr_name','')).strip().casefold()=='choice':
            v=p.get('attr_value')
            values.append(explicit_bool(v.strip().lower()) if isinstance(v,str) else None)
    choice=values[0] if values and values[0] is not None and all(v is values[0] for v in values) else None
    dollar=dollar_status(r,rule)
    variants=[]
    for s in items((r.get('ae_item_sku_info_dtos') or {}).get('ae_item_sku_info_d_t_o')):
        sku=product_id(s.get('sku_id'))
        price=amount(s.get('offer_sale_price',s.get('sku_price')))
        qty=stock(s)
        if sku and price is not None and price>0 and qty is not None and qty>0 and s.get('currency_code')=='USD':
            props=items((s.get('ae_sku_property_dtos') or {}).get('ae_sku_property_d_t_o'))
            title=' / '.join(str(p.get('property_value_definition_name') or p.get('sku_property_value') or '') for p in props)
            variants.append({'sku_id':sku,'cost':str(price),'stock':qty,'title':title,'properties':props})
    image_text=(r.get('ae_multimedia_info_dto') or {}).get('image_urls','')
    images=[u for u in str(image_text).split(';') if urlparse(u).scheme=='https']
    state,reason='pending','US_SHIPPING_UNVERIFIED'
    if base.get('product_status_type')!='onSelling':state,reason='quarantine','PRODUCT_STATUS_UNVERIFIED'
    elif choice is False:state,reason='excluded','NOT_CHOICE'
    elif choice is None:state,reason='quarantine','CHOICE_UNKNOWN'
    elif dollar is True:state,reason='excluded','DOLLAR_EXPRESS'
    elif not variants:state,reason='unavailable','NO_VERIFIED_STOCKED_USD_SKU'
    elif dollar is None:state,reason='quarantine','DOLLAR_EXPRESS_UNKNOWN'
    return {'canonical_id':main,'request_id':requested,'choice':choice,'dollar_express':dollar,
            'state':state,'reason':reason,'name':str(base.get('subject','')),'category':str(base.get('category_id','')),
            'images':images,'variants':variants,'evidence':{
                'returned_id':returned,'converter':conv,
                'choice_properties':[p for p in items((r.get('ae_item_properties') or {}).get('ae_item_property'))
                                     if str(p.get('attr_name','')).strip().casefold()=='choice'],
                'dollar_express_contract':rule}}

def freight(response,requested=None,sku_id=None):
    r=(response.get('aliexpress_ds_freight_query_response') or {}).get('result')
    if isinstance(r,dict) and r.get('msg')=='DELIVERY_NOT_AVAILABLE_TO_YOUR_ADDRESS':return None
    if not isinstance(r,dict) or str(r.get('code'))!='200' or r.get('success') is not True:
        raise ValueError('FREIGHT_SCHEMA')
    routes=[]
    expected={'ship_to_country':'US','shipToCountry':'US','country_code':'US'}
    if requested:expected['product_id']=requested
    if sku_id:expected.update({'sku_id':sku_id,'selectedSkuId':sku_id})
    if any(k in r and str(r[k])!=str(v) for k,v in expected.items()):raise ValueError('FREIGHT_CONTEXT_MISMATCH')
    for o in items((r.get('delivery_options') or {}).get('delivery_option_d_t_o')):
        if any(k in o and str(o[k])!=str(v) for k,v in expected.items()):continue
        if o.get('shipping_fee_currency')!='USD' or not o.get('code'):continue
        qty=o.get('available_stock')
        if qty is not None and (not str(qty).isdigit() or int(qty)<1):continue
        fee=None
        if o.get('free_shipping') is True:fee=Decimal(0)
        else:
            # In saved responses shipping_fee_cent="1.99" means $1.99, not $0.0199.
            # Use explicit formatted USD; reject unrecognized amount formats.
            fmt=str(o.get('shipping_fee_format',''))
            if re.fullmatch(r'\$[0-9]+(?:\.[0-9]{1,2})?',fmt):fee=amount(fmt[1:])
        if fee is not None:
            routes.append({'fee':str(fee),'code':o['code'],'stock':int(qty) if qty is not None else None,
                           'min_days':o.get('min_delivery_days'),'max_days':o.get('max_delivery_days')})
    return min(routes,key=lambda x:Decimal(x['fee'])) if routes else None

def selling_price(cost,shipping,policy):
    if not policy or policy.get('approved') is not True:raise ValueError('PRICING_POLICY_REQUIRED')
    markup=amount(policy.get('markup'));fee=amount(policy.get('payment_fee_rate'));fixed=amount(policy.get('fixed_cost'))
    if markup is None or fee is None or fee>=1 or fixed is None:raise ValueError('INVALID_PRICING_POLICY')
    return str(((Decimal(cost)+Decimal(shipping)+fixed)*(1+markup)/(1-fee)).quantize(Decimal('.01'),rounding=ROUND_CEILING))
