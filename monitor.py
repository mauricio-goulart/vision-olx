"""
GameFlip Monitor v2 — Monitor de Marketplaces para Games
Monitora OLX em tempo real e envia alertas no Telegram.

INSTALAÇÃO:
    pip install curl_cffi beautifulsoup4 schedule lxml

POR QUE curl_cffi?
    A OLX Brasil usa Cloudflare/Akamai que analisa o fingerprint TLS da conexão.
    O requests envia um fingerprint de biblioteca HTTP genérica (não é navegador),
    e é bloqueado com 403. O curl_cffi replica o fingerprint TLS exato do Chrome,
    passando pela proteção sem precisar de proxy pago ou Selenium.

EXTRAÇÃO VIA __NEXT_DATA__:
    A OLX é um app Next.js. O HTML contém uma tag <script id="__NEXT_DATA__"> com
    todos os anúncios em JSON estruturado — muito mais confiável que parse de HTML.
"""

from __future__ import annotations

import json
import hashlib
import logging
import random
import re
import schedule
import time
from dataclasses import dataclass
from datetime import datetime

# curl_cffi substitui requests — instale com:  pip install curl_cffi
from curl_cffi import requests as cffi_requests

# ─────────────────────────────────────────────
#  ⚙️  CONFIGURAÇÕES — EDITE AQUI
# ─────────────────────────────────────────────

TELEGRAM_TOKEN   = "8062497040:AAFhaLkyz9j-6BhwLlLkP2JTUCCJ-XW8ktc"
TELEGRAM_CHAT_ID = "1783766773"

INTERVALO_MINUTOS  = 10   # Espera entre ciclos completos
DELAY_ENTRE_BUSCAS = 8    # Segundos entre cada busca (evita bloqueio OLX)

# Região: Vale do Paraíba e Litoral Norte — SP
BASE_URL_OLX = "https://www.olx.com.br/games/estado-sp/vale-do-paraiba-e-litoral-norte"

# Preços que disparam alerta especial 🚨 por produto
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

SEARCHES = [
    # ── Consoles ──────────────────────────────────────────────────────────
    {"nome": "PS5",               "query": "ps5"},
    {"nome": "PS4 Pro",           "query": "ps4+pro"},
    {"nome": "PS4",               "query": "ps4"},
    {"nome": "PS3",               "query": "ps3"},
    {"nome": "PS2",               "query": "ps2"},
    {"nome": "Xbox Series X",     "query": "xbox+series+x"},
    {"nome": "Xbox Series S",     "query": "xbox+series+s"},
    {"nome": "Xbox One",          "query": "xbox+one"},
    {"nome": "Xbox 360",          "query": "xbox+360"},
    {"nome": "Nintendo Switch OLED", "query": "nintendo+switch+oled"},
    {"nome": "Nintendo Switch",   "query": "nintendo+switch"},

    # ── Controles ─────────────────────────────────────────────────────────
    {"nome": "Controle PS5 DualSense", "query": "controle+dualsense"},
    {"nome": "Controle PS4",           "query": "controle+ps4"},
    {"nome": "Controle Xbox",          "query": "controle+xbox"},
    {"nome": "Controle PS3",           "query": "controle+ps3"},

    # ── Jogos PS ──────────────────────────────────────────────────────────
    {"nome": "Jogos PS5",         "query": "jogos+ps5"},
    {"nome": "Lote Jogos PS5",    "query": "lote+jogos+ps5"},
    {"nome": "Jogos PS4",         "query": "jogos+ps4"},
    {"nome": "Lote Jogos PS4",    "query": "lote+jogos+ps4"},
    {"nome": "Jogos PS3",         "query": "jogos+ps3"},
    {"nome": "Lote Jogos PS3",    "query": "lote+jogos+ps3"},

    # ── Jogos Xbox ────────────────────────────────────────────────────────
    {"nome": "Jogos Xbox One",       "query": "jogos+xbox+one"},
    {"nome": "Lote Jogos Xbox One",  "query": "lote+jogos+xbox+one"},
    {"nome": "Jogos Xbox 360",       "query": "jogos+xbox+360"},
    {"nome": "Lote Jogos Xbox 360",  "query": "lote+jogos+xbox+360"},
]

# ─────────────────────────────────────────────
#  INTERNOS
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("GameFlip")

SEEN_FILE  = "anuncios_vistos.json"
STATS_FILE = "stats.json"

# Versões de Chrome para impersonation — curl_cffi replica o TLS de cada uma.
# A OLX valida o fingerprint TLS: usar Chrome real aqui é o que faz o 403 sumir.
_CHROME_VERSIONS = ["chrome120", "chrome124", "chrome131"]

# Sessão global curl_cffi: criada uma vez por ciclo, reutilizada em todas as buscas.
_session: cffi_requests.Session | None = None

# ID da mensagem de status persistente no Telegram.
_status_message_id: int | None = None


@dataclass
class Anuncio:
    id:     str
    titulo: str
    preco:  float
    local:  str
    url:    str


# ── Sessão curl_cffi ─────────────────────────

def criar_sessao() -> cffi_requests.Session:
    """
    Cria uma Session curl_cffi com fingerprint de Chrome.
    Faz warm-up navegando pela home e pela categoria antes de começar as buscas.

    Por que isso funciona:
      - curl_cffi envia o TLS handshake idêntico ao Chrome (JA3/JA4 corretos)
      - O warm-up acumula cookies de rastreamento reais (consent, session, etc.)
      - O referer em cada request simula navegação humana progressiva
    """
    chrome_ver = random.choice(_CHROME_VERSIONS)
    s = cffi_requests.Session(impersonate=chrome_ver)

    # Headers extras para parecer ainda mais com Chrome real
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


# ── Persistência ─────────────────────────────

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


# ── Scraping OLX ─────────────────────────────

def _extrair_next_data(html: str) -> list[Anuncio]:
    """
    Extrai anúncios do JSON embutido pelo Next.js em <script id="__NEXT_DATA__">.
    Esse é o método mais confiável: é o mesmo JSON que o React usa para renderizar
    a página, então contém TODOS os anúncios com estrutura garantida.
    """
    match = re.search(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', html, re.DOTALL)
    if not match:
        return []

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []

    # Navega pela árvore do Next.js para chegar nos anúncios.
    # O caminho típico: pageProps > ads (lista de anúncios)
    # Mas pode variar — tentamos múltiplos caminhos.
    ads_raw = (
        _deep_get(data, "props", "pageProps", "ads")
        or _deep_get(data, "props", "pageProps", "listing", "ads")
        or _deep_get(data, "props", "pageProps", "data", "ads")
        or []
    )

    result = []
    for ad in ads_raw:
        try:
            preco_raw = (
                ad.get("price")
                or ad.get("priceValue")
                or (ad.get("price_value") or 0)
            )
            # Preço pode vir como "R$ 1.500" (string) ou 1500 (número)
            preco = _parse_preco(preco_raw)
            if preco <= 0:
                continue

            url = ad.get("url") or ad.get("link") or ""
            if not url.startswith("http"):
                url = f"https://www.olx.com.br{url}"

            uid = hashlib.md5(url.encode()).hexdigest()[:12]

            result.append(Anuncio(
                id=uid,
                titulo=(ad.get("subject") or ad.get("title") or "Sem título")[:80],
                preco=preco,
                local=_extrair_local(ad),
                url=url,
            ))
        except Exception:
            continue

    return result


def _extrair_local(ad: dict) -> str:
    """Tenta extrair localização de diferentes estruturas do JSON da OLX."""
    # Tenta campo direto
    local = ad.get("location") or ad.get("municipality") or ""
    if isinstance(local, dict):
        local = local.get("name") or local.get("label") or ""
    if local:
        return str(local)

    # Tenta dentro de 'address'
    addr = ad.get("address") or {}
    if isinstance(addr, dict):
        return addr.get("city") or addr.get("neighbourhood") or "—"

    return "—"


def _deep_get(d: dict, *keys):
    """Navega em um dict aninhado com segurança."""
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _parse_preco(raw) -> float:
    """Converte preço de qualquer formato para float."""
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        # Remove "R$", pontos de milhar e troca vírgula por ponto
        limpo = re.sub(r"[R$\s]", "", raw).replace(".", "").replace(",", ".")
        try:
            return float(limpo.split()[0])
        except (ValueError, IndexError):
            return 0.0
    return 0.0


def _extrair_json_ld(html: str) -> list[Anuncio]:
    """
    Fallback 1: extrai do JSON-LD (application/ld+json).
    Presente em algumas versões do OLX como dados estruturados para SEO.
    """
    result = []
    for bloco in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, re.DOTALL
    ):
        try:
            data = json.loads(bloco.group(1))
            items = data if isinstance(data, list) else data.get("itemListElement", [])
            for item in items:
                obj = item.get("item", item)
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
    """
    Fallback 2: parse direto do HTML (BeautifulSoup).
    Último recurso — frágil, pode quebrar se o OLX mudar o layout.
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    result = []

    cards = (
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
    """
    Busca anúncios da OLX com curl_cffi (fingerprint Chrome real).
    Estratégia em camadas:
      1. __NEXT_DATA__ JSON  → mais confiável, estruturado
      2. JSON-LD             → fallback para SEO structured data
      3. Parse HTML          → último recurso

    Retry com backoff exponencial em 403/429.
    """
    global _session

    url = f"{BASE_URL_OLX}?q={query}"

    for tentativa in range(1, 4):
        try:
            resp = _session.get(
                url,
                headers={"Referer": BASE_URL_OLX},
                timeout=20,
            )

            if resp.status_code == 403:
                espera = (2 ** tentativa) * random.uniform(7, 10)
                log.warning(f"403 tentativa {tentativa}/3 — aguardando {espera:.0f}s")
                time.sleep(espera)
                # Na segunda tentativa, recria a sessão com outro fingerprint Chrome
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
            break  # sucesso

        except Exception as e:
            if tentativa == 3:
                log.warning(f"Falha após 3 tentativas: {url} — {e}")
                return []
            time.sleep(tentativa * 5)
            continue
    else:
        log.warning(f"OLX bloqueou após todas as tentativas: {query}")
        return []

    html = resp.text

    # Tenta extrair em ordem de confiabilidade
    anuncios = _extrair_next_data(html)

    if not anuncios:
        log.debug("   __NEXT_DATA__ vazio, tentando JSON-LD...")
        anuncios = _extrair_json_ld(html)

    if not anuncios:
        log.debug("   JSON-LD vazio, tentando parse HTML...")
        anuncios = _extrair_html_fallback(html)

    return anuncios


# ── Classificação ─────────────────────────────

def classificar(anuncio: Anuncio) -> str | None:
    titulo_lower = anuncio.titulo.lower()
    for produto, limite in ALERTAS_ESPECIAIS.items():
        if produto in titulo_lower and anuncio.preco < limite:
            return f"🚨 ALERTA ESPECIAL — abaixo de R${limite:,.0f}"
    return None


# ── Telegram ─────────────────────────────────

def _post_telegram(payload: dict) -> dict | None:
    """Envia qualquer request para a API do Telegram."""
    import requests as std_requests  # requests normal para o Telegram (não precisa de fingerprint)
    try:
        resp = std_requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{payload.pop('_method')}",
            json=payload,
            timeout=10,
        )
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        log.error(f"Erro Telegram: {e}")
    return None


def enviar_telegram(mensagem: str) -> bool:
    result = _post_telegram({
        "_method": "sendMessage",
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    })
    return result is not None


def _enviar_e_obter_id(mensagem: str) -> int | None:
    result = _post_telegram({
        "_method": "sendMessage",
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
        "parse_mode": "HTML",
    })
    if result:
        return result.get("result", {}).get("message_id")
    return None


def _editar_telegram(message_id: int, mensagem: str) -> bool:
    result = _post_telegram({
        "_method": "editMessageText",
        "chat_id": TELEGRAM_CHAT_ID,
        "message_id": message_id,
        "text": mensagem,
        "parse_mode": "HTML",
    })
    return result is not None


def atualizar_status(mensagem: str):
    global _status_message_id
    if _status_message_id is None:
        _status_message_id = _enviar_e_obter_id(mensagem)
    else:
        ok = _editar_telegram(_status_message_id, mensagem)
        if not ok:
            _status_message_id = _enviar_e_obter_id(mensagem)


def formatar_anuncio(anuncio: Anuncio, busca: dict, alerta_especial: str | None) -> str:
    cabecalho = alerta_especial if alerta_especial else "📦 Novo anúncio"
    return (
        f"{cabecalho}\n\n"
        f"<b>{anuncio.titulo}</b>\n\n"
        f"💰 <b>R$ {anuncio.preco:,.2f}</b>\n"
        f"📍 {anuncio.local}\n"
        f"🔍 Busca: {busca['nome']}\n\n"
        f"🔗 <a href='{anuncio.url}'>Ver anúncio na OLX</a>"
    )


# ── Ciclo principal ───────────────────────────

def verificar_tudo():
    global _session

    vistos = carregar_vistos()
    stats  = carregar_stats()
    stats["total_scans"] += 1
    novos_total = 0
    total       = len(SEARCHES)
    hora_inicio = datetime.now().strftime("%H:%M:%S")

    log.info(f"▶  Scan #{stats['total_scans']} — {hora_inicio} | {total} buscas")
    log.info("   🍪 Iniciando sessão com fingerprint Chrome...")
    _session = criar_sessao()

    atualizar_status(
        f"🔄 <b>Buscando anúncios...</b>\n"
        f"📍 Região: Vale do Paraíba (DDD 012)\n"
        f"⏳ 0 de {total} buscas concluídas\n"
        f"🕐 Iniciado às {hora_inicio}"
    )

    for i, busca in enumerate(SEARCHES, 1):
        log.info(f"   [{i}/{total}] 🔍 {busca['nome']}")

        atualizar_status(
            f"🔄 <b>Buscando anúncios...</b>\n"
            f"📍 Região: Vale do Paraíba (DDD 012)\n"
            f"⏳ {i - 1} de {total} — procurando: <b>{busca['nome']}</b>\n"
            f"🔔 {novos_total} novos encontrados até agora"
        )

        anuncios = scrape_olx(busca["query"])
        novos    = [a for a in anuncios if a.id not in vistos]
        log.info(f"         → {len(anuncios)} encontrados, {len(novos)} novos")

        for anuncio in novos:
            vistos.add(anuncio.id)
            alerta_especial = classificar(anuncio)
            msg = formatar_anuncio(anuncio, busca, alerta_especial)
            ok  = enviar_telegram(msg)

            if alerta_especial:
                log.info(f"         🚨 ESPECIAL: {anuncio.titulo[:45]} — R${anuncio.preco:,.0f}")
            else:
                log.info(f"         📦 Novo: {anuncio.titulo[:45]} — R${anuncio.preco:,.0f}")

            if ok:
                stats["total_alertas"] += 1
            novos_total += 1

        if i < total:
            espera = DELAY_ENTRE_BUSCAS + random.uniform(0, 5)
            log.info(f"         ⏳ Aguardando {espera:.0f}s...")
            time.sleep(espera)

    atualizar_status(
        f"⏸️ <b>Aguardando próximo ciclo...</b>\n"
        f"📍 Região: Vale do Paraíba (DDD 012)\n"
        f"🔔 {novos_total} novos anúncios neste ciclo\n"
        f"📊 Total histórico: {stats['total_alertas']} alertas\n"
        f"🔁 Próxima busca em {INTERVALO_MINUTOS} min (scan #{stats['total_scans'] + 1})"
    )

    salvar_vistos(vistos)
    salvar_stats(stats)
    log.info(f"✅ Scan concluído — {novos_total} novos | Histórico: {stats['total_alertas']}\n")


def status_diario():
    stats = carregar_stats()
    msg = (
        f"📊 <b>Resumo diário — GameFlip Monitor</b>\n\n"
        f"🔄 Scans realizados: {stats['total_scans']}\n"
        f"🔔 Anúncios enviados: {stats['total_alertas']}\n"
        f"🕐 Monitorando desde: {stats['inicio'][:10]}\n"
        f"📍 Região: Vale do Paraíba (DDD 012)\n\n"
        f"<b>Buscas ativas ({len(SEARCHES)}):</b>\n"
        + "\n".join(f"• {b['nome']}" for b in SEARCHES)
    )
    enviar_telegram(msg)


# ── Entry point ───────────────────────────────

if __name__ == "__main__":
    log.info("=" * 60)
    log.info("  🕹️  GameFlip Monitor v2 — iniciando...")
    log.info(f"  Intervalo entre ciclos : {INTERVALO_MINUTOS} min")
    log.info(f"  Delay entre buscas     : {DELAY_ENTRE_BUSCAS}s")
    log.info(f"  Buscas configuradas    : {len(SEARCHES)}")
    log.info(f"  Região                 : Vale do Paraíba (DDD 012)")
    log.info(f"  Motor HTTP             : curl_cffi (Chrome TLS fingerprint)")
    log.info("=" * 60)

    verificar_tudo()

    schedule.every(INTERVALO_MINUTOS).minutes.do(verificar_tudo)
    schedule.every().day.at("08:00").do(status_diario)

    log.info(f"⏱  Próximo ciclo em {INTERVALO_MINUTOS} minutos. Ctrl+C para parar.\n")

    while True:
        schedule.run_pending()
        time.sleep(30)