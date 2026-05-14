# Database

Schema PostgreSQL preparado para PostgREST.

## Aplicar schema

```bash
psql "$DATABASE_URL" -f database/schema.sql
```

## PostgREST

Expone el schema `api`:

```ini
db-schemas = "api"
```

## Tablas

- `api.offeders`
- `api.zipcodes`
- `api.process_number`

`api.offeders` guarda todos los datos del offender en un solo registro:

- nombre, genero, fecha de nacimiento, edad, URLs y jurisdiccion
- `aliases` como `jsonb`
- `locations` como `jsonb`
- primera ubicacion duplicada en columnas simples para filtrar por ZIP/ciudad
- `source_payload` con el objeto original completo

`api.zipcodes` tiene:

- `id`
- `zip`
- `city`
- `state_name`

`api.process_number` guarda el cursor del ETL:

- `"on"`: ultimo `api.zipcodes.id` procesado

## Importar payload JSON

El SQL incluye el RPC `api.import_offeders(payload jsonb)`.

Desde PostgREST:

```http
POST /rpc/import_offeders
Content-Type: application/json

{
  "payload": {
    "offenders": []
  }
}
```

Tambien puedes mandar directamente el array:

```http
POST /rpc/import_offeders
Content-Type: application/json

{
  "payload": []
}
```

## Consultas utiles

```text
/offeders
/offeders?jurisdiction_id=eq.DC
/offeders?primary_zip_code=eq.20001
/offeders?full_name=ilike.*ALEXANDER*
/zipcodes
/zipcodes?zip=eq.20001
/process_number
```
