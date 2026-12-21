import os
import re
import sys
import json
import time
import hashlib
import asyncio
import logging
import traceback
import subprocess
import zipfile
import ctypes
import threading
import urllib.request
from datetime import datetime, timedelta
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from dotenv import load_dotenv
from playwright.async_api import async_playwright

BOT_VERSION = "2026.12.21-2"
URL_BOT_ACTUALIZACION = (
    os.getenv(
        "BOT_UPDATE_URL",
        "https://raw.githubusercontent.com/CUFSMITH/PORTALSOVICH/main/bot/server_bot.py",
    ).strip()
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "bot_log.txt")
PERFIL_EDGE = os.path.join(BASE_DIR, "perfil_edge_interbanking")
CARPETA_COMPROBANTES = os.path.join(BASE_DIR, "comprobantes")
CARPETA_DESCARGAS_TMP = os.path.join(BASE_DIR, "_tmp_descargas")
os.makedirs(CARPETA_DESCARGAS_TMP, exist_ok=True)
for _f in os.listdir(CARPETA_DESCARGAS_TMP):
    try:
        os.remove(os.path.join(CARPETA_DESCARGAS_TMP, _f))
    except Exception:
        pass
SCREENSHOT_ERROR = os.path.join(BASE_DIR, "ultimo_error.png")
SALDOS_CACHE_FILE = os.path.join(BASE_DIR, "saldos_cache.json")
os.makedirs(CARPETA_COMPROBANTES, exist_ok=True)


class SafeLogStream:
    """Evita crashes cuando se ejecuta con pythonw.exe (donde stdout/stderr son None) o cp1252."""
    def __init__(self, filepath: str):
        self.filepath = filepath

    def write(self, data: str) -> int:
        if not data:
            return 0
        try:
            with open(self.filepath, "a", encoding="utf-8", errors="replace") as f:
                f.write(data)
        except Exception:
            pass
        return len(data)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


if sys.stdout is None:
    sys.stdout = SafeLogStream(LOG_FILE)
else:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

if sys.stderr is None:
    sys.stderr = SafeLogStream(LOG_FILE)
else:
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger("bot_interbanking")

load_dotenv(os.path.join(BASE_DIR, ".env"))

IB_CUIL = (
    os.getenv("IB_CUIT")
    or os.getenv("IB_CUIL")
    or os.getenv("INTERBANKING_CUIL")
    or os.getenv("INTERBANKING_CUIT")
    or ""
).strip()
IB_USUARIO = (os.getenv("IB_USUARIO") or os.getenv("INTERBANKING_USUARIO") or "").strip()
IB_PASSWORD = (os.getenv("IB_PASSWORD") or os.getenv("INTERBANKING_PASSWORD") or "").strip()


IB_CONFIG_PATH = os.path.join(BASE_DIR, "interbanking_config.json")


def _ib_leer_config() -> dict:
    try:
        with open(IB_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _ib_credenciales() -> tuple[str, str, str]:
    cfg = _ib_leer_config()
    cuil = (cfg.get("cuil") or IB_CUIL or "").strip()
    usuario = (cfg.get("usuario") or IB_USUARIO or "").strip()
    password = (cfg.get("password") or IB_PASSWORD or "").strip()
    return cuil, usuario, password

GALICIA_USUARIO = (os.getenv("GALICIA_USUARIO") or os.getenv("BG_USUARIO") or "").strip()
GALICIA_PASSWORD = (
    os.getenv("GALICIA_PASSWORD")
    or os.getenv("GALICIA_CLAVE")
    or os.getenv("BG_PASSWORD")
    or ""
).strip()
PERFIL_EDGE_GALICIA = os.path.join(BASE_DIR, "perfil_edge_galicia")

TELEGRAM_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
try:
    UMBRAL_MINIMO = float(os.getenv("UMBRAL_MINIMO", "250000") or "250000")
except Exception:
    UMBRAL_MINIMO = 250000.0

CUENTAS_BNA = {
    "00160740005133": {"banco": "BNA", "apodo": "5133"},
    "00160740022944": {"banco": "BNA", "apodo": "22944"},
    "24003560061558": {"banco": "BNA", "apodo": "61558"},
    "00160740029492": {"banco": "BNA", "apodo": "29492"},
}

URL_LOGIN = (os.getenv("INTERBANKING_URL") or "https://web.interbanking.com.ar").strip()
URL_DESTINO_SIB1 = (
    "https://sib1.interbanking.com.ar/loginSso.do"
    "?redirect=menuSelection.do%3FmenuRoot%3Dinfrep.tef"
    "%26menuSelection%3Dinfrep%7Cinfrep.tef%7Cinfrep.tef.clientes"
)
URL_GALICIA_BASE = "https://empresas.bancogalicia.com.ar/"
URL_GALICIA_LOGIN = "https://empresas.bancogalicia.com.ar/login"
URL_GALICIA_HISTORIAL_PAGOS = "https://empresas.bancogalicia.com.ar/pagos/pagos-masivos/historial-pagos/pagos"
URL_GALICIA_CUENTAS = "https://empresas.bancogalicia.com.ar/cuentas"

# Siempre 100% en segundo plano (invisible), salvo que se fuerce BOT_DEBUG_VISIBLE=true para diagnóstico
BOT_HEADLESS = os.getenv("BOT_DEBUG_VISIBLE", "false").strip().lower() not in ("true", "1", "yes")

USER_AGENT_EDGE = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)

app = FastAPI()


@app.middleware("http")
async def cors_and_private_network_middleware(request: Request, call_next):
    """
    Agrega CORS y Access-Control-Allow-Private-Network: true en TODAS las respuestas
    (incluidos preflights OPTIONS y errores 500), indispensable para que Chrome/Edge
    permitan llamadas desde https://cufsmith.github.io hacia http://127.0.0.1:5000.
    """
    origin = request.headers.get("origin") or "*"
    if request.method == "OPTIONS":
        response = Response(status_code=200)
    else:
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.error("Error no controlado en %s: %s\n%s", request.url.path, exc, traceback.format_exc())
            response = JSONResponse(
                status_code=500,
                content={"detail": f"Error interno del bot: {str(exc)}"},
            )

    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = request.headers.get(
        "access-control-request-headers", "Content-Type, Authorization"
    )
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    if origin != "*":
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


estado_global = {
    "solicitando_token": False,
    "token_ingresado": None,
    "cancelar_proceso": False,
    "proceso_activo": False,
    "estado_texto": "Listo",
    "progreso": 0,
}

proceso_lock = asyncio.Lock()
tarea_activa: Optional[asyncio.Task] = None
tarea_activa_inicio: float = 0.0


def registrar_inicio_tarea_activa() -> None:
    global tarea_activa, tarea_activa_inicio
    tarea_activa = asyncio.current_task()
    tarea_activa_inicio = time.time()


def limpiar_tarea_activa() -> None:
    global tarea_activa, tarea_activa_inicio
    if tarea_activa is asyncio.current_task():
        tarea_activa = None
        tarea_activa_inicio = 0.0


async def _abortar_tarea_activa(motivo: str = "Cancelación solicitada") -> bool:
    """Interrumpe de inmediato cualquier await de Playwright de la tarea en curso y libera proceso_lock."""
    global tarea_activa, estado_global
    estado_global["cancelar_proceso"] = True
    estado_global["solicitando_token"] = False
    estado_global["token_ingresado"] = None
    estado_global["estado_texto"] = motivo
    t = tarea_activa
    if t is not None and not t.done():
        t.cancel()
        for _ in range(25):
            if not proceso_lock.locked() or t.done():
                break
            await asyncio.sleep(0.08)
        return True
    return False


async def asegurar_bot_libre(mensaje_ocupado: str, forzar: bool = False) -> None:
    """
    Si el lock quedó retenido por una tarea ya cancelada, colgada (>130s) o si se pidió forzar,
    la aborta automáticamente en vez de bloquear al usuario con HTTP 409.
    """
    if not proceso_lock.locked():
        return
    colgada = tarea_activa_inicio > 0 and (time.time() - tarea_activa_inicio) > 130.0
    if forzar or estado_global.get("cancelar_proceso") or colgada or (tarea_activa is not None and tarea_activa.done()):
        logger.warning(
            "Liberando tarea previa bloqueada (forzar=%s, cancelada=%s, colgada=%s)...",
            forzar,
            estado_global.get("cancelar_proceso"),
            colgada,
        )
        await _abortar_tarea_activa("Liberando tarea anterior...")
        if proceso_lock.locked() and "gestor_sesiones" in globals():
            try:
                await gestor_sesiones.cerrar_solo_contextos_fondo()
            except Exception:
                pass
            await asyncio.sleep(0.3)
    if proceso_lock.locked():
        raise HTTPException(status_code=409, detail=mensaje_ocupado)


async def navegar_rapido(page, url: str, timeout_ms: int = 35000) -> None:
    """
    Navega usando wait_until='domcontentloaded' para no quedarse colgado 60s esperando
    scripts analíticos o sub-frames lentos de Interbanking / Galicia.
    """
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except asyncio.CancelledError:
        raise
    except Exception as nav_exc:
        if "timeout" in str(nav_exc).lower():
            logger.warning("goto domcontentloaded tardó >%dms en %s; continuando inspección DOM.", timeout_ms, url[:65])
        else:
            raise


def actualizar_estado(texto: str, progreso: Optional[int] = None) -> None:
    estado_global["estado_texto"] = texto
    if progreso is not None:
        estado_global["progreso"] = progreso
    logger.info("[%s%%] %s", estado_global["progreso"], texto)


class ComprobanteRequest(BaseModel):
    lote: str
    fecha: str
    cuit: str
    beneficiario: str = ""
    cuenta: str = ""
    importe: str = ""
    banco: str = ""
    odoo_pago_id: Optional[int] = None


class TokenSubmitRequest(BaseModel):
    token: str


def limpiar_nombre_archivo(texto: str) -> str:
    limpio = re.sub(r'[\\/*?:"<>|]', "", texto or "")
    return re.sub(r"\s+", " ", limpio).strip()


def _traer_explorador_al_frente_win(nombre_carpeta: str) -> None:
    """Busca la ventana del Explorador de Windows abierta para la carpeta y la trae al primer plano."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        SW_SHOW = 5
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        objetivo = (nombre_carpeta or "comprobantes").lower()

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def buscar_hwnd():
            encontrado = []

            def cb(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, cls_buf, 128)
                if cls_buf.value != "CabinetWClass":
                    return True
                title_buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, title_buf, 512)
                if objetivo in title_buf.value.lower():
                    encontrado.append(hwnd)
                    return False
                return True

            user32.EnumWindows(WNDENUMPROC(cb), 0)
            return encontrado[0] if encontrado else None

        hwnd = None
        for _ in range(12):
            time.sleep(0.2)
            hwnd = buscar_hwnd()
            if hwnd:
                break

        if not hwnd:
            return

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)

        # Traer al frente de manera emergente incluso si el foco está en el navegador
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    except Exception as e:
        logger.debug("No se pudo enfocar el Explorador: %s", e)


def abrir_ubicacion_archivo(ruta_archivo: str) -> None:
    ruta_norm = os.path.normpath(os.path.abspath(ruta_archivo)) if ruta_archivo else CARPETA_COMPROBANTES
    carpeta_objetivo = (
        os.path.dirname(ruta_norm)
        if os.path.isfile(ruta_norm)
        else (ruta_norm if os.path.isdir(ruta_norm) else CARPETA_COMPROBANTES)
    )
    if not os.path.exists(carpeta_objetivo):
        carpeta_objetivo = CARPETA_COMPROBANTES

    if sys.platform == "win32":
        try:
            # Permite que explorer.exe tome foco en primer plano
            ctypes.windll.user32.AllowSetForegroundWindow(-1)
        except Exception:
            pass

        if os.path.isfile(ruta_norm):
            # IMPORTANTE: pasar como string (no lista) para que Windows reciba /select,"ruta"
            # y no "/select,ruta" (lo cual hace que Explorer ignore la ruta y abra Documentos).
            subprocess.Popen(f'explorer.exe /select,"{ruta_norm}"')
        else:
            subprocess.Popen(f'explorer.exe "{carpeta_objetivo}"')

        nombre_carpeta = os.path.basename(carpeta_objetivo) or "comprobantes"
        threading.Thread(
            target=_traer_explorador_al_frente_win,
            args=(nombre_carpeta,),
            daemon=True,
        ).start()
    elif sys.platform == "darwin":
        if os.path.isfile(ruta_norm):
            subprocess.Popen(["open", "-R", ruta_norm])
        else:
            subprocess.Popen(["open", carpeta_objetivo])
    else:
        subprocess.Popen(["xdg-open", carpeta_objetivo])


def escribir_archivo_seguro(carpeta_destino: str, nombre_base: str, ext: str, contenido: bytes) -> str:
    """Escribe el archivo en carpeta_destino; si está bloqueado en Windows, crea sufijo _2, _3, etc."""
    if (ext or "").lower() == ".pdf" and _pdf_esta_en_blanco(contenido) and "(en blanco)" not in (nombre_base or "").lower():
        nombre_base = f"{nombre_base} (en blanco)"
    candidato = os.path.join(carpeta_destino, f"{nombre_base}{ext}")
    try:
        with open(candidato, "wb") as f:
            f.write(contenido)
        return candidato
    except PermissionError:
        for i in range(2, 100):
            alt = os.path.join(carpeta_destino, f"{nombre_base}_{i}{ext}")
            try:
                with open(alt, "wb") as f:
                    f.write(contenido)
                return alt
            except PermissionError:
                continue
        raise


def descomprimir_y_limpiar_zip(ruta_zip: str, carpeta_destino: str, base_nombre: str):
    """
    Si ruta_zip es un ZIP válido, extrae su contenido directo en carpeta_destino
    y elimina el archivo .zip original. Devuelve (nombre_mostrar, ruta_archivo_principal).
    """
    if not os.path.exists(ruta_zip):
        raise Exception("No se encontró el archivo descargado para descomprimir.")

    if zipfile.is_zipfile(ruta_zip):
        archivos_extraidos = []
        with zipfile.ZipFile(ruta_zip, "r") as zf:
            entradas = [
                info
                for info in zf.infolist()
                if not info.is_dir()
                and not info.filename.startswith("__MACOSX/")
                and os.path.basename(info.filename)
            ]

            if not entradas:
                raise Exception("El archivo ZIP descargado desde Interbanking estaba vacío.")

            if len(entradas) == 1:
                info = entradas[0]
                ext = os.path.splitext(info.filename)[1] or ".pdf"
                contenido = zf.read(info.filename)
                ruta_salida = escribir_archivo_seguro(carpeta_destino, base_nombre, ext, contenido)
                archivos_extraidos.append(ruta_salida)
            else:
                usados = set()
                for idx, info in enumerate(entradas, start=1):
                    orig = limpiar_nombre_archivo(os.path.basename(info.filename))
                    stem, ext = os.path.splitext(orig)
                    ext = ext or ".pdf"
                    nombre_stem = f"{base_nombre}_{stem}" if stem else f"{base_nombre}_{idx}"
                    if nombre_stem.lower() in usados:
                        nombre_stem = f"{nombre_stem}_{idx}"
                    usados.add(nombre_stem.lower())
                    contenido = zf.read(info.filename)
                    ruta_salida = escribir_archivo_seguro(carpeta_destino, nombre_stem, ext, contenido)
                    archivos_extraidos.append(ruta_salida)

        try:
            os.remove(ruta_zip)
            logger.info("ZIP temporal eliminado: %s", ruta_zip)
        except Exception as rm_err:
            logger.warning("No se pudo eliminar el ZIP %s: %s", ruta_zip, rm_err)

        ruta_principal = archivos_extraidos[0]
        if len(archivos_extraidos) == 1:
            nombre_mostrar = os.path.basename(ruta_principal)
        else:
            nombre_mostrar = f"{len(archivos_extraidos)} comprobantes ({os.path.basename(ruta_principal)})"
        return nombre_mostrar, os.path.abspath(ruta_principal)

    try:
        with open(ruta_zip, "rb") as f:
            cabecera = f.read(4)
        if cabecera == b"%PDF":
            with open(ruta_zip, "rb") as f_pdf:
                contenido_pdf = f_pdf.read()
            try:
                os.remove(ruta_zip)
            except Exception:
                pass
            ruta_pdf = escribir_archivo_seguro(carpeta_destino, base_nombre, ".pdf", contenido_pdf)
            return os.path.basename(ruta_pdf), os.path.abspath(ruta_pdf)
    except Exception:
        pass

    return os.path.basename(ruta_zip), os.path.abspath(ruta_zip)


async def verificar_cancelado() -> None:
    if estado_global["cancelar_proceso"]:
        raise asyncio.CancelledError("Operación cancelada por el usuario")


EDITABLE_INPUT_SELECTOR = (
    'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'
    ':not([type="submit"]):not([type="button"]):visible'
)


async def buscar_input_por_etiqueta(page, patron_regex: str):
    """Busca el input visible asociado a una etiqueta corta (evitando el panel lateral informativo)."""
    try:
        candidatos = await page.locator("label, p, span, div, h1, h2, h3, h4").filter(
            has_text=re.compile(patron_regex, re.I)
        ).all()
        for el in candidatos:
            try:
                if not await el.is_visible(timeout=150):
                    continue
                txt = re.sub(r"\s+", " ", (await el.inner_text())).strip()
                if not txt or len(txt) > 45:
                    continue
                # Si la etiqueta contiene exactamente 1 input adentro
                hijos = el.locator(EDITABLE_INPUT_SELECTOR)
                if await hijos.count() == 1:
                    inp = hijos.first
                    if await inp.is_visible(timeout=150):
                        return inp
                # Si la etiqueta es solo texto (sin inputs adentro), tomar el input inmediatamente siguiente
                if await el.locator("input").count() == 0:
                    inp = el.locator(
                        "xpath=following::input[not(@type='hidden') and not(@type='checkbox') "
                        "and not(@type='radio') and not(@type='submit') and not(@type='button')][1]"
                    )
                    if await inp.is_visible(timeout=200):
                        return inp
            except Exception:
                continue
    except Exception:
        pass
    return None


async def esta_en_pantalla_login_credenciales(page) -> bool:
    """Devuelve True si todavía se ve la pantalla de CUIL + Usuario + Clave."""
    try:
        tiene_cuil = await buscar_input_por_etiqueta(page, r"^(cuil|cuit)$") is not None
        tiene_clave = await buscar_input_por_etiqueta(page, r"^(clave|contraseña)$") is not None
        return tiene_cuil and tiene_clave
    except Exception:
        return False


async def buscar_campo_token(page):
    """
    Detecta el campo real de Token (1 input o 6 casilleros OTP).
    NUNCA confunde Usuario o Clave (que en Interbanking también son type='password') con el Token.
    """
    # 1. Selectores explícitos de Token / OTP
    selectores_token = [
        'input[placeholder*="token" i]',
        'input[placeholder*="código" i]',
        'input[placeholder*="codigo" i]',
        'input[name*="token" i]',
        'input[id*="token" i]',
        'input[id*="otp" i]',
        'input[name*="otp" i]',
        'input[autocomplete="one-time-code"]',
    ]

    for sel in selectores_token:
        loc = page.locator(sel).first
        try:
            if await loc.is_visible(timeout=300):
                return loc
        except Exception:
            continue

    # 2. Etiqueta corta de Token / Clave dinámica / Código de seguridad
    inp_etiqueta = await buscar_input_por_etiqueta(
        page, r"\btoken\b|clave dinámica|código de seguridad|código otp|ingresá.*token|ingresá.*código"
    )
    if inp_etiqueta is not None:
        return inp_etiqueta

    # 3. Si NO estamos en la pantalla de CUIL+Usuario+Clave, chequear casilleros OTP o input único de Token
    if not await esta_en_pantalla_login_credenciales(page):
        try:
            otp_boxes = await page.locator('input[maxlength="1"]:visible').all()
            if len(otp_boxes) >= 6:
                return otp_boxes[:6]
        except Exception:
            pass

        try:
            visibles = await page.locator(EDITABLE_INPUT_SELECTOR).all()
            if len(visibles) == 1:
                # Verificar en texto principal que realmente sea una pantalla de token/verificación
                cuerpo = (await page.locator("body").inner_text()).lower()
                if any(k in cuerpo for k in ("token", "soft token", "hard token", "clave dinámica", "otp")):
                    return visibles[0]
        except Exception:
            pass

    return None


async def esperar_y_completar_token(page, campo_token) -> None:
    global estado_global
    es_lista_cajas = isinstance(campo_token, list)

    if es_lista_cajas:
        logger.info("Campo Token detectado -> %d casilleros OTP individuales.", len(campo_token))
    else:
        try:
            t_name = await campo_token.get_attribute("name") or ""
            t_id = await campo_token.get_attribute("id") or ""
            t_ph = await campo_token.get_attribute("placeholder") or ""
            t_type = await campo_token.get_attribute("type") or ""
            logger.info("Campo Token detectado -> name='%s', id='%s', placeholder='%s', type='%s'", t_name, t_id, t_ph, t_type)
        except Exception:
            pass

    actualizar_estado("Interbanking solicita Token de 6 dígitos...", 45)
    estado_global["token_ingresado"] = None
    estado_global["solicitando_token"] = True

    tiempo_inicio = time.time()
    while time.time() - tiempo_inicio < 120:
        await verificar_cancelado()
        if estado_global["token_ingresado"]:
            break
        await asyncio.sleep(0.2)

    if not estado_global["token_ingresado"]:
        estado_global["solicitando_token"] = False
        raise Exception("Tiempo de espera agotado para ingresar el Token de Interbanking (120s).")

    token_limpio = str(estado_global["token_ingresado"]).strip()
    estado_global["solicitando_token"] = False
    estado_global["token_ingresado"] = None

    actualizar_estado("Cargando Token en Interbanking...", 55)
    if es_lista_cajas:
        for idx, digito in enumerate(token_limpio[: len(campo_token)]):
            caja = campo_token[idx]
            await caja.click()
            await caja.fill(digito)
            await asyncio.sleep(0.05)
    else:
        await campo_token.scroll_into_view_if_needed()
        await campo_token.click()
        await campo_token.fill("")
        await campo_token.press_sequentially(token_limpio, delay=40)
        await asyncio.sleep(0.3)

        try:
            if not await campo_token.input_value():
                await campo_token.fill(token_limpio)
        except Exception:
            pass
    await asyncio.sleep(0.4)


async def hacer_clic_boton_ingreso(page) -> bool:
    for nombre in ("Continuar", "Ingresar", "Confirmar", "Aceptar", "Validar"):
        try:
            btn = page.get_by_role("button", name=re.compile(nombre, re.I)).first
            if await btn.is_visible(timeout=1000):
                await btn.click()
                return True
        except Exception:
            continue
    return False


async def esperar_salida_pantalla_login(page, elemento_referencia, timeout_ms: int = 15000) -> None:
    """Espera a que desaparezca el formulario de login/token antes de saltar a SIB1."""
    ref = elemento_referencia[0] if isinstance(elemento_referencia, list) else elemento_referencia
    url_inicial = page.url
    try:
        await ref.wait_for(state="hidden", timeout=timeout_ms)
        await asyncio.sleep(1.5)
        return
    except Exception:
        pass
    if page.url != url_inicial:
        await asyncio.sleep(1.5)
    else:
        await asyncio.sleep(2.0)


async def manejar_pantalla_seguridad_o_login(page, token_ya_enviado: bool = False) -> bool:
    global estado_global
    await verificar_cancelado()

    # 1. Pantalla intermedia "Por razones de seguridad / Ingresar Nuevamente"
    try:
        btn_reingreso = page.locator("a.buttonOK").first
        if await btn_reingreso.is_visible(timeout=1800):
            actualizar_estado("Reingresando sesión de seguridad...", 20)
            await btn_reingreso.click()
            await asyncio.sleep(2.5)
    except Exception:
        pass

    token_enviado_ahora = False

    # 2. Paso 1 del Login: CUIL + Usuario + Clave (ojo: en Interbanking Usuario y Clave son ambos type="password")
    try:
        inp_cuil = await buscar_input_por_etiqueta(page, r"^(cuil|cuit)$")
        inp_usuario = await buscar_input_por_etiqueta(page, r"^usuario$")
        inp_clave = await buscar_input_por_etiqueta(page, r"^(clave|contraseña)$")

        # Respaldo posicional si la pantalla tiene los 3 inputs visibles sin etiquetas detectadas
        if inp_cuil is None and inp_usuario is None and inp_clave is None:
            boton_continuar_tmp = page.get_by_role("button", name=re.compile(r"Continuar|Ingresar", re.I)).first
            if await boton_continuar_tmp.is_visible(timeout=1500):
                visibles = await page.locator(EDITABLE_INPUT_SELECTOR).all()
                if len(visibles) == 3 and await buscar_campo_token(page) is None:
                    inp_cuil, inp_usuario, inp_clave = visibles[0], visibles[1], visibles[2]

        if inp_cuil is not None or inp_usuario is not None or inp_clave is not None:
            actualizar_estado("Completando CUIL, Usuario y Clave en Interbanking...", 30)
            logger.info(
                "Formulario credenciales detectado -> cuil=%s, usuario=%s, clave=%s",
                inp_cuil is not None,
                inp_usuario is not None,
                inp_clave is not None,
            )

            ib_cuil, ib_usr, ib_pwd = _ib_credenciales()
            if inp_cuil is not None and ib_cuil:
                await inp_cuil.click()
                await inp_cuil.fill(ib_cuil)
            if inp_usuario is not None and ib_usr:
                await inp_usuario.click()
                await inp_usuario.fill(ib_usr)
            if inp_clave is not None and ib_pwd:
                await inp_clave.click()
                await inp_clave.fill(ib_pwd)

            await asyncio.sleep(0.5)

            # Si por algún motivo hubiera un campo Token ya visible en esta misma pantalla
            token_misma_pantalla = await buscar_campo_token(page)
            if token_misma_pantalla is not None:
                if token_ya_enviado:
                    try:
                        await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                    except Exception:
                        pass
                    raise Exception(
                        "Interbanking volvió a pedir el Token después de haberlo enviado. "
                        "Verificá si el código era correcto o revisá ultimo_error.png."
                    )
                await esperar_y_completar_token(page, token_misma_pantalla)
                token_enviado_ahora = True

            clic_ok = await hacer_clic_boton_ingreso(page)
            if not clic_ok and inp_clave is not None:
                await inp_clave.press("Enter")

            ref_espera = token_misma_pantalla if token_enviado_ahora else (inp_clave or inp_usuario or inp_cuil)
            actualizar_estado("Enviando credenciales a Interbanking...", 40)
            await esperar_salida_pantalla_login(page, ref_espera, timeout_ms=12000)

            if token_enviado_ahora:
                return True

        # 3. Paso 2 del Login: pantalla de Token (después de Continuar, o si cayó directo ahí)
        campo_token_post = await buscar_campo_token(page)
        if campo_token_post is not None:
            if token_ya_enviado:
                try:
                    await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                except Exception:
                    pass
                raise Exception(
                    "Interbanking volvió a pedir el Token después de haberlo enviado. "
                    "Verificá si el código era correcto o revisá ultimo_error.png."
                )
            await esperar_y_completar_token(page, campo_token_post)
            token_enviado_ahora = True
            clic_ok = await hacer_clic_boton_ingreso(page)
            if not clic_ok and not isinstance(campo_token_post, list):
                await campo_token_post.press("Enter")
            actualizar_estado("Validando Token en Interbanking...", 58)
            await esperar_salida_pantalla_login(page, campo_token_post, timeout_ms=15000)

        return token_ya_enviado or token_enviado_ahora

    except asyncio.CancelledError:
        raise
    except Exception as e:
        estado_global["solicitando_token"] = False
        logger.warning("Nota durante pantalla de login: %s", e)
        raise


async def obtener_contexto_formulario(page):
    for ctx in [page] + list(page.frames):
        try:
            if await ctx.locator('input[name="filtro.cuitCuentaCredito"]').count() > 0:
                return ctx
        except Exception:
            continue
    return page


async def esperar_formulario_sib1(page, timeout_seg: float = 10.0) -> tuple:
    """
    Espera activamente hasta timeout_seg a que cargue el frame interno de SIB1 con filtro.cuitCuentaCredito,
    o corta de inmediato si detecta pantalla de login / 'Ingresar Nuevamente'.
    Devuelve ('listo', frame) | ('login', page) | ('timeout', page).
    """
    inicio = time.time()
    while time.time() - inicio < timeout_seg:
        await verificar_cancelado()
        for ctx in [page] + list(page.frames):
            try:
                if await ctx.locator('input[name="filtro.cuitCuentaCredito"]').count() > 0:
                    return "listo", ctx
            except Exception:
                pass
            try:
                if await ctx.locator("a.buttonOK").first.is_visible():
                    return "login", page
            except Exception:
                pass
            try:
                if await ctx.get_by_role("link", name=re.compile(r"Ingresar Nuevamente", re.I)).first.is_visible():
                    return "login", page
            except Exception:
                pass

        url_low = (page.url or "").lower()
        if "cas/logout" in url_low or "www.interbanking.com.ar" in url_low:
            return "login", page
        if await esta_en_pantalla_login_credenciales(page) or (await buscar_campo_token(page) is not None):
            return "login", page

        await asyncio.sleep(0.35)
    return "timeout", page


async def aplicar_fechas_en_formulario(target, fecha_desde: str, fecha_hasta: str) -> int:
    """Aplica Fecha Desde y Hasta combinando detección por calendario y por nombres de campos."""
    return await target.evaluate(
        """
        ({ desde, hasta }) => {
            let modificados = 0;

            function setSelect(sel, valor) {
                if (!sel) return false;
                let existe = false;
                for (let opt of sel.options) {
                    if (opt.text.trim() === valor || opt.value.trim() === valor) {
                        sel.value = opt.value;
                        existe = true;
                        break;
                    }
                }
                if (!existe) {
                    const opt = new Option(valor, valor, true, true);
                    sel.add(opt);
                    sel.value = valor;
                }
                sel.dispatchEvent(new Event('input', { bubbles: true }));
                sel.dispatchEvent(new Event('change', { bubbles: true }));

                let celda = sel.closest('td') || sel.parentElement;
                if (celda) {
                    celda.querySelectorAll('input').forEach(inp => {
                        inp.value = valor;
                        inp.dispatchEvent(new Event('input', { bubbles: true }));
                        inp.dispatchEvent(new Event('change', { bubbles: true }));
                    });
                }
                modificados++;
                return true;
            }

            // 1. Estrategia por íconos de calendario
            const calImgs = Array.from(document.querySelectorAll('img')).filter(img => {
                const s = (img.src || '').toLowerCase();
                const a = (img.alt || '').toLowerCase();
                return s.includes('cal') || a.includes('cal');
            });

            if (calImgs.length >= 2) {
                const buscarSelect = (img) => {
                    let td = img.closest('td');
                    let sel = td ? td.querySelector('select') : null;
                    if (!sel && td && td.previousElementSibling) {
                        sel = td.previousElementSibling.querySelector('select');
                    }
                    return sel;
                };
                const selDesde = buscarSelect(calImgs[0]);
                const selHasta = buscarSelect(calImgs[1]);
                if (selDesde) setSelect(selDesde, desde);
                if (selHasta) setSelect(selHasta, hasta);
            }

            // 2. Respaldo por selects/inputs de fecha por nombre o texto de fila
            if (modificados === 0) {
                const selects = Array.from(document.querySelectorAll('select')).filter(s => {
                    const parentText = (s.closest('tr') || s.closest('div') || document.body).innerText || '';
                    return parentText.includes('Fecha Solicitud') || (s.name && s.name.toLowerCase().includes('fecha'));
                });
                selects.forEach((sel, idx) => {
                    const n = (sel.name || sel.id || '').toLowerCase();
                    if (n.includes('desde')) setSelect(sel, desde);
                    else if (n.includes('hasta')) setSelect(sel, hasta);
                    else setSelect(sel, idx === 0 ? desde : hasta);
                });

                const inputsFecha = Array.from(document.querySelectorAll('input')).filter(inp => {
                    const name = (inp.name || '').toLowerCase();
                    const id = (inp.id || '').toLowerCase();
                    return (
                        name.includes('fechasolicitud') || name.includes('fecdesde') || name.includes('fechasta') ||
                        id.includes('fechasolicitud') || id.includes('fecdesde') || id.includes('fechasta')
                    );
                });
                inputsFecha.forEach((inp, idx) => {
                    const n = ((inp.name || '') + ' ' + (inp.id || '')).toLowerCase();
                    const val = n.includes('desde') ? desde : (n.includes('hasta') ? hasta : (idx === 0 ? desde : hasta));
                    inp.value = val;
                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                    inp.dispatchEvent(new Event('change', { bubbles: true }));
                    modificados++;
                });
            }

            return modificados;
        }
        """,
        {"desde": fecha_desde, "hasta": fecha_hasta},
    )


async def _esperar_estado_web_interbanking(page, timeout_seg: float = 10.0) -> str:
    """
    Espera activamente a que web.interbanking.com.ar defina si la sesión sigue activa o si pide login.
    Devuelve:
      - 'logueado' si ya se ve el menú principal / cartel de bienvenida / saldos BNA
      - 'login' si redirigió a auth.interbanking.com.ar, cas/logout o muestra inputs de login / Token
      - 'indefinido' si agotó el tiempo sin definir
    """
    inicio = time.time()
    while time.time() - inicio < timeout_seg:
        await verificar_cancelado()
        url_low = (page.url or "").lower()
        if (
            "auth.interbanking.com.ar" in url_low
            or "cas/login" in url_low
            or "cas/logout" in url_low
            or "www.interbanking.com.ar" in url_low
        ):
            return "login"
        try:
            if await page.locator("a.buttonOK").first.is_visible():
                return "login"
        except Exception:
            pass
        try:
            if await page.get_by_role("link", name=re.compile(r"Ingresar Nuevamente", re.I)).first.is_visible():
                return "login"
        except Exception:
            pass
        try:
            if (
                await page.get_by_test_id("item-seccionAdministrativa").first.is_visible()
                or await page.get_by_test_id("welcome-popup__close-button").first.is_visible()
                or await page.get_by_text("B.N.A.", exact=False).first.is_visible()
            ):
                return "logueado"
        except Exception:
            pass
        if await esta_en_pantalla_login_credenciales(page) or (await buscar_campo_token(page) is not None):
            return "login"
        await asyncio.sleep(0.35)
    return "indefinido"


class GestorSesionesBancarias:
    """
    Mantiene las sesiones bancarias 100% EN SEGUNDO PLANO (headless, sin abrir ninguna ventana ni pestaña visible).
    Conserva viva LA MISMA pestaña oculta por banco (_page_fondo['interbanking'] y _page_fondo['galicia'])
    para que tanto las cookies (JSESSIONID / CAS) como window.sessionStorage (tokens OAuth2 de las SPAs
    de Interbanking y Galicia) se mantengan activos entre distintas funciones sin volver a iniciar sesión.
    """

    def __init__(self):
        self._lock = asyncio.Lock()
        self._playwright = None
        self._ctx_fondo = {"interbanking": None, "galicia": None}
        self._page_fondo = {"interbanking": None, "galicia": None}

    async def _asegurar_playwright(self):
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        return self._playwright

    async def _crear_contexto_fondo(self, clave: str, viewport: dict):
        p = await self._asegurar_playwright()
        perfil = PERFIL_EDGE if clave == "interbanking" else PERFIL_EDGE_GALICIA
        os.makedirs(perfil, exist_ok=True)
        try:
            ctx = await p.chromium.launch_persistent_context(
                user_data_dir=perfil,
                channel="msedge",
                headless=BOT_HEADLESS,
                user_agent=USER_AGENT_EDGE,
                viewport=viewport,
                accept_downloads=True,
                downloads_path=CARPETA_DESCARGAS_TMP,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as err_edge:
            logger.warning("No se pudo abrir Edge oculto para %s (%s), probando Chrome...", clave, err_edge)
            ctx = await p.chromium.launch_persistent_context(
                user_data_dir=perfil,
                channel="chrome",
                headless=BOT_HEADLESS,
                user_agent=USER_AGENT_EDGE,
                viewport=viewport,
                accept_downloads=True,
                downloads_path=CARPETA_DESCARGAS_TMP,
                args=["--disable-blink-features=AutomationControlled"],
            )
        ctx.set_default_timeout(15000)
        ctx.set_default_navigation_timeout(35000)
        main_page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        for extra in list(ctx.pages):
            if extra != main_page:
                try:
                    await extra.close()
                except Exception:
                    pass
        return ctx, main_page

    async def abrir_pestana_trabajo(self, banco: str, viewport: Optional[dict] = None) -> tuple:
        vp = viewport or {"width": 1366, "height": 820}
        clave = "galicia" if banco == "galicia" else "interbanking"

        async with self._lock:
            ctx = self._ctx_fondo.get(clave)
            main_page = self._page_fondo.get(clave)

            if ctx is not None and main_page is not None:
                try:
                    if main_page.is_closed():
                        raise RuntimeError("La pestaña oculta principal estaba cerrada.")
                    await asyncio.wait_for(main_page.evaluate("1"), timeout=6)
                    for extra in list(ctx.pages):
                        if extra != main_page:
                            try:
                                await asyncio.wait_for(extra.close(), timeout=4)
                            except Exception:
                                pass
                    try:
                        await asyncio.wait_for(main_page.set_viewport_size(vp), timeout=4)
                    except Exception:
                        pass
                    logger.info("Reutilizando pestaña oculta con sesión activa (%s, url=%s)", clave, main_page.url[:70])
                    return ctx, main_page, "fondo"
                except Exception as stale_err:
                    logger.info("Sesión oculta %s requería recrearse (%s). Relanzando...", clave, stale_err)
                    try:
                        await asyncio.wait_for(ctx.close(), timeout=5)
                    except Exception:
                        pass
                    self._ctx_fondo[clave] = None
                    self._page_fondo[clave] = None

            ctx, main_page = await asyncio.wait_for(self._crear_contexto_fondo(clave, vp), timeout=30)
            self._ctx_fondo[clave] = ctx
            self._page_fondo[clave] = main_page
            try:
                await asyncio.wait_for(main_page.set_viewport_size(vp), timeout=4)
            except Exception:
                pass
            logger.info("Sesión oculta en segundo plano iniciada para %s (headless=%s)", clave, BOT_HEADLESS)
            return ctx, main_page, "fondo"

    async def cerrar_pestana_trabajo(self, work_page) -> None:
        """
        NO cierra la pestaña oculta principal (para no perder sessionStorage ni cookies),
        pero limpia cualquier popup secundario que haya quedado abierto durante la tarea.
        """
        for clave in ("interbanking", "galicia"):
            ctx = self._ctx_fondo.get(clave)
            main_page = self._page_fondo.get(clave)
            if ctx is None or main_page is None:
                continue
            for extra in list(ctx.pages):
                if extra != main_page:
                    try:
                        if not extra.is_closed():
                            await asyncio.wait_for(extra.close(), timeout=4)
                    except Exception:
                        pass

    async def ping_keepalive_si_activo(self) -> None:
        """Mantiene vivas las cookies/sesión en segundo plano cuando el bot está libre (nunca inicia login solo)."""
        if proceso_lock.locked():
            return
        async with self._lock:
            for clave in ("interbanking", "galicia"):
                main_page = self._page_fondo.get(clave)
                if main_page is None:
                    continue
                try:
                    if main_page.is_closed():
                        continue
                    url_actual = (main_page.url or "").lower()
                    if not url_actual.startswith("https://") or "login" in url_actual or "logout" in url_actual:
                        continue
                    await asyncio.wait_for(main_page.evaluate(
                        "fetch(window.location.origin + '/', { credentials: 'include', cache: 'no-store' }).catch(() => {}) && 1"
                    ), timeout=6)
                except Exception:
                    pass

    async def cerrar_solo_contextos_fondo(self) -> None:
        async with self._lock:
            for clave in ("interbanking", "galicia"):
                ctx = self._ctx_fondo.get(clave)
                self._ctx_fondo[clave] = None
                self._page_fondo[clave] = None
                if ctx is not None:
                    try:
                        await ctx.close()
                    except Exception:
                        pass


gestor_sesiones = GestorSesionesBancarias()


@app.on_event("startup")
async def _iniciar_keepalive_sesiones_fondo():
    async def _keepalive_loop():
        while True:
            await asyncio.sleep(270)  # Cada 4.5 minutos evita vencimiento por inactividad
            try:
                await gestor_sesiones.ping_keepalive_si_activo()
            except Exception:
                pass

    asyncio.create_task(_keepalive_loop())


# =====================================================================
# ODOO: configuración por usuario (se guarda solo en esta PC) + chequeo de conexión
# =====================================================================
import xmlrpc.client
ODOO_CONFIG_PATH = os.path.join(BASE_DIR, "odoo_config.json")


class OdooConfigRequest(BaseModel):
    url: str = ""
    db: str = ""
    usuario: str = ""
    api_key: str = ""


def _odoo_leer_config() -> dict:
    try:
        with open(ODOO_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _odoo_normalizar_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and not url.startswith("http"):
        url = "https://" + url
    # tolera pegar https://empresa.odoo.com/odoo
    url = re.sub(r"/(odoo|web)(/.*)?$", "", url)
    return url


def _odoo_probar_conexion(cfg: dict) -> dict:
    url = _odoo_normalizar_url(cfg.get("url", ""))
    usuario = (cfg.get("usuario") or "").strip()
    api_key = (cfg.get("api_key") or "").strip()
    db = (cfg.get("db") or "").strip()
    if not url or not usuario or not api_key:
        return {"ok": False, "error": "Completá URL, usuario y API key."}
    try:
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common", allow_none=True)
        version = (common.version() or {}).get("server_version", "?")
    except Exception as e:
        return {"ok": False, "error": f"No se pudo conectar a {url}: {e}"}

    if not db:
        db = re.sub(r"^https?://", "", url).split(".")[0]
    uid = None
    try:
        uid = common.authenticate(db, usuario, api_key, {})
    except Exception as e:
        txt = str(e)
        if "does not exist" in txt or "Missing database" in txt or "KeyError" in txt:
            return {"ok": False, "error": (
                f"La base de datos '{db}' no existe. En Odoo el nombre de la base no siempre coincide con el subdominio: "
                "completá el campo 'Base de datos' con el nombre correcto (se ve en odoo.com/my/databases o en tu mail de alta de Odoo)."
            )}
        return {"ok": False, "error": f"Error de autenticación (base '{db}'): {txt[-200:]}"}
    if not uid:
        return {"ok": False, "error": f"Usuario o API key incorrectos (base '{db}')."}
    nombre = usuario
    try:
        obj = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object", allow_none=True)
        r = obj.execute_kw(db, uid, api_key, "res.users", "read", [[uid]], {"fields": ["name"]})
        if r:
            nombre = r[0].get("name") or usuario
    except Exception:
        pass
    return {"ok": True, "version": version, "uid": uid, "db": db, "url": url, "nombre": nombre}


@app.get("/odoo/estado")
async def odoo_estado():
    cfg = _odoo_leer_config()
    if not cfg.get("api_key"):
        return {"ok": True, "configurado": False}
    res = await asyncio.to_thread(_odoo_probar_conexion, cfg)
    return {"ok": True, "configurado": True, "conexion": res, "url": cfg.get("url", ""), "usuario": cfg.get("usuario", ""), "db": cfg.get("db", "")}


@app.post("/odoo/configurar")
async def odoo_configurar(body: OdooConfigRequest):
    cfg = {
        "url": _odoo_normalizar_url(body.url),
        "db": body.db.strip(),
        "usuario": body.usuario.strip(),
        "api_key": body.api_key.strip(),
    }
    res = await asyncio.to_thread(_odoo_probar_conexion, cfg)
    if res.get("ok"):
        cfg["db"] = res["db"]
        with open(ODOO_CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    return res


@app.post("/odoo/desconectar")
async def odoo_desconectar():
    try:
        os.remove(ODOO_CONFIG_PATH)
    except FileNotFoundError:
        pass
    return {"ok": True}


class OdooSubirRequest(BaseModel):
    pagos: list[ComprobanteRequest]


def _odoo_importe_a_float(txt: str) -> float:
    s = re.sub(r"[^0-9,\.\-]", "", txt or "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return abs(float(s))
    except Exception:
        return 0.0


def _odoo_buscar_archivo_comprobante(base_nombre: str) -> Optional[str]:
    base = (base_nombre or "").lower()
    cands = []
    try:
        for f in os.listdir(CARPETA_COMPROBANTES):
            p = os.path.join(CARPETA_COMPROBANTES, f)
            if os.path.isfile(p) and f.lower().startswith(base) and not f.lower().endswith((".tmp", ".crdownload")):
                cands.append(p)
    except Exception:
        return None
    if not cands:
        return None
    pdfs = [c for c in cands if c.lower().endswith(".pdf")]
    return max(pdfs or cands, key=os.path.getmtime)


def _pdf_esta_en_blanco(datos: bytes) -> bool:
    """Detecta si un PDF está en blanco (sin texto ni imágenes/formularios dibujados)."""
    import zlib
    if not datos or len(datos) < 800:
        return True
    if not datos.lstrip().startswith(b"%PDF"):
        return False
    streams = re.findall(rb"stream\r?\n(.*?)\r?\nendstream", datos, re.S)
    if not streams:
        return True
    tiene_contenido = False
    for st in streams:
        raw = st
        try:
            raw = zlib.decompress(st)
        except Exception:
            pass
        if re.search(rb"\b(Tj|TJ|Do)\b", raw):
            tiene_contenido = True
            break
    return not tiene_contenido


def _odoo_subir_uno(cfg: dict, uid: int, obj, norm: dict) -> dict:
    import base64
    db, key = cfg["db"], cfg["api_key"]
    nombre = norm["proveedor_limpio"]
    cuit = norm["cuit_limpio"]
    res = {"beneficiario": nombre, "cuit": cuit, "ok": False}

    def call(model, method, *args, **kw):
        return obj.execute_kw(db, uid, key, model, method, list(args), kw)

    ruta = _odoo_buscar_archivo_comprobante(norm["base_nombre"])
    if not ruta:
        res.update({"falta_archivo": True, "mensaje": "Todavía no se descargó el comprobante."})
        return res

    campo_estado = cfg.get("_campo_estado")
    fields = ["name", "date", "amount", "partner_id"] + ([campo_estado] if campo_estado else [])
    pago_id_forzado = getattr(norm["datos"], "odoo_pago_id", None)

    if pago_id_forzado:
        pagos_forz = call("account.payment", "search_read", [("id", "=", int(pago_id_forzado))], fields=fields, limit=1)
        if not pagos_forz:
            res["mensaje"] = f"No se encontró en Odoo la OP seleccionada (ID {pago_id_forzado})."
            return res
        pago = pagos_forz[0]
        res["pago_odoo"] = pago["name"]
    else:
        # 1) Proveedor por CUIT (con o sin guiones)
        cuit_fmt = f"{cuit[:2]}-{cuit[2:10]}-{cuit[10:]}" if len(cuit) == 11 else cuit
        partners = call("res.partner", "search", ["|", "|", ("vat", "=", cuit), ("vat", "=", cuit_fmt), ("vat", "ilike", cuit)],
                        limit=20, context={"active_test": False})
        if not partners:
            res["mensaje"] = f"No hay proveedor con CUIT {cuit_fmt} en Odoo."
            return res
        partners = list(set(partners + call("res.partner", "search", [("parent_id", "in", partners)], context={"active_test": False})))

        # 2) Pago por proveedor + importe + fecha cercana
        importe = _odoo_importe_a_float(norm["datos"].importe)
        try:
            fecha = datetime.strptime(norm["fecha_base_str"], "%d/%m/%Y")
        except Exception:
            fecha = None
        dom = [("partner_id", "in", partners), ("amount", ">=", importe - 0.01), ("amount", "<=", importe + 0.01)]
        if fecha:
            dom += [("date", ">=", (fecha - timedelta(days=7)).strftime("%Y-%m-%d")),
                    ("date", "<=", (fecha + timedelta(days=7)).strftime("%Y-%m-%d"))]
        pagos = call("account.payment", "search_read", dom, fields=fields, limit=20)
        if not pagos:
            res["mensaje"] = f"No encontré en Odoo un pago de ${importe:,.2f} para ese proveedor cerca del {norm['fecha_base_str']}."
            return res
        if fecha:
            pagos.sort(key=lambda p: abs((datetime.strptime(p["date"], "%Y-%m-%d") - fecha).days))
        if len(pagos) > 1:
            if not fecha or abs((datetime.strptime(pagos[0]["date"], "%Y-%m-%d") - fecha).days) == abs((datetime.strptime(pagos[1]["date"], "%Y-%m-%d") - fecha).days):
                res["requiere_elegir_op"] = True
                res["opciones_op"] = [
                    {"id": p["id"], "name": p.get("name") or f"ID {p['id']}", "date": p.get("date") or "", "amount": p.get("amount") or 0}
                    for p in pagos[:10]
                ]
                res["mensaje"] = f"Hay {len(pagos)} OPs iguales en Odoo ({', '.join(p.get('name','') for p in pagos[:3])}); elegí a cuál subirlo."
                return res
        pago = pagos[0]
        res["pago_odoo"] = pago["name"]

    # 3) Adjuntar (sin duplicar)
    nombre_adj = os.path.basename(ruta)
    ya = call("ir.attachment", "search_count", [("res_model", "=", "account.payment"), ("res_id", "=", pago["id"]), ("name", "=", nombre_adj)])
    if ya:
        res.update({"ok": True, "ya_subido": True, "mensaje": f"Ya estaba adjunto en {pago['name']}."})
    else:
        with open(ruta, "rb") as f:
            datos_raw = f.read()
        if ruta.lower().endswith(".pdf") and _pdf_esta_en_blanco(datos_raw):
            res["ok"] = False
            res["en_blanco"] = True
            res["mensaje"] = "⚠️ El comprobante PDF está en blanco (suele pasar cuando el pago no se realizó). No se subió a Odoo: chequeá que haya salido."
            return res
        datos_b64 = base64.b64encode(datos_raw).decode()
        att_id = call("ir.attachment", "create", {
            "name": nombre_adj, "datas": datos_b64, "res_model": "account.payment", "res_id": pago["id"],
            "mimetype": "application/pdf" if ruta.lower().endswith(".pdf") else "application/octet-stream",
        })
        try:
            call("account.payment", "message_post", [pago["id"]], body="Comprobante bancario adjuntado desde el Portal.", attachment_ids=[att_id])
        except Exception:
            pass
        res.update({"ok": True, "mensaje": f"Subido a {pago['name']}."})
    if campo_estado:
        try:
            val = call("account.payment", "read", [pago["id"]], fields=[campo_estado])[0].get(campo_estado)
            res["estado_comprobante"] = str(val[1] if isinstance(val, (list, tuple)) else val)
        except Exception:
            pass
    return res


def _odoo_subir_lote_sync(pagos) -> dict:
    cfg = _odoo_leer_config()
    if not cfg.get("api_key"):
        return {"ok": False, "error": "Odoo no está configurado. Cargá tu API en ⚙️ Ajustes."}
    prueba = _odoo_probar_conexion(cfg)
    if not prueba.get("ok"):
        return {"ok": False, "error": prueba.get("error", "Sin conexión con Odoo")}
    cfg["url"], cfg["db"] = prueba["url"], prueba["db"]
    uid = prueba["uid"]
    obj = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/object", allow_none=True)
    try:
        campos = obj.execute_kw(cfg["db"], uid, cfg["api_key"], "account.payment", "fields_get", [], {"attributes": ["string", "type"]})
        for n, i in campos.items():
            s = (i.get("string") or "").lower()
            if "comprobante" in s and "estado" in s:
                cfg["_campo_estado"] = n
                break
    except Exception:
        pass
    resultados = []
    for p in pagos:
        norm = _normalizar_datos_pago(p)
        try:
            resultados.append(_odoo_subir_uno(cfg, uid, obj, norm))
        except Exception as e:
            resultados.append({"beneficiario": norm["proveedor_limpio"], "cuit": norm["cuit_limpio"], "ok": False,
                               "mensaje": f"Error en Odoo: {str(e)[-200:]}"})
    return {"ok": True, "resultados": resultados}




class OdooFechaRequest(BaseModel):
    fecha: str


def _odoo_pagos_sin_comprobante_sync(fecha_raw: str) -> dict:
    cfg = _odoo_leer_config()
    if not cfg.get("api_key"):
        return {"ok": False, "error": "Odoo no está configurado. Cargá tu API en ⚙️ Ajustes."}
    prueba = _odoo_probar_conexion(cfg)
    if not prueba.get("ok"):
        return {"ok": False, "error": prueba.get("error", "Sin conexión con Odoo")}

    fecha_ddmmyyyy = _formatear_fecha_ddmmyyyy(fecha_raw)
    fecha_iso = datetime.strptime(fecha_ddmmyyyy, "%d/%m/%Y").strftime("%Y-%m-%d")

    cfg["url"], cfg["db"] = prueba["url"], prueba["db"]
    uid = prueba["uid"]
    obj = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/object", allow_none=True)

    def call(model, method, *args, **kw):
        return obj.execute_kw(cfg["db"], uid, cfg["api_key"], model, method, list(args), kw)

    pagos = call(
        "account.payment",
        "search_read",
        [("date", "=", fecha_iso), ("payment_type", "=", "outbound")],
        fields=["id", "name", "date", "amount", "partner_id", "state"],
        limit=200,
        order="id desc",
    )
    if not pagos:
        return {"ok": True, "fecha": fecha_ddmmyyyy, "total_odoo": 0, "sin_comprobante": []}

    ids = [p["id"] for p in pagos]
    adjs = call(
        "ir.attachment",
        "search_read",
        [("res_model", "=", "account.payment"), ("res_id", "in", ids)],
        fields=["res_id"],
    )
    con_adj = {a["res_id"] for a in adjs}

    faltantes = [p for p in pagos if p["id"] not in con_adj]
    partner_ids = list({p["partner_id"][0] for p in faltantes if isinstance(p.get("partner_id"), (list, tuple)) and p["partner_id"]})
    cuits_map = {}
    if partner_ids:
        for pr in call("res.partner", "read", partner_ids, fields=["id", "vat", "name"]):
            cuits_map[pr["id"]] = re.sub(r"\D", "", pr.get("vat") or "")

    resultado = []
    for p in faltantes:
        pid = p["partner_id"][0] if isinstance(p.get("partner_id"), (list, tuple)) and p["partner_id"] else None
        pnom = p["partner_id"][1] if isinstance(p.get("partner_id"), (list, tuple)) and len(p["partner_id"]) > 1 else ""
        resultado.append({
            "pago_id": p["id"],
            "numero": p.get("name") or "",
            "fecha": fecha_ddmmyyyy,
            "cuit": cuits_map.get(pid, ""),
            "beneficiario": pnom,
            "importe": abs(float(p.get("amount") or 0.0)),
        })

    return {
        "ok": True,
        "fecha": fecha_ddmmyyyy,
        "total_odoo": len(pagos),
        "sin_comprobante": resultado,
    }




class OdooBuscarOpRequest(BaseModel):
    numero: str


def _odoo_buscar_op_sync(numero_raw: str) -> dict:
    num = (numero_raw or "").strip()
    if not num:
        return {"ok": False, "error": "Ingresá el código de OP."}
    cfg = _odoo_leer_config()
    if not cfg.get("api_key"):
        return {"ok": False, "error": "Odoo no está configurado. Cargá tu API en ⚙️ Ajustes."}
    prueba = _odoo_probar_conexion(cfg)
    if not prueba.get("ok"):
        return {"ok": False, "error": prueba.get("error", "Sin conexión con Odoo")}

    cfg["url"], cfg["db"] = prueba["url"], prueba["db"]
    uid = prueba["uid"]
    obj = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/object", allow_none=True)

    def call(model, method, *args, **kw):
        return obj.execute_kw(cfg["db"], uid, cfg["api_key"], model, method, list(args), kw)

    pagos = call(
        "account.payment",
        "search_read",
        [("name", "ilike", num)],
        fields=["id", "name", "date", "amount", "partner_id", "journal_id"],
        limit=5,
        order="id desc",
    )
    if not pagos:
        return {"ok": False, "error": f"No encontré ninguna OP en Odoo que coincida con '{num}'."}

    # Priorizar coincidencia exacta si existe
    exact = [p for p in pagos if (p.get("name") or "").strip().lower() == num.lower()]
    pago = exact[0] if exact else pagos[0]

    pid = pago["partner_id"][0] if isinstance(pago.get("partner_id"), (list, tuple)) and pago["partner_id"] else None
    pnom = pago["partner_id"][1] if isinstance(pago.get("partner_id"), (list, tuple)) and len(pago["partner_id"]) > 1 else ""
    cuit = ""
    if pid:
        prs = call("res.partner", "read", [pid], fields=["vat"])
        if prs:
            cuit = re.sub(r"\D", "", prs[0].get("vat") or "")

    journal_nom = ""
    if isinstance(pago.get("journal_id"), (list, tuple)) and len(pago["journal_id"]) > 1:
        journal_nom = str(pago["journal_id"][1] or "").upper()
    banco = "galicia" if ("GALICIA" in journal_nom or "288" in journal_nom) else "interbanking"

    fecha_iso = pago.get("date") or ""
    fecha_str = fecha_iso
    try:
        fecha_str = datetime.strptime(fecha_iso, "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        pass

    monto = abs(float(pago.get("amount") or 0.0))
    monto_str = f"{monto:.2f}".replace(".", ",")

    return {
        "ok": True,
        "pago_id": pago["id"],
        "numero": pago.get("name") or num,
        "fecha_iso": fecha_iso,
        "fecha_str": fecha_str,
        "cuit": cuit,
        "importe": monto_str,
        "beneficiario": pnom,
        "banco": banco,
    }


@app.post("/odoo/buscar-op")
async def odoo_buscar_op(body: OdooBuscarOpRequest):
    try:
        return await asyncio.to_thread(_odoo_buscar_op_sync, body.numero)
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/odoo/pagos-sin-comprobante")
async def odoo_pagos_sin_comprobante(body: OdooFechaRequest):
    try:
        return await asyncio.to_thread(_odoo_pagos_sin_comprobante_sync, body.fecha)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/odoo/subir-comprobantes")
async def odoo_subir_comprobantes(body: OdooSubirRequest):
    return await asyncio.to_thread(_odoo_subir_lote_sync, body.pagos)



class IBConfigRequest(BaseModel):
    cuil: str = ""
    usuario: str = ""
    password: str = ""


async def _ib_reiniciar_sesion_fondo():
    async with gestor_sesiones._lock:
        ctx = gestor_sesiones._ctx_fondo.get("interbanking")
        gestor_sesiones._ctx_fondo["interbanking"] = None
        gestor_sesiones._page_fondo["interbanking"] = None
        if ctx is not None:
            try:
                await asyncio.wait_for(ctx.close(), timeout=4)
            except Exception:
                pass


@app.get("/interbanking/estado")
async def interbanking_estado():
    cfg = _ib_leer_config()
    cuil, usuario, password = _ib_credenciales()
    origen = "portal" if (cfg.get("usuario") and cfg.get("password")) else ("env" if (IB_USUARIO and IB_PASSWORD) else "")
    return {
        "ok": True,
        "configurado": bool(usuario and password),
        "origen": origen,
        "cuil": cuil,
        "usuario": usuario,
    }


@app.post("/interbanking/configurar")
async def interbanking_configurar(body: IBConfigRequest):
    cuil = re.sub(r"\D", "", body.cuil or "")
    usuario = (body.usuario or "").strip()
    password = (body.password or "").strip()
    if not cuil or not usuario or not password:
        return {"ok": False, "error": "Completá CUIL, usuario y contraseña de Interbanking."}
    with open(IB_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"cuil": cuil, "usuario": usuario, "password": password}, f)
    await _ib_reiniciar_sesion_fondo()
    return {"ok": True, "cuil": cuil, "usuario": usuario}


@app.post("/interbanking/desconectar")
async def interbanking_desconectar():
    try:
        os.remove(IB_CONFIG_PATH)
    except FileNotFoundError:
        pass
    await _ib_reiniciar_sesion_fondo()
    return {"ok": True}


@app.get("/estado-bot")
def obtener_estado_bot():
    return {
        "ok": True,
        "version": BOT_VERSION,
        "solicitando_token": estado_global["solicitando_token"],
        "proceso_activo": estado_global["proceso_activo"],
        "estado_texto": estado_global["estado_texto"],
        "progreso": estado_global["progreso"],
        "sesiones_fondo": [k for k, v in gestor_sesiones._ctx_fondo.items() if v is not None],
    }


@app.post("/enviar-token")
def enviar_token(body: TokenSubmitRequest):
    if not estado_global["solicitando_token"]:
        return {"success": False, "message": "No se está solicitando token en este momento."}
    estado_global["token_ingresado"] = body.token.strip()
    estado_global["solicitando_token"] = False
    estado_global["estado_texto"] = "Token recibido. Ingresando a Interbanking..."
    return {"success": True}


@app.post("/cancelar-proceso")
async def cancelar_proceso_api():
    cancelada = await _abortar_tarea_activa("Cancelando proceso...")
    if proceso_lock.locked():
        try:
            await gestor_sesiones.cerrar_solo_contextos_fondo()
        except Exception:
            pass
        await asyncio.sleep(0.2)
    estado_global["proceso_activo"] = proceso_lock.locked()
    return {"success": True, "cancelada": cancelada, "libre": not proceso_lock.locked(), "message": "Cancelación ejecutada"}


def es_pago_galicia(datos: ComprobanteRequest) -> bool:
    if (datos.banco or "").strip().lower() == "galicia":
        return True
    cta = (datos.cuenta or "").strip().upper()
    lote = (datos.lote or "").strip().upper()
    return cta == "288" or cta.startswith("133") or "GALICIA" in cta or "GALICIA" in lote


async def esperar_visible(locator, timeout_ms: int = 5000) -> bool:
    """Espera activamente hasta timeout_ms a que el locator sea visible (is_visible() no espera en Playwright)."""
    try:
        await locator.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


async def descargar_comprobante_galicia(
    datos: ComprobanteRequest,
    lote_limpio: str,
    cuit_limpio: str,
    proveedor_limpio: str,
    fecha_base_str: str,
):
    if not GALICIA_USUARIO or not GALICIA_PASSWORD:
        raise HTTPException(
            status_code=500,
            detail="Faltan credenciales de Galicia en el archivo .env (GALICIA_USUARIO / GALICIA_PASSWORD).",
        )

    base_nombre = f"{proveedor_limpio}_{lote_limpio}" if lote_limpio else f"{proveedor_limpio}_{cuit_limpio}"
    importe_norm = re.sub(r"[^0-9,\.]", "", (datos.importe or ""))
    fecha_corta = fecha_base_str[:6] + fecha_base_str[-2:] if len(fecha_base_str) == 10 else fecha_base_str

    logger.info(
        "Iniciando descarga GALICIA -> Lote='%s' | Fecha='%s' | CUIT='%s' | Beneficiario='%s' | Importe='%s'",
        lote_limpio,
        fecha_base_str,
        cuit_limpio,
        proveedor_limpio,
        importe_norm,
    )

    context = None
    page = None
    try:
        actualizar_estado("Conectando con sesión de Banco Galicia...", 15)
        if True:
            context, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
                "galicia", {"width": 1440, "height": 1100}
            )
            try:
                await verificar_cancelado()
                target_gal = None
                for ctx_prev in [page] + list(page.frames):
                    try:
                        if await ctx_prev.get_by_role("button", name="filterOn").first.is_visible():
                            target_gal = ctx_prev
                            logger.info("Galicia: pantalla Consultar pagos ya abierta, reutilizando directo.")
                            break
                    except Exception:
                        continue

                if target_gal is None:
                    actualizar_estado("Conectando con Banco Galicia Empresas...", 25)
                    # Entrar siempre por la portada de Galicia (evita pantalla gris en blanco del micro-frontend)
                    await navegar_rapido(page, URL_GALICIA_BASE, timeout_ms=35000)

                    inp_usuario_gal = page.get_by_role("textbox", name=re.compile(r"Usuario", re.I)).first
                    inp_clave_gal = page.get_by_role("textbox", name=re.compile(r"Clave|Contraseña", re.I)).first
                    menu_pagos = page.get_by_test_id("handPayment").get_by_text("Pagos").first

                    # Esperar a que cargue o bien el login o bien el menú principal (hasta 25s)
                    pantalla_login = False
                    ya_logueado = False
                    inicio_espera = time.time()
                    while time.time() - inicio_espera < 25:
                        await verificar_cancelado()
                        if await inp_usuario_gal.is_visible():
                            pantalla_login = True
                            break
                        if await menu_pagos.is_visible():
                            ya_logueado = True
                            break
                        await asyncio.sleep(0.4)

                    # 1. Login en Galicia Empresas si mostró Usuario + Clave
                    if pantalla_login:
                        actualizar_estado("Iniciando sesión en Banco Galicia...", 35)
                        await inp_usuario_gal.click()
                        await inp_usuario_gal.fill(GALICIA_USUARIO)
                        await inp_clave_gal.click()
                        await inp_clave_gal.fill(GALICIA_PASSWORD)
                        await inp_clave_gal.press("Enter")

                        actualizar_estado("Validando acceso en Banco Galicia...", 45)
                        try:
                            await inp_clave_gal.wait_for(state="hidden", timeout=15000)
                        except Exception:
                            await hacer_clic_boton_ingreso(page)
                            await asyncio.sleep(3)

                        await asyncio.sleep(1.5)

                        # Por si Galicia llegara a pedir Token
                        campo_tok_gal = await buscar_campo_token(page)
                        if campo_tok_gal is not None:
                            await esperar_y_completar_token(page, campo_tok_gal)
                            clic_ok = await hacer_clic_boton_ingreso(page)
                            if not clic_ok and not isinstance(campo_tok_gal, list):
                                await campo_tok_gal.press("Enter")
                            await esperar_salida_pantalla_login(page, campo_tok_gal, timeout_ms=15000)

                        ya_logueado = await esperar_visible(menu_pagos, timeout_ms=25000)

                    if not ya_logueado and not await esperar_visible(menu_pagos, timeout_ms=10000):
                        try:
                            await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                        except Exception:
                            pass
                        raise Exception(
                            f"No se pudo completar el inicio de sesión en Banco Galicia. "
                            f"URL actual: {page.url}. Revisá ultimo_error.png y bot_log.txt."
                        )

                    await verificar_cancelado()
                    actualizar_estado("Accediendo a Pagos Masivos → Consultar pagos...", 60)

                    # 2. Navegar igual que el usuario (sin colapsar Pagos si ya estaba desplegado)
                    try:
                        item_pagos_masivos = page.locator("div").filter(has_text=re.compile(r"^Pagos masivos$")).first
                        if not await esperar_visible(item_pagos_masivos, timeout_ms=600):
                            await menu_pagos.click(timeout=12000)
                            await item_pagos_masivos.wait_for(state="visible", timeout=12000)
                        await item_pagos_masivos.click(timeout=12000)

                        heading_consultar = page.get_by_role("heading", name=re.compile(r"Consultar pagos", re.I)).first
                        await heading_consultar.wait_for(state="visible", timeout=12000)
                        await heading_consultar.click(timeout=12000)
                    except Exception as nav_err:
                        logger.warning("Navegación por menú Galicia falló (%s). Probando URL directa...", nav_err)
                        await navegar_rapido(page, URL_GALICIA_HISTORIAL_PAGOS, timeout_ms=35000)

                    # Esperar activamente hasta 25s a que aparezca el botón filterOn (en page o en algún iframe)
                    inicio_filtro = time.time()
                    while time.time() - inicio_filtro < 25:
                        await verificar_cancelado()
                        for ctx_frame in [page] + list(page.frames):
                            try:
                                cand = ctx_frame.get_by_role("button", name="filterOn").first
                                if await cand.is_visible():
                                    target_gal = ctx_frame
                                    break
                            except Exception:
                                continue
                        if target_gal is not None:
                            break
                        await asyncio.sleep(0.45)

                if target_gal is None:
                    logger.error(
                        "No apareció filterOn en Galicia tras 30s. URL=%s | Frames=%d",
                        page.url,
                        len(page.frames),
                    )
                    try:
                        await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                    except Exception:
                        pass
                    raise Exception(
                        f"No se pudo cargar 'Consultar pagos' en Banco Galicia (botón de filtros no apareció). "
                        f"URL actual: {page.url}. Revisá ultimo_error.png y bot_log.txt."
                    )

                await verificar_cancelado()
                actualizar_estado(f"Filtrando por CUIT {cuit_limpio} en Galicia...", 72)

                # Esperar a que termine la carga inicial de React para evitar 'detached from the DOM'
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                await asyncio.sleep(1.0)

                # 3. Abrir filtro (con reintento por si React re-renderiza el botón), poner CUIT y tocar Aplicar
                btn_aplicar = target_gal.get_by_role("button", name=re.compile(r"^Aplicar$", re.I)).first
                filtro_abierto = await esperar_visible(btn_aplicar, timeout_ms=600)
                for intento_filtro in range(1, 6):
                    if filtro_abierto:
                        break
                    try:
                        bf = target_gal.get_by_role("button", name="filterOn").first
                        await bf.wait_for(state="visible", timeout=10000)
                        try:
                            await bf.click(timeout=5000)
                        except Exception:
                            try:
                                await bf.click(force=True, timeout=5000)
                            except Exception:
                                await bf.dispatch_event("click")
                        if await esperar_visible(btn_aplicar, timeout_ms=4000):
                            filtro_abierto = True
                            break
                    except Exception as f_err:
                        logger.warning("Reintento %d abriendo filtro Galicia: %s", intento_filtro, f_err)
                        await asyncio.sleep(1.5)

                if not filtro_abierto:
                    try:
                        await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                    except Exception:
                        pass
                    raise Exception(
                        "No se pudo abrir el panel de filtros en Banco Galicia (botón filterOn). "
                        "Revisá ultimo_error.png."
                    )

                # En el panel de filtros de Galicia el campo CUIT es textbox.nth(2) (igual que en el codegen)
                cuit_box = target_gal.get_by_role("textbox").nth(2)
                if not await esperar_visible(cuit_box, timeout_ms=4000):
                    cuit_box = await buscar_input_por_etiqueta(target_gal, r"cuit|cuil|documento|beneficiario")
                if cuit_box is None:
                    raise Exception("No se encontró el campo de CUIT dentro del panel de filtros de Galicia.")

                try:
                    await cuit_box.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
                except Exception:
                    pass
                await cuit_box.fill("", force=True)
                await cuit_box.fill(cuit_limpio, force=True)
                await asyncio.sleep(0.4)

                try:
                    await btn_aplicar.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
                except Exception:
                    pass
                try:
                    await btn_aplicar.click(timeout=5000)
                except Exception:
                    try:
                        await btn_aplicar.evaluate("el => el.click()")
                    except Exception:
                        await btn_aplicar.dispatch_event("click")

                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                await asyncio.sleep(1.5)

                await verificar_cancelado()
                actualizar_estado("Buscando pago en resultados de Galicia...", 82)

                # 4. Seleccionar la fila correcta (priorizando fecha + importe si hay múltiples pagos al mismo CUIT)
                filas_con_menu = []
                for _ in range(10):
                    await verificar_cancelado()
                    filas = await target_gal.get_by_role("row").all()
                    filas_con_menu = []
                    for fila in filas:
                        try:
                            btn_menu = fila.get_by_label("Button").first
                            if await btn_menu.is_visible():
                                txt_fila = await fila.inner_text()
                                filas_con_menu.append((fila, btn_menu, txt_fila))
                        except Exception:
                            continue
                    if filas_con_menu:
                        break
                    await asyncio.sleep(1.2)

                if not filas_con_menu:
                    try:
                        await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                    except Exception:
                        pass
                    raise Exception(
                        f"No se encontraron pagos en Banco Galicia para CUIT '{cuit_limpio}'. "
                        f"Revisá ultimo_error.png."
                    )

                def puntaje_fila(txt: str) -> int:
                    score = 0
                    if cuit_limpio and cuit_limpio in re.sub(r"\D", "", txt):
                        score += 2
                    if fecha_base_str and fecha_base_str in txt:
                        score += 3
                    elif fecha_corta and fecha_corta in txt:
                        score += 2
                    if importe_norm and importe_norm in txt:
                        score += 4
                    return score

                filas_con_menu.sort(key=lambda item: puntaje_fila(item[2]), reverse=True)
                _, btn_menu_elegido, txt_elegida = filas_con_menu[0]
                logger.info(
                    "Fila Galicia elegida (de %d resultados): %s",
                    len(filas_con_menu),
                    re.sub(r"\s+", " ", txt_elegida)[:140],
                )

                actualizar_estado("Descargando comprobante desde Banco Galicia...", 90)
                await btn_menu_elegido.scroll_into_view_if_needed()
                try:
                    await btn_menu_elegido.click(timeout=6000)
                except Exception:
                    await btn_menu_elegido.click(force=True, timeout=6000)
                await asyncio.sleep(0.5)

                item_descargar = target_gal.get_by_role("menuitem", name=re.compile(r"Descargar comprobante", re.I)).first
                await item_descargar.wait_for(state="visible", timeout=10000)

                async with page.expect_download(timeout=45000) as download_info:
                    await item_descargar.click()

                download = await download_info.value
                suggested = download.suggested_filename or f"{base_nombre}.pdf"
                ext_orig = os.path.splitext(suggested)[1].lower() or ".pdf"

                if ext_orig == ".zip":
                    ruta_tmp_zip = os.path.join(CARPETA_COMPROBANTES, f"{base_nombre}.zip")
                    await download.save_as(ruta_tmp_zip)
                    try:
                        await download.delete()
                    except Exception:
                        pass
                    actualizar_estado("Descomprimiendo comprobante y limpiando ZIP...", 95)
                    nombre_final_mostrar, ruta_final_extraida = descomprimir_y_limpiar_zip(
                        ruta_tmp_zip, CARPETA_COMPROBANTES, base_nombre
                    )
                else:
                    ruta_tmp = os.path.join(CARPETA_COMPROBANTES, f".tmp_{int(time.time())}{ext_orig}")
                    await download.save_as(ruta_tmp)
                    try:
                        await download.delete()
                    except Exception:
                        pass
                    with open(ruta_tmp, "rb") as f:
                        contenido = f.read()
                    try:
                        os.remove(ruta_tmp)
                    except Exception:
                        pass
                    ruta_final_extraida = os.path.abspath(
                        escribir_archivo_seguro(CARPETA_COMPROBANTES, base_nombre, ext_orig, contenido)
                    )
                    nombre_final_mostrar = os.path.basename(ruta_final_extraida)

                actualizar_estado("¡Comprobante de Galicia descargado!", 100)
                logger.info("Comprobante Galicia guardado con éxito en: %s", ruta_final_extraida)

                return {
                    "success": True,
                    "message": "Descargado!",
                    "nombre_archivo": nombre_final_mostrar,
                    "ruta_completa": ruta_final_extraida,
                }
            finally:
                await gestor_sesiones.cerrar_pestana_trabajo(page)
    except asyncio.CancelledError:
        logger.info("Descarga de Galicia cancelada por el usuario.")
        raise HTTPException(status_code=499, detail="Descarga cancelada por el usuario.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error en descarga Galicia: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/descargar-comprobante")
async def descargar_comprobante_api(datos: ComprobanteRequest):
    global estado_global

    es_galicia = es_pago_galicia(datos)

    _, _ib_u, _ib_p = _ib_credenciales()
    if not es_galicia and (not _ib_u or not _ib_p):
        raise HTTPException(
            status_code=500,
            detail="Faltan credenciales en el archivo .env (INTERBANKING_USUARIO / INTERBANKING_PASSWORD).",
        )

    await asegurar_bot_libre(
        "Ya hay una descarga de comprobante en curso. Esperá a que termine o cancelala primero."
    )

    async with proceso_lock:
        registrar_inicio_tarea_activa()
        estado_global["cancelar_proceso"] = False
        estado_global["proceso_activo"] = True
        estado_global["solicitando_token"] = False
        estado_global["token_ingresado"] = None
        actualizar_estado("Preparando datos de búsqueda...", 10)

        lote_limpio = re.sub(r"(?i)^\s*lote\s*", "", datos.lote or "").strip()
        cuit_limpio = re.sub(r"\D", "", datos.cuit or "")
        proveedor_limpio = limpiar_nombre_archivo(datos.beneficiario) or "PROVEEDOR"

        partes_fecha = [p.strip() for p in re.split(r"[/ -]", datos.fecha or "") if p.strip()]
        if len(partes_fecha) == 3:
            d = partes_fecha[0].zfill(2)
            m = partes_fecha[1].zfill(2)
            y = partes_fecha[2]
            if len(y) == 2:
                y = f"20{y}"
            fecha_base_str = f"{d}/{m}/{y}"
        else:
            fecha_base_str = (datos.fecha or "").strip()

        if es_galicia:
            try:
                return await descargar_comprobante_galicia(
                    datos, lote_limpio, cuit_limpio, proveedor_limpio, fecha_base_str
                )
            finally:
                limpiar_tarea_activa()
                estado_global["proceso_activo"] = False
                estado_global["solicitando_token"] = False
                estado_global["token_ingresado"] = None

        try:
            fecha_obj = datetime.strptime(fecha_base_str, "%d/%m/%Y")
            fecha_desde_str = (fecha_obj - timedelta(days=4)).strftime("%d/%m/%Y")
            fecha_hasta_str = (fecha_obj + timedelta(days=4)).strftime("%d/%m/%Y")
        except Exception:
            fecha_desde_str = fecha_base_str
            fecha_hasta_str = fecha_base_str

        nombre_final_zip = f"{proveedor_limpio}_{lote_limpio}.zip" if lote_limpio else f"{proveedor_limpio}_{cuit_limpio}.zip"
        ruta_final_zip = os.path.join(CARPETA_COMPROBANTES, nombre_final_zip)

        logger.info(
            "Iniciando descarga -> Lote='%s' | Fecha='%s' (%s a %s) | CUIT='%s' | Beneficiario='%s'",
            lote_limpio,
            fecha_base_str,
            fecha_desde_str,
            fecha_hasta_str,
            cuit_limpio,
            proveedor_limpio,
        )

        context = None
        page = None
        try:
            actualizar_estado("Conectando con sesión de Interbanking...", 15)
            if True:
                context, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
                    "interbanking", {"width": 1366, "height": 768}
                )

                try:
                    dialog_message = ""

                    async def handle_dialog(dialog):
                        nonlocal dialog_message
                        dialog_message = dialog.message
                        logger.info("Dialog de Interbanking: %s", dialog_message)
                        await dialog.accept()

                    page.on("dialog", handle_dialog)

                    conectado = False
                    token_ya_enviado = False
                    target = page
                    for intento in range(1, 4):
                        await verificar_cancelado()

                        # En el intento 1, si ya estaba abierto el formulario o entra directo por SSO, no pasar por URL_LOGIN
                        if intento == 1:
                            est_actual, frm_actual = await esperar_formulario_sib1(page, timeout_seg=0.5)
                            if est_actual == "listo":
                                target = frm_actual
                                conectado = True
                                logger.info("Formulario SIB1 ya estaba abierto, reutilizando directo.")
                                break

                            actualizar_estado("Verificando sesión activa en Interbanking (SIB1)...", 24)
                            await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                            est_sib, frm_sib = await esperar_formulario_sib1(page, timeout_seg=9.5)
                            if est_sib == "listo":
                                target = frm_sib
                                conectado = True
                                logger.info("Sesión SIB1 activa reutilizada al instante (sin reloguear).")
                                break

                        actualizar_estado(f"Conectando con Interbanking (intento {intento}/3)...", 20 + intento * 8)

                        if intento >= 2:
                            try:
                                await page.evaluate("try { sessionStorage.clear(); localStorage.clear(); } catch(e) {}")
                            except Exception:
                                pass
                            try:
                                await context.clear_cookies()
                            except Exception:
                                pass
                            token_ya_enviado = False

                        url_low = (page.url or "").lower()
                        if (
                            "auth.interbanking.com.ar" not in url_low
                            and not await page.locator("a.buttonOK").first.is_visible()
                        ):
                            await navegar_rapido(page, URL_LOGIN, timeout_ms=35000)
                            est_web = await _esperar_estado_web_interbanking(page, timeout_seg=8.0)
                        else:
                            est_web = "login"

                        if est_web != "logueado":
                            token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                            await verificar_cancelado()

                        actualizar_estado("Accediendo a consulta de comprobantes (SIB1)...", 60)
                        await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                        est_sib2, frm_sib2 = await esperar_formulario_sib1(page, timeout_seg=10.0)
                        if est_sib2 == "listo":
                            target = frm_sib2
                            conectado = True
                            break

                        if await page.locator("a.buttonOK").first.is_visible():
                            token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                            continue

                        logger.info("Intento %d no llegó al formulario SIB1. URL actual: %s", intento, page.url)

                    if not conectado:
                        try:
                            await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                        except Exception:
                            pass
                        raise Exception(
                            f"No se pudo acceder al formulario de Interbanking (SIB1). "
                            f"URL actual: {page.url}. Revisá ultimo_error.png y bot_log.txt."
                        )

                    await verificar_cancelado()
                    actualizar_estado("Cargando filtros de búsqueda...", 72)

                    # 1. Nro de Lote
                    lote_input = target.locator('input[name*="lote" i], input[name*="Lote" i]').first
                    if not await lote_input.is_visible():
                        lote_input = target.locator("text=Nro. de Lote:").locator("xpath=following::input[1]")
                    await lote_input.scroll_into_view_if_needed()
                    await lote_input.click()
                    await lote_input.fill(lote_limpio)

                    # 2. Rango de Fechas Solicitud (±4 días)
                    cant_fechas = await aplicar_fechas_en_formulario(target, fecha_desde_str, fecha_hasta_str)
                    logger.info("Campos de fecha actualizados: %d", cant_fechas)

                    # 3. CUIT Cuenta Crédito
                    cuit_credito = target.locator('input[name="filtro.cuitCuentaCredito"]')
                    await cuit_credito.scroll_into_view_if_needed()
                    await cuit_credito.click()
                    await cuit_credito.fill(cuit_limpio)
                    await asyncio.sleep(0.5)

                    await verificar_cancelado()
                    actualizar_estado("Descargando comprobante oficial desde Interbanking...", 85)

                    # 4. Clic y captura de descarga
                    boton_descarga = target.locator(
                        'a:has(img[name*="descargarComprobantes" i]), '
                        'img[name*="descargarComprobantes" i], '
                        'a:has-text("Descargar Comprobantes")'
                    ).first
                    await boton_descarga.scroll_into_view_if_needed()

                    inicio_descarga = time.time()
                    try:
                        async with page.expect_download(timeout=35000) as download_info:
                            await boton_descarga.click(force=True)
                        download = await download_info.value
                        await download.save_as(ruta_final_zip)
                        try:
                            await download.delete()
                        except Exception:
                            pass
                    except asyncio.CancelledError:
                        raise
                    except Exception as dl_err:
                        logger.warning("Fallback de descarga activado: %s", dl_err)
                        if dialog_message:
                            raise Exception(f"Mensaje de Interbanking: {dialog_message}")

                        await asyncio.sleep(2.5)
                        archivos = [
                            os.path.join(CARPETA_COMPROBANTES, f)
                            for f in os.listdir(CARPETA_COMPROBANTES)
                            if not f.endswith(".tmp") and not f.endswith(".crdownload")
                        ]
                        archivos = [p_arch for p_arch in archivos if os.path.isfile(p_arch)]
                        nuevos = [p_arch for p_arch in archivos if os.path.getmtime(p_arch) >= inicio_descarga - 2]

                        if nuevos:
                            mas_reciente = max(nuevos, key=os.path.getmtime)
                            if mas_reciente != ruta_final_zip:
                                if os.path.exists(ruta_final_zip):
                                    os.remove(ruta_final_zip)
                                os.replace(mas_reciente, ruta_final_zip)
                        else:
                            try:
                                await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                            except Exception:
                                pass
                            raise Exception(
                                f"Interbanking no generó ningún archivo para Lote '{lote_limpio}', "
                                f"CUIT '{cuit_limpio}' y fecha '{fecha_base_str}' (±4 días). "
                                f"Verificá los datos o revisá ultimo_error.png."
                            )

                    actualizar_estado("Descomprimiendo comprobante y limpiando ZIP...", 95)
                    base_nombre = f"{proveedor_limpio}_{lote_limpio}" if lote_limpio else f"{proveedor_limpio}_{cuit_limpio}"
                    nombre_final_mostrar, ruta_final_extraida = descomprimir_y_limpiar_zip(
                        ruta_final_zip, CARPETA_COMPROBANTES, base_nombre
                    )

                    actualizar_estado("¡Comprobante descargado!", 100)
                    logger.info("Comprobante descomprimido con éxito en: %s", ruta_final_extraida)

                    return {
                        "success": True,
                        "message": "Descargado!",
                        "nombre_archivo": nombre_final_mostrar,
                        "ruta_completa": ruta_final_extraida,
                    }
                finally:
                    if page is not None:
                        try:
                            page.remove_listener("dialog", handle_dialog)
                        except Exception:
                            pass
                    await gestor_sesiones.cerrar_pestana_trabajo(page)

        except asyncio.CancelledError:
            logger.info("Descarga cancelada por el usuario.")
            raise HTTPException(status_code=499, detail="Descarga cancelada por el usuario.")
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error en /descargar-comprobante: %s\n%s", e, traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            limpiar_tarea_activa()
            estado_global["proceso_activo"] = False
            estado_global["solicitando_token"] = False
            estado_global["token_ingresado"] = None


class LoteComprobantesRequest(BaseModel):
    pagos: list[ComprobanteRequest]


def _normalizar_datos_pago(datos: ComprobanteRequest) -> dict:
    lote_limpio = re.sub(r"(?i)^\s*lote\s*", "", datos.lote or "").strip()
    cuit_limpio = re.sub(r"\D", "", datos.cuit or "")
    proveedor_limpio = limpiar_nombre_archivo(datos.beneficiario) or "PROVEEDOR"

    partes_fecha = [p.strip() for p in re.split(r"[/ -]", datos.fecha or "") if p.strip()]
    if len(partes_fecha) == 3:
        d = partes_fecha[0].zfill(2)
        m = partes_fecha[1].zfill(2)
        y = partes_fecha[2]
        if len(y) == 2:
            y = f"20{y}"
        fecha_base_str = f"{d}/{m}/{y}"
    else:
        fecha_base_str = (datos.fecha or "").strip()

    try:
        fecha_obj = datetime.strptime(fecha_base_str, "%d/%m/%Y")
        fecha_desde_str = (fecha_obj - timedelta(days=4)).strftime("%d/%m/%Y")
        fecha_hasta_str = (fecha_obj + timedelta(days=4)).strftime("%d/%m/%Y")
    except Exception:
        fecha_desde_str = fecha_base_str
        fecha_hasta_str = fecha_base_str

    fecha_corta = fecha_base_str[:6] + fecha_base_str[-2:] if len(fecha_base_str) == 10 else fecha_base_str
    importe_norm = re.sub(r"[^0-9,\.]", "", (datos.importe or ""))
    base_nombre = f"{proveedor_limpio}_{lote_limpio}" if lote_limpio else f"{proveedor_limpio}_{cuit_limpio}"

    return {
        "datos": datos,
        "lote_limpio": lote_limpio,
        "cuit_limpio": cuit_limpio,
        "proveedor_limpio": proveedor_limpio,
        "fecha_base_str": fecha_base_str,
        "fecha_desde_str": fecha_desde_str,
        "fecha_hasta_str": fecha_hasta_str,
        "fecha_corta": fecha_corta,
        "importe_norm": importe_norm,
        "base_nombre": base_nombre,
    }


async def _descargar_lote_interbanking(
    pagos_ib: list[dict],
    procesados_prev: int,
    total_global: int,
    descargados: list,
    errores: list,
):
    _, _ib_u, _ib_p = _ib_credenciales()
    if not _ib_u or not _ib_p:
        for item in pagos_ib:
            errores.append({
                "beneficiario": item["proveedor_limpio"],
                "banco": "Interbanking",
                "error": "Faltan credenciales de Interbanking en .env",
            })
        return

    context = None
    page = None
    if True:
        actualizar_estado(f"Conectando con sesión de Interbanking para {len(pagos_ib)} comprobante(s)...", 12)
        context, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
            "interbanking", {"width": 1366, "height": 768}
        )
        try:
            dialog_message = ""

            async def handle_dialog(dialog):
                nonlocal dialog_message
                dialog_message = dialog.message
                logger.info("Dialog de Interbanking (lote): %s", dialog_message)
                await dialog.accept()

            page.on("dialog", handle_dialog)

            conectado = False
            token_ya_enviado = False
            target = page
            for intento in range(1, 4):
                await verificar_cancelado()

                if intento == 1:
                    est_actual, frm_actual = await esperar_formulario_sib1(page, timeout_seg=0.5)
                    if est_actual == "listo":
                        target = frm_actual
                        conectado = True
                        logger.info("Formulario SIB1 ya estaba abierto en lote Interbanking, reutilizando directo.")
                        break

                    actualizar_estado("Verificando sesión activa en Interbanking (SIB1)...", 18)
                    await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                    est_sib, frm_sib = await esperar_formulario_sib1(page, timeout_seg=9.5)
                    if est_sib == "listo":
                        target = frm_sib
                        conectado = True
                        logger.info("Sesión SIB1 activa reutilizada en lote Interbanking.")
                        break

                actualizar_estado(f"Conectando con Interbanking (intento {intento}/3)...", 18 + intento * 4)

                if intento >= 2:
                    try:
                        await page.evaluate("try { sessionStorage.clear(); localStorage.clear(); } catch(e) {}")
                    except Exception:
                        pass
                    try:
                        await context.clear_cookies()
                    except Exception:
                        pass
                    token_ya_enviado = False

                url_low = (page.url or "").lower()
                if (
                    "auth.interbanking.com.ar" not in url_low
                    and not await page.locator("a.buttonOK").first.is_visible()
                ):
                    await navegar_rapido(page, URL_LOGIN, timeout_ms=35000)
                    est_web = await _esperar_estado_web_interbanking(page, timeout_seg=8.0)
                else:
                    est_web = "login"

                if est_web != "logueado":
                    token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                    await verificar_cancelado()

                actualizar_estado("Accediendo a consulta de comprobantes (SIB1)...", 32)
                await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                est_sib2, frm_sib2 = await esperar_formulario_sib1(page, timeout_seg=10.0)
                if est_sib2 == "listo":
                    target = frm_sib2
                    conectado = True
                    break

                if await page.locator("a.buttonOK").first.is_visible():
                    token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                    continue

            if not conectado:
                for item in pagos_ib:
                    errores.append({
                        "beneficiario": item["proveedor_limpio"],
                        "banco": "Interbanking",
                        "error": f"No se pudo acceder a SIB1 (URL: {page.url})",
                    })
                return

            for idx_local, item in enumerate(pagos_ib):
                await verificar_cancelado()
                nro_actual = procesados_prev + idx_local + 1
                pct = min(95, int(35 + (nro_actual / max(1, total_global)) * 58))
                actualizar_estado(
                    f"[{nro_actual}/{total_global}] Interbanking: {item['proveedor_limpio']}...",
                    pct,
                )
                dialog_message = ""
                try:
                    async with asyncio.timeout(100):
                        est_loop, frm_loop = await esperar_formulario_sib1(page, timeout_seg=2.5)
                        if est_loop == "listo":
                            target = frm_loop
                        else:
                            await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                            est_loop2, frm_loop2 = await esperar_formulario_sib1(page, timeout_seg=8.0)
                            if est_loop2 != "listo":
                                raise Exception("El formulario SIB1 no respondió al buscar el siguiente comprobante.")
                            target = frm_loop2

                        lote_input = target.locator('input[name*="lote" i], input[name*="Lote" i]').first
                        if not await lote_input.is_visible():
                            lote_input = target.locator("text=Nro. de Lote:").locator("xpath=following::input[1]")
                        await lote_input.scroll_into_view_if_needed()
                        await lote_input.fill("")
                        await lote_input.fill(item["lote_limpio"])

                        await aplicar_fechas_en_formulario(target, item["fecha_desde_str"], item["fecha_hasta_str"])

                        cuit_credito = target.locator('input[name="filtro.cuitCuentaCredito"]')
                        await cuit_credito.scroll_into_view_if_needed()
                        await cuit_credito.fill("")
                        await cuit_credito.fill(item["cuit_limpio"])
                        await asyncio.sleep(0.4)

                        boton_descarga = target.locator(
                            'a:has(img[name*="descargarComprobantes" i]), '
                            'img[name*="descargarComprobantes" i], '
                            'a:has-text("Descargar Comprobantes")'
                        ).first
                        await boton_descarga.scroll_into_view_if_needed()

                        ruta_final_zip = os.path.join(CARPETA_COMPROBANTES, f"{item['base_nombre']}.zip")
                        inicio_descarga = time.time()
                        try:
                            async with page.expect_download(timeout=30000) as download_info:
                                await boton_descarga.click(force=True)
                            download = await download_info.value
                            await download.save_as(ruta_final_zip)
                            try:
                                await download.delete()
                            except Exception:
                                pass
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            if dialog_message:
                                raise Exception(f"Interbanking: {dialog_message}")
                            await asyncio.sleep(2.2)
                            archivos = [
                                os.path.join(CARPETA_COMPROBANTES, f)
                                for f in os.listdir(CARPETA_COMPROBANTES)
                                if not f.endswith(".tmp") and not f.endswith(".crdownload")
                            ]
                            archivos = [p_a for p_a in archivos if os.path.isfile(p_a)]
                            nuevos = [p_a for p_a in archivos if os.path.getmtime(p_a) >= inicio_descarga - 2]
                            if nuevos:
                                mas_rec = max(nuevos, key=os.path.getmtime)
                                if mas_rec != ruta_final_zip:
                                    if os.path.exists(ruta_final_zip):
                                        os.remove(ruta_final_zip)
                                    os.replace(mas_rec, ruta_final_zip)
                            else:
                                raise Exception(
                                    f"Sin archivo para Lote '{item['lote_limpio']}', CUIT '{item['cuit_limpio']}', fecha '{item['fecha_base_str']}'."
                                )

                        nombre_final, ruta_final = descomprimir_y_limpiar_zip(
                            ruta_final_zip, CARPETA_COMPROBANTES, item["base_nombre"]
                        )
                        descargados.append({
                            "beneficiario": item["proveedor_limpio"],
                            "banco": "Interbanking",
                            "nombre_archivo": nombre_final,
                            "ruta_completa": ruta_final,
                        })
                        logger.info("[Lote IB %d/%d] Descargado OK: %s", nro_actual, total_global, nombre_final)
                        await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    raise
                except Exception as item_err:
                    logger.warning("[Lote IB %d/%d] Error en %s: %s", nro_actual, total_global, item["proveedor_limpio"], item_err)
                    errores.append({
                        "beneficiario": item["proveedor_limpio"],
                        "banco": "Interbanking",
                        "error": str(item_err),
                    })
        finally:
            if page is not None:
                try:
                    page.remove_listener("dialog", handle_dialog)
                except Exception:
                    pass
            await gestor_sesiones.cerrar_pestana_trabajo(page)


async def _descargar_lote_galicia(
    pagos_gal: list[dict],
    procesados_prev: int,
    total_global: int,
    descargados: list,
    errores: list,
):
    if not GALICIA_USUARIO or not GALICIA_PASSWORD:
        for item in pagos_gal:
            errores.append({
                "beneficiario": item["proveedor_limpio"],
                "banco": "Galicia",
                "error": "Faltan credenciales de Galicia en .env (GALICIA_USUARIO / GALICIA_PASSWORD)",
            })
        return

    context = None
    page = None
    if True:
        actualizar_estado(f"Conectando con sesión de Banco Galicia para {len(pagos_gal)} comprobante(s)...", 40)
        context, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
            "galicia", {"width": 1440, "height": 1100}
        )

        try:
            await verificar_cancelado()
            target_gal = None
            for ctx_prev in [page] + list(page.frames):
                try:
                    if await ctx_prev.get_by_role("button", name="filterOn").first.is_visible():
                        target_gal = ctx_prev
                        logger.info("Galicia lote: pantalla Consultar pagos ya abierta, reutilizando directo.")
                        break
                except Exception:
                    continue

            if target_gal is None:
                await navegar_rapido(page, URL_GALICIA_BASE, timeout_ms=35000)

                inp_usuario_gal = page.get_by_role("textbox", name=re.compile(r"Usuario", re.I)).first
                inp_clave_gal = page.get_by_role("textbox", name=re.compile(r"Clave|Contraseña", re.I)).first
                menu_pagos = page.get_by_test_id("handPayment").get_by_text("Pagos").first

                pantalla_login = False
                ya_logueado = False
                inicio_espera = time.time()
                while time.time() - inicio_espera < 25:
                    await verificar_cancelado()
                    if await inp_usuario_gal.is_visible():
                        pantalla_login = True
                        break
                    if await menu_pagos.is_visible():
                        ya_logueado = True
                        break
                    await asyncio.sleep(0.4)

                if pantalla_login:
                    actualizar_estado("Iniciando sesión en Banco Galicia...", 45)
                    await inp_usuario_gal.click()
                    await inp_usuario_gal.fill(GALICIA_USUARIO)
                    await inp_clave_gal.click()
                    await inp_clave_gal.fill(GALICIA_PASSWORD)
                    await inp_clave_gal.press("Enter")
                    try:
                        await inp_clave_gal.wait_for(state="hidden", timeout=15000)
                    except Exception:
                        await hacer_clic_boton_ingreso(page)
                        await asyncio.sleep(3)
                    await asyncio.sleep(1.5)
                    campo_tok_gal = await buscar_campo_token(page)
                    if campo_tok_gal is not None:
                        await esperar_y_completar_token(page, campo_tok_gal)
                        clic_ok = await hacer_clic_boton_ingreso(page)
                        if not clic_ok and not isinstance(campo_tok_gal, list):
                            await campo_tok_gal.press("Enter")
                        await esperar_salida_pantalla_login(page, campo_tok_gal, timeout_ms=15000)
                    ya_logueado = await esperar_visible(menu_pagos, timeout_ms=25000)

                if not ya_logueado and not await esperar_visible(menu_pagos, timeout_ms=10000):
                    for item in pagos_gal:
                        errores.append({
                            "beneficiario": item["proveedor_limpio"],
                            "banco": "Galicia",
                            "error": f"No se pudo iniciar sesión en Banco Galicia (URL: {page.url})",
                        })
                    return

                actualizar_estado("Galicia: abriendo Pagos Masivos → Consultar pagos...", 52)
                try:
                    item_pm = page.locator("div").filter(has_text=re.compile(r"^Pagos masivos$")).first
                    if not await esperar_visible(item_pm, timeout_ms=600):
                        await menu_pagos.click(timeout=12000)
                        await item_pm.wait_for(state="visible", timeout=12000)
                    await item_pm.click(timeout=12000)
                    heading_c = page.get_by_role("heading", name=re.compile(r"Consultar pagos", re.I)).first
                    await heading_c.wait_for(state="visible", timeout=12000)
                    await heading_c.click(timeout=12000)
                except Exception:
                    await navegar_rapido(page, URL_GALICIA_HISTORIAL_PAGOS, timeout_ms=35000)

                inicio_f = time.time()
                while time.time() - inicio_f < 25:
                    await verificar_cancelado()
                    for ctx_f in [page] + list(page.frames):
                        try:
                            if await ctx_f.get_by_role("button", name="filterOn").first.is_visible():
                                target_gal = ctx_f
                                break
                        except Exception:
                            continue
                    if target_gal is not None:
                        break
                    await asyncio.sleep(0.45)

            if target_gal is None:
                for item in pagos_gal:
                    errores.append({
                        "beneficiario": item["proveedor_limpio"],
                        "banco": "Galicia",
                        "error": "No se pudo cargar 'Consultar pagos' en Banco Galicia",
                    })
                return

            try:
                await page.wait_for_load_state("networkidle", timeout=4000)
            except Exception:
                pass
            await asyncio.sleep(0.6)

            for idx_local, item in enumerate(pagos_gal):
                await verificar_cancelado()
                nro_actual = procesados_prev + idx_local + 1
                pct = min(96, int(52 + ((idx_local + 1) / max(1, len(pagos_gal))) * 42))
                actualizar_estado(
                    f"[{nro_actual}/{total_global}] Galicia: {item['proveedor_limpio']}...",
                    pct,
                )
                try:
                    async with asyncio.timeout(100):
                        btn_aplicar = target_gal.get_by_role("button", name=re.compile(r"^Aplicar$", re.I)).first
                        filtro_abierto = await esperar_visible(btn_aplicar, timeout_ms=500)
                        for _ in range(5):
                            if filtro_abierto:
                                break
                            bf = target_gal.get_by_role("button", name="filterOn").first
                            await bf.wait_for(state="visible", timeout=10000)
                            try:
                                await bf.click(timeout=5000)
                            except Exception:
                                try:
                                    await bf.click(force=True, timeout=5000)
                                except Exception:
                                    await bf.dispatch_event("click")
                            if await esperar_visible(btn_aplicar, timeout_ms=4000):
                                filtro_abierto = True
                                break
                            await asyncio.sleep(1.0)

                        if not filtro_abierto:
                            raise Exception("No se pudo abrir el panel de filtros (filterOn).")

                        cuit_box = target_gal.get_by_role("textbox").nth(2)
                        if not await esperar_visible(cuit_box, timeout_ms=4000):
                            cuit_box = await buscar_input_por_etiqueta(target_gal, r"cuit|cuil|documento|beneficiario")
                        if cuit_box is None:
                            raise Exception("No se encontró el campo de CUIT en filtros de Galicia.")

                        try:
                            await cuit_box.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
                        except Exception:
                            pass
                        await cuit_box.fill("", force=True)
                        await cuit_box.fill(item["cuit_limpio"], force=True)
                        await asyncio.sleep(0.35)

                        try:
                            await btn_aplicar.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
                        except Exception:
                            pass
                        try:
                            await btn_aplicar.click(timeout=5000)
                        except Exception:
                            try:
                                await btn_aplicar.evaluate("el => el.click()")
                            except Exception:
                                await btn_aplicar.dispatch_event("click")

                        try:
                            await page.wait_for_load_state("networkidle", timeout=8000)
                        except Exception:
                            pass
                        await asyncio.sleep(1.5)

                        filas_con_menu = []
                        for _ in range(8):
                            await verificar_cancelado()
                            filas = await target_gal.get_by_role("row").all()
                            filas_con_menu = []
                            for fila in filas:
                                try:
                                    btn_m = fila.get_by_label("Button").first
                                    if await btn_m.is_visible():
                                        txt_f = await fila.inner_text()
                                        filas_con_menu.append((fila, btn_m, txt_f))
                                except Exception:
                                    continue
                            if filas_con_menu:
                                break
                            await asyncio.sleep(1.0)

                        if not filas_con_menu:
                            raise Exception(f"No se encontraron pagos en Galicia para CUIT '{item['cuit_limpio']}'.")

                        def _puntaje(txt: str) -> int:
                            s = 0
                            if item["cuit_limpio"] and item["cuit_limpio"] in re.sub(r"\D", "", txt):
                                s += 2
                            if item["fecha_base_str"] and item["fecha_base_str"] in txt:
                                s += 3
                            elif item["fecha_corta"] and item["fecha_corta"] in txt:
                                s += 2
                            if item["importe_norm"] and item["importe_norm"] in txt:
                                s += 4
                            return s

                        filas_con_menu.sort(key=lambda it: _puntaje(it[2]), reverse=True)
                        _, btn_m_el, _ = filas_con_menu[0]
                        await btn_m_el.scroll_into_view_if_needed()
                        try:
                            await btn_m_el.click(timeout=6000)
                        except Exception:
                            await btn_m_el.click(force=True, timeout=6000)
                        await asyncio.sleep(0.4)

                        item_dl = target_gal.get_by_role("menuitem", name=re.compile(r"Descargar comprobante", re.I)).first
                        await item_dl.wait_for(state="visible", timeout=10000)

                        async with page.expect_download(timeout=45000) as download_info:
                            await item_dl.click()

                        download = await download_info.value
                        suggested = download.suggested_filename or f"{item['base_nombre']}.pdf"
                        ext_orig = os.path.splitext(suggested)[1].lower() or ".pdf"

                        if ext_orig == ".zip":
                            ruta_tmp_zip = os.path.join(CARPETA_COMPROBANTES, f"{item['base_nombre']}.zip")
                            await download.save_as(ruta_tmp_zip)
                            try:
                                await download.delete()
                            except Exception:
                                pass
                            nombre_final, ruta_final = descomprimir_y_limpiar_zip(
                                ruta_tmp_zip, CARPETA_COMPROBANTES, item["base_nombre"]
                            )
                        else:
                            ruta_tmp = os.path.join(CARPETA_COMPROBANTES, f".tmp_{int(time.time())}_{idx_local}{ext_orig}")
                            await download.save_as(ruta_tmp)
                            try:
                                await download.delete()
                            except Exception:
                                pass
                            with open(ruta_tmp, "rb") as f:
                                contenido = f.read()
                            try:
                                os.remove(ruta_tmp)
                            except Exception:
                                pass
                            ruta_final = os.path.abspath(
                                escribir_archivo_seguro(CARPETA_COMPROBANTES, item["base_nombre"], ext_orig, contenido)
                            )
                            nombre_final = os.path.basename(ruta_final)

                        descargados.append({
                            "beneficiario": item["proveedor_limpio"],
                            "banco": "Galicia",
                            "nombre_archivo": nombre_final,
                            "ruta_completa": ruta_final,
                        })
                        logger.info("[Lote GAL %d/%d] Descargado OK: %s", nro_actual, total_global, nombre_final)
                        await asyncio.sleep(0.6)
                except asyncio.CancelledError:
                    raise
                except Exception as item_err:
                    logger.warning("[Lote GAL %d/%d] Error en %s: %s", nro_actual, total_global, item["proveedor_limpio"], item_err)
                    errores.append({
                        "beneficiario": item["proveedor_limpio"],
                        "banco": "Galicia",
                        "error": str(item_err),
                    })
        finally:
            await gestor_sesiones.cerrar_pestana_trabajo(page)


@app.post("/descargar-comprobantes-lote")
async def descargar_comprobantes_lote_api(body: LoteComprobantesRequest):
    global estado_global

    pagos = body.pagos or []
    if not pagos:
        raise HTTPException(status_code=400, detail="No se enviaron pagos para descargar.")

    await asegurar_bot_libre(
        "Ya hay una descarga o consulta en curso. Esperá a que termine o cancelala primero."
    )

    async with proceso_lock:
        registrar_inicio_tarea_activa()
        estado_global["cancelar_proceso"] = False
        estado_global["proceso_activo"] = True
        estado_global["solicitando_token"] = False
        estado_global["token_ingresado"] = None

        pagos_ib = []
        pagos_gal = []
        for p_req in pagos:
            norm = _normalizar_datos_pago(p_req)
            if es_pago_galicia(p_req):
                pagos_gal.append(norm)
            else:
                pagos_ib.append(norm)

        total_global = len(pagos_ib) + len(pagos_gal)
        descargados = []
        errores = []

        actualizar_estado(
            f"Preparando descarga múltiple ({total_global} comprobante{'s' if total_global != 1 else ''})...",
            8,
        )
        logger.info(
            "Iniciando descarga múltiple -> Total=%d (Interbanking=%d, Galicia=%d)",
            total_global,
            len(pagos_ib),
            len(pagos_gal),
        )

        try:
            if pagos_ib:
                await _descargar_lote_interbanking(pagos_ib, 0, total_global, descargados, errores)
            if pagos_gal:
                await _descargar_lote_galicia(pagos_gal, len(pagos_ib), total_global, descargados, errores)

            actualizar_estado(
                f"¡Finalizado! {len(descargados)}/{total_global} comprobantes descargados.",
                100,
            )
            return {
                "ok": True,
                "total": total_global,
                "descargados": descargados,
                "errores": errores,
                "carpeta": CARPETA_COMPROBANTES,
            }
        except asyncio.CancelledError:
            logger.info("Descarga múltiple cancelada por el usuario.")
            raise HTTPException(status_code=499, detail="Descarga múltiple cancelada por el usuario.")
        except Exception as e:
            logger.error("Error en /descargar-comprobantes-lote: %s\n%s", e, traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            limpiar_tarea_activa()
            estado_global["proceso_activo"] = False
            estado_global["solicitando_token"] = False
            estado_global["token_ingresado"] = None




class ComprobantesFechaRequest(BaseModel):
    fecha: str
    fecha_hasta: Optional[str] = None


def _formatear_fecha_ddmmyyyy(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt:
        raise ValueError("Tenés que indicar una fecha válida.")
    m_iso = re.match(r"^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})$", txt)
    if m_iso:
        y, m, d = m_iso.group(1), m_iso.group(2).zfill(2), m_iso.group(3).zfill(2)
        fecha_str = f"{d}/{m}/{y}"
    else:
        partes = [p.strip() for p in re.split(r"[/\-]", txt) if p.strip()]
        if len(partes) != 3:
            raise ValueError(f"Formato de fecha inválido: '{txt}'.")
        d, m, y = partes[0].zfill(2), partes[1].zfill(2), partes[2]
        if len(y) == 2:
            y = f"20{y}"
        fecha_str = f"{d}/{m}/{y}"
    datetime.strptime(fecha_str, "%d/%m/%Y")
    return fecha_str


def extraer_zip_comprobantes_fecha(ruta_zip: str, carpeta_destino: str, etiqueta_fecha: str) -> list[str]:
    """
    Extrae todos los comprobantes contenidos en el ZIP descargado por fecha
    directamente dentro de carpeta_destino (descomprimiendo también sub-ZIPs si hubiera)
    y elimina el archivo .zip temporal.
    """
    import io

    if not os.path.exists(ruta_zip):
        raise Exception("No se encontró el archivo ZIP descargado para descomprimir.")

    archivos_extraidos: list[str] = []
    usados: set[str] = set()

    def _guardar_entrada(nombre_orig: str, contenido: bytes, idx_ref: int) -> None:
        orig_limpio = limpiar_nombre_archivo(os.path.basename(nombre_orig))
        stem, ext = os.path.splitext(orig_limpio)
        ext = ext or ".pdf"
        nombre_stem = stem if stem else f"Comprobante_{etiqueta_fecha}_{idx_ref}"
        candidato_key = f"{nombre_stem.lower()}{ext.lower()}"
        if candidato_key in usados:
            n = 2
            while f"{nombre_stem.lower()}_{n}{ext.lower()}" in usados:
                n += 1
            nombre_stem = f"{nombre_stem}_{n}"
            candidato_key = f"{nombre_stem.lower()}{ext.lower()}"
        usados.add(candidato_key)
        ruta_salida = escribir_archivo_seguro(carpeta_destino, nombre_stem, ext, contenido)
        archivos_extraidos.append(os.path.abspath(ruta_salida))

    if zipfile.is_zipfile(ruta_zip):
        with zipfile.ZipFile(ruta_zip, "r") as zf:
            entradas = [
                info
                for info in zf.infolist()
                if not info.is_dir()
                and not info.filename.startswith("__MACOSX/")
                and os.path.basename(info.filename)
            ]
            if not entradas:
                raise Exception("El archivo ZIP descargado desde Interbanking estaba vacío.")

            contador = 0
            for info in entradas:
                datos = zf.read(info.filename)
                ext_info = os.path.splitext(info.filename)[1].lower()
                if ext_info == ".zip" and zipfile.is_zipfile(io.BytesIO(datos)):
                    with zipfile.ZipFile(io.BytesIO(datos), "r") as sub_zf:
                        for sub_info in sub_zf.infolist():
                            if sub_info.is_dir() or sub_info.filename.startswith("__MACOSX/") or not os.path.basename(sub_info.filename):
                                continue
                            contador += 1
                            _guardar_entrada(sub_info.filename, sub_zf.read(sub_info.filename), contador)
                else:
                    contador += 1
                    _guardar_entrada(info.filename, datos, contador)

        try:
            os.remove(ruta_zip)
            logger.info("ZIP masivo por fecha eliminado tras extraer %d archivo(s): %s", len(archivos_extraidos), ruta_zip)
        except Exception as rm_err:
            logger.warning("No se pudo eliminar el ZIP temporal %s: %s", ruta_zip, rm_err)

        return archivos_extraidos

    with open(ruta_zip, "rb") as f:
        contenido_raw = f.read()
    try:
        os.remove(ruta_zip)
    except Exception:
        pass
    if contenido_raw[:4] == b"%PDF":
        ruta_pdf = escribir_archivo_seguro(carpeta_destino, f"Comprobantes_{etiqueta_fecha}", ".pdf", contenido_raw)
        return [os.path.abspath(ruta_pdf)]

    raise Exception("Interbanking no devolvió un archivo ZIP ni PDF válido para la fecha indicada.")


@app.post("/descargar-comprobantes-fecha")
async def descargar_comprobantes_fecha_api(body: ComprobantesFechaRequest):
    global estado_global

    _, _ib_u, _ib_p = _ib_credenciales()
    if not _ib_u or not _ib_p:
        raise HTTPException(
            status_code=500,
            detail="Faltan credenciales de Interbanking. Cargalas en ⚙️ Ajustes o en tu archivo .env.",
        )

    try:
        fecha_desde_str = _formatear_fecha_ddmmyyyy(body.fecha)
        fecha_hasta_str = _formatear_fecha_ddmmyyyy(body.fecha_hasta) if (body.fecha_hasta or "").strip() else fecha_desde_str
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    etiqueta_fecha = fecha_desde_str.replace("/", "-")
    if fecha_hasta_str != fecha_desde_str:
        etiqueta_fecha = f"{etiqueta_fecha}_a_{fecha_hasta_str.replace('/', '-')}"

    await asegurar_bot_libre(
        "Ya hay una descarga o consulta en curso. Esperá a que termine o cancelala primero."
    )

    async with proceso_lock:
        registrar_inicio_tarea_activa()
        estado_global["cancelar_proceso"] = False
        estado_global["proceso_activo"] = True
        estado_global["solicitando_token"] = False
        estado_global["token_ingresado"] = None

        rango_label = fecha_desde_str if fecha_desde_str == fecha_hasta_str else f"{fecha_desde_str} al {fecha_hasta_str}"
        actualizar_estado(f"Preparando descarga de todos los comprobantes del {rango_label}...", 10)
        logger.info("Iniciando descarga masiva Interbanking por fecha -> %s", rango_label)

        page = None
        try:
            context, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
                "interbanking", {"width": 1366, "height": 768}
            )
            dialog_message = ""

            async def handle_dialog(dialog):
                nonlocal dialog_message
                dialog_message = dialog.message
                logger.info("Dialog de Interbanking (por fecha): %s", dialog_message)
                await dialog.accept()

            page.on("dialog", handle_dialog)
            try:
                conectado = False
                token_ya_enviado = False
                target = page

                for intento in range(1, 4):
                    await verificar_cancelado()

                    if intento == 1:
                        est_actual, frm_actual = await esperar_formulario_sib1(page, timeout_seg=0.5)
                        if est_actual == "listo":
                            target = frm_actual
                            conectado = True
                            logger.info("Formulario SIB1 ya estaba abierto para descarga por fecha.")
                            break

                        actualizar_estado("Verificando sesión activa en Interbanking (SIB1)...", 22)
                        await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                        est_sib, frm_sib = await esperar_formulario_sib1(page, timeout_seg=9.5)
                        if est_sib == "listo":
                            target = frm_sib
                            conectado = True
                            logger.info("Sesión SIB1 activa reutilizada en descarga por fecha.")
                            break

                    actualizar_estado(f"Conectando con Interbanking (intento {intento}/3)...", 20 + intento * 8)

                    if intento >= 2:
                        try:
                            await page.evaluate("try { sessionStorage.clear(); localStorage.clear(); } catch(e) {}")
                        except Exception:
                            pass
                        try:
                            await context.clear_cookies()
                        except Exception:
                            pass
                        token_ya_enviado = False

                    url_low = (page.url or "").lower()
                    if (
                        "auth.interbanking.com.ar" not in url_low
                        and not await page.locator("a.buttonOK").first.is_visible()
                    ):
                        await navegar_rapido(page, URL_LOGIN, timeout_ms=35000)
                        est_web = await _esperar_estado_web_interbanking(page, timeout_seg=8.0)
                    else:
                        est_web = "login"

                    if est_web != "logueado":
                        token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                        await verificar_cancelado()

                    actualizar_estado("Accediendo a consulta de comprobantes (SIB1)...", 58)
                    await navegar_rapido(page, URL_DESTINO_SIB1, timeout_ms=35000)
                    est_sib2, frm_sib2 = await esperar_formulario_sib1(page, timeout_seg=10.0)
                    if est_sib2 == "listo":
                        target = frm_sib2
                        conectado = True
                        break

                    if await page.locator("a.buttonOK").first.is_visible():
                        token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                        continue

                if not conectado:
                    try:
                        await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                    except Exception:
                        pass
                    raise Exception(f"No se pudo acceder al formulario de Interbanking (SIB1). URL actual: {page.url}")

                await verificar_cancelado()
                actualizar_estado(f"Limpiando filtros previos y aplicando fecha {rango_label}...", 72)

                # Limpiar Nro de Lote y CUIT Crédito por si quedaron cargados de una búsqueda anterior
                try:
                    lote_input = target.locator('input[name*="lote" i], input[name*="Lote" i]').first
                    if not await lote_input.is_visible():
                        lote_input = target.locator("text=Nro. de Lote:").locator("xpath=following::input[1]")
                    if await lote_input.count() > 0:
                        await lote_input.fill("")
                except Exception:
                    pass

                try:
                    cuit_credito = target.locator('input[name="filtro.cuitCuentaCredito"]')
                    if await cuit_credito.count() > 0:
                        await cuit_credito.fill("")
                except Exception:
                    pass

                cant_fechas = await aplicar_fechas_en_formulario(target, fecha_desde_str, fecha_hasta_str)
                logger.info("Descarga por fecha (%s): campos de fecha actualizados = %d", rango_label, cant_fechas)
                await asyncio.sleep(0.4)

                await verificar_cancelado()
                actualizar_estado(f"Descargando ZIP con todos los comprobantes del {rango_label}...", 84)

                boton_descarga = target.locator(
                    'a:has(img[name*="descargarComprobantes" i]), '
                    'img[name*="descargarComprobantes" i], '
                    'a:has-text("Descargar Comprobantes")'
                ).first
                await boton_descarga.scroll_into_view_if_needed()

                ruta_zip_tmp = os.path.join(
                    CARPETA_DESCARGAS_TMP,
                    f"ib_fecha_{etiqueta_fecha}_{int(time.time())}.zip",
                )
                inicio_descarga = time.time()
                try:
                    async with page.expect_download(timeout=90000) as download_info:
                        await boton_descarga.click(force=True)
                    download = await download_info.value
                    await download.save_as(ruta_zip_tmp)
                    try:
                        await download.delete()
                    except Exception:
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception as dl_err:
                    logger.warning("Fallback en descarga por fecha: %s", dl_err)
                    if dialog_message:
                        raise Exception(f"Interbanking informó: {dialog_message}")

                    await asyncio.sleep(2.5)
                    candidatos_tmp = []
                    for carpeta_chk in (CARPETA_DESCARGAS_TMP, CARPETA_COMPROBANTES):
                        for f_chk in os.listdir(carpeta_chk):
                            if f_chk.endswith((".tmp", ".crdownload")):
                                continue
                            p_chk = os.path.join(carpeta_chk, f_chk)
                            if os.path.isfile(p_chk) and os.path.getmtime(p_chk) >= inicio_descarga - 2:
                                candidatos_tmp.append(p_chk)
                    if candidatos_tmp:
                        mas_reciente = max(candidatos_tmp, key=os.path.getmtime)
                        if mas_reciente != ruta_zip_tmp:
                            os.replace(mas_reciente, ruta_zip_tmp)
                    else:
                        try:
                            await page.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                        except Exception:
                            pass
                        raise Exception(
                            f"Interbanking no generó ningún archivo para la fecha {rango_label}. "
                            "Verificá que haya pagos con comprobante en esa fecha."
                        )

                actualizar_estado("Extrayendo todos los comprobantes en la carpeta comprobantes...", 94)
                extraidos = extraer_zip_comprobantes_fecha(ruta_zip_tmp, CARPETA_COMPROBANTES, etiqueta_fecha)
                cant = len(extraidos)
                resumen_nombre = (
                    os.path.basename(extraidos[0])
                    if cant == 1
                    else f"{cant} comprobantes del {rango_label} extraídos"
                )
                actualizar_estado(f"¡Listo! {cant} comprobante(s) extraídos en comprobantes.", 100)
                return {
                    "ok": True,
                    "cantidad": cant,
                    "fecha": rango_label,
                    "nombre_archivo": resumen_nombre,
                    "ruta_completa": extraidos[0] if extraidos else CARPETA_COMPROBANTES,
                    "carpeta": CARPETA_COMPROBANTES,
                    "archivos": [os.path.basename(p) for p in extraidos],
                }
            finally:
                if page is not None:
                    try:
                        page.remove_listener("dialog", handle_dialog)
                    except Exception:
                        pass
                await gestor_sesiones.cerrar_pestana_trabajo(page)
        except asyncio.CancelledError:
            logger.info("Descarga masiva por fecha cancelada por el usuario.")
            raise HTTPException(status_code=499, detail="Descarga cancelada por el usuario.")
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error en /descargar-comprobantes-fecha: %s\n%s", e, traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            limpiar_tarea_activa()
            estado_global["proceso_activo"] = False
            estado_global["solicitando_token"] = False
            estado_global["token_ingresado"] = None


@app.post("/abrir-comprobante")
def abrir_comprobante_api(body: dict):
    ruta = (body or {}).get("ruta") or CARPETA_COMPROBANTES
    abrir_ubicacion_archivo(ruta)
    return {"success": True}


# =====================================================================
# MONITOR DE SALDOS BANCARIOS (INTERBANKING BNA + BANCO GALICIA 288)
# =====================================================================

def parsear_saldo_texto(texto: str) -> float:
    try:
        es_negativo = "-" in (texto or "")
        monto_str = re.sub(r"[^\d,\.]", "", texto or "")
        if "," in monto_str and "." in monto_str:
            if monto_str.rfind(",") > monto_str.rfind("."):
                monto_str = monto_str.replace(".", "").replace(",", ".")
            else:
                monto_str = monto_str.replace(",", "")
        elif "," in monto_str:
            monto_str = monto_str.replace(",", ".")
        val = float(monto_str)
        return -val if es_negativo else val
    except Exception:
        return 0.0


def extraer_operativo_actual_bna(texto_pantalla: str, nro_cuenta: str) -> Optional[str]:
    """Extrae 'Operativo actual' del bloque correspondiente a nro_cuenta en Interbanking."""
    texto_unido = re.sub(r"(\$\s?-?[\d\.]+)\s*[\r\n]+\s*(\d{2})\b", r"\1,\2", texto_pantalla or "")
    texto_norm = re.sub(r"[ \t]+", " ", texto_unido)

    patrones_cta = [
        re.escape(nro_cuenta),
        re.escape(nro_cuenta.lstrip("0")) if nro_cuenta.lstrip("0") else re.escape(nro_cuenta),
    ]

    idx_inicio = -1
    for pat in patrones_cta:
        m = re.search(pat, texto_norm)
        if m:
            idx_inicio = m.end()
            break

    if idx_inicio == -1:
        return None

    subtexto = texto_norm[idx_inicio:]
    corte = re.search(r"\b(?:CC|CA)\s+\d+|\bSubtotal\b", subtexto)
    bloque = subtexto[:corte.start()] if corte else subtexto[:1000]

    match_op = re.search(
        r"Operativo\s+actual\b[\s\S]{0,80}?(\$\s?-?[\d\.]+(?:,\d{2})?)",
        bloque,
        re.IGNORECASE,
    )
    if match_op:
        return re.sub(r"\s+", " ", match_op.group(1)).strip()

    montos = re.findall(r"\$\s?-?[\d\.]+(?:,\d{2})?", bloque)
    if len(montos) >= 3:
        return re.sub(r"\s+", " ", montos[2]).strip()
    if montos:
        return re.sub(r"\s+", " ", montos[0]).strip()
    return None


def cargar_saldos_cache() -> dict:
    if os.path.exists(SALDOS_CACHE_FILE):
        try:
            with open(SALDOS_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning("No se pudo leer saldos_cache.json: %s", e)
    return {
        "saldos": [],
        "hora_actualizacion": None,
        "fecha_actualizacion": None,
        "umbral_minimo": UMBRAL_MINIMO,
        "error_ib": None,
        "error_galicia": None,
    }


def guardar_saldos_cache(data: dict):
    try:
        with open(SALDOS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("No se pudo guardar saldos_cache.json: %s", e)


def enviar_telegram_saldos(datos_totales: list, hora_act: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        lineas = [f"• *{d['banco']} ({d['apodo']})*: {d['saldo_str']}" for d in datos_totales]
        msg = f"📊 *Resumen de Saldos ({hora_act})*\n\n" + "\n".join(lineas)
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = json.dumps({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": msg,
            "parse_mode": "Markdown",
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        logger.warning("Error enviando resumen a Telegram: %s", e)


async def consultar_saldos_interbanking():
    _, _ib_u, _ib_p = _ib_credenciales()
    if not _ib_u or not _ib_p:
        return [
            {
                "banco": meta["banco"],
                "apodo": meta["apodo"],
                "cuenta": nro,
                "saldo_str": "Sin credenciales",
                "saldo_num": 0.0,
            }
            for nro, meta in CUENTAS_BNA.items()
        ], "Faltan credenciales de Interbanking en .env"

    page = None
    resultados = []
    error_ib = None

    try:
        _, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
            "interbanking", {"width": 1366, "height": 850}
        )
        actualizar_estado("Interbanking: Verificando sesión y consultando saldos BNA...", 22)

        # Intento rápido: saltar directo a /consultas/saldos si la sesión ya está iniciada
        await navegar_rapido(page, "https://web.interbanking.com.ar/consultas/saldos", timeout_ms=35000)
        bna_directo = False
        requiere_login = False
        inicio_rapido = time.time()
        while time.time() - inicio_rapido < 10.0:
            await verificar_cancelado()
            if await page.get_by_text("B.N.A.", exact=False).first.is_visible():
                bna_directo = True
                logger.info("Saldos Interbanking: sesión activa reutilizada directo en /consultas/saldos.")
                break
            url_low = (page.url or "").lower()
            if (
                "auth.interbanking.com.ar" in url_low
                or "cas/login" in url_low
                or "cas/logout" in url_low
                or "www.interbanking.com.ar" in url_low
                or await page.locator("a.buttonOK").first.is_visible()
                or await esta_en_pantalla_login_credenciales(page)
                or (await buscar_campo_token(page) is not None)
            ):
                requiere_login = True
                break
            await asyncio.sleep(0.4)

        if not bna_directo:
            if requiere_login and ("cas/logout" in (page.url or "").lower() or "www.interbanking.com.ar" in (page.url or "").lower()):
                await navegar_rapido(page, URL_LOGIN, timeout_ms=35000)
                await asyncio.sleep(1.5)
            elif not requiere_login:
                await navegar_rapido(page, URL_LOGIN, timeout_ms=35000)
                await asyncio.sleep(1.8)

            await manejar_pantalla_seguridad_o_login(page, token_ya_enviado=False)
            await verificar_cancelado()

            actualizar_estado("Interbanking: Consultando saldos BNA...", 55)
            await navegar_rapido(page, "https://web.interbanking.com.ar/consultas/saldos", timeout_ms=35000)
            await page.get_by_text("B.N.A.", exact=False).first.wait_for(state="visible", timeout=25000)

        await asyncio.sleep(1.2)

        # Desplegar B.N.A. solo si todavía no están visibles los números de cuenta
        bna_el = page.get_by_text("B.N.A.", exact=False).first
        texto_check = await page.locator("body").inner_text()
        if "00160740005133" not in texto_check and "00160740022944" not in texto_check:
            await bna_el.scroll_into_view_if_needed()
            await asyncio.sleep(0.3)
            await bna_el.click(force=True)
            await asyncio.sleep(1.4)

        texto_check = await page.locator("body").inner_text()
        if "00160740005133" not in texto_check and "00160740022944" not in texto_check:
            btn_bna = page.locator("button, [role='button'], svg").filter(has_text=re.compile(r"B\.N\.A\.", re.I)).first
            if await btn_bna.count() > 0:
                await btn_bna.click(force=True)
                await asyncio.sleep(1.5)

        texto_check = await page.locator("body").inner_text()
        if "00160740005133" not in texto_check and "00160740022944" not in texto_check:
            flechas = await page.locator("svg.chakra-icon.chakra-accordion__icon, svg.css-1nznyd8").all()
            if flechas:
                await flechas[0].scroll_into_view_if_needed()
                await flechas[0].click(force=True)
                await asyncio.sleep(1.5)

        texto_check = await page.locator("body").inner_text()
        if "00160740005133" not in texto_check and "00160740022944" not in texto_check:
            box = await bna_el.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] + 40, box["y"] + box["height"] / 2)
                await asyncio.sleep(1.5)

        for _ in range(5):
            await page.mouse.wheel(0, 600)
            await asyncio.sleep(0.35)
        await page.mouse.wheel(0, -3000)
        await asyncio.sleep(1.0)

        texto_pantalla = await page.locator("body").inner_text()
        try:
            with open(os.path.join(BASE_DIR, "debug_interbanking.txt"), "w", encoding="utf-8") as f:
                f.write(texto_pantalla)
        except Exception:
            pass

        for nro, meta in CUENTAS_BNA.items():
            saldo_str = extraer_operativo_actual_bna(texto_pantalla, nro)
            resultados.append({
                "banco": meta["banco"],
                "apodo": meta["apodo"],
                "cuenta": nro,
                "saldo_str": saldo_str if saldo_str else "No detectado",
                "saldo_num": parsear_saldo_texto(saldo_str) if saldo_str else 0.0,
            })
    except asyncio.CancelledError:
        raise
    except Exception as e:
        error_ib = str(e)
        logger.error("Error leyendo saldos Interbanking: %s", e)
        if not resultados:
            for nro, meta in CUENTAS_BNA.items():
                resultados.append({
                    "banco": meta["banco"],
                    "apodo": meta["apodo"],
                    "cuenta": nro,
                    "saldo_str": "Error lectura",
                    "saldo_num": 0.0,
                })
    finally:
        await gestor_sesiones.cerrar_pestana_trabajo(page)

    return resultados, error_ib


async def consultar_saldos_galicia():
    resultado = {
        "banco": "Galicia",
        "apodo": "288",
        "cuenta": "0000288-4 133-6",
        "saldo_str": "No detectado",
        "saldo_num": 0.0,
    }
    if not GALICIA_USUARIO or not GALICIA_PASSWORD:
        resultado["saldo_str"] = "Sin credenciales"
        return resultado, "Faltan credenciales de Galicia en .env (GALICIA_USUARIO / GALICIA_PASSWORD)"

    page = None
    error_gal = None

    try:
        _, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
            "galicia", {"width": 1366, "height": 900}
        )
        await navegar_rapido(page, URL_GALICIA_BASE, timeout_ms=35000)

        inp_usuario_gal = page.get_by_role("textbox", name=re.compile(r"Usuario", re.I)).first
        inp_clave_gal = page.get_by_role("textbox", name=re.compile(r"Clave|Contraseña", re.I)).first
        menu_pagos = page.get_by_test_id("handPayment").get_by_text("Pagos").first

        pantalla_login = False
        inicio_esp = time.time()
        while time.time() - inicio_esp < 20:
            await verificar_cancelado()
            if await inp_usuario_gal.is_visible():
                pantalla_login = True
                break
            if await menu_pagos.is_visible() or "/cuentas" in page.url:
                break
            await asyncio.sleep(0.4)

        if pantalla_login:
            await inp_usuario_gal.click()
            await inp_usuario_gal.fill(GALICIA_USUARIO)
            await inp_clave_gal.click()
            await inp_clave_gal.fill(GALICIA_PASSWORD)
            await inp_clave_gal.press("Enter")
            try:
                await inp_clave_gal.wait_for(state="hidden", timeout=15000)
            except Exception:
                await hacer_clic_boton_ingreso(page)
                await asyncio.sleep(3)
            await asyncio.sleep(2.0)

        if "/cuentas" not in page.url:
            await navegar_rapido(page, URL_GALICIA_CUENTAS, timeout_ms=35000)

        # Esperar hasta 20s a que aparezca el texto de la cuenta 0000288
        inicio_cta = time.time()
        saldo_galicia = None
        while time.time() - inicio_cta < 20:
            await verificar_cancelado()
            saldo_galicia = await page.evaluate("""
                () => {
                    const candidatos = Array.from(document.querySelectorAll('div, section, tr, li, article')).filter(el => {
                        const txt = el.innerText || '';
                        return (txt.includes('0000288') || txt.includes('0000288-4') || txt.includes('288-4')) && txt.includes('$');
                    });
                    if (candidatos.length === 0) return null;
                    candidatos.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
                    const match = candidatos[0].innerText.match(/\\$\\s?-?[\\d\\.]+(?:,\\d{2})?/);
                    return match ? match[0] : null;
                }
            """)
            if saldo_galicia:
                break
            await asyncio.sleep(0.8)

        try:
            texto_gal = await page.locator("body").inner_text()
            with open(os.path.join(BASE_DIR, "debug_galicia.txt"), "w", encoding="utf-8") as f:
                f.write(texto_gal)
        except Exception:
            pass

        if saldo_galicia:
            resultado["saldo_str"] = re.sub(r"\s+", " ", saldo_galicia).strip()
            resultado["saldo_num"] = parsear_saldo_texto(saldo_galicia)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        error_gal = str(e)
        logger.error("Error leyendo saldo Galicia: %s", e)
        resultado["saldo_str"] = "Error lectura"
    finally:
        await gestor_sesiones.cerrar_pestana_trabajo(page)

    return resultado, error_gal


@app.get("/saldos")
def obtener_saldos_cache_api():
    cache = cargar_saldos_cache()
    cache["ok"] = True
    cache["consultando"] = proceso_lock.locked()
    return cache


@app.post("/consultar-saldos")
async def consultar_saldos_api():
    global estado_global

    await asegurar_bot_libre(
        "El bot está ocupado en este momento (descargando un comprobante o consultando saldos). Esperá unos segundos."
    )

    async with proceso_lock:
        registrar_inicio_tarea_activa()
        estado_global["cancelar_proceso"] = False
        estado_global["proceso_activo"] = True
        estado_global["solicitando_token"] = False
        estado_global["token_ingresado"] = None
        actualizar_estado("Iniciando consulta de saldos (Interbanking + Galicia)...", 10)

        try:
            (res_bna, error_ib), (res_galicia, error_gal) = await asyncio.gather(
                consultar_saldos_interbanking(),
                consultar_saldos_galicia(),
            )

            datos_totales = res_bna + [res_galicia]
            ahora = datetime.now()
            hora_act = ahora.strftime("%H:%M:%S")
            fecha_act = ahora.strftime("%d/%m/%Y")

            payload = {
                "ok": True,
                "saldos": datos_totales,
                "hora_actualizacion": hora_act,
                "fecha_actualizacion": fecha_act,
                "umbral_minimo": UMBRAL_MINIMO,
                "error_ib": error_ib,
                "error_galicia": error_gal,
            }
            guardar_saldos_cache(payload)
            enviar_telegram_saldos(datos_totales, hora_act)

            actualizar_estado("¡Saldos actualizados!", 100)
            logger.info("Saldos actualizados con éxito (%d cuentas)", len(datos_totales))
            return payload
        except asyncio.CancelledError:
            logger.info("Consulta de saldos cancelada por el usuario.")
            raise HTTPException(status_code=499, detail="Consulta de saldos cancelada por el usuario.")
        except Exception as e:
            logger.error("Error en /consultar-saldos: %s\n%s", e, traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))
        finally:
            limpiar_tarea_activa()
            estado_global["proceso_activo"] = False
            estado_global["solicitando_token"] = False
            estado_global["token_ingresado"] = None


# =====================================================================
# AUTORIZACIÓN DE PROVEEDORES EN INTERBANKING (ABM -> AUTORIZACIONES)
# =====================================================================

async def _buscar_boton_autorizar_en_contexto(ctx):
    """Busca el botón/enlace exacto 'Autorizar' (sin confundirlo con 'Autorizaciones')."""
    rx_exacto = re.compile(r"^\s*Autorizar(\s+seleccionados)?\s*$", re.I)
    candidatos = [
        ctx.locator('input[type="button"][value="Autorizar" i], input[type="submit"][value="Autorizar" i]').first,
        ctx.get_by_role("button", name=rx_exacto).first,
        ctx.get_by_role("link", name=rx_exacto).first,
        ctx.locator("button, a").filter(has_text=rx_exacto).first,
        ctx.locator('input[type="image"][alt="Autorizar" i], img[alt="Autorizar" i]').first,
    ]
    for loc in candidatos:
        try:
            if await loc.is_visible():
                return loc
        except Exception:
            continue
    return None


async def _inspeccionar_sib1_autorizaciones(sib_page) -> dict:
    """
    Inspecciona la ventana sib1.interbanking.com.ar/index.jsp y todos sus frames.
    Devuelve:
      - {"estado": "sesion_expirada"} si rebotó a cas/logout o muestra 'Ingresar Nuevamente'
      - {"estado": "sin_registros"} si muestra el cartel 'No se encontraron registros.'
      - {"estado": "listo", "frame_tabla": fr, "frame_boton": fr_btn, "boton": btn} si hay tabla/botón
      - {"estado": "cargando"} si todavía no terminó de renderizar
    """
    url_actual = (sib_page.url or "").lower()
    if "cas/logout" in url_actual or "auth.interbanking.com.ar" in url_actual or "www.interbanking.com.ar" in url_actual:
        return {"estado": "sesion_expirada"}

    contextos = [sib_page] + list(sib_page.frames)

    for ctx in contextos:
        try:
            if await ctx.locator("a.buttonOK").first.is_visible():
                return {"estado": "sesion_expirada"}
        except Exception:
            pass
        try:
            link_reing = ctx.get_by_role("link", name=re.compile(r"Ingresar Nuevamente", re.I)).first
            if await link_reing.is_visible():
                return {"estado": "sesion_expirada"}
        except Exception:
            pass

    cuerpos = []
    for ctx in contextos:
        try:
            cuerpo = (await ctx.locator("body").inner_text(timeout=400)).strip()
            if not cuerpo:
                continue
            cuerpos.append((ctx, cuerpo))
            if re.search(r"ingresar\s+nuevamente|por\s+razones\s+de\s+seguridad", cuerpo, re.I):
                return {"estado": "sesion_expirada"}
            if re.search(
                r"no\s+se\s+encontraron\s+registros|no\s+existen\s+registros|no\s+hay\s+registros|sin\s+registros\s+pendientes",
                cuerpo,
                re.I,
            ):
                return {"estado": "sin_registros", "detalle": cuerpo[:160]}
        except Exception:
            continue

    frame_tabla = None
    frame_boton = None
    boton_aut = None

    for ctx in contextos:
        try:
            vis_cbs = await ctx.locator('input[type="checkbox"]:visible').count()
            if vis_cbs > 0 and frame_tabla is None:
                frame_tabla = ctx
        except Exception:
            pass
        if boton_aut is None:
            btn = await _buscar_boton_autorizar_en_contexto(ctx)
            if btn is not None:
                boton_aut = btn
                frame_boton = ctx

    if boton_aut is not None:
        return {
            "estado": "listo",
            "frame_tabla": frame_tabla,
            "frame_boton": frame_boton,
            "boton": boton_aut,
        }

    # Solo buscar lupa/Ver si NO hay casillas de selección ni botón Autorizar todavía
    if frame_tabla is None:
        for ctx, cuerpo in cuerpos:
            if re.search(r"listado\s+de\s+autorizaciones", cuerpo, re.I):
                for sel_lupa in (
                    'img#detail', '[id="detail"]', 'img[id*="detail" i]',
                    'tbody tr td:last-child img', 'tbody tr td:last-child svg',
                    'tbody tr td:last-child a', 'tbody tr td:last-child button',
                ):
                    try:
                        loc_lupa = ctx.locator(sel_lupa).first
                        if await loc_lupa.count() > 0:
                            return {"estado": "ver_pendiente", "link_ver": loc_lupa, "sel_ver": f"Listado->{sel_lupa}", "ctx_ver": ctx}
                    except Exception:
                        pass

        for ctx in contextos:
            for sel_ver in ('img#detail', '[id="detail"]', 'img[id*="detail" i]', 'a:has(img#detail)', 'button:has(img#detail)'):
                try:
                    el_ver = ctx.locator(sel_ver).first
                    if await el_ver.is_visible():
                        return {"estado": "ver_pendiente", "link_ver": el_ver, "sel_ver": sel_ver, "ctx_ver": ctx}
                except Exception:
                    pass
            try:
                link_ver = ctx.get_by_role("link", name=re.compile(r"^Ver$", re.I)).first
                if await link_ver.is_visible():
                    return {"estado": "ver_pendiente", "link_ver": link_ver, "sel_ver": "link Ver"}
            except Exception:
                pass

    return {"estado": "cargando"}


async def ejecutar_autorizacion_proveedores_interbanking() -> dict:
    context = None
    page = None
    sib_page = None
    try:
        actualizar_estado("Conectando con sesión de Interbanking...", 12)
        if True:
            context, page, _ = await gestor_sesiones.abrir_pestana_trabajo(
                "interbanking", {"width": 1366, "height": 820}
            )

            try:
                async def handle_dialog(dialog):
                    logger.info("Dialog de Interbanking (Autorizaciones): %s", dialog.message)
                    await dialog.accept()

                page.on("dialog", handle_dialog)

                token_ya_enviado = False
                inspeccion_final = None

                for intento in range(1, 4):
                    await verificar_cancelado()
                    actualizar_estado(f"Verificando sesión en Interbanking (intento {intento}/3)...", 18 + intento * 8)

                    await navegar_rapido(page, "https://web.interbanking.com.ar/", timeout_ms=35000)
                    est_web = await _esperar_estado_web_interbanking(page, timeout_seg=10.0)

                    if est_web == "logueado":
                        logger.info("Autorizaciones Interbanking: sesión activa reutilizada en segundo plano.")
                    else:
                        if "cas/logout" in (page.url or "").lower() or "www.interbanking.com.ar" in (page.url or "").lower():
                            await navegar_rapido(page, URL_LOGIN, timeout_ms=35000)
                            await asyncio.sleep(1.5)

                        try:
                            lnk_re = page.get_by_role("link", name=re.compile(r"Ingresar Nuevamente", re.I)).first
                            if await esperar_visible(lnk_re, 800):
                                await lnk_re.click()
                                await asyncio.sleep(1.5)
                        except Exception:
                            pass

                        token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)
                        await verificar_cancelado()

                        if "web.interbanking.com.ar" not in (page.url or "").lower():
                            await navegar_rapido(page, "https://web.interbanking.com.ar/", timeout_ms=35000)
                            await asyncio.sleep(1.5)
                            token_ya_enviado = await manejar_pantalla_seguridad_o_login(page, token_ya_enviado)

                    # Cerrar cartel de bienvenida si aparece
                    try:
                        btn_popup_close = page.get_by_test_id("welcome-popup__close-button").first
                        if await esperar_visible(btn_popup_close, 1800):
                            await btn_popup_close.click()
                            await asyncio.sleep(0.4)
                    except Exception:
                        pass

                    btn_admin = page.get_by_test_id("item-seccionAdministrativa").first
                    if not await esperar_visible(btn_admin, 12000):
                        logger.info("No se vio item-seccionAdministrativa en intento %d (URL=%s)", intento, page.url)
                        try:
                            await page.evaluate("try { sessionStorage.clear(); localStorage.clear(); } catch(e) {}")
                        except Exception:
                            pass
                        try:
                            await context.clear_cookies()
                        except Exception:
                            pass
                        token_ya_enviado = False
                        continue

                    actualizar_estado("Entrando a Sección Administrativa -> ABM...", 62)
                    btn_abm = page.get_by_test_id("abm").first
                    if not await esperar_visible(btn_abm, 500):
                        try:
                            await page.keyboard.press("Escape")
                        except Exception:
                            pass
                        await btn_admin.click(force=True)
                        await asyncio.sleep(0.4)

                    if not await esperar_visible(btn_abm, 8000):
                        logger.info("No se vio opción ABM en intento %d", intento)
                        continue

                    link_aut = page.get_by_role("link", name=re.compile(r"^\s*Autorizaciones\s*$", re.I)).first
                    if not await esperar_visible(link_aut, 500):
                        await btn_abm.click(force=True)
                        await asyncio.sleep(0.4)

                    if not await esperar_visible(link_aut, 6000):
                        link_aut = page.locator("a, button").filter(
                            has_text=re.compile(r"^\s*Autorizaciones\s*$", re.I)
                        ).first
                        if not await esperar_visible(link_aut, 4000):
                            logger.info("No se encontró link Autorizaciones en intento %d", intento)
                            continue

                    actualizar_estado("Abriendo ventana de Autorizaciones...", 70)
                    sib_page = None
                    url_antes_aut = page.url or ""
                    pages_antes_aut = list(context.pages)
                    href_aut = ""
                    try:
                        href_aut = (await link_aut.get_attribute("href")) or ""
                    except Exception:
                        pass

                    try:
                        await link_aut.scroll_into_view_if_needed(timeout=5000)
                    except Exception:
                        pass
                    await link_aut.click(force=True)

                    t_ini_pop = time.time()
                    while time.time() - t_ini_pop < 10.0:
                        nuevas_pags = [pg for pg in context.pages if pg not in pages_antes_aut]
                        if nuevas_pags:
                            sib_page = nuevas_pags[-1]
                            try:
                                sib_page.on("dialog", handle_dialog)
                            except Exception:
                                pass
                            logger.info("Autorizaciones abrió nueva pestaña: %s", sib_page.url)
                            break
                        if (page.url or "") != url_antes_aut:
                            sib_page = page
                            logger.info("Autorizaciones navegó en la misma pestaña: %s", page.url)
                            break
                        try:
                            if await page.locator('img#detail, [id="detail"]').first.is_visible():
                                sib_page = page
                                logger.info("Autorizaciones cargó lupa en la misma pestaña: %s", page.url)
                                break
                        except Exception:
                            pass
                        await asyncio.sleep(0.35)

                    if sib_page is None and href_aut and "http" in href_aut.lower():
                        await navegar_rapido(page, href_aut, timeout_ms=25000)
                        sib_page = page

                    if sib_page is None:
                        # Último recurso: inspeccionar igual la pestaña actual
                        sib_page = page
                        logger.info("Autorizaciones sin cambio de URL, inspeccionando pestaña actual: %s", page.url)

                    try:
                        await sib_page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    await asyncio.sleep(2.0)

                    # Esperar hasta ~25s a que carguen los frames internos y se abra la lupa/Ver
                    estado_sib = {"estado": "cargando"}
                    inicio_sib = time.time()
                    ver_clicks = 0
                    while time.time() - inicio_sib < 25.0:
                        await verificar_cancelado()
                        estado_sib = await _inspeccionar_sib1_autorizaciones(sib_page)
                        if estado_sib["estado"] == "ver_pendiente":
                            ver_clicks += 1
                            logger.info("Autorizaciones: detectado '%s' (clic #%d) en %s", estado_sib.get("sel_ver", "Ver"), ver_clicks, sib_page.url)
                            el_v = estado_sib["link_ver"]
                            try:
                                await el_v.scroll_into_view_if_needed(timeout=3000)
                            except Exception:
                                pass
                            clicked_ok = False
                            try:
                                box = await el_v.bounding_box()
                                if box and box["width"] > 0 and box["height"] > 0:
                                    cx = box["x"] + box["width"] / 2.0
                                    cy = box["y"] + box["height"] / 2.0
                                    await sib_page.mouse.click(cx, cy)
                                    clicked_ok = True
                                    logger.info("Autorizaciones: mouse.click en (%.1f, %.1f)", cx, cy)
                            except Exception as e_box:
                                logger.warning("mouse.click falló: %s", e_box)
                            try:
                                await el_v.evaluate("""el => {
                                    const target = el.closest('a,button') || el;
                                    target.dispatchEvent(new MouseEvent('mousedown', {bubbles:true, cancelable:true}));
                                    target.dispatchEvent(new MouseEvent('mouseup', {bubbles:true, cancelable:true}));
                                    target.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true}));
                                    if (typeof target.click === 'function') target.click();
                                }""")
                            except Exception:
                                pass
                            if not clicked_ok:
                                try:
                                    await el_v.click(force=True, timeout=4000)
                                except Exception:
                                    pass
                            await asyncio.sleep(2.0)
                            if ver_clicks <= 3:
                                inicio_sib = time.time()
                            continue
                        if estado_sib["estado"] != "cargando":
                            break
                        await asyncio.sleep(0.6)

                    if estado_sib["estado"] == "sesion_expirada":
                        logger.info("SIB1 cerró la sesión al abrir Autorizaciones (intento %d). Reingresando...", intento)
                        actualizar_estado("Interbanking reinició la sesión al abrir ABM. Reingresando...", 35)
                        token_ya_enviado = False
                        if sib_page != page:
                            try:
                                await sib_page.close()
                            except Exception:
                                pass
                        sib_page = None
                        try:
                            await page.evaluate("try { sessionStorage.clear(); localStorage.clear(); } catch(e) {}")
                        except Exception:
                            pass
                        try:
                            await context.clear_cookies()
                        except Exception:
                            pass
                        continue

                    inspeccion_final = estado_sib
                    break

                if not inspeccion_final or inspeccion_final["estado"] in ("cargando", "ver_pendiente"):
                    pag_captura = sib_page or page
                    try:
                        await pag_captura.screenshot(path=SCREENSHOT_ERROR, full_page=True)
                    except Exception:
                        pass
                    raise Exception(
                        "No se pudo detectar la tabla de Autorizaciones ni el cartel 'No se encontraron registros'. "
                        "Revisá ultimo_error.png y bot_log.txt."
                    )

                if inspeccion_final["estado"] == "sin_registros":
                    actualizar_estado("No hay proveedores pendientes para autorizar.", 100)
                    logger.info("Autorizaciones SIB1: No se encontraron registros pendientes.")
                    return {
                        "ok": True,
                        "sin_pendientes": True,
                        "cantidad": 0,
                        "message": "No hay proveedores pendientes para autorizar en Interbanking.",
                    }

                # Caso: hay proveedores pendientes para autorizar
                await verificar_cancelado()
                frame_tabla = inspeccion_final.get("frame_tabla")
                boton_aut = inspeccion_final.get("boton")
                if boton_aut is None:
                    raise Exception("No se encontró el botón Autorizar en la ventana de Autorizaciones.")

                actualizar_estado("Seleccionando todos los proveedores pendientes...", 82)

                # 1. Intentar casilla cabecera "seleccionar todos"
                selectores_cabecera = [
                    'th input[type="checkbox"]:visible',
                    'thead input[type="checkbox"]:visible',
                    'tr.titulo input[type="checkbox"]:visible',
                    'tr.header input[type="checkbox"]:visible',
                    'input[type="checkbox"][name*="all" i]:visible',
                    'input[type="checkbox"][name*="todos" i]:visible',
                    'input[type="checkbox"][id*="all" i]:visible',
                    'input[type="checkbox"][id*="todos" i]:visible',
                    'input[type="checkbox"][onclick*="todos" i]:visible',
                    'input[type="checkbox"][onclick*="all" i]:visible',
                    'input[type="checkbox"][onclick*="select" i]:visible',
                    'input[type="checkbox"][onclick*="check" i]:visible',
                    'input[type="checkbox"][onclick*="marcar" i]:visible',
                ]

                cabecera_usada = False
                tildados = 0
                if frame_tabla is not None:
                    for sel_cab in selectores_cabecera:
                        try:
                            loc_cab = frame_tabla.locator(sel_cab).first
                            if await loc_cab.is_visible() and await loc_cab.is_enabled():
                                await loc_cab.scroll_into_view_if_needed()
                                if not await loc_cab.is_checked():
                                    await loc_cab.click()
                                cabecera_usada = True
                                await asyncio.sleep(0.5)
                                break
                        except Exception:
                            continue

                    # Si no matcheó un selector explícito pero hay >=2 checkboxes y el primero tiene onclick/onchange (típico SIB1)
                    todos_cbs = [
                        cb for cb in await frame_tabla.locator('input[type="checkbox"]:visible').all()
                        if await cb.is_enabled()
                    ]
                    if not cabecera_usada and len(todos_cbs) >= 2:
                        try:
                            attr_onclick = (await todos_cbs[0].get_attribute("onclick") or "") + (
                                await todos_cbs[0].get_attribute("onchange") or ""
                            )
                            if attr_onclick.strip():
                                await todos_cbs[0].scroll_into_view_if_needed()
                                if not await todos_cbs[0].is_checked():
                                    await todos_cbs[0].click()
                                cabecera_usada = True
                                await asyncio.sleep(0.5)
                        except Exception:
                            pass

                    # 2. Verificar que TODOS los checkboxes habilitados hayan quedado tildados (respaldo individual)
                    todos_cbs_post = [
                        cb for cb in await frame_tabla.locator('input[type="checkbox"]:visible').all()
                        if await cb.is_enabled()
                    ]
                    for cb in todos_cbs_post:
                        try:
                            if not await cb.is_checked():
                                await cb.scroll_into_view_if_needed()
                                await cb.click()
                                await asyncio.sleep(0.12)
                            if await cb.is_checked():
                                tildados += 1
                        except Exception:
                            continue

                    if tildados == 0:
                        raise Exception("Se encontraron casillas en Autorizaciones pero no se pudo tildar ninguna.")

                else:
                    tildados = 1

                cantidad_estimada = (tildados - 1) if (cabecera_usada and tildados > 1) else tildados
                actualizar_estado(f"Tocando botón Autorizar ({cantidad_estimada} proveedor/es)...", 90)

                # Re-obtener el botón Autorizar por si el DOM se refrescó al tildar
                btn_final = await _buscar_boton_autorizar_en_contexto(inspeccion_final["frame_boton"])
                if btn_final is None:
                    for ctx in [sib_page] + list(sib_page.frames):
                        btn_final = await _buscar_boton_autorizar_en_contexto(ctx)
                        if btn_final is not None:
                            break
                if btn_final is None:
                    btn_final = boton_aut

                await btn_final.scroll_into_view_if_needed()
                await btn_final.click()
                await asyncio.sleep(2.5)

                # 3. Por si Interbanking muestra un paso extra de Confirmar / Aceptar o Token
                for ctx in [sib_page] + list(sib_page.frames):
                    try:
                        campo_tok = await buscar_campo_token(ctx)
                        if campo_tok is not None:
                            await esperar_y_completar_token(sib_page, campo_tok)
                            break
                    except Exception:
                        pass

                for ctx in [sib_page] + list(sib_page.frames):
                    try:
                        btn_conf = ctx.locator(
                            'input[type="button"][value="Confirmar" i], '
                            'input[type="submit"][value="Confirmar" i], '
                            'button:has-text("Confirmar"), '
                            'input[type="button"][value="Aceptar" i], '
                            'input[type="submit"][value="Aceptar" i]'
                        ).first
                        if await btn_conf.is_visible():
                            logger.info("Confirmando paso adicional en Autorizaciones SIB1...")
                            await btn_conf.click()
                            await asyncio.sleep(2.0)
                            break
                    except Exception:
                        pass

                # Verificar si quedaron proveedores pendientes (ej. cargados por el mismo usuario) sin volver a tocar nada
                cant_inicial = cantidad_estimada
                if frame_tabla is not None:
                    try:
                        tbody_cbs = await frame_tabla.locator('tbody input[type="checkbox"]:visible').count()
                        if tbody_cbs > 0:
                            cant_inicial = tbody_cbs
                    except Exception:
                        pass

                await asyncio.sleep(1.5)
                restantes = 0
                try:
                    post_sib = await _inspeccionar_sib1_autorizaciones(sib_page)
                    if post_sib.get("estado") == "sin_registros":
                        restantes = 0
                    elif post_sib.get("frame_tabla") is not None:
                        ft_post = post_sib["frame_tabla"]
                        try:
                            tbody_post = await ft_post.locator('tbody input[type="checkbox"]:visible').count()
                            if tbody_post > 0:
                                restantes = tbody_post
                            else:
                                all_post = await ft_post.locator('input[type="checkbox"]:visible').count()
                                restantes = max(0, all_post - 1) if all_post > 1 else all_post
                        except Exception:
                            pass
                    elif post_sib.get("estado") == "ver_pendiente":
                        # Volvió al Listado de Autorizaciones porque quedaron pendientes (ej. los propios)
                        try:
                            ctx_v = post_sib.get("ctx_ver") or sib_page
                            txt_cant = (await ctx_v.locator("tbody tr td").first.inner_text(timeout=400)).strip()
                            restantes = int(re.sub(r"\D", "", txt_cant) or "1")
                        except Exception:
                            restantes = 1
                except Exception:
                    restantes = 0

                parcial = restantes > 0
                autorizados = max(0, cant_inicial - restantes) if parcial else cant_inicial
                if parcial:
                    msg_fin = f"Autorizados {autorizados} de {cant_inicial} (quedan {restantes} sin autorizar, ej. tuyos)."
                    actualizar_estado(msg_fin, 100)
                    logger.info("Autorización parcial: %s", msg_fin)
                else:
                    msg_fin = f"¡Listo! Se autorizaron todos ({autorizados} proveedor/es)."
                    actualizar_estado(msg_fin, 100)
                    logger.info("Autorización completada con éxito (%d proveedor/es).", autorizados)

                return {
                    "ok": True,
                    "sin_pendientes": False,
                    "parcial": parcial,
                    "cantidad": autorizados,
                    "restantes": restantes,
                    "total_inicial": cant_inicial,
                    "message": msg_fin,
                }
            finally:
                if page is not None:
                    try:
                        page.remove_listener("dialog", handle_dialog)
                    except Exception:
                        pass
                if sib_page is not None and sib_page != page:
                    try:
                        await sib_page.close()
                    except Exception:
                        pass
                await gestor_sesiones.cerrar_pestana_trabajo(page)
    except asyncio.CancelledError:
        logger.info("Autorización de proveedores cancelada por el usuario.")
        raise HTTPException(status_code=499, detail="Autorización cancelada por el usuario.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error en /autorizar-proveedores: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/autorizar-proveedores")
async def autorizar_proveedores_api():
    global estado_global

    _, _ib_u, _ib_p = _ib_credenciales()
    if not _ib_u or not _ib_p:
        raise HTTPException(
            status_code=500,
            detail="Faltan credenciales de Interbanking. Cargalas en ⚙️ Ajustes o en tu archivo .env.",
        )

    await asegurar_bot_libre(
        "El bot ya está ejecutando otra tarea en este momento. Esperá a que termine o cancelala primero."
    )

    async with proceso_lock:
        registrar_inicio_tarea_activa()
        estado_global["cancelar_proceso"] = False
        estado_global["proceso_activo"] = True
        estado_global["solicitando_token"] = False
        estado_global["token_ingresado"] = None
        actualizar_estado("Preparando autorización de proveedores en Interbanking...", 8)
        try:
            return await ejecutar_autorizacion_proveedores_interbanking()
        finally:
            limpiar_tarea_activa()
            estado_global["proceso_activo"] = False
            estado_global["solicitando_token"] = False
            estado_global["token_ingresado"] = None


# =====================================================================
# AUTO-ACTUALIZACIÓN DEL BOT DESDE GITHUB (SIN TOCAR .env NI PERFILES)
# =====================================================================

def _extraer_version_codigo(codigo: str) -> str:
    m = re.search(r'^BOT_VERSION\s*=\s*["\']([^"\']+)["\']', codigo, re.MULTILINE)
    return m.group(1) if m else "desconocida"


def descargar_y_validar_actualizacion() -> dict:
    if not URL_BOT_ACTUALIZACION:
        return {"ok": False, "actualizado": False, "version": BOT_VERSION, "message": "URL de actualización no configurada."}

    sep = "&" if "?" in URL_BOT_ACTUALIZACION else "?"
    url = f"{URL_BOT_ACTUALIZACION}{sep}_t={int(time.time())}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "PortalsovichBotUpdater/1.0",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw_bytes = resp.read()

    nuevo_codigo = raw_bytes.decode("utf-8")
    if len(nuevo_codigo) < 10000 or "FastAPI" not in nuevo_codigo or "BOT_VERSION" not in nuevo_codigo:
        raise ValueError("El archivo descargado desde GitHub no parece ser un server_bot.py válido.")

    # Verificar sintaxis Python antes de sobrescribir el archivo local
    compile(nuevo_codigo, "server_bot.py", "exec")

    ruta_actual = os.path.abspath(__file__)
    try:
        with open(ruta_actual, "rb") as f:
            hash_actual = hashlib.sha256(f.read()).hexdigest()
    except Exception:
        hash_actual = ""

    nuevo_norm = nuevo_codigo.replace("\r\n", "\n").encode("utf-8")
    with open(ruta_actual, "r", encoding="utf-8", errors="ignore") as f:
        actual_norm = f.read().replace("\r\n", "\n").encode("utf-8")

    hash_actual_norm = hashlib.sha256(actual_norm).hexdigest()
    hash_nuevo_norm = hashlib.sha256(nuevo_norm).hexdigest()
    nueva_version = _extraer_version_codigo(nuevo_codigo)

    if hash_actual_norm == hash_nuevo_norm:
        return {
            "ok": True,
            "actualizado": False,
            "version": BOT_VERSION,
            "message": f"Ya tenés la última versión del bot (v{BOT_VERSION}).",
        }

    ruta_tmp = ruta_actual + ".new"
    with open(ruta_tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(nuevo_codigo)
    os.replace(ruta_tmp, ruta_actual)
    logger.info("Bot actualizado desde GitHub: v%s -> v%s", BOT_VERSION, nueva_version)
    return {
        "ok": True,
        "actualizado": True,
        "version_anterior": BOT_VERSION,
        "version": nueva_version,
        "message": f"Bot actualizado a v{nueva_version}. Reiniciando en segundo plano...",
    }


def _lanzar_reinicio_bot(delay_seg: float = 0.8):
    def _worker():
        time.sleep(delay_seg)
        ruta_script = os.path.abspath(__file__)
        env = os.environ.copy()
        env["BOT_SKIP_AUTOUPDATE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            helper = (
                "import time, subprocess, sys; "
                "time.sleep(2.2); "
                "kw = {'cwd': sys.argv[1]}; "
                "kw['creationflags'] = 0x08000000 if sys.platform == 'win32' else 0; "
                "subprocess.Popen([sys.executable, sys.argv[2]], **kw)"
            )
            kwargs = {"cwd": BASE_DIR, "env": env}
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000
            subprocess.Popen([sys.executable, "-c", helper, BASE_DIR, ruta_script], **kwargs)
        except Exception as e:
            logger.error("Error relanzando bot tras actualización: %s", e)
        finally:
            os._exit(0)

    threading.Thread(target=_worker, daemon=True).start()


@app.post("/actualizar-bot")
async def actualizar_bot_api():
    await asegurar_bot_libre(
        "El bot está ocupado en este momento. Esperá a que termine o cancelá la tarea antes de actualizar.",
        forzar=True,
    )
    try:
        res = await asyncio.to_thread(descargar_y_validar_actualizacion)
        if res.get("actualizado"):
            await gestor_sesiones.cerrar_solo_contextos_fondo()
            _lanzar_reinicio_bot(delay_seg=0.8)
        return res
    except Exception as e:
        logger.error("Error en /actualizar-bot: %s", e)
        raise HTTPException(status_code=500, detail=f"No se pudo actualizar el bot: {e}")


def _chequear_actualizacion_al_iniciar():
    if os.environ.get("BOT_SKIP_AUTOUPDATE") == "1":
        return
    try:
        res = descargar_y_validar_actualizacion()
        if res.get("actualizado"):
            logger.info("Nueva versión descargada al iniciar (%s). Relanzando...", res.get("version"))
            env = os.environ.copy()
            env["BOT_SKIP_AUTOUPDATE"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            kwargs = {"cwd": BASE_DIR, "env": env}
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000
            subprocess.Popen([sys.executable, os.path.abspath(__file__)], **kwargs)
            sys.exit(0)
    except Exception as e:
        logger.warning("No se pudo verificar actualización al iniciar (se usa versión local v%s): %s", BOT_VERSION, e)


def _iniciar_autoactualizacion_periodica(intervalo_seg: int = 1800):
    """Revisa silenciosamente cada 30 minutos si hay una versión nueva en GitHub y reinicia solo cuando está libre."""
    def _loop():
        while True:
            time.sleep(intervalo_seg)
            try:
                if proceso_lock.locked():
                    continue
                res = descargar_y_validar_actualizacion()
                if res.get("actualizado"):
                    logger.info("Auto-actualización periódica detectó v%s. Reiniciando...", res.get("version"))
                    _lanzar_reinicio_bot(delay_seg=0.5)
                    return
            except Exception as e:
                logger.warning("Chequeo periódico de actualización omitido: %s", e)

    threading.Thread(target=_loop, daemon=True).start()


if __name__ == "__main__":
    _chequear_actualizacion_al_iniciar()
    _iniciar_autoactualizacion_periodica(intervalo_seg=1800)
    logger.info("Iniciando servidor del bot v%s en http://127.0.0.1:5000 (headless=%s)", BOT_VERSION, BOT_HEADLESS)
    uvicorn.run(app, host="127.0.0.1", port=5000, use_colors=False)
