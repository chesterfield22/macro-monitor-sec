"""
Macro Monitor — copia de datos de BYMA Open Data para la planilla Montos.

Por qué existe: desde el 16/11/2026 los servidores de Google (Apps Script) reciben "Dirección no disponible" al consultar
open.bymadata.com.ar, así que Montos dejó de leer el Boletín Diario BCBA (avisos "Adecuación de montos listados") y las
fichas técnicas (VN en circulación). Esta copia corre en GitHub Actions y Montos la lee de raw.githubusercontent.com
(mismo esquema que la copia de la SEC). No transforma datos: guarda lo publicado y de dónde salió.

Fuente: BYMA Open Data (https://open.bymadata.com.ar), los mismos servicios que usa Montos:
  - bnown/newsletters (POST {"date": "dd/MM/yyyy"})  → id del Boletín Diario BCBA del día
  - sba/download/{id} (GET)                          → PDF del boletín
  - bnown/fichatecnica/especies/general (POST {"symbol"}) → montoNominal / montoResidual de cada especie
  Títulos nuevos del Tesoro: licitaciones del Ministerio de Economía en A3 (api.marketdata.mae.com.ar).

Salida (data/byma/):
  boletin/AAAA-MM-DD.txt  texto (pdftotext, orden de lectura) de las páginas del boletín con "ADECUACIÓN DE MONTOS LISTADOS" y la
                          página siguiente (un aviso puede seguir en otra página). Vacío si ese día no hubo adecuaciones.
  boletin/index.json      {fecha: {estado, id, paginas, avisos, bytes_pdf, actualizado, error}}
                          estado: OK | SIN BOLETIN (HTTP 200 con índice vacío pasados DIAS_SIN_BOLETIN días: feriado)
                                  | PENDIENTE | FALLA (cualquier otra respuesta: se reintenta en la próxima corrida)
                          | NO DISPONIBLE (BYMA rechazó el índice en INTENTOS_NO_DISP corridas y la fecha tiene más de
                            DIAS_NO_DISP días: ya no se reintenta; Montos lo informa como boletín no leído)
  fichas.json             {corrida, fichas: {TICKER: {estado, montoNominal, montoResidual, http}}}
                          (incluye también todas las especies subsoberanas de subsoberanos.json, para el control diario)
  subsoberanos.json       (11/12/2026) fichas técnicas COMPLETAS de las especies de provincias, CABA y municipios listadas en
                          BYMA: {corrida, fuente, listados: {ruta: cantidad}, fichas: {SIMBOLO: {listado, consultado, data}},
                          nacionales: [símbolos del Tesoro y del BCRA, que no se vuelven a pedir]}. Universo: listados
                          "public-bonds" y "lebacs" de BYMA Open Data (los mismos que lee Montos). Si un listado falla se
                          conserva la copia anterior; si falla la ficha de un símbolo se conserva su ficha anterior.
  estado.json             {corrida, byma_ok, detalle, boletines_leidos, fichas_ok, fichas_pedidas, tickers_nuevos}
Si BYMA no responde, se conserva lo anterior y estado.json lo dice (Montos avisa por mail).
"""
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SALIDA = os.path.join(RAIZ, 'data', 'byma')
DIR_BOL = os.path.join(SALIDA, 'boletin')
TICKERS = os.path.join(RAIZ, 'byma', 'tickers.txt')
BASE = 'https://open.bymadata.com.ar'
API = BASE + '/vanoms-be-core/rest/api/bymadata/free/'
URL_FICHA = API + 'bnown/fichatecnica/especies/general'
URL_MAE = 'https://api.marketdata.mae.com.ar/api/mercado/licitacionesporestado/Todos?oTitulo='
ART = timezone(timedelta(hours=-3))
DIAS_HABILES = 25          # ventana de boletines que se revisan hacia atrás
DIAS_SIN_BOLETIN = 3       # índice vacío pasados N días corridos → no hubo boletín (feriado)
MAX_DESCARGAS = 6          # PDF por corrida (≈25–35 MB cada uno; la primera corrida tardó ≈5 min por PDF)
MODO_TEXTO = 'raw'          # pdftotext en orden de lectura (el boletín es a 3 columnas: -layout mezcla columnas)
PAUSA = 1.5                # segundos entre pedidos de índice (BYMA devolvió HTTP 400 en pedidos seguidos)
INTENTOS_NO_DISP = 6       # índice rechazado (HTTP 4xx) en N corridas y con más de DIAS_NO_DISP días → NO DISPONIBLE
DIAS_NO_DISP = 7           # (el 28/11/2026 BYMA respondió 400 para todas las fechas anteriores al 23/11)
HILOS = 8
LISTADOS_SUB = ['public-bonds', 'lebacs']     # listados de BYMA con títulos públicos y letras (nacionales y subsoberanos)
PAGINA = 50
EMISORES_NACIONALES = ('GOBIERNO NACIONAL', 'BANCO CENTRAL DE LA REPUBLICA ARGENTINA')
UA = 'Mozilla/5.0 (MacroMonitor-Montos; copia de datos publicos de BYMA)'


# ----------------------------------------------------------------------------- utilidades puras (con pruebas)

def normalizar(t):
    """Mayúsculas y sin tildes (para buscar el título de la sección)."""
    return ''.join(c for c in unicodedata.normalize('NFD', t) if unicodedata.category(c) != 'Mn').upper()


def paginas_adecuacion(texto):
    """Texto de pdftotext (páginas separadas por \\f) → (texto de las páginas con 'ADECUACION DE MONTOS LISTADOS' y la
    siguiente, cantidad de páginas, cantidad de avisos). Las páginas se marcan con '=== página N ===' (trazabilidad)."""
    paginas = texto.split('\f')
    elegidas = set()
    avisos = 0
    for i, p in enumerate(paginas):
        n = re.sub(r'\s+', ' ', normalizar(p))
        if 'ADECUACION DE MONTOS LISTADOS' in n:
            elegidas.update([i, i + 1])
            avisos += len(re.findall(r'ADECUACION DE MONTOS LISTADOS DE (?:TITULOS|VALORES)', n))
    partes = ['=== página %d ===\n%s' % (i + 1, paginas[i]) for i in sorted(elegidas) if i < len(paginas)]
    return '\n'.join(partes), len(partes), avisos


def dias_habiles(hasta, n):
    """Los últimos n días hábiles (lunes a viernes) hasta 'hasta' inclusive, del más viejo al más nuevo."""
    out, d = [], hasta
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


def tickers_tesoro_mae(texto_json):
    """Tickers entre paréntesis de las licitaciones del Ministerio de Economía (texto JSON de A3)."""
    try:
        datos = json.loads(texto_json)
    except ValueError:
        return set()
    items = datos if isinstance(datos, list) else (datos.get('data') or datos.get('licitaciones') or [])
    out = set()
    for it in items if isinstance(items, list) else []:
        s = json.dumps(it, ensure_ascii=False)
        if 'MINISTERIO DE ECONOM' not in normalizar(s):
            continue
        for m in re.findall(r'\(([A-Z0-9]{4,6})\)', s):
            out.add(m)
    return out


NO_TICKERS = {'BCRA', 'BYMA', 'BCBA', 'CNV', 'MAE', 'CER', 'TAMAR', 'USD', 'ARS', 'CEDEAR', 'CEDEARS'}


def tickers_de_texto(texto):
    """Tickers entre paréntesis de los avisos de adecuación (para sumar a la lista de fichas). Solo códigos con al menos
    un dígito (los títulos públicos y las ONs los tienen; así no entran siglas ni CEDEARs como ROKU)."""
    return set(t for t in re.findall(r'\(([A-Z0-9]{4,6})\)', normalizar(texto)) if re.search(r'\d', t) and t not in NO_TICKERS)


def es_nacional(emisor):
    """Emisor de la ficha BYMA → True si es el Tesoro Nacional o el BCRA (no son subsoberanos)."""
    return normalizar(str(emisor or '')).strip() in EMISORES_NACIONALES


def montos_ficha(data):
    """Ficha completa (data[0] de BYMA) → entrada de fichas.json (mismo formato que ficha())."""
    nom, res = data.get('montoNominal'), data.get('montoResidual')
    ok = isinstance(nom, (int, float)) and isinstance(res, (int, float))
    return {'estado': 'OK' if ok else 'Montos no informados', 'http': 200, 'montoNominal': nom, 'montoResidual': res}


# ----------------------------------------------------------------------------- red

class Sesion:
    def __init__(self):
        self.cookie = ''
        self.ctx = None       # se usa un contexto sin verificar solo si BYMA vuelve a presentar una cadena incompleta

    def _abrir(self, req, timeout):
        try:
            return urllib.request.urlopen(req, timeout=timeout, context=self.ctx)
        except urllib.error.URLError as e:
            if isinstance(getattr(e, 'reason', None), ssl.SSLError) and self.ctx is None:
                self.ctx = ssl._create_unverified_context()      # mismo criterio que Montos (validateHttpsCertificates: false)
                return urllib.request.urlopen(req, timeout=timeout, context=self.ctx)
            raise

    def pedir(self, url, cuerpo=None, timeout=120, crudo=False, intentos=3):
        cab = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*', 'Origin': BASE, 'Referer': BASE + '/'}
        if self.cookie:
            cab['Cookie'] = self.cookie
        datos = None
        if cuerpo is not None:
            datos = json.dumps(cuerpo).encode('utf-8')
            cab['Content-Type'] = 'application/json'
        ultimo = None
        for k in range(intentos):
            try:
                req = urllib.request.Request(url, data=datos, headers=cab, method='POST' if cuerpo is not None else 'GET')
                with self._abrir(req, timeout) as r:
                    b = r.read()
                    return r.status, (b if crudo else b.decode('utf-8', 'replace'))
            except urllib.error.HTTPError as e:
                return e.code, (b'' if crudo else '')
            except Exception as e:   # noqa: BLE001 — se reintenta y se informa
                ultimo = e
                time.sleep(2 * (k + 1))
        raise ultimo

    def iniciar(self):
        req = urllib.request.Request(BASE + '/', headers={'User-Agent': UA})
        with self._abrir(req, 60) as r:
            cookies = r.headers.get_all('Set-Cookie') or []
            self.cookie = '; '.join(c.split(';')[0] for c in cookies)
            return r.status


# ----------------------------------------------------------------------------- tareas

def leer_json(ruta, defecto):
    try:
        with open(ruta, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return defecto


def guardar_json(ruta, obj):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=True)


def boletines(s, ahora):
    indice = leer_json(os.path.join(DIR_BOL, 'index.json'), {})
    # corrección: la primera versión marcó "SIN BOLETIN" respuestas HTTP 400 (eran fallas, se reintentan)
    for k, v in indice.items():
        if v.get('estado') == 'SIN BOLETIN' and 'HTTP 200' not in str(v.get('error', '')):
            v.update({'estado': 'FALLA', 'error': 'reclasificado: ' + str(v.get('error', ''))})
    leidos, descargas = [], 0
    for d in reversed(dias_habiles(ahora.date(), DIAS_HABILES)):      # del más nuevo al más viejo: lo reciente primero
        iso = d.isoformat()
        e = indice.get(iso, {})
        # "SIN BOLETIN" solo vale si BYMA respondió 200 con el índice vacío (antes se marcaba también con HTTP 400);
        # un OK con páginas extraídas en otro modo de texto se vuelve a procesar
        if e.get('estado') == 'SIN BOLETIN' and 'HTTP 200' in str(e.get('error', '')):
            continue
        if e.get('estado') == 'OK' and (e.get('modo') == MODO_TEXTO or not e.get('paginas')):
            continue
        if e.get('estado') == 'NO DISPONIBLE':
            continue
        if descargas >= MAX_DESCARGAS:
            break
        reg = {'actualizado': ahora.isoformat(timespec='seconds')}
        try:
            time.sleep(PAUSA)
            cod, txt = s.pedir(API + 'bnown/newsletters', {'date': d.strftime('%d/%m/%Y'), 'page_number': 1, 'page_size': 50,
                                                          'Content-Type': 'application/json'})
            if cod != 200:
                n = int(e.get('intentos', 0)) + 1
                agotado = 400 <= cod < 500 and n >= INTENTOS_NO_DISP and (ahora.date() - d).days > DIAS_NO_DISP
                reg.update({'estado': 'NO DISPONIBLE' if agotado else 'FALLA', 'intentos': n,
                            'error': 'índice: HTTP %s %s' % (cod, re.sub(r'\s+', ' ', txt or '')[:200])})
                indice[iso] = reg
                log('%s: índice HTTP %s' % (iso, cod))
                continue
            datos = json.loads(txt).get('data') or []
            if not datos:
                reg['estado'] = 'SIN BOLETIN' if (ahora.date() - d).days > DIAS_SIN_BOLETIN else 'PENDIENTE'
                reg['error'] = 'índice vacío (HTTP 200)'
                indice[iso] = reg
                log('%s: índice vacío' % iso)
                continue
            ident = datos[0].get('descargaBoletin')
            descargas += 1
            usado = [k for k, v in indice.items() if k != iso and v.get('id') == ident]
            t0 = time.time()
            cod, pdf = s.pedir(API + 'sba/download/%s' % ident, timeout=300, crudo=True)
            log('%s: PDF id %s, %s bytes en %.0f s' % (iso, ident, len(pdf), time.time() - t0))
            if cod != 200 or not pdf.startswith(b'%PDF'):
                raise RuntimeError('descarga HTTP %s sin PDF' % cod)
            with tempfile.NamedTemporaryFile(suffix='.pdf') as tmp:
                tmp.write(pdf)
                tmp.flush()
                texto = subprocess.run(['pdftotext', '-enc', 'UTF-8', tmp.name, '-'], check=True,
                                       capture_output=True, timeout=300).stdout.decode('utf-8', 'replace')
            parte, npag, navisos = paginas_adecuacion(texto)
            os.makedirs(DIR_BOL, exist_ok=True)
            with open(os.path.join(DIR_BOL, iso + '.txt'), 'w', encoding='utf-8') as f:
                f.write('Boletín Diario BCBA %s — BYMA Open Data, id %s (%s/sba/download/%s). Páginas con "Adecuación de montos '
                        'listados" y la siguiente, texto de pdftotext (orden de lectura).\n\n%s' % (d.strftime('%d/%m/%Y'), ident, API.rstrip('/'),
                                                                                                    ident, parte))
            reg.update({'estado': 'OK', 'id': ident, 'paginas': npag, 'avisos': navisos, 'bytes_pdf': len(pdf), 'modo': MODO_TEXTO})
            if usado:
                reg['aviso'] = 'mismo id de BYMA que ' + ', '.join(usado)
            leidos.append(iso)
        except Exception as e:   # noqa: BLE001
            reg.update({'estado': 'FALLA', 'error': str(e)[:300]})
        indice[iso] = reg
    # se conserva un año de índice
    limite = (ahora.date() - timedelta(days=370)).isoformat()
    indice = {k: v for k, v in indice.items() if k >= limite}
    guardar_json(os.path.join(DIR_BOL, 'index.json'), indice)
    return leidos, indice


def lista_tickers(s, indice):
    base = []
    with open(TICKERS, encoding='utf-8') as f:
        for linea in f:
            t = linea.strip().upper()
            if t and not t.startswith('#'):
                base.append(t)
    nuevos = set()
    for estado in ('F', 'C'):
        try:
            q = json.dumps({'estado': estado, 'fechaDesde': '', 'fechaHasta': ''})
            cod, txt = s.pedir(URL_MAE + urllib.parse.quote(q), timeout=60, intentos=2)
            if cod == 200:
                nuevos |= tickers_tesoro_mae(txt)
        except Exception:      # noqa: BLE001 — A3 es complementario
            pass
    for iso, e in indice.items():
        if e.get('estado') == 'OK':
            try:
                with open(os.path.join(DIR_BOL, iso + '.txt'), encoding='utf-8') as f:
                    nuevos |= tickers_de_texto(f.read())
            except OSError:
                pass
    agregados = sorted(t for t in nuevos if t not in base)
    if agregados:
        with open(TICKERS, 'a', encoding='utf-8') as f:
            f.write('\n'.join(agregados) + '\n')
    return base + agregados, agregados


def log(t):
    print(datetime.now(ART).strftime('%H:%M:%S'), t, flush=True)


def ficha(s, tk):
    try:
        cod, txt = s.pedir(URL_FICHA, {'symbol': tk, 'Content-Type': 'application/json'}, timeout=20, intentos=2)
        if cod != 200:
            return {'estado': 'Error HTTP', 'http': cod}
        d = json.loads(txt).get('data') or []
        if not d:
            return {'estado': 'Sin datos', 'http': cod}
        r = d[0]
        nom, res = r.get('montoNominal'), r.get('montoResidual')
        ok = isinstance(nom, (int, float)) and isinstance(res, (int, float))
        return {'estado': 'OK' if ok else 'Montos no informados', 'http': cod, 'montoNominal': nom, 'montoResidual': res}
    except Exception as e:   # noqa: BLE001
        return {'estado': 'Falla de conexión', 'error': str(e)[:200]}


def ficha_completa(s, tk):
    """(estado, data) con la ficha técnica completa de BYMA."""
    try:
        cod, txt = s.pedir(URL_FICHA, {'symbol': tk, 'Content-Type': 'application/json'}, timeout=20, intentos=2)
        if cod != 200:
            return 'Error HTTP %s' % cod, None
        d = json.loads(txt).get('data') or []
        return ('OK', d[0]) if d else ('Sin datos', None)
    except Exception as e:   # noqa: BLE001
        return 'Falla de conexión: %s' % str(e)[:100], None


def listado(s, ruta):
    """Todas las filas de un listado de BYMA Open Data (paginado). None si falla alguna página."""
    filas, n, paginas = [], 1, 1
    while n <= paginas:
        cod, txt = s.pedir(API + ruta, {'excludeZeroPxAndQty': False, 'T2': False, 'T1': True, 'T0': False,
                                        'page_number': n, 'page_size': PAGINA, 'Content-Type': 'application/json'}, timeout=60)
        if cod != 200:
            return None
        j = json.loads(txt)
        datos = j if isinstance(j, list) else (j.get('data') or [])
        filas.extend(datos)
        if n == 1 and isinstance(j, dict):
            paginas = int((j.get('content') or {}).get('page_count') or 1)
        n += 1
    return filas


def subsoberanos(s, ahora):
    """Fichas completas de las especies subsoberanas listadas (provincias, CABA, municipios). Devuelve (resumen, fichas)."""
    ruta = os.path.join(SALIDA, 'subsoberanos.json')
    previo = leer_json(ruta, {})
    nacionales = set(previo.get('nacionales') or [])
    simbolos, cuentas = {}, {}
    for r in LISTADOS_SUB:
        try:
            filas = listado(s, r)
        except Exception as e:   # noqa: BLE001
            filas = None
            log('listado %s: %s' % (r, str(e)[:200]))
        if filas is None:
            log('listado %s: falló; se conserva la copia anterior' % r)
            return {'estado': 'FALLA', 'detalle': 'listado ' + r}, previo.get('fichas') or {}
        cuentas[r] = len(filas)
        for it in filas:
            sim = str(it.get('symbol') or '').strip().upper()
            if sim:
                simbolos.setdefault(sim, r)
    pedir = sorted(x for x in simbolos if x not in nacionales)
    with ThreadPoolExecutor(HILOS) as ex:
        res = dict(zip(pedir, ex.map(lambda t: ficha_completa(s, t), pedir)))
    # reintentos de las fallas (la primera corrida tuvo 132 errores con 8 hilos): más lento, hasta 2 pasadas
    for hilos in (2, 1):
        otra = [x for x in pedir if res[x][0] not in ('OK', 'Sin datos')]
        if not otra:
            break
        time.sleep(10)
        log('subsoberanos: reintento de %d fichas con %d hilo(s)' % (len(otra), hilos))
        with ThreadPoolExecutor(hilos) as ex:
            res.update(dict(zip(otra, ex.map(lambda t: (time.sleep(0.3), ficha_completa(s, t))[1], otra))))
    motivos = {}
    for x in pedir:
        if res[x][0] not in ('OK', 'Sin datos'):
            motivos[res[x][0]] = motivos.get(res[x][0], 0) + 1
    fichas, nuevas, fallas = {}, 0, []
    ant = previo.get('fichas') or {}
    momento = ahora.isoformat(timespec='seconds')
    for sim in pedir:
        est, data = res[sim]
        if est == 'OK' and data is not None:
            if es_nacional(data.get('emisor')):
                nacionales.add(sim)
                continue
            fichas[sim] = {'listado': simbolos[sim], 'consultado': momento, 'data': data}
            nuevas += 1
        elif sim in ant:
            fichas[sim] = ant[sim]          # se conserva la ficha anterior (con su fecha de consulta)
            fallas.append(sim)
        elif est != 'Sin datos':
            fallas.append(sim)
    guardar_json(ruta, {'corrida': momento, 'fuente': URL_FICHA, 'listados': cuentas, 'fichas': fichas,
                        'nacionales': sorted(nacionales)})
    return {'estado': 'OK', 'listados': cuentas, 'subsoberanas': len(fichas), 'consultadas_hoy': nuevas,
            'fallas': len(fallas), 'motivos_falla': motivos, 'sin_ficha': sorted(fallas)[:60]}, fichas


def main():
    ahora = datetime.now(ART)
    os.makedirs(SALIDA, exist_ok=True)
    estado = {'corrida': ahora.isoformat(timespec='seconds')}
    s = Sesion()
    try:
        estado['inicio_http'] = s.iniciar()
        estado['byma_ok'] = True
    except Exception as e:   # noqa: BLE001
        estado.update({'byma_ok': False, 'detalle': 'BYMA no responde desde GitHub: %s' % str(e)[:300]})
        previo = leer_json(os.path.join(SALIDA, 'estado.json'), {})
        estado['ultima_ok'] = previo.get('corrida') if previo.get('byma_ok') else previo.get('ultima_ok')
        guardar_json(os.path.join(SALIDA, 'estado.json'), estado)
        print(estado['detalle'])
        return 0
    log('inicio')
    leidos, indice = boletines(s, ahora)
    log('boletines: %d leídos' % len(leidos))
    tickers, agregados = lista_tickers(s, indice)
    with ThreadPoolExecutor(HILOS) as ex:
        res = dict(zip(tickers, ex.map(lambda t: ficha(s, t), tickers)))
    log('fichas: %d pedidas' % len(tickers))
    try:
        estado['subsoberanos'], sub = subsoberanos(s, ahora)
    except Exception as e:   # noqa: BLE001 — complementario: no frena la copia principal
        estado['subsoberanos'], sub = {'estado': 'FALLA', 'detalle': str(e)[:300]}, {}
    log('subsoberanos: %s' % json.dumps(estado['subsoberanos'], ensure_ascii=False))
    for sim, v in sub.items():           # el control diario de Montos lee fichas.json
        if sim not in res or res[sim].get('estado') != 'OK':
            res[sim] = montos_ficha(v.get('data') or {})
    ok = sum(1 for v in res.values() if v['estado'] == 'OK')
    if ok:          # si todas fallaron, se conserva la copia anterior
        guardar_json(os.path.join(SALIDA, 'fichas.json'), {'corrida': estado['corrida'], 'fuente': URL_FICHA, 'fichas': res})
    estado.update({'boletines_leidos': leidos, 'fichas_pedidas': len(tickers), 'fichas_ok': ok, 'tickers_nuevos': agregados,
                   'boletines_con_falla': sorted(k for k, v in indice.items() if v.get('estado') == 'FALLA')})
    if not ok:
        estado.update({'byma_ok': False, 'detalle': 'la portada responde pero ninguna ficha vino con montos'})
    else:
        estado['ultima_ok'] = estado['corrida']
    guardar_json(os.path.join(SALIDA, 'estado.json'), estado)
    print(json.dumps(estado, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
