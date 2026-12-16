import asyncio
from pathlib import Path

import httpx
from test_harness_flow import EXAMPLE, LONG, offline_factory

from issue_brief.harness.api import create_harness_app
from issue_brief.harness.config import Settings
from issue_brief.harness.mission import Harness

TOKEN = "t0ken"
HEADERS = {"x-harness-token": TOKEN}


def with_server(tmp_path: Path, scenario, llm=None, **changes):  # type: ignore[no-untyped-def]
    harness = Harness(
        Settings(home=tmp_path / "home", issues=EXAMPLE, **{"self_test": True, **changes}),
        llm_factory=offline_factory(llm),
    )
    app = create_harness_app(harness, TOKEN, EXAMPLE)

    async def main() -> None:
        async with harness.running():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
                await scenario(c, harness)

    asyncio.run(main())


def test_writes_need_the_page_token_and_a_local_host(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        body = {"mission": LONG, "backend": "offline"}
        assert (await c.post("/harness/missions", json=body)).status_code == 403
        bad = await c.post("/harness/missions", json=body, headers={"x-harness-token": "no"})
        assert bad.status_code == 403
        cross = await c.post(
            "/harness/missions", json=body, headers={**HEADERS, "origin": "http://evil.example"}
        )
        assert cross.status_code == 403
        rebound = await c.get("/harness/config", headers={"host": "evil.example"})
        assert rebound.status_code == 403
        assert (await c.get("/harness/config")).status_code == 200
        assert h.store.all() == []  # none of the refused requests created anything

    with_server(tmp_path, scenario)


def test_index_embeds_the_token_and_triage_api_still_works(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        page = await c.get("/")
        assert (
            page.status_code == 200 and TOKEN in page.text and "__HARNESS_TOKEN__" not in page.text
        )
        assert page.headers["cache-control"] == "no-store"
        assert (await c.get("/health")).json() == {"status": "ok", "source": "snapshot"}
        triage = await c.post("/v1/triage", json={"backend": "offline"})
        assert [x["issue_id"] for x in triage.json()["recommendations"]] == [12, 17, 22]

    with_server(tmp_path, scenario)


async def settle(h: Harness) -> None:
    await h.idle()


def test_whole_mission_over_http(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        created = await c.post(
            "/harness/missions", json={"mission": "Brief me", "backend": "offline"}, headers=HEADERS
        )
        assert created.status_code == 201
        mid = created.json()["id"]
        await settle(h)
        view = (await c.get(f"/harness/missions/{mid}")).json()
        assert view["phase"] == "clarifying" and view["questions"][0]["options"]
        wrong = await c.post(
            f"/harness/missions/{mid}/answers", json={"answers": {}}, headers=HEADERS
        )
        assert wrong.status_code == 422
        answers = {"answers": {"deliverable": "A prioritised brief of the open issues"}}
        assert (
            await c.post(f"/harness/missions/{mid}/answers", json=answers, headers=HEADERS)
        ).status_code == 202
        await settle(h)
        view = (await c.get(f"/harness/missions/{mid}")).json()
        assert view["phase"] == "awaiting_approval" and view["plan"]["estimates"]["task_count"] == 3
        early = await c.get(f"/harness/missions/{mid}/files")
        assert early.json() == {"files": []}  # nothing executed before approval
        stale = {"call_id": view["pending"]["id"], "plan_hash": "f" * 16}
        refused = await c.post(f"/harness/missions/{mid}/approve", json=stale, headers=HEADERS)
        assert refused.status_code == 409
        approval = {"call_id": view["pending"]["id"], "plan_hash": view["plan_digest"]}
        assert (
            await c.post(f"/harness/missions/{mid}/approve", json=approval, headers=HEADERS)
        ).status_code == 202
        await settle(h)
        view = (await c.get(f"/harness/missions/{mid}")).json()
        assert view["phase"] == "done" and view["validations"][0]["passed"]
        listing = (await c.get(f"/harness/missions/{mid}/files")).json()["files"]
        assert listing == ["brief.md", "report.json"]
        assert "# Issue brief" in (await c.get(f"/harness/missions/{mid}/files/brief.md")).text
        events = (await c.get(f"/harness/missions/{mid}/events?after=0")).json()
        assert any(e["kind"] == "validation" for e in events["events"])
        assert (await c.get(f"/harness/missions/{mid}/events?after={events['next']}")).json()[
            "events"
        ] == []

    with_server(tmp_path, scenario)


def test_file_endpoint_cannot_read_outside_the_workspace(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        mid = (
            await c.post(
                "/harness/missions", json={"mission": LONG, "backend": "offline"}, headers=HEADERS
            )
        ).json()["id"]
        await settle(h)
        for path in ("../state.json", "..%2Fstate.json", "%2Fetc%2Fpasswd", "a/../../state.json"):
            response = await c.get(f"/harness/missions/{mid}/files/{path}")
            assert response.status_code in (404, 422)
            assert "phase" not in response.text
        assert (await c.get("/harness/missions/not-an-id")).status_code == 404
        assert (await c.get("/harness/missions/aaaaaaaaaaaa")).status_code == 404

    with_server(tmp_path, scenario)


def test_cancel_endpoint_and_unknown_backend(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        mid = (
            await c.post(
                "/harness/missions", json={"mission": LONG, "backend": "offline"}, headers=HEADERS
            )
        ).json()["id"]
        await settle(h)
        assert (await c.post(f"/harness/missions/{mid}/cancel", headers=HEADERS)).status_code == 202
        await settle(h)
        assert (await c.get(f"/harness/missions/{mid}")).json()["phase"] == "cancelled"
        assert (await c.post(f"/harness/missions/{mid}/cancel", headers=HEADERS)).status_code == 409
        bad = await c.post(
            "/harness/missions", json={"mission": "x", "backend": "openai"}, headers=HEADERS
        )
        assert bad.status_code == 422

    with_server(tmp_path, scenario)


def test_notifications_schedules_and_memory_endpoints(tmp_path: Path) -> None:
    async def scenario(c: httpx.AsyncClient, h: Harness) -> None:
        # instructions: the person writes them; writes need the token
        assert (await c.put("/harness/memory/instructions", json={"text": "x"})).status_code == 403
        saved = await c.put(
            "/harness/memory/instructions", json={"text": "Be brief."}, headers=HEADERS
        )
        assert (
            saved.status_code == 200
            and (await c.get("/harness/memory")).json()["instructions"].strip() == "Be brief."
        )
        too_long = await c.put(
            "/harness/memory/instructions", json={"text": "x" * 5000}, headers=HEADERS
        )
        assert too_long.status_code == 422

        # schedules: bounded frequency, token required, cancellable
        body = {"mission": LONG, "every_minutes": 60, "backend": "offline"}
        assert (await c.post("/harness/schedules", json=body)).status_code == 403
        too_often = await c.post(
            "/harness/schedules", json={**body, "every_minutes": 1}, headers=HEADERS
        )
        assert too_often.status_code == 422
        created = await c.post("/harness/schedules", json=body, headers=HEADERS)
        assert created.status_code == 201
        sid = created.json()["id"]
        assert [s["id"] for s in (await c.get("/harness/schedules")).json()] == [sid]
        assert (await c.delete(f"/harness/schedules/{sid}")).status_code == 403
        assert (await c.delete(f"/harness/schedules/{sid}", headers=HEADERS)).status_code == 200
        assert (await c.get("/harness/schedules")).json() == []
        assert (await c.delete(f"/harness/schedules/{sid}", headers=HEADERS)).status_code == 404

        # notifications: a plan waiting for approval shows up once, and can be dismissed
        mid = (
            await c.post(
                "/harness/missions", json={"mission": LONG, "backend": "offline"}, headers=HEADERS
            )
        ).json()["id"]
        for _ in range(100):
            feed = (await c.get("/harness/notifications?unseen=true")).json()["messages"]
            if feed:
                break
            await asyncio.sleep(0.05)
        assert [m["kind"] for m in feed] == ["approval_needed"] and feed[0]["mission_id"] == mid
        assert (await c.post(f"/harness/notifications/{feed[0]['id']}/seen")).status_code == 403
        await c.post(f"/harness/notifications/{feed[0]['id']}/seen", headers=HEADERS)
        assert (await c.get("/harness/notifications?unseen=true")).json()["messages"] == []
        config = (await c.get("/harness/config")).json()
        assert config["state"] == "sqlite" and config["worker"] is True

    with_server(tmp_path, scenario, dispatch_tick=0.05)
