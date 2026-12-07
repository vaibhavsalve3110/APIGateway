"""Push every API's gateway configuration again, from what the database says it should be.

    python tools/resync_gateway.py --dry-run
    python tools/resync_gateway.py

Run it from backend-python, with the stack up and the same environment the service has (it reads
DATABASE_URL, the APISIX admin keys and GATEWAY_REDIS_PASSWORD from .env exactly as the service
does). Inside the container:

    docker compose --profile app exec backend-python python tools/resync_gateway.py

-------------------------------------------------------------------------------- why this exists

A route is written to APISIX when an API is created, edited, published or withdrawn, and at no other
time. So a route carries whatever the *gateway configuration* looked like on the day it was last
touched — and that configuration includes things the API itself has nothing to do with: the upstream
scheme, the rate-limit plugin's settings, and the Valkey host, port and password.

Change one of those and every existing route is silently stale. That is not hypothetical: on
2026-11-02 Valkey went from no password to requiring one, and the 29 routes already published had no
`redis_password` in them. Nothing failed at the time, because the rate-limit plugin is only reached
on an *authenticated* request — the next real partner call would have been a 500, and the cause
would have been three services away from the symptom.

This is the general answer to that: re-send every route from the current database state and the
current settings. It is idempotent, it is safe to run at any time, and it is the right first move
whenever the gateways and the control plane disagree.

It does **not** invent state. An API that is not ACTIVE, or has no backend URL for an environment,
has its route deleted — which is what `sync_api` does during normal operation, and is why running
this also clears routes left behind by something that failed halfway.

Consumers and credentials are not touched. Those carry a hash of a partner's key, this tool has no
access to the key itself, and re-issuing one would be a far more disruptive act than fixing a route.
"""

import argparse
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.db import dispose, engine  # noqa: E402
from app.gateway import GatewayClient, route_id  # noqa: E402
from app.routers.catalogue import _API_COLUMNS, _api_view  # noqa: E402
from app.settings import Settings, get_settings  # noqa: E402

#: This platform's own route ids, as gateway.route_id builds them. Anything else on the gateway
#: belongs to somebody else and is never touched.
ROUTE_ID = re.compile(r"api-([0-9a-fA-F-]{36})-(?:sbx|prd)")


async def main(dry_run: bool, prune: bool) -> int:
    try:
        return await _run(dry_run, prune)
    finally:
        # Inside this loop, not after it. The engine is cached and bound to the loop that created
        # it, so disposing from a second asyncio.run() raises "Event loop is closed" — which is
        # exactly what the first version of this file did, after the work had already succeeded.
        await dispose()


async def _run(dry_run: bool, prune: bool) -> int:
    settings = get_settings()
    if not settings.gateway_sync_enabled:
        print("GATEWAY_SYNC_ENABLED is off — this platform is not managing any gateway routes.")
        return 0

    print(f"Sandbox admin:    {settings.apisix_sandbox_admin_url}")
    print(f"Production admin: {settings.apisix_production_admin_url}")
    print(f"Rate-limit store: {settings.gateway_redis_host}:{settings.gateway_redis_port}"
          f" (password {'set' if settings.gateway_redis_password else 'NOT set'})")
    print()

    async with engine().connect() as conn:
        rows = (await conn.execute(text(f"SELECT {_API_COLUMNS} FROM api_definition ORDER BY name"))).all()
    apis = [_api_view(row) for row in rows]

    publish = [a for a in apis if a["status"] == "ACTIVE"]
    print(f"{len(apis)} API(s) in the database; {len(publish)} ACTIVE.")
    for api in apis:
        for environment in ("SANDBOX", "PRODUCTION"):
            backend = (
                api["backendUrlProduction"] if environment == "PRODUCTION"
                else api["backendUrlSandbox"]
            )
            wanted = api["status"] == "ACTIVE" and bool(backend and backend.strip())
            verb = "PUT " if wanted else "DEL "
            print(f"  {verb} {environment:10} {route_id(api['id'], environment)}  {api['name']}")

    orphans = await find_orphans({a["id"] for a in apis}, settings)
    if orphans:
        print()
        print(f"{len(orphans)} orphan route(s) — routes this platform published for an API that is "
              f"no longer in the database:")
        for environment, rid, name in orphans:
            print(f"  {environment:10} {rid}  {name}")
        if not prune:
            print("  (pass --prune to delete them)")

    if dry_run:
        print()
        print("--dry-run: nothing was sent.")
        return 0

    print()
    client = GatewayClient()
    failed = 0
    for api in apis:
        try:
            await client.sync_api(api)
        except Exception as exc:  # noqa: BLE001 - one bad API must not stop the rest
            failed += 1
            print(f"  FAILED {api['name']}: {exc}")
    print(f"Re-sent {len(apis) - failed} of {len(apis)}; {failed} failed.")

    if prune and orphans:
        removed = 0
        for environment, rid, _ in orphans:
            try:
                await client._request("DELETE", environment, f"/routes/{rid}")
                removed += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"  FAILED to delete {rid}: {exc}")
        print(f"Deleted {removed} orphan route(s).")

    return 1 if failed else 0


async def find_orphans(
    known_api_ids: set[str], settings: Settings
) -> list[tuple[str, str, str]]:
    """Routes on either gateway whose API this database does not have.

    Matched only against this platform's own route-id pattern, `api-<uuid>-sbx|prd`, so a route
    somebody created by hand or another system owns is never a candidate for deletion. Left behind
    most often by a test run that died before its cleanup — this stack had 26 of them.
    """
    found: list[tuple[str, str, str]] = []
    for environment, base, key in (
        ("SANDBOX", settings.apisix_sandbox_admin_url, settings.apisix_sandbox_admin_key),
        ("PRODUCTION", settings.apisix_production_admin_url, settings.apisix_production_admin_key),
    ):
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                reply = await client.get(
                    f"{base}/apisix/admin/routes", headers={"X-API-KEY": key}
                )
            reply.raise_for_status()
            listed = reply.json().get("list") or []
        except Exception as exc:  # noqa: BLE001 - reporting beats refusing to run at all
            print(f"  could not list {environment} routes ({exc}); skipping orphan check")
            continue
        for item in listed:
            value = item.get("value", item)
            rid = str(value.get("id", ""))
            match = ROUTE_ID.fullmatch(rid)
            if match and match.group(1) not in known_api_ids:
                found.append((environment, rid, str(value.get("name", "?"))))
    return found


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be sent, send nothing")
    parser.add_argument("--prune", action="store_true",
                        help="also delete routes for APIs this database no longer has")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.dry_run, args.prune)))
