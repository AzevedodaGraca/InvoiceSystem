# InvoiceSystem v1.0 — Backend de Processamento e Gestão de Facturas

Sistema backend robusto, modular e seguro para ingestão, extracção de dados (OCR/digital), parsing de campos contabilísticos e gestão completa do ciclo de vida de facturas em formato PDF.

---

## 1. Arquitectura e Tecnologias

O sistema combina uma API assíncrona em **FastAPI**, persistência relacional com **SQLAlchemy 2.0 (asyncpg / psycopg3)** e **PostgreSQL 15**, migrações de esquema com **Alembic**, fila de tarefas em segundo plano com **Celery + Redis** e uma camada de processamento de documentos com `pdfplumber` e `pytesseract`.

```
                       +-------------------+
                       |    Cliente / UI   |
                       +---------+---------+
                                 |
     1. POST /upload-invoice     | 4. GET /invoice/{id}
     2. GET /invoices (filtros)  | 5. GET /invoice/{id}/pdf
                                 v
                       +-------------------+
                       |      FastAPI      |
                       |    (API Layer)    |
                       +----+---------+----+
                            |         |
      (Upload Seguro / Hash)|         | Persistência / Consultas
      (10 MB / Magic Bytes) v         v
                       +----+----+  +-------------+
                       | Uploads |  | PostgreSQL  |
                       | Storage |  |  (Invoices) |
                       +----+----+  +-------------+
                            |
           +----------------+----------------+
           |                                 |
           v                                 v
     +------------+                    +------------+
     | pdfplumber |                    | pytesseract|
     |  (Digital) |                    |    (OCR)   |
     +-----+------+                    +-----+------+
           |                                 |
           +----------------+----------------+
                            v
               +--------------------------+
               |   InvoiceParserService   |
               | (RegEx / Heurísticas)    |
               +--------------------------+
```

### Principais Capacidades
- **Upload Seguro com Streaming**: Validação de assinatura mágica (`%PDF-`), imposição estrita de 10 MB em blocos (limpeza imediata de ficheiros parciais) e cálculo de hash criptográfico **SHA-256** sem sobrecarga de memória.
- **Prevenção de Duplicados**: Verificação por SHA-256 contra a base de dados, rejeitando re-envios com **HTTP 409 Conflict**.
- **Parsing Automático de Metadados**: Extracção de fornecedor/empresa, número de factura, NIF/VAT, datas de emissão e vencimento, valores financeiros (subtotal, IVA, total) e moeda.
- **Listagem Paginada e Filtros Inteligentes**: Suporte a paginação com `limit` (máximo 100) e `offset`, filtros parciais case-insensitive para empresa, fornecedor e número de factura, filtros por data/intervalo e ordenação estável (`created_at DESC, id DESC`).
- **Download Seguro**: Endpoint de download de PDFs protegendo contra vulnerabilidades de *Path Traversal*, resolução de directórios em `UPLOAD_DIR`, cabeçalho `Content-Disposition` seguro e tratamento de ficheiros em falta sem perda de dados.
- **Compatibilidade Python 3.9 a 3.12**: Suporte a ambientes de desenvolvimento e produção modernos.

---

## 2. Pré-requisitos

### 2.1 Dependências de Sistema (OCR e PDF)
Para suporte a facturas digitalizadas/scaneadas e conversão de páginas PDF:

- **macOS (via Homebrew):**
  ```bash
  brew install tesseract poppler
  ```
- **Linux (Debian / Ubuntu):**
  ```bash
  sudo apt-get update && sudo apt-get install -y tesseract-ocr poppler-utils
  ```

### 2.2 Docker & Docker Compose
Instale o Docker Engine ou Docker Desktop para executar os serviços de PostgreSQL e Redis.

### 2.3 Python
- Python 3.9+, Python 3.11 ou Python 3.12 (recomendado para novos ambientes de produção).

---

## 3. Instalação e Configuração

### 3.1 Configuração do Ambiente Virtual
```bash
# Criar ambiente virtual
python3 -m venv .venv

# Activar o ambiente virtual
# No macOS/Linux:
source .venv/bin/activate
# No Windows:
# .venv\Scripts\activate
```

### 3.2 Instalação das Dependências
```bash
pip install --upgrade pip
pip install -r requirements.txt
```

### 3.3 Variáveis de Ambiente
Copie o modelo de configuração:
```bash
cp .env.example .env
```

Campos disponíveis no `.env`:
| Variável | Descrição | Valor por Omissão |
| :--- | :--- | :--- |
| `DATABASE_URL` | Ligação assíncrona para o FastAPI (`asyncpg`) | `postgresql+asyncpg://postgres:postgres@localhost:5433/invoice_db` |
| `SYNC_DATABASE_URL` | Ligação síncrona para Alembic e Celery (`psycopg`) | `postgresql+psycopg://postgres:postgres@localhost:5433/invoice_db` |
| `CELERY_BROKER_URL` | URL do broker Redis para tarefas em fila | `redis://localhost:6380/0` |
| `CELERY_RESULT_BACKEND` | URL de backend de resultados Celery | `redis://localhost:6380/0` |
| `GEMINI_API_KEY` | Chave Google Gemini (opcional; fallback para regex) | `PLACEHOLDER_REQUIRED` |
| `UPLOAD_DIR` | Directório para armazenamento de ficheiros | `./uploads` |
| `LOG_LEVEL` | Nível de detalhe do logging | `INFO` |

> [!NOTE]
> O ficheiro `.env` está configurado no `.gitignore` e não deve ser versionado no Git para salvaguardar credenciais.

---

## 4. Inicialização dos Serviços e Base de Dados

### 4.1 Iniciar PostgreSQL e Redis via Docker
```bash
docker-compose up -d
```
O `docker-compose.yml` inclui *healthchecks* automáticos para assegurar a prontidão dos serviços antes das ligações da API.

### 4.2 Executar Migrações Alembic
```bash
alembic upgrade head
```
Histórico de migrações:
1. `a001_initial_tables`: Criação inicial das tabelas `invoices` e `jobs`.
2. `afc8b975b79d_extend_invoice_model`: Adição de campos financeiros e endereços.
3. `b201_add_invoice_tracking`: Adição de rastreabilidade (`invoice_number`, `original_filename`, `stored_filename`, `file_hash`).

---

## 5. Execução da Aplicação

### 5.1 Servidor da API (FastAPI)
```bash
uvicorn src.main:app --reload --port 8000
```
O servidor estará acessível em `http://localhost:8000`.

### 5.2 Documentação Interactiva
- **Swagger UI**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc**: [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **OpenAPI Schema**: [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json)

### 5.3 Execução em Contentor Docker (Opcional)
```bash
# Construção da imagem Docker baseada em Python 3.12-slim
docker build -t invoice-system:latest .

# Execução do contentor
docker run -p 8000:8000 --env-file .env invoice-system:latest
```

---

## 6. Referência da API

### `POST /api/v1/upload-invoice`
- **Descrição:** Envia uma factura PDF com validação rigorosa de assinatura mágica, limite de 10 MB, cálculo SHA-256 e parsing imediato.
- **Content-Type:** `multipart/form-data` (`file`: ficheiro PDF).
- **Respostas:**
  - `201 Created`: Factura aceite, processada e persistida.
  - `400 Bad Request`: Extensão inválida ou assinatura do ficheiro não corresponde a `%PDF-`.
  - `409 Conflict`: Conteúdo duplicado já existente na base de dados (mesmo SHA-256).
  - `413 Request Entity Too Large`: Ficheiro ultrapassa o limite de 10 MB.
  - `415 Unsupported Media Type`: MIME type inválido.

### `GET /api/v1/invoice/{invoice_id}`
- **Descrição:** Obtém os detalhes completos de uma factura pelo seu identificador (UUID). Suporta também consulta por ID de Job.
- **Respostas:**
  - `200 OK`: Devolve o objecto `JobResponse` contendo o registo da factura.
  - `404 Not Found`: Factura ou Job inexistente.

### `GET /api/v1/invoices`
- **Descrição:** Listagem paginada de facturas com filtros opcionais e ordenação estável (`created_at DESC, id DESC`).
- **Parâmetros de Query:**
  - `limit` (int, default `20`, min `1`, max `100`): Limite de registos por página.
  - `offset` (int, default `0`, min `0`): Deslocamento para paginação.
  - `company_name` (str, opcional): Pesquisa parcial sem distinção entre maiúsculas/minúsculas.
  - `supplier` (str, opcional): Alias para `company_name`.
  - `invoice_number` (str, opcional): Pesquisa parcial por número de factura.
  - `invoice_date` (date, `YYYY-MM-DD`, opcional): Filtro por data exacta.
  - `start_date` / `end_date` (date, opcional): Intervalo de datas.
- **Respostas:**
  - `200 OK`: Lista de facturas (`List[InvoiceListResponse]`).
  - `400 Bad Request`: Se `start_date > end_date`.
  - `422 Unprocessable Entity`: Parâmetros de paginação inválidos.

### `GET /api/v1/invoice/{invoice_id}/pdf`
- **Descrição:** Download seguro do PDF original associado à factura.
- **Respostas:**
  - `200 OK`: Ficheiro em streaming (`application/pdf`) com cabeçalho `Content-Disposition`.
  - `400 Bad Request`: Tentativa de *Path Traversal* ou nome de ficheiro inválido.
  - `404 Not Found`: Factura inexistente ou ficheiro ausente no servidor.

---

## 7. Execução dos Testes Automatizados

A suíte de testes unitários e de integração cobre upload, segurança, consultas, paginação, integridade de dados e download:

```bash
# Executar toda a suíte de testes
.venv/bin/python -m unittest discover -s tests -v
```

### Módulos de Teste
1. **`tests/test_upload_security.py`** (5 testes):
   - Streaming em blocos com limite de 10 MB.
   - Rejeição de assinaturas PDF inválidas (`%PDF-`).
   - Detecção de duplicados com retorno **HTTP 409 Conflict**.
   - Limpeza garantida de ficheiros parciais em falha.
2. **`tests/test_invoice_query.py`** (8 testes):
   - Consulta individual por ID com metadados completos.
   - Resposta HTTP 404 para ID inexistente.
   - Paginação determinística e sem sobreposição.
   - Validação estrita de limites (`limit <= 100`, `offset >= 0`).
   - Filtros por `company_name`, `supplier` e `invoice_number`.
   - Filtros por data exacta e intervalo (`start_date` e `end_date`).
   - Ordenação estável descendente.
   - Garantia de não vazamento de caminhos absolutos ou credenciais.
3. **`tests/test_invoice_download.py`** (5 testes):
   - Download de PDF existente com conteúdo binário verificado.
   - Cabeçalhos `Content-Type` e `Content-Disposition` conformes.
   - Fallback de nome de download quando `original_filename` está omisso.
   - Tratamento de ficheiros em falta no disco (404 sem apagar registos da BD).
   - Mitigação de tentativas de *Path Traversal* (rejeição segura 400).
4. **`tests/test_persistence.py`** (2 testes):
   - Persistência e integridade relacional no PostgreSQL.
   - Suporte a retrocompatibilidade com campos nulos.
5. **`tests/test_e2e_flow.py`** (1 teste):
   - Fluxo completo de ponta a ponta: upload de PDF gerado em memória, extracção digital, persistência e validação por API.

---

## 8. Limitações Conhecidas e Funcionalidades Futuras

- **Autenticação e Multi-Tenancy**: A versão 1.0 não inclui autenticação (JWT / OAuth2). Recomendado isolamento por utilizador/empresa em versões futuras.
- **Tabelas de Itens da Factura (Line Items)**: A extracção actual foca-se nos totais, cabeçalho e metadados fiscais; extracção granular de linhas individuais está prevista para v2.0.
- **Armazenamento em Nuvem**: O armazenamento actual é local via sistema de ficheiros (`UPLOAD_DIR`). A integração com S3 ou Google Cloud Storage é recomendada para arquiteturas distribuídas.
- **Operações de Ciclo de Vida**: Operações de actualização manual (`PATCH`) e anulação (`DELETE`) não estão expostas na v1.0 para preservar a imutabilidade do histórico fiscal.
