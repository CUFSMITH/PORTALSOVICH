"""
Diagnóstico de solo lectura de Odoo. No modifica nada.
Lee ODOO_URL, ODOO_DB, ODOO_USER, ODOO_API_KEY del archivo .env (misma carpeta).
Uso:  python odoo_diagnostico.py
"""
import os
import xmlrpc.client

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

URL = (os.getenv("ODOO_URL") or "").rstrip("/")
DB = os.getenv("ODOO_DB") or ""
USER = os.getenv("ODOO_USER") or ""
KEY = os.getenv("ODOO_API_KEY") or ""

if not (URL and DB and USER and KEY):
    raise SystemExit("Faltan ODOO_URL / ODOO_DB / ODOO_USER / ODOO_API_KEY en el .env")

common = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common")
print("Versión Odoo:", common.version().get("server_version"))
uid = common.authenticate(DB, USER, KEY, {})
if not uid:
    raise SystemExit("No se pudo autenticar: revisá DB, usuario y API key.")
print("Login OK, uid =", uid)

m = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object")


def call(model, method, *args, **kw):
    return m.execute_kw(DB, uid, KEY, model, method, list(args), kw)


campos = call("account.payment", "fields_get", attributes=["string", "type", "selection"])
print("\n== Campos de pagos relacionados con comprobante/estado/envio/cuit ==")
for nombre, info in sorted(campos.items()):
    txt = (nombre + " " + info.get("string", "")).lower()
    if any(k in txt for k in ("comprob", "estado", "envi", "cuit", "vat", "adjunt")):
        print(f"- {nombre}: {info.get('string')} [{info.get('type')}]", info.get("selection") or "")

print("\n== Últimos 5 pagos (campos básicos) ==")
for p in call("account.payment", "search_read", [], fields=["name", "date", "partner_id", "amount"], limit=5, order="id desc"):
    print(p)
