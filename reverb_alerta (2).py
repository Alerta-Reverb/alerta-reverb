#!/usr/bin/env python3
"""
Alerta de Reverb -> Telegram
Revisa Reverb.com y te manda un mensaje de Telegram cuando aparece
una publicación nueva que cumple tus criterios (o cuando una que ya
viste baja de precio).

Solo usa la librería estándar de Python: no hay que instalar nada.
"""

import configparser
import json
import os
import re
import sys
import urllib.error
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# =====================================================================
#  Tus alertas se configuran en el archivo  busquedas.ini
#  (no hace falta tocar este archivo).
# =====================================================================

# Máximo de avisos en la primera revisión (para no llenarte el celular)
MAX_AVISOS_PRIMERA_VEZ = 8
# Páginas de resultados a revisar (50 publicaciones por página)
PAGINAS = 3
# Revisiones fallidas seguidas antes de avisarte que algo anda mal
ERRORES_ANTES_DE_AVISAR = 6

# =====================================================================
#  De acá para abajo no hace falta tocar nada.
# =====================================================================

CARPETA = os.path.dirname(os.path.abspath(__file__))
ARCHIVO_ESTADO = os.path.join(CARPETA, "estado.json")
ARCHIVO_BUSQUEDAS = os.path.join(CARPETA, "busquedas.ini")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
REVERB_TOKEN = os.environ.get("REVERB_TOKEN", "").strip()  # opcional


# ---------------------------------------------------------------- búsquedas
def _lista(valor):
    return [x.strip().lower() for x in (valor or "").split(",") if x.strip()]


def _numero(valor):
    valor = re.sub(r"[^\d.]", "", valor or "")
    return float(valor) if valor else None


def cargar_busquedas():
    """Lee busquedas.ini y devuelve la lista de alertas activas (y los errores encontrados)."""
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    with open(ARCHIVO_BUSQUEDAS, encoding="utf-8") as f:
        cp.read_file(f)

    busquedas, problemas = [], []
    for nombre in cp.sections():
        s = cp[nombre]
        if s.get("activa", "si").strip().lower() in ("no", "n", "false", "0"):
            continue
        texto = s.get("buscar", "").strip()
        if not texto:
            problemas.append(f"«{nombre}»: falta la línea  buscar = …")
            continue

        anio_min = anio_max = None
        anios = s.get("años", s.get("anios", "")).strip()
        if anios:
            nums = [int(n) for n in re.findall(r"\d{4}", anios)]
            if nums:
                anio_min, anio_max = min(nums), max(nums)
            else:
                problemas.append(f"«{nombre}»: no entendí los años «{anios}» (ej: 2020-2025)")

        precio_max = _numero(s.get("precio_max", ""))
        tolerancia = _numero(s.get("tolerancia", "")) or precio_max
        if precio_max and tolerancia < precio_max:
            tolerancia = precio_max

        busquedas.append({
            "nombre": nombre,
            "texto": texto,
            "marca": s.get("marca", "").strip().lower(),
            "modelo_debe_tener": _lista(s.get("debe_tener")),
            "color_debe_tener": _lista(s.get("color")),
            "excluir": _lista(s.get("excluir")),
            "anio_min": anio_min,
            "anio_max": anio_max,
            "precio_max": precio_max,
            "precio_tolerancia": tolerancia,
            "acepta_ofertas": s.get("acepta_ofertas", "").strip().lower() in ("si", "sí", "s", "yes", "true", "1"),
        })
    return busquedas, problemas


# ---------------------------------------------------------------- estado
def cargar_estado():
    try:
        with open(ARCHIVO_ESTADO, encoding="utf-8") as f:
            estado = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        estado = {}
    estado.setdefault("vistos", {})
    estado.setdefault("iniciadas", [])
    estado.setdefault("errores_seguidos", 0)
    estado.setdefault("aviso_error_enviado", False)
    return estado


def guardar_estado(estado):
    # La fecha cambia una vez por día: mantiene el proyecto "activo" en GitHub
    estado["ultima_revision_dia"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with open(ARCHIVO_ESTADO, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


# ---------------------------------------------------------------- http
def pedir_json(url, headers=None, datos=None, timeout=30, intentos=3):
    """Hace el pedido y reintenta si hay un corte momentáneo de conexión."""
    for i in range(intentos):
        try:
            return _pedir_json(url, headers, datos, timeout)
        except urllib.error.HTTPError:
            raise  # errores con respuesta (ej. 429) se manejan aparte
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            if i == intentos - 1:
                raise
            print(f"  (corte de conexión: {e} — reintento en 5 s)")
            time.sleep(5)


def _pedir_json(url, headers=None, datos=None, timeout=30):
    cuerpo = None
    if datos is not None:
        cuerpo = json.dumps(datos).encode("utf-8")
        headers = dict(headers or {}, **{"Content-Type": "application/json"})
    req = urllib.request.Request(url, data=cuerpo, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- telegram
def telegram(metodo, datos):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{metodo}"
    for intento in range(4):
        try:
            resp = pedir_json(url, datos=datos)
            if metodo.startswith("send"):
                time.sleep(1.1)  # Telegram permite ~1 mensaje por segundo al mismo chat
            return resp
        except urllib.error.HTTPError as e:
            if e.code == 429 and intento < 3:  # demasiados mensajes: esperar y reintentar
                try:
                    espera = json.loads(e.read().decode("utf-8"))["parameters"]["retry_after"]
                except Exception:
                    espera = 5
                time.sleep(min(int(espera) + 1, 60))
                continue
            raise


def obtener_chat_id(estado):
    """Usa el secreto si existe; si no, lo descubre del último mensaje enviado al bot."""
    if TELEGRAM_CHAT_ID:
        return TELEGRAM_CHAT_ID
    if estado.get("chat_id"):
        return estado["chat_id"]
    resp = telegram("getUpdates", {})
    for upd in reversed(resp.get("result", [])):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat", {})
        if chat.get("id"):
            estado["chat_id"] = chat["id"]
            return chat["id"]
    return None


def enviar_texto(chat_id, texto):
    telegram("sendMessage", {
        "chat_id": chat_id, "text": texto,
        "parse_mode": "HTML", "disable_web_page_preview": False,
    })


def enviar_aviso(chat_id, texto, foto):
    if foto:
        try:
            telegram("sendPhoto", {
                "chat_id": chat_id, "photo": foto,
                "caption": texto[:1024], "parse_mode": "HTML",
            })
            return
        except Exception as e:  # si falla la foto, mandamos solo texto
            print(f"  (no se pudo mandar la foto: {e})")
    try:
        enviar_texto(chat_id, texto)
    except Exception as e:
        print(f"  (no se pudo mandar el aviso: {e})")


# ---------------------------------------------------------------- reverb
def buscar_en_reverb(b):
    headers = {
        "Accept": "application/hal+json",
        "Accept-Version": "3.0",
        "Accept-Language": "en",
        "X-Display-Currency": "USD",
        "User-Agent": "alerta-personal-reverb/1.0",
    }
    if REVERB_TOKEN:
        headers["Authorization"] = f"Bearer {REVERB_TOKEN}"

    resultados = []
    for pagina in range(1, PAGINAS + 1):
        params = {"query": b["texto"], "per_page": 50, "page": pagina, "sort": "published_at|desc"}
        if b["precio_tolerancia"]:
            params["price_max"] = int(b["precio_tolerancia"])
        if b["anio_min"]:
            params["year_min"] = b["anio_min"]
            params["year_max"] = b["anio_max"]
        url = "https://api.reverb.com/api/listings?" + urllib.parse.urlencode(params)
        datos = pedir_json(url, headers=headers)
        listado = datos.get("listings", [])
        resultados.extend(listado)
        if len(listado) < 50:
            break
    return resultados


def precio_usd(p):
    """Devuelve (monto, moneda, texto) usando el precio en USD si está disponible."""
    for clave in ("buyer_price", "price"):
        pr = p.get(clave) or {}
        if pr.get("amount") not in (None, ""):
            try:
                monto = float(str(pr["amount"]).replace(",", ""))
            except ValueError:
                continue
            moneda = pr.get("currency", "USD")
            texto = pr.get("display") or f"{moneda} {monto:,.0f}"
            return monto, moneda, texto
    return None, None, "precio no indicado"


def anio_ok(p, b):
    if not b["anio_min"]:
        return True
    numeros = [int(n) for n in re.findall(r"(?<!\d)(19\d\d|20\d\d)(?!\d)", str(p.get("year") or ""))]
    if not numeros:
        return True  # sin año informado: no la descartamos (Reverb ya filtra por año)
    return any(b["anio_min"] <= n <= b["anio_max"] for n in numeros)


def cumple(p, b):
    marca = str(p.get("make") or "").lower()
    titulo = str(p.get("title") or "").lower()
    modelo = str(p.get("model") or "").lower()
    color = str(p.get("finish") or "").lower()
    todo = " ".join([marca, titulo, modelo, color])

    if b.get("marca") and b["marca"] not in marca and b["marca"] not in titulo:
        return False
    if not all(m in (titulo + " " + modelo) for m in b.get("modelo_debe_tener", [])):
        return False
    if b.get("color_debe_tener") and not any(c in (color + " " + titulo) for c in b["color_debe_tener"]):
        return False
    if any(x in todo for x in b.get("excluir", [])):
        return False
    if not anio_ok(p, b):
        return False
    if b.get("acepta_ofertas") and p.get("offers_enabled") is False:
        return False
    monto, moneda, _ = precio_usd(p)
    if b["precio_tolerancia"] and monto is not None and moneda == "USD" and monto > b["precio_tolerancia"]:
        return False
    return True


def foto_de(p):
    fotos = p.get("photos") or []
    if fotos:
        links = fotos[0].get("_links", {})
        for tam in ("large_crop", "full", "small_crop", "thumbnail"):
            href = (links.get(tam) or {}).get("href")
            if href:
                return href
    return None


def link_de(p):
    href = ((p.get("_links") or {}).get("web") or {}).get("href")
    return href or f"https://reverb.com/item/{p.get('id')}"


def esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def armar_texto(p, b, encabezado):
    monto, moneda, precio_txt = precio_usd(p)
    if not b["precio_max"]:
        etiqueta = ""
    elif monto is not None and moneda == "USD" and monto <= b["precio_max"]:
        etiqueta = "✅ Dentro de tu tope"
    elif monto is not None and moneda == "USD":
        etiqueta = f"⚠️ USD {monto - b['precio_max']:,.0f} arriba de tu tope (se puede ofertar)"
    else:
        etiqueta = "ℹ️ Revisá el precio"
    cond = (p.get("condition") or {}).get("display_name", "")
    lineas = [
        f"<b>{encabezado}</b>",
        f"🎸 {esc(p.get('title', 'Sin título'))}",
        f"💵 {esc(precio_txt)}" + (f" — {etiqueta}" if etiqueta else ""),
    ]
    detalles = " · ".join(x for x in [
        str(p.get("year") or ""), esc(p.get("finish") or ""), esc(cond)
    ] if x)
    if detalles:
        lineas.append(f"📋 {detalles}")
    if p.get("offers_enabled") is True:
        lineas.append("💬 Acepta ofertas")
    lineas.append(f"🔗 {link_de(p)}")
    return "\n".join(lineas)


# ---------------------------------------------------------------- principal
def main():
    if not TELEGRAM_TOKEN:
        print("Falta el secreto TELEGRAM_TOKEN.")
        sys.exit(1)

    estado = cargar_estado()
    chat_id = obtener_chat_id(estado)
    if not chat_id:
        print("No encontré tu chat. Mandale cualquier mensaje a tu bot en Telegram y volvé a ejecutar.")
        guardar_estado(estado)
        sys.exit(1)

    try:
        busquedas, problemas = cargar_busquedas()
    except Exception as e:
        busquedas, problemas = [], [f"No pude leer busquedas.ini: {e}"]
    firma = " | ".join(problemas)
    if problemas and estado.get("problemas_avisados") != firma:
        enviar_texto(chat_id, "⚠️ Hay algo para corregir en busquedas.ini:\n" +
                     "\n".join("• " + esc(p) for p in problemas))
    estado["problemas_avisados"] = firma

    hubo_error = False
    for b in busquedas:
        nombre = b["nombre"]
        primera_vez = nombre not in estado["iniciadas"]
        try:
            publicaciones = buscar_en_reverb(b)
        except Exception as e:
            hubo_error = True
            print(f"[{nombre}] Error consultando Reverb: {e}")
            continue

        coinciden = [p for p in publicaciones if cumple(p, b)]
        print(f"[{nombre}] {len(publicaciones)} resultados, {len(coinciden)} cumplen los criterios.")

        if primera_vez:
            if coinciden:
                enviar_texto(chat_id, f"👋 Empecé a vigilar <b>{esc(nombre)}</b>.\n"
                                      f"Esto es lo que hay publicado ahora ({len(coinciden)}):")
            else:
                enviar_texto(chat_id, f"👋 Empecé a vigilar <b>{esc(nombre)}</b>.\n"
                                      "Ahora no hay ninguna publicada. Te aviso apenas aparezca.")

        enviados = 0
        for p in coinciden:
            clave = f"{nombre}::{p.get('id')}"
            monto, _, _ = precio_usd(p)
            ya_vista = clave in estado["vistos"]
            anterior = estado["vistos"].get(clave)

            if not ya_vista:
                if not primera_vez or enviados < MAX_AVISOS_PRIMERA_VEZ:
                    enc = (f"Publicada actualmente · {esc(nombre)}" if primera_vez
                           else f"🔔 ¡NUEVA! · {esc(nombre)}")
                    enviar_aviso(chat_id, armar_texto(p, b, enc), foto_de(p))
                    enviados += 1
            elif monto is not None and anterior is not None and monto < anterior - 1:
                enc = f"📉 BAJÓ DE PRECIO (antes USD {anterior:,.0f}) · {esc(nombre)}"
                enviar_aviso(chat_id, armar_texto(p, b, enc), foto_de(p))

            estado["vistos"][clave] = monto

        if primera_vez:
            if len(coinciden) > enviados:
                enviar_texto(chat_id, f"(…y {len(coinciden) - enviados} más. "
                                      "De ahora en adelante solo te aviso las nuevas.)")
            estado["iniciadas"].append(nombre)
        guardar_estado(estado)  # guardar después de cada búsqueda

    # Aviso si Reverb no responde durante un rato
    if hubo_error:
        estado["errores_seguidos"] += 1
        if estado["errores_seguidos"] >= ERRORES_ANTES_DE_AVISAR and not estado["aviso_error_enviado"]:
            enviar_texto(chat_id, "⚠️ Hace un rato que no puedo conectarme a Reverb. "
                                  "Sigo intentando y te aviso cuando vuelva.")
            estado["aviso_error_enviado"] = True
    else:
        if estado["aviso_error_enviado"]:
            enviar_texto(chat_id, "✅ Volví a conectarme con Reverb. Sigo vigilando.")
        estado["errores_seguidos"] = 0
        estado["aviso_error_enviado"] = False

    guardar_estado(estado)


if __name__ == "__main__":
    main()
