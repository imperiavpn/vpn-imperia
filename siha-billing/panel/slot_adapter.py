"""Panel adapter for slot delivery. No panel requests on the public subscription path."""
import asyncio
import copy
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import quote
from uuid import uuid4

import httpx
from panel import xray_api as api


class PanelError(RuntimeError):
    """Only fixed diagnostic codes are allowed to leave this module."""


@dataclass(frozen=True)
class Snapshot:
    revision: str
    samples: list = field(repr=False)


@dataclass(frozen=True)
class Change:
    email: str
    keys: dict = field(repr=False)
    targets: list = field(repr=False)
    limit: int
    expiry: int
    action: str
    subscription: int


class Panel(Protocol):
    async def snapshot(self, revision: str | None) -> Snapshot: ...
    async def metadata(self) -> list: ...
    async def probe(self, email: str, inputs: list, overrides: dict) -> list: ...
    async def cleanup(self, email: str) -> None: ...
    async def apply_batch(self, changes: list[Change]) -> dict[str, str]: ...


def _validate_result(data, *, missing=False):
    if not isinstance(data, dict):
        raise PanelError("bad_response")
    if data.get("success") is not True:
        if missing and api._looks_like_missing_record(str(data.get("msg",""))):
            return None
        raise PanelError("panel_rejected")
    obj = data.get("obj")
    if isinstance(obj, dict) and (obj.get("nodePending") or any(
            item.get("status") != "applied" for item in obj.get("nodeResults") or [])):
        raise PanelError("node_pending")
    return obj


def _error_code(exc):
    return str(exc) if isinstance(exc, PanelError) else type(exc).__name__


def _match(inputs, ob, remark):
    protocol = ob.get("protocol")
    candidates = [i for i in inputs if i["protocol"] == protocol]
    if len(candidates) > 1:
        network = (ob.get("streamSettings") or {}).get("network")
        same = [i for i in candidates if i.get("network") == network]
        candidates = same or candidates
    if len(candidates) > 1:
        names = [i for i in candidates if i.get("remark") and i["remark"] in remark]
        if names:
            length = max(len(i["remark"]) for i in names)
            candidates = [i for i in names if len(i["remark"]) == length]
    if len(candidates) != 1:
        raise PanelError("ambiguous_inbound")
    return candidates[0]


def _normalize(ob, probe):
    # Fail closed when a new protocol encodes a secret instead of reflecting a known field.
    found = set()
    mapping = {probe[k]: "{"+name+"}" for k,name in
               (("id","uuid"),("password","password"),("auth","auth"))}

    def visit(value):
        if isinstance(value, dict):
            if any(k.lower() in {"privatekey","privatekeyfile","keyfile","certificates","clients",
                                 "authorization","cookie","echserverkeys","secret","presharedkey"}
                   for k in value):
                raise PanelError("unsafe_template")
            return {k:visit(v) for k,v in value.items()}
        if isinstance(value, list):
            return [visit(v) for v in value]
        if isinstance(value, str):
            if value in mapping:
                found.add(mapping[value])
                return mapping[value]
            if value in ("{auth}", "{uuid}", "{password}"):
                raise PanelError("unexpected_placeholder")
        return value

    value = visit(ob)
    encoded = json.dumps(value,ensure_ascii=False)
    if not found or any(probe[k] in encoded for k in ("id","password","auth","email","subId")):
        raise PanelError("unmapped_probe_identity")
    return value


def extract_templates(raw, inputs, probe, overrides, server_id):
    """Strictly identify each outbound, including multiple Hosts variants per inbound."""
    profiles = raw if isinstance(raw,list) else [raw]
    bundles = {i["id"]:[] for i in inputs}
    for profile in profiles:
        if not isinstance(profile,dict):
            raise PanelError("invalid_json_profile")
        for candidate in profile.get("outbounds") or []:
            if candidate.get("protocol") in {"blackhole","dns","freedom","loopback","direct","block"}:
                continue
            inbound = _match(inputs,candidate,str(profile.get("remarks") or ""))
            ob = copy.deepcopy(candidate)
            ob.pop("tag",None)
            settings = ob.get("settings")
            if not isinstance(settings,dict):
                raise PanelError("missing_outbound_settings")
            if settings.get("flow") == "xtls-rprx-vision":
                settings["flow"] = "{flow}"
            ov = overrides.get((server_id,inbound["id"]),{})
            if ov.get("host"):
                settings["address"] = ov["host"]
                if ov.get("port"):
                    settings["port"] = int(ov["port"])
            stream = ob.get("streamSettings") or {}
            manual = api._effective_client_stream(ov,{**inbound,"streamSettings":stream})
            if manual:
                actual = copy.deepcopy(manual)
                if ob["protocol"] == "hysteria":
                    actual.setdefault("hysteriaSettings",{})["auth"] = probe["auth"]
                ob["streamSettings"] = stream = actual
            params = ov.get("url_params") or {}
            for k,field_name in (("sni","serverName"),("fp","fingerprint"),("alpn","alpn")):
                if params.get(k) and "tlsSettings" in stream:
                    arg=params[k]
                    stream["tlsSettings"][field_name] = arg.split(",") if k=="alpn" and isinstance(arg,str) else arg
            transport=stream.get(str(stream.get("network"))+"Settings",{})
            for k in ("path","host"):
                if params.get(k):
                    transport[k]=params[k]
            normalized = _normalize(ob,probe)
            group = bundles[inbound["id"]]
            if normalized not in group:
                group.append(normalized)
    result=[]
    for inbound in inputs:
        variants = bundles[inbound["id"]]
        if not variants:
            raise PanelError("incomplete_probe")
        primary = variants[0]
        if len(variants)>1:
            primary = {**primary,"_alternatives":variants[1:]}
        result.append((inbound["id"],inbound.get("remark") or inbound["protocol"],primary))
    return sorted(result,key=lambda a:a[0])


class XUI:
    def __init__(self, server, client):
        self.server = server
        self.client = client
        self.base = api._base_url(server).rstrip('/')
        self.host = server.get("client_host") or server["host"]
        self.jar = httpx.Cookies()
        self.csrf = None
        if not self.base.startswith("https://"):
            raise PanelError("https_required")

    async def _send(self, method, url, *, headers=None, session=False, **kwargs):
        # Shared connection pool, isolated cookies. Never send panel auth to the JSON port.
        request = self.client.build_request(method,url,headers={"Host":self.host,**(headers or {})},
                                            extensions={"sni_hostname":self.host},timeout=8,**kwargs)
        request.headers.pop("Cookie",None)
        if session:
            self.jar.set_cookie_header(request)
        res=await self.client.send(request,follow_redirects=False)
        if session:
            self.jar.extract_cookies(res)
        if res.status_code!=200:
            raise PanelError("panel_http_"+str(res.status_code))
        return res

    async def _csrf(self):
        r=await self._send("GET",self.base+"/csrf-token",session=True)
        value=_validate_result(r.json())
        if not isinstance(value,str) or not value:
            raise PanelError("csrf_missing")
        return value

    async def authenticate(self):
        if self.server.get("api_token") or self.server.get("_token_configured"):
            auth=await api.get_auth_kwargs(self.client,self.server)
            if not auth:
                raise PanelError("token_unavailable")
            return auth["headers"],False
        if not self.server.get("login") or not self.server.get("password"):
            raise PanelError("credentials_missing")
        if not self.csrf:
            token=await self._csrf()
            r=await self._send("POST",self.base+"/login",session=True,
                headers={"X-CSRF-Token":token,"X-Requested-With":"XMLHttpRequest"},
                json={"username":self.server["login"],"password":self.server["password"]})
            _validate_result(r.json())
            self.csrf=await self._csrf()
        return {"Accept":"application/json","X-CSRF-Token":self.csrf},True

    async def request(self,path,payload=None,*,missing=False,params=None):
        headers,cookie=await self.authenticate()
        res=await self._send("GET" if payload is None else "POST",self.base+path,
            headers=headers,session=cookie,json=payload,params=params)
        return _validate_result(res.json(),missing=missing)

    async def snapshot(self,revision=None):
        obj=await self.request("/panel/api/inbounds/trafficSnapshot",params={
            "structureRevision":revision or "0","omitLastOnline":"1","structureMode":"parts-v1"})
        if not isinstance(obj,dict) or not obj.get("structureRevision") or not isinstance(obj.get("clients"),list):
            raise PanelError("invalid_snapshot")
        return Snapshot(str(obj["structureRevision"]),[
            (v["email"],int(v["up"]),int(v["down"])) for v in obj["clients"] if v["email"]])

    async def metadata(self):
        catalog=await self.request("/panel/api/inbounds/catalog")
        options=await self.request("/panel/api/inbounds/options")
        if not isinstance(catalog,list) or not isinstance(options,list):
            raise PanelError("invalid_catalog")
        ids={r["id"]:r for r in catalog}
        if set(ids)!={i["id"] for i in options}:
            raise PanelError("catalog_changed")
        rows=[{**ids[i["id"]],**i} for i in options if i.get("enable") is True]
        return api._eligible_inbounds(rows,"")

    async def probe(self,email,inputs,overrides):
        if not inputs:
            return []
        values=await self.request("/panel/api/setting/all",{})
        path=values.get("subJsonPath")
        port=int(values.get("subPort") or 0)
        if values.get("subJsonEnable") is not True:
            raise PanelError("json_disabled")
        if not 1<=port<=65535 or not isinstance(path,str) or not re.fullmatch(r"/[A-Za-z0-9._~/-]+",path) or ".." in path or "//" in path:
            raise PanelError("invalid_subscription_settings")
        always_array=values.get("subJsonAlwaysArray",False)
        del values
        data=dict(email=email,id=str(uuid4()),password=secrets.token_hex(16),
                  auth=secrets.token_hex(16),subId=secrets.token_hex(12),enable=True,limitIp=1,
                  expiryTime=int(time.time()*1000)+120000)
        if any(i.get("tlsFlowCapable") for i in inputs):
            data["flow"]="xtls-rprx-vision"
        await self.request(api.URL_CLIENT_ADD,{"client":data,"inboundIds":[i["id"] for i in inputs]})
        url=httpx.URL(self.base).copy_with(port=port,path="/"+path.strip("/")+"/"+data["subId"],query=None)
        r=await self._send("GET",url,headers={"Accept":"application/json"})
        if len(r.content)>8*1024*1024:
            raise PanelError("profile_too_large")
        result=r.json()
        if always_array and not isinstance(result,list):
            raise PanelError("expected_array")
        return extract_templates(result,inputs,data,overrides,self.server["id"])

    async def current(self,email):
        result=await self.request(api.URL_CLIENT_GET.format(email=quote(email,safe="")),missing=True)
        old=(result or {}).get("client")
        if old and old.get("email")!=email:
            raise PanelError("identity_mismatch")
        return old,set((result or {}).get("inboundIds") or [])

    async def cleanup(self,email):
        if not re.fullmatch("imperia-probe-[0-9a-f]{24}",email):
            raise PanelError("invalid_probe_name")
        await self.request(api.URL_CLIENT_DELETE.format(email=email),{},missing=True)
        if (await self.current(email))[0]:
            raise PanelError("probe_still_present")

    @staticmethod
    def _payload(change):
        if not change.targets:
            raise PanelError("no_templates")
        payload=dict(email=change.email,**change.keys,limitIp=change.limit,expiryTime=change.expiry,
                     enable=True,group="sub_"+str(change.subscription))
        if any(o["settings"].get("flow") for _,o in change.targets):
            payload["flow"]="xtls-rprx-vision"
        return payload

    @staticmethod
    def _matches(old, payload):
        return bool(old and (old.get("uuid") or old.get("id"))==payload["id"]
                    and all(old.get(k)==payload[k] for k in ("auth","password","subId","group",
                                                              "limitIp","expiryTime")))

    async def _edit(self,change,ids,payload,old):
        wanted={i for i,_ in change.targets}
        path=quote(change.email,safe="")
        if not self._matches(old,payload):
            await self.request(api.URL_CLIENT_UPDATE.format(email=path),payload)
        for endpoint,delta in ((api.URL_CLIENT_ATTACH,wanted-ids),(api.URL_CLIENT_DETACH,ids-wanted)):
            if delta:
                await self.request(endpoint.format(email=path),{"inboundIds":sorted(delta)})

    async def _verify(self,change):
        old,ids=await self.current(change.email)
        if change.action=="delete":
            ok=not old
        elif change.action=="disable":
            ok=not old or old.get("enable") is False
        else:
            ok=(self._matches(old,self._payload(change)) and old.get("enable") is True
                and ids=={i for i,_ in change.targets})
        if not ok:
            raise PanelError("not_confirmed")

    async def _batch(self,op,items):
        if op=="bulkCreate":
            body=[dict(client=self._payload(c), inboundIds=sorted({i for i,_ in c.targets})) for c in items]
            if len(items)==1:
                return await self.request(api.URL_CLIENT_ADD,body[0])
        else:
            if op=="bulkDel" and len(items)==1:
                return await self.request(api.URL_CLIENT_DELETE.format(email=quote(items[0].email,safe="")),{},missing=True)
            body={"emails":[i.email for i in items]}
        return await self.request("/panel/api/clients/"+op,body)

    async def apply_batch(self, changes):
        # A previous ambiguous write may have succeeded. Verify before every retry.
        errors={}
        groups={}
        for c in changes:
            try:
                old,ids=await self.current(c.email)
                if c.action=="delete":
                    if not old:
                        continue
                    op="bulkDel"
                elif c.action=="disable":
                    if not old or old.get("enable") is False:
                        continue
                    op="bulkDisable"
                elif not old:
                    op="bulkCreate"
                else:
                    payload=self._payload(c)
                    if self._matches(old,payload) and ids=={i for i,_ in c.targets}:
                        if old.get("enable") is True:
                            continue
                        op="bulkEnable"
                    else:
                        await self._edit(c,ids,payload,old)
                        await self._verify(c)
                        continue
                groups.setdefault(op,[]).append(c)
            except Exception as exc:
                errors[c.email]=_error_code(exc)
        for op,items in groups.items():
            try:
                result=await self._batch(op,items)
                skipped={m["email"] for m in ((result or {}).get("skipped") or [])}
            except Exception as exc:
                errors.update({c.email:_error_code(exc) for c in items})
                continue
            for c in items:
                try:
                    if c.email in skipped:
                        raise PanelError("bulk_skipped")
                    await self._verify(c)
                except Exception as exc:
                    errors[c.email]=_error_code(exc)
        return errors

    async def apply(self,email,keys,targets,limit,expiry,remove):
        sid=int(email.rsplit("_",2)[-2]) if email.count("_")>=2 else 0
        change=Change(email,keys,targets,limit,expiry,"delete" if remove else "upsert",sid)
        errors=await self.apply_batch([change])
        if errors:
            raise PanelError(errors[email])
