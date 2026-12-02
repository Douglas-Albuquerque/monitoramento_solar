import os
import json
import base64
import pickle
from datetime import datetime, timedelta

from flask import Flask, render_template, make_response
from dotenv import load_dotenv
import mysql.connector

# Caminho do .env (na raiz do projeto: ~/solar-dashboard/.env)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_PATH)

USINA_URLS = {
    "UFV CASA 4": "https://home.solarmanpv.com/plant/infos/data",
    "UFV-ATLANTA": "http://server.growatt.com",
    "UFV-HELENA-1": "http://server.growatt.com",
    "UFV HELENA-2": "https://web3.isolarcloud.com.hk/#/plantList",
}

app = Flask(__name__)
# cache de 7 dias para logo/ícones em /static
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = timedelta(days=7)

# Link do logo para o sistema de paradas (antes fixo no template)
PARADAS_URL = os.getenv("PARADAS_URL", "#")  # defina no .env

# Cache do resultado da leitura do cookie jar, invalidado pelo mtime do arquivo
_cookies_cache = {"mtime": None, "info": None}


@app.after_request
def cabecalhos_seguranca(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Permissions-Policy", "geolocation=(), camera=(), microphone=()"
    )
    return resp


def verificar_expiracao_cookies_web():
    """
    Retorna info de expiração dos cookies do Solarman.

    O cookie jar traz um access token de vida curta (~5h) e um refresh
    token de vida longa (~180 dias); na prática a sessão se renova sozinha
    via refresh token bem depois do access token vencer. Por isso usamos o
    EXP MAIS DISTANTE entre os JWTs do jar, não o primeiro encontrado.
    """
    cookie_path = os.path.join(BASE_DIR, "cookies", "cookies_solarman.pkl")

    try:
        mtime = os.path.getmtime(cookie_path)
    except OSError:
        return None

    if _cookies_cache["mtime"] != mtime:
        _cookies_cache["mtime"] = mtime
        _cookies_cache["info"] = _ler_maior_exp(cookie_path)

    maior_exp_date = _cookies_cache["info"]
    if maior_exp_date is None:
        return None

    agora = datetime.now()
    dias_restantes = (maior_exp_date - agora).days
    return {
        "dias_restantes": dias_restantes,
        "expira_em": maior_exp_date.strftime("%d/%m/%Y"),
        "cor": (
            "success"
            if dias_restantes > 10
            else ("warning" if dias_restantes > 5 else "danger")
        ),
    }


def _ler_maior_exp(cookie_path):
    """Lê o cookie jar e devolve o maior `exp` entre os JWTs (ou None)."""
    try:
        with open(cookie_path, "rb") as f:
            cookies = pickle.load(f)

        maior_exp_date = None
        for cookie in cookies:
            if "value" in cookie and cookie["value"].startswith("eyJ"):
                try:
                    payload_b64 = cookie["value"].split(".")[1]
                    payload_b64 += "=" * (4 - len(payload_b64) % 4)
                    payload_json = base64.b64decode(payload_b64).decode("utf-8")
                    payload = json.loads(payload_json)

                    if "exp" in payload:
                        exp_date = datetime.fromtimestamp(payload["exp"])
                        if maior_exp_date is None or exp_date > maior_exp_date:
                            maior_exp_date = exp_date
                except (ValueError, IndexError, KeyError, TypeError):
                    continue
        return maior_exp_date
    except Exception:
        return None


def get_db_connection():
    return mysql.connector.connect(
        unix_socket="/var/run/mysqld/mysqld.sock",
        user=os.getenv("DB_USER", "solar_user"),
        password=os.getenv("DB_PASS"),
        database=os.getenv("DB_NAME", "solar_monitor"),
    )
    
def get_placas_usina(conn, nome_usina: str):
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT codigo_placa, status, updated_at
        FROM placas_status
        WHERE nome_usina = %s
        ORDER BY codigo_placa
        """,
        (nome_usina,),
    )
    rows = cur.fetchall()
    cur.close()
    return rows


def get_status_usinas(conn):
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """
        SELECT nome_usina, status, updated_at
        FROM usinas_status
        ORDER BY nome_usina
        """
    )
    rows = cur.fetchall()
    cur.close()
    return rows


INFO_EXTRA = {
    "UFV-ATLANTA": {"descricao": "Atlanta SEDE", "maps_env": "MAPS_UFV_ATLANTA"},
    "UFV CASA 4": {"descricao": "Casa Mardonio", "maps_env": "MAPS_UFV_CASA4"},
    "UFV-HELENA-1": {"descricao": "Lado Casa Mardonio", "maps_env": "MAPS_UFV_HELENA1"},
    "UFV HELENA-2": {"descricao": "Galpões", "maps_env": "MAPS_UFV_HELENA2"},
}

# O robô coleta a cada ~15 min; sem coleta há mais que isso, o painel avisa.
COLETA_ATRASADA_MIN = int(os.getenv("COLETA_ATRASADA_MIN", "45"))

# Intervalo de atualização automática do painel (segundos)
REFRESH_SEGUNDOS = 120


def get_desde_status(conn, nome_usina, status_atual):
    """
    Desde quando a usina está no status atual.

    O robô só grava no histórico (linhas com mensagem NULL) quando o status
    da usina muda, então a última linha dessa usina marca o início do status
    atual. Linhas 'Placa X' da CASA 4 são por placa e ficam de fora.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT status, changed_at
        FROM usinas_status_historico
        WHERE nome_usina = %s
          AND mensagem IS NULL
        ORDER BY changed_at DESC
        LIMIT 1
        """,
        (nome_usina,),
    )
    row = cur.fetchone()
    cur.close()
    if row and row[0] == status_atual:
        return row[1]
    return None


def formatar_duracao(inicio, agora=None):
    """'12 min', '3h 05min', '2d 4h'."""
    if not inicio:
        return ""
    agora = agora or datetime.now()
    minutos = max(0, int((agora - inicio).total_seconds() // 60))
    if minutos < 60:
        return f"{minutos} min"
    horas, minutos = divmod(minutos, 60)
    if horas < 24:
        return f"{horas}h {minutos:02d}min"
    dias, horas = divmod(horas, 24)
    return f"{dias}d {horas}h"


app.jinja_env.filters["duracao"] = formatar_duracao


def contexto_painel():
    """Dados do painel; usado pela página inteira e pela atualização parcial."""
    conn = get_db_connection()
    try:
        usinas = get_status_usinas(conn)
        for u in usinas:
            nome = u["nome_usina"]
            u["placas"] = (
                get_placas_usina(conn, nome) if nome == "UFV CASA 4" else []
            )
            u["desde"] = get_desde_status(conn, nome, u["status"])
    finally:
        conn.close()

    for u in usinas:
        nome = u["nome_usina"]
        extra = INFO_EXTRA.get(nome, {})
        u["url_monitor"] = USINA_URLS.get(nome)
        u["descricao"] = extra.get("descricao", "")
        u["maps_url"] = os.getenv(extra["maps_env"], "") if extra else ""
        u["placas_online"] = sum(1 for p in u["placas"] if p["status"] == "ONLINE")

    agora = datetime.now()
    contagem = {"ONLINE": 0, "OFFLINE": 0, "ERRO": 0}
    for u in usinas:
        contagem[u["status"] if u["status"] in contagem else "ERRO"] += 1

    ultima_coleta = max(
        (u["updated_at"] for u in usinas if u.get("updated_at")), default=None
    )
    coleta_atrasada = bool(
        ultima_coleta
        and agora - ultima_coleta > timedelta(minutes=COLETA_ATRASADA_MIN)
    )

    return {
        "usinas": usinas,
        "contagem": contagem,
        "ultima_coleta": ultima_coleta,
        "coleta_atrasada": coleta_atrasada,
        "agora": agora,
        "cookies_info": verificar_expiracao_cookies_web(),
    }


@app.route("/")
def dashboard():
    return render_template(
        "index.html",
        paradas_url=PARADAS_URL,
        refresh_segundos=REFRESH_SEGUNDOS,
        **contexto_painel(),
    )


@app.route("/painel")
def painel_parcial():
    """Só o miolo do painel (HTML), para a atualização sem recarregar a página."""
    resp = make_response(render_template("_painel.html", **contexto_painel()))
    resp.headers["Cache-Control"] = "no-store"
    return resp


if __name__ == "__main__":
    # NUNCA ligar debug em produção: o debugger do Werkzeug permite executar
    # código Python remotamente. Use FLASK_DEBUG=1 só em ambiente local.
    app.run(
        host=os.getenv("WEBAPP_HOST", "0.0.0.0"),
        port=int(os.getenv("WEBAPP_PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
        threaded=True,
    )
