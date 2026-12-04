"""
slam/missao.py
A MISSÃO: "vá até o POI X" — o primeiro caminho em que um pedido de rede
acaba movendo o robô. Decidida com o professor em 29/09/2026, questão por
questão (fim de docs/FASE4_ARQUITETURA_FROTA.md).

QUEM MOVE O ROBÔ: só esta classe, e só por motors.set_speed(), dentro do
loop de 50 Hz (tick). O dashboard NUNCA manda velocidade: ele pede um POI
(iniciar), e a missão decide o resto. O validate_phase1.py acusa qualquer
outro chamador de set_speed.

COMO ANDA (decisão 2), para cada trecho reto da rota:
  GIRAR    — parado. O Aurora diz QUANTO girar; o BNO (100 Hz) fecha o giro.
             Só passam DIFERENÇAS de ângulo, com o sinal invertido: no Aurora
             a esquerda aumenta, no BNO a direita aumenta.
  RETO     — 12%, com a malha de rumo (HeadingAssist). A cada 0,5 s o Aurora
             corrige a MIRA deslocando a referência, sem zerar o integral.
             8% nos últimos 40 cm.
  ASSENTAR — parado 0,5 s entre fases, antes de conferir.
  Chega a < 15 cm (10 cm na base), ou para onde está se PASSAR do ponto.

O OBSTÁCULO PAUSA (13/11/2026, contrato da V1 item 3): algo dentro da
  distância do bumper da fase → o robô PARA, pede licença e espera; caminho
  livre por MISSAO_ESPERA_LIVRE_S → replaneja de onde está e segue. Sem limite
  de tempo; depois de MISSAO_ESPERA_AVISO_S avisa o operador (_pausa_do_obstaculo).

O QUE PARA (decisões 3 e 4) — cancela e NÃO retoma:
  PARAR / E-Stop da Torre / joystick / troca de modo (vêm de fora, cancelar)
  C1 sem dado · pose inválida (0,3 s) · BNO sem sinal · BNO × Aurora > 10°
  bateria sem permissão · centro do robô dentro da margem · sem avanço
  (5 cm ou 5° a cada 3 s) · encoder × Aurora (rodas no ar, patinando,
  empurrado) · tempo > 2 × estimativa + 20 s · emergência do motor_driver.

A missão vive só na memória: se o serviço reiniciar, o robô volta parado e
sem missão (decisão 3).
"""

import json
import logging
import math
import os
import threading
import time

from sensors.pose_source import normaliza_graus

log = logging.getLogger(__name__)

# Fases
GIRAR, RETO, ASSENTAR = "girando", "reto", "assentando"
PIVO = "pivo"                       # giro sobre uma roda, no canto de uma porta
CURVA = "curva"                     # curva na porta, emendada sem parar (29/10)
PLANEJANDO = "planejando"           # parado, a rota nova sai numa thread

# Grupos de fala (decisão 6). None = calado.
FALA_INICIO, FALA_CHEGOU = "missao_inicio", "missao_chegou"
FALA_BASE, FALA_CHEGOU_BASE = "missao_base", "missao_chegou_base"
FALA_PERDIDO, FALA_PRESO = "missao_perdido", "missao_preso"
FALA_APERTADO = "missao_apertado"
FALA_PERTO = "missao_perto"         # parou perto do destino, fora da tolerância
FALA_OBRIGADO = "espera_obrigado"   # o caminho abriu depois da pausa no obstáculo


def malha_da_missao(cfg):
    """A malha de rumo DA MISSÃO — separada da do joystick (que é a da Fase 3,
    intocada). Mesmos ganhos; teto da missão, roda lenta nunca abaixo de
    MISSAO_RODA_MIN_PCT e integração condicional (30/09/2026, a "costura").
    Uma fábrica só, usada pelo main.py e pelo harness: a malha testada é a
    malha que roda no robô."""
    from core.heading_assist import HeadingAssist
    return HeadingAssist(
        kp_pct=cfg.HEADING_KP_PCT, ki_pct=cfg.HEADING_KI_PCT,
        limite_integral=cfg.HEADING_INTEGRAL_MAX, trim_pct=cfg.HEADING_TRIM_PCT,
        max_corr_pct=cfg.HEADING_MAX_CORR_PCT, teto_pct=cfg.MISSAO_TETO_PCT,
        invert=cfg.HEADING_INVERT, tol_pct=cfg.HEADING_STRAIGHT_TOL_PCT, enabled=True,
        piso_pct=cfg.MISSAO_RODA_MIN_PCT, integracao_condicional=True,
    )


class Missao:

    def __init__(self, *, motors, pose_source, heading, bumper, nav, assist,
                 state: dict, cfg, base_poi, historico: str | None = None,
                 traco_dir: str | None = None, clock=time.monotonic,
                 indisponivel: str | None = None, replano_em_thread: bool = True):
        self.motors   = motors
        # Replanejar numa thread (o robô parado). Os testes com relógio de
        # mentira replanejam na hora: o tempo simulado não espera a thread.
        self._replano_em_thread = replano_em_thread
        # Pacote de ambiente (02/10/2026): ambiente rascunho, inválido ou
        # nenhum → a missão recusa tudo com este motivo (e base_poi pode ser
        # None). O joystick não depende disto.
        self.indisponivel = indisponivel
        self.pose     = pose_source
        self.heading  = heading
        self.bumper   = bumper
        self.nav      = nav
        self.assist   = assist
        self.state    = state
        self.c        = cfg                  # objeto com as constantes MISSAO_*
        self.base_poi = base_poi             # {"nome": "base", "x", "y", "rumo"}
        self.historico = historico
        # Traço de diagnóstico dos RETOS (30/09/2026, para a "costura" de
        # ±10°): uma linha por ciclo, gravada numa thread no fim da missão.
        # Só observa — não muda nada do que a missão faz. None = desligado.
        self.traco_dir = traco_dir
        self._clock   = clock
        self._lock    = threading.Lock()
        self._pendente = None
        self._cancelar_pedido = None         # (motivo, operador) vindo de fora
        self.m        = None                 # missão em andamento (dict)
        self.resultado = None
        self._fala_id = 0
        # Memória da força dos pulsos (26/10/2026, aprovada pelo Prof.): o 1º
        # pulso de cada giro começa na força que venceu o giro anterior, em vez
        # de 8%. Na saída da P5 os pulsos subiam 8→9→10→11% de novo a cada
        # giro (10–12 pulsos, 13–18 s). Vale entre missões (a saída da P5 é o
        # 1º giro); giro que não precisou subir devolve 1% para o piso normal.
        self._pulso_memo = None
        self.ultimo_giro = None                # diagnóstico do piloto (harness e log)
        self.fala     = None                 # {"id": n, "grupo": "..."}

    # ─────────────────────────────────────────
    # DISPONIBILIDADE E PEDIDOS (thread da web)
    # ─────────────────────────────────────────
    @property
    def disponivel(self) -> bool:
        return getattr(self.pose, "fonte", None) is not None

    @property
    def ativa(self) -> bool:
        return self.m is not None or self._pendente is not None

    def _poi(self, nome):
        if nome == self.base_poi["nome"]:
            return dict(self.base_poi)
        return self.nav.poi(nome)

    def planejar(self, nome):
        """(pontos, poi, motivo) da pose ATUAL até o POI. Só calcula."""
        if self.indisponivel:
            return None, None, self.indisponivel
        if not self.disponivel:
            return None, None, "este robô não tem localização"
        poi = self._poi(nome)
        if poi is None:
            return None, None, "POI não encontrado no desenho salvo"
        p = self.pose.pose_valida(self.c.POSE_MAX_IDADE_MISSAO_S)
        if p is None:
            return None, poi, f"a pose do robô não vale: {self.pose.motivo()}"
        plan = self.nav.planejador()
        if plan is None:
            return None, poi, "planta ainda não gerada"
        pts, motivo = self._rota(plan, (p.x_m, p.y_m), poi, nome == self.base_poi["nome"])
        return pts, poi, motivo

    def _rota(self, plan, origem, poi, e_base: bool):
        """
        Rota até o POI. Na BASE (decisão de 30/09/2026), se o último trecho
        chegaria muito torto em relação ao rumo da fita, a rota passa antes por
        um ponto de APROXIMAÇÃO, MISSAO_APROX_BASE_M atrás da base na linha do
        rumo: o robô chega andando reto na direção certa e o giro final fica
        pequeno. Medido em 30/09: um giro final de 174° escorregou o robô 11 cm.
        Sem espaço para a aproximação (área proibida, parede), vai direto.
        """
        c = self.c
        destino = (poi["x"], poi["y"])
        pts, motivo = plan.planejar(origem, destino)
        rumo = poi.get("rumo")
        if pts is None or not e_base or rumo is None or len(pts) < 2:
            return pts, motivo
        ux, uy = math.cos(math.radians(rumo)), math.sin(math.radians(rumo))
        (ax, ay), (bx, by) = pts[-2], pts[-1]
        chegada = math.degrees(math.atan2(by - ay, bx - ax))
        if abs(normaliza_graus(chegada - rumo)) <= c.MISSAO_APROX_ALINHADO_DEG:
            return pts, motivo                       # já chega alinhado
        # O ponto precisa de FOLGA da margem: o robô para alguns cm depois
        # (inércia) e escorrega no giro. Na 1ª prova (30/09 12:30) o ponto a
        # 60 cm caiu na beira da margem da M4 e a missão cancelou ali. Sem
        # folga a 60 cm, tenta mais perto da base (45, 30 cm).
        for d in c.MISSAO_APROX_DISTANCIAS_M:
            aprox = (destino[0] - d * ux, destino[1] - d * uy)
            if math.hypot(aprox[0] - origem[0], aprox[1] - origem[1]) < c.MISSAO_CHEGADA_M:
                continue
            if not (self._folga_livre(plan, aprox, c.MISSAO_APROX_FOLGA_M)
                    and self._reta_livre(plan, aprox, destino)):
                continue
            ate, _ = plan.planejar(origem, aprox)
            if ate is None:
                continue
            return [tuple(q) for q in ate] + [destino], motivo
        return pts, motivo

    @staticmethod
    def _folga_livre(plan, xy, raio) -> bool:
        """O ponto e um círculo de `raio` em volta dele fora de toda margem."""
        if not plan.livre(*xy):
            return False
        for k in range(16):
            a = k * math.pi / 8
            if not plan.livre(xy[0] + raio * math.cos(a), xy[1] + raio * math.sin(a)):
                return False
        return True

    def iniciar(self, nome: str, quem: str, rota_vista):
        """
        Pedido de "vá até o POI". rota_vista = os pontos que o operador VIU no
        /mapa. A missão replaneja da pose atual e só aceita se bater com o que
        foi visto (MISSAO_ROTA_TOL_M) — a rota vista é a que o robô segue.
        Dois pedidos: vale o último (o anterior é cancelado, calado).
        """
        if self.indisponivel:
            return False, self.indisponivel
        if not self.disponivel:
            return False, "este robô não tem localização"
        impedimento = self._impedimento_de_largada(
            para_base=(nome == self.base_poi["nome"]))
        if impedimento:
            return False, impedimento
        pts, poi, motivo = self.planejar(nome)
        if pts is None:
            return False, motivo
        if len(pts) < 2 or math.hypot(pts[-1][0] - pts[0][0],
                                      pts[-1][1] - pts[0][1]) < self.c.MISSAO_CHEGADA_M:
            return False, f"o robô já está em {nome}"
        if not self._bate(pts, rota_vista):
            return False, "a rota mudou desde que foi mostrada — veja a rota de novo"
        comp = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))
        giros = len(pts) - 1 + (1 if poi.get("rumo") is not None else 0)
        estimativa = (comp / self.c.MISSAO_VEL_ESTIMADA_MS
                      + giros * 90.0 / self.c.MISSAO_GIRO_ESTIMADO_DPS)
        e_base = nome == self.base_poi["nome"]
        with self._lock:
            if self.m is not None:
                self._cancelar_pedido = ("substituída por um novo destino", True)
            self._pendente = {
                "destino": nome, "quem": quem, "rota": [tuple(p) for p in pts],
                "poi": poi, "base": e_base, "comprimento": comp,
                "limite_s": 2 * estimativa + self.c.MISSAO_TEMPO_FOLGA_S,
            }
        log.info(f"[Missao] Pedido de {quem}: ir até {nome} "
                 f"({comp:.2f} m, {len(pts) - 1} trecho(s)).")
        return True, f"indo até {nome}"

    def cancelar(self, motivo: str, operador: bool = True):
        """Chamado de fora (PARAR, joystick, modo, E-Stop). O loop executa."""
        with self._lock:
            if self._pendente is not None:
                self._pendente = None
            if self.m is not None:
                self._cancelar_pedido = (motivo, operador)
        # Parar é imediato, mesmo antes do próximo ciclo.
        if self.m is not None:
            self.motors.stop()

    def _bumper_ate(self, limite_m: float) -> bool:
        """Bumper com distância própria (giro 20 cm, aproximação 30 cm):
        fail-closed (LIDAR sem dado fresco = bloqueado) e algo a menos de
        limite_m do C1, no arco da frente."""
        if not self.bumper.healthy:
            return True
        perto = (self.bumper.health() or {}).get("nearest_m")
        return perto is not None and perto < limite_m

    def _na_rampa_da_porta(self, p) -> bool:
        """Centro do robô a até MISSAO_RAMPA_PORTA_M da linha de uma porta,
        dentro da largura dela (10/11: a rampinha da P3 fica de 45 a 10 cm
        antes da linha)."""
        pl_ = (self.m or {}).get("plan")
        for g in (getattr(pl_, "portas", None) or []):
            dx, dy = p.x_m - g["c"][0], p.y_m - g["c"][1]
            if (abs(dx * g["t"][0] + dy * g["t"][1]) <= g["largura"] / 2
                    and abs(dx * g["n"][0] + dy * g["n"][1]) <= self.c.MISSAO_RAMPA_PORTA_M):
                return True
        return False

    def _na_porta(self, p) -> bool:
        """Centro do robô na zona de uma porta (o vão e os pontos antes/depois)."""
        pl_ = (self.m or {}).get("plan")
        return bool(p is not None and pl_ is not None and getattr(pl_, "portas", None)
                    and pl_.na_porta(p.x_m, p.y_m))

    def _impedimento_de_largada(self, para_base: bool = False):
        st = self.state
        if st.get("fleet_estop"):
            return "E-Stop geral da frota acionado"
        if getattr(self.motors, "_emergency", False):
            return "motor em emergência"
        if self.nav.editando():
            return "o mapa está sendo editado — feche o editor antes"
        if self._bumper_ate(self.c.MISSAO_BUMPER_GIRO_M):
            return "há algo na frente do robô (bumper)"
        if not self.heading.healthy:
            return "o BNO (rumo) está sem sinal"
        bat = st.get("battery") or {}
        # 04/12/2026: na "baixa" recusa missão nova — MENOS a volta à base,
        # que é justamente o que se quer com a bateria acabando.
        pode = bat.get("missao_permitida")
        if para_base and bat.get("missao_continua") is True:
            pode = True
        if pode is False:
            return f"bateria não permite missão ({bat.get('nivel', '?')})"
        return None

    def _bate(self, pts, vista) -> bool:
        if not isinstance(vista, (list, tuple)) or len(vista) != len(pts):
            return False
        tol = self.c.MISSAO_ROTA_TOL_M
        try:
            return all(math.hypot(a[0] - b[0], a[1] - b[1]) <= tol
                       for a, b in zip(pts, vista))
        except Exception:
            return False

    # ─────────────────────────────────────────
    # O LOOP (50 Hz)
    # ─────────────────────────────────────────
    def tick(self, dt: float = 0.02):
        with self._lock:
            pend, self._pendente = self._pendente, None
            canc, self._cancelar_pedido = self._cancelar_pedido, None
        if canc is not None and self.m is not None:
            self._encerrar(False, f"cancelada: {canc[0]}", None if canc[1] else FALA_PERDIDO)
        if pend is not None:
            self._comecar(pend)
        if self.m is None:
            return
        try:
            self._passo(dt)
        except Exception as e:           # qualquer erro aqui PARA o robô
            log.exception("[Missao] Erro no passo — parando.")
            self._encerrar(False, f"cancelada: erro interno ({e})", None)

    def _comecar(self, pend):
        agora = self._clock()
        self.m = dict(pend)
        self.m.update({"trecho": 0, "inicio": agora, "inicio_epoch": time.time(),
                       "fase": None, "remiras": 0, "traco": []})
        self.state["mode"] = "AUTONOMO"
        self.resultado = None
        self._falar(FALA_BASE if pend["base"] else FALA_INICIO)
        self._seguir_trecho()

    # ─── vigias ───────────────────────────────
    def _vigias(self, p, bno):
        m, c = self.m, self.c
        if getattr(self.motors, "_emergency", False):
            return "emergência do motor (Regra Nº 0)", None
        if self.state.get("fleet_estop"):
            return "E-Stop geral da frota", None
        # O bumper (13/11/2026): OBSTÁCULO visto pelo C1 não cancela mais —
        # pausa (_pausa_do_obstaculo, antes daqui). Parado planejando ou
        # assentando o robô não anda, e a fase seguinte pausa se for o caso.
        # O C1 SEM DADO continua cancelando: fail-closed.
        m["na_porta"] = self._na_porta(p)
        if not self.bumper.healthy:
            return "o C1 ficou sem dado (bumper cego)", None
        if p is None:
            return f"perdeu a localização ({self.pose.motivo(c.POSE_MAX_IDADE_MISSAO_S)})", FALA_PERDIDO
        if bno is None:
            return "o BNO (rumo) ficou sem sinal", FALA_PERDIDO
        bat = self.state.get("battery") or {}
        # 04/12/2026: na "baixa" a missão que já anda termina; cancela a partir
        # da "critica" (missao_continua). A missão NOVA usa missao_permitida.
        continua = bat.get("missao_continua", bat.get("missao_permitida"))
        if continua is False:
            return f"bateria ({bat.get('nivel', '?')})", None
        if self._clock() - m["inicio"] > m["limite_s"]:
            return f"tempo esgotado ({m['limite_s']:.0f} s)", FALA_PRESO
        plan = self.nav.planejador()
        if plan is not None and not plan.seguro(p.x_m, p.y_m):
            return (f"o centro do robô chegou a {plan.folga(p.x_m, p.y_m) * 100:.0f} cm "
                    f"de uma área ou parede (limite "
                    f"{(plan.margem_m - plan.tolerancia_m) * 100:.0f} cm)"), FALA_APERTADO
        # BNO × Aurora desde o começo da fase (girando ou reto). O BNO cresce
        # para a DIREITA e o Aurora para a ESQUERDA: por isso o sinal trocado.
        # No GIRO só compara com o robô PARADO e assentado: girando a ~30°/s,
        # a pose do Aurora chega ~0,3 s atrasada e a diferença passa de 10°
        # sem erro nenhum (P4, 29/09 17:28: "−60° × −50°"; parados, 1–2°).
        if m.get("bno0") is None:
            return None
        # O GIRO ACUMULADO, passo a passo (30/09/2026). Comparar "agora −
        # início" normalizado troca de sinal perto de ±180°: num giro de 180°
        # a vigia viu "+180° × −178°" e acusou sentidos opostos — o MESMO giro.
        # É a armadilha de 22/09 ("medir ângulo comparando início e fim é
        # ambíguo"); somar passos é imune a ela.
        if m.get("acc_ult") is None:
            m["acc_ult"], m["acc_bno"], m["acc_aur"] = (bno, p.rumo_deg), 0.0, 0.0
        else:
            ub, ua = m["acc_ult"]
            m["acc_bno"] += -normaliza_graus(bno - ub)          # BNO: direita +
            m["acc_aur"] += normaliza_graus(p.rumo_deg - ua)    # Aurora: esquerda +
            m["acc_ult"] = (bno, p.rumo_deg)
        gb, ga = m["acc_bno"], m["acc_aur"]
        # "Assentado" = PARADO DE VERDADE (30/09/2026): BNO sem mudar 0,3° por
        # 0,25 s e, depois disso, 0,4 s para a pose do Aurora (~0,3 s
        # atrasada) alcançar. Antes eram 0,4 s fixos depois de desligar o
        # giro, com o robô ainda girando por inércia: "+171° × +158°".
        agora = self._clock()
        if m.get("vq_ref") is None or abs(normaliza_graus(bno - m["vq_ref"])) > 0.3:
            m["vq_ref"], m["vq_t"] = bno, agora
        assentado = (m["fase"] == GIRAR and m.get("giro_modo") in ("espera", "pausa")
                     and agora - m["vq_t"] >= 0.25 + 0.4)
        # Girando, o atraso não troca o SENTIDO: BNO e Aurora girando para
        # lados opostos é sinal trocado (espiral), e cancela na hora.
        if m["fase"] in (GIRAR, PIVO, CURVA) and not assentado:
            if abs(gb) > 15.0 and abs(ga) > 5.0 and (gb > 0) != (ga > 0):
                return (f"BNO e Aurora discordam do giro — sentidos opostos "
                        f"({gb:+.0f}° × {ga:+.0f}°)"), FALA_PERDIDO
        if m["fase"] == RETO or assentado:
            if abs(gb - ga) > c.MISSAO_DIVERGENCIA_DEG:
                return (f"BNO e Aurora discordam do giro ({gb:+.0f}° × "
                        f"{ga:+.0f}°)"), FALA_PERDIDO
        return None

    # ─── piloto de velocidade do giro (26/10/2026) ──────────
    def _piloto_ligar(self, bno):
        m, c = self.m, self.c
        agora = self._clock()
        m["giro_modo"] = "piloto"
        m["piloto_n"] = m.get("piloto_n", 0) + 1
        m["piloto_i"] = c.MISSAO_PILOTO_PCT_INICIAL
        m["piloto_hist"] = [(agora, bno)]
        m["piloto_t"], m["piloto_lado"], m["piloto_vref"] = agora, None, 0.0
        m.setdefault("piloto_umax", 0.0)
        m["av_t0"], m["av_v0"] = agora, abs(normaliza_graus(m["bno_alvo"] - bno))

    def _piloto_passo(self, e, bno, agora):
        """Uma volta do PI a 50 Hz. e = quanto falta no BNO (+ = à direita)."""
        m, c = self.m, self.c
        h = m["piloto_hist"]
        h.append((agora, bno))
        while len(h) > 2 and h[1][0] <= agora - c.MISSAO_PILOTO_JANELA_S:
            h.pop(0)
        dt_h = h[-1][0] - h[0][0]
        lado = 1.0 if e > 0 else -1.0
        # velocidade NA DIREÇÃO do alvo (°/s); negativa = girando para o outro lado
        vel = (normaliza_graus(h[-1][1] - h[0][1]) / dt_h * lado) if dt_h > 0 else 0.0
        falta = abs(e)
        # Para antes: a inércia leva o resto. Passou do ponto: para e reavalia.
        if falta <= max(1.0, max(vel, 0.0) * c.MISSAO_PILOTO_INERCIA_S) or (
                m.get("piloto_lado") is not None and lado != m["piloto_lado"]):
            self.motors.stop()
            m["piloto_lado"] = None
            m["giro_modo"], m["giro_t0"] = "pausa", agora
            return
        m["piloto_lado"] = lado
        dt = min(0.1, agora - m.get("piloto_t", agora))
        m["piloto_t"] = agora
        alvo_vel = max(c.MISSAO_PILOTO_VEL_MIN_DPS,
                       min(c.MISSAO_PILOTO_VEL_MAX_DPS, falta / c.MISSAO_PILOTO_APROX_S))
        m["piloto_vref"] = alvo_vel = min(alvo_vel, m["piloto_vref"] + c.MISSAO_PILOTO_ACEL_DPS2 * dt)
        erro_vel = alvo_vel - vel
        m["piloto_i"] = max(c.MISSAO_PILOTO_PCT_MIN, min(
            c.MISSAO_GIRO_PCT_MAX, m["piloto_i"] + c.MISSAO_PILOTO_KI * erro_vel * dt))
        u = max(c.MISSAO_PILOTO_PCT_MIN, min(c.MISSAO_GIRO_PCT_MAX,
                                             m["piloto_i"] + c.MISSAO_PILOTO_KP * erro_vel))
        m["piloto_umax"] = max(m["piloto_umax"], u)
        if u >= c.MISSAO_PILOTO_FORCA_ALTA:           # o sintoma não some do histórico
            m["giro_pct_max"] = max(m.get("giro_pct_max") or 0.0, round(u))
        # "Sem avanço" só conta com a força no teto (preso de verdade).
        if u < c.MISSAO_GIRO_PCT_MAX - 1e-6:
            m["av_t0"], m["av_v0"] = agora, falta
        # 27/10/2026: preso no teto, o piloto passa aos pulsos em ~1 s (não 3 s).
        # Saindo da base (26/10, 19:05) girou 3° em 3 s a 12% e os pulsos soltaram.
        av = self._vigia_avanco(falta, c.MISSAO_PILOTO_PRESO_DEG, "girando",
                                c.MISSAO_PILOTO_PRESO_S)
        if av and not m["giro_caiu_pulsos"]:
            self.motors.stop()
            m["giro_caiu_pulsos"] = True
            m["pulso_pct"] = c.MISSAO_GIRO_PCT_MAX
            m["giro_pct_max"] = max(m.get("giro_pct_max") or 0.0, c.MISSAO_GIRO_PCT_MAX)
            m["pulso_bno0"] = None
            m["giro_modo"], m["giro_t0"] = "pausa", agora
            log.warning(f"[Missao] Piloto sem avanço a {u:.0f}% (faltam {e:+.0f}°) — "
                        f"segue em pulsos a {m['pulso_pct']:.0f}%.")
            return
        if av:
            self._encerrar(False, f"cancelada: {av}", FALA_PRESO)
            return
        g = min(u, c.MISSAO_TETO_PCT)
        self.motors.set_speed(*((g, -g) if e > 0 else (-g, g)))

    def _antecipa_parada(self) -> float:
        """Quanto antes da linha do ponto mandar parar, pela velocidade das rodas.

        27/10/2026: os 6 cm vieram da P3 (29/09, ~20 cm/s), mas todo trecho
        termina a 8% e ali a inércia leva < 1 cm — o robô parava 6–8 cm curto
        (base: 20 chegadas, mediana 7 cm). Freando, o deslize cresce com v²."""
        c = self.c
        v = self._vel_rodas()
        if v is None:
            return c.MISSAO_PARADA_ANTECIPA_M        # sem medida ainda: o de antes
        return max(c.MISSAO_PARADA_MIN_M, min(
            c.MISSAO_PARADA_ANTECIPA_M,
            c.MISSAO_PARADA_ANTECIPA_M * (v / c.MISSAO_PARADA_VREF_MS) ** 2))

    def _vel_rodas(self):
        """Velocidade (m/s) pelos contadores das rodas nos últimos
        MISSAO_PARADA_JANELA_S; None sem janela ainda. Uma amostra por passo."""
        m, c = self.m, self.c
        agora = self._clock()
        h = m.setdefault("vel_hist", [])
        if not h or h[-1][0] != agora:
            ticks = (getattr(self.motors, "left_ticks_odo", 0)
                     + getattr(self.motors, "right_ticks_odo", 0)) / 2.0
            h.append((agora, ticks))
        while len(h) > 2 and h[1][0] <= agora - c.MISSAO_PARADA_JANELA_S:
            h.pop(0)
        dt = h[-1][0] - h[0][0]
        if dt < c.MISSAO_PARADA_JANELA_S * 0.5:
            return None
        circ = c.ROBOT_WHEEL_CIRCUMFERENCE_M / c.TICKS_PER_REVOLUTION
        return max(0.0, h[-1][1] - h[0][1]) * circ / dt

    def _vel_rodas_em(self, janela, chave, roda=None):
        """Como _vel_rodas, numa janela própria (guardada em m[chave]).
        roda: None = média das duas; "esq"/"dir" = só ela (a de fora na curva)."""
        m, c = self.m, self.c
        agora = self._clock()
        h = m.setdefault(chave, [])
        if not h or h[-1][0] != agora:
            e = getattr(self.motors, "left_ticks_odo", 0)
            d = getattr(self.motors, "right_ticks_odo", 0)
            h.append((agora, {"esq": e, "dir": d}.get(roda, (e + d) / 2.0)))
        while len(h) > 2 and h[1][0] <= agora - janela:
            h.pop(0)
        dt = h[-1][0] - h[0][0]
        if dt < janela * 0.8:
            return None
        return max(0.0, h[-1][1] - h[0][1]) * c.ROBOT_WHEEL_CIRCUMFERENCE_M / c.TICKS_PER_REVOLUTION / dt

    def _forca_reto(self, base, roda=None, espera_s=None, travado=False):
        """
        A força do trecho sobe +1% quando as rodas quase não andam (soleira,
        junção, subidinha) e desce 1% a cada MISSAO_RETO_DESCER_S quando
        soltam; embalado, sai na hora (09/11/2026). Na curva da porta a de
        28/10 nem descia: a velocidade era a média das duas rodas, com a de
        dentro freada — o robô embalou para o batente. roda: "esq"/"dir" = só
        ela (a de fora). espera_s: parado por quanto tempo antes do 1º +1%
        (o padrão é MISSAO_RETO_SUBIR_S; no plano, MISSAO_RETO_EMPACOU_S).
        travado: o Aurora diz que o robô não sai do lugar (_empacado_aurora) —
        vale mais que as rodas, que podem estar patinando (10/11, 14:25).
        """
        m, c = self.m, self.c
        agora = self._clock()
        v_rodas = self._vel_rodas_em(c.MISSAO_RETO_JANELA_S, "forca_hist", roda)
        v = 0.0 if travado else v_rodas
        espera = (c.MISSAO_RETO_SUBIR_S if travado or (extra := m.get("forca_extra", 0.0))
                  or espera_s is None else espera_s)
        extra = m.get("forca_extra", 0.0)
        if v is not None and v >= c.MISSAO_RETO_RAPIDO_MS:
            extra, m["lento_t"] = 0.0, agora        # embalou (descendo): sai na hora
        elif v is not None and v >= c.MISSAO_RETO_SOLTO_MS:
            # soltou: desce 1% a cada MISSAO_RETO_DESCER_S (de uma vez, subindo
            # a rampinha da porta, travava de novo — serrote 8 → 10 → 8)
            m["lento_t"] = agora
            if extra and agora - m.get("solto_t", agora) >= c.MISSAO_RETO_DESCER_S:
                extra, m["solto_t"] = extra - 1.0, agora
            m.setdefault("solto_t", agora)
        elif v is None or v >= c.MISSAO_RETO_LENTO_MS:
            m["lento_t"] = agora
        elif agora - m.get("lento_t", agora) >= espera and base + extra < c.MISSAO_TETO_PCT:
            extra, m["lento_t"], m["solto_t"] = extra + 1.0, agora, agora
            log.warning(f"[Missao] Reto sem andar a {base + extra - 1:.0f}% — sobe a "
                        f"{min(base + extra, c.MISSAO_TETO_PCT):.0f}% (piso, junção?).")
        m["forca_extra"] = extra
        m["forca_v"] = v_rodas
        return min(base + extra, c.MISSAO_TETO_PCT)

    def _empacado_aurora(self, p) -> bool:
        """O robô não sai do lugar, pelo AURORA (10/11/2026, rampinha da P3,
        14:25): a direita patinava, as rodas pareciam andar e a força não
        subia. Andou < MISSAO_EMPACADO_PARADO_M na janela → empacado; andou
        ≥ MISSAO_EMPACADO_SOLTO_M → solto. Na largada suave não conta (ali ele
        está saindo devagar de propósito)."""
        m, c, agora = self.m, self.c, self._clock()
        h = m.setdefault("emp_hist", [])
        h.append((agora, p.x_m, p.y_m))
        while len(h) > 2 and h[1][0] <= agora - c.MISSAO_EMPACADO_JANELA_S:
            h.pop(0)
        if m.get("largada_t0") is not None:
            m["empacado"], m["emp_parado_t"] = False, None
        elif agora - h[0][0] >= c.MISSAO_EMPACADO_JANELA_S * 0.9:
            d = math.hypot(p.x_m - h[0][1], p.y_m - h[0][2])
            if d < c.MISSAO_EMPACADO_PARADO_M:
                # parado de forma CONTÍNUA (um tique só pode ser ruído da pose)
                if m.get("emp_parado_t") is None:
                    m["emp_parado_t"] = agora
                if agora - m["emp_parado_t"] >= c.MISSAO_EMPACADO_FIRME_S:
                    m["empacado"] = True
            else:
                m["emp_parado_t"] = None
                if d >= c.MISSAO_EMPACADO_SOLTO_M:
                    m["empacado"] = False
        return bool(m.get("empacado"))

    def _frear(self, v_max, conta=True) -> bool:
        """Freio da chegada e da porta (09/11): embalado acima de v_max em
        MISSAO_VEL_FREIO_MS, freio elétrico até voltar a MISSAO_VEL_FREIO_SOLTA_MS
        dela. Com pouco atrito, os 8% não tiram o embalo do cruzeiro."""
        m, c = self.m, self.c
        v = self._vel_rodas_em(c.MISSAO_PARADA_JANELA_S, "freio_hist")
        if m.get("freando"):
            if v is None or v <= v_max + c.MISSAO_VEL_FREIO_SOLTA_MS:
                m["freando"] = False
        elif v is not None and v > v_max + c.MISSAO_VEL_FREIO_MS:
            m["freando"] = m["freou"] = True
            if conta:                            # o freio da zona lenta não conta (rampinha)
                m["freadas"] = m.get("freadas", 0) + 1
        if m.get("freou") and not m["freando"]:
            m["freio_feito"] = True              # uma vez por trecho (ou por zona lenta)
        return bool(m.get("freando"))

    def _forca_zerar(self):
        """Novo trecho ou curva: sem força a mais, sem freio."""
        m = self.m
        m["forca_extra"], m["forca_hist"], m["freio_hist"] = 0.0, [], []
        m["forca_v"] = None
        m["emp_hist"], m["empacado"], m["emp_parado_t"] = [], False, None
        m["rampa"] = False
        m["freando"], m["freadas"], m["freio_feito"] = False, 0, False
        m["freou"], m["zona_lenta"], m["zonas_lentas"] = False, None, 0
        self.assist.piso_pct = self.c.MISSAO_RODA_MIN_PCT    # fim de largada pela metade
        # a largada (parado → força do trecho) não conta como "sem andar"
        m["lento_t"] = self._clock() + self.c.MISSAO_RETO_LARGADA_S

    def _vigia_avanco(self, medida: float, minimo: float, rotulo: str, janela: float = None):
        """medida decresce quando há avanço (distância ou erro de rumo)."""
        m, agora = self.m, self._clock()
        if agora - m["av_t0"] >= (janela or self.c.MISSAO_AVANCO_JANELA_S):
            if m["av_v0"] - medida < minimo:
                return f"sem avanço ({rotulo})"
            m["av_t0"], m["av_v0"] = agora, medida
        return None

    def _vigia_encoder(self, p, dt):
        """Rodas × Aurora numa janela: rodas no ar, patinando ou empurrado.

        Lê os CONTADORES de pulsos (left/right_ticks_odo), que a thread dos
        Hall incrementa sempre. NÃO usar current_*_tps: o motor_driver só o
        atualiza com o PID de velocidade ligado, e a missão comanda por
        set_speed — ele fica em zero. Foi o que cancelou a 1ª P3 (29/09,
        16:34) como "empurrado? 42 × 0 cm"."""
        m, c = self.m, self.c
        circ = c.ROBOT_WHEEL_CIRCUMFERENCE_M / c.TICKS_PER_REVOLUTION
        tl = getattr(self.motors, "left_ticks_odo", 0)
        tr = getattr(self.motors, "right_ticks_odo", 0)
        if m.get("odo_ult") is not None:
            # max(0, …): se alguém zerar os contadores, a janela perde um passo
            dl = max(0, tl - m["odo_ult"][0])
            dr = max(0, tr - m["odo_ult"][1])
            m["enc"] += (dl + dr) / 2.0 * circ
            m["enc_total"] = m.get("enc_total", 0.0) + (dl + dr) / 2.0 * circ
        m["odo_ult"] = (tl, tr)
        # Aurora: deslocamento em LINHA RETA na janela (início → agora). Somar
        # passo a passo acumularia o ruído da pose (~5 mm a cada leitura) e
        # esconderia as rodas no ar.
        if m["enc_ult"] is None:
            m["enc_ult"] = (p.x_m, p.y_m)
        if self._clock() - m["enc_t0"] < c.MISSAO_ENCODER_JANELA_S:
            return None
        enc = m["enc"]
        aur = math.hypot(p.x_m - m["enc_ult"][0], p.y_m - m["enc_ult"][1])
        m["enc"], m["enc_t0"], m["enc_ult"] = 0.0, self._clock(), (p.x_m, p.y_m)
        if enc >= c.MISSAO_ENCODER_MIN_M and aur < c.MISSAO_ENCODER_RAZAO * enc:
            return f"rodas giram e o robô não anda (rodas no ar ou patinando: {enc * 100:.0f} × {aur * 100:.0f} cm)"
        if aur >= c.MISSAO_ENCODER_MIN_M and enc < c.MISSAO_ENCODER_RAZAO * aur:
            return f"o robô anda sem as rodas girarem (empurrado? {aur * 100:.0f} × {enc * 100:.0f} cm)"
        return None

    # ─── fases ────────────────────────────────
    def _alvo(self):
        return self.m["rota"][self.m["trecho"] + 1]

    def _marcar_fase(self, fase, p=None, bno=None):
        m = self.m
        m["fase"] = fase
        m["fase_t0"] = self._clock()
        if p is not None:
            m["rumo0"], m["bno0"] = p.rumo_deg, bno
            m["acc_ult"] = None                  # o giro acumulado recomeça
            m["vq_ref"] = None

    def _pivo_do_trecho(self, plan=None):
        """O trecho atual é um giro sobre uma roda (planejado na porta)?"""
        plan = plan if plan is not None else self.nav.planejador()
        m = self.m
        if plan is None or not hasattr(plan, "pivo") or m["trecho"] + 1 >= len(m["rota"]):
            return None
        return plan.pivo(m["rota"][m["trecho"]], m["rota"][m["trecho"] + 1])

    def _curva_do_trecho(self, plan=None):
        """O trecho atual é uma CURVA planejada na porta (29/10)?"""
        plan = plan if plan is not None else self.nav.planejador()
        m = self.m
        if plan is None or not hasattr(plan, "curva") or m["trecho"] + 1 >= len(m["rota"]):
            return None
        return plan.curva(m["rota"][m["trecho"]], m["rota"][m["trecho"] + 1])

    def _seguir_trecho(self):
        """Começa o trecho atual: gira para o próximo ponto e anda reto — ou,
        se é um PIVÔ, gira parado até o rumo de partida dele e então o pivô."""
        piv = self._pivo_do_trecho()
        self.m["pivo"] = piv
        cur = self._curva_do_trecho()
        self.m["curva"] = cur
        if piv is not None:
            self._entrar_girar(None, rumo=piv["rumo0"])
            return
        if cur is not None:                  # parado antes da curva: aponta e sai
            self._entrar_girar(None, rumo=cur["rumo0"])
            return
        self._entrar_girar(self._alvo())

    def _entrar_girar(self, alvo_xy=None, rumo_final=None, rumo=None):
        """Aponta para alvo_xy (ou para rumo_final, no fim; ou para rumo, antes
        de um pivô). Lê a pose no próximo passo — aqui só registra o pedido."""
        self.motors.stop()
        self.assist.soltar()
        m = self.m
        m["giro_alvo_xy"], m["giro_rumo_final"] = alvo_xy, rumo_final
        m["giro_rumo"] = rumo
        m["giro_folga"] = False
        m["bno_alvo"] = None
        m["rumo0"] = m["bno0"] = None        # a divergência só conta com o giro começado
        m["acc_ult"] = None
        m["fase"] = GIRAR
        m["fase_t0"] = self._clock()

    def _pausa_do_aurora(self, p, bno) -> bool:
        """PAUSA NA OTIMIZAÇÃO DO AURORA (12/11/2026, volta da P3 às 17:45):
        o status 3 (otimização do mapa concluída) vem com 0,3–3,4 s sem pose
        nova, e a missão cancelava "pose velha" no meio de um giro. Agora a
        pose velha PARA o robô; se houve status 3 perto disso, espera a pose
        voltar (firme) e replaneja de onde está. Sem status 3, cancela como
        antes (pelos vigias). True = este passo é da pausa.
        SALTO (12/11, 19:18:47, no ponto antes da porta): a otimização também
        aparece como pose que SALTA (26 cm, "instável (salto recente)"), com o
        status 3 chegando 0,2 s depois — a mesma pausa, com a mesma regra."""
        m, c = self.m, self.c
        agora = self._clock()
        n = getattr(self.pose, "otimizacoes", None)
        if n is None:                        # fonte sem o contador (sem Aurora)
            return False
        if m.get("otim_n") is None:
            m["otim_n"], m["otim_t"] = n, None
        elif n != m["otim_n"]:
            m["otim_n"], m["otim_t"] = n, agora
        pz = m.get("pausa_aurora")
        if getattr(self.motors, "_emergency", False) or self.state.get("fleet_estop"):
            m.pop("pausa_aurora", None)
            return False                     # emergência e E-Stop valem sempre
        if pz is None:
            motivo0 = "" if p is not None else self.pose.motivo(c.POSE_MAX_IDADE_MISSAO_S)
            if not motivo0.startswith(("pose velha", "instável")):
                return False
            if m["fase"] == PLANEJANDO:      # a conta não usa a pose
                return False
            self.motors.stop()
            self.assist.soltar()
            pz = m["pausa_aurora"] = {"t0": agora, "firme_t": None, "fase": m["fase"],
                                      "motivo0": motivo0.split(" (")[0]}
        self.motors.stop()
        recente = m["otim_t"] is not None and m["otim_t"] >= pz["t0"] - c.MISSAO_PAUSA_AURORA_JANELA_S
        if recente and not pz.get("avisou"):
            pz["avisou"] = True
            log.warning(f"[Missao] Otimização do mapa no Aurora ({pz['motivo0']}) — "
                        f"robô parado, esperando a pose voltar.")
        motivo = "" if p is not None else self.pose.motivo(c.POSE_MAX_IDADE_MISSAO_S)
        espera = c.MISSAO_PAUSA_AURORA_MAX_S if recente else c.MISSAO_PAUSA_AURORA_ESPERA_S
        if p is None and (agora - pz["t0"] > espera
                          or not motivo.startswith(("pose velha", "instável"))):
            m.pop("pausa_aurora", None)
            return False                     # os vigias cancelam, com o motivo de agora
        if p is None:
            pz["firme_t"] = None
            return True
        if not recente:
            # a pose voltou sem status 3: o atraso (ou o salto) não foi da
            # otimização — cancela como antes de 12/11
            m.pop("pausa_aurora", None)
            self._encerrar(False, f"cancelada: perdeu a localização ({pz['motivo0']}, sem "
                                  f"otimização do Aurora)", FALA_PERDIDO)
            return True
        if pz["firme_t"] is None:
            pz["firme_t"] = agora
        if agora - pz["firme_t"] < c.MISSAO_PAUSA_AURORA_FIRME_S:
            return True
        m.pop("pausa_aurora", None)
        parou = agora - pz["t0"]
        log.info(f"[Missao] A pose do Aurora voltou depois de {parou:.1f} s parado — "
                 f"replaneja de onde está.")
        self._replanejar(p, f"pausa do Aurora (otimização; {parou:.1f} s)", conta=False)
        return True

    def _obstaculo(self, p) -> bool:
        """Algo dentro da distância do bumper DESTA fase? Reto: 50 cm.
        Girando ou parado: 20 cm (decisão de 29/09). Na zona da porta, a 8%,
        20 cm — o planejador deixou ≥ 25 cm livres à frente em cada ponto dela
        (28/10, slam/corpo.py). Aproximação lenta: 30 cm. C1 sem dado NÃO é
        obstáculo: é falha, e os vigias cancelam."""
        m, c = self.m, self.c
        if not self.bumper.healthy:
            return False
        if m["fase"] != RETO:
            return self._bumper_ate(c.MISSAO_BUMPER_GIRO_M)
        if self._na_porta(p):
            return self._bumper_ate(c.MISSAO_BUMPER_PORTA_M)        # lento, 8%
        if m.get("falta", 9.0) < c.MISSAO_APROX_M:
            return self._bumper_ate(c.MISSAO_BUMPER_APROX_M)        # lento, 8%
        if self.bumper.blocked_front:                               # cruzeiro: 50 cm
            return True
        # ...e a FAIXA da largura do corpo (13/11): o leque não vê quem entra
        # pelo lado, perto. Perto de porta não (os batentes).
        return (not self._perto_de_porta(p)
                and self._faixa(0.0, c.MISSAO_FAIXA_PARAR_M) is not None)

    def _faixa(self, margem_m: float, ate_m: float):
        """Distância à frente (m) do ponto mais próximo na faixa do corpo +
        margem_m de cada lado, até ate_m; None = livre (ou bumper sem faixa)."""
        f = getattr(self.bumper, "frente_na_faixa", None)
        if f is None:
            return None
        from slam.corpo import ROBO_MEIA_LARGURA_M
        return f(ROBO_MEIA_LARGURA_M + margem_m, ate_m)

    def _perto_de_porta(self, p) -> bool:
        """Centro do robô na zona de uma porta ou a até MISSAO_FAIXA_PORTA_M
        dela: ali a faixa e a zona lenta não valem (batentes)."""
        pl_ = (self.m or {}).get("plan")
        if p is None or pl_ is None or not getattr(pl_, "portas", None):
            return False
        from slam.planejador import PORTA_ZONA_FOLGA_M
        return bool(pl_.na_porta(p.x_m, p.y_m,
                                 folga=PORTA_ZONA_FOLGA_M + self.c.MISSAO_FAIXA_PORTA_M))

    def _zona_lenta(self, p, bno) -> bool:
        """ZONA LENTA (13/11/2026): algo na faixa do corpo + margem, mais à
        frente do que a distância de parar → o cruzeiro cai para a força da
        chegada, SEM parar (ao lado de parede o robô só anda devagar; perto
        de gente chega devagar e para curto). Um freio por entrada tira o
        embalo. Sai MISSAO_ZONA_LENTA_SOLTA_S depois de a zona ficar livre."""
        m, c, agora = self.m, self.c, self._clock()
        u = (None if self._perto_de_porta(p)
             else self._faixa(c.MISSAO_ZONA_LENTA_MARGEM_M, c.MISSAO_ZONA_LENTA_M))
        z = m.get("zona_lenta")
        if u is not None:
            if z is None:
                z = m["zona_lenta"] = {"t0": agora}
                m["zonas_lentas"] = m.get("zonas_lentas", 0) + 1
                if not m.get("freando"):
                    m["freio_feito"], m["freou"] = False, False     # um freio por entrada
                self._anotar_evento(p, bno, "lento_ini", f"frente {u * 100:.0f} cm")
            z["ult"] = agora
            return True
        if z is None:
            return False
        if agora - z["ult"] < c.MISSAO_ZONA_LENTA_SOLTA_S:
            return True
        m["zona_lenta"] = None
        if not m.get("freando"):
            m["freio_feito"], m["freou"] = False, False             # a chegada freia de novo
        self._anotar_evento(p, bno, "lento_fim", f"{agora - z['t0']:.1f} s")
        return False

    def _pausa_do_obstaculo(self, p, bno) -> bool:
        """PAUSA NO OBSTÁCULO (13/11/2026; contrato da V1, item 3; desenho
        fechado com o professor): algo dentro da distância do bumper da fase →
        o robô PARA e espera, sem cancelar. Caminho livre por
        MISSAO_ESPERA_LIVRE_S seguidos → agradece e replaneja de onde está
        (fora da conta dos replanejamentos). Enquanto espera, as falas mudam
        com o tempo (MISSAO_ESPERA_FALAS) e, passados MISSAO_ESPERA_AVISO_S,
        o painel e a Torre avisam o operador; não há limite de espera (o tempo
        parado não conta no tempo máximo da missão). Tudo o mais continua
        cancelando: PARAR, E-Stop, joystick, C1 sem dado, pose, BNO, bateria.
        True = este passo é da pausa."""
        m, c = self.m, self.c
        agora = self._clock()
        pz = m.get("pausa_obst")
        bloq = self._obstaculo(p)
        if pz is None:
            # parado planejando ou assentando: nada a interromper
            if not bloq or m["fase"] in (PLANEJANDO, ASSENTAR):
                return False
            self.motors.stop()
            self.assist.soltar()
            perto = (self.bumper.health() or {}).get("nearest_m")
            if m["fase"] == RETO:
                fx = self._faixa(0.0, c.MISSAO_FAIXA_PARAR_M)
                if fx is not None and (perto is None or fx < perto):
                    perto = fx
            pz = m["pausa_obst"] = {"t0": agora, "ult": agora, "livre_t": None,
                                    "fala_t": None, "fala_grupo": None, "fase": m["fase"]}
            # parado, a comparação BNO × Aurora da fase interrompida não vale
            m["bno0"] = m["acc_ult"] = None
            log.warning(f"[Missao] Obstáculo à frente"
                        + (f" a {perto * 100:.0f} cm" if perto is not None else "")
                        + f" ({m['fase']}) — parado, esperando o caminho ficar livre.")
            self._anotar_evento(p, bno, "espera_ini",
                                f"obstaculo {'' if perto is None else round(perto * 100)} cm")
        self.motors.stop()
        m["limite_s"] += agora - pz["ult"]          # esperar não gasta o tempo da missão
        pz["ult"] = agora
        v = self._vigias(p, bno)                    # o resto continua valendo
        if v:
            m.pop("pausa_obst", None)
            self._encerrar(False, f"cancelada: {v[0]}", v[1])
            return True
        espera = agora - pz["t0"]
        if espera >= c.MISSAO_ESPERA_AVISO_S and not pz.get("aviso"):
            pz["aviso"] = True
            log.warning(f"[Missao] Esperando o caminho livre há {espera:.0f} s — "
                        f"aviso ao operador; o robô continua parado.")
        if bloq:
            pz["livre_t"] = None
            grupo, cada = None, 0.0
            for desde, g, intervalo in c.MISSAO_ESPERA_FALAS:
                if espera >= desde:
                    grupo, cada = g, intervalo
            if grupo and (pz["fala_grupo"] != grupo or agora - pz["fala_t"] >= cada):
                pz["fala_grupo"], pz["fala_t"] = grupo, agora
                self._falar(grupo)
            return True
        if pz["livre_t"] is None:
            pz["livre_t"] = agora
        if agora - pz["livre_t"] < c.MISSAO_ESPERA_LIVRE_S:
            return True
        m.pop("pausa_obst", None)
        log.info(f"[Missao] Caminho livre depois de {espera:.0f} s parado — "
                 f"replaneja de onde está.")
        self._anotar_evento(p, bno, "espera_fim", f"{espera:.1f} s")
        self._falar(FALA_OBRIGADO)
        self._replanejar(p, f"caminho livre depois de {espera:.0f} s de espera", conta=False)
        return True

    def _passo(self, dt):
        m, c = self.m, self.c
        p = self.pose.pose_valida(c.POSE_MAX_IDADE_MISSAO_S)
        bno = self.heading.yaw_deg if self.heading.healthy else None
        if self._pausa_do_aurora(p, bno):
            return
        if self._pausa_do_obstaculo(p, bno):
            return
        v = self._vigias(p, bno)
        if v:
            self._encerrar(False, f"cancelada: {v[0]}", v[1])
            return

        if m["fase"] == ASSENTAR:
            self.motors.stop()
            if self._clock() - m["fase_t0"] >= c.MISSAO_ASSENTAR_S:
                m["depois"](p, bno)
            return

        if m["fase"] == PIVO:
            self._passo_pivo(p, bno)
            return

        if m["fase"] == CURVA:
            self._passo_curva(p, bno)
            return

        if m["fase"] == PLANEJANDO:
            self._passo_planejando()
            return

        if m["fase"] == GIRAR:
            if m["bno_alvo"] is None:
                # Já em cima do ponto? Não se gira para ele: a direção de um
                # ponto a poucos cm é ruído (2ª P3, 29/09). Conta como alcançado.
                if m["giro_alvo_xy"] is not None:
                    gx, gy = m["giro_alvo_xy"]
                    tol = (c.MISSAO_CHEGADA_BASE_M if m["base"] else c.MISSAO_CHEGADA_M)
                    if math.hypot(gx - p.x_m, gy - p.y_m) < min(c.MISSAO_PERTO_M, tol):
                        self._fim_do_trecho(p, bno)
                        return
                # Início do giro: o Aurora diz QUANTO. Converte para o BNO.
                desejado = self._rumo_desejado(p)
                err = normaliza_graus(desejado - p.rumo_deg)       # + = à esquerda
                if abs(err) <= self._tol_giro():
                    self._fim_do_giro(p, bno)
                    return
                m["bno_alvo"] = bno - err                          # BNO: direita +
                self._marcar_fase(GIRAR, p, bno)
                if m.get("giro_xy0") is None:                      # o 1º giro da série
                    m["giro_xy0"] = (p.x_m, p.y_m)
                self._anotar_evento(p, bno, "giro_ini", f"gira {err:+.1f}")
                m["av_t0"], m["av_v0"] = self._clock(), abs(err)
                m["pulsos"] = 0
                m["pulso_ganho"] = c.MISSAO_GIRO_PULSO_GANHO   # °/s, aprende a cada pulso
                m["pulso_bno0"] = None
                m["pulso_pct"] = max(c.MISSAO_GIRO_FINO_PCT, min(
                    c.MISSAO_GIRO_PCT_MAX, self._pulso_memo or c.MISSAO_GIRO_FINO_PCT))
                m["pulso_pct0"] = m["pulso_pct"]          # regulado pelo que rende
                m["pulso_e0"] = None
                m["pulso_medir"] = False
                m["giro_pct"] = c.MISSAO_GIRO_PCT          # regulado pela velocidade
                m["giro_caiu_pulsos"] = False
                m["giro_vel_t"], m["giro_vel_bno"] = self._clock(), bno
                # Giro pequeno (menos que a antecipação) vai direto aos pulsos.
                m["giro_modo"] = ("continuo" if abs(err) > c.MISSAO_GIRO_ANTECIPA_DEG
                                  else "pausa")
                m["giro_t0"] = self._clock() - c.MISSAO_GIRO_PAUSA_S
                m["piloto_n"] = 0
                m["giro_inicio"], m["giro_total"] = self._clock(), abs(err)
                # Acerto pequeno fica com os pulsos: a 8% (o mínimo que gira)
                # o robô já vai a ~27 °/s e passaria do ponto.
                if c.MISSAO_GIRO_PILOTO and abs(err) > c.MISSAO_PILOTO_MIN_DEG:
                    self._piloto_ligar(bno)
            e = normaliza_graus(m["bno_alvo"] - bno)               # + = girar à direita
            pct = min(c.MISSAO_GIRO_PCT, c.MISSAO_TETO_PCT)
            lado = (pct, -pct) if e > 0 else (-pct, pct)           # à direita: esquerda p/ frente
            agora = self._clock()
            modo = m["giro_modo"]
            # Medido na P2: parar NO alvo passa do ponto (inércia de 15–39°).
            # Contínuo até faltarem 25°, espera a inércia, termina com pulsos.
            if modo == "continuo":
                if abs(e) <= c.MISSAO_GIRO_ANTECIPA_DEG:
                    self.motors.stop()
                    m["giro_modo"], m["giro_t0"] = "espera", agora
                    return
                # "Sem avanço" só conta depois de a força chegar ao máximo
                # (30/09/2026): a janela de 3 s começava com o robô ainda a 8%
                # e acusava travado enquanto a força subia (8 → 12% em 2 s).
                if m["giro_pct"] < c.MISSAO_GIRO_PCT_MAX:
                    m["av_t0"], m["av_v0"] = agora, abs(e)
                av = self._vigia_avanco(abs(e), c.MISSAO_AVANCO_MIN_DEG, "girando")
                if av and not m["giro_caiu_pulsos"]:
                    # 26/10/2026 (aprovado pelo Prof.): na P5 o contínuo a 12%
                    # não venceu o piso/rodízio e a missão cancelava; os pulsos
                    # tiraram o robô de lá. Uma vez por giro, passa aos pulsos
                    # já na força máxima — o limite de MISSAO_GIRO_MAX_PULSOS
                    # continua parando o robô preso de verdade.
                    self.motors.stop()
                    m["giro_caiu_pulsos"] = True
                    m["pulso_pct"] = c.MISSAO_GIRO_PCT_MAX
                    m["giro_pct_max"] = max(m.get("giro_pct_max") or 0.0, c.MISSAO_GIRO_PCT_MAX)
                    m["pulso_bno0"] = None
                    m["giro_modo"], m["giro_t0"] = "pausa", agora
                    log.warning(f"[Missao] Giro contínuo sem avanço a {m['giro_pct']:.0f}% "
                                f"(faltam {e:+.0f}°) — segue em pulsos a "
                                f"{m['pulso_pct']:.0f}%.")
                    return
                if av:
                    self._encerrar(False, f"cancelada: {av}", FALA_PRESO)
                    return
                # Regula a força pela velocidade de giro medida pelo BNO.
                if agora - m["giro_vel_t"] >= c.MISSAO_GIRO_AJUSTE_S:
                    vel = abs(normaliza_graus(bno - m["giro_vel_bno"])) / (agora - m["giro_vel_t"])
                    if vel < c.MISSAO_GIRO_VEL_MIN_DPS:
                        m["giro_pct"] = min(c.MISSAO_GIRO_PCT_MAX, m["giro_pct"] + 1.0)
                    elif vel > c.MISSAO_GIRO_VEL_MAX_DPS:
                        m["giro_pct"] = max(c.MISSAO_GIRO_PCT, m["giro_pct"] - 1.0)
                    m["giro_vel_t"], m["giro_vel_bno"] = agora, bno
                g = min(m["giro_pct"], c.MISSAO_TETO_PCT)
                self.motors.set_speed(*((g, -g) if e > 0 else (-g, g)))
                return
            if modo == "piloto":
                self._piloto_passo(e, bno, agora)
                return
            if modo == "pulso":
                if agora - m["giro_t0"] >= m.get("pulso_dur", c.MISSAO_GIRO_PULSO_S):
                    self.motors.stop()
                    m["giro_modo"], m["giro_t0"] = "pausa", agora
                else:
                    self.motors.set_speed(*m["giro_lado"])
                return
            # "espera" (depois do contínuo) ou "pausa" (depois de um pulso).
            # Só mede quando o robô PAROU de girar (BNO sem mudar 0,3° em
            # 0,25 s), com teto de 2 s: medir ainda girando por inércia fazia
            # o pulso seguinte passar do ponto.
            self.motors.stop()
            espera = c.MISSAO_GIRO_ESPERA_S if modo == "espera" else c.MISSAO_GIRO_PAUSA_S
            if m.get("quieto_ref") is None or abs(normaliza_graus(bno - m["quieto_ref"])) > 0.3:
                m["quieto_ref"], m["quieto_t"] = bno, agora
            parado = agora - m["quieto_t"] >= 0.25
            if agora - m["giro_t0"] < espera or (not parado and agora - m["giro_t0"] < 2.0):
                return
            m["quieto_ref"] = None
            # Os pulsos miram 3°; depois de 5 pulsos, os 5° da aceitação bastam
            # (na porta, os MISSAO_PORTA_ALINHA_DEG — ver _tol_giro).
            if m["pulsos"] >= 5:
                m["giro_folga"] = True
            alvo = min(c.MISSAO_GIRO_ALVO_DEG if m["pulsos"] < 5 else c.MISSAO_GIRO_TOL_DEG,
                       self._tol_giro())
            if (abs(e) > c.MISSAO_PILOTO_MIN_DEG and m.get("piloto_n") and not m["giro_caiu_pulsos"]
                    and m["piloto_n"] < c.MISSAO_PILOTO_MAX_VOLTAS):
                self._piloto_ligar(bno)          # sobrou (ou passou): o piloto de novo
                return
            if abs(e) <= alvo:
                if m.get("piloto_n"):
                    self.ultimo_giro = {"graus": m["giro_total"],
                                        "s": self._clock() - m["giro_inicio"],
                                        "forca_max": m["piloto_umax"], "pulsos": m["pulsos"],
                                        "sobrou": e}
                    log.info(f"[Missao] Giro de {m['giro_total']:.0f}° em "
                             f"{self.ultimo_giro['s']:.1f} s pelo piloto "
                             f"({m['piloto_n']} vez(es), força até {m['piloto_umax']:.0f}%, "
                             f"{m['pulsos']} pulso(s) de acerto, sobrou {e:+.1f}°).")
                if m["pulsos"]:
                    subiu = m["pulso_pct"] > m["pulso_pct0"]
                    self._pulso_memo = (m["pulso_pct"] if subiu else
                                        max(c.MISSAO_GIRO_FINO_PCT, m["pulso_pct"] - 1.0))
                self._assentar(self._conferir_giro)
                return
            # Quanto o último pulso rendeu? Ajusta o ganho (°/s de pulso) e,
            # desde 30/09/2026, a FORÇA do próximo pulso.
            if m.get("pulso_bno0") is not None and m.get("pulso_dur"):
                rendeu = abs(normaliza_graus(bno - m["pulso_bno0"]))
                m["pulso_ganho"] = max(2.0, min(40.0, rendeu / m["pulso_dur"]))
                pct_ant = m["pulso_pct"]
                passou = m["pulso_e0"] is not None and (e > 0) != (m["pulso_e0"] > 0)
                if passou and m["pulso_pct"] > c.MISSAO_GIRO_FINO_PCT:
                    # Passou do ponto: um passo de força para baixo.
                    m["pulso_pct"] = max(c.MISSAO_GIRO_FINO_PCT, m["pulso_pct"] - 1.0)
                elif (not passou and rendeu < c.MISSAO_GIRO_PULSO_POUCO_DEG
                      and (m["pulso_dur"] >= c.MISSAO_GIRO_PULSO_MAX_S - 1e-9
                           or rendeu < c.MISSAO_GIRO_PULSO_NADA_DEG)
                      and m["pulso_pct"] < c.MISSAO_GIRO_PCT_MAX):
                    # Pulso mais longo e quase nada: o piso (ou um rodízio)
                    # segura mais que 8% vence (30/09: 25 pulsos, faltando 9–12°).
                    # 27/10: o pulso curto de medição que não rende NADA também
                    # sobe (antes eram 2 pulsos por 1%: 8 pulsos num giro de 28°).
                    m["pulso_pct"] = min(c.MISSAO_GIRO_PCT_MAX, m["pulso_pct"] + 1.0)
                    m["pulso_medir"] = True
                if m["pulso_pct"] != pct_ant:
                    m["giro_pct_max"] = max(m.get("giro_pct_max", 0.0), m["pulso_pct"])
                    log.warning(f"[Missao] Pulso de {m['pulso_dur']:.2f} s a {pct_ant:.0f}% "
                                f"rendeu {rendeu:.1f}° — próximo a {m['pulso_pct']:.0f}%"
                                f"{' (passou do ponto)' if passou else ' (giro pesado: piso ou rodízio?)'}.")
                self._anotar_giro(p, bno, f"pulso {pct_ant:.0f}% {m['pulso_dur']:.2f}s "
                                          f"rendeu {rendeu:.1f} faltam {e:+.1f}")
            m["pulsos"] += 1
            if m["pulsos"] > c.MISSAO_GIRO_MAX_PULSOS:
                self._encerrar(False, f"cancelada: não conseguiu apontar "
                                      f"({m['pulsos'] - 1} pulsos, faltam {e:+.0f}°, "
                                      f"força até {m['pulso_pct']:.0f}%)", FALA_PRESO)
                return
            # Mira ~70% do que falta, para não passar do ponto. Depois de subir
            # a força, o 1º pulso é o mais curto: mede antes de insistir.
            if m["pulso_medir"]:
                m["pulso_dur"], m["pulso_medir"] = c.MISSAO_GIRO_PULSO_MIN_S, False
            else:
                m["pulso_dur"] = max(c.MISSAO_GIRO_PULSO_MIN_S,
                                     min(c.MISSAO_GIRO_PULSO_MAX_S,
                                         0.7 * abs(e) / m["pulso_ganho"]))
            m["pulso_bno0"], m["pulso_e0"] = bno, e
            g = min(m["pulso_pct"], c.MISSAO_TETO_PCT)
            lado = (g, -g) if e > 0 else (-g, g)
            m["giro_modo"], m["giro_t0"], m["giro_lado"] = "pulso", agora, lado
            self.motors.set_speed(*lado)
            return

        if m["fase"] == RETO:
            if m.get("vigia_rearma_t") is not None and self._clock() >= m["vigia_rearma_t"]:
                # e só com o rumo já firme (o embalo da curva acabou: ela
                # termina antes do fim, 29/10) — no máximo 2 s depois
                agora = self._clock()
                if m.get("rearma_ref") is None or abs(normaliza_graus(bno - m["rearma_ref"])) > 1.0:
                    m["rearma_ref"], m["rearma_t"] = bno, agora
                if (agora - m["rearma_t"] >= c.MISSAO_EMENDA_FIRME_S
                        or agora - m["vigia_rearma_t"] >= 2.0):
                    m["vigia_rearma_t"] = m["rearma_ref"] = None
                    m["rumo0"], m["bno0"], m["acc_ult"] = p.rumo_deg, bno, None
            ax, ay = self._alvo()
            dist = math.hypot(ax - p.x_m, ay - p.y_m)
            # Quanto falta AO LONGO do trecho: para quando cruza a linha do
            # ponto. Parar ao entrar no raio de 15 cm deixava sempre ~15 cm de
            # erro (pego pela P0 em 29/09); o raio é só a ACEITAÇÃO, no fim.
            ux, uy = m["dir"]
            falta = (ax - p.x_m) * ux + (ay - p.y_m) * uy
            m["falta"] = falta
            # PORTA (27/10/2026): no vão, devagar (m["na_porta"], dos vigias).
            # EMENDA (29/10): na porta, o próximo trecho segue no mesmo rumo
            # (ou é a curva): passa da linha do ponto sem parar.
            emenda = self._emenda(p)
            if emenda and falta <= 0.0:
                self._log_trecho(p)
                self._emendar(p, bno)
                return
            if not emenda and (falta <= self._antecipa_parada() or dist <= 0.03):
                self.motors.stop()
                self._log_trecho(p)
                self._assentar(self._fim_do_trecho)
                return
            m["dmin"] = min(m["dmin"], dist)
            if dist > m["dmin"] + 0.10:
                log.warning(f"[Missao] Afastando-se do ponto (mínimo {m['dmin'] * 100:.0f} cm) "
                            f"— para onde está, sem ré.")
                self.motors.stop()
                self._log_trecho(p)
                self._assentar(self._fim_do_trecho)
                return
            # FORÇA FIXA (09/11, 18h, decisão do Prof.): o piloto de
            # velocidade oscilava 8↔11,5% a cada 2–3 s (Hall de 1,1 cm/pulso,
            # robô sensível com os rodízios de 75 mm). A força do trecho é
            # fixa — medida na bancada de força × velocidade, por robô — e
            # desce em rampa de MISSAO_RETO_PCT a MISSAO_APROX_PCT nos
            # MISSAO_RAMPA_M antes da aproximação.
            perto = m["na_porta"] or m.get("linha") is not None
            if perto:
                base = c.MISSAO_APROX_PCT
            else:
                k = max(0.0, min(1.0, (falta - c.MISSAO_APROX_M) / c.MISSAO_RAMPA_M))
                base = c.MISSAO_APROX_PCT + k * (c.MISSAO_RETO_PCT - c.MISSAO_APROX_PCT)
            # VELOCIDADE CONSTANTE, UMA REDUÇÃO SÓ (09/11, 19h, pedido do Prof.:
            # "por que não vai numa velocidade constante e reduz quando for
            # parar?"). Na prova das 19:01 o freio da chegada derrubava o robô
            # a quase zero, a força que sobe achava "sem andar" e subia, ele
            # embalava e freava de novo — 2–3× por trecho. Agora:
            #  - na chegada (últimos MISSAO_APROX_M) a força NÃO sobe;
            #  - no plano, só sobe parado de verdade por MISSAO_RETO_EMPACOU_S;
            #  - na porta continua rápida (a soleira);
            #  - o freio age UMA vez por trecho, e só ao chegar.
            chegando = not perto and falta < c.MISSAO_APROX_M
            # na chegada (força que não sobe, freio) o "empacado" não vale:
            # logo depois do freio o robô quase para de propósito
            emp = self._empacado_aurora(p) and not chegando
            # ZONA LENTA (13/11): algo perto do caminho → força da chegada
            lenta = not perto and not chegando and self._zona_lenta(p, bno)
            if lenta:
                base = min(base, c.MISSAO_APROX_PCT)
                # logo depois do freio da zona o robô quase para de propósito:
                # o "empacado" não vale (senão a força sobe e ele engasga)
                if self._clock() - m.get("zona_freio_t", -9.0) < c.MISSAO_ZONA_LENTA_EMPACOU_S:
                    emp = False
                    m["empacado"], m["emp_parado_t"] = False, None
            if chegando:
                m["forca_extra"] = 0.0
                base = min(base, c.MISSAO_TETO_PCT)
            else:
                base = self._forca_reto(min(base, c.MISSAO_TETO_PCT),
                                        espera_s=None if perto else
                                        c.MISSAO_ZONA_LENTA_EMPACOU_S if lenta else
                                        c.MISSAO_RETO_EMPACOU_S,
                                        travado=emp)
            # LARGADA SUAVE (10/11): saindo do repouso, a força sobe em rampa.
            if m.get("largada_t0") is not None:
                k = (self._clock() - m["largada_t0"]) / c.MISSAO_LARGADA_S
                if k >= 1.0:
                    m["largada_t0"] = None
                    self.assist.piso_pct = c.MISSAO_RODA_MIN_PCT
                elif base > c.MISSAO_LARGADA_DE_PCT:
                    base = c.MISSAO_LARGADA_DE_PCT + max(0.0, k) * (base - c.MISSAO_LARGADA_DE_PCT)
                    # o piso de 8% da malha de rumo segue a rampa (senão ela
                    # começaria nos 8%, não nos 6%) e volta no fim dela
                    self.assist.piso_pct = min(c.MISSAO_RODA_MIN_PCT, base)
            # RAMPINHA DA PORTA (10/11, 15:20): perto da linha da porta e devagar,
            # as duas rodas fortes; a correção de rumo fica pequena (abaixo).
            # Liga devagar (< MISSAO_RETO_SOLTO_MS) e fica ligado até sair da
            # zona ou embalar (≥ MISSAO_RETO_RAPIDO_MS): só com o "devagar", no
            # simulado, ligava e desligava a cada 0,3 s.
            v_r = m.get("forca_v")
            if m.get("largada_t0") is not None or not self._na_rampa_da_porta(p)                     or (v_r is not None and v_r >= c.MISSAO_RETO_RAPIDO_MS):
                m["rampa"] = False
            elif (v_r is None or v_r < c.MISSAO_RETO_SOLTO_MS) and not m.get("freadas"):
                # 12/11: depois do freio do trecho, não religa — freado, o
                # robô fica devagar perto da linha e a rampinha (teto − 1)
                # o embalava de novo até o pivô (simulado da volta da P3).
                # Se travar depois disso, a força que sobe (rápida na porta) vale.
                m["rampa"] = True
            rampa = bool(m.get("rampa"))
            if rampa:
                base = max(base, c.MISSAO_TETO_PCT - 1.0)
            if base < c.MISSAO_TETO_PCT and m.get("forca_extra"):
                m["av_t0"], m["av_v0"] = self._clock(), dist   # ainda subindo a força
            # FREIO TAMBÉM NA PORTA (12/11): a travessia pode terminar num
            # pivô ainda na zona da porta (volta da P3, 11/11 19:30: passada a
            # soleira veio a 22–35 cm/s, sem freio, e parou ~20 cm além do
            # ponto). Nos últimos MISSAO_APROX_M freia lá também — só com a
            # rampinha desligada (subindo a soleira o robô está devagar, < 17
            # cm/s, e não freia de qualquer jeito). A regra da força não muda.
            frear_aqui = chegando or (perto and falta < c.MISSAO_APROX_M and not rampa)
            if ((frear_aqui or lenta) and not m.get("freio_feito")
                    and self._frear(c.MISSAO_VEL_APROX_MS if frear_aqui
                                    else c.MISSAO_ZONA_LENTA_VEL_MS, conta=frear_aqui)):
                if not frear_aqui:
                    m["zona_freio_t"] = self._clock()
                self.motors.stop()
                self._anotar(p, bno, 0.0, 0.0, dist, falta, None, None, "freio")
                return
            av = self._vigia_avanco(dist, c.MISSAO_AVANCO_MIN_M, "reto")
            if av and dist <= c.MISSAO_EMPACOU_PERTO_M:
                # 09/11, 18:38: a 3 cm da base, parado, a 8–12% não saía do
                # lugar e cancelava "sem avanço" — ali já é o ponto.
                log.warning(f"[Missao] Empacou a {dist * 100:.0f} cm do ponto — para ali.")
                self.motors.stop()
                self._log_trecho(p)
                self._assentar(self._fim_do_trecho)
                return
            if av:
                self._encerrar(False, f"cancelada: {av}", FALA_PRESO)
                return
            enc = self._vigia_encoder(p, dt)
            if enc:
                self._encerrar(False, f"cancelada: {enc}", FALA_PRESO)
                return
            # Mira: a cada 0,5 s o Aurora desloca a referência da malha — aos
            # poucos (no máximo 3° por vez), e NUNCA nos últimos 50 cm, onde a
            # direção do ponto muda a cada centímetro (2ª P3, 29/09).
            mira_err = mira_passo = None
            if m.get("linha") is not None:
                # Na travessia da porta: segue a LINHA, até o fim do vão.
                if self._clock() - m["mira_t"] >= c.MISSAO_PORTA_LINHA_S:
                    m["mira_t"] = self._clock()
                    # Só a posição do Aurora entra (o rumo dele chega ~0,1 s
                    # atrasado: comparado ao BNO a cada 0,1 s, oscilava ±8°).
                    novo = m["linha_c"] - self._rumo_na_linha(p, m["linha"])
                    mira_err = normaliza_graus(self._rumo_na_linha(p, m["linha"]) - p.rumo_deg)
                    ref = self.assist.yaw_ref
                    if ref is None:
                        self.assist.mover_referencia(novo)
                    else:
                        passo = normaliza_graus(novo - ref)
                        passo = max(-c.MISSAO_PORTA_LINHA_PASSO_DEG,
                                    min(c.MISSAO_PORTA_LINHA_PASSO_DEG, passo))
                        self.assist.mover_referencia(ref + passo)
                        mira_passo = passo
            elif dist >= c.MISSAO_MIRA_MIN_M and self._clock() - m["mira_t"] >= c.MISSAO_MIRA_S:
                m["mira_t"] = self._clock()
                err = normaliza_graus(math.degrees(math.atan2(ay - p.y_m, ax - p.x_m))
                                      - p.rumo_deg)
                mira_err = err
                if abs(err) > c.MISSAO_REMIRAR_DEG:
                    self._remirar()
                    return
                ref = self.assist.yaw_ref
                novo = bno - err
                if ref is None:
                    self.assist.mover_referencia(novo)
                else:
                    passo = normaliza_graus(novo - ref)
                    if abs(passo) >= c.MISSAO_MIRA_ZONA_DEG:
                        passo = max(-c.MISSAO_MIRA_PASSO_DEG, min(c.MISSAO_MIRA_PASSO_DEG, passo))
                        self.assist.mover_referencia(ref + passo)
                        mira_passo = passo
            # EMPACADO, AS DUAS RODAS EMPURRAM (10/11/2026, porta P3, 12:17): a
            # força subiu a 14% mas o robô estava ~3° torto e a correção de rumo
            # deixava a esquerda no piso de 8% — só uma roda empurrava e ele não
            # subia a soleira. Com força a mais e ainda sem soltar, as duas
            # rodas levam a mesma força; a correção volta quando ele anda.
            # (Sem chamar a malha: o integral, que aprendeu os motores, fica.)
            # Só pouco torto (até MISSAO_EMPACADO_RUMO_DEG): se a soleira o
            # torcer mais que isso, a correção volta (simulado: um tranco de
            # 18°/s na porta, sem correção, virava 17° e cancelava).
            v_f = m.get("forca_v")
            ref = self.assist.yaw_ref
            torto = 0.0 if ref is None else abs(normaliza_graus(bno - ref))
            # 10/11, 14:25: também quando o AURORA diz empacado (roda patinando
            # engana as rodas), aí até 10° torto.
            if ((emp and torto <= c.MISSAO_EMPACADO_AURORA_RUMO_DEG)
                    or (m.get("forca_extra") and (v_f is None or v_f < c.MISSAO_RETO_SOLTO_MS)
                        and torto <= c.MISSAO_EMPACADO_RUMO_DEG)):
                cmd = (base, base)
            else:
                cmd = self.assist.corrigir(base, base, bno, True, dt)
            esq, dir_ = cmd if cmd is not None else (base, base)
            if rampa:
                k = c.MISSAO_RAMPA_PORTA_CORR_PCT
                esq = max(base - k, min(base + k, esq))
                dir_ = max(base - k, min(base + k, dir_))
            # A correção de rumo passando do teto desce as DUAS rodas (sem
            # passar do piso): cortar só a rápida perdia a correção — na porta
            # (09/11) ficou 12/8 sem conseguir virar.
            sobra = max(esq, dir_) - c.MISSAO_TETO_PCT
            if sobra > 0:
                sobra = min(sobra, max(0.0, min(esq, dir_) - c.MISSAO_RODA_MIN_PCT))
                # (o max tira o 7,9999… do arredondamento: o piso é 8)
                esq = max(esq - sobra, min(esq, c.MISSAO_RODA_MIN_PCT))
                dir_ = max(dir_ - sobra, min(dir_, c.MISSAO_RODA_MIN_PCT))
            esq, dir_ = min(esq, c.MISSAO_TETO_PCT), min(dir_, c.MISSAO_TETO_PCT)
            self.motors.set_speed(esq, dir_)
            self._anotar(p, bno, esq, dir_, dist, falta, mira_err, mira_passo)
            return

    TRACO_MAX_LINHAS = 30000          # ~10 min de reto a 50 Hz

    def _anotar(self, p, bno, esq, dir_, dist, falta, mira_err, mira_passo, fase="reto"):
        m = self.m
        if self.traco_dir is None or len(m["traco"]) >= self.TRACO_MAX_LINHAS:
            return
        ref = self.assist.yaw_ref
        m["traco"].append((
            round(self._clock() - m["inicio"], 3), m["trecho"] + 1,
            round(bno, 2), None if ref is None else round(ref, 2),
            round(esq, 2), round(dir_, 2),
            round(p.x_m * 100, 1), round(p.y_m * 100, 1), round(p.rumo_deg, 2),
            round(dist * 100, 1), round(falta * 100, 1),
            None if mira_err is None else round(mira_err, 2),
            None if mira_passo is None else round(mira_passo, 2), fase, "",
            *self._ticks(), self._roll()))

    def _ticks(self):
        """Os pulsos de CADA roda (28/10: a diferença dá o giro verdadeiro)."""
        return (getattr(self.motors, "left_ticks_odo", None),
                getattr(self.motors, "right_ticks_odo", None))

    def _roll(self):
        """Inclinação frente-trás pelo BNO (29/10: medir a rampinha)."""
        r = getattr(self.heading, "roll_deg", None)
        return None if r is None else round(r, 2)

    def _anotar_giro(self, p, bno, nota):
        """Uma linha por pulso de giro medido (força, duração, quanto rendeu)."""
        m = self.m
        if self.traco_dir is None or len(m["traco"]) >= self.TRACO_MAX_LINHAS:
            return
        lado = m.get("giro_lado") or (None, None)
        m["traco"].append((
            round(self._clock() - m["inicio"], 3), m["trecho"] + 1,
            round(bno, 2), None if m.get("bno_alvo") is None else round(m["bno_alvo"], 2),
            lado[0], lado[1],
            round(p.x_m * 100, 1), round(p.y_m * 100, 1), round(p.rumo_deg, 2),
            None, None, None, None, "pulso", nota, *self._ticks(), self._roll()))

    def _anotar_evento(self, p, bno, fase, nota):
        """Uma linha de começo/fim de giro ou pivô (11/11/2026): a pose
        antes e depois, para medir quanto o centro escorrega girando."""
        m = self.m
        if self.traco_dir is None or p is None or len(m["traco"]) >= self.TRACO_MAX_LINHAS:
            return
        m["traco"].append((
            round(self._clock() - m["inicio"], 3), m["trecho"] + 1,
            None if bno is None else round(bno, 2), None, None, None,
            round(p.x_m * 100, 1), round(p.y_m * 100, 1), round(p.rumo_deg, 2),
            None, None, None, None, fase, nota, *self._ticks(), self._roll()))

    def _gravar_traco(self, m, texto):
        """Grava o traço numa thread: escrever milhares de linhas dentro do
        loop de 50 Hz atrasaria um ciclo."""
        linhas = m.get("traco") or []
        if self.traco_dir is None or not linhas:
            return
        nome = (time.strftime("traco_%Y%m%d_%H%M%S", time.localtime(m["inicio_epoch"]))
                + f"_{m['destino']}.csv").replace(" ", "_").replace("/", "_")
        caminho = os.path.join(self.traco_dir, nome)
        cab = ("t_s,trecho,bno_graus,ref_graus,esq_pct,dir_pct,x_cm,y_cm,rumo_aurora,"
               "dist_cm,falta_cm,mira_erro_graus,mira_passo_graus,fase,nota,ticks_esq,ticks_dir,"
               "roll_bno_graus")

        def escrever():
            try:
                os.makedirs(self.traco_dir, exist_ok=True)
                with open(caminho, "w", encoding="utf-8") as f:
                    f.write(f"# {m['destino']} — {texto}\n{cab}\n")
                    for r in linhas:
                        f.write(",".join("" if v is None else str(v) for v in r) + "\n")
            except Exception as e:
                log.error(f"[Missao] Falha ao gravar o traço: {e}")
        self.traco_ultimo = caminho
        threading.Thread(target=escrever, daemon=True, name="TracoMissao").start()

    def _rumo_desejado(self, p):
        m = self.m
        if m["giro_rumo_final"] is not None:
            return m["giro_rumo_final"]
        if m.get("giro_rumo") is not None:
            return m["giro_rumo"]
        linha = self._linha_da_porta()
        if linha is not None:
            return self._rumo_na_linha(p, linha)
        ax, ay = m["giro_alvo_xy"]
        return math.degrees(math.atan2(ay - p.y_m, ax - p.x_m))

    def _travessia(self, plan, k):
        """O trecho k ATRAVESSA uma porta (os dois pontos na zona dela, e não
        é pivô)?"""
        m = self.m
        if k + 1 >= len(m["rota"]):
            return False
        a, b = m["rota"][k], m["rota"][k + 1]
        return (math.dist(a, b) >= 0.30 and plan.na_porta(*a) and plan.na_porta(*b)
                and not plan.pivo(a, b)
                and not (hasattr(plan, "curva") and plan.curva(a, b)))

    def _linha_da_porta(self, so_travessia=False):
        """A linha (a, b) que o trecho atual SEGUE: a travessia de uma porta,
        ou a CHEGADA a ela pelo eixo (o ponto 20–40 cm atrás → o ponto da
        porta, na mesma linha da travessia: 18:14 de 28/10, mirando um ponto a
        30 cm, cada escorregão do giro mudava muito a direção). Ou None."""
        m = self.m
        k = m["trecho"]
        if k + 1 >= len(m["rota"]) or m.get("giro_rumo_final") is not None:
            return None
        plan = self.nav.planejador()
        if plan is None or not getattr(plan, "portas", None) or not hasattr(plan, "pivo"):
            return None
        a, b = m["rota"][k], m["rota"][k + 1]
        if self._travessia(plan, k):
            return a, b
        if so_travessia or not self._travessia(plan, k + 1):
            return None
        c_ = m["rota"][k + 2]
        h1 = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))
        h2 = math.degrees(math.atan2(c_[1] - b[1], c_[0] - b[0]))
        return (a, b) if abs(normaliza_graus(h2 - h1)) <= 3.0 else None

    def _tol_giro(self) -> float:
        c = self.c
        if (self.m.get("giro_alvo_xy") is not None
                and self._linha_da_porta(so_travessia=True) is not None):
            # 11/11: 5 pulsos sem fechar os 2° (cada pulso a 8% rende ~5°,
            # vai e volta) → até MISSAO_PORTA_ALINHA_DEG basta
            return c.MISSAO_PORTA_ALINHA_DEG if self.m.get("giro_folga") else c.MISSAO_GIRO_TOL_PORTA_DEG
        return c.MISSAO_GIRO_TOL_DEG

    def _caminho_livre(self, plan, p, alvo, linha) -> bool:
        """O caminho que o robô VAI FAZER até o alvo está livre? (12/11/2026)
        Fora da porta, a reta. Seguindo a LINHA da porta (travessia ou chegada
        pelo eixo), ele volta para cima do eixo andando: confere o eixo, da
        projeção do robô até o alvo, e aceita a largada até
        MISSAO_PORTA_LARGADA_LADO_M de lado. Antes conferia a reta do ponto
        onde parou: a rota atravessa a porta 4–8 cm fora do centro (folga do
        pivô) e, para esse lado, a faixa da porta deixava só 2 cm — o robô
        parava 4–6 cm ali e replanejava (11/11 19:29; 12/11 17:45 e 18:23)."""
        if linha is None:
            return self._reta_livre(plan, (p.x_m, p.y_m), alvo)
        (lx, ly), (mx, my) = linha
        L = math.hypot(mx - lx, my - ly)
        if L < 1e-6:
            return self._reta_livre(plan, (p.x_m, p.y_m), alvo)
        ux, uy = (mx - lx) / L, (my - ly) / L
        lat = (p.x_m - lx) * -uy + (p.y_m - ly) * ux
        if abs(lat) > self.c.MISSAO_PORTA_LARGADA_LADO_M:
            return self._reta_livre(plan, (p.x_m, p.y_m), alvo)
        s = (p.x_m - lx) * ux + (p.y_m - ly) * uy
        proj = (lx + ux * s, ly + uy * s)
        return self._reta_livre(plan, proj, alvo)

    def _rumo_na_linha(self, p, linha):
        """Rumo para voltar à linha da porta: mira um ponto NO EIXO,
        MISSAO_PORTA_OLHA_M à frente da projeção do robô."""
        c = self.c
        (ax, ay), (bx, by) = linha
        L = math.hypot(bx - ax, by - ay)
        ux, uy = (bx - ax) / L, (by - ay) / L
        lat = (p.x_m - ax) * -uy + (p.y_m - ay) * ux               # + = à esquerda
        corr = -math.degrees(math.atan2(lat, c.MISSAO_PORTA_OLHA_M))
        corr = max(-c.MISSAO_PORTA_CORRIGE_MAX_DEG, min(c.MISSAO_PORTA_CORRIGE_MAX_DEG, corr))
        return math.degrees(math.atan2(uy, ux)) + corr

    def _log_trecho(self, p):
        """Diagnóstico: o que o Aurora e as rodas dizem de cada trecho reto."""
        m = self.m
        sx, sy = m.get("seg_ini", (p.x_m, p.y_m))
        aur = math.hypot(p.x_m - sx, p.y_m - sy)
        log.info(f"[Missao] Trecho {m['trecho'] + 1}: Aurora {aur * 100:.0f} cm × "
                 f"rodas {m.get('enc_total', 0.0) * 100:.0f} cm "
                 f"(ao mandar parar; a inércia soma alguns cm)"
                 + (f" · freou {m['freadas']}× para tirar o embalo" if m.get("freadas") else "")
                 + (f" · devagar {m['zonas_lentas']}× (algo perto do caminho)"
                    if m.get("zonas_lentas") else "") + ".")

    def _assentar(self, depois):
        m = self.m
        m["fase"], m["fase_t0"], m["depois"] = ASSENTAR, self._clock(), depois

    def _conferir_giro(self, p, bno):
        """Depois de assentar, o Aurora confere: dentro de 5°? Senão, gira de novo."""
        m, c = self.m, self.c
        err = normaliza_graus(self._rumo_desejado(p) - p.rumo_deg)
        if abs(err) <= self._tol_giro():
            self._fim_do_giro(p, bno)
            return
        m["remiras"] += 1
        if m["remiras"] > c.MISSAO_GIRO_MAX_TENT:
            self._encerrar(False, f"cancelada: não conseguiu apontar ({err:+.0f}°)", FALA_PRESO)
            return
        self._entrar_girar(m["giro_alvo_xy"], m["giro_rumo_final"], m.get("giro_rumo"))

    def _fim_do_giro(self, p, bno):
        m = self.m
        m["remiras"] = 0
        xy0 = m.pop("giro_xy0", None)
        if xy0 is not None and p is not None:
            self._anotar_evento(p, bno, "giro_fim", f"centro andou "
                                f"{math.hypot(p.x_m - xy0[0], p.y_m - xy0[1]) * 100:.1f} cm")
        if m["giro_rumo_final"] is not None:
            self._conferir_depois_do_giro_final(p)
            return
        if m.get("giro_rumo") is not None and m.get("pivo") is not None:
            self._entrar_pivo(p, bno)
            return
        if m.get("giro_rumo") is not None and m.get("curva") is not None:
            self._entrar_curva(p, bno)
            return
        self._entrar_reto(p, bno)

    # ─── PIVÔ: girar sobre uma roda (28/10/2026) ──
    def _entrar_pivo(self, p, bno):
        """No canto de uma porta: a roda de DENTRO parada, a de fora empurra.
        O centro anda num arco de meia bitola e o corpo varre menos que
        girando parado (slam/corpo.py). Termina no eixo da porta."""
        m, c = self.m, self.c
        piv = m["pivo"]
        rumo1 = piv["rumo0"] + piv["giro"]
        err = normaliza_graus(rumo1 - p.rumo_deg)                 # + = à esquerda
        m["bno_alvo"] = bno - err                                  # BNO: direita +
        m["pivo_lado"] = 1.0 if piv["giro"] > 0 else -1.0
        m["pivo_pct"] = c.MISSAO_PIVO_PCT
        agora = self._clock()
        m["pivo_hist"] = [(agora, bno)]
        m["pivo_t_sobe"] = agora
        m["av_t0"], m["av_v0"] = agora, abs(err)
        m["pivo_t0"], m["pivo_total"] = agora, abs(err)
        m["pivo_parando"] = None
        m["pivo_xy0"] = (p.x_m, p.y_m)
        self._marcar_fase(PIVO, p, bno)
        self._anotar_evento(p, bno, "pivo_ini", f"gira {err:+.1f}")
        log.info(f"[Missao] Pivô de {piv['giro']:+.0f}° sobre a roda "
                 f"{'esquerda' if piv['giro'] > 0 else 'direita'} (falta {err:+.0f}°).")

    def _passo_pivo(self, p, bno):
        m, c = self.m, self.c
        agora = self._clock()
        if m.get("pivo_parando") is not None:
            # Parou o motor: espera o robô PARAR de verdade (BNO sem mudar 0,3°
            # por 0,25 s, teto 2 s) e mais 0,4 s para a pose do Aurora (~0,3 s
            # atrasada) alcançar — como no giro parado (30/09). Sem isso a vigia
            # BNO × Aurora do giro seguinte via "−2° × +9°" (simulado, 28/10).
            self.motors.stop()
            if m.get("quieto_ref") is None or abs(normaliza_graus(bno - m["quieto_ref"])) > 0.3:
                m["quieto_ref"], m["quieto_t"] = bno, agora
            if (agora - m["quieto_t"] >= 0.25 + 0.4) or agora - m["pivo_parando"] >= 2.0:
                m["pivo_parando"] = m["quieto_ref"] = None
                self._fim_do_pivo(p, bno)
            return
        e = normaliza_graus(m["bno_alvo"] - bno)                   # + = à direita
        lado = -1.0 if e > 0 else 1.0                              # + = à esquerda
        h = m["pivo_hist"]
        h.append((agora, bno))
        while len(h) > 2 and h[1][0] <= agora - c.MISSAO_PILOTO_JANELA_S:
            h.pop(0)
        dt_h = h[-1][0] - h[0][0]
        vel = (abs(normaliza_graus(h[-1][1] - h[0][1])) / dt_h) if dt_h > 0 else 0.0
        if lado != m["pivo_lado"] or abs(e) <= max(1.0, vel * c.MISSAO_PIVO_INERCIA_S):
            self.motors.stop()
            log.info(f"[Missao] Pivô de {m['pivo_total']:.0f}° em "
                     f"{agora - m['pivo_t0']:.1f} s a {m['pivo_pct']:.0f}% "
                     f"(parou faltando {abs(e):.1f}°).")
            m["giro_rumo"] = None
            m["pivo_parando"], m["quieto_ref"] = agora, None
            return
        if vel < c.MISSAO_PIVO_VEL_MIN_DPS and agora - m["pivo_t_sobe"] >= c.MISSAO_PIVO_SUBIR_S:
            if m["pivo_pct"] < c.MISSAO_GIRO_PCT_MAX:
                m["pivo_pct"] = min(c.MISSAO_GIRO_PCT_MAX, m["pivo_pct"] + 1.0)
                m["pivo_t_sobe"] = agora
                m["av_t0"], m["av_v0"] = agora, abs(e)
                log.warning(f"[Missao] Pivô devagar ({vel:.0f}°/s) — sobe para {m['pivo_pct']:.0f}%.")
        av = self._vigia_avanco(abs(e), c.MISSAO_PILOTO_PRESO_DEG, "no pivô", c.MISSAO_PIVO_PRESO_S)
        if av and m["pivo_pct"] >= c.MISSAO_GIRO_PCT_MAX:
            self._encerrar(False, f"cancelada: {av}", FALA_PRESO)
            return
        g = min(m["pivo_pct"], c.MISSAO_TETO_PCT)
        # à esquerda: a roda ESQUERDA parada (é o centro do arco), a direita empurra
        self.motors.set_speed(*((0.0, g) if m["pivo_lado"] > 0 else (g, 0.0)))

    def _fim_do_pivo(self, p, bno):
        """O pivô levou o robô ao ponto seguinte (no eixo da porta): segue a rota."""
        m = self.m
        xy0 = m.pop("pivo_xy0", None)
        if xy0 is not None and p is not None and m["trecho"] + 1 < len(m["rota"]):
            bx, by = m["rota"][m["trecho"] + 1]
            self._anotar_evento(p, bno, "pivo_fim", f"centro andou "
                                f"{math.hypot(p.x_m - xy0[0], p.y_m - xy0[1]) * 100:.1f} cm, "
                                f"a {math.hypot(p.x_m - bx, p.y_m - by) * 100:.1f} cm do ponto planejado")
        self.m["pivo"] = None
        self._fim_do_trecho(p, bno)

    # ─── CURVA na porta, sem parar (29/10/2026) ──
    # A curva vem do planejador (Planejador.curva): tangente à reta que chega
    # e ao eixo da porta, raio do CENTRO 25–45 cm. Abaixo de 8% o motor não
    # anda previsível (Fase 3), então a roda de DENTRO não tem uma força
    # "40%": ela anda ou para, conforme o rumo — atrasado da curva, para
    # (o robô vira sobre ela, como no pivô); adiantado, anda junto (reto);
    # passou muito, a de FORA para. O rumo desejado sai da posição na curva
    # (Aurora) e o rumo atual do BNO, a 50 Hz (como na travessia).
    def _emenda(self, p) -> bool:
        """O próximo trecho começa no rumo em que o robô já vai (a curva da
        porta, ou a reta seguinte dentro da zona da porta)? Então não para."""
        m = self.m
        k = m["trecho"]
        if k + 2 >= len(m["rota"]) or p is None:
            return False
        plan = m.get("plan") or self.nav.planejador()
        if plan is None or not getattr(plan, "portas", None):
            return False
        from slam.planejador import EMENDA_DEG
        b, c_ = m["rota"][k + 1], m["rota"][k + 2]
        rumo = self._rumo_agora(p)
        cur = plan.curva(b, c_) if hasattr(plan, "curva") else None
        if cur is not None:
            return abs(normaliza_graus(cur["rumo0"] - rumo)) <= EMENDA_DEG
        if plan.pivo(b, c_) or not (plan.na_porta(*b) or m["fase"] == CURVA):
            return False
        h = math.degrees(math.atan2(c_[1] - b[1], c_[0] - b[0]))
        # saindo da curva, ela termina MISSAO_CURVA_FIM_DEG antes e o embalo
        # completa o giro já na reta
        tol = EMENDA_DEG + (self.c.MISSAO_CURVA_FIM_DEG if m["fase"] == CURVA else 0.0)
        return abs(normaliza_graus(h - rumo)) <= tol

    def _rumo_agora(self, p):
        """O rumo do robô no referencial do Aurora, pelo BNO (50 Hz, sem o
        atraso da pose) quando a constante BNO + Aurora já foi medida."""
        m = self.m
        cte = m.get("curva_cte") if m.get("fase") == CURVA else m.get("linha_c")
        if cte is not None and self.heading.healthy:
            return cte - self.heading.yaw_deg
        return p.rumo_deg

    def _emendar(self, p, bno):
        """Passa ao próximo trecho andando: a curva, ou a reta no mesmo rumo."""
        m = self.m
        m["cte_emenda"] = m.get("curva_cte") if m.get("fase") == CURVA else m.get("linha_c")
        m["trecho"] += 1
        m["pivo"] = None
        m["curva"] = self._curva_do_trecho()
        if m["curva"] is not None:
            self._entrar_curva(p, bno)
        else:
            self._entrar_reto(p, bno)

    def _entrar_curva(self, p, bno):
        from slam.corpo import centro_arco
        m, c = self.m, self.c
        cur = m["curva"]
        a = m["rota"][m["trecho"]]
        lado = 1.0 if cur["giro"] > 0 else -1.0
        # o rumo do BNO no referencial do Aurora: BNO (direita +) + Aurora
        # (esquerda +) = constante — medida agora, entrando (reto, firme)
        cte = m.pop("cte_emenda", None)
        if cte is None:
            cte = bno + p.rumo_deg
        self.assist.soltar()
        self._marcar_fase(CURVA, p, bno)
        agora = self._clock()
        h = cte - bno
        m.update({"curva_c": centro_arco(a[0], a[1], cur["rumo0"], cur["giro"], cur["raio"]),
                  "curva_lado": lado, "curva_cte": cte,
                  "curva_rumo1": cur["rumo0"] + cur["giro"],
                  "curva_h0": h, "curva_modo": "freio",
                  "curva_troca_t": agora - c.MISSAO_CURVA_TROCA_MIN_S,
                  "curva_pulsos": self._pulsos_curva(lado), "curva_saldo": 0.0,
                  "curva_t0": agora,
                  "av_t0": agora, "av_v0": abs(cur["giro"]), "vel_hist": [],
                  "linha": None, "linha_c": None})
        self._forca_zerar()
        log.info(f"[Missao] Curva de {cur['giro']:+.0f}° (raio {cur['raio'] * 100:.0f} cm) "
                 f"na porta, sem parar.")

    def _passo_curva(self, p, bno):
        m, c = self.m, self.c
        agora = self._clock()
        lado, (cx, cy) = m["curva_lado"], m["curva_c"]
        raio = m["curva"]["raio"]
        h = m["curva_cte"] - bno                                  # rumo agora (Aurora)
        falta = lado * normaliza_graus(m["curva_rumo1"] - h)      # graus até o fim
        if falta <= c.MISSAO_CURVA_FIM_DEG:
            self._fim_da_curva(p, bno)
            return
        dx, dy = p.x_m - cx, p.y_m - cy
        er = math.hypot(dx, dy) - raio                            # + = por fora
        if abs(er) > c.MISSAO_CURVA_DESVIO_MAX_M:
            self._replanejar(p, f"saiu da curva ({er * 100:+.0f} cm)")
            return
        tang = math.degrees(math.atan2(dy, dx)) + lado * 90.0
        corr = max(-c.MISSAO_CURVA_CORRIGE_MAX_DEG, min(c.MISSAO_CURVA_CORRIGE_MAX_DEG,
                                                         c.MISSAO_CURVA_GANHO_DEG_M * er))
        desejado = tang + lado * corr
        if lado * normaliza_graus(desejado - m["curva_rumo1"]) > 0:
            desejado = m["curva_rumo1"]                           # nunca além do fim
        e = lado * normaliza_graus(desejado - h)                  # + = virar mais
        dentro_modo = self._roda_de_dentro(lado, raio, e, agora)
        roda_fora = "dir" if lado > 0 else "esq"     # à esquerda, a de fora é a direita
        base = self._forca_reto(c.MISSAO_CURVA_PCT, roda_fora)
        fora = base if e > -c.MISSAO_CURVA_PASSOU_DEG else 0.0   # passou muito: a de fora para
        dentro = {"anda": base, "freio": 0.0, "re": -c.MISSAO_CURVA_RE_PCT}[dentro_modo]
        if fora == 0.0:
            dentro = base
        # Sem virar: rodas paradas, a força sobe (_forca_reto) e no teto
        # cancela; rodas girando e o rumo parado (no ar, patinando), cancela já.
        av = self._vigia_avanco(falta, c.MISSAO_PILOTO_PRESO_DEG, "na curva", c.MISSAO_PIVO_PRESO_S)
        if av and (base >= c.MISSAO_TETO_PCT or (self._vel_rodas() or 0.0) >= c.MISSAO_RETO_LENTO_MS):
            self._encerrar(False, f"cancelada: {av}", FALA_PRESO)
            return
        esq, dir_ = (dentro, fora) if lado > 0 else (fora, dentro)  # à esquerda: a esquerda é a de dentro
        self.motors.set_speed(esq, dir_, segurar_parada=True)
        self._anotar(p, bno, esq, dir_, None if er is None else abs(er), falta, e, None, "curva")

    def _pulsos_curva(self, lado):
        """(de dentro, de fora): os contadores dos Hall, que não têm sentido."""
        e = getattr(self.motors, "left_ticks_odo", 0) or 0
        d = getattr(self.motors, "right_ticks_odo", 0) or 0
        return (e, d) if lado > 0 else (d, e)

    def _roda_de_dentro(self, lado, raio, e, agora):
        """
        A roda de dentro pela META DE PULSOS (29/10/2026): no arco, ela anda a
        razão (raio − bitola/2)/(raio + bitola/2) da de fora — 24% no raio de
        25 cm —, menos MISSAO_CURVA_RAZAO_POR_DEG por grau de rumo atrasado.
        O saldo (pulsos que ela ainda deve) decide: deve → anda; adiantada →
        ré curta; no meio → freio elétrico. Solta, o chão a arrastava a 55–76%
        da de fora (bancada da curva, 14h). O Hall não dá o sentido: durante a
        ré, os pulsos dela não entram no saldo (ela pode estar indo para trás
        ou ainda arrastada) — o rumo, pela razão, é quem corrige o resto.
        """
        from slam.corpo import ROBO_BITOLA_M
        m, c = self.m, self.c
        meia = ROBO_BITOLA_M / 2
        razao = max(0.0, min(1.0, (raio - meia) / (raio + meia) - c.MISSAO_CURVA_RAZAO_POR_DEG * e))
        di0, do0 = m["curva_pulsos"]
        di1, do1 = m["curva_pulsos"] = self._pulsos_curva(lado)
        andou_dentro = 0.0 if m["curva_modo"] == "re" else di1 - di0
        lim = c.MISSAO_CURVA_SALDO_MAX
        m["curva_saldo"] = max(-lim, min(lim, m["curva_saldo"] + razao * (do1 - do0) - andou_dentro))
        if agora - m["curva_troca_t"] >= c.MISSAO_CURVA_TROCA_MIN_S:
            folga = c.MISSAO_CURVA_FOLGA_PULSOS
            if m["curva_saldo"] > folga:
                novo = "anda"
            elif m["curva_saldo"] < -folga and m["curva_modo"] != "re":
                novo = "re"                    # um pulso de ré, sempre seguido de freio
            else:
                novo = "freio"
            if novo != m["curva_modo"]:
                m["curva_modo"], m["curva_troca_t"] = novo, agora
        return m["curva_modo"]

    def _fim_da_curva(self, p, bno):
        m = self.m
        log.info(f"[Missao] Curva feita em {self._clock() - m['curva_t0']:.1f} s.")
        m["curva"] = None
        plan = m.get("plan") or self.nav.planejador()
        if plan is not None and self._travessia(plan, m["trecho"] + 1):
            # CONFERIR O RUMO ANTES DO VÃO (11/11/2026, 10:29): a curva acabou
            # 17° torta e a reta, corrigindo andando, passou do eixo 13° para
            # o outro lado — bandejas no batente b. Para, assenta e confere.
            self.motors.stop()
            self._assentar(self._alinhar_na_porta)
            return
        if self._emenda(p):
            self._emendar(p, bno)
            return
        self.motors.stop()
        self._assentar(self._fim_do_trecho)

    def _alinhar_na_porta(self, p, bno):
        """Parado depois da curva, antes da travessia: mais de
        MISSAO_PORTA_ALINHA_DEG torto do eixo → acerta girando parado
        (tolerância MISSAO_GIRO_TOL_PORTA_DEG); senão, entra no vão."""
        m, c = self.m, self.c
        m["trecho"] += 1
        m["pivo"] = m["curva"] = None
        linha = self._linha_da_porta()
        err = (normaliza_graus(self._rumo_na_linha(p, linha) - p.rumo_deg)
               if (p is not None and linha is not None) else 999.0)
        if abs(err) > c.MISSAO_PORTA_ALINHA_DEG:
            log.info(f"[Missao] Antes do vão, {err:+.0f}° do eixo: acerta girando parado.")
            self._entrar_girar(self._alvo())
            return
        self._entrar_reto(p, bno)

    def _conferir_depois_do_giro_final(self, p):
        """
        O giro final ESCORREGA o robô (30/09/2026: 11 cm num giro de 174°, e
        a missão dizia "chegou a 3 cm"). Depois dele, confere a POSIÇÃO de novo:
        dentro da tolerância → chegou; fora → corrige MISSAO_CORRECOES_FINAIS
        vez(es), replanejando de onde está; fora depois disso → encerra dizendo
        a verdade (não finge que chegou).
        """
        m, c = self.m, self.c
        poi = m["poi"]
        dist = math.hypot(poi["x"] - p.x_m, poi["y"] - p.y_m)
        tol = c.MISSAO_CHEGADA_BASE_M if m["base"] else c.MISSAO_CHEGADA_M
        m["erro_final_m"] = dist
        if dist <= tol:
            self._chegou()
            return
        if m.get("correcoes", 0) >= c.MISSAO_CORRECOES_FINAIS:
            self._encerrar(False, f"parou perto de {m['destino']}: a {dist * 100:.0f} cm "
                                  f"depois do giro final (tolerância {tol * 100:.0f} cm)",
                           FALA_PERTO)
            return
        m["correcoes"] = m.get("correcoes", 0) + 1
        log.warning(f"[Missao] Depois do giro final ficou a {dist * 100:.0f} cm de "
                    f"{m['destino']} — corrigindo ({m['correcoes']}ª vez).")
        # Corrigir não conta como replanejamento por caminho apertado.
        self._replanejar(p, "correção depois do giro final", conta=False)

    def _entrar_reto(self, p, bno):
        m, c = self.m, self.c
        cte = m.pop("cte_emenda", None)      # emendando andando: o rumo pelo BNO
        ax, ay = self._alvo()
        plan = self.nav.planejador()
        linha = self._linha_da_porta()
        if plan is not None and not self._caminho_livre(plan, p, (ax, ay), linha):
            self._replanejar(p, "a reta até o próximo ponto cruza a margem")
            return
        self.assist.soltar()
        rumo = (self._rumo_na_linha(p, linha) if linha is not None
                else math.degrees(math.atan2(ay - p.y_m, ax - p.x_m)))
        err = normaliza_graus(rumo - ((cte - bno) if cte is not None else p.rumo_deg))
        self.assist.mover_referencia(bno - err)
        self._marcar_fase(RETO, p, bno)
        agora = self._clock()
        dist = math.hypot(ax - p.x_m, ay - p.y_m)
        m["dir"] = ((ax - p.x_m) / dist, (ay - p.y_m) / dist) if dist > 1e-6 else (1.0, 0.0)
        if linha is not None:                    # o que falta conta AO LONGO do eixo
            (lx, ly), (mx, my) = linha
            L = math.hypot(mx - lx, my - ly)
            m["dir"] = ((mx - lx) / L, (my - ly) / L)
        m["vel_hist"] = []                       # velocidade das rodas, para a parada
        self._forca_zerar()
        m.update({"dmin": dist, "mira_t": agora, "av_t0": agora, "av_v0": dist,
                  "enc": 0.0, "aur": 0.0, "enc_t0": agora, "enc_ult": None,
                  "odo_ult": None, "enc_total": 0.0, "seg_ini": (p.x_m, p.y_m),
                  "falta": dist, "plan": plan, "na_porta": False, "linha": linha,
                  # do repouso a força sobe em rampa; emenda/saída de curva não
                  "largada_t0": agora if cte is None else None,
                  # parado: BNO (direita +) + Aurora (esquerda +) = constante;
                  # na linha o rumo é do BNO e o Aurora só dá o desvio LATERAL
                  "linha_c": ((cte if cte is not None else bno + p.rumo_deg)
                              if linha is not None else None)})
        if cte is not None:
            # Emendou andando, ainda virando (saindo da curva): a pose do
            # Aurora chega ~0,1 s atrasada e a vigia BNO × Aurora acusava
            # "+6° × +16°" (simulado, 29/10). Ela começa a contar quando assenta.
            m["bno0"], m["acc_ult"] = None, None
            m["vigia_rearma_t"] = agora + c.MISSAO_EMENDA_VIGIA_S

    @staticmethod
    def _reta_livre(plan, a, b) -> bool:
        if hasattr(plan, "reta_passavel"):                 # a mesma regra do planejador
            return plan.reta_passavel(a, b)
        n = int(math.hypot(b[0] - a[0], b[1] - a[1]) / 0.02) + 1
        livre = getattr(plan, "passavel", plan.livre)      # porta: o desvio do vigia
        return all(livre(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n)
                   for k in range(n + 1))

    def _remirar(self):
        m = self.m
        m["remiras"] += 1
        if m["remiras"] > self.c.MISSAO_GIRO_MAX_TENT:
            self._encerrar(False, "cancelada: saiu da mira várias vezes", FALA_PRESO)
            return
        log.warning("[Missao] Mira fora de 20° no reto — parando para girar de novo.")
        self._entrar_girar(self._alvo())

    def _replanejar(self, p, motivo: str, conta: bool = True):
        """Rota nova de onde o robô está até o mesmo destino (decisão de
        29/09). Mesmas regras do planejador; sem rota, ou replanejamentos
        demais, para com a fala de caminho apertado. conta=False: a correção
        depois do giro final, que tem limite próprio."""
        m, c = self.m, self.c
        m.pop("giro_xy0", None)
        m.pop("pivo_xy0", None)
        self._anotar_evento(p, self.heading.yaw_deg if self.heading.healthy else None,
                            "replan", motivo[:60].replace(",", ";"))
        if conta and m.get("replanos", 0) >= c.MISSAO_MAX_REPLANOS:
            self._encerrar(False, f"cancelada: {motivo} (replanejou {m['replanos']} vezes)",
                           FALA_APERTADO)
            return
        # A conta sai do loop de 50 Hz (28/10/2026): o robô para e espera.
        self.motors.stop()
        self.assist.soltar()
        plan = self.nav.planejador()
        poi = m["poi"]
        res = {}
        origem = (p.x_m, p.y_m)

        def calcular():
            try:
                res["r"] = (self._rota(plan, origem, poi, m["base"])
                            if plan is not None else (None, "sem planejador"))
            except Exception as e:                   # a missão para, não o serviço
                log.exception("[Missao] Erro ao replanejar.")
                res["r"] = (None, f"erro ao replanejar ({e})")
        m["replano"] = {"res": res, "motivo": motivo, "conta": conta, "t0": time.monotonic()}
        self._marcar_fase(PLANEJANDO)
        if self._replano_em_thread:
            threading.Thread(target=calcular, daemon=True, name="Replanejar").start()
        else:
            calcular()

    def _passo_planejando(self):
        m, c = self.m, self.c
        self.motors.stop()
        rp = m["replano"]
        if "r" not in rp["res"]:
            if time.monotonic() - rp["t0"] > c.MISSAO_REPLANO_MAX_S:
                self._encerrar(False, f"cancelada: {rp['motivo']}; a rota nova demorou mais de "
                                      f"{c.MISSAO_REPLANO_MAX_S:.0f} s", FALA_APERTADO)
            return
        pts, mot = rp["res"]["r"]
        motivo, conta = rp["motivo"], rp["conta"]
        m["replano"] = None
        if pts is None:
            self._encerrar(False, f"cancelada: {motivo}; sem rota nova ({mot})", FALA_APERTADO)
            return
        if conta:
            m["replanos"] = m.get("replanos", 0) + 1
        m["rota"] = [tuple(q) for q in pts]
        m["trecho"] = 0
        m["limite_s"] += c.MISSAO_TEMPO_FOLGA_S
        vez = f"{m['replanos']}ª vez" if conta else "correção, fora da conta"
        log.warning(f"[Missao] {motivo} — replanejou de onde está "
                    f"({len(pts) - 1} trecho(s), {vez}).")
        self._seguir_trecho()

    def _ultimo_trecho(self) -> bool:
        return self.m["trecho"] + 2 >= len(self.m["rota"])

    def _fim_do_trecho(self, p, bno):
        m, c = self.m, self.c
        if self._ultimo_trecho():
            ax, ay = self._alvo()
            dist = math.hypot(ax - p.x_m, ay - p.y_m)
            tol = c.MISSAO_CHEGADA_BASE_M if m["base"] else c.MISSAO_CHEGADA_M
            m["erro_final_m"] = dist
            if dist > tol:
                # Fala própria (decisão de 30/09/2026): antes era "Estou preso,
                # preciso de ajuda" — e o robô NÃO está preso, só parou perto.
                self._encerrar(False, f"parou perto de {m['destino']}: a {dist * 100:.0f} cm "
                               f"(tolerância {tol * 100:.0f} cm)", FALA_PERTO)
                return
        if not self._ultimo_trecho():
            m["trecho"] += 1
            plan = self.nav.planejador()
            # a MESMA conferência da entrada do reto (12/11: aqui ficou a reta,
            # e o replano da volta da P3 às 18:50 saiu daqui)
            if (plan is not None and self._pivo_do_trecho(plan) is None
                    and self._curva_do_trecho(plan) is None
                    and not self._caminho_livre(plan, p, self._alvo(), self._linha_da_porta())):
                self._replanejar(p, "a reta até o próximo ponto cruza a margem")
                return
            self._seguir_trecho()
            return
        rumo = m["poi"].get("rumo")
        if rumo is not None:
            self._entrar_girar(None, rumo_final=rumo)
            return
        self._chegou()

    def _chegou(self):
        m = self.m
        dur = self._clock() - m["inicio"]
        erro = m.get("erro_final_m")
        extra = f", a {erro * 100:.0f} cm do ponto" if erro is not None else ""
        self._encerrar(True, f"chegou em {m['destino']} ({dur:.0f} s{extra})",
                       FALA_CHEGOU_BASE if m["base"] else FALA_CHEGOU)

    # ─── fim ──────────────────────────────────
    def _encerrar(self, ok: bool, texto: str, fala):
        m = self.m
        self.motors.stop()
        self.assist.soltar()
        self.state["mode"] = "JOYSTICK"
        dur = self._clock() - m["inicio"] if m else 0.0
        self.resultado = {"ok": ok, "texto": texto, "quando": time.time(),
                          "destino": m["destino"] if m else None,
                          "duracao_s": round(dur, 1)}
        (log.info if ok else log.warning)(f"[Missao] {texto}")
        if fala:
            self._falar(fala)
        if self.historico and m:
            try:
                os.makedirs(os.path.dirname(self.historico), exist_ok=True)
                with open(self.historico, "a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "inicio": time.strftime("%Y-%m-%d %H:%M:%S",
                                                time.localtime(m["inicio_epoch"])),
                        "destino": m["destino"], "quem": m["quem"],
                        "rota": [[round(x, 3), round(y, 3)] for x, y in m["rota"]],
                        "comprimento_m": round(m["comprimento"], 2),
                        "ok": ok, "resultado": texto, "duracao_s": round(dur, 1),
                        # 30/09: força máxima que o giro em pulsos precisou
                        # (> 8% = piso pesado ou rodízio brigando).
                        "giro_pct_max": m.get("giro_pct_max"),
                    }, ensure_ascii=False) + "\n")
            except Exception as e:
                log.error(f"[Missao] Falha ao gravar o histórico: {e}")
        if m:
            self._gravar_traco(m, texto)
        self.m = None

    def _falar(self, grupo):
        self._fala_id += 1
        self.fala = {"id": self._fala_id, "grupo": grupo}

    # ─────────────────────────────────────────
    def estado(self) -> dict:
        m = self.m
        d = {"disponivel": self.disponivel, "ativa": m is not None,
             "resultado": self.resultado, "fala": self.fala}
        if not self.disponivel:
            d["motivo"] = "este robô não tem localização"
        if m is not None:
            p = self.pose.pose_valida()
            falta = None
            if p is not None:
                pts = [(p.x_m, p.y_m)] + m["rota"][m["trecho"] + 1:]
                falta = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))
            d.update({"destino": m["destino"], "quem": m["quem"],
                      "fase": m["fase"] if m["fase"] != ASSENTAR else "parado",
                      "trecho": m["trecho"] + 1, "trechos": len(m["rota"]) - 1,
                      "falta_m": None if falta is None else round(falta, 2),
                      "tempo_s": round(self._clock() - m["inicio"], 1),
                      "rota": [[round(x, 3), round(y, 3)] for x, y in m["rota"]]})
            pz = m.get("pausa_obst")
            if pz is not None:       # o painel, a Torre e o rosto mostram a espera
                d["fase"] = "esperando"
                d["espera"] = {"ha_s": int(self._clock() - pz["t0"]),
                               "aviso": bool(pz.get("aviso"))}
        return d
