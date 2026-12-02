import os
import hmac
import secrets
import threading
import time as _time
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    session,
)
from flask_login import (
    LoginManager,
    UserMixin,
    login_user,
    logout_user,
    login_required,
    current_user,
)
from werkzeug.security import check_password_hash
from dotenv import load_dotenv
import mysql.connector

# Carrega o mesmo .env da raiz
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_PATH)

app = Flask(__name__)

# Cookies de sessão: inacessíveis via JS e não enviados em POST cross-site.
# SESSION_COOKIE_SECURE só deve ser ligado quando o app estiver atrás de HTTPS.
_cookie_secure = os.getenv("SESSION_COOKIE_SECURE", "0") == "1"
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_cookie_secure,
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_SECURE=_cookie_secure,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    # cache de 7 dias para arquivos em /static (logo, ícones)
    SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=7),
)

# Chave de assinatura dos cookies de sessão. Sem default: com uma chave
# conhecida qualquer pessoa poderia forjar um cookie e se autenticar como
# outro usuário, então é melhor o app nem subir do que subir inseguro.
app.secret_key = os.getenv("FLASK_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY não definida no .env da raiz do projeto. "
        "Gere uma com: python3 -c 'import secrets; print(secrets.token_urlsafe(48))'"
    )

login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Faça login para acessar esta página."
login_manager.login_message_category = "warning"


# ---------------------------------------------------------------------------
# Segurança: CSRF, cabeçalhos HTTP e limite de tentativas de login
# ---------------------------------------------------------------------------


def gerar_csrf_token():
    """Token por sessão, inserido como campo oculto em todo <form method=post>."""
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


app.jinja_env.globals["csrf_token"] = gerar_csrf_token


@app.before_request
def proteger_csrf():
    if request.method != "POST":
        return None
    esperado = session.get("_csrf_token")
    enviado = request.form.get("csrf_token", "")
    if not esperado or not hmac.compare_digest(esperado, enviado):
        flash("Sessão expirada ou formulário inválido. Tente novamente.", "warning")
        destino = "login" if request.endpoint == "login" else "home"
        return redirect(url_for(destino))
    return None


@app.after_request
def cabecalhos_seguranca(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Permissions-Policy", "geolocation=(), camera=(), microphone=()"
    )
    # Páginas autenticadas não devem ficar em cache de navegador/proxy.
    if current_user.is_authenticated and not request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# Limite simples (em memória, processo único) contra força bruta no login.
LOGIN_MAX_FALHAS = 5
LOGIN_JANELA_SEG = 15 * 60
_falhas_login = {}
_falhas_lock = threading.Lock()


def _chave_login(username):
    return f"{request.remote_addr}|{username.lower()}"


def login_bloqueado(username):
    agora = _time.time()
    with _falhas_lock:
        tentativas = [
            t for t in _falhas_login.get(_chave_login(username), [])
            if agora - t < LOGIN_JANELA_SEG
        ]
        _falhas_login[_chave_login(username)] = tentativas
        return len(tentativas) >= LOGIN_MAX_FALHAS


def registrar_falha_login(username):
    with _falhas_lock:
        _falhas_login.setdefault(_chave_login(username), []).append(_time.time())


def limpar_falhas_login(username):
    with _falhas_lock:
        _falhas_login.pop(_chave_login(username), None)


def destino_seguro(next_url):
    """Aceita apenas caminhos relativos do próprio app (evita open redirect)."""
    if not next_url:
        return None
    partes = urlsplit(next_url)
    if partes.scheme or partes.netloc or not next_url.startswith("/"):
        return None
    if next_url.startswith("//") or "\\" in next_url:
        return None
    return next_url


def variacao_percentual(atual, anterior):
    """Variação % entre períodos; None quando não há base de comparação."""
    if not anterior:
        return None
    return round((atual - anterior) / anterior * 100)


def parse_int(valor):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def parse_data(valor):
    """Converte 'AAAA-MM-DD' (ou ISO) em datetime; None se inválido."""
    if not valor:
        return None
    try:
        return datetime.fromisoformat(valor)
    except ValueError:
        return None


class User(UserMixin):
    def __init__(self, id, username, senha_hash, ativo):
        self.id = id
        self.username = username
        self.senha_hash = senha_hash
        self.ativo = bool(ativo)

    @staticmethod
    def get_by_username(username):
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, username, senha_hash, ativo FROM usuarios WHERE username = %s",
            (username,),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            return None
        return User(row["id"], row["username"], row["senha_hash"], row["ativo"])

    @staticmethod
    def get_by_id(user_id):
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT id, username, senha_hash, ativo FROM usuarios WHERE id = %s",
            (user_id,),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            return None
        return User(row["id"], row["username"], row["senha_hash"], row["ativo"])


@login_manager.user_loader
def load_user(user_id):
    return User.get_by_id(user_id)


def get_db_connection():
    """
    Usa o MESMO banco do sistema principal.
    """
    return mysql.connector.connect(
        unix_socket="/var/run/mysqld/mysqld.sock",
        user=os.getenv("DB_USER", "solar_user"),
        password=os.getenv("DB_PASS", ""),
        database=os.getenv("DB_NAME", "solar_monitor"),
    )


def recortar_para_horario_sol(inicio, fim):
    """
    Recorta o intervalo [inicio, fim] para dentro da janela de sol (06:00–18:00).
    Se não houver interseção, retorna None.
    """
    inicio_sol = inicio.replace(hour=6, minute=0, second=0, microsecond=0)
    fim_sol = fim.replace(hour=18, minute=0, second=0, microsecond=0)

    inicio_aj = max(inicio, inicio_sol)
    fim_aj = min(fim, fim_sol)

    if fim_aj <= inicio_aj:
        return None

    return {
        "inicio": inicio_aj,
        "fim": fim_aj,
    }


def _carregar_paradas_existentes(cur, nome_usina, data_inicio, data_fim, por_placa):
    """
    Busca, numa única consulta, as paradas já registradas que podem se
    sobrepor a algum intervalo do período. Antes isso era uma consulta (e uma
    conexão nova) para cada intervalo candidato.

    Retorna {nome_usina: [(inicio, fim), ...]}.
    """
    if por_placa:
        filtro, valor = "nome_usina LIKE %s", f"{nome_usina} - %"
    else:
        filtro, valor = "nome_usina = %s", nome_usina
    cur.execute(
        f"""
        SELECT nome_usina, inicio, fim
        FROM paradas_usinas
        WHERE {filtro}
          AND inicio < %s
          AND fim > %s
        """,
        (valor, data_fim, data_inicio),
    )
    existentes = {}
    for r in cur.fetchall():
        existentes.setdefault(r["nome_usina"], []).append((r["inicio"], r["fim"]))
    return existentes


def _ja_registrado(existentes, nome, inicio, fim):
    """Mesmo critério de antes: qualquer interseção com uma parada registrada."""
    return any(
        not (f <= inicio or i >= fim) for i, f in existentes.get(nome, ())
    )


def _intervalos_brutos(eventos):
    """
    Percorre eventos ordenados (status, changed_at) e devolve os pares
    (inicio, fim) de OFFLINE/ERRO -> ONLINE. Parada ainda aberta (sem ONLINE
    depois) não é devolvida: está em andamento.
    """
    em_parada = False
    inicio_parada = None
    for status, ts in eventos:
        if not em_parada and status in ("OFFLINE", "ERRO"):
            em_parada = True
            inicio_parada = ts
        elif em_parada and status == "ONLINE":
            yield inicio_parada, ts
            em_parada = False
            inicio_parada = None


def obter_intervalos_parada(nome_usina, data_inicio, data_fim, conn=None):
    """
    Lê o histórico no período e devolve intervalos de parada
    (OFFLINE/ERRO) já recortados para dentro do horário de sol (06:00–18:00),
    ignorando intervalos que já tenham uma parada registrada.

    CASO ESPECIAL:
      - Para 'UFV CASA 4', usa o campo mensagem='Placa X' para sugerir paradas
        por placa, com nome_usina = 'UFV CASA 4 - <codigo_placa>'.

    `conn` opcional permite reaproveitar uma conexão ao consultar várias usinas.
    """
    conn_propria = conn is None
    if conn_propria:
        conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    por_placa = nome_usina == "UFV CASA 4"
    try:
        if por_placa:
            cur.execute(
                """
                SELECT status, changed_at, mensagem
                FROM usinas_status_historico
                WHERE nome_usina = %s
                  AND changed_at BETWEEN %s AND %s
                  AND mensagem LIKE 'Placa %%'
                ORDER BY changed_at
                """,
                (nome_usina, data_inicio, data_fim),
            )
        else:
            cur.execute(
                """
                SELECT status, changed_at
                FROM usinas_status_historico
                WHERE nome_usina = %s
                  AND changed_at BETWEEN %s AND %s
                ORDER BY changed_at
                """,
                (nome_usina, data_inicio, data_fim),
            )
        rows = cur.fetchall()
        existentes = _carregar_paradas_existentes(
            cur, nome_usina, data_inicio, data_fim, por_placa
        )
    finally:
        cur.close()
        if conn_propria:
            conn.close()

    # agrupa eventos por "nome da parada" (usina inteira ou usina - placa)
    grupos = {}
    for row in rows:
        if por_placa:
            partes = (row.get("mensagem") or "").split()
            codigo = partes[1] if len(partes) >= 2 else None
            if not codigo:
                continue
            nome_parada = f"{nome_usina} - {codigo}"
        else:
            nome_parada = nome_usina
        grupos.setdefault(nome_parada, []).append((row["status"], row["changed_at"]))

    intervalos = []
    for nome_parada, eventos in grupos.items():
        eventos.sort(key=lambda e: e[1])
        for inicio, fim in _intervalos_brutos(eventos):
            aj = recortar_para_horario_sol(inicio, fim)
            if aj is None:
                continue
            if _ja_registrado(existentes, nome_parada, aj["inicio"], aj["fim"]):
                continue
            intervalos.append(
                {"nome_usina": nome_parada, "inicio": aj["inicio"], "fim": aj["fim"]}
            )

    return intervalos


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        senha = request.form.get("senha", "")

        if login_bloqueado(username):
            flash(
                "Muitas tentativas sem sucesso. Aguarde 15 minutos e tente de novo.",
                "danger",
            )
            return redirect(url_for("login"))

        user = User.get_by_username(username)
        if (
            not user
            or not user.ativo
            or not check_password_hash(user.senha_hash, senha)
        ):
            registrar_falha_login(username)
            flash("Usuário ou senha inválidos.", "danger")
            return redirect(url_for("login", next=request.args.get("next")))

        limpar_falhas_login(username)
        session.clear()  # evita fixação de sessão
        login_user(user)
        flash("Login realizado com sucesso.", "success")
        next_page = destino_seguro(request.args.get("next")) or url_for("home")
        return redirect(next_page)

    if current_user.is_authenticated:
        return redirect(url_for("home"))
    return render_template("login.html")


@app.route("/relatorio-mensal")
@login_required
def relatorio_mensal():
    # filtros simples: mês/ano e, opcionalmente, usina
    ano = request.args.get("ano", type=int)
    mes = request.args.get("mes", type=int)
    usina_sel = request.args.get("usina")

    hoje = datetime.today().date()
    if not ano:
        ano = hoje.year
    if not mes:
        mes = hoje.month

    # início/fim do mês
    data_inicio = datetime(ano, mes, 1)
    if mes == 12:
        data_fim = datetime(ano + 1, 1, 1) - timedelta(seconds=1)
    else:
        data_fim = datetime(ano, mes + 1, 1) - timedelta(seconds=1)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    # lista de usinas para filtro
    cur.execute("SELECT DISTINCT nome_usina FROM paradas_usinas ORDER BY nome_usina")
    usinas = [row["nome_usina"] for row in cur.fetchall()]

    # motivos para o select do modal
    cur.execute(
        "SELECT id, descricao FROM motivos_parada WHERE ativo = 1 ORDER BY descricao"
    )
    motivos = cur.fetchall()

    params = [data_inicio, data_fim]
    where_usina = ""
    if usina_sel:
        where_usina = "AND p.nome_usina = %s"
        params.append(usina_sel)

    # RESUMO por usina/motivo
    cur.execute(
        f"""
        SELECT
          p.nome_usina,
          m.descricao AS motivo,
          SUM(TIMESTAMPDIFF(MINUTE, p.inicio, p.fim)) AS minutos_total,
          COUNT(*) AS qtde_paradas
        FROM paradas_usinas p
        JOIN motivos_parada m ON m.id = p.motivo_id
        WHERE p.inicio BETWEEN %s AND %s
          {where_usina}
        GROUP BY p.nome_usina, m.descricao
        ORDER BY p.nome_usina, minutos_total DESC
        """,
        params,
    )
    linhas = cur.fetchall()

    # DETALHES por parada (para edição)
    cur.execute(
        f"""
        SELECT
          p.id,
          p.nome_usina,
          p.inicio,
          p.fim,
          m.descricao AS motivo,
          p.motivo_id,
          p.observacao
        FROM paradas_usinas p
        JOIN motivos_parada m ON m.id = p.motivo_id
        WHERE p.inicio BETWEEN %s AND %s
          {where_usina}
        ORDER BY p.nome_usina, p.inicio
        """,
        params,
    )
    paradas_detalhe = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "relatorio_mensal.html",
        usuario=current_user.username,
        ano=ano,
        mes=mes,
        usinas=usinas,
        usina_sel=usina_sel,
        linhas=linhas,
        paradas_detalhe=paradas_detalhe,
        inicio_mes=data_inicio,
        fim_mes=data_fim,
        motivos_todos=motivos,
    )


@app.route("/paradas/editar", methods=["POST"])
@login_required
def editar_parada():
    parada_id = parse_int(request.form.get("id"))
    motivo_id = parse_int(request.form.get("motivo_id"))
    observacao = request.form.get("observacao", "").strip()[:4000]

    if not parada_id or not motivo_id:
        flash("Dados incompletos para editar a parada.", "danger")
        return redirect(url_for("relatorio_mensal"))

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE paradas_usinas
        SET motivo_id = %s,
            observacao = %s
        WHERE id = %s
        """,
        (motivo_id, observacao or None, parada_id),
    )
    conn.commit()
    cur.close()
    conn.close()

    flash("Parada atualizada com sucesso.", "success")
    return redirect(
        url_for(
            "relatorio_mensal",
            ano=request.args.get("ano"),
            mes=request.args.get("mes"),
            usina=request.args.get("usina"),
        )
    )


@app.route("/relatorio-reincidencia")
@login_required
def relatorio_reincidencia():
    # permite filtrar a partir de um mês/ano, mas sempre olha 3 meses para trás
    ano = request.args.get("ano", type=int)
    mes = request.args.get("mes", type=int)
    usina_sel = request.args.get("usina")

    hoje = datetime.today().date()
    if not ano:
        ano = hoje.year
    if not mes:
        mes = hoje.month

    # fim = último dia do mês informado, início = 3 meses atrás
    fim_mes = datetime(ano, mes, 1)
    if mes == 12:
        fim_mes = datetime(ano + 1, 1, 1) - timedelta(seconds=1)
    else:
        fim_mes = datetime(ano, mes + 1, 1) - timedelta(seconds=1)

    # início: 3 meses antes
    if mes <= 3:
        ano_ini = ano - 1
        mes_ini = mes + 9
    else:
        ano_ini = ano
        mes_ini = mes - 3
    inicio_mes = datetime(ano_ini, mes_ini, 1)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    # usinas com paradas para filtro
    cur.execute("SELECT DISTINCT nome_usina FROM paradas_usinas ORDER BY nome_usina")
    usinas = [row["nome_usina"] for row in cur.fetchall()]

    params = [inicio_mes, fim_mes]
    where_usina = ""
    if usina_sel:
        where_usina = "AND p.nome_usina = %s"
        params.append(usina_sel)

    # agrupa por motivo (e usina) contando quantas paradas em 3 meses
    cur.execute(
        f"""
        SELECT
            p.nome_usina,
            m.descricao AS motivo,
            COUNT(*) AS qtde_paradas,
            SUM(TIMESTAMPDIFF(MINUTE, p.inicio, p.fim)) AS minutos_total
        FROM paradas_usinas p
        JOIN motivos_parada m ON m.id = p.motivo_id
        WHERE p.inicio BETWEEN %s AND %s
          {where_usina}
        GROUP BY p.nome_usina, m.descricao
        ORDER BY qtde_paradas DESC, minutos_total DESC
        """,
        params,
    )
    linhas = cur.fetchall()
    cur.close()
    conn.close()

    return render_template(
        "relatorio_reincidencia.html",
        usuario=current_user.username,
        ano=ano,
        mes=mes,
        usinas=usinas,
        usina_sel=usina_sel,
        inicio_mes=inicio_mes,
        fim_mes=fim_mes,
        linhas=linhas,
    )


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("Você saiu do sistema.", "info")
    return redirect(url_for("login"))


@app.route("/home")
@login_required
def home():
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    # Filtros de data (opcionais)
    data_inicio_str = request.args.get("data_inicio")
    data_fim_str = request.args.get("data_fim")

    hoje = date.today()

    data_inicio = parse_data(data_inicio_str)
    if data_inicio is None:
        # padrão: primeiro dia do mês atual
        data_inicio = datetime.combine(hoje.replace(day=1), datetime.min.time())
        data_inicio_str = data_inicio.date().isoformat()
    else:
        data_inicio = datetime.combine(data_inicio, datetime.min.time())

    data_fim = parse_data(data_fim_str)
    if data_fim is None:
        # padrão: último dia do mês atual
        primeiro_mes_seguinte = (hoje.replace(day=1) + timedelta(days=32)).replace(
            day=1
        )
        data_fim = datetime.combine(
            primeiro_mes_seguinte - timedelta(days=1),
            datetime.max.time(),
        )
        data_fim_str = data_fim.date().isoformat()
    else:
        data_fim = datetime.combine(data_fim, datetime.max.time())

    # total de paradas hoje (mantém lógica, independente do filtro)
    cur.execute(
        """
        SELECT COUNT(*) AS total
        FROM paradas_usinas
        WHERE inicio >= CURDATE() AND inicio < CURDATE() + INTERVAL 1 DAY
        """
    )
    row = cur.fetchone()
    total_paradas_hoje = row["total"] if row else 0

    # total de paradas e horas de parada no período filtrado
    cur.execute(
        """
        SELECT
          COUNT(*) AS total_paradas,
          SUM(TIMESTAMPDIFF(MINUTE, inicio, fim)) / 60 AS horas_paradas
        FROM paradas_usinas
        WHERE inicio BETWEEN %s AND %s
        """,
        (data_inicio, data_fim),
    )
    row = cur.fetchone() or {}
    total_paradas_mes = row.get("total_paradas", 0) or 0
    horas_paradas_mes = row.get("horas_paradas", 0) or 0

    # Variação % vs período anterior. Se o período ainda não terminou (ex.: mês
    # corrente), compara só o trecho já decorrido com o mesmo intervalo logo antes;
    # senão o dia 2 do mês apareceria como "-100%" frente ao mês anterior inteiro.
    variacao_paradas = variacao_horas = None
    fim_efetivo = min(data_fim, datetime.now())
    if fim_efetivo > data_inicio:
        duracao_periodo = fim_efetivo - data_inicio
        cur.execute(
            """
            SELECT
              SUM(inicio BETWEEN %s AND %s) AS atual_qtd,
              SUM(CASE WHEN inicio BETWEEN %s AND %s
                       THEN TIMESTAMPDIFF(MINUTE, inicio, fim) END) / 60 AS atual_h,
              SUM(inicio >= %s AND inicio < %s) AS ant_qtd,
              SUM(CASE WHEN inicio >= %s AND inicio < %s
                       THEN TIMESTAMPDIFF(MINUTE, inicio, fim) END) / 60 AS ant_h
            FROM paradas_usinas
            WHERE inicio >= %s AND inicio <= %s
            """,
            (
                data_inicio, fim_efetivo,
                data_inicio, fim_efetivo,
                data_inicio - duracao_periodo, data_inicio,
                data_inicio - duracao_periodo, data_inicio,
                data_inicio - duracao_periodo, fim_efetivo,
            ),
        )
        row = cur.fetchone() or {}
        variacao_paradas = variacao_percentual(
            float(row.get("atual_qtd") or 0), float(row.get("ant_qtd") or 0)
        )
        variacao_horas = variacao_percentual(
            float(row.get("atual_h") or 0), float(row.get("ant_h") or 0)
        )

    # usina com mais paradas no período filtrado
    cur.execute(
        """
        SELECT nome_usina AS usina, COUNT(*) AS qtd
        FROM paradas_usinas
        WHERE inicio BETWEEN %s AND %s
        GROUP BY nome_usina
        ORDER BY qtd DESC
        LIMIT 1
        """,
        (data_inicio, data_fim),
    )
    row = cur.fetchone()
    usina_top_nome = row["usina"] if row else None
    usina_top_qtd = row["qtd"] if row else None

    # paradas por dia (dentro do período)
    cur.execute(
        """
        SELECT DATE(inicio) AS dia, COUNT(*) AS qtde
        FROM paradas_usinas
        WHERE inicio BETWEEN %s AND %s
        GROUP BY DATE(inicio)
        ORDER BY dia
        """,
        (data_inicio, data_fim),
    )
    rows = cur.fetchall()
    dias_labels = [r["dia"].strftime("%d/%m") for r in rows]
    dias_values = [r["qtde"] for r in rows]

    # paradas por motivo (no período)
    cur.execute(
        """
        SELECT m.descricao AS motivo, COUNT(*) AS qtde
        FROM paradas_usinas p
        JOIN motivos_parada m ON m.id = p.motivo_id
        WHERE p.inicio BETWEEN %s AND %s
        GROUP BY m.descricao
        ORDER BY qtde DESC
        """,
        (data_inicio, data_fim),
    )
    rows = cur.fetchall()
    motivos_labels = [r["motivo"] for r in rows]
    motivos_values = [r["qtde"] for r in rows]

    # paradas por usina (no período)
    cur.execute(
        """
        SELECT nome_usina AS usina, COUNT(*) AS qtde
        FROM paradas_usinas
        WHERE inicio BETWEEN %s AND %s
        GROUP BY nome_usina
        ORDER BY qtde DESC
        """,
        (data_inicio, data_fim),
    )
    rows = cur.fetchall()
    usinas_labels = [r["usina"] for r in rows]
    usinas_values = [r["qtde"] for r in rows]

    cur.close()
    conn.close()

    # textos para o cabeçalho (período exibido)
    mes_ini = data_inicio.month
    ano_ini = data_inicio.year
    mes_fim = data_fim.month
    ano_fim = data_fim.year

    meses = [
        "",
        "Janeiro",
        "Fevereiro",
        "Março",
        "Abril",
        "Maio",
        "Junho",
        "Julho",
        "Agosto",
        "Setembro",
        "Outubro",
        "Novembro",
        "Dezembro",
    ]

    if ano_ini == ano_fim and mes_ini == mes_fim:
        # período todo dentro de um único mês
        mes_referencia_str = meses[mes_ini]
        ano_referencia = ano_ini
    else:
        # período cruzando meses/anos: mostra como faixa
        mes_referencia_str = (
            f"{data_inicio.strftime('%d/%m/%Y')} a {data_fim.strftime('%d/%m/%Y')}"
        )
        ano_referencia = ""  # não precisa aqui

    return render_template(
        "home.html",
        total_paradas_hoje=total_paradas_hoje,
        total_paradas_mes=total_paradas_mes,
        horas_paradas_mes=horas_paradas_mes,
        variacao_paradas=variacao_paradas,
        variacao_horas=variacao_horas,
        usina_top_nome=usina_top_nome,
        usina_top_qtd=usina_top_qtd,
        ano_referencia=ano_referencia,
        mes_referencia_str=mes_referencia_str,
        data_hoje_str=hoje.strftime("%d/%m/%Y"),
        # listas puras: o template serializa com |tojson (escapa </script>)
        dias_labels=dias_labels,
        dias_values=dias_values,
        motivos_labels=motivos_labels,
        motivos_values=motivos_values,
        usinas_labels=usinas_labels,
        usinas_values=usinas_values,
        data_inicio_str=data_inicio_str,
        data_fim_str=data_fim_str,
        dashboard_url=os.getenv("DASHBOARD_URL", "#"),
    )


@app.route("/motivos/editar", methods=["POST"])
@login_required
def editar_motivo():
    motivo_id = parse_int(request.form.get("id"))
    descricao = request.form.get("descricao", "").strip()[:150]

    if not motivo_id or not descricao:
        flash("Descrição não pode ser vazia.", "danger")
        return redirect(url_for("motivos"))

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE motivos_parada SET descricao = %s WHERE id = %s",
        (descricao, motivo_id),
    )
    conn.commit()
    cur.close()
    conn.close()

    flash("Motivo atualizado com sucesso.", "success")
    return redirect(url_for("motivos"))


@app.route("/paradas", methods=["GET", "POST"])
@login_required
def paradas():
    if request.method == "POST":
        nome_usina = (request.form.get("nome_usina") or "").strip()
        inicio_dt = parse_data(request.form.get("inicio"))
        fim_dt = parse_data(request.form.get("fim"))
        motivo_id = parse_int(request.form.get("motivo_id"))
        observacao = request.form.get("observacao", "").strip()[:4000]

        if not nome_usina or not motivo_id:
            flash("Selecione a usina e o motivo da parada.", "danger")
        elif inicio_dt is None or fim_dt is None or fim_dt <= inicio_dt:
            flash("Erro ao interpretar datas da parada.", "danger")
        else:
            conn = get_db_connection()
            cur = conn.cursor()
            try:
                cur.execute(
                    """
                    INSERT INTO paradas_usinas
                        (nome_usina, motivo_id, inicio, fim, observacao, criado_por)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        nome_usina,
                        motivo_id,
                        inicio_dt,
                        fim_dt,
                        observacao or None,
                        int(current_user.id),
                    ),
                )
                conn.commit()
            finally:
                cur.close()
                conn.close()
            flash("Parada registrada com sucesso.", "success")

        # redireciona para limpar POST e manter filtros atuais
        return redirect(
            url_for(
                "paradas",
                usina=request.args.get("usina"),
                data_inicio=request.args.get("data_inicio"),
                data_fim=request.args.get("data_fim"),
            )
        )

    # Filtros
    usina_sel = request.args.get("usina")  # None ou "" = todas
    data_inicio_str = request.args.get("data_inicio")
    data_fim_str = request.args.get("data_fim")

    hoje = datetime.today().date()
    data_inicio = parse_data(data_inicio_str)
    if data_inicio is None:
        data_inicio = datetime.combine(hoje.replace(day=1), datetime.min.time())
        data_inicio_str = data_inicio.date().isoformat()

    data_fim = parse_data(data_fim_str)
    if data_fim is None:
        primeiro_mes_seguinte = (hoje.replace(day=1) + timedelta(days=32)).replace(
            day=1
        )
        data_fim = datetime.combine(
            primeiro_mes_seguinte - timedelta(days=1),
            datetime.max.time(),
        )
        data_fim_str = data_fim.date().isoformat()
    else:
        data_fim = datetime.combine(data_fim, datetime.max.time())

    # Uma única conexão para listas de filtro + detecção de intervalos
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT DISTINCT nome_usina FROM usinas_status_historico ORDER BY nome_usina"
        )
        usinas = [row["nome_usina"] for row in cur.fetchall()]
        cur.execute(
            "SELECT id, descricao FROM motivos_parada WHERE ativo = 1 ORDER BY descricao"
        )
        motivos = cur.fetchall()
        cur.close()

        alvo = [usina_sel] if usina_sel else usinas
        intervalos = []
        for u in alvo:
            intervalos.extend(obter_intervalos_parada(u, data_inicio, data_fim, conn))
    finally:
        conn.close()

    if not usina_sel:
        intervalos.sort(key=lambda x: x["inicio"])

    return render_template(
        "paradas.html",
        usuario=current_user.username,
        usinas=usinas,
        motivos=motivos,
        usina_sel=usina_sel,
        data_inicio_str=data_inicio_str,
        data_fim_str=data_fim_str,
        intervalos=intervalos,
    )


@app.route("/motivos", methods=["GET", "POST"])
@login_required
def motivos():
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    # Se for POST, estamos criando um novo motivo
    if request.method == "POST":
        descricao = request.form.get("descricao", "").strip()[:150]
        if descricao:
            cur.execute(
                "INSERT INTO motivos_parada (descricao, ativo) VALUES (%s, 1)",
                (descricao,),
            )
            conn.commit()
            flash("Motivo de parada cadastrado com sucesso.", "success")
        else:
            flash("Descrição não pode ser vazia.", "danger")
        cur.close()
        conn.close()
        return redirect(url_for("motivos"))

    # GET: listar todos os motivos
    cur.execute("SELECT id, descricao, ativo FROM motivos_parada ORDER BY descricao")
    motivos = cur.fetchall()
    cur.close()
    conn.close()

    return render_template(
        "motivos.html",
        motivos=motivos,
        usuario=current_user.username,
    )


@app.route("/motivos/<int:motivo_id>/toggle", methods=["POST"])
@login_required
def toggle_motivo(motivo_id):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE motivos_parada SET ativo = 1 - ativo WHERE id = %s",
        (motivo_id,),
    )
    conn.commit()
    cur.close()
    conn.close()
    flash("Status do motivo atualizado.", "info")
    return redirect(url_for("motivos"))


@app.route("/")
def index():
    return redirect(url_for("home"))


if __name__ == "__main__":
    # Roda em porta 5001 para não conflitar com a dashboard.
    # NUNCA ligar debug em produção: o debugger do Werkzeug permite executar
    # código Python remotamente. Use FLASK_DEBUG=1 só em ambiente local.
    app.run(
        host=os.getenv("PARADAS_HOST", "0.0.0.0"),
        port=int(os.getenv("PARADAS_PORT", "5001")),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
        threaded=True,
    )
