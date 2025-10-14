import os
import sys
import time
import requests
import pyodbc
from datetime import datetime
from requests.auth import HTTPBasicAuth
from dotenv import load_dotenv

# ===================== 1) Cargar configuración =====================
load_dotenv()

BASE_URL = os.getenv("JIRA_BASE_URL", "").rstrip("/")
EMAIL = os.getenv("JIRA_EMAIL", "")
TOKEN = os.getenv("JIRA_API_TOKEN", "")

AZURE_SQL_SERVER = os.getenv("AZURE_SQL_SERVER", "")
AZURE_SQL_DATABASE = os.getenv("AZURE_SQL_DATABASE", "")
AZURE_SQL_USER = os.getenv("AZURE_SQL_USER", "")
AZURE_SQL_PASSWORD = os.getenv("AZURE_SQL_PASSWORD", "")
AZURE_SQL_ODBC_DRIVER = os.getenv("AZURE_SQL_ODBC_DRIVER", "ODBC Driver 18 for SQL Server")

if not BASE_URL or not EMAIL or not TOKEN:
    print("Faltan variables JIRA en .env (JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN)")
    sys.exit(1)

if not (AZURE_SQL_SERVER and AZURE_SQL_DATABASE and AZURE_SQL_USER and AZURE_SQL_PASSWORD):
    print("Faltan variables SQL en .env (AZURE_SQL_SERVER, AZURE_SQL_DATABASE, AZURE_SQL_USER, AZURE_SQL_PASSWORD)")
    sys.exit(1)

# ===================== 2) Helpers =====================
def parse_jira_dt(dt_str: str):
    """
    Acepta formatos comunes devueltos por Jira, por ejemplo:
    - 2025-10-14T17:22:11.123+0000
    - 2025-10-14T17:22:11.123Z
    - 2025-10-14T17:22:11.123+00:00
    Devuelve datetime naive (sin tz) para que sea compatible con columnas DATETIME.
    """
    if not dt_str:
        return None
    s = dt_str.strip()
    try:
        # 'Z' (UTC) -> '+00:00'
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # '+0000' / '-0600' -> '+00:00' / '-06:00'
        if len(s) > 5 and (s[-5] in ['+', '-']) and s[-3] != ':':
            s = s[:-2] + ":" + s[-2:]
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=None)
    except Exception:
        try:
            # Fallback: elimina tz y parsea básico
            base = s
            for ch in ['+00:00', '-00:00']:
                base = base.replace(ch, '')
            if base.endswith('+0000') or base.endswith('-0000'):
                base = base[:-5]
            if base.endswith('Z'):
                base = base[:-1]
            return datetime.fromisoformat(base).replace(tzinfo=None)
        except Exception:
            return None

# ===================== 3) Conectar a Azure SQL =====================
def get_sql_connection():
    conn_str = (
        f"DRIVER={{{AZURE_SQL_ODBC_DRIVER}}};"
        f"SERVER={AZURE_SQL_SERVER};"
        f"DATABASE={AZURE_SQL_DATABASE};"
        f"UID={AZURE_SQL_USER};"
        f"PWD={AZURE_SQL_PASSWORD};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30;"
    )
    try:
        cn = pyodbc.connect(conn_str)
        return cn
    except pyodbc.Error as e:
        print("❌ Error conectando a SQL:", e)
        sys.exit(1)

# ===================== 4) Leer usuarios desde TXT =====================
def read_users_txt(path="users.txt"):
    """
    Acepta:
      - 'accountId;email'
      - 'accountId'
    Devuelve lista de dicts: [{'accountId': '...', 'email': '...'}, ...]
    """
    users = []
    if not os.path.exists(path):
        print(f"❌ No existe {path}. Crea ese archivo con accountIds (y opcional email).")
        sys.exit(1)

    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if ";" in line:
                accountId, email = line.split(";", 1)
                users.append({"accountId": accountId.strip(), "email": email.strip()})
            else:
                users.append({"accountId": line, "email": ""})

    if not users:
        print("❌ users.txt está vacío.")
        sys.exit(1)
    return users

# ===================== 5) Consulta JIRA con paginación =====================
def fetch_issues_for_user(account_id):
    """
    Trae issues asignados a ese usuario, excluyendo todo lo 'Done' (cualquier variante),
    usando statusCategory != Done, que es lo más robusto.
    """
    jql = f"assignee = {account_id} AND statusCategory != Done ORDER BY created DESC"
    search_url = f"{BASE_URL}/rest/api/3/search/jql"
    fields_list = ["summary", "status", "assignee", "project", "created", "updated"]
    fields_param = ",".join(fields_list)

    start_at = 0
    max_results = 100
    all_issues = []

    while True:
        params = {
            "jql": jql,
            "startAt": start_at,
            "maxResults": max_results,
            "fields": fields_param
        }
        resp = requests.get(
            search_url,
            params=params,
            auth=HTTPBasicAuth(EMAIL, TOKEN),
            headers={"Accept": "application/json"},
            timeout=30
        )
        if resp.status_code != 200:
            print("\n--- ERROR HTTP JIRA ---")
            print("Status:", resp.status_code)
            print("URL:", resp.url)
            print("Preview:", resp.text[:500])
            break

        data = resp.json()
        issues = data.get("issues", [])
        all_issues.extend(issues)

        total = data.get("total", len(all_issues))
        if len(all_issues) >= total:
            break

        start_at += max_results
        time.sleep(0.2)
    return all_issues

# ===================== 6) Upsert (INSERT/UPDATE) a SQL =====================
MERGE_SQL = """
MERGE dbo.ProyectosJiraTest AS T
USING (VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)) AS S([Key],[Proyect],[Status],[Summary],[Assignee],[Created],[Updated],[URL],[Email])
ON T.[Key] = S.[Key]
WHEN MATCHED THEN
    UPDATE SET
        [Proyect]  = S.[Proyect],
        [Status]   = S.[Status],
        [Summary]  = S.[Summary],
        [Assignee] = S.[Assignee],
        [Created]  = S.[Created],
        [Updated]  = S.[Updated],
        [URL]      = S.[URL],
        [Email]    = S.[Email]
WHEN NOT MATCHED THEN
    INSERT ([Key],[Proyect],[Status],[Summary],[Assignee],[Created],[Updated],[URL],[Email])
    VALUES (S.[Key],S.[Proyect],S.[Status],S.[Summary],S.[Assignee],S.[Created],S.[Updated],S.[URL],S.[Email]);
"""

def upsert_rows(conn, rows):
    """
    rows: lista de tuplas con el orden:
    ([Key],[Proyect],[Status],[Summary],[Assignee],[Created],[Updated],[URL],[Email])
    """
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(MERGE_SQL, r)
        conn.commit()

# ===================== 7) Transformar issues de JIRA a filas SQL =====================
def map_issue_to_row(base_url, issue, email_from_list=""):
    """
    Convierte un issue JSON a la tupla que insertaremos en SQL.
    """
    fields = issue.get("fields", {}) or {}
    key = issue.get("key", issue.get("id", "")) or ""

    project_key = ((fields.get("project") or {}).get("key")) or ""
    status_name = ((fields.get("status") or {}).get("name")) or ""
    summary = (fields.get("summary") or "")
    # Por seguridad, si resumen fuera larguísimo, puedes recortar (tu columna es NVARCHAR(MAX), así que no es necesario)
    assignee_name = ((fields.get("assignee") or {}).get("displayName")) or ""

    created_raw = fields.get("created") or None
    updated_raw = fields.get("updated") or None
    created = parse_jira_dt(created_raw)
    updated = parse_jira_dt(updated_raw)

    url = f"{base_url}/browse/{key}"
    email_final = email_from_list or ""

    return (
        key,            # [Key]      (PK)
        project_key,    # [Proyect]
        status_name,    # [Status]
        summary,        # [Summary]
        assignee_name,  # [Assignee]
        created,        # [Created]  -> datetime naive
        updated,        # [Updated]  -> datetime naive
        url,            # [URL]
        email_final     # [Email]
    )

# ===================== 8) Flujo principal =====================
def main():
    conn = get_sql_connection()
    print("Conectado a SQL.")

    users = read_users_txt("users.txt")
    print(f"👥 Usuarios en users.txt: {len(users)}")

    total_insertados = 0
    total_consultados = 0

    for u in users:
        account_id = u["accountId"]
        email_txt = u["email"]
        print(f"\n🔎 Consultando JIRA para accountId: {account_id} ... (excluyendo Done)")

        issues = fetch_issues_for_user(account_id)
        print(f"   → Tareas encontradas (no Done): {len(issues)}")
        total_consultados += len(issues)

        rows = [map_issue_to_row(BASE_URL, it, email_txt) for it in issues]

        if rows:
            upsert_rows(conn, rows)
            total_insertados += len(rows)
            print(f"   → Guardadas/actualizadas en SQL: {len(rows)}")

    conn.close()
    print("\n====================")
    print(f"✅ Listo. Issues procesados: {total_consultados}")
    print(f"🗂️  Filas upsert en SQL: {total_insertados}")
    print("====================\n")

if __name__ == "__main__":
    main()

