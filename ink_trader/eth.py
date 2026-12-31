"""Minimal Ethereum primitives: Keccak-256, ABI encode, RLP, EIP-1559 signing, JSON-RPC.
No web3 dependency. Signing uses `cryptography` (already in desk venv). Keys never logged."""
import http.client, json, time, urllib.error, urllib.request
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

# --- Keccak-f1600 (Keccak-256, rate 1088, suffix 0x01) ---
_RC=[0x1,0x8082,0x800000000000808a,0x8000000080008000,0x808b,0x80000001,0x8000000080008081,0x8000000000008009,0x8a,0x88,0x80008009,0x8000000a,0x8000808b,0x800000000000008b,0x8000000000008089,0x8000000000008003,0x8000000000008002,0x8000000000000080,0x800a,0x800000008000000a,0x8000000080008081,0x8000000000008080,0x80000001,0x8000000080008008]
_R=[[0,36,3,41,18],[1,44,10,45,2],[62,6,43,15,61],[28,55,25,21,56],[27,20,39,8,14]]
_M=(1<<64)-1
def _rol(x,n): return ((x<<n)|(x>>(64-n)))&_M if n else x
def _f1600(a):
    for rc in _RC:
        c=[a[x]^a[x+5]^a[x+10]^a[x+15]^a[x+20] for x in range(5)]
        d=[c[(x-1)%5]^_rol(c[(x+1)%5],1) for x in range(5)]
        for x in range(5):
            for y in range(5): a[x+5*y]^=d[x]
        b=[0]*25
        for x in range(5):
            for y in range(5): b[y+5*((2*x+3*y)%5)]=_rol(a[x+5*y],_R[x][y])
        for x in range(5):
            for y in range(5): a[x+5*y]=b[x+5*y]^((~b[(x+1)%5+5*y])&b[(x+2)%5+5*y])&_M
        a[0]^=rc
    return a
def keccak256(data=b""):
    rate=136; a=[0]*25
    padded=bytearray(data); padded.append(0x01)
    while len(padded)%rate!=rate-1: padded.append(0)
    padded.append(0x80)
    for off in range(0,len(padded),rate):
        blk=padded[off:off+rate]
        for i in range(rate//8): a[i]^=int.from_bytes(blk[i*8:i*8+8],"little")
        a=_f1600(a)
    out=b"".join(a[i].to_bytes(8,"little") for i in range(4))
    return out[:32]
def selector(sig): return keccak256(sig.encode())[:4]
assert keccak256(b"").hex()=="c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
assert selector("transfer(address,uint256)").hex()=="a9059cbb"

# --- ABI (subset: address, uint*, tuple[] of static tuples) ---
def _word(v): return int(v).to_bytes(32,"big")
def _addr(a): return bytes(12)+bytes.fromhex(a.lower().removeprefix("0x"))
def encode_call(sig,args):
    """args: list of ('address'|'uint',value) or ('hops',[(factory,id,market,sqrtLimit),...])"""
    head=b""; tail=b""; offset=32*len(args)
    for typ,val in args:
        if typ=="address": head+=_addr(val)
        elif typ=="uint": head+=_word(val)
        elif typ=="hops":
            head+=_word(offset)
            enc=_word(len(val))
            for factory,hid,market,limit in val:
                enc+=_addr(factory)+_word(hid)+_word(market)+_word(limit)
            tail+=enc; offset+=len(enc)
        else: raise ValueError(typ)
    return "0x"+(selector(sig)+head+tail).hex()

# --- RLP + signing ---
def rlp(x):
    if isinstance(x,int):
        if x==0: return rlp(b"")
        return rlp(x.to_bytes((x.bit_length()+7)//8,"big"))
    if isinstance(x,bytes):
        if len(x)==1 and x[0]<0x80: return x
        if len(x)<=55: return bytes([0x80+len(x)])+x
        lb=len(x).to_bytes((len(x).bit_length()+7)//8,"big"); return bytes([0xb7+len(lb)])+lb+x
    payload=b"".join(rlp(i) for i in x)
    if len(payload)<=55: return bytes([0xc0+len(payload)])+payload
    lb=len(payload).to_bytes((len(payload).bit_length()+7)//8,"big"); return bytes([0xf7+len(lb)])+lb+payload

def privkey_to_address(priv_hex):
    k=int(priv_hex.removeprefix("0x"),16)
    pub=ec.derive_private_key(k,ec.SECP256K1()).public_key().public_numbers()
    return "0x"+keccak256(pub.x.to_bytes(32,"big")+pub.y.to_bytes(32,"big"))[-20:].hex()

def sign_eip1559(priv_hex,chain_id,nonce,max_priority,max_fee,gas,to,value,data_hex):
    tx=[chain_id,nonce,max_priority,max_fee,gas,bytes.fromhex(to.removeprefix("0x")),value,
        bytes.fromhex(data_hex.removeprefix("0x")),[]]
    sighash=keccak256(b"\x02"+rlp(tx))
    k=int(priv_hex.removeprefix("0x"),16)
    key=ec.derive_private_key(k,ec.SECP256K1())
    # deterministic-ish: cryptography uses random k; recover y-parity by trying both
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import Prehashed
    der=key.sign(sighash,ec.ECDSA(Prehashed(hashes.SHA256())))
    r,s=decode_dss_signature(der)
    n=0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    flipped=False
    if s>n//2: s=n-s; flipped=True
    # find parity: recover pubkey for v in 0,1 and match signer address
    signer=privkey_to_address(priv_hex); parity=None
    for v in (0,1):
        try:
            pub=ec.EllipticCurvePublicNumbers.from_encoded_point  # placeholder guard
        except Exception: pass
        addr=_recover(sighash,r,s,v)
        if addr and addr.lower()==signer.lower(): parity=v; break
    if parity is None: raise RuntimeError("signature recovery failed")
    signed=b"\x02"+rlp(tx+[parity,r,s])
    return "0x"+signed.hex()

def _recover(msg_hash,r,s,v):
    p=0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
    n=0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    x=r
    if x>=p: return None
    y2=(pow(x,3,p)+7)%p
    y=pow(y2,(p+1)//4,p)
    if (y&1)!=v: y=p-y
    # Q = r^-1 (sR - zG)
    def add(P,Q):
        if P is None: return Q
        if Q is None: return P
        x1,y1=P; x2,y2=Q
        if x1==x2 and (y1+y2)%p==0: return None
        lam=((y2-y1)*pow(x2-x1,-1,p))%p if P!=Q else (3*x1*x1*pow(2*y1,-1,p))%p
        x3=(lam*lam-x1-x2)%p; return (x3,(lam*(x1-x3)-y1)%p)
    def mul(P,k):
        R=None
        while k:
            if k&1: R=add(R,P)
            P=add(P,P); k>>=1
        return R
    G=(0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
       0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)
    z=int.from_bytes(msg_hash,"big")
    Q=mul(add(mul((x,y),s),mul(G,(-z)%n)),pow(r,-1,n))
    if Q is None: return None
    return "0x"+keccak256(Q[0].to_bytes(32,"big")+Q[1].to_bytes(32,"big"))[-20:].hex()

try:
    import requests as _requests
except ImportError:  # pragma: no cover
    _requests=None

class RPC:
    def __init__(self,url): self.url=url; self._id=0
    def _post(self,body):
        headers={"Content-Type":"application/json","User-Agent":"memecoin-desk/1.0"}
        if _requests is not None:  # urllib truncates chunked bodies via egress proxy
            r=_requests.post(self.url,data=body,headers=headers,timeout=30)
            if r.status_code>=400:
                raise urllib.error.HTTPError(self.url,r.status_code,r.reason,hdrs=None,fp=None)
            return json.loads(r.content)
        req=urllib.request.Request(self.url,data=body,headers={**headers,
            "Accept-Encoding":"identity","Connection":"close"})
        with urllib.request.urlopen(req,timeout=30) as r: return json.loads(r.read())
    def call(self,method,params):
        # Retry transient network/truncation errors (IncompleteRead via proxy)
        # for read-only calls only. eth_sendRawTransaction is NEVER retried:
        # a lost response could mean the tx already landed (duplicate-send risk).
        retries=0 if method=="eth_sendRawTransaction" else 3
        retryable=(http.client.IncompleteRead,http.client.HTTPException,urllib.error.URLError,
                   TimeoutError,ConnectionError,json.JSONDecodeError)
        if _requests is not None:
            retryable=retryable+(_requests.exceptions.RequestException,)
        last=None
        for attempt in range(retries+1):
            self._id+=1
            body=json.dumps({"jsonrpc":"2.0","id":self._id,"method":method,"params":params}).encode()
            try:
                d=self._post(body); break
            except urllib.error.HTTPError as e:
                last=e
                if e.code!=429 and e.code<500: raise
            except retryable as e:
                last=e
            if attempt<retries: time.sleep(min(2**attempt,8))
        else:
            raise last
        if "error" in d: raise RuntimeError(f"{method}: {d['error']}")
        return d["result"]
    def eth_call(self,to,data,value=0,frm=None):
        tx={"to":to,"data":data}
        if value: tx["value"]=hex(value)
        if frm: tx["from"]=frm
        return self.call("eth_call",[tx,"latest"])
