import json
from datetime import datetime,timedelta,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
N=datetime.now(timezone.utc)
def t(h): return (N+timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
def acc(i,prov,name,status="active",p=100,w=50,wr=40,reason=None,sub=None,credits=0,shared=None,limit=None):
    return dict(accountId=f"acc-{i}",provider=prov,email=f"{name.split()[0]}@example.com",alias=None,displayName=name,workspaceLabel=None,planType="max",routingPolicy=None,status=status,resetCreditsAvailable=credits,additionalQuotas=[],usage=dict(primaryRemainingPercent=p,secondaryRemainingPercent=w,monthlyRemainingPercent=None),remainingCreditsPrimary=p,capacityCreditsPrimary=100,remainingCreditsSecondary=w,capacityCreditsSecondary=100,resetAtPrimary=t(3) if (p or 100)<100 else None,resetAtSecondary=t(wr) if wr else None,resetAtMonthly=None,rateLimitResetAt=t(limit) if limit else None,lastRefreshAt=t(0),deactivationReason=reason,isEmailDuplicate=False,subscription=dict(status=sub) if sub else None,ownerInstance="peer" if shared else None,isLocallyOwned=not shared,ownerLabel=shared)
A=[acc(1,"anthropic","maple","reauth_required",100,73,21,"re-auth required"),
 acc(2,"anthropic","cedar@example.com",p=100,w=1,wr=43,shared="willow"),
 acc(3,"anthropic","willow","reauth_required",100,37,44,"re-auth required"),
 acc(4,"anthropic","birch (studio)","rate_limited",100,0,120,credits=1,limit=120),
 acc(5,"anthropic","aspen@example.com",p=100,w=86,wr=121,shared="willow"),
 acc(6,"anthropic","hazel@example.com",p=64,w=86,wr=122,shared="willow"),
 acc(7,"anthropic","rowan",p=100,w=92,wr=123,credits=1),
 acc(8,"anthropic","elm",p=None,w=49,wr=None,sub="canceled"),
 acc(9,"anthropic","birch (archive)","reauth_required",None,16,None,"re-auth required"),
 acc(10,"anthropic","juniper",p=None,w=49,wr=None,sub="canceled"),
 acc(11,"openai","rowan",w=71,wr=60),acc(12,"openai","birch (studio)",w=44,wr=90),
 acc(13,"openai","maple","deactivated",None,20,None,"disabled by owner"),
 acc(14,"gemini","rowan",w=88,wr=70)]
R=dict(requests=[dict(requestedAt=t(0),requestId="r1",accountId="acc-7",model="claude-opus-5-6",status="ok",errorCode=None,tokens=512,costUsd=0.1,latencyMs=4500)],total=1,hasMore=False)
W=lambda p,m,r:dict(remainingPercent=p,capacityCredits=500,remainingCredits=p*5,resetAt=t(r),windowMinutes=m)
S=dict(primaryWindow=W(90,300,3),secondaryWindow=W(53,10080,43),monthlyWindow=None,cost=dict(currency="USD",totalUsd7d=5200),metrics=dict(requests7d=78600,errorRate7d=0.0018,topError=None,tokensSecondaryWindow=72000000,cachedTokensSecondaryWindow=7200000))
P={"/api/accounts":dict(accounts=A),"/api/usage/summary":S,"/api/request-logs":R,"/api/pools":dict(pools=[]),"/api/pools/seat-accounts":dict(stateUpdatedAt=t(0),source="seat_state",accounts=[]),"/api/dashboard/projections":dict(depletionPrimary=None,depletionSecondary=None),"/api/runtime/version":dict(currentVersion="1",latestVersion="1",updateAvailable=False,releaseUrl=None)}
class H(BaseHTTPRequestHandler):
    def do_GET(s):
        p=s.path.split("?")[0]; ok=p in P or p.startswith("/health")
        b=json.dumps(P.get(p,{"status":"ok"})).encode()
        s.send_response(200 if ok else 404); s.send_header("Content-Type","application/json"); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
    def log_message(s,*a): pass
class S2(ThreadingHTTPServer):
    def server_bind(s):
        import socketserver
        socketserver.TCPServer.server_bind(s); s.server_name="localhost"; s.server_port=2455
S2(("127.0.0.1",2455),H).serve_forever()
