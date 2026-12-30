"""Тариф на фиксированный срок и независимые настройки пробного доступа."""
import json
import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from stores import users_store

Positive = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2, allow_inf_nan=False)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @field_validator("price", mode="before", check_fields=False)
    @classmethod
    def parse_price(cls, value):
        raw = str(value).strip().replace(",", ".")
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", raw):
            raise ValueError("Цена в рублях должна содержать не более двух знаков после запятой.")
        return Decimal(raw)


class Quota(Input):
    data_quota_gb: Decimal | None = Field(default=None, ge=0, le=2_147_483_647, decimal_places=2)

    @field_validator("data_quota_gb", mode="before")
    @classmethod
    def parse_quota(cls, value):
        if value is None or value == "":
            return None
        raw = str(value).strip().replace(",", ".")
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", raw):
            raise ValueError("Укажите лимит в ГБ с точностью до сотых или оставьте поле пустым.")
        return Decimal(raw) or None


class Tier(Quota):
    devices: Positive
    price: Money


class Offer(Input):
    duration_days: Positive
    pool_ids: list[Positive]

    @field_validator("pool_ids")
    @classmethod
    def unique_pools(cls, ids):
        if len(set(ids)) != len(ids):
            raise ValueError("Пул указан дважды.")
        return sorted(ids)


class Plan(Offer, Quota):
    is_private: StrictBool = False
    id: Positive | None = None
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=10_000)
    is_active: StrictBool
    sort_order: int = Field(default=0, strict=True, ge=-2_147_483_648, le=2_147_483_647)
    base_tickets: int = Field(default=0, strict=True, ge=0, le=2_147_483_647)
    tiers: list[Tier] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_tiers(self):
        if len({t.devices for t in self.tiers}) != len(self.tiers):
            raise ValueError("Для каждого количества устройств укажите только одну цену.")
        if any(t.price == 0 for t in self.tiers):
            raise ValueError("Цена тарифа должна быть больше нуля. Бесплатный доступ задаётся в триале.")
        return self


class Trial(Offer):
    enabled: StrictBool
    price: Money
    device_limit: Positive


class Settings(Input):
    version: Positive
    referral_enabled: StrictBool
    first_bonus: Money
    first_threshold: Money
    referral_percent: Money = Field(le=100)
    allow_referral_spend: StrictBool
    block_spend_during_draw: StrictBool
    ticket_step: Money = Field(gt=0)
    upgrade_proration_unit: Literal["hour", "day", "second"]
    upgrade_proration_rounding: Literal["client", "half_up", "service"]
    order_ttl_minutes: Positive
    hwid_delete_cooldown_minutes: int = Field(default=60, strict=True, ge=0, le=525600)
    promo_cooldown_seconds: int = Field(strict=True, ge=0, le=2_147_483_647)

    @field_validator("first_bonus", "first_threshold", "referral_percent", "ticket_step", mode="before")
    @classmethod
    def parse_amount(cls, value):
        return cls.parse_price(value)


async def settings(conn):
    row = await conn.fetchrow("SELECT * FROM billing_settings WHERE id=1")
    return Settings.model_validate({k: row[k] for k in Settings.model_fields}).model_dump(mode="json")


async def save_settings(conn, value):
    version = await conn.fetchval("""
        UPDATE billing_settings SET referral_enabled=$2,first_bonus=$3,first_threshold=$4,
          referral_percent=$5,allow_referral_spend=$6,block_spend_during_draw=$7,ticket_step=$8,
          order_ttl_minutes=$9,promo_cooldown_seconds=$10,
          upgrade_proration_unit=$11,upgrade_proration_rounding=$12,hwid_delete_cooldown_minutes=coalesce($13,hwid_delete_cooldown_minutes),
          version=version+1,updated_at=now()
        WHERE id=1 AND version=$1 RETURNING version
    """, value.version, value.referral_enabled, value.first_bonus, value.first_threshold,
        value.referral_percent, value.allow_referral_spend, value.block_spend_during_draw,
        value.ticket_step, value.order_ttl_minutes, value.promo_cooldown_seconds,
        value.upgrade_proration_unit, value.upgrade_proration_rounding,
        value.hwid_delete_cooldown_minutes if "hwid_delete_cooldown_minutes" in value.model_fields_set else None)
    if version is None:
        raise Conflict("Настройки изменились. Обновите страницу.")
    return {"settings": await settings(conn)}


class PlanID(Input):
    id: Positive


class Conflict(Exception):
    """The requested edit would discard data used by another section."""


async def catalog(conn):
    plans = await users_store.get_plans(conn, active_only=False)
    links = await conn.fetch("SELECT plan_id, pool_id FROM plan_pools ORDER BY pool_id")
    assigned = {}
    for link in links:
        assigned.setdefault(link["plan_id"], []).append(link["pool_id"])
    for item in plans:
        item["pool_ids"] = assigned.get(item["id"], [])
        item["tiers"] = [
            {"devices": int(n), "price": str(price), "data_quota_gb": item["quota_tiers"].get(n)}
            for n, price in sorted(item["price_tiers"].items(), key=lambda pair: int(pair[0]))
        ] if item["duration_days"] is not None else []
    pools = await conn.fetch("SELECT id, name FROM server_pools ORDER BY sort_order, id")
    trial = await conn.fetchrow("""
        SELECT trial_enabled AS enabled, trial_days AS duration_days,
               trial_price::text AS price, trial_devices AS device_limit,
               ARRAY(SELECT pool_id FROM trial_pools WHERE trial_id = 1 ORDER BY pool_id) AS pool_ids
        FROM billing_settings WHERE id = 1 AND trial_days IS NOT NULL
    """)
    trial_initial_price = await conn.fetchval("SELECT trial_price::text FROM billing_settings WHERE id=1")
    return {"trial_initial_price":trial_initial_price,"items": plans, "pools": [dict(p) for p in pools], "trial": dict(trial) if trial else None,
            "settings": await settings(conn)}


async def check_pools(conn, ids):
    if ids:
        rows = await conn.fetch(
            "SELECT id FROM server_pools WHERE id = ANY($1::int[]) ORDER BY id FOR KEY SHARE", ids)
        if len(rows) != len(ids):
            raise Conflict("Один из пулов больше не существует. Обновите список.")


async def locked_plan(conn, plan_id):
    row = await conn.fetchrow("SELECT duration_days FROM plans WHERE id=$1 FOR UPDATE", plan_id)
    if not row:
        raise Conflict("Тариф уже удалён. Обновите список.")
    if row["duration_days"] is None:
        raise Conflict("Тариф старого формата. Сначала перенесите его условия.")


async def save(conn, plan: Plan):
    # JSONB keys are device counts. Decimal strings preserve kopecks exactly.
    prices = {str(t.devices): format(t.price, ".2f") for t in plan.tiers}
    quotas = {str(t.devices): float(t.data_quota_gb) for t in plan.tiers if t.data_quota_gb}
    values = (plan.name, plan.description, plan.is_active, plan.sort_order,
              plan.duration_days, plan.base_tickets, json.dumps(prices), plan.is_private,
              float(plan.data_quota_gb) if plan.data_quota_gb else None, json.dumps(quotas) if quotas else None)
    await check_pools(conn, plan.pool_ids)
    if plan.id is None:
        # Keep the legacy NOT NULL column inert. No daily rate is derived from a term.
        plan_id = await conn.fetchval("""
            INSERT INTO plans (name, description, is_active, sort_order, duration_days,
                               base_tickets, price_tiers, is_private, data_quota_gb, quota_tiers,
                               billing_period, price_per_day)
            VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10::jsonb,'term',0) RETURNING id
        """, *values)
    else:
        plan_id = plan.id
        await locked_plan(conn, plan_id)
        used = await conn.fetch("SELECT DISTINCT COALESCE(user_count,1) AS n FROM devices WHERE plan_id=$1",
                                plan_id)
        if any(str(row["n"]) not in prices for row in used):
            raise Conflict("Вариант уже используется клиентом. Сохраните его в тарифе.")
        await conn.execute("""
            UPDATE plans SET name=$1, description=$2, is_active=$3, sort_order=$4,
                             duration_days=$5, base_tickets=$6, price_tiers=$7::jsonb,
                             is_private=$8, data_quota_gb=$9, quota_tiers=$10::jsonb WHERE id=$11
        """, *values, plan_id)
        await conn.execute("DELETE FROM plan_pools WHERE plan_id=$1", plan_id)
    await conn.execute("""
        INSERT INTO plan_pools(plan_id, pool_id) SELECT $1, unnest($2::int[])
    """, plan_id, plan.pool_ids)
    return {"id": plan_id}


async def save_trial(conn, trial: Trial):
    await check_pools(conn, trial.pool_ids)
    await conn.execute("""
        UPDATE billing_settings SET trial_enabled=$1,trial_days=$2,trial_price=$3,trial_devices=$4,
            updated_at=now(),version=version+1 WHERE id=1
    """, trial.enabled, trial.duration_days, trial.price, trial.device_limit)
    # Compatibility projection for the existing trial_pools foreign key.
    await conn.execute("""
        INSERT INTO trial_settings (id, enabled, duration_days, price, device_limit)
        VALUES (1,$1,$2,$3,$4)
        ON CONFLICT (id) DO UPDATE SET enabled=excluded.enabled, duration_days=excluded.duration_days,
                                       price=excluded.price, device_limit=excluded.device_limit
    """, trial.enabled, trial.duration_days, trial.price, trial.device_limit)
    await conn.execute("DELETE FROM trial_pools WHERE trial_id=1")
    await conn.execute("INSERT INTO trial_pools(trial_id,pool_id) SELECT 1, unnest($1::int[])",
                       trial.pool_ids)
    return {"enabled": trial.enabled, "trial": trial.model_dump(mode="json")}


async def toggle(conn, plan: PlanID):
    await locked_plan(conn, plan.id)
    active = await conn.fetchval(
        "UPDATE plans SET is_active=NOT is_active WHERE id=$1 RETURNING is_active", plan.id)
    return {"id": plan.id, "is_active": active}


async def delete(conn, plan: PlanID):
    await locked_plan(conn, plan.id)
    # Only plan_pools may cascade. Never delete links maintained by another editor.
    in_use = await conn.fetchval("""
        SELECT EXISTS(SELECT FROM plan_servers WHERE plan_id=$1)
            OR EXISTS(SELECT FROM cdn_front_plans WHERE plan_id=$1)
            OR EXISTS(SELECT FROM edge_domain_plans WHERE plan_id=$1)
            OR EXISTS(SELECT FROM tariff_access WHERE plan_id=$1)
            OR EXISTS(SELECT FROM user_allowed_plans WHERE plan_id=$1)
    """, plan.id)
    if in_use:
        raise Conflict("Есть связанные записи. Выключите тариф вместо удаления.")
    await conn.execute("DELETE FROM plans WHERE id=$1", plan.id)
    return {"id": plan.id}
