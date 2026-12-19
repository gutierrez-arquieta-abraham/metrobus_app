import app as backend


def test_solo_archivos_publicos():
    c = backend.app.test_client()
    for ruta in ('/app.py', '/.git/config', '/.git/HEAD', '/CLAUDE.md', '/deploy_backend.sh',
                 '/data/jornadas_rt.json', '/data/patios.json', '/docs/SESION_2026-11_estrategia_negocio.md',
                 '/requirements.txt', '/icons/../app.py', '/templates/terms.html'):
        assert c.get(ruta).status_code == 404, ruta
    for ruta in ('/icons/app/ic_launcher.webp', '/data/routes.json', '/data/stops.json',
                 '/robots.txt', '/sitemap.xml', '/'):
        assert c.get(ruta).status_code == 200, ruta


def test_cabeceras_seguridad():
    r = backend.app.test_client().get('/robots.txt')
    assert r.headers['X-Content-Type-Options'] == 'nosniff'
    assert 'max-age' in r.headers['Strict-Transport-Security']


def test_didit_apagado_por_omision():
    """Sin DIDIT_ENABLED=1 no existe ninguna ruta de Didit: /status revelaba el nombre verificado de
    cualquier uid sin autenticación."""
    c = backend.app.test_client()
    assert c.get('/api/didit/status?uid=cualquiera').status_code == 404
    assert c.get('/api/didit/session?uid=cualquiera').status_code == 404
    # Los POST caen en la ruta comodín (solo GET): 405, sin ningún handler de Didit.
    assert c.post('/api/didit/session', json={'uid': 'cualquiera'}).status_code in (404, 405)
    assert c.post('/api/didit/webhook', data=b'{}').status_code in (404, 405)
    assert not [r.rule for r in backend.app.url_map.iter_rules() if r.rule.startswith('/api/didit')]
