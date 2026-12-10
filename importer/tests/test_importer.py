import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from yoot_importer.api import ApiError,classify,signature,retry_after
from yoot_importer.db import connect,enqueue,claim,meta,set_meta
from yoot_importer.ingest import ingest,canonicalize,seed_jobs,parse_member
from yoot_importer.eligibility import detail,freight,selling_price
from yoot_importer.worker import Worker

PID='1005001234567890';ALIAS='3256801234567890';SKU='12000012345678901'
def response(choice='yes',dollar=False,qty=10):
    return {'aliexpress_ds_product_get_response':{'rsp_code':200,'result':{
        'ae_item_base_info_dto':{'product_id':ALIAS,'subject':'A <safe> title','product_status_type':'onSelling'},
        'product_id_converter_result':{'main_product_id':PID,'sub_product_id':json.dumps({'US':ALIAS})},
        'ae_item_properties':{'ae_item_property':[{'attr_name':'Choice','attr_value':choice}]},
        'test_program':dollar,
        'ae_item_sku_info_dtos':{'ae_item_sku_info_d_t_o':[{'sku_id':SKU,'offer_sale_price':'10.00','currency_code':'USD','ipm_sku_stock':qty}]}}}}
def quote(fee='$1.99'):
    return {'aliexpress_ds_freight_query_response':{'result':{'code':200,'success':True,
        'delivery_options':{'delivery_option_d_t_o':[{'code':'STANDARD','shipping_fee_currency':'USD',
            'shipping_fee_format':fee,'shipping_fee_cent':'1.99','available_stock':8}]}}}}
RULE={'source':'synthetic test fixture contract only','path':['test_program'],'yes':True,'no':False}
CONFIG={'publish':True,'dollar_express_rule':RULE,'pricing':{'approved':True,'markup':'0.3','payment_fee_rate':'0.03','fixed_cost':'0.30'}}
class FakeAPI:
    def __init__(self,responses):self.responses=iter(responses)
    def request(self,method,params):
        r=next(self.responses)
        if isinstance(r,Exception):raise r
        return r,0
    def record(self,*args):pass
class FakeStore:
    def __init__(self):self.sent=[];self.fail=False
    def sync(self,p):
        if self.fail:raise OSError()
        self.sent.append(p);return {'status':'applied'}

class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.sqlite';self.db=connect(self.path)
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def seed(self):
        self.db.execute('INSERT INTO products(canonical_id,request_id,updated_at) VALUES(?,?,?)',(PID,ALIAS,time.time()))
        enqueue(self.db,'detail',PID)
    def test_aliases_exact_strings_and_resume(self):
        p=Path(self.tmp.name)/'detail.json';p.write_text(json.dumps(response()))
        ingest(self.db,[p],lambda _:None);ingest(self.db,[p],lambda _:None);canonicalize(self.db);seed_jobs(self.db)
        self.assertEqual(self.db.execute('select count(*) from artifacts').fetchone()[0],1)
        self.assertEqual(self.db.execute('select count(*) from identities').fetchone()[0],2)
        self.assertEqual(self.db.execute('select canonical_id from identities where id=?',(ALIAS,)).fetchone()[0],PID)
        self.assertEqual(self.db.execute('select count(*) from jobs').fetchone()[0],1)
    def test_damaged_lines_reported_not_silently_accepted(self):
        ids,_,_,_,errors=parse_member('products.jsonl',(json.dumps({'product_id':ALIAS})+'\n{bad').encode())
        self.assertEqual(ids,{ALIAS});self.assertEqual(errors,1)
    def test_legacy_id_arrays_and_pasted_responses(self):
        self.assertEqual(parse_member('catalog-ids-confirmed-at-check-time.txt',ALIAS.encode())[0],{ALIAS})
        self.assertEqual(parse_member('pending-product-ids.json',json.dumps([ALIAS]).encode())[0],{ALIAS})
        self.assertEqual(parse_member('sample-plan.json',json.dumps({'missing':[ALIAS]}).encode())[0],{ALIAS})
        self.assertEqual(parse_member('sample-plan.json',json.dumps([{'feed':'pool','id':ALIAS}]).encode())[0],{ALIAS})
        data=('Response: '+json.dumps({'product_id':ALIAS,'access_token':'secret','expires':1796419555000})).encode()
        self.assertEqual(parse_member('Pasted text.txt',data)[0],{ALIAS})
    def test_secrets_and_fixture_ids_excluded(self):
        self.assertEqual(parse_member('credentials.json',json.dumps({'product_id':ALIAS}).encode())[0],set())
        self.assertEqual(parse_member('tests/fixture.json',json.dumps({'product_id':ALIAS}).encode())[0],set())
        self.assertEqual(parse_member('products.json',json.dumps({'sku_id':SKU}).encode())[0],set())
    def test_lease_survives_restart(self):
        self.seed();job=claim(self.db,10000000000);self.db.close();self.db=connect(self.path)
        self.assertIsNone(claim(self.db,10000000001));self.assertEqual(claim(self.db,10000000301)['id'],job['id'])
    def test_freight_prioritized_before_million_pending_details(self):
        self.seed();enqueue(self.db,'freight',PID,SKU);self.assertEqual(claim(self.db)['kind'],'freight')
    def test_choice_is_not_dollar_express_exclusion(self):
        d=detail(response(dollar=True),ALIAS)
        self.assertTrue(d['choice']);self.assertIsNone(d['dollar_express']);self.assertEqual(d['state'],'quarantine')
        self.assertEqual(detail(response(dollar=True),ALIAS,RULE)['reason'],'DOLLAR_EXPRESS')
    def test_mismatched_identity_rejected(self):
        with self.assertRaisesRegex(ValueError,'MISMATCH'):detail(response(),'9999999999999999')
    def test_conflicting_choice_and_missing_stock_not_positive(self):
        r=response();r['aliexpress_ds_product_get_response']['result']['ae_item_properties']['ae_item_property'].append({'attr_name':'Choice','attr_value':'no'})
        self.assertIsNone(detail(r,ALIAS)['choice'])
        self.assertEqual(detail(response(qty=0),ALIAS,RULE)['state'],'unavailable')
    def test_fee_units_and_context(self):
        self.assertEqual(freight(quote(),ALIAS,SKU)['fee'],'1.99')
        q=quote();q['aliexpress_ds_freight_query_response']['result']['ship_to_country']='CA'
        with self.assertRaisesRegex(ValueError,'MISMATCH'):freight(q,ALIAS,SKU)
        self.assertIsNone(freight(quote('unknown')))
    def test_money_and_policy(self):
        self.assertEqual(selling_price('10','1.99',CONFIG['pricing']),'16.48')
        with self.assertRaises(ValueError):selling_price('10','0',{'approved':False})
    def test_auth_stop_and_resume_preserve_jobs(self):
        self.seed();w=Worker(self.db,FakeAPI([ApiError('AUTH','IllegalAccessToken')]),CONFIG)
        w.step();self.assertEqual(meta(self.db,'api_blocked')['kind'],'AUTH')
        self.assertEqual(self.db.execute('select status from jobs').fetchone()[0],'pending');self.assertFalse(w.step())
    def test_retry_after_persisted(self):
        self.seed();now=time.time();w=Worker(self.db,FakeAPI([ApiError('THROTTLED','429',600)]),CONFIG)
        w.step();self.assertGreaterEqual(meta(self.db,'next_request_at'),now+599)
        self.assertEqual(retry_after('60'),60)
    def test_throttle_and_auth_shapes(self):
        with self.assertRaises(ApiError) as e:classify({'aliexpress_ds_freight_query_response':{'result':{'code':508}}})
        self.assertEqual(e.exception.kind,'THROTTLED')
        with self.assertRaises(ApiError) as e:classify({'error_response':{'code':'IllegalAccessToken'}})
        self.assertEqual(e.exception.kind,'AUTH')
    def test_signed_form_order_stable(self):
        self.assertEqual(signature({'b':'2','a':'1'},'secret'),signature({'a':'1','b':'2'},'secret'))
        self.assertNotEqual(signature({'a':'1'},'secret'),signature({'a':'2'},'secret'))
    def test_end_to_end_publish_then_stock_withdrawal(self):
        self.seed();store=FakeStore();w=Worker(self.db,FakeAPI([response(),quote(),response(qty=0)]),CONFIG,store)
        w.step();w.step();w.deliver_one(time.time())
        self.assertTrue(store.sent[-1]['active']);self.assertEqual(store.sent[-1]['variants'][0]['stock'],8)
        self.db.execute("update jobs set due_at=0 where kind='detail'");w.step();w.deliver_one(time.time())
        self.assertFalse(store.sent[-1]['active'])
    def test_explicit_us_prohibition_withdraws_immediately(self):
        prohibited={'aliexpress_ds_product_get_response':{'rsp_code':482,'rsp_msg':'SHIP_TO_COUNTRY_PROHIBITED'}}
        self.assertEqual(classify(prohibited),prohibited)
        self.seed();store=FakeStore();w=Worker(self.db,FakeAPI([response(),quote(),prohibited]),CONFIG,store)
        w.step();w.step();w.deliver_one(time.time())
        self.db.execute("update jobs set due_at=0 where kind='detail'");w.step();w.deliver_one(time.time())
        self.assertFalse(store.sent[-1]['active'])
    def test_expired_unsent_active_replaced_by_withdrawal(self):
        self.seed();store=FakeStore();w=Worker(self.db,FakeAPI([response(),quote()]),CONFIG,store)
        w.step();w.step();self.assertEqual(self.db.execute('select count(*) from outbox').fetchone()[0],1)
        w.expire(time.time()+w.ttl+1)
        payload=json.loads(self.db.execute('select payload from outbox').fetchone()[0]);self.assertFalse(payload['active'])
    def test_no_unknown_dollar_published_or_unneeded_shipping_calls(self):
        self.seed();config={**CONFIG,'dollar_express_rule':None};w=Worker(self.db,FakeAPI([response()]),config,FakeStore());w.step()
        self.assertEqual(self.db.execute('select count(*) from outbox').fetchone()[0],0)
        self.assertEqual(self.db.execute("select count(*) from jobs where kind='freight'").fetchone()[0],0)
    def test_store_failures_keep_outbox(self):
        self.seed();store=FakeStore();store.fail=True;w=Worker(self.db,FakeAPI([response(),quote()]),CONFIG,store)
        w.step();w.step();w.deliver_one(time.time())
        self.assertEqual(self.db.execute('select attempts from outbox').fetchone()[0],1)

if __name__=='__main__':unittest.main()
