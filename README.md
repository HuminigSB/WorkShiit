# Controle de ponto (timesheet)

Monólito Django + HTMX + Tailwind para registro de ponto com múltiplos vínculos,
banco de horas por dia da semana e comprovante de auditoria por e-mail com hash SHA-256.

O nome exibido vem de `APP_NAME` no `.env` (padrão `WorkShiit`). Troque e reinicie o servidor, sem rebuild.

## Estrutura

```
config/                  settings (lidos do .env), urls, wsgi/asgi
timesheet/               app: models, services, views, forms, admin, migrations/, tests.py
templates/               páginas (Tailwind + HTMX) e e-mails
static/icons/            ícones do PWA
requirements.txt         dependências com versões exatas
.env.example             todas as variáveis de produção, documentadas
Procfile                 comandos de release/web para PaaS (Render, Railway, Heroku…)
```

Este pacote não traz banco, uploads, `.env` nem dados de demonstração:
o banco nasce vazio com `migrate` e o primeiro acesso é criado com `createsuperuser` ou pelo cadastro em `/accounts/signup/`.

## Deploy em servidor Linux (VPS)

Requisitos: Python 3.12+, PostgreSQL (recomendado), um proxy com HTTPS (nginx, Caddy ou o do provedor).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install "psycopg[binary]"          # se DB_ENGINE=postgres

cp .env.example .env                   # preencha SECRET_KEY, ALLOWED_HOSTS, banco e SMTP
python -c "import secrets; print(secrets.token_urlsafe(50))"   # gera o SECRET_KEY

python manage.py check --deploy        # valida as configurações de produção
python manage.py migrate               # cria o banco limpo
python manage.py collectstatic --noinput
python manage.py createsuperuser       # primeiro administrador

gunicorn config.wsgi --bind 127.0.0.1:8000 --workers 3
```

Coloque o gunicorn atrás do proxy HTTPS (encaminhando `X-Forwarded-Proto`). Arquivos estáticos são servidos pelo próprio
Django via WhiteNoise; não é preciso configurar `/static/` no proxy.

**Fotos (`MEDIA_ROOT`)**: ficam em disco e são servidas por uma view com controle de acesso (nunca exponha `/media/` no proxy).
Em PaaS com disco efêmero, aponte `MEDIA_ROOT` para um volume persistente.

**GPS**: o navegador só libera a geolocalização em HTTPS.

### PaaS (Render, Railway, Heroku…)

O `Procfile` já roda `migrate` + `collectstatic` na fase de release e sobe o gunicorn na porta `$PORT`.
Defina as variáveis do `.env.example` no painel do provedor.

### Windows Server

O gunicorn não roda no Windows; use `pip install waitress` e
`waitress-serve --listen=127.0.0.1:8000 config.wsgi:application`.

## Atualizando uma instalação existente

```bash
git pull   # ou copie a nova versão do pacote, preservando .env e media/
pip install -r requirements.txt
python manage.py migrate
python manage.py collectstatic --noinput
# reinicie o gunicorn
```

## Testes

```bash
python manage.py test timesheet
```

## Regras implementadas

- **Horários**: `recorded_at` (`auto_now_add`) é o instante real em que o servidor recebeu a batida e nunca muda.
  `timestamp` é o horário que vale para a jornada: igual a `recorded_at`, exceto quando a empresa permite horário manual
  (`allow_manual_time`) e o colaborador ajusta a data/hora dentro da tolerância (`manual_time_tolerance_minutes`, 0 = livre).
  Ajustes acima de 1 min ficam marcados com `is_manual_time` e aparecem como "manual"/✎ na tela, no relatório e no e-mail.
- **Tipo da batida** (Entrada/Saída) é decidido pelo servidor a partir da última batida.
- **Imutabilidade**: `TimeEntry.save()` só permite inserção; `delete()` é bloqueado; o admin é somente leitura.
  Pontos lançados errado são **anulados** (soft delete com autor, data e motivo), deixam de contar nas horas e geram e-mail de auditoria.
- **audit_hash**: SHA-256 de `job | tipo | timestamp | recorded_at | manual | lat | lon` (UTC, µs) seguido dos bytes da foto já comprimida.
  O hash é versionado (`audit_hash_version`): batidas anteriores ao horário manual seguem o formato v1 e continuam verificáveis.
  O relatório recalcula o hash e mostra ✓/⚠ por registro.
- **Regras por empresa** (editáveis pelo OWNER): exigir GPS, exigir foto, permitir horário manual e tolerância.
  O servidor sempre revalida; a interface só antecipa o aviso.
- **Foto**: `capture="user"`; no servidor o Pillow corrige a orientação, remove EXIF, reduz para no máximo 1280px e salva em JPEG.
  As fotos **não** ficam públicas em `/media/`: são servidas por uma view que confere permissão.
- **E-mail de auditoria**: sempre para `company.audit_email` (se houver) e para o colaborador quando ele marca a opção.
  Falhas de SMTP são logadas e não impedem a batida.
- **Saldo**: minutos trabalhados no dia contra a meta daquele dia da semana do `Job`. Turnos que cruzam a meia-noite são divididos entre os dias.
  Uma entrada sem saída por mais de `MAX_SHIFT_HOURS` (padrão 16h) é considerada esquecida: não soma horas e libera uma nova Entrada.
- **Anti clique duplo**: intervalo mínimo entre batidas (`PUNCH_MIN_INTERVAL_SECONDS`, padrão 30s).
- **Vínculos**: um `PENDING`/`APPROVED` por usuário+empresa (constraint parcial no banco); `ARCHIVED` preserva o histórico.
  O último proprietário ativo não pode encerrar o próprio vínculo.

## Escalando

- Envio de e-mail síncrono: para volume alto, mova para uma fila (Celery/RQ).
- Fotos em disco: para múltiplos servidores, use S3/compatível via `django-storages`.
