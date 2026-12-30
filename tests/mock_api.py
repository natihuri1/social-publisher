"""Stand-in for the Meta Graph API and Google APIs, used only by tests/run_flow.py."""
import itertools, json
import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

seq = itertools.count(1000)
LOG = []          # every publishing call, for assertions
FLAGS = {}        # switches the tests flip to simulate platform refusals
FETCHED = []      # media URLs the mock pulled, proving they are publicly reachable

async def fetch(url):
    async with httpx.AsyncClient() as c:
        r = await c.get(url, headers={"Range": "bytes=0-3"})
        FETCHED.append((url, r.status_code, len(r.content)))
        return r.status_code in (200, 206)

async def form(request):
    out = {}
    for k, v in (await request.form()).items():
        if hasattr(v, "read"):  # an uploaded file: keep what the tests need, in a JSON-friendly shape
            data = await v.read()
            v = {"file": v.filename, "type": v.content_type, "bytes": len(data), "jpeg": data[:3] == b"\xff\xd8\xff"}
        out[k] = v
    return out

async def dialog(request):
    q = request.query_params
    return RedirectResponse(f"{q['redirect_uri']}?code=CODE&state={q['state']}")

async def oauth_token(request):
    return JSONResponse({"access_token": "TOKEN"})

async def me_accounts(request):
    return JSONResponse({"data": [
        {"id": "P1", "name": "Alien Music Lab", "access_token": "PT1", "instagram_business_account": {"id": "IG1", "username": "alien_music_lab"}},
        {"id": "PBAD", "name": "Broken Page", "access_token": "PT2"},
    ]})

async def node_post(request):
    node, edge = request.path_params["node"], request.path_params["edge"]
    f = await form(request)
    LOG.append((node, edge, {k: v for k, v in f.items() if k != "access_token"}))
    if node == "PBAD":
        return JSONResponse({"error": {"message": "Page is restricted", "code": 200}}, status_code=400)
    if FLAGS.get("reject_trial") and "trial_params" in f:
        return JSONResponse({"error": {"message": "Trial reels are not available for this account", "code": 100}}, status_code=400)
    if FLAGS.get("reject_cover") and "cover_url" in f:
        return JSONResponse({"error": {"message": "The cover image could not be used", "code": 2207052}}, status_code=400)
    for key in ("url", "image_url", "video_url", "file_url", "cover_url"):
        if key in f and not await fetch(f[key]):
            return JSONResponse({"error": {"message": f"cannot fetch {key}", "code": 9004}}, status_code=400)
    if edge == "thumbnails":
        if FLAGS.get("reject_thumb"):
            return JSONResponse({"error": {"message": "(#200) Requires pages_manage_engagement permission", "code": 200}}, status_code=403)
        return JSONResponse({"success": True})
    n = str(next(seq))
    if edge == "video_reels":
        if f.get("upload_phase") == "start":
            return JSONResponse({"video_id": n, "upload_url": f"http://127.0.0.1:9001/rupload/{n}"})
        return JSONResponse({"success": True})
    if edge == "photos":
        return JSONResponse({"id": n, "post_id": f"{node}_{n}"})
    return JSONResponse({"id": n})

async def rupload(request):
    ok = await fetch(request.headers["file_url"])
    LOG.append(("rupload", request.path_params["vid"], {"auth": request.headers.get("authorization", "")[:6]}))
    return JSONResponse({"success": ok})

async def edge_get(request):
    node, edge, q = request.path_params["node"], request.path_params["edge"], request.query_params
    old = "2020-01-01T10:00:00+0000"
    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    deny = JSONResponse({"error": {"message": "(#10) Application does not have permission for this action", "code": 10}}, status_code=403)
    vals = lambda d: JSONResponse({"data": [{"name": k, "values": [{"value": v}]} for k, v in d.items()]})
    if edge == "media":
        return JSONResponse({"data": [
            {"id": "M1", "caption": "Reel one", "media_type": "VIDEO", "media_product_type": "REELS", "permalink": "https://www.instagram.com/reel/M1/", "timestamp": now, "like_count": 3, "comments_count": 1},
            {"id": "M2", "caption": "Carousel", "media_type": "CAROUSEL_ALBUM", "media_product_type": "FEED", "permalink": "https://www.instagram.com/p/M2/", "timestamp": now, "like_count": 0, "comments_count": 0},
            {"id": "M3", "media_type": "IMAGE", "media_product_type": "FEED", "timestamp": old}]})
    if edge == "video_reels":
        return JSONResponse({"data": [{"id": "R1", "description": "FB reel", "created_time": now, "permalink_url": "/reel/R1/"}]})
    if edge == "posts":
        return JSONResponse({"data": [
            {"id": "P1_1", "message": "FB reel", "created_time": now, "permalink_url": "https://www.facebook.com/reel/R1/"},
            {"id": "P1_2", "message": "FB album", "created_time": now, "permalink_url": "https://www.facebook.com/P1_2", "shares": {"count": 2}}]})
    if FLAGS.get("deny_insights"):
        return deny
    if edge == "video_insights":
        return vals({"fb_reels_total_plays": 232, "post_video_avg_time_watched": 2400, "post_video_likes_by_reaction_type": {"REACTION_LIKE": 2, "REACTION_LOVE": 1}, "post_video_social_actions": {"SHARE": 4}})
    if edge == "insights":
        asked = q["metric"].split(",")
        if "reels_skip_rate" in asked and (len(asked) > 1 or FLAGS.get("no_skip")):
            return JSONResponse({"error": {"message": "unsupported metric", "code": 100}}, status_code=400)
        known = {"reach": 98, "views": 113, "saved": 2, "shares": 0, "ig_reels_avg_watch_time": 4100, "reels_skip_rate": 58.2,
                 "post_media_view": 10, "post_total_media_view_unique": 9, "post_reactions_by_type_total": {"like": 1}}
        return vals({k: known[k] for k in asked})
    return JSONResponse({"data": []})

async def node_get(request):
    fields = request.query_params.get("fields", "")
    if "status_code" in fields:
        return JSONResponse({"status_code": "FINISHED"})
    if "permalink" in fields:
        return JSONResponse({"permalink": f"https://www.instagram.com/p/{request.path_params['node']}/"})
    return JSONResponse({"status": {"video_status": "ready"}})

async def g_token(request):
    f = await form(request)
    if f.get("grant_type") == "authorization_code":
        return JSONResponse({"access_token": "GA", "refresh_token": "GR"})
    return JSONResponse({"access_token": "GA2"})

async def g_userinfo(request):
    return JSONResponse({"email": FLAGS.get("login_email", "Owner@Example.com"), "email_verified": FLAGS.get("email_verified", True)})

async def yt_channels(request):
    if "contentDetails" in request.query_params.get("part", ""):
        return JSONResponse({"items": [{"id": "CH1", "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
    return JSONResponse({"items": [{"id": "CH1", "snippet": {"title": "Alien Music Lab TV"}}]})

async def yt_playlist(request):
    return JSONResponse({"items": [{"contentDetails": {"videoId": "V1", "videoPublishedAt": "2020-01-01T00:00:00Z"}}, {"contentDetails": {"videoId": "V2"}}]})

async def yt_start(request):
    body = await request.json()
    entry = {"title": body["snippet"]["title"], "privacy": body["status"]["privacyStatus"], "len": request.headers.get("x-upload-content-length")}
    if "tags" in body["snippet"]: entry["tags"] = body["snippet"]["tags"]
    if body["snippet"].get("categoryId") != "22": entry["category"] = body["snippet"]["categoryId"]
    LOG.append(("youtube", "start", entry))
    return Response(status_code=200, headers={"Location": "http://127.0.0.1:9001/ytput"})

async def yt_put(request):
    data = await request.body()
    LOG.append(("youtube", "put", {"bytes": len(data)}))
    return JSONResponse({"id": "YTVID", "status": {"privacyStatus": "public"}})

async def yt_videos(request):
    # The first check of each video says "processing", the next one "succeeded".
    vid = request.query_params.get("id")
    if "statistics" in request.query_params.get("part", ""):
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return JSONResponse({"items": [
            {"id": "V1", "snippet": {"title": "old", "publishedAt": "2020-01-01T00:00:00Z"}, "statistics": {"viewCount": "5"}},
            {"id": "V2", "snippet": {"title": "Guess the song", "publishedAt": now}, "statistics": {"viewCount": "52", "commentCount": "0"}}]})
    seen = FLAGS.setdefault("_yt_seen", {})
    seen[vid] = seen.get(vid, 0) + 1
    LOG.append(("youtube", "processing", {"id": vid, "n": seen[vid]}))
    return JSONResponse({"items": [{"id": vid, "processingDetails": {"processingStatus": "succeeded" if seen[vid] % 2 == 0 else "processing"}}]})

async def yt_thumb(request):
    data = await request.body()
    if FLAGS.get("reject_yt_thumb"):
        return JSONResponse({"error": {"message": "The authenticated user doesn't have permissions to upload and set custom video thumbnails.", "code": 403}}, status_code=403)
    LOG.append(("youtube", "thumb", {"videoId": request.query_params.get("videoId"), "bytes": len(data), "jpeg": data[:3] == b"\xff\xd8\xff", "type": request.headers.get("content-type"), "auth": request.headers.get("authorization", "")[:7]}))
    return JSONResponse({"kind": "youtube#thumbnailSetResponse", "items": [{}]})

async def flags(request):
    FLAGS.update(await request.json()); return JSONResponse(FLAGS)

async def sample_video(request):
    return Response(b"\x00" * 20000, media_type="video/mp4")

async def dump(request):
    return JSONResponse({"log": LOG, "fetched": FETCHED})

app = Starlette(routes=[
    Route("/dialog", dialog), Route("/gdialog", dialog),
    Route("/v25.0/oauth/access_token", oauth_token),
    Route("/v25.0/me/accounts", me_accounts),
    Route("/rupload/{vid}", rupload, methods=["POST"]),
    Route("/gtoken", g_token, methods=["POST"]),
    Route("/yt/channels", yt_channels), Route("/guserinfo", g_userinfo),
    Route("/yt/playlistItems", yt_playlist), Route("/yt/videos", yt_videos), Route("/ytthumb", yt_thumb, methods=["POST"]),
    Route("/ytstart", yt_start, methods=["POST"]),
    Route("/ytput", yt_put, methods=["PUT"]),
    Route("/_dump", dump), Route("/_flags", flags, methods=["POST"]), Route("/sample.mp4", sample_video),
    Route("/v25.0/{node}/{edge}", node_post, methods=["POST"]),
    Route("/v25.0/{node}/{edge}", edge_get, methods=["GET"]),
    Route("/v25.0/{node}", node_get),
])
