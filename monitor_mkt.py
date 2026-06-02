"""
GameFlip Monitor FB v1 — Monitor do Facebook Marketplace via Playwright
Monitora São José dos Campos em tempo real e envia alertas no Telegram.

INSTALAÇÃO:
    pip install playwright requests schedule
    playwright install chromium

PRIMEIRO USO — Login interativo:
    python monitor_mkt.py --login

DEPOIS, para rodar em modo monitor:
    python monitor_mkt.py

NOVIDADES v1:
  ✅ Login interativo com salvamento de sessão (cookies)
  ✅ Scraping via Playwright com perfil persistente (evita re-login)
  ✅ Menu interativo no Telegram com seleção numérica
  ✅ Seleção salva em config.json (persiste entre reinicializações)
  ✅ Alertas de preço baixo por categoria
  ✅ Loop de polling Telegram em thread separada do agendador
  ✅ Relatório completo após cada ciclo de scan
  ✅ Envio de FOTO junto com cada anúncio (sendPhoto com fallback para texto)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import random
import re
import threading
import schedule
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests as std_requests
from playwright.sync_api import sync_playwright, Page, Browser, BrowserContext

# ─────────────────────────────────────────────
#  ⚙️  CONFIGURAÇÕES — EDITE AQUI
# ─────────────────────────────────────────────

TELEGRAM_TOKEN   = "8918399793:AAEhl7S7wUWFEWoi6TH0J584xdtmgRhOOAc"
TELEGRAM_CHAT_ID = "1783766773"

INTERVALO_MINUTOS  = 15        # Intervalo entre scans (FB é mais lento que OLX)
DELAY_ENTRE_BUSCAS = 12        # Segundos entre cada busca (evita bloqueio)
RAIO_KM            = 50        # Raio em km a partir de São José dos Campos

# Localização base — São José dos Campos, SP
FB_LAT       = -23.1794
FB_LNG       = -45.8869
CIDADE_LABEL = "São José dos Campos"

# Preços máximos para alertas especiais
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

# ── Catálogo completo de buscas ───────────────────────────────────────────────
ALL_SEARCHES = [
    # Consoles PlayStation
    {"id": "ps5",       "nome": "PS5",             "query": "ps5",                  "cat": "consoles"},
    {"id": "ps4pro",    "nome": "PS4 Pro",          "query": "ps4 pro",              "cat": "consoles"},
    {"id": "ps4",       "nome": "PS4",              "query": "ps4",                  "cat": "consoles"},
    {"id": "ps3",       "nome": "PS3",              "query": "ps3",                  "cat": "consoles"},
    {"id": "ps2",       "nome": "PS2",              "query": "ps2",                  "cat": "consoles"},
    # Consoles Xbox
    {"id": "xsx",       "nome": "Xbox Series X",    "query": "xbox series x",        "cat": "consoles"},
    {"id": "xss",       "nome": "Xbox Series S",    "query": "xbox series s",        "cat": "consoles"},
    {"id": "xone",      "nome": "Xbox One",         "query": "xbox one",             "cat": "consoles"},
    {"id": "x360",      "nome": "Xbox 360",         "query": "xbox 360",             "cat": "consoles"},
    # Nintendo
    {"id": "swoled",    "nome": "Switch OLED",      "query": "nintendo switch oled", "cat": "consoles"},
    {"id": "switch",    "nome": "Nintendo Switch",  "query": "nintendo switch",      "cat": "consoles"},
    # Controles
    {"id": "ctrl_ds",   "nome": "DualSense (PS5)",  "query": "dualsense",            "cat": "controles"},
    {"id": "ctrl_ps4",  "nome": "Controle PS4",     "query": "controle ps4",         "cat": "controles"},
    {"id": "ctrl_xbox", "nome": "Controle Xbox",    "query": "controle xbox",        "cat": "controles"},
    {"id": "ctrl_ps3",  "nome": "Controle PS3",     "query": "controle ps3",         "cat": "controles"},
    # Jogos PS
    {"id": "jps5",      "nome": "Jogos PS5",        "query": "jogos ps5",            "cat": "jogos_ps"},
    {"id": "jps5l",     "nome": "Lote Jogos PS5",   "query": "lote jogos ps5",       "cat": "jogos_ps"},
    {"id": "jps4",      "nome": "Jogos PS4",        "query": "jogos ps4",            "cat": "jogos_ps"},
    {"id": "jps4l",     "nome": "Lote Jogos PS4",   "query": "lote jogos ps4",       "cat": "jogos_ps"},
    {"id": "jps3",      "nome": "Jogos PS3",        "query": "jogos ps3",            "cat": "jogos_ps"},
    {"id": "jps2",      "nome": "Jogos PS2",        "query": "jogos ps2",            "cat": "jogos_ps"},
    # Jogos Xbox
    {"id": "jxsx",      "nome": "Jogos Xbox Series","query": "jogos xbox series",    "cat": "jogos_xbox"},
    {"id": "jxone",     "nome": "Jogos Xbox One",   "query": "jogos xbox one",       "cat": "jogos_xbox"},
    {"id": "jxonel",    "nome": "Lote Xbox One",    "query": "lote jogos xbox one",  "cat": "jogos_xbox"},
    {"id": "jx360",     "nome": "Jogos Xbox 360",   "query": "jogos xbox 360",       "cat": "jogos_xbox"},
    {"id": "jx360l",    "nome": "Lote Xbox 360",    "query": "lote jogos xbox 360",  "cat": "jogos_xbox"},
    # Jogos Switch
    {"id": "jswitch",   "nome": "Jogos Switch",     "query": "jogos nintendo switch","cat": "jogos_switch"},
    {"id": "jswitchl",  "nome": "Lote Jogos Switch","query": "lote jogos switch",    "cat": "jogos_switch"},
]

CATEGORIAS = {
    "consoles":      {"emoji": "🎮", "label": "Consoles"},
    "controles":     {"emoji": "🕹️",  "label": "Controles"},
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
log = logging.getLogger("GameFlipFB")

SEEN_FILE    = "fb_anuncios_vistos.json"
STATS_FILE   = "fb_stats.json"
CONFIG_FILE  = "fb_config.json"
SESSION_DIR  = "fb_session"

_status_message_id: Optional[int] = None
_update_offset: int = 0
_active_searches: list[dict] = []
_NUM_MAP: dict[int, str] = {}

_menu_state: dict = {
    "active":   False,
    "selected": set(),
}
_menu_lock = threading.Lock()

_browser: Optional[Browser] = None
_context: Optional[BrowserContext] = None
_playwright_instance = None


# ─────────────────────────────────────────────
#  DATACLASS — agora com campo "foto"
# ─────────────────────────────────────────────

@dataclass
class Anuncio:
    id:     str
    titulo: str
    preco:  float
    local:  str
    url:    str
    foto:   str = ""   # URL da imagem do anúncio (pode ficar vazia)


# ─────────────────────────────────────────────
#  PERSISTÊNCIA
# ─────────────────────────────────────────────

def carregar_config() -> list[str]:
    try:
        with open(CONFIG_FILE, "r") as f:
            return json.load(f).get("selected_ids", [])
    except FileNotFoundError:
        return []


def salvar_config(ids: list[str]):
    with open(CONFIG_FILE, "w") as f:
        json.dump({"selected_ids": ids, "salvo_em": datetime.now().isoformat()}, f, indent=2)


def ids_para_searches(ids: list[str]) -> list[dict]:
    return ALL_SEARCHES if not ids else [s for s in ALL_SEARCHES if s["id"] in ids]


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


def enviar_msg(texto: str) -> Optional[int]:
    r = _tg("sendMessage",
            chat_id=TELEGRAM_CHAT_ID,
            text=texto,
            parse_mode="HTML",
            disable_web_page_preview=True)
    return r["result"]["message_id"] if r else None


def editar_msg(msg_id: int, texto: str) -> bool:
    return _tg("editMessageText",
               chat_id=TELEGRAM_CHAT_ID,
               message_id=msg_id,
               text=texto,
               parse_mode="HTML") is not None


def atualizar_status(mensagem: str):
    global _status_message_id
    if _status_message_id is None:
        _status_message_id = enviar_msg(mensagem)
    else:
        ok = editar_msg(_status_message_id, mensagem)
        if not ok:
            _status_message_id = enviar_msg(mensagem)


# ─────────────────────────────────────────────
#  ENVIO DE ANÚNCIO COM FOTO
# ─────────────────────────────────────────────

def _montar_legenda(anuncio: Anuncio, busca: dict, alerta: Optional[str]) -> str:
    cab = alerta if alerta else "📦 Novo anúncio (Facebook)"
    return (
        f"{cab}\n\n"
        f"<b>{anuncio.titulo}</b>\n\n"
        f"💰 <b>R$ {anuncio.preco:,.2f}</b>\n"
        f"📍 {anuncio.local}\n"
        f"🔍 Busca: {busca['nome']}\n\n"
        f"🔗 <a href='{anuncio.url}'>Ver no Facebook Marketplace</a>"
    )


def enviar_anuncio(anuncio: Anuncio, busca: dict, alerta: Optional[str]) -> bool:
    """
    Tenta enviar sendPhoto com a foto do anúncio e a legenda.
    Se não houver foto ou o sendPhoto falhar, cai para sendMessage.
    """
    legenda = _montar_legenda(anuncio, busca, alerta)

    # Tenta com foto primeiro
    if anuncio.foto and anuncio.foto.startswith("http"):
        r = _tg("sendPhoto",
                chat_id=TELEGRAM_CHAT_ID,
                photo=anuncio.foto,
                caption=legenda,
                parse_mode="HTML")
        if r and r.get("ok"):
            log.info(f"         📸 Foto enviada com sucesso")
            return True
        log.warning(f"         ⚠️ sendPhoto falhou — enviando só texto")

    # Fallback: só texto
    return enviar_msg(legenda) is not None


# ─────────────────────────────────────────────
#  MENU VIA TEXTO NUMERADO
# ─────────────────────────────────────────────

def _montar_lista_opcoes() -> str:
    linhas = ["🕹️ <b>GameFlip FB Monitor — O que monitorar?</b>\n"]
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


def abrir_menu_boas_vindas():
    with _menu_lock:
        _menu_state["active"] = True
        _menu_state["selected"] = set()

    enviar_msg("🕹️ <b>Bem-vindo ao GameFlip FB Monitor!</b>\n\nCarregando opções...")
    enviar_msg(_montar_lista_opcoes())


def _aplicar_selecao(ids: list[str]):
    global _active_searches
    salvar_config(ids)
    _active_searches = ids_para_searches(ids)
    log.info(f"✅ Seleção aplicada: {len(_active_searches)} buscas — iniciando scan...")
    threading.Thread(target=verificar_tudo, daemon=True).start()


def _processar_selecao_texto(texto: str):
    partes = re.split(r"[,\s]+", texto.strip())
    try:
        numeros = [int(p) for p in partes if p.strip()]
    except ValueError:
        enviar_msg("⚠️ Não entendi. Digite números separados por vírgula. Ex: <code>1, 3, 5</code>\nOu <code>0</code> para tudo.")
        return

    if 0 in numeros:
        ids = []
        n = len(ALL_SEARCHES)
        enviar_msg(
            f"✅ <b>Monitoramento iniciado!</b>\n\n"
            f"🔍 Todas as {n} buscas ativadas.\n"
            f"📍 Região: {CIDADE_LABEL} (raio {RAIO_KM}km)\n\n"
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
            enviar_msg(f"⚠️ Números inválidos ignorados: {invalidos}")

        if not ids_sel:
            enviar_msg("⚠️ Nenhum item válido. Tente novamente ou envie <code>0</code> para tudo.")
            return

        ids = ids_sel
        nomes = [s["nome"] for s in ALL_SEARCHES if s["id"] in ids]
        lista = "\n".join(f"  • {n}" for n in nomes)
        enviar_msg(
            f"✅ <b>Monitoramento iniciado!</b>\n\n"
            f"🔍 <b>{len(ids)} buscas ativas:</b>\n{lista}\n\n"
            f"📍 Região: {CIDADE_LABEL} (raio {RAIO_KM}km)\n\n"
            "Use /config para ajustar a qualquer momento."
        )

    with _menu_lock:
        _menu_state["active"] = False

    _aplicar_selecao(ids)


def processar_comando(msg: dict):
    texto = msg.get("text", "").strip()

    if texto in ("/start", "/config"):
        _montar_lista_opcoes()
        abrir_menu_boas_vindas()
        return

    if texto == "/status":
        stats = carregar_stats()
        n = len(_active_searches)
        sessao_ok = Path(SESSION_DIR).exists()
        enviar_msg(
            f"📊 <b>Status GameFlip FB Monitor</b>\n\n"
            f"🔄 Scans: {stats['total_scans']}\n"
            f"🔔 Alertas enviados: {stats['total_alertas']}\n"
            f"🔍 Buscas ativas: {n}\n"
            f"📍 Região: {CIDADE_LABEL} ({RAIO_KM}km)\n"
            f"🔑 Sessão FB: {'✅ salva' if sessao_ok else '❌ não encontrada — rode --login'}\n\n"
            "Comandos: /config · /status · /login"
        )
        return

    if texto == "/login":
        enviar_msg("🔑 Para fazer login, rode o script com:\n<code>python monitor_mkt.py --login</code>\n\nUm browser abrirá para você fazer login no Facebook.")
        return

    with _menu_lock:
        ativo = _menu_state["active"]

    if ativo and re.match(r"^[\d,\s]+$", texto):
        _processar_selecao_texto(texto)


# ─────────────────────────────────────────────
#  POLLING TELEGRAM
# ─────────────────────────────────────────────

def _polling_loop():
    global _update_offset
    log.info("   📡 Polling Telegram iniciado")

    while True:
        try:
            r = _tg("getUpdates", _http_timeout=35,
                    offset=_update_offset, timeout=30,
                    allowed_updates=["message"])
            if not r:
                time.sleep(2)
                continue

            for update in r.get("result", []):
                _update_offset = update["update_id"] + 1
                if "message" in update:
                    chat_id = str(update["message"].get("chat", {}).get("id", ""))
                    if chat_id == TELEGRAM_CHAT_ID:
                        processar_comando(update["message"])

        except Exception as e:
            log.warning(f"Polling error: {e}")
            time.sleep(5)


# ─────────────────────────────────────────────
#  PLAYWRIGHT — SESSÃO E LOGIN
# ─────────────────────────────────────────────

def iniciar_playwright(headless: bool = True):
    global _browser, _context, _playwright_instance

    Path(SESSION_DIR).mkdir(exist_ok=True)
    _playwright_instance = sync_playwright().start()

    _context = _playwright_instance.chromium.launch_persistent_context(
        user_data_dir=SESSION_DIR,
        headless=headless,
        args=[
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",
        ],
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 800},
        locale="pt-BR",
    )
    log.info(f"   🌐 Playwright iniciado ({'headless' if headless else 'com janela'})")
    return _context


def fazer_login_interativo():
    log.info("=" * 60)
    log.info("  🔑  MODO LOGIN INTERATIVO")
    log.info("  1. Um browser Chrome abrirá em instantes")
    log.info("  2. Faça login na sua conta do Facebook")
    log.info("  3. Acesse o Marketplace (ícone da loja)")
    log.info("  4. Feche o browser quando quiser — a sessão será salva")
    log.info("=" * 60)

    ctx = iniciar_playwright(headless=False)
    page = ctx.new_page()

    try:
        page.goto("https://www.facebook.com/marketplace/", wait_until="domcontentloaded")
        log.info("  Browser aberto. Faça login e navegue até o Marketplace.")
        log.info("  Pressione ENTER aqui quando terminar (ou feche o browser)...")
        input()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            ctx.close()
        except Exception:
            pass
        try:
            _playwright_instance.stop()
        except Exception:
            pass

    log.info("✅ Sessão salva com sucesso! Agora rode o bot sem --login.")


# ─────────────────────────────────────────────
#  SCRAPING FACEBOOK MARKETPLACE
# ─────────────────────────────────────────────

def _parse_preco(texto: str) -> float:
    limpo = re.sub(r"[R$\s]", "", texto).replace(".", "").replace(",", ".")
    try:
        return float(limpo.split()[0])
    except (ValueError, IndexError):
        return 0.0


def _construir_url_marketplace(query: str) -> str:
    query_enc = query.replace(" ", "%20")
    return (
        f"https://www.facebook.com/marketplace/sjc/search/"
        f"?query={query_enc}"
        f"&radius={RAIO_KM}"
        f"&latitude={FB_LAT}"
        f"&longitude={FB_LNG}"
        f"&exact=false"
    )


def _extrair_anuncios_da_pagina(page: Page, query: str) -> list[Anuncio]:
    anuncios = []

    # Aguarda os cards carregarem
    try:
        page.wait_for_selector(
            'div[aria-label="Collection of Marketplace items"],'
            'div[data-pagelet="MarketplaceSearchResults"],'
            'div[class*="x1lliihq"]',
            timeout=15000
        )
    except Exception:
        log.warning("      Timeout aguardando cards — tentando parsear mesmo assim")

    # Scroll para forçar carregamento das imagens lazy
    try:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
        time.sleep(1)
        page.evaluate("window.scrollTo(0, 0)")
        time.sleep(0.5)
    except Exception:
        pass

    # Pausa extra para JS terminar de renderizar
    time.sleep(random.uniform(2, 4))

    elementos = page.query_selector_all('a[href*="/marketplace/item/"]')
    log.info(f"      → {len(elementos)} links de anúncios encontrados")

    seen_hrefs = set()

    for el in elementos[:40]:
        try:
            href = el.get_attribute("href") or ""
            if not href or href in seen_hrefs:
                continue
            seen_hrefs.add(href)

            url = href if href.startswith("http") else f"https://www.facebook.com{href}"
            uid = hashlib.md5(url.encode()).hexdigest()[:12]

            texto_card = el.inner_text().strip()
            linhas = [l.strip() for l in texto_card.splitlines() if l.strip()]

            if len(linhas) < 2:
                continue

            titulo = ""
            preco_str = ""
            local = ""

            for linha in linhas:
                if re.match(r"R\$|^\d", linha) and not preco_str:
                    preco_str = linha
                elif not titulo and len(linha) > 3:
                    titulo = linha
                elif titulo and not local and len(linha) > 2:
                    local = linha

            if not titulo:
                titulo = linhas[0][:80]
            if not preco_str and len(linhas) > 1:
                preco_str = linhas[1]

            preco = _parse_preco(preco_str)
            if preco <= 0:
                continue

            # ── Captura da foto do card ──────────────────────────
            foto_url = ""
            try:
                img_el = el.query_selector("img")
                if img_el:
                    src = img_el.get_attribute("src") or ""
                    # Filtra ícones e imagens de perfil minúsculas (geralmente s=16 ou s=32)
                    if src.startswith("http") and "emoji" not in src and "static" not in src:
                        foto_url = src
            except Exception:
                pass
            # ────────────────────────────────────────────────────

            anuncios.append(Anuncio(
                id=uid,
                titulo=titulo[:80],
                preco=preco,
                local=local or CIDADE_LABEL,
                url=url,
                foto=foto_url,
            ))
        except Exception as e:
            log.debug(f"Erro ao parsear card: {e}")
            continue

    # Fallback via JSON embutido no HTML
    if not anuncios:
        anuncios = _extrair_json_embutido(page, query)

    return anuncios


def _extrair_json_embutido(page: Page, query: str) -> list[Anuncio]:
    """
    Fallback: tenta extrair dados do __bbox JSON que o Facebook injeta na página.
    Não tem foto disponível nesse caminho — foto ficará vazia.
    """
    anuncios = []
    try:
        html = page.content()

        padrao = re.compile(
            r'"marketplace_search":\{"edges":\[(.*?)\]\}', re.DOTALL
        )
        match = padrao.search(html)
        if not match:
            return []

        bloco = "[" + match.group(1) + "]"
        items = json.loads(bloco)

        for item in items:
            try:
                node    = item.get("node", item)
                listing = node.get("listing", node)
                titulo  = listing.get("name", "")[:80]
                preco_v = listing.get("listing_price", {}).get("amount", "0")
                preco   = float(str(preco_v).replace(",", "."))
                url_id  = listing.get("id", "")
                url     = f"https://www.facebook.com/marketplace/item/{url_id}/"
                uid     = hashlib.md5(url.encode()).hexdigest()[:12]
                local   = (
                    listing.get("location", {}).get("reverse_geocode", {}).get("city", CIDADE_LABEL)
                    or CIDADE_LABEL
                )

                # Tenta pegar foto do JSON embutido
                foto_url = ""
                try:
                    imagem = listing.get("primary_listing_photo", {})
                    foto_url = (
                        imagem.get("image", {}).get("uri", "")
                        or imagem.get("photo", {}).get("image", {}).get("uri", "")
                        or ""
                    )
                except Exception:
                    pass

                if preco <= 0 or not titulo:
                    continue

                anuncios.append(Anuncio(
                    id=uid, titulo=titulo, preco=preco,
                    local=local, url=url, foto=foto_url,
                ))
            except Exception:
                continue

    except Exception as e:
        log.debug(f"Fallback JSON falhou: {e}")

    return anuncios


def _verificar_login(page: Page) -> bool:
    try:
        page.goto("https://www.facebook.com/marketplace/", wait_until="domcontentloaded", timeout=20000)
        time.sleep(2)
        if page.query_selector('input[name="email"]'):
            return False
        return True
    except Exception:
        return False


def scrape_marketplace(query: str, page: Page) -> list[Anuncio]:
    url = _construir_url_marketplace(query)

    for tentativa in range(1, 4):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)

            try:
                page.keyboard.press("Escape")
                time.sleep(0.5)
            except Exception:
                pass

            if "login" in page.url or page.query_selector('input[name="email"]'):
                log.warning(f"      ⚠️ Redirecionado para login na tentativa {tentativa}")
                if tentativa == 3:
                    enviar_msg(
                        "⚠️ <b>Sessão expirada!</b>\n\n"
                        "O Facebook pediu login novamente.\n"
                        "Rode: <code>python monitor_mkt.py --login</code>"
                    )
                    return []
                time.sleep(5 * tentativa)
                continue

            anuncios = _extrair_anuncios_da_pagina(page, query)
            return anuncios

        except Exception as e:
            log.warning(f"      Erro tentativa {tentativa}/3: {e}")
            if tentativa < 3:
                time.sleep(tentativa * 8)

    return []


# ─────────────────────────────────────────────
#  CLASSIFICAÇÃO
# ─────────────────────────────────────────────

def classificar(anuncio: Anuncio) -> Optional[str]:
    titulo_lower = anuncio.titulo.lower()
    for produto, limite in ALERTAS_ESPECIAIS.items():
        if produto in titulo_lower and anuncio.preco < limite:
            return f"🚨 ALERTA ESPECIAL — abaixo de R${limite:,.0f}"
    return None


# ─────────────────────────────────────────────
#  CICLO PRINCIPAL DE SCAN
# ─────────────────────────────────────────────

def verificar_tudo():
    global _context

    with _menu_lock:
        if _menu_state["active"]:
            log.info("⏭  Menu aberto — scan pausado")
            return

    if not Path(SESSION_DIR).exists():
        enviar_msg(
            "❌ <b>Sessão do Facebook não encontrada!</b>\n\n"
            "Primeiro faça o login:\n"
            "<code>python monitor_mkt.py --login</code>"
        )
        return

    buscas            = _active_searches or ALL_SEARCHES
    vistos            = carregar_vistos()
    stats             = carregar_stats()
    stats["total_scans"] += 1
    novos_total       = 0
    encontrados_total = 0
    alertas_scan      = 0
    fotos_enviadas    = 0
    total             = len(buscas)
    hora_inicio       = datetime.now().strftime("%H:%M:%S")
    inicio_ts         = time.time()

    log.info(f"▶  Scan #{stats['total_scans']} — {hora_inicio} | {total} buscas")

    if _context is None:
        try:
            iniciar_playwright(headless=True)
        except Exception as e:
            log.error(f"Falha ao iniciar Playwright: {e}")
            enviar_msg(f"❌ Erro ao iniciar browser: {e}")
            return

    page = _context.new_page()

    try:
        atualizar_status(
            f"🔄 <b>Verificando sessão do Facebook...</b>\n"
            f"📍 {CIDADE_LABEL} ({RAIO_KM}km)\n"
            f"🕐 Scan #{stats['total_scans']} iniciado às {hora_inicio}"
        )

        if not _verificar_login(page):
            enviar_msg(
                "❌ <b>Sessão expirada!</b>\n\n"
                "Rode o script com --login para reautenticar:\n"
                "<code>python monitor_mkt.py --login</code>"
            )
            page.close()
            return

        log.info("   ✅ Sessão válida — iniciando buscas")
        atualizar_status(
            f"🔄 <b>Buscando no Facebook Marketplace...</b>\n"
            f"📍 {CIDADE_LABEL} ({RAIO_KM}km)\n"
            f"⏳ 0 de {total} buscas concluídas\n"
            f"🕐 Iniciado às {hora_inicio}"
        )

        for i, busca in enumerate(buscas, 1):
            log.info(f"   [{i}/{total}] 🔍 {busca['nome']}")
            atualizar_status(
                f"🔄 <b>Buscando no Facebook Marketplace...</b>\n"
                f"📍 {CIDADE_LABEL} ({RAIO_KM}km)\n"
                f"⏳ {i - 1} de {total} — procurando: <b>{busca['nome']}</b>\n"
                f"🔔 {novos_total} novos encontrados"
            )

            anuncios = scrape_marketplace(busca["query"], page)
            novos    = [a for a in anuncios if a.id not in vistos]
            encontrados_total += len(anuncios)
            log.info(f"         → {len(anuncios)} encontrados, {len(novos)} novos")

            for anuncio in novos:
                vistos.add(anuncio.id)
                alerta = classificar(anuncio)

                # Envia com foto (ou cai para texto se não tiver)
                ok = enviar_anuncio(anuncio, busca, alerta)

                tem_foto = bool(anuncio.foto)
                if tem_foto:
                    fotos_enviadas += 1

                if alerta:
                    alertas_scan += 1
                    log.info(f"         🚨 {anuncio.titulo[:45]} — R${anuncio.preco:,.0f} {'📸' if tem_foto else ''}")
                else:
                    log.info(f"         📦 {anuncio.titulo[:45]} — R${anuncio.preco:,.0f} {'📸' if tem_foto else ''}")

                if ok:
                    stats["total_alertas"] += 1
                novos_total += 1

            if i < total:
                espera = DELAY_ENTRE_BUSCAS + random.uniform(0, 6)
                log.info(f"         💤 Aguardando {espera:.0f}s antes da próxima busca...")
                time.sleep(espera)

    finally:
        try:
            page.close()
        except Exception:
            pass

    duracao = int(time.time() - inicio_ts)
    dur_str = f"{duracao // 60}min {duracao % 60}s" if duracao >= 60 else f"{duracao}s"

    relatorio = (
        f"📋 <b>Relatório — Scan #{stats['total_scans']} (Facebook)</b>\n"
        f"{'─' * 30}\n"
        f"🕐 Iniciado às {hora_inicio} · duração {dur_str}\n"
        f"🔍 Buscas executadas: {total}\n"
        f"📦 Anúncios encontrados: {encontrados_total}\n"
        f"🆕 Novos (não vistos antes): {novos_total}\n"
        f"📸 Enviados com foto: {fotos_enviadas}\n"
        f"🚨 Alertas especiais: {alertas_scan}\n"
        f"📊 Total histórico de alertas: {stats['total_alertas']}\n"
        f"{'─' * 30}\n"
        f"⏭️ Próximo scan em {INTERVALO_MINUTOS} min\n\n"
        f"<i>Use /config para ajustar · /status para estatísticas</i>"
    )
    enviar_msg(relatorio)

    atualizar_status(
        f"⏸️ <b>Aguardando próximo ciclo...</b>\n"
        f"📍 {CIDADE_LABEL} ({RAIO_KM}km)\n"
        f"🔁 Próximo scan em {INTERVALO_MINUTOS} min (#{stats['total_scans'] + 1})"
    )

    salvar_vistos(vistos)
    salvar_stats(stats)
    log.info(f"✅ Scan concluído — {novos_total} novos ({fotos_enviadas} com foto) | Histórico: {stats['total_alertas']}\n")


def status_diario():
    stats = carregar_stats()
    n = len(_active_searches or ALL_SEARCHES)
    enviar_msg(
        f"📊 <b>Resumo diário — GameFlip FB Monitor</b>\n\n"
        f"🔄 Scans realizados: {stats['total_scans']}\n"
        f"🔔 Anúncios enviados: {stats['total_alertas']}\n"
        f"🔍 Buscas ativas: {n}\n"
        f"🕐 Monitorando desde: {stats['inicio'][:10]}\n"
        f"📍 {CIDADE_LABEL} ({RAIO_KM}km)"
    )


# ─────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="GameFlip FB Monitor")
    parser.add_argument("--login", action="store_true",
                        help="Abre browser para fazer login interativo no Facebook")
    args = parser.parse_args()

    if args.login:
        fazer_login_interativo()
        return

    log.info("=" * 60)
    log.info("  🕹️  GameFlip FB Monitor v1 — iniciando...")
    log.info(f"  Intervalo entre ciclos : {INTERVALO_MINUTOS} min")
    log.info(f"  Delay entre buscas     : {DELAY_ENTRE_BUSCAS}s")
    log.info(f"  Região                 : {CIDADE_LABEL} ({RAIO_KM}km)")
    log.info(f"  Motor                  : Playwright (Chromium headless)")
    log.info(f"  Fotos                  : ✅ ativadas (sendPhoto com fallback)")
    if not Path(SESSION_DIR).exists():
        log.warning("  ⚠️  Sessão não encontrada — rode com --login primeiro!")
    log.info("=" * 60)

    ids_salvos = carregar_config()
    if ids_salvos:
        global _active_searches
        _active_searches = ids_para_searches(ids_salvos)
        log.info(f"  Seleção anterior carregada: {len(_active_searches)} buscas")
        abrir_menu_boas_vindas()
    else:
        abrir_menu_boas_vindas()

    threading.Thread(target=_polling_loop, daemon=True).start()

    schedule.every(INTERVALO_MINUTOS).minutes.do(verificar_tudo)
    schedule.every().day.at("08:00").do(status_diario)

    log.info(f"⏱  Agendador ativo. Ctrl+C para parar.\n")

    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    main()