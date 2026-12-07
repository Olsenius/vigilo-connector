"""Vedlegg på pedagogiske planar (news_feed-type pedagogicalPlan).

Berre syntetiske data.
"""
import httpx
import pytest

from tests.test_parent_actions import client, transport  # noqa: F401
from vigilo_connector import client as client_module
from vigilo_connector.config import API_BASE, WEB_API_BASE

PLAN_ID = 'test-plan'
GATEWAY_FILE = f'{API_BASE}/api/files/test-file'
FILESTORAGE = 'https://files.example/filestorage/test-file?sig=test'
OTHER_HOST = 'https://blob.example/container/test-file?sig=test'


def plan(*attachments):
    return {'id': PLAN_ID, 'type': 'pedagogicalPlan', 'title': 'Månadsplan Testavdeling',
            'attachments': list(attachments)}


def att(url, name='plan.txt'):
    return {'id': 'test-att', 'mimeType': 'text/plain', 'name': name, 'url': url}


def web(client, handler):
    client._web.close()
    client._web = httpx.Client(base_url=WEB_API_BASE, transport=httpx.MockTransport(handler))


@pytest.fixture
def api(client):  # noqa: F811
    seen = []

    def run(body, files=None):
        def handler(request):
            seen.append(request)
            assert 'userId' not in request.url.params
            if request.url.path == f'/api/pedagogical-plans/{PLAN_ID}':
                return httpx.Response(200, json=body)
            for url, content in (files or {}).items():
                if str(request.url) == url:
                    return httpx.Response(200, content=content)
            return httpx.Response(404)
        transport(client, handler)
        return seen
    return run


def test_plan_attachment_via_gateway_url_uses_app_auth(client, api):  # noqa: F811
    seen = api(plan(att(GATEWAY_FILE)), {GATEWAY_FILE: 'Måndag: tur til skogen'.encode()})

    out = client.read_post_attachments(PLAN_ID, item_type='pedagogicalPlan')

    assert out == [{'name': 'plan.txt', 'mimeType': 'text/plain',
                    'text': 'Måndag: tur til skogen'}]
    download = seen[-1]
    assert str(download.url) == GATEWAY_FILE
    assert download.headers['Authorization'].startswith('Bearer ')


def test_relative_plan_url_is_resolved_against_gateway(client, api):  # noqa: F811
    seen = api(plan(att('/api/files/test-file')), {GATEWAY_FILE: b'Tysdag: song'})

    out = client.read_pedagogical_plan_attachments(PLAN_ID)

    assert out[0]['text'] == 'Tysdag: song'
    assert seen[-1].headers['Authorization'].startswith('Bearer ')


def test_filestorage_url_is_fetched_without_auth(client, api):  # noqa: F811
    seen = api(plan(att(FILESTORAGE)), {FILESTORAGE: b'Onsdag: maling'})

    out = client.read_pedagogical_plan_attachments(PLAN_ID)

    assert out[0]['text'] == 'Onsdag: maling'
    assert 'Authorization' not in seen[-1].headers


def test_other_host_never_receives_app_token(client, api, monkeypatch):  # noqa: F811
    seen = api(plan(att(OTHER_HOST)))
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(200, content=b'Torsdag: gym',
                              request=httpx.Request('GET', url))
    monkeypatch.setattr(client_module, 'logged_get', fake_get)

    out = client.read_pedagogical_plan_attachments(PLAN_ID)

    assert out[0]['text'] == 'Torsdag: gym'
    assert calls[0][0] == OTHER_HOST
    assert 'headers' not in calls[0][1]
    assert all(r.url.host != 'blob.example' for r in seen)


def test_missing_url_and_failed_download_are_reported(client, api):  # noqa: F811
    api(plan({'id': 'x', 'mimeType': 'text/plain', 'name': 'a.txt'}, att(GATEWAY_FILE)))

    out = client.read_pedagogical_plan_attachments(PLAN_ID)

    assert out[0]['note'] == 'mangler url'
    assert out[1]['note'].startswith('nedlasting/lesing feilet')


@pytest.mark.parametrize('status', [404, 502])
def test_post_lookup_falls_back_to_plan(client, api, status):  # noqa: F811
    api(plan(att(GATEWAY_FILE)), {GATEWAY_FILE: b'Fredag: fest'})
    posts = []

    def web_handler(request):
        posts.append(request)
        return httpx.Response(status)
    web(client, web_handler)

    out = client.read_post_attachments(PLAN_ID)

    assert [r.url.path for r in posts] == [f'/api/posts/{PLAN_ID}']
    assert out[0]['text'] == 'Fredag: fest'


def test_explicit_plan_type_skips_post_lookup(client, api):  # noqa: F811
    api(plan(att(GATEWAY_FILE)), {GATEWAY_FILE: b'Fredag: fest'})
    web(client, lambda request: pytest.fail('posts-oppslag skal ikkje skje'))

    assert client.read_post_attachments(PLAN_ID, item_type='pedagogicalPlan')[0]['text']


def test_post_error_is_kept_when_plan_is_also_missing(client, api):  # noqa: F811
    api(None)
    transport(client, lambda request: httpx.Response(404))
    web(client, lambda request: httpx.Response(502))

    with pytest.raises(httpx.HTTPStatusError) as error:
        client.read_post_attachments('test-missing')
    assert error.value.response.status_code == 502


def test_explicit_post_type_does_not_fall_back(client):  # noqa: F811
    transport(client, lambda request: pytest.fail('plan-oppslag skal ikkje skje'))
    web(client, lambda request: httpx.Response(502))

    with pytest.raises(httpx.HTTPStatusError):
        client.read_post_attachments('test-post', item_type='post')


def test_regular_post_attachments_still_work(client):  # noqa: F811
    def web_handler(request):
        if request.url.path == '/api/posts/test-post':
            return httpx.Response(200, json={'attachments': [
                {'id': 'test-att', 'mimeType': 'text/plain', 'name': 'uke.txt'}]})
        if request.url.path == '/api/posts/test-post/attachments/test-att':
            return httpx.Response(200, content=b'Uke 1')
        return httpx.Response(404)
    web(client, web_handler)

    assert client.read_post_attachments('test-post')[0]['text'] == 'Uke 1'
