"""Account identities and shared Codex and Google quota snapshots."""

import asyncio
import time

from .acp import cli, quota
from .errors import NexusError
from .events import now


class AccountLimits:
    def __init__(self, service):
        self.service = service
        self.identities = {}
        self.usage = {}
        self.cached = None
        self.expires = 0
        self.revision = 0
        self.lock = asyncio.Lock()

    def invalidate(self, machine_id=None, *, identity=False):
        self.expires = 0
        self.revision += 1
        if identity:
            self.identities.pop(machine_id, None)

    async def _identity(self, machine):
        machine_id = machine["id"]
        if machine["status"] != "connected":
            return self.identities.get(machine_id, {}), None
        try:
            result = await self.service.rpc(machine_id, "account/read", {"refreshToken": False})
            account = result.get("account") or {}
            auth_type = account.get("type") or "loggedOut"
            provider_name = None
            if result.get("requiresOpenaiAuth") is False and auth_type not in {
                "amazonBedrock",
                "gcp",
            }:
                auth_type = "external"
                config = (await self.service.rpc(machine_id, "config/read", {}))["config"]
                provider = config.get("model_provider") or "openai"
                provider_name = (config.get("model_providers") or {}).get(provider, {}).get("name")
                provider_name = provider_name or provider
            identity = {
                "authType": auth_type,
                "providerName": provider_name,
                "userId": result.get("userId"),
                "accountId": (result.get("workspaceRouting") or {}).get("chatgptAccountId"),
                "email": account.get("email"),
                "planType": account.get("planType"),
                "workspaceName": account.get("workspaceName"),
            }
            self.identities[machine_id] = identity
            return identity, None
        except NexusError as error:
            return self.identities.get(machine_id, {}), error.detail()

    async def _limits(self, account):
        previous = self.usage.get(account["id"], {})
        account.update(usage=previous.get("usage"), updatedAt=previous.get("updatedAt"))
        failure = next((machine for machine in account["machines"] if machine.get("error")), None)
        account.update(
            error=failure["error"] if failure else "机器未连接",
            errorDetail=failure.get("errorDetail") if failure else None,
        )
        for machine in account["machines"]:
            if machine["status"] != "connected" or machine.get("error"):
                continue
            try:
                result = await self.service.rpc(machine["id"], "account/rateLimits/read", {})
                if (
                    account["accountId"]
                    and result.get("accountId")
                    and account["accountId"] != result["accountId"]
                ):
                    self.invalidate(machine["id"], identity=True)
                    raise NexusError("账号已切换，请刷新")
                account.update(usage=result, updatedAt=now(), error=None, errorDetail=None)
                self.usage[account["id"]] = {
                    "usage": account["usage"],
                    "updatedAt": account["updatedAt"],
                }
                return
            except NexusError as error:
                account["error"] = str(error)
                account["errorDetail"] = error.detail()

    async def _google(self, machines, refresh):
        hosts = self.service.agy.hosts.copy()

        async def identify(machine):
            host = hosts.get(machine["id"])
            if not host or machine["status"] != "connected":
                return None
            if refresh:
                return await host.identity()
            await host.identified.wait()
            return host.email

        identities = await asyncio.gather(*(identify(machine) for machine in machines))
        accounts = {}
        for machine, email in zip(machines, identities):
            if not email:
                continue
            key = f"google:{email}"
            account = accounts.setdefault(
                key,
                {
                    "id": key,
                    "email": email,
                    "provider": "google",
                    "providerName": "Google",
                    "authType": "google",
                    "planType": hosts[machine["id"]].plan,
                    "machines": [],
                    **self.usage.get(key, {}),
                },
            )
            account["machines"].append(
                {field: machine[field] for field in ("id", "name", "status")}
            )

        async def limits(account):
            for member in account["machines"]:
                try:
                    output = await cli(self.service.machine(member["id"]), "usage", "--json")
                    snapshot = {"usage": quota(output), "updatedAt": now()}
                    self.usage[account["id"]] = snapshot
                    account.update(snapshot, error=None, errorDetail=None)
                    return
                except NexusError as exc:
                    account.update(error=str(exc), errorDetail=exc.detail())

        await asyncio.gather(*(limits(account) for account in accounts.values()))
        return list(accounts.values())

    async def read(self, *, refresh=False):
        async with self.lock:
            if not refresh and self.cached is not None and time.monotonic() < self.expires:
                return self.cached
            revision = self.revision
            machines = await self.service.machines()
            identities = await asyncio.gather(*(self._identity(machine) for machine in machines))
            accounts, others = {}, []
            for machine, (identity, error) in zip(machines, identities):
                member = {key: machine[key] for key in ("id", "name", "status")}
                member["error"] = error["message"] if error else machine.get("error")
                member["errorDetail"] = error or machine.get("errorDetail")
                if identity.get("authType") != "chatgpt":
                    others.append(
                        {**member, **identity, "authType": identity.get("authType", "unavailable")}
                    )
                    continue
                # Missing IDs keep a machine separate until Codex supplies its identity.
                key = f"{identity['userId'] or machine['id']}:{identity['accountId'] or machine['id']}"
                if key not in accounts:
                    accounts[key] = {**identity, "id": key, "machines": []}
                accounts[key]["machines"].append(member)
            _, google = await asyncio.gather(
                asyncio.gather(*(self._limits(account) for account in accounts.values())),
                self._google(machines, refresh),
            )
            self.cached = {"accounts": [*accounts.values(), *google], "otherMachines": others}
            self.expires = time.monotonic() + 30 if revision == self.revision else 0
            return self.cached
