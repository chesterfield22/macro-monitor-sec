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
  boletin/AAAA-MM-DD.txt  texto (pdftotext -layout) de las páginas del boletín con "ADECUACIÓN DE MONTOS LISTADOS" y la
                          página siguiente (un aviso puede seguir en otra página). Vacío si ese día no hubo adecuaciones.
  boletin/index.json      {fecha: {estado, id, paginas, avisos, bytes_pdf, actualizado, error}}
                          estado: OK | SIN BOLETIN (índice vacío pasados DIAS_SIN_BOLETIN días) | PENDIENTE | FALLA
  fichas.json             {corrida, fichas: {TICKER: {estado, montoNominal, montoResidual, http}}}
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
DIAS_HABILES = 20          # ventana de boletines que se revisan hacia atrás
DIAS_SIN_BOLETIN = 3       # índice vacío pasados N días corridos → no hubo boletín (feriado)
MAX_DESCARGAS = 8          # PDF por corrida (≈25–35 MB cada uno)
HILOS = 8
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
            avisos += len(re.findall(r'AVISO\s+(?:DE\s+)?ADECUACION\s+DE\s+MONTOS\s+LISTADOS', n))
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


def tickers_de_texto(texto):
    """Tickers entre paréntesis de los avisos de adecuación (para sumar a la lista de fichas)."""
    return set(re.findall(r'\(([A-Z0-9]{4,6})\)', normalizar(texto)))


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
    leidos, descargas = [], 0
    for d in reversed(dias_habiles(ahora.date(), DIAS_HABILES)):      # del más nuevo al más viejo: lo reciente primero
        iso = d.isoformat()
        e = indice.get(iso, {})
        if e.get('estado') in ('OK', 'SIN BOLETIN'):
            continue
        if descargas >= MAX_DESCARGAS:
            break
        reg = {'actualizado': ahora.isoformat(timespec='seconds')}
        try:
            cod, txt = s.pedir(API + 'bnown/newsletters', {'date': d.strftime('%d/%m/%Y'), 'page_number': 1, 'page_size': 50,
                                                          'Content-Type': 'application/json'})
            datos = (json.loads(txt).get('data') or []) if cod == 200 else []
            if not datos:
                reg['estado'] = 'SIN BOLETIN' if (ahora.date() - d).days > DIAS_SIN_BOLETIN else 'PENDIENTE'
                reg['error'] = 'índice vacío (HTTP %s)' % cod
                indice[iso] = reg
                continue
            ident = datos[0].get('descargaBoletin')
            descargas += 1
            cod, pdf = s.pedir(API + 'sba/download/%s' % ident, timeout=300, crudo=True)
            if cod != 200 or not pdf.startswith(b'%PDF'):
                raise RuntimeError('descarga HTTP %s sin PDF' % cod)
            with tempfile.NamedTemporaryFile(suffix='.pdf') as tmp:
                tmp.write(pdf)
                tmp.flush()
                texto = subprocess.run(['pdftotext', '-layout', '-enc', 'UTF-8', tmp.name, '-'], check=True,
                                       capture_output=True, timeout=300).stdout.decode('utf-8', 'replace')
            parte, npag, navisos = paginas_adecuacion(texto)
            os.makedirs(DIR_BOL, exist_ok=True)
            with open(os.path.join(DIR_BOL, iso + '.txt'), 'w', encoding='utf-8') as f:
                f.write('Boletín Diario BCBA %s — BYMA Open Data, id %s (%s/sba/download/%s). Páginas con "Adecuación de montos '
                        'listados" y la siguiente, texto de pdftotext -layout.\n\n%s' % (d.strftime('%d/%m/%Y'), ident, API.rstrip('/'),
                                                                                       ident, parte))
            reg.update({'estado': 'OK', 'id': ident, 'paginas': npag, 'avisos': navisos, 'bytes_pdf': len(pdf)})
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


def ficha(s, tk):
    try:
        cod, txt = s.pedir(URL_FICHA, {'symbol': tk, 'Content-Type': 'application/json'}, timeout=60, intentos=2)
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
    leidos, indice = boletines(s, ahora)
    tickers, agregados = lista_tickers(s, indice)
    with ThreadPoolExecutor(HILOS) as ex:
        res = dict(zip(tickers, ex.map(lambda t: ficha(s, t), tickers)))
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
