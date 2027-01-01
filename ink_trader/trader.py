#!/usr/bin/env python3
"""Ink chain (57073) memecoin trader — PAPER mode default, LIVE only with funded wallet + explicit --live.

Rules (Braham): low-cap $5k-$30k Hookit coins, rug veto fail-closed, $1/trade, max 5 open,
STAGNATION ROTATION (Braham 2027-01-01): token not moving = dispose, buy again. Age >6h with
peak <1.2x and current <1.0x (or dead volume/momentum) sells and frees the slot same cycle;
early-dead (age >2h, peak <1.1x, current <0.85x) rotates faster. Winners/ladder positions never rotated.
Exit Option A / classic (original): sell half at 3x, cut -50%, trailing -35% from peak after 1.5x.
Exit Option B / moon ladder (DEFAULT — Braham picked B 2026-12-31): sell 25% at 3x, 25% at 10x, remaining 50% rides
trailing -35% from peak, cut -50%. Selectable per run (--exit-option) and stored per position;
existing positions keep their option unless --apply-exit-option-to-open is also passed.
Paper: simulated fills at real HookitRouterV3 quotes (hook fees+slippage included), paper P/L tracked.
Live: real swaps via HookitRouterV3 0x163e77A0Ac77dC88c918527038feac6E8AEB80E8 (ETH in/out, ERC20 approve exact for sells).
Key: env INK_PRIVATE_KEY or file ~/.config/memecoin-desk/ink-key.txt (0600, outside repo). Never logged.
Buy/sell simulation (router quoteExactIn both ways) required before every buy, paper and live.
"""
import argparse, fcntl, http.client, json, os, re, sys, time, urllib.error, urllib.request
from datetime import datetime, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ink_trader.eth import RPC, encode_call, selector, privkey_to_address, sign_eip1559

CHAIN=57073; RPC_URL=os.environ.get("INK_RPC","https://rpc-gel.inkonchain.com")
ROUTER="0x163e77A0Ac77dC88c918527038feac6E8AEB80E8"
ZERO="0x"+"0"*40
FACTORIES={"0x8098ed381d8145682618eb2de779db0d06d4050a","0xa770fdc230ac498563279d00d0519ece7b04f109",
 "0xd05462d4824a7dc6c7a31f13d6babe84687461ce","0xbab638339a6793f8f7183bd70f7ab02ce825c01a",
 "0x30889b9cfd9adcd d1af95eba34efce855ed55a97".replace(" ","")}
HOOKS={"0xcc3481b6dbae518fb710447f8b0c6e67302f3fff","0x86e981ace694567eddf6ea362fc826f0752dffff",
 "0xe6486ee5c2004d070443b29b5cf4672133523fff","0x3a1a3782808868ff2228b7a0248be416e19fbfff",
 "0x8c7bcd647cc0a0f c98bee8574d602be5bc9b7fff".replace(" ","")}
STATE=os.path.join(os.path.dirname(os.path.abspath(__file__)),"state.json")
CFG=dict(trade_usd=1.0,max_open=5,mcap_min=5000,mcap_max=30000,vol24_min=1000,trades24_min=15,
         age_h_min=1.0,age_h_max=72,top_holder_max_pct=10.0,roundtrip_loss_max_pct=15.0,
         stag_age_h=6.0,stag_peak_max=1.2,stag_mult_max=1.0,
         early_dead_age_h=2.0,early_dead_peak_max=1.1,early_dead_mult_max=0.85,
         rebuy_cooldown_h=24,
         half_at=3.0,cut_at=0.5,trail_arm=1.5,trail_drop=0.35,slippage_bps=500,gas_reserve_usd=0.50,
         exit_option=os.environ.get("INK_EXIT_OPTION","B"))  # B=moon ladder default (Braham 2026-12-31), A=classic selectable
EXIT_OPTIONS={
 "A":dict(name="classic",half_at=3.0,half_frac=0.5,cut_at=0.5,trail_arm=1.5,trail_drop=0.35),
 "B":dict(name="moon",ladder=[(3.0,0.25),(10.0,0.25)],moonbag_frac=0.5,cut_at=0.5,trail_drop=0.35),
}
def normalize_exit_option(v):
    v=str(v or "A").strip().upper()
    if v in ("A","CLASSIC"): return "A"
    if v in ("B","MOON","MOON_LADDER","LADDER"): return "B"
    raise ValueError(f"unknown exit option {v!r} (use A/classic or B/moon)")
def migrate_position(pos):
    """Add exit-option/ladder fields in place; legacy positions default to Option A. History untouched."""
    pos["exit_option"]=normalize_exit_option(pos.get("exit_option","A"))
    if "orig_tokens" not in pos:
        # legacy half_sold means half the original already sold under Option A
        pos["orig_tokens"]=int(pos["tokens"]*2) if pos.get("half_sold") else int(pos["tokens"])
    if "orig_cost_usd" not in pos:
        pos["orig_cost_usd"]=pos["cost_usd"]*2 if pos.get("half_sold") else pos["cost_usd"]
    if "ladder_stage" not in pos:
        pos["ladder_stage"]=1 if (pos["exit_option"]=="B" and pos.get("half_sold")) else 0
    pos.setdefault("half_sold",False)
    return pos
def decide_exit(pos,mult):
    """Pure exit decision. Returns dict(action,tokens,frac,new_stage) or None. frac = of remaining tokens.
    Option A preserves original priority exactly: half-at-3x, then -50% cut, then trailing.
    Option B: 25% of ORIGINAL at 3x, another 25% of original at 10x (combined 50% if it gaps
    straight past 10x), -50% cut anytime, trailing -35% only on the 50% moonbag after stage 2."""
    migrate_position(pos); opt=EXIT_OPTIONS[pos["exit_option"]]; tokens=int(pos["tokens"])
    if pos["exit_option"]=="A":
        if mult>=opt["half_at"] and not pos.get("half_sold"):
            t=int(tokens*opt["half_frac"]); return dict(action="TAKE_HALF",tokens=t,frac=t/tokens,new_stage=pos["ladder_stage"])
        if mult<=opt["cut_at"]:
            return dict(action="CUT",tokens=tokens,frac=1.0,new_stage=pos["ladder_stage"])
        if pos.get("peak_mult",mult)>=opt["trail_arm"] and mult<=pos["peak_mult"]*(1-opt["trail_drop"]):
            return dict(action="TRAIL_EXIT",tokens=tokens,frac=1.0,new_stage=pos["ladder_stage"])
        return None
    stage=int(pos.get("ladder_stage",0)); ladder=opt["ladder"]
    if stage<len(ladder) and mult>=ladder[stage][0]:
        target=stage
        while target<len(ladder) and mult>=ladder[target][0]: target+=1
        sell_orig_frac=sum(f for _,f in ladder[stage:target])
        t=min(tokens,int(pos["orig_tokens"]*sell_orig_frac))
        names={1:"LADDER_3X",2:"LADDER_10X"}
        action="LADDER_3X_10X" if target-stage>1 else names[target]
        return dict(action=action,tokens=t,frac=t/tokens,new_stage=target)
    if mult<=opt["cut_at"]:
        return dict(action="CUT",tokens=tokens,frac=1.0,new_stage=stage)
    if stage>=len(ladder) and mult<=pos.get("peak_mult",mult)*(1-opt["trail_drop"]):
        return dict(action="TRAIL_EXIT",tokens=tokens,frac=1.0,new_stage=stage)
    return None
def position_age_h(pos,now_ts=None):
    try:
        entry=datetime.fromisoformat(pos["entry_ts"]).timestamp()
    except Exception:
        return None
    return ((now_ts or time.time())-entry)/3600
def decide_stagnation(pos,mult,now_ts=None,coin=None):
    """Braham 2027-01-01: not moving = dispose, buy again. Returns reason str or None.
    Never rotates a position that took a ladder stage or peaked >=1.2x (it moved)."""
    if int(pos.get("ladder_stage",0))>0 or pos.get("half_sold"): return None
    peak=pos.get("peak_mult",mult); age=position_age_h(pos,now_ts)
    if age is None: return None
    if age>CFG["early_dead_age_h"] and peak<CFG["early_dead_peak_max"] and mult<CFG["early_dead_mult_max"]:
        return f"early-dead: age {age:.1f}h peak {peak:.2f}x now {mult:.2f}x"
    if age>CFG["stag_age_h"] and peak<CFG["stag_peak_max"] and mult<CFG["stag_mult_max"]:
        return f"stagnant: age {age:.1f}h peak {peak:.2f}x now {mult:.2f}x"
    if age>CFG["stag_age_h"] and peak<CFG["stag_peak_max"] and coin:
        if coin.get("volume24h",0)<CFG["vol24_min"] or coin.get("trades24h",0)<CFG["trades24_min"]:
            return (f"dead flow: age {age:.1f}h peak {peak:.2f}x now {mult:.2f}x "
                    f"vol24 ${coin.get('volume24h',0):,.0f} trades24 {coin.get('trades24h',0)}")
        if coin.get("change24h",0)<-30:
            return f"bleeding: age {age:.1f}h peak {peak:.2f}x now {mult:.2f}x 24h {coin['change24h']:.0f}%"
    return None
def thesis(cand):
    """One-line why-this-can-run, from verified scan fields only."""
    bits=[f"age {cand.get('age_h','?')}h",f"mcap ${cand['mcap']:,}",f"vol24 ${cand['vol24']:,}",
          f"24h {cand['change24h']:+.1f}%"]
    if cand.get("change1h") is not None: bits.append(f"1h {cand['change1h']:+.1f}%")
    if cand.get("holders_indexed"): bits.append(f"{cand['holders_indexed']} holders")
    if cand.get("buy_pct24") is not None: bits.append(f"buy% {cand['buy_pct24']:.0f}")
    bits.append(f"top holder {cand.get('top_holder_pct','?')}%")
    bits.append(f"lore {cand.get('lore_score',0)}{cand.get('lore_tags',[])}")
    bits.append(f"rt_loss {(cand.get('sim') or {}).get('roundtrip_loss_pct','?')}%")
    bits.append(f"rank {cand['rank']}")
    why=[]
    if (cand.get("age_h") or 99)<=24: why.append("early, move not done yet")
    if cand["mcap"]<=15000: why.append("low mcap, 3-10x needs little inflow")
    if cand["vol24"]>=cand["mcap"]*0.5: why.append("volume large vs mcap, real flow")
    if (cand.get("buy_pct24") or 0)>55: why.append("buyers winning")
    if (cand.get("holders_indexed") or 0)>=100: why.append("holder base real")
    return "; ".join(bits)+(" | why: "+", ".join(why) if why else "")
rpc=RPC(RPC_URL)
def now(): return datetime.now(timezone.utc).isoformat()
try:
    import requests as _requests
except ImportError:  # pragma: no cover
    _requests=None
def _fetch_json(url,timeout):
    """One GET attempt. Prefer requests/urllib3: urllib through the egress proxy
    consistently truncates Hookit's ~456KB chunked pages (IncompleteRead at
    60-220KB, verified 2026-12-31) while requests/curl fetch them whole.
    Raises urllib.error.HTTPError for HTTP status so get() can classify."""
    headers={"Accept":"application/json","User-Agent":"memecoin-desk/1.0"}
    if _requests is not None:
        r=_requests.get(url,headers=headers,timeout=timeout)
        if r.status_code>=400:
            raise urllib.error.HTTPError(url,r.status_code,r.reason,hdrs=None,fp=None)
        return json.loads(r.content)
    req=urllib.request.Request(url,headers={**headers,"Accept-Encoding":"identity","Connection":"close"})
    with urllib.request.urlopen(req,timeout=timeout) as r:
        return json.loads(r.read())
def get(url,retries=4,timeout=30):
    """GET JSON with retry/backoff on transient network/truncation errors
    (IncompleteRead, URLError, requests ConnectionError/ChunkedEncodingError,
    truncated JSON) and 429/5xx; fail fast on other 4xx. A truncated Hookit
    page used to kill the whole 5-min paper cycle with no position check."""
    retryable=(http.client.IncompleteRead,http.client.HTTPException,urllib.error.URLError,
               TimeoutError,ConnectionError,json.JSONDecodeError)
    if _requests is not None:
        retryable=retryable+(_requests.exceptions.RequestException,)
    last=None
    for attempt in range(retries+1):
        try:
            return _fetch_json(url,timeout)
        except urllib.error.HTTPError as e:
            last=e
            if e.code!=429 and e.code<500: raise
        except retryable as e:
            last=e
        if attempt<retries:
            delay=min(2**attempt,8)
            print(f"get retry {attempt+1}/{retries} in {delay}s: {type(last).__name__}: {last} [{url}]",flush=True)
            time.sleep(delay)
    raise last

# ---------- market data ----------
def hookit_coins(pages=10):
    coins=[]; eth_usd=None
    for pg in range(1,pages+1):
        d=get(f"https://www.hookit.fun/api/launches/light?page={pg}")
        eth_usd=d.get("ethUsd") or eth_usd; coins+=d.get("pools",[])
        if pg>=d.get("pages",1): break
    return coins,eth_usd
def indexer(addr):
    try: return get(f"https://www.hookit.fun/api/indexer/v1/tokens/{addr}")
    except Exception: return {}
def holders(addr):
    try: return get(f"https://www.hookit.fun/api/indexer/v1/tokens/{addr}/holders").get("holders",[])
    except Exception: return []
def gecko_pool(pool_id):
    try:
        d=get(f"https://api.geckoterminal.com/api/v2/networks/ink/pools/{pool_id}")
        a=d["data"]["attributes"]
        return dict(liq=float(a.get("reserve_in_usd") or 0),ch1=float(a["price_change_percentage"].get("h1") or 0),
                    buys1=a["transactions"]["h1"]["buys"],sells1=a["transactions"]["h1"]["sells"])
    except Exception: return {}

# ---------- router quotes / simulation ----------
def quote(currency_in,currency_out,amount_in,coin,hint=ZERO):
    """eth_call simulation through hook; all fees included. Raises on revert (gated/dead/no depth)."""
    data=encode_call("quoteExactIn(address,address,uint256,(address,uint256,uint8,uint160)[],address,uint256)",
        [("address",currency_in),("address",currency_out),("uint",int(amount_in)),
         ("hops",[(coin["factory"],int(coin["launchId"]),0,0)]),("address",hint),("uint",int(time.time())+300)])
    return int(rpc.eth_call(ROUTER,data),16)
def simulate_roundtrip(coin,eth_usd,usd=1.0):
    wei=int(usd/eth_usd*1e18)
    tokens=quote(ZERO,coin["contractAddress"],wei,coin)
    if tokens<=0: raise RuntimeError("buy quote zero")
    back=quote(coin["contractAddress"],ZERO,tokens,coin)
    return dict(wei_in=wei,tokens_out=tokens,wei_back=back,
                roundtrip_loss_pct=round((1-back/wei)*100,2))

# ---------- rug module (fail-closed) ----------
DANGER_SELECTORS={  # function signatures that must not exist on a fixed-supply Hookit coin
 "mint(address,uint256)":"mintable","pause()":"pausable","setTax(uint256)":"settable tax",
 "setFees(uint256,uint256)":"settable fees","blacklist(address)":"blacklist",
 "setBlacklist(address,bool)":"blacklist","excludeFromFee(address,bool)":"fee exclusion control"}
def rug_check(coin,eth_usd):
    reasons=[]; info={}
    if coin.get("quoteAsset")!="ETH": reasons.append(f"quote {coin.get('quoteAsset')} != ETH")
    if coin.get("factory","").lower() not in FACTORIES: reasons.append("factory not in Hookit v3 allowlist (LP lock unverified)")
    if coin.get("hooksAddress","").lower() not in HOOKS: reasons.append("hook not in Hookit v3 allowlist")
    age_h=(time.time()-coin.get("launchedAt",0))/3600; info["age_h"]=round(age_h,1)
    if age_h<CFG["age_h_min"]: reasons.append(f"age {age_h:.1f}h < {CFG['age_h_min']}h (sniper window)")
    if age_h>CFG["age_h_max"]: reasons.append(f"age {age_h/24:.0f}d stale")
    if not (CFG["mcap_min"]<=coin.get("marketCap",0)<=CFG["mcap_max"]): reasons.append(f"mcap ${coin.get('marketCap',0):,.0f} outside $5k-$30k")
    if coin.get("volume24h",0)<CFG["vol24_min"]: reasons.append(f"vol24 ${coin.get('volume24h',0):,.0f} dead")
    if coin.get("trades24h",0)<CFG["trades24_min"]: reasons.append(f"trades24 {coin.get('trades24h',0)} dead")
    if coin.get("change24h",0)>150: reasons.append(f"already +{coin['change24h']:.0f}%/24h (buying top)")
    if coin.get("change24h",0)<-50: reasons.append(f"dumping {coin['change24h']:.0f}%/24h")
    idx=indexer(coin["contractAddress"]); info["holders_indexed"]=idx.get("holdersIndexed")
    info["lore_score"],info["lore_tags"]=lore_score(coin,idx)
    info["description"]=(coin.get("description") or "")[:200]
    if (idx.get("holdersIndexed") or 0)<30: reasons.append(f"holders {(idx.get('holdersIndexed') or 0)} <30")
    if idx:
        if idx.get("change1h",0)>80: reasons.append(f"parabolic +{idx['change1h']:.0f}%/1h")
        if idx.get("change1h",0)<-15: reasons.append(f"dumping {idx['change1h']:.0f}%/1h")
        info["change1h"]=idx.get("change1h"); info["buy_pct24"]=idx.get("buyPct24h")
        if idx.get("buyPct24h") is not None and idx["buyPct24h"]<45:
            reasons.append(f"sellers winning buy% {idx['buyPct24h']:.0f} <45")
    hs=holders(coin["contractAddress"])
    if hs:
        top=max(h.get("pct",0) for h in hs); info["top_holder_pct"]=top
        if top>CFG["top_holder_max_pct"]: reasons.append(f"top holder {top:.1f}% >10%")
    else: reasons.append("holder data unavailable (fail-closed)")
    # bytecode danger scan + supply check via RPC
    try:
        code=rpc.call("eth_getCode",[coin["contractAddress"],"latest"])
        if code in ("0x","0x0"): reasons.append("no contract code")
        else:
            for sig,label in DANGER_SELECTORS.items():
                if selector(sig).hex() in code: reasons.append(f"danger function: {label}")
        supply=int(rpc.eth_call(coin["contractAddress"],"0x"+selector("totalSupply()").hex()),16)
        info["supply"]=supply
        if supply>1_100_000_000*10**18: reasons.append("supply >1.1B (not fixed 1B Hookit)")
    except Exception as e: reasons.append(f"RPC check failed (fail-closed): {e}")
    # buy+sell simulation — strongest honeypot/tax proof
    try:
        sim=simulate_roundtrip(coin,eth_usd,CFG["trade_usd"]); info["sim"]=sim
        if sim["roundtrip_loss_pct"]>CFG["roundtrip_loss_max_pct"]:
            reasons.append(f"roundtrip loss {sim['roundtrip_loss_pct']}% >{CFG['roundtrip_loss_max_pct']}% (tax/slippage/honeypot risk)")
    except Exception as e: reasons.append(f"buy/sell simulation reverted (fail-closed): {str(e)[:120]}")
    return ("CLEAN" if not reasons else "DEAD"),reasons,info

def lore_score(coin,idx):
    """Lore/social presence from Hookit metadata (0-20). Presence only, never overrides rug veto."""
    desc=(coin.get("description") or "").strip(); low=desc.lower(); s=0; tags=[]
    if coin.get("image"): s+=3; tags.append("image")
    if len(desc)>=20: s+=4; tags.append("desc")
    elif desc: s+=2; tags.append("desc-short")
    if re.search(r"(x\.com|twitter\.com|@\w{3,})",low): s+=5; tags.append("x")
    if "t.me/" in low or "telegram" in low: s+=4; tags.append("telegram")
    if re.search(r"https?://(?!x\.com|twitter\.com|t\.me)",low): s+=4; tags.append("website")
    if idx.get("metadataURI"): s+=2; tags.append("metadata")
    if idx.get("devBuyCompleted"): s+=2; tags.append("dev-buy")
    return min(s,20),tags
def early_score(age_h):
    """Prefer early-but-not-sniper-window: 1-6h best, decays to 0 by 7d."""
    if age_h is None: return 0
    if 1<=age_h<=6: return 15
    if age_h<=24: return 12
    if age_h<=72: return 8
    if age_h<=168: return 4
    return 0
def rank(coin,info):
    s=0; s+=min(coin.get("volume24h",0)/1000,20); s+=min(coin.get("trades24h",0)/20,15)
    s+=18 if coin.get("marketCap",0)<=15000 else (12 if coin.get("marketCap",0)<=30000 else 0)
    bp=info.get("buy_pct24") or 50; s+=10 if bp>55 else (4 if bp>45 else 0)
    s+=early_score(info.get("age_h")); s+=info.get("lore_score",0)
    holders=info.get("holders_indexed") or 0
    s+=10 if holders>=200 else (6 if holders>=100 else (3 if holders>=50 else 0))
    ch1=info.get("change1h") or 0
    s+=6 if 5<=ch1<=80 else (2 if 0<ch1<5 else 0)  # momentum, not parabolic (vetoed >150)
    s-=min((info.get("sim") or {}).get("roundtrip_loss_pct",25),25)/2
    return round(s,1)

def scan(check=30):
    coins,eth_usd=hookit_coins()
    eth=[c for c in coins if c.get("quoteAsset")=="ETH"]
    low=[c for c in eth if CFG["mcap_min"]<=c.get("marketCap",0)<=CFG["mcap_max"]
         and c.get("volume24h",0)>=CFG["vol24_min"] and c.get("trades24h",0)>=CFG["trades24_min"]]
    def pre(c):
        age_h=(time.time()-c.get("launchedAt",0))/3600
        mom=max(min(c.get("change24h",0),100),-50)/5
        return -(min(c.get("volume24h",0),50000)/1000+early_score(age_h)*6
                 +min(c.get("trades24h",0),500)/10+mom
                 +(15 if c.get("marketCap",0)<=15000 else 8))
    low=sorted(low,key=pre)[:check]
    results=[]
    for c in low:
        v,reasons,info=rug_check(c,eth_usd)
        r=dict(symbol=c["ticker"],name=c["name"],address=c["contractAddress"],factory=c["factory"],
               launchId=c["launchId"],poolId=c.get("poolId"),mcap=round(c["marketCap"]),liq=round(c.get("liquidity",0)),
               vol24=round(c["volume24h"]),change24h=round(c.get("change24h",0),1),trades24=c["trades24h"],
               verdict=v,reasons=reasons,rank=rank(c,info),**{k:info[k] for k in info if k!="sim"},
               sim=info.get("sim"))
        results.append(r); print(f"{r['symbol']:12} mcap=${r['mcap']:>7,} vol24=${r['vol24']:>7,} 24h={r['change24h']:+.1f}% "
              f"age={r.get('age_h','?')}h lore={r.get('lore_score',0)}{r.get('lore_tags',[])} top={r.get('top_holder_pct','?')}% rt_loss={(r['sim'] or {}).get('roundtrip_loss_pct','?')}% {v} rank={r['rank']} {'; '.join(reasons)}")
        time.sleep(0.3)
    clean=sorted([r for r in results if r["verdict"]=="CLEAN"],key=lambda r:-r["rank"])
    print(f"\nETH=${eth_usd:,.2f} scanned {len(coins)} Hookit coins, {len(eth)} ETH-quoted, checked {len(results)}, CLEAN {len(clean)}")
    return clean,results,eth_usd

# ---------- state ----------
def load_state():
    if os.path.exists(STATE):
        s=json.load(open(STATE))
        for pos in s.get("positions",[]): migrate_position(pos)
        return s
    return dict(mode="paper",paper_balance_usd=5.0,paper_realised_usd=0.0,positions=[],history=[])
def save_state(s): json.dump(s,open(STATE,"w"),indent=1)

# ---------- live executor ----------
def load_key():
    k=os.environ.get("INK_PRIVATE_KEY")
    if k: return k.strip()
    p=os.path.expanduser("~/.config/memecoin-desk/ink-key.txt")
    if os.path.exists(p): return open(p).read().strip()
    return None
def send_tx(priv,to,value,data,gas_limit=600000):
    frm=privkey_to_address(priv)
    nonce=int(rpc.call("eth_getTransactionCount",[frm,"pending"]),16)
    base=int(rpc.call("eth_getBlockByNumber",["latest",False])["baseFeePerGas"],16)
    prio=1000; max_fee=base*2+prio
    try: gas=int(rpc.call("eth_estimateGas",[{"from":frm,"to":to,"value":hex(value),"data":data}]),16)
    except Exception as e: raise RuntimeError(f"gas estimate reverted (fail-closed): {e}")
    gas=min(int(gas*1.3),gas_limit)
    raw=sign_eip1559(priv,CHAIN,nonce,prio,max_fee,gas,to,value,data)
    txh=rpc.call("eth_sendRawTransaction",[raw])
    for _ in range(60):
        rc=rpc.call("eth_getTransactionReceipt",[txh])
        if rc:
            if int(rc["status"],16)!=1: raise RuntimeError(f"tx reverted {txh}")
            return txh,rc
        time.sleep(1)
    raise RuntimeError(f"tx not confirmed {txh}")
def live_buy(priv,coin,eth_usd,usd=1.0):
    frm=privkey_to_address(priv)
    bal=int(rpc.call("eth_getBalance",[frm,"latest"]),16)
    wei=int(usd/eth_usd*1e18); reserve=int(CFG["gas_reserve_usd"]/eth_usd*1e18)
    if bal<wei+reserve: raise RuntimeError(f"insufficient ETH: {bal/1e18:.6f} < trade+reserve {(wei+reserve)/1e18:.6f}")
    sim=simulate_roundtrip(coin,eth_usd,usd)  # fail-closed before signing
    min_out=int(sim["tokens_out"]*(1-CFG["slippage_bps"]/10000))
    data=encode_call("swapExactIn(address,address,uint256,uint256,(address,uint256,uint8,uint160)[],address,address,uint256)",
        [("address",ZERO),("address",coin["contractAddress"]),("uint",wei),("uint",min_out),
         ("hops",[(coin["factory"],int(coin["launchId"]),0,0)]),("address",frm),("address",frm),("uint",int(time.time())+300)])
    txh,_=send_tx(priv,ROUTER,wei,data)
    bal_tok=int(rpc.eth_call(coin["contractAddress"],encode_call("balanceOf(address)",[("address",frm)])),16)
    return dict(tx=txh,wei_in=wei,tokens=bal_tok,sim=sim)
def live_sell(priv,pos,coin,tokens):
    frm=privkey_to_address(priv)
    q=quote(coin["contractAddress"],ZERO,tokens,coin,hint=frm)
    min_out=int(q*(1-CFG["slippage_bps"]/10000))
    allow=int(rpc.eth_call(coin["contractAddress"],encode_call("allowance(address,address)",[("address",frm),("address",ROUTER)])),16)
    if allow<tokens:
        send_tx(priv,coin["contractAddress"],0,encode_call("approve(address,uint256)",[("address",ROUTER),("uint",tokens)]),gas_limit=200000)
    data=encode_call("swapExactIn(address,address,uint256,uint256,(address,uint256,uint8,uint160)[],address,address,uint256)",
        [("address",coin["contractAddress"]),("address",ZERO),("uint",int(tokens)),("uint",min_out),
         ("hops",[(coin["factory"],int(coin["launchId"]),0,0)]),("address",frm),("address",frm),("uint",int(time.time())+300)])
    before=int(rpc.call("eth_getBalance",[frm,"latest"]),16)
    txh,_=send_tx(priv,ROUTER,0,data)
    after=int(rpc.call("eth_getBalance",[frm,"latest"]),16)
    return dict(tx=txh,wei_out=max(after-before,0),quote_wei=q)

# ---------- paper / live engine ----------
def coin_by_address(addr):
    coins,eth_usd=hookit_coins()
    for c in coins:
        if c["contractAddress"].lower()==addr.lower(): return c,eth_usd
    return None,eth_usd
def position_value_usd(pos,eth_usd):
    coin,_=coin_by_address(pos["address"])
    if not coin: return None,None
    try:
        wei=quote(pos["address"],ZERO,pos["tokens"],coin)
        return wei/1e18*eth_usd,coin
    except Exception: return None,coin

_LOCK_FH=None
def acquire_lock():
    global _LOCK_FH
    _LOCK_FH=open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"run.lock"),"w")
    try: fcntl.flock(_LOCK_FH,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: return False
    return True
def run(mode="paper",check=30,exit_option=None,apply_exit_option_to_open=False):
    if not acquire_lock():
        print("another ink_trader run in progress (lock held) — skipping, no overlap"); return None
    s=load_state(); s["mode"]=mode
    run_option=normalize_exit_option(exit_option or CFG["exit_option"])
    print(f"exit option for NEW positions: {run_option} ({EXIT_OPTIONS[run_option]['name']})"
          +(" — applying to open positions too" if apply_exit_option_to_open else " — open positions keep their own option"))
    if apply_exit_option_to_open:
        for pos in s["positions"]:
            if pos.get("half_sold") or int(pos.get("ladder_stage",0))>0:
                print(f"keep {pos['symbol']} on {pos['exit_option']}: partial exit already taken, not switching mid-ladder")
            elif pos["exit_option"]!=run_option:
                print(f"switch {pos['symbol']} exit {pos['exit_option']} -> {run_option}")
                pos["exit_option"]=run_option; pos["ladder_stage"]=0
    clean,results,eth_usd=scan(check)
    # exits first
    for pos in list(s["positions"]):
        val,coin=position_value_usd(pos,eth_usd)
        if val is None: print(f"HOLD {pos['symbol']} price unavailable"); continue
        mult=val/pos["cost_usd"]; pos["peak_mult"]=max(pos.get("peak_mult",mult),mult)
        pos["last_value_usd"]=round(val,4); pos["last_mult"]=round(mult,4); pos["last_check_ts"]=now()
        print(f"POS {pos['symbol']} [{pos['exit_option']}/{EXIT_OPTIONS[pos['exit_option']]['name']}] "
              f"value=${val:.2f} {mult:.2f}x peak={pos['peak_mult']:.2f}x stage={pos.get('ladder_stage',0)}")
        decision=decide_exit(pos,mult)
        stag_reason=None
        if not decision:
            stag_reason=decide_stagnation(pos,mult,coin=coin)
            if stag_reason:
                decision=dict(action="STAGNATION_SELL",tokens=int(pos["tokens"]),frac=1.0,
                              new_stage=int(pos.get("ladder_stage",0)))
                print(f"ROTATE OUT {pos['symbol']}: {stag_reason} — slot freed for fresh early candidate")
        if not decision: continue
        action,frac,tokens=decision["action"],decision["frac"],decision["tokens"]
        if mode=="live":
            priv=load_key()
            if not priv: raise RuntimeError("live mode: no key (INK_PRIVATE_KEY / ~/.config/memecoin-desk/ink-key.txt)")
            out=live_sell(priv,pos,coin,tokens); proceeds=out["wei_out"]/1e18*eth_usd; tx=out["tx"]
        else:
            wei=quote(pos["address"],ZERO,tokens,coin); proceeds=wei/1e18*eth_usd; tx="paper"
        cost_part=pos["cost_usd"]*frac; pnl=proceeds-cost_part
        if mode=="paper": s["paper_balance_usd"]+=proceeds; s["paper_realised_usd"]+=pnl
        s["history"].append(dict(ts=now(),mode=mode,action=action,symbol=pos["symbol"],address=pos["address"],
                                 exit_option=pos["exit_option"],ladder_stage=decision["new_stage"],
                                 frac=round(frac,4),proceeds_usd=round(proceeds,4),pnl_usd=round(pnl,4),mult=round(mult,3),
                                 peak_mult=round(pos.get("peak_mult",mult),3),age_h=round(position_age_h(pos) or 0,1),
                                 reason=stag_reason,tx=tx))
        print(f"{action} {pos['symbol']} proceeds=${proceeds:.2f} pnl=${pnl:+.2f} tx={tx}")
        pos["tokens"]-=tokens; pos["cost_usd"]-=cost_part
        if frac>=1.0 or pos["tokens"]<=0: s["positions"].remove(pos)
        else:
            pos["ladder_stage"]=decision["new_stage"]
            if action=="TAKE_HALF": pos["half_sold"]=True
    # entries (same cycle as rotation disposals — freed slots refill immediately)
    open_addrs={p["address"].lower() for p in s["positions"]}
    cooldown=set()
    for h in s.get("history",[]):
        if h.get("action") in ("STAGNATION_SELL","CUT"):
            try: age_h=(time.time()-datetime.fromisoformat(h["ts"]).timestamp())/3600
            except Exception: continue
            if age_h<CFG["rebuy_cooldown_h"]: cooldown.add(h["address"].lower())
    for cand in clean:
        if len(s["positions"])>=CFG["max_open"]: break
        if cand["address"].lower() in open_addrs: continue
        if cand["address"].lower() in cooldown:
            print(f"skip {cand['symbol']}: disposed <{CFG['rebuy_cooldown_h']}h ago (cooldown)"); continue
        coin,_=coin_by_address(cand["address"])
        if mode=="live":
            priv=load_key()
            if not priv: raise RuntimeError("live mode: no key")
            out=live_buy(priv,coin,eth_usd,CFG["trade_usd"]); tokens=out["tokens"]; tx=out["tx"]
        else:
            if s["paper_balance_usd"]<CFG["trade_usd"]: print("paper balance too low"); break
            sim=simulate_roundtrip(coin,eth_usd,CFG["trade_usd"]); tokens=sim["tokens_out"]; tx="paper"
            s["paper_balance_usd"]-=CFG["trade_usd"]
        pos=dict(symbol=cand["symbol"],address=cand["address"],factory=cand["factory"],launchId=cand["launchId"],
                 tokens=int(tokens),cost_usd=CFG["trade_usd"],entry_mcap=cand["mcap"],entry_ts=now(),
                 peak_mult=1.0,half_sold=False,mode=mode,exit_option=run_option,ladder_stage=0,
                 orig_tokens=int(tokens),orig_cost_usd=CFG["trade_usd"],
                 entry_age_h=cand.get("age_h"),lore_score=cand.get("lore_score"),lore_tags=cand.get("lore_tags"),
                 thesis=thesis(cand))
        s["positions"].append(pos)
        s["history"].append(dict(ts=now(),mode=mode,action="BUY",symbol=cand["symbol"],address=cand["address"],
                                 cost_usd=CFG["trade_usd"],tokens=int(tokens),entry_mcap=cand["mcap"],
                                 exit_option=run_option,thesis=thesis(cand),tx=tx))
        print(f"BUY({mode}) {cand['symbol']} $1 mcap=${cand['mcap']:,} exit={run_option} tokens={tokens:,} tx={tx}")
        print(f"  THESIS {cand['symbol']}: {thesis(cand)}")
    save_state(s)
    print(f"\n[{mode}] open={len(s['positions'])}/{CFG['max_open']} paper_balance=${s['paper_balance_usd']:.2f} "
          f"paper_realised=${s['paper_realised_usd']:+.2f}")
    for p in s["positions"]:
        v=p.get("last_value_usd"); m=p.get("last_mult")
        print(f"  {p['symbol']} [{p.get('exit_option','A')}] cost=${p['cost_usd']:.2f} "
              f"value={'$%.2f'%v if v is not None else '?'} mult={'%.2fx'%m if m is not None else '?'} "
              f"entry_mcap=${p['entry_mcap']:,} since {p['entry_ts']}")
    return s,clean,results,eth_usd

if __name__=="__main__":
    ap=argparse.ArgumentParser(); ap.add_argument("cmd",choices=["scan","run","status"])
    ap.add_argument("--live",action="store_true",help="REAL money. Only when wallet funded + Braham says go.")
    ap.add_argument("--check",type=int,default=30)
    ap.add_argument("--exit-option",default=None,choices=["A","B","classic","moon"],
                    help="B/moon (default, Braham picked 2026-12-31: 25%%@3x,25%%@10x,50%% rides) or A/classic (original half-at-3x). New positions only unless --apply-exit-option-to-open.")
    ap.add_argument("--apply-exit-option-to-open",action="store_true",
                    help="also switch open positions with no partial exit taken to --exit-option")
    a=ap.parse_args()
    if a.cmd=="scan": scan(a.check)
    elif a.cmd=="status":
        s=load_state(); print(json.dumps(s,indent=1))
        k=load_key(); print("live key:",("present "+privkey_to_address(k)) if k else "absent (paper only)")
    else: run("live" if a.live else "paper",a.check,a.exit_option,a.apply_exit_option_to_open)
