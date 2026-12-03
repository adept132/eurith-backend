from io import BytesIO
from uuid import uuid4

from PIL import Image


async def test_profile_is_opt_in_and_queryable_by_exact_id(client):
    initial = await client.get("/social/me")
    assert initial.status_code == 200
    assert initial.json() == {"profile": None}

    created = await client.post("/social/me", data={"nickname": "  Друзья  "})
    assert created.status_code == 201
    card = created.json()
    assert set(card) == {"profile_id", "nickname", "has_avatar", "relation"}
    assert card["nickname"] == "Друзья"
    assert card["relation"] == "self"
    assert (await client.get(f"/social/profiles/{card['profile_id']}")).json() == card
    assert (await client.get(f"/social/profiles/{uuid4()}")).status_code == 404


async def test_same_create_replay_keeps_id_and_avatar(client):
    file = BytesIO()
    Image.new("RGB", (640, 320), color="blue").save(file, format="PNG")

    async def create():
        return await client.post(
            "/social/me",
            data={"nickname": "Аня"},
            files={"avatar": ("avatar.png", file.getvalue(), "image/png")},
        )

    first = await create()
    second = await create()
    assert first.status_code == 201
    assert second.json() == first.json()
    assert first.json()["has_avatar"] is True
    profile_id = first.json()["profile_id"]
    response = await client.get(f"/social/profiles/{profile_id}/avatar")
    assert response.headers["cache-control"] == "private, no-store"
    with Image.open(BytesIO(response.content)) as avatar:
        assert avatar.format == "JPEG"
        assert avatar.size == (256, 128)
        assert not avatar.getexif()
    assert (await client.delete("/social/me/avatar")).status_code == 204
    assert (await client.get(f"/social/profiles/{profile_id}/avatar")).status_code == 404


async def test_delete_leaves_account_available_and_recreation_has_new_id(client):
    first = await client.post("/social/me", data={"nickname": "Александр"})
    assert first.status_code == 201
    old_id = first.json()["profile_id"]
    assert (await client.delete("/social/me")).status_code == 204
    assert (await client.get("/social/me")).json() == {"profile": None}
    assert (await client.get("/users/me/profile")).status_code == 200
    assert (await client.get(f"/social/profiles/{old_id}")).status_code == 404
    second = await client.post("/social/me", data={"nickname": "Александр"})
    assert second.json()["profile_id"] != old_id


async def test_nickname_counts_graphemes_and_rejects_control_characters(client):
    assert (await client.post("/social/me", data={"nickname": "e\u0301"})).status_code == 422
    assert (await client.post("/social/me", data={"nickname": "a\x00b"})).status_code == 422
    response = await client.post("/social/me", data={"nickname": "А" + "e\u0301" * 31})
    assert response.status_code == 201
