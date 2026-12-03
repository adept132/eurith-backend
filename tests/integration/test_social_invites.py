from urllib.parse import urlsplit


async def test_invite_matches_id_and_revocation_disables_link(client, monkeypatch):
    monkeypatch.setenv("SOCIAL_INVITE_ORIGIN", "https://qa.example.org")
    profile = (await client.post("/social/me", data={"nickname": "Аня"})).json()
    issued = await client.post("/social/invites")
    assert issued.status_code == 201
    invitation = issued.json()
    assert invitation["url"].startswith("https://qa.example.org/invite/")
    token = urlsplit(invitation["url"]).path.rsplit("/", 1)[1]
    path = f"/social/invites/resolve/{token}"
    assert (await client.get(path)).json() == profile
    links = (await client.get("/social/invites")).json()
    assert links[0]["invite_id"] == invitation["invite_id"]
    assert token not in str(links)
    assert (await client.delete(f"/social/invites/{invitation['invite_id']}")).status_code == 204
    assert (await client.get(path)).status_code == 404


async def test_anonymous_fallback_has_no_profile_data(client):
    profile = (await client.post("/social/me", data={"nickname": "Hidden nickname"})).json()
    page = await client.get("/invite/example")
    assert page.status_code == 200
    assert "Hidden nickname" not in page.text
    assert profile["profile_id"] not in page.text
    assert page.headers["cache-control"] == "no-store"
