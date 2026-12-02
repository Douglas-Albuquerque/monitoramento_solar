# Plano de melhorias: visual, segurança e desempenho

Data: 02/12/2026

## 0. Backup e rollback

Backup completo (código + `.git` + alterações não commitadas, sem `venv/`):

```
~/backups/monitoramento_solar_20261202_112856.tar.gz
```

Restaurar tudo:

```bash
cd /home/solar
mv monitoramento_solar monitoramento_solar_descartado
tar -xzf ~/backups/monitoramento_solar_20261202_112856.tar.gz
ln -s ../monitoramento_solar_descartado/venv monitoramento_solar/venv  # ou recriar o venv
sudo systemctl restart solar.service paradas.service
```

Restaurar só um arquivo (ex.: `app_paradas.py`):

```bash
tar -xzf ~/backups/monitoramento_solar_20261202_112856.tar.gz -C /tmp \
    monitoramento_solar/paradas_app/app_paradas.py
cp /tmp/monitoramento_solar/paradas_app/app_paradas.py paradas_app/
```

Para cada fase visual: criar um backup novo antes e fazer um commit separado por fase, assim
`git revert <commit>` desfaz uma fase sem afetar as outras.

---

## 1. Segurança (já aplicado no código, falta reiniciar os serviços)

| # | Problema | Risco | Correção |
|---|----------|-------|----------|
| 1 | `debug=True` nos dois apps escutando em `0.0.0.0` (IP público) | **Crítico**: o debugger do Werkzeug permite executar código no servidor | Debug só com `FLASK_DEBUG=1` |
| 2 | Sem proteção CSRF nos formulários POST | Alto: site externo pode registrar/editar paradas em nome de um usuário logado | Token CSRF por sessão em todos os forms |
| 3 | `?next=` do login aceitava qualquer URL | Médio: open redirect para phishing | Só aceita caminhos internos |
| 4 | Login sem limite de tentativas | Médio: força bruta | Bloqueio de 15 min após 5 falhas (por IP+usuário) |
| 5 | JSON dos gráficos com `\|safe` | Médio: XSS armazenado via descrição de motivo | `\|tojson` |
| 6 | Cookies de sessão sem `SameSite`, sem expiração | Baixo | `HttpOnly`, `SameSite=Lax`, sessão de 12h, `session.clear()` no login |
| 7 | Sem cabeçalhos de segurança | Baixo | `nosniff`, `X-Frame-Options`, `Referrer-Policy`, `no-store` em páginas logadas |
| 8 | `.env`, `evolution_api/.env` e `cookies/` legíveis por qualquer usuário do servidor | Médio | `chmod 600`/`700` |
| 9 | Chart.js carregado do CDN sem versão fixa | Baixo (supply chain / quebra) | Versões fixas `4.4.1` e `2.2.0` |
| 10 | Entradas inválidas (datas, ids) geravam erro 500 | Baixo | Validação com fallback |
| 11 | `target="_blank"` sem `rel="noopener"` | Baixo | Adicionado |

### Pendências de segurança (exigem decisão/infra)

- **HTTPS**: hoje tudo trafega em HTTP puro pelo IP público, inclusive a senha do login.
  Recomendado: Nginx na frente com certificado (Let's Encrypt, se houver domínio) e depois
  `SESSION_COOKIE_SECURE=1`.
- **Servidor WSGI de produção**: trocar `python app.py` por `gunicorn` (ou `waitress`) nos
  units systemd, com os apps escutando só em `127.0.0.1` atrás do Nginx.
- **Firewall**: liberar apenas 80/443 (e SSH); fechar 5000/5001 externamente após o Nginx.
- **Evolution API**: `POSTGRES_PASSWORD: evolution` no `docker-compose.yaml` é a senha padrão; trocar.
- **IP público fora do código**: o link do logo do dashboard agora vem de `PARADAS_URL` no `.env` (feito).
- **pickle de cookies**: `pickle.load` em `cookies/*.pkl` executa código se o arquivo for adulterado;
  com as novas permissões o risco caiu. Migrar para JSON elimina o risco.

## 2. Desempenho (já aplicado)

- `obter_intervalos_parada`: eliminado o padrão N+1 (uma conexão + consulta **por intervalo
  candidato**). Agora são 2 consultas por usina e a checagem de sobreposição é em memória.
  Validado contra a versão antiga em 448 intervalos reais: **resultado idêntico, ~5x mais rápido**
  (5,05 s → 1,06 s no lote de teste).
- `/paradas`: uma conexão para a página inteira; o POST não carrega mais listas desnecessárias
  e não vaza a conexão (antes retornava sem fechar).
- "Paradas hoje": `DATE(inicio) = CURDATE()` → intervalo de datas (usa o índice `idx_data`).
- Dashboard público: uma conexão por requisição (antes 2+) e leitura do cookie jar com cache
  pelo `mtime` do arquivo.
- Arquivos estáticos com cache de 7 dias.

### Próximos passos de desempenho

- Gunicorn com 2–3 workers (o servidor de desenvolvimento do Flask não é feito para produção).
- Pool de conexões (`mysql.connector.pooling`) se o número de usuários crescer.
- Dashboard: trocar o `<meta refresh>` (recarrega a página inteira) por `fetch` de um endpoint
  JSON a cada 2 min, atualizando só os cards.

---

## 3. Melhoria visual

### Esquema de cores atual (mantido)

| Papel | Valor |
|-------|-------|
| Fundo (gradiente radial) | `#284A88` / `#3F6FB5` → `#1F3F6E` → `#122440` |
| Online / ação primária | `#28a745` → `#20c997` |
| Offline | `#dc3545` → `#fd7e14` |
| Erro | `#6c757d` → `#343a40` |
| Superfícies | `rgba(0,0,0,.65)` |
| Atenção | `#ffc107` |

Essas cores viram variáveis CSS (`--azul-900`, `--verde-500` etc.) num arquivo de tema, e
nenhum valor novo de cor é introduzido, só transparências e sombras derivadas delas.

### Fase V1: fundação (sem mudar layout)

- `static/css/theme.css` em cada app com as variáveis acima; remover CSS duplicado de cada template.
- `paradas_app/templates/base.html` com `<head>`, navbar e toasts. Hoje esses blocos se repetem
  em 6 templates; cada página passa a ter só o conteúdo.
- Fonte Inter (Google Fonts) e Bootstrap Icons no lugar dos emojis (🟢🔴⚠️ renderizam diferente
  em cada sistema/TV).

### Fase V2: dashboard público (`webapp`)

- Cabeçalho compacto: corrigir o título com `margin-right: 14rem` e `white-space: nowrap`, que
  estoura em telas médias.
- Faixa-resumo no topo: "4 usinas · 3 online · 1 offline" com relógio da última coleta.
- Cards em vidro fosco (`backdrop-filter: blur`) com borda sutil; o status vira uma faixa
  lateral colorida + pílula "Online/Offline" com ponto pulsante (animação desligada com
  `prefers-reduced-motion`).
- "Há quanto tempo neste status" no card (vem do `usinas_status_historico`).
- Placas da UFV CASA 4 em grade de chips coloridos em vez de lista.
- Atualização sem recarregar a página (ver desempenho) + barra fina de contagem regressiva.
- Modo TV: layout em tela cheia, fonte maior, sem hover, se o painel fica num monitor.

### Fase V3: sistema de paradas (`paradas_app`)

- Navbar fixa com item ativo destacado; em celular vira menu lateral (offcanvas).
- KPIs com ícone, faixa de destaque na cor do tema e variação vs. período anterior.
- Gráficos: barras no gradiente verde do tema em vez de branco chapado, grade discreta,
  tooltips em pt-BR; paleta do donut derivada das cores do tema.
- Tabelas: cabeçalho fixo, linhas com hover, badges de duração, estado vazio ilustrado.
- Formulário de classificação (`/paradas`) em cards por intervalo com ação principal clara.
- Login: card em vidro centralizado, logo, mostrar/ocultar senha, botão com estado de carregamento.

### Fase V4: acabamento

- Contraste AA em textos sobre gradientes (alguns `text-white-50` ficam abaixo do mínimo).
- Foco visível para teclado, `aria-label` nos botões só com ícone.
- Revisão em 360 px, 768 px, 1366 px e TV 1080p.

### Status (02/12/2026)

- [x] Segurança e desempenho (seções 1 e 2)
- [x] V1 fundação: `theme.css`, `base.html`, ícones, fonte Inter
- [x] V2 dashboard público: faixa-resumo, tempo no status, aviso de coleta atrasada, atualização parcial, modo TV
- [x] V3 sistema de paradas: KPIs com variação, gráficos no tema (paleta validada para daltonismo),
      estados vazios, selos de duração, reincidência destacada, login com mostrar senha
- [x] V4 acabamento: texto fraco 0.55→0.7, botões verdes com texto azul-escuro (5:1–7:1),
      véu escuro nos cards online/offline do painel, foco de teclado visível em botões/campos/KPIs,
      % do donut com contorno, revisão em 360/768/1366/1080p (corrigida rolagem lateral em /paradas no celular)

### Ordem sugerida

1. Reiniciar os serviços para aplicar segurança/desempenho (já feito no código).
2. V1 → V2 → V3 → V4, cada fase com backup + commit próprio e validação no navegador antes da próxima.
