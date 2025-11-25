import json
import os
from typing import List, Optional

import redis
from fastapi import Body, Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel
from starlette.requests import Request
from starlette.middleware.base import BaseHTTPMiddleware
import time
import uuid


app = FastAPI(title="FastAPI Redis Proxy", version="0.1.0")


class JsonGetRequest(BaseModel):
    key: str


class CommandRequest(BaseModel):
    command: str
    args: List[str] = []


def require_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    expected = os.getenv("API_KEY")
    if not expected:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Server API key not configured")
    if not x_api_key or x_api_key != expected:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key")


def create_redis_client() -> redis.Redis:
    import ssl
    
    host = os.getenv("REDIS_HOST")
    port_str = os.getenv("REDIS_PORT", "6379")
    password = os.getenv("REDIS_PASSWORD")
    use_tls = os.getenv("REDIS_TLS", "false").lower() in ("1", "true", "yes")

    if not host or not password:
        raise RuntimeError("Missing REDIS_HOST or REDIS_PASSWORD environment variables")

    port = int(port_str)
    
    # SSL configuration for Redis Cloud - more permissive
    ssl_kwargs = {}
    if use_tls:
        # Create SSL context with minimal verification
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
        
        ssl_kwargs = {
            "ssl": True,
            "ssl_context": ssl_context,
        }
    
    return redis.Redis(
        host=host, 
        port=port, 
        password=password, 
        decode_responses=True,
        socket_timeout=10,
        socket_connect_timeout=10,
        **ssl_kwargs
    )


redis_client: Optional[redis.Redis] = None


@app.on_event("startup")
def on_startup() -> None:
    global redis_client
    
    # Try TLS first, then fallback to non-TLS
    try:
        redis_client = create_redis_client()
        redis_client.ping()
        print("✅ Connected to Redis with TLS")
    except Exception as tls_exc:
        print(f"⚠️ TLS connection failed: {tls_exc}")
        print("🔄 Trying without TLS...")
        
        try:
            # Fallback: try without TLS
            host = os.getenv("REDIS_HOST")
            port = int(os.getenv("REDIS_PORT", "6379"))
            password = os.getenv("REDIS_PASSWORD")
            
            redis_client = redis.Redis(
                host=host,
                port=port,
                password=password,
                ssl=False,  # No TLS
                decode_responses=True,
                socket_timeout=10,
                socket_connect_timeout=10,
            )
            redis_client.ping()
            print("✅ Connected to Redis without TLS")
        except Exception as no_tls_exc:
            print(f"❌ Both TLS and non-TLS failed")
            print(f"TLS error: {tls_exc}")
            print(f"Non-TLS error: {no_tls_exc}")
            raise RuntimeError(f"Failed to connect to Redis with TLS ({tls_exc}) and without TLS ({no_tls_exc})")


@app.on_event("shutdown")
def on_shutdown() -> None:
    global redis_client
    if redis_client is not None:
        try:
            redis_client.close()
        finally:
            redis_client = None


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


def _parse_maybe_json_string(value: Optional[str]):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value


ALLOWED_COMMANDS = {"JSON.GET"}
ALLOWED_KEY_PREFIXES = ("doc:", "ch:", "index:", "p:", "para:", "sp:", "ssp:", "chunk:")
MAX_KEY_LEN = 256
MAX_ARGS_LEN = 10


@app.post("/redis/json-get")
def json_get(req: JsonGetRequest, _: None = Depends(require_api_key)) -> dict:
    if not req.key or not req.key.startswith(ALLOWED_KEY_PREFIXES):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Key prefix not allowed")
    if len(req.key) > MAX_KEY_LEN:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Key too long")

    assert redis_client is not None, "Redis client not initialized"
    try:
        result = redis_client.execute_command("JSON.GET", req.key)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Redis error: {exc}")

    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Key not found")

    return {"result": _parse_maybe_json_string(result)}


@app.post("/redis/fetch-recursive")
def fetch_recursive(req: JsonGetRequest, _: None = Depends(require_api_key)) -> dict:
    """
    Recursively fetch content for a key and all its children.
    Expects the parent object to have a "children" list of keys.
    """
    if not req.key or not req.key.startswith(ALLOWED_KEY_PREFIXES):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Key prefix not allowed")
    
    assert redis_client is not None, "Redis client not initialized"
    
    # Recursive helper function
    def get_content_recursive(key: str, visited: set) -> str:
        if key in visited:
            return ""
        visited.add(key)
        
        try:
            # Get object
            data = redis_client.json().get(key)
            if not data:
                return ""
            
            # Extract own text
            # For Document/Chapter, we might want to include title as header if text is missing
            own_text = data.get("text", "")
            if not own_text and data.get("title"):
                level = data.get("type", "")
                if level == "document": own_text = f"# {data['title']}"
                elif level == "chapter": own_text = f"## {data['title']}"
                elif level == "paragraph": own_text = f"### {data['title']}"
            
            # Recursively get children text
            children_text = []
            if "children" in data and isinstance(data["children"], list):
                for child_key in data["children"]:
                    child_content = get_content_recursive(child_key, visited)
                    if child_content:
                        children_text.append(child_content)
            
            # Combine
            parts = []
            if own_text: parts.append(own_text)
            parts.extend(children_text)
            
            return "\n\n".join(parts).strip()
            
        except Exception as e:
            print(f"Error fetching {key}: {e}")
            return ""

    try:
        full_content = get_content_recursive(req.key, set())
        
        # If content is empty, check if key exists at all
        if not full_content and not redis_client.exists(req.key):
             raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Key not found")
        
        return {"result": full_content}
        
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Redis error: {exc}")


@app.post("/redis/command")
def command(req: CommandRequest, _: None = Depends(require_api_key)) -> dict:
    command_upper = (req.command or "").upper()
    if command_upper not in ALLOWED_COMMANDS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Command not allowed")

    # Optional: basic guard for args (e.g., enforce key prefix on first arg)
    if len(req.args) > MAX_ARGS_LEN:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Too many arguments")
    if req.args:
        first = req.args[0]
        if isinstance(first, str) and not first.startswith(ALLOWED_KEY_PREFIXES):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Key prefix not allowed")

    assert redis_client is not None, "Redis client not initialized"
    try:
        result = redis_client.execute_command(command_upper, *req.args)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Redis error: {exc}")

    return {"result": _parse_maybe_json_string(result)}


@app.post("/redis/query")
def universal_query(
    request: dict = Body(...),
    _: None = Depends(require_api_key)
) -> dict:
    """Universal endpoint that handles flexible query formats for Redis JSON."""
    
    # Scenario 1: Single key retrieval
    if "key" in request:
        key = request["key"]
        if not key.startswith(ALLOWED_KEY_PREFIXES):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Key prefix not allowed")
        
        path = request.get("path", ".")  # JSON path, default root
        
        assert redis_client is not None, "Redis client not initialized"
        try:
            result = redis_client.execute_command("JSON.GET", key, path)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Redis error: {exc}")
        
        if result is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Key not found")
        
        return {"result": _parse_maybe_json_string(result)}
    
    # Scenario 2: Direct JSON command
    elif "command" in request:
        command = request["command"].upper()
        
        # Only allow JSON.* commands
        if not command.startswith("JSON."):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only JSON.* commands allowed")
        
        args = request.get("args", [])
        if len(args) > MAX_ARGS_LEN:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Too many arguments")
        
        # Validate first arg if it's a key
        if args and isinstance(args[0], str) and not args[0].startswith(ALLOWED_KEY_PREFIXES):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Key prefix not allowed")
        
        assert redis_client is not None, "Redis client not initialized"
        try:
            result = redis_client.execute_command(command, *args)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Redis error: {exc}")
        
        return {"result": _parse_maybe_json_string(result)}
    
    # Scenario 3: Multiple keys retrieval
    elif "keys" in request:
        keys = request["keys"]
        if not isinstance(keys, list):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Keys must be a list")
        
        results = {}
        assert redis_client is not None, "Redis client not initialized"
        
        for key in keys:
            if not isinstance(key, str) or not key.startswith(ALLOWED_KEY_PREFIXES):
                results[key] = None
                continue
            
            try:
                result = redis_client.execute_command("JSON.GET", key)
                results[key] = _parse_maybe_json_string(result)
            except Exception:
                results[key] = None
        
        return {"results": results}
    
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid query format. Must include 'key', 'command', or 'keys'")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        started = time.time()
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        try:
            response = await call_next(request)
            duration_ms = int((time.time() - started) * 1000)
            print(
                json.dumps(
                    {
                        "event": "request",
                        "requestId": req_id,
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "durationMs": duration_ms,
                    }
                )
            )
            response.headers["X-Request-ID"] = req_id
            return response
        except Exception as exc:
            duration_ms = int((time.time() - started) * 1000)
            print(
                json.dumps(
                    {
                        "event": "error",
                        "requestId": req_id,
                        "method": request.method,
                        "path": request.url.path,
                        "error": str(exc),
                        "durationMs": duration_ms,
                    }
                )
            )
            raise


app.add_middleware(RequestLoggingMiddleware)

