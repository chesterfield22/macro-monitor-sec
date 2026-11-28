"""Pruebas de las funciones puras de byma/bajar.py (no usan la red). Correr: python byma/test_bajar.py"""
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bajar  # noqa: E402

FALLAS = []


def ok(nombre, obtenido, esperado):
    if obtenido != esperado:
        FALLAS.append('%s: %r (esperado %r)' % (nombre, obtenido, esperado))


AVISO = ('AVISO\nADECUACIÓN DE MONTOS LISTADOS DE\nTÍTULOS PÚBLICOS\nEmisor: Gobierno Nacional\n'
         'LETRA DEL TESORO NACIONAL CAPITALIZABLE EN PESOS CON      $   11.475.812.734.372.-.\nVENCIMIENTO 30 DE NOVIEMBRE DE 2026. (S30N6)\n')
texto = 'portada\fotra cosa\f' + AVISO + '\fcontinúa el aviso Buenos Aires, 26 de noviembre de 2026\fresto'
parte, npag, navisos = bajar.paginas_adecuacion(texto)
ok('páginas elegidas', npag, 2)
ok('avisos contados', navisos, 1)
ok('incluye la página siguiente', 'continúa el aviso' in parte, True)
ok('no incluye la portada', 'portada' in parte, False)
ok('marca de página', '=== página 3 ===' in parte, True)
ok('sin adecuaciones', bajar.paginas_adecuacion('a\fb')[1], 0)

d = bajar.dias_habiles(date(2026, 11, 30), 3)          # lunes 30/11
ok('días hábiles', [x.isoformat() for x in d], ['2026-11-26', '2026-11-27', '2026-11-30'])

mae = json.dumps([{'emisor': 'MINISTERIO DE ECONOMÍA', 'titulo': 'LETRA ... (S16F7) - NUEVA'},
                  {'emisor': 'PROVINCIA DE CHUBUT', 'titulo': 'LETRAS (BUF27)'},
                  {'emisor': 'MINISTERIO DE ECONOMÍA', 'titulo': 'CONVERSIÓN (D30N6) X (D29E7)'}])
ok('tickers del Tesoro en A3', sorted(bajar.tickers_tesoro_mae(mae)), ['D29E7', 'D30N6', 'S16F7'])
ok('A3 con formato inesperado', bajar.tickers_tesoro_mae('no es json'), set())
ok('tickers del aviso', bajar.tickers_de_texto(AVISO), {'S30N6'})
ok('sin siglas ni CEDEARs', bajar.tickers_de_texto('ROKU INC. (ROKU) ... (BCRA) ... (TZX28)'), {'TZX28'})

if FALLAS:
    print('FALLAN %d:\n%s' % (len(FALLAS), '\n'.join(FALLAS)))
    sys.exit(1)
print('OK (12 casos)')
