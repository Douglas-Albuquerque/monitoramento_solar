#!/usr/bin/env python3
"""
Robô Solar Dashboard - Coleta status das usinas e grava no MariaDB.
"""
import os
import base64
import json
import fcntl
import signal
import requests
import logging
from logging.handlers import RotatingFileHandler
from requests.exceptions import HTTPError
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
import mysql.connector
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import (
    TimeoutException,
    NoSuchElementException,
)  # [file:20]
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

# Diretório e arquivo de log
LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "robo_status.log")

# Configuração básica de logging
logger = logging.getLogger("robo_solar")
logger.setLevel(logging.INFO)

# Evitar handlers duplicados
if not logger.handlers:
    # Log em arquivo com rotação
    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # Log no console (terminal)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

# ========== CONFIGURAÇÃO DAS USINAS ==========
USINAS = [
    {
        "nome": "UFV-ATLANTA",
        "responsavel": os.getenv("RESPONSAVEL_UFV_ATLANTA", ""),
        "tipo": "growatt_api",
        "plant_id": 310511,  # plant_id da API
        "token_env": "GROWATT_TOKEN_ATLANTA",
        "limite_kw_online": 0.1,  # >0.1 kW consideramos ONLINE
        # dados para fallback via Selenium (se quiser ativar depois):
        "url_login": "http://server.growatt.com",
        "usuario_env": "SITE1_USER",
        "senha_env": "SITE1_PASS",
        "user_sel": "input[name='username']",
        "pass_sel": "input[name='password']",
        "btn_sel": "button.hasColorBtn.loginB",
        "status_sel": "span.green",
        "online_texto": "connected",
    },
    {
        "nome": "UFV CASA 4",
        "responsavel": os.getenv("RESPONSAVEL_UFV_CASA4", ""),
        "url_dashboard": "https://home.solarmanpv.com/plant/infos/data",
        "usa_cookies": True,
        "cookie_file": "cookies/cookies_solarman.pkl",
        "status_sel": "span.station-status",
        "online_texto": "normal",
    },
    {
        "nome": "UFV-HELENA-1",
        "responsavel": os.getenv("RESPONSAVEL_UFV_HELENA1", ""),
        "tipo": "growatt_api",
        "plant_id": 2480414,
        "token_env": "GROWATT_TOKEN_HELENA1",
        "limite_kw_online": 0.1,
        # fallback Selenium pode ser reativado depois se quiser:
        "url_login": "http://server.growatt.com",
        "usuario_env": "SITE3_USER",
        "senha_env": "SITE3_PASS",
        "user_sel": "input[name='username']",
        "pass_sel": "input[name='password']",
        "btn_sel": "button.hasColorBtn.loginB",
        "status_sel": "span.green",
        "online_texto": "connected",
    },
    {
        "nome": "UFV HELENA-2",
        "responsavel": os.getenv("RESPONSAVEL_UFV_HELENA2", ""),
        "url_login": "https://web3.isolarcloud.com.hk/#/login",
        "usuario_env": "SITE4_USER",
        "senha_env": "SITE4_PASS",
        "user_sel": "input[placeholder='Account']",
        "pass_sel": "input[placeholder='Password']",
        "btn_sel": "div.el-form-item__content button.el-button",
        "status_sel": "td.el-table_1_column_4.plant-list-cell.el-table__cell div.plant-status-column",
        "online_texto": "Normal",
    },
]
# =============================================


def get_db_connection():
    return mysql.connector.connect(
        unix_socket="/var/run/mysqld/mysqld.sock",
        user=os.getenv("DB_USER", "solar_user"),
        password=os.getenv("DB_PASS"),
        database=os.getenv("DB_NAME", "solar_monitor"),
    )


def obter_status_anterior(nome_usina: str) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT status
        FROM usinas_status
        WHERE nome_usina = %s
        """,
        (nome_usina,),
    )
    row = cur.fetchone()
    cur.close()
    conn.close()
    return row[0] if row else None


def salvar_status(nome_usina: str, status: str):
    conn = get_db_connection()
    cur = conn.cursor()
    agora = datetime.now()
    cur.execute(
        """
        INSERT INTO usinas_status (nome_usina, status, updated_at)
        VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE
            status = VALUES(status),
            updated_at = VALUES(updated_at)
        """,
        (nome_usina, status, agora),
    )
    conn.commit()
    cur.close()
    conn.close()

def salvar_status_placa(nome_usina: str, codigo_placa: str, status: str):
    conn = get_db_connection()
    cur = conn.cursor()
    agora = datetime.now()
    cur.execute(
        """
        INSERT INTO placas_status (nome_usina, codigo_placa, status, updated_at)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            status = VALUES(status),
            updated_at = VALUES(updated_at)
        """,
        (nome_usina, codigo_placa, status, agora),
    )
    conn.commit()
    cur.close()
    conn.close()

def salvar_status_historico(
    nome_usina: str, status: str, origem: str = None, mensagem: str = None
):
    """
    Salva uma linha de histórico sempre que o status mudar.
    """
    conn = get_db_connection()
    cur = conn.cursor()
    agora = datetime.now()

    cur.execute(
        """
        INSERT INTO usinas_status_historico
            (nome_usina, status, changed_at, origem, mensagem)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (nome_usina, status, agora, origem, mensagem),
    )

    conn.commit()
    cur.close()
    conn.close()


GROWATT_API_BASE = "https://openapi.growatt.com/v1"

# Impede que o cron dispare uma nova execução enquanto a anterior ainda
# estiver rodando (ex.: travada no Selenium), o que acumulava processos
# Chrome zumbis e esgotava a memória do servidor.
LOCK_PATH = os.path.join(os.path.dirname(__file__), "coletor.lock")

# Tempo máximo (segundos) para checar UMA usina. Se estourar, aborta só
# aquela usina (mantém o status anterior) e segue para as demais, em vez
# de travar o processo inteiro indefinidamente.
TIMEOUT_POR_USINA_SEGUNDOS = 180


class VerificacaoTimeoutError(Exception):
    pass


def _timeout_handler(signum, frame):
    raise VerificacaoTimeoutError("Tempo limite excedido ao checar usina")


def checar_com_timeout(func, cfg, segundos=TIMEOUT_POR_USINA_SEGUNDOS):
    """
    Executa uma função de checagem de usina com um timeout de segurança.
    A exceção é levantada dentro da própria função checada, então os blocos
    finally (que fecham o driver do Selenium) ainda são executados.
    """
    nome = cfg.get("nome", "?")
    old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(segundos)
    try:
        return func(cfg)
    except VerificacaoTimeoutError:
        logger.error(
            f"[{nome}] TIMEOUT: checagem excedeu {segundos}s, abortando esta usina."
        )
        raise
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)


# Quando o Solarman responde com a página de rate limit ("Solicitações
# muito frequentes"), o robô para de bater na CASA 4 por algumas horas em
# vez de insistir a cada 15 min e piorar o bloqueio. O cooldown é persistido
# em disco para sobreviver entre execuções (cada execução é um processo novo).
CASA4_RATE_LIMIT_PATH = os.path.join(os.path.dirname(__file__), "casa4_rate_limit.json")
CASA4_RATE_LIMIT_COOLDOWN_HORAS = 3
CASA4_RATE_LIMIT_TEXTO = "solicitações muito frequentes"


def casa4_bloqueado_por_rate_limit():
    """Retorna o datetime até quando pular a CASA 4, ou None se não há bloqueio ativo."""
    if not os.path.exists(CASA4_RATE_LIMIT_PATH):
        return None
    try:
        with open(CASA4_RATE_LIMIT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        bloqueado_ate = datetime.fromisoformat(data["bloqueado_ate"])
        if datetime.now() < bloqueado_ate:
            return bloqueado_ate
    except Exception:
        pass
    return None


def registrar_rate_limit_casa4(horas: int = CASA4_RATE_LIMIT_COOLDOWN_HORAS):
    bloqueado_ate = datetime.now() + timedelta(hours=horas)
    with open(CASA4_RATE_LIMIT_PATH, "w", encoding="utf-8") as f:
        json.dump({"bloqueado_ate": bloqueado_ate.isoformat()}, f)
    return bloqueado_ate


# Evita mandar o alerta de "cookies mortos de verdade" (redirecionado pra
# tela de login) a cada 15 min enquanto ninguém renova. Só alerta de novo
# depois que o arquivo de cookies for reescrito (mtime diferente), ou seja,
# uma vez por "geração" de cookie.
CASA4_COOKIES_MORTOS_PATH = os.path.join(
    os.path.dirname(__file__), "casa4_cookies_mortos_alertado.json"
)


def casa4_ja_alertou_cookies_mortos(cookie_path: str) -> bool:
    if not os.path.exists(CASA4_COOKIES_MORTOS_PATH):
        return False
    try:
        with open(CASA4_COOKIES_MORTOS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        mtime_atual = os.path.getmtime(cookie_path)
        return data.get("cookie_mtime") == mtime_atual
    except Exception:
        return False


def casa4_marcar_alertou_cookies_mortos(cookie_path: str):
    try:
        mtime_atual = os.path.getmtime(cookie_path)
    except OSError:
        mtime_atual = None
    with open(CASA4_COOKIES_MORTOS_PATH, "w", encoding="utf-8") as f:
        json.dump({"cookie_mtime": mtime_atual}, f)


def get_growatt_headers(cfg: dict):
    token_env = cfg.get("token_env")
    if not token_env:
        raise RuntimeError(f"token_env não definido para {cfg['nome']}")
    token = os.getenv(token_env)
    if not token:
        raise RuntimeError(f"Variável {token_env} não encontrada no .env")
    return {"token": token}


def checar_usina_growatt_api(cfg: dict) -> str:
    nome = cfg["nome"]
    plant_id = cfg["plant_id"]
    limite_kw = cfg.get("limite_kw_online", 0.1)

    limite_minutos_offline = 10
    limite_minutos_erro = 240

    try:
        url = f"{GROWATT_API_BASE}/plant/data"
        params = {"plant_id": plant_id}
        resp = requests.get(
            url,
            headers=get_growatt_headers(cfg),
            params=params,
            timeout=15,
        )

        try:
            resp.raise_for_status()
        except HTTPError as http_err:
            status_code = resp.status_code
            msg = f"[{nome}] HTTP ERRO API Growatt ({status_code}): {http_err}"
            logger.error(msg)
            if 500 <= status_code < 600:
                msg2 = f"[{nome}] API 5xx, tentando fallback via Selenium..."
                logger.warning(msg2)
                try:
                    return checar_usina(cfg)  # fallback Selenium (se configurado)
                except Exception as e2:
                    msg3 = f"[{nome}] Fallback Selenium também falhou: {e2}"
                    logger.error(msg3)
                    status_antigo = obter_status_anterior(nome)
                    return status_antigo or "ERRO"
            return "ERRO"

        payload = resp.json()
        if payload.get("error_code") != 0:
            err = payload.get("error_msg")
            msg = f"[{nome}] ERRO API: {err}"
            logger.error(msg)
            if err == "error_frequently_access":
                msg2 = f"[{nome}] Rate limit na API, tentando fallback via Selenium..."
                logger.warning(msg2)
                try:
                    return checar_usina(cfg)
                except Exception as e2:
                    msg3 = f"[{nome}] Fallback Selenium também falhou: {e2}"
                    logger.error(msg3)
                    status_antigo = obter_status_anterior(nome)
                    return status_antigo or "ERRO"
            return "ERRO"

        data = payload.get("data", {}) or {}
        current_power = float(data.get("current_power", 0) or 0)
        last_update_raw = (data.get("last_update_time") or "").strip()

        msg = (
            f"[{nome}] current_power = {current_power} kW, "
            f"last_update_time = {last_update_raw}"
        )
        logger.info(msg)

        minutos_diferenca = None
        if last_update_raw:
            try:
                dt_local = datetime.strptime(last_update_raw, "%Y-%m-%d %H:%M:%S")
                dt_local = dt_local.replace(tzinfo=timezone(timedelta(hours=-3)))
                agora_local = datetime.now(timezone(timedelta(hours=-3)))
                minutos_diferenca = (agora_local - dt_local).total_seconds() / 60.0
            except Exception as e:
                msg = f"[{nome}] ERRO ao parsear last_update_time: {e}"
                logger.error(msg)
                minutos_diferenca = None

        if (
            minutos_diferenca is not None
            and minutos_diferenca <= limite_minutos_offline
        ):
            return "ONLINE"

        if current_power > limite_kw:
            return "ONLINE"

        if (
            minutos_diferenca is not None
            and limite_minutos_offline < minutos_diferenca <= limite_minutos_erro
        ):
            return "OFFLINE"

        if minutos_diferenca is not None and minutos_diferenca > limite_minutos_erro:
            return "ERRO"

        status_antigo = obter_status_anterior(nome)
        msg = f"[{nome}] Sem info confiável, mantendo status anterior: {status_antigo}"
        logger.warning(msg)
        return status_antigo or "ERRO"

    except Exception as e:
        msg = f"[{nome}] ERRO API Growatt: {e}"
        logger.error(msg)
        try:
            msg2 = f"[{nome}] Tentando Selenium como último recurso..."
            logger.warning(msg2)
            return checar_usina(cfg)
        except Exception as e2:
            msg3 = f"[{nome}] Selenium também falhou: {e2}"
            logger.error(msg3)
            return "ERRO"


def get_evolution_config():
    """
    Lê a configuração da Evolution API do .env.

    Sem defaults embutidos de propósito: URL, instância, chave de API e
    número de destino são segredo/configuração de ambiente, não código.
    Se faltar qualquer variável, loga quais faltam e devolve None — o
    alerta se perde, mas a coleta de status continua normalmente.
    """
    obrigatorias = {
        "EVOLUTION_BASE_URL": "base_url",
        "EVOLUTION_INSTANCE": "instance",
        "EVOLUTION_API_KEY": "api_key",
        "WHATSAPP_NUMBER_ALERTA": "numero",
    }
    cfg = {}
    faltando = []
    for env_var, chave in obrigatorias.items():
        valor = os.getenv(env_var)
        if not valor:
            faltando.append(env_var)
        cfg[chave] = valor

    if faltando:
        logger.error(
            "[WHATSAPP] Variáveis ausentes no .env: "
            f"{', '.join(faltando)}. Alerta NÃO enviado."
        )
        return None

    return cfg


def enviar_whatsapp_alerta(
    nome_usina: str, status_novo: str, status_antigo: str = None, responsavel: str = ""
):
    evo = get_evolution_config()
    if evo is None:
        return

    url = f"{evo['base_url']}/message/sendText/{evo['instance']}"

    texto = (
        "ALERTA MONITORAMENTO SOLAR\n\n"
        f"Usina: {nome_usina}\n"
        f"Status atual: {status_novo}\n"
        f"Responsável técnico: {responsavel or 'não cadastrado'}\n"
        f"Data/hora: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    )

    payload = {
        "number": evo["numero"],
        "text": texto,
        "options": {
            "delay": 1200,
            "presence": "composing",
            "linkPreview": False,
        },
    }

    headers = {
        "apikey": evo["api_key"],
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        msg = f"[WHATSAPP] HTTP {resp.status_code} - {resp.text}"
        logger.info(msg)
    except Exception as e:
        msg = f"[WHATSAPP] Erro ao enviar alerta: {e}"
        logger.error(msg)


def enviar_whatsapp_alerta_cookies_expirados(nome_usina: str, responsavel: str = ""):
    """
    Alerta específico para cookies realmente inválidos (redirecionado para
    a tela de login). Separado do alerta de status da usina para não ser
    confundido com uma queda real de produção.
    """
    evo = get_evolution_config()
    if evo is None:
        return

    url = f"{evo['base_url']}/message/sendText/{evo['instance']}"

    texto = (
        "ALERTA MONITORAMENTO SOLAR\n\n"
        f"Usina: {nome_usina}\n"
        "Os cookies de acesso ao Solarman expiraram de verdade "
        "(a sessão caiu na tela de login). É necessário renovar "
        "manualmente seguindo cookies/manual_att_coockies.txt.\n"
        f"Responsável técnico: {responsavel or 'não cadastrado'}\n"
        f"Data/hora: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    )

    payload = {
        "number": evo["numero"],
        "text": texto,
        "options": {
            "delay": 1200,
            "presence": "composing",
            "linkPreview": False,
        },
    }

    headers = {
        "apikey": evo["api_key"],
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        msg = f"[WHATSAPP] HTTP {resp.status_code} - {resp.text}"
        logger.info(msg)
    except Exception as e:
        msg = f"[WHATSAPP] Erro ao enviar alerta de cookies: {e}"
        logger.error(msg)


def criar_driver():
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--remote-debugging-port=9222")

    options.binary_location = "/usr/bin/google-chrome"

    service = Service(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=options)
    return driver


def checar_usina(cfg: dict) -> str:
    """Faz login em uma usina e detecta se está ONLINE ou OFFLINE."""
    driver = criar_driver()
    status_final = "ERRO"

    nome = cfg["nome"]
    debug_dir = os.path.join(os.path.dirname(__file__), "..", "debug")
    os.makedirs(debug_dir, exist_ok=True)

    try:
        msg = f"[{nome}] 1. Acessando URL: {cfg['url_login']}"
        logger.info(msg)
        driver.get(cfg["url_login"])

        import time

        msg = f"[{nome}] 1.5. Aguardando SPA carregar..."
        logger.info(msg)
        time.sleep(8)

        try:
            msg = f"[{nome}] 1.6. Fechando banner cookies..."
            logger.info(msg)
            cookie_disagree = driver.find_element(
                By.XPATH, "//button[contains(., 'I disagree')]"
            )
            cookie_disagree.click()
            time.sleep(2)
            msg = f"[{nome}] 1.7. Cookies fechados"
            logger.info(msg)
        except Exception:
            msg = f"[{nome}] 1.7. Sem banner cookies"
            logger.info(msg)

        driver.save_screenshot(f"{debug_dir}/{nome}_01_inicial.png")

        wait = WebDriverWait(driver, 30)

        msg = f"[{nome}] 2. Procurando campo usuário: {cfg['user_sel']}"
        logger.info(msg)
        el_user = wait.until(
            EC.presence_of_element_located((By.CSS_SELECTOR, cfg["user_sel"]))
        )
        el_user.clear()
        el_user.send_keys(os.getenv(cfg["usuario_env"]))
        driver.save_screenshot(f"{debug_dir}/{nome}_02_usuario_preenchido.png")

        msg = f"[{nome}] 3. Procurando campo senha: {cfg['pass_sel']}"
        logger.info(msg)
        el_pass = driver.find_element(By.CSS_SELECTOR, cfg["pass_sel"])
        el_pass.clear()
        el_pass.send_keys(os.getenv(cfg["senha_env"]))
        driver.save_screenshot(f"{debug_dir}/{nome}_03_senha_preenchida.png")

        msg = f"[{nome}] 4. Procurando botão: {cfg['btn_sel']}"
        logger.info(msg)
        btn = driver.find_element(By.CSS_SELECTOR, cfg["btn_sel"])
        driver.execute_script("arguments[0].scrollIntoView(true);", btn)
        driver.save_screenshot(f"{debug_dir}/{nome}_04_antes_clicar.png")

        try:
            btn.click()
        except Exception:
            driver.execute_script("arguments[0].click();", btn)

        msg = f"[{nome}] 5. Login clicado, aguardando..."
        logger.info(msg)
        time.sleep(5)
        driver.save_screenshot(f"{debug_dir}/{nome}_05_apos_login.png")

        msg = f"[{nome}] 6. Procurando status: {cfg['status_sel']}"
        logger.info(msg)

        try:
            el_status = wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, cfg["status_sel"]))
            )
        except TimeoutException:
            msg = (
                f"[{nome}] 6b. Não achei '{cfg['status_sel']}', "
                f"tentando XPath do texto..."
            )
            logger.warning(msg)
            el_status = wait.until(
                EC.presence_of_element_located(
                    (
                        By.XPATH,
                        "//td[contains(normalize-space(.), 'Connection Status')]//span/span",
                    )
                )
            )

        driver.save_screenshot(f"{debug_dir}/{nome}_06_status_encontrado.png")

        texto = (el_status.text or "").strip().lower()
        msg = f"[{nome}] 7. Texto lido: '{texto}'"
        logger.info(msg)

        if cfg["online_texto"].lower() in texto:
            status_final = "ONLINE"
        else:
            status_final = "OFFLINE"

    except Exception as e:
        msg = f"[{nome}] ERRO DETALHADO: {type(e).__name__}: {str(e)}"
        logger.error(msg)
        driver.save_screenshot(f"{debug_dir}/{nome}_99_erro.png")

        with open(f"{debug_dir}/{nome}_erro.html", "w", encoding="utf-8") as f:
            f.write(driver.page_source)

        status_final = "ERRO"
    finally:
        driver.quit()

    return status_final


def checar_usina_cookies(cfg: dict) -> str:
    """Usina que usa cookies (sem login)."""
    import pickle, json as json_mod, time

    driver = criar_driver()
    status_final = "ERRO"
    nome = cfg["nome"]

    cookie_path = os.path.join(os.path.dirname(__file__), "..", cfg["cookie_file"])

    try:
        msg = f"[{nome}] 1. Carregando cookies..."
        logger.info(msg)

        if not os.path.exists(cookie_path):
            msg = f"[{nome}] ERRO: {cookie_path} não encontrado!"
            logger.error(msg)
            return "ERRO"

        driver.get(cfg["url_dashboard"])
        time.sleep(2)

        if cfg["cookie_file"].endswith(".pkl"):
            with open(cookie_path, "rb") as f:
                cookies = pickle.load(f)
        else:
            with open(cookie_path, "r", encoding="utf-8") as f:
                cookies = json_mod.load(f)

        for cookie in cookies:
            try:
                c = cookie.copy()
                c.pop("sameSite", None)
                driver.add_cookie(c)
            except Exception:
                pass

        msg = f"[{nome}] 2. Cookies carregados, acessando dashboard..."
        logger.info(msg)
        driver.refresh()
        time.sleep(8)

        msg = f"[{nome}] 3. Procurando status: {cfg['status_sel']}"
        logger.info(msg)
        el_status = driver.find_element(By.CSS_SELECTOR, cfg["status_sel"])
        texto = (el_status.text or "").strip().lower()
        msg = f"[{nome}] 4. Texto lido: '{texto}'"
        logger.info(msg)

        if cfg["online_texto"].lower() in texto:
            status_final = "ONLINE"
        elif "offline" in texto or "desligado" in texto:
            status_final = "OFFLINE"
        else:
            status_final = "ERRO"

    except Exception as e:
        msg = f"[{nome}] ERRO: {e}"
        logger.error(msg)
        status_final = "ERRO"
    finally:
        driver.quit()

    return status_final

def checar_ufv_casa4_detalhado(cfg: dict) -> dict:
    """
    UFV CASA 4 (Solarman) com detalhe por placa.

    Retorna:
      {
        "status_geral": "ONLINE" | "OFFLINE" | "ERRO",
        "placas": [
            {"codigo": "4139773808", "status": "ONLINE"},
            ...
        ]
      }
    """
    import pickle, json as json_mod, time

    driver = None
    nome = cfg["nome"]
    status_geral = "ERRO"
    placas: list[dict] = []

    bloqueado_ate = casa4_bloqueado_por_rate_limit()
    if bloqueado_ate:
        logger.warning(
            f"[{nome}] Pulando checagem: Solarman em rate limit até "
            f"{bloqueado_ate.strftime('%d/%m/%Y %H:%M')}. Mantendo status anterior."
        )
        status_antigo = obter_status_anterior(nome)
        return {"status_geral": status_antigo or "ERRO", "placas": []}

    cookie_path = os.path.join(os.path.dirname(__file__), "..", cfg["cookie_file"])

    try:
        msg = f"[{nome}] (detalhado) 1. Carregando cookies..."
        logger.info(msg)

        if not os.path.exists(cookie_path):
            msg = f"[{nome}] ERRO: {cookie_path} não encontrado!"
            logger.error(msg)
            return {"status_geral": "ERRO", "placas": []}

        driver = criar_driver()
        driver.get(cfg["url_dashboard"])
        time.sleep(2)

        # aplica cookies
        if cfg["cookie_file"].endswith(".pkl"):
            with open(cookie_path, "rb") as f:
                cookies = pickle.load(f)
        else:
            with open(cookie_path, "r", encoding="utf-8") as f:
                cookies = json_mod.load(f)

        for cookie in cookies:
            try:
                c = cookie.copy()
                c.pop("sameSite", None)
                driver.add_cookie(c)
            except Exception:
                pass

        msg = f"[{nome}] (detalhado) 2. Cookies carregados, acessando dashboard..."
        logger.info(msg)
        driver.refresh()
        time.sleep(8)

        if CASA4_RATE_LIMIT_TEXTO in (driver.page_source or "").lower():
            bloqueado_ate = registrar_rate_limit_casa4()
            msg = (
                f"[{nome}] (detalhado) Solarman retornou rate limit "
                f"('Solicitações muito frequentes'). Pausando checagens desta "
                f"usina até {bloqueado_ate.strftime('%d/%m/%Y %H:%M')}."
            )
            logger.warning(msg)
            status_antigo = obter_status_anterior(nome)
            return {"status_geral": status_antigo or "ERRO", "placas": []}

        # Sinal real de cookie morto: o Solarman redireciona para a tela de
        # login quando a sessão não autentica de verdade (diferente do rate
        # limit, que mantém a URL do dashboard). É mais confiável do que
        # olhar o "exp" do access token, que na prática se renova sozinho.
        if "/login" in (driver.current_url or ""):
            msg = (
                f"[{nome}] (detalhado) Cookies REALMENTE expirados: "
                f"redirecionado para tela de login ({driver.current_url})."
            )
            logger.error(msg)
            if not casa4_ja_alertou_cookies_mortos(cookie_path):
                enviar_whatsapp_alerta_cookies_expirados(nome, cfg.get("responsavel", ""))
                casa4_marcar_alertou_cookies_mortos(cookie_path)
            else:
                logger.info(
                    f"[{nome}] (detalhado) Já alertado sobre esses cookies, não reenviando."
                )
            status_antigo = obter_status_anterior(nome)
            return {"status_geral": status_antigo or "ERRO", "placas": []}

        wait = WebDriverWait(driver, 30)

        # 3) Clicar em "Informações do dispositivo"
        try:
            msg = f"[{nome}] (detalhado) 3.1 Verificando se há modal aberto..."
            logger.info(msg)
            modal_close_btn = driver.find_element(
                By.XPATH,
                "//div[contains(@class,'ant-modal-wrap')]"
                "//button[contains(@class,'ant-modal-close')]"
                " | "
                "//div[contains(@class,'ant-modal-wrap')]"
                "//button[normalize-space(.)='Fechar' or normalize-space(.)='OK']"
            )
            modal_close_btn.click()
            time.sleep(2)
            logger.info(f"[{nome}] (detalhado) Modal fechado.")
        except Exception:
            logger.info(f"[{nome}] (detalhado) Nenhum modal para fechar.")

        # 4) Clicar em "Informações do dispositivo"
        msg = f"[{nome}] (detalhado) 3. Clicando em 'Informações do dispositivo'..."
        logger.info(msg)
        menu_dispositivo = wait.until(
            EC.element_to_be_clickable(
                (
                    By.XPATH,
                    "//div[contains(@class, 'items') "
                    "and contains(., 'Informações') "
                    "and contains(., 'dispositivo')]",
                )
            )
        )
        driver.execute_script("arguments[0].click();", menu_dispositivo)
        time.sleep(5)

        # 4) Ler tabela de "Nome do dispositivo"
        # cada tr -> td -> 2 spans: 1) 'Logger', 2) código (4139773808, etc)
        linhas_nome = wait.until(
            EC.presence_of_all_elements_located(
                (
                    By.XPATH,
                    "//div[contains(@class,'table-title-col') "
                    "and contains(., 'Nome') "
                    "and contains(., 'dispositivo')]"
                    "/ancestor::div/following-sibling::div"
                    "//table/tbody/tr",
                )
            )
        )

        codigos: list[str] = []
        for tr in linhas_nome:
            try:
                spans = tr.find_elements(By.XPATH, ".//td//span")
                if len(spans) >= 2:
                    codigo = (spans[1].text or "").strip()
                    if codigo:
                        codigos.append(codigo)
            except Exception:
                continue

        msg = f"[{nome}] (detalhado) Codigos lidos: {codigos}"
        logger.info(msg)

        # 5) Ler tabela de "Status do dispositivo"
        # cada tr -> primeiro td = texto do status ("Conectados", etc)
        linhas_status = wait.until(
            EC.presence_of_all_elements_located(
                (
                    By.XPATH,
                    "//div[contains(@class,'table-title-col') "
                    "and contains(., 'Status do dispositivo')]"
                    "/ancestor::div/following-sibling::div"
                    "//table/tbody/tr",
                )
            )
        )

        # garantir que usamos só a mesma quantidade de códigos
        n = min(len(codigos), len(linhas_status))
        status_list: list[str] = []
        for i in range(n):
            tr = linhas_status[i]
            try:
                td_status = tr.find_element(By.XPATH, ".//td[1]")
                texto = (td_status.text or "").strip().lower()
                status_list.append(texto)
            except Exception:
                status_list.append("erro")


        msg = f"[{nome}] (detalhado) Status lidos: {status_list}"
        logger.info(msg)

        # 6) Montar lista de placas combinando por índice
        n = min(len(codigos), len(status_list))
        for i in range(n):
            codigo = codigos[i]
            texto_status = status_list[i]

            if "conectado" in texto_status:   # "Conectados"
                st = "ONLINE"
            elif "desconectado" in texto_status or "offline" in texto_status:
                st = "OFFLINE"
            else:
                st = "ERRO"

            placas.append({"codigo": codigo, "status": st})

        if not placas:
            # fallback: usa status geral via cookies como hoje
            msg = f"[{nome}] (detalhado) Nenhuma placa lida, usando status genérico..."
            logger.warning(msg)
            status_geral = checar_usina_cookies(cfg)
        else:
            if any(p["status"] == "OFFLINE" for p in placas):
                status_geral = "OFFLINE"
            elif all(p["status"] == "ONLINE" for p in placas):
                status_geral = "ONLINE"
            else:
                status_geral = "ERRO"

    except Exception as e:
        msg = f"[{nome}] (detalhado) ERRO: {type(e).__name__}: {e}"
        logger.error(msg)
        status_geral = "ERRO"

        if driver is not None:
            debug_dir = os.path.join(os.path.dirname(__file__), "..", "debug")
            os.makedirs(debug_dir, exist_ok=True)
            try:
                driver.save_screenshot(f"{debug_dir}/{nome}_detalhado_erro.png")
            except Exception as e_shot:
                logger.warning(
                    f"[{nome}] (detalhado) Não foi possível salvar screenshot de erro: {e_shot}"
                )
            try:
                with open(
                    f"{debug_dir}/{nome}_detalhado_erro.html", "w", encoding="utf-8"
                ) as f:
                    f.write(driver.page_source)
            except Exception as e_html:
                logger.warning(
                    f"[{nome}] (detalhado) Não foi possível salvar HTML de erro: {e_html}"
                )
    finally:
        if driver is not None:
            driver.quit()

    return {"status_geral": status_geral, "placas": placas}



def verificar_expiracao_cookies(cookie_file: str, dias_aviso: int = 5) -> dict:
    """
    Verifica se os cookies estão próximos de expirar de vez.

    O cookie jar do Solarman traz um par de tokens (access token de vida
    curta + refresh token de vida longa). Na prática, a sessão se renova
    sozinha usando o refresh token bem depois do access token vencer (ver
    checar_ufv_casa4_detalhado, que detecta falha REAL de login pelo
    redirect para /login). Por isso aqui usamos o EXP MAIS DISTANTE entre
    todos os JWTs do jar (o refresh token) — é o que realmente indica
    quando essa geração de cookies vai parar de funcionar.

    Retorna: {"expira_em_dias": X, "precisa_renovar": True/False}
    """
    import pickle

    cookie_path = os.path.join(os.path.dirname(__file__), "..", cookie_file)

    if not os.path.exists(cookie_path):
        return {
            "expira_em_dias": 0,
            "precisa_renovar": True,
            "erro": "Arquivo não encontrado",
        }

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
                except Exception:
                    continue

        if maior_exp_date is None:
            return {
                "expira_em_dias": -1,
                "precisa_renovar": False,
                "erro": "Sem JWT nos cookies",
            }

        agora = datetime.now()
        dias_restantes = (maior_exp_date - agora).days
        return {
            "expira_em_dias": dias_restantes,
            "expira_em": maior_exp_date.strftime("%d/%m/%Y %H:%M"),
            "precisa_renovar": dias_restantes <= dias_aviso,
        }

    except Exception as e:
        return {"expira_em_dias": 0, "precisa_renovar": True, "erro": str(e)}


def main():
    # Lock: se já existe uma execução em andamento (ex.: travada no
    # Selenium), aborta em vez de deixar o cron empilhar processos
    # Chrome concorrentes e esgotar a memória do servidor.
    lock_fp = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.warning(
            "Já existe uma execução do coletor em andamento (lock ocupado). "
            "Abortando esta execução para evitar processos concorrentes."
        )
        lock_fp.close()
        return

    try:
        logger.info("=== Iniciando coleta de status das usinas ===")

        cookies_verificados = set()

        # 1) Avisos de expiração de cookies
        for cfg in USINAS:
            if cfg.get("usa_cookies") and cfg["cookie_file"] not in cookies_verificados:
                cookies_verificados.add(cfg["cookie_file"])
                info = verificar_expiracao_cookies(cfg["cookie_file"])

                if info.get("precisa_renovar"):
                    dias = info.get("expira_em_dias", 0)
                    if dias > 0:
                        msg = (
                            f"AVISO: Cookies de {cfg['nome']} expiram em {dias} dias "
                            f"({info.get('expira_em')}). Renove antes para evitar falhas!"
                        )
                    else:
                        msg = (
                            f"URGENTE: Cookies de {cfg['nome']} "
                            f"expiraram ou estão inválidos!"
                        )
                    logger.warning(msg)

        # 2) Coleta de status
        for cfg in USINAS:
            nome = cfg["nome"]
            responsavel = cfg.get("responsavel", "")
            logger.info(f"-> Checando {nome} ...")

            try:
                # CASO ESPECIAL: UFV CASA 4 com detalhe por placa
                if nome == "UFV CASA 4":
                    info = checar_com_timeout(checar_ufv_casa4_detalhado, cfg)
                    status_geral = info["status_geral"]
                    placas = info["placas"]
                    origem = "solarman_detalhado"

                    # status geral da usina (tabela usinas_status)
                    status_antigo_geral = obter_status_anterior(nome)
                    salvar_status(nome, status_geral)
                    logger.info(f"{nome}: {status_geral} (antes: {status_antigo_geral})")

                    if status_geral != status_antigo_geral:
                        salvar_status_historico(
                            nome_usina=nome,
                            status=status_geral,
                            origem=origem,
                            mensagem=None,
                        )

                    # salvar por placa (tabela placas_status)
                    for p in placas:
                        cod = p["codigo"]
                        st = p["status"]
                        salvar_status_placa(nome, cod, st)
                        logger.info(f"{nome} - {cod}: {st}")

                        # histórico por placa (mantendo sua tabela de histórico atual)
                        salvar_status_historico(
                            nome_usina=nome,
                            status=st,
                            origem=origem,
                            mensagem=f"Placa {cod}",
                        )

                    # alerta geral (mantém regra atual)
                    if (
                        status_geral in ("OFFLINE", "ERRO")
                        and status_geral != status_antigo_geral
                    ):
                        msg = (
                            f"[ALERTA] {nome} em estado crítico: "
                            f"{status_antigo_geral} -> {status_geral}. Enviando WhatsApp..."
                        )
                        logger.warning(msg)
                        enviar_whatsapp_alerta(
                            nome, status_geral, status_antigo_geral, responsavel
                        )

                    continue  # vai para a próxima usina

                # DEMAIS USINAS: fluxo antigo
                if cfg.get("tipo") == "growatt_api":
                    status_novo = checar_com_timeout(checar_usina_growatt_api, cfg)
                    origem = "growatt_api"
                elif cfg.get("usa_cookies"):
                    status_novo = checar_com_timeout(checar_usina_cookies, cfg)
                    origem = "cookies"
                else:
                    status_novo = checar_com_timeout(checar_usina, cfg)
                    origem = "selenium"
            except VerificacaoTimeoutError:
                # já logado em checar_com_timeout; mantém o último status
                # conhecido em vez de travar o ciclo inteiro
                status_novo = obter_status_anterior(nome) or "ERRO"
                origem = "timeout"

            status_antigo = obter_status_anterior(nome)

            salvar_status(nome, status_novo)
            logger.info(f"{nome}: {status_novo} (antes: {status_antigo})")

            # Se mudou de status, registra no histórico
            if status_novo != status_antigo:
                salvar_status_historico(
                    nome_usina=nome,
                    status=status_novo,
                    origem=origem,
                    mensagem=None,
                )

            # Alerta só quando entra em crítico
            if status_novo in ("OFFLINE", "ERRO") and status_novo != status_antigo:
                msg = (
                    f"[ALERTA] {nome} em estado crítico: "
                    f"{status_antigo} -> {status_novo}. Enviando WhatsApp..."
                )
                logger.warning(msg)
                enviar_whatsapp_alerta(nome, status_novo, status_antigo, responsavel)
    finally:
        fcntl.flock(lock_fp, fcntl.LOCK_UN)
        lock_fp.close()


if __name__ == "__main__":
    main()
