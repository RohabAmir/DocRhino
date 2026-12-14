"""
A tiny stand-in for Supabase Auth (GoTrue), for tests and offline development.

Implements the endpoints DocRhino uses and signs access tokens with an ES256
key published at /.well-known/jwks.json, exactly like current Supabase projects.

    python -m tests.mock_gotrue 9999     # then AUTH_URL=http://127.0.0.1:9999
"""

import secrets
import sys
import time
import uuid
from typing import Dict

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

_KEY = ec.generate_private_key(ec.SECP256R1())
KID = "mock-key-1"
TOKEN_TTL = 3600

app = FastAPI()
users: Dict[str, dict] = {}       # email -> {id, email, password, user_metadata}
refresh_tokens: Dict[str, str] = {}
recoveries: list = []


def issue(user: dict, ttl: int = TOKEN_TTL) -> dict:
    now = int(time.time())
    claims = {"sub": user["id"], "email": user["email"], "role": "authenticated", "aud": "authenticated",
              "iat": now, "exp": now + ttl, "user_metadata": user["user_metadata"]}
    token = jwt.encode(claims, _KEY, algorithm="ES256", headers={"kid": KID})
    rt = secrets.token_urlsafe(24)
    refresh_tokens[rt] = user["email"]
    return {"access_token": token, "token_type": "bearer", "expires_in": ttl, "refresh_token": rt,
            "user": {"id": user["id"], "email": user["email"], "user_metadata": user["user_metadata"]}}


def create_user(email: str, password: str = "password123", full_name: str = "Test User") -> dict:
    user = {"id": str(uuid.uuid4()), "email": email.lower(), "password": password,
            "user_metadata": {"full_name": full_name}}
    users[user["email"]] = user
    return user


@app.get("/.well-known/jwks.json")
async def jwks():
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(_KEY.public_key(), as_dict=True)
    return {"keys": [{**jwk, "kid": KID, "alg": "ES256", "use": "sig"}]}


@app.get("/settings")
async def settings():
    return {"external": {"google": False, "email": True}, "mailer_autoconfirm": True}


@app.post("/signup")
async def signup(request: Request):
    body = await request.json()
    email = body["email"].lower()
    if email in users:
        return JSONResponse({"code": 422, "error_code": "user_already_exists",
                             "msg": "User already registered"}, status_code=422)
    if len(body.get("password", "")) < 8:
        return JSONResponse({"error_code": "weak_password", "msg": "weak"}, status_code=422)
    user = create_user(email, body["password"], (body.get("data") or {}).get("full_name", ""))
    return issue(user)


@app.post("/token")
async def token(request: Request, grant_type: str):
    body = await request.json()
    if grant_type == "password":
        user = users.get(body.get("email", "").lower())
        if not user or user["password"] != body.get("password"):
            return JSONResponse({"error": "invalid_grant", "error_code": "invalid_credentials",
                                 "error_description": "Invalid login credentials"}, status_code=400)
        return issue(user)
    if grant_type == "refresh_token":
        email = refresh_tokens.pop(body.get("refresh_token", ""), None)
        if not email:
            return JSONResponse({"error_code": "refresh_token_not_found", "msg": "not found"}, status_code=400)
        return issue(users[email])
    raise HTTPException(400)


def _user_from(authorization: str) -> dict:
    try:
        claims = jwt.decode(authorization.split()[-1], _KEY.public_key(), algorithms=["ES256"],
                            audience="authenticated")
    except jwt.PyJWTError:
        raise HTTPException(401)
    return users[claims["email"]]


@app.get("/user")
async def get_user(authorization: str = Header("")):
    u = _user_from(authorization)
    return {"id": u["id"], "email": u["email"], "user_metadata": u["user_metadata"]}


@app.put("/user")
async def put_user(request: Request, authorization: str = Header("")):
    u = _user_from(authorization)
    body = await request.json()
    if "password" in body:
        u["password"] = body["password"]
    return {"id": u["id"], "email": u["email"]}


@app.post("/logout")
async def logout():
    return JSONResponse(None, status_code=204)


@app.post("/recover")
async def recover(request: Request):
    recoveries.append((await request.json())["email"])
    return {}


if __name__ == "__main__":
    import uvicorn
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9999
    for email, name in (("ava@acme.example", "Ava Patel"), ("ben@acme.example", "Ben Ortiz"),
                        ("cara@globex.example", "Cara Lin")):
        create_user(email, "password123", name)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
