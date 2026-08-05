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
- `api.hotel_trafficking_cases`
- `api.hotel_trafficking_defendants`
- `api.hotel_trafficking_case_matches`

## Vistas

- `api.texas_offender_profiles`: campos principales y arrays del XML Texas
  (`profile_payload.texas_rapsheet`) expuestos como columnas. Para Texas,
  `offenses` es requerido; si el XML no trae ofensas, el registro queda como
  `failed` para reintento.
- `api.minnesota_offender_profiles`: campos principales del perfil publico de
  Minnesota (`profile_payload.minnesota_profile`) expuestos como columnas.

`api.offeders` guarda todos los datos del offender en un solo registro:

- nombre, genero, fecha de nacimiento, edad, URLs y jurisdiccion
- `aliases` como `jsonb`
- `locations` como `jsonb`
- primera ubicacion duplicada en columnas simples para filtrar por ZIP/ciudad
- `source_payload` con el objeto original completo
- `profile_raw_html` y `profile_payload` con la pagina de detalle tomada desde `offender_uri`
- estado de descarga en `profile_fetch_status`, `profile_fetch_error` y `profile_fetched_at`
  (`fetched`, `failed`, `conditions_of_use`)

`api.zipcodes` tiene:

- `id`
- `zip`
- `city`
- `state_name`

`api.process_number` guarda el cursor del ETL:

- `"on"`: ultimo `api.zipcodes.id` procesado

`api.hotel_trafficking_cases` guarda candidatos de casos CourtListener/RECAP:

- `courtlistener_docket_id`
- `case_name`
- `date_filed` y `date_finished`
- `district` y `district_code`
- `case_number`
- `cause`
- `courtlistener_url`
- `review_status`
- `source_payload` con el resumen JSON normalizado completo

`api.hotel_trafficking_defendants` guarda demandados por caso:

- `case_id`
- `name`
- `is_hotel_defendant`
- `source`

`api.hotel_trafficking_case_matches` guarda por que entro un caso:

- `matched_code_section`
- `matched_category`
- `matched_jurisdiction`
- `matched_state_abbrev`
- `query_used`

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
/offeders?profile_fetch_status=eq.fetched
/texas_offender_profiles
/texas_offender_profiles?risk_level=eq.NOT%20REPORTED
/minnesota_offender_profiles
/minnesota_offender_profiles?mndoc_offender_id=eq.222333
/hotel_trafficking_cases
/hotel_trafficking_cases?district_code=eq.wawd
/hotel_trafficking_cases?review_status=eq.likely_relevant
/hotel_trafficking_defendants?is_hotel_defendant=eq.true
/hotel_trafficking_case_matches?matched_category=eq.TVPRA_CIVIL
/zipcodes
/zipcodes?zip=eq.20001
/process_number
```
