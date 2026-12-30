"""End-to-end check against the mock APIs: auth, connect, schedule, publish, failure, cleanup."""
import io, sys, time
import httpx
from PIL import Image

B = "http://127.0.0.1:8080"
c = httpx.Client(base_url=B, follow_redirects=True, timeout=60)
fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond: fails.append(name)

def png(color, mode="RGBA"):
    b = io.BytesIO(); Image.new(mode, (1080, 1350), color).save(b, "PNG"); return b.getvalue()

check("unauthenticated API is rejected", c.get("/api/accounts").status_code == 401)
check("state says setup needed", c.get("/api/state").json()["setup_needed"] is True)
check("short password rejected", c.post("/api/setup", json={"password": "123"}).status_code == 400)
check("setup works", c.post("/api/setup", json={"password": "correct-horse-1"}).status_code == 200)
check("second setup blocked", c.post("/api/setup", json={"password": "another-pass-1"}).status_code == 403)
c.post("/api/logout")
check("wrong password rejected", c.post("/api/login", json={"password": "nope-nope-nope"}).status_code == 401)
check("login works", c.post("/api/login", json={"password": "correct-horse-1"}).status_code == 200)

r = c.get("/auth/meta/start")
check("meta connect without app keys is refused", "err=" in str(r.url), str(r.url))
c.post("/api/settings", json={"meta_app_id": "APP", "meta_app_secret": "SEC", "google_client_id": "GID", "google_client_secret": "GSEC"})
s = c.get("/api/settings").json()
check("secrets are not returned", "meta_app_secret" not in s and s["meta_app_secret_set"] is True)
r = c.get("/auth/meta/start"); check("meta connect", "ok=" in str(r.url), str(r.url))
r = c.get("/auth/google/start"); check("google connect", "ok=" in str(r.url), str(r.url))
r = c.get("/auth/meta/callback", params={"code": "X", "state": "forged"})
check("forged oauth state refused", "err=" in str(r.url))
accs = c.get("/api/accounts").json()
check("4 accounts stored (2 FB, 1 IG, 1 YT)", sorted(a["platform"] for a in accs) == ["facebook", "facebook", "instagram", "youtube"], str(accs))
check("tokens never leave the server", all("token" not in a for a in accs))
ig = next(a for a in accs if a["platform"] == "instagram")
check("instagram inherits the page's brand", ig["brand"] == "Alien Music Lab")
yt = next(a for a in accs if a["platform"] == "youtube")
c.patch(f"/api/accounts/{yt['id']}", json={"brand": "Alien Music Lab"})
fb = next(a for a in accs if a["external_id"] == "P1")
bad = next(a for a in accs if a["external_id"] == "PBAD")

# validation
r = c.post("/api/posts", data={"account_ids": f"{yt['id']}", "scheduled_at": "now", "caption": "x"}, files=[("files", ("a.png", png("red"), "image/png"))])
check("images to YouTube rejected", r.status_code == 400, r.text)
r = c.post("/api/posts", data={"account_ids": f"{fb['id']}", "scheduled_at": "now"}, files=[("files", ("a.png", png("red"), "image/png")), ("files", ("v.mp4", b"0" * 5000, "video/mp4"))])
check("mixed image+video rejected", r.status_code == 400, r.text)
r = c.post("/api/posts", data={"account_ids": f"{fb['id']}", "scheduled_at": "now"}, files=[("files", ("a.txt", b"hi", "text/plain"))])
check("unsupported file rejected", r.status_code == 400, r.text)
r = c.post("/api/posts", data={"account_ids": f"{fb['id']}", "scheduled_at": "now", "urls": "http://127.0.0.1:9001/_dump"})
check("non-media URL rejected", r.status_code == 400, r.text)
import pathlib
left = [p for p in pathlib.Path("tests/.tmp/media").iterdir()]
check("rejected posts leave no files behind", left == [], str(left))

# carousel -> FB + IG, published now
r = c.post("/api/posts", data={"account_ids": f"{fb['id']},{ig['id']}", "scheduled_at": "now", "caption": "עובדה יומית"},
           files=[("files", (f"{i}.png", png(col), "image/png")) for i, col in enumerate(["red", "green", "blue"])])
check("carousel accepted", r.status_code == 200, r.text); car = r.json().get("id")
# video -> FB + IG + YT
r = c.post("/api/posts", data={"account_ids": f"{fb['id']},{ig['id']},{yt['id']}", "scheduled_at": "now", "caption": "סרטון חדש\nשורה שנייה", "yt_title": "My Short"},
           files=[("files", ("clip.mp4", b"\x00" * 300_000, "video/mp4"))])
check("video accepted", r.status_code == 200, r.text); vid = r.json().get("id")
# future post: must NOT publish
r = c.post("/api/posts", data={"account_ids": f"{fb['id']}", "scheduled_at": "2031-01-05T18:30", "caption": "future"}, files=[("files", ("a.jpg", png("white", "RGB"), "image/png"))])
fut = r.json().get("id")
# failing page
r = c.post("/api/posts", data={"account_ids": f"{bad['id']}", "scheduled_at": "now", "caption": "will fail"}, files=[("files", ("a.png", png("black"), "image/png"))])
badpost = r.json().get("id")

thumb = next(p for p in c.get("/api/posts").json() if p["id"] == fut)["thumb"]
anon = httpx.Client(base_url=B)
r = anon.get(thumb); check("media URL is publicly fetchable as JPEG", r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff", r.headers.get("content-type", ""))
r = anon.get(thumb, headers={"Range": "bytes=0-9"}); check("media supports Range requests", r.status_code == 206 and len(r.content) == 10, str(r.status_code))
check("path tricks get 404", anon.get("/m/" + "a" * 32 + "/..%2f..%2fpublisher.db").status_code == 404 and anon.get("/m/zz/0.jpg").status_code == 404)

time.sleep(9)
posts = {p["id"]: p for p in c.get("/api/posts").json()}
st = lambda pid: sorted((t["platform"], t["status"]) for t in posts[pid]["targets"])
check("carousel published to FB + IG", st(car) == [("facebook", "published"), ("instagram", "published")], str(posts[car]["targets"]))
check("video published to FB + IG + YT", st(vid) == [("facebook", "published"), ("instagram", "published"), ("youtube", "published")], str(posts[vid]["targets"]))
check("future post still pending", st(fut) == [("facebook", "pending")])
t = posts[badpost]["targets"][0]
check("failure is recorded with reason and queued for retry", t["status"] == "pending" and t["attempts"] == 1 and "Page is restricted" in (t["error"] or ""), str(t))
check("published media deleted, pending media kept", posts[car]["thumb"] is None and posts[fut]["thumb"] is not None)
urls = [t["result_url"] for t in posts[vid]["targets"]]
check("result links recorded", any("youtu.be/YTVID" in u for u in urls) and any("facebook.com/reel/" in u for u in urls) and any("instagram.com/p/" in u for u in urls), str(urls))

d = httpx.get("http://127.0.0.1:9001/_dump").json()
log = d["log"]
ig_calls = [x for x in log if x[0] == "IG1"]
check("IG carousel: 3 children + CAROUSEL container + publish", sum(1 for x in ig_calls if x[2].get("is_carousel_item") == "true") == 3 and any(x[2].get("media_type") == "CAROUSEL" and x[2]["children"].count(",") == 2 for x in ig_calls))
check("IG reel container created", any(x[2].get("media_type") == "REELS" and x[2]["caption"].startswith("סרטון") for x in ig_calls))
check("FB multi-photo post has 3 attachments", any(x[0] == "P1" and x[1] == "feed" and len([k for k in x[2] if k.startswith("attached_media")]) == 3 for x in log))
check("FB reel start/upload/finish", [x[2].get("upload_phase") for x in log if x[1] == "video_reels"] == ["start", "finish"] and any(x[0] == "rupload" and x[2]["auth"] == "OAuth " for x in log))
yts = [x for x in log if x[0] == "youtube"]
check("YouTube upload: title, public, full file", yts[0][2] == {"title": "My Short", "privacy": "public", "len": "300000"} and yts[1][2]["bytes"] == 300000, str(yts))
check("Meta fetched every media URL successfully", d["fetched"] and all(s in (200, 206) for _, s, _ in d["fetched"]), str(d["fetched"][:3]))

r = c.post("/api/posts", data={"account_ids": f"{fb['id']}", "scheduled_at": "2031-03-01T10:00", "caption": "keep"}, files=[("files", ("k.png", png("orange"), "image/png"))])
thumb_keep = next(p for p in c.get("/api/posts").json() if p["id"] == r.json()["id"])["thumb"]
# video with a cover image -> FB + IG + YT
dump = lambda: httpx.get("http://127.0.0.1:9001/_dump").json()
flag0 = lambda **kw: httpx.post("http://127.0.0.1:9001/_flags", json=kw)
all3 = f"{fb['id']},{ig['id']},{yt['id']}"
clip = lambda: ("files", ("clip.mp4", b"\x00" * 300_000, "video/mp4"))
r = c.post("/api/posts", data={"account_ids": f"{fb['id']},{ig['id']}", "scheduled_at": "now", "caption": "x"},
           files=[("files", ("a.png", png("red"), "image/png")), ("cover", ("cover.png", png("purple"), "image/png"))])
check("cover on an image post rejected", r.status_code == 400, r.text)
r = c.post("/api/posts", data={"account_ids": all3, "scheduled_at": "now", "caption": "x", "yt_title": "t"}, files=[clip(), ("cover", ("cover.txt", b"not an image", "text/plain"))])
check("cover that is not an image rejected", r.status_code == 400, r.text)
r = c.post("/api/posts", data={"account_ids": all3, "scheduled_at": "now", "caption": "x", "yt_title": "t"}, files=[clip(), ("cover", ("cover.png", b"broken", "image/png"))])
check("broken cover image rejected", r.status_code == 400, r.text)
r = c.post("/api/posts", data={"account_ids": all3, "scheduled_at": "2031-04-01T10:00", "caption": "cover later", "yt_title": "Later"}, files=[clip(), ("cover", ("cover.png", png("purple"), "image/png"))])
later = next(p for p in c.get("/api/posts").json() if p["id"] == r.json()["id"])
check("pending video shows its cover on the board", later["options"].get("cover") == "999.jpg" and later["thumb"].endswith("/999.jpg") and anon.get(later["thumb"]).content[:3] == b"\xff\xd8\xff", str(later))
n_before = len(dump()["log"])
r = c.post("/api/posts", data={"account_ids": all3, "scheduled_at": "now", "caption": "with cover", "yt_title": "Cover Short"}, files=[clip(), ("cover", ("cover.png", png("purple"), "image/png"))])
check("video with cover accepted", r.status_code == 200, r.text); cov = r.json().get("id")
time.sleep(9)
posts = {p["id"]: p for p in c.get("/api/posts").json()}
check("video with cover published everywhere, no notes", st(cov) == [("facebook", "published"), ("instagram", "published"), ("youtube", "published")] and all(not t["error"] for t in posts[cov]["targets"]), str(posts[cov]["targets"]))
d = dump(); new = d["log"][n_before:]
igc = [x[2] for x in new if x[0] == "IG1" and x[2].get("media_type") == "REELS"]
check("Instagram reel container carries cover_url", len(igc) == 1 and igc[0].get("cover_url", "").endswith("/999.jpg"), str(igc))
check("Instagram could fetch the cover", any(u.endswith("/999.jpg") and s in (200, 206) for u, s, _ in d["fetched"]))
th = [x for x in new if x[1] == "thumbnails"]
check("Facebook thumbnail set once, preferred, as JPEG, on the reel's video id", len(th) == 1 and th[0][2].get("is_preferred") == "true" and th[0][2]["source"]["jpeg"] and th[0][0] in posts[cov]["targets"][[t["platform"] for t in posts[cov]["targets"]].index("facebook")]["result_url"], str(th))
yth = [x[2] for x in new if x[0] == "youtube" and x[1] == "thumb"]
proc = [x[2] for x in new if x[0] == "youtube" and x[1] == "processing"]
check("YouTube thumbnail set after processing finished", len(yth) == 1 and yth[0]["videoId"] == "YTVID" and yth[0]["jpeg"] and yth[0]["type"] == "image/jpeg" and yth[0]["auth"] == "Bearer " and len(proc) == 2, str(yth) + str(proc))
check("posts without a cover never touched thumbnails", not any(x[1] in ("thumbnails", "thumb") for x in d["log"][:n_before]) and not any("cover_url" in x[2] for x in d["log"][:n_before] if isinstance(x[2], dict)))
# platforms refusing the cover: the video stays published once, with a note
flag0(reject_thumb=True, reject_yt_thumb=True); n_before = len(dump()["log"])
r = c.post("/api/posts", data={"account_ids": f"{fb['id']},{yt['id']}", "scheduled_at": "now", "caption": "cover refused", "yt_title": "Refused"}, files=[clip(), ("cover", ("cover.png", png("purple"), "image/png"))])
ref = r.json().get("id"); time.sleep(9)
posts = {p["id"]: p for p in c.get("/api/posts").json()}
new = dump()["log"][n_before:]
check("refused cover: video published, note explains, no retry", st(ref) == [("facebook", "published"), ("youtube", "published")] and all("קאבר" in (t["error"] or "") and t["attempts"] == 0 and t["result_url"] for t in posts[ref]["targets"]), str(posts[ref]["targets"]))
check("refused cover: uploaded exactly once per platform", [x[2].get("upload_phase") for x in new if x[1] == "video_reels"] == ["start", "finish"] and sum(1 for x in new if x[0] == "youtube" and x[1] == "put") == 1, str(new))
flag0(reject_thumb=False, reject_yt_thumb=False, reject_cover=True)
r = c.post("/api/posts", data={"account_ids": f"{ig['id']}", "scheduled_at": "now", "caption": "ig cover refused"}, files=[clip(), ("cover", ("cover.png", png("purple"), "image/png"))])
igref = r.json().get("id"); time.sleep(5)
t = next(p for p in c.get("/api/posts").json() if p["id"] == igref)["targets"][0]
check("Instagram refusing the cover fails the target instead of posting without it", t["status"] == "pending" and t["attempts"] == 1 and "cover" in (t["error"] or "") and not t["result_url"], str(t))
flag0(reject_cover=False)
c.delete(f"/api/posts/{igref}"); c.delete(f"/api/posts/{later['id']}")

# edit + delete
check("reschedule pending post", c.patch(f"/api/posts/{fut}", json={"scheduled_at": "2031-02-01T09:00"}).status_code == 200)
p = next(p for p in c.get("/api/posts").json() if p["id"] == fut)
check("time stored as UTC of Israel time (09:00 IST = 07:00Z)", p["scheduled_at"] == "2031-02-01T07:00:00Z", p["scheduled_at"])
check("editing a published post refused", c.patch(f"/api/posts/{car}", json={"caption": "x"}).status_code == 400)
check("retry refused for non-failed target", c.post(f"/api/targets/{posts[car]['targets'][0]['id']}/retry").status_code == 400)
check("delete post", c.delete(f"/api/posts/{fut}").status_code == 200 and anon.get(thumb).status_code == 404)
check("index and legal pages served", all(anon.get(p).status_code == 200 for p in ("/", "/studio", "/assets/hero.webp", "/privacy", "/terms", "/health")))
# insights
check("insights need a login", anon.get("/api/insights", params={"brand": "Alien Music Lab"}).status_code == 401)
flag0(deny_insights=True)
d = c.get("/api/insights", params={"brand": "Alien Music Lab"}).json()
errs = {a["platform"]: a["error"] for a in d["accounts"]}
check("missing Meta permission is explained, YouTube still works", "חבר מחדש" in (errs["instagram"] or "") and "חבר מחדש" in (errs["facebook"] or "") and errs["youtube"] is None, str(errs))
check("posts are listed even without the permission, with empty numbers not zeros", next(p for p in d["posts"] if p["media_id"] == "M1")["views"] is None)
flag0(deny_insights=False)
check("cache is used until a refresh", next(p for p in c.get("/api/insights", params={"brand": "Alien Music Lab"}).json()["posts"] if p["media_id"] == "M1")["views"] is None)
d = c.get("/api/insights", params={"brand": "alien music lab", "refresh": 1}).json(); by = {p["media_id"]: p for p in d["posts"]}
check("old posts are left out, reel not counted twice", sorted(by) == ["M1", "M2", "P1_2", "R1", "V2"], str(sorted(by)))
check("instagram reel numbers", [by["M1"][k] for k in ("views", "reach", "likes", "comments", "shares", "saves", "avg_watch_s", "skip_pct")] == [113, 98, 3, 1, 0, 2, 4.1, 58.2], str(by["M1"]))
check("carousel has no reel metrics", by["M2"]["kind"] == "carousel" and by["M2"]["skip_pct"] is None and by["M2"]["reach"] == 98, str(by["M2"]))
check("facebook reel and post numbers", [by["R1"][k] for k in ("views", "likes", "comments", "shares", "avg_watch_s")] == [232, 3, 0, 4, 2.4] and [by["P1_2"][k] for k in ("views", "reach", "likes", "shares")] == [10, 9, 1, 2], str(by["R1"]) + str(by["P1_2"]))
check("youtube counters, missing likes stay empty", by["V2"]["views"] == 52 and by["V2"]["likes"] is None, str(by["V2"]))
check("errors cleared after success", all(a["error"] is None for a in d["accounts"]), str(d["accounts"]))
flag0(deny_insights=True)
d = c.get("/api/insights", params={"brand": "Alien Music Lab", "refresh": 1}).json()
check("a failed refresh keeps the last known numbers", next(p for p in d["posts"] if p["media_id"] == "M1")["views"] == 113)
flag0(deny_insights=False)
noredir = httpx.Client(base_url=B, cookies=c.cookies)
check("insights permissions are asked for only by their own button", "read_insights" in noredir.get("/auth/meta/start?insights=1").headers["location"] and "insights" not in noredir.get("/auth/meta/start").headers["location"])
# automation API
api = httpx.Client(base_url=B, timeout=60)
check("automation API refuses without a token", api.get("/api/v1/accounts").status_code == 401 and api.post("/api/v1/posts", json={}).status_code == 401)
check("session cookie alone does not open the automation API", c.get("/api/v1/accounts").status_code == 401)
tok = c.post("/api/token").json()["token"]
H = {"Authorization": "Bearer " + tok}
check("wrong token refused", api.get("/api/v1/accounts", headers={"Authorization": "Bearer sp_wrong"}).status_code == 401)
check("token lists accounts without secrets", api.get("/api/v1/accounts", headers=H).status_code == 200 and all("token" not in a for a in api.get("/api/v1/accounts", headers=H).json()))
r = api.post("/api/v1/posts", headers=H, json={"targets": [{"brand": "alien music lab", "platform": "instagram"}, {"brand": "Nope", "platform": "instagram"}], "media_urls": [B + thumb_keep], "caption": "x"})
check("unknown target rejects the whole post", r.status_code == 400 and "Nope" in r.text, r.text)
r = api.post("/api/v1/posts", headers=H, json={"targets": [{"brand": "alien music lab", "platform": "instagram"}], "media_urls": ["http://127.0.0.1:9001/sample.mp4"], "cover_url": B + thumb_keep, "caption": "api cover", "scheduled_at": "2031-05-01T10:00"})
check("API accepts cover_url for a video", r.status_code == 200 and r.json()["options"].get("cover") == "999.jpg", r.text)
r = api.post("/api/v1/posts", headers=H, json={"targets": [{"brand": "alien music lab", "platform": "instagram"}], "media_urls": [B + thumb_keep], "cover_url": B + thumb_keep, "caption": "x", "scheduled_at": "2031-05-01T10:00"})
check("API refuses cover_url on an image post", r.status_code == 400, r.text)
r = api.post("/api/v1/posts", headers=H, json={"targets": [{"brand": "alien music lab", "platform": "instagram"}, {"brand": "Alien Music Lab", "platform": "facebook"}], "media_urls": [B + thumb_keep], "caption": "from a scheduled task", "scheduled_at": "now"})
check("API post accepted", r.status_code == 200 and len(r.json()["targets"]) == 2, r.text)
pid = r.json()["id"]; time.sleep(6)
stt = api.get(f"/api/v1/posts/{pid}", headers=H).json()
check("API post published and status readable", sorted((x["platform"], x["status"]) for x in stt["targets"]) == [("facebook", "published"), ("instagram", "published")] and all(x["result_url"] for x in stt["targets"]), str(stt))
tok2 = c.post("/api/token").json()["token"]
check("new token revokes the old one", api.get("/api/v1/accounts", headers=H).status_code == 401 and api.get("/api/v1/accounts", headers={"Authorization": "Bearer " + tok2}).status_code == 200)
# owner sign-in with Google
flag = lambda **kw: httpx.post("http://127.0.0.1:9001/_flags", json=kw)
g = httpx.Client(base_url=B, follow_redirects=True, timeout=60)
check("home page is the public site, board is not on it", "Real" in g.get("/").text and "gateForm" not in g.get("/").text)
check("state offers google sign-in", g.get("/api/state").json()["google_login"] is True)
flag(login_email="someone.else@example.com")
r = g.get("/auth/login"); check("another google account is refused", "signin=denied" in str(r.url) and g.get("/api/accounts").status_code == 401, str(r.url))
flag(login_email="Owner@Example.com", email_verified=False)
r = g.get("/auth/login"); check("unverified email is refused", "signin=failed" in str(r.url) and g.get("/api/accounts").status_code == 401, str(r.url))
flag(email_verified=True)
r = g.get("/auth/google/callback", params={"code": "X", "state": "forged"})
check("login callback with forged state gives no session", r.status_code == 401 and g.get("/api/accounts").status_code == 401, str(r.status_code))
r = g.get("/auth/login"); check("owner signs in and lands on the board", str(r.url).endswith("/studio") and g.get("/api/accounts").status_code == 200, str(r.url))
r = g.get("/auth/google/start"); check("youtube connect still works on the shared callback", "/studio?" in str(r.url) and "ok=" in str(r.url), str(r.url))
g.post("/api/logout"); check("logout ends the session", g.get("/api/accounts").status_code == 401)

print("\nFAILED: " + ", ".join(fails) if fails else "\nALL PASSED")
sys.exit(1 if fails else 0)
