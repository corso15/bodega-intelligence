# Prueba de humo del conector MCP: python3 tests/mcp_smoke.py http://127.0.0.1:8000  (servidor Deno contra la pasarela de pruebas,
# clientes de prueba con tokens "T"*40). Ver README, sección Conector MCP remoto.
import json, os, sys, urllib.request, subprocess, hashlib
os.environ["NO_PROXY"]="127.0.0.1,localhost"; os.environ["no_proxy"]="127.0.0.1,localhost"
U=sys.argv[1]; T="T"*40
op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def call(body, tok=T, path=True, method="POST", hdr=None):
    url=U+("/brain-mcp/"+tok if path else "/brain-mcp")
    h={"content-type":"application/json","accept":"application/json, text/event-stream"}; h.update(hdr or {})
    req=urllib.request.Request(url,data=None if body is None else json.dumps(body).encode(),headers=h,method=method)
    try:
        r=op.open(req); b=r.read(); return r.status,(json.loads(b) if b else None)
    except urllib.error.HTTPError as e:
        b=e.read(); return e.code,(json.loads(b) if b else None)
n=[0]
def rpc(m,p=None,**k):
    n[0]+=1; return call({"jsonrpc":"2.0","id":n[0],"method":m,"params":p or {}},**k)
def tool(name,args,**k):
    s,r=rpc("tools/call",{"name":name,"arguments":args},**k); return r["result"]
fails=0
def check(c,msg):
    global fails; print(("OK   " if c else "FAIL ")+msg); fails+= (not c)
s,r=rpc("initialize",{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}})
check(s==200 and r["result"]["serverInfo"]["name"]=="claude-brain" and "instructions" in r["result"],"initialize (token en URL)")
s,r=rpc("initialize",{},tok="X"*40); check(s==401,"token inválido → 401")
s,r=call({"jsonrpc":"2.0","id":1,"method":"ping"},path=False,hdr={"authorization":"Bearer "+T}); check(s==200,"token por Authorization: Bearer")
s,r=call({"jsonrpc":"2.0","method":"notifications/initialized"}); check(s==202,"notificación → 202")
s,r=call(None,method="GET"); check(s==405,"GET → 405")
s,r=rpc("tools/list"); check([t["name"] for t in r["result"]["tools"]]==["search","fetch","recent","remember","forget","whoami"],"tools/list")
check("conector-test" in tool("whoami",{})["content"][0]["text"],"whoami")
r=tool("remember",{"text":"Decisión de prueba MCP: cierre de caja a las 2:00 en La Niña","scope":"biz:la-nina","kind":"decision","source":"usuario"})
uid=r["structuredContent"]["uid"]; check(r["content"][0]["text"].startswith("Guardado f-"),"remember")
r=tool("remember",{"text":"Decisión de prueba MCP: cierre de caja a las 2:00 en La Niña","scope":"biz:la-nina","kind":"decision","source":"usuario"})
r=tool("search",{"query":"cierre caja"}); res=json.loads(r["content"][0]["text"])["results"]
check(len(res)==1 and res[0]["id"]==uid,"search + dedup de recuerdos idénticos (1 activo)")
r=tool("fetch",{"id":uid}); check(json.loads(r["content"][0]["text"])["metadata"]["scope"]=="biz:la-nina","fetch")
r=tool("remember",{"text":"Corrección MCP: el cierre de caja en La Niña es a las 2:30","scope":"biz:la-nina","kind":"correction","source":"usuario","supersedes":uid})
uid2=r["structuredContent"]["uid"]
r=tool("search",{"query":"cierre caja"}); ids=[x["id"] for x in json.loads(r["content"][0]["text"])["results"]]
check(ids==[uid2],"corrección: el antiguo deja de aparecer")
r=tool("remember",{"text":"Corrección cruzada","scope":"biz:la-esquina","kind":"correction","source":"usuario","supersedes":uid2}); check(r.get("isError"),"corrección en otro ámbito rechazada")
r=tool("remember",{"text":"la clave api_key=abcdef123456 del proveedor","scope":"shared","source":"usuario"}); check(r.get("isError") and "secreto" in r["content"][0]["text"],"secreto rechazado")
r=tool("remember",{"text":"El DNI de prueba es 12345678Z","scope":"shared","source":"usuario"}); u3=r["structuredContent"]["uid"]
check("[DNI]" in json.loads(tool("fetch",{"id":u3})["content"][0]["text"])["text"],"DNI enmascarado")
r=tool("remember",{"text":"privado","scope":"private","source":"usuario"}); check(r.get("isError"),"ámbito private rechazado")
r=tool("forget",{"id":u3,"reason":"prueba"}); check("Retirado" in r["content"][0]["text"],"forget")
check(tool("fetch",{"id":u3}) and json.loads(tool("fetch",{"id":u3})["content"][0]["text"])["metadata"]["status"]=="retracted","estado retracted")
check(uid2 in tool("recent",{"scope":"biz:la-nina"})["content"][0]["text"],"recent")
s,r=call([{"jsonrpc":"2.0","id":90,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/x"}]); check(s==200 and len(r)==1,"batch JSON-RPC")
print("FALLOS", fails); json.dump({"uid":uid,"uid2":uid2,"u3":u3},open("/tmp/mcptests/ids.json","w"))
