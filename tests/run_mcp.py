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
VIDEO = "http://127.0.0.1:9001/sample.mp4"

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
            check("SDK lists 8 tools with schemas", sorted(t.name for t in tools) == ["cancel_post", "get_insights", "get_post_status", "list_channels", "list_posts", "reschedule_failed_post", "schedule_post", "set_post_cover"] and all(t.input_schema.get("type") == "object" for t in tools))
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
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["facebook"], "media_urls": [img], "caption": "x", "publish_at": "now", "instagram_trial_reel": "SS_PERFORMANCE"})
            check("trial reel without instagram target is refused", r.is_error, txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [img], "caption": "x", "publish_at": "now", "instagram_trial_reel": "SS_PERFORMANCE"})
            check("trial reel on an image is refused", r.is_error, txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [img, img], "caption": "x", "publish_at": "now", "image_alt_texts": ["only one"]})
            check("alt text count must match image count", r.is_error, txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["facebook", "instagram"], "media_urls": [img, img], "caption": "alt carousel", "publish_at": "now", "image_alt_texts": ["first alt", "second alt"]})
            alt_id = json.loads(txt(r))["id"]
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["facebook", "instagram"], "media_urls": [VIDEO], "caption": "trial", "publish_at": "now", "instagram_trial_reel": "SS_PERFORMANCE"})
            trial = json.loads(txt(r)); check("trial reel queued and echoed in options", not r.is_error and trial["options"] == {"ig_trial": "SS_PERFORMANCE"}, txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [img], "caption": "x", "publish_at": "now", "cover_url": img})
            check("cover on an image post is refused", r.is_error and "video" in txt(r), txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [VIDEO], "caption": "x", "publish_at": "now", "cover_url": VIDEO})
            check("cover_url that is a video is refused", r.is_error and "image" in txt(r), txt(r))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["facebook", "instagram", "youtube"], "media_urls": [VIDEO], "caption": "mcp cover", "youtube_title": "Covered", "publish_at": "now", "instagram_trial_reel": "SS_PERFORMANCE", "cover_url": img})
            cov = json.loads(txt(r)); check("video with cover_url queued, cover echoed in options", not r.is_error and cov["options"] == {"ig_trial": "SS_PERFORMANCE", "cover": "999.jpg"}, txt(r))
            # cover added to a post that is already in the queue
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [VIDEO], "caption": "cover added later", "publish_at": "2031-07-01T10:00", "instagram_trial_reel": "SS_PERFORMANCE"})
            lateid = json.loads(txt(r))["id"]
            r = await call("set_post_cover", {"post_id": lateid, "cover_url": VIDEO})
            check("set_post_cover refuses a non-image", r.is_error, txt(r))
            r = await call("set_post_cover", {"post_id": fut["id"], "cover_url": img})
            check("set_post_cover refuses an image post", r.is_error and "video" in txt(r), txt(r))
            r = await call("set_post_cover", {"post_id": now_id, "cover_url": img})
            check("set_post_cover refuses a published post", r.is_error, txt(r))
            r = await call("set_post_cover", {"post_id": 999999, "cover_url": img})
            check("set_post_cover on a missing post is a tool error", r.is_error)
            r = await call("set_post_cover", {"post_id": lateid, "cover_url": img})
            late = json.loads(txt(r)); check("set_post_cover adds the cover and keeps the other options and the time", not r.is_error and late["options"] == {"ig_trial": "SS_PERFORMANCE", "cover": "999.jpg"} and late["publish_at_local"] == "2031-07-01T10:00" and all(t["status"] == "pending" for t in late["targets"]), txt(r))
            board = next(p for p in c.get("/api/posts").json() if p["id"] == lateid)
            check("the added cover is stored as a JPEG and nothing else is left in the folder", httpx.get(B + board["thumb"]).content[:3] == b"\xff\xd8\xff" and board["thumb"].endswith("/999.jpg"))
            import pathlib
            tok = board["thumb"].split("/")[2]
            check("media folder holds only the video and the cover", sorted(p.name for p in pathlib.Path("tests/.tmp/media", tok).iterdir()) == ["0.mp4", "999.jpg"], str(list(pathlib.Path("tests/.tmp/media", tok).iterdir())))
            raw = httpx.post(url, json={"jsonrpc": "2.0", "id": 77, "method": "tools/call", "params": {"name": "schedule_post", "arguments": {"channel": "Alien Music Lab", "platforms": ["youtube"], "media_urls": [VIDEO], "caption": "d", "youtube_title": "T", "publish_at": "2031-01-01T10:00", "youtube_tags": "[\"x y\", \"z\"]"}}}).json()["result"]
            check("tags sent as JSON text are parsed, not split into characters", not raw["isError"] and json.loads(raw["content"][0]["text"])["options"]["yt_tags"] == ["x y", "z"], str(raw))
            raw = httpx.post(url, json={"jsonrpc": "2.0", "id": 78, "method": "tools/call", "params": {"name": "schedule_post", "arguments": {"channel": "Alien Music Lab", "platforms": ["youtube"], "media_urls": [VIDEO], "caption": "d", "youtube_title": "T", "publish_at": "2031-01-01T10:00", "youtube_tags": "rock, pop"}}}).json()["result"]
            check("tags as plain text are refused", raw["isError"], str(raw))
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["youtube"], "media_urls": [VIDEO], "caption": "desc", "youtube_title": "T", "publish_at": "now", "youtube_tags": ["a", "b"], "youtube_category_id": "24"})
            yt_id = json.loads(txt(r))["id"]
            await asyncio.sleep(8)
            log = httpx.get("http://127.0.0.1:9001/_dump").json()["log"]
            check("alt texts reach Instagram per carousel item", [x[2].get("alt_text") for x in log if x[0] == "IG1" and x[2].get("is_carousel_item") and x[2].get("alt_text")] == ["first alt", "second alt"])
            tr = [x[2] for x in log if x[0] == "IG1" and x[2].get("trial_params") and x[2].get("caption") == "trial"]
            check("trial_params sent to Instagram as JSON", len(tr) == 1 and json.loads(tr[0]["trial_params"]) == {"graduation_strategy": "SS_PERFORMANCE"} and tr[0]["media_type"] == "REELS", str(tr))
            check("regular reels carry no trial_params", all("trial_params" not in x[2] for x in log if x[0] == "IG1" and x[2].get("caption") == "now post"))
            ys = [x[2] for x in log if x[0] == "youtube" and x[1] == "start"]
            check("YouTube tags and category sent", ys and ys[-1].get("tags") == ["a", "b"] and ys[-1].get("category") == "24", str(ys))
            cv = [x[2] for x in log if x[0] == "IG1" and x[2].get("caption") == "mcp cover"]
            check("cover_url reaches Instagram together with trial_params", len(cv) == 1 and cv[0].get("cover_url", "").endswith("/999.jpg") and "trial_params" in cv[0], str(cv))
            check("cover set on Facebook and YouTube too", sum(1 for x in log if x[1] == "thumbnails") == 1 and sum(1 for x in log if x[0] == "youtube" and x[1] == "thumb") == 1)
            stc = json.loads(txt(await call("get_post_status", {"post_id": cov["id"]})))
            check("covered post published on all three, no notes", all(x["status"] == "published" and not x["error"] for x in stc["targets"]) and len(stc["targets"]) == 3, str(stc))
            for pid in (alt_id, trial["id"], yt_id):
                st2 = json.loads(txt(await call("get_post_status", {"post_id": pid})))
                check(f"post {pid} published on all targets", all(x["status"] == "published" for x in st2["targets"]), str(st2))
            # Instagram refusing trial reels must fail the target, never publish a regular reel
            httpx.post("http://127.0.0.1:9001/_flags", json={"reject_trial": True})
            r = await call("schedule_post", {"channel": "Alien Music Lab", "platforms": ["instagram"], "media_urls": [VIDEO], "caption": "trial refused", "publish_at": "now", "instagram_trial_reel": "SS_PERFORMANCE"})
            rid = json.loads(txt(r))["id"]; await asyncio.sleep(5)
            st3 = json.loads(txt(await call("get_post_status", {"post_id": rid})))["targets"][0]
            log = httpx.get("http://127.0.0.1:9001/_dump").json()["log"]
            refused = [x[2] for x in log if x[0] == "IG1" and x[2].get("caption") == "trial refused"]
            check("refused trial reel: two attempts (with and without share_to_feed), no regular reel, error kept", st3["status"] != "published" and "Trial Reel" in (st3["error"] or "") and len(refused) == 2 and all("trial_params" in x for x in refused) and "share_to_feed" in refused[0] and "share_to_feed" not in refused[1], str(st3) + str(refused))
            # a failed post can be moved to a new time; published platforms stay untouched
            r = await call("reschedule_failed_post", {"post_id": now_id, "publish_at": "now"})
            check("reschedule refuses a post with nothing failed", r.is_error and "no failed" in txt(r), txt(r))
            r = await call("reschedule_failed_post", {"post_id": 999999, "publish_at": "now"})
            check("reschedule on a missing post is a tool error", r.is_error)
            import sqlite3
            con = sqlite3.connect("tests/.tmp/publisher.db", timeout=10)  # skip the retry back-off: mark it failed as the third attempt would
            con.execute("UPDATE targets SET status='failed', attempts=3, error='boom' WHERE post_id=?", (rid,)); con.commit(); con.close()
            r = await call("reschedule_failed_post", {"post_id": rid, "publish_at": "2020-01-01T10:00"})
            check("reschedule refuses a past time", r.is_error and "past" in txt(r), txt(r))
            r = await call("reschedule_failed_post", {"post_id": rid, "publish_at": "2031-08-01T09:15"})
            rs = json.loads(txt(r)) if not r.is_error else {}
            check("failed post moved to the new time and back to pending", not r.is_error and rs["publish_at_local"] == "2031-08-01T09:15" and rs["targets"][0]["status"] == "pending" and rs["targets"][0]["attempts"] == 0 and not rs["targets"][0]["error"], txt(r))
            httpx.post("http://127.0.0.1:9001/_flags", json={"reject_trial": False})
            r = await call("reschedule_failed_post", {"post_id": rid, "publish_at": "now"})
            check("a pending post is not a failed one", r.is_error, txt(r))
            httpx.post("http://127.0.0.1:9001/_flags", json={"reject_trial": False})
            r = await call("cancel_post", {"post_id": now_id})
            check("published post cannot be cancelled", r.is_error, txt(r))
            r = await call("cancel_post", {"post_id": fut["id"]})
            check("pending post is cancelled", not r.is_error and (await call("get_post_status", {"post_id": fut["id"]})).is_error)
            r = await call("get_insights", {"channel": "Alien Music Lab", "refresh": True})
            check("get_insights returns posts from all three platforms", not r.is_error and {p["platform"] for p in json.loads(txt(r))["posts"]} == {"facebook", "instagram", "youtube"} and "PT1" not in txt(r), txt(r)[:300])
            r = await call("get_insights", {"channel": "Nope"})
            check("get_insights refuses an unknown channel", r.is_error)
            r = await call("get_post_status", {"post_id": 999999})
            check("missing post is a tool error", r.is_error)
asyncio.run(main())

url2 = c.post("/api/mcp-secret").json()["url"]
check("new connector address revokes the old one", anon.post(path, json=init).status_code == 404 and anon.post(url2.replace(B, ""), json=init).status_code == 200)
print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASSED"); sys.exit(1 if fails else 0)
