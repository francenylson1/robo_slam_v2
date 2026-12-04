"""
web/server.py
Servidor Flask — Dashboard responsivo + stream MJPEG + telemetria via SSE.
Sem dependência de PyQt5. Python puro + Flask, servido por waitress em produção.

Telemetria: Server-Sent Events (/events) em vez de WebSocket — funciona sob
qualquer servidor WSGI (incluindo waitress), com reconexão automática nativa
do EventSource no navegador.
"""

import os
import time
import json
import logging
import threading

from flask import Flask, Response, render_template, jsonify, request, session, send_file

from config.settings import (AUDIO_DIR, MJPEG_FPS, MOCK_MODE, TELEMETRY_INTERVAL_S,
                             VOZ_COOLDOWN_PADRAO, VOZ_COOLDOWN_S, VOZ_FRASES,
                             AURORA_FITA)
from web.auth import init_auth, login_required, registrar_rotas

log = logging.getLogger(__name__)

try:
    import cv2
    CV2_OK = True
except ImportError:
    cv2 = None
    CV2_OK = False
    log.warning("[Camera] OpenCV (cv2) não disponível — stream de vídeo desativado.")

_frame_lock  = threading.Lock()
_last_frame  = None


def create_app(motors, state: dict, pose_source=None, parado_fn=None,
               nav=None, missao=None, ambientes=None, reiniciar_fn=None,
               mapeamento=None, nova_fita=None, sombra=None) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    # Relê o template se o arquivo mudar: atualizar uma página (ex.: o editor
    # do /mapa) não exige reiniciar o serviço — e reiniciar custa a
    # localização do Aurora (a fita de novo).
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True

    # ─────────────────────────────────────────
    # CAPTURA DE CÂMERA (thread)
    # ─────────────────────────────────────────
    def _camera_loop():
        global _last_frame
        if MOCK_MODE or not CV2_OK:
            log.info("[Camera] Modo MOCK ou sem OpenCV — sem câmera real.")
            return
        cap = cv2.VideoCapture(0)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH,  640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        interval = 1.0 / MJPEG_FPS
        while True:
            ok, frame = cap.read()
            if ok:
                _, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
                with _frame_lock:
                    _last_frame = buf.tobytes()
            time.sleep(interval)

    cam_thread = threading.Thread(target=_camera_loop, daemon=True, name="Camera")
    cam_thread.start()

    # ─────────────────────────────────────────
    # TELEMETRIA (payload comum a /events e /api/status)
    # ─────────────────────────────────────────
    def _telemetry() -> dict:
        with _frame_lock:
            tem_camera = _last_frame is not None
        return {
            # Carimbo do SERVIDOR. O painel usa a distância entre dois carimbos
            # para saber que a telemetria congelou — sem isso, uma conexão morta
            # deixaria "✅ Livre" na tela indefinidamente, que é o pior estado
            # possível para um painel de segurança.
            "ts":       time.time(),
            "robot_id": state.get("robot_id", 1),
            "mode":     state.get("mode", "?"),
            "battery":  state.get("battery", {}),
            "blocked":  state.get("blocked", False),
            "lidar":    state.get("lidar", {}),
            "watchdog": state.get("watchdog", {}),
            "fleet_estop": state.get("fleet_estop", False),
            "camera":   tem_camera,
            "heading":  state.get("heading", {}),
            "pose":     state.get("pose", {"fonte": None, "valida": False,
                                           "motivo": "sem fonte de pose"}),
            "missao":   state.get("missao", {"disponivel": False, "ativa": False}),
            "joystick": state.get("joystick", {"conectado": False,
                                               "motivo": "sem leitor"}),
            "ambiente": state.get("ambiente"),
            # localizador C1 ao vivo, AO LADO (17/11/2026): só o fantasma
            "sombra":   state.get("sombra"),
        }

    # ─────────────────────────────────────────
    # ROTAS
    # ─────────────────────────────────────────
    # AUTENTICACAO (Fase 2). A parada de emergencia fica DE FORA de proposito —
    # ver a justificativa no cabecalho de web/auth.py.
    app.config["FROTA_AUTH"] = init_auth(app)
    registrar_rotas(app, lambda: state.get("robot_id", 1))

    @app.route("/")
    @login_required
    def index():
        return render_template("dashboard.html",
                                robot_id=state.get("robot_id", 1))

    @app.route("/video")
    @login_required
    def video():
        def generate():
            while True:
                with _frame_lock:
                    frame = _last_frame
                if frame:
                    yield (b"--frame\r\n"
                           b"Content-Type: image/jpeg\r\n\r\n"
                           + frame + b"\r\n")
                else:
                    time.sleep(0.05)
        return Response(generate(),
                        mimetype="multipart/x-mixed-replace; boundary=frame")

    @app.route("/api/status")
    @login_required
    def api_status():
        return jsonify(_telemetry())

    @app.route("/events")
    @login_required
    def events():
        """Telemetria em tempo real via Server-Sent Events (EventSource)."""
        # ?rapido=1 (o /mapa): 0,5 s, para o robô andar liso na planta
        # durante a missão. O painel continua no ritmo normal.
        intervalo = 0.5 if request.args.get("rapido") else TELEMETRY_INTERVAL_S

        def stream():
            while True:
                yield f"data: {json.dumps(_telemetry())}\n\n"
                time.sleep(intervalo)
        return Response(stream(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    @app.route("/api/mode", methods=["POST"])
    @login_required
    def api_set_mode():
        data = request.get_json(silent=True) or {}
        mode = data.get("mode", "JOYSTICK").upper()
        # Decisão de 29/09/2026 (P1): o modo Autônomo só existe DURANTE uma
        # missão — quem liga é a missão, quem desliga é ela ou o operador.
        # Pedir "Autônomo" aqui não faz nada além de explicar. Voltar para
        # Joystick sempre pode, e cancela a missão.
        if mode == "AUTONOMO":
            return jsonify({"ok": False, "mode": state.get("mode"),
                            "error": "o modo Autônomo só existe durante uma missão — "
                                     "use o Mapa (Ver rota → Ir até)"}), 409
        if mode == "JOYSTICK":
            if missao is not None and missao.ativa:
                missao.cancelar("modo trocado para Joystick", operador=True)
            state["mode"] = mode
            motors.stop()
            return jsonify({"ok": True, "mode": mode})
        return jsonify({"ok": False, "error": "Modo inválido"}), 400

    # PARTIDA DO AURORA (Fase 4, decisão 4 de 29/09/2026): "Localizar na fita".
    # COM login, e só aqui (não na tela do robô). Não move o robô: só fala com
    # o Aurora, e a própria sequência aborta se o robô andar.
    @app.route("/api/aurora/partida", methods=["POST"])
    @login_required
    def api_aurora_partida():
        # 18/11/2026: no robô com a pose pelos C1, o mesmo botão semeia na fita.
        if pose_source is None or getattr(pose_source, "fonte", None) not in ("aurora", "c1"):
            return jsonify({"ok": False,
                            "error": "este robô não tem Aurora"}), 400
        ok, msg = pose_source.pedir_partida(parado_fn or (lambda: False))
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    # LOCALIZADOR C1 AO VIVO (17/11/2026, robô sem Aurora): "Localizar na fita
    # (C1)". COM login. Não move o robô: põe a semente na fita do ambiente.
    @app.route("/api/c1/localizar", methods=["POST"])
    @login_required
    def api_c1_localizar():
        if sombra is None:
            return jsonify({"ok": False,
                            "error": "este robô não tem o localizador C1 ligado"}), 400
        if parado_fn is not None and not parado_fn():
            return jsonify({"ok": False, "error": "pare o robô sobre a fita antes"}), 409
        ok, msg = sombra.semear_fita()
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    # ─────────────────────────────────────────
    # MAPA: ÁREAS PROIBIDAS E POIs (Fase 4, 29/09/2026)
    # O operador desenha no /mapa. Tudo COM login. Nada disto move o robô.
    # ─────────────────────────────────────────
    def _quem():
        return session.get("usuario") or "operador"

    @app.route("/mapa")
    @login_required
    def mapa():
        return render_template("mapa.html", robot_id=state.get("robot_id", 1))

    @app.route("/api/nav")
    @login_required
    def api_nav():
        if nav is None:
            return jsonify({"ok": False, "error": "sem mapa de navegação"}), 404
        return jsonify({"ok": True, "doc": nav.carregar(), "planta": nav.planta(),
                        "fino": nav.fino(),
                        "margem_m": nav.margem_m, "editando": nav.editando(),
                        # passagens com pouca sobra além da margem (10/11)
                        "vaos_justos": nav.vaos_justos(),
                        # Para a planta aparecer com a parede da FRENTE (para
                        # onde o robô olha na fita) no topo da tela.
                        "rumo_frente": AURORA_FITA[2],
                        "base": (missao.base_poi if missao is not None else None),
                        # Fita nova medida, esperando o operador conferir (29/10).
                        "fita_nova": (nova_fita.centro_pendente()
                                      if nova_fita is not None else None)})

    @app.route("/nav/planta.png")
    @login_required
    def nav_planta():
        p = nav.planta_png() if nav is not None else None
        if p is None:
            return jsonify({"ok": False, "error": "planta ainda não gerada"}), 404
        return send_file(p, mimetype="image/png", max_age=0)

    @app.route("/nav/fino.png")
    @login_required
    def nav_fino():
        p = nav.fino_png() if nav is not None else None
        if p is None:
            return jsonify({"ok": False, "error": "planta fina ainda não gerada"}), 404
        return send_file(p, mimetype="image/png", max_age=0)

    @app.route("/api/nav/rota")
    @login_required
    def api_nav_rota():
        """Só MOSTRA a rota da pose atual até um POI. Não move nada."""
        if nav is None:
            return jsonify({"ok": False, "motivo": "sem mapa de navegação"}), 404
        nome = request.args.get("poi", "")
        if missao is not None and getattr(missao, "indisponivel", None):
            # ambiente rascunho/inválido (02/10/2026): o motivo é o ambiente
            return jsonify({"ok": False, "motivo": missao.indisponivel}), 409
        if missao is not None:
            pts, poi, motivo = missao.planejar(nome)
        else:
            poi = nav.poi(nome)
            pts, motivo = None, "POI não encontrado no desenho salvo"
            p = pose_source.pose_valida() if pose_source is not None else None
            if poi is not None and p is None:
                motivo = ("a pose do robô não vale: " +
                          (pose_source.motivo() if pose_source is not None else "sem fonte de pose"))
            elif poi is not None and nav.planejador() is None:
                motivo = "planta ainda não gerada"
            elif poi is not None:
                pts, motivo = nav.planejador().planejar((p.x_m, p.y_m), (poi["x"], poi["y"]))
        if poi is None:
            return jsonify({"ok": False, "motivo": "POI não encontrado no desenho salvo"}), 404
        if pts is None:
            return jsonify({"ok": False, "motivo": motivo}), 409
        from slam.planejador import comprimento
        return jsonify({"ok": True, "pontos": [[round(x, 3), round(y, 3)] for x, y in pts],
                        "comprimento_m": round(comprimento(pts), 2)})

    @app.route("/api/nav/editar", methods=["POST"])
    @login_required
    def api_nav_editar():
        if nav is None:
            return jsonify({"ok": False, "error": "sem mapa de navegação"}), 404
        acao = (request.get_json(silent=True) or {}).get("acao", "")
        if acao == "inicio" and missao is not None and missao.ativa:
            return jsonify({"ok": False, "msg": "robô em missão — o editor abre quando ela terminar"}), 409
        ok, msg = nav.editar(acao, _quem())
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    @app.route("/api/nav", methods=["POST"])
    @login_required
    def api_nav_salvar():
        if nav is None:
            return jsonify({"ok": False, "error": "sem mapa de navegação"}), 404
        corpo = request.get_json(silent=True) or {}
        doc = corpo.get("doc")
        base = corpo.get("versao_base")
        if not isinstance(doc, dict) or not isinstance(base, int):
            return jsonify({"ok": False, "erros": ["pedido inválido"]}), 400
        ok, res = nav.salvar(doc, _quem(), base)
        if not ok:
            return jsonify({"ok": False, "erros": res}), 422
        try:
            res["avisos"] = list(res.get("avisos", [])) + [nav.texto_vao(v) for v in nav.vaos_justos()]
        except Exception:
            log.exception("[Nav] vãos justos")
        return jsonify({"ok": True, "doc": res})

    # ─────────────────────────────────────────
    # AMBIENTES (pacote de ambiente, Etapa A — 02/10/2026). Tudo COM login.
    # Nada disto move o robô: a troca grava o ativo.json e REINICIA o serviço
    # (decisão 7) — o robô parado, sem missão, sobe do zero no ambiente novo.
    # ─────────────────────────────────────────
    @app.route("/ambientes")
    @login_required
    def ambientes_pagina():
        return render_template("ambientes.html", robot_id=state.get("robot_id", 1))

    _CAMPOS_PUBLICOS = ("id", "nome", "estado", "motivos", "arquivado", "criado",
                        "quem", "sha_curto", "ativo", "c1")

    @app.route("/api/ambientes")
    @login_required
    def api_ambientes():
        if ambientes is None:
            return jsonify({"ok": False, "error": "este robô não gerencia ambientes"}), 404
        pacotes = [{k: p.get(k) for k in _CAMPOS_PUBLICOS} for p in ambientes.listar()]
        return jsonify({"ok": True, "pacotes": pacotes, "ativo": ambientes.id_ativo(),
                        "em_uso": state.get("ambiente")})

    @app.route("/api/ambientes/usar", methods=["POST"])
    @login_required
    def api_ambientes_usar():
        if ambientes is None:
            return jsonify({"ok": False, "msg": "este robô não gerencia ambientes"}), 404
        pid = (request.get_json(silent=True) or {}).get("id")
        ok, msg = ambientes.pedir_troca(
            pid, _quem(),
            missao_ativa=bool(missao is not None and missao.ativa),
            editando=bool(nav is not None and nav.editando()),
            andando=not (parado_fn() if parado_fn else False),
            mapeando=bool(state.get("mapeando")))
        if not ok:
            return jsonify({"ok": False, "msg": msg}), 409
        if reiniciar_fn is not None:
            reiniciar_fn()
        return jsonify({"ok": True, "msg": msg + " — o robô reinicia em instantes; "
                        "depois, 'Localizar na fita'"})

    @app.route("/api/ambientes/arquivar", methods=["POST"])
    @login_required
    def api_ambientes_arquivar():
        if ambientes is None:
            return jsonify({"ok": False, "msg": "este robô não gerencia ambientes"}), 404
        corpo = request.get_json(silent=True) or {}
        ok, msg = ambientes.arquivar(corpo.get("id"), _quem(),
                                     arquivar=corpo.get("arquivar", True) is not False)
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    # ─────────────────────────────────────────
    # MAPEAR PELO PAINEL (Etapa B.3, 02/10/2026). Tudo COM login. Nada disto
    # move o robô: quem anda é o operador, no joystick. PARAR (/api/stop) não
    # cancela o mapeamento — só para os motores, como sempre.
    # ─────────────────────────────────────────
    _PASSOS_MAPEAMENTO = ("iniciar", "concluir_mapa", "medir_fita", "iniciar_coleta",
                          "terminar_coleta", "concluir", "cancelar")

    @app.route("/api/mapeamento")
    @login_required
    def api_mapeamento():
        if mapeamento is None:
            return jsonify({"ok": False, "error": "este robô não mapeia"}), 404
        return jsonify({"ok": True, "estado": mapeamento.estado(),
                        "min_coletas": getattr(mapeamento, "min_coletas", 2)})

    @app.route("/api/mapeamento/<acao>", methods=["POST"])
    @login_required
    def api_mapeamento_passo(acao):
        if mapeamento is None:
            return jsonify({"ok": False, "msg": "este robô não mapeia"}), 404
        if acao not in _PASSOS_MAPEAMENTO:
            return jsonify({"ok": False, "msg": "passo desconhecido"}), 404
        if acao == "iniciar":
            nome = str((request.get_json(silent=True) or {}).get("nome", ""))[:60]
            ok, msg = mapeamento.iniciar(nome, _quem())
        else:
            ok, msg = getattr(mapeamento, acao)(_quem())
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    # ─────────────────────────────────────────
    # FITA NOVA num ambiente pronto (29/10/2026). COM login. Não move o robô:
    # mede, o operador confere no /mapa e confirma — aí grava e REINICIA.
    # ─────────────────────────────────────────
    @app.route("/api/fita_nova")
    @login_required
    def api_fita_nova():
        if nova_fita is None or nova_fita.aurora is None:
            return jsonify({"ok": False, "error": "este robô não mede a fita"}), 404
        return jsonify({"ok": True, "estado": nova_fita.estado()})

    @app.route("/api/fita_nova/<acao>", methods=["POST"])
    @login_required
    def api_fita_nova_passo(acao):
        if nova_fita is None or nova_fita.aurora is None:
            return jsonify({"ok": False, "msg": "este robô não mede a fita"}), 404
        if acao not in ("medir", "confirmar", "descartar"):
            return jsonify({"ok": False, "msg": "passo desconhecido"}), 404
        ok, msg = getattr(nova_fita, acao)(_quem())
        if ok and acao == "confirmar" and reiniciar_fn is not None:
            reiniciar_fn()
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    # SEM login_required — decisao deliberada: parar o robo nunca pode
    # depender de credencial. Ver web/auth.py.
    @app.route("/api/stop", methods=["POST"])
    def api_stop():
        if missao is not None:
            missao.cancelar("PARAR", operador=True)     # parar sempre vence
        motors.stop()
        return jsonify({"ok": True})

    # A MISSÃO (Fase 4): o dashboard só PEDE um POI. Quem move é a missão,
    # no loop de 50 Hz. A rota mandada é a que o operador VIU; a missão
    # replaneja e recusa se não bater.
    @app.route("/api/missao/ir", methods=["POST"])
    @login_required
    def api_missao_ir():
        if missao is None:
            return jsonify({"ok": False, "msg": "missão indisponível"}), 400
        corpo = request.get_json(silent=True) or {}
        ok, msg = missao.iniciar(str(corpo.get("poi", "")), _quem(), corpo.get("rota"))
        return jsonify({"ok": ok, "msg": msg}), (200 if ok else 409)

    # ─────────────────────────────────────────
    # ROSTO ANIMADO (Fase 2) — tela de 7" a bordo do robô
    #
    # PÚBLICO, de propósito. A tela do próprio robô precisa acender no boot,
    # em quiosque, sem ninguém digitar senha — um rosto que pede credencial
    # não serve ao propósito. Em troca, recebe um payload REDUZIDO: só o que
    # a expressão usa. Sem câmera, sem controles, sem estado interno. Nada
    # aqui é mais revelador do que olhar para o robô.
    # ─────────────────────────────────────────
    def _rosto_dados() -> dict:
        l = state.get("lidar", {}) or {}
        b = state.get("battery", {}) or {}
        return {
            "ts":          time.time(),
            "blocked":     state.get("blocked", False),
            "nearest_deg": l.get("nearest_deg"),
            "nearest_m":   l.get("nearest_m"),
            "lidar_ok":    l.get("healthy", False),
            "bateria":     b.get("percent", 0.0),
            "bateria_nivel": b.get("nivel"),   # 04/12: a expressão segue o alarme
            "modo":        state.get("mode", "?"),
            "fleet_estop": state.get("fleet_estop", False),
            "fala":        (state.get("missao") or {}).get("fala"),
            # pausa no obstáculo (13/11): quem fala é a missão, por evento
            "esperando":   bool((state.get("missao") or {}).get("espera")),
        }

    def _voz_config() -> dict:
        """O que o rosto precisa para falar: os arquivos que REALMENTE existem
        em disco — não a lista teórica do settings — e o silêncio de cada
        estado. Se uma geração ficou pela metade, o rosto usa o que há em vez
        de pedir um .wav que daria 404 e falharia calado."""
        cfg = {}
        for chave in VOZ_FRASES:
            try:
                arquivos = sorted(n for n in os.listdir(AUDIO_DIR)
                                  if n.startswith(f"{chave}_") and n.endswith(".wav"))
            except OSError:
                arquivos = []          # sem pasta de áudio: rosto mudo, não quebrado
            espera = VOZ_COOLDOWN_S.get(chave, VOZ_COOLDOWN_PADRAO)
            cfg[chave] = {"arquivos": arquivos, "cooldown": int(espera * 1000)}
        return cfg

    @app.route("/rosto")
    def rosto():
        # As falas e o silêncio entre repetições vêm do settings.py — a mesma
        # fonte que gerou os .wav (scripts/gerar_vozes.py). Assim não existe
        # lista de frases duplicada entre quem gera e quem toca.
        return render_template("rosto.html",
                               robot_id=state.get("robot_id", 1),
                               voz=_voz_config())

    @app.route("/rosto/eventos")
    def rosto_eventos():
        def stream():
            while True:
                yield f"data: {json.dumps(_rosto_dados())}\n\n"
                time.sleep(0.2)          # 5Hz: expressão fluida sem pesar
        return Response(stream(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    return app
