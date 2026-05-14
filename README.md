# DataFlow API

Proyecto base de FastAPI.

## Requisitos

- Python 3.11+

## Instalacion

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Desarrollo

```bash
uvicorn app.main:app --reload
```

La API queda disponible en:

- http://127.0.0.1:8000
- http://127.0.0.1:8000/docs

## Endpoints

Listar offenders paginados, 100 por pagina:

```text
GET /api/v1/offeders?page=1
```

Tambien acepta `page_size`, con maximo `100`:

```text
GET /api/v1/offeders?page=2&page_size=100
```

## Tests

```bash
pytest
```

## ETL NSOPW por ZIP

El script lee `api.zipcodes`, llama el endpoint NSOPW por tandas de ZIPs y guarda los offenders
en `api.offeders`. El progreso queda en `api.process_number."on"` con el ultimo
`api.zipcodes.id` procesado correctamente.

```bash
source .venv/bin/activate
python -m app.etl.nsopw_zip_etl --limit 5 --batch-size 5 --delay-seconds 10
```

Para procesar todos los ZIPs pendientes desde el cursor actual:

```bash
python -m app.etl.nsopw_zip_etl --all --batch-size 5 --delay-seconds 10 --timeout-seconds 300
```

El delay se aplica antes de cada request real al API, incluyendo los sub-requests
cuando una tanda se divide por errores `422`.

Variables opcionales:

```bash
export DATABASE_URL="postgresql://postgres:postgres@localhost:5432/app_db"
export NSOPW_ETL_LIMIT=5
export NSOPW_ETL_BATCH_SIZE=5
export NSOPW_ETL_DELAY_SECONDS=10
```

Para probar sin guardar ni avanzar el cursor:

```bash
python -m app.etl.nsopw_zip_etl --limit 1 --dry-run
```

Para reiniciar desde el primer ZIP:

```sql
update api.process_number set "on" = '0';
```
