from datetime import timedelta, timezone

BRT = timezone(timedelta(hours=-3), "BRT")

COIN = "<:PurpleCoin:1501855737842892941>"
CD_BOOST_DURATION_SECONDS = 180 * 60
CD_BOOST_MULTIPLIER = 0.5
ROB_VICTIM_PROTECTION_SECONDS = 10 * 60

# ── ROLES ──────────────────────────────────────────────
STAFF_ROLE = "Equipo de Eventos"
COORDINADOR_ROLE = "Coordinador-ES"
STAFF_ROLE_ID = 1241815781453594678       # Equipo de Eventos
COORDINADOR_ROLE_ID = 1464644504903614629  # Coordinador-ES
JUGAR_MIN_BET = 1_000
VIEJA_WAGER_LIMIT = 1_073_741_823
VIEJA_UNAVAILABLE = "3 en Raya no esta disponible por el momento..."
vieja_config = {"active": True, "cooldown_seconds": 0, "max_bet": VIEJA_WAGER_LIMIT}
PLAYER_COMMAND_ROLE_ID = 1527103455313793136

# ── CANALES E IDs ──────────────────────────────────────
AYUDA_CHANNEL_ID = 1488006594976415786
LEGACY_LOG_CHANNEL_ID = 1503681101422526494
LOG_CHANNEL_ID = 1541640725106528376
STAFF_ITEM_LOG_CHANNEL_ID = 1523367841405993120
LOG_RETENTION_CHANNEL_IDS = (LOG_CHANNEL_ID, STAFF_ITEM_LOG_CHANNEL_ID)
LOG_MESSAGE_RETENTION_SECONDS = 24 * 60 * 60
FAILED_ITEM_LOG_RETENTION_SECONDS = 30 * 24 * 60 * 60
LOG_CLEANUP_INTERVAL_SECONDS = 60 * 60
LOG_DELETE_DELAY_SECONDS = 5
LOG_DELETE_BATCH_SIZE = 30
LOG_CLEANUP_BACKLOG_DELAY_SECONDS = 5 * 60
TARJETA_CREDITO_ROL_ID = 1505205139416551527
PUNISHMENT_ROLE_ID = 1505596882171334727  # Expulsado
INVENTORY_ITEM_MAX_QUANTITY = 3
GOLPEAR_CHANNEL_ID = 1503028597005222091
GOLPEAR_MIN_TIME = 5 * 60
GOLPEAR_MAX_TIME = 10 * 60

# ── CONFIGS DE JUEGOS ──────────────────────────────────
empleos_config = {
    "activa": True
}

ruleta_config = {
    "max_apuesta": JUGAR_MIN_BET,
    "cooldown": 120,
    "activa": True
}

rob_config = {
    "activa": True,
    "cooldown": 3600,  # segundos, default 1 hora
    "exito_prob": 0.5,
    "fallo_prob": 0.5
}

dados_config = {
    "max_apuesta": JUGAR_MIN_BET,
    "cooldown": 60,
    "exito_prob": 0.5,
    "fallo_prob": 0.5,
    "activa": True
}

memo_config = {
    "max_apuesta": JUGAR_MIN_BET,
    "cooldown": 300,
    "activa": True,
}

blackjack_config = {
    "max_apuesta": JUGAR_MIN_BET,
    "cooldown": 300,
    "activa": True,
}

game_config = {
    "work": {
        "min": 100,
        "max": 150,
        "cooldown": 14400  # 4 horas en segundos
    },
    "crime": {
        "min": 10,
        "max": 50,
        "cooldown": 60,  # 1min Base
        "ganar_prob": 1.0,
        "perder_prob": 0.0
    }
}
