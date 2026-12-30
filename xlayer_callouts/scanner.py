#!/usr/bin/env python3
"""X Layer (chain 196) callout candidate scanner. NO trades, NO posting.
GeckoTerminal pools + GoPlus token_security. Fail-closed rug veto.
Braham manually buys ~$1 + posts callout in Pump.fun app (terms ban bot callouts)."""
import json, sys, time, urllib.request
from datetime import datetime, timezone

EXCLUDE = {"USDC","USDT","USD₮0","USDG","WOKB","OKB","WETH","xETH","xBTC","xSOL","PAXGy","DAI"}
def get(url):
    req = urllib.request.Request(url, headers={"Accept":"application/json","User-Agent":"memecoin-desk/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)
def f(x):
    try: return float(x)
    except: return 0.0

def pools(kind, pages=3):
    out=[]
    for pg in range(1,pages+1):
        try: d=get(f"https://api.geckoterminal.com/api/v2/networks/x-layer/{kind}?page={pg}&include=base_token,quote_token")
        except Exception as e: print(f"warn {kind} p{pg}: {e}",file=sys.stderr); continue
        inc={i['id']:i['attributes'] for i in d.get('included',[])}
        for p in d.get('data',[]):
            a=p['attributes']; bt=inc.get(p['relationships']['base_token']['data']['id'],{})
            addr=p['relationships']['base_token']['data']['id'].split('_',1)[-1]
            out.append(dict(symbol=bt.get('symbol'),name=bt.get('name'),address=addr,pool=a['address'],
                price=f(a.get('base_token_price_usd')),liq=f(a.get('reserve_in_usd')),
                vol24=f(a['volume_usd'].get('h24')),vol1=f(a['volume_usd'].get('h1')),
                mcap=f(a.get('market_cap_usd')) or f(a.get('fdv_usd')),
                ch1=f(a['price_change_percentage'].get('h1')),ch6=f(a['price_change_percentage'].get('h6')),
                ch24=f(a['price_change_percentage'].get('h24')),
                buys=a['transactions']['h1']['buys'],sells=a['transactions']['h1']['sells'],
                buyers=a['transactions']['h1'].get('buyers',0),created=a.get('pool_created_at')))
        time.sleep(0.5)
    return out

def goplus(addr):
    try:
        d=get(f"https://api.gopluslabs.io/api/v1/token_security/196?contract_addresses={addr}")
        return (d.get('result') or {}).get(addr.lower()) or {}
    except Exception as e:
        return {"_error":str(e)}

def rug(c):
    """Return (verdict, reasons, score). Fail-closed."""
    reasons=[]; score=100
    if c['liq']<20000: reasons.append(f"liquidity ${c['liq']:,.0f} < $20k")
    if not (50000<=c['mcap']<=10000000): reasons.append(f"mcap ${c['mcap']:,.0f} outside $50k-$10M")
    if c['ch1']>300: reasons.append(f"parabolic +{c['ch1']:.0f}%/1h")
    if c['vol24']>0 and c['liq']>0 and c['vol24']/c['liq']>30: reasons.append("wash volume/liq >30x")
    g=goplus(c['address']); c['goplus']=g
    if not g or g.get('_error'): reasons.append("GoPlus unavailable (fail-closed)"); return "DEAD",reasons,0
    def is1(k): return str(g.get(k,"0"))=="1"
    for k,label in [("is_honeypot","honeypot"),("cannot_sell_all","cannot_sell_all"),
        ("hidden_owner","hidden_owner"),("can_take_back_ownership","can_take_back_ownership"),
        ("owner_change_balance","owner_change_balance"),("transfer_pausable","transfer_pausable"),
        ("is_blacklisted","blacklist"),("selfdestruct","selfdestruct")]:
        if is1(k): reasons.append(label)
    for k in ("buy_tax","sell_tax"):
        if f(g.get(k))>0.10: reasons.append(f"{k} {f(g.get(k))*100:.0f}% >10%")
    if is1("is_mintable") and str(g.get("owner_address","")).lower() not in ("","0x0000000000000000000000000000000000000000"):
        reasons.append("mintable with active owner")
    if is1("is_proxy"): reasons.append("proxy/upgradeable")
    holders=int(f(g.get("holder_count"))); c['holders']=holders
    if holders and holders<100: reasons.append(f"holders {holders} <100")
    # concentration excl pool/burn-ish (GoPlus flags)
    hs=[h for h in g.get("holders",[]) if not h.get("is_locked") and "burn" not in str(h.get("tag","")).lower()]
    if hs:
        top=max(f(h.get("percent")) for h in hs); c['top_holder_pct']=top*100
        if top>0.10: reasons.append(f"top holder {top*100:.1f}% >10%")
    c['lp_holders']=g.get("lp_holders",[])
    c['owner']=g.get("owner_address"); c['creator']=g.get("creator_address")
    if reasons: score=max(0,100-25*len(reasons))
    return ("DEAD" if reasons else "CLEAN"), reasons, score

def rank(c):
    s=0
    s+=min(c['liq']/2000,40)                      # liquidity depth
    s+=15 if 100000<=c['mcap']<=5000000 else 0    # preferred band
    s+=10 if 0<c['ch1']<80 else (5 if -10<c['ch1']<=0 else 0)
    s+=10 if c['sells'] and c['buys']/max(c['sells'],1)>1.2 else 0
    s+=min(c['vol1']/5000,15)
    s+=min(c.get('holders',0)/100,10)
    return round(s,1)

if __name__=="__main__":
    seen={}
    for kind in ("trending_pools","new_pools"):
        for c in pools(kind):
            if c['symbol'] in EXCLUDE or not c['symbol']: continue
            if c['address'] not in seen or c['liq']>seen[c['address']]['liq']: seen[c['address']]=c
    cands=sorted(seen.values(),key=lambda c:-c['vol24'])[:25]
    print(f"scanned {len(seen)} unique non-stable tokens, rug-checking top {len(cands)} by volume")
    results=[]
    for c in cands:
        v,reasons,score=rug(c); c['verdict']=v; c['reasons']=reasons; c['rug_score']=score; c['rank']=rank(c)
        print(f"{c['symbol']:12} liq=${c['liq']:>9,.0f} mcap=${c['mcap']:>10,.0f} vol24=${c['vol24']:>9,.0f} 1h={c['ch1']:+.1f}% holders={c.get('holders','?')} {v} rank={c['rank']} {'; '.join(reasons)}")
        results.append(c); time.sleep(0.4)
    clean=sorted([c for c in results if c['verdict']=="CLEAN"],key=lambda c:-c['rank'])[:2]
    out=dict(scanned_at=datetime.now(timezone.utc).isoformat(),profile="@MaxDramaticPig",
             candidates=clean,all_checked=[{k:v for k,v in c.items() if k!='goplus'} for c in results])
    path=sys.argv[1] if len(sys.argv)>1 else "/tmp/xlayer-scan.json"
    json.dump(out,open(path,"w"),indent=1,ensure_ascii=False,default=str)
    print(f"\nCLEAN candidates: {len(clean)} -> {path}")
    for c in clean: print(json.dumps({k:c[k] for k in ('symbol','address','price','mcap','liq','vol24','ch1','holders','rank')},ensure_ascii=False))
