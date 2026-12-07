"""Connector check: a real MCP client (official SDK) plus raw protocol edge cases, against the mock APIs."""
import asyncio, io, json, sys, time
import httpx
from PIL import Image
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

B = "http://127.0.0.1:8080"
fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond: fails.append(name)

c = httpx.Client(base_url=B, follow_redirects=True, timeout=60)
c.post("/api/setup", json={"password": "correct-horse-1"})
c.post("/api/settings", json={"meta_app_id": "APP", "meta_app_secret": "SEC", "google_client_id": "GID", "google_client_secret": "GSEC"})
c.get("/auth/meta/start"); c.get("/auth/google/start")
yt = next(a for a in c.get("/api/accounts").json() if a["platform"] == "youtube")
c.patch(f"/api/accounts/{yt['id']}", json={"brand": "Alien Music Lab"})

# a public image + video to hand to the connector by URL (served by the app itself from a far-future post)
b = io.BytesIO(); Image.new("RGB", (1080, 1350), "teal").save(b, "PNG")
fb = next(a for a in c.get("/api/accounts").json() if a["external_id"] == "P1")
r = c.post("/api/posts", data={"account_ids": str(fb["id"]), "scheduled_at": "2031-01-01T10:00"}, files=[("files", ("a.png", b.getvalue(), "image/png"))])
img = B + next(p for p in c.get("/api/posts").json() if p["id"] == r.json()["id"])["thumb"]

anon = httpx.Client(base_url=B, timeout=30)
init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
check("connector is closed before a secret exists", anon.post("/mcp/anything", json=init).status_code == 404)
url = c.post("/api/mcp-secret").json()["url"]
path = url.replace(B, "")
check("wrong secret gets 404, not a hint", anon.post("/mcp/" + "x" * 43, json=init).status_code == 404)
check("creating the secret needs a login", anon.post("/api/mcp-secret").status_code == 401)
r = anon.post(path, json=init)
check("initialize echoes a supported version", r.status_code == 200 and r.json()["result"]["protocolVersion"] == "2025-06-18", r.text)
init["params"]["protocolVersion"] = "1999-01-01"
check("unknown version falls back to the newest", anon.post(path, json=init).json()["result"]["protocolVersion"] == "2025-11-25")
check("notification gets 202 with no body", anon.post(path, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202)
check("GET answers 405", anon.get(path).status_code == 405)
check("unknown method is a JSON-RPC error", anon.post(path, json={"jsonrpc": "2.0", "id": 9, "method": "nope"}).json()["error"]["code"] == -32601)
check("bad JSON is a parse error", anon.post(path, content=b"{oops").status_code == 400)
check("OAuth discovery paths are plain 404 (authless)", anon.get("/.well-known/oauth-protected-resource").status_code == 404 and anon.get("/.well-known/oauth-authorization-server").status_code == 404)

async def main():
    async with streamable_http_client(url) as st:
        read, write = st[0], st[1]
        async with ClientSession(read, write) as s:
            info = await s.initialize()
            check("SDK client initializes", info.server_info.name == "social-publisher" and bool(info.instructions))
            tools = (await s.list_tools()).tools
            check("SDK lists 5 tools with schemas", sorted(t.name for t in tools) == ["cancel_post", "get_post_status", "list_channels", "list_posts", "schedule_post"] and all(t.input_schema.get("type") == "object" for t in tools))
            call = lambda n, a=None: s.call_tool(n, a or {})
            txt = lambda r: r.content[0].text
            r = await call("list_channels")
            chans = json.loads(txt(r))
            aml = next(x for x in chans if x["channel"] == "Alien Music Lab")
            check("list_channels groups platforms per channel, no tokens", sorted(p["platform"] for p in aml["platforms"]) == ["facebook", "instagram", "youtube"] and "token" not in txt(r), txt(r))
            r = await call("schedule_post", {"channel": "Nope", "platforms": ["instagram"], "media_urls": [img], "caption": "x", "publish_at": "now"})
            check("unknown channel is a readable tool error", r.is_error and "list_channels" in txt(r), txt(r))
            r = await call("schedule_post", {"channel": "Broken Page", "platforms": ["instagram"], "media_urls": [img], "caption": "x", "publish_at": "now"})
            check("platform the channel lacks is refused", r.is_error and "facebook" in txt(r), txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [img], "caption": "x", "publish_at": "2020-01-01T10:00"})
            check("past time is refused instead of publishing at once", r.is_error and "past" in txt(r), txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["youtube"], "media_urls": [img], "caption": "x", "publish_at": "now"})
            check("image to YouTube is refused", r.is_error, txt(r))
            r = await call("schedule_post", {"channel": "alien music lab", "platforms": ["facebook", "instagram"], "media_urls": [img, img], "caption": "עובדה יומית", "publish_at": "2031-06-01T18:30"})
            fut = json.loads(txt(r))
            check("future carousel queued with local time echoed", not r.is_error and fut["publish_at_local"] == "2031-06-01T18:30" and len(fut["targets"]) == 2, txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["facebook", "instagram"], "media_urls": [img], "caption": "now post", "publish_at": "now"})
            now_id = json.loads(txt(r))["id"]
            await asyncio.sleep(7)
            st = json.loads(txt(await call("get_post_status", {"post_id": now_id})))
            check("'now' post gets published, with links", all(t["status"] == "published" and t["result_url"] for t in st["targets"]), str(st))
            lst = json.loads(txt(await call("list_posts", {"from_date": "2031-06-01", "to_date": "2031-06-01"})))
            check("list_posts finds the future post by Israel date", [p["id"] for p in lst] == [fut["id"]] and lst[0]["caption"] == "עובדה יומית", str(lst))
            r = await call("cancel_post", {"post_id": now_id})
            check("published post cannot be cancelled", r.is_error, txt(r))
            r = await call("cancel_post", {"post_id": fut["id"]})
            check("pending post is cancelled", not r.is_error and (await call("get_post_status", {"post_id": fut["id"]})).is_error)
            r = await call("get_post_status", {"post_id": 999999})
            check("missing post is a tool error", r.is_error)
asyncio.run(main())

url2 = c.post("/api/mcp-secret").json()["url"]
check("new connector address revokes the old one", anon.post(path, json=init).status_code == 404 and anon.post(url2.replace(B, ""), json=init).status_code == 200)
print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASSED"); sys.exit(1 if fails else 0)
