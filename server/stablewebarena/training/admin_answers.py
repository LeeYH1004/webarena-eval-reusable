"""Strict answer formats promoted unchanged from the browser-verified V16 adapter."""
import json,re,hashlib,unicodedata
from pathlib import Path
from decimal import Decimal

def pairs(items):
 d={}
 for k,v in items:
  if k in d:raise ValueError('Duplicate JSON key')
  d[k]=v
 return d

def norm(v):
 if isinstance(v,str):return unicodedata.normalize('NFC',v.strip())
 if isinstance(v,list):return [norm(x) for x in v]
 if isinstance(v,dict):return {k:norm(x) for k,x in v.items()}
 return v

def score_answer(answer,rule):
 """Malformed policy output scores zero; malformed evaluator contract raises."""
 mode=rule['format'];gold=norm(rule['expected'])
 if mode not in ['json_object','json_set','json_rows','price_rows','month_counts','integer','money','text','ranked_set']:raise ValueError('Unknown answer format')
 try:
  if mode=='text':return float(unicodedata.normalize('NFC',answer.strip())==gold)
  if mode=='integer':return float(bool(re.fullmatch(r'0|[1-9][0-9]*',answer.strip())) and int(answer.strip())==int(gold))
  if mode=='money':return float(bool(re.fullmatch(r'(?:0|[1-9][0-9]*)\.[0-9]{2}',answer.strip())) and Decimal(answer.strip())==Decimal(gold))
  if mode=='month_counts':
   actual={}
   for line in answer.strip().splitlines():
    m=re.fullmatch(r'\s*(0[1-9]|1[0-2])\s*:\s*(0|[1-9][0-9]*)\s*',line)
    if not m or m[1] in actual:return 0.0
    actual[m[1]]=int(m[2])
   return float(actual==gold)
  actual=norm(json.loads(answer,object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError('Nonfinite'))))
  if mode=='ranked_set':
   if not isinstance(actual,list) or not all(isinstance(x,str) for x in actual) or len(actual)!=gold['size'] or len(set(actual))!=len(actual):return 0.0
   return float(set(gold['required']).issubset(actual) and set(actual).issubset(gold['allowed']))
  if mode=='json_object':return float(isinstance(actual,dict) and set(actual)==set(gold) and all(type(actual[k]) is type(gold[k]) and actual[k]==gold[k] for k in gold))
  if not isinstance(actual,list):return 0.0
  if not gold:return float(actual==[])
  if mode=='json_set':
   if not all(isinstance(x,str) for x in actual):return 0.0
  else:
   if not all(isinstance(x,dict) and set(x)==set(gold[0]) and all(isinstance(v,str) for v in x.values()) for x in actual):return 0.0
  dump=lambda x:json.dumps(x,sort_keys=True,ensure_ascii=False)
  aa=[dump(x) for x in actual];gg=[dump(x) for x in gold]
  if len(set(aa))!=len(aa) or sorted(aa)!=sorted(gg):return 0.0
  if mode=='price_rows':
   if not all(re.fullmatch(r'(?:0|[1-9][0-9]*)\.[0-9]{2}',x['price']) for x in actual):return 0.0
   prices=[Decimal(x['price']) for x in actual]
   if prices!=sorted(prices):return 0.0
  return 1.0
 except (ValueError,TypeError,KeyError,json.JSONDecodeError):return 0.0

