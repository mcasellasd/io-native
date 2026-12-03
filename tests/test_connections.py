import base64
from email import message_from_bytes
from email.policy import default
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import connections
import server


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        root = Path(self.tempdir.name)
        self.token_patch = patch.object(connections, "GMAIL_TOKEN_FILE", root / "gmail.json")
        self.servers_patch = patch.object(
            connections,
            "MCP_SERVERS_FILE",
            root / "mcp.json",
        )
        self.token_patch.start()
        self.servers_patch.start()
        self.addCleanup(self.token_patch.stop)
        self.addCleanup(self.servers_patch.stop)

    def test_mcp_registry_keeps_bearer_token_private_and_restricts_url(self):
        with self.assertRaises(ValueError):
            connections.validate_mcp_endpoint("http://example.com/mcp")
        with self.assertRaises(ValueError):
            connections.validate_mcp_endpoint("https://127.0.0.1/mcp")
        with self.assertRaises(ValueError):
            connections.validate_mcp_endpoint("https://example.com/mcp?token=secret")

        server_config = connections.mcp_add_server(
            "Docs",
            "https://mcp.example.com/mcp",
            "secret-token",
        )
        self.assertNotIn("bearer_token", server_config)
        self.assertTrue(server_config["has_bearer_token"])
        self.assertEqual(connections.mcp_list_servers(), [server_config])
        self.assertEqual(
            stat.S_IMODE(connections.MCP_SERVERS_FILE.stat().st_mode),
            0o600,
        )

    def test_gmail_oauth_exchange_persists_refresh_token_restrictively(self):
        state = "test-state"
        with connections.OAUTH_LOCK:
            connections.OAUTH_PENDING[state] = {
                "verifier": "pkce-verifier",
                "redirect_uri": "http://127.0.0.1:12345",
                "expires_at": time.time() + 60,
            }
        self.addCleanup(lambda: connections._discard_oauth_state(state))
        token_response = {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_in": 3600,
            "scope": " ".join(connections.GMAIL_SCOPES),
        }
        with patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": "client-id"}):
            with patch.object(
                connections,
                "_google_json_request",
                return_value=token_response,
            ) as request:
                connections._finish_gmail_oauth(state, "auth-code")

        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["code_verifier"], "pkce-verifier")
        self.assertEqual(payload["code"], "auth-code")
        saved = json.loads(connections.GMAIL_TOKEN_FILE.read_text())
        self.assertEqual(saved["refresh_token"], "refresh-token")
        self.assertEqual(
            stat.S_IMODE(connections.GMAIL_TOKEN_FILE.stat().st_mode),
            0o600,
        )

    def test_gmail_draft_requires_confirmation_and_never_uses_send_endpoint(self):
        with patch.object(connections, "_gmail_api_request", return_value={"id": "draft-id"}) as api:
            with self.assertRaises(ValueError):
                connections.gmail_create_draft(
                    "person@example.com",
                    "Subject",
                    "Body",
                )
            api.assert_not_called()
            result = connections.gmail_create_draft(
                "person@example.com",
                "Subject",
                "Body",
                confirm=True,
            )

        self.assertEqual(result["draft_id"], "draft-id")
        path, kwargs = api.call_args.args[0], api.call_args.kwargs
        self.assertEqual(path, "/users/me/drafts")
        self.assertEqual(kwargs["method"], "POST")
        raw = kwargs["payload"]["message"]["raw"]
        decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        message = message_from_bytes(decoded, policy=default)
        self.assertEqual(message["To"], "person@example.com")
        self.assertEqual(message.get_content().strip(), "Body")

    def test_gmail_search_requires_human_confirmation(self):
        with patch.object(connections, "_gmail_api_request") as api:
            with self.assertRaises(ValueError):
                connections.gmail_search_messages("from:person@example.com")
            api.assert_not_called()

    def test_gmail_read_returns_plain_text_only_after_confirmation(self):
        body = base64.urlsafe_b64encode("hello".encode()).decode().rstrip("=")
        response = {
            "payload": {
                "headers": [{"name": "Subject", "value": "Test"}],
                "mimeType": "text/plain",
                "body": {"data": body},
            }
        }
        with patch.object(connections, "_gmail_api_request", return_value=response) as api:
            with self.assertRaises(ValueError):
                connections.gmail_read_message("message-1")
            api.assert_not_called()
            message = connections.gmail_read_message("message-1", confirm=True)
        self.assertEqual(message["subject"], "Test")
        self.assertEqual(message["body"], "hello")

    def test_mcp_run_initializes_lists_and_closes_session(self):
        server_config = {
            "url": "https://mcp.example.com/mcp",
            "bearer_token": "token",
        }
        with patch.object(
            connections,
            "_mcp_http",
            side_effect=[
                ({"protocolVersion": connections.MCP_PROTOCOL_VERSION}, "session-1", 200),
                (None, None, 202),
                ({"tools": []}, "session-1", 200),
                (None, None, 204),
            ],
        ) as request:
            result, warning = connections._mcp_run(server_config, "tools/list", {})

        self.assertEqual(result, {"tools": []})
        self.assertEqual(warning, "")
        self.assertEqual(request.call_count, 4)
        self.assertEqual(request.call_args.args[0], server_config)
        self.assertEqual(request.call_args.kwargs["method"], "DELETE")

    def test_mcp_tool_requires_explicit_confirmation(self):
        with patch.object(connections, "_find_mcp_server") as find_server:
            with self.assertRaises(ValueError):
                connections.mcp_call_tool(
                    "00000000-0000-0000-0000-000000000000",
                    "send_email",
                    {},
                )
            find_server.assert_not_called()

    def test_mcp_connection_blocks_private_dns_resolution(self):
        server_config = {
            "url": "https://mcp.example.com/mcp",
            "bearer_token": "token",
        }
        local_address = (
            2,
            1,
            6,
            "",
            ("127.0.0.1", 443),
        )
        with patch.object(connections.socket, "getaddrinfo", return_value=[local_address]):
            with self.assertRaises(connections.IntegrationError) as error:
                connections._mcp_http(server_config, {"jsonrpc": "2.0", "id": 1})
        self.assertEqual(error.exception.status, HTTPStatus.FORBIDDEN)

    def test_gmail_send_api_route_does_not_exist(self):
        http_server = ThreadingHTTPServer(("127.0.0.1", 0), server.VentureHandler)
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http_server.server_close)
        self.addCleanup(http_server.shutdown)
        request = Request(
            f"http://127.0.0.1:{http_server.server_address[1]}/api/gmail/send",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=5)
        self.assertEqual(error.exception.code, HTTPStatus.NOT_FOUND)
        error.exception.close()


if __name__ == "__main__":
    unittest.main()
