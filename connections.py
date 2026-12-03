import base64
import hashlib
import html
from html.parser import HTMLParser
import http.client
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import getaddresses
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parent
GMAIL_TOKEN_FILE = ROOT / ".gmail-token.json"
MCP_SERVERS_FILE = ROOT / ".venture-os-mcp.json"
GMAIL_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
)
GMAIL_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL_API_ROOT = "https://gmail.googleapis.com/gmail/v1"
MCP_PROTOCOL_VERSION = "2025-11-25"
MCP_SUPPORTED_VERSIONS = {
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
}
MAX_MCP_RESPONSE_BYTES = 2_000_000
CONNECTION_LOCK = threading.RLock()
OAUTH_LOCK = threading.Lock()
OAUTH_PENDING = {}


class IntegrationError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _read_json(path, default):
    if not path.exists():
        return default
    try:
        os.chmod(path, 0o600)
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise IntegrationError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            f"El fitxer local {path.name} no és llegible o no conté JSON vàlid.",
        ) from error


def _write_private_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    encoded = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as target:
            os.fchmod(target.fileno(), 0o600)
            target.write(encoded)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except OSError as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise IntegrationError(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            f"No s'ha pogut desar {path.name} amb permisos locals restringits.",
        ) from error


def gmail_status():
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    with CONNECTION_LOCK:
        token = _read_json(GMAIL_TOKEN_FILE, {})
    if not isinstance(token, dict):
        raise IntegrationError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "El registre local de Gmail no té un format vàlid.",
        )
    return {
        "configured": bool(client_id),
        "connected": bool(token.get("refresh_token")),
        "scope_note": (
            "gmail.compose permet tècnicament enviar missatges; Venture OS no "
            "exposa cap acció d’enviament. Els esborranys s’han d’enviar manualment a Gmail."
        ),
    }


def _google_oauth_client_id():
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if not client_id or len(client_id) > 512:
        raise IntegrationError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "Configura GOOGLE_OAUTH_CLIENT_ID al fitxer local .env i reinicia el servidor.",
        )
    return client_id


class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, format_string, *args):
        return

    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        state = params.get("state", [""])[0]
        code = params.get("code", [""])[0]
        provider_error = params.get("error", [""])[0]
        status = HTTPStatus.OK
        message = "Gmail s'ha connectat. Pots tancar aquesta pestanya i tornar a Venture OS."
        try:
            if provider_error:
                _discard_oauth_state(state)
                raise IntegrationError(
                    HTTPStatus.BAD_REQUEST,
                    "L'autorització de Gmail s'ha cancel·lat o rebutjat.",
                )
            if not code:
                _discard_oauth_state(state)
                raise IntegrationError(
                    HTTPStatus.BAD_REQUEST,
                    "Google no ha retornat cap codi d'autorització.",
                )
            _finish_gmail_oauth(state, code)
        except IntegrationError as error:
            status = HTTPStatus(error.status)
            message = str(error)
        body = (
            "<!doctype html><html lang=\"ca\"><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Connexió Gmail · Venture OS</title>"
            "<body style=\"font:16px system-ui;max-width:620px;margin:12vh auto;padding:24px\">"
            f"<h1>{'Connexió completada' if status == HTTPStatus.OK else 'No s’ha pogut connectar'}</h1>"
            f"<p>{html.escape(message)}</p>"
            "<p>Torna a la pestanya de Venture OS i actualitza l’estat de les connexions.</p>"
            "</body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def _discard_oauth_state(state):
    with OAUTH_LOCK:
        OAUTH_PENDING.pop(state, None)


def _finish_gmail_oauth(state, code):
    with OAUTH_LOCK:
        pending = OAUTH_PENDING.pop(state, None)
    if not pending or pending["expires_at"] < time.time():
        raise IntegrationError(
            HTTPStatus.BAD_REQUEST,
            "La sessió OAuth ha caducat o l’estat no coincideix. Torna a iniciar la connexió.",
        )
    payload = {
        "client_id": _google_oauth_client_id(),
        "code": code,
        "code_verifier": pending["verifier"],
        "grant_type": "authorization_code",
        "redirect_uri": pending["redirect_uri"],
    }
    token_response = _google_json_request(
        GMAIL_TOKEN_URL,
        payload=payload,
        method="POST",
    )
    access_token = token_response.get("access_token")
    refresh_token = token_response.get("refresh_token")
    if not isinstance(access_token, str) or not access_token:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "Google no ha retornat un token d’accés vàlid.",
        )
    if not isinstance(refresh_token, str) or not refresh_token:
        with CONNECTION_LOCK:
            previous = _read_json(GMAIL_TOKEN_FILE, {})
        refresh_token = previous.get("refresh_token") if isinstance(previous, dict) else None
    if not refresh_token:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "Google no ha retornat un refresh token. Revisa el consentiment OAuth i torna-ho a provar.",
        )
    scopes = set(str(token_response.get("scope", "")).split())
    if scopes and not set(GMAIL_SCOPES).issubset(scopes):
        raise IntegrationError(
            HTTPStatus.FORBIDDEN,
            "Google no ha concedit tots els permisos Gmail necessaris.",
        )
    token = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": time.time() + max(0, int(token_response.get("expires_in", 3600))),
        "scope": " ".join(GMAIL_SCOPES),
    }
    with CONNECTION_LOCK:
        _write_private_json(GMAIL_TOKEN_FILE, token)


def begin_gmail_oauth():
    client_id = _google_oauth_client_id()
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    with OAUTH_LOCK:
        expired_states = [
            pending_state
            for pending_state, pending in OAUTH_PENDING.items()
            if pending["expires_at"] < time.time()
        ]
        for pending_state in expired_states:
            OAUTH_PENDING.pop(pending_state, None)
        if len(OAUTH_PENDING) >= 3:
            raise IntegrationError(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Ja hi ha tres autoritzacions Gmail obertes. Tanca-les o espera que caduquin.",
            )
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    callback = HTTPServer(("127.0.0.1", 0), _OAuthCallbackHandler)
    callback.timeout = 180
    redirect_uri = f"http://127.0.0.1:{callback.server_address[1]}"
    with OAUTH_LOCK:
        OAUTH_PENDING[state] = {
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "expires_at": time.time() + 180,
        }

    def serve_callback():
        try:
            callback.handle_request()
        finally:
            callback.server_close()

    threading.Thread(target=serve_callback, daemon=True).start()
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GMAIL_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{GMAIL_AUTH_URL}?{query}"


def _google_json_request(url, payload=None, method="GET", headers=None):
    data = None
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(
        url,
        data=data,
        headers=request_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            value = json.loads(response.read())
    except urllib.error.HTTPError as error:
        status = HTTPStatus.UNAUTHORIZED if error.code == 401 else HTTPStatus.BAD_GATEWAY
        message = (
            "La sessió Gmail ha caducat o s’ha revocat. Desconnecta i torna a connectar."
            if error.code == 401
            else f"El servei de Google ha rebutjat la petició (HTTP {error.code})."
        )
        raise IntegrationError(status, message) from error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "No s’ha pogut completar la petició a Google.",
        ) from error
    if not isinstance(value, dict):
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "Google ha retornat una resposta amb format inesperat.",
        )
    return value


def _gmail_token():
    with CONNECTION_LOCK:
        token = _read_json(GMAIL_TOKEN_FILE, {})
    if not isinstance(token, dict) or not token.get("refresh_token"):
        raise IntegrationError(
            HTTPStatus.LOCKED,
            "Connecta Gmail amb OAuth abans de consultar el correu.",
        )
    if token.get("expires_at", 0) > time.time() + 60 and token.get("access_token"):
        return token["access_token"]

    client_id = _google_oauth_client_id()
    refreshed = _google_json_request(
        GMAIL_TOKEN_URL,
        payload={
            "client_id": client_id,
            "refresh_token": token["refresh_token"],
            "grant_type": "refresh_token",
        },
        method="POST",
    )
    access_token = refreshed.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "Google no ha pogut renovar la sessió Gmail. Torna a connectar el compte.",
        )
    token["access_token"] = access_token
    token["expires_at"] = time.time() + max(0, int(refreshed.get("expires_in", 3600)))
    with CONNECTION_LOCK:
        _write_private_json(GMAIL_TOKEN_FILE, token)
    return access_token


def _gmail_api_request(path, params=None, payload=None, method="GET"):
    query = urllib.parse.urlencode(params or {}, doseq=True)
    url = f"{GMAIL_API_ROOT}{path}" + (f"?{query}" if query else "")
    data = None
    headers = {"Authorization": f"Bearer {_gmail_token()}"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return _google_json_request(url, payload=None, method=method, headers=headers) if data is None else _gmail_json_body_request(url, data, headers, method)


def _gmail_json_body_request(url, data, headers, method):
    request = urllib.request.Request(
        url,
        data=data,
        headers={**headers, "Accept": "application/json", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            value = json.loads(response.read())
    except urllib.error.HTTPError as error:
        status = HTTPStatus.UNAUTHORIZED if error.code == 401 else HTTPStatus.BAD_GATEWAY
        message = (
            "La sessió Gmail ha caducat o s’ha revocat. Desconnecta i torna a connectar."
            if error.code == 401
            else f"El servei de Gmail ha rebutjat la petició (HTTP {error.code})."
        )
        raise IntegrationError(status, message) from error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "No s’ha pogut completar la petició a Gmail.",
        ) from error
    if not isinstance(value, dict):
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "Gmail ha retornat una resposta amb format inesperat.",
        )
    return value


def gmail_search_messages(query, limit=10, confirm=False):
    if confirm is not True:
        raise ValueError("Confirma explícitament la consulta de Gmail.")
    query = query.strip() if isinstance(query, str) else ""
    if not query or len(query) > 300:
        raise ValueError("Escriu una consulta Gmail d’entre 1 i 300 caràcters.")
    if not isinstance(limit, int) or not 1 <= limit <= 10:
        raise ValueError("El nombre màxim de resultats ha de ser entre 1 i 10.")
    listing = _gmail_api_request(
        "/users/me/messages",
        params={"q": query, "maxResults": limit},
    )
    messages = listing.get("messages", [])
    if not isinstance(messages, list):
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "Gmail ha retornat una llista de missatges invàlida.",
        )
    results = []
    for item in messages[:limit]:
        message_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", message_id):
            continue
        message = _gmail_api_request(
            f"/users/me/messages/{message_id}",
            params={
                "format": "metadata",
                "metadataHeaders": ["From", "Subject", "Date"],
            },
        )
        headers = {
            header.get("name", "").casefold(): header.get("value", "")
            for header in message.get("payload", {}).get("headers", [])
            if isinstance(header, dict)
        }
        results.append(
            {
                "id": message_id,
                "from": headers.get("from", ""),
                "subject": headers.get("subject", "(sense assumpte)"),
                "date": headers.get("date", ""),
                "snippet": str(message.get("snippet", ""))[:1000],
            }
        )
    return results


class _HTMLTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored_depth += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.ignored_depth:
            self.ignored_depth -= 1

    def handle_data(self, data):
        if not self.ignored_depth and data.strip():
            self.parts.append(data.strip())


def _decode_gmail_part(data):
    if not isinstance(data, str):
        return ""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode(
            "utf-8",
            errors="replace",
        )
    except (ValueError, UnicodeEncodeError):
        return ""


def _plain_body(payload):
    plain = []
    html_parts = []

    def visit(part):
        mime_type = part.get("mimeType", "")
        body = part.get("body", {})
        content = _decode_gmail_part(body.get("data")) if isinstance(body, dict) else ""
        if mime_type == "text/plain" and content:
            plain.append(content)
        elif mime_type == "text/html" and content:
            html_parts.append(content)
        for child in part.get("parts", []):
            if isinstance(child, dict):
                visit(child)

    visit(payload if isinstance(payload, dict) else {})
    if plain:
        return "\n\n".join(plain)
    if html_parts:
        parser = _HTMLTextParser()
        parser.feed("\n".join(html_parts))
        return "\n".join(parser.parts)
    return ""


def gmail_read_message(message_id, confirm=False):
    if confirm is not True:
        raise ValueError("Confirma explícitament la lectura del missatge.")
    if not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", message_id):
        raise ValueError("Identificador de missatge invàlid.")
    message = _gmail_api_request(
        f"/users/me/messages/{message_id}",
        params={"format": "full"},
    )
    payload = message.get("payload", {})
    headers = {
        header.get("name", "").casefold(): header.get("value", "")
        for header in payload.get("headers", [])
        if isinstance(header, dict)
    }
    full_body = _plain_body(payload)
    body = full_body[:20_000]
    return {
        "id": message_id,
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", "(sense assumpte)"),
        "date": headers.get("date", ""),
        "body": body,
        "body_available": bool(body),
        "truncated": len(full_body) > len(body),
        "attachments_omitted": True,
    }


def gmail_create_draft(recipient, subject, body, confirm=False):
    if confirm is not True:
        raise ValueError("Confirma explícitament la creació de l’esborrany.")
    if not isinstance(recipient, str) or not recipient.strip() or len(recipient) > 500:
        raise ValueError("Indica un destinatari vàlid.")
    if "\r" in recipient or "\n" in recipient:
        raise ValueError("El destinatari no pot contenir salts de línia.")
    parsed_recipients = getaddresses([recipient])
    if not parsed_recipients or any(
        not address
        or not re.fullmatch(r"[^@\s,]+@[^@\s,]+", address)
        for _, address in parsed_recipients
    ):
        raise ValueError("Indica una o més adreces de correu vàlides.")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 200:
        raise ValueError("L’assumpte ha de tenir entre 1 i 200 caràcters.")
    if "\r" in subject or "\n" in subject:
        raise ValueError("L’assumpte no pot contenir salts de línia.")
    if not isinstance(body, str) or not body.strip() or len(body) > 10_000:
        raise ValueError("El cos ha de tenir entre 1 i 10.000 caràcters.")
    message = EmailMessage(policy=SMTP)
    message["To"] = recipient.strip()
    message["Subject"] = subject.strip()
    message.set_content(body)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    draft = _gmail_api_request(
        "/users/me/drafts",
        payload={"message": {"raw": raw}},
        method="POST",
    )
    return {"draft_id": draft.get("id"), "created": True}


def disconnect_gmail(confirm=False):
    if confirm is not True:
        raise ValueError("Confirma explícitament la desconnexió de Gmail.")
    with CONNECTION_LOCK:
        token = _read_json(GMAIL_TOKEN_FILE, {})
    refresh_token = token.get("refresh_token") if isinstance(token, dict) else None
    if refresh_token:
        request = urllib.request.Request(
            GMAIL_REVOKE_URL,
            data=urllib.parse.urlencode({"token": refresh_token}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                response.read()
        except urllib.error.HTTPError as error:
            if error.code not in {400, 401}:
                raise IntegrationError(
                    HTTPStatus.BAD_GATEWAY,
                    f"Google no ha pogut revocar l’accés (HTTP {error.code}); el token local s’ha conservat.",
                ) from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                "No s’ha pogut revocar l’accés amb Google; el token local s’ha conservat.",
            ) from error
    with CONNECTION_LOCK:
        try:
            GMAIL_TOKEN_FILE.unlink(missing_ok=True)
        except OSError as error:
            raise IntegrationError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Google ha revocat l’accés, però no s’ha pogut eliminar el token local.",
            ) from error
    return {"connected": False}


def validate_mcp_endpoint(endpoint):
    if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 2048:
        raise ValueError("Indica una URL MCP vàlida (màxim 2.048 caràcters).")
    parsed = urllib.parse.urlsplit(endpoint.strip())
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("El port de l’endpoint MCP no és vàlid.") from error
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("El port de l’endpoint MCP ha de ser entre 1 i 65.535.")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(char) <= 32 for char in endpoint)
    ):
        raise ValueError(
            "Els servidors MCP han d’usar HTTPS, sense credencials, query string ni fragment a la URL."
        )
    hostname = parsed.hostname.rstrip(".").casefold()
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
        raise ValueError("No s’admeten destinacions locals ni privades com a endpoint MCP remot.")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address and not address.is_global:
        raise ValueError("No s’admeten adreces IP privades o especials com a endpoint MCP.")
    return parsed.geturl()


def _resolve_public_address(hostname, port):
    try:
        records = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "No s’ha pogut resoldre el nom de domini del servidor MCP.",
        ) from error
    addresses = []
    for record in records:
        address = record[4][0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError as error:
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                "El servidor MCP ha retornat una adreça de xarxa invàlida.",
            ) from error
        if not parsed.is_global:
            raise IntegrationError(
                HTTPStatus.FORBIDDEN,
                "L’endpoint MCP resol a una adreça local, privada o especial; s’ha bloquejat la connexió.",
            )
        addresses.append(address)
    if not addresses:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "El nom de domini MCP no té cap adreça pública.",
        )
    return addresses[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, address, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        raw_socket = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)


def _mcp_http(server, payload=None, session_id=None, protocol_version=None, method="POST"):
    parsed = urllib.parse.urlsplit(server["url"])
    port = parsed.port or 443
    address = _resolve_public_address(parsed.hostname, port)
    connection = _PinnedHTTPSConnection(parsed.hostname, port, address, timeout=25)
    target = parsed.path or "/"
    headers = {"Accept": "application/json, text/event-stream"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if server.get("bearer_token"):
        headers["Authorization"] = f"Bearer {server['bearer_token']}"
    if session_id:
        headers["MCP-Session-Id"] = session_id
    if protocol_version:
        headers["MCP-Protocol-Version"] = protocol_version
    try:
        connection.request(method, target, body=body, headers=headers)
        response = connection.getresponse()
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        response_session_id = response.getheader("MCP-Session-Id")
        response_body = response.read(MAX_MCP_RESPONSE_BYTES + 1)
        status = response.status
    except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError) as error:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "No s’ha pogut completar la connexió HTTPS amb el servidor MCP.",
        ) from error
    finally:
        connection.close()

    if len(response_body) > MAX_MCP_RESPONSE_BYTES:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "La resposta MCP supera el màxim local de 2 MB.",
        )
    if method == "DELETE":
        if status not in {200, 202, 204, 404, 405}:
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                f"El servidor MCP no ha pogut tancar la sessió (HTTP {status}).",
            )
        return None, None, status
    if payload and "id" not in payload:
        if status != 202:
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                f"El servidor MCP no ha acceptat la notificació (HTTP {status}).",
            )
        return None, None, status
    if status != 200:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            f"El servidor MCP ha rebutjat la petició (HTTP {status}).",
        )
    if content_type not in {"application/json", "text/event-stream"}:
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            f"Tipus de resposta MCP no compatible: {content_type or 'desconegut'}.",
        )
    session_id = response_session_id
    if session_id and (
        len(session_id) > 1024
        or any(ord(char) < 0x21 or ord(char) > 0x7E for char in session_id)
    ):
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "El servidor MCP ha retornat un identificador de sessió invàlid.",
        )
    return _parse_mcp_response(response_body, content_type, payload["id"]), session_id, status


def _parse_mcp_response(body, content_type, request_id):
    text = body.decode("utf-8", errors="replace")
    candidates = []
    if content_type == "application/json":
        candidates.append(text)
    else:
        for event in re.split(r"\r?\n\r?\n", text):
            data = [
                line[5:].lstrip()
                for line in event.splitlines()
                if line.startswith("data:")
            ]
            if data:
                candidates.append("\n".join(data))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict) or value.get("id") != request_id:
            continue
        if isinstance(value.get("error"), dict):
            message = value["error"].get("message", "error JSON-RPC")
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                f"El servidor MCP ha retornat un error: {str(message)[:500]}",
            )
        result = value.get("result")
        if not isinstance(result, dict):
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                "La resposta MCP no conté un resultat JSON-RPC vàlid.",
            )
        return result
    raise IntegrationError(
        HTTPStatus.BAD_GATEWAY,
        "No s’ha trobat la resposta JSON-RPC esperada del servidor MCP.",
    )


def _mcp_rpc(server, request_id, method, params, session_id, protocol_version):
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": params,
    }
    result, response_session, _ = _mcp_http(
        server,
        payload,
        session_id=session_id,
        protocol_version=protocol_version,
    )
    return result, response_session


def _mcp_notification(server, method, session_id, protocol_version):
    _mcp_http(
        server,
        {"jsonrpc": "2.0", "method": method},
        session_id=session_id,
        protocol_version=protocol_version,
    )


def _mcp_run(server, method, params):
    initial, session_id, _ = _mcp_http(
        server,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "venture-os", "version": "0.1"},
            },
        },
    )
    version = initial.get("protocolVersion")
    call_started = False
    try:
        if version not in MCP_SUPPORTED_VERSIONS:
            raise IntegrationError(
                HTTPStatus.BAD_GATEWAY,
                "El servidor MCP ha negociat una versió de protocol no compatible.",
            )
        _mcp_notification(
            server,
            "notifications/initialized",
            session_id,
            version,
        )
        call_started = True
        result, _ = _mcp_rpc(server, 2, method, params, session_id, version)
    except IntegrationError as operation_error:
        message = str(operation_error)
        if method == "tools/call" and call_started:
            message += (
                " L’eina pot haver completat l’acció encara que no s’hagi rebut la resposta; "
                "verifica l’estat remot abans de repetir-la."
            )
        if session_id:
            try:
                _mcp_http(server, session_id=session_id, protocol_version=version, method="DELETE")
            except IntegrationError as close_error:
                raise IntegrationError(
                    operation_error.status,
                    f"{message} També ha fallat el tancament de la sessió MCP: {close_error}",
                ) from operation_error
        raise IntegrationError(operation_error.status, message) from operation_error
    warning = ""
    if session_id:
        try:
            _mcp_http(server, session_id=session_id, protocol_version=version, method="DELETE")
        except IntegrationError as error:
            warning = f"No s’ha pogut tancar la sessió MCP: {error}"
    return result, warning


def _load_mcp_servers():
    with CONNECTION_LOCK:
        servers = _read_json(MCP_SERVERS_FILE, [])
    if not isinstance(servers, list):
        raise IntegrationError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "El registre local de servidors MCP no té un format vàlid.",
        )
    for server in servers:
        if (
            not isinstance(server, dict)
            or not isinstance(server.get("id"), str)
            or not isinstance(server.get("name"), str)
            or not isinstance(server.get("url"), str)
            or not isinstance(server.get("bearer_token", ""), str)
            or len(server.get("bearer_token", "")) > 4096
            or (
                server.get("bearer_token", "")
                and not re.fullmatch(
                    r"[A-Za-z0-9._~+/-]+=*",
                    server.get("bearer_token", ""),
                )
            )
        ):
            raise IntegrationError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "El registre local de servidors MCP conté una entrada invàlida.",
            )
    return servers


def _public_mcp_server(server):
    return {
        "id": server["id"],
        "name": server["name"],
        "url": server["url"],
        "has_bearer_token": bool(server.get("bearer_token")),
    }


def mcp_list_servers():
    return [_public_mcp_server(server) for server in _load_mcp_servers()]


def mcp_add_server(name, endpoint, bearer_token=""):
    name = name.strip() if isinstance(name, str) else ""
    bearer_token = bearer_token.strip() if isinstance(bearer_token, str) else ""
    if not name or len(name) > 80:
        raise ValueError("El nom del servidor MCP ha de tenir entre 1 i 80 caràcters.")
    if any(ord(char) < 32 for char in name):
        raise ValueError("El nom del servidor conté caràcters no permesos.")
    if len(bearer_token) > 4096 or (
        bearer_token
        and not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", bearer_token)
    ):
        raise ValueError("El token MCP és invàlid o supera els 4.096 caràcters.")
    endpoint = validate_mcp_endpoint(endpoint)
    with CONNECTION_LOCK:
        servers = _load_mcp_servers()
        if any(server["name"].casefold() == name.casefold() for server in servers):
            raise ValueError("Ja hi ha un servidor MCP amb aquest nom.")
        if len(servers) >= 50:
            raise ValueError("El màxim local és de 50 servidors MCP.")
        server = {
            "id": str(uuid.uuid4()),
            "name": name,
            "url": endpoint,
            "bearer_token": bearer_token,
        }
        servers.append(server)
        _write_private_json(MCP_SERVERS_FILE, servers)
    return _public_mcp_server(server)


def _find_mcp_server(server_id):
    if not isinstance(server_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", server_id):
        raise ValueError("Identificador MCP invàlid.")
    for server in _load_mcp_servers():
        if server["id"] == server_id:
            validate_mcp_endpoint(server["url"])
            return server
    raise IntegrationError(HTTPStatus.NOT_FOUND, "No s’ha trobat el servidor MCP.")


def mcp_delete_server(server_id):
    if not isinstance(server_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", server_id):
        raise ValueError("Identificador MCP invàlid.")
    with CONNECTION_LOCK:
        servers = _load_mcp_servers()
        remaining = [server for server in servers if server.get("id") != server_id]
        if len(remaining) == len(servers):
            raise IntegrationError(HTTPStatus.NOT_FOUND, "No s’ha trobat el servidor MCP.")
        _write_private_json(MCP_SERVERS_FILE, remaining)
    return {"deleted": True}


def mcp_discover_tools(server_id):
    server = _find_mcp_server(server_id)
    result, warning = _mcp_run(server, "tools/list", {})
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise IntegrationError(
            HTTPStatus.BAD_GATEWAY,
            "El servidor MCP no ha retornat una llista d’eines vàlida.",
        )
    valid_tools = []
    for tool in tools:
        if (
            isinstance(tool, dict)
            and isinstance(tool.get("name"), str)
            and isinstance(tool.get("inputSchema", {}), dict)
        ):
            valid_tools.append(
                {
                    "name": tool["name"][:200],
                    "description": str(tool.get("description", ""))[:2000],
                    "inputSchema": tool.get("inputSchema", {}),
                }
            )
    return {"tools": valid_tools, "warning": warning}


def mcp_call_tool(server_id, name, arguments, confirm=False):
    if confirm is not True:
        raise ValueError("Confirma explícitament cada crida a una eina MCP.")
    if not isinstance(name, str) or not name or len(name) > 200:
        raise ValueError("Nom d’eina MCP invàlid.")
    if not isinstance(arguments, dict):
        raise ValueError("Els arguments de l’eina han de ser un objecte JSON.")
    encoded_arguments = json.dumps(arguments).encode("utf-8")
    if len(encoded_arguments) > 20_000:
        raise ValueError("Els arguments de l’eina MCP superen els 20.000 bytes.")
    server = _find_mcp_server(server_id)
    result, warning = _mcp_run(
        server,
        "tools/call",
        {"name": name, "arguments": arguments},
    )
    return {"result": result, "warning": warning}
