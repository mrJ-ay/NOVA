import os
from uuid import uuid4
from urllib.parse import quote

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="NOVA API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "apikey"],
)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
ONEID_API_URL = os.environ.get("ONEID_API_URL", "https://oneid-ruddy.vercel.app").rstrip("/")
ALLOWED_EXTENSIONS = {".mp4", ".webm", ".mov", ".mkv", ".avi"}
VIDEO_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB per chunk for fast Neon writes without OOM

_neon_ready = False
_video_meta_cache: dict[str, tuple[str, int, list[tuple[int, int, int]]]] = {}


def get_neon_conn():
    if not DATABASE_URL:
        return None
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    global _neon_ready
    if not _neon_ready:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS nova_oneid_links (
                    oneid_user_id TEXT PRIMARY KEY,
                    legacy_supabase_user_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS nova_videos (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    storage_path TEXT,
                    user_id TEXT,
                    uploader_name TEXT NOT NULL DEFAULT 'NOVA Studio',
                    description TEXT,
                    like_count INTEGER NOT NULL DEFAULT 0,
                    content_type TEXT NOT NULL DEFAULT 'video/mp4',
                    file_size BIGINT NOT NULL DEFAULT 0,
                    video_data BYTEA,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                ALTER TABLE nova_videos ADD COLUMN IF NOT EXISTS file_size BIGINT NOT NULL DEFAULT 0;
                CREATE TABLE IF NOT EXISTS nova_video_chunks (
                    video_id TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    data BYTEA NOT NULL,
                    PRIMARY KEY (video_id, chunk_index)
                );
                CREATE TABLE IF NOT EXISTS nova_video_stats (
                    video_id TEXT PRIMARY KEY,
                    like_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS nova_comments (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    video_id TEXT NOT NULL,
                    nickname TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS nova_follows (
                    target_name TEXT NOT NULL,
                    follower_id TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (target_name, follower_id)
                );
            """)
        conn.commit()
        _neon_ready = True
    return conn

class OneIDCompleteRequest(BaseModel):
    legacy_email: str | None = None
    legacy_password: str | None = None
    create_new: bool = False


def config_headers(token: str | None = None) -> dict[str, str]:
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise HTTPException(status_code=500, detail="Supabase 환경변수가 설정되지 않았습니다.")
    headers = {"apikey": SUPABASE_ANON_KEY}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def raise_upstream(response: httpx.Response) -> None:
    if response.is_error:
        try:
            detail = response.json().get("message") or response.json().get("error") or response.text
        except Exception:
            detail = response.text
        raise HTTPException(status_code=response.status_code, detail=str(detail))


@app.get("/health")
def health():
    return {"status": "ok"}


def _public_base_url(request: Request) -> str:
    base = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https" and base.startswith("http://"):
        base = "https://" + base[7:]
    return base


@app.get("/api/videos")
async def list_videos(request: Request):
    neon = get_neon_conn()
    if neon:
        base = _public_base_url(request)
        with neon, neon.cursor() as cur:
            cur.execute("""
                SELECT v.id, v.title, v.storage_path, v.created_at,
                       COALESCE(s.like_count, v.like_count, 0) AS like_count,
                       v.uploader_name, v.description
                FROM nova_videos v
                LEFT JOIN nova_video_stats s ON s.video_id = v.id
                ORDER BY v.created_at DESC
            """)
            rows = cur.fetchall()
        videos = []
        for r in rows:
            v = dict(r)
            v["created_at"] = v["created_at"].isoformat() if v.get("created_at") else None
            v["url"] = f"{base}/api/videos/{v['id']}/stream"
            videos.append(v)
        return videos

    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return []
    headers = config_headers()
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{SUPABASE_URL}/rest/v1/videos",
                headers=headers,
                params={"select": "id,title,storage_path,created_at,like_count,uploader_name,description", "order": "created_at.desc"},
            )
            if response.is_error:
                response = await client.get(
                    f"{SUPABASE_URL}/rest/v1/videos",
                    headers=headers,
                    params={"select": "id,title,storage_path,created_at", "order": "created_at.desc"},
                )
        raise_upstream(response)
    except httpx.HTTPError:
        return []
    videos = response.json()
    for video in videos:
        path = quote(video["storage_path"], safe="/")
        video["url"] = f"{SUPABASE_URL}/storage/v1/object/public/videos/{path}"
        video.setdefault("like_count", 0)
        video.setdefault("uploader_name", "NOVA Studio")
    return videos


@app.get("/api/videos/{video_id}")
async def get_video(video_id: str, request: Request):
    neon = get_neon_conn()
    if neon:
        base = _public_base_url(request)
        with neon, neon.cursor() as cur:
            cur.execute("""
                SELECT v.id, v.title, v.storage_path, v.created_at,
                       COALESCE(s.like_count, v.like_count, 0) AS like_count,
                       v.uploader_name, v.description
                FROM nova_videos v
                LEFT JOIN nova_video_stats s ON s.video_id = v.id
                WHERE v.id = %s
                LIMIT 1
            """, (video_id,))
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")
        v = dict(row)
        v["created_at"] = v["created_at"].isoformat() if v.get("created_at") else None
        v["url"] = f"{base}/api/videos/{v['id']}/stream"
        return v

    headers = config_headers()
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{SUPABASE_URL}/rest/v1/videos",
                headers=headers,
                params={"select": "id,title,storage_path,created_at,like_count,uploader_name,description", "id": f"eq.{video_id}", "limit": "1"},
            )
            if response.is_error:
                response = await client.get(
                    f"{SUPABASE_URL}/rest/v1/videos",
                    headers=headers,
                    params={"select": "id,title,storage_path", "id": f"eq.{video_id}", "limit": "1"},
                )
        raise_upstream(response)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="영상 저장소 서버에 연결할 수 없습니다.") from exc
    rows = response.json()
    if not rows:
        raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")
    video = rows[0]
    path = quote(video["storage_path"], safe="/")
    video["url"] = f"{SUPABASE_URL}/storage/v1/object/public/videos/{path}"
    video.setdefault("like_count", 0)
    video.setdefault("uploader_name", "NOVA Studio")
    return video


@app.get("/api/videos/{video_id}/stream")
async def stream_video(video_id: str, request: Request):
    neon = get_neon_conn()
    if not neon:
        raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")

    range_header = request.headers.get("range")
    cached = _video_meta_cache.get(video_id)

    if cached is None:
        with neon.cursor() as cur:
            cur.execute("SELECT content_type, file_size, video_data FROM nova_videos WHERE id = %s LIMIT 1", (video_id,))
            row = cur.fetchone()
        if not row:
            neon.close()
            raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")

        content_type = row.get("content_type") or "video/mp4"
        file_size = int(row.get("file_size") or 0)
        if file_size > 0:
            with neon.cursor() as cur:
                cur.execute(
                    "SELECT chunk_index, octet_length(data) AS chunk_len FROM nova_video_chunks WHERE video_id = %s ORDER BY chunk_index",
                    (video_id,),
                )
                chunk_rows = cur.fetchall()
            if not chunk_rows:
                neon.close()
                raise HTTPException(status_code=404, detail="영상 데이터를 찾을 수 없습니다.")
            ranges = []
            offset = 0
            for cr in chunk_rows:
                clen = int(cr["chunk_len"])
                ranges.append((int(cr["chunk_index"]), offset, offset + clen - 1))
                offset += clen
            actual_total = offset
            if actual_total <= 0:
                neon.close()
                raise HTTPException(status_code=404, detail="영상 데이터를 찾을 수 없습니다.")
            _video_meta_cache[video_id] = (content_type, actual_total, ranges)
            cached = _video_meta_cache[video_id]
        else:
            neon.close()
            if row.get("video_data") is None:
                raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")
            data = bytes(row["video_data"])
            total = len(data)
            if range_header and range_header.startswith("bytes="):
                parts = range_header[6:].split("-", 1)
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else total - 1
                end = min(end, total - 1)
                if start > end or start >= total:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
                chunk = data[start : end + 1]
                return Response(
                    content=chunk,
                    status_code=206,
                    media_type=content_type,
                    headers={
                        "Content-Range": f"bytes {start}-{end}/{total}",
                        "Accept-Ranges": "bytes",
                        "Content-Length": str(len(chunk)),
                        "Cache-Control": "public, max-age=3600",
                    },
                )
            return Response(
                content=data,
                media_type=content_type,
                headers={"Accept-Ranges": "bytes", "Content-Length": str(total), "Cache-Control": "public, max-age=3600"},
            )

    content_type, actual_total, ranges = cached
    start = 0
    end = actual_total - 1
    status_code = 200
    if range_header and range_header.startswith("bytes="):
        parts = range_header[6:].split("-", 1)
        start = int(parts[0]) if parts[0] else 0
        end = int(parts[1]) if len(parts) > 1 and parts[1] else min(start + 1024 * 1024 - 1, actual_total - 1)
        end = min(end, actual_total - 1)
        if start > end or start >= actual_total:
            neon.close()
            return Response(status_code=416, headers={"Content-Range": f"bytes */{actual_total}"})
        status_code = 206

    needed = [(idx, cs, ce) for (idx, cs, ce) in ranges if ce >= start and cs <= end]
    content_length = end - start + 1

    def chunk_iterator():
        try:
            with neon.cursor() as cur:
                for idx, cs, _ce in needed:
                    cur.execute(
                        "SELECT data FROM nova_video_chunks WHERE video_id = %s AND chunk_index = %s LIMIT 1",
                        (video_id, idx),
                    )
                    c_row = cur.fetchone()
                    if not c_row:
                        break
                    raw = bytes(c_row["data"])
                    slice_start = max(0, start - cs)
                    slice_end = min(len(raw), end - cs + 1)
                    if slice_start < slice_end:
                        yield raw[slice_start:slice_end]
        finally:
            neon.close()

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "public, max-age=3600",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{actual_total}"
    return StreamingResponse(chunk_iterator(), status_code=status_code, media_type=content_type, headers=headers)


def verify_oneid_access_token(authorization: str | None) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="ONEID 로그인 후 업로드하세요.")
    if not ONEID_API_URL.startswith("https://") and not ONEID_API_URL.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]")):
        raise HTTPException(status_code=500, detail="ONEID_API_URL은 HTTPS 주소여야 합니다.")
    try:
        response = httpx.get(f"{ONEID_API_URL}/api/auth/me", headers={"Authorization": authorization}, timeout=5, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="ONEID 계정을 확인할 수 없습니다.") from exc
    if response.is_redirect:
        raise HTTPException(status_code=502, detail="ONEID API가 예상하지 않은 리디렉션을 반환했습니다.")
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="ONEID 로그인이 만료되었습니다.")
    return response.json()


@app.post("/api/auth/oneid/complete")
async def complete_oneid_login(
    request: OneIDCompleteRequest = OneIDCompleteRequest(),
    authorization: str | None = Header(default=None),
):
    oneid_user = verify_oneid_access_token(authorization)
    oneid_user_id = str(oneid_user.get("id") or "")
    if not oneid_user_id:
        raise HTTPException(status_code=401, detail="ONEID 계정을 확인할 수 없습니다.")

    neon = get_neon_conn()
    if neon:
        with neon, neon.cursor() as cur:
            cur.execute(
                "SELECT legacy_supabase_user_id FROM nova_oneid_links WHERE oneid_user_id = %s LIMIT 1",
                (oneid_user_id,),
            )
            row = cur.fetchone()
            if row:
                return {"message": "ONEID 계정 연결 확인", "legacy_linked": bool(row.get("legacy_supabase_user_id"))}
            cur.execute(
                "INSERT INTO nova_oneid_links (oneid_user_id, legacy_supabase_user_id) VALUES (%s, NULL) ON CONFLICT DO NOTHING",
                (oneid_user_id,),
            )
            neon.commit()
        return {"message": "새 NOVA 계정으로 시작합니다.", "legacy_linked": False}

    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        return {"message": "ONEID 로그인 완료", "legacy_linked": False}

    headers = service_headers()
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            mapping_response = await client.get(
                f"{SUPABASE_URL}/rest/v1/oneid_links",
                headers=headers,
                params={"select": "legacy_supabase_user_id", "oneid_user_id": f"eq.{oneid_user_id}", "limit": "1"},
            )
            raise_upstream(mapping_response)
            mappings = mapping_response.json()
            if mappings:
                return {"message": "ONEID 계정 연결 확인", "legacy_linked": bool(mappings[0].get("legacy_supabase_user_id"))}
            if request.legacy_email and request.legacy_password:
                legacy_response = await client.post(
                    f"{SUPABASE_URL}/auth/v1/token?grant_type=password",
                    headers={"apikey": SUPABASE_ANON_KEY, "Content-Type": "application/json"},
                    json={"email": request.legacy_email.strip(), "password": request.legacy_password},
                )
                if legacy_response.is_error:
                    raise HTTPException(status_code=401, detail="기존 NOVA 이메일 또는 비밀번호가 올바르지 않습니다.")
                legacy_user_id = legacy_response.json().get("user", {}).get("id")
                if not legacy_user_id:
                    raise HTTPException(status_code=401, detail="기존 NOVA 계정을 확인할 수 없습니다.")
                link_response = await client.post(
                    f"{SUPABASE_URL}/rest/v1/oneid_links",
                    headers={**headers, "Content-Type": "application/json", "Prefer": "return=minimal"},
                    json={"oneid_user_id": oneid_user_id, "legacy_supabase_user_id": legacy_user_id},
                )
                if link_response.status_code == 409:
                    raise HTTPException(status_code=409, detail="해당 NOVA 계정은 이미 다른 ONEID 계정에 연결되어 있습니다.")
                raise_upstream(link_response)
                return {"message": "기존 NOVA 계정을 ONEID에 연결했습니다.", "legacy_linked": True}

            link_response = await client.post(
                f"{SUPABASE_URL}/rest/v1/oneid_links",
                headers={**headers, "Content-Type": "application/json", "Prefer": "return=minimal"},
                json={"oneid_user_id": oneid_user_id, "legacy_supabase_user_id": None},
            )
            if link_response.status_code != 409:
                raise_upstream(link_response)
            return {"message": "새 NOVA 계정으로 시작합니다.", "legacy_linked": False}
    except httpx.HTTPError:
        return {"message": "ONEID 로그인 완료", "legacy_linked": False}


def service_headers() -> dict[str, str]:
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise HTTPException(status_code=503, detail="NOVA 업로드용 Supabase service role 환경변수가 설정되지 않았습니다.")
    return {"apikey": SUPABASE_SERVICE_ROLE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}"}


@app.post("/api/upload")
async def upload_video(
    title: str = Form(...),
    file: UploadFile = File(...),
    authorization: str | None = Header(default=None),
):
    title = title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="영상 제목을 입력하세요.")
    oneid_user = verify_oneid_access_token(authorization)
    user_id = str(oneid_user.get("id") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail="ONEID 계정 정보를 확인할 수 없습니다.")
    filename = file.filename or "video.mp4"
    extension = os.path.splitext(filename)[1].lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="지원하지 않는 영상 형식입니다.")
    neon = get_neon_conn()
    if neon:
        video_id = str(uuid4())
        uploader_name = str(oneid_user.get("nickname") or oneid_user.get("username") or "NOVA Studio").strip() or "NOVA Studio"
        storage_path = f"{user_id}/{video_id}{extension}"
        content_type = file.content_type or "video/mp4"
        total_size = 0
        chunk_index = 0
        try:
            with neon:
                with neon.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO nova_videos (id, title, storage_path, user_id, uploader_name, content_type, file_size)
                        VALUES (%s, %s, %s, %s, %s, %s, 0)
                        """,
                        (video_id, title, storage_path, user_id, uploader_name, content_type),
                    )
                neon.commit()
                while True:
                    chunk = await file.read(VIDEO_CHUNK_SIZE)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    with neon.cursor() as cur:
                        cur.execute(
                            "INSERT INTO nova_video_chunks (video_id, chunk_index, data) VALUES (%s, %s, %s)",
                            (video_id, chunk_index, psycopg.Binary(chunk)),
                        )
                    chunk_index += 1
                if total_size == 0:
                    neon.rollback()
                    raise HTTPException(status_code=400, detail="빈 영상 파일입니다.")
                with neon.cursor() as cur:
                    cur.execute("UPDATE nova_videos SET file_size = %s WHERE id = %s", (total_size, video_id))
                neon.commit()
        except HTTPException:
            raise
        except Exception as exc:
            try:
                with get_neon_conn() as c:
                    with c.cursor() as cur:
                        cur.execute("DELETE FROM nova_video_chunks WHERE video_id = %s", (video_id,))
                        cur.execute("DELETE FROM nova_videos WHERE id = %s", (video_id,))
                    c.commit()
            except Exception:
                pass
            raise HTTPException(status_code=500, detail=f"영상 저장 중 오류가 발생했습니다: {exc}") from exc
        return {"message": "영상 업로드 성공", "title": title, "id": video_id}

    contents = await file.read()
    headers = service_headers()
    storage_path = f"{user_id}/{uuid4()}{extension}"
    encoded_path = quote(storage_path, safe="/")
    async with httpx.AsyncClient(timeout=60) as client:
        mapping_response = await client.get(
            f"{SUPABASE_URL}/rest/v1/oneid_links",
            headers=headers,
            params={"select": "legacy_supabase_user_id", "oneid_user_id": f"eq.{user_id}", "limit": "1"},
        )
        raise_upstream(mapping_response)
        mappings = mapping_response.json()
        if mappings and mappings[0].get("legacy_supabase_user_id"):
            user_id = mappings[0]["legacy_supabase_user_id"]
            storage_path = f"{user_id}/{uuid4()}{extension}"
            encoded_path = quote(storage_path, safe="/")
        storage_response = await client.post(
            f"{SUPABASE_URL}/storage/v1/object/videos/{encoded_path}",
            headers={**headers, "Content-Type": file.content_type or "application/octet-stream", "x-upsert": "false"},
            content=contents,
        )
        raise_upstream(storage_response)
        row_response = await client.post(
            f"{SUPABASE_URL}/rest/v1/videos",
            headers={**headers, "Content-Type": "application/json", "Prefer": "return=minimal"},
            json={"title": title, "storage_path": storage_path, "user_id": user_id},
        )
        if row_response.is_error:
            await client.delete(f"{SUPABASE_URL}/storage/v1/object/videos/{encoded_path}", headers=headers)
        raise_upstream(row_response)
    return {"message": "영상 업로드 성공", "title": title}


@app.delete("/api/videos/{video_id}")
async def delete_video(
    video_id: str,
    authorization: str | None = Header(default=None),
):
    oneid_user = verify_oneid_access_token(authorization)
    is_admin = bool(oneid_user.get("is_admin") or oneid_user.get("role") == "admin")
    if not is_admin:
        raise HTTPException(status_code=403, detail="관리자만 영상을 삭제할 수 있습니다.")

    neon = get_neon_conn()
    if neon:
        _video_meta_cache.pop(video_id, None)
        with neon, neon.cursor() as cur:
            cur.execute("DELETE FROM nova_video_chunks WHERE video_id = %s", (video_id,))
            cur.execute("DELETE FROM nova_videos WHERE id = %s RETURNING id", (video_id,))
            deleted = cur.fetchone()
            neon.commit()
        if not deleted:
            raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")
        return {"message": "영상이 삭제되었습니다.", "video_id": video_id}

    headers = service_headers()
    async with httpx.AsyncClient(timeout=30) as client:
        get_response = await client.get(
            f"{SUPABASE_URL}/rest/v1/videos",
            headers=headers,
            params={"id": f"eq.{video_id}", "select": "id,storage_path", "limit": "1"},
        )
        raise_upstream(get_response)
        rows = get_response.json()
        if not rows:
            raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")

        storage_path = rows[0]["storage_path"]
        encoded_path = quote(storage_path, safe="/")

        await client.delete(
            f"{SUPABASE_URL}/storage/v1/object/videos/{encoded_path}",
            headers=headers,
        )

        delete_response = await client.delete(
            f"{SUPABASE_URL}/rest/v1/videos",
            headers=headers,
            params={"id": f"eq.{video_id}"},
        )
        raise_upstream(delete_response)

    return {"message": "영상이 삭제되었습니다.", "video_id": video_id}


class CommentInput(BaseModel):
    content: str
    nickname: str | None = None


class LikeInput(BaseModel):
    delta: int = 1


async def _get_channel_stats(client: httpx.AsyncClient, channel_name: str, follower_id: str | None = None) -> dict:
    neon = get_neon_conn()
    if neon:
        try:
            with neon, neon.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM nova_follows WHERE target_name = %s", (channel_name,))
                total = int(cur.fetchone()["cnt"] or 0)
                following = False
                if follower_id:
                    cur.execute(
                        "SELECT 1 FROM nova_follows WHERE target_name = %s AND follower_id = %s LIMIT 1",
                        (channel_name, follower_id),
                    )
                    following = bool(cur.fetchone())
                return {
                    "channel_name": channel_name,
                    "follower_count": total,
                    "following": following,
                    "verified": total >= 1000,
                }
        except Exception:
            return {"channel_name": channel_name, "follower_count": 0, "following": False, "verified": False}

    headers = service_headers()
    try:
        cnt_res = await client.get(
            f"{SUPABASE_URL}/rest/v1/nova_follows",
            headers={**headers, "Prefer": "count=exact"},
            params={"select": "follower_id", "target_name": f"eq.{channel_name}", "limit": "1"},
        )
        if cnt_res.is_error:
            return {"channel_name": channel_name, "follower_count": 0, "following": False, "verified": False}
        cr = cnt_res.headers.get("content-range", "")
        total = int(cr.split("/")[-1]) if "/" in cr and cr.split("/")[-1].isdigit() else len(cnt_res.json())

        following = False
        if follower_id:
            chk = await client.get(
                f"{SUPABASE_URL}/rest/v1/nova_follows",
                headers=headers,
                params={"select": "follower_id", "target_name": f"eq.{channel_name}", "follower_id": f"eq.{follower_id}", "limit": "1"},
            )
            if not chk.is_error and chk.json():
                following = True

        return {
            "channel_name": channel_name,
            "follower_count": total,
            "following": following,
            "verified": total >= 1000,
        }
    except Exception:
        return {"channel_name": channel_name, "follower_count": 0, "following": False, "verified": False}


@app.get("/api/channels/{channel_name}")
async def get_channel(channel_name: str, authorization: str | None = Header(default=None)):
    follower_id = None
    if authorization and authorization.lower().startswith("bearer "):
        try:
            u = verify_oneid_access_token(authorization)
            follower_id = str(u.get("id") or "") or None
        except HTTPException:
            pass
    async with httpx.AsyncClient(timeout=20) as client:
        return await _get_channel_stats(client, channel_name, follower_id)


@app.post("/api/channels/{channel_name}/follow")
async def toggle_follow(channel_name: str, authorization: str | None = Header(default=None)):
    oneid_user = verify_oneid_access_token(authorization)
    follower_id = str(oneid_user.get("id") or "")
    if not follower_id:
        raise HTTPException(status_code=401, detail="ONEID 로그인 후 팔로우할 수 있습니다.")
    my_names = {
        str(oneid_user.get("nickname") or "").strip().casefold(),
        str(oneid_user.get("username") or "").strip().casefold(),
    } - {""}
    if channel_name.strip().casefold() in my_names:
        raise HTTPException(status_code=400, detail="자기 자신은 팔로우할 수 없습니다.")

    neon = get_neon_conn()
    if neon:
        with neon, neon.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM nova_follows WHERE target_name = %s AND follower_id = %s LIMIT 1",
                (channel_name, follower_id),
            )
            if cur.fetchone():
                cur.execute(
                    "DELETE FROM nova_follows WHERE target_name = %s AND follower_id = %s",
                    (channel_name, follower_id),
                )
            else:
                cur.execute(
                    "INSERT INTO nova_follows (target_name, follower_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (channel_name, follower_id),
                )
            neon.commit()
        async with httpx.AsyncClient(timeout=5) as client:
            return await _get_channel_stats(client, channel_name, follower_id)

    headers = service_headers()
    async with httpx.AsyncClient(timeout=20) as client:
        chk = await client.get(
            f"{SUPABASE_URL}/rest/v1/nova_follows",
            headers=headers,
            params={"select": "follower_id", "target_name": f"eq.{channel_name}", "follower_id": f"eq.{follower_id}", "limit": "1"},
        )
        raise_upstream(chk)
        if chk.json():
            del_res = await client.delete(
                f"{SUPABASE_URL}/rest/v1/nova_follows",
                headers=headers,
                params={"target_name": f"eq.{channel_name}", "follower_id": f"eq.{follower_id}"},
            )
            raise_upstream(del_res)
        else:
            ins_res = await client.post(
                f"{SUPABASE_URL}/rest/v1/nova_follows",
                headers={**headers, "Content-Type": "application/json", "Prefer": "return=minimal"},
                json={"target_name": channel_name, "follower_id": follower_id},
            )
            if ins_res.status_code != 409:
                raise_upstream(ins_res)

        return await _get_channel_stats(client, channel_name, follower_id)


@app.get("/api/videos/{video_id}/comments")
async def list_comments(video_id: str):
    neon = get_neon_conn()
    if neon:
        with neon, neon.cursor() as cur:
            cur.execute(
                """
                SELECT c.id::text AS id, c.video_id, c.nickname, c.content, c.created_at,
                       COALESCE((SELECT COUNT(*) FROM nova_follows f WHERE f.target_name = c.nickname), 0) >= 1000 AS verified
                FROM nova_comments c
                WHERE c.video_id = %s
                ORDER BY c.created_at DESC
                LIMIT 100
                """,
                (video_id,),
            )
            return cur.fetchall()

    headers = service_headers()
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            f"{SUPABASE_URL}/rest/v1/nova_comments",
            headers=headers,
            params={
                "select": "id,video_id,nickname,content,created_at",
                "video_id": f"eq.{video_id}",
                "order": "created_at.desc",
                "limit": "100",
            },
        )
        raise_upstream(response)
        rows = response.json()
        unique_nicks = {r.get("nickname") for r in rows if r.get("nickname")}
        verified_map = {}
        for nick in unique_nicks:
            stats = await _get_channel_stats(client, nick)
            verified_map[nick] = stats["verified"]
        for r in rows:
            r["verified"] = verified_map.get(r.get("nickname"), False)
    return rows


@app.post("/api/videos/{video_id}/comments")
async def create_comment(
    video_id: str,
    payload: CommentInput,
    authorization: str | None = Header(default=None),
):
    content = payload.content.strip()
    if not content or len(content) > 1000:
        raise HTTPException(status_code=400, detail="댓글은 1~1000자로 입력하세요.")

    nickname = (payload.nickname or "").strip() or "아뜰리에 시청자"
    if authorization and authorization.lower().startswith("bearer "):
        try:
            oneid_user = verify_oneid_access_token(authorization)
            nickname = oneid_user.get("nickname") or oneid_user.get("username") or nickname
        except HTTPException:
            pass

    neon = get_neon_conn()
    if neon:
        with neon, neon.cursor() as cur:
            cur.execute(
                """
                INSERT INTO nova_comments (video_id, nickname, content)
                VALUES (%s, %s, %s)
                RETURNING id::text AS id, video_id, nickname, content, created_at
                """,
                (video_id, nickname[:40], content),
            )
            row = cur.fetchone()
            neon.commit()
            return row

    headers = service_headers()
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"{SUPABASE_URL}/rest/v1/nova_comments",
            headers={**headers, "Content-Type": "application/json", "Prefer": "return=representation"},
            json={"video_id": video_id, "nickname": nickname[:40], "content": content},
        )
    raise_upstream(response)
    rows = response.json()
    return rows[0] if rows else {"video_id": video_id, "nickname": nickname, "content": content}


@app.post("/api/videos/{video_id}/like")
async def toggle_video_like(video_id: str, payload: LikeInput):
    delta = 1 if payload.delta >= 0 else -1
    neon = get_neon_conn()
    if neon:
        with neon, neon.cursor() as cur:
            cur.execute(
                """
                INSERT INTO nova_video_stats (video_id, like_count)
                VALUES (%s, GREATEST(0, %s))
                ON CONFLICT (video_id) DO UPDATE
                SET like_count = GREATEST(0, nova_video_stats.like_count + %s)
                RETURNING like_count
                """,
                (video_id, delta, delta),
            )
            new_count = int(cur.fetchone()["like_count"])
            neon.commit()
        return {"video_id": video_id, "like_count": new_count}

    headers = service_headers()
    async with httpx.AsyncClient(timeout=20) as client:
        get_res = await client.get(
            f"{SUPABASE_URL}/rest/v1/videos",
            headers=headers,
            params={"select": "id,like_count", "id": f"eq.{video_id}", "limit": "1"},
        )
        raise_upstream(get_res)
        rows = get_res.json()
        if not rows:
            raise HTTPException(status_code=404, detail="영상을 찾을 수 없습니다.")
        current_count = int(rows[0].get("like_count") or 0)
        new_count = max(0, current_count + delta)
        patch_res = await client.patch(
            f"{SUPABASE_URL}/rest/v1/videos",
            headers={**headers, "Content-Type": "application/json", "Prefer": "return=representation"},
            params={"id": f"eq.{video_id}"},
            json={"like_count": new_count},
        )
        raise_upstream(patch_res)
    return {"video_id": video_id, "like_count": new_count}
