"""Single-user authentication for every HTTP and WebSocket route."""
import hmac
import os
from pathlib import Path
from urllib.parse import parse_qs
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

FORM = b"<!doctype html><html><head><meta charset=utf-8><title>Private RFD4 Studio</title></head><body><h1>Private RFD4 Studio</h1><p>CUDA 12/native. SecureDNA screening is currently disabled.</p><form method=post action=/__auth/login><label>Access token <input type=password name=token autocomplete=current-password required></label><button type=submit>Sign in</button></form></body></html>"

if os.environ.get("SECUREDNA_ENABLED", "0").lower() in {"1", "true", "yes", "on"}:
    FORM = FORM.replace(b"screening is currently disabled", b"screening is enabled and must clear every design")

class TokenGate:
    def __init__(self, app):
        self.app = app
        self.token = Path(os.environ["RFD4_ACCESS_TOKEN_FILE"]).read_text().strip()
        secret = Path(os.environ["RFD4_SESSION_SECRET_FILE"]).read_text().strip()
        if len(self.token) < 32 or len(secret) < 32:
            raise RuntimeError("Authentication secrets must be at least 32 characters")
        self.sessions = URLSafeTimedSerializer(secret, salt="rfd4-private-session")

    async def respond(self, send, code, body, headers=()):
        await send({"type":"http.response.start", "status":code,
            "headers":[(b"content-type",b"text/html; charset=utf-8"),(b"cache-control",b"no-store"),
                       (b"referrer-policy",b"same-origin"),(b"x-content-type-options",b"nosniff"),*headers]})
        await send({"type":"http.response.body","body":body})

    def authenticated(self, headers):
        authorization = headers.get(b"authorization",b"")
        if authorization.startswith(b"Bearer "):
            return hmac.compare_digest(authorization[7:],self.token.encode())
        from http.cookies import SimpleCookie, CookieError
        try:
            cookies=SimpleCookie();cookies.load(headers.get(b"cookie",b"").decode("latin1"))
            cookie=cookies.get("__Host-rfd4-session")
            if cookie:
                return self.sessions.loads(cookie.value,max_age=28800)=={"user":"owner"}
        except (BadSignature,SignatureExpired,ValueError,TypeError,CookieError):
            pass
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http","websocket"):
            return await self.app(scope,receive,send)
        headers=dict(scope.get("headers",[]))
        query=parse_qs(scope.get("query_string",b"").decode("latin1"))
        if any(k.lower() in ("token","access_token","authorization") for k in query):
            if scope["type"]=="websocket":
                return await send({"type":"websocket.close","code":4401})
            return await self.respond(send,400,b"Credentials in URLs are not accepted")
        if scope["type"]=="http" and scope["path"]=="/__auth/login":
            if scope["method"]=="GET":
                return await self.respond(send,200,FORM)
            if scope["method"]!="POST":
                return await self.respond(send,405,b"Method not allowed")
            # A cross-origin site must not be able to force a browser login.
            origin=headers.get(b"origin")
            host=headers.get(b"host",b"")
            if origin and origin not in (b"https://"+host,b"http://"+host):
                return await self.respond(send,403,b"Invalid origin")
            body=b""
            while True:
                event=await receive()
                if event["type"]=="http.disconnect":
                    return
                body+=event.get("body",b"")
                if len(body)>8192:
                    return await self.respond(send,413,b"Request too large")
                if not event.get("more_body",False):
                    break
            try:
                supplied=parse_qs(body.decode("utf-8")).get("token",[""])[0]
            except UnicodeDecodeError:
                supplied=""
            if not hmac.compare_digest(supplied.encode(),self.token.encode()):
                return await self.respond(send,401,FORM)
            cookie=self.sessions.dumps({"user":"owner"})
            return await self.respond(send,303,b"",[(b"location",b"/"),
                (b"set-cookie",("__Host-rfd4-session="+cookie+"; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=28800").encode())])
        if scope["type"]=="http" and scope["path"]=="/__auth/logout":
            return await self.respond(send,303,b"",[(b"location",b"/__auth/login"),
                (b"set-cookie",b"__Host-rfd4-session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")])
        if not self.authenticated(headers):
            if scope["type"]=="websocket":
                return await send({"type":"websocket.close","code":4401})
            return await self.respond(send,401,FORM,[(b"www-authenticate",b"Bearer realm=private-rfd4")])
        # Block browser requests carrying a foreign origin, including WebSockets.
        origin=headers.get(b"origin")
        if origin and origin not in (b"https://"+headers.get(b"host",b""),b"http://"+headers.get(b"host",b"")):
            if scope["type"]=="websocket":
                return await send({"type":"websocket.close","code":4403})
            return await self.respond(send,403,b"Invalid origin")
        if scope["type"]=="websocket" and scope["path"]=="/__auth/ws-check":
            await receive()
            await send({"type":"websocket.accept"})
            await send({"type":"websocket.send","text":"authenticated"})
            return await send({"type":"websocket.close","code":1000})
        await self.app(scope,receive,send)
