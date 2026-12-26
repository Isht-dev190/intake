"""The webhook API tells receivers that event values are untrusted (follow-up 89, docs part)."""

from fastapi.routing import APIRoute

from intake_api.webhooks import router


def test_the_create_endpoint_description_says_event_values_are_untrusted() -> None:
    [route] = [
        r
        for r in router.routes
        if isinstance(r, APIRoute) and r.path == "/webhooks" and "POST" in r.methods
    ]
    text = " ".join(route.description.split())
    assert "untrusted text" in text
    assert "escape them before rendering as HTML" in text
    assert "spreadsheet formulas" in text
    assert "LLM" in text
