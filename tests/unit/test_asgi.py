import asyncio
from unittest.mock import Mock

from asgiref.sync import AsyncToSync
from asgiref.testing import ApplicationCommunicator
from django.core.signals import request_finished

from rivalspy.asgi import application


def test_disconnect_during_sync_middleware_handoff_finishes_request(monkeypatch):
    handoff = asyncio.Event()
    resume = asyncio.Event()
    executor_retired = asyncio.Event()
    main_wrap = AsyncToSync.main_wrap
    finish_request = request_finished.asend

    async def pause_first_handoff(self, *args, **kwargs):
        if handoff.is_set():
            return await main_wrap(self, *args, **kwargs)
        # The worker has installed its executor, but its coroutine hasn't started.
        handoff.set()
        await resume.wait()
        try:
            return await main_wrap(self, *args, **kwargs)
        finally:
            executor_retired.set()

    async def finish_after_worker_returns(**kwargs):
        resume.set()
        await executor_retired.wait()
        return await finish_request(**kwargs)

    async def disconnect():
        http = ApplicationCommunicator(
            application,
            {
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "path": "/robots.txt",
                "headers": [(b"host", b"testserver")],
            },
        )
        await http.send_input({"type": "http.request"})
        try:
            async with asyncio.timeout(5):
                await handoff.wait()
                await http.send_input({"type": "http.disconnect"})
                await asyncio.shield(http.future)
        finally:
            resume.set()

    monkeypatch.setattr(AsyncToSync, "main_wrap", pause_first_handoff)
    monkeypatch.setattr(request_finished, "asend", finish_after_worker_returns)
    receiver = Mock()
    request_finished.connect(receiver)
    try:
        asyncio.run(disconnect())
        receiver.assert_called_once()
    finally:
        request_finished.disconnect(receiver)


def test_site_and_mcp_share_the_asgi_entrypoint(settings, monkeypatch):
    from starlette.testclient import TestClient
    from rivals_mcp.server import create_app

    settings.ALLOWED_HOSTS = ["testserver"]
    settings.MCP_ENABLED = True
    monkeypatch.setattr("rivalspy.asgi.mcp_application", create_app())
    with TestClient(application) as http:
        response = http.post("/mcp", json={})
        assert response.status_code == 401
        assert "oauth-protected-resource" in response.headers["WWW-Authenticate"]
        assert http.get("/health").text == "OK"
        assert "Sitemap: http://testserver/sitemap.xml" in http.get("/robots.txt").text
        from xml.etree import ElementTree

        sitemap = ElementTree.fromstring(http.get("/sitemap.xml").content)
        urls = [node.text for node in sitemap.findall(".//{*}loc")]
        assert urls == [
            "http://testserver/",
            "http://testserver/accounts/login/",
            "http://testserver/accounts/signup/",
        ]
