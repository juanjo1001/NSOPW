# ETL NSOPW Overview

## Flujo Alto Nivel

```mermaid
flowchart TD
    A[Inicio ETL] --> B[Leer cursor api.process_number.on]
    B --> C[Consultar api.zipcodes]
    C --> D[Tomar ZIPs con id mayor al cursor]
    D --> E[Agrupar en batches]
    E --> F[Enviar request a NSOPW]
    F --> G{Respuesta}

    G -->|200 OK| H[Leer offenders del payload]
    H --> I[Guardar/actualizar en api.offeders]
    I --> J[Actualizar cursor al ultimo zipcode_id del batch]
    J --> K[Esperar delay]
    K --> C

    G -->|422 batch rechazado| L[Dividir batch en partes mas pequenas]
    L --> F

    G -->|422 con un solo ZIP| M[Saltar ZIP]
    M --> N[Actualizar cursor a ese zipcode_id]
    N --> K

    G -->|403 Cloudflare| O[Esperar y reintentar]
    O --> F

    G -->|Error fatal| P[Detener proceso sin avanzar cursor del batch]
```

## Componentes

```mermaid
flowchart LR
    Z[(api.zipcodes)] --> ETL[app.etl.nsopw_zip_etl]
    C[(api.process_number)] --> ETL
    ETL --> NSOPW[NSOPW Search API]
    NSOPW --> ETL
    ETL --> O[(api.offeders)]
    ETL --> C
```

## Logica del Cursor

- `api.process_number."on"` guarda el ultimo `api.zipcodes.id` procesado correctamente.
- `api.nsopw_zip_etl_progress` guarda el estado auditable de cada tanda procesada.
- El ETL consulta siempre:

```sql
select id, zip, city
from api.zipcodes
where id > :cursor
order by id
limit :limit;
```

- Si el cursor esta en `29683`, el siguiente batch empieza en `29684`.
- El cursor solo avanza despues de guardar correctamente un batch, o despues de saltar un ZIP individual rechazado por el API.
- El progreso por tanda puede quedar en `running`, `succeeded`, `skipped`, `split` o `failed`.

## Batching y Throttle

- El script agrupa ZIP codes usando `--batch-size`.
- El comando actual recomendado es:

```bash
python -m app.etl.nsopw_zip_etl --all --batch-size 5 --delay-seconds 10 --timeout-seconds 300
```

- `--batch-size 5`: envia hasta 5 ZIPs por request.
- `--delay-seconds 10`: espera 10 segundos antes de cada request real al API.
- El delay tambien aplica cuando un batch se divide por errores `422`.

## Manejo de Errores

- `200 OK`: guarda todos los offenders devueltos.
- `422`: marca la tanda como `split` y divide el batch en partes mas pequenas.
- `422` con un solo ZIP: marca `skipped`, salta ese ZIP y avanza el cursor para no bloquear todo el proceso.
- `403 Cloudflare`: espera y reintenta.
- Error fatal no manejado: marca `failed`, detiene el proceso y deja el cursor en el ultimo batch exitoso.

## Escritura en Base de Datos

Los datos se guardan por medio de:

```sql
api.import_offeders(payload jsonb)
```

La funcion:

- Lee `payload.offenders`.
- Inserta o actualiza en `api.offeders`.
- Guarda `aliases`, `locations` y `source_payload` como `jsonb`.
- Tolera campos faltantes o nulos.
- Evita duplicados usando `unique (jurisdiction_id, offender_uri)` cuando esos campos existen.
