# macro-monitor-sec

Copia semanal, filtrada y sin transformar, de los estados financieros anuales (20-F, XBRL) que presentan a la SEC los
emisores de `sec/tickers.txt`. La lee el módulo de crédito de la planilla Montos (Apps Script), que no puede consultar a
la SEC directamente (la SEC rechaza las consultas que salen de los servidores compartidos de Google).

- Fuente: API oficial de la SEC (`data.sec.gov/api/xbrl/companyfacts`). Cada hecho conserva `accn` (número de
  presentación) y `filed` (fecha), para rastrear el dato hasta el formulario original.
- Filtro: formularios anuales (20-F, 20-F/A, 40-F, 10-K, 10-K/A), monedas USD y ARS, cierres desde 2017.
- Corre los lunes (y a mano desde Actions › "Datos SEC (20-F) para Montos" › Run workflow).
- Secreto requerido: `SEC_CONTACTO` (contacto para el User-Agent que exige la SEC).

## Copia de BYMA (data/byma/)

Desde el 16/11/2026 BYMA rechaza las consultas que salen de los servidores de Google ("Dirección no disponible"), así que
Montos no puede leer el Boletín Diario BCBA (avisos "Adecuación de montos listados": canjes, recompras, rescates) ni las
fichas técnicas. El workflow "Datos BYMA para Montos (espejo)" (`.github/workflows/byma.yml`, días hábiles 07:37, 12:07 y
19:47 de Buenos Aires) los copia sin transformar:

- `data/byma/boletin/AAAA-MM-DD.txt`: páginas del boletín con "Adecuación de montos listados" (y la siguiente), texto de
  `pdftotext` en orden de lectura; el encabezado dice el id de BYMA y la URL de descarga. `boletin/index.json`: estado de cada día.
- `data/byma/fichas.json`: montoNominal y montoResidual de cada especie de `byma/tickers.txt` (se agregan solos los títulos
  nuevos del Tesoro que aparecen en las licitaciones de A3 o en los avisos del boletín).
- `data/byma/estado.json`: si BYMA respondió desde GitHub y cuándo fue la última corrida buena.

Montos (Montos_Fuentes v1.10 / Montos_Novedades v1.6) lo usa solo si BYMA directo no responde. URL: propiedad del script
`BYMA_DATOS_URL` o, si falta, `SEC_DATOS_URL` + `byma/`. Pruebas: `python byma/test_bajar.py`.
