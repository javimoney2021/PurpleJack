# Deployment refresh: 2026-08-17
import asyncio
from datetime import date, datetime
from contextlib import AsyncExitStack
import logging
import time
import uuid
import asyncpg
from settings import DATABASE_URL
from core import cache
from core.christmas_rules import (
    GIFT_DAILY_RECIPIENT_LIMIT, GIFT_FEES, GIFT_GAMES, GRINCH_GIFT_COOLDOWN_SECONDS,
    christmas_drop_active, gift_reward, roll_grinch_gifts,
)
from core.config import (
    BRT,
    JUGAR_MIN_BET,
    VIEJA_WAGER_LIMIT,
    vieja_config,
    FAILED_ITEM_LOG_RETENTION_SECONDS,
    GOLPEAR_CHANNEL_ID,
    GOLPEAR_MAX_TIME,
    GOLPEAR_MIN_TIME,
    INVENTORY_ITEM_MAX_QUANTITY,
    LEGACY_LOG_CHANNEL_ID,
    LOG_CHANNEL_ID,
)

logger = logging.getLogger(__name__)

pool = None
_purchase_locks = {}
_economy_locks = {}

MAX_BICHOS_PER_USER = 5
BICHOS_ITEM_EFFECTS = ("regeneracion", "power", "vitamina")
BICHOS_ITEM_ICONS = {"regeneracion": "💚", "power": "⚡", "vitamina": "💊"}
BICHOS_POWER_ATTACK = 5
BICHOS_POWER_DEFENSE = 5
BICHOS_POWER_HOURS = 3
BICHOS_VITAMIN_TRAINING_PCT = 30
BICHOS_VITAMIN_HOURS = 1


async def drop_halloween_tables() -> None:
    """Retira únicamente los datos persistidos del sistema de dulces y Craft."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DROP TABLE IF EXISTS halloween_craft_inventory")
            await conn.execute("DROP TABLE IF EXISTS halloween_craft_items")
            await conn.execute("DROP TABLE IF EXISTS halloween_candy_balances")
            await conn.execute("DROP TABLE IF EXISTS halloween_candy_awards")
    cache._inventory_cache.clear()
    logger.info("Tablas de dulces y Craft retiradas.")


async def init_bichos_tables() -> None:
    """Crea únicamente la base persistente de Bichos World."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_players (
                    user_id BIGINT PRIMARY KEY,
                    nickname TEXT NOT NULL,
                    bcoin_balance BIGINT NOT NULL DEFAULT 0 CHECK (bcoin_balance >= 0),
                    registered_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute(
                "ALTER TABLE bichos_players ADD COLUMN IF NOT EXISTS "
                "bcoin_balance BIGINT NOT NULL DEFAULT 0 CHECK (bcoin_balance >= 0)"
            )
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_owned (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES bichos_players(user_id) ON DELETE CASCADE,
                    species_key TEXT NOT NULL,
                    nickname TEXT,
                    level INTEGER NOT NULL DEFAULT 1 CHECK (level >= 1),
                    acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_objects (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES bichos_players(user_id) ON DELETE CASCADE,
                    item_key TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1 CHECK (quantity > 0),
                    UNIQUE (user_id, item_key)
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_catalog (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL,
                    attack INTEGER NOT NULL CHECK (attack >= 0),
                    defense INTEGER NOT NULL CHECK (defense >= 0),
                    price INTEGER NOT NULL CHECK (price >= 0),
                    active BOOLEAN NOT NULL DEFAULT TRUE
                )
            """)
            await conn.execute(
                "ALTER TABLE bichos_catalog ADD COLUMN IF NOT EXISTS "
                "description TEXT NOT NULL DEFAULT ''"
            )
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_item_catalog (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL,
                    icon TEXT NOT NULL,
                    image_url TEXT NOT NULL DEFAULT '',
                    boost TEXT NOT NULL DEFAULT '',
                    price INTEGER NOT NULL CHECK (price >= 0),
                    consumable BOOLEAN NOT NULL DEFAULT TRUE,
                    active BOOLEAN NOT NULL DEFAULT TRUE
                )
            """)
            await conn.execute(
                "ALTER TABLE bichos_item_catalog ADD COLUMN IF NOT EXISTS "
                "consumable BOOLEAN NOT NULL DEFAULT TRUE"
            )
            await conn.execute(
                "ALTER TABLE bichos_item_catalog ADD COLUMN IF NOT EXISTS "
                "image_url TEXT NOT NULL DEFAULT ''"
            )
            await conn.execute(
                "ALTER TABLE bichos_item_catalog ADD COLUMN IF NOT EXISTS "
                "boost TEXT NOT NULL DEFAULT ''"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS lives "
                "INTEGER NOT NULL DEFAULT 3 CHECK (lives BETWEEN 0 AND 3)"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS equipped "
                "BOOLEAN NOT NULL DEFAULT FALSE"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS boost_attack "
                "INTEGER NOT NULL DEFAULT 0 CHECK (boost_attack >= 0)"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS boost_defense "
                "INTEGER NOT NULL DEFAULT 0 CHECK (boost_defense >= 0)"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS boost_expires_at "
                "TIMESTAMPTZ"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS training_boost_pct "
                "INTEGER NOT NULL DEFAULT 0 CHECK (training_boost_pct >= 0)"
            )
            await conn.execute(
                "ALTER TABLE bichos_owned ADD COLUMN IF NOT EXISTS training_boost_expires_at "
                "TIMESTAMPTZ"
            )
            await conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS bichos_one_equipped_per_player
                ON bichos_owned (user_id) WHERE equipped
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_purchases (
                    token TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    catalog_id BIGINT NOT NULL,
                    price INTEGER NOT NULL CHECK (price >= 0),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_item_purchases (
                    token TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    item_id BIGINT NOT NULL,
                    price INTEGER NOT NULL CHECK (price >= 0),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bichos_item_uses (
                    token TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    item_key TEXT NOT NULL,
                    owned_bicho_id BIGINT,
                    effect TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)


async def get_bichos_registration(user_id: int) -> bool:
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(
            "SELECT 1 FROM bichos_players WHERE user_id=$1", user_id,
        ))


async def get_bichos_balance(user_id: int) -> int:
    async with pool.acquire() as conn:
        balance = await conn.fetchval(
            "SELECT bcoin_balance FROM bichos_players WHERE user_id=$1", user_id,
        )
    return int(balance or 0)


async def register_bichos_player(user_id: int, nickname: str) -> bool:
    nickname = " ".join(nickname.split())[:80] or f"Usuario {user_id}"
    async with pool.acquire() as conn:
        inserted = await conn.fetchval("""
            INSERT INTO bichos_players (user_id, nickname)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO NOTHING
            RETURNING user_id
        """, user_id, nickname)
    return inserted is not None


async def get_owned_bichos(user_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT owned.id, owned.species_key, owned.nickname, owned.level,
                   owned.lives, owned.equipped,
                   CASE WHEN owned.training_boost_expires_at > NOW()
                        THEN owned.training_boost_pct ELSE 0 END AS training_boost_pct,
                   owned.training_boost_expires_at,
                   owned.boost_expires_at,
                   catalog.image_url,
                   catalog.attack AS base_attack,
                   catalog.defense AS base_defense,
                   CASE WHEN owned.boost_expires_at > NOW()
                        THEN owned.boost_attack ELSE 0 END AS active_attack_boost,
                   CASE WHEN owned.boost_expires_at > NOW()
                        THEN owned.boost_defense ELSE 0 END AS active_defense_boost,
                   catalog.attack + CASE WHEN owned.boost_expires_at > NOW()
                        THEN owned.boost_attack ELSE 0 END AS attack,
                   catalog.defense + CASE WHEN owned.boost_expires_at > NOW()
                        THEN owned.boost_defense ELSE 0 END AS defense
            FROM bichos_owned AS owned
            LEFT JOIN bichos_catalog AS catalog ON catalog.name=owned.species_key
            WHERE owned.user_id=$1
            ORDER BY owned.equipped DESC, owned.id ASC
            LIMIT 5
        """, user_id)
    return [dict(row) for row in rows]


async def get_bichos_objects(user_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT owned.item_key, owned.quantity,
                   catalog.icon, catalog.description, catalog.image_url,
                   catalog.boost, catalog.price
            FROM bichos_objects AS owned
            LEFT JOIN bichos_item_catalog AS catalog ON catalog.name=owned.item_key
            WHERE owned.user_id=$1 AND owned.quantity > 0
            ORDER BY owned.item_key
        """, user_id)
    return [dict(row) for row in rows]


async def get_bichos_players_page(exclude_user_id: int, offset: int, limit: int = 10):
    async with pool.acquire() as conn:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM bichos_players WHERE user_id<>$1", exclude_user_id,
        )
        rows = await conn.fetch("""
            SELECT players.user_id, players.nickname,
                   COUNT(owned.id)::INTEGER AS bichos_count
            FROM bichos_players AS players
            LEFT JOIN bichos_owned AS owned ON owned.user_id=players.user_id
            WHERE players.user_id<>$1
            GROUP BY players.user_id, players.nickname
            ORDER BY LOWER(players.nickname), players.user_id
            LIMIT $2 OFFSET $3
        """, exclude_user_id, limit, offset)
    return [dict(row) for row in rows], int(total or 0)


async def get_bichos_catalog() -> list[dict]:
    """Devuelve el catálogo activo usando la caché RAM cuando está disponible."""
    cached = cache.get_bichos_catalog_cache()
    if cached is not None:
        return cached
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, image_url, attack, defense, price
            FROM bichos_catalog
            WHERE active
            ORDER BY id
        """)
    catalog = [dict(row) for row in rows]
    cache.set_bichos_catalog_cache(catalog)
    return catalog


async def add_bichos_catalog(name: str, description: str, image_url: str,
                             attack: int, defense: int, price: int):
    async with pool.acquire() as conn:
        created = await conn.fetchval("""
            INSERT INTO bichos_catalog (
                name, description, image_url, attack, defense, price
            )
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (name) DO NOTHING RETURNING id
        """, name, description, image_url, attack, defense, price)
    cache.clear_bichos_catalog_cache()
    return created


async def purchase_bicho(user_id: int, catalog_id: int, token: str) -> dict:
    """Compra un bicho de forma atómica e idempotente.

    El token identifica una intención de compra concreta. Si la misma
    interacción se repite, la fila única de ``bichos_purchases`` evita
    descontar Bcoins o registrar el bicho por segunda vez.
    """
    if not token:
        return {"ok": False, "reason": "invalid_token"}

    lock = _get_purchase_lock(user_id)
    async with lock:
        async with pool.acquire() as conn:
            async with conn.transaction():
                player = await conn.fetchrow(
                    "SELECT bcoin_balance FROM bichos_players "
                    "WHERE user_id=$1 FOR UPDATE",
                    user_id,
                )
                if not player:
                    return {"ok": False, "reason": "not_registered"}

                bicho = await conn.fetchrow(
                    "SELECT id, name, price FROM bichos_catalog "
                    "WHERE id=$1 AND active",
                    catalog_id,
                )
                if not bicho:
                    return {"ok": False, "reason": "not_found"}

                owned = await conn.fetchval(
                    "SELECT COUNT(*) FROM bichos_owned WHERE user_id=$1",
                    user_id,
                )
                if int(owned or 0) >= MAX_BICHOS_PER_USER:
                    return {
                        "ok": False,
                        "reason": "max_owned",
                        "limit": MAX_BICHOS_PER_USER,
                        "owned": int(owned or 0),
                    }

                price = int(bicho["price"])
                balance = int(player["bcoin_balance"] or 0)
                if balance < price:
                    return {
                        "ok": False,
                        "reason": "insufficient_balance",
                        "balance": balance,
                        "price": price,
                    }

                registered = await conn.fetchval(
                    """
                    INSERT INTO bichos_purchases (token, user_id, catalog_id, price)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (token) DO NOTHING
                    RETURNING token
                    """,
                    token,
                    user_id,
                    catalog_id,
                    price,
                )
                if registered is None:
                    return {"ok": False, "reason": "duplicate"}

                new_balance = await conn.fetchval(
                    """
                    UPDATE bichos_players
                    SET bcoin_balance = bcoin_balance - $2
                    WHERE user_id=$1
                    RETURNING bcoin_balance
                    """,
                    user_id,
                    price,
                )
                owned_id = await conn.fetchval(
                    """
                    INSERT INTO bichos_owned (user_id, species_key)
                    VALUES ($1, $2)
                    RETURNING id
                    """,
                    user_id,
                    bicho["name"],
                )

    return {
        "ok": True,
        "owned_id": owned_id,
        "name": bicho["name"],
        "price": price,
        "balance": int(new_balance or 0),
    }


async def get_bichos_item_catalog() -> list[dict]:
    """Devuelve el catálogo activo de ítems usando la caché RAM."""
    cached = cache.get_bichos_item_catalog_cache()
    if cached is not None:
        return cached
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, image_url, boost, icon, price
            FROM bichos_item_catalog
            WHERE active
            ORDER BY id
        """)
    catalog = [dict(row) for row in rows]
    cache.set_bichos_item_catalog_cache(catalog)
    return catalog


async def add_bichos_item_catalog(name: str, description: str, image_url: str,
                                  boost: str, price: int):
    icon = BICHOS_ITEM_ICONS.get(boost, "🎁")
    async with pool.acquire() as conn:
        created = await conn.fetchval("""
            INSERT INTO bichos_item_catalog (
                name, description, icon, image_url, boost, price
            )
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (name) DO NOTHING RETURNING id
        """, name, description, icon, image_url, boost, price)
    cache.clear_bichos_item_catalog_cache()
    return created


async def purchase_bicho_item(user_id: int, item_id: int, token: str) -> dict:
    """Compra un ítem de Bichos de forma atómica e idempotente."""
    if not token:
        return {"ok": False, "reason": "invalid_token"}

    lock = _get_purchase_lock(user_id)
    async with lock:
        async with pool.acquire() as conn:
            async with conn.transaction():
                player = await conn.fetchrow(
                    "SELECT bcoin_balance FROM bichos_players "
                    "WHERE user_id=$1 FOR UPDATE",
                    user_id,
                )
                if not player:
                    return {"ok": False, "reason": "not_registered"}

                item = await conn.fetchrow(
                    "SELECT id, name, price FROM bichos_item_catalog "
                    "WHERE id=$1 AND active",
                    item_id,
                )
                if not item:
                    return {"ok": False, "reason": "not_found"}

                price = int(item["price"])
                balance = int(player["bcoin_balance"] or 0)
                if balance < price:
                    return {
                        "ok": False,
                        "reason": "insufficient_balance",
                        "balance": balance,
                        "price": price,
                    }

                registered = await conn.fetchval(
                    """
                    INSERT INTO bichos_item_purchases (token, user_id, item_id, price)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (token) DO NOTHING
                    RETURNING token
                    """,
                    token,
                    user_id,
                    item_id,
                    price,
                )
                if registered is None:
                    return {"ok": False, "reason": "duplicate"}

                new_balance = await conn.fetchval(
                    """
                    UPDATE bichos_players
                    SET bcoin_balance = bcoin_balance - $2
                    WHERE user_id=$1
                    RETURNING bcoin_balance
                    """,
                    user_id,
                    price,
                )
                quantity = await conn.fetchval(
                    """
                    INSERT INTO bichos_objects (user_id, item_key, quantity)
                    VALUES ($1, $2, 1)
                    ON CONFLICT (user_id, item_key)
                    DO UPDATE SET quantity = bichos_objects.quantity + 1
                    RETURNING quantity
                    """,
                    user_id,
                    item["name"],
                )

    return {
        "ok": True,
        "name": item["name"],
        "price": price,
        "balance": int(new_balance or 0),
        "quantity": int(quantity or 0),
    }


async def use_bicho_item(user_id: int, item_key: str, token: str) -> dict:
    """Consume un ítem y aplica su efecto al Bicho equipado.

    El token hace que un doble clic en ``Usar`` no consuma dos unidades.
    """
    if not token:
        return {"ok": False, "reason": "invalid_token"}

    lock = _get_purchase_lock(user_id)
    async with lock:
        async with pool.acquire() as conn:
            async with conn.transaction():
                owned = await conn.fetchrow(
                    """
                    SELECT id, species_key, nickname, lives
                    FROM bichos_owned
                    WHERE user_id=$1 AND equipped
                    FOR UPDATE
                    """,
                    user_id,
                )
                if not owned:
                    return {"ok": False, "reason": "no_equipped"}

                item = await conn.fetchrow(
                    "SELECT name, boost FROM bichos_item_catalog "
                    "WHERE name=$1 AND active",
                    item_key,
                )
                if not item:
                    return {"ok": False, "reason": "not_found"}

                effect = item["boost"]
                if effect not in BICHOS_ITEM_EFFECTS:
                    return {"ok": False, "reason": "invalid_boost"}

                inventory = await conn.fetchrow(
                    "SELECT quantity FROM bichos_objects "
                    "WHERE user_id=$1 AND item_key=$2 FOR UPDATE",
                    user_id,
                    item_key,
                )
                if not inventory or int(inventory["quantity"] or 0) <= 0:
                    return {"ok": False, "reason": "out_of_owned"}

                current_lives = int(owned["lives"] or 0)
                if effect == "regeneracion" and current_lives >= 3:
                    return {"ok": False, "reason": "full_lives"}

                used = await conn.fetchval(
                    """
                    INSERT INTO bichos_item_uses (
                        token, user_id, item_key, owned_bicho_id, effect
                    )
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (token) DO NOTHING
                    RETURNING token
                    """,
                    token,
                    user_id,
                    item_key,
                    owned["id"],
                    effect,
                )
                if used is None:
                    return {"ok": False, "reason": "duplicate"}

                if int(inventory["quantity"]) <= 1:
                    await conn.execute(
                        "DELETE FROM bichos_objects WHERE user_id=$1 AND item_key=$2",
                        user_id,
                        item_key,
                    )
                    remaining = 0
                else:
                    remaining = await conn.fetchval(
                        "UPDATE bichos_objects SET quantity = quantity - 1 "
                        "WHERE user_id=$1 AND item_key=$2 RETURNING quantity",
                        user_id,
                        item_key,
                    )

                result = {
                    "ok": True,
                    "name": item["name"],
                    "effect": effect,
                    "bicho_name": owned["nickname"] or owned["species_key"],
                    "quantity": int(remaining or 0),
                }
                if effect == "regeneracion":
                    result["lives"] = int(await conn.fetchval(
                        "UPDATE bichos_owned SET lives=3 WHERE id=$1 RETURNING lives",
                        owned["id"],
                    ))
                elif effect == "power":
                    boost = await conn.fetchrow(
                        """
                        UPDATE bichos_owned
                        SET boost_attack=$2, boost_defense=$3,
                            boost_expires_at=NOW() + INTERVAL '3 hours'
                        WHERE id=$1
                        RETURNING boost_attack, boost_defense, boost_expires_at
                        """,
                        owned["id"],
                        BICHOS_POWER_ATTACK,
                        BICHOS_POWER_DEFENSE,
                    )
                    result.update(dict(boost))
                else:
                    training = await conn.fetchrow(
                        """
                        UPDATE bichos_owned
                        SET training_boost_pct=$2,
                            training_boost_expires_at=NOW() + INTERVAL '1 hour'
                        WHERE id=$1
                        RETURNING training_boost_pct, training_boost_expires_at
                        """,
                        owned["id"],
                        BICHOS_VITAMIN_TRAINING_PCT,
                    )
                    result.update(dict(training))

    return result


async def get_bichos_users_page(offset: int, limit: int = 10):
    async with pool.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM bichos_players")
        rows = await conn.fetch("""
            SELECT players.user_id, players.nickname,
                   COUNT(owned.id)::INTEGER AS bichos_count
            FROM bichos_players AS players
            LEFT JOIN bichos_owned AS owned ON owned.user_id=players.user_id
            GROUP BY players.user_id, players.nickname
            ORDER BY LOWER(players.nickname), players.user_id
            LIMIT $1 OFFSET $2
        """, limit, offset)
    return [dict(row) for row in rows], int(total or 0)


def _get_purchase_lock(user_id):
    lock = _purchase_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _purchase_locks[user_id] = lock
    return lock


def _get_economy_lock(user_id):
    """Serializa movimientos económicos críticos de un usuario en este proceso."""
    lock = _economy_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _economy_locks[user_id] = lock
    return lock

async def _ensure_empleos_schema(conn) -> None:
    """Crea/actualiza el esquema persistente del sistema de Empleos."""
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS empleos_users (
        user_id BIGINT PRIMARY KEY,
        empleo_actual TEXT DEFAULT NULL,
        dificultad TEXT DEFAULT NULL,
        fecha_contratacion DOUBLE PRECISION DEFAULT 0,
        ultimo_trabajo DOUBLE PRECISION DEFAULT 0,
        historial_reciente_de_jornadas TEXT DEFAULT '[]',
        cooldown_renuncia DOUBLE PRECISION DEFAULT 0,
        progreso_permanencia DOUBLE PRECISION DEFAULT 0,
        ultimo_empleo TEXT DEFAULT NULL,
        progreso_requisito DOUBLE PRECISION DEFAULT 0,
        despedido_inactividad BOOLEAN DEFAULT FALSE,
        exp_laboral INTEGER DEFAULT 0,
        maestrias INTEGER DEFAULT 0,
        trabajos_exitosos INTEGER DEFAULT 0,
        trabajos_fallidos INTEGER DEFAULT 0,
        total_generado INTEGER DEFAULT 0,
        racha_exitos INTEGER DEFAULT 0,
        ingresos_empleo_actual INTEGER DEFAULT 0,
        exitosos_empleo_actual INTEGER DEFAULT 0,
        fallidos_empleo_actual INTEGER DEFAULT 0
    )
    """)
    for column, definition in [
        ("exp_laboral", "INTEGER DEFAULT 0"),
        ("maestrias", "INTEGER DEFAULT 0"),
        ("trabajos_exitosos", "INTEGER DEFAULT 0"),
        ("trabajos_fallidos", "INTEGER DEFAULT 0"),
        ("total_generado", "INTEGER DEFAULT 0"),
        ("racha_exitos", "INTEGER DEFAULT 0"),
        ("ingresos_empleo_actual", "INTEGER DEFAULT 0"),
        ("exitosos_empleo_actual", "INTEGER DEFAULT 0"),
        ("fallidos_empleo_actual", "INTEGER DEFAULT 0"),
    ]:
        await conn.execute(
            f"ALTER TABLE empleos_users ADD COLUMN IF NOT EXISTS {column} {definition}"
        )
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS empleos_historial (
        id SERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        empleo TEXT NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        exito BOOLEAN NOT NULL,
        pago INTEGER NOT NULL,
        motivo TEXT NOT NULL
    )
    """)
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS empleos_jornadas (
        session_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE,
        user_id BIGINT NOT NULL,
        empleo TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        guild_id BIGINT,
        channel_id BIGINT,
        message_id BIGINT,
        created_at DOUBLE PRECISION NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL,
        finalized_at DOUBLE PRECISION,
        exito BOOLEAN,
        pago INTEGER NOT NULL DEFAULT 0
    )
    """)
    await conn.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS empleos_una_jornada_activa_idx
    ON empleos_jornadas (user_id)
    WHERE status='active'
    """)
    await conn.execute("""
    CREATE INDEX IF NOT EXISTS empleos_jornadas_estado_idx
    ON empleos_jornadas (status, expires_at)
    """)


async def init_empleos_tables() -> None:
    """Crea el esquema de Empleos y sincroniza la actividad de sus usuarios."""
    if not pool:
        return
    async with pool.acquire() as conn:
        await _ensure_empleos_schema(conn)
        await conn.execute("""
        INSERT INTO user_activity (user_id, last_activity)
        SELECT user_id, $1 FROM empleos_users
        ON CONFLICT (user_id) DO NOTHING
        """, time.time())


def _invalidate_empleos_cache(user_id=None) -> None:
    """Invalida la caché RAM de Empleos sin acoplar el módulo al arranque."""
    try:
        from modules.Empleos import _EMPLEOS_CACHE
    except ImportError:
        return
    if user_id is None:
        _EMPLEOS_CACHE.clear()
    else:
        _EMPLEOS_CACHE.pop(user_id, None)


async def load_christmas_gift_balances() -> int:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, gifts FROM christmas_gift_balances WHERE gifts > 0")
    cache.restore_christmas_gift_balances(rows)
    return len(rows)


async def adjust_christmas_gifts(user_id: int, delta: int) -> int | None:
    """Devuelve el saldo nuevo, o None si no hay regalos suficientes."""
    if not delta:
        raise ValueError("La cantidad debe ser distinta de cero")
    async with _get_economy_lock(user_id):
        async with pool.acquire() as conn:
            if delta > 0:
                async with conn.transaction():
                    balance = await _credit_christmas_gifts(conn, user_id, delta)
            else:
                balance = await conn.fetchval("""
                    UPDATE christmas_gift_balances SET gifts = gifts - $2
                    WHERE user_id = $1 AND gifts >= $2
                    RETURNING gifts
                """, user_id, -delta)
            if balance is not None:
                cache.set_christmas_gift_balance(user_id, balance)
        return balance


async def _credit_christmas_gifts(conn, user_id: int, amount: int) -> int:
    balance = await conn.fetchval("""
        INSERT INTO christmas_gift_balances (user_id, gifts) VALUES ($1, $2)
        ON CONFLICT (user_id) DO UPDATE
        SET gifts = christmas_gift_balances.gifts + EXCLUDED.gifts RETURNING gifts
    """, user_id, amount)
    await record_christmas_gifts_received(conn, user_id, amount)
    return balance


async def _transfer_christmas_gifts(conn, sender_id: int, target_id: int, amount: int):
    # También ordena los bloqueos en PostgreSQL durante un redeploy con dos instancias.
    await conn.execute("""
        INSERT INTO christmas_gift_balances (user_id)
        SELECT unnest($1::BIGINT[]) ON CONFLICT (user_id) DO NOTHING
    """, sorted((sender_id, target_id)))
    await conn.fetch("""
        SELECT user_id FROM christmas_gift_balances
        WHERE user_id = ANY($1::BIGINT[]) ORDER BY user_id FOR UPDATE
    """, sorted((sender_id, target_id)))
    sender = await conn.fetchval("""
        UPDATE christmas_gift_balances SET gifts = gifts - $2
        WHERE user_id=$1 AND gifts >= $2 RETURNING gifts
    """, sender_id, amount)
    if sender is None:
        return None
    target = await _credit_christmas_gifts(conn, target_id, amount)
    return sender, target


async def _steal_grinch_gifts(conn, victim_id: int, robber_id: int, now: float):
    """Llamar dentro de la transferencia de monedas, con ambas filas de usuarios bloqueadas."""
    expires_at = await conn.fetchval("""
        SELECT expires_at FROM christmas_grinch_cooldowns WHERE robber_id=$1 AND victim_id=$2
    """, robber_id, victim_id)
    if expires_at is not None and now < expires_at:
        return "cooldown", None, 0
    amount = roll_grinch_gifts()
    balances = await _transfer_christmas_gifts(conn, victim_id, robber_id, amount)
    if balances is None:
        return "insufficient", None, 0
    await conn.execute("""
        INSERT INTO christmas_grinch_cooldowns (robber_id, victim_id, expires_at)
        VALUES ($1, $2, $3)
        ON CONFLICT (robber_id, victim_id) DO UPDATE SET expires_at=EXCLUDED.expires_at
    """, robber_id, victim_id, now + GRINCH_GIFT_COOLDOWN_SECONDS)
    return "stolen", balances, amount


async def send_christmas_gifts(sender_id: int, target_id: int, amount: int,
                               request_id: str, guild_id: int) -> str:
    fee = GIFT_FEES.get(amount)
    if fee is None or sender_id == target_id:
        return "invalid"
    await get_user(sender_id)
    async with AsyncExitStack() as stack:
        for uid in sorted((sender_id, target_id)):
            await stack.enter_async_context(_get_economy_lock(uid))
        async with pool.acquire() as conn:
            async with conn.transaction():
                bank = await conn.fetchval("SELECT bank FROM users WHERE id=$1 FOR UPDATE", sender_id)
                if bank is None:
                    return "bank"
                day = datetime.now(BRT).date()
                sent = await conn.fetch("""
                    SELECT target_id, request_id FROM christmas_gift_sends
                    WHERE sender_id=$1 AND (day=$2 OR request_id=$3)
                """, sender_id, day, request_id)
                if any(row["request_id"] == request_id or row["target_id"] == target_id for row in sent):
                    return "already_sent"
                if len(sent) >= GIFT_DAILY_RECIPIENT_LIMIT:
                    return "daily_limit"
                if bank < fee:
                    return "bank"
                balances = await _transfer_christmas_gifts(conn, sender_id, target_id, amount)
                if balances is None:
                    return "gifts"
                await conn.execute("UPDATE users SET bank=$2 WHERE id=$1", sender_id, bank - fee)
                await conn.execute("""
                    INSERT INTO christmas_gift_sends (sender_id, day, target_id, request_id)
                    VALUES ($1, $2, $3, $4)
                """, sender_id, day, target_id, request_id)
                await conn.execute("""
                    INSERT INTO item_use_log_outbox
                    (id, user_id, item_id, guild_id, channel_id, content, allow_mentions, created_at)
                    VALUES ($1,$2,0,$3,$4,$5,TRUE,$6)
                """, f"christmas-gift:{request_id}", target_id, guild_id, LOG_CHANNEL_ID,
                    f"Enhorabuena <@{target_id}>, has recibido **{amount} 🎁** por parte de <@{sender_id}>. ¡Feliz Navidad! 🎄",
                    time.time())
            cache.get_cached(sender_id)["bank"] = bank - fee
            cache.set_christmas_gift_balance(sender_id, balances[0])
            cache.set_christmas_gift_balance(target_id, balances[1])
    return "ok"


async def resolve_christmas_basic_action(user_id: int, game: str, now: int,
                                         cooldown: float, amount: int, success: bool):
    """Liquida /work o /crime y sus regalos juntos, validando el cooldown bajo lock."""
    if game not in {"work", "crime"}:
        raise ValueError("Acción no válida")
    await get_user(user_id)
    cooldown_key = f"cooldown_{game}"
    async with _get_economy_lock(user_id):
        user = cache.get_cached(user_id)
        async with pool.acquire() as conn:
            async with conn.transaction():
                stored = await conn.fetchrow("SELECT * FROM users WHERE id=$1 FOR UPDATE", user_id)
                next_use = max(user[cooldown_key], stored[cooldown_key]) + cooldown
                if now < next_use:
                    return {"expires_at": next_use}
                new_balance = stored["balance"] + (amount if success else 0)
                new_bank = stored["bank"] - (0 if success else amount)
                await conn.execute("""
                    UPDATE users SET balance=$2, bank=$3, cooldown_work=$4, cooldown_crime=$5 WHERE id=$1
                """, user_id, new_balance, new_bank,
                    now if game == "work" else stored["cooldown_work"],
                    now if game == "crime" else stored["cooldown_crime"])
                gifts = gift_reward(game, "win" if success else "loss") if christmas_drop_active() else 0
                if gifts:
                    balance = await _credit_christmas_gifts(conn, user_id, gifts)
            cache.set_cache(user_id, {**stored, "balance": new_balance, "bank": new_bank, cooldown_key: now})
            if gifts:
                cache.set_christmas_gift_balance(user_id, balance)
    return {"gifts": gifts}


async def record_christmas_gifts_received(conn, user_id: int, quantity: int,
                                        received_at: datetime | None = None) -> None:
    """Registra ingresos dentro del horario; llamar en la transacción del abono."""
    local = received_at.astimezone(BRT) if received_at is not None else datetime.now(BRT)
    if quantity <= 0 or not 8 <= local.hour < 22:
        return
    await conn.execute("""
        INSERT INTO christmas_gift_daily (day, user_id, received)
        VALUES ($1, $2, $3)
        ON CONFLICT (day, user_id) DO UPDATE
        SET received = christmas_gift_daily.received + EXCLUDED.received
    """, local.date(), user_id, quantity)


async def claim_christmas_gift_report(day: date):
    """Reserva la publicación una sola vez y devuelve hasta tres receptores."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            claimed = await conn.fetchval("""
                INSERT INTO christmas_gift_reports (day) VALUES ($1)
                ON CONFLICT (day) DO NOTHING RETURNING day
            """, day)
            if claimed is None:
                return []
            return await conn.fetch("""
                SELECT user_id, received FROM christmas_gift_daily
                WHERE day=$1
                ORDER BY received DESC, user_id ASC LIMIT 3
            """, day)


async def release_christmas_gift_report(day: date) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM christmas_gift_reports WHERE day=$1", day)


async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    async with pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id BIGINT PRIMARY KEY,
            balance INTEGER DEFAULT 0,
            bank INTEGER DEFAULT 0,
            cooldown_work DOUBLE PRECISION DEFAULT 0,
            cooldown_crime DOUBLE PRECISION DEFAULT 0
        )
        """)
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS cooldown_work DOUBLE PRECISION DEFAULT 0")
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS cooldown_crime DOUBLE PRECISION DEFAULT 0")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS christmas_gift_balances (
                user_id BIGINT PRIMARY KEY,
                gifts BIGINT NOT NULL DEFAULT 0 CHECK (gifts >= 0)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS christmas_gift_daily (
                day DATE NOT NULL,
                user_id BIGINT NOT NULL,
                received BIGINT NOT NULL CHECK (received > 0),
                PRIMARY KEY (day, user_id)
            );
            CREATE INDEX IF NOT EXISTS christmas_gift_daily_user_idx ON christmas_gift_daily (user_id);
            CREATE TABLE IF NOT EXISTS christmas_gift_reports (day DATE PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS christmas_gift_sends (
                sender_id BIGINT NOT NULL,
                day DATE NOT NULL,
                target_id BIGINT NOT NULL,
                request_id TEXT NOT NULL UNIQUE,
                PRIMARY KEY (sender_id, day, target_id)
            );
            CREATE INDEX IF NOT EXISTS christmas_gift_sends_target_idx ON christmas_gift_sends (target_id);
            CREATE TABLE IF NOT EXISTS christmas_grinch_cooldowns (
                robber_id BIGINT NOT NULL,
                victim_id BIGINT NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (robber_id, victim_id)
            );
            CREATE INDEX IF NOT EXISTS christmas_grinch_victim_idx ON christmas_grinch_cooldowns (victim_id);
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS items (
            id SERIAL PRIMARY KEY,
            nombre TEXT UNIQUE,
            descripcion TEXT DEFAULT '',
            descripcion_larga TEXT DEFAULT '',
            precio INTEGER DEFAULT 0,
            cantidad INTEGER DEFAULT 1,
            stock INTEGER DEFAULT -1,
            icono TEXT DEFAULT '',
            utilizable BOOLEAN DEFAULT FALSE,
            mensaje_uso TEXT DEFAULT '',
            rol_id BIGINT DEFAULT NULL,
            duracion INTEGER DEFAULT 0,
            limite_por_usuario INTEGER DEFAULT 0,
            limite_uso INTEGER DEFAULT 0,
            cd_boost BOOLEAN NOT NULL DEFAULT FALSE,
            caduca_dias INTEGER NOT NULL DEFAULT 0,
            log_uso_channel_id BIGINT DEFAULT NULL
        )
        """)

        for col, definition in [
            ("descripcion",          "TEXT DEFAULT ''"),
            ("descripcion_larga",    "TEXT DEFAULT ''"),
            ("cantidad",             "INTEGER DEFAULT 1"),
            ("duracion",             "INTEGER DEFAULT 0"),
            ("limite_por_usuario",   "INTEGER DEFAULT 0"),
            ("limite_uso",           "INTEGER DEFAULT 0"),
            ("cd_boost",             "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("caduca_dias",          "INTEGER NOT NULL DEFAULT 0"),
            ("log_uso_channel_id",   "BIGINT DEFAULT NULL"),
        ]:
            await conn.execute(
                f"ALTER TABLE items ADD COLUMN IF NOT EXISTS {col} {definition}"
            )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS inventario (
            user_id BIGINT,
            item_id INTEGER,
            cantidad INTEGER DEFAULT 1,
            PRIMARY KEY (user_id, item_id)
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS inventario_vencimientos (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            item_id INTEGER NOT NULL,
            cantidad INTEGER NOT NULL CHECK (cantidad > 0),
            stock_unidades INTEGER NOT NULL DEFAULT 0 CHECK (stock_unidades >= 0),
            expira_en DOUBLE PRECISION NOT NULL,
            creado_en DOUBLE PRECISION NOT NULL
        )
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS inventario_vencimientos_expira_idx
        ON inventario_vencimientos (expira_en, id)
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS inventario_vencimientos_usuario_item_idx
        ON inventario_vencimientos (user_id, item_id, expira_en, id)
        """)
        # Tablas creadas por versiones anteriores pueden no tener stock_unidades.
        await conn.execute("""
        ALTER TABLE inventario_vencimientos
        ADD COLUMN IF NOT EXISTS stock_unidades
        INTEGER NOT NULL DEFAULT 0 CHECK (stock_unidades >= 0)
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS cargos_temporales (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            guild_id BIGINT,
            rol_id BIGINT,
            expira_en DOUBLE PRECISION,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            locked_until DOUBLE PRECISION NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT NULL
        )
        """)
        for column, definition in [
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("next_attempt_at", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("locked_until", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("last_error", "TEXT DEFAULT NULL"),
        ]:
            await conn.execute(
                f"ALTER TABLE cargos_temporales ADD COLUMN IF NOT EXISTS {column} {definition}"
            )
        await conn.execute("""
        DELETE FROM cargos_temporales
        WHERE user_id IS NULL
           OR guild_id IS NULL
           OR rol_id IS NULL
           OR expira_en IS NULL
        """)
        await conn.execute("""
        ALTER TABLE cargos_temporales
            ALTER COLUMN user_id SET NOT NULL,
            ALTER COLUMN guild_id SET NOT NULL,
            ALTER COLUMN rol_id SET NOT NULL,
            ALTER COLUMN expira_en SET NOT NULL
        """)
        await conn.execute("""
        WITH duplicados AS (
            SELECT id,
                   ROW_NUMBER() OVER (
                       PARTITION BY user_id, guild_id, rol_id
                       ORDER BY expira_en DESC, id DESC
                   ) AS posicion
            FROM cargos_temporales
        )
        DELETE FROM cargos_temporales AS cargo
        USING duplicados
        WHERE cargo.id=duplicados.id
          AND duplicados.posicion > 1
        """)
        await conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS cargos_temporales_usuario_rol_idx
        ON cargos_temporales (user_id, guild_id, rol_id)
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS cargos_temporales_expiracion_idx
        ON cargos_temporales (expira_en, next_attempt_at, locked_until)
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS item_role_restrictions (
            rol_id BIGINT PRIMARY KEY
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS collect_config (
            rol_id BIGINT PRIMARY KEY,
            cantidad INTEGER NOT NULL,
            cooldown_horas INTEGER NOT NULL
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS collect_cooldowns (
            user_id BIGINT,
            rol_id BIGINT,
            ultima_vez DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (user_id, rol_id)
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS game_cooldowns (
            user_id BIGINT,
            game TEXT,
            expira_en DOUBLE PRECISION,
            PRIMARY KEY (user_id, game)
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS user_cd_boosts (
            user_id BIGINT PRIMARY KEY,
            expires_at DOUBLE PRECISION NOT NULL,
            source_item_id INTEGER NOT NULL,
            source_item_name TEXT NOT NULL,
            notification_id TEXT,
            notification_sent BOOLEAN NOT NULL DEFAULT FALSE,
            notification_attempts INTEGER NOT NULL DEFAULT 0,
            notification_next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            notification_locked_until DOUBLE PRECISION NOT NULL DEFAULT 0,
            notification_last_error TEXT
        )
        """)
        for column_name, column_sql in [
            ("notification_id", "TEXT"),
            ("notification_sent", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("notification_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("notification_next_attempt_at", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("notification_locked_until", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("notification_last_error", "TEXT"),
        ]:
            await conn.execute(
                f"ALTER TABLE user_cd_boosts ADD COLUMN IF NOT EXISTS "
                f"{column_name} {column_sql}"
            )
        await conn.execute(
            """
            UPDATE user_cd_boosts
            SET notification_id=user_id::TEXT || ':' || expires_at::TEXT
            WHERE notification_id IS NULL AND expires_at > $1
            """,
            time.time(),
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS item_uso_diario (
            user_id BIGINT,
            item_id INTEGER,
            fecha DATE NOT NULL,
            usos INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, item_id, fecha)
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS item_use_log_outbox (
            id TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            item_id INTEGER NOT NULL,
            guild_id BIGINT NOT NULL,
            channel_id BIGINT NOT NULL,
            content TEXT NOT NULL,
            allow_mentions BOOLEAN NOT NULL DEFAULT FALSE,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            locked_until DOUBLE PRECISION NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT NULL,
            created_at DOUBLE PRECISION NOT NULL
        )
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS item_use_log_outbox_pending_idx
        ON item_use_log_outbox (next_attempt_at, locked_until, created_at)
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS item_use_log_outbox_failed_retention_idx
        ON item_use_log_outbox (created_at)
        WHERE attempts > 0
        """)
        await conn.execute(
            """
            UPDATE item_use_log_outbox
            SET channel_id=$1
            WHERE channel_id=$2
            """,
            LOG_CHANNEL_ID,
            LEGACY_LOG_CHANNEL_ID,
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS veterano_config (
            rol_id BIGINT PRIMARY KEY,
            monto_penalizar INTEGER NOT NULL,
            msj_atacante TEXT NOT NULL
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS saboteador_config (
            rol_id BIGINT PRIMARY KEY
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS command_cooldowns (
            scope_type TEXT NOT NULL,
            scope_id BIGINT NOT NULL,
            command TEXT NOT NULL,
            expira_en DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (scope_type, scope_id, command)
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS rob_victim_protections (
            user_id BIGINT PRIMARY KEY,
            expires_at DOUBLE PRECISION NOT NULL
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS duel_config (
            guild_id BIGINT PRIMARY KEY,
            cooldown INTEGER NOT NULL,
            activa BOOLEAN NOT NULL DEFAULT TRUE
        )
        """)
        await conn.execute(
            "ALTER TABLE duel_config ADD COLUMN IF NOT EXISTS activa BOOLEAN NOT NULL DEFAULT TRUE"
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS vieja_settings (
            id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            cooldown_seconds INTEGER NOT NULL DEFAULT 0 CHECK (cooldown_seconds >= 0),
            max_bet INTEGER NOT NULL DEFAULT 1073741823 CHECK (max_bet BETWEEN 100 AND 1073741823)
        );
        INSERT INTO vieja_settings (id) VALUES (TRUE) ON CONFLICT DO NOTHING;
        CREATE TABLE IF NOT EXISTS system_toggles (
            name TEXT PRIMARY KEY,
            active BOOLEAN NOT NULL
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_schedule (
            job_name TEXT PRIMARY KEY,
            next_run_at DOUBLE PRECISION NOT NULL,
            last_started_at DOUBLE PRECISION DEFAULT NULL,
            last_completed_at DOUBLE PRECISION DEFAULT NULL
        )
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS wagers (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            game TEXT NOT NULL,
            user_id BIGINT NOT NULL,
            amount INTEGER NOT NULL CHECK (amount > 0),
            source TEXT NOT NULL CHECK (source IN ('balance', 'bank')),
            status TEXT NOT NULL DEFAULT 'pending',
            payout INTEGER NOT NULL DEFAULT 0,
            track_event BOOLEAN NOT NULL DEFAULT TRUE,
            created_at DOUBLE PRECISION NOT NULL,
            expires_at DOUBLE PRECISION NOT NULL
        )
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS wagers_pending_session_idx
        ON wagers (session_id, status)
        """)
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS wagers_pending_user_idx
        ON wagers (user_id, game, status)
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS user_activity (
            user_id BIGINT PRIMARY KEY,
            last_activity DOUBLE PRECISION NOT NULL,
            display_name TEXT
        )
        """)
        await conn.execute("ALTER TABLE user_activity ADD COLUMN IF NOT EXISTS display_name TEXT")
        await conn.execute("""
        INSERT INTO user_activity (user_id, last_activity)
        SELECT id, $1 FROM users
        ON CONFLICT (user_id) DO NOTHING
        """, time.time())
        await conn.execute("""
        CREATE INDEX IF NOT EXISTS user_activity_last_activity_idx
        ON user_activity (last_activity)
        """)

    await init_empleos_tables()

    logger.info("Base de datos conectada y tablas verificadas.")


# ── EMPLEOS ───────────────────────────────────────────

async def get_all_experiencia_laboral():
    """Devuelve el ranking completo de EXP laboral directamente desde la DB."""
    if not pool:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT user_id, empleo_actual, exp_laboral
            FROM empleos_users
            ORDER BY exp_laboral DESC, user_id ASC
        """)
    return [dict(row) for row in rows]


async def add_experiencia_laboral(user_id: int, xp: int) -> None:
    """Suma XP laboral de forma atómica e invalida la caché del usuario."""
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO empleos_users (user_id, exp_laboral)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET
                exp_laboral = COALESCE(empleos_users.exp_laboral, 0) + $2
            """,
            user_id,
            xp,
        )
    _invalidate_empleos_cache(user_id)


async def reset_experiencia_laboral(user_id: int):
    """Reinicia la XP laboral de un usuario y devuelve su id si cambió."""
    if not pool:
        return None
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            "UPDATE empleos_users SET exp_laboral=0 "
            "WHERE user_id=$1 AND exp_laboral <> 0 RETURNING user_id",
            user_id,
        )
    _invalidate_empleos_cache(user_id)
    return updated


async def reset_experiencia_laboral_global() -> int:
    """Reinicia la XP laboral de todos los usuarios y devuelve cuántos cambió."""
    if not pool:
        return 0
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "UPDATE empleos_users SET exp_laboral=0 "
            "WHERE exp_laboral <> 0 RETURNING user_id"
        )
    _invalidate_empleos_cache()
    return len(rows)


async def reset_todos_los_empleos() -> dict:
    """Vacía empleos e historial, devolviendo los conteos eliminados."""
    if not pool:
        return {"users": 0, "historial": 0}
    async with pool.acquire() as conn:
        users_deleted = await conn.fetchval("SELECT COUNT(*) FROM empleos_users")
        historial_deleted = await conn.fetchval("SELECT COUNT(*) FROM empleos_historial")
        await conn.execute("DELETE FROM empleos_users")
        await conn.execute("DELETE FROM empleos_historial")
    _invalidate_empleos_cache()
    return {
        "users": users_deleted or 0,
        "historial": historial_deleted or 0,
    }


async def reset_all_balances() -> None:
    """Resetea los saldos globales y anula las apuestas pendientes."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE users SET balance=0, bank=0")
            await conn.execute(
                "UPDATE wagers SET status='lost', payout=0 WHERE status='pending'"
            )


# ── USUARIOS ───────────────────────────────────────────

async def load_balance_index():
    """Carga una sola vez el índice ligero del ranking económico."""
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, balance FROM users")
    cache.restore_balance_index(rows)
    return len(rows)


async def load_member_names():
    """Carga los últimos apodos conocidos sin usar la API de Discord."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, display_name FROM user_activity WHERE display_name IS NOT NULL"
        )
    cache.restore_member_names(rows)
    return len(rows)


async def remember_member_name(user_id: int, name: str) -> None:
    """Persiste un apodo solo cuando cambia; la purga borra la misma fila."""
    name = " ".join(str(name).split())[:80]
    if not name or cache.get_member_name(user_id) == name:
        return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO user_activity (user_id, last_activity, display_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO UPDATE SET display_name=EXCLUDED.display_name
        """, int(user_id), time.time(), name)
    cache.set_member_name(user_id, name)


async def get_user(user_id):
    cached = cache.get_cached(user_id)
    if cached:
        return cached
    async with pool.acquire() as conn:
        user = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
        if not user:
            await conn.execute("INSERT INTO users (id) VALUES ($1)", user_id)
            data = {"balance": 0, "bank": 0, "cooldown_work": 0, "cooldown_crime": 0}
        else:
            data = {
                "balance":        user["balance"],
                "bank":           user["bank"],
                "cooldown_work":  user["cooldown_work"],
                "cooldown_crime": user["cooldown_crime"],
            }
        await conn.execute("""
            INSERT INTO user_activity (user_id, last_activity)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO NOTHING
        """, user_id, time.time())
        cache.set_cache(user_id, data)
        return data


async def touch_user_activity(user_id: int, timestamp: float | None = None):
    activity_at = timestamp if timestamp is not None else time.time()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO user_activity (user_id, last_activity)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE
            SET last_activity=GREATEST(user_activity.last_activity, EXCLUDED.last_activity)
        """, user_id, activity_at)


async def get_inactive_user_ids(cutoff: float, limit: int = 100):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT user_id
            FROM user_activity
            WHERE last_activity < $1
            ORDER BY last_activity ASC
            LIMIT $2
        """, cutoff, limit)
    return [row["user_id"] for row in rows]


async def get_user_temporary_roles(user_id: int):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT guild_id, rol_id
            FROM cargos_temporales
            WHERE user_id=$1
        """, user_id)
    return [dict(row) for row in rows]


async def get_cargo_temporal(user_id: int, guild_id: int, rol_id: int):
    """Obtiene el registro temporal exacto de un usuario, servidor y rol."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, user_id, guild_id, rol_id, expira_en
            FROM cargos_temporales
            WHERE user_id=$1 AND guild_id=$2 AND rol_id=$3
            """,
            user_id,
            guild_id,
            rol_id,
        )
    return dict(row) if row else None


async def get_user_deletion_blocker(user_id: int):
    async with pool.acquire() as conn:
        pending_wager = await conn.fetchval("""
            SELECT EXISTS(
                SELECT 1 FROM wagers
                WHERE user_id=$1 AND status='pending'
            )
        """, user_id)
        active_job = False
        if await conn.fetchval("SELECT to_regclass('public.empleos_jornadas') IS NOT NULL"):
            active_job = await conn.fetchval("""
                SELECT EXISTS(
                    SELECT 1 FROM empleos_jornadas
                    WHERE user_id=$1 AND status='active'
                )
            """, user_id)
    if pending_wager:
        return "apuesta pendiente"
    if active_job:
        return "jornada laboral activa"
    return None


async def purge_user_data(user_id: int, inactive_before: float | None = None):
    """Elimina en una transacción todos los datos funcionales de un usuario."""
    economy_lock = _get_economy_lock(user_id)
    async with economy_lock:
        async with pool.acquire() as conn:
            async with conn.transaction():
                if inactive_before is not None:
                    eligible = await conn.fetchval("""
                        SELECT EXISTS(
                            SELECT 1 FROM user_activity
                            WHERE user_id=$1 AND last_activity < $2
                        )
                    """, user_id, inactive_before)
                    if not eligible:
                        return False

                pending_wager = await conn.fetchval("""
                    SELECT EXISTS(
                        SELECT 1 FROM wagers
                        WHERE user_id=$1 AND status='pending'
                    )
                """, user_id)
                if pending_wager:
                    return False

                if await conn.fetchval("SELECT to_regclass('public.empleos_jornadas') IS NOT NULL"):
                    active_job = await conn.fetchval("""
                        SELECT EXISTS(
                            SELECT 1 FROM empleos_jornadas
                            WHERE user_id=$1 AND status='active'
                        )
                    """, user_id)
                    if active_job:
                        return False
                    await conn.execute("DELETE FROM empleos_jornadas WHERE user_id=$1", user_id)
                    await conn.execute("DELETE FROM empleos_historial WHERE user_id=$1", user_id)
                    await conn.execute("DELETE FROM empleos_users WHERE user_id=$1", user_id)

                await conn.execute("DELETE FROM item_use_log_outbox WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM item_uso_diario WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM bichos_players WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM christmas_gift_balances WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM christmas_gift_daily WHERE user_id=$1", user_id)
                await conn.execute("""
                    DELETE FROM item_use_log_outbox WHERE id IN (
                        SELECT 'christmas-gift:' || request_id FROM christmas_gift_sends
                        WHERE sender_id=$1 OR target_id=$1
                    )
                """, user_id)
                await conn.execute("DELETE FROM christmas_gift_sends WHERE sender_id=$1 OR target_id=$1", user_id)
                await conn.execute("DELETE FROM christmas_grinch_cooldowns WHERE robber_id=$1 OR victim_id=$1", user_id)
                inventory_rows = await conn.fetch(
                    "SELECT item_id, cantidad FROM inventario WHERE user_id=$1 FOR UPDATE",
                    user_id,
                )
                available = {row["item_id"]: int(row["cantidad"]) for row in inventory_rows}
                expiring_rows = await conn.fetch("""
                    SELECT item_id, cantidad, stock_unidades
                    FROM inventario_vencimientos
                    WHERE user_id=$1
                    ORDER BY item_id, expira_en, id
                    FOR UPDATE
                """, user_id)
                restock: dict[int, int] = {}
                for lot in expiring_rows:
                    item_id = lot["item_id"]
                    quantity = int(lot["cantidad"])
                    owned = available.get(item_id, 0)
                    if owned >= quantity and lot["stock_unidades"]:
                        restock[item_id] = restock.get(item_id, 0) + int(lot["stock_unidades"])
                    available[item_id] = max(0, owned - quantity)
                for item_id, quantity in restock.items():
                    await conn.execute(
                        "UPDATE items SET stock=stock+$1 WHERE id=$2 AND stock != -1",
                        quantity, item_id,
                    )
                await conn.execute("DELETE FROM inventario_vencimientos WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM inventario WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM cargos_temporales WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM collect_cooldowns WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM game_cooldowns WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM game_cooldown_reminders WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM user_cd_boosts WHERE user_id=$1", user_id)
                if await conn.fetchval("SELECT to_regclass('public.evento_puntos')"):
                    await conn.execute("DELETE FROM evento_puntos WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM rob_victim_protections WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM wagers WHERE user_id=$1", user_id)
                await conn.execute("""
                    DELETE FROM command_cooldowns
                    WHERE scope_type='user' AND scope_id=$1
                """, user_id)
                await conn.execute("DELETE FROM users WHERE id=$1", user_id)
                await conn.execute("DELETE FROM user_activity WHERE user_id=$1", user_id)

        cache.purge_user_cache(user_id)
        _purchase_locks.pop(user_id, None)
        try:
            from modules.Empleos import (
                _CONFIRMACION_EMPLEO_LOCKS,
                _EMPLEOS_CACHE,
            )
            _EMPLEOS_CACHE.pop(user_id, None)
            _CONFIRMACION_EMPLEO_LOCKS.pop(user_id, None)
        except ImportError:
            pass

    if _economy_locks.get(user_id) is economy_lock:
        _economy_locks.pop(user_id, None)
    return True


async def _flush_user_to_db_unlocked(user_id):
    """
    Persiste un usuario específico a DB de forma inmediata.
    Se usa para operaciones críticas (collect, shop, rob).
    El dirty-flag se limpia solo tras write exitoso.
    """
    data = cache.get_cached(user_id)
    if not data:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """UPDATE users SET balance=$1, bank=$2,
                cooldown_work=$3, cooldown_crime=$4 WHERE id=$5""",
                data["balance"], data["bank"],
                data["cooldown_work"], data["cooldown_crime"],
                user_id,
            )
        cache.clear_dirty(user_id)
        return True
    except Exception as e:
        logger.warning(f"flush_user_to_db error para {user_id}: {e}")
        return False


async def flush_user_to_db(user_id):
    """Persiste un usuario sin competir con otro movimiento económico."""
    async with _get_economy_lock(user_id):
        return await _flush_user_to_db_unlocked(user_id)


# ── ESCRITURAS INMEDIATAS (shop, collect, rob, duels) ──

async def update_balance(user_id, amount, track_event=True):
    """Actualiza balance en RAM y persiste a DB de inmediato."""
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        cache.update_cached_balance(user_id, amount, track_event=track_event)
        await _flush_user_to_db_unlocked(user_id)


async def update_bank(user_id, amount, track_event=True):
    """
    Actualiza banco en RAM y persiste a DB de inmediato.
    Si amount es positivo y el banco supera MAX_BANK, el excedente
    se redirige al balance automáticamente. Garantiza flush en ambos casos.
    """
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        aplicado_banco = cache.update_cached_bank(
            user_id,
            amount,
            track_event=track_event,
        )
        await _flush_user_to_db_unlocked(user_id)
        return aplicado_banco


async def withdraw_bank_to_balance(user_id: int, amount: int) -> bool:
    if amount <= 0:
        return False
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        user = cache.get_cached(user_id)
        async with pool.acquire() as conn:
            bank = await conn.fetchval("""
                UPDATE users SET bank=bank-$2, balance=$3, cooldown_work=$4, cooldown_crime=$5
                WHERE id=$1 AND bank >= $2 RETURNING bank
            """, user_id, amount, user["balance"] + amount, user["cooldown_work"], user["cooldown_crime"])
        if bank is None:
            return False
        user["bank"] = bank
        cache.update_cached_balance(user_id, amount, track_event=False)
        return True


# ── ESCRITURAS EN RAM (mini-juegos: ruleta, dados) ─────

async def cache_balance(user_id, amount, track_event=True):
    """
    Actualiza balance solo en RAM.
    La persistencia ocurre en el flush_loop periódico.
    Usar en mini-juegos donde no hay transferencia entre usuarios.
    """
    await get_user(user_id)  # garantiza fila en DB y usuario en caché
    async with _get_economy_lock(user_id):
        cache.update_cached_balance(user_id, amount, track_event=track_event)


async def cache_bank(user_id, amount, track_event=True):
    """
    Actualiza banco solo en RAM respetando MAX_BANK.
    El excedente se redirige al balance automáticamente.
    La persistencia ocurre en el flush_loop periódico.
    """
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        return cache.update_cached_bank(user_id, amount, track_event=track_event)


async def transfer_balance(
    sender_id: int,
    recipient_id: int,
    amount: int,
    *,
    track_sender_event: bool = True,
    track_recipient_event: bool = True,
    victim_protection_seconds: int = 0,
    steal_christmas_gifts: bool = False,
):
    """Transfiere balance y, opcionalmente, protege al remitente robado."""
    if amount <= 0 or sender_id == recipient_id:
        return {"ok": False, "reason": "invalid_transfer"}

    await get_user(sender_id)
    await get_user(recipient_id)
    user_ids = sorted((sender_id, recipient_id))

    async with AsyncExitStack() as stack:
        for user_id in user_ids:
            await stack.enter_async_context(_get_economy_lock(user_id))

        sender = cache.get_cached(sender_id)
        recipient = cache.get_cached(recipient_id)
        if not sender or sender["balance"] < amount:
            return {"ok": False, "reason": "insufficient_balance"}
        if not recipient:
            return {"ok": False, "reason": "recipient_not_found"}

        sender_balance = sender["balance"] - amount
        recipient_balance = recipient["balance"] + amount
        gift_balances = None
        gift_status = None
        gifts_stolen = 0
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.fetch(
                    """
                    SELECT id FROM users
                    WHERE id = ANY($1::BIGINT[])
                    ORDER BY id
                    FOR UPDATE
                    """,
                    user_ids,
                )
                now = time.time()
                if victim_protection_seconds > 0:
                    protected_until = await conn.fetchval(
                        """
                        SELECT expires_at FROM rob_victim_protections
                        WHERE user_id=$1
                        FOR UPDATE
                        """,
                        sender_id,
                    )
                    if protected_until and protected_until > now:
                        return {
                            "ok": False,
                            "reason": "victim_protected",
                            "expires_at": float(protected_until),
                        }
                await conn.execute(
                    """
                    UPDATE users SET balance=$1, bank=$2,
                        cooldown_work=$3, cooldown_crime=$4
                    WHERE id=$5
                    """,
                    sender_balance,
                    sender["bank"],
                    sender["cooldown_work"],
                    sender["cooldown_crime"],
                    sender_id,
                )
                await conn.execute(
                    """
                    UPDATE users SET balance=$1, bank=$2,
                        cooldown_work=$3, cooldown_crime=$4
                    WHERE id=$5
                    """,
                    recipient_balance,
                    recipient["bank"],
                    recipient["cooldown_work"],
                    recipient["cooldown_crime"],
                    recipient_id,
                )
                protection_expires_at = 0.0
                if victim_protection_seconds > 0:
                    protection_expires_at = now + victim_protection_seconds
                    await conn.execute(
                        """
                        INSERT INTO rob_victim_protections (user_id, expires_at)
                        VALUES ($1, $2)
                        ON CONFLICT (user_id) DO UPDATE SET
                            expires_at=EXCLUDED.expires_at
                        """,
                        sender_id,
                        protection_expires_at,
                    )
                if steal_christmas_gifts:
                    gift_status, gift_balances, gifts_stolen = await _steal_grinch_gifts(conn, sender_id, recipient_id, now)

        cache.update_cached_balance(
            sender_id,
            -amount,
            track_event=track_sender_event,
        )
        cache.update_cached_balance(
            recipient_id,
            amount,
            track_event=track_recipient_event,
        )
        if gift_balances is not None:
            cache.set_christmas_gift_balance(sender_id, gift_balances[0])
            cache.set_christmas_gift_balance(recipient_id, gift_balances[1])
        return {
            "ok": True,
            "amount": amount,
            "victim_protection_expires_at": protection_expires_at,
            "gifts": gifts_stolen,
            "gift_status": gift_status,
        }


async def update_cooldown(user_id, command, timestamp):
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        cache.update_cached_cooldown(user_id, command, timestamp)


# ── COOLDOWNS PERSISTENTES ─────────────────────────────

async def get_command_cooldown(scope_type: str, scope_id: int, command: str) -> float:
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            """
            SELECT expira_en FROM command_cooldowns
            WHERE scope_type=$1 AND scope_id=$2 AND command=$3
            """,
            scope_type,
            scope_id,
            command,
        )
    return float(value or 0)


async def get_rob_victim_protection(user_id: int) -> float:
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT expires_at FROM rob_victim_protections WHERE user_id=$1",
            user_id,
        )
    return float(value or 0)


async def set_command_cooldown(
    scope_type: str,
    scope_id: int,
    command: str,
    expira_en: float,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO command_cooldowns (scope_type, scope_id, command, expira_en)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (scope_type, scope_id, command)
            DO UPDATE SET expira_en=EXCLUDED.expira_en
            """,
            scope_type,
            scope_id,
            command,
            expira_en,
        )


async def clear_command_cooldown(scope_type: str, scope_id: int, command: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            DELETE FROM command_cooldowns
            WHERE scope_type=$1 AND scope_id=$2 AND command=$3
            """,
            scope_type,
            scope_id,
            command,
        )


async def clear_command_cooldowns(command: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM command_cooldowns WHERE command=$1",
            command,
        )


async def get_active_cd_boost(user_id: int):
    """Obtiene el beneficio desde RAM o Aiven sin prolongarlo."""
    now = time.time()
    cached = cache.get_cd_boost_cache(user_id)
    if cached is not None and cached.get("expires_at", 0) > now:
        return dict(cached)
    if cached is not None:
        cache.clear_cd_boost_cache(user_id)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT expires_at, source_item_id, source_item_name
            FROM user_cd_boosts WHERE user_id=$1
            """,
            user_id,
        )
    if not row or row["expires_at"] <= now:
        return None
    boost = dict(row)
    cache.set_cd_boost_cache(user_id, boost)
    return boost


async def claim_expired_cd_boost_notifications(limit: int = 25):
    """Reserva avisos vencidos para que solo una instancia intente enviarlos."""
    limit = max(1, min(int(limit), 100))
    now = time.time()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT user_id, source_item_name, notification_id,
                       notification_attempts
                FROM user_cd_boosts
                WHERE expires_at <= $1
                  AND notification_id IS NOT NULL
                  AND notification_sent=FALSE
                  AND notification_next_attempt_at <= $1
                  AND notification_locked_until <= $1
                ORDER BY expires_at ASC
                LIMIT $2
                FOR UPDATE SKIP LOCKED
                """,
                now,
                limit,
            )
            for row in rows:
                await conn.execute(
                    """
                    UPDATE user_cd_boosts
                    SET notification_locked_until=$1
                    WHERE user_id=$2 AND notification_id=$3
                    """,
                    now + 60,
                    row["user_id"],
                    row["notification_id"],
                )
    return [dict(row) for row in rows]


async def mark_cd_boost_notification_sent(user_id: int, notification_id: str):
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE user_cd_boosts
            SET notification_sent=TRUE, notification_locked_until=0,
                notification_last_error=NULL
            WHERE user_id=$1 AND notification_id=$2
            """,
            user_id,
            notification_id,
        )


async def mark_cd_boost_notification_failed(
    user_id: int,
    notification_id: str,
    error: str,
    retry_after: float,
):
    now = time.time()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE user_cd_boosts
            SET notification_attempts=notification_attempts+1,
                notification_next_attempt_at=$1,
                notification_locked_until=0,
                notification_last_error=$2
            WHERE user_id=$3 AND notification_id=$4
            """,
            now + max(1, retry_after),
            error[:1000],
            user_id,
            notification_id,
        )


async def get_duel_cooldown_config(guild_id: int, default: int) -> int:
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT cooldown FROM duel_config WHERE guild_id=$1",
            guild_id,
        )
    return int(value) if value is not None else default


async def set_duel_cooldown_config(guild_id: int, cooldown: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO duel_config (guild_id, cooldown)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET cooldown=EXCLUDED.cooldown
            """,
            guild_id,
            cooldown,
        )


async def get_duel_active_config(guild_id: int, default: bool = True) -> bool:
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT activa FROM duel_config WHERE guild_id=$1",
            guild_id,
        )
    return bool(value) if value is not None else default


async def set_duel_active_config(
    guild_id: int,
    activa: bool,
    default_cooldown: int,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO duel_config (guild_id, cooldown, activa)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id) DO UPDATE SET activa=EXCLUDED.activa
            """,
            guild_id,
            default_cooldown,
            activa,
        )


async def get_system_toggle(name: str, default: bool) -> bool:
    """Obtiene un interruptor global persistente sin alterar su valor por defecto."""
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT active FROM system_toggles WHERE name=$1",
            name,
        )
    return bool(value) if value is not None else default


async def set_system_toggle(name: str, active: bool) -> None:
    """Guarda un interruptor global para que sobreviva reinicios y redeploys."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO system_toggles (name, active)
            VALUES ($1, $2)
            ON CONFLICT (name) DO UPDATE SET active=EXCLUDED.active
            """,
            name,
            active,
        )


# ── APUESTAS TRANSACCIONALES ───────────────────────────

async def reserve_wager(
    user_id: int,
    game: str,
    amount: int,
    *,
    source: str = "balance",
    session_id: str | None = None,
    expires_in: int = 600,
    track_event: bool = True,
    idempotency_key: str | None = None,
    exclusive_pending: bool = False,
    enforce_cooldown: bool = False,
):
    """
    Descuenta y registra una apuesta pendiente en una sola transacción.

    Las opciones de exclusividad se validan después de bloquear la fila del
    usuario en PostgreSQL. Así, dos instancias del bot no pueden reservar a la
    vez una misma solicitud ni crear dos partidas exclusivas para el usuario.
    """
    if amount <= 0 or source not in {"balance", "bank"}:
        return {"ok": False, "reason": "invalid_wager"}

    await get_user(user_id)
    async with _get_economy_lock(user_id):
        user = cache.get_cached(user_id)
        wager_id = str(uuid.uuid4())
        session_id = idempotency_key or session_id or wager_id
        created_at = time.time()
        expires_at = created_at + max(60, expires_in)

        async with pool.acquire() as conn:
            async with conn.transaction():
                # El lock de asyncio solo coordina esta instancia. Este bloqueo
                # de fila serializa también reservas hechas por otro proceso.
                await conn.fetchval(
                    "SELECT id FROM users WHERE id=$1 FOR UPDATE",
                    user_id,
                )

                if idempotency_key:
                    existing = await conn.fetchrow(
                        """
                        SELECT id, status FROM wagers
                        WHERE session_id=$1 AND game=$2 AND user_id=$3
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        idempotency_key,
                        game,
                        user_id,
                    )
                    if existing:
                        return {
                            "ok": False,
                            "reason": "duplicate_request",
                            "id": existing["id"],
                            "status": existing["status"],
                        }

                if exclusive_pending:
                    pending = await conn.fetchrow(
                        """
                        SELECT id FROM wagers
                        WHERE user_id=$1 AND game=$2 AND status='pending'
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        user_id,
                        game,
                    )
                    if pending:
                        return {
                            "ok": False,
                            "reason": "already_pending",
                            "id": pending["id"],
                        }

                if enforce_cooldown:
                    if game == "memo":
                        cooldown_until = await conn.fetchval("""
                            SELECT expira_en FROM command_cooldowns
                            WHERE scope_type='user' AND scope_id=$1 AND command='memo'
                        """, user_id)
                    else:
                        cooldown_until = await conn.fetchval(
                            """
                            SELECT expira_en FROM game_cooldowns
                            WHERE user_id=$1 AND game=$2
                            """,
                            user_id,
                            game,
                        )
                    if cooldown_until and cooldown_until > created_at:
                        return {
                            "ok": False,
                            "reason": "cooldown",
                            "expires_at": float(cooldown_until),
                        }

                if not user or user[source] < amount:
                    return {
                        "ok": False,
                        "reason": f"insufficient_{source}",
                        "available": user[source] if user else 0,
                    }

                new_balance = (
                    user["balance"] - amount
                    if source == "balance"
                    else user["balance"]
                )
                new_bank = (
                    user["bank"] - amount
                    if source == "bank"
                    else user["bank"]
                )
                await conn.execute(
                    """
                    UPDATE users SET balance=$1, bank=$2,
                        cooldown_work=$3, cooldown_crime=$4
                    WHERE id=$5
                    """,
                    new_balance,
                    new_bank,
                    user["cooldown_work"],
                    user["cooldown_crime"],
                    user_id,
                )
                await conn.execute(
                    """
                    INSERT INTO wagers (
                        id, session_id, game, user_id, amount, source,
                        status, payout, track_event, created_at, expires_at
                    )
                    VALUES ($1,$2,$3,$4,$5,$6,'pending',0,$7,$8,$9)
                    """,
                    wager_id,
                    session_id,
                    game,
                    user_id,
                    amount,
                    source,
                    track_event,
                    created_at,
                    expires_at,
                )

        if source == "balance":
            cache.update_cached_balance(user_id, -amount, track_event=False)
        else:
            cache.update_cached_bank(user_id, -amount, track_event=False)

        return {
            "ok": True,
            "id": wager_id,
            "session_id": session_id,
            "amount": amount,
            "source": source,
        }


async def increase_wager(wager_id: str, extra_amount: int):
    """Amplía el riesgo de una apuesta pendiente, validando fondos primero."""
    if extra_amount <= 0:
        return {"ok": True, "added": 0}

    async with pool.acquire() as conn:
        preliminary = await conn.fetchrow(
            "SELECT user_id FROM wagers WHERE id=$1",
            wager_id,
        )
    if not preliminary:
        return {"ok": False, "reason": "not_found"}

    user_id = preliminary["user_id"]
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        user = cache.get_cached(user_id)
        async with pool.acquire() as conn:
            async with conn.transaction():
                wager = await conn.fetchrow(
                    "SELECT * FROM wagers WHERE id=$1 FOR UPDATE",
                    wager_id,
                )
                if not wager or wager["status"] != "pending":
                    return {"ok": False, "reason": "not_pending"}

                source = wager["source"]
                if not user or user[source] < extra_amount:
                    return {
                        "ok": False,
                        "reason": f"insufficient_{source}",
                        "available": user[source] if user else 0,
                    }

                new_balance = (
                    user["balance"] - extra_amount
                    if source == "balance"
                    else user["balance"]
                )
                new_bank = (
                    user["bank"] - extra_amount
                    if source == "bank"
                    else user["bank"]
                )
                await conn.execute(
                    """
                    UPDATE users SET balance=$1, bank=$2,
                        cooldown_work=$3, cooldown_crime=$4
                    WHERE id=$5
                    """,
                    new_balance,
                    new_bank,
                    user["cooldown_work"],
                    user["cooldown_crime"],
                    user_id,
                )
                await conn.execute(
                    "UPDATE wagers SET amount=amount+$1 WHERE id=$2",
                    extra_amount,
                    wager_id,
                )

        if source == "balance":
            cache.update_cached_balance(user_id, -extra_amount, track_event=False)
        else:
            cache.update_cached_bank(user_id, -extra_amount, track_event=False)
        return {"ok": True, "added": extra_amount}


async def extend_wager_expiry(wager_id: str, expires_in: int = 300) -> bool:
    """Renueva el vencimiento de una apuesta interactiva aún pendiente."""
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE wagers
            SET expires_at=GREATEST(expires_at, $2)
            WHERE id=$1 AND status='pending'
            """,
            wager_id,
            time.time() + max(60, expires_in),
        )
    return result.endswith("1")


async def renew_memo_wager(wager_id: str, expires_in: int) -> bool:
    """Keep an active board funded without reviving an expired reservation."""
    now = time.time()
    async with pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE wagers SET expires_at=GREATEST(expires_at, $2)
            WHERE id=$1 AND game='memo' AND status='pending' AND expires_at>$3
        """, wager_id, now + expires_in, now)
    return result == "UPDATE 1"


async def finalize_wager(
    wager_id: str,
    *,
    payout: int,
    status: str,
    require_expired: bool = False,
):
    """Liquida una apuesta una sola vez y sincroniza DB, caché y evento."""
    if payout < 0 or status not in {"settled", "lost", "refunded"}:
        return {"ok": False, "reason": "invalid_settlement"}

    async with pool.acquire() as conn:
        preliminary = await conn.fetchrow(
            "SELECT user_id FROM wagers WHERE id=$1",
            wager_id,
        )
    if not preliminary:
        return {"ok": False, "reason": "not_found"}

    user_id = preliminary["user_id"]
    await get_user(user_id)
    async with _get_economy_lock(user_id):
        user = cache.get_cached(user_id)
        async with pool.acquire() as conn:
            async with conn.transaction():
                wager = await conn.fetchrow(
                    "SELECT * FROM wagers WHERE id=$1 FOR UPDATE",
                    wager_id,
                )
                if not wager:
                    return {"ok": False, "reason": "not_found"}
                if wager["status"] != "pending":
                    return {
                        "ok": False,
                        "reason": "already_finalized",
                        "status": wager["status"],
                    }
                if require_expired and wager["expires_at"] > time.time():
                    return {
                        "ok": False,
                        "reason": "not_expired",
                        "expires_at": wager["expires_at"],
                    }
                if status != "refunded" and wager.get("game") == "memo" and wager["expires_at"] <= time.time():
                    return {"ok": False, "reason": "expired"}

                source = wager["source"]
                if source == "balance":
                    new_balance = user["balance"] + payout
                    new_bank = user["bank"]
                else:
                    espacio = max(0, cache.MAX_BANK - user["bank"])
                    banco_aplicado = min(payout, espacio)
                    new_bank = user["bank"] + banco_aplicado
                    new_balance = user["balance"] + (payout - banco_aplicado)

                await conn.execute(
                    """
                    UPDATE users SET balance=$1, bank=$2,
                        cooldown_work=$3, cooldown_crime=$4
                    WHERE id=$5
                    """,
                    new_balance,
                    new_bank,
                    user["cooldown_work"],
                    user["cooldown_crime"],
                    user_id,
                )
                await conn.execute(
                    """
                    UPDATE wagers SET status=$1, payout=$2
                    WHERE id=$3
                    """,
                    status,
                    payout,
                    wager_id,
                )
                gifts = 0
                memo_cooldown = None
                if status != "refunded" and wager.get("game") == "memo":
                    from core.config import memo_config

                    memo_cooldown = time.time() + memo_config["cooldown"]
                    await conn.execute("""
                        INSERT INTO command_cooldowns (scope_type, scope_id, command, expira_en)
                        VALUES ('user', $1, 'memo', $2)
                        ON CONFLICT (scope_type, scope_id, command) DO UPDATE SET expira_en=EXCLUDED.expira_en
                    """, user_id, memo_cooldown)
                if status != "refunded" and wager.get("game") in GIFT_GAMES and christmas_drop_active():
                    outcome = "win" if payout > wager["amount"] else "loss" if payout == 0 else "push"
                    gifts = gift_reward(wager["game"], outcome)
                    if gifts:
                        gift_balance = await _credit_christmas_gifts(conn, user_id, gifts)

        if payout:
            if source == "balance":
                cache.update_cached_balance(user_id, payout, track_event=False)
            else:
                cache.update_cached_bank(user_id, payout, track_event=False)


        if gifts:
            cache.set_christmas_gift_balance(user_id, gift_balance)
        return {
            "ok": True,
            "user_id": user_id,
            "amount": wager["amount"],
            "payout": payout,
            "status": status,
            "gifts": gifts,
            "memo_cooldown": memo_cooldown,
        }


async def settle_wager(wager_id: str, payout: int):
    return await finalize_wager(wager_id, payout=payout, status="settled")


async def lose_wager(wager_id: str):
    return await finalize_wager(wager_id, payout=0, status="lost")


async def refund_wager(wager_id: str, *, only_if_expired: bool = False):
    async with pool.acquire() as conn:
        amount = await conn.fetchval(
            "SELECT amount FROM wagers WHERE id=$1 AND status='pending'",
            wager_id,
        )
    if amount is None:
        return {"ok": False, "reason": "not_pending"}
    return await finalize_wager(
        wager_id,
        payout=amount,
        status="refunded",
        require_expired=only_if_expired,
    )


TIC_TAC_TOE_GAME = "tres_en_raya"
TIC_TAC_TOE_WAGER_LEASE = 75
_vieja_config_lock = asyncio.Lock()


async def load_vieja_config() -> None:
    async with _vieja_config_lock, pool.acquire() as conn:
        row = await conn.fetchrow("SELECT active, cooldown_seconds, max_bet FROM vieja_settings WHERE id=TRUE")
        vieja_config.update(dict(row))
        vieja_config["max_bet"] = max(JUGAR_MIN_BET, vieja_config["max_bet"])


async def edit_vieja_config(cooldown_seconds: int, max_bet: int):
    async with _vieja_config_lock, pool.acquire() as conn:
        row = await conn.fetchrow("""
            UPDATE vieja_settings SET cooldown_seconds=$1, max_bet=$2 WHERE id=TRUE
            RETURNING active, cooldown_seconds, max_bet
        """, cooldown_seconds, max_bet)
        vieja_config.update(dict(row))
        vieja_config["max_bet"] = max(JUGAR_MIN_BET, vieja_config["max_bet"])
        return dict(row)


async def toggle_vieja_config() -> bool:
    async with _vieja_config_lock, pool.acquire() as conn:
        row = await conn.fetchrow("""
            UPDATE vieja_settings SET active=NOT active WHERE id=TRUE
            RETURNING active, cooldown_seconds, max_bet
        """)
        vieja_config.update(dict(row))
        vieja_config["max_bet"] = max(JUGAR_MIN_BET, vieja_config["max_bet"])
        return row["active"]


async def reserve_tic_tac_toe_wagers(session_id: str, players: tuple[int, int], amount: int,
                                    *, balance_bypass_ids: tuple[int, ...] = ()):
    """Retiene las dos apuestas juntas y evita partidas simultáneas incluso entre procesos."""
    ids = sorted(set(players))
    if len(ids) != 2 or not JUGAR_MIN_BET <= amount <= VIEJA_WAGER_LIMIT:
        return {"ok": False, "reason": "invalid_wager"}
    async with AsyncExitStack() as stack:
        for uid in ids:
            await stack.enter_async_context(_get_economy_lock(uid))
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("INSERT INTO users (id) SELECT unnest($1::BIGINT[]) ON CONFLICT DO NOTHING", ids)
                users = await conn.fetch("SELECT id, balance FROM users WHERE id=ANY($1::BIGINT[]) ORDER BY id FOR UPDATE", ids)
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM wagers WHERE session_id=$1)", session_id):
                    return {"ok": False, "reason": "duplicate_request", "user_id": players[0]}
                busy = await conn.fetchval("""
                    SELECT user_id FROM wagers WHERE game=$1 AND status='pending' AND user_id=ANY($2::BIGINT[])
                    LIMIT 1
                """, TIC_TAC_TOE_GAME, ids)
                if busy is not None:
                    return {"ok": False, "reason": "already_pending", "user_id": busy}
                cooldown = await conn.fetchrow("""
                    SELECT user_id, expira_en FROM game_cooldowns
                    WHERE game=$1 AND user_id=ANY($2::BIGINT[]) AND expira_en>$3 LIMIT 1
                """, TIC_TAC_TOE_GAME, ids, time.time())
                if cooldown is not None:
                    return {"ok": False, "reason": "cooldown", "user_id": cooldown["user_id"],
                            "expires_at": cooldown["expira_en"]}
                for user in users:
                    if (user["balance"] - amount < -2_147_483_648
                            or (user["balance"] < amount and user["id"] not in balance_bypass_ids)):
                        return {"ok": False, "reason": "insufficient_balance", "user_id": user["id"]}
                now = time.time()
                states, wagers = {}, {}
                for uid in ids:
                    states[uid] = await conn.fetchrow("UPDATE users SET balance=balance-$2 WHERE id=$1 RETURNING *", uid, amount)
                    wagers[uid] = str(uuid.uuid4())
                    await conn.execute("""
                        INSERT INTO wagers (id, session_id, game, user_id, amount, source, track_event, created_at, expires_at)
                        VALUES ($1,$2,$3,$4,$5,'balance',FALSE,$6,$7)
                    """, wagers[uid], session_id, TIC_TAC_TOE_GAME, uid, amount, now, now + TIC_TAC_TOE_WAGER_LEASE)
        for uid, state in states.items():
            cache.set_cache(uid, state)
    return {"ok": True, "wagers": wagers}


async def renew_tic_tac_toe_wagers(session_id: str) -> bool:
    async with pool.acquire() as conn:
        now = time.time()
        result = await conn.execute("""
            WITH active AS (
                SELECT id FROM wagers WHERE session_id=$1 AND game='tres_en_raya'
                    AND status='pending' AND expires_at > $3 ORDER BY user_id, id FOR UPDATE
            )
            UPDATE wagers SET expires_at=GREATEST(wagers.expires_at, $2)
            FROM active WHERE wagers.id=active.id
        """, session_id, now + TIC_TAC_TOE_WAGER_LEASE, now)
    return result == "UPDATE 2"


async def refund_wager_session(session_id: str):
    result = await finalize_wager_session(session_id, refund=True)
    return result.get("count", 0) if result.get("ok") else 0


async def finalize_wager_session(
    session_id: str,
    payouts: dict[str, int] | None = None,
    *,
    refund: bool = False,
    only_if_expired: bool = False,
    game_cooldowns: dict[int, float] | None = None,
    gift_players: tuple[int, ...] = (),
):
    """Liquida en una única transacción todas las apuestas pendientes de una sesión."""
    payouts = payouts or {}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT * FROM wagers
            WHERE session_id=$1 AND status='pending'
            ORDER BY user_id, id
            """,
            session_id,
        )
    if not rows:
        return {"ok": False, "reason": "not_pending", "count": 0}

    user_ids = sorted({row["user_id"] for row in rows})
    for user_id in user_ids:
        await get_user(user_id)

    async with AsyncExitStack() as stack:
        for user_id in user_ids:
            await stack.enter_async_context(_get_economy_lock(user_id))

        states = {
            user_id: dict(cache.get_cached(user_id))
            for user_id in user_ids
        }
        settlements = []
        gifts, gift_balances = {}, {}

        async with pool.acquire() as conn:
            async with conn.transaction():
                tic_tac_toe = all(row["game"] == TIC_TAC_TOE_GAME for row in rows)
                if tic_tac_toe:
                    await conn.fetch("SELECT id FROM users WHERE id=ANY($1::BIGINT[]) ORDER BY id FOR UPDATE", user_ids)
                locked_rows = await conn.fetch(
                    """
                    SELECT * FROM wagers
                    WHERE session_id=$1 AND status='pending'
                    ORDER BY user_id, id
                    FOR UPDATE
                    """,
                    session_id,
                )
                if not locked_rows:
                    return {"ok": False, "reason": "not_pending", "count": 0}
                if only_if_expired and any(row["expires_at"] > time.time() for row in locked_rows):
                    return {"ok": False, "reason": "not_expired", "count": 0}
                if tic_tac_toe and not refund and (
                    len(locked_rows) != 2 or any(row["expires_at"] <= time.time() for row in locked_rows)
                ):
                    return {"ok": False, "reason": "not_pending", "count": 0}

                reward_gifts = tic_tac_toe and not refund and gift_players and christmas_drop_active()
                for wager in locked_rows:
                    payout = (
                        wager["amount"]
                        if refund
                        else max(0, int(payouts.get(wager["id"], 0)))
                    )
                    status = (
                        "refunded"
                        if refund
                        else ("settled" if payout > 0 else "lost")
                    )
                    state = states[wager["user_id"]]

                    if wager["source"] == "balance":
                        state["balance"] += payout
                    else:
                        espacio = max(0, cache.MAX_BANK - state["bank"])
                        banco_aplicado = min(payout, espacio)
                        state["bank"] += banco_aplicado
                        state["balance"] += payout - banco_aplicado

                    await conn.execute(
                        """
                        UPDATE wagers SET status=$1, payout=$2
                        WHERE id=$3
                        """,
                        status,
                        payout,
                        wager["id"],
                    )
                    settlements.append((dict(wager), payout, status))
                    if reward_gifts and wager["user_id"] in gift_players:
                        uid = wager["user_id"]
                        outcome = "win" if payout > wager["amount"] else "loss" if payout == 0 else "push"
                        quantity = gift_reward(TIC_TAC_TOE_GAME, outcome)
                        if quantity:
                            gift_balances[uid] = await _credit_christmas_gifts(conn, uid, quantity)
                            gifts[uid] = quantity

                for user_id, state in states.items():
                    if tic_tac_toe:
                        payout = sum(payout for wager, payout, _ in settlements if wager["user_id"] == user_id)
                        states[user_id] = await conn.fetchrow(
                            "UPDATE users SET balance=balance+$2 WHERE id=$1 RETURNING *", user_id, payout,
                        )
                        if not refund and game_cooldowns and user_id in game_cooldowns:
                            await conn.execute("""
                                INSERT INTO game_cooldowns (user_id, game, expira_en) VALUES ($1,$2,$3)
                                ON CONFLICT (user_id, game) DO UPDATE SET expira_en=EXCLUDED.expira_en
                            """, user_id, TIC_TAC_TOE_GAME, game_cooldowns[user_id])
                        continue
                    await conn.execute(
                        """
                        UPDATE users SET balance=$1, bank=$2,
                            cooldown_work=$3, cooldown_crime=$4
                        WHERE id=$5
                        """,
                        state["balance"],
                        state["bank"],
                        state["cooldown_work"],
                        state["cooldown_crime"],
                        user_id,
                    )

        if tic_tac_toe:
            for uid, state in states.items():
                cache.set_cache(uid, state)
            for uid, balance in gift_balances.items():
                cache.set_christmas_gift_balance(uid, balance)
            return {"ok": True, "count": len(settlements), "gifts": gifts}

        for wager, payout, status in settlements:
            if payout:
                if wager["source"] == "balance":
                    cache.update_cached_balance(
                        wager["user_id"],
                        payout,
                        track_event=False,
                    )
                else:
                    cache.update_cached_bank(
                        wager["user_id"],
                        payout,
                        track_event=False,
                    )


    return {"ok": True, "count": len(settlements)}


async def settle_wager_session(session_id: str, payouts: dict[str, int], *,
                               game_cooldowns: dict[int, float] | None = None,
                               gift_players: tuple[int, ...] = ()):
    return await finalize_wager_session(session_id, payouts, game_cooldowns=game_cooldowns, gift_players=gift_players)


async def recover_pending_wagers():
    """
    Reembolsa únicamente apuestas realmente vencidas.

    Una instancia nueva no debe tocar apuestas frescas que todavía puede estar
    procesando la instancia anterior durante un despliegue de SquareCloud.
    """
    async with pool.acquire() as conn:
        wager_ids = await conn.fetch(
            """
            SELECT id, game, session_id FROM wagers
            WHERE status='pending' AND expires_at <= $1
            ORDER BY expires_at
            """,
            time.time(),
        )

    recovered = 0
    checked_sessions = set()
    for row in wager_ids:
        if row["game"] == TIC_TAC_TOE_GAME:
            session_id = row["session_id"]
            if session_id not in checked_sessions:
                checked_sessions.add(session_id)
                result = await finalize_wager_session(session_id, refund=True, only_if_expired=True)
                recovered += result.get("count", 0)
            continue
        result = await refund_wager(row["id"], only_if_expired=True)
        if result.get("ok"):
            recovered += 1
    return recovered


async def ensure_wager_constraints():
    """
    Instala las garantías de unicidad después de recuperar apuestas huérfanas.

    Los índices viven en PostgreSQL, por lo que siguen protegiendo incluso
    durante el breve solapamiento entre la instancia vieja y la nueva al
    desplegar en SquareCloud.
    """
    async with pool.acquire() as conn:
        duplicates = await conn.fetch(
            """
            SELECT id FROM (
                SELECT id,
                    ROW_NUMBER() OVER (
                        PARTITION BY user_id, game
                        ORDER BY created_at, id
                    ) AS position
                FROM wagers
                WHERE status='pending' AND game IN ('dados', 'bj', 'ruleta')
            ) pending
            WHERE position > 1
            """
        )
    for duplicate in duplicates:
        await refund_wager(duplicate["id"])

    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS wagers_unique_dados_request_idx
            ON wagers (session_id)
            WHERE game='dados'
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS wagers_one_pending_dados_idx
            ON wagers (user_id)
            WHERE game='dados' AND status='pending'
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS wagers_unique_bj_request_idx
            ON wagers (session_id)
            WHERE game='bj'
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS wagers_one_pending_bj_idx
            ON wagers (user_id)
            WHERE game='bj' AND status='pending'
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS wagers_unique_ruleta_request_idx
            ON wagers (session_id)
            WHERE game='ruleta'
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS wagers_one_pending_ruleta_idx
            ON wagers (user_id)
            WHERE game='ruleta' AND status='pending'
            """
        )


# ── ITEMS ──────────────────────────────────────────────

async def load_items_to_cache():
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM items")
    cache.set_items_cache([dict(r) for r in rows])

async def get_all_items():
    items = cache.get_items_cache()
    if items:
        return items
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM items")
    items = [dict(r) for r in rows]
    cache.set_items_cache(items)
    return items

async def get_item_by_name(nombre):
    items = await get_all_items()
    nombre = nombre.lower().strip()
    return next((i for i in items if i["nombre"].lower() == nombre), None)

async def add_item(nombre, descripcion, descripcion_larga, precio, cantidad,
                   stock, icono, utilizable, mensaje_uso, rol_id, duracion,
                   limite_por_usuario=0, limite_uso=0, cd_boost=False,
                   caduca_dias=0):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO items
                (nombre, descripcion, descripcion_larga, precio, cantidad,
                 stock, icono, utilizable, mensaje_uso, rol_id, duracion,
                 limite_por_usuario, limite_uso, cd_boost, caduca_dias)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
        """, nombre, descripcion, descripcion_larga, precio, cantidad,
             stock, icono, utilizable, mensaje_uso, rol_id, duracion,
             limite_por_usuario, limite_uso, cd_boost, caduca_dias)
    await load_items_to_cache()

async def edit_item(
    item_id, nombre=None, precio=None, stock=None, descripcion=None, mensaje_uso=None,
    limite_por_usuario=None, limite_uso=None, cd_boost=None, icono=None,
):
    async with pool.acquire() as conn:
        if nombre:
            await conn.execute("UPDATE items SET nombre=$1 WHERE id=$2", nombre, item_id)
        if precio is not None:
            await conn.execute("UPDATE items SET precio=$1 WHERE id=$2", precio, item_id)
        if stock is not None:
            await conn.execute("UPDATE items SET stock=$1 WHERE id=$2", stock, item_id)
        if descripcion:
            await conn.execute("UPDATE items SET descripcion=$1 WHERE id=$2", descripcion, item_id)
        if icono is not None:
            await conn.execute("UPDATE items SET icono=$1 WHERE id=$2", icono, item_id)
        if mensaje_uso is not None:
            await conn.execute("UPDATE items SET mensaje_uso=$1 WHERE id=$2", mensaje_uso, item_id)
        if limite_por_usuario is not None:
            await conn.execute("UPDATE items SET limite_por_usuario=$1 WHERE id=$2", limite_por_usuario, item_id)
        if limite_uso is not None:
            await conn.execute("UPDATE items SET limite_uso=$1 WHERE id=$2", limite_uso, item_id)
        if cd_boost is not None:
            await conn.execute("UPDATE items SET cd_boost=$1 WHERE id=$2", cd_boost, item_id)
    await load_items_to_cache()


async def set_item_log_uso_channel(item_id, channel_id):
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE items SET log_uso_channel_id=$1 WHERE id=$2",
            channel_id,
            item_id,
        )
    await load_items_to_cache()

async def delete_item(item_id):
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM inventario WHERE item_id=$1", item_id)
        affected_users = [r["user_id"] for r in rows]
        await conn.execute("DELETE FROM inventario_vencimientos WHERE item_id=$1", item_id)
        await conn.execute("DELETE FROM inventario WHERE item_id=$1", item_id)
        await conn.execute("DELETE FROM items WHERE id=$1", item_id)
    for user_id in affected_users:
        cache.invalidate_inventory_cache(user_id)
    await load_items_to_cache()

async def reduce_stock(item_id, cantidad=1):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE items
            SET stock = stock - $2
            WHERE id=$1 AND stock >= $2
            RETURNING stock
            """,
            item_id, cantidad
        )
    if row:
        await load_items_to_cache()
        return True
    return False

async def add_stock(item_id, cantidad):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            WITH current AS (
                SELECT stock AS previous_stock
                FROM items
                WHERE id=$2
                FOR UPDATE
            )
            UPDATE items
            SET stock = CASE
                WHEN current.previous_stock = -1 THEN $1
                ELSE items.stock + $1
            END
            FROM current
            WHERE items.id=$2
            RETURNING current.previous_stock, items.stock AS stock
            """,
            cantidad,
            item_id,
        )
    if not row:
        return None
    await load_items_to_cache()
    return row["previous_stock"], row["stock"]


async def remove_stock(item_id: int, cantidad: int) -> dict:
    if cantidad <= 0:
        return {"status": "invalid_quantity"}

    async with pool.acquire() as conn:
        async with conn.transaction():
            stock = await conn.fetchval("SELECT stock FROM items WHERE id=$1 FOR UPDATE", item_id)
            if stock is None:
                return {"status": "not_found"}
            if stock == -1:
                return {"status": "unlimited"}
            if stock < cantidad:
                return {"status": "insufficient", "stock": stock}
            new_stock = await conn.fetchval(
                "UPDATE items SET stock = stock - $2 WHERE id=$1 RETURNING stock",
                item_id, cantidad,
            )
    await load_items_to_cache()
    return {"status": "updated", "previous_stock": stock, "stock": new_stock}


# ── INVENTARIO ─────────────────────────────────────────

async def add_to_inventory(user_id, item_id, cantidad=1):
    if cantidad <= 0:
        return {"ok": False, "reason": "invalid_quantity"}
    if cantidad > INVENTORY_ITEM_MAX_QUANTITY:
        return {
            "ok": False,
            "reason": "inventory_cap",
            "limit": INVENTORY_ITEM_MAX_QUANTITY,
        }

    async with pool.acquire() as conn:
        async with conn.transaction():
            item = await conn.fetchrow(
                "SELECT caduca_dias FROM items WHERE id=$1",
                item_id,
            )
            row = await conn.fetchrow(
                """
                INSERT INTO inventario (user_id, item_id, cantidad)
                VALUES ($1, $2, $3)
                ON CONFLICT (user_id, item_id)
                DO UPDATE SET cantidad = inventario.cantidad + EXCLUDED.cantidad
                WHERE inventario.cantidad + EXCLUDED.cantidad <= $4
                RETURNING cantidad
                """,
                user_id,
                item_id,
                cantidad,
                INVENTORY_ITEM_MAX_QUANTITY,
            )
            if row is None:
                return {
                    "ok": False,
                    "reason": "inventory_cap",
                    "limit": INVENTORY_ITEM_MAX_QUANTITY,
                }

            caduca_dias = int(item["caduca_dias"] or 0) if item else 0
            if caduca_dias > 0:
                ahora = time.time()
                # Los artículos entregados por staff no salieron del stock de
                # la tienda, por eso no deben reabastecerlo al vencer.
                await conn.execute(
                    """
                    INSERT INTO inventario_vencimientos (
                        user_id, item_id, cantidad, stock_unidades,
                        expira_en, creado_en
                    ) VALUES ($1, $2, $3, 0, $4, $5)
                    """,
                    user_id,
                    item_id,
                    cantidad,
                    ahora + caduca_dias * 86400,
                    ahora,
                )
    cache.invalidate_inventory_cache(user_id)
    return {"ok": True, "quantity": row["cantidad"]}


async def purchase_item(user_id, item_id, unidades=1, use_bank=False):
    """
    Compra de tienda en una sola operación: valida saldo, stock, límite por usuario,
    actualiza inventario y persiste el saldo resultante.
    """
    if unidades <= 0:
        return {"ok": False, "reason": "invalid_units"}

    lock = _get_purchase_lock(user_id)
    async with lock:
        user = await get_user(user_id)

        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow(
                    "SELECT * FROM items WHERE id=$1 FOR UPDATE",
                    item_id
                )
                if not item:
                    return {"ok": False, "reason": "not_found"}

                item_data = dict(item)
                stock = item_data["stock"]
                if stock == 0:
                    return {"ok": False, "reason": "out_of_stock", "item": item_data}
                if stock != -1 and stock < unidades:
                    return {
                        "ok": False,
                        "reason": "insufficient_stock",
                        "item": item_data,
                        "available": stock,
                    }

                inv_row = await conn.fetchrow(
                    """
                    SELECT cantidad FROM inventario
                    WHERE user_id=$1 AND item_id=$2
                    FOR UPDATE
                    """,
                    user_id, item_id
                )
                poseidos = inv_row["cantidad"] if inv_row else 0
                cantidad_compra = item_data.get("cantidad", 1) * unidades

                if poseidos + cantidad_compra > INVENTORY_ITEM_MAX_QUANTITY:
                    return {
                        "ok": False,
                        "reason": "inventory_cap",
                        "item": item_data,
                        "limit": INVENTORY_ITEM_MAX_QUANTITY,
                        "owned": poseidos,
                        "available": max(
                            0,
                            INVENTORY_ITEM_MAX_QUANTITY - poseidos,
                        ),
                    }

                limite = item_data.get("limite_por_usuario", 0) or 0
                if limite > 0 and poseidos + cantidad_compra > limite:
                    return {
                        "ok": False,
                        "reason": "limit",
                        "item": item_data,
                        "limit": limite,
                        "owned": poseidos,
                        "available": max(0, limite - poseidos),
                    }

                precio_unitario = item_data["precio"]
                total = precio_unitario * unidades
                balance = user["balance"]
                bank = user["bank"]
                if use_bank:
                    if bank < total:
                        return {
                            "ok": False,
                            "reason": "insufficient_bank",
                            "item": item_data,
                            "total": total,
                            "precio_unitario": precio_unitario,
                        }
                    bank -= total
                else:
                    if balance < total:
                        return {
                            "ok": False,
                            "reason": "insufficient_balance",
                            "item": item_data,
                            "total": total,
                            "precio_unitario": precio_unitario,
                        }
                    balance -= total

                await conn.execute(
                    """
                    UPDATE users
                    SET balance=$1, bank=$2, cooldown_work=$3, cooldown_crime=$4
                    WHERE id=$5
                    """,
                    balance, bank, user["cooldown_work"], user["cooldown_crime"], user_id
                )
                await conn.execute(
                    """
                    INSERT INTO inventario (user_id, item_id, cantidad)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (user_id, item_id)
                    DO UPDATE SET cantidad = inventario.cantidad + EXCLUDED.cantidad
                    """,
                    user_id, item_id, cantidad_compra
                )
                caduca_dias = int(item_data.get("caduca_dias") or 0)
                if caduca_dias > 0:
                    creado_en = time.time()
                    expira_en = creado_en + caduca_dias * 86400
                    # Un lote por unidad de stock conserva correctamente el
                    # reabastecimiento incluso si una compra entrega más de un item.
                    await conn.execute(
                        """
                        INSERT INTO inventario_vencimientos (
                            user_id, item_id, cantidad, stock_unidades,
                            expira_en, creado_en
                        )
                        SELECT $1, $2, $3, 1, $4, $5
                        FROM generate_series(1, $6)
                        """,
                        user_id,
                        item_id,
                        item_data.get("cantidad", 1),
                        expira_en,
                        creado_en,
                        unidades,
                    )
                if stock != -1:
                    await conn.execute(
                        "UPDATE items SET stock = stock - $1 WHERE id=$2",
                        unidades, item_id
                    )

        cache.set_cache(user_id, {
            "balance": balance,
            "bank": bank,
            "cooldown_work": user["cooldown_work"],
            "cooldown_crime": user["cooldown_crime"],
        })
        cache.clear_dirty(user_id)
        cache.invalidate_inventory_cache(user_id)
        if stock != -1:
            item_data["stock"] = stock - unidades
            await load_items_to_cache()

        return {
            "ok": True,
            "item": item_data,
            "total": total,
            "precio_unitario": precio_unitario,
            "cantidad_compra": cantidad_compra,
        }

async def get_inventory_from_db(user_id):
    ahora = time.time()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT i.id, i.nombre, i.icono, i.utilizable, i.mensaje_uso,
                   i.rol_id, i.duracion, i.limite_uso, i.cd_boost,
                   i.log_uso_channel_id, i.caduca_dias,
                   GREATEST(
                       inv.cantidad - COALESCE(
                           SUM(iv.cantidad) FILTER (WHERE iv.expira_en <= $2),
                           0
                       ),
                       0
                   ) AS cantidad,
                   MIN(iv.expira_en) FILTER (WHERE iv.expira_en > $2) AS expira_en
            FROM inventario inv
            JOIN items i ON inv.item_id = i.id
            LEFT JOIN inventario_vencimientos iv
                   ON iv.user_id=inv.user_id AND iv.item_id=inv.item_id
            WHERE inv.user_id = $1
            GROUP BY i.id, inv.cantidad
            HAVING GREATEST(
                       inv.cantidad - COALESCE(
                           SUM(iv.cantidad) FILTER (WHERE iv.expira_en <= $2),
                           0
                       ),
                       0
                   ) > 0
            ORDER BY i.nombre
        """, user_id, ahora)
    items = [dict(row) for row in rows]
    return sorted(items, key=lambda item: item["nombre"].casefold())

async def get_inventory(user_id):
    cached = cache.get_inventory_cache(user_id)
    if cached is not None:
        ahora = time.time()
        if not any(
            item.get("expira_en") and float(item["expira_en"]) <= ahora
            for item in cached
        ):
            return cached
    items = await get_inventory_from_db(user_id)
    cache.set_inventory_cache(user_id, items)
    return items


async def _descontar_lotes_vencibles(conn, user_id: int, item_id: int, cantidad: int):
    """Descuenta los lotes vigentes con vencimiento más próximo.

    Los lotes ya vencidos no se consumen aquí: los retira el worker de
    caducidad y, si siguen íntegros, los repone al stock de la tienda.
    """
    ahora = time.time()
    restante = cantidad
    while restante > 0:
        lote = await conn.fetchrow(
            """
            SELECT id, cantidad, stock_unidades
            FROM inventario_vencimientos
            WHERE user_id=$1 AND item_id=$2 AND expira_en > $3
            ORDER BY expira_en, id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """,
            user_id,
            item_id,
            ahora,
        )
        if not lote:
            return
        retirado = min(restante, lote["cantidad"])
        nueva_cantidad = lote["cantidad"] - retirado
        # Un paquete parcialmente consumido no puede restablecerse al stock.
        nuevo_stock = 0 if retirado else lote["stock_unidades"]
        if nueva_cantidad:
            await conn.execute(
                """
                UPDATE inventario_vencimientos
                SET cantidad=$2, stock_unidades=$3
                WHERE id=$1
                """,
                lote["id"],
                nueva_cantidad,
                nuevo_stock,
            )
        else:
            await conn.execute(
                "DELETE FROM inventario_vencimientos WHERE id=$1",
                lote["id"],
            )
        restante -= retirado


async def retirar_items_vencidos(limit: int = 500) -> dict:
    """Retira lotes vencidos y repone su stock limitado en una transacción.

    Solo se restablecen paquetes íntegros: una unidad parcialmente usada nunca
    aumenta el stock de nuevo. El resultado permite al worker decidir si debe
    publicar el aviso general de vencimientos.
    """
    ahora = time.time()
    usuarios_afectados = set()
    items_afectados = set()
    stock_por_item = {}
    detalle_por_item = {}
    unidades_retiradas = 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            lotes = await conn.fetch(
                """
                SELECT iv.id, iv.user_id, iv.item_id, iv.cantidad,
                       iv.stock_unidades, i.nombre
                FROM inventario_vencimientos iv
                LEFT JOIN items i ON i.id = iv.item_id
                WHERE iv.expira_en <= $1
                ORDER BY iv.expira_en, iv.id
                FOR UPDATE OF iv SKIP LOCKED
                LIMIT $2
                """,
                ahora,
                limit,
            )
            # Bloquear primero los items en orden estable evita el ciclo de
            # bloqueos con purchase_item (items -> inventario).
            for item_id in sorted({int(lote["item_id"]) for lote in lotes}):
                await conn.execute(
                    "SELECT 1 FROM items WHERE id=$1 FOR UPDATE",
                    item_id,
                )
            for lote in lotes:
                inventario = await conn.fetchrow(
                    """
                    SELECT cantidad FROM inventario
                    WHERE user_id=$1 AND item_id=$2
                    FOR UPDATE
                    """,
                    lote["user_id"],
                    lote["item_id"],
                )
                disponible = int(inventario["cantidad"]) if inventario else 0
                retirar = min(disponible, int(lote["cantidad"]))

                if retirar:
                    restante = disponible - retirar
                    if restante:
                        await conn.execute(
                            """
                            UPDATE inventario SET cantidad=$1
                            WHERE user_id=$2 AND item_id=$3
                            """,
                            restante,
                            lote["user_id"],
                            lote["item_id"],
                        )
                    else:
                        await conn.execute(
                            "DELETE FROM inventario WHERE user_id=$1 AND item_id=$2",
                            lote["user_id"],
                            lote["item_id"],
                        )
                    usuarios_afectados.add(lote["user_id"])
                    items_afectados.add(lote["item_id"])
                    unidades_retiradas += retirar

                    if retirar == lote["cantidad"] and lote["stock_unidades"]:
                        item_id = lote["item_id"]
                        stock_por_item[item_id] = (
                            stock_por_item.get(item_id, 0)
                            + int(lote["stock_unidades"])
                        )
                        detalle = detalle_por_item.setdefault(
                            item_id,
                            {
                                "item_id": item_id,
                                "nombre": (
                                    lote["nombre"]
                                    if "nombre" in lote and lote["nombre"]
                                    else f"Ítem {item_id}"
                                ),
                                "cantidad": 0,
                            },
                        )
                        detalle["cantidad"] += retirar

                await conn.execute(
                    "DELETE FROM inventario_vencimientos WHERE id=$1",
                    lote["id"],
                )

            stock_repuesto = 0
            detalles = []
            for item_id, unidades in stock_por_item.items():
                row = await conn.fetchrow(
                    """
                    UPDATE items
                    SET stock=stock+$1
                    WHERE id=$2 AND stock != -1
                    RETURNING stock
                    """,
                    unidades,
                    item_id,
                )
                if row is not None:
                    stock_repuesto += unidades
                    detalles.append(detalle_por_item[item_id])

    for user_id in usuarios_afectados:
        cache.invalidate_inventory_cache(user_id)
    if stock_por_item:
        await load_items_to_cache()
    return {
        "lotes": len(lotes),
        "unidades_retiradas": unidades_retiradas,
        "items_distintos": len(items_afectados),
        "stock_repuesto": stock_repuesto,
        "detalles": detalles,
    }


async def remove_from_inventory(user_id, item_nombre):
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT inv.item_id, inv.cantidad FROM inventario inv
            JOIN items i ON inv.item_id = i.id
            WHERE inv.user_id=$1 AND LOWER(i.nombre)=$2
        """, user_id, item_nombre.lower())
        if not row:
            return False
        if row["cantidad"] > 1:
            await conn.execute(
                "UPDATE inventario SET cantidad=cantidad-1 WHERE user_id=$1 AND item_id=$2",
                user_id, row["item_id"]
            )
        else:
            await conn.execute(
                "DELETE FROM inventario WHERE user_id=$1 AND item_id=$2",
                user_id, row["item_id"]
            )
        await _descontar_lotes_vencibles(conn, user_id, row["item_id"], 1)
    cache.invalidate_inventory_cache(user_id)
    return True


async def remove_inventory_quantity(user_id: int, item_id: int, cantidad: int):
    """Retira una cantidad exacta de un inventario y persiste el cambio de inmediato."""
    if cantidad <= 0:
        return {"ok": False, "reason": "invalid_quantity"}

    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT cantidad FROM inventario
                WHERE user_id=$1 AND item_id=$2
                FOR UPDATE
                """,
                user_id,
                item_id,
            )
            disponible = row["cantidad"] if row else 0
            if disponible < cantidad:
                return {
                    "ok": False,
                    "reason": "insufficient_quantity",
                    "available": disponible,
                }

            restante = disponible - cantidad
            if restante:
                await conn.execute(
                    "UPDATE inventario SET cantidad=$1 WHERE user_id=$2 AND item_id=$3",
                    restante,
                    user_id,
                    item_id,
                )
            else:
                await conn.execute(
                    "DELETE FROM inventario WHERE user_id=$1 AND item_id=$2",
                    user_id,
                    item_id,
                )
            await _descontar_lotes_vencibles(conn, user_id, item_id, cantidad)

    cache.invalidate_inventory_cache(user_id)
    return {"ok": True, "remaining": restante}


async def consume_inventory_item(
    user_id: int,
    item_id: int,
    *,
    daily_limit: int = 0,
    guild_id: int | None = None,
    role_id: int | None = None,
    role_duration: int = 0,
    log_guild_id: int | None = None,
    general_log_channel_id: int | None = None,
    log_user_display_name: str = "",
    log_user_mention: str = "",
    staff_role_id: int | None = None,
):
    """
    Consume una unidad y registra límite, rol temporal y logs pendientes
    en una sola transacción.
    Debe invocarse únicamente después de verificar la entrega del rol en Discord.
    """
    from datetime import date

    today = date.today()
    expires_at = None
    cd_boost_data = None
    log_event_ids = []
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT cantidad FROM inventario
                WHERE user_id=$1 AND item_id=$2
                FOR UPDATE
                """,
                user_id,
                item_id,
            )
            if not row or row["cantidad"] <= 0:
                return {"ok": False, "reason": "not_owned"}

            if daily_limit > 0:
                await conn.execute(
                    """
                    INSERT INTO item_uso_diario (user_id, item_id, fecha, usos)
                    VALUES ($1, $2, $3, 0)
                    ON CONFLICT (user_id, item_id, fecha) DO NOTHING
                    """,
                    user_id,
                    item_id,
                    today,
                )

                usage = await conn.fetchrow(
                    """
                    SELECT usos FROM item_uso_diario
                    WHERE user_id=$1 AND item_id=$2 AND fecha=$3
                    FOR UPDATE
                    """,
                    user_id,
                    item_id,
                    today,
                )
                uses_today = usage["usos"] if usage else 0
                if uses_today >= daily_limit:
                    return {
                        "ok": False,
                        "reason": "daily_limit",
                        "uses": uses_today,
                    }

            item_config = await conn.fetchrow(
                "SELECT nombre, cd_boost, caduca_dias FROM items WHERE id=$1 FOR SHARE",
                item_id,
            )
            if not item_config:
                return {"ok": False, "reason": "item_not_found"}

            if item_config["caduca_dias"] > 0:
                ahora = time.time()
                lotes = await conn.fetchrow(
                    """
                    SELECT
                        COALESCE(SUM(cantidad) FILTER (WHERE expira_en <= $3), 0)
                            AS vencidas,
                        COALESCE(SUM(cantidad) FILTER (WHERE expira_en > $3), 0)
                            AS vigentes
                    FROM inventario_vencimientos
                    WHERE user_id=$1 AND item_id=$2
                    """,
                    user_id,
                    item_id,
                    ahora,
                )
                vencidas = int(lotes["vencidas"]) if lotes else 0
                vigentes = int(lotes["vigentes"]) if lotes else 0
                # Solo se bloquea cuando todas las unidades son de lotes
                # vencidos; las entregadas por staff no tienen lote y siguen
                # siendo utilizables.
                if vencidas and not vigentes and row["cantidad"] <= vencidas:
                    return {"ok": False, "reason": "expired"}

            remaining = row["cantidad"] - 1
            if remaining:
                await conn.execute(
                    """
                    UPDATE inventario SET cantidad=$1
                    WHERE user_id=$2 AND item_id=$3
                    """,
                    remaining,
                    user_id,
                    item_id,
                )
            else:
                await conn.execute(
                    "DELETE FROM inventario WHERE user_id=$1 AND item_id=$2",
                    user_id,
                    item_id,
                )
            if item_config["caduca_dias"] > 0:
                await _descontar_lotes_vencibles(conn, user_id, item_id, 1)

            if daily_limit > 0:
                await conn.execute(
                    """
                    UPDATE item_uso_diario SET usos=usos+1
                    WHERE user_id=$1 AND item_id=$2 AND fecha=$3
                    """,
                    user_id,
                    item_id,
                    today,
                )

            if guild_id is not None and role_id is not None:
                existing_rows = await conn.fetch(
                    """
                    SELECT id, expira_en FROM cargos_temporales
                    WHERE user_id=$1 AND guild_id=$2 AND rol_id=$3
                    FOR UPDATE
                    """,
                    user_id,
                    guild_id,
                    role_id,
                )
                await conn.execute(
                    """
                    DELETE FROM cargos_temporales
                    WHERE user_id=$1 AND guild_id=$2 AND rol_id=$3
                    """,
                    user_id,
                    guild_id,
                    role_id,
                )

                if role_duration > 0:
                    now = time.time()
                    previous_expiry = max(
                        (record["expira_en"] for record in existing_rows),
                        default=0,
                    )
                    expires_at = max(now, previous_expiry) + role_duration
                    await conn.execute(
                        """
                        INSERT INTO cargos_temporales
                            (user_id, guild_id, rol_id, expira_en)
                        VALUES ($1, $2, $3, $4)
                        """,
                        user_id,
                        guild_id,
                        role_id,
                        expires_at,
                    )

            if item_config["cd_boost"]:
                from core.config import CD_BOOST_DURATION_SECONDS
                from uuid import uuid4

                now = time.time()
                current_boost = await conn.fetchrow(
                    "SELECT expires_at FROM user_cd_boosts WHERE user_id=$1 FOR UPDATE",
                    user_id,
                )
                previous_expiry = float(current_boost["expires_at"]) if current_boost else 0
                was_active = previous_expiry > now
                boost_expires_at = max(now, previous_expiry) + CD_BOOST_DURATION_SECONDS
                await conn.execute(
                    """
                    INSERT INTO user_cd_boosts (
                        user_id, expires_at, source_item_id, source_item_name,
                        notification_id, notification_sent,
                        notification_attempts, notification_next_attempt_at,
                        notification_locked_until, notification_last_error
                    ) VALUES ($1, $2, $3, $4, $5, FALSE, 0, 0, 0, NULL)
                    ON CONFLICT (user_id) DO UPDATE SET
                        expires_at=EXCLUDED.expires_at,
                        source_item_id=EXCLUDED.source_item_id,
                        source_item_name=EXCLUDED.source_item_name,
                        notification_id=EXCLUDED.notification_id,
                        notification_sent=FALSE,
                        notification_attempts=0,
                        notification_next_attempt_at=0,
                        notification_locked_until=0,
                        notification_last_error=NULL
                    """,
                    user_id,
                    boost_expires_at,
                    item_id,
                    item_config["nombre"],
                    uuid4().hex,
                )
                cd_boost_data = {
                    "expires_at": boost_expires_at,
                    "source_item_id": item_id,
                    "source_item_name": item_config["nombre"],
                }
                if not was_active:
                    dados_expiry = await conn.fetchval(
                        """
                        UPDATE game_cooldowns
                        SET expira_en=$2 + GREATEST(0, expira_en-$2) * 0.5
                        WHERE user_id=$1 AND game='dados' AND expira_en > $2
                        RETURNING expira_en
                        """,
                        user_id,
                        now,
                    )
                    rob_expiry = await conn.fetchval(
                        """
                        UPDATE command_cooldowns
                        SET expira_en=$2 + GREATEST(0, expira_en-$2) * 0.5
                        WHERE scope_type='user' AND scope_id=$1
                          AND command='rob' AND expira_en > $2
                        RETURNING expira_en
                        """,
                        user_id,
                        now,
                    )
                    cd_boost_data["dados_cooldown"] = (
                        float(dados_expiry) if dados_expiry else 0
                    )
                    cd_boost_data["rob_cooldown"] = (
                        float(rob_expiry) if rob_expiry else 0
                    )

            if log_guild_id is not None and general_log_channel_id is not None:
                item_log = await conn.fetchrow(
                    """
                    SELECT nombre, icono, log_uso_channel_id
                    FROM items
                    WHERE id=$1
                    """,
                    item_id,
                )
                if not item_log:
                    raise RuntimeError(
                        f"No se encontró configuración del item {item_id} para registrar su uso"
                    )

                icono = item_log["icono"] or "🔹"
                nombre = item_log["nombre"]
                created_at = time.time()
                log_rows = []

                general_event_id = str(uuid.uuid4())
                log_event_ids.append(general_event_id)
                log_rows.append((
                    general_event_id,
                    user_id,
                    item_id,
                    log_guild_id,
                    general_log_channel_id,
                    f"✨ **{log_user_display_name}** usó {icono} **{nombre}**",
                    False,
                    created_at,
                ))

                special_channel_id = item_log["log_uso_channel_id"]
                if (
                    special_channel_id
                    and special_channel_id != general_log_channel_id
                    and staff_role_id is not None
                ):
                    special_event_id = str(uuid.uuid4())
                    log_event_ids.append(special_event_id)
                    log_rows.append((
                        special_event_id,
                        user_id,
                        item_id,
                        log_guild_id,
                        special_channel_id,
                        (
                            f"<@&{staff_role_id}> ✨ {log_user_mention} "
                            f"usó {icono} **{nombre}**"
                        ),
                        True,
                        created_at,
                    ))

                await conn.executemany(
                    """
                    INSERT INTO item_use_log_outbox (
                        id, user_id, item_id, guild_id, channel_id,
                        content, allow_mentions, created_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    """,
                    log_rows,
                )

    cache.invalidate_inventory_cache(user_id)
    if cd_boost_data:
        cache.set_cd_boost_cache(user_id, cd_boost_data)
        if cd_boost_data.get("dados_cooldown"):
            cache.set_game_cooldown_cache(
                user_id,
                "dados",
                cd_boost_data["dados_cooldown"],
            )
        if cd_boost_data.get("rob_cooldown"):
            cache.set_rob_cooldown(user_id, cd_boost_data["rob_cooldown"])
    if guild_id is not None and role_id is not None:
        if expires_at is not None:
            cache.upsert_cargo_cache(
                user_id,
                guild_id,
                role_id,
                expires_at,
            )
        else:
            cache.remove_cargo_cache(user_id, role_id, guild_id)
    return {
        "ok": True,
        "remaining": remaining,
        "expires_at": expires_at,
        "log_event_ids": log_event_ids,
        "cd_boost": cd_boost_data,
    }


async def claim_pending_item_use_logs(limit: int = 25, event_ids=None):
    """Reserva logs pendientes para evitar que dos procesos los envíen a la vez."""
    limit = max(1, min(int(limit), 100))
    now = time.time()
    async with pool.acquire() as conn:
        async with conn.transaction():
            if event_ids:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, item_id, guild_id, channel_id, content,
                           allow_mentions, attempts, created_at
                    FROM item_use_log_outbox
                    WHERE id = ANY($1::TEXT[])
                      AND next_attempt_at <= $2
                      AND locked_until <= $2
                    ORDER BY created_at ASC
                    LIMIT $3
                    FOR UPDATE SKIP LOCKED
                    """,
                    list(event_ids),
                    now,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, item_id, guild_id, channel_id, content,
                           allow_mentions, attempts, created_at
                    FROM item_use_log_outbox
                    WHERE next_attempt_at <= $1
                      AND locked_until <= $1
                    ORDER BY created_at ASC
                    LIMIT $2
                    FOR UPDATE SKIP LOCKED
                    """,
                    now,
                    limit,
                )

            claimed_ids = [row["id"] for row in rows]
            if claimed_ids:
                await conn.execute(
                    """
                    UPDATE item_use_log_outbox
                    SET locked_until=$1
                    WHERE id = ANY($2::TEXT[])
                    """,
                    now + 60,
                    claimed_ids,
                )
    return [dict(row) for row in rows]


async def claim_maintenance_job(
    job_name: str,
    interval_seconds: float,
    now: float | None = None,
):
    """Reclama una ejecución programada sin duplicarla entre procesos o reinicios."""
    now = time.time() if now is None else float(now)
    interval_seconds = max(60.0, float(interval_seconds))
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO maintenance_schedule (job_name, next_run_at)
                VALUES ($1, $2)
                ON CONFLICT (job_name) DO NOTHING
                """,
                job_name,
                now,
            )
            claimed = await conn.fetchrow(
                """
                UPDATE maintenance_schedule
                SET last_started_at=$2,
                    next_run_at=$2 + $3
                WHERE job_name=$1
                  AND next_run_at <= $2
                RETURNING next_run_at
                """,
                job_name,
                now,
                interval_seconds,
            )
            if claimed:
                return {
                    "claimed": True,
                    "next_run_at": float(claimed["next_run_at"]),
                }
            next_run_at = await conn.fetchval(
                "SELECT next_run_at FROM maintenance_schedule WHERE job_name=$1",
                job_name,
            )
    return {
        "claimed": False,
        "next_run_at": float(next_run_at or (now + interval_seconds)),
    }


async def complete_maintenance_job(
    job_name: str,
    completed_at: float | None = None,
    next_run_at: float | None = None,
):
    completed_at = time.time() if completed_at is None else float(completed_at)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE maintenance_schedule
            SET last_completed_at=$2,
                next_run_at=COALESCE($3, next_run_at)
            WHERE job_name=$1
            """,
            job_name,
            completed_at,
            float(next_run_at) if next_run_at is not None else None,
        )


async def mark_item_use_log_sent(event_id: str):
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM item_use_log_outbox WHERE id=$1",
            event_id,
        )


async def mark_item_use_log_failed(
    event_id: str,
    error: str,
    retry_after: float,
):
    now = time.time()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE item_use_log_outbox
            SET attempts=attempts+1,
                next_attempt_at=$1,
                locked_until=0,
                last_error=$2
            WHERE id=$3
            """,
            now + max(1, retry_after),
            error[:1000],
            event_id,
        )


async def delete_expired_failed_item_use_logs(
    cutoff: float | None = None,
) -> int:
    """Elimina únicamente entregas fallidas del outbox que excedieron la retención."""
    if cutoff is None:
        cutoff = time.time() - FAILED_ITEM_LOG_RETENTION_SECONDS
    async with pool.acquire() as conn:
        status = await conn.execute(
            """
            DELETE FROM item_use_log_outbox
            WHERE attempts > 0
              AND created_at < $1
            """,
            float(cutoff),
        )
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


async def get_usos_diarios(user_id: int, item_id: int) -> int:
    from datetime import date
    today = date.today()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT usos FROM item_uso_diario WHERE user_id=$1 AND item_id=$2 AND fecha=$3",
            user_id, item_id, today
        )
    return row["usos"] if row else 0


async def registrar_uso_diario(user_id: int, item_id: int) -> int:
    from datetime import date
    today = date.today()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO item_uso_diario (user_id, item_id, fecha, usos)
            VALUES ($1, $2, $3, 1)
            ON CONFLICT (user_id, item_id, fecha)
            DO UPDATE SET usos = item_uso_diario.usos + 1
        """, user_id, item_id, today)
        row = await conn.fetchrow(
            "SELECT usos FROM item_uso_diario WHERE user_id=$1 AND item_id=$2 AND fecha=$3",
            user_id, item_id, today
        )
    return row["usos"] if row else 1


async def get_all_users_net_worth(minimum=0):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, balance, bank FROM users WHERE (balance + bank) >= $1",
            minimum
        )
    return [dict(r) for r in rows]


async def get_all_inventarios():
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT inv.user_id, i.nombre, inv.cantidad
            FROM inventario inv
            JOIN items i ON inv.item_id = i.id
            ORDER BY inv.user_id, i.nombre
        """)
    return [dict(r) for r in rows]


async def get_stock_inventory_summary():
    """Devuelve el stock de tienda y el total existente en inventarios por item."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                i.id,
                i.nombre,
                i.stock,
                COALESCE(SUM(inv.cantidad), 0)::BIGINT AS stock_inventario
            FROM items i
            LEFT JOIN inventario inv ON inv.item_id = i.id
            GROUP BY i.id, i.nombre, i.stock
            ORDER BY LOWER(i.nombre), i.id
            """
        )
    return [dict(row) for row in rows]


# ── CARGOS TEMPORALES ──────────────────────────────────

async def load_cargos_to_cache():
    import time
    now = time.time()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, guild_id, rol_id, MAX(expira_en) AS expira_en
            FROM cargos_temporales
            WHERE expira_en > $1
            GROUP BY user_id, guild_id, rol_id
            """,
            now
        )
    data = {}
    for r in rows:
        uid = r["user_id"]
        if uid not in data:
            data[uid] = []
        data[uid].append({
            "rol_id":    r["rol_id"],
            "guild_id":  r["guild_id"],
            "expira_en": r["expira_en"],
        })
    cache.set_cargos_cache(data)


async def claim_expired_cargos(limit: int = 50):
    """
    Reserva cargos vencidos directamente desde Aiven.
    La reserva expira sola para que otro proceso pueda recuperarla tras una caída.
    """
    limit = max(1, min(int(limit), 200))
    now = time.time()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT id, user_id, guild_id, rol_id, expira_en,
                       attempts, last_error
                FROM cargos_temporales
                WHERE expira_en <= $1
                  AND next_attempt_at <= $1
                  AND locked_until <= $1
                ORDER BY expira_en ASC
                LIMIT $2
                FOR UPDATE SKIP LOCKED
                """,
                now,
                limit,
            )
            cargo_ids = [row["id"] for row in rows]
            if cargo_ids:
                await conn.execute(
                    """
                    UPDATE cargos_temporales
                    SET locked_until=$1
                    WHERE id = ANY($2::INTEGER[])
                    """,
                    now + 90,
                    cargo_ids,
                )
    return [dict(row) for row in rows]


async def get_cargo_temporal_by_id(cargo_id: int):
    """Revalida una reserva antes de alterar Discord."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, user_id, guild_id, rol_id, expira_en,
                   attempts, next_attempt_at, locked_until, last_error
            FROM cargos_temporales
            WHERE id=$1
            """,
            cargo_id,
        )
    return dict(row) if row else None


async def mark_cargo_removal_failed(
    cargo_id: int,
    error: str,
    retry_after: float,
):
    """Libera la reserva y conserva el fallo para reintentarlo tras reinicios."""
    now = time.time()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE cargos_temporales
            SET attempts=attempts+1,
                next_attempt_at=$1,
                locked_until=0,
                last_error=$2
            WHERE id=$3
            """,
            now + max(1, retry_after),
            error[:1000],
            cargo_id,
        )


async def release_cargo_claim(cargo_id: int):
    """Libera una reserva que dejó de estar vencida antes de procesarse."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE cargos_temporales
            SET locked_until=0
            WHERE id=$1
            """,
            cargo_id,
        )


async def delete_cargo_temporal_by_id(cargo_id: int):
    """Elimina exactamente la expiración procesada y sincroniza la caché."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            DELETE FROM cargos_temporales
            WHERE id=$1
            RETURNING user_id, guild_id, rol_id
            """,
            cargo_id,
        )
    if row:
        cache.remove_cargo_cache(
            row["user_id"],
            row["rol_id"],
            row["guild_id"],
        )
        return True
    return False


async def add_cargo_temporal(user_id, guild_id, rol_id, expira_en):
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT id, expira_en FROM cargos_temporales
                WHERE user_id=$1 AND guild_id=$2 AND rol_id=$3
                FOR UPDATE
                """,
                user_id,
                guild_id,
                rol_id,
            )
            expira_en = max(
                expira_en,
                max((row["expira_en"] for row in rows), default=0),
            )
            await conn.execute(
                """
                DELETE FROM cargos_temporales
                WHERE user_id=$1 AND guild_id=$2 AND rol_id=$3
                """,
                user_id,
                guild_id,
                rol_id,
            )
            await conn.execute(
                """
                INSERT INTO cargos_temporales
                    (user_id, guild_id, rol_id, expira_en)
                VALUES ($1, $2, $3, $4)
                """,
                user_id,
                guild_id,
                rol_id,
                expira_en,
            )
    cache.upsert_cargo_cache(user_id, guild_id, rol_id, expira_en)
    return expira_en

async def delete_cargo_temporal(user_id, rol_id, guild_id=None):
    async with pool.acquire() as conn:
        if guild_id is None:
            await conn.execute(
                "DELETE FROM cargos_temporales WHERE user_id=$1 AND rol_id=$2",
                user_id,
                rol_id,
            )
        else:
            await conn.execute(
                """
                DELETE FROM cargos_temporales
                WHERE user_id=$1 AND rol_id=$2 AND guild_id=$3
                """,
                user_id,
                rol_id,
                guild_id,
            )
    cache.remove_cargo_cache(user_id, rol_id, guild_id)


async def load_item_role_restrictions_to_cache():
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT rol_id FROM item_role_restrictions")
    cache.set_restricted_item_role_ids(row["rol_id"] for row in rows)


async def set_item_role_restrictions_db(role_ids):
    role_ids = list(set(role_ids))
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM item_role_restrictions")
            await conn.executemany(
                "INSERT INTO item_role_restrictions (rol_id) VALUES ($1)",
                [(role_id,) for role_id in role_ids],
            )
    cache.set_restricted_item_role_ids(role_ids)


async def remove_item_role_restriction_db(role_id):
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM item_role_restrictions WHERE rol_id=$1", role_id)
    cache.remove_restricted_item_role_id(role_id)


# ── COLLECT ────────────────────────────────────────────

async def load_collect_config_to_cache():
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT rol_id, cantidad, cooldown_horas FROM collect_config")
    data = {r["rol_id"]: {"cantidad": r["cantidad"], "cooldown_horas": r["cooldown_horas"]} for r in rows}
    cache.set_collect_config(data)

async def upsert_collect_config_db(rol_id, cantidad, cooldown_horas):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO collect_config (rol_id, cantidad, cooldown_horas)
            VALUES ($1, $2, $3)
            ON CONFLICT (rol_id) DO UPDATE
            SET cantidad=$2, cooldown_horas=$3
        """, rol_id, cantidad, cooldown_horas)
    cache.upsert_collect_config(rol_id, cantidad, cooldown_horas)

async def delete_collect_config_db(rol_id):
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM collect_config WHERE rol_id=$1", rol_id)
    cache.delete_collect_config(rol_id)


async def delete_orphan_collect_configs_db(role_ids):
    """Elimina configuraciones collect huérfanas y sus cooldowns asociados."""
    if not role_ids:
        return 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            deleted = await conn.fetch(
                "DELETE FROM collect_config WHERE rol_id = ANY($1::BIGINT[]) RETURNING rol_id",
                role_ids,
            )
            if deleted:
                await conn.execute(
                    "DELETE FROM collect_cooldowns WHERE rol_id = ANY($1::BIGINT[])",
                    role_ids,
                )

    for role_id in role_ids:
        cache.delete_collect_config(role_id)
    return len(deleted)


async def load_collect_cooldowns_for_user(user_id):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT rol_id, ultima_vez FROM collect_cooldowns WHERE user_id=$1", user_id
        )
    data = {r["rol_id"]: r["ultima_vez"] for r in rows}
    cache.set_collect_cooldowns(user_id, data)
    return data

async def save_collect_cooldowns(user_id, cobros: dict):
    rows = [(user_id, rol_id, ultima_vez) for rol_id, ultima_vez in cobros.items()]
    async with pool.acquire() as conn:
        await conn.executemany("""
            INSERT INTO collect_cooldowns (user_id, rol_id, ultima_vez)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id, rol_id) DO UPDATE SET ultima_vez=$3
        """, rows)


# ── GAME CONFIG ────────────────────────────────────────

async def create_game_config_table():
    from core.config import (
        game_config, ruleta_config, rob_config, dados_config,
        memo_config, blackjack_config,
    )
    async with pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS game_config (
            id SERIAL PRIMARY KEY,
            work_min INTEGER,
            work_max INTEGER,
            work_cooldown INTEGER,
            crime_min INTEGER,
            crime_max INTEGER,
            crime_cooldown INTEGER,
            crime_ganar_prob DOUBLE PRECISION DEFAULT 1.0,
            crime_perder_prob DOUBLE PRECISION DEFAULT 0.0
        )
        """)
        exists = await conn.fetchrow("SELECT * FROM game_config LIMIT 1")
        if not exists:
            await conn.execute("""
            INSERT INTO game_config (
                work_min, work_max, work_cooldown,
                crime_min, crime_max, crime_cooldown,
                crime_ganar_prob, crime_perder_prob
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            game_config["work"]["min"],
            game_config["work"]["max"],
            game_config["work"]["cooldown"],
            game_config["crime"]["min"],
            game_config["crime"]["max"],
            game_config["crime"]["cooldown"],
            game_config["crime"]["ganar_prob"],
            game_config["crime"]["perder_prob"],
        )

        # Limpieza idempotente del juego retirado. El historial genérico de
        # apuestas se conserva para auditoría y recuperación de saldos.
        await conn.execute("DROP INDEX IF EXISTS wagers_unique_rr_request_idx")
        await conn.execute("DROP INDEX IF EXISTS wagers_one_pending_rr_idx")
        await conn.execute("DELETE FROM game_cooldowns WHERE game='rr'")
        await conn.execute("DROP TABLE IF EXISTS rr_config")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS ruleta_config (
            id SERIAL PRIMARY KEY,
            max_apuesta INTEGER,
            cooldown INTEGER,
            activa BOOLEAN DEFAULT TRUE
        )
        """)
        ruleta_exists = await conn.fetchrow("SELECT * FROM ruleta_config LIMIT 1")
        if not ruleta_exists:
            await conn.execute("""
            INSERT INTO ruleta_config (
                max_apuesta, cooldown, activa
            ) VALUES ($1, $2, $3)
            """,
            ruleta_config["max_apuesta"],
            ruleta_config["cooldown"],
            ruleta_config["activa"],
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS rob_config_db (
            id SERIAL PRIMARY KEY,
            activa BOOLEAN DEFAULT TRUE,
            cooldown INTEGER,
            exito_prob DOUBLE PRECISION DEFAULT 0.5,
            fallo_prob DOUBLE PRECISION DEFAULT 0.5
        )
        """)
        rob_exists = await conn.fetchrow("SELECT * FROM rob_config_db LIMIT 1")
        if not rob_exists:
            await conn.execute("""
            INSERT INTO rob_config_db (activa, cooldown, exito_prob, fallo_prob)
            VALUES ($1, $2, $3, $4)
            """,
            rob_config["activa"],
            rob_config["cooldown"],
            rob_config["exito_prob"],
            rob_config["fallo_prob"],
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS dados_config (
            id SERIAL PRIMARY KEY,
            max_apuesta INTEGER DEFAULT 100,
            cooldown INTEGER DEFAULT 60,
            exito_prob DOUBLE PRECISION DEFAULT 0.5,
            fallo_prob DOUBLE PRECISION DEFAULT 0.5,
            activa BOOLEAN DEFAULT TRUE
        )
        """)
        dados_exists = await conn.fetchrow("SELECT * FROM dados_config LIMIT 1")
        if not dados_exists:
            await conn.execute("""
            INSERT INTO dados_config (
                max_apuesta, cooldown, exito_prob, fallo_prob, activa
            ) VALUES ($1, $2, $3, $4, $5)
            """,
            dados_config["max_apuesta"],
            dados_config["cooldown"],
            dados_config["exito_prob"],
            dados_config["fallo_prob"],
            dados_config["activa"],
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS memo_config_db (
            id SERIAL PRIMARY KEY,
            max_apuesta INTEGER NOT NULL,
            cooldown INTEGER NOT NULL,
            activa BOOLEAN DEFAULT TRUE
        )
        """)
        memo_exists = await conn.fetchrow("SELECT * FROM memo_config_db LIMIT 1")
        if not memo_exists:
            await conn.execute("""
            INSERT INTO memo_config_db (max_apuesta, cooldown, activa)
            VALUES ($1, $2, $3)
            """,
            memo_config["max_apuesta"],
            memo_config["cooldown"],
            memo_config["activa"],
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS blackjack_config_db (
            id SMALLINT PRIMARY KEY CHECK (id = 1),
            max_apuesta INTEGER NOT NULL DEFAULT 100,
            cooldown INTEGER NOT NULL,
            activa BOOLEAN NOT NULL DEFAULT TRUE
        )
        """)
        await conn.execute(
            """
            ALTER TABLE blackjack_config_db
            ADD COLUMN IF NOT EXISTS max_apuesta INTEGER NOT NULL DEFAULT 100
            """
        )
        await conn.execute(
            """
            ALTER TABLE blackjack_config_db
            DROP COLUMN IF EXISTS ganancia_pct,
            DROP COLUMN IF EXISTS perdida_pct
            """
        )
        await conn.execute(
            """
            INSERT INTO blackjack_config_db (
                id, max_apuesta, cooldown, activa
            ) VALUES (1, $1, $2, $3)
            ON CONFLICT (id) DO NOTHING
            """,
            blackjack_config["max_apuesta"],
            blackjack_config["cooldown"],
            blackjack_config["activa"],
        )

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS golpear_config (
            id SERIAL PRIMARY KEY,
            canal_id BIGINT,
            min_time INTEGER DEFAULT 300,
            max_time INTEGER DEFAULT 600,
            min_ganancia INTEGER DEFAULT 150,
            max_ganancia INTEGER DEFAULT 800,
            activo BOOLEAN DEFAULT FALSE,
            next_spawn_at DOUBLE PRECISION DEFAULT 0
        )
        """)
        await conn.execute(
            """
            ALTER TABLE golpear_config
            ADD COLUMN IF NOT EXISTS next_spawn_at DOUBLE PRECISION DEFAULT 0
            """
        )
        golpear_exists = await conn.fetchrow("SELECT * FROM golpear_config LIMIT 1")
        if not golpear_exists:
            await conn.execute("""
            INSERT INTO golpear_config (
                canal_id, min_time, max_time, min_ganancia, max_ganancia, activo
            ) VALUES ($1, $2, $3, $4, $5, $6)
            """,
            GOLPEAR_CHANNEL_ID, GOLPEAR_MIN_TIME, GOLPEAR_MAX_TIME,
            150, 800, False,
        )
        await conn.execute(
            """
            UPDATE golpear_config
            SET canal_id=$1, min_time=$2, max_time=$3
            WHERE id=(SELECT id FROM golpear_config ORDER BY id LIMIT 1)
            """,
            GOLPEAR_CHANNEL_ID,
            GOLPEAR_MIN_TIME,
            GOLPEAR_MAX_TIME,
        )

        # /ayuda_nave usa contenido interno desde 2026-08. Esta limpieza es
        # idempotente y elimina el texto configurable heredado de /nave_edit.
        await conn.execute("DROP TABLE IF EXISTS nave_config")

async def load_golpear_config_to_cache():
    """Devuelve un dict con los valores de la DB. NO importa modules.golpear."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM golpear_config ORDER BY id LIMIT 1")
    if row:
        return {
            "canal_id":     GOLPEAR_CHANNEL_ID,
            "min_time":     GOLPEAR_MIN_TIME,
            "max_time":     GOLPEAR_MAX_TIME,
            "min_ganancia": row["min_ganancia"],
            "max_ganancia": row["max_ganancia"],
            "activo":       row["activo"],
            "next_spawn_at": float(row["next_spawn_at"] or 0),
        }
    return None

async def save_golpear_config(
    canal_id, min_time, max_time, min_ganancia, max_ganancia, activo,
    next_spawn_at=0,
):
    """Guarda estado y ganancias; canal e intervalo permanecen fijos."""
    async with pool.acquire() as conn:
        await conn.execute("""
        UPDATE golpear_config SET
            canal_id=$1, min_time=$2, max_time=$3,
            min_ganancia=$4, max_ganancia=$5, activo=$6,
            next_spawn_at=$7
        WHERE id=(SELECT id FROM golpear_config ORDER BY id LIMIT 1)
        """,
        GOLPEAR_CHANNEL_ID, GOLPEAR_MIN_TIME, GOLPEAR_MAX_TIME,
        min_ganancia, max_ganancia, activo,
        next_spawn_at,
        )


async def save_golpear_next_spawn(next_spawn_at: float):
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE golpear_config SET next_spawn_at=$1
            WHERE id=(SELECT id FROM golpear_config ORDER BY id LIMIT 1)
            """,
            next_spawn_at,
        )


async def claim_golpear_spawn(due_at: float, next_spawn_at: float) -> bool:
    """Reserva una aparición vencida y evita duplicados entre dos instancias."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE golpear_config
            SET next_spawn_at=$1
            WHERE id=(SELECT id FROM golpear_config ORDER BY id LIMIT 1)
              AND activo=TRUE
              AND next_spawn_at <= $2
            RETURNING id
            """,
            next_spawn_at,
            due_at,
        )
    return row is not None

async def load_game_config():
    from core.config import (
        game_config, ruleta_config, rob_config, dados_config,
        blackjack_config,
    )
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM game_config LIMIT 1")
        if not row:
            return
        game_config["work"]["min"]          = row["work_min"]
        game_config["work"]["max"]          = row["work_max"]
        game_config["work"]["cooldown"]     = row["work_cooldown"]
        game_config["crime"]["min"]         = row["crime_min"]
        game_config["crime"]["max"]         = row["crime_max"]
        game_config["crime"]["cooldown"]    = row["crime_cooldown"]
        game_config["crime"]["ganar_prob"]  = row["crime_ganar_prob"]
        game_config["crime"]["perder_prob"] = row["crime_perder_prob"]

        ruleta_row = await conn.fetchrow("SELECT * FROM ruleta_config LIMIT 1")
        if ruleta_row:
            ruleta_config["max_apuesta"] = max(JUGAR_MIN_BET, ruleta_row["max_apuesta"] or 0)
            ruleta_config["cooldown"]    = ruleta_row["cooldown"]
            ruleta_config["activa"]      = ruleta_row["activa"]

        rob_row = await conn.fetchrow("SELECT * FROM rob_config_db LIMIT 1")
        if rob_row:
            rob_config["activa"]      = rob_row["activa"]
            rob_config["cooldown"]    = rob_row["cooldown"]
            rob_config["exito_prob"]  = rob_row["exito_prob"]
            rob_config["fallo_prob"]  = rob_row["fallo_prob"]

        dados_row = await conn.fetchrow("SELECT * FROM dados_config LIMIT 1")
        if dados_row:
            dados_config["max_apuesta"] = max(JUGAR_MIN_BET, dados_row["max_apuesta"] or 0)
            dados_config["cooldown"]    = dados_row["cooldown"]
            dados_config["exito_prob"]  = dados_row["exito_prob"]
            dados_config["fallo_prob"]  = dados_row["fallo_prob"]
            dados_config["activa"]      = dados_row["activa"]

        blackjack_row = await conn.fetchrow(
            "SELECT * FROM blackjack_config_db WHERE id=1"
        )
        if blackjack_row:
            blackjack_config["max_apuesta"] = max(JUGAR_MIN_BET, blackjack_row["max_apuesta"] or 0)
            blackjack_config["cooldown"] = blackjack_row["cooldown"]
            blackjack_config["activa"] = blackjack_row["activa"]

async def save_game_config():
    from core.config import game_config
    async with pool.acquire() as conn:
        await conn.execute("""
        UPDATE game_config SET
            work_min=$1, work_max=$2, work_cooldown=$3,
            crime_min=$4, crime_max=$5, crime_cooldown=$6,
            crime_ganar_prob=$7, crime_perder_prob=$8
        """,
        game_config["work"]["min"],
        game_config["work"]["max"],
        game_config["work"]["cooldown"],
        game_config["crime"]["min"],
        game_config["crime"]["max"],
        game_config["crime"]["cooldown"],
        game_config["crime"]["ganar_prob"],
        game_config["crime"]["perder_prob"],
        )

async def save_ruleta_config():
    from core.config import ruleta_config
    async with pool.acquire() as conn:
        await conn.execute("""
        UPDATE ruleta_config SET
            max_apuesta=$1, cooldown=$2, activa=$3
        """,
        ruleta_config["max_apuesta"],
        ruleta_config["cooldown"],
        ruleta_config["activa"],
        )

async def save_rob_config():
    from core.config import rob_config
    async with pool.acquire() as conn:
        await conn.execute("""
        UPDATE rob_config_db SET activa=$1, cooldown=$2, exito_prob=$3, fallo_prob=$4
        """,
        rob_config["activa"],
        rob_config["cooldown"],
        rob_config["exito_prob"],
        rob_config["fallo_prob"],
        )

async def save_dados_config():
    from core.config import dados_config
    async with pool.acquire() as conn:
        await conn.execute("""
        UPDATE dados_config SET
            max_apuesta=$1, cooldown=$2, exito_prob=$3,
            fallo_prob=$4, activa=$5
        """,
        dados_config["max_apuesta"],
        dados_config["cooldown"],
        dados_config["exito_prob"],
        dados_config["fallo_prob"],
        dados_config["activa"],
        )

async def load_dados_config():
    from core.config import dados_config
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM dados_config LIMIT 1")
        if not row:
            return
        dados_config["max_apuesta"] = max(JUGAR_MIN_BET, row["max_apuesta"] or 0)
        dados_config["cooldown"]    = row["cooldown"]
        dados_config["exito_prob"]  = row["exito_prob"]
        dados_config["fallo_prob"]  = row["fallo_prob"]
        dados_config["activa"]      = row["activa"]


async def save_memo_config():
    from core.config import memo_config
    async with pool.acquire() as conn:
        await conn.execute("""
        UPDATE memo_config_db SET max_apuesta=$1, cooldown=$2, activa=$3
        """,
        memo_config["max_apuesta"],
        memo_config["cooldown"],
        memo_config["activa"],
        )


async def save_blackjack_config():
    from core.config import blackjack_config
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO blackjack_config_db (
                id, max_apuesta, cooldown, activa
            ) VALUES (1, $1, $2, $3)
            ON CONFLICT (id) DO UPDATE SET
                max_apuesta=EXCLUDED.max_apuesta,
                cooldown=EXCLUDED.cooldown,
                activa=EXCLUDED.activa
            """,
            blackjack_config["max_apuesta"],
            blackjack_config["cooldown"],
            blackjack_config["activa"],
        )


async def load_memo_config():
    from core.config import memo_config
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM memo_config_db LIMIT 1")
        if not row:
            return
        memo_config["max_apuesta"] = max(JUGAR_MIN_BET, row["max_apuesta"] or 0)
        memo_config["cooldown"] = row["cooldown"]
        memo_config["activa"] = row["activa"]

async def get_game_cooldown(user_id, game):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT expira_en FROM game_cooldowns WHERE user_id=$1 AND game=$2",
            user_id, game
        )
    return row["expira_en"] if row else 0

async def set_game_cooldown(user_id, game, expira_en):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO game_cooldowns (user_id, game, expira_en)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id, game) DO UPDATE SET expira_en=$3
        """, user_id, game, expira_en)

async def clear_game_cooldowns(game):
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM game_cooldowns WHERE game=$1", game
        )


async def clear_user_game_cooldown(user_id: int, game: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM game_cooldowns WHERE user_id=$1 AND game=$2", user_id, game)
    cache.set_game_cooldown_cache(user_id, game, 0)


# ── VETERANO CONFIG ────────────────────────────────────

async def load_veterano_config_to_cache():
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT rol_id, monto_penalizar, msj_atacante FROM veterano_config"
        )
    data = {
        r["rol_id"]: {"monto": r["monto_penalizar"], "msj": r["msj_atacante"]}
        for r in rows
    }
    cache.set_veterano_config(data)

async def upsert_veterano_config_db(rol_id: int, monto: int, msj: str):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO veterano_config (rol_id, monto_penalizar, msj_atacante)
            VALUES ($1, $2, $3)
            ON CONFLICT (rol_id) DO UPDATE
            SET monto_penalizar=$2, msj_atacante=$3
        """, rol_id, monto, msj)
    cache.upsert_veterano_config(rol_id, monto, msj)

async def delete_veterano_config_db(rol_id: int):
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM veterano_config WHERE rol_id=$1", rol_id
        )
    cache.delete_veterano_config(rol_id)


# ── SABOTEADOR CONFIG ──────────────────────────────────

async def load_saboteador_config_to_cache():
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT rol_id FROM saboteador_config")
    cache.set_saboteador_role_ids(row["rol_id"] for row in rows)


async def add_saboteador_role_db(rol_id: int):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO saboteador_config (rol_id)
            VALUES ($1)
            ON CONFLICT (rol_id) DO NOTHING
        """, rol_id)
    cache.add_saboteador_role(rol_id)


async def delete_saboteador_role_db(rol_id: int):
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM saboteador_config WHERE rol_id=$1", rol_id)
    cache.delete_saboteador_role(rol_id)
