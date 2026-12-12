import random
from datetime import datetime

from core.config import BRT

GIFT_FEES = {100: 10_000, 300: 15_000, 500: 30_000}
GIFT_DAILY_RECIPIENT_LIMIT = 3
GRINCH_ROLE_ID = 1578845227987370034
GRINCH_GIFT_COOLDOWN_SECONDS = 3600


def roll_grinch_gifts() -> int:
    return random.randint(5, 30)


GIFT_GAMES = {"ruleta", "dados", "bj", "memo"}
CHRISTMAS_DROP_CHANNEL_ID = 1503028597005222091
CHRISTMAS_DROP_ROLE_ID = 1527103455313793136
_DROP_ON = "## El Drop de Regalos ha sido Activado **🎁**"
_DROP_OFF = "## El Drop de Regalos ha sido Pausado **<:1Botao:1443983971485483171>**"
# (hora, minuto, drop activo, aviso público). El último cierre es silencioso.
CHRISTMAS_DROP_TRANSITIONS = (
    (12, 0, True, _DROP_ON),
    (15, 0, False, _DROP_OFF),
    (17, 0, True, _DROP_ON),
    (20, 0, False, _DROP_OFF),
    (21, 30, True, "## Ultimos 30mins de Regalos Activados **🎁**\n***La Nave cerrará pronto...***"),
    (21, 58, False, None),
)


def christmas_drop_active(now: datetime | None = None) -> bool:
    local = datetime.now(BRT) if now is None else now.astimezone(BRT)
    minute = (local.hour, local.minute)
    for hour, start_minute, enabled, _ in reversed(CHRISTMAS_DROP_TRANSITIONS):
        if minute >= (hour, start_minute):
            return enabled
    return False

_WIN_MESSAGES = {
    "ruleta": "🎰 ¡La ruleta giró a tu favor! Encontraste **{amount} 🎁** bajo el árbol.",
    "dados": "🎲 ¡Tirada navideña! Los dados te dejaron **{amount} 🎁**.",
    "bj": "🃏 ¡Le ganaste al dealer! Te llevas **{amount} 🎁** de la mesa.",
    "memo": "🧠 ¡Memoria impecable! Encontraste **{amount} 🎁** escondidos.",
    "tres_en_raya": "❌ ¡Tres en línea! Ganaste **{amount} 🎁** navideños.",
    "crime": "🎄 ¡Tu golpe salió bien! Encontraste **{amount} 🎁**.",
    "work": "🛠️ Por tu esfuerzo, recibiste **{amount} 🎁** navideños.",
}


def gift_reward(game: str, outcome: str) -> int:
    if game == "work":
        return 3
    if game not in GIFT_GAMES | {"crime", "tres_en_raya"}:
        return 0
    if outcome == "win":
        return random.randint(3, 5)
    return 1 if outcome == "loss" else 0


def gift_notice(game: str, amount: int) -> str:
    if not amount:
        return ""
    if amount == 1:
        return "\n🎄 Esta vez no ganaste, pero te llevas **1 🎁** de consolación."
    return "\n" + _WIN_MESSAGES[game].format(amount=amount)
