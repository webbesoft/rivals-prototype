"""
ASGI config for rivalspy project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/
"""

import asyncio
import os

import django
from django.core.handlers.asgi import ASGIHandler


class DisconnectSafeASGIHandler(ASGIHandler):
    async def run_get_response(self, request):
        # A cancelled sync middleware call can leak its executor into request_finished.
        # Isolate its context until https://github.com/django/asgiref/issues/621 is fixed.
        # django-types omits this ASGIHandler method.
        response = super().run_get_response(request)  # ty: ignore[missing-attribute]
        return await asyncio.create_task(response)


os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rivalspy.settings")

django.setup(set_prefix=False)
django_application = DisconnectSafeASGIHandler()

from rivals_mcp.server import create_app

mcp_application = create_app()


async def application(scope, receive, send):
    if scope["type"] == "lifespan" or (
        scope["type"] == "http" and scope.get("path") == "/mcp"
    ):
        return await mcp_application(scope, receive, send)
    return await django_application(scope, receive, send)
