import random
from datetime import datetime

GRINCH_ROLE_ID = 1578845227987370034
GRINCH_GIFT_COOLDOWN_SECONDS = 3600


def roll_grinch_gifts() -> int:
    return random.randint(5, 30)


GIFT_GAMES = {"ruleta", "dados", "bj", "memo"}
def christmas_drop_active(now: datetime | None = None) -> bool:
    """El drop navideño permanece activo las 24 horas."""
    return True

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
