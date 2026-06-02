"""
GameFlip Monitor v3 — Monitor interativo com configuração via botões Telegram
Monitora OLX em tempo real e envia alertas no Telegram.

INSTALAÇÃO:
    pip install curl_cffi beautifulsoup4 schedule lxml requests

NOVIDADES v3:
  ✅ Menu interativo no Telegram com botões inline ao iniciar
  ✅ Seleção por categoria: Consoles / Controles / Jogos PS / Jogos Xbox / Tudo
  ✅ Submenu com checkboxes — marque só o que quer monitorar
  ✅ Seleção salva em config.json (persiste entre reinicializações)
  ✅ Botão /config reabre o menu a qualquer momento
  ✅ Loop de polling em thread separada do agendador
"""

from __future__ import annotations

import json
import hashlib
import logging
import random
import re
import threading
import schedule
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from curl_cffi import requests as cffi_requests
import requests as std_requests  # para Telegram — não precisa de fingerprint TLS

# ─────────────────────────────────────────────
#  ⚙️  CONFIGURAÇÕES — EDITE AQUI
# ─────────────────────────────────────────────

TELEGRAM_TOKEN   = "8062497040:AAFhaLkyz9j-6BhwLlLkP2JTUCCJ-XW8ktc"
TELEGRAM_CHAT_ID = "-1003454186457"

INTERVALO_MINUTOS  = 10
DELAY_ENTRE_BUSCAS = 8

BASE_URL_OLX = "https://www.olx.com.br/games/estado-sp/vale-do-paraiba-e-litoral-norte"

ALERTAS_ESPECIAIS = {
    "xbox 360":        400,
    "xbox one":        500,
    "ps3":             400,
    "ps2":             300,
    "ps4":             800,
    "ps4 pro":        1000,
    "ps5":            2500,
    "xbox series s":  1200,
    "xbox series x":  2500,
    "nintendo switch": 1200,
    "controle ps4":    100,
    "controle xbox":   100,
    "dualsense":       200,
}

# ── Catálogo completo — cada item tem um ID único para os botões ──────────────
# "cat" agrupa itens no submenu; "id" é o callback_data dos botões inline.
ALL_SEARCHES = [
    # Consoles
    {"id": "ps5",          "nome": "PS5",                  "query": "ps5",                  "cat": "consoles"},
    {"id": "ps4pro",       "nome": "PS4 Pro",              "query": "ps4+pro",              "cat": "consoles"},
    {"id": "ps4",          "nome": "PS4",                  "query": "ps4",                  "cat": "consoles"},
    {"id": "ps3",          "nome": "PS3",                  "query": "ps3",                  "cat": "consoles"},
    {"id": "ps2",          "nome": "PS2",                  "query": "ps2",                  "cat": "consoles"},
    {"id": "xsx",          "nome": "Xbox Series X",        "query": "xbox+series+x",        "cat": "consoles"},
    {"id": "xss",          "nome": "Xbox Series S",        "query": "xbox+series+s",        "cat": "consoles"},
    {"id": "xone",         "nome": "Xbox One",             "query": "xbox+one",             "cat": "consoles"},
    {"id": "x360",         "nome": "Xbox 360",             "query": "xbox+360",             "cat": "consoles"},
    {"id": "swoled",       "nome": "Switch OLED",          "query": "nintendo+switch+oled", "cat": "consoles"},
    {"id": "switch",       "nome": "Nintendo Switch",      "query": "nintendo+switch",      "cat": "consoles"},
    # Controles
    {"id": "ctrl_ds",      "nome": "DualSense (PS5)",      "query": "controle+dualsense",   "cat": "controles"},
    {"id": "ctrl_ps4",     "nome": "Controle PS4",         "query": "controle+ps4",         "cat": "controles"},
    {"id": "ctrl_xbox",    "nome": "Controle Xbox",        "query": "controle+xbox",        "cat": "controles"},
    {"id": "ctrl_ps3",     "nome": "Controle PS3",         "query": "controle+ps3",         "cat": "controles"},
    # Jogos PS
    {"id": "jps5",         "nome": "Jogos PS5",            "query": "jogos+ps5",            "cat": "jogos_ps"},
    {"id": "jps5l",        "nome": "Lote Jogos PS5",       "query": "lote+jogos+ps5",       "cat": "jogos_ps"},
    {"id": "jps4",         "nome": "Jogos PS4",            "query": "jogos+ps4",            "cat": "jogos_ps"},
    {"id": "jps4l",        "nome": "Lote Jogos PS4",       "query": "lote+jogos+ps4",       "cat": "jogos_ps"},
    {"id": "jps3",         "nome": "Jogos PS3",            "query": "jogos+ps3",            "cat": "jogos_ps"},
    {"id": "jps3l",        "nome": "Lote Jogos PS3",       "query": "lote+jogos+ps3",       "cat": "jogos_ps"},
    {"id": "jps2",         "nome": "Jogos PS2",            "query": "jogos+ps2",            "cat": "jogos_ps"},
    # Jogos Xbox
    {"id": "jxsx",         "nome": "Jogos Xbox Series",    "query": "jogos+xbox+series",    "cat": "jogos_xbox"},
    {"id": "jxone",        "nome": "Jogos Xbox One",       "query": "jogos+xbox+one",       "cat": "jogos_xbox"},
    {"id": "jxonel",       "nome": "Lote Jogos Xbox One",  "query": "lote+jogos+xbox+one",  "cat": "jogos_xbox"},
    {"id": "jx360",        "nome": "Jogos Xbox 360",       "query": "jogos+xbox+360",       "cat": "jogos_xbox"},
    {"id": "jx360l",       "nome": "Lote Jogos Xbox 360",  "query": "lote+jogos+xbox+360",  "cat": "jogos_xbox"},
    # Jogos Switch
    {"id": "jswitch",      "nome": "Jogos Switch",         "query": "jogos+nintendo+switch","cat": "jogos_switch"},
    {"id": "jswitchl",     "nome": "Lote Jogos Switch",    "query": "lote+jogos+switch",    "cat": "jogos_switch"},
]

CATEGORIAS = {
    "consoles":      {"emoji": "🎮", "label": "Consoles"},
    "controles":     {"emoji": "🕹️", "label": "Controles"},
    "jogos_ps":      {"emoji": "📀", "label": "Jogos PlayStation"},
    "jogos_xbox":    {"emoji": "📀", "label": "Jogos Xbox"},
    "jogos_switch":  {"emoji": "📀", "label": "Jogos Switch"},
}

# ─────────────────────────────────────────────
#  INTERNOS
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("GameFlip")

SEEN_FILE   = "anuncios_vistos.json"
STATS_FILE  = "stats.json"
CONFIG_FILE = "config.json"

_CHROME_VERSIONS = ["chrome120", "chrome124", "chrome131"]

_session: Optional[cffi_requests.Session] = None
_status_message_id: Optional[int] = None

# Estado global do menu interativo
# Guarda quais IDs estão selecionados e em qual submenu o usuário está
_menu_state: dict = {
    "active":    False,      # True enquanto o menu de configuração está aberto
    "cat":       None,       # categoria atual do submenu (ex: "consoles")
    "selected":  set(),      # IDs marcados com ✅
    "msg_id":    None,       # message_id da mensagem de menu (para editar)
}
_menu_lock = threading.Lock()

# Buscas ativas (carregadas do config ou all por padrão)
_active_searches: list[dict] = []

# Offset do getUpdates
_update_offset: int = 0


# ─────────────────────────────────────────────
#  PERSISTÊNCIA
# ─────────────────────────────────────────────

def carregar_config() -> list[str]:
    """Retorna lista de IDs salvos. Vazio = usa todos."""
    try:
        with open(CONFIG_FILE, "r") as f:
            return json.load(f).get("selected_ids", [])
    except FileNotFoundError:
        return []


def salvar_config(ids: list[str]):
    with open(CONFIG_FILE, "w") as f:
        json.dump({"selected_ids": ids, "salvo_em": datetime.now().isoformat()}, f, indent=2)


def ids_para_searches(ids: list[str]) -> list[dict]:
    if not ids:
        return ALL_SEARCHES
    return [s for s in ALL_SEARCHES if s["id"] in ids]


def carregar_vistos() -> set:
    try:
        with open(SEEN_FILE, "r") as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


def salvar_vistos(vistos: set):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(vistos), f)


def carregar_stats() -> dict:
    try:
        with open(STATS_FILE, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"total_scans": 0, "total_alertas": 0, "inicio": datetime.now().isoformat()}


def salvar_stats(stats: dict):
    with open(STATS_FILE, "w") as f:
        json.dump(stats, f, indent=2)


# ─────────────────────────────────────────────
#  TELEGRAM API
# ─────────────────────────────────────────────

def _tg(method: str, _http_timeout: int = 10, **kwargs) -> Optional[dict]:
    """Faz qualquer chamada à API do Telegram."""
    try:
        resp = std_requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}",
            json=kwargs,
            timeout=_http_timeout,
        )
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        log.error(f"Telegram API error ({method}): {e}")
    return None


def enviar_msg(texto: str, reply_markup=None) -> Optional[int]:
    payload = {
        "chat_id":    TELEGRAM_CHAT_ID,
        "text":       texto,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    r = _tg("sendMessage", **payload)
    return r["result"]["message_id"] if r else None


def editar_msg(msg_id: int, texto: str, reply_markup=None) -> bool:
    payload = {
        "chat_id":    TELEGRAM_CHAT_ID,
        "message_id": msg_id,
        "text":       texto,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _tg("editMessageText", **payload) is not None


def editar_teclado(msg_id: int, reply_markup: dict) -> bool:
    """Edita SÓ o teclado inline, sem mexer no texto — muito mais rápido que editMessageText."""
    return _tg("editMessageReplyMarkup",
               chat_id=TELEGRAM_CHAT_ID,
               message_id=msg_id,
               reply_markup=reply_markup) is not None


def responder_callback(callback_id: str, texto: str = ""):
    _tg("answerCallbackQuery", callback_query_id=callback_id, text=texto)


def enviar_telegram(mensagem: str) -> bool:
    return enviar_msg(mensagem) is not None


def atualizar_status(mensagem: str):
    global _status_message_id
    if _status_message_id is None:
        _status_message_id = enviar_msg(mensagem)
    else:
        ok = editar_msg(_status_message_id, mensagem)
        if not ok:
            _status_message_id = enviar_msg(mensagem)


# ─────────────────────────────────────────────
#  SELEÇÃO VIA TEXTO NUMERADO
#  Sem botões inline de toggle — zero delay
# ─────────────────────────────────────────────

def _montar_lista_opcoes() -> str:
    """
    Retorna a lista numerada de todas as opções para o usuário escolher.
    Formato:
      🎮 Consoles
       1. PS5
       2. PS4 Pro
      ...
      0 = Tudo
    """
    linhas = ["🕹️ <b>GameFlip Monitor — O que monitorar?</b>\n"]
    n = 1
    cat_atual = None
    _NUM_MAP.clear()

    for item in ALL_SEARCHES:
        if item["cat"] != cat_atual:
            cat_atual = item["cat"]
            emoji = CATEGORIAS[cat_atual]["emoji"]
            label = CATEGORIAS[cat_atual]["label"]
            linhas.append(f"\n{emoji} <b>{label}</b>")
        linhas.append(f"  {n}. {item['nome']}")
        _NUM_MAP[n] = item["id"]
        n += 1

    linhas.append("\n─────────────────────")
    linhas.append("Digite os <b>números</b> separados por vírgula ou espaço.")
    linhas.append("Ex: <code>1, 3, 5, 12</code>")
    linhas.append("\n<code>0</code> = Monitorar TUDO")
    return "\n".join(linhas)


# Mapa número → id do item (preenchido em _montar_lista_opcoes)
_NUM_MAP: dict[int, str] = {}


def abrir_menu_boas_vindas():
    """Envia a lista numerada e aguarda resposta do usuário."""
    with _menu_lock:
        _menu_state["active"]   = True
        _menu_state["selected"] = set()

    texto = "🕹️ <b>Bem-vindo ao GameFlip Monitor!</b>\n\nCarregando opções..."
    enviar_msg(texto)
    enviar_msg(_montar_lista_opcoes())


def _aplicar_selecao(ids: list[str]):
    """Aplica a seleção e dispara o primeiro scan imediatamente em background."""
    global _active_searches
    salvar_config(ids)
    _active_searches = ids_para_searches(ids)
    log.info(f"✅ Seleção aplicada: {len(_active_searches)} buscas ativas — iniciando scan agora...")
    threading.Thread(target=verificar_tudo, daemon=True).start()


def processar_callback(callback: dict):
    """Não usamos mais callbacks inline — função mantida vazia por compatibilidade."""
    _tg("answerCallbackQuery", callback_query_id=callback["id"])


def _processar_selecao_texto(texto: str):
    """
    Interpreta a resposta do usuário com os números escolhidos.
    Aceita: "1,3,5" ou "1 3 5" ou "1, 3, 5" ou "0" (tudo).
    """
    partes = re.split(r"[,\s]+", texto.strip())
    try:
        numeros = [int(p) for p in partes if p.strip()]
    except ValueError:
        enviar_msg("⚠️ Não entendi. Digite números separados por vírgula. Ex: <code>1, 3, 5</code>\nOu <code>0</code> para tudo.")
        return

    if 0 in numeros:
        ids = []  # vazio = ALL_SEARCHES
        n   = len(ALL_SEARCHES)
        enviar_msg(
            f"✅ <b>Monitoramento iniciado!</b>\n\n"
            f"🔍 Todas as {n} buscas ativadas.\n"
            "📍 Região: Vale do Paraíba (DDD 012)\n\n"
            "Use /config para ajustar a qualquer momento."
        )
    else:
        ids_sel = []
        invalidos = []
        for num in numeros:
            if num in _NUM_MAP:
                ids_sel.append(_NUM_MAP[num])
            else:
                invalidos.append(num)

        if invalidos:
            enviar_msg(f"⚠️ Números inválidos ignorados: {invalidos}\nNúmeros válidos: 1 a {len(ALL_SEARCHES)}")

        if not ids_sel:
            enviar_msg("⚠️ Nenhum item válido selecionado. Tente novamente ou envie <code>0</code> para tudo.")
            return

        ids = ids_sel
        nomes = [s["nome"] for s in ALL_SEARCHES if s["id"] in ids]
        lista = "\n".join(f"  • {n}" for n in nomes)
        enviar_msg(
            f"✅ <b>Monitoramento iniciado!</b>\n\n"
            f"🔍 <b>{len(ids)} buscas ativas:</b>\n{lista}\n\n"
            "📍 Região: Vale do Paraíba (DDD 012)\n\n"
            "Use /config para ajustar a qualquer momento."
        )

    with _menu_lock:
        _menu_state["active"] = False

    _aplicar_selecao(ids)


def processar_comando(msg: dict):
    """Processa mensagens de texto: comandos e respostas de seleção."""
    texto = msg.get("text", "").strip()

    if texto in ("/start", "/config"):
        # Garante que _NUM_MAP está preenchido antes de aceitar respostas
        _montar_lista_opcoes()
        abrir_menu_boas_vindas()
        return

    if texto == "/status":
        stats = carregar_stats()
        n = len(_active_searches)
        enviar_msg(
            f"📊 <b>Status GameFlip Monitor</b>\n\n"
            f"🔄 Scans: {stats['total_scans']}\n"
            f"🔔 Alertas: {stats['total_alertas']}\n"
            f"🔍 Buscas ativas: {n}\n"
            f"📍 Região: Vale do Paraíba (DDD 012)\n\n"
            "Comandos: /config · /status"
        )
        return

    # Se o menu está aberto e a mensagem parece uma seleção numérica, processa
    with _menu_lock:
        ativo = _menu_state["active"]

    if ativo and re.match(r"^[\d,\s]+$", texto):
        _processar_selecao_texto(texto)


# ─────────────────────────────────────────────
#  POLLING DE UPDATES (roda em thread separada)
# ─────────────────────────────────────────────

def _polling_loop():
    """
    Loop infinito que busca updates do Telegram e despacha callbacks/comandos.
    Roda em thread daemon separada — não bloqueia o agendador de scans.
    """
    global _update_offset
    log.info("   📡 Polling de updates iniciado")

    while True:
        try:
            r = _tg("getUpdates", _http_timeout=35, offset=_update_offset, timeout=30, allowed_updates=["message", "callback_query"])
            if not r:
                time.sleep(2)
                continue

            for update in r.get("result", []):
                _update_offset = update["update_id"] + 1

                if "callback_query" in update:
                    processar_callback(update["callback_query"])

                elif "message" in update:
                    chat_id = str(update["message"].get("chat", {}).get("id", ""))
                    if chat_id == TELEGRAM_CHAT_ID:
                        processar_comando(update["message"])

        except Exception as e:
            log.warning(f"Polling error: {e}")
            time.sleep(5)


# ─────────────────────────────────────────────
#  SESSÃO curl_cffi
# ─────────────────────────────────────────────

def criar_sessao() -> cffi_requests.Session:
    chrome_ver = random.choice(_CHROME_VERSIONS)
    s = cffi_requests.Session(impersonate=chrome_ver)
    s.headers.update({
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "DNT": "1",
    })

    passos = [
        ("https://www.olx.com.br/",  {"Referer": "https://www.google.com.br/"}),
        (BASE_URL_OLX,               {"Referer": "https://www.olx.com.br/"}),
    ]
    for url_warmup, extra in passos:
        try:
            s.get(url_warmup, headers=extra, timeout=15)
            time.sleep(random.uniform(2.0, 3.5))
        except Exception as e:
            log.warning(f"Warm-up falhou em {url_warmup}: {e}")

    log.info(f"   🍪 Sessão criada — impersonating {chrome_ver}")
    return s


# ─────────────────────────────────────────────
#  SCRAPING OLX
# ─────────────────────────────────────────────

def _parse_preco(raw) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        limpo = re.sub(r"[R$\s]", "", raw).replace(".", "").replace(",", ".")
        try:
            return float(limpo.split()[0])
        except (ValueError, IndexError):
            return 0.0
    return 0.0


def _deep_get(d: dict, *keys):
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


@dataclass
class Anuncio:
    id:     str
    titulo: str
    preco:  float
    local:  str
    url:    str


def _extrair_next_data(html: str) -> list[Anuncio]:
    match = re.search(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', html, re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []

    ads_raw = (
        _deep_get(data, "props", "pageProps", "ads")
        or _deep_get(data, "props", "pageProps", "listing", "ads")
        or _deep_get(data, "props", "pageProps", "data", "ads")
        or []
    )

    result = []
    for ad in ads_raw:
        try:
            preco = _parse_preco(
                ad.get("price") or ad.get("priceValue") or ad.get("price_value") or 0
            )
            if preco <= 0:
                continue
            url = ad.get("url") or ad.get("link") or ""
            if not url.startswith("http"):
                url = f"https://www.olx.com.br{url}"
            uid = hashlib.md5(url.encode()).hexdigest()[:12]

            local = ad.get("location") or ad.get("municipality") or ""
            if isinstance(local, dict):
                local = local.get("name") or local.get("label") or "—"
            if not local:
                addr = ad.get("address") or {}
                local = (addr.get("city") or addr.get("neighbourhood") or "—") if isinstance(addr, dict) else "—"

            result.append(Anuncio(
                id=uid,
                titulo=(ad.get("subject") or ad.get("title") or "Sem título")[:80],
                preco=preco,
                local=str(local),
                url=url,
            ))
        except Exception:
            continue
    return result


def _extrair_json_ld(html: str) -> list[Anuncio]:
    result = []
    for bloco in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.DOTALL
    ):
        try:
            data  = json.loads(bloco.group(1))
            items = data if isinstance(data, list) else data.get("itemListElement", [])
            for item in items:
                obj   = item.get("item", item)
                preco = _parse_preco(obj.get("offers", {}).get("price", 0))
                if preco <= 0:
                    continue
                url = obj.get("url", "")
                uid = hashlib.md5(url.encode()).hexdigest()[:12]
                result.append(Anuncio(
                    id=uid,
                    titulo=obj.get("name", "Sem título")[:80],
                    preco=preco,
                    local=obj.get("offers", {}).get("availableAtOrFrom", {}).get("name", "—"),
                    url=url,
                ))
        except Exception:
            continue
    return result


def _extrair_html_fallback(html: str) -> list[Anuncio]:
    from bs4 import BeautifulSoup
    soup   = BeautifulSoup(html, "lxml")
    result = []
    cards  = (
        soup.select("li[data-lurker-detail='list_id']")
        or soup.select("section.fnmrjs-0")
        or soup.select("[data-testid='listing-card']")
    )
    for card in cards[:40]:
        try:
            titulo_el = card.select_one("h2, [class*='title']")
            preco_el  = card.select_one("[class*='price'], [class*='Price']")
            url_el    = card.select_one("a[href]")
            local_el  = card.select_one("[class*='location'], [class*='Location']")
            if not (titulo_el and preco_el and url_el):
                continue
            preco = _parse_preco(preco_el.get_text())
            if preco <= 0:
                continue
            url = url_el.get("href", "")
            if not url.startswith("http"):
                url = f"https://www.olx.com.br{url}"
            uid = hashlib.md5(url.encode()).hexdigest()[:12]
            result.append(Anuncio(
                id=uid,
                titulo=titulo_el.get_text(strip=True)[:80],
                preco=preco,
                local=(local_el.get_text(strip=True) if local_el else "—"),
                url=url,
            ))
        except Exception:
            continue
    return result


def scrape_olx(query: str) -> list[Anuncio]:
    global _session
    url = f"{BASE_URL_OLX}?q={query}"

    for tentativa in range(1, 4):
        try:
            resp = _session.get(url, headers={"Referer": BASE_URL_OLX}, timeout=20)

            if resp.status_code == 403:
                espera = (2 ** tentativa) * random.uniform(7, 10)
                log.warning(f"403 tentativa {tentativa}/3 — aguardando {espera:.0f}s")
                time.sleep(espera)
                if tentativa == 2:
                    log.info("   🔄 Recriando sessão com nova fingerprint...")
                    _session = criar_sessao()
                continue

            if resp.status_code == 429:
                espera = (2 ** tentativa) * random.uniform(15, 20)
                log.warning(f"429 tentativa {tentativa}/3 — aguardando {espera:.0f}s")
                time.sleep(espera)
                continue

            resp.raise_for_status()
            break

        except Exception as e:
            if tentativa == 3:
                log.warning(f"Falha após 3 tentativas: {url} — {e}")
                return []
            time.sleep(tentativa * 5)
            continue
    else:
        return []

    html     = resp.text
    anuncios = _extrair_next_data(html)
    if not anuncios:
        anuncios = _extrair_json_ld(html)
    if not anuncios:
        anuncios = _extrair_html_fallback(html)
    return anuncios


# ─────────────────────────────────────────────
#  CLASSIFICAÇÃO E FORMATAÇÃO
# ─────────────────────────────────────────────

def classificar(anuncio: Anuncio) -> Optional[str]:
    titulo_lower = anuncio.titulo.lower()
    for produto, limite in ALERTAS_ESPECIAIS.items():
        if produto in titulo_lower and anuncio.preco < limite:
            return f"🚨 ALERTA ESPECIAL — abaixo de R${limite:,.0f}"
    return None


def formatar_anuncio(anuncio: Anuncio, busca: dict, alerta: Optional[str]) -> str:
    cab = alerta if alerta else "📦 Novo anúncio"
    return (
        f"{cab}\n\n"
        f"<b>{anuncio.titulo}</b>\n\n"
        f"💰 <b>R$ {anuncio.preco:,.2f}</b>\n"
        f"📍 {anuncio.local}\n"
        f"🔍 Busca: {busca['nome']}\n\n"
        f"🔗 <a href='{anuncio.url}'>Ver anúncio na OLX</a>"
    )


# ─────────────────────────────────────────────
#  CICLO PRINCIPAL DE SCAN
# ─────────────────────────────────────────────

def verificar_tudo():
    global _session

    # Não scanneia enquanto o menu de configuração está aberto
    with _menu_lock:
        if _menu_state["active"]:
            log.info("⏭  Menu de configuração aberto — scan pausado")
            return

    buscas = _active_searches or ALL_SEARCHES
    vistos = carregar_vistos()
    stats  = carregar_stats()
    stats["total_scans"] += 1
    novos_total    = 0
    encontrados_total = 0
    alertas_scan   = 0
    total          = len(buscas)
    hora_inicio    = datetime.now().strftime("%H:%M:%S")
    inicio_ts      = time.time()

    log.info(f"▶  Scan #{stats['total_scans']} — {hora_inicio} | {total} buscas ativas")
    _session = criar_sessao()

    atualizar_status(
        f"🔄 <b>Buscando anúncios...</b>\n"
        f"📍 Região: Vale do Paraíba (DDD 012)\n"
        f"⏳ 0 de {total} buscas concluídas\n"
        f"🕐 Iniciado às {hora_inicio}"
    )

    for i, busca in enumerate(buscas, 1):
        log.info(f"   [{i}/{total}] 🔍 {busca['nome']}")
        atualizar_status(
            f"🔄 <b>Buscando anúncios...</b>\n"
            f"📍 Região: Vale do Paraíba (DDD 012)\n"
            f"⏳ {i - 1} de {total} — procurando: <b>{busca['nome']}</b>\n"
            f"🔔 {novos_total} novos encontrados até agora"
        )

        anuncios = scrape_olx(busca["query"])
        novos    = [a for a in anuncios if a.id not in vistos]
        encontrados_total += len(anuncios)
        log.info(f"         → {len(anuncios)} encontrados, {len(novos)} novos")

        for anuncio in novos:
            vistos.add(anuncio.id)
            alerta = classificar(anuncio)
            ok     = enviar_telegram(formatar_anuncio(anuncio, busca, alerta))

            if alerta:
                alertas_scan += 1
                log.info(f"         🚨 {anuncio.titulo[:45]} — R${anuncio.preco:,.0f}")
            else:
                log.info(f"         📦 {anuncio.titulo[:45]} — R${anuncio.preco:,.0f}")

            if ok:
                stats["total_alertas"] += 1
            novos_total += 1

        if i < total:
            espera = DELAY_ENTRE_BUSCAS + random.uniform(0, 5)
            time.sleep(espera)

    duracao   = int(time.time() - inicio_ts)
    dur_str   = f"{duracao // 60}min {duracao % 60}s" if duracao >= 60 else f"{duracao}s"
    proximo   = datetime.now().strftime("%H:%M")

    # Relatório enviado como mensagem nova (não a mensagem de status editável)
    linhas_buscas = "\n".join(
        f"  • {b['nome']}" for b in buscas
    )
    relatorio = (
        f"📋 <b>Relatório — Scan #{stats['total_scans']}</b>\n"
        f"{'─' * 30}\n"
        f"🕐 Iniciado às {hora_inicio} · duração {dur_str}\n"
        f"🔍 Buscas executadas: {total}\n"
        f"📦 Anúncios encontrados: {encontrados_total}\n"
        f"🆕 Novos (não vistos antes): {novos_total}\n"
        f"🚨 Alertas especiais: {alertas_scan}\n"
        f"📊 Total histórico de alertas: {stats['total_alertas']}\n"
        f"{'─' * 30}\n"
        f"⏭️ Próximo scan em {INTERVALO_MINUTOS} min\n\n"
        f"<i>Use /config para ajustar · /status para estatísticas</i>"
    )
    enviar_msg(relatorio)

    atualizar_status(
        f"⏸️ <b>Aguardando próximo ciclo...</b>\n"
        f"📍 Região: Vale do Paraíba (DDD 012)\n"
        f"🔁 Próximo scan em {INTERVALO_MINUTOS} min (#{stats['total_scans'] + 1})"
    )

    salvar_vistos(vistos)
    salvar_stats(stats)
    log.info(f"✅ Scan concluído — {novos_total} novos | Histórico: {stats['total_alertas']}\n")


def status_diario():
    stats = carregar_stats()
    n     = len(_active_searches or ALL_SEARCHES)
    enviar_msg(
        f"📊 <b>Resumo diário — GameFlip Monitor</b>\n\n"
        f"🔄 Scans realizados: {stats['total_scans']}\n"
        f"🔔 Anúncios enviados: {stats['total_alertas']}\n"
        f"🔍 Buscas ativas: {n}\n"
        f"🕐 Monitorando desde: {stats['inicio'][:10]}\n"
        f"📍 Região: Vale do Paraíba (DDD 012)"
    )


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────

if __name__ == "__main__":
    log.info("=" * 60)
    log.info("  🕹️  GameFlip Monitor v3 — iniciando...")
    log.info(f"  Intervalo entre ciclos : {INTERVALO_MINUTOS} min")
    log.info(f"  Delay entre buscas     : {DELAY_ENTRE_BUSCAS}s")
    log.info(f"  Motor HTTP             : curl_cffi (Chrome TLS fingerprint)")
    log.info("=" * 60)

    # Sempre abre o menu ao iniciar — usuário escolhe o que monitorar a cada execução
    log.info("  Abrindo menu de seleção...")
    abrir_menu_boas_vindas()

    # Thread de polling do Telegram (callbacks e comandos)
    threading.Thread(target=_polling_loop, daemon=True).start()

    # Agenda scans periódicos
    schedule.every(INTERVALO_MINUTOS).minutes.do(verificar_tudo)
    schedule.every().day.at("08:00").do(status_diario)

    log.info(f"⏱  Agendador ativo. Ctrl+C para parar.\n")

    while True:
        schedule.run_pending()
        time.sleep(30)