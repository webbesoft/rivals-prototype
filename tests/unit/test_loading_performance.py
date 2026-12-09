import gzip
from types import SimpleNamespace

import pytest
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import path


def document(request):
    return HttpResponse("transfer outlook " * 500)


urlpatterns = [path("", document)]


@override_settings(ROOT_URLCONF=__name__, ALLOWED_HOSTS=["testserver"])
@pytest.mark.parametrize("accept_encoding", ["gzip", "identity"])
def test_document_compression_negotiates_with_browser(client, accept_encoding):
    response = client.get("/", HTTP_ACCEPT_ENCODING=accept_encoding)
    assert response.status_code == 200
    original = ("transfer outlook " * 500).encode()
    if accept_encoding == "gzip":
        assert response["Content-Encoding"] == "gzip"
        assert gzip.decompress(response.content) == original
        assert len(response.content) < len(original)
        assert "Accept-Encoding" in response["Vary"]
    else:
        assert response.get("Content-Encoding") is None
        assert response.content == original


def test_next_squad_loads_only_its_pitch_automatically():
    html = render_to_string(
        "pages/teams/squad.html",
        {
            "squad_view": "next",
            "user": SimpleNamespace(team_id=1),
            "team": SimpleNamespace(id=1),
        },
    )
    assert "Loading your next XI" in html and 'hx-trigger="load"' in html
    assert "squad-history-panel" not in html and "Compare paths" not in html


def test_planner_cold_start_waits_for_the_worker():
    html = render_to_string(
        "pages/decisions.html", {"show_window": True, "waiting": True}
    )
    assert "Preparing your first plan." in html
    assert "?results=1" not in html


def test_ai_polling_keeps_card_skeleton_while_queued():
    html = render_to_string("partials/ai_briefing.html", {"ai_state": "queued"})
    assert "skeleton--ai" in html
    assert "Preparing your priorities" not in html
