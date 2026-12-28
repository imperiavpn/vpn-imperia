"""Versioned, atomic publication of public copy and Telegram messages."""

import asyncio
import hashlib
import json

from fastapi import APIRouter
from pydantic import Field

from api.customer import PrivateRoute, error
from core import imperia
from core.cabinet import Input
from stores import config_files, landing_store

router = APIRouter(prefix="/admin/api/v1", route_class=PrivateRoute)


class Publication(Input):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    sections: dict


def validate(value, example, key=""):
    if isinstance(example, dict):
        if not isinstance(value, dict) or set(value) != set(example):
            raise ValueError("Invalid fields")
        return {k: validate(value[k], v, k) for k, v in example.items()}
    if isinstance(example, list):
        if not isinstance(value, list) or not 1 <= len(value) <= 60:
            raise ValueError("Invalid list")
        return [validate(item, example[0]) for item in value]
    limit = (
        48
        if key.endswith("_button")
        else 160
        if key in {"title", "title_line1", "title_line2"}
        else 3500
    )
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\0" in value
        or len(value.encode("utf-16-le")) > limit * 2
    ):
        raise ValueError("Invalid text")
    if key == "pay_button" and value.count("{amount}") != 1:
        raise ValueError("Missing amount")
    return value.strip()


def snapshot():
    raw = config_files.read_file("landing.json")
    defaults = landing_store._example_defaults()
    values = json.loads(raw or "{}")
    merged = landing_store._deep_merge(defaults, values)
    return dict(
        revision=hashlib.sha256(raw.encode()).hexdigest(),
        defaults=defaults,
        sections={k: {f: merged[k][f] for f in section} for k, section in defaults.items()},
    )


def publish(data):
    current = snapshot()
    if data.revision != current["revision"]:
        return error(409, "stale")
    try:
        sections = validate(data.sections, current["defaults"])
        payload = landing_store._deep_merge(landing_store.load(), sections)
        imperia.validate_file("landing.json", payload)
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(content.encode()) > 262144:
            return error(422, "content_size")
    except ValueError:
        return error(422, "invalid_content")
    if not config_files.save_file("landing.json", content, expected=data.revision):
        return error(409, "stale")
    return dict(current, sections=sections, revision=hashlib.sha256(content.encode()).hexdigest())


@router.get("/content")
async def content():
    return await asyncio.to_thread(snapshot)


@router.post("/content")
async def update(data: Publication):
    return await asyncio.to_thread(publish, data)
